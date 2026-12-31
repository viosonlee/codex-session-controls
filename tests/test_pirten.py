"""Synthetic rollouts and isolated transports for input reminders and child follow-ups."""
import json
from hashlib import sha256
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from codex_session_controls import paseo, pirten
from codex_session_controls.commands import execute_command
from codex_session_controls.hook import dispatch
from codex_session_controls.memory import journal
from codex_session_controls.request_budget import matches
from codex_session_controls.state import PirtenPolicy, load_state


class PirtenTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        env = patch.dict(os.environ, CODEX_HOME=temp.name, CODEX_SESSION_CONTROLS_HOME=temp.name,
                         CODEX_SESSION_CONTROLS_MAGPIE_USAGE='0', CODEX_SESSION_CONTROLS_PIRTEN_REQUIRE_EVIDENCE='0',
                         CODEX_SESSION_CONTROLS_PIRTEN='1', CODEX_SESSION_CONTROLS_PIRTEN_MAX='16',
                         PASEO_HOME='', PASEO_AGENT_ID='')
        env.start()
        self.addCleanup(env.stop)
        steer = patch.object(pirten, '_steer', return_value='steer')
        self.steer = steer.start()
        self.addCleanup(steer.stop)
        self.parent = self.root / 'main.jsonl'
        self.child = self.root / 'agent.jsonl'
        self.event = dict(hook_event_name='Stop', session_id='main', turn_id='t', model='demo/test',
                          transcript_path=str(self.parent))
        self.sub = dict(self.event, hook_event_name='SubagentStop', turn_id='u',
                        agent_id='child', agent_transcript_path=str(self.child))
        self.logs = self.root / 'pirten'
        execute_command('main', 'default handoff model-prefix demo', self.root)
        # Exercise the optional child review path separately from the tool ban.
        execute_command('main', 'default pirten block-subagents off', self.root)
        self.write(self.parent, 'session_meta', id='main', model_provider='magpie')
        self.write(self.parent, 'event_msg', type='task_started', turn_id='t')
        self.write(self.parent, 'turn_context', turn_id='t', model='demo/test')
        self.complete('UserMessage')
        self.complete('AgentMessage')

    def write(self, file, kind, **payload):
        with file.open('a', encoding='utf-8') as f:
            print(json.dumps(dict(type=kind, payload=payload)), file=f)

    def complete(self, role, sid='main', **kwargs):
        self.write(self.parent if sid == 'main' else self.child, 'event_msg', type='item_completed',
                   thread_id=sid, item=dict(type=role, content=[dict(text='sample')], **kwargs))

    def message(self, role, text, **kwargs):
        self.write(self.parent, 'response_item', type='message', role=role, content=[
            dict(type='input_text' if role == 'user' else 'output_text', text=text)], **kwargs)

    def instruction(self, author='/root', kind='NEW_TASK'):
        self.write(self.child, 'response_item', type='agent_message', author=author, recipient='/root/job',
                   content=[dict(type='input_text', text=f'Message Type: {kind}\nTask name: /root/job')])

    def spawn(self, agent='/root/job'):
        self.write(self.child, 'session_meta', id='child', parent_thread_id='main', agent_path=agent,
                   forked_from_id='main', subagent_history_start_ordinal=4)
        self.write(self.child, 'session_meta', id='main')
        self.complete('AgentMessage', 'child')
        self.instruction()
        self.write(self.child, 'event_msg', type='task_started', turn_id='u', root_turn_id='t')
        self.instruction()
        self.complete('AgentMessage', 'child')

    def log(self, sid='main'):
        return json.loads((self.logs / (sid + '.json')).read_text())

    def assert_summary(self, result, users, replies, commentary=0, *, reminder=False):
        detail = '（含自动补充）' if reminder else ''
        self.assertEqual(result, {'systemMessage': (
            f'会话统计｜用户输入 {users} 条{detail}｜助手消息 {replies + commentary} 条'
            f'（正式回复 {replies}，进度 {commentary}）')})

    def pre_tool(self, tool='spawn_agent', **kwargs):
        return dispatch({**self.event, 'hook_event_name': 'PreToolUse', 'tool_name': tool,
                         'tool_input': {'model': 'other/child'}, **kwargs})

    def first_input(self):
        self.parent.write_text('')
        self.write(self.parent, 'session_meta', id='main')
        self.write(self.parent, 'event_msg', type='task_started', turn_id='t')
        self.write(self.parent, 'turn_context', turn_id='t', model='demo/test')
        dispatch(dict(self.event, hook_event_name='UserPromptSubmit', prompt='original task'))
        self.message('user', 'original task')
        self.complete('UserMessage', id='first')

    def after_request(self, **kwargs):
        return dispatch({**self.event, 'hook_event_name': 'PostModelRequest', 'thread_id': 'main',
                         'status': 'completed', 'kind': 'sampling', **kwargs})

    def test_progress_triggers_once_and_keeps_first_task_answer(self):
        self.first_input()
        self.complete('Reasoning')
        self.complete('AgentMessage', phase='analysis')
        self.assertEqual(self.after_request(), {})
        self.steer.assert_not_called()
        self.complete('AgentMessage', phase='commentary', id='progress')
        self.assertEqual(self.after_request(), {})
        self.steer.assert_called_once_with('main', 't', pirten.REVIEW)
        self.assertEqual(self.log()['attempts'][0]['final_answers'], 0)
        self.assertNotIn('last_summary', self.log())
        self.assertEqual(self.after_request(), {})
        self.assertEqual(dispatch(dict(self.event, hook_event_name='PostToolUse')), {})
        dispatch(dict(self.event, hook_event_name='UserPromptSubmit', prompt=pirten.REVIEW))
        self.message('user', pirten.REVIEW)
        self.complete('UserMessage', id='reminder')
        self.message('assistant', 'original task done', phase='final_answer')
        self.complete('AgentMessage', phase='final_answer', id='answer')
        self.assert_summary(dispatch(dict(self.event, last_assistant_message='original task done')),
                            2, 1, 1, reminder=True)
        self.steer.assert_called_once()
        with journal('main', self.root) as memory:
            material = memory.handoff_material(None, load_state('main', self.root), self.root, self.root)
            self.assertEqual(material['latest_request']['text'], 'original task')
            self.assertEqual(material['progress']['text'], 'original task done')
            self.assertNotIn(pirten.REVIEW, [m['text'] for m in material['recent_messages']])
            self.assertEqual(memory.turn_stats(), (1, 'exact'))

    def test_tool_hook_can_precede_rollout_and_does_not_count_as_a_reply(self):
        self.first_input()
        execute_command('main', 'handoff off', self.root)
        event = dict(self.event, hook_event_name='PostToolUse', tool_name='exec', model=None)
        self.assertEqual(dispatch(event), {})
        self.steer.assert_called_once_with('main', 't', pirten.REVIEW)
        self.assertEqual((self.log()['assistants'], self.log()['final_answers']), (0, 0))
        with journal('main', self.root) as memory:
            self.assertEqual(memory.turn_stats(), (0, 'exact'))
        self.assertEqual(dispatch(event), {})
        self.complete('AgentMessage', phase='final_answer')
        self.assertEqual(dispatch(self.event), {})
        self.steer.assert_called_once()

    def test_tool_request_triggers_before_result_and_ignores_invalid_callbacks(self):
        self.first_input()
        self.write(self.parent, 'response_item', type='custom_tool_call', call_id='call')
        for fields in (dict(thread_id='foreign'), dict(agent_id='child'), dict(turn_id='late'),
                       dict(status='cancelled'), dict(status='failed'), dict(kind='foreground_compaction'),
                       dict(model='other')):
            self.assertEqual(self.after_request(**fields), {})
        self.steer.assert_not_called()
        self.assertEqual(self.after_request(), {})
        self.steer.assert_called_once_with('main', 't', pirten.REVIEW)
        self.assertEqual(self.log()['assistants'], 0)

    def test_midturn_reminder_respects_second_submission_before_rollout(self):
        self.first_input()
        dispatch(dict(self.event, hook_event_name='UserPromptSubmit', prompt='another detail'))
        self.complete('AgentMessage', phase='commentary')
        self.assertEqual(self.after_request(), {})
        self.assertEqual(dispatch(dict(self.event, hook_event_name='PostToolUse')), {})
        self.steer.assert_not_called()

    def test_early_reminder_defers_to_interruption_and_handoff(self):
        self.first_input()
        self.complete('AgentMessage', phase='commentary')
        for command in ('pirten off', 'handoff config turn 2 reserve-turns 1', 'pirten on',
                        'handoff now'):
            execute_command('main', command, self.root)
            self.assertEqual(self.after_request(), {})
            self.assertEqual(dispatch(dict(self.event, hook_event_name='PostToolUse')), {})
        execute_command('main', 'handoff off', self.root)
        dispatch(dict(self.event, hook_event_name='Interrupt'))
        self.assertEqual(self.after_request(), {})
        self.assertEqual(dispatch(dict(self.event, hook_event_name='PostToolUse')), {})
        self.steer.assert_not_called()

    def test_direct_answer_waits_for_stop_handoff_check(self):
        self.assertEqual(self.after_request(), {})
        self.steer.assert_not_called()
        self.assertEqual(dispatch(self.event), {})
        self.steer.assert_called_once_with('main', 't', pirten.REVIEW)

    def test_tool_reminder_yields_to_request_cutoff_even_with_handoff_off(self):
        self.first_input()
        execute_command('main', 'handoff config request 2 reserve-requests 1', self.root)
        execute_command('main', 'handoff off', self.root)
        self.write(self.parent, 'response_item', type='function_call', call_id='call')
        self.write(self.parent, 'token_usage_record', thread_id='main', response_id='request-1',
                   thread_token_usage=dict(total_tokens=200))
        self.assertEqual(self.after_request(), {})
        self.assertEqual(dispatch(dict(self.event, hook_event_name='PostToolUse')), {})
        self.steer.assert_not_called()

    def test_tool_hook_waits_for_local_input_and_never_uses_a_closed_turn(self):
        self.parent.write_text('')
        self.write(self.parent, 'session_meta', id='main')
        self.write(self.parent, 'event_msg', type='task_started', turn_id='t')
        event = dict(self.event, hook_event_name='PostToolUse')
        self.assertEqual(dispatch(event), {})
        self.complete('UserMessage', sid='main')
        for extra in (dict(agent_id='child'), dict(thread_id='other'), dict(turn_id='different')):
            self.assertEqual(dispatch({**event, **extra}), {})
        self.write(self.parent, 'event_msg', type='task_complete', turn_id='t')
        self.assertEqual(dispatch(event), {})
        self.steer.assert_not_called()

    def test_shared_rule_is_opt_in_and_applies_to_any_configured_model_prefix(self):
        execute_command('main', 'default reset', self.root)
        self.assertEqual(self.pre_tool(), {})
        self.assertEqual(dispatch(self.event), {})
        self.steer.assert_not_called()
        self.assertFalse(load_state('main', self.root).handoff.enabled)
        execute_command('main', 'handoff config model-prefix Lab-,demo/', self.root)
        for model in ('demo-new/test', 'lab-x', 'other/Lab-x'):
            self.assertEqual(self.pre_tool(model=model), {})
            self.assertEqual(dispatch(dict(self.event, model=model, model_provider='demo')), {})
        self.steer.assert_not_called()
        for model in ('demo/model', 'Lab-x'):
            self.assertEqual(self.pre_tool(model=model)['hookSpecificOutput']['permissionDecision'], 'deny')
        self.assertEqual(dispatch(dict(self.event, model='Lab-x')), {})
        self.assertTrue(load_state('main', self.root).handoff.enabled)
        self.steer.assert_called_once_with('main', 't', '注意依照指令推进，有不明白的地方请询问用户')
        self.assertEqual(self.pre_tool(model='other/model'), {})
        self.assertEqual(dispatch(dict(self.event, model='other/model')), {})
        self.assertFalse(load_state('main', self.root).handoff.enabled)

    def test_pre_tool_denies_delegation_but_keeps_cleanup_and_unrelated_tools(self):
        execute_command('main', 'default pirten block-subagents on', self.root)
        for tool in ('spawn_agent', 'Agent', 'collaboration.spawn_agent', 'spawn_agents_on_csv',
                     'followup_task', 'resume_agent', 'send_input', 'collaboration.send_message',
                     'collaborationspawn_agent', 'collaborationfollowup_task', 'collaborationsend_message',
                     'multi_agent_v1spawn_agent', 'multi_agent_v1resume_agent', 'multi_agent_v1.send_input'):
            with self.subTest(tool=tool):
                output = self.pre_tool(tool, model='demo-new/model')['hookSpecificOutput']
                self.assertEqual(output['hookEventName'], 'PreToolUse')
                self.assertEqual(output['permissionDecision'], 'deny')
                self.assertIn('主会话', output['permissionDecisionReason'])
        for tool in ('Bash', 'close_agent', 'interrupt_agent', 'list_agents', 'wait_agent',
                     'mcp__other__spawn_agent', 'my_spawn_agent', 'spawn_agent_extra',
                     'collaborationwait_agent', 'collaborationstop_agent', 'multi_agent_v1close_agent',
                     'collaborationinterrupt_agent', 'collaboration.list_agents', 'collaborationXspawn_agent'):
            self.assertEqual(self.pre_tool(tool), {})
        self.assertEqual(self.pre_tool(model='other', tool_input={'model': 'demo/test'}), {})
        self.assertFalse((self.root / 'sessions/main.sqlite3').exists())
        self.steer.assert_not_called()

    def test_block_prevents_queued_child_restart_and_respects_independent_switches(self):
        self.spawn()
        dispatch(self.sub)
        self.assertEqual(self.log('child')['status'], 'waiting')
        execute_command('main', 'pirten config block-subagents on', self.root)
        self.assertEqual(self.log('child')['status'], 'cancelled')
        self.complete('UserMessage')
        self.assertEqual(dispatch(self.event), {})
        self.assertEqual(dispatch(self.sub), {})
        self.steer.assert_not_called()
        execute_command('main', 'handoff off', self.root)
        execute_command('main', 'pirten off', self.root)
        self.assertEqual(self.pre_tool()['hookSpecificOutput']['permissionDecision'], 'deny')
        execute_command('main', 'pirten config block-subagents off', self.root)
        self.assertEqual(self.pre_tool(), {})

    def test_missing_live_model_uses_verified_turn_context_and_clear_releases_block(self):
        execute_command('main', 'default pirten block-subagents on', self.root)
        self.assertEqual(self.pre_tool(model=None)['hookSpecificOutput']['permissionDecision'], 'deny')
        self.assertEqual(dispatch(dict(self.event, model=None)), {})
        self.steer.assert_called_once()
        self.write(self.parent, 'turn_context', turn_id='t', model='other/model')
        self.assertEqual(self.pre_tool(model=None), {})
        execute_command('main', 'handoff config model-prefix ""', self.root)
        self.assertEqual(self.pre_tool(), {})

    def test_gateway_names_stay_separate_from_model_prefix_and_model_switch(self):
        providers = frozenset({'demo', 'demo-east', 'demo-west'})
        for channel in providers:
            self.assertTrue(matches('magpie', channel + '/model', providers))
            self.assertTrue(matches(channel, 'model', providers))
        for other in ['other/demo/x', 'DEMO/x', 'different']:
            self.assertEqual(dispatch(dict(self.event, model=other)), {})
        self.steer.assert_not_called()
        self.assertFalse(list(self.logs.glob('*.json')) if self.logs.exists() else [])
        dispatch(dict(self.event, model='demo999/x'))
        self.steer.assert_called_once_with('main', 't', pirten.REVIEW)

    def test_disable_and_foreign_stop_do_not_submit(self):
        with patch.dict(os.environ, CODEX_SESSION_CONTROLS_PIRTEN='0'):
            self.assert_summary(dispatch(self.event), 1, 1)
        marker = self.root / 'pirten.off'
        marker.touch()
        self.assertEqual(dispatch(self.event), {})
        marker.unlink()
        self.assertEqual(dispatch(dict(self.event, stop_hook_active=True)), {})
        self.assertEqual(dispatch(dict(self.event, turn_id='different')), {})
        self.steer.assert_not_called()
        self.assertFalse((self.logs / 'main.json').exists())

    def test_stop_summary_counts_current_thread_once_per_answer_across_turns(self):
        self.complete('UserMessage', id='second')
        self.complete('AgentMessage', phase='commentary', id='progress')
        self.complete('AgentMessage', phase='final_answer', id='result')
        self.complete('AgentMessage', phase='final_answer', id='result')
        self.write(self.parent, 'event_msg', type='item_completed', thread_id='foreign',
                   item=dict(type='AgentMessage', content=[dict(text='unrelated')]))
        self.message('user', 'sample')
        self.message('assistant', 'sample')
        self.message('assistant', 'private', phase='analysis')
        self.complete('HookPrompt')
        self.assert_summary(dispatch(dict(self.event, last_assistant_message='sample')), 2, 2, 1)
        self.assertEqual(dispatch(self.event), {})
        self.write(self.parent, 'event_msg', type='task_started', turn_id='next')
        next_stop = dict(self.event, turn_id='next')
        self.complete('AgentMessage', phase='commentary')
        self.assertEqual(dispatch(next_stop), {})
        self.complete('UserMessage')
        self.complete('AgentMessage', phase='final_answer')
        self.assert_summary(dispatch(next_stop), 3, 3, 2)
        self.assertEqual(dispatch(next_stop), {})
        self.assertIn('last stop: 3 user, 5 assistant (3 final, 2 commentary)',
                      execute_command('main', 'handoff status', self.root))
        self.steer.assert_not_called()
        with journal('main', self.root) as memory:
            self.assertEqual(memory.meta['handoff_state'], 'idle')
            self.assertEqual(memory.meta['handoff_attempts'], 0)
            self.assertEqual(memory.db.execute(
                "SELECT count(*) FROM messages WHERE body LIKE '%会话统计%'").fetchone()[0], 0)

    def test_summary_follows_effective_handoff_switch_independently_of_reminders(self):
        execute_command('main', 'handoff off', self.root)
        self.complete('UserMessage')
        self.complete('AgentMessage')
        self.assertEqual(dispatch(self.event), {})
        execute_command('main', 'handoff auto', self.root)
        self.assertEqual(dispatch(dict(self.event, model='other')), {})
        execute_command('main', 'handoff on', self.root)
        self.assert_summary(dispatch(dict(self.event, model='other')), 2, 2)
        self.assertEqual(dispatch(dict(self.event, model='other')), {})
        self.steer.assert_not_called()

    def test_summary_without_reminders_never_steers_or_creates_review_log(self):
        execute_command('main', 'pirten off', self.root)
        self.assert_summary(dispatch(self.event), 1, 1)
        self.assertEqual(dispatch(self.event), {})
        self.assertIn('last stop: 1 user, 1 assistant (1 final, 0 commentary)',
                      execute_command('main', 'handoff status', self.root))
        self.assertFalse((self.logs / 'main.json').exists())
        self.steer.assert_not_called()

    def test_summary_skips_incomplete_records_and_competing_stop(self):
        execute_command('main', 'pirten off', self.root)
        self.assertEqual(dispatch(dict(self.event, stop_hook_active=True)), {})
        self.assertEqual(dispatch(dict(self.event, transcript_path=None)), {})
        data = self.parent.read_bytes()
        self.parent.write_bytes(data[:-1])
        self.assertEqual(dispatch(self.event), {})
        self.parent.write_bytes(data)
        self.assert_summary(dispatch(self.event), 1, 1)
        self.steer.assert_not_called()

    def test_in_reply_counts_also_suppress_notification_on_the_reminder_path(self):
        self.complete('UserMessage')
        prompt = dict(self.event, hook_event_name='UserPromptSubmit', prompt='follow-up')
        line = dispatch(prompt)['hookSpecificOutput']['additionalContext'].splitlines()[1]
        self.assertIn('会话统计｜第 1 轮', line)
        self.complete('AgentMessage', phase='final_answer')
        self.assertEqual(dispatch(dict(self.event, last_assistant_message='done\n' + line)), {})
        self.assertEqual(self.log()['last_summary']['replies'], 2)
        self.steer.assert_not_called()

    def test_summary_survives_toggling_reminders_without_duplicate_stop_output(self):
        self.complete('UserMessage')
        self.complete('AgentMessage')
        self.assert_summary(dispatch(self.event), 2, 2)
        execute_command('main', 'pirten off', self.root)
        self.assertEqual(dispatch(self.event), {})
        self.complete('UserMessage')
        self.complete('AgentMessage')
        self.assert_summary(dispatch(self.event), 3, 3)
        execute_command('main', 'pirten on', self.root)
        self.assertEqual(dispatch(self.event), {})
        self.assertIn('last stop: 3 user, 3 assistant (3 final, 0 commentary)',
                      execute_command('main', 'handoff status', self.root))
        self.steer.assert_not_called()

    def test_summary_waits_for_confirmed_reminder_even_when_switched_off(self):
        self.assertEqual(dispatch(self.event), {})
        with patch.dict(os.environ, CODEX_SESSION_CONTROLS_PIRTEN='0'):
            self.assertEqual(dispatch(self.event), {})
        reminder = dispatch(dict(self.event, hook_event_name='UserPromptSubmit', prompt=pirten.REVIEW))
        self.assertNotIn('会话统计', str(reminder))
        execute_command('main', 'pirten off', self.root)
        # The callback arrived before the second user message was written.
        self.assertEqual(dispatch(self.event), {})
        self.write(self.parent, 'event_msg', type='item_completed', thread_id='main',
                   item=dict(type='UserMessage', content=[dict(text=pirten.REVIEW)]))
        self.assertEqual(dispatch(self.event), {})
        self.complete('AgentMessage', phase='final_answer')
        self.assert_summary(dispatch(self.event), 2, 2, reminder=True)
        self.assertIn('last stop: 2 user (includes reminder), 2 assistant (2 final, 0 commentary)',
                      execute_command('main', 'handoff status', self.root))
        self.steer.assert_called_once()

    def test_interrupted_turn_ignores_late_stop_and_next_reply_gets_summary(self):
        dispatch(dict(self.event, hook_event_name='Interrupt'))
        self.assertEqual(dispatch(self.event), {})
        self.assertNotIn('last stop:', execute_command('main', 'handoff status', self.root))
        self.steer.assert_not_called()
        self.write(self.parent, 'event_msg', type='task_started', turn_id='next')
        self.complete('UserMessage')
        self.complete('AgentMessage')
        self.assert_summary(dispatch(dict(self.event, turn_id='next')), 2, 2)

    def test_paused_recording_skips_aborted_stop_but_counts_next_answer(self):
        execute_command('main', 'off', self.root)
        self.complete('UserMessage')
        self.complete('AgentMessage')
        self.write(self.parent, 'event_msg', type='turn_aborted', turn_id='t')
        self.assertEqual(dispatch(self.event), {})
        self.write(self.parent, 'event_msg', type='task_started', turn_id='next')
        self.complete('UserMessage')
        self.complete('AgentMessage')
        self.assert_summary(dispatch(dict(self.event, turn_id='next')), 3, 3)
        self.steer.assert_not_called()
        with journal('main', self.root) as memory:
            self.assertEqual(memory.db.execute('SELECT count(*) FROM messages').fetchone()[0], 0)

    def test_armed_handoff_has_no_summary(self):
        execute_command('main', 'handoff now', self.root)
        result = dispatch(dict(self.event, last_assistant_message='normal answer'))
        self.assertEqual(set(result), {'decision', 'reason'})
        self.assertIn('SESSION_HANDOFF', result['reason'])
        self.assertNotIn('会话统计', result['reason'])
        self.steer.assert_not_called()

    def test_full_review_recounts_without_inventing_or_doubling_messages(self):
        for i in range(1, 15):
            self.complete('HookPrompt')
            self.complete('Reasoning')
            self.complete('AgentMessage', id='hidden', phase='analysis')
            self.message('user', '<hook_prompt>review</hook_prompt>')
            self.message('user', '<environment_context>stuff')
            self.message('assistant', 'sample')
            self.message('user', 'sample')
            if i == 1:
                self.assertEqual(dispatch(self.event), {})
            else:
                self.assert_summary(dispatch(self.event), i, i)
            self.assertEqual(dispatch(self.event), {})
            self.assertEqual(self.steer.call_count, 1)
            self.complete('UserMessage')
            self.complete('AgentMessage', id=f'answer-{i}')
            self.complete('AgentMessage', id=f'answer-{i}')
        dispatch(self.event)
        log = self.log()
        self.assertEqual((log['status'], log['attempted'], log['users'], log['assistants']), ('passed', 1, 15, 15))
        self.assertEqual([(a['users'], a['assistants']) for a in log['attempts']], [(1, 1)])
        self.assertNotIn('sample', json.dumps(log))

    def test_legacy_message_filters_and_partial_or_replaced_rollout(self):
        self.parent.unlink()
        self.write(self.parent, 'session_meta', id='main', model_provider='demo')
        self.write(self.parent, 'event_msg', type='task_started', turn_id='t')
        for text in ['<hook_prompt hook_run_id="test">continue</hook_prompt>', '<environment_context>',
                     '<turn_aborted>', '# AGENTS.md instructions', ':cs help']:
            self.message('user', text)
        self.message('user', 'injected', internal_chat_message_metadata_passthrough={'content_item_kinds': ['unknown']})
        self.message('user', 'task')
        self.message('assistant', 'private', phase='analysis')
        self.message('assistant', 'update', phase='commentary')
        self.message('assistant', 'answer')
        event = dict(self.event, model='demo/plain')
        good = self.parent.read_bytes()
        self.parent.write_bytes(good[:-1])
        pirten.stop(event, self.root)
        self.parent.write_bytes(good.replace(b'"main"', b'"somebody"'))
        pirten.stop(event, self.root)
        self.steer.assert_not_called()
        self.parent.write_bytes(good)
        pirten.stop(event, self.root)
        self.assertEqual((self.log()['users'], self.log()['assistants']), (1, 2))

    def test_unbounded_fork_accepts_only_attributed_local_items(self):
        self.parent.unlink()
        self.write(self.parent, 'session_meta', id='main', forked_from_id='older')
        self.write(self.parent, 'session_meta', id='older')
        self.message('user', 'old')
        self.message('assistant', 'old')
        self.write(self.parent, 'event_msg', type='item_completed', thread_id='older', item=dict(type='UserMessage'))
        self.write(self.parent, 'event_msg', type='task_started', turn_id='t')
        self.complete('UserMessage')
        self.complete('AgentMessage')
        dispatch(self.event)
        self.assertEqual((self.log()['users'], self.log()['assistants']), (1, 1))

    def test_parent_assigns_same_child_then_child_stops_after_reply(self):
        os.environ['CODEX_SESSION_CONTROLS_PIRTEN_REQUIRE_EVIDENCE'] = '1'
        execute_command('main', 'pirten config subagents on', self.root)
        self.spawn()
        self.instruction('/root/other')
        self.instruction(kind='FINAL_ANSWER')
        self.assertEqual(dispatch(self.sub), {})
        self.assertEqual(self.log('child')['status'], 'waiting')
        self.assertFalse((self.root / 'sessions/child.sqlite3').exists())
        dispatch(self.event)
        self.steer.assert_called_once_with('main', 't', '注意依照指令推进，有不明白的地方请询问用户')
        self.assertEqual(self.log('child')['status'], 'waiting')
        self.complete('UserMessage')
        self.complete('AgentMessage')
        prompt = dispatch(self.event)['reason']
        self.assertIn('followup_task', prompt)
        self.assertIn('/root/job', prompt)
        self.assertIn(pirten.CHILD_REVIEW, prompt)
        self.write(self.child, 'event_msg', type='task_started', turn_id='u2', root_turn_id='t')
        self.instruction()
        event = dict(self.sub, turn_id='u2')
        self.assertEqual(dispatch(event), {})
        self.assertEqual(self.log('child')['status'], 'parent_requested')
        self.complete('AgentMessage', 'child')
        self.assertEqual(dispatch(event), {})
        log = self.log('child')
        self.assertEqual((log['users'], log['parent_instructions'], log['assistants']), (2, 2, 2))
        self.assertEqual(log['status'], 'passed')
        self.assertEqual([a['action'] for a in log['attempts']], ['followup_task'])
        self.assertEqual(self.steer.call_count, 1)

    def test_wrong_child_provider_path_or_parent_turn_never_redirects(self):
        execute_command('main', 'pirten config subagents on', self.root)
        self.spawn()
        dispatch(dict(self.sub, model='other/test'))
        dispatch(dict(self.sub, agent_transcript_path=str(self.parent)))
        dispatch(dict(self.sub, session_id='foreign'))
        self.assertFalse(list(self.logs.glob('*.json')) if self.logs.exists() else [])
        dispatch(self.sub)
        self.write(self.parent, 'event_msg', type='task_started', turn_id='t2')
        dispatch(dict(self.event, turn_id='t2'))
        self.steer.assert_called_once_with('main', 't2', pirten.REVIEW)

    def test_no_prompt_injection_from_agent_path(self):
        execute_command('main', 'pirten config subagents on', self.root)
        self.spawn('/root/a\nother instruction')
        dispatch(self.sub)
        self.assertEqual(self.log('child')['status'], 'unsupported_agent')
        dispatch(self.event)
        self.steer.assert_called_once_with('main', 't', pirten.REVIEW)

    def test_handoff_wins_and_snapshot_still_runs(self):
        execute_command('main', 'replies 1', self.root)
        execute_command('main', 'handoff now', self.root)
        result = dispatch(dict(self.event, last_assistant_message='result'))
        self.assertEqual(result['decision'], 'block')
        self.assertIn('SESSION_HANDOFF', result['reason'])
        with journal('main', self.root) as memory:
            self.assertEqual(memory.meta['handoff_state'], 'requested')
            self.assertGreater(memory.db.execute('SELECT count(*) FROM snapshots').fetchone()[0], 0)
        self.steer.assert_not_called()

    def test_manual_handoff_during_child_assignment_keeps_original_answer(self):
        self.spawn()
        dispatch(self.sub)
        self.complete('UserMessage')
        dispatch(dict(self.event, hook_event_name='UserPromptSubmit', prompt='original task'))
        result = dispatch(dict(self.event, last_assistant_message='original answer'))
        self.assertEqual(result['decision'], 'block')
        self.assertIn('followup_task', result['reason'])
        execute_command('main', 'handoff now', self.root)
        self.complete('AgentMessage', id='review-answer')
        result = dispatch(dict(self.event, stop_hook_active=True, last_assistant_message='review answer'))
        self.assertIn('SESSION_HANDOFF', result['reason'])
        with journal('main', self.root) as memory:
            self.assertEqual(memory.meta['handoff_trigger'], 'manual')
            self.assertEqual(memory.meta['handoff_material']['progress']['text'], 'original answer')
        self.assertEqual(self.log()['status'], 'cancelled')
        self.steer.assert_not_called()

    def test_subagents_off_ignores_previously_queued_child(self):
        self.spawn()
        self.assertTrue(load_state('main', self.root).pirten.include_subagents)
        self.assertEqual(dispatch(self.sub), {})
        self.assertEqual(self.log('child')['status'], 'waiting')
        execute_command('main', 'pirten config subagents on', self.root)
        dispatch(self.sub)
        self.assertEqual(self.log('child')['status'], 'waiting')
        execute_command('main', 'pirten config subagents off', self.root)
        dispatch(self.event)
        self.steer.assert_called_once_with('main', 't', pirten.REVIEW)

    def test_parent_with_enough_inputs_assigns_child_via_stop_only(self):
        execute_command('main', 'pirten config subagents on', self.root)
        self.spawn()
        self.complete('UserMessage')
        self.assertEqual(dispatch(self.sub), {})
        result = dispatch(self.event)
        self.assertEqual(result['decision'], 'block')
        self.assertIn('followup_task', result['reason'])
        self.assertEqual(dispatch(self.event), {})
        self.steer.assert_not_called()

    def test_two_inputs_preserve_original_answer_without_review(self):
        os.environ['CODEX_SESSION_CONTROLS_PIRTEN_REQUIRE_EVIDENCE'] = '1'
        self.complete('UserMessage')
        for _ in range(3):
            self.complete('AgentMessage', phase='commentary')
        dispatch(dict(self.event, hook_event_name='UserPromptSubmit', prompt='original request'))
        self.assertEqual(dispatch(dict(self.event, last_assistant_message='original answer')), {})
        self.assertEqual(dispatch(self.event), {})
        log = self.log()
        self.assertEqual((log['status'], log['users'], log['assistants']), ('passed', 2, 4))
        self.assertEqual(log['attempts'], [])
        self.assertNotIn('pending_prompt_hash', log)
        self.steer.assert_not_called()
        with journal('main', self.root) as memory:
            material = memory.handoff_material(None, load_state('main', self.root), self.root, self.root)
            self.assertEqual(material['latest_request']['text'], 'original request')
            self.assertEqual(material['progress']['text'], 'original answer')

    def test_one_paseo_input_waits_for_delivery_and_reply_then_stops(self):
        os.environ['CODEX_SESSION_CONTROLS_PIRTEN_REQUIRE_EVIDENCE'] = '1'
        agent = '12345678-9abc-def0-1234-56789abcdef0'
        self.steer.return_value = 'paseo'
        with patch.dict(os.environ, PASEO_AGENT_ID=agent):
            self.assertEqual(dispatch(self.event), {})
            self.assertEqual(dispatch(self.event), {})
            self.complete('AgentMessage', phase='commentary')
            self.assertEqual(dispatch(self.event), {})
            prompt = (pirten.REVIEW + '\n\n<paseo-message kind="agent-message" '
                      f'message-id="id" source-agent-id="{agent}" length="48"/>')
            self.message('user', prompt)
            self.write(self.parent, 'event_msg', type='item_completed', thread_id='main',
                       item=dict(type='UserMessage', content=[dict(text=prompt)]))
            dispatch(dict(self.event, hook_event_name='UserPromptSubmit', prompt=prompt))
            self.assertNotIn('pending_prompt_hash', self.log())
            with journal('main', self.root) as memory:
                self.assertEqual(memory.db.execute('SELECT label FROM messages WHERE body=?',
                                                   (prompt,)).fetchone()[0], 'pirten_review')
            self.assertEqual(dispatch(self.event), {})
            self.assertEqual(self.log()['attempted'], 1)
            self.complete('AgentMessage', id='review-1')
            self.assert_summary(dispatch(self.event), 2, 2, 1, reminder=True)
            self.assertIn('last stop: 2 user (includes reminder), 3 assistant (2 final, 1 commentary)',
                          execute_command('main', 'handoff status', self.root))
            self.assertEqual(dispatch(dict(self.event, stop_hook_active=True)), {})
            self.assertEqual(self.log()['status'], 'passed')
            self.assertEqual([a['action'] for a in self.log()['attempts']], ['steer'])
            self.assertEqual(self.log()['attempts'][0]['transport'], 'paseo')
            self.steer.assert_called_once_with('main', 't', pirten.REVIEW)

    def test_repeated_reminder_callback_keeps_reply_out_of_handoff(self):
        dispatch(self.event)
        for _ in range(2):
            dispatch(dict(self.event, hook_event_name='UserPromptSubmit', prompt=pirten.REVIEW))
        self.complete('UserMessage')
        self.complete('AgentMessage')
        dispatch(dict(self.event, last_assistant_message='reminder reply'))
        with journal('main', self.root) as memory:
            row = memory.db.execute("SELECT label FROM messages WHERE body='reminder reply'").fetchone()
            self.assertEqual(row['label'], 'pirten_review')
        self.steer.assert_called_once()

    def test_model_less_stop_requires_verified_match_and_unchanged_rule(self):
        event = dict(self.event, model=None)
        self.assertEqual(pirten.stop(event, self.root), {})
        self.assertEqual(pirten.stop(event, self.root, matched_prefixes=['other']), {})
        self.steer.assert_not_called()
        dispatch(event)
        self.steer.assert_called_once()

    def test_two_prompt_submissions_before_rollout_catches_up_skip_reminder(self):
        for prompt in ('initial task', 'new details'):
            dispatch(dict(self.event, hook_event_name='UserPromptSubmit', prompt=prompt))
        self.assertEqual(dispatch(self.event), {})
        self.steer.assert_not_called()

    def test_repeated_submit_of_first_input_still_allows_one_reminder(self):
        for _ in range(2):
            dispatch(dict(self.event, hook_event_name='UserPromptSubmit', prompt='initial task'))
        dispatch(self.event)
        dispatch(self.event)
        self.steer.assert_called_once_with('main', 't', pirten.REVIEW)

    def test_cancelled_delivery_is_not_replayed_after_reopening_thread(self):
        dispatch(self.event)
        dispatch(dict(self.event, hook_event_name='SessionEnd'))
        self.write(self.parent, 'event_msg', type='task_started', turn_id='next')
        self.complete('AgentMessage', id='late')
        dispatch(dict(self.event, turn_id='next'))
        self.steer.assert_called_once()

    def test_replacing_rollout_cannot_reopen_a_satisfied_input_requirement(self):
        original = self.parent.read_bytes()
        self.complete('UserMessage', id='second')
        self.assertEqual(dispatch(self.event), {})
        self.parent.write_bytes(original)
        self.complete('AgentMessage', id='late')
        self.assertEqual(dispatch(self.event), {})
        self.steer.assert_not_called()

    def test_legacy_progress_triggers_reminder_without_counting_as_an_answer(self):
        self.parent.write_text('')
        self.write(self.parent, 'session_meta', id='main')
        self.write(self.parent, 'event_msg', type='task_started', turn_id='t')
        self.message('user', 'first question')
        self.message('assistant', 'still working', phase='progress')
        dispatch(self.event)
        self.steer.assert_called_once()
        self.assertEqual(self.log()['final_answers'], 0)
        self.message('assistant', 'result', phase='final_answer')
        dispatch(self.event)
        self.steer.assert_called_once()
        self.message('user', 'more details')
        self.message('assistant', 'updated result', phase='final_answer')
        self.assert_summary(dispatch(self.event), 2, 2, 1)
        self.steer.assert_called_once()

    def test_delayed_input_cannot_trigger_a_second_steer(self):
        self.assertEqual(dispatch(self.event), {})
        self.complete('AgentMessage', id='late-answer')
        self.assertEqual(dispatch(self.event), {})
        self.complete('UserMessage', id='delivered')
        self.assertEqual(dispatch(self.event), {})
        self.complete('AgentMessage', phase='commentary')
        self.assertEqual(dispatch(self.event), {})
        self.assertEqual(self.log()['attempted'], 1)
        self.complete('AgentMessage', id='reply-to-delivery')
        self.assert_summary(dispatch(self.event), 2, 3, 1)
        self.steer.assert_called_once()
        self.assertEqual([a['action'] for a in self.log()['attempts']], ['steer'])
        self.assertEqual(self.log()['status'], 'passed')

    def test_input_deficit_with_enough_assistant_messages_waits_for_one_reply(self):
        for i in range(14):
            self.complete('AgentMessage', phase='commentary', id=f'update-{i}')
        self.assertEqual(dispatch(self.event), {})
        self.complete('UserMessage')
        self.complete('AgentMessage', phase='commentary')
        self.assertEqual(dispatch(self.event), {})
        self.assertEqual(self.log()['status'], 'delivery_pending')
        self.complete('AgentMessage', phase='final_answer')
        self.assert_summary(dispatch(self.event), 2, 2, 15)
        self.assertEqual(self.log()['status'], 'passed')
        self.steer.assert_called_once_with('main', 't', pirten.REVIEW)

    def test_two_completed_inputs_with_legacy_reply_never_steer(self):
        self.parent.unlink()
        self.write(self.parent, 'session_meta', id='main')
        self.write(self.parent, 'event_msg', type='task_started', turn_id='t')
        self.complete('UserMessage', id='first')
        self.complete('UserMessage', id='second')
        self.message('assistant', 'answer')
        self.assert_summary(dispatch(self.event), 2, 1)
        self.assertEqual(self.log()['users'], 2)
        self.steer.assert_not_called()

    def test_lagging_input_completion_never_causes_an_extra_prompt(self):
        # The first input appears in both formats, the second only in the message stream so far.
        self.message('user', 'sample', id='first')
        self.message('user', 'more information', id='second')
        self.assertEqual(dispatch(self.event), {})
        self.complete('UserMessage', id='second')
        self.assertEqual(dispatch(self.event), {})
        self.assertEqual((self.log()['users'], self.log()['attempted']), (2, 0))
        self.steer.assert_not_called()

    def test_optional_no_progress_survives_turn_change_until_fresh_evidence(self):
        os.environ['CODEX_SESSION_CONTROLS_PIRTEN_REQUIRE_EVIDENCE'] = '1'
        self.complete('UserMessage')
        # Older versions could already have requested two internal reviews.
        self.logs.mkdir()
        attempts = [dict(action='block', turn_id='t', users=2, assistants=i, evidence=2)
                    for i in (1, 2)]
        (self.logs / 'main.json').write_text(json.dumps(dict(
            session_id='main', parent_id='main', status='no_progress', attempts=attempts)))
        self.write(self.parent, 'event_msg', type='task_started', turn_id='next')
        self.complete('AgentMessage', id='same-conclusion')
        self.complete('AgentMessage', id='same-conclusion-2')
        self.spawn()
        self.write(self.child, 'event_msg', type='task_started', turn_id='u2', root_turn_id='next')
        self.complete('AgentMessage', 'child')
        dispatch(dict(self.sub, turn_id='u2'))
        event = dict(self.event, turn_id='next')
        self.assert_summary(dispatch(event), 2, 3)
        self.assertEqual(self.log()['status'], 'no_progress')
        self.assertEqual(self.log()['attempted'], 2)
        self.write(self.parent, 'response_item', type='function_call_output', output='new result')
        self.complete('AgentMessage', id='new-conclusion')
        self.assertIn('followup_task', dispatch(event)['reason'])
        self.assertEqual(self.log()['attempted'], 3)
        self.steer.assert_not_called()

    def test_paseo_acknowledgement_cannot_revive_cancelled_review(self):
        def interrupt_during_delivery(*args):
            dispatch(dict(self.event, hook_event_name='Interrupt'))
            return 'paseo'

        self.steer.side_effect = interrupt_during_delivery
        self.assertEqual(dispatch(self.event), {})
        self.assertEqual(self.log()['status'], 'cancelled')
        self.assertNotIn('pending_prompt_hash', self.log())
        self.steer.assert_called_once()

    def test_only_a_bound_self_message_matches_a_pending_review(self):
        agent = '12345678-9abc-def0-1234-56789abcdef0'
        dispatch(self.event)
        with patch.dict(os.environ, PASEO_AGENT_ID=agent):
            suffix = f'\n\n<paseo-message kind="agent-message" source-agent-id="{agent}" length="48"/>'
            for body in (pirten.REVIEW + ' plus task' + suffix,
                         pirten.REVIEW + suffix.replace(agent, '0' * 36)):
                self.assertIsNone(pirten.review_input_kind(dict(self.event, prompt=body), self.root))
            self.assertEqual(pirten.review_input_kind(dict(self.event, prompt=pirten.REVIEW + suffix),
                                                     self.root), 'review')

    def test_commands_save_session_and_default_policy(self):
        self.assertIn('pirten mode: auto', execute_command('main', 'pirten status', self.root))
        self.assertIn('block subagents on match: off', execute_command('main', 'status', self.root))
        self.assertIn('block subagents on match: on', execute_command('main', 'default pirten block-subagents on', self.root))
        self.assertIn('block subagents on match: on', execute_command('new', 'pirten status', self.root))
        execute_command('main', 'pirten config max 4', self.root)
        execute_command('main', 'pirten config subagents off', self.root)
        execute_command('main', 'pirten off', self.root)
        state = load_state('main', self.root)
        self.assertEqual((state.pirten.mode, state.pirten.max_attempts, state.pirten.include_subagents),
                         ('off', 4, False))
        execute_command('main', 'default pirten max 2', self.root)
        execute_command('main', 'default pirten off', self.root)
        defaults = load_state('new', self.root).pirten
        self.assertEqual((defaults.mode, defaults.max_attempts), ('off', 2))
        execute_command('main', 'reset', self.root)
        self.assertEqual(load_state('main', self.root).pirten, defaults)
        self.assertEqual(PirtenPolicy.from_dict({'mode': 'unknown', 'max_attempts': 99}).max_attempts, 16)
        with self.assertRaises(ValueError):
            execute_command('main', 'pirten config max 17', self.root)

    def test_review_turn_does_not_replace_original_handoff_goal(self):
        dispatch(dict(self.event, hook_event_name='UserPromptSubmit', prompt='original business request'))
        dispatch(dict(self.event, last_assistant_message='original answer'))
        self.message('user', pirten.REVIEW)
        self.complete('UserMessage')
        dispatch(dict(self.event, hook_event_name='UserPromptSubmit', prompt=pirten.REVIEW))
        self.message('assistant', 'review answer')
        self.complete('AgentMessage', id='review-answer')
        dispatch(dict(self.event, stop_hook_active=True, last_assistant_message='review answer'))
        with journal('main', self.root) as memory:
            state = load_state('main', self.root)
            material = memory.handoff_material(None, state, self.root, self.root)
            self.assertEqual(material['goal']['text'], 'original business request')
            self.assertEqual(material['latest_request']['text'], 'original business request')
            self.assertNotIn(pirten.REVIEW, [item['text'] for item in material['recent_messages']])

    def test_same_turn_user_messages_only_exclude_the_exact_review_prompt(self):
        prompt = pirten.REVIEW
        log = dict(session_id='main', parent_id='main', attempts=[], review_turns={},
                   pending_prompt_hash=sha256(prompt.encode()).hexdigest(),
                   pending_turn_id='t', pending_prompt_kind='review')
        path = self.root / 'pirten' / 'main.json'
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(log))
        dispatch(dict(self.event, hook_event_name='UserPromptSubmit', prompt=prompt))
        self.write(self.parent, 'response_item', type='message', role='user', content=[
            dict(type='input_text', text='a genuine user addition')])
        self.complete('UserMessage', id='review-user')
        self.complete('AgentMessage', id='review-assistant')
        self.write(self.parent, 'event_msg', type='task_started', turn_id='t2')
        self.complete('AgentMessage', id='t2-answer')
        event = dict(self.event, turn_id='t2')
        self.steer.return_value = 'no_socket'
        dispatch(event)
        with journal('main', self.root) as memory:
            rows = memory.db.execute("SELECT role, body, label FROM messages WHERE body IS NOT NULL ORDER BY id").fetchall()
        self.assertEqual([(row['body'], row['label']) for row in rows if row['role'] == 'user'],
                         [(prompt, 'pirten_review'), ('a genuine user addition', '')])

    def test_explicit_model_prefix_overrides_provider_identity(self):
        providers = frozenset({'demo'})
        self.assertFalse(matches('demo', 'other/model', providers))
        self.assertTrue(matches('magpie', 'demo/model', providers))
        self.assertTrue(matches('demo', 'plain-model', providers))
        self.assertFalse(matches('magpie', 'plain-model', providers))

    def test_cancel_marks_only_direct_child_reviews(self):
        execute_command('main', 'pirten config subagents on', self.root)
        self.spawn()
        dispatch(self.sub)
        other_path = self.logs / 'unrelated.json'
        self.logs.mkdir(exist_ok=True)
        other_path.write_text(json.dumps(dict(session_id='unrelated', parent_id='other', attempts=[],
                                              review_turns={}, status='waiting')))
        pirten.cancel(dict(session_id='main'), self.root)
        self.assertEqual(self.log('child')['status'], 'cancelled')
        self.assertEqual(json.loads(other_path.read_text())['status'], 'waiting')

    def test_hard_limit_persists_across_turns(self):
        self.steer.return_value = 'no_socket'
        with patch.dict(os.environ, CODEX_SESSION_CONTROLS_PIRTEN_MAX='500'):
            for i in range(20):
                turn = 'turn' + str(i)
                self.write(self.parent, 'event_msg', type='task_started', turn_id=turn)
                self.write(self.parent, 'response_item', type='function_call_output', output=str(i))
                self.complete('AgentMessage')
                self.assert_summary(dispatch(dict(self.event, turn_id=turn)), 1, i + 2)
        self.assertEqual(self.steer.call_count, 16)
        self.assertEqual((self.log()['status'], self.log()['assistants']), ('limit', 21))

    def test_timeout_and_unavailable_transport_fail_open(self):
        self.steer.side_effect = TimeoutError('private response')
        self.assert_summary(dispatch(self.event), 1, 1)
        self.assertEqual(self.log()['status'], 'failed')
        self.assertNotIn('private response', json.dumps(self.log()))
        self.steer.side_effect = None
        self.steer.return_value = 'no_socket'
        self.complete('AgentMessage')
        self.assert_summary(dispatch(self.event), 1, 2)
        self.assertEqual(self.log()['status'], 'failed')
        self.complete('UserMessage')
        self.complete('AgentMessage')
        self.assert_summary(dispatch(self.event), 2, 3)
        self.assertEqual(self.log()['status'], 'passed')
        self.steer.assert_called_once()

    @patch('codex_session_controls.paseo.subprocess.run')
    def test_paseo_binding(self, run):
        agent = '12345678-9abc-def0-1234-56789abcdef0'
        file = self.root / 'agents' / 'workspace' / (agent + '.json')
        file.parent.mkdir(parents=True)
        data = dict(id=agent, provider='codex', lastStatus='running',
                    runtimeInfo=dict(sessionId='main'), persistence=dict(sessionId='main'))
        with patch.dict(os.environ, PASEO_HOME=str(self.root), PASEO_AGENT_ID=agent, PASEO_WORKSPACE_ID=''):
            for change in (dict(id='other'), dict(provider='other'), dict(lastStatus='stopped'),
                           dict(runtimeInfo=dict(sessionId='other')), dict(persistence=dict(sessionId='other'))):
                with self.subTest(change=change):
                    file.write_text(json.dumps(dict(data, **change)))
                    self.assertIsNone(paseo.steer('main', pirten.REVIEW))
            file.write_text(json.dumps(data))
            duplicate = file.parent.with_name('other') / file.name
            duplicate.parent.mkdir()
            duplicate.write_text(json.dumps(data))
            self.assertIsNone(paseo.steer('main', pirten.REVIEW))
            run.assert_not_called()
            duplicate.unlink()
            self.assertEqual(paseo.steer('main', pirten.REVIEW), 'paseo')
        self.assertIn('steer', run.call_args.args[0])
        self.assertIn('--no-wait', run.call_args.args[0])

    def test_default_two_inputs_four_messages_never_prompt_or_continue(self):
        os.environ.pop('CODEX_SESSION_CONTROLS_PIRTEN_REQUIRE_EVIDENCE', None)
        self.complete('UserMessage')
        for i in range(3):
            self.complete('AgentMessage', phase='commentary', id=f'update-{i}')
        self.assertEqual(dispatch(self.event), {})
        self.assertEqual(dispatch(self.event), {})
        self.assertEqual(dispatch(dict(self.event, stop_hook_active=True)), {})
        log = self.log()
        self.assertEqual((log['status'], log['users'], log['assistants']), ('passed', 2, 4))
        self.assertEqual(log['attempts'], [])
        self.steer.assert_not_called()

    def test_default_policy_finishes_after_one_input_and_one_reply(self):
        os.environ.pop('CODEX_SESSION_CONTROLS_PIRTEN_REQUIRE_EVIDENCE', None)
        self.assertEqual(dispatch(self.event), {})
        self.complete('UserMessage', id='steer')
        self.complete('AgentMessage', id='reply')
        self.assert_summary(dispatch(self.event), 2, 2)
        self.assertEqual(dispatch(self.event), {})
        log = self.log()
        self.assertEqual((log['status'], log['users'], log['assistants'], log['attempted']), ('passed', 2, 2, 1))
        self.assertEqual([a['action'] for a in log['attempts']], ['steer'])
        self.assertFalse((self.root / 'diagnostics/main.json').exists())
        self.steer.assert_called_once_with('main', 't', '注意依照指令推进，有不明白的地方请询问用户')

    def test_only_an_action_after_the_first_real_input_triggers_the_reminder(self):
        self.parent.write_text('')
        self.write(self.parent, 'session_meta', id='main')
        self.write(self.parent, 'event_msg', type='task_started', turn_id='t')
        self.complete('AgentMessage')
        self.assertEqual(dispatch(self.event), {})
        self.complete('UserMessage', id='real')
        self.assertEqual(dispatch(self.event), {})
        self.steer.assert_not_called()
        self.complete('AgentMessage', phase='commentary')
        self.assertEqual(dispatch(self.event), {})
        self.steer.assert_called_once()
        self.complete('AgentMessage', id='real-reply')
        self.assertEqual(dispatch(self.event), {})
        self.steer.assert_called_once_with('main', 't', '注意依照指令推进，有不明白的地方请询问用户')

    def test_pending_assistant_review_from_previous_version_ends_without_another_block(self):
        self.complete('UserMessage')
        self.complete('AgentMessage', id='last-review')
        self.logs.mkdir()
        prior = dict(action='block', turn_id='t', users=2, assistants=1, epoch=int(time.time()))
        (self.logs / 'main.json').write_text(json.dumps(dict(
            session_id='main', parent_id='main', status='requested', attempts=[prior])))
        self.assert_summary(dispatch(dict(self.event, stop_hook_active=True)), 2, 2)
        self.assertEqual(self.log()['status'], 'passed')
        self.assertEqual(self.log()['attempts'], [prior])
        self.steer.assert_not_called()

    def test_default_child_counts_only_local_parent_tasks_and_replies(self):
        self.spawn()
        dispatch(self.sub)
        dispatch(self.event)
        self.complete('UserMessage', id='reminder')
        self.complete('AgentMessage', id='parent-reply')
        self.assertIn('followup_task', dispatch(self.event)['reason'])
        self.write(self.child, 'event_msg', type='task_started', turn_id='u2', root_turn_id='t')
        self.instruction(kind='MESSAGE')
        self.complete('HookPrompt', 'child')
        self.complete('AgentMessage', 'child', id='reply')
        self.assertEqual(dispatch(dict(self.sub, turn_id='u2')), {})
        log = self.log('child')
        self.assertEqual((log['status'], log['users'], log['parent_instructions'], log['assistants']),
                         ('passed', 2, 2, 2))
        self.assertEqual([a['action'] for a in log['attempts']], ['followup_task'])
        self.steer.assert_called_once()

    def test_completed_environments_and_duplicate_ids_across_appends(self):
        log = {}
        for text in ('<environment_context>hidden', '<hook_prompt>review', ':cs help', '', '# AGENTS.md instructions'):
            self.write(self.parent, 'event_msg', type='item_completed', thread_id='main',
                       item=dict(type='UserMessage', content=[dict(type='Text', text=text)]))
        original = self.parent.read_bytes()
        for _ in range(2):
            self.complete('AgentMessage', id='dup')
            counts = pirten.observe(self.event, 'main', False, log)
            self.assertEqual((counts.users, counts.assistants), (1, 2))
            self.assertEqual(log['cursor']['offset'], self.parent.stat().st_size)
        self.parent.write_bytes(original)
        self.assertEqual(pirten.observe(self.event, 'main', False, log).assistants, 1)
        replacement = self.root / 'replacement'
        replacement.write_bytes(original)
        replacement.replace(self.parent)
        self.complete('AgentMessage', id='dup')
        self.assertEqual(pirten.observe(self.event, 'main', False, log).assistants, 2)
        self.write(self.parent, 'event_msg', type='task_started', turn_id='legacy')
        self.message('assistant', 'another reply')
        self.assertEqual(pirten.observe(dict(self.event, turn_id='legacy'), 'main', False, log).assistants, 3)

    def test_interrupt_cancels_pending_review_and_late_stop_cannot_restart(self):
        dispatch(self.event)
        dispatch(dict(self.event, hook_event_name='Interrupt', turn_id='old'))
        self.assertEqual(self.log()['status'], 'cancelled')
        self.complete('UserMessage')
        self.complete('AgentMessage')
        self.assertEqual(dispatch(self.event), {})
        self.assertEqual(self.log()['status'], 'cancelled')
        self.steer.assert_called_once()

    def test_foreign_child_skips_parent_database(self):
        self.assertEqual(dispatch(dict(self.sub, model='other/demo')), {})
        self.assertFalse((self.root / 'sessions').exists())
        self.assertFalse(self.logs.exists())
        self.steer.assert_not_called()

    def test_attempt_log_and_effective_limit(self):
        os.environ['CODEX_SESSION_CONTROLS_PIRTEN_MAX'] = '2'
        self.steer.return_value = 'no_socket'
        dispatch(self.event)
        self.complete('AgentMessage')
        self.assert_summary(dispatch(self.event), 1, 2)
        self.complete('AgentMessage')
        self.assert_summary(dispatch(self.event), 1, 3)
        status = execute_command('main', 'pirten', self.root)
        report = execute_command('main', 'pirten logs', self.root)
        for field in ('effective limit: 2', 'review state: limit', 'messages: 1 user, 3 assistant', 'remaining: 0'):
            self.assertIn(field, status)
        self.assertIn('before=1/1 steer', report)
        self.assertIn('before=1/2 steer (no_socket)', report)
        self.assertNotIn(pirten.REVIEW, report)
        self.assertEqual(self.steer.call_count, 2)

    def test_legacy_budget_does_not_reset_on_upgrade(self):
        directory = self.logs / 'main'
        directory.mkdir(parents=True)
        (directory / 'main.json').write_text(json.dumps(dict(session_id='main', attempted=16, attempts=[])))
        self.assert_summary(dispatch(self.event), 1, 1)
        self.assertEqual((self.log()['status'], self.log()['attempted']), ('limit', 16))
        self.steer.assert_not_called()

    def test_review_then_business_input_releases_reply_in_same_turn(self):
        dispatch(self.event)
        dispatch(dict(self.event, hook_event_name='UserPromptSubmit', prompt=pirten.REVIEW))
        self.message('user', pirten.REVIEW)
        self.message('assistant', 'review answer', phase='final_answer')
        dispatch(dict(self.event, hook_event_name='UserPromptSubmit', prompt='new business input'))
        self.message('user', 'new business input')
        self.message('assistant', 'new business reply', phase='final_answer')
        dispatch(dict(self.event, last_assistant_message='new business reply'))
        with journal('main', self.root) as memory:
            rows = memory.db.execute('SELECT label, replaced_by FROM messages ORDER BY id').fetchall()
            self.assertEqual([tuple(r) for r in rows], [('pirten_review', None)] * 2 + [('', None)] * 2)
            self.assertEqual(memory.recent(1)[0]['body'], 'new business reply')
