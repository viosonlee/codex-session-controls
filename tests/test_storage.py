"""All maintenance runs against synthetic data under a temporary controls root."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from codex_session_controls import state, storage
from codex_session_controls.archive import archive_path
from codex_session_controls.commands import execute_command
from codex_session_controls.handoff import save_handoff
from codex_session_controls.history_access import readonly
from codex_session_controls.hook import dispatch
from codex_session_controls.memory import journal
from codex_session_controls.state import session_path
from codex_session_controls.transcript import sync


class StorageTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.root = self.home / 'plugin'
        env = patch.dict(os.environ, HOME=directory.name, CODEX_HOME=directory.name,
                         CODEX_SESSION_CONTROLS_HOME=str(self.root), CODEX_THREAD_ID='current',
                         CODEX_SESSION_CONTROLS_HISTORY='1')
        env.start()
        self.addCleanup(env.stop)

    def cmd(self, args, sid='current'):
        return execute_command(sid, args, self.root)

    def storage(self, args):
        return json.loads(self.cmd('storage ' + args))

    def db(self, sid):
        return session_path(sid, self.root).with_suffix('.sqlite3')

    def log(self, sid):
        return self.home / (sid + '.jsonl')

    def event(self, sid, name, **kwargs):
        return dispatch(dict(session_id=sid, hook_event_name=name, cwd=str(self.home),
                             transcript_path=str(self.log(sid)), **kwargs))

    def seed(self, sid, days=100, *, archive=False, body='old message'):
        stamp = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        records = [
            ('session_meta', dict(id=sid)),
            ('event_msg', dict(type='task_started', turn_id='turn')),
            ('event_msg', dict(type='user_message', message=body)),
            ('event_msg', dict(type='agent_message', message='prior reply')),
            ('event_msg', dict(type='task_complete', turn_id='turn'))]
        self.log(sid).write_text(''.join(json.dumps(dict(type=kind, payload=payload, timestamp=stamp))
                                         + '\n' for kind, payload in records))
        if archive:
            self.cmd('history archive on', sid)
        self.event(sid, 'SessionStart', source='startup')
        self.event(sid, 'SessionEnd')
        with journal(sid, self.root) as memory:
            self.assertEqual(memory.meta['last_event'], 'SessionEnd')
            memory.snapshot('manual', 20)
            memory.meta['last_event_at'] = stamp

    def files(self):
        return {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.root.rglob('*') if p.is_file()}

    def old_and_new(self):
        self.seed('old')
        self.seed('new', days=1)
        self.storage('config keep 1')

    def test_empty_read_only_commands_and_strict_config(self):
        policy = self.storage('status')['policy']
        self.assertFalse(policy['auto'])
        self.assertEqual((policy['days'], policy['keep'], policy['max-mib']), (90, 30, 1024))
        self.assertEqual(self.storage('list')['items'], [])
        self.assertEqual(self.storage('clean --dry-run')['actions'], [])
        self.assertFalse(self.root.exists())
        self.assertIn('storage clean --dry-run', self.cmd('help'))
        self.storage('config days 120 keep 10 snapshots 3 versions 2 max-mib 12 archive-mib 4')
        before = self.storage('status')['policy']
        for args in ['config days 30 keep 0', 'auto true', 'config x 3', 'config days', 'config days -1',
                     'protect ../abc', 'unprotect ..', 'inspect /tmp', 'clean --dryrun', 'clean extra', 'optimize all']:
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.storage(args)
            self.assertEqual(self.storage('status')['policy'], before)

    def test_bytes_order_details_and_preview_never_write(self):
        self.old_and_new()
        handoff = self.root / 'handoffs/old.md'
        handoff.parent.mkdir()
        handoff.write_text('private summary')
        unrelated = self.root / 'shared/global.sqlite3'
        unrelated.parent.mkdir()
        unrelated.write_text('not managed')
        before = self.files()
        self.assertEqual(self.storage('status')['total_bytes'], sum(len(data) for _, data in before.values()))
        items = self.storage('list')['items']
        self.assertEqual([i['bytes'] for i in items], sorted((i['bytes'] for i in items), reverse=True))
        detail = self.storage('inspect old')
        self.assertEqual(detail['counts']['messages'], 2)
        self.assertEqual(detail['counts']['events'], 2)
        self.assertEqual(detail['bytes'], sum(detail['files'].values()))
        self.assertNotIn('private summary', json.dumps(detail))
        plan = self.storage('clean --dry-run')
        self.assertEqual([a['session_id'] for a in plan['actions']], ['old'])
        self.assertGreater(plan['estimated_bytes'], 0)
        self.assertEqual(self.files(), before)
        result = self.storage('clean')
        self.assertEqual(result['failures'], 0)
        self.assertGreater(result['reclaimed_bytes'], 0)
        self.assertFalse(handoff.exists())
        self.assertFalse(self.db('old').exists())
        self.assertTrue(self.db('new').exists())
        self.assertEqual(unrelated.read_text(), 'not managed')
        self.assertEqual(self.storage('clean')['actions'], [])

    def test_current_active_unknown_pending_and_protected_survive(self):
        self.old_and_new()
        for sid in ('current', 'open', 'legacy', 'queued', 'restore', 'armed', 'manual'):
            self.seed(sid)
        self.event('open', 'SessionStart', source='resume')
        with journal('legacy', self.root) as memory:
            memory.meta.pop('last_event')
        self.cmd('fidelity recover', 'queued')
        self.cmd('restore 1', 'restore')
        self.cmd('handoff now', 'armed')
        self.storage('protect manual')
        self.storage('protect manual')
        before = self.files()
        result = self.storage('clean')
        self.assertEqual([i['session_id'] for i in result['actions']], ['old'])
        for sid in ('current', 'open', 'legacy', 'queued', 'restore', 'armed', 'manual'):
            self.assertEqual(self.db(sid).read_bytes(), before[self.db(sid)][1])
        self.storage('unprotect manual')
        self.assertEqual(self.storage('clean')['actions'][0]['session_id'], 'manual')

    def test_30_newest_ended_sessions_even_when_all_old(self):
        for index in range(31):
            self.seed(f's{index}', days=100 + index)
        result = self.storage('clean')
        self.assertEqual([i['session_id'] for i in result['actions']], ['s30'])
        self.assertEqual(self.storage('status')['ended'], 30)

    def test_grant_chain_is_preserved_and_corrupt_catalog_blocks_cleanup(self):
        self.old_and_new()
        self.seed('parent')
        self.seed('child')
        self.cmd('history grant old', 'parent')
        self.cmd('history grant parent', 'child')
        self.cmd('history grant old --via parent', 'child')
        self.assertEqual(self.storage('clean')['actions'], [])
        self.assertEqual(self.storage('optimize')['actions'][0]['session_id'], 'new')
        self.assertIn('old message', self.cmd('history show old#1', 'child'))
        self.cmd('history revoke old', 'parent')
        self.assertEqual(self.storage('clean --dry-run')['actions'][0]['session_id'], 'old')
        (self.root / 'history/catalog.sqlite3').write_bytes(b'not a database')
        with self.assertRaises(sqlite3.Error):
            self.storage('clean')
        self.assertTrue(self.db('old').exists())

    def test_retirement_prevents_reimport_and_id_reuse_even_after_forget(self):
        self.old_and_new()
        original = self.log('old').read_bytes()
        self.cmd('memory forget 2', 'old')
        self.storage('clean')
        self.assertEqual(self.log('old').read_bytes(), original)
        self.assertIn('retired', self.storage('inspect old')['protected_by'])
        with journal('old', self.root) as memory:
            sync(memory, self.log('old'), 'old')
            self.assertEqual(memory.recent(), [])
            with self.log('old').open('a') as log:
                print(json.dumps(dict(type='event_msg', payload=dict(type='user_message', message='new entry'))),
                      file=log)
            sync(memory, self.log('old'), 'old')
            self.assertEqual(memory.recent()[0]['id'], 3)
            self.assertEqual(memory.snapshot('manual', 20), 2)
        for key in ('1', '2'):
            self.assertIn('unavailable', self.cmd('history show ' + key, 'old'))
        self.assertIn('new entry', self.cmd('history show 3', 'old'))
        self.assertNotIn('old message', self.cmd('memory list', 'old'))

    def test_trim_versions_and_nonessential_snapshots(self):
        self.seed('recent', days=1)
        self.storage('config versions 2 snapshots 2')
        with journal('recent', self.root) as memory:
            for index, reason in enumerate(('context', 'handoff', 'precompact', 'replies', 'resume', 'context')):
                memory.add('assistant', f'reply-{index}')
                memory.snapshot(reason, 20)
        history = self.root / 'handoffs/history/recent'
        history.mkdir(parents=True)
        versions = []
        for i in range(5):
            path = history / f'2025-01-0{i+1}T12-22-30-00-00.md'
            path.write_text(f'version {i}')
            versions.append(path)
        (history / 'other.md').write_text('other')
        before = self.files()
        plan = self.storage('clean --dry-run')['actions'][0]
        self.assertEqual((plan['snapshots'], plan['files']), (2, 3))
        self.assertEqual(self.files(), before)
        self.assertEqual(self.storage('clean')['failures'], 0)
        self.assertTrue((history / 'other.md').exists())
        self.assertEqual([path.exists() for path in versions], [False] * 3 + [True] * 2)
        with journal('recent', self.root) as memory:
            self.assertEqual([i[0] for i in memory.db.execute('SELECT id FROM snapshots ORDER BY id')],
                             [1, 3, 4, 6, 7])
            self.assertTrue(memory.restore(1))
            self.assertTrue(memory.search('reply-4', 1))
        self.assertEqual(self.storage('clean')['actions'], [])

    def test_real_version_names_and_promoted_snapshots_survive_trimming(self):
        self.seed('recent', days=1)
        self.storage('config versions 1 snapshots 1')
        for i in range(3):
            save_handoff(self.root, 'recent', trigger='manual', snapshot_id=1, material={},
                         final_output=f'copy {i}', created_at=f'2025-01-0{i+1}T12:22:30+00:00', epoch=i)
        folder = self.root / 'handoffs/history/recent'
        unrelated = folder / '2025-01-01T12-22-30.....md'
        unrelated.write_text('keep')
        with journal('recent', self.root) as memory:
            pinned = []
            for reason in ('manual', 'precompact', 'handoff'):
                memory.add('user', reason)
                key = memory.snapshot('replies', 20)
                self.assertEqual(memory.snapshot(reason, 20), key)
                pinned.append(key)
            memory.add('user', 'last')
            memory.snapshot('context', 20)
        self.assertEqual(self.storage('inspect recent')['counts']['versions'], 2)
        self.assertEqual(self.storage('clean')['failures'], 0)
        self.assertTrue(unrelated.exists())
        self.assertFalse((folder / '2025-01-02T12_22_30_00_00.md').exists())
        self.assertIn('copy 1', (folder / '2025-01-03T12_22_30_00_00.md').read_text())
        with journal('recent', self.root) as memory:
            self.assertTrue(all(memory.restore(key) for key in pinned))

    def test_new_manual_work_or_cli_sync_invalidates_old_session_end(self):
        self.old_and_new()
        self.seed('saved')
        self.seed('synced')
        self.cmd('memory set fresh new-note', 'old')
        self.cmd('snapshot', 'saved')
        with self.log('synced').open('a') as log:
            print(json.dumps(dict(type='event_msg', payload=dict(type='user_message', message='fresh'))),
                  file=log)
        subprocess.check_output([sys.executable, '-B', '-m', 'codex_session_controls.cli',
                                 'sync', 'synced', '--transcript', str(self.log('synced'))])
        self.assertEqual(self.storage('clean')['actions'], [])
        self.assertIn('new-note', self.cmd('memory list', 'old'))
        self.assertIn('fresh', self.cmd('memory list', 'synced'))

    def test_bad_end_date_unknown_schema_or_ambiguous_owner_is_never_cleaned(self):
        self.old_and_new()
        with journal('old', self.root) as memory:
            memory.meta['last_event_at'] = 123
        self.seed('future')
        settings = session_path('future', self.root)
        settings.write_text(json.dumps(dict(json.loads(settings.read_text()), schema=state.SCHEMA + 1)))
        with patch.dict(os.environ, CODEX_SESSION_CONTROLS_HISTORY='0'):
            self.seed('anonymous')
        session_path('anonymous', self.root).unlink()
        before = self.files()
        self.assertEqual(self.storage('clean')['actions'], [])
        self.assertEqual(before, self.files())

    def test_legacy_index_settings_and_no_history_keep_their_identity(self):
        with journal('old', self.root) as memory:
            memory.db.execute('''CREATE TABLE history_sources (
                generation INTEGER PRIMARY KEY, session_id TEXT, file TEXT,
                path TEXT, start_offset INTEGER, end_offset INTEGER)''')
        self.old_and_new()
        with patch.dict(os.environ, CODEX_SESSION_CONTROLS_HISTORY='0'):
            self.seed('disabled')
        settings = session_path('old', self.root)
        settings.write_text(json.dumps(dict(schema=2, session_id='old', recall=False,
                                             compression=dict(mode='native'))))
        self.cmd('history archive on', 'old')
        before = self.files()
        preview = self.storage('clean --dry-run')
        self.assertEqual([a['session_id'] for a in preview['actions']], ['disabled'])
        self.assertEqual(before, self.files())
        self.assertEqual(self.storage('clean')['failures'], 0)
        self.assertFalse(self.db('disabled').exists())
        self.assertIn('old message', self.cmd('history show 1', 'old'))
        self.assertFalse(state.load_state('old', self.root).recall)

    def test_retired_history_cannot_return_on_late_append_or_replacement(self):
        self.old_and_new()
        original = self.log('old').read_bytes()
        self.storage('clean')
        with journal('old', self.root) as memory:
            sync(memory, self.log('old'), 'old')
        with self.log('old').open('ab') as log:
            log.write(original)
        with journal('old', self.root) as memory:
            sync(memory, self.log('old'), 'old')
            self.assertEqual(memory.recent(), [])
            self.assertEqual(memory.db.execute('SELECT count(*) FROM history_events').fetchone()[0], 0)
        replacement = self.home / 'replacement.jsonl'
        replacement.write_bytes(original + json.dumps(dict(type='event_msg',
            timestamp=datetime.now(timezone.utc).isoformat(),
            payload=dict(type='user_message', message='after removal'))).encode() + b'\n')
        with journal('old', self.root) as memory:
            sync(memory, replacement, 'old')
            self.assertEqual([(r['id'], r['body']) for r in memory.recent()], [(3, 'after removal')])
        self.assertIn('after removal', self.cmd('history show 3', 'old'))

    def test_retired_prefix_is_excluded_even_if_rollout_clock_was_ahead(self):
        self.old_and_new()
        log = self.log('old')
        with log.open('a') as handle:
            print(json.dumps(dict(type='event_msg', timestamp='2030-05-01T00:00:00Z',
                                  payload=dict(type='user_message', message='already recorded'))), file=handle)
        with journal('old', self.root) as memory:
            sync(memory, log, 'old')
            self.assertEqual(memory.recent()[0]['body'], 'already recorded')
        self.assertEqual(self.storage('clean')['failures'], 0)
        copy = self.home / 'copy.jsonl'
        copy.write_bytes(log.read_bytes())
        with patch('codex_session_controls.transcript.time', return_value=2000000000):
            with journal('old', self.root) as memory:
                sync(memory, copy, 'old')
                self.assertEqual(memory.recent(), [])

    def test_archive_tombstones_and_displaced_ids_stay_retired(self):
        self.seed('old', archive=True)
        self.seed('new', days=1)
        self.storage('config keep 1 archive-mib 1')
        db = sqlite3.connect(archive_path(self.root, 'old'))
        try:
            db.execute("INSERT INTO archive_tombstones VALUES (40,datetime('now'))")
            db.execute("""INSERT INTO archive_retained
                SELECT 50,source_uid,'prior','{}','{}' FROM archive_sources LIMIT 1""")
            db.commit()
        finally:
            db.close()
        with patch.object(storage, 'MIB', 1):
            self.assertEqual(self.storage('clean')['failures'], 0)
        with journal('old', self.root) as memory:
            sync(memory, self.log('old'), 'old')
            with self.log('old').open('a') as log:
                print(json.dumps(dict(type='event_msg', payload=dict(type='user_message', message='after'))),
                      file=log)
            sync(memory, self.log('old'), 'old')
        self.assertIn('after', self.cmd('history show 51', 'old'))
        self.assertIn('unavailable', self.cmd('history show 40', 'old'))

    def test_repeated_retirement_keeps_id_bounds_with_indexing_paused(self):
        self.old_and_new()
        self.storage('clean')
        with patch.dict(os.environ, CODEX_SESSION_CONTROLS_HISTORY='0'):
            self.seed('old', days=120)
        self.assertEqual(self.storage('clean')['failures'], 0)
        with journal('old', self.root) as memory:
            sync(memory, self.log('old'), 'old')
            with self.log('old').open('a') as log:
                print(json.dumps(dict(type='event_msg', payload=dict(type='user_message', message='new'))),
                      file=log)
            sync(memory, self.log('old'), 'old')
            self.assertGreater(memory.recent()[0]['id'], 2)
            self.assertGreater(memory.snapshot('manual', 20), 2)
        self.assertIn('new', self.cmd('history show 3', 'old'))

    def test_archive_budget_is_separate_and_never_overrides_age_or_protection(self):
        self.seed('archive', days=120, archive=True, body='a' * 1150000)
        self.seed('new', days=1)
        self.storage('config keep 1 max-mib 1')
        self.assertGreater(self.storage('status')['over_budget_bytes'], 0)
        self.assertEqual(self.storage('clean --dry-run')['actions'], [])
        self.storage('config archive-mib 1 days 150')
        self.assertGreater(self.storage('status')['over_archive_budget_bytes'], 0)
        self.assertEqual(self.storage('clean --dry-run')['actions'], [])
        self.storage('config days 90')
        self.storage('protect archive')
        self.assertEqual(self.storage('clean')['actions'], [])
        self.storage('unprotect archive')
        path = archive_path(self.root, 'archive')
        self.assertTrue(path.exists())
        self.assertEqual(self.storage('clean --dry-run')['actions'][0]['expire'], 'archive_budget')
        self.assertEqual(self.storage('clean')['failures'], 0)
        self.assertFalse(path.exists())
        self.assertFalse(self.db('archive').exists())
        self.assertGreater(self.log('archive').stat().st_size, 1000000)

    def test_pirten_review_log_tracks_parent_and_pending_blocks_expiration(self):
        self.old_and_new()
        logs = self.root / 'pirten'
        logs.mkdir()
        path = logs / 'old.json'
        path.write_text(json.dumps(dict(session_id='old', parent_id='old', status='waiting',
                                        attempts=[], review_turns={}, attempt_total=0)))
        item = next(item for item in self.storage('list')['items'] if item['session_id'] == 'old')
        self.assertIn('pirten_pending', item['protected_by'])
        self.assertEqual(self.storage('clean --dry-run')['actions'], [])
        report = json.loads(path.read_text())
        report['status'] = 'passed'
        path.write_text(json.dumps(report))
        plan = self.storage('clean --dry-run')['actions']
        self.assertEqual(len(plan), 1)
        self.assertIn('pirten/old.json', self.storage('inspect old')['files'])
        self.storage('clean')
        self.assertFalse(path.exists())

    def test_optimize_releases_free_pages_without_changing_ids_or_snapshots(self):
        self.seed('recent', days=2)
        with journal('recent', self.root) as memory:
            key = memory.add('note', 'f' * 200000, label='example')
            memory.forget(key)
        before = self.storage('inspect recent')
        self.assertGreater(before['free_page_bytes'], 0)
        self.assertGreater(self.storage('optimize')['reclaimed_bytes'], 0)
        after = self.storage('inspect recent')
        self.assertEqual(before['counts'], after['counts'])
        self.assertEqual(after['free_page_bytes'], 0)
        self.assertIn('prior reply', self.cmd('history show 2', 'recent'))
        self.assertIn('old message', self.cmd('memory search old', 'recent'))

    def test_auto_is_opt_in_after_session_end_and_rate_limited(self):
        self.old_and_new()
        self.event('new', 'SessionEnd')
        self.assertTrue(self.db('old').exists())
        self.storage('auto on')
        self.event('new', 'SessionStart', source='startup')
        self.event('new', 'Stop', last_assistant_message='finish')
        self.assertTrue(self.db('old').exists())
        self.assertEqual(self.event('new', 'SessionEnd'), {})
        self.assertFalse(self.db('old').exists())
        policy = self.storage('status')['policy']
        self.assertGreater(policy['last_run'], 0)
        self.assertGreater(policy['last_reclaimed_bytes'], 0)
        self.assertEqual(policy['last_failures'], 0)
        self.seed('old2', days=120)
        self.event('new', 'SessionEnd')
        self.assertTrue(self.db('old2').exists())
        self.storage('auto off')
        with patch('codex_session_controls.storage.time.time', return_value=policy['last_run'] + 90000):
            self.event('new', 'SessionEnd')
            self.assertTrue(self.db('old2').exists())
            self.storage('auto on')
            self.event('new', 'SessionEnd')
            self.assertFalse(self.db('old2').exists())

    def test_auto_must_record_attempt_before_deleting_anything(self):
        self.old_and_new()
        self.storage('auto on')
        def fail_policy(path, obj):
            if path == self.root / 'storage.json':
                raise OSError('policy write failed')
            state._atomic_write(path, obj)
        with patch.object(storage, '_atomic_write', side_effect=fail_policy):
            self.assertEqual(self.event('new', 'SessionEnd'), {})
        self.assertTrue(self.db('old').exists())
        self.assertEqual(self.storage('status')['policy']['last_run'], 0)
        with patch.object(storage, '_maintain', side_effect=OSError('interrupted')):
            self.event('new', 'SessionEnd')
        self.assertGreater(self.storage('status')['policy']['last_run'], 0)
        self.event('new', 'SessionEnd')
        self.assertTrue(self.db('old').exists())

    def test_corrupt_configuration_and_index_fail_closed(self):
        self.old_and_new()
        self.storage('auto on')
        config = self.root / 'storage.json'
        original = config.read_bytes()
        config.write_text('{"auto": true}')
        self.assertEqual(self.event('new', 'SessionEnd'), {})
        self.assertTrue(self.db('old').exists())
        self.assertIn('storage', (self.root / 'diagnostics/new.json').read_text())
        with self.assertRaises(ValueError):
            self.storage('clean')
        config.write_bytes(original)
        self.db('old').write_bytes(b'damaged')
        self.assertEqual(self.storage('clean')['actions'], [])
        self.assertIn('unavailable', self.storage('inspect old')['protected_by'])

    def test_symlinks_hard_links_and_unrelated_files_survive(self):
        self.old_and_new()
        self.seed('linked')
        self.db('linked').unlink()
        self.db('linked').symlink_to(self.db('old'))
        other = self.home / 'outside.md'
        other.write_text('do not touch')
        (self.root / 'handoffs').mkdir()
        os.link(other, self.root / 'handoffs/old.md')
        self.assertEqual(self.storage('clean')['actions'], [])
        self.assertEqual(other.read_text(), 'do not touch')
        self.assertTrue(self.db('old').exists())
        self.assertTrue(self.db('linked').is_symlink())

    def test_hidden_archive_and_stray_files_do_not_trigger_retirement(self):
        self.seed('old', archive=True)
        self.seed('new', days=1)
        self.storage('config keep 1 archive-mib 1')
        path = archive_path(self.root, 'old')
        unknown = path.parent / 'unrelated.bin'
        unknown.write_bytes(b'x' * storage.MIB)
        self.assertEqual(self.storage('clean --dry-run')['actions'], [])
        path.parent.rename(self.home / 'moved')
        path.parent.symlink_to(self.home / 'moved', target_is_directory=True)
        self.assertEqual(self.storage('clean')['actions'], [])
        self.assertTrue(path.exists())
        self.assertTrue(self.db('old').exists())

    def test_archive_must_match_index_and_must_be_exclusively_available(self):
        self.seed('old', archive=True)
        self.seed('new', days=1)
        self.storage('config keep 1 archive-mib 1')
        path = archive_path(self.root, 'old')
        with patch.object(storage, 'MIB', 1):
            with readonly(path) as reader:
                reader.execute('SELECT id FROM archive_events').fetchall()
                self.assertEqual(self.storage('clean')['failures'], 1)
                self.assertFalse(self.db('old').with_suffix('.retired').exists())
                self.assertTrue(self.db('old').exists())
            db = sqlite3.connect(path)
            try:
                db.execute("UPDATE archive_sources SET source_uid='other-generation'")
                db.commit()
            finally:
                db.close()
            self.assertEqual(self.storage('clean')['actions'], [])
            self.assertTrue(path.exists())
            self.assertTrue(self.db('old').exists())

    def test_wal_mode_never_creates_sidecars_even_on_preview(self):
        self.old_and_new()
        db = sqlite3.connect(self.db('old'))
        try:
            self.assertEqual(db.execute('PRAGMA journal_mode=WAL').fetchone()[0], 'wal')
        finally:
            db.close()
        before = self.files()
        self.assertEqual(self.storage('clean --dry-run')['actions'], [])
        self.assertIn('unavailable', self.storage('inspect old')['protected_by'])
        self.assertEqual(self.storage('clean')['actions'], [])
        self.assertEqual(before, self.files())

    def test_unverified_archive_size_cannot_force_another_session_to_expire(self):
        self.seed('archived', archive=True)
        self.seed('new', days=1)
        self.storage('config keep 1 archive-mib 1')
        archive_path(self.root, 'unrelated').write_bytes(b'x' * storage.MIB)
        self.assertEqual(self.storage('clean')['actions'], [])
        self.assertTrue(self.db('archived').exists())

    def test_pending_token_or_request_handoff_survives(self):
        self.old_and_new()
        self.seed('requested')
        with journal('old', self.root) as memory:
            memory.meta['handoff_pending_tokens'] = 245000
        with journal('requested', self.root) as memory:
            memory.meta['handoff_request_notified'] = 90
        self.assertEqual(self.storage('clean')['actions'], [])

    def test_retirement_excludes_old_model_and_usage_records(self):
        self.old_and_new()
        with self.log('old').open('a') as log:
            for kind, payload in (('turn_context', dict(model='old-model')),
                                  ('token_usage_record', dict(thread_id='old', response_id='old')),
                                  ('event_msg', dict(type='token_count', info=dict(
                                      last_token_usage=dict(total_tokens=250000))))):
                print(json.dumps(dict(type=kind, payload=payload, timestamp='2020-01-01T00:00:00Z')), file=log)
        self.storage('clean')
        self.cmd('handoff on', 'old')
        self.event('old', 'SessionStart', source='resume')
        with journal('old', self.root) as memory:
            self.assertIsNone(memory.meta.get('model'))
            self.assertEqual(memory.meta.get('model_requests', 0), 0)
            self.assertIsNone(memory.meta['last_total_tokens'])

    def test_missing_lock_support_and_linked_global_lock_block_writes(self):
        self.old_and_new()
        with patch.object(state, 'fcntl', None):
            self.assertTrue(self.storage('clean --dry-run')['actions'])
            with self.assertRaises(ValueError):
                self.storage('clean')
        lock = self.root / 'storage.lock'
        outside = self.home / 'outside'
        lock.unlink()
        lock.symlink_to(outside)
        with self.assertRaises((OSError, ValueError)):
            self.storage('clean')
        self.assertFalse(outside.exists())
        self.assertTrue(self.db('old').exists())

    def test_invalid_or_linked_retirement_marker_blocks_recreation(self):
        self.old_and_new()
        self.storage('clean')
        marker = self.db('old').with_suffix('.retired')
        target = self.home / 'outside'
        os.link(marker, target)
        with self.assertRaises(ValueError):
            self.cmd('memory list', 'old')
        target.unlink()
        marker.write_text('{"session_id": "old"}')
        with self.assertRaises(ValueError):
            self.cmd('memory list', 'old')

    def test_directory_replacement_during_retirement_does_not_delete_outside_files(self):
        self.old_and_new()
        folder = self.root / 'handoffs'
        folder.mkdir()
        (folder / 'old.md').write_text('original')
        outside = self.home / 'outside'
        outside.mkdir()
        other = outside / 'old.md'
        other.write_text('untouched')
        def swap(path, bounds):
            state._atomic_write(path, bounds)
            folder.rename(self.home / 'saved')
            folder.symlink_to(outside, target_is_directory=True)
        with patch.object(storage, '_atomic_write', side_effect=swap):
            self.assertEqual(self.storage('clean')['failures'], 1)
        self.assertEqual(other.read_text(), 'untouched')
        self.assertTrue(self.db('old').exists())

    def test_another_process_cannot_take_locks_or_read_either_database_during_retirement(self):
        self.seed('old', archive=True)
        self.seed('new', days=1)
        self.storage('config keep 1 archive-mib 1')
        probe = """
