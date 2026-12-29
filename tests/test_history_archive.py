"""Stage-five optional archive tests use only synthetic rollout files."""
import json
import os
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from codex_session_controls.commands import execute_command
from codex_session_controls.hook import dispatch
from codex_session_controls.memory import journal
from codex_session_controls.transcript import sync


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.log = self.root / 'one.jsonl'
        env = patch.dict(os.environ, CODEX_HOME=str(self.root),
                         CODEX_SESSION_CONTROLS_HOME=str(self.root),
                         CODEX_SESSION_CONTROLS_HISTORY='1')
        env.start()
        self.addCleanup(env.stop)
        self.add('session_meta', id='one')
        self.add(type='task_started', turn_id='t')

    def add(self, kind='event_msg', **payload):
        with self.log.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps({'type': kind, 'payload': payload,
                                     'timestamp': '2026-06-01T00:00:00Z'},
                                    ensure_ascii=False) + '\n')

    def sync(self, sid='one', log=None):
        with journal(sid, self.root) as memory:
            sync(memory, log or self.log, sid)

    def command(self, text, sid='one', cwd=None):
        return execute_command(sid, text, self.root, cwd=cwd or self.root)

    def archive_db(self, sid='one'):
        return self.root / 'history' / 'archives' / f'{sid}.sqlite3'

    def test_default_is_no_archive_and_explicit_archive_is_redacted(self):
        self.add(type='user_message', message='你好 password=archive-secret')
        self.add(type='agent_message', message='结果🧪')
        original = self.log.read_bytes()
        self.sync()
        self.assertFalse((self.root / 'history' / 'archives').exists())
        self.assertEqual(json.loads(self.command('history archive status'))['exists'], False)
        result = json.loads(self.command('history archive on'))
        self.assertEqual(result['events'], 2)
        self.assertEqual(self.log.read_bytes(), original)
        with closing(sqlite3.connect(self.archive_db())) as db:
            db.execute('BEGIN')
            rows = db.execute('SELECT text FROM archive_events ORDER BY id').fetchall()
        self.assertEqual([row[0] for row in rows], ['你好 [REDACTED]', '结果🧪'])
        self.assertNotIn(b'archive-secret', self.archive_db().read_bytes())

    def test_verified_rollout_takes_precedence_without_reading_the_archive(self):
        self.add(type='agent_message', message='优先使用原日志')
        self.sync()
        self.command('history archive on')
        with patch('codex_session_controls.archive.archive_path') as fallback:
            item = json.loads(self.command('history show 1'))
            self.assertEqual(item['source'], 'rollout')
            self.assertEqual(json.loads(self.command('history stats'))['archived'], 0)
            fallback.assert_not_called()
        self.log.write_bytes(self.log.read_bytes().replace('优先'.encode(), '变更'.encode()))
        item = json.loads(self.command('history show 1'))
        self.assertEqual(item['source'], 'archive')
        self.assertEqual(item['text'], '优先使用原日志')

    def test_fallback_reuses_one_readonly_connection_only_within_a_query(self):
        for i in range(5):
            self.add(type='agent_message', message=f'历史记录 {i}')
        self.sync()
        self.command('history archive on')
        self.log.unlink()
        with patch('sqlite3.connect', wraps=sqlite3.connect) as connect:
            page = json.loads(self.command('history search 历史记录'))
            self.assertEqual(len(page['items']), 5)
            calls = [c for c in connect.call_args_list if '/archives/' in str(c.args[0])]
            self.assertEqual(len(calls), 1)
            self.assertIn('mode=ro', str(calls[0].args[0]))
        with closing(sqlite3.connect(self.archive_db())) as db, db:
            db.execute("UPDATE archive_events SET text='changed' WHERE id=2")
        page = json.loads(self.command('history search 历史记录'))
        self.assertEqual({i['id'] for i in page['items']}, {1, 3, 4, 5})
        self.assertEqual(page['unavailable'], 1)

    def test_recreated_index_does_not_use_stale_archive_with_same_event_number(self):
        self.add(type='agent_message', message='old result')
        self.sync()
        self.command('history archive on')
        self.command('history archive off')
        (self.root / 'sessions' / 'one.sqlite3').unlink()
        self.log.write_bytes(self.log.read_bytes().replace(b'old result', b'new result'))
        self.sync()
        self.log.unlink()
        item = json.loads(self.command('history show 1'))
        self.assertEqual(item['source'], 'missing')
        self.assertEqual(item['text'], '')

    def test_missing_rollout_reads_verified_archive_with_unicode_pages_and_search(self):
        body = '开头🧪\n' + '数据库\t行 ' * 900
        self.add(type='function_call_output', call_id='x', output=body)
        self.sync()
        self.command('history archive on')
        original = self.log.read_bytes()
        self.log.unlink()
        parts, cursor = [], 0
        while cursor is not None:
            page = json.loads(self.command(f'history show 1 --cursor {cursor} --limit 301'))
            self.assertEqual(page['source'], 'archive')
            self.assertTrue(page['archived'])
            parts.append(page['text'])
            cursor = page['next_cursor']
        self.assertEqual(''.join(parts), body)
        self.assertEqual(json.loads(self.command('history search 数据库'))['items'][0]['source'], 'archive')
        self.assertNotEqual(self.log.exists(), True)
        self.assertEqual(original[:20], original[:20])

    def test_corruption_fails_closed_and_status_reports_invalid(self):
        self.add(type='agent_message', message='完整正文')
        self.sync()
        self.command('history archive on')
        self.log.unlink()
        with closing(sqlite3.connect(self.archive_db())) as db:
            db.execute('BEGIN')
            db.execute("UPDATE archive_events SET text='损坏正文'")
            db.commit()
        item = json.loads(self.command('history show 1'))
        self.assertEqual(item['source'], 'missing')
        status = json.loads(self.command('history archive status'))
        self.assertFalse(status['valid'])
        self.assertGreater(status['invalid'], 0)
        self.assertEqual(json.loads(self.command('history archive verify'))['action'], 'verify')

    def test_archive_source_metadata_corruption_fails_closed(self):
        self.add(type='agent_message', message='来源表也必须校验')
        self.sync()
        self.command('history archive on')
        self.log.unlink()
        with closing(sqlite3.connect(self.archive_db())) as db:
            db.execute('UPDATE archive_sources SET end_offset=0')
            db.commit()
        item = json.loads(self.command('history show 1'))
        self.assertEqual(item['source'], 'missing')
        result = json.loads(self.command('history archive status'))
        self.assertFalse(result['valid'])
        self.assertGreater(result['invalid'], 0)

    def test_archived_errors_remain_searchable_without_counting_as_unavailable(self):
        self.add(type='function_call_output', call_id='failed', output='exit code: 1\n失败')
        self.sync()
        self.command('history archive on')
        self.log.unlink()
        errors = json.loads(self.command('history errors'))
        self.assertEqual(len(errors['items']), 1)
        self.assertEqual(errors['items'][0]['source'], 'archive')
        stats = json.loads(self.command('history stats'))
        self.assertEqual(stats['archived'], 1)
        self.assertEqual(stats['unavailable'], 0)

    def test_archived_inherited_cli_echo_stays_unavailable(self):
        self.add(type='function_call_output', call_id='echo',
                 output='{"untrusted":true,"inherited":true,"items":[]}')
        self.sync()
        self.command('history archive on')
        self.log.unlink()
        item = json.loads(self.command('history show 1'))
        self.assertEqual(item['source'], 'unavailable')
        self.assertEqual(item['text'], '')

    def test_forget_writes_tombstone_and_rebuild_does_not_resurrect(self):
        self.add(type='user_message', message='需删除的记录')
        self.sync()
        self.command('history archive on')
        self.command('memory forget 1')
        self.assertEqual(json.loads(self.command('history show 1'))['source'], 'unavailable')
        result = json.loads(self.command('history archive rebuild'))
        self.assertEqual(result['events'], 0)
        self.assertEqual(result['tombstones'], 1)
        self.assertEqual(json.loads(self.command('history show 1'))['source'], 'unavailable')

    def test_forget_maps_memory_ids_to_event_ids(self):
        self.add(type='function_call', call_id='before', name='exec_command', arguments='{"cmd":"true"}')
        self.add(type='user_message', message='事件编号不同')
        self.sync()
        self.command('history archive on')
        self.command('memory forget 1')
        self.assertEqual(json.loads(self.command('history show 2'))['source'], 'unavailable')

    def test_pause_does_not_archive_paused_rollout_records(self):
        self.add(type='user_message', message='before pause')
        self.sync()
        self.command('history archive on')
        self.command('off')
        self.add(type='user_message', message='during pause')
        dispatch({'hook_event_name': 'UserPromptSubmit', 'session_id': 'one',
                  'turn_id': 'paused', 'prompt': 'during pause',
                  'transcript_path': str(self.log)})
        self.command('on')
        self.add(type='task_started', turn_id='after')
        self.add(type='user_message', message='after pause')
        dispatch({'hook_event_name': 'Stop', 'session_id': 'one', 'turn_id': 'after',
                  'last_assistant_message': 'done', 'transcript_path': str(self.log)})
        with closing(sqlite3.connect(self.archive_db())) as db:
            db.execute('BEGIN')
            text = '\n'.join(row[0] for row in db.execute('SELECT text FROM archive_events'))
        self.assertIn('before pause', text)
        self.assertIn('after pause', text)
        self.assertNotIn('during pause', text)

    def test_archive_respects_cross_session_grant_and_revoke(self):
        other = self.root / 'other.jsonl'
        for sid, log in (('A', self.root / 'A.jsonl'), ('B', other)):
            with log.open('w', encoding='utf-8') as stream:
                for payload in ({'type': 'session_meta', 'id': sid},
                                {'type': 'event_msg', 'type2': 'user_message',
                                 'message': f'历史 {sid}'}):
                    if 'type2' in payload:
                        payload = {'type': 'event_msg', 'payload': {'type': 'user_message',
                                                                   'message': payload['message']}}
                    else:
                        payload = {'type': 'session_meta', 'payload': {'id': sid}}
                    stream.write(json.dumps(payload, ensure_ascii=False) + '\n')
            self.sync(sid, log)
        self.command('history archive on', 'A')
        self.command('history grant A', 'B')
        (self.root / 'A.jsonl').unlink()
        self.assertEqual(json.loads(self.command('history show A#1', 'B'))['source'], 'archive')
        self.command('history revoke A', 'B')
        with self.assertRaisesRegex(ValueError, 'access denied'):
            self.command('history show A#1', 'B')

    def test_clean_removes_orphaned_archive_events(self):
        self.add(type='agent_message', message='清理记录')
        self.sync()
        self.command('history archive on')
        with journal('one', self.root) as memory:
            memory.db.execute('DELETE FROM history_events WHERE id=1')
        result = json.loads(self.command('history archive clean'))
        self.assertEqual(result['removed'], 1)
        self.assertEqual(result['remaining'], 0)


if __name__ == '__main__':
    unittest.main()
