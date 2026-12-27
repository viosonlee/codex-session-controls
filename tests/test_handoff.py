import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from codex_session_controls.commands import execute_command
from codex_session_controls.handoff import START_MARKER
from codex_session_controls.hook import dispatch
from codex_session_controls.lifecycle import handle
from codex_session_controls.memory import journal
from codex_session_controls.state import HandoffPolicy, load_state, update_state


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.root = Path(self.temp.name)
        env = patch.dict(os.environ, CODEX_HOME=str(self.root), CODEX_SESSION_CONTROLS_HOME=str(self.root))
        env.start()
        self.addCleanup(env.stop)

    def tearDown(self):
        self.temp.cleanup()

    def policy(self, **changes):
        def change(state):
            values = {**state.handoff.__dict__, 'enabled': True, **changes}
            state.handoff = HandoffPolicy(**values)
        update_state('sid', change, self.root)

    def test_token_threshold_uses_reserve_and_only_requests_once(self):
        self.policy(token_threshold=100, reserve_tokens=10, turn_threshold=1000)
        with journal('sid', self.root) as memory:
            memory.meta.update(last_total_tokens=89, last_context_window=1000)
        self.assertEqual(handle({'hook_event_name': 'Stop', 'session_id': 'sid'}, self.root), {})
        with journal('sid', self.root) as memory:
            memory.meta['last_total_tokens'] = 90
        first = handle({'hook_event_name': 'Stop', 'session_id': 'sid', 'turn_id': 'a',
                        'last_assistant_message': 'normal'}, self.root)
        self.assertEqual(first['decision'], 'block')
        self.assertIn(START_MARKER, first['reason'])
        self.assertEqual(load_state('sid', self.root).handoff.token_threshold, 100)

        final = execute_command('sid', 'handoff show', self.root)
        self.assertEqual(handle({'hook_event_name': 'Stop', 'session_id': 'sid',
                                 'last_assistant_message': final}, self.root), {})
        with journal('sid', self.root) as memory:
            self.assertEqual(memory.meta['handoff_state'], 'delivered')
            self.assertEqual(memory.meta['handoff_attempts'], 1)
        self.assertTrue((self.root / 'handoffs' / 'sid.md').is_file())
        self.assertEqual(handle({'hook_event_name': 'Stop', 'session_id': 'sid',
                                 'last_assistant_message': 'again'}, self.root), {})

    def stop(self, turn, message=None, **kwargs):
        return handle(dict(hook_event_name='Stop', session_id='sid', turn_id=turn,
                           last_assistant_message=message or f'answer {turn}', **kwargs), self.root)

    def test_reset_before_first_handoff_counts_only_new_distinct_turns(self):
        self.policy(turn_threshold=4, reserve_turns=1)
        self.stop('old1')
        self.stop('old2')
        status = execute_command('sid', 'handoff reset', self.root)
        self.assertIn('epoch turns: 0 / 3 (exact)', status)
        self.assertIn('session turns: 2 (exact)', status)
        with journal('sid', self.root) as memory:
            self.assertEqual(memory.meta['turn_count'], 0)
            self.assertTrue(memory.meta['handoff_epoch_started_at'])
        self.assertEqual(self.stop('old2', 'late retry'), {})
        self.assertEqual(self.stop('new1'), {})
        self.assertEqual(self.stop('new1', 'retry'), {})
        self.assertEqual(self.stop('new2'), {})
        self.assertIn('epoch turns: 2 / 3', execute_command('sid', 'handoff status', self.root))
        self.assertEqual(self.stop('new3').get('decision'), 'block')
        with journal('sid', self.root) as memory:
            self.assertEqual(memory.turn_stats(), (5, 'exact'))
            self.assertEqual(memory.meta['handoff_turn_baseline'], 2)
            self.assertEqual(memory.meta['handoff_trigger'], 'turn')
            self.assertEqual(memory.meta['turn_count'], 3)
            self.assertEqual(memory.meta['handoff_material']['turn_count'], 3)

    def test_reset_after_delivery_clears_request_but_keeps_history(self):
        self.policy(turn_threshold=3, reserve_turns=1)
        self.stop('one')
        self.assertEqual(self.stop('two').get('decision'), 'block')
        final = execute_command('sid', 'handoff show', self.root)
        self.assertEqual(self.stop('two', final), {})
        with journal('sid', self.root) as memory:
            self.assertEqual(memory.meta['handoff_state'], 'delivered')
            snapshot = memory.meta['handoff_snapshot_id']
        status = execute_command('sid', 'handoff reset', self.root)
        self.assertIn('state: idle', status)
        self.assertIn('attempts: 0', status)
        self.assertIn('epoch turns: 0 / 2', status)
        with journal('sid', self.root) as memory:
            self.assertNotIn('handoff_material', memory.meta)
            self.assertNotIn('handoff_baseline_turn', memory.meta)
            self.assertIsNone(memory.meta['handoff_snapshot_id'])
            self.assertTrue(memory.restore(snapshot))
            self.assertTrue(memory.search('answer', 2))
        self.assertTrue((self.root / 'handoffs' / 'sid.md').is_file())
        self.assertEqual(self.stop('three'), {})
        self.assertIn('answer three', execute_command('sid', 'handoff show', self.root))
        self.assertEqual(self.stop('four').get('decision'), 'block')

    def test_repeated_reset_and_reenable_keep_latest_baseline(self):
        self.policy(turn_threshold=3, reserve_turns=1)
        self.stop('one')
        execute_command('sid', 'handoff reset', self.root)
        self.assertEqual(self.stop('two'), {})
        execute_command('sid', 'handoff off', self.root)
        execute_command('sid', 'handoff reset', self.root)
        status = execute_command('sid', 'handoff on', self.root)
        self.assertIn('baseline turn: 2', status)
        self.assertIn('epoch turns: 0 / 2', status)
        self.assertEqual(self.stop('three'), {})
        self.assertEqual(self.stop('four').get('decision'), 'block')

    def test_existing_baseline_without_epoch_timestamp_survives_stop(self):
        self.policy(turn_threshold=3, reserve_turns=1)
        with journal('sid', self.root) as memory:
            memory.mark_turn_completed('old')
            memory.meta.update(handoff_epoch=1, handoff_turn_baseline=1)
        self.assertEqual(self.stop('new'), {})
        self.assertEqual(self.stop('new', 'retry'), {})
        self.assertEqual(self.stop('last').get('decision'), 'block')
        with journal('sid', self.root) as memory:
            self.assertEqual(memory.meta['handoff_turn_baseline'], 1)

    def test_reset_syncs_pending_rollout_before_capturing_baseline(self):
        self.policy(turn_threshold=3, reserve_turns=1)
        log = self.root / 'rollout.jsonl'
        def complete(turn):
            with log.open('a') as stream:
                print(json.dumps({'type': 'event_msg', 'payload': {
                    'type': 'task_complete', 'turn_id': turn}}), file=stream)
        complete('old1')
        complete('old2')
        result = dispatch(dict(hook_event_name='UserPromptSubmit', session_id='sid',
                               prompt=':cs handoff reset', transcript_path=str(log)))
        self.assertEqual(result.get('decision'), 'block')
        self.assertIn('baseline turn: 2', result['reason'])
        complete('late')
        # A CLI reset has no hook path, but can reuse the saved cursor.
        self.assertIn('baseline turn: 3', execute_command('sid', 'handoff reset', self.root))
        self.assertEqual(self.stop('new', transcript_path=str(log)), {})
        self.assertEqual(self.stop('last', transcript_path=str(log)).get('decision'), 'block')

    def test_reset_keeps_token_guard_until_usage_drops(self):
        self.policy(token_threshold=100, reserve_tokens=10)
        with journal('sid', self.root) as memory:
            memory.meta['last_total_tokens'] = 90
        self.assertEqual(self.stop('first').get('decision'), 'block')
        execute_command('sid', 'handoff reset', self.root)
        self.assertEqual(self.stop('still-high'), {})
        with journal('sid', self.root) as memory:
            memory.meta['last_total_tokens'] = 89
        self.assertEqual(self.stop('below'), {})
        with journal('sid', self.root) as memory:
            memory.meta['last_total_tokens'] = 90
        self.assertEqual(self.stop('high-again').get('decision'), 'block')
        with journal('sid', self.root) as memory:
            self.assertEqual(memory.meta['handoff_trigger'], 'token')

    def test_reset_uses_unique_rollout_and_reports_fallback_quality(self):
        log = self.root / 'sessions' / 'rollout-2026-sid.jsonl'
        log.parent.mkdir()
        log.write_text(json.dumps({'type': 'event_msg', 'payload': {
            'type': 'agent_message', 'message': 'legacy reply'}}) + '\n')
        status = execute_command('sid', 'handoff reset', self.root)
        self.assertIn('epoch turns: 0 / 99 (fallback)', status)
        self.assertIn('session turns: 1 (fallback)', status)
        with journal('sid', self.root) as memory:
            self.assertEqual(memory.meta['turn_count_quality'], 'fallback')

    def test_reset_respects_paused_recording(self):
        self.policy(turn_threshold=3, reserve_turns=1)
        self.stop('old')
        execute_command('sid', 'off', self.root)
        log = self.root / 'rollout.jsonl'
        log.write_text(json.dumps({'type': 'event_msg', 'payload': {
            'type': 'agent_message', 'turn_id': 'paused', 'message': 'paused reply'}}) + '\n')
        status = execute_command('sid', 'handoff reset', self.root, transcript_path=str(log))
        self.assertIn('baseline turn: 1', status)
        self.assertNotIn('paused reply', execute_command('sid', 'memory list', self.root))

    def test_turn_id_deduplicates_retries_and_99_turns_triggers(self):
        self.policy(token_threshold=1000000, turn_threshold=100, reserve_turns=1)
        for turn in ('a', 'b'):
            with journal('sid', self.root) as memory:
                memory.add('user', f'prompt {turn}', turn)
                memory.add('assistant', f'answer {turn}', turn)
                memory.add('assistant', f'retry {turn}', turn)
        with journal('sid', self.root) as memory:
            self.assertEqual(memory.turn_stats()[0], 2)
        for index in range(97):
            with journal('sid', self.root) as memory:
                turn = f't{index}'
                memory.add('user', f'prompt {turn}', turn)
                memory.add('assistant', f'answer {turn}', turn)
        result = handle({'hook_event_name': 'Stop', 'session_id': 'sid',
                         'last_assistant_message': 'final', 'turn_id': 'last'}, self.root)
        self.assertEqual(result['decision'], 'block')
        self.assertIn('turn', result['reason'])

    def test_missing_marker_is_manual_and_show_recovers(self):
        self.policy(token_threshold=10, reserve_tokens=1, turn_threshold=1000)
        with journal('sid', self.root) as memory:
            memory.meta.update(last_total_tokens=9, last_context_window=100)
            memory.add('user', 'implement handoff', 'turn-1')
        handle({'hook_event_name': 'Stop', 'session_id': 'sid', 'last_assistant_message': 'normal'}, self.root)
        result = handle({'hook_event_name': 'Stop', 'session_id': 'sid',
                         'last_assistant_message': 'missing markers'}, self.root)
        self.assertIn('systemMessage', result)
        with journal('sid', self.root) as memory:
            self.assertEqual(memory.meta['handoff_state'], 'manual_required')
        shown = execute_command('sid', 'handoff show', self.root)
        self.assertIn(START_MARKER, shown)
        self.assertIn('implement handoff', shown)

    def test_missing_assistant_output_is_manual_required(self):
        self.policy(token_threshold=10, reserve_tokens=1, turn_threshold=1000)
        with journal('sid', self.root) as memory:
            memory.meta.update(last_total_tokens=9, last_context_window=100)
        first = handle({'hook_event_name': 'Stop', 'session_id': 'sid',
                        'last_assistant_message': 'normal'}, self.root)
        self.assertEqual(first['decision'], 'block')
        result = handle({'hook_event_name': 'Stop', 'session_id': 'sid'}, self.root)
        self.assertIn('systemMessage', result)
        with journal('sid', self.root) as memory:
            self.assertEqual(memory.meta['handoff_state'], 'manual_required')

    def test_requested_handoff_blocks_normal_prompt_even_when_memory_is_paused(self):
        self.policy(token_threshold=10, reserve_tokens=1, turn_threshold=1000)
        with journal('sid', self.root) as memory:
            memory.meta.update(last_total_tokens=9, last_context_window=100)
        update = handle({'hook_event_name': 'Stop', 'session_id': 'sid'}, self.root)
        self.assertEqual(update['decision'], 'block')
        execute_command('sid', 'off', self.root)
        result = handle({'hook_event_name': 'UserPromptSubmit', 'session_id': 'sid',
                         'prompt': 'continue business work'}, self.root)
        self.assertIn('additionalContext', result['hookSpecificOutput'])
        self.assertIn('SESSION_HANDOFF', result['hookSpecificOutput']['additionalContext'])

    def test_commands_and_old_schema_migrate(self):
        status = execute_command('sid', 'handoff status', self.root)
        self.assertIn('token threshold: 250000', status)
        self.assertIn('state: idle', status)
        self.assertIn('state: armed', execute_command('sid', 'handoff now', self.root))
        self.assertIn('state: idle', execute_command('sid', 'handoff reset', self.root))
        path = self.root / 'sessions' / 'legacy.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({'schema': 1, 'recall': False}))
        self.assertEqual(load_state('legacy', self.root).schema, 4)

    def test_manual_now_overrides_disabled_automatic_policy(self):
        self.assertIn('handoff: off', execute_command('sid', 'handoff off', self.root))
        execute_command('sid', 'handoff now', self.root)
        result = handle({'hook_event_name': 'Stop', 'session_id': 'sid',
                         'last_assistant_message': 'normal'}, self.root)
        self.assertEqual(result.get('decision'), 'block')

    def test_active_stop_hook_keeps_a_recoverable_snapshot(self):
        self.policy(token_threshold=10, reserve_tokens=1, turn_threshold=1000)
        with journal('sid', self.root) as memory:
            memory.meta.update(last_total_tokens=9, last_context_window=100)
            memory.add('user', 'recover this work', 'turn-1')
        result = handle({'hook_event_name': 'Stop', 'session_id': 'sid',
                         'last_assistant_message': 'normal',
                         'stop_hook_active': True}, self.root)
        self.assertIn('systemMessage', result)
        shown = execute_command('sid', 'handoff show', self.root)
        self.assertIn('recover this work', shown)


if __name__ == '__main__':
    unittest.main()