import fcntl, sqlite3, sys
from pathlib import Path
root = Path(sys.argv[1])
for path in ('storage.lock', 'sessions/old.lock'):
    with (root / path).open('r+b') as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            continue
        raise AssertionError(path)
for path in ('sessions/old.sqlite3', 'history/archives/old.sqlite3'):
    db = sqlite3.connect((root / path).as_uri() + '?mode=ro', uri=True, timeout=0)
    try:
        db.execute('SELECT name FROM sqlite_master').fetchall()
    except sqlite3.OperationalError as exc:
        assert 'locked' in str(exc), exc
    else:
        raise AssertionError(path)
    finally:
        db.close()
"""
        unlink = storage._unlink
        checked = []
        def check(root, item, path):
            if not checked:
                subprocess.run([sys.executable, '-B', '-c', probe, str(root)], check=True, timeout=10)
                checked.append(item.sid)
            unlink(root, item, path)
        with patch.object(storage, 'MIB', 1), patch.object(storage, '_unlink', side_effect=check):
            self.assertEqual(self.storage('clean')['failures'], 0)
        self.assertEqual(checked, ['old'])

    def test_reopen_between_planning_and_execution_skips_session(self):
        self.old_and_new()
        apply = storage._apply
        def reopen(root, item, paths, trim, action):
            self.event(item.sid, 'SessionStart', source='resume')
            apply(root, item, paths, trim, action)
        with patch.object(storage, '_apply', side_effect=reopen):
            result = self.storage('clean')
        self.assertEqual(result['failures'], 1)
        self.assertTrue(self.db('old').exists())
        self.assertIn('active_or_unknown', self.storage('inspect old')['protected_by'])

    def test_locked_database_and_marker_write_failure_preserve_data(self):
        self.old_and_new()
        before = self.db('old').read_bytes()
        db = sqlite3.connect(self.db('old'))
        try:
            db.execute('BEGIN IMMEDIATE')
            self.assertEqual(self.storage('clean')['failures'], 1)
        finally:
            db.close()
        with patch.object(storage, '_atomic_write', side_effect=OSError('simulated')):
            self.assertEqual(self.storage('clean')['failures'], 1)
        self.assertEqual(self.db('old').read_bytes(), before)
        self.assertEqual(self.storage('clean')['failures'], 0)

    def test_cli_and_prompt_dispatch(self):
        self.old_and_new()
        def cli(*args):
            return json.loads(subprocess.check_output(
                [sys.executable, '-B', '-m', 'codex_session_controls.cli', 'current', 'storage', *args],
                text=True))
        self.assertFalse(cli('status')['policy']['auto'])
        preview = self.event('current', 'UserPromptSubmit', prompt=':cs storage clean --dry-run')
        self.assertEqual(preview['decision'], 'block')
        self.assertEqual(json.loads(preview['reason'].removeprefix('[cs] ')), cli('clean', '--dry-run'))
        self.assertTrue(self.db('old').exists())
        self.assertIn('old', cli('protect', 'old')['policy']['protected'])
        self.assertFalse(cli('clean')['actions'])
