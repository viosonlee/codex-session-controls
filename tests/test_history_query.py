"""End-to-end recall of verified text from temporary synthetic logs."""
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
from codex_session_controls.memory import journal
from codex_session_controls.transcript import sync


class QueryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        env = patch.dict(os.environ, CODEX_HOME=str(self.root), CODEX_SESSION_CONTROLS_HOME=str(self.root),
                         CODEX_SESSION_CONTROLS_HISTORY='1')
        env.start()
        self.addCleanup(env.stop)
        self.log = self.root / 'synthetic.jsonl'
        self.add('session_meta', id='one')
        self.add('event_msg', type='task_started', turn_id='a')

    def add(self, record='response_item', **payload):
        with self.log.open('a', encoding='utf-8') as stream:
            print(json.dumps(dict(type=record, timestamp='2026-01-02T12:00:00Z', payload=payload),
                             ensure_ascii=False), file=stream)

    def sync(self):
        with journal('one', self.root) as memory:
            sync(memory, self.log, 'one')

    def query(self, command):
        return json.loads(execute_command('one', 'history ' + command, self.root))

    def test_exact_long_unicode_pages_and_upstream_truncation(self):
        body = '  开始\r\n' + '🧪  数据库\t\n' * 850 + '  \n'
        self.add(type='function_call_output', call_id='x', output=body, truncated=True)
        self.sync()
        parts, cursor = [], 0
        while cursor is not None:
            page = self.query(f'show 1 --cursor {cursor} --limit 501')
            self.assertTrue(page['untrusted'])
            self.assertEqual(page['integrity'], 'truncated')
            self.assertLessEqual(len(page['text']), 501)
            parts.append(page['text'])
            cursor = page['next_cursor']
            if cursor is not None:
                self.assertEqual(cursor, sum(map(len, parts)))
        self.assertEqual(''.join(parts), body)

    def test_modified_missing_and_replaced_sources_never_return_other_text(self):
        self.add(type='function_call_output', call_id='x', output='original')
        self.sync()
        data = self.log.read_bytes()
        self.log.write_bytes(data.replace(b'original', b'modified'))
        self.assertEqual(self.query('show 1')['source'], 'changed')
        self.assertEqual(self.query('search modified')['items'], [])
        self.log.unlink()
        self.assertEqual(self.query('show 1')['source'], 'missing')
        new = self.root / 'other'
        new.write_bytes(data.replace(b'one', b'two'))
        new.replace(self.log)
        self.assertEqual(self.query('show 1')['source'], 'changed')
        self.assertEqual(self.query('stats')['unavailable'], 1)

    def test_search_scope_range_and_message_forget(self):
        self.add('event_msg', type='user_message', message='数据库迁移')
        self.add('event_msg', type='agent_message', phase='commentary', message='检查 _open_db')
        self.add(type='function_call_output', call_id='x', output='数据库迁移已完成')
        self.sync()
        self.assertEqual({r['id'] for r in self.query('search 数据库迁移')['items']}, {1, 3})
        self.assertEqual(self.query('search _open_db')['items'][0]['id'], 2)
        page = self.query('range 1 3 --limit 2')
        self.assertEqual([r['id'] for r in page['items']], [1, 2])
        self.assertEqual(self.query(f"range 1 3 --cursor {page['next_cursor']}")['items'][0]['id'], 3)
        execute_command('one', 'memory forget 1', self.root)
        self.assertEqual(self.query('show 1')['source'], 'unavailable')
        execute_command('one', 'scope global', self.root)
        self.assertEqual(self.query('search 数据库')['items'][0]['id'], 3)
        self.assertEqual(self.query('sessions')['items'], ['one'])
        self.assertEqual(json.loads(execute_command('other', 'history stats', self.root))['events'], 0)
        for bad in ('show A#1', 'show -1', 'show 1 --limit 0', 'range 4 1', 'show 2 --cursor -2'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.query(bad)

    def test_tools_errors_files_and_no_current_disk_fallback(self):
        self.add(type='custom_tool_call', name='apply_patch', call_id='p',
                 input='*** Begin Patch\n*** Update File: main.py\n@@\n+historical\n*** End Patch')
        self.add(type='function_call', name='exec_command', call_id='r', arguments='{"cmd":"cat sample.txt"}')
        self.add(type='function_call_output', call_id='r', output='Process exited with code 1\nError: missing file')
        self.add(type='custom_tool_call_output', call_id='p', output='Exit code: 0\nupdated')
        self.add(type='function_call', name='exec_command', call_id='u', arguments='{"cmd":"pwd"}')
        self.sync()
        self.assertEqual(self.query('show 1')['result']['id'], 4)
        self.assertEqual([e['id'] for e in self.query('tools')['items']], [1, 2, 3, 4, 5])
        self.assertEqual([e['id'] for e in self.query('errors')['items']], [3])
        self.assertEqual(self.query('errors')['items'][0]['paired_id'], 2)
        (self.root / 'main.py').write_text('different current text')
        files = self.query('files')['items']
        self.assertEqual([(e['path'], e['status']) for e in files],
                         [('main.py', 'success'), ('sample.txt', 'failure')])
        patch_record = self.query('file main.py')['items'][0]
        self.assertIn('+historical', patch_record['preview'])
        self.assertNotIn('different current text', str(patch_record))
        self.assertEqual(self.query('file absent.py')['items'], [])

    def test_mask_before_paging_search_and_preview(self):
        private = 'fictional-value'
        self.add(type='function_call', name='run', call_id='x', arguments='{"password":"' + private + '"}')
        self.add(type='function_call_output', call_id='x', output='token=' + private)
        self.sync()
        for cmd in ('show 1', 'show 2 --cursor 4', 'tools', 'range 1 2', 'search fictional'):
            self.assertNotIn(private, str(self.query(cmd)))
        self.assertTrue(self.query('show 2')['redacted'])
        self.assertEqual(self.query('search fictional')['items'], [])

    def test_cli_hook_and_no_fts_fallback(self):
        self.add('event_msg', type='agent_message', message='数据库迁移已完成')
        self.sync()
        output = subprocess.check_output([sys.executable, '-B', '-m', 'codex_session_controls.cli',
                                          'command', 'one', 'history', 'show', '1'], text=True)
        self.assertEqual(json.loads(output)['text'], '数据库迁移已完成')
        result = dispatch(dict(hook_event_name='UserPromptSubmit', session_id='one', prompt=':cs history show 1'))
        self.assertEqual(result['decision'], 'block')
        self.assertIn('数据库迁移已完成', result['reason'])
        with patch('codex_session_controls.history_query._fts_ranks', return_value=None):
            self.assertEqual(self.query('search 数据库')['items'][0]['id'], 1)

    def test_read_only_query_and_coverage(self):
        self.assertEqual(self.query('stats')['events'], 0)
        self.assertFalse((self.root / 'sessions' / 'one.sqlite3').exists())
        self.add(type='message', role='assistant', phase='final_answer',
                 content=[dict(type='output_text', text=' 甲\n'), dict(type='output_text', text='乙 ')])
        self.sync()
        db = self.root / 'sessions' / 'one.sqlite3'
        before = db.read_bytes()
        self.assertEqual(self.query('show 1')['text'], ' 甲\n乙 ')
        self.assertEqual(self.query('stats')['coverage'][0]['end_offset'], self.log.stat().st_size)
        self.assertEqual(db.read_bytes(), before)

    def test_read_evidence_is_linked_and_missing_result_is_unknown(self):
        self.add(type='function_call', name='read_file', call_id='x', arguments='{"path":"old.py"}')
        self.add(type='function_call_output', call_id='x', output='old contents')
        self.add(type='function_call', name='write_file', call_id='y', arguments='{"path":"new.py"}')
        self.sync()
        read, write = self.query('files')['items']
        self.assertEqual(read['result']['preview'], 'old contents')
        self.assertEqual(write['status'], 'unknown')
        self.assertEqual(self.query('stats')['unpaired'], 1)
