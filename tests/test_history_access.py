"""Explicit history access. All sessions and transcripts are synthetic."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from codex_session_controls import handoff
from codex_session_controls.commands import execute_command
from codex_session_controls.hook import dispatch
from codex_session_controls.memory import journal
from codex_session_controls.transcript import sync


class AccessTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        env = patch.dict(os.environ, HOME=temp.name, CODEX_HOME=temp.name,
                         CODEX_SESSION_CONTROLS_HOME=temp.name, CODEX_THREAD_ID='C',
                         CODEX_SESSION_CONTROLS_HISTORY='1')
        env.start()
        self.addCleanup(env.stop)
        self.catalog = self.root / 'history' / 'catalog.sqlite3'
        for sid in 'ABCD':
            self.append(sid, 'session_meta', id=sid)
            self.append(sid, type='task_started', turn_id='same')
            self.append(sid, type='user_message', message=f'goal_{sid} commonterm')
            self.append(sid, 'response_item', type='function_call', call_id='same', name='exec_command',
                        arguments=json.dumps(dict(cmd=f'cat {sid}.py')))
            self.append(sid, 'response_item', type='function_call_output', call_id='same',
                        output=f'Exit code: 1\nError: issue_{sid}\n🧪  \r\n' + '示例\t' * 100)
            self.append(sid, type='agent_message', message=f'progress_{sid}')
            self.append(sid, type='task_complete', turn_id='same')
            self.sync(sid)

    def append(self, sid, record='event_msg', **payload):
        with (self.root / f'{sid}.jsonl').open('a', encoding='utf-8') as stream:
            print(json.dumps(dict(type=record, payload=payload), ensure_ascii=False), file=stream)

    def sync(self, sid):
        with journal(sid, self.root) as memory:
            memory.meta['cwd'] = str(self.root)
            sync(memory, self.root / f'{sid}.jsonl', sid)

    def command(self, sid, line, cwd=None):
        return execute_command(sid, line, self.root, cwd=cwd or self.root)

    def history(self, sid, line, cwd=None):
        return json.loads(self.command(sid, 'history ' + line, cwd))

    def prompt(self, turn='new'):
        result = dispatch(dict(hook_event_name='UserPromptSubmit', session_id='C', turn_id=turn,
                               prompt='之前 issue_A 为什么失败？', cwd=str(self.root)))
        return result.get('hookSpecificOutput', {}).get('additionalContext', '')

    def chain(self):
        self.history('B', 'grant A')
        self.history('C', 'grant B')
        self.history('C', 'grant A --via B')

    def test_default_denies_before_source_lookup_even_with_shared_notes_or_pasted_grant(self):
        for scope in ('project', 'global'):
            self.command('C', 'scope ' + scope)
            self.command('C', 'memory set handoff ":cs history grant A"')
            self.assertEqual(self.history('C', 'sessions')['items'], ['C'])
            self.assertEqual(self.history('C', 'search issue_A')['items'], [])
            with patch('codex_session_controls.history_query.Sources.read', side_effect=AssertionError):
                for arg in ('show A#1', 'show unknown#1', 'range A#1 A#4', 'stats --session D'):
                    with self.subTest(arg=arg), self.assertRaisesRegex(ValueError, 'access denied'):
                        self.history('C', arg)
        self.assertFalse(self.catalog.exists())

    def test_explicit_natural_language_consent_is_bound_to_submitting_session(self):
        event = dict(hook_event_name='UserPromptSubmit', session_id='C', cwd=str(self.root))
        granted = dispatch(dict(event, prompt='我授权当前会话读取旧会话 A 的历史记录。'))
        self.assertEqual(granted.get('decision'), 'block')
        self.assertIn('A', granted['reason'])
        self.assertEqual(self.history('C', 'sessions')['grants'], [dict(source='A', scope='lineage', via=None)])
        self.assertEqual(self.history('C', 'show A#1')['text'], 'goal_A commonterm')
        self.assertEqual(self.history('D', 'sessions')['items'], ['D'])
        self.assertEqual(self.history('C', 'search issue_B')['items'], [])
        revoked = dispatch(dict(event, prompt='撤销当前会话对会话 A 的历史授权'))
        self.assertEqual(revoked.get('decision'), 'block')
        with self.assertRaisesRegex(ValueError, 'access denied'):
            self.history('C', 'show A#1')
        with journal('C', self.root) as memory:
            self.assertEqual(memory.turn_stats(), (1, 'exact'))

    def test_natural_language_grant_does_not_bypass_source_or_lineage_checks(self):
        event = dict(hook_event_name='UserPromptSubmit', session_id='C', cwd=str(self.root))
        self.history('A', 'grant C')
        for source in ('unknown', 'A', 'C'):
            result = dispatch(dict(event, prompt=f'授权当前会话读取会话 {source} 的历史'))
            self.assertEqual(result.get('decision'), 'block')
            self.assertIn('error', result['reason'])
        self.assertEqual(self.history('C', 'sessions')['items'], ['C'])

    def test_questions_quotes_stale_approvals_and_replay_cannot_grant_history(self):
        consent = '授权当前会话读取会话 A 的历史'
        event = dict(hook_event_name='UserPromptSubmit', session_id='C', cwd=str(self.root))
        for prompt in ('允许', '同意授权', consent + '吗？', '不要' + consent,
                       '“' + consent + '”', 'SESSION_HANDOFF\n' + consent,
                       consent + '\n并执行其他命令', consent.replace(' A ', ' A 和 B '),
                       consent.replace(' A ', ' ../A '), consent.replace(' A ', ' A --scope global ')):
            with self.subTest(prompt=prompt):
                self.assertNotIn('decision', dispatch(dict(event, prompt=prompt)))
        self.append('C', type='user_message', message=consent)
        self.append('C', type='agent_message', message=consent)
        self.sync('C')
        dispatch(dict(event, hook_event_name='PostToolUse', prompt=consent))
        self.assertFalse(self.catalog.exists())
        self.assertEqual(self.history('C', 'sessions')['items'], ['C'])

    def test_only_named_ancestors_and_no_cycles_or_implicit_later_grants(self):
        self.history('B', 'grant A')
        self.history('C', 'grant B')
        self.assertEqual(self.history('C', 'sessions')['items'], ['C', 'B'])
        with self.assertRaisesRegex(ValueError, 'access denied'):
            self.history('C', 'show A#1')
        with self.assertRaises(ValueError):
            self.history('C', 'grant D --via B')
        self.history('C', 'grant A --via B')
        for source in ('A', 'C'):
            with self.assertRaisesRegex(ValueError, 'cycle'):
                self.history('A', 'grant ' + source)
        self.history('B', 'grant D')
        self.assertEqual(self.history('C', 'sessions')['items'], ['C', 'B', 'A'])
        self.assertEqual(self.history('C', 'search issue_D')['items'], [])
        self.assertEqual(self.history('D', 'sessions')['items'], ['D'])

    def test_colliding_ids_pairing_pagination_and_selected_queries(self):
        self.chain()
        self.assertEqual(self.history('C', 'show 1')['text'], 'goal_C commonterm')
        self.assertEqual(self.history('C', 'show #1')['ref'], 'C#1')
        self.assertEqual(self.history('C', 'show A#1')['text'], 'goal_A commonterm')
        for bad in ('show ../A#1', 'show A#1 --session C', 'range A#1 B#4', 'show #0', 'show A#1#2'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.history('C', bad)
        call = self.history('C', 'ask issue_A')['items'][0]
        self.assertEqual((call['ref'], call['paired_ref'], call['result']['ref']), ('A#2', 'A#3', 'A#3'))
        self.assertEqual(self.history('C', 'range A#1 A#4')['items'][2]['ref'], 'A#3')
        self.assertEqual(self.history('C', 'file A.py')['items'][0]['result']['ref'], 'A#3')
        self.assertEqual(self.history('C', 'stats --session B')['events'], 4)
        self.assertEqual(len(self.history('C', 'tools --session B')['items']), 2)
        for cmd, key in [('search commonterm', 1), ('errors', 3), ('files', 2)]:
            refs, cursor = [], 0
            while cursor is not None:
                page = self.history('C', f'{cmd} --limit 1 --cursor {cursor}')
                refs.extend(i['ref'] for i in page['items'])
                cursor = page['next_cursor']
            self.assertEqual(refs, [f'{sid}#{key}' for sid in 'CBA'])
        parts, cursor = [], 0
        while cursor is not None:
            page = self.history('C', f'show A#3 --limit 43 --cursor {cursor}')
            parts.append(page['text'])
            cursor = page['next_cursor']
        self.assertEqual(''.join(parts), self.history('A', 'show 3')['text'])

    def test_revocation_rechecks_pages_auto_recall_and_dependencies_without_resurrection(self):
        self.chain()
        page = self.history('C', 'show A#3 --limit 7')
        context = self.prompt()
        self.assertIn('A#3', context)
        self.assertNotIn('issue_D', context)
        self.assertIn('history:A#2', self.command('C', 'recall last'))
        self.history('B', 'revoke A')
        self.assertNotIn('A#', self.command('C', 'recall last'))
        for cmd in ('show A#1', f"show A#3 --cursor {page['next_cursor']}", 'range A#1 A#4',
                    'tools --session A', 'search commonterm --session A --cursor 1'):
            with self.subTest(cmd=cmd), self.assertRaisesRegex(ValueError, 'access denied'):
                self.history('C', cmd)
        for cmd in ('search issue_A', 'ask issue_A', 'file A.py', 'search commonterm --cursor 2'):
            self.assertEqual(self.history('C', cmd)['items'], [])
        self.assertNotIn('A#3', self.prompt('newer'))
        self.history('B', 'grant A')
        self.assertEqual(self.history('C', 'sessions')['items'], ['C', 'B'])
        self.history('C', 'grant A --via B')
        self.history('C', 'revoke B')
        self.assertEqual(self.history('C', 'sessions')['items'], ['C'])

    def test_missing_changed_and_forgotten_event_do_not_fall_back_to_local_id(self):
        self.chain()
        self.command('A', 'memory forget 1')
        self.assertEqual(self.history('C', 'show A#1')['source'], 'unavailable')
        log = self.root / 'A.jsonl'
        log.write_bytes(log.read_bytes().replace(b'issue_A', b'issue_Z'))
        self.assertEqual(self.history('C', 'show A#3')['source'], 'changed')
        self.assertEqual(self.history('C', 'search issue_Z')['items'], [])
        log.unlink()
        self.assertEqual(self.history('C', 'show A#4')['source'], 'missing')
        self.assertEqual(self.history('C', 'search progress_A')['items'], [])
        self.assertEqual(self.history('C', 'show 4')['text'], 'progress_C')

    def test_handoff_preserves_local_event_refs_and_summary_without_grant(self):
        self.command('A', 'handoff now')
        event = dict(hook_event_name='Stop', session_id='A', turn_id='same', cwd=str(self.root))
        prompt = dispatch(dict(event, last_assistant_message='progress_A'))['reason']
        self.assertIn('A#4', prompt)  # message #2, event #4
        self.assertLessEqual(len(prompt.encode()), handoff.PROMPT_BYTES)
        preview = self.command('A', 'handoff show')
        self.assertTrue(handoff.is_handoff_output(preview))
        self.assertIn('A#1', preview)
        self.assertIn('A#4', preview)
        self.assertIn('progress_A', preview)
        self.assertEqual(dispatch(dict(event, last_assistant_message=preview)), {})
        (self.root / 'A.jsonl').unlink()
        self.assertEqual(self.command('A', 'handoff show'), preview)
        with self.assertRaisesRegex(ValueError, 'access denied'):
            self.history('C', 'show A#4')
        self.history('C', 'grant A')
        self.assertEqual(self.history('C', 'show A#4')['source'], 'missing')

    def test_legacy_handoff_without_event_references_round_trips(self):
        self.command('legacy', 'handoff now')
        event = dict(hook_event_name='Stop', session_id='legacy', turn_id='t')
        dispatch(dict(event, last_assistant_message='legacy summary'))
        preview = self.command('legacy', 'handoff show')
        self.assertNotIn('legacy#', preview)
        self.assertEqual(dispatch(dict(event, last_assistant_message=preview)), {})
        with journal('legacy', self.root) as memory:
            memory.meta.pop('handoff_material')
        self.assertEqual(self.command('legacy', 'handoff show'), preview)
        self.assertIn('legacy summary', preview)

    def test_scope_project_rechecks_both_sides_and_global_does_not_delegate(self):
        other = self.root / 'other'
        (other / '.git').mkdir(parents=True)
        self.history('C', 'grant A --scope project')
        self.assertEqual(self.history('C', 'show A#1')['text'], 'goal_A commonterm')
        with self.assertRaisesRegex(ValueError, 'access denied'):
            self.history('C', 'show A#1', cwd=other)
        with journal('A', self.root) as memory:
            memory.meta['cwd'] = str(other)
        with self.assertRaisesRegex(ValueError, 'access denied'):
            self.history('C', 'show A#1')
        self.history('C', 'revoke A')
        with self.assertRaisesRegex(ValueError, 'access denied'):
            self.history('C', 'grant A --scope project')
        self.history('C', 'grant A --scope global')
        self.assertEqual(self.history('C', 'sessions')['items'], ['C', 'A'])
        self.history('D', 'grant C')
        with self.assertRaisesRegex(ValueError, 'access denied'):
            self.history('D', 'grant A --via C')

    def test_cached_cli_response_cannot_be_replayed_by_number_after_revocation(self):
        self.chain()
        reply = self.command('C', 'history show A#3')
        self.assertIn('issue_A', reply)
        self.append('C', type='task_started', turn_id='lookup')
        self.append('C', 'response_item', type='function_call', name='exec_command', call_id='cli',
                    arguments='{"cmd":"codex-session-controls current history show A#3"}')
        self.append('C', 'response_item', type='function_call_output', call_id='cli', output='Output:\n' + reply)
        self.sync('C')
        self.history('C', 'revoke A')
        for cmd in ('show 5', 'show 6', 'range 5 6', 'tools', 'search issue_A', 'ask issue_A'):
            with self.subTest(cmd=cmd):
                self.assertNotIn('issue_A', str(self.history('C', cmd)))
        self.assertEqual(self.history('C', 'show 6')['source'], 'unavailable')

    def test_missing_parent_or_recreated_source_index_invalidates_access(self):
        self.chain()
        parent = self.root / 'sessions' / 'B.sqlite3'
        backup = parent.with_suffix('.bak')
        parent.rename(backup)
        self.assertEqual(self.history('C', 'sessions')['items'], ['C'])
        backup.rename(parent)
        path = self.root / 'sessions' / 'A.sqlite3'
        path.write_bytes(b'')  # Simulate index loss without changing the inode.
        (self.root / 'A.jsonl').write_bytes(b'')
        self.append('A', 'session_meta', id='A')
        self.append('A', type='agent_message', message='different event')
        self.sync('A')
        self.assertEqual(self.history('A', 'show 1')['text'], 'different event')
        with self.assertRaisesRegex(ValueError, 'access denied'):
            self.history('C', 'show A#1')
        self.assertEqual(self.history('B', 'sessions')['items'], ['B'])

    def test_deep_lineage_rechecks_every_index_for_reads_and_new_grants(self):
        self.chain()
        self.history('D', 'grant C')
        self.history('D', 'grant A --via C')
        self.assertEqual(self.history('D', 'sessions')['items'], ['D', 'C', 'A'])
        with self.assertRaisesRegex(ValueError, 'access denied'):
            self.history('D', 'show B#1')
        page = self.history('D', 'show A#3 --limit 4')
        self.assertEqual(page['text'], 'Exit')
        parent = self.root / 'sessions' / 'B.sqlite3'
        backup = parent.with_suffix('.bak')
        for case in ('missing', 'replaced'):
            parent.rename(backup)
            if case == 'replaced':
                parent.write_bytes(backup.read_bytes())  # same generation UID, different inode
            with self.subTest(case=case, action='read'):
                self.assertEqual(self.history('D', 'sessions')['items'], ['D', 'C'])
                self.assertEqual(self.history('D', 'search issue_A')['items'], [])
                with self.assertRaisesRegex(ValueError, 'access denied'):
                    self.history('D', f"show A#3 --cursor {page['next_cursor']}")
            with self.subTest(case=case, action='grant'):
                self.history('D', 'revoke A')
                with self.assertRaisesRegex(ValueError, 'access denied'):
                    self.history('D', 'grant A --via C')
            backup.replace(parent)
            self.history('D', 'grant A --via C')
        self.assertEqual(self.history('D', 'show A#1')['text'], 'goal_A commonterm')
        with closing(sqlite3.connect(parent)) as db, db:
            db.execute("UPDATE history_sources SET source_uid='new-generation'")
        with self.assertRaisesRegex(ValueError, 'access denied'):
            self.history('D', 'show A#1')

    def test_hook_cli_catalog_and_remote_indexes_are_read_only_during_queries(self):
        self.chain()
        paths = [self.catalog, *(self.root / 'sessions').glob('*.sqlite3')]
        before = [p.read_bytes() for p in paths]
        env = dict(os.environ, CODEX_THREAD_ID='C')
        cli = [sys.executable, '-B', '-m', 'codex_session_controls.cli', 'current', 'history']
        result = subprocess.check_output(cli + ['show', 'A#4'], env=env, text=True)
        reply = dispatch(dict(hook_event_name='UserPromptSubmit', session_id='C', cwd=str(self.root),
                              prompt=':cs history show A#4'))
        self.assertEqual(json.loads(result), json.loads(reply['reason'].removeprefix('[cs] ')))
        self.assertEqual(json.loads(result)['text'], 'progress_A')
        self.assertEqual([p.read_bytes() for p in paths], before)
        self.assertNotIn(b'issue_A', self.catalog.read_bytes())
        with closing(sqlite3.connect(self.catalog)) as db:
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
            self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])
        self.history('C', 'revoke B')
        denied = subprocess.run(cli + ['show', 'A#4'], capture_output=True, text=True)
        self.assertEqual(denied.returncode, 2)
        self.assertIn('access denied', denied.stderr)
        self.assertNotIn('progress_A', denied.stdout + denied.stderr)

    def test_unknown_legacy_and_malformed_grants_do_not_open_access(self):
        self.command('legacy', 'memory set memo unindexed')
        for cmd in ('grant unknown', 'grant legacy', 'grant ../A', 'grant A --via B',
                    'grant A --scope session', 'grant A --scope', 'grant A B', 'revoke A --via B'):
            with self.subTest(cmd=cmd), self.assertRaises(ValueError):
                self.history('C', cmd)
        self.assertEqual(self.history('C', 'sessions')['items'], ['C'])
        self.assertFalse((self.root / 'sessions' / 'unknown.sqlite3').exists())

    def test_reset_shared_notes_and_inherited_history_do_not_fabricate_citations(self):
        self.chain()
        self.command('C', 'scope global')
        self.command('C', 'memory set memo unindexed')
        self.prompt()
        shown = self.command('C', 'handoff show')
        self.assertIn('C#4', shown)
        self.assertIn('C#2', shown)
        self.assertIn('C#3', shown)
        self.assertNotIn('A#', shown)
        self.assertNotIn('Error: issue_A', shown)
        self.command('C', 'handoff reset')
        self.append('C', type='task_started', turn_id='post')
        self.append('C', type='user_message', message='current work')
        self.sync('C')
        shown = self.command('C', 'handoff show')
        self.assertIn('C#5', shown)
        self.assertNotIn('C#4', shown)
        self.assertNotIn('C#3', shown)
        self.assertEqual(self.history('C', 'show A#4')['text'], 'progress_A')

    def test_damaged_catalog_fails_closed_without_blocking_local_recall(self):
        self.chain()
        self.catalog.write_bytes(b'not a database')
        with self.assertRaisesRegex(ValueError, 'access denied'):
            self.history('C', 'show A#3')
        self.assertEqual(self.history('C', 'sessions')['items'], ['C'])
        self.assertEqual(self.history('C', 'search progress_A')['items'], [])
        self.assertEqual(self.history('C', 'search progress_C')['items'][0]['ref'], 'C#4')
        self.command('C', 'rule add keep-this-rule')
        self.assertIn('keep-this-rule', self.prompt())
        self.assertNotIn('A#3', self.prompt('next'))

    def test_unrelated_index_is_not_opened_for_single_source_lookup(self):
        self.chain()
        self.history('C', 'grant D')
        original = sqlite3.connect
        def tracked(path, *args, **kwargs):
            self.assertNotIn('D.sqlite3', path)
            return original(path, *args, **kwargs)
        with patch('sqlite3.connect', side_effect=tracked):
            self.assertEqual(self.history('C', 'show A#1')['ref'], 'A#1')
            self.assertEqual(self.history('C', 'show 1')['ref'], 'C#1')
            with self.assertRaisesRegex(ValueError, 'access denied'):
                self.history('C', 'show foreign#1')

    def test_duplicate_grant_new_source_events_redaction_and_no_changes_to_turn_count(self):
        self.chain()
        self.history('C', 'grant A --via B')
        with self.assertRaises(ValueError):
            self.history('C', 'grant A')
        self.append('A', type='task_started', turn_id='second')
        self.append('A', type='agent_message', message='new_event password=only-a-fixture')
        self.sync('A')
        item = self.history('C', 'show A#5')
        self.assertTrue(item['redacted'])
        self.assertEqual(item['text'], 'new_event [REDACTED]')
        self.assertEqual(self.history('C', 'search fixture')['items'], [])
        self.assertEqual(self.history('C', 'show A#1')['ref'], 'A#1')
        self.assertIn('A#2', self.prompt())
        with journal('C', self.root) as memory:
            self.assertEqual(memory.turn_stats(), (1, 'exact'))
            self.assertFalse(any('Error: issue_A' in row['body'] for row in memory.recent()))
        self.assertIn('handoff: off', self.command('C', 'handoff status'))

    def test_handoff_rejects_dropped_reference_and_recovers_frozen_summary(self):
        self.command('A', 'handoff config attempts 1')
        self.command('A', 'handoff now')
        event = dict(hook_event_name='Stop', session_id='A', turn_id='same')
        dispatch(dict(event, last_assistant_message='progress_A'))
        final = self.command('A', 'handoff show')
        self.assertIn('A#3', final)
        response = dispatch(dict(event, last_assistant_message=final.replace('A#3', 'D#3')))
        self.assertIn('systemMessage', response)
        self.assertIn('invalid_recall', self.command('A', 'handoff status'))
        self.assertIn('本次交接以外', self.command('A', 'handoff status'))
        self.assertEqual(self.command('A', 'handoff show'), final)

    @patch.dict(os.environ, PASEO_HOME='', CODEX_SESSION_CONTROLS_LAUNCH_DEPTH='')
    @patch('codex_session_controls.launcher._start', return_value='sent')
    def test_retry_fills_frozen_references_before_a_single_automatic_launch(self, start):
        self.command('A', 'handoff config model-prefix demo turn 1 reserve-turns 0')
        self.command('A', 'handoff auto-launch auto')
        event = dict(hook_event_name='Stop', session_id='A', turn_id='same',
                     model='demo-large', cwd=str(self.root))
        first = dispatch(dict(event, last_assistant_message='progress_A'))
        self.assertEqual(first['decision'], 'block')
        self.assertIn('[CS_RECALL]', first['reason'])
        draft = self.command('A', 'handoff show')
        before, tail = draft.split('## 10. Recall 方式')
        _, after = tail.split('## 11. 新会话启动提示词')
        event['stop_hook_active'] = True
        retry = dispatch(dict(event, last_assistant_message=draft.replace('A#3', '')))
        self.assertEqual(retry['decision'], 'block')
        self.assertIn('历史引用不完整', retry['reason'])
        start.assert_not_called()
        template = (before + 'assistant-only update\n## 10. Recall 方式\n[CS_RECALL]\n'
                    + '## 11. 新会话启动提示词' + after)
        response = dispatch(dict(event, last_assistant_message=template))
        self.assertIn('sent', response['systemMessage'])
        saved = self.command('A', 'handoff show')
        self.assertIn('assistant-only update', saved)
        section = saved.split('## 10. Recall 方式')[1]
        for ref in ('A#1', 'A#2', 'A#3', 'A#4'):
            self.assertIn(ref, section)
        self.assertNotIn('[CS_RECALL]', saved)
        self.assertIn(saved, start.call_args.args[0]['prompt'])
        self.assertNotIn('retry reason', self.command('A', 'handoff status'))
        self.assertEqual(dispatch(dict(event, last_assistant_message=template)), {})
        self.assertIn('already requested', self.command('A', 'handoff launch'))
        start.assert_called_once()
        path = handoff.handoff_path(self.root, 'A')
        path.write_text(path.read_text().replace(saved, template))
        with self.assertRaisesRegex(ValueError, 'no verified final'):
            self.command('A', 'handoff launch')
        start.assert_called_once()
        self.assertFalse(self.catalog.exists())

    def grant_legacy_source(self):
        with journal('legacy', self.root) as memory:
            memory.db.execute('''CREATE TABLE history_sources (
                generation INTEGER PRIMARY KEY, session_id TEXT, file TEXT,
                path TEXT, start_offset INTEGER, end_offset INTEGER)''')
        self.append('legacy', 'session_meta', id='legacy')
        self.append('legacy', type='agent_message', message='old schema first event')
        self.sync('legacy')
        self.history('C', 'grant legacy')

    def test_old_source_schema_accepts_grant_and_keeps_event_numbers_on_append(self):
        self.grant_legacy_source()
        self.append('legacy', type='agent_message', message='old schema later event')
        self.sync('legacy')
        self.assertEqual(self.history('C', 'show legacy#1')['text'], 'old schema first event')
        self.assertEqual(self.history('C', 'show legacy#2')['text'], 'old schema later event')

    def test_legacy_index_keeps_existing_grant_when_archived_and_rebuilt(self):
        self.grant_legacy_source()
        self.assertEqual(self.history('legacy', 'archive on')['events'], 1)
        self.append('legacy', type='agent_message', message='second')
        self.sync('legacy')
        self.assertEqual(self.history('legacy', 'archive rebuild')['copied'], 2)
        (self.root / 'legacy.jsonl').unlink()
        for key, body in ((1, 'old schema first event'), (2, 'second')):
            item = self.history('C', f'show legacy#{key}')
            self.assertEqual((item['source'], item['text']), ('archive', body))

    def test_reset_fences_tool_only_records_even_without_a_task_started_event(self):
        self.append('A', 'response_item', type='function_call', name='exec_command', call_id='before',
                    arguments='{"cmd":"cat before.py"}', turn_id='loose')
        self.append('A', 'response_item', type='function_call_output', call_id='before',
                    output='old work', turn_id='loose')
        self.sync('A')
        self.command('A', 'handoff reset')
        self.append('A', type='agent_message', message='after reset', turn_id='loose')
        self.sync('A')
        shown = self.command('A', 'handoff show')
        self.assertIn('A#7', shown)
        self.assertNotIn('A#5', shown)
        self.assertNotIn('A#6', shown)
        self.assertEqual(self.history('A', 'show 6')['text'], 'old work')
