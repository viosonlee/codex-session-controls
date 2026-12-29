import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from codex_session_controls.commands import execute_command
from codex_session_controls.hook import dispatch
from codex_session_controls.install import install, registered, uninstall
from codex_session_controls.lifecycle import EVENTS, MAX_BYTES, handle
from codex_session_controls.memory import Memory, database, journal
from codex_session_controls.state import load_state, session_path
from codex_session_controls.transcript import sync_usage


class MemoryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.log = self.root / 'rollout.jsonl'

    def command(self, args, sid='one', cwd=None):
        return execute_command(sid, args, self.root, cwd=cwd or self.root)

    def append(self, kind, *, metadata=None, timestamp=None, **payload):
        with self.log.open('a') as stream:
            entry = {'type': kind, 'payload': payload, 'metadata': metadata, 'timestamp': timestamp}
            print(json.dumps(entry), file=stream)

    def event(self, name, sid='one', **kwargs):
        event = dict(hook_event_name=name, session_id=sid, cwd=str(self.root), **kwargs)
        output = handle(event, self.root)
        if not output:
            return ''
        self.assertEqual(output['hookSpecificOutput']['hookEventName'], name)
        return output['hookSpecificOutput']['additionalContext']

    def test_first_event_freezes_defaults_and_respects_legacy_settings(self):
        self.event('SessionStart', source='startup')
        self.command('default off')
        self.assertEqual(load_state('one', self.root).compression.mode, 'hybrid')
        self.assertEqual(self.event('UserPromptSubmit', 'two', prompt='do not save'), '')
        self.assertIn('messages: 0', self.command('recall stats', 'two'))
        session_path('old', self.root).write_text(json.dumps(dict(schema=1, recall=False,
            compression={'mode': 'replies', 'reply_threshold': 9})))
        self.command('rule add 说中文', 'old')
        self.assertFalse(load_state('old', self.root).recall)
        self.assertIn('说中文', self.event('UserPromptSubmit', 'old', prompt='hello'))
        self.assertIn('every 9', self.command('status', 'old'))

    def test_reply_threshold_dedup_and_resume(self):
        self.command('replies 2 keep 1')
        self.command('rule add 只使用标准库')
        for turn in ('a', 'b'):
            self.event('UserPromptSubmit', prompt=f'消息{turn}', turn_id=turn)
            for _ in range(2):
                self.event('Stop', last_assistant_message=f'结果{turn}', turn_id=turn)
        self.assertIn('replies through message #4', self.command('snapshot list'))
        self.event('PreCompact')
        context = self.event('SessionStart', source='compact')
        self.assertIn('结果b', context)
        self.assertIn('消息a', context)
        self.assertIn('只使用标准库', context)
        self.assertEqual(self.event('SessionStart', source='resume'), '')
        self.assertEqual(self.event('UserPromptSubmit', prompt='unrelated'), '')
        self.assertIn('只使用标准库', self.event('UserPromptSubmit', prompt='hello'))
        self.assertIn('snapshots: 1', self.command('recall stats'))

    def test_transcript_cursor_context_threshold_and_partial_tail(self):
        self.command('context 80')
        def line(kind, **payload):
            return json.dumps({'type': kind, 'payload': payload}) + '\n'
        def msg(role, text, **fields):
            return line('response_item', type='message', role=role, content=[{'type':'input_text','text':text}], **fields)
        tail = msg('assistant', 'real answer')
        self.log.write_text(line('event_msg', type='task_started', turn_id='a') + msg('developer','secret') +
                            msg('user','<environment_context>') + msg('user', 'version 3.10') +
                            msg('assistant','comment',phase='commentary') + msg('assistant','synthetic') +
                            line('token_usage_record') + line('event_msg',type='token_count') +
                            line('compacted') + 'malformed\n' + line('event_msg',type='token_count',info={
                                'model_context_window':10000,'last_token_usage':{'total_tokens':8000}}) + tail[:20])
        self.event('Stop', transcript_path=str(self.log))
        self.assertIn('context through message #1', self.command('snapshot list'))
        with self.log.open('a') as f:
            f.write(tail[20:])
        for _ in range(2):
            self.event('Stop', turn_id='a', transcript_path=str(self.log), last_assistant_message='real answer')
        self.assertIn('messages: 2, snapshots: 1', self.command('recall stats'))
        self.assertIn('real answer', self.command('memory list'))
        self.command('off')
        with self.log.open('a') as f:
            f.write(msg('user','paused'))
        self.event('Stop', transcript_path=str(self.log))
        self.command('on')
        self.event('PreCompact', transcript_path=str(self.log))
        self.assertNotIn('paused', self.command('memory list'))

    def test_usage_reuses_latest_window_when_record_omits_it(self):
        from codex_session_controls.transcript import _update_usage
        with journal('one', self.root) as memory:
            _update_usage(memory, {'last_token_usage': {'total_tokens': 50},
                                   'model_context_window': 100})
            _update_usage(memory, {'last_token_usage': {'total_tokens': 75}})
            self.assertEqual(memory.meta['last_total_tokens'], 75)
            self.assertEqual(memory.meta['last_context_window'], 100)
            self.assertEqual(memory.meta['percent'], 75)
            self.assertEqual(memory.meta['remaining'], 25)

    def test_aborted_turn_is_excluded_until_a_new_attempt_starts(self):
        self.append('event_msg', type='task_started', turn_id='aborted')
        self.append('event_msg', type='agent_message', message='partial')
        self.append('event_msg', type='turn_aborted', turn_id='aborted')
        self.event('Stop', transcript_path=str(self.log))
        with journal('one', self.root) as memory:
            self.assertEqual(memory.turn_stats()[0], 0)
        self.append('event_msg', type='task_started', turn_id='retry')
        self.append('event_msg', type='agent_message', message='complete')
        self.event('Stop', transcript_path=str(self.log))
        with journal('one', self.root) as memory:
            self.assertEqual(memory.turn_stats()[0], 1)

    def test_missing_turn_id_quality(self):
        self.append('event_msg', type='agent_message', message='legacy response')
        self.event('Stop', transcript_path=str(self.log))
        with journal('one', self.root) as memory:
            turns, quality = memory.turn_stats()
            self.assertEqual(turns, 1)
            self.assertNotEqual(quality, 'exact')

    def test_chinese_code_search_modes_and_isolation(self):
        self.command('memory set 数据库 数据库连接使用异步函数_open_db')
        self.assertIn('异步', self.command('memory search _open_db'))
        self.assertIn('异步', self.command('memory search 数据库连接'))
        self.command('recall passive')
        self.assertEqual(self.event('UserPromptSubmit', prompt='实现数据库连接'), '')
        self.assertIn('异步', self.event('UserPromptSubmit', prompt='之前的数据库连接方式'))
        self.assertIn('session:1', self.command('recall last'))
        self.assertNotIn('异步', self.event('UserPromptSubmit', 'two', prompt='之前的数据库连接方式'))
        self.command('recall off')
        self.assertEqual(self.event('UserPromptSubmit', prompt='之前的数据库连接方式'), '')
        self.assertEqual(self.event('SessionStart', source='compact'), '')
        self.command('recall deep')
        self.assertIn('异步', self.event('UserPromptSubmit', prompt='数据库连接'))

    def test_interrupted_paused_turn_and_resume_via_hook(self):
        def prompt(text, turn):
            return dispatch(dict(hook_event_name='UserPromptSubmit', session_id='one',
                                 turn_id=turn, prompt=text, transcript_path=str(self.log)))

        with patch.dict(os.environ, CODEX_SESSION_CONTROLS_HOME=str(self.root)):
            self.append('session_meta', id='one')
            prompt('original', 'a')
            self.assertEqual(prompt(':cs off', 'off')['decision'], 'block')
            self.append('event_msg', type='task_started', turn_id='b')
            self.assertEqual(prompt('paused NeptuneService', 'b'), {})
            self.append('event_msg', type='user_message', message='paused NeptuneService')
            self.append('event_msg', type='turn_aborted', turn_id='b')
            self.assertEqual(prompt(':cs on', 'on')['decision'], 'block')
            self.append('event_msg', type='task_started', turn_id='c')
            self.append('event_msg', type='user_message', message='after resume')
            self.assertEqual(prompt('previous NeptuneService?', 'd'), {})
        listing = self.command('memory list')
        self.assertNotIn('paused NeptuneService', listing)
        self.assertIn('original', listing)
        self.assertIn('after resume', listing)

    def test_policy_switch_skips_paused_tail_without_command_path(self):
        for policy in ('replies 2', 'hybrid 2 80', 'context 90', 'reset'):
            with self.subTest(policy=policy):
                self.command('off')
                self.log.touch()
                self.event('UserPromptSubmit', prompt='paused', transcript_path=str(self.log))
                self.append('event_msg', type='user_message', message='paused')
                self.command(policy)
                self.append('event_msg', type='user_message', message=policy)
                self.event('Stop', transcript_path=str(self.log))
                self.assertNotIn('paused', self.command('memory list'))
                self.assertIn(policy, self.command('memory list'))

    def test_late_paused_turn_and_replaced_rollout(self):
        self.command('off')
        self.append('session_meta', id='one')
        self.append('event_msg', type='task_started', turn_id='paused')
        self.event('UserPromptSubmit', turn_id='paused', prompt='hidden', transcript_path=str(self.log))
        self.command('on')
        self.append('event_msg', type='user_message', message='hidden')
        self.append('event_msg', type='turn_aborted', turn_id='paused')
        self.event('Stop', turn_id='paused', last_assistant_message='hidden reply', transcript_path=str(self.log))
        self.assertIn('messages: 0', self.command('recall stats'))
        replacement = self.root / 'new-rollout.jsonl'
        replacement.write_bytes(self.log.read_bytes())
        replacement.replace(self.log)
        self.append('event_msg', type='user_message', message='before', timestamp='2000-01-01T00:00:00Z')
        self.append('event_msg', type='user_message', message='after', timestamp='2100-01-01T00:00:00Z')
        self.event('Stop', transcript_path=str(self.log))
        self.assertIn('messages: 1', self.command('recall stats'))
        self.assertIn('after', self.command('memory list'))

    def test_unavailable_log_defers_skipping_paused_history(self):
        self.command('off')
        self.event('UserPromptSubmit', prompt='paused')
        self.append('event_msg', type='user_message', message='paused')
        with patch('codex_session_controls.transcript.find_rollout', return_value=None):
            self.command('on')
        self.event('UserPromptSubmit', prompt='current', transcript_path=str(self.log))
        self.append('event_msg', type='agent_message', message='after resume')
        self.event('Stop', transcript_path=str(self.log))
        listing = self.command('memory list')
        self.assertNotIn('paused', listing)
        self.assertIn('current', listing)
        self.assertIn('after resume', listing)

    def test_fork_checks_first_header_across_syncs_and_rejects_wrong_owner(self):
        self.command('rule add fixed-rule')
        self.append('session_meta', id='one', forked_from_id='parent')
        self.event('Stop', transcript_path=str(self.log))
        self.append('session_meta', id='parent')
        self.append('event_msg', type='user_message', message='inherited')
        context = self.event('UserPromptSubmit', prompt='next', transcript_path=str(self.log))
        self.assertIn('fixed-rule', context)
        self.assertIn('inherited', self.command('memory list'))
        with self.assertRaisesRegex(ValueError, 'session mismatch'):
            self.event('Stop', 'parent', transcript_path=str(self.log))
        self.assertIn('messages: 0', self.command('recall stats', 'parent'))

    def test_media_wrappers_deduplicate_with_prompt_and_stay_forgotten(self):
        content = [
            {'type': 'input_text', 'text': 'inspect '},
            {'type': 'input_text', 'text': '<image name=[Image #1] path="/tmp/demo.png">'},
            {'type': 'input_image', 'image_url': 'data:image/png;base64,AA=='},
            {'type': 'input_text', 'text': '</image>'},
            {'type': 'input_text', 'text': 'NeptuneService'},
        ]
        self.append('event_msg', type='task_started', turn_id='a')
        self.event('UserPromptSubmit', turn_id='a', prompt='inspect NeptuneService')
        self.append('response_item', type='message', role='user', content=content,
                    internal_chat_message_metadata_passthrough={'content_item_kinds': [
                        'user.text', 'images.wrapper', 'user.image', 'images.wrapper', 'user.text']})
        self.event('Stop', transcript_path=str(self.log))
        self.assertIn('messages: 1', self.command('recall stats'))
        self.command('memory forget 1')
        self.append('response_item', type='message', role='user', content=content)
        self.append('event_msg', type='user_message', message='inspect NeptuneService')
        self.event('Stop', transcript_path=str(self.log))
        self.assertEqual(self.command('memory search NeptuneService'), 'no matches')
        self.assertEqual(self.event('SessionStart', source='resume'), '')

    def test_existing_media_copies_share_forget_without_merging_turns_or_notes(self):
        with journal('one', self.root) as memory:
            memory.add('user', 'example', 'first')
            memory.add('user', 'example\n<image name=[Image #1] path="/tmp/demo.png">\n</image>', 'first')
            memory.add('user', 'example', 'second')
            memory.add('user', '<image>\n</image>\nexample', 'second')
            memory.add('user', 'literal\n<image>\n</image>', 'third')
            memory.add('note', 'old', label='db')
            memory.add('note', 'new', label='db')
            memory.meta.pop('media_linked')
        self.assertEqual(self.command('memory list').count('example'), 2)
        self.command('memory forget 2')
        self.assertEqual(self.command('memory list').count('example'), 1)
        self.command('memory forget 3')
        self.assertEqual(self.command('memory search example'), 'no matches')
        self.assertIn('literal', self.command('memory list'))
        self.command('memory forget 6')
        self.assertIn('new', self.command('memory show 7'))

    def test_compaction_output_split_from_marker_does_not_count_as_reply(self):
        self.command('replies 1')
        self.append('event_msg', type='user_message', message='task')
        self.append('response_item', type='message', role='assistant',
                    metadata={'compaction_output': True}, content=[{'type':'output_text','text':'synthetic'}])
        self.event('Stop', transcript_path=str(self.log))
        self.assertIn('messages: 1, snapshots: 0', self.command('recall stats'))
        self.append('compacted', message='summary')
        self.append('response_item', type='message', role='assistant', phase='final_answer',
                    content=[{'type':'output_text','text':'real answer'}])
        self.append('compacted', message='remote summary')
        context = self.event('SessionStart', source='compact', transcript_path=str(self.log))
        self.assertIn('real answer', context)
        self.assertNotIn('synthetic', context)

    def test_legacy_compaction_marker_arrives_after_sync(self):
        self.command('replies 1')
        self.append('event_msg', type='user_message', message='task')
        self.event('PreCompact', transcript_path=str(self.log))
        self.append('response_item', type='message', role='assistant',
                    content=[{'type': 'output_text', 'text': 'synthetic'}])
        self.append('token_usage_record')
        env = dict(os.environ, CODEX_SESSION_CONTROLS_HOME=str(self.root))
        result = subprocess.check_output([sys.executable, '-m', 'codex_session_controls.cli',
                                          'sync', 'one', '--transcript', str(self.log)], text=True, env=env)
        self.assertIn('messages: 1, snapshots: 1', result)
        self.append('compacted', message='summary')
        context = self.event('SessionStart', source='compact', transcript_path=str(self.log))
        self.assertIn('task', context)
        self.assertNotIn('synthetic', context)

    def test_passive_continuation_question_recalls_recent_messages(self):
        self.command('recall passive')
        self.event('Stop', last_assistant_message='Finished the migration')
        self.assertEqual(self.event('UserPromptSubmit', prompt='Run the migration'), '')
        output = self.event('UserPromptSubmit', prompt='Where did we leave off?')
        self.assertIn('Finished the migration', output)

    def test_manual_restore_waits_for_room_even_if_rules_fit(self):
        self.command('rule add fixed-rule')
        self.command('memory set db session-note')
        self.command('snapshot')
        self.command('restore 1')
        with journal('one', self.root) as memory:
            memory.meta['remaining'] = 500
        output = self.event('UserPromptSubmit', prompt='hello')
        self.assertIn('fixed-rule', output)
        self.assertNotIn('session-note', output)
        self.assertEqual(self.command('recall last'), 'no recall')
        with journal('one', self.root) as memory:
            memory.meta['remaining'] = 50000
        self.assertIn('session-note', self.event('UserPromptSubmit', prompt='next'))
        self.assertNotIn('session-note', self.event('UserPromptSubmit', prompt='next'))

    def test_compact_delivery_satisfies_queued_restore_only_once(self):
        self.command('memory set db session-note')
        self.command('snapshot')
        self.command('restore 1')
        with journal('one', self.root) as memory:
            memory.meta['remaining'] = 0
        self.assertEqual(self.event('UserPromptSubmit', prompt='hello'), '')
        self.assertIn('session-note', self.event('SessionStart', source='compact'))
        self.assertEqual(self.event('UserPromptSubmit', prompt='next'), '')
        self.assertEqual(self.event('UserPromptSubmit', prompt='next'), '')

    def test_fts_backfill_from_scan_only_and_after_switching_back(self):
        path = session_path('one', self.root).with_suffix('.sqlite3')
        with database(path) as db:
            if not db.execute("SELECT sqlite_compileoption_used('ENABLE_FTS5')").fetchone()[0]:
                self.skipTest('requires FTS5 to verify backfill')
            db.create_function('sqlite_compileoption_used', 1, lambda option: 0)
            memory = Memory(db)
            memory.add('note', 'NeptuneService', label='original')
        self.assertIn('NeptuneService', self.command('memory search original'))
        with journal('one', self.root) as memory:
            memory.fts = False
            memory.forget(1)
            memory.add('user', '改用数据库')
        self.assertIn('改用数据库', self.event('UserPromptSubmit', prompt='数据库'))
        with journal('one', self.root) as memory:
            self.assertIsNone(memory.db.execute('SELECT rowid FROM search_index WHERE rowid=1').fetchone())
            self.assertEqual(len(memory.search('数据库', 3, automatic=True)), 1)

    def test_manual_restore_versions_and_forget(self):
        self.command('memory set db 数据库采用SQLite')
        self.command('snapshot')
        self.command('memory set db 数据库改用PostgreSQL')
        self.assertIn('replaced by #2', self.command('memory show 1'))
        self.assertNotIn('SQLite', self.command('memory search 数据库'))
        self.command('snapshot')
        self.command('restore 2')
        output = self.event('UserPromptSubmit', prompt='ok')
        self.assertIn('PostgreSQL', output)
        self.assertNotIn('SQLite', output)
        self.assertEqual(self.event('UserPromptSubmit', prompt='ok'), '')
        self.command('memory forget 2')
        self.assertNotIn('PostgreSQL', self.event('SessionStart', source='compact'))
        with self.assertRaises(ValueError):
            self.command('memory show 2')

    def test_different_note_keys_can_share_one_body_in_every_scope(self):
        for scope in ('session', 'project', 'global'):
            with self.subTest(scope=scope):
                self.command('scope ' + scope)
                self.command('memory set primary SQLite')
                self.command('memory set backup SQLite')
                found = self.command('memory search SQLite')
                self.assertIn('primary SQLite', found)
                self.assertIn('backup SQLite', found)
                self.command('memory forget 1')
                self.assertIn('backup SQLite', self.command('memory list'))
                self.assertNotIn('primary', self.command('memory list'))

    def test_setting_note_to_previous_value_keeps_the_revision_chain(self):
        self.command('memory set db SQLite')
        self.command('memory set db PostgreSQL')
        self.assertIn('saved #3', self.command('memory set db SQLite'))
        self.assertIn('replaced by #2', self.command('memory show 1'))
        self.assertIn('replaced by #3', self.command('memory show 2'))
        self.assertIn('(active)', self.command('memory show 3'))
        self.assertEqual(self.command('memory list'), '#3 note db SQLite')
        self.assertEqual(self.command('memory search PostgreSQL'), 'no matches')

    def test_project_notes_are_explicit_and_scoped(self):
        (self.root / '.git').mkdir()
        (self.root / 'elsewhere' / '.git').mkdir(parents=True)
        self.command('scope project')
        self.command('memory set transport 连接协议必须使用WebSocket')
        self.event('UserPromptSubmit', prompt='这是一条私有消息')
        self.assertNotIn('WebSocket', self.command('memory list', 'two'))
        self.command('scope project', 'two')
        self.assertIn('WebSocket', self.event('UserPromptSubmit', 'two', prompt='连接协议'))
        self.assertNotIn('私有', self.command('memory list', 'two'))
        self.assertNotIn('WebSocket', self.command('memory list', 'two', self.root/'elsewhere'))

    def test_bounded_injection_and_no_fts_scan(self):
        with journal('one', self.root) as memory:
            for i in range(30):
                memory.add('user', f'{i} 数据库设计' + '汉'*600)
            memory.fts = False
            self.assertTrue(memory.search('数据库', 3))
        self.assertLessEqual(len(self.event('SessionStart', source='compact').encode()), MAX_BYTES)

    def test_paused_usage_sync_is_incremental_and_retries_partial_line(self):
        self.log.write_text(json.dumps({'type': 'event_msg', 'payload': {'type': 'token_count',
                           'info': {'last_token_usage': {'total_tokens': 12}}}}) + '\n')
        with journal('one', self.root) as memory:
            sync_usage(memory, self.log)
            self.assertEqual(memory.meta['last_total_tokens'], 12)
            first_offset = memory.meta['usage_cursor']['offset']
            with self.log.open('a') as stream:
                stream.write('{"type":"event_msg","payload":{"type":"token_count","info":{"last_token_usage":{"total_tokens":34}}}}')
            sync_usage(memory, self.log)
            self.assertEqual(memory.meta['last_total_tokens'], 12)
            with self.log.open('a') as stream:
                stream.write('\n')
            sync_usage(memory, self.log)
            self.assertEqual(memory.meta['last_total_tokens'], 34)
            self.assertGreater(memory.meta['usage_cursor']['offset'], first_offset)

    def test_cli_default_and_current(self):
        env = dict(os.environ, CODEX_SESSION_CONTROLS_HOME=str(self.root), CODEX_THREAD_ID='one')
        def cli(*args):
            return subprocess.check_output([sys.executable,'-m','codex_session_controls.cli',*args], text=True, env=env)
        cli('default', 'recall', 'passive')
        self.assertIn('passive', cli('current','status'))
        cli('current','on')
        self.assertIn('replies', cli('status'))
        self.log.write_text(json.dumps({'type':'event_msg','payload':{'type':'user_message','message':'imported'}}) + '\n')
        for _ in range(2):
            self.assertIn('messages: 1', cli('sync', '--transcript', str(self.log)))
        self.assertIn('imported', cli('current', 'memory', 'show', '1'))

    def test_installer_upgrades_and_preserves_unrelated_handlers(self):
        path, _ = install(self.root)
        original = json.loads(path.read_text())
        other = {'type': 'command', 'command': 'another-hook'}
        data = {'hooks': {'UserPromptSubmit': original['hooks']['UserPromptSubmit'],
                          'Stop': [{'hooks': [other]}]}}
        path.write_text(json.dumps(data))
        install(self.root)
        self.assertEqual(registered(self.root), list(EVENTS))
        uninstall(self.root)
        self.assertEqual(json.loads(path.read_text()), {'hooks': {'Stop': [{'hooks': [other]}]}})
