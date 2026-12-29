"""Exercise handoff boundaries using only temporary journals and synthetic events."""
from contextlib import redirect_stdout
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

    def usage(self, *values, window=380000):
        with self.log.open('a') as stream:
            for value in values:
                info = dict(model_context_window=window, last_token_usage=dict(total_tokens=value))
                print(json.dumps(dict(type='event_msg', payload=dict(type='token_count', info=info))), file=stream)

    def meta(self):
        with journal('sid', self.root) as memory:
            return memory.meta.copy()

    def response(self, number, thread='sid'):
        # Codex writes a usage record and a separate token_count for one response.
        with self.log.open('a') as stream:
            total = dict(total_tokens=number * 1000)
            payload = dict(thread_id=thread, response_id=f'resp_{number}', turn_id='t',
                           thread_token_usage=total, usage=dict(total_tokens=1000))
            print(json.dumps(dict(type='token_usage_record', payload=payload)), file=stream)
            info = dict(total_token_usage=total, last_token_usage=payload['usage'])
            print(json.dumps(dict(type='event_msg', payload=dict(type='token_count', info=info))), file=stream)

    def test_long_turn_request_guard_warns_and_saves_before_stop(self):
        for n in range(1, 90):
            self.response(n)
        self.assertEqual(self.event('PostToolUse'), {})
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
        def sample(n):
            with self.log.open('a') as stream:
                info = dict(total_token_usage=dict(total_tokens=n), last_token_usage=dict(total_tokens=20))
                print(json.dumps(dict(type='event_msg', payload=dict(type='token_count', info=info))), file=stream)
        sample(20)
        sample(20)
        self.event('PreCompact')
        self.event('SessionStart', source='compact')
        replacement = self.root / 'replacement'
        replacement.write_bytes(self.log.read_bytes())
        replacement.replace(self.log)
        self.assertEqual(self.event('PostToolUse'), {})
        self.assertIn('model requests: 1 / 2', self.command('handoff status'))
        sample(40)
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
        self.assertEqual(self.event('PostToolUse'), {})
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
        result = self.event('PostToolUse', tool_response='untrusted tool response')
        self.assertNotIn('decision', result)
        body = self.assert_draft()
        self.assertNotIn('untrusted tool response', body)
        stamp = self.draft.stat().st_mtime_ns
        self.assertIn('pending tokens: 238000', self.command('handoff status'))
        self.usage(40000)
        self.event('PostToolUse')
        self.assertEqual(self.draft.stat().st_mtime_ns, stamp)
        self.assertEqual(self.meta()['handoff_attempts'], 0)
        self.assertEqual(self.event('Stop', last_assistant_message='done').get('decision'), 'block')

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
