import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from codex_session_controls.commands import execute_command
from codex_session_controls.install import install, registered, uninstall
from codex_session_controls.lifecycle import EVENTS, MAX_BYTES, handle
from codex_session_controls.memory import journal
from codex_session_controls.state import load_state, session_path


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
