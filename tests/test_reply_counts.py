"""Exercise Codex prompt and Stop callbacks with synthetic, local events only."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from codex_session_controls.commands import CommandError, execute_command
from codex_session_controls.hook import dispatch
from codex_session_controls.memory import journal
from codex_session_controls.state import load_state


class ReplyCountsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        env = patch.dict(os.environ, CODEX_HOME=temp.name, CODEX_SESSION_CONTROLS_HOME=temp.name,
                         CODEX_SESSION_CONTROLS_MAGPIE_USAGE='0', CODEX_SESSION_CONTROLS_PIRTEN='0',
                         PASEO_HOME='', PASEO_AGENT_ID='')
        env.start()
        self.addCleanup(env.stop)
        self.log = self.root / 'test.jsonl'
        self.write('session_meta', id='main')
        self.write('event_msg', type='task_started', turn_id='one')
        self.command('handoff on')

    def command(self, text):
        return execute_command('main', text, self.root)

    def write(self, kind, **payload):
        with self.log.open('a') as stream:
            print(json.dumps(dict(type=kind, payload=payload)), file=stream)

    def event(self, name, turn='one', **values):
        return dispatch(dict(hook_event_name=name, turn_id=turn, session_id='main',
                             transcript_path=str(self.log), **values))

    def prompt(self, turn='one', **values):
        response = self.event('UserPromptSubmit', turn, prompt='ordinary task', **values)
        return response.get('hookSpecificOutput', {}).get('additionalContext', '')

    def answer(self, text):
        for kind, phase, body in [('UserMessage', None, 'ordinary task'),
                                  ('AgentMessage', 'commentary', 'working'),
                                  ('AgentMessage', 'final_answer', text)]:
            self.write('event_msg', type='item_completed', thread_id='main',
                       item=dict(type=kind, phase=phase, content=[dict(text=body)]))
        return self.event('Stop', last_assistant_message=text)

    def test_reply_uses_current_turn_and_labelled_prior_counts_without_double_display(self):
        context = self.prompt()
        self.assertIn('会话统计｜第 1 轮', context)
        self.assertNotIn('请求估算', context)
        self.assertIn('JSON', context)
        line = context.splitlines()[-1]
        self.assertIn(line, self.prompt())
        self.assertEqual(self.answer('Done\n\n' + line), {})
        self.assertIn('last stop: 1 user, 2 assistant (1 final, 1 commentary)', self.command('handoff status'))
        self.write('event_msg', type='task_complete', turn_id='one')
        self.write('event_msg', type='task_started', turn_id='two')
        self.write('token_usage_record', thread_id='main', response_id='r1', thread_token_usage=dict(total_tokens=700))
        line = self.prompt('two').splitlines()[-1]
        self.assertIn('会话统计｜第 2 轮', line)
        self.assertIn('上次回复结束时', line)
        self.assertIn('输入 1 条', line)
        self.assertIn('正式回复 1', line)
        self.assertIn('进度 1', line)
        self.assertNotIn('请求估算', line)
        self.assertNotIn('Done', line)

    def test_missing_footer_falls_back_to_normal_stop_notice(self):
        self.assertIn('会话统计', self.prompt())
        self.assertIn('用户输入 1 条', self.answer('{"ok":true}')['systemMessage'])

    def test_steer_abort_and_reset_preserve_session_turn_number(self):
        self.prompt()
        self.answer('first answer')
        self.assertIn('会话统计｜第 1 轮', self.prompt())
        self.write('event_msg', type='turn_aborted', turn_id='one')
        self.write('event_msg', type='task_started', turn_id='two')
        self.assertIn('会话统计｜第 1 轮', self.prompt('two'))
        self.event('Stop', 'two', last_assistant_message='completed')
        self.command('handoff reset')
        self.write('event_msg', type='task_started', turn_id='three')
        self.assertIn('会话统计｜第 2 轮', self.prompt('three'))

    def test_handoff_cutoffs_take_precedence_over_footer(self):
        self.command('handoff config turn 2 reserve-turns 1')
        self.assertNotIn('会话统计', self.prompt())
        self.command('handoff config turn 90 request 2 reserve-requests 1')
        self.write('token_usage_record', thread_id='main', response_id='r1', thread_token_usage=dict(total_tokens=700))
        self.assertNotIn('会话统计', self.prompt())
        self.assertIn('SESSION_HANDOFF', self.answer('done')['reason'])

    def test_long_turn_reports_stop_balance_once_even_with_exact_footer(self):
        def usage(n):
            self.write('token_usage_record', thread_id='main', response_id=f'r{n}',
                       thread_token_usage=dict(total_tokens=n * 100))

        for n in range(1, 19):
            usage(n)
        line = self.prompt().splitlines()[1]
        self.assertNotIn('18/90', line)
        self.assertNotIn('还剩', line)
        for n in range(19, 73):
            usage(n)
        update = self.event('PostToolUse')['hookSpecificOutput']
        self.assertEqual(update['hookEventName'], 'PostToolUse')
        line = update['additionalContext'].splitlines()[-1]
        self.assertIn('本轮最近工具完成时：累计请求估算 72/90', line)
        self.assertNotIn('还剩', line)
        self.assertEqual(self.event('PostToolUse'), {})
        usage(73)
        answer = 'Done\n' + line
        self.assertEqual(self.answer(answer), {
            'systemMessage': '本次回复结束时｜请求估算 73/90，距交接线还剩 17 次'})
        self.assertEqual(self.event('Stop', last_assistant_message=answer), {})
        self.write('event_msg', type='task_complete', turn_id='one')
        self.write('event_msg', type='task_started', turn_id='two')
        usage(74)
        self.command('handoff config request 110')
        next_line = self.prompt('two').splitlines()[1]
        self.assertIn('上次回复结束时', next_line)
        self.assertIn('请求估算 73/90', next_line)
        self.assertNotIn('还剩', next_line)
        status = self.command('handoff status')
        self.assertIn('model requests: 74 / 100', status)
        self.assertIn('last stop requests: 73 / 90 (estimate, 17 remaining)', status)

    def test_tool_counts_replace_the_old_request_total_and_retain_message_counts(self):
        self.prompt()
        for n in range(17):
            self.write('token_usage_record', thread_id='main', response_id=f'r{n}')
        self.answer('finished')
        self.write('event_msg', type='task_complete', turn_id='one')
        self.write('event_msg', type='task_started', turn_id='two')
        self.assertIn('累计请求估算 17/90', self.prompt('two'))
        for n in range(17, 71):
            self.write('token_usage_record', thread_id='main', response_id=f'r{n}')
        for turn, kw in (('one', {}), ('two', dict(agent_type='worker')), ('two', dict(stop_hook_active=True))):
            self.assertEqual(self.event('PostToolUse', turn, **kw), {})
        result = self.event('PostToolUse', 'two', tool_response='private_detail')
        line = result['hookSpecificOutput']['additionalContext'].splitlines()[-1]
        self.assertIn('第 2 轮｜上次回复结束时：用户输入 1 条', line)
        self.assertIn('累计请求估算 71/90', line)
        self.assertNotIn('17/90', line)
        self.assertNotIn('private_detail', str(result))
        self.assertIn('last stop requests: 17 / 90', self.command('handoff status'))
        self.write('token_usage_record', thread_id='main', response_id='r71')
        self.assertIn('72/90', str(self.event('PostToolUse', 'two')))
        self.command('handoff counts hook')
        self.write('token_usage_record', thread_id='main', response_id='r72')
        self.assertEqual(self.event('PostToolUse', 'two'), {})

    def test_legacy_footer_still_gets_fresh_stop_balance(self):
        line = '会话统计｜第 1 轮｜提交时请求估算 18/90，距交接线还剩 72 次'
        with journal('main', self.root) as memory:
            memory.meta['reply_counts'] = dict(turn='one', line=line)
        for n in range(19):
            self.write('token_usage_record', thread_id='main', response_id=f'r{n}',
                       thread_token_usage=dict(total_tokens=700))
        self.assertIn('请求估算 19/90，距交接线还剩 71 次', self.answer('Done\n' + line)['systemMessage'])

    def test_hook_only_mode_does_not_change_monitoring_or_other_sessions(self):
        self.assertIn('counts: hook', self.command('handoff counts hook'))
        self.assertEqual(self.prompt(), '')
        self.assertIn('用户输入 1 条', self.answer('done')['systemMessage'])
        self.assertIn('counts: reply', self.command('handoff counts reply'))
        self.command('default handoff counts hook')
        self.assertEqual(load_state('next', self.root).handoff.counts, 'hook')
        self.assertEqual(load_state('main', self.root).handoff.counts, 'reply')
        self.assertTrue(load_state('main', self.root).handoff.enabled)
        for invalid in ('handoff counts', 'handoff counts invalid', 'default handoff counts reply extra'):
            with self.assertRaises(CommandError):
                self.command(invalid)

    def test_skip_child_paused_disabled_and_pending_handoff(self):
        self.assertNotIn('会话统计', self.prompt(agent_id='child', agent_type='worker'))
        self.command('handoff off')
        self.assertNotIn('会话统计', self.prompt())
        self.command('handoff on')
        self.command('native')
        self.assertNotIn('会话统计', self.prompt())
        self.command('hybrid')
        self.command('handoff now')
        self.assertNotIn('会话统计', self.prompt())
        result = self.event('Stop', last_assistant_message='done')
        self.assertIn('SESSION_HANDOFF', result['reason'])
        self.assertNotIn('会话统计', self.prompt())

    def test_rules_take_priority_and_budget_is_respected(self):
        self.command('rule add keep-this-rule')
        context = self.prompt()
        self.assertIn('keep-this-rule', context)
        self.assertIn('会话统计', context)
        with journal('main', self.root) as memory:
            memory.meta['remaining'] = 800
        context = self.prompt()
        self.assertIn('keep-this-rule', context)
        self.assertNotIn('会话统计', context)
        self.assertLessEqual(len(context.encode()), 200)
