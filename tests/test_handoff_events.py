"""Exercise handoff boundaries using only temporary journals and synthetic events."""
from contextlib import redirect_stdout
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from codex_session_controls.cli import main
from codex_session_controls.commands import CommandError, execute_command
from codex_session_controls.handoff import handoff_path, is_handoff_output
from codex_session_controls.hook import dispatch
from codex_session_controls.install import install, registered, uninstall
from codex_session_controls.memory import journal
from codex_session_controls.transcript import sync


class HandoffEventTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        env = patch.dict(os.environ, CODEX_HOME=temp.name, CODEX_SESSION_CONTROLS_HOME=temp.name)
        env.start()
        self.addCleanup(env.stop)
        self.log = self.root / 'synthetic.jsonl'
        self.draft = self.root / 'handoffs' / 'drafts' / 'sid.md'
        self.command('handoff on')
        self.event('UserPromptSubmit', prompt='implement export')

    def command(self, line):
        return execute_command('sid', line, self.root)

    def event(self, name, **kwargs):
        return dispatch(dict(hook_event_name=name, session_id='sid', cwd=str(self.root),
                             transcript_path=str(self.log), turn_id=kwargs.pop('turn_id', 't'), **kwargs))

    def assert_usage_update(self, usage):
        result = self.event('PostToolUse')
        self.assertEqual(set(result), {'hookSpecificOutput'})
        extra = result['hookSpecificOutput']
        self.assertEqual(extra['hookEventName'], 'PostToolUse')
        self.assertIn('累计请求估算 ' + usage, extra['additionalContext'])
        self.assertNotIn('已达交接触发点', extra['additionalContext'])

    def assert_token_warning(self, peak, **kwargs):
        result = self.event('PostToolUse', **kwargs)
        self.assertEqual(set(result), {'hookSpecificOutput'})
        extra = result['hookSpecificOutput']
        self.assertEqual(extra['hookEventName'], 'PostToolUse')
        warning = extra['additionalContext']
        self.assertIn(f'{peak} Token', warning)
        self.assertIn('停止发起新的工具调用', warning)
        self.assertNotIn('会话统计', warning)
        return warning

    def usage(self, *values, window=380000):
        with self.log.open('a') as stream:
            for value in values:
                info = dict(model_context_window=window, last_token_usage=dict(total_tokens=value))
                print(json.dumps(dict(type='event_msg', payload=dict(type='token_count', info=info))), file=stream)

    def meta(self):
        with journal('sid', self.root) as memory:
            return memory.meta.copy()

    def write(self, kind, **payload):
        with self.log.open('a') as stream:
            print(json.dumps(dict(type=kind, payload=payload)), file=stream)

    def record(self, total, response_id, thread='sid'):
        self.write('token_usage_record', thread_id=thread, response_id=response_id, turn_id='t',
                   thread_token_usage=dict(total_tokens=total), usage=dict(total_tokens=1000))

    def sample(self, total, used=1000, **payload):
        info = dict(total_token_usage=dict(total_tokens=total), last_token_usage=dict(total_tokens=used))
        self.write('event_msg', type='token_count', info=info, **payload)

    def response(self, number, thread='sid'):
        # Codex writes a usage record and a separate token_count for one response.
        self.record(number * 1000, f'resp_{number}', thread)
        self.sample(number * 1000)

    def seed_old_meter(self, **meta):
        with journal('sid', self.root) as memory:
            memory.db.execute('CREATE TABLE handoff_responses (digest BLOB PRIMARY KEY) WITHOUT ROWID')
            memory.db.execute('INSERT INTO handoff_responses VALUES (?)', (sha256(b'response:resp_1').digest(),))
            memory.meta.update(request_metered=True, request_source='token_usage_record', model_requests=1, **meta)

    def test_mixed_usage_keeps_unpaired_totals_after_response_ids(self):
        self.command('handoff config request 3 reserve-requests 1')
        self.response(1)
        for n in range(2, 11):
            self.sample(n * 1000)
        self.assertIn('hookSpecificOutput', self.event('PostToolUse'))
        self.assert_draft()
        self.assertEqual(self.meta()['model_requests'], 10)
        self.record(3000, 'late')
        self.assertEqual(self.event('PostToolUse'), {})
        self.assertIn('model requests: 10 / 2', self.command('handoff status'))
        self.assertEqual(self.event('Stop', last_assistant_message='done')['decision'], 'block')
        self.assertEqual(self.meta()['handoff_trigger'], 'request')

    def test_parent_response_does_not_disable_seven_local_totals(self):
        self.command('handoff config request 3 reserve-requests 1')
        self.response(1, thread='parent')
        for n in range(2, 9):
            self.sample(n * 1000)
        self.assertIn('hookSpecificOutput', self.event('PostToolUse'))
        self.assertEqual(self.meta()['model_requests'], 7)
        self.assertEqual(self.meta()['request_source'], 'token_count')
        self.assert_draft()

    def test_parent_echo_does_not_disable_local_totals_or_latch_parent_peak(self):
        self.command('handoff config request 3 reserve-requests 1')
        self.record(300000, 'parent-id', 'parent')
        self.event('PostToolUse')
        self.sample(300000, used=245000)
        self.sample(1000)
        self.assert_usage_update('1/2')
        self.assertIn('model requests: 1 / 2', self.command('handoff status'))
        self.assertFalse(self.draft.exists())
        self.sample(2000)
        self.assertIn('hookSpecificOutput', self.event('PostToolUse'))
        self.assertEqual(self.event('Stop', last_assistant_message='done')['decision'], 'block')
        self.assertEqual(self.meta()['handoff_trigger'], 'request')

    def test_parent_sample_before_record_and_labelled_foreign_sample_are_excluded(self):
        self.command('handoff config request 2 reserve-requests 1')
        self.sample(1000, used=245000)
        self.record(1000, 'parent-id', 'parent')
        self.sample(2000, thread_id='parent')
        self.assertEqual(self.event('PostToolUse'), {})
        self.assertFalse(self.draft.exists())
        self.response(1)
        self.assertIn('hookSpecificOutput', self.event('PostToolUse'))
        self.assertEqual(self.meta()['model_requests'], 1)

    def test_old_response_digests_upgrade_without_replaying_messages_or_peaks(self):
        self.command('handoff off')
        self.command('off')
        self.write('event_msg', type='user_message', message='paused prompt')
        self.response(1)
        self.sample(2000, used=245000)
        self.usage(40000)
        self.event('Stop')
        self.seed_old_meter()
        self.assertIn('model requests: 2 / 90', self.command('handoff on'))
        self.command('on')
        self.record(1000, None)
        self.response(3)
        self.assertEqual(self.event('Stop', turn_id='next'), {})
        self.assertIn('model requests: 3 / 90', self.command('handoff status'))
        self.assertNotIn('paused prompt', self.command('memory list'))

    def test_meter_upgrade_keeps_reset_boundary_when_recovering_missed_totals(self):
        self.command('handoff off')
        self.command('handoff config request 3 reserve-requests 1')
        self.response(1)
        self.sample(2000)
        self.event('Stop', last_assistant_message='previous cycle')
        self.seed_old_meter(request_reset_at=1)
        self.assertIn('model requests: 2 / 2', self.command('handoff on'))
        self.assertEqual(self.event('PostToolUse', turn_id='new'), {})
        self.sample(3000)
        self.assertIn('hookSpecificOutput', self.event('PostToolUse', turn_id='new'))

    def test_live_hook_upgrade_from_two_column_links_keeps_the_counter(self):
        self.command('handoff off')
        self.response(1)
        self.event('Stop')
        self.seed_old_meter()
        with journal('sid', self.root) as memory:
            memory.meta['request_metered'] = 2
            memory.db.execute('''CREATE TABLE handoff_usage_links (
                total BLOB, response BLOB, PRIMARY KEY(total, response)) WITHOUT ROWID''')
            memory.db.execute('INSERT INTO handoff_usage_links VALUES (?, ?)',
                              (sha256(b'total:1000').digest(), sha256(b'response:resp_1').digest()))
        self.response(2)
        self.assertIn('model requests: 2 / 90', self.command('handoff on'))
        self.record(1000, None)
        self.response(3)
        self.assert_usage_update('3/90')
        self.assertEqual(self.meta()['model_requests'], 3)

    def test_id_only_and_distinct_ids_with_equal_totals_survive_replay(self):
        self.write('token_usage_record', thread_id='sid', response_id='first')
        self.write('token_usage_record', thread_id='sid', response_id='first')
        self.record(1000, 'first')
        self.record(1000, 'second')
        self.sample(1000)
        self.record(1000, None)
        self.event('PostToolUse')
        self.assertEqual(self.event('Stop'), {})
        self.assertEqual(self.meta()['model_requests'], 2)

    def test_reused_response_id_counts_new_totals_once_across_both_cursors(self):
        self.command('handoff config request 3 reserve-requests 1')
        for n in range(1, 6):
            self.record(n * 1000, 'reused')
            self.sample(n * 1000)
        self.assertIn('hookSpecificOutput', self.event('PostToolUse'))
        self.assertEqual(self.meta()['model_requests'], 5)
        self.sample(2000)
        self.record(1000, 'reused')
        self.assertEqual(self.event('Stop', last_assistant_message='done')['decision'], 'block')
        self.assertEqual(self.meta()['model_requests'], 5)

    def test_reused_response_id_without_echo_also_counts_distinct_totals(self):
        self.record(1000, 'reused')
        self.record(1000, 'reused')
        self.event('PostToolUse')
        self.record(2000, 'reused')
        self.event('PostToolUse')
        self.assertEqual(self.meta()['model_requests'], 2)

    def test_identified_response_replayed_without_id_never_arms_a_handoff(self):
        self.command('handoff config request 3 reserve-requests 1')
        self.response(1)
        self.assert_usage_update('1/2')
        self.write('token_usage_record', thread_id='sid', thread_token_usage=dict(total_tokens=1000))
        self.assertEqual(self.event('PostToolUse'), {})
        self.assertEqual(self.meta()['model_requests'], 1)
        self.assertFalse(self.draft.exists())
        self.assertEqual(self.event('Stop', last_assistant_message='done'), {})

    def test_no_id_replay_does_not_recount_a_total_upgraded_to_an_id(self):
        self.command('handoff config request 3 reserve-requests 1')
        self.record(1000, None)
        self.record(1000, 'identified')
        self.assert_usage_update('1/2')
        self.record(1000, None)
        self.assertEqual(self.event('PostToolUse'), {})
        replacement = self.root / 'replacement'
        replacement.write_bytes(self.log.read_bytes())
        replacement.replace(self.log)
        self.assertEqual(self.event('Stop', last_assistant_message='done'), {})
        self.assertEqual(self.meta()['model_requests'], 1)
        self.record(2000, None)
        self.assertIn('hookSpecificOutput', self.event('PostToolUse', turn_id='next'))

    def test_raising_request_cutoff_leaves_next_token_crossing_protected(self):
        self.command('handoff config request 2 reserve-requests 1')
        self.response(1)
        self.assertIn('hookSpecificOutput', self.event('PostToolUse'))
        before = self.assert_draft()
        self.command('handoff config request 100 reserve-requests 10')
        self.write('event_msg', type='user_message', turn_id='t', message='new task after raising cutoff')
        self.usage(238000)
        self.assert_token_warning(238000)
        self.assertEqual(self.meta()['handoff_pending_tokens'], 238000)
        self.assertNotEqual(before, self.assert_draft('new task after raising cutoff'))
        self.assertEqual(self.event('Stop', last_assistant_message='done')['decision'], 'block')
        self.assertEqual(self.meta()['handoff_trigger'], 'token')

    def test_restoring_request_cutoff_refreshes_once_with_latest_work(self):
        self.command('handoff config request 2 reserve-requests 1')
        self.response(1)
        self.assertIn('hookSpecificOutput', self.event('PostToolUse'))
        self.command('handoff config request 5')
        self.write('event_msg', type='agent_message', message='new work')
        self.assert_usage_update('1/4')
        self.command('handoff config request 2')
        self.assertIn('hookSpecificOutput', self.event('PostToolUse'))
        self.assert_draft('new work')
        self.command('handoff config attempts 2')
        self.assertEqual(self.event('PostToolUse'), {})

    def test_armed_handoff_preserves_request_checkpoint_and_manual_trigger(self):
        self.command('handoff config request 2 reserve-requests 1')
        self.command('handoff now')
        self.response(1)
        self.assertIn('hookSpecificOutput', self.event('PostToolUse'))
        self.assert_draft()
        self.assertEqual(self.event('PostToolUse'), {})
        self.assertEqual(self.meta()['handoff_state'], 'armed')
        self.assertEqual(self.meta()['handoff_attempts'], 0)
        self.assertEqual(self.event('Stop', last_assistant_message='latest work')['decision'], 'block')
        self.assert_draft('latest work')
        self.assertEqual(self.meta()['handoff_trigger'], 'manual')
        self.assertEqual(self.meta()['handoff_attempts'], 1)

    def test_armed_handoff_refreshes_at_stop_without_a_tool(self):
        self.command('handoff config request 2 reserve-requests 1')
        self.command('handoff now')
        self.response(1)
        self.assertEqual(self.event('Stop', last_assistant_message='manual progress')['decision'], 'block')
        self.assert_draft('manual progress')
        self.assertEqual(self.meta()['handoff_trigger'], 'manual')

    def test_arming_after_warning_keeps_draft_and_does_not_repeat_notice(self):
        self.command('handoff config request 2 reserve-requests 1')
        self.response(1)
        self.assertIn('hookSpecificOutput', self.event('PostToolUse'))
        self.command('handoff now')
        self.assert_draft()
        self.assertEqual(self.event('PostToolUse'), {})
        self.assertEqual(self.event('Stop', last_assistant_message='manual work')['decision'], 'block')
        self.assert_draft('manual work')

    def test_manual_request_with_auto_off_protects_only_the_queued_handoff(self):
        self.command('handoff off')
        self.command('handoff config request 2 reserve-requests 1')
        self.command('handoff now')
        self.response(1)
        self.assertIn('hookSpecificOutput', self.event('PostToolUse'))
        self.assert_draft()
        self.assertIn('handoff: off', self.command('handoff status'))
        self.assertEqual(self.event('Stop', last_assistant_message='queued work')['decision'], 'block')
        self.assert_draft('queued work')
        self.assertEqual(self.meta()['handoff_trigger'], 'manual')

    def test_armed_handoff_saves_on_token_crossing(self):
        self.command('handoff now')
        self.usage(245000, 40000)
        self.assert_token_warning(245000)
        self.assert_draft()
        self.assertEqual(self.meta()['handoff_state'], 'armed')
        self.assertEqual(self.event('Stop', last_assistant_message='manual work')['decision'], 'block')
        self.assertEqual(self.meta()['handoff_trigger'], 'manual')

    def test_deleted_request_draft_is_restored_without_another_notice(self):
        self.command('handoff config request 2 reserve-requests 1')
        self.response(1)
        self.assertIn('hookSpecificOutput', self.event('PostToolUse'))
        self.draft.unlink()
        self.response(2)
        self.write('event_msg', type='agent_message', message='recovered password=secret_value')
        self.assertEqual(self.event('PostToolUse'), {})
        self.assertEqual(self.meta()['model_requests'], 2)
        self.assertNotIn('secret_value', self.assert_draft('recovered'))
        self.assertEqual(self.meta()['handoff_attempts'], 0)
        with patch('codex_session_controls.lifecycle.sync', wraps=sync) as full_sync:
            self.assertEqual(self.event('PostToolUse'), {})
            full_sync.assert_not_called()

    def test_deleted_token_draft_is_restored_while_peak_is_pending(self):
        self.usage(245000)
        self.event('PostToolUse')
        self.draft.unlink()
        self.usage(40000)
        self.assertEqual(self.event('PostToolUse'), {})
        self.assert_draft()
        self.assertEqual(self.meta()['handoff_pending_tokens'], 245000)

    def test_compact_restart_recreates_missing_precompact_draft(self):
        self.event('PreCompact')
        self.draft.unlink()
        self.assertNotIn(str(self.draft), self.command('handoff status'))
        self.event('SessionStart', source='compact')
        self.assert_draft()

    def test_long_turn_request_guard_warns_and_saves_before_stop(self):
        for n in range(1, 90):
            self.response(n)
        self.assert_usage_update('89/90')
        self.response(10)  # duplicate response
        self.response(90, thread='parent')
        self.assertEqual(self.event('PostToolUse'), {})
        self.assertIn('model requests: 89 / 90', self.command('handoff status'))
        self.assertFalse(self.draft.exists())
        self.response(90)
        result = self.event('PostToolUse', tool_response='private tool output')
        self.assertNotIn('decision', result)
        self.assertEqual(result['hookSpecificOutput']['hookEventName'], 'PostToolUse')
        self.assertIn('90', result['hookSpecificOutput']['additionalContext'])
        self.assertNotIn('private tool output', str(result) + self.assert_draft())
        self.assertIn('epoch turns: 0 / 89', self.command('handoff status'))
        self.assertEqual(self.meta()['handoff_attempts'], 0)
        self.assertEqual(self.event('PostToolUse'), {})
        self.assertEqual(self.event('Stop', last_assistant_message='latest result')['decision'], 'block')
        self.assertEqual(self.meta()['handoff_trigger'], 'request')
        reply = self.command('handoff show')
        self.assertIn('latest result', reply)
        self.assertEqual(self.event('Stop', last_assistant_message=reply, stop_hook_active=True), {})
        self.assertEqual(self.meta()['handoff_state'], 'delivered')
        self.assertEqual(self.event('PostToolUse'), {})

    def test_request_guard_config_and_stop_without_tool_hook(self):
        self.command('handoff config request 4 reserve-requests 2')
        for invalid in ('request 2', 'reserve-requests 4', 'request 0', 'reserve-requests -1'):
            with self.assertRaises(CommandError):
                self.command('handoff config ' + invalid)
        self.response(1)
        self.assertEqual(self.event('Stop', last_assistant_message='first'), {})
        self.response(2)
        self.assertEqual(self.event('Stop', turn_id='next', last_assistant_message='second')['decision'], 'block')
        self.assert_draft('second')
        status = self.command('handoff status')
        self.assertIn('requests remaining: 0', status)
        self.assertIn('trigger: request', status)

    def test_request_draft_links_recent_pairs_before_first_reply(self):
        self.command('handoff config request 2 reserve-requests 1')
        with self.log.open('a') as stream:
            def write(**payload):
                print(json.dumps(dict(type='response_item', payload=dict(turn_id='t', **payload))), file=stream)
            write(type='user_message', message='implement export')
            for n in range(4):
                write(type='function_call', name='exec_command', call_id=str(n), arguments='private arguments')
                write(type='function_call_output', call_id=str(n), output='private tool result')
            write(type='function_call', name='exec_command', call_id='pending', arguments='private arguments')
        self.response(1)
        self.event('PostToolUse')
        draft = self.assert_draft()
        self.assertIn('sid#4` `sid#5` `sid#6` `sid#7` `sid#8` `sid#9', draft)
        for omitted in ('sid#2', 'sid#3', 'sid#10', 'private arguments', 'private tool result'):
            self.assertNotIn(omitted, draft)
        self.assertEqual(self.command('handoff show'), draft.strip())

    def test_request_guard_legacy_totals_replay_and_compaction(self):
        self.command('handoff config request 3 reserve-requests 1')
        self.sample(20, used=20)
        self.sample(20, used=20)
        self.event('PreCompact')
        self.event('SessionStart', source='compact')
        replacement = self.root / 'replacement'
        replacement.write_bytes(self.log.read_bytes())
        replacement.replace(self.log)
        self.assert_usage_update('1/2')
        self.assertIn('model requests: 1 / 2', self.command('handoff status'))
        self.sample(40, used=20)
        self.assertIn('hookSpecificOutput', self.event('PostToolUse'))
        self.assertEqual(self.event('Stop', last_assistant_message='done')['decision'], 'block')

    def test_request_guard_late_enable_and_recording_pause(self):
        self.command('handoff off')
        self.command('handoff config request 3 reserve-requests 1')
        self.response(1)
        self.event('Stop', last_assistant_message='previous work')
        self.command('off')
        self.response(2)
        self.assertEqual(self.event('PostToolUse'), {})
        self.assertFalse(self.draft.exists())
        self.command('handoff on')
        self.assertIn('hookSpecificOutput', self.event('PostToolUse', turn_id='next'))
        self.assert_draft('previous work')
        self.assertIn('model requests: 2 / 2', self.command('handoff status'))
        self.command('handoff off')
        self.assertEqual(self.event('Stop', turn_id='next'), {})

    def test_request_reset_observes_unseen_responses_and_waits_for_new_work(self):
        self.command('handoff config request 3 reserve-requests 1')
        self.response(1)
        self.event('PostToolUse')
        self.response(2)
        status = execute_command('sid', 'handoff reset', self.root, transcript_path=str(self.log))
        self.assertIn('model requests: 2 / 2', status)
        self.assertEqual(self.event('PostToolUse', turn_id='new'), {})
        self.event('UserPromptSubmit', turn_id='new', prompt='work after reset')
        self.response(3)
        self.assertIn('hookSpecificOutput', self.event('PostToolUse', turn_id='new'))
        self.assertNotIn('implement export', self.assert_draft('work after reset'))

    def test_request_guard_reversed_pair_replay_and_partial_line(self):
        self.command('handoff config request 3 reserve-requests 1')
        self.response(1)
        usage, sample = self.log.read_bytes().splitlines(keepends=True)
        self.log.write_bytes(sample + usage[:-1])
        self.assert_usage_update('1/2')
        with self.log.open('ab') as f:
            f.write(b'\n')
        self.assertEqual(self.event('PostToolUse'), {})
        self.assertEqual(self.event('Stop', last_assistant_message='first'), {})
        self.assertIn('model requests: 1 / 2', self.command('handoff status'))
        self.response(2)
        self.assertIn('hookSpecificOutput', self.event('PostToolUse', turn_id='next'))

    def test_request_guard_ignores_parent_usage_and_its_token_echo(self):
        self.command('handoff config request 2 reserve-requests 1')
        self.response(1, thread='parent')
        self.assertEqual(self.event('PostToolUse'), {})
        self.assertFalse(self.draft.exists())
        self.response(1)
        self.assertIn('hookSpecificOutput', self.event('PostToolUse'))
        self.assertIn('model requests: 1 / 1', self.command('handoff status'))

    def test_request_crossing_after_token_draft_retries_failed_save_once_notified(self):
        self.command('handoff config request 2 reserve-requests 1')
        self.usage(245000)
        self.event('PostToolUse')
        self.assert_draft()
        self.response(1)
        with patch('codex_session_controls.lifecycle.save_handoff_draft', side_effect=OSError('private')):
            self.assertIn('hookSpecificOutput', self.event('PostToolUse'))
        self.assertIn('draft_save_failed', self.command('handoff status'))
        self.assertEqual(self.event('PostToolUse'), {})
        self.assertNotIn('draft_save_failed', self.command('handoff status'))
        self.assertEqual(self.event('Stop', last_assistant_message='done')['decision'], 'block')
        self.assertEqual(self.meta()['handoff_trigger'], 'token_and_request')

    def assert_draft(self, text='implement export'):
        body = self.draft.read_text()
        self.assertIn(text, body)
        self.assertTrue(is_handoff_output(body))
        self.assertEqual(self.draft.stat().st_mode & 0o777, 0o600)
        self.assertIn(str(self.draft), self.command('handoff status'))
        self.assertFalse(handoff_path(self.root, 'sid').exists())
        return body

    def test_compaction_preserves_crossing_until_stop_then_delivers_once(self):
        self.usage(245000)
        self.assertNotIn('decision', self.event('PreCompact'))
        self.assert_draft()
        self.assertEqual(self.meta()['handoff_attempts'], 0)
        self.event('SessionStart', source='compact')
        self.assertIsNone(self.meta()['last_total_tokens'])
        self.usage(40000)
        result = self.event('Stop', last_assistant_message='new progress after compaction')
        self.assertEqual(result.get('decision'), 'block')
        self.assertIn('new progress after compaction', result['reason'])
        self.assertEqual(self.meta()['handoff_trigger'], 'token')
        reply = self.command('handoff show')
        self.assertEqual(self.event('Stop', stop_hook_active=True, last_assistant_message=reply), {})
        self.assertEqual(self.meta()['handoff_state'], 'delivered')
        final = handoff_path(self.root, 'sid').read_bytes()
        draft = self.draft.read_bytes()
        for event in ('PostToolUse', 'PreCompact', 'Interrupt', 'SessionEnd', 'Stop'):
            self.assertNotIn('decision', self.event(event))
        self.assertEqual(handoff_path(self.root, 'sid').read_bytes(), final)
        self.assertEqual(self.draft.read_bytes(), draft)
        self.assertEqual(self.meta()['handoff_attempts'], 1)

    def test_in_batch_peak_uses_window_at_each_sample(self):
        self.usage(87999, 88000, 40000, window=100000)
        self.usage(50000)
        result = self.event('Stop', last_assistant_message='done')
        self.assertEqual(result.get('decision'), 'block')
        self.assertEqual(self.meta()['last_total_tokens'], 50000)
        self.assertEqual(self.meta()['handoff_trigger'], 'token')

    def test_cli_sync_before_stop_keeps_pending_crossing(self):
        self.usage(245000, 40000)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main(['sync', 'sid', '--transcript', str(self.log)]), 0)
        self.assertEqual(self.meta()['handoff_pending_tokens'], 245000)
        self.assertEqual(self.event('Stop', last_assistant_message='done').get('decision'), 'block')

    def test_long_tool_turn_saves_once_and_does_not_consume_attempts(self):
        self.usage(237999)
        self.assertEqual(self.event('PostToolUse'), {})
        self.assertFalse(self.draft.exists())
        self.usage(238000)
        warning = self.assert_token_warning(238000, tool_response='untrusted tool response')
        self.assertNotIn('untrusted tool response', warning)
        body = self.assert_draft()
        self.assertNotIn('untrusted tool response', body)
        stamp = self.draft.stat().st_mtime_ns
        self.assertIn('pending tokens: 238000', self.command('handoff status'))
        self.usage(40000)
        self.assertEqual(self.event('PostToolUse'), {})
        self.assertEqual(self.draft.stat().st_mtime_ns, stamp)
        self.assertEqual(self.meta()['handoff_attempts'], 0)
        self.assertEqual(self.event('Stop', last_assistant_message='done').get('decision'), 'block')
        self.assert_draft('done')

    def test_token_warning_survives_existing_compaction_draft_and_resets_with_cycle(self):
        self.usage(238125)
        self.event('PreCompact')
        self.assert_draft()
        self.event('SessionStart', source='compact')
        self.usage(40000)
        self.assert_token_warning(238125)
        self.assertEqual(self.event('PostToolUse'), {})
        self.command('handoff reset')
        self.event('UserPromptSubmit', turn_id='next', prompt='second task')
        self.usage(245000)
        self.assert_token_warning(245000, turn_id='next')

    def test_both_limits_warn_once_even_if_draft_needs_retry(self):
        self.command('handoff config request 2 reserve-requests 1')
        self.response(1)
        self.usage(238125)
        with patch('codex_session_controls.lifecycle.save_handoff_draft', side_effect=OSError('private')):
            warning = self.assert_token_warning(238125)
        self.assertIn('1 次模型请求', warning)
        self.assertNotIn('private', warning)
        self.assertFalse(self.draft.exists())
        self.assertEqual(self.event('PostToolUse'), {})
        self.assert_draft()
        self.assertEqual(self.event('Stop', last_assistant_message='done')['decision'], 'block')
        self.assertEqual(self.meta()['handoff_trigger'], 'token_and_request')

    def test_tool_usage_check_leaves_history_cursor_and_does_not_replay_samples(self):
        self.usage(245000)
        self.event('PreCompact')
        self.command('handoff reset')
        self.event('UserPromptSubmit', turn_id='next', prompt='next task')
        boundary = self.meta()['cursor']['offset']
        with self.log.open('a') as stream:
            print(json.dumps(dict(type='event_msg', payload=dict(type='user_message', turn_id='next',
                                                              message='late user record'))), file=stream)
        self.usage(245000, 40000)
        with patch('codex_session_controls.lifecycle.sync', wraps=sync) as full_sync:
            self.event('PostToolUse', turn_id='next')
            self.event('PostToolUse', turn_id='next')
            full_sync.assert_not_called()
        self.assertEqual(self.meta()['cursor']['offset'], boundary)
        self.assertEqual(self.meta()['usage_cursor']['offset'], self.log.stat().st_size)
        self.assertEqual(self.event('Stop', turn_id='next', last_assistant_message='done'), {})
        self.assertEqual(self.command('memory list').count('late user record'), 1)
        self.usage(245000)
        self.assertEqual(self.event('Stop', turn_id='after').get('decision'), 'block')

    def test_draft_is_masked_and_contains_verified_local_references(self):
        with self.log.open('a') as stream:
            for kind, text in [('user_message', 'fix export password=sample_private'),
                               ('agent_message', 'verified locally')]:
                print(json.dumps(dict(type='event_msg', payload=dict(type=kind, turn_id='t',
                                                                      message=text))), file=stream)
        self.event('SessionEnd')
        body = self.assert_draft('verified locally')
        self.assertIn('sid#1', body)
        self.assertIn('[REDACTED]', body)
        self.assertNotIn('sample_private', body)
        self.assertEqual(body.strip(), self.command('handoff show'))

    def test_below_threshold_draft_does_not_arm_continuation(self):
        self.usage(172105)
        for event in ('PreCompact', 'Interrupt', 'SessionEnd'):
            with self.subTest(event=event):
                self.assertNotIn('decision', self.event(event))
                self.assert_draft()
                self.assertEqual(self.meta()['last_event'], event)
                self.assertEqual(self.meta()['handoff_state'], 'idle')
                self.draft.unlink()
        self.assertEqual(self.event('Stop', last_assistant_message='done'), {})
        self.assertEqual(self.meta()['handoff_attempts'], 0)

    def test_exit_and_interrupt_without_a_stop(self):
        self.usage(245000)
        for event in ('Interrupt', 'SessionEnd'):
            self.assertNotIn('decision', self.event(event))
            self.assert_draft()
            self.assertEqual(self.meta()['handoff_attempts'], 0)
            self.draft.unlink()
        self.usage(40000)
        self.assertEqual(self.event('Stop', turn_id='other', last_assistant_message='done').get('decision'), 'block')

    def test_interrupt_during_request_uses_same_frozen_evidence(self):
        self.command('handoff now')
        self.event('Stop', last_assistant_message='frozen progress')
        before = self.meta()
        self.event('UserPromptSubmit', turn_id='other', prompt='unrelated later prompt')
        self.event('Interrupt')
        self.assertNotIn('unrelated later prompt', self.assert_draft('frozen progress'))
        after = self.meta()
        self.assertEqual(after['handoff_state'], 'requested')
        self.assertEqual(after['handoff_material'], before['handoff_material'])
        self.assertEqual(after['handoff_attempts'], 1)

    def test_off_and_reset_clear_pending_and_respect_boundaries(self):
        self.usage(245000)
        self.event('PostToolUse')
        self.assert_draft()
        self.command('handoff off')
        self.draft.unlink()
        self.usage(40000)
        for event in ('PostToolUse', 'PreCompact', 'Interrupt', 'SessionEnd', 'Stop'):
            self.event(event)
        self.assertFalse(self.draft.exists())
        self.command('handoff on')
        self.assertEqual(self.event('Stop', last_assistant_message='done'), {})
        self.usage(245000)
        self.event('PreCompact')
        self.command('handoff reset')
        self.assertNotIn(str(self.draft), self.command('handoff status'))
        self.draft.unlink()
        self.event('SessionEnd')
        self.assertFalse(self.draft.exists())
        self.event('UserPromptSubmit', turn_id='next', prompt='new objective')
        self.event('Interrupt', turn_id='next')
        self.assertNotIn('implement export', self.assert_draft('new objective'))
        self.assertEqual(self.event('Stop', turn_id='next', last_assistant_message='done'), {})
        self.usage(42000, 245000, 40000)
        self.assertEqual(self.event('Stop', turn_id='again').get('decision'), 'block')

    def test_unobserved_peak_from_disabled_period_is_not_a_new_crossing(self):
        self.usage(1000)
        self.event('Stop', last_assistant_message='done')
        self.command('handoff off')
        self.usage(245000, 40000)
        self.command('handoff on')
        self.assertEqual(self.event('Stop', turn_id='next', last_assistant_message='done'), {})
        self.usage(245000, 40000)
        self.assertEqual(self.event('Stop', turn_id='after').get('decision'), 'block')

    def test_cli_enable_before_first_sync_skips_old_peak_but_keeps_messages(self):
        self.command('handoff off')
        self.log = self.root / 'sessions' / 'rollout-2026-sid.jsonl'
        self.log.write_text(json.dumps(dict(type='event_msg', payload=dict(
            type='user_message', message='before enabling', turn_id='old'))) + '\n')
        self.usage(245000, 40000)
        self.command('handoff on')
        self.assertEqual(self.event('Stop', turn_id='new', last_assistant_message='done'), {})
        self.assertIn('before enabling', self.command('memory list'))
        self.usage(245000, 40000)
        self.assertEqual(self.event('Stop', turn_id='after').get('decision'), 'block')

    def test_resume_recording_keeps_unobserved_peak_without_importing_paused_text(self):
        self.usage(40000)
        self.event('Stop', last_assistant_message='first')
        self.command('off')
        with self.log.open('a') as stream:
            print(json.dumps(dict(type='event_msg', payload=dict(
                type='user_message', message='private paused text', turn_id='paused'))), file=stream)
        self.usage(245000, 40000)
        self.command('on')
        result = self.event('Stop', turn_id='new', last_assistant_message='done')
        self.assertEqual(result.get('decision'), 'block')
        self.assertNotIn('private paused text', result['reason'])
        self.assertNotIn('private paused text', self.command('memory list'))

    def test_low_usage_reset_allows_first_new_crossing(self):
        self.usage(40000)
        self.event('Stop', last_assistant_message='done')
        self.command('handoff reset')
        self.usage(245000, 40000)
        self.assertEqual(self.event('Stop', turn_id='next', last_assistant_message='more').get('decision'), 'block')

    def test_compact_start_can_recover_when_precompact_was_missed(self):
        self.usage(245000, 40000)
        self.event('SessionStart', source='compact')
        self.assert_draft()
        self.assertEqual(self.event('Stop', last_assistant_message='done').get('decision'), 'block')

    def test_new_draft_after_reenabling_does_not_show_a_previous_frozen_request(self):
        self.command('handoff now')
        self.event('Stop', last_assistant_message='first task complete')
        self.event('Stop', last_assistant_message=self.command('handoff show'), stop_hook_active=True)
        path = handoff_path(self.root, 'sid')
        original = path.read_bytes()
        self.command('handoff on')
        self.event('UserPromptSubmit', turn_id='next', prompt='second objective')
        self.event('SessionEnd', turn_id='next')
        self.assertIn('second objective', self.draft.read_text())
        self.assertEqual(self.draft.read_text().strip(), self.command('handoff show'))
        self.assertEqual(path.read_bytes(), original)

    def test_paused_recording_observes_peak_without_recording_new_content(self):
        self.command('off')
        self.usage(245000, 40000)
        self.event('PreCompact')
        self.event('UserPromptSubmit', prompt='private paused message')
        self.event('SessionEnd')
        self.assertNotIn('private paused message', self.assert_draft())
        self.assertEqual(self.event('Stop').get('decision'), 'block')
        self.assertNotIn('private paused message', self.command('memory list'))

    def test_draft_errors_do_not_discard_trigger_or_expose_exception(self):
        self.usage(245000)
        with patch('codex_session_controls.lifecycle.save_handoff_draft', side_effect=OSError('private_detail')):
            self.assertNotIn('decision', self.event('PreCompact'))
        status = self.command('handoff status')
        self.assertIn('draft_save_failed', status)
        self.assertNotIn('private_detail', status)
        self.event('SessionStart', source='compact')
        self.usage(40000)
        self.assertEqual(self.event('Stop').get('decision'), 'block')

    def test_hook_failure_diagnostic_is_safe_and_survives_rollback(self):
        with patch('codex_session_controls.lifecycle.sync', side_effect=ValueError('private_detail')), \
                patch('sys.stderr') as stderr:
            self.assertEqual(self.event('Stop'), {})
        self.assertNotIn('private_detail', str(stderr.write.call_args_list))
        doctor = self.command('doctor')
        self.assertIn('Stop', doctor)
        self.assertIn('ValueError', doctor)
        self.assertNotIn('private_detail', doctor)

    def test_installer_upgrades_and_removes_only_its_own_handlers(self):
        path = self.root / 'hooks.json'
        original = {'hooks': {'Interrupt': [{'hooks': [{'type': 'command', 'command': 'other'}]}]}}
        path.write_text(json.dumps(original))
        self.assertTrue(install(self.root)[1])
        self.assertTrue({'SessionEnd', 'Interrupt', 'PostToolUse'} <= set(registered(self.root)))
        self.assertFalse(install(self.root)[1])
        self.assertTrue(uninstall(self.root)[1])
        self.assertEqual(json.loads(path.read_text()), original)
