"""Offline gateway and rollout fixtures. No client or provider is contacted."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from codex_session_controls import pirten, request_budget
from codex_session_controls.commands import execute_command
from codex_session_controls.hook import dispatch
from codex_session_controls.memory import journal


class RequestBudgetTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.log = self.root / 'test.jsonl'
        self.gateway = self.root / 'magpie' / 'usage.jsonl'
        self.gateway.parent.mkdir()
        self.settings = self.root / 'magpie.json'
        self.settings.write_text(json.dumps({'providers': ['demo-east', 'demo-west']}))
        env = patch.dict(os.environ, CODEX_HOME=tmp.name, CODEX_SESSION_CONTROLS_HOME=tmp.name,
                         XDG_CONFIG_HOME=tmp.name, CODEX_SESSION_CONTROLS_MAGPIE_USAGE='',
                         CODEX_SESSION_CONTROLS_PIRTEN='1', PASEO_HOME='', PASEO_AGENT_ID='')
        env.start()
        self.addCleanup(env.stop)
        steer = patch.object(pirten, '_steer', return_value='paseo')
        self.steer = steer.start()
        self.addCleanup(steer.stop)
        self.write('session_meta', id='main', model_provider='magpie')
        self.write('event_msg', type='task_started', turn_id='turn')
        self.write('turn_context', turn_id='turn', model='demo-east/demo')
        self.write('event_msg', type='item_completed', thread_id='main',
                   item=dict(type='UserMessage', content=[dict(text='original task')]))
        self.write('event_msg', type='item_completed', thread_id='main',
                   item=dict(type='AgentMessage', content=[dict(text='answer')]))
        self.command('handoff config model-prefix demo-')
        self.event('UserPromptSubmit', prompt='original task')

    def write(self, kind, **payload):
        with self.log.open('a') as f:
            print(json.dumps(dict(type=kind, payload=payload)), file=f)

    def command(self, text):
        return execute_command('main', text, self.root)

    def event(self, name, **kwargs):
        event = dict(hook_event_name=name, session_id='main', turn_id='turn',
                     model='demo-east/demo', transcript_path=str(self.log))
        result = dispatch({**event, **kwargs})
        self.assertFalse((self.root / 'diagnostics/main.json').exists())
        return result

    def response(self, n):
        self.write('token_usage_record', thread_id='main', response_id=f'resp_{n}',
                   thread_token_usage=dict(total_tokens=1000 * n))

    def route(self, n, **kwargs):
        row = dict(session='main', native_session='main', provider='demo-east', agent='codex',
                   ep='/v1/responses', route_id=n, response_id=f'resp_{n}', status=200, upstream_status=200)
        with self.gateway.open('a') as f:
            print(json.dumps({**row, **kwargs}), file=f)

    def test_shared_budget_reaches_90_at_74_parent_responses_and_hands_off_once(self):
        for i in range(1, 74):
            self.response(i)
            self.route(i)
        for i in range(14):
            self.route(100 + i, kind='collab_spawn')
        for i in range(10):
            self.route(200 + i, kind='guardian')
        for i in range(2):
            self.route(300 + i, status=499, err_type='agent_canceled')
        self.assertEqual(self.event('PostToolUse'), {})
        self.assertIn('model requests: 89 / 90', self.command('handoff status'))
        self.response(74)
        self.route(74)
        result = self.event('PostToolUse')
        self.assertIn('90 次', result['hookSpecificOutput']['additionalContext'])
        self.assertTrue((self.root / 'handoffs/drafts/main.md').is_file())
        self.assertEqual(self.event('PostToolUse'), {})
        result = self.event('Stop', last_assistant_message='work completed')
        self.assertIn('SESSION_HANDOFF', result['reason'])
        self.assertIn('trigger: request', self.command('handoff status'))
        self.steer.assert_not_called()
        for i in range(75, 85):
            self.response(i)
            self.route(i)
        self.route(400, status=400, upstream_status=400)
        status = self.command('handoff status')
        self.assertIn('model requests: 100 / 90', status)
        self.assertIn('children 14, cancelled 2, guardian excluded 10', status)

    def test_gateway_requires_valid_local_settings_and_never_uses_automation_prefix_as_consent(self):
        self.response(1)
        self.route(2, kind='collab_spawn')
        self.settings.unlink()
        with patch.object(request_budget, '_read') as read:
            for config in (None, '{', '{}', '[]', '{"providers":[]}', '{"providers":["demo-east",null]}'):
                if config is not None:
                    self.settings.write_text(config)
                self.event('PostToolUse')
                self.assertIn('model requests: 1 / 90', self.command('handoff status'))
            read.assert_not_called()

    def test_existing_usage_survives_local_settings_migration_and_rotation(self):
        self.route(1, kind='collab_spawn')
        self.assertIn('model requests: 1 / 90', self.command('handoff status'))
        with journal('main', self.root) as memory:
            memory.meta['magpie_cursor'].pop('group')
        self.gateway.unlink()
        self.assertIn('model requests: 1 / 90', self.command('handoff status'))
        self.route(2, kind='collab_spawn')
        self.assertIn('model requests: 2 / 90', self.command('handoff status'))

    def test_changing_gateway_group_recounts_and_isolates_routes(self):
        self.route(1, kind='collab_spawn', provider='demo-west')
        self.route(2, kind='collab_spawn', provider='demo-east')
        self.route(3, kind='collab_spawn', provider='demo-north')
        self.route(4, kind='collab_spawn', provider='demo-north')
        self.assertIn('model requests: 2 / 90', self.command('handoff status'))
        self.settings.write_text(json.dumps({'providers': ['demo-east', 'demo-north']}))
        self.assertIn('model requests: 3 / 90', self.command('handoff status'))
        self.settings.unlink()
        self.assertNotIn('Magpie:', self.command('handoff status'))

    def test_session_provider_and_status_isolation_and_no_raw_ids(self):
        self.route(1, session='some-other-main')
        self.route(2, native_session='foreign')
        self.route(3, provider='other')
        self.route(4, agent='other')
        self.route(5, status=499, upstream_status=None, err_type='agent_canceled')
        self.route(6, status=400, upstream_status=400)
        self.route(7, status=499, err_type='local_error')
        self.route(77, provider=['invalid'])
        self.route(8, kind='guardian')
        self.route(9, kind='collab_spawn', response_id='private-response-id', err='private-error')
        self.route(9, kind='collab_spawn', response_id='private-response-id')
        self.assertIn('model requests: 1 / 90', self.command('handoff status'))
        data = (self.root / 'sessions/main.sqlite3').read_bytes()
        self.assertNotIn(b'private-response-id', data)
        self.assertNotIn(b'private-error', data)

    def test_incomplete_line_rotation_fallback_and_reset(self):
        self.command('handoff config request 3 reserve-requests 1')
        self.response(1)
        self.event('PostToolUse')
        self.assertIn('model requests: 1 / 2', self.command('handoff status'))
        self.route(2, kind='collab_spawn')
        line = self.gateway.read_bytes()
        self.gateway.write_bytes(b'malformed main\n' + line[:-1])
        self.assertEqual(self.event('PostToolUse'), {})
        with self.gateway.open('ab') as f:
            f.write(b'\n')
        self.assertIn('hookSpecificOutput', self.event('PostToolUse'))
        self.gateway.rename(self.gateway.with_suffix('.old'))
        self.gateway.write_bytes(line)
        self.assertIn('model requests: 2 / 2', self.command('handoff reset'))
        self.write('event_msg', type='task_started', turn_id='next')
        self.event('UserPromptSubmit', prompt='next task', turn_id='next')
        self.assertEqual(self.event('PostToolUse', turn_id='next'), {})
        self.route(3, kind='collab_spawn')
        self.assertIn('hookSpecificOutput', self.event('PostToolUse', turn_id='next'))
        self.gateway.unlink()
        self.assertIn('model requests: 3 / 2', self.command('handoff status'))

    def test_cancelled_also_in_rollout_counts_once_and_alias_cannot_replay(self):
        self.route(1, status=499, err_type='agent_canceled')
        self.response(1)
        self.response(2)
        self.event('PostToolUse')
        self.assertIn('model requests: 2 / 90', self.command('handoff status'))
        self.route(3, kind='collab_spawn', response_id='resp_3')
        self.route(4, kind='collab_spawn', response_id='resp_3')
        self.assertIn('model requests: 4 / 90', self.command('handoff status'))
        with patch.dict(os.environ, CODEX_SESSION_CONTROLS_MAGPIE_USAGE='0'):
            self.assertIn('model requests: 2 / 90', self.command('handoff status'))

    def test_wrong_model_and_disabled_gateway_use_thread_meter(self):
        self.response(1)
        self.route(2, kind='collab_spawn')
        self.command('handoff on')
        self.event('PostToolUse', model='other/demo')
        self.assertIn('model requests: 1 / 90', self.command('handoff status'))

    def test_plain_model_keeps_verified_provider_on_status_read(self):
        self.route(1, kind='collab_spawn')
        self.command('handoff on')
        self.event('PostToolUse', model='demo', model_provider='demo-east')
        self.assertIn('model requests: 1 / 90', self.command('handoff status'))
        self.event('PostToolUse', model='demo', model_provider='other')
        self.assertIn('model requests: unknown / 90', self.command('handoff status'))

    def test_stop_summary_uses_shared_estimate_and_configured_cutoff_until_handoff(self):
        self.command('handoff config request 8 reserve-requests 4')
        self.write('event_msg', type='item_completed', thread_id='main',
                   item=dict(type='UserMessage', content=[dict(text='second')]))
        self.write('event_msg', type='item_completed', thread_id='main',
                   item=dict(type='AgentMessage', content=[dict(text='final')]))
        self.response(1)
        self.route(1)
        self.route(2, kind='collab_spawn')
        self.route(3, kind='guardian')
        self.route(4, status=499, err_type='agent_canceled')
        self.assertEqual(self.event('Stop', last_assistant_message='final'), {'systemMessage': (
            '会话统计｜用户输入 2 条｜助手消息 2 条（正式回复 2，进度 0）｜请求估算 3/4，距交接线还剩 1 次')})
        self.assertEqual(self.event('Stop', last_assistant_message='final'), {})
        self.route(5)
        result = self.event('Stop', last_assistant_message='final')
        self.assertEqual(set(result), {'decision', 'reason'})
        self.assertIn('SESSION_HANDOFF', result['reason'])
        self.steer.assert_not_called()

    def test_inline_footer_uses_shared_usage_at_stop_on_reminder_path(self):
        self.route(1)
        self.response(1)
        context = self.event('UserPromptSubmit', prompt='second')['hookSpecificOutput']['additionalContext']
        line = context.splitlines()[1]
        self.assertNotIn('还剩', line)
        self.write('event_msg', type='item_completed', thread_id='main',
                   item=dict(type='UserMessage', content=[dict(text='second')]))
        self.write('event_msg', type='item_completed', thread_id='main',
                   item=dict(type='AgentMessage', content=[dict(text='final')]))
        self.route(2, kind='collab_spawn')
        self.route(3)
        self.response(3)
        answer = 'final\n' + line
        self.assertEqual(self.event('Stop', last_assistant_message=answer),
                         {'systemMessage': '本次回复结束时｜请求估算 3/90，距交接线还剩 87 次'})
        self.assertEqual(self.event('Stop', last_assistant_message=answer), {})
        self.assertIn('last stop requests: 3 / 90 (estimate, 87 remaining)', self.command('handoff status'))
        self.steer.assert_not_called()

    def test_tool_footer_uses_the_same_shared_meter_as_handoff(self):
        self.command('pirten off')
        self.command('handoff config request 8 reserve-requests 4')
        self.response(1)
        self.route(1)
        self.route(2, kind='collab_spawn')
        self.route(3, kind='guardian')
        self.route(4, status=499, err_type='agent_canceled')
        result = self.event('PostToolUse')['hookSpecificOutput']['additionalContext']
        self.assertIn('累计请求估算 3/4', result)
        self.assertEqual(self.event('PostToolUse'), {})
        self.route(5)
        warning = self.event('PostToolUse')['hookSpecificOutput']['additionalContext']
        self.assertIn('已达交接触发点', warning)
        self.assertNotIn('会话统计', warning)

    def test_review_in_flight_is_retired_when_budget_promotes_stop_to_handoff(self):
        self.command('handoff config request 2 reserve-requests 1')
        self.assertEqual(self.event('Stop', last_assistant_message='initial'), {})
        self.steer.assert_called_once()
        self.route(1, kind='collab_spawn')
        result = self.event('Stop', stop_hook_active=True, last_assistant_message='review')
        self.assertIn('SESSION_HANDOFF', result['reason'])
        self.steer.assert_called_once()
        log = json.loads((self.root / 'pirten/main.json').read_text())
        self.assertEqual(log['status'], 'cancelled')
        self.assertNotIn('pending_prompt_hash', log)

    def test_shared_cutoff_preempts_child_assignment_and_preserves_task_progress(self):
        self.command('handoff config request 3 reserve-requests 1')
        self.command('pirten config block-subagents off')
        self.write('event_msg', type='item_completed', thread_id='main',
                   item=dict(type='UserMessage', content=[dict(text='second')]))
        queued = self.root / 'pirten' / 'child.json'
        queued.parent.mkdir(exist_ok=True)
        queued.write_text(json.dumps(dict(session_id='child', parent_id='main', attempts=[],
                                         agent='/root/worker', root_turn_id='turn', status='waiting', users=1)))
        self.response(1)
        self.assertIn('followup_task', self.event('Stop', last_assistant_message='original result')['reason'])
        self.route(2, kind='collab_spawn')
        result = self.event('Stop', stop_hook_active=True, last_assistant_message='internal review')
        self.assertIn('SESSION_HANDOFF', result['reason'])
        with journal('main', self.root) as memory:
            self.assertEqual(memory.meta['handoff_trigger'], 'request')
            self.assertEqual(memory.meta['handoff_material']['progress']['text'], 'original result')
        log = json.loads((self.root / 'pirten/main.json').read_text())
        self.assertEqual((log['status'], log['attempted']), ('cancelled', 1))
        self.steer.assert_not_called()

    def test_opted_in_child_yields_at_parent_budget_before_parent_stop(self):
        self.command('pirten config block-subagents off')
        self.command('pirten config subagents on')
        self.command('handoff config request 2 reserve-requests 1')
        child = self.root / 'child.jsonl'
        child.write_text('\n'.join(json.dumps(dict(type=k, payload=p)) for k, p in [
            ('session_meta', dict(id='child', parent_thread_id='main', agent_path='/root/worker')),
            ('event_msg', dict(type='task_started', turn_id='sub', root_turn_id='turn')),
            ('event_msg', dict(type='item_completed', thread_id='child',
                               item=dict(type='AgentMessage', content=[dict(text='result')]))),
        ]) + '\n')
        self.route(1, kind='collab_spawn')
        self.assertEqual(self.event('SubagentStop', agent_id='child', agent_transcript_path=str(child),
                                    turn_id='sub'), {})
        self.assertFalse((self.root / 'pirten/child.json').exists())
        self.assertFalse((self.root / 'sessions/child.sqlite3').exists())
        with journal('main', self.root) as memory:
            self.assertEqual(request_budget.estimate(memory.meta), 1)
        self.assertIn('SESSION_HANDOFF', self.event('Stop', last_assistant_message='done')['reason'])
        self.steer.assert_not_called()

    def test_budget_suppresses_reviews_even_when_handoff_is_off(self):
        self.command('handoff config request 2 reserve-requests 1')
        self.command('handoff off')
        self.route(1, kind='collab_spawn')
        self.assertEqual(self.event('Stop', last_assistant_message='done'), {})
        self.steer.assert_not_called()

    def test_rollout_alone_suppresses_parent_and_child_reviews_with_handoff_off(self):
        self.command('handoff config request 2 reserve-requests 1')
        self.command('handoff off')
        self.response(1)
        with patch.object(pirten, 'stop', return_value={}) as review:
            self.assertEqual(self.event('SubagentStop', agent_id='child', turn_id='sub'), {})
            self.command('handoff config request 3 reserve-requests 1')
            self.response(2)
            self.assertEqual(self.event('Stop', last_assistant_message='done'), {})
            review.assert_not_called()
        status = self.command('handoff status')
        self.assertIn('model requests: 2 / 2', status)
        self.assertIn('handoff: off', status)
        self.assertIn('state: idle', status)
