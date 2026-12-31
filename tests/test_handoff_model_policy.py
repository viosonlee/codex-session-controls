"""Automatic handoff with synthetic events, rollouts and session settings."""
import json
from hashlib import sha256
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from codex_session_controls import transcript
from codex_session_controls.commands import execute_command
from codex_session_controls.hook import dispatch
from codex_session_controls.memory import journal
from codex_session_controls.state import defaults_path, load_state, session_path, update_state


class ModelHandoffPolicyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        env = patch.dict(os.environ, CODEX_HOME=temp.name, CODEX_SESSION_CONTROLS_HOME=temp.name)
        env.start()
        self.addCleanup(env.stop)
        self.log = self.root / 'rollout.jsonl'
        execute_command('sid', 'default handoff model-prefix demo', self.root)

    def event(self, name='UserPromptSubmit', **kwargs):
        event = dict(hook_event_name=name, session_id='sid', cwd=str(self.root),
                     transcript_path=str(self.log), turn_id='t')
        event.update(kwargs)
        return dispatch(event)

    def command(self, action):
        return execute_command('sid', 'handoff ' + action, self.root)

    def state(self):
        return load_state('sid', self.root)

    def meta(self):
        with journal('sid', self.root) as memory:
            return memory.meta.copy()

    def append(self, kind='turn_context', **payload):
        with self.log.open('a', encoding='utf-8') as stream:
            print(json.dumps(dict(type=kind, payload=payload)), file=stream)

    def test_unconfigured_auto_never_matches_and_manual_on_still_works(self):
        defaults_path(self.root).unlink()
        self.event('SessionStart', model='demo-one')
        self.assertEqual(self.state().handoff.model_prefix, '')
        self.assertFalse(self.state().handoff.enabled)
        self.assertIn('model prefix: unset', self.command('status'))
        self.assertIn('automatic match: no', self.command('status'))
        self.command('on')
        self.event('PostToolUse', model='other')
        self.assertTrue(self.state().handoff.enabled)
        self.assertIn('handoff: off', self.command('auto'))

    def test_new_default_does_not_change_an_existing_session(self):
        self.event('SessionStart', model='demo-a')
        execute_command('sid', 'default handoff model-prefix Lab/', self.root)
        execute_command('sid', 'default recall deep', self.root)
        self.event('PostToolUse')
        self.assertTrue(self.state().handoff.enabled)
        self.assertEqual(self.state().handoff.model_prefix, 'demo')
        self.event('SessionStart', session_id='next', model='Lab/one')
        self.assertTrue(load_state('next', self.root).handoff.enabled)
        execute_command('sid', 'default handoff model-prefix ""', self.root)
        self.assertEqual(load_state('next', self.root).handoff.model_prefix, 'Lab/')
        self.event('SessionStart', session_id='last', model='Lab/one')
        self.assertFalse(load_state('last', self.root).handoff.enabled)
        self.assertEqual(load_state('last', self.root).recall_mode, 'deep')

    def test_default_list_matches_any_prefix_and_is_copied_once(self):
        self.event('SessionStart', model='Lab/old')
        result = execute_command('sid', 'default handoff model-prefix demo-,Lab/,demo-', self.root)
        self.assertIn('model prefix: demo-,Lab/', result)
        self.assertEqual(self.state().handoff.model_prefixes, ['demo'])
        self.assertFalse(self.state().handoff.enabled)
        for sid, model, expected in (('first', 'demo-large', True), ('second', 'Lab/small', True),
                                     ('case', 'lab/small', False), ('inside', 'other/demo-large', False)):
            with self.subTest(model=model):
                self.event('SessionStart', session_id=sid, model=model, model_provider='Lab/')
                policy = load_state(sid, self.root).handoff
                self.assertEqual(policy.model_prefixes, ['demo-', 'Lab/'])
                self.assertEqual(policy.enabled, expected)
        execute_command('sid', 'default handoff model-prefix ""', self.root)
        self.assertEqual(load_state('fresh', self.root).handoff.model_prefixes, [])
        self.assertTrue(load_state('second', self.root).handoff.enabled)

    def test_session_list_replaces_rechecks_and_respects_manual_mode(self):
        self.event('SessionStart', model='Lab/one')
        result = self.command('config turn 110 model-prefix demo-,Lab/')
        self.assertIn('handoff: on', result)
        self.assertIn('automatic match: yes', result)
        self.assertIn('model prefix: demo-,Lab/', self.command('status'))
        self.assertIn('handoff: off', self.command('config model-prefix demo-,test-'))
        self.append(model='test-latest')
        self.event('PostToolUse')
        self.assertTrue(self.state().handoff.enabled)
        self.command('off')
        self.assertIn('handoff: off', self.command('config model-prefix custom,test-'))
        self.assertIn('handoff: on', self.command('auto'))
        self.assertIn('handoff: off', self.command('config model-prefix ""'))
        self.assertEqual(self.state().handoff.turn_threshold, 110)
        self.assertEqual(load_state('other', self.root).handoff.model_prefixes, ['demo'])

    def test_legacy_prefix_migrates_as_one_literal_and_invalid_lists_fail_closed(self):
        path = session_path('sid', self.root)
        path.parent.mkdir(parents=True, exist_ok=True)
        legacy = dict(mode='auto', enabled=True, model_prefix='a,b', turn_threshold=109)
        path.write_text(json.dumps(dict(schema=4, handoff=legacy)))
        self.event('SessionStart', model='a-model')
        self.assertEqual(self.state().handoff.model_prefixes, ['a,b'])
        self.assertFalse(self.state().handoff.enabled)
        self.event('PostToolUse', model='a,b-model')
        self.assertTrue(self.state().handoff.enabled)
        for invalid in (None, 'a,b', ['a', ''], ['a', 42], ['a', 'token=synthetic-canary']):
            with self.subTest(invalid=invalid):
                path.write_text(json.dumps(dict(schema=4, handoff=dict(legacy, model_prefixes=invalid))))
                self.assertEqual(self.state().handoff.model_prefixes, [])
                self.assertFalse(self.state().handoff.enabled)
                self.assertEqual(self.state().handoff.turn_threshold, 109)
                self.assertNotIn('synthetic-canary', self.command('status'))

    def test_masked_model_keeps_only_verified_matches_after_list_edit(self):
        self.command('config model-prefix other,demo,demo_')
        self.event('SessionStart', model='demo_token=synthetic-canary')
        self.assertTrue(self.state().handoff.enabled)
        self.assertIn('handoff: on', self.command('config model-prefix demo_,another'))
        self.assertIn('handoff: off', self.command('config model-prefix another,other'))
        self.assertNotIn('synthetic-canary', str(self.meta()))
        self.assertNotIn('handoff_prefix_hashes', self.meta())

    def test_legacy_defaults_and_masked_cache_keep_the_verified_prefix(self):
        defaults_path(self.root).write_text(json.dumps(dict(
            schema=4, handoff=dict(mode='auto', model_prefix='old-', turn_threshold=110))))
        self.assertEqual(self.state().handoff.model_prefixes, ['old-'])
        self.assertEqual(self.state().handoff.turn_threshold, 110)
        with journal('sid', self.root) as memory:
            memory.meta.update(model='[REDACTED]', handoff_auto_match=True,
                               handoff_prefix_hash=sha256(b'old-').hexdigest())
        self.assertIn('handoff: on', self.command('config model-prefix new-,old-'))
        self.assertNotIn('handoff_prefix_hash', self.meta())
        self.assertIn('handoff: off', self.command('config model-prefix new-'))
        self.assertIn('model prefix: old-', execute_command('sid', 'default', self.root))

    def test_current_prefix_rechecks_the_live_then_cached_name_and_can_be_cleared(self):
        self.event('SessionStart', model='other')
        result = self.event(prompt=':cs handoff config model-prefix Lab/ turn 105', model='Lab/model')
        self.assertIn('handoff: on', result['reason'])
        self.assertIn('model prefix: Lab/', result['reason'])
        self.assertIn('handoff: off', self.command('config model-prefix lab/'))
        self.assertIn('handoff: on', self.command('config model-prefix Lab'))
        self.assertIn('handoff: off', self.command('config model-prefix ""'))
        self.event('PostToolUse', model='Lab/model')
        self.assertFalse(self.state().handoff.enabled)
        self.assertEqual(self.state().handoff.turn_threshold, 105)
        self.assertEqual(load_state('other', self.root).handoff.model_prefix, 'demo')

    def test_changing_prefix_keeps_manual_overrides(self):
        self.event('SessionStart', model='custom-model')
        self.command('off')
        self.assertIn('handoff: off', self.command('config model-prefix custom-'))
        self.assertIn('handoff: on', self.command('auto'))
        self.command('on')
        self.assertIn('handoff: on', self.command('config model-prefix ""'))
        self.assertEqual(self.state().handoff.mode, 'manual')
        self.assertIn('handoff: off', self.command('auto'))

    def test_invalid_prefix_rejected_without_leaking_or_partially_saving(self):
        self.event('SessionStart', model='demo')
        for path, command in ((session_path('sid', self.root), 'handoff config turn 105 model-prefix'),
                              (defaults_path(self.root), 'default handoff model-prefix')):
            before = path.read_bytes()
            for value in ('" "', '"two words"', '"bad\\nline"'.replace('\\n', '\n'), 'token=synthetic-canary',
                          ',', 'a,', ',b', 'a,,b', '"a, b"', 'demo,token=synthetic-canary'):
                with self.subTest(command=command, value=value):
                    reply = self.event(prompt=f':cs {command} {value}')['reason']
                    self.assertIn('error:', reply)
                    self.assertNotIn('synthetic-canary', reply)
                    self.assertEqual(path.read_bytes(), before)

    def test_cached_masked_match_cannot_enable_another_rule(self):
        self.event('SessionStart', model='demo_token=synthetic-canary')
        self.assertTrue(self.state().handoff.enabled)
        self.assertIn('automatic match: no', self.command('config model-prefix other'))
        self.event('PostToolUse')
        self.assertFalse(self.state().handoff.enabled)
        self.assertNotIn('synthetic-canary', str(self.meta()))
        self.event('PostToolUse', model='other_token=synthetic-canary')
        self.assertTrue(self.state().handoff.enabled)
        self.assertIn('handoff: off', self.command('config model-prefix ""'))

    def test_clearing_prefix_preserves_a_pending_handoff(self):
        self.event(prompt='start', model='demo')
        self.command('now')
        self.event('Stop', last_assistant_message='progress')
        frozen = self.meta()['handoff_material']
        cleared = self.command('config model-prefix ""')
        self.assertIn('state: requested', cleared)
        self.assertIn('handoff: off', cleared)
        self.assertEqual(cleared, self.command('status'))
        self.assertEqual(self.meta()['handoff_material'], frozen)
        self.event('Stop', last_assistant_message=self.command('show'))
        self.assertEqual(self.meta()['handoff_state'], 'delivered')
        self.assertFalse(self.state().handoff.enabled)

    def test_old_auto_session_does_not_inherit_a_stale_match_or_new_defaults(self):
        path = session_path('sid', self.root)
        path.parent.mkdir(parents=True, exist_ok=True)
        for fields in ({}, {'model_prefix': ''}, {'model_prefix': 42}, {'model_prefix': 'token=synthetic-canary'}):
            with self.subTest(fields=fields):
                path.write_text(json.dumps(dict(schema=4, handoff=dict(
                    mode='auto', enabled=True, turn_threshold=111, **fields))))
                with journal('sid', self.root) as memory:
                    memory.meta.update(model='[REDACTED]', handoff_auto_match=True)
                self.assertIn('handoff: off', self.command('status'))
                self.assertNotIn('synthetic-canary', self.command('status'))
                self.event('PostToolUse')
                self.assertFalse(self.state().handoff.enabled)
                self.assertEqual(self.state().handoff.turn_threshold, 111)

    def test_reset_uses_new_defaults_without_reusing_a_cached_match(self):
        self.event('SessionStart', model='demo-one')
        self.assertTrue(self.state().handoff.enabled)
        execute_command('sid', 'default reset', self.root)
        self.assertTrue(self.state().handoff.enabled)
        execute_command('sid', 'reset', self.root)
        self.assertIn('model prefix: unset', self.command('status'))
        self.assertIn('automatic match: no', self.command('status'))
        self.event('PostToolUse')
        self.assertFalse(self.state().handoff.enabled)

    def test_missing_model_and_nonmatching_prefixes_stay_off(self):
        for model in (None, '', {}, 'Demo', 'other/demo', ' demo', 'demo\nother'):
            with self.subTest(model=model):
                self.event(prompt='ordinary prompt', model=model, model_provider='provider-a')
                self.assertFalse(self.state().handoff.enabled)
                self.assertEqual(self.state().handoff.mode, 'auto')
        self.assertIn('automatic match: no', self.command('status'))

    def test_prefix_alone_enables_new_sessions(self):
        for sid, model, fields in (('plain', 'demo', {}), ('suffix', 'demo123/model', {'model_provider': 'other'}),
                                   ('path', 'demo/model', {'model_provider': 'provider-a'})):
            with self.subTest(model=model):
                self.event('SessionStart', session_id=sid, model=model, **fields)
                policy = load_state(sid, self.root).handoff
                self.assertTrue(policy.enabled)
                self.assertEqual(policy.mode, 'auto')
                with journal(sid, self.root) as memory:
                    self.assertTrue(memory.meta['handoff_auto_match'])
                    self.assertEqual(memory.meta['model'], model)
                    self.assertEqual(memory.meta['handoff_epoch'], 1)
                    self.assertNotIn('model_provider', memory.meta)

    def test_status_and_help_explain_auto_without_leaking_model_secrets(self):
        self.assertIn('handoff auto (model prefix: demo)', execute_command('sid', 'default', self.root))
        self.assertIn('handoff auto', execute_command('sid', 'help', self.root))
        self.assertIn('automatic match: unknown', self.command('status'))
        self.event(model='demo/token=synthetic-canary', prompt='test')
        status = self.command('status')
        self.assertIn('model: demo/[REDACTED]', status)
        self.assertIn('automatic match: yes', status)
        self.assertNotIn('synthetic-canary', str(self.meta()))

    def test_masking_the_entire_model_does_not_change_the_rule(self):
        self.append(model='demo_token=synthetic-canary')
        self.event('SessionStart')
        self.event('PostToolUse')
        self.assertTrue(self.state().handoff.enabled)
        self.assertIn('model: [REDACTED]', self.command('status'))
        self.assertIn('automatic match: yes', self.command('status'))
        self.assertNotIn('synthetic-canary', str(self.meta()))
        self.event('PostToolUse', model='other_token=another-canary')
        self.assertFalse(self.state().handoff.enabled)
        self.assertNotIn('another-canary', str(self.meta()))

    def test_live_event_overrides_log_until_new_local_context(self):
        self.append('session_meta', id='sid')
        self.append(model='demo-old')
        self.event(prompt='switch', model='elsewhere')
        self.event('PostToolUse')
        self.event('Stop')
        self.assertFalse(self.state().handoff.enabled)
        self.assertEqual(self.meta()['model'], 'elsewhere')
        self.append(model='demo-new')
        self.event('PostToolUse')
        self.assertTrue(self.state().handoff.enabled)
        self.assertEqual(self.meta()['model'], 'demo-new')
        self.append(model='another')
        self.event('PostToolUse')
        self.assertFalse(self.state().handoff.enabled)

    def test_live_model_can_arrive_before_first_rollout_path(self):
        self.event('SessionStart', model='demo', transcript_path=None)
        self.append('session_meta', id='sid')
        self.event('PostToolUse')
        self.assertTrue(self.state().handoff.enabled)
        self.append(model='other')
        self.event('PostToolUse')
        self.assertFalse(self.state().handoff.enabled)

    def test_live_event_supersedes_even_an_incomplete_older_context(self):
        self.append('session_meta', id='sid')
        with self.log.open('a') as stream:
            stream.write(json.dumps(dict(type='turn_context', payload=dict(model='other'))))
        self.event('SessionStart', model='demo')
        with self.log.open('a') as stream:
            stream.write('\n')
        self.event('PostToolUse')
        self.assertEqual(self.meta()['model'], 'demo')

    def test_rollout_cache_invalidated_on_replace_rewrite_truncate_and_removal(self):
        for change in ('replace', 'rewrite', 'truncate', 'delete', 'missing_path'):
            with self.subTest(change=change):
                self.log.write_text('')
                self.append(model='demo')
                self.event('PostToolUse')
                self.assertTrue(self.state().handoff.enabled)
                path = self.log
                if change == 'replace':
                    replacement = self.root / 'replacement'
                    replacement.write_text(' ' * 500 + '\n')
                    replacement.replace(path)
                elif change == 'rewrite':
                    path.write_text(' ' * 500 + '\n')
                elif change == 'truncate':
                    path.write_text('')
                elif change == 'delete':
                    path.unlink()
                else:
                    path = self.root / 'missing'
                self.event('PostToolUse', transcript_path=str(path))
                self.assertFalse(self.state().handoff.enabled)
                self.assertIsNone(self.meta()['model'])

    def test_forked_contexts_need_local_evidence_even_after_a_live_model(self):
        self.append('session_meta', id='sid', forked_from_id='parent')
        self.append(model='demo-inherited', turn_id='old')
        self.event('SessionStart', turn_id='')
        self.assertFalse(self.state().handoff.enabled)
        self.append('session_meta', id='parent')
        self.event(model='other', prompt='local')
        self.append('session_meta', model_provider='unrelated')
        self.append(model='demo-still-parent', turn_id='old')
        self.append(model='demo-owner', thread_id='parent', turn_id='t')
        self.event('PostToolUse')
        self.assertFalse(self.state().handoff.enabled)
        self.append(model='demo-local', turn_id='t')
        self.event('PostToolUse')
        self.assertTrue(self.state().handoff.enabled)
        self.append(model='foreign', session_id='parent')
        self.event('PostToolUse')
        self.assertEqual(self.meta()['model'], 'demo-local')
        self.append(model='local-switch', thread_id='sid')
        self.event('Stop')
        self.assertFalse(self.state().handoff.enabled)

    def test_legacy_live_cursor_recovers_parent_boundary_without_replaying_old_model(self):
        self.append('session_meta', id='sid')
        self.append(model='demo-old')
        self.append('session_meta', id='parent')
        self.event(prompt='new choice', model='other')
        with journal('sid', self.root) as memory:
            cursor = memory.meta['model_cursor']
            memory.meta['model_cursor'] = {key: cursor[key] for key in ('file', 'offset', 'guard')}
        self.append(model='demo-parent')
        self.event('PostToolUse')
        self.assertEqual(self.meta()['model'], 'other')
        self.assertFalse(self.state().handoff.enabled)

    def test_auto_uses_current_turn_to_distinguish_a_local_fork_context(self):
        self.command('off')
        self.append('session_meta', id='sid', forked_from_id='parent')
        self.append(model='demo-local', turn_id='local')
        reply = self.event(prompt=':cs handoff auto', turn_id='local')
        self.assertIn('handoff: on', reply['reason'])
        self.assertEqual(self.meta()['model'], 'demo-local')

    def test_cli_auto_checks_unique_local_rollout_before_first_hook(self):
        self.command('off')
        self.log = self.root / 'sessions' / 'rollout-first-sid.jsonl'
        self.append('session_meta', id='sid')
        self.append(model='demo-first')
        self.assertIn('handoff: on', self.command('auto'))
        self.assertNotIn('cursor', self.meta())

    def test_partial_context_only_applies_after_newline(self):
        self.append('session_meta', id='sid')
        self.append(model='other')
        self.event('SessionStart')
        with self.log.open('a') as stream:
            stream.write(json.dumps(dict(type='turn_context', payload=dict(model='demo'))))
        self.event('PostToolUse')
        self.assertFalse(self.state().handoff.enabled)
        with self.log.open('a') as stream:
            stream.write('\n')
        self.event('PostToolUse')
        self.assertTrue(self.state().handoff.enabled)

    def test_incremental_model_and_usage_reads_after_switching(self):
        self.append('session_meta', id='sid')
        for i in range(80):
            self.append('token_usage_record', thread_id='sid', response_id=f'local-{i}')
        self.append(model='demo')
        self.event(prompt='start')
        boundary = self.log.stat().st_size
        self.assertEqual(self.meta()['model_requests'], 80)
        original = transcript._entries
        starts = []

        def track(stream, cursor, *args, **kwargs):
            starts.append(cursor['offset'])
            yield from original(stream, cursor, *args, **kwargs)

        with patch.object(transcript, '_entries', track):
            self.event('PostToolUse')
            self.append(model='other')
            self.event('Stop')
            self.append('token_usage_record', thread_id='sid', response_id='during-off')
            self.event('Stop')
            self.append(model='demo-new')
            self.event('PostToolUse')
            self.event('PostToolUse')
        self.assertEqual(self.meta()['model_requests'], 81)
        self.assertGreaterEqual(min(starts), boundary)
        self.assertEqual(self.meta()['model_cursor']['offset'], self.log.stat().st_size)

    def test_switch_clears_idle_checkpoints_and_does_not_replay_a_disabled_peak(self):
        self.append(model='demo')
        self.event(prompt='start')
        self.append('event_msg', type='token_count', info={'last_token_usage': {'total_tokens': 245000}})
        self.event('PostToolUse')
        self.assertIn('handoff_pending_tokens', self.meta())
        self.assertIn('handoff_draft_path', self.meta())
        self.event('PostToolUse', model='other')
        self.assertFalse(self.state().handoff.enabled)
        self.assertNotIn('handoff_pending_tokens', self.meta())
        self.assertNotIn('handoff_draft_path', self.meta())
        for used in (246000, 1000):
            self.append('event_msg', type='token_count', info={'last_token_usage': {'total_tokens': used}})
        self.event('PostToolUse', model='demo')
        self.assertEqual(self.event('Stop', last_assistant_message='done'), {})
        self.assertEqual(self.meta()['handoff_attempts'], 0)

    def test_manual_on_and_off_override_and_auto_uses_latest_model_immediately(self):
        self.event(model='other', prompt='first')
        self.command('on')
        self.event(prompt='manual', model='another')
        self.assertTrue(self.state().handoff.enabled)
        self.assertIn('handoff: off', self.command('auto'))
        self.command('off')
        self.event(prompt='switched', model='demo-any')
        self.assertEqual(self.state().handoff.mode, 'manual')
        self.assertFalse(self.state().handoff.enabled)
        self.assertIn('handoff: on', self.command('auto'))
        self.assertEqual(self.state().handoff.mode, 'auto')
        self.event('Stop', model='other')
        self.assertFalse(self.state().handoff.enabled)

    def test_auto_uses_command_model_or_latest_rollout_when_manual(self):
        self.append(model='other')
        self.event(prompt='start')
        self.command('off')
        self.append(model='demo-rollout')
        self.assertIn('handoff: on', self.command('auto'))
        self.command('on')
        result = self.event(prompt=':cs handoff auto', model='other')
        self.assertIn('handoff: off', result['reason'])
        self.event('Stop')
        self.assertFalse(self.state().handoff.enabled)
        self.event(prompt=':cs handoff off', model='demo-command')
        self.assertIn('handoff: on', self.command('auto'))

    def test_auto_without_identity_removes_manual_on(self):
        self.command('on')
        self.assertIn('handoff: off', self.command('auto'))
        self.assertEqual(self.state().handoff.mode, 'auto')

    def test_auto_after_rollout_path_change_while_manual(self):
        self.append(model='other')
        self.event('SessionStart')
        self.command('off')
        self.log = self.root / 'new.jsonl'
        self.append(model='demo-new')
        self.event('PostToolUse')
        self.assertFalse(self.state().handoff.enabled)
        self.assertIn('handoff: on', self.command('auto'))
        self.assertEqual(self.meta()['model'], 'demo-new')

    def test_unrelated_log_cannot_block_manual_off_or_supply_a_model(self):
        self.event('SessionStart', model='demo')
        self.append('session_meta', id='another-session')
        self.append(model='demo-foreign')
        result = self.event(prompt=':cs handoff off', model='other')
        self.assertIn('handoff: off', result['reason'])
        self.assertEqual(self.state().handoff.mode, 'manual')
        self.assertNotIn('demo-foreign', str(self.meta()))
        self.assertIn('handoff: off', self.command('auto'))

    def test_auto_after_cancelled_request_allows_next_threshold(self):
        self.command('config turn 1 reserve-turns 0')
        self.event(prompt='start', model='demo')
        self.assertEqual(self.event('Stop', last_assistant_message='done')['decision'], 'block')
        self.command('off')
        self.command('auto')
        result = self.event('Stop', turn_id='next', last_assistant_message='more')
        self.assertEqual(result.get('decision'), 'block')
        self.assertEqual(self.meta()['handoff_attempts'], 1)

    def test_pending_and_frozen_handoffs_survive_model_changes(self):
        self.event(prompt='start', model='demo')
        self.command('now')
        self.event('PostToolUse', model='other')
        self.assertEqual(self.meta()['handoff_state'], 'armed')
        self.assertTrue(self.state().handoff.enabled)
        self.event('Stop', last_assistant_message='progress')
        before = self.meta()
        self.assertEqual(before['handoff_state'], 'requested')
        self.event(prompt='different model', model='other')
        self.command('auto')
        self.assertTrue(self.state().handoff.enabled)
        self.assertEqual(self.meta()['handoff_material'], before['handoff_material'])
        self.event('Stop', last_assistant_message=self.command('show'))
        self.assertEqual(self.meta()['handoff_state'], 'delivered')
        self.assertFalse(self.state().handoff.enabled)
        saved = self.command('show')
        self.event('Stop', model='demo', last_assistant_message='later')
        self.assertEqual(self.meta()['handoff_state'], 'delivered')
        self.assertEqual(self.meta()['handoff_epoch'], before['handoff_epoch'])
        self.assertEqual(self.command('show'), saved)

    def test_failed_and_manual_required_are_never_rearmed_by_model_or_auto(self):
        self.command('config attempts 1')
        self.event(prompt='start', model='demo')
        self.command('now')
        self.event('Stop', last_assistant_message='progress')
        self.event('Stop', last_assistant_message='invalid')
        self.assertEqual(self.meta()['handoff_state'], 'manual_required')
        for terminal in ('manual_required', 'failed'):
            with journal('sid', self.root) as memory:
                memory.meta['handoff_state'] = terminal
            before = self.meta()
            self.event('Stop', model='other')
            self.event('PostToolUse', model='demo')
            self.command('auto')
            self.assertEqual(self.event('Stop', last_assistant_message='later'), {})
            after = self.meta()
            for key in ('handoff_state', 'handoff_epoch', 'handoff_attempts', 'handoff_trigger',
                        'handoff_error_code', 'handoff_snapshot_id', 'handoff_material'):
                self.assertEqual(after[key], before[key])

    def test_pre_reset_events_and_late_rollout_cannot_switch_model(self):
        self.event(prompt='old', model='other', turn_id='old')
        self.command('reset')
        self.event(prompt='new', model='demo', turn_id='new')
        self.event('PostToolUse', turn_id='old', model='other')
        self.event('Stop', turn_id='old', model='other', last_assistant_message='late')
        self.assertTrue(self.state().handoff.enabled)
        self.append(model='other', turn_id='old')
        with self.log.open('a') as stream:
            print(json.dumps(dict(type='turn_context', timestamp='2001-01-01T00:00:00Z',
                                  payload=dict(model='other'))), file=stream)
        self.event('PostToolUse', turn_id='new')
        self.assertEqual(self.meta()['model'], 'demo')
        self.assertTrue(self.state().handoff.enabled)

    def test_invalid_reserves_do_not_auto_enable(self):
        def invalid(state):
            state.handoff.reserve_turns = state.handoff.turn_threshold
        update_state('sid', invalid, self.root)
        self.event(prompt='matching but invalid', model='demo')
        self.assertFalse(self.state().handoff.enabled)
        self.assertIn('config error:', self.command('auto'))

    def test_legacy_sessions_preserve_switch_thresholds_and_other_settings(self):
        for schema, enabled in ((4, True), (4, False), (3, True)):
            with self.subTest(schema=schema, enabled=enabled):
                path = session_path('sid', self.root)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(dict(schema=schema, recall=False, handoff=dict(
                    enabled=enabled, turn_threshold=111), archive=dict(enabled=True))))
                self.event(model='other' if schema == 4 and enabled else 'demo')
                state = self.state()
                self.assertEqual(state.handoff.enabled, schema == 4 and enabled)
                self.assertEqual(state.handoff.mode, 'manual')
                self.assertEqual(state.handoff.turn_threshold, 111)
                self.assertTrue(state.archive.enabled)
                self.assertFalse(state.recall)

    def test_old_defaults_off_remains_unconfigured_and_explicit_on_stays_on(self):
        for enabled in (False, True):
            defaults_path(self.root).write_text(json.dumps(dict(schema=4, handoff=dict(
                enabled=enabled, request_threshold=150))))
            sid = str(enabled)
            self.event('SessionStart', session_id=sid, model='other' if enabled else 'demo')
            policy = load_state(sid, self.root).handoff
            self.assertEqual(policy.enabled, enabled)
            self.assertEqual(policy.model_prefix, '')
            self.assertEqual(policy.mode, 'manual' if enabled else 'auto')
            self.assertEqual(policy.request_threshold, 150)


if __name__ == '__main__':
    unittest.main()
