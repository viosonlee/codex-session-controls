"""Single-session collection against synthetic rollouts only."""
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from codex_session_controls.commands import execute_command
from codex_session_controls.lifecycle import handle, should_trigger_handoff
from codex_session_controls.memory import journal
from codex_session_controls.state import load_state, update_state
from codex_session_controls.transcript import sync


def line(record='event_msg', **payload):
    entry = dict(type=record, payload=payload, timestamp='2026-01-01T01:02:03Z')
    return (json.dumps(entry, ensure_ascii=False) + '\n').encode()


def call(call_id, **fields):
    return line('response_item', type='function_call', name='exec_command', call_id=call_id,
                arguments='{"cmd":"echo 重复"}', **fields)


def result(call_id, **fields):
    return line('response_item', type='function_call_output', call_id=call_id,
                output='  结果 ' + call_id + '\n', **fields)


def message(role, text, **fields):
    part = 'input_text' if role == 'user' else 'output_text'
    return line('response_item', type='message', role=role, content=[dict(type=part, text=text)], **fields)


class HistoryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        env = patch.dict(os.environ, CODEX_HOME=str(self.root), CODEX_SESSION_CONTROLS_HOME=str(self.root),
                         CODEX_SESSION_CONTROLS_HISTORY='1')
        env.start()
        self.addCleanup(env.stop)
        self.log = self.root / 'rollout.jsonl'
        self.header = line('session_meta', id='one') + line(type='task_started', turn_id='t1')
        self.log.write_bytes(self.header)

    def append(self, *records):
        with self.log.open('ab') as stream:
            stream.writelines(records)

    def sync(self):
        with journal('one', self.root) as memory:
            sync(memory, self.log, 'one')
            return memory.meta['cursor']['offset']

    def command(self, command):
        return execute_command('one', command, self.root, transcript_path=str(self.log))

    def hook(self, name, **fields):
        return handle(dict(hook_event_name=name, session_id='one', transcript_path=str(self.log), **fields),
                      self.root)

    def events(self):
        with journal('one', self.root) as memory:
            return [dict(row) for row in memory.db.execute('SELECT * FROM history_events ORDER BY id')]

    def pairs(self):
        with journal('one', self.root) as memory:
            return [tuple(row) for row in memory.db.execute(
                'SELECT call_event_id, result_event_id FROM history_tool_pairs ORDER BY call_event_id')]

    def test_round_trip_offsets_and_reverse_results_preserve_journal_and_handoff(self):
        update_state('one', lambda state: setattr(state.handoff, 'turn_threshold', 3), self.root)
        self.command('handoff on')
        records = [
            message('user', '数据库迁移'),
            message('assistant', '准备复测', phase='commentary', id='progress'),
            call('a'), call('b'), result('b'), result('a'),
            message('assistant', '数据库迁移已验证', phase='final_answer'),
        ]
        self.append(*records, line(type='task_complete', turn_id='t1'))
        self.sync()
        events = self.events()
        self.assertEqual([row['kind'] for row in events],
                         ['user', 'commentary', 'tool_call', 'tool_call', 'tool_result', 'tool_result', 'assistant'])
        self.assertEqual([row['field'] for row in events],
                         ['content', 'content', 'arguments', 'arguments', 'output', 'output', 'content'])
        self.assertEqual(events[1]['source_id'], 'progress')
        self.assertEqual(events[2]['tool_name'], 'exec_command')
        self.assertEqual([row['call_id'] for row in events[2:6]], ['a', 'b', 'b', 'a'])
        self.assertEqual(self.pairs(), [(3, 6), (4, 5)])
        raw = self.log.read_bytes()
        for row, record in zip(events, records):
            self.assertEqual(row['turn_id'], 't1')
            self.assertEqual(row['created'], '2026-01-01T01:02:03Z')
            self.assertEqual(raw[row['offset']:row['end_offset']], record)
            self.assertEqual(row['line_sha256'], sha256(record).hexdigest())
        self.assertIn('#2 assistant', self.command('memory search 数据库迁移'))
        self.assertEqual(self.command('memory search 准备复测'), 'no matches')
        self.assertIn('epoch turns: 1 / 2 (exact)', self.command('handoff status'))
        with journal('one', self.root) as memory:
            state = load_state('one', self.root)
            self.assertEqual(memory.turn_stats(), (1, 'exact'))
            self.assertFalse(should_trigger_handoff(memory, state))
            key = memory.snapshot('manual', 5)
            self.assertEqual([item['id'] for item in memory.restore(key)], [1, 2])
        self.append(line(type='task_started', turn_id='t2'), call('c'), result('c'))
        self.assertEqual(self.hook('Stop', turn_id='t2'), {})
        self.append(line(type='task_complete', turn_id='t2'))
        self.assertEqual(self.hook('Stop', turn_id='t2')['decision'], 'block')

    def test_restart_partial_tail_and_identical_calls(self):
        repeated = call('same')
        self.append(repeated, repeated[:-1])
        self.assertEqual(self.sync(), len(self.header) + len(repeated))
        first = self.events()
        self.assertEqual(len(first), 1)
        self.sync()
        self.assertEqual(self.events(), first)
        self.append(b'\n', result('same'))
        self.sync()
        self.sync()
        events = self.events()
        self.assertEqual(events[:1], first)
        self.assertEqual([row['id'] for row in events], [1, 2, 3])
        self.assertEqual(self.pairs(), [])  # Reused call ID is ambiguous.

    def test_pair_only_unique_matches_in_the_same_turn(self):
        self.append(result('early'), call('missing'), call('ambiguous'))
        self.sync()
        self.assertEqual(self.pairs(), [])
        self.append(call('early'), result('ambiguous'))
        self.sync()
        self.assertEqual(self.pairs(), [(3, 5), (4, 1)])
        self.append(result('ambiguous'), line(type='turn_aborted', turn_id='t1'),
                    line(type='task_started', turn_id='t2'), result('missing'), call('early'), result('early'),
                    line(type='task_complete', turn_id='t2'), call('legacy'), result('legacy'),
                    call(''), result(''))
        self.sync()
        self.assertEqual(self.pairs(), [(4, 1), (8, 9)])
        with journal('one', self.root) as memory:
            self.assertEqual(memory.turn_stats(), (1, 'exact'))

    def test_retry_cannot_pair_across_interruption_even_with_reused_turn_id(self):
        self.append(call('prior'), call('unanswered'), result('prior'), line(type='turn_aborted', turn_id='t1'))
        self.sync()
        self.append(line(type='task_started', turn_id='t1'), result('unanswered'), call('prior'), result('prior'))
        self.sync()
        self.assertEqual(self.pairs(), [(1, 3), (5, 6)])

    def test_distinct_message_ids_and_repeated_progress_mirrors(self):
        self.append(line(type='user_message', id='m1', message='repeat'),
                    line(type='user_message', id='m2', message='repeat'),
                    message('assistant', 'checking', phase='commentary'))
        self.sync()
        self.append(line(type='agent_message', message='checking', phase='commentary'),
                    line(type='agent_message', message='checking', phase='commentary'),
                    message('assistant', 'checking', phase='commentary'))
        self.sync()
        events = self.events()
        self.assertEqual([row['source_id'] for row in events[:2]], ['m1', 'm2'])
        self.assertEqual([row['kind'] for row in events], ['user', 'user', 'commentary', 'commentary'])
        self.command('memory forget 1')
        self.assertEqual([row['kind'] for row in self.events()], ['commentary', 'commentary'])

    def test_multipart_assistant_is_masked_before_handoff_and_matches_hook_and_mirror(self):
        parts = ['alpha', 'beta pass', 'word=fixturecanary', '\n结束']
        self.append(line('response_item', type='message', role='assistant', phase='final_answer',
                         content=[dict(type='output_text', text=part) for part in parts]),
                    line(type='agent_message', message=''.join(parts)))
        self.sync()
        preview = self.command('handoff show')
        self.assertNotIn('fixturecanary', preview)
        self.assertIn('alphabeta [REDACTED]', preview)
        self.assertEqual(len(self.events()), 1)
        self.command('handoff now')
        prompt = self.hook('Stop', turn_id='t1', last_assistant_message=''.join(parts))['reason']
        with journal('one', self.root) as memory:
            self.assertEqual([r['body'] for r in memory.recent()], [''.join(parts)])
            self.assertEqual(memory.restore()[0]['text'], 'alphabeta [REDACTED]\n结束')
            self.assertNotIn('fixturecanary', str(memory.meta['handoff_material']))
        final = self.command('handoff show')
        self.assertEqual(self.hook('Stop', turn_id='t1', stop_hook_active=True,
                                   last_assistant_message=final), {})
        saved = (self.root / 'handoffs' / 'one.md').read_text()
        for value in (prompt, final, saved):
            self.assertNotIn('fixturecanary', value)
            self.assertIn('[REDACTED]', value)

    def test_legacy_multipart_replay_preserves_ids_and_forget_markers(self):
        parts = ['progress pass', 'word=fixturecanary']
        with journal('one', self.root) as memory:
            memory.add('assistant', '\n'.join(parts), 't1')
            forgotten = memory.add('assistant', 'do not\nrestore', 't2')
            memory.forget(forgotten)
            memory.meta.pop('legacy_message_boundary', None)  # simulate a pre-upgrade journal
        for turn, fragments in (('t1', parts), ('t2', ['do not', 'restore'])):
            self.append(line('response_item', type='message', role='assistant', phase='final_answer',
                             turn_id=turn, content=[dict(type='output_text', text=x) for x in fragments]),
                        line(type='agent_message', message=''.join(fragments), turn_id=turn))
        self.sync()
        self.hook('Stop', turn_id='t2', last_assistant_message='do notrestore')
        self.assertEqual([row['message_id'] for row in self.events()], [1])
        self.assertNotIn('fixturecanary', self.command('handoff show'))
        self.assertIn('messages: 1', self.command('recall stats'))

    def test_bad_fields_do_not_block_later_records_or_create_false_pairs(self):
        timestamp = b'2026-01-01T01:02:03+00:00'
        valid = call('good', event_id='evt').replace(b'2026-01-01T01:02:03Z', timestamp)
        self.append(line(type=[]), line(type='agent_message', message={}), valid, valid, result('good'),
                    call('bad id'), result('bad id'))
        self.sync()
        events = self.events()
        self.assertEqual(events[0]['created'], timestamp.decode())
        self.assertEqual(events[0]['source_id'], 'evt')
        self.assertEqual([row['call_id'] for row in events], ['good', 'good', None, None])
        self.assertEqual(self.pairs(), [(events[0]['id'], events[1]['id'])])

    def test_duplicate_source_id_does_not_consume_a_second_mirror(self):
        progress = message('assistant', 'working', phase='commentary')
        mirror = line(type='agent_message', id='one', message='working', phase='commentary')
        self.append(progress, progress, mirror, mirror,
                    line(type='agent_message', id='two', message='working', phase='commentary'))
        self.sync()
        self.assertEqual([row['source_id'] for row in self.events()], ['one', 'two'])

    def test_hook_and_rollout_mirrors_forget_and_reset(self):
        self.hook('UserPromptSubmit', prompt='inspect', turn_id='t1')
        self.append(line(type='user_message', message='inspect'), message('user', 'inspect'),
                    line(type='agent_message', message='done'), message('assistant', 'done', phase='final_answer'))
        self.hook('Stop', turn_id='t1', last_assistant_message='done')
        self.assertEqual([row['message_id'] for row in self.events()], [1, 2])
        self.command('handoff reset')
        self.assertEqual([row['message_id'] for row in self.events()], [1, 2])
        self.command('memory forget 2')
        self.append(line(type='agent_message', message='done'), call('new'))
        self.sync()
        events = self.events()
        self.assertEqual([row['kind'] for row in events], ['user', 'tool_call'])
        self.assertGreater(events[1]['id'], 2)

    def test_pause_skips_partial_and_late_records_recall_off_keeps_indexing(self):
        self.append(call('before'))
        self.sync()
        self.command('native')
        self.append(line(type='task_started', turn_id='hidden'), call('hidden'))
        self.hook('UserPromptSubmit', turn_id='hidden', prompt='hidden')
        incomplete = call('partial')
        self.append(incomplete[:20])
        self.command('on')
        self.command('recall off')
        self.append(incomplete[20:], result('hidden'), call('late', turn_id='hidden'),
                    line(type='task_started', turn_id='t2'), call('after'))
        self.sync()
        self.assertEqual([row['call_id'] for row in self.events()], ['before', 'after'])

    def test_new_generation_on_replacement_truncation_and_in_place_rewrite(self):
        self.append(call('aa'))
        self.sync()
        first = self.events()
        replacement = self.root / 'new.jsonl'
        replacement.write_bytes(self.header + result('aa') + call('bb'))
        replacement.replace(self.log)
        self.sync()
        self.assertEqual(self.events()[:1], first)
        self.assertEqual(self.pairs(), [])
        self.log.write_bytes(self.header + call('cc'))
        self.sync()
        self.log.write_bytes(self.header + call('dd'))
        self.sync()
        events = self.events()
        self.assertEqual([row['call_id'] for row in events], ['aa', 'aa', 'bb', 'cc', 'dd'])
        self.assertEqual(len({row['generation'] for row in events}), 4)
        self.assertEqual(len({row['id'] for row in events}), 5)

    def test_exact_prefix_copy_keeps_ids_after_verification_and_indexes_append(self):
        self.append(call('a'))
        self.sync()
        self.append(b'malformed\n', call('b'))
        self.sync()
        first = self.events()
        replacement = self.root / 'copy.jsonl'
        replacement.write_bytes(self.log.read_bytes() + result('b') + result('a'))
        replacement.replace(self.log)
        self.sync()
        self.assertEqual(self.events()[:2], first)
        self.assertEqual(len(self.events()), 4)
        self.assertEqual(self.pairs(), [(1, 4), (2, 3)])

    def test_replacement_must_match_middle_of_prefix_before_reusing_locations(self):
        pad = line(type='ignored', text='.' * 5000)
        self.append(pad, call('a'), pad)
        self.sync()
        replacement = self.root / 'copy.jsonl'
        replacement.write_bytes(self.header + pad + call('b') + pad + result('a'))
        replacement.replace(self.log)
        self.sync()
        self.assertEqual([row['call_id'] for row in self.events()], ['a', 'b', 'a'])
        self.assertEqual(self.pairs(), [])

    def test_cursor_cannot_be_reused_for_a_different_session(self):
        self.append(call('first'))
        self.sync()
        self.append(call('second'))
        with self.assertRaisesRegex(ValueError, 'session mismatch'):
            with journal('one', self.root) as memory:
                sync(memory, self.log, 'other')
        self.assertEqual([row['call_id'] for row in self.events()], ['first'])

    def test_wrong_session_rolls_back_events_and_cursor(self):
        self.append(call('initial'))
        offset = self.sync()
        first = self.events()
        replacement = self.root / 'wrong.jsonl'
        replacement.write_bytes(call('other') + line('session_meta', id='other'))
        replacement.replace(self.log)
        with self.assertRaisesRegex(ValueError, 'session mismatch'):
            self.sync()
        self.assertEqual(self.events(), first)
        with journal('one', self.root) as memory:
            self.assertEqual(memory.meta['cursor']['offset'], offset)
        # A header spanning the resume boundary still identifies the owner.
        other = line('session_meta', id='other')
        self.log.write_bytes(other[:-1])
        self.command('off')
        self.command('on')
        self.append(b'\n', call('wrong'))
        with self.assertRaisesRegex(ValueError, 'session mismatch'):
            self.sync()
        self.assertEqual(self.events(), first)

    def test_legacy_cursor_no_backfill_and_opt_out(self):
        self.append(call('unknown'))
        boundary = self.log.stat().st_size
        stat = self.log.stat()
        with journal('one', self.root) as memory:
            memory.add('user', 'legacy prompt', 't1')
            memory.meta['cursor'] = dict(file=f'{stat.st_dev}:{stat.st_ino}', offset=boundary, turn='t1')
        self.append(call('new'))
        self.sync()
        with journal('one', self.root) as memory:
            source = memory.db.execute('SELECT * FROM history_sources').fetchone()
            self.assertEqual((source['session_id'], source['start_offset']), ('one', boundary))
        with patch.dict(os.environ, CODEX_SESSION_CONTROLS_HISTORY='0'):
            self.append(call('disabled'), line(type='agent_message', message='still recorded'))
            self.sync()
        self.append(call('enabled'))
        self.sync()
        self.assertEqual([row['call_id'] for row in self.events()], ['new', 'enabled'])
        self.assertIn('legacy prompt', self.command('memory list'))
        self.assertIn('still recorded', self.command('memory list'))

    def test_upgrade_with_unverifiable_legacy_cursor_skips_unknown_prefix(self):
        with journal('one', self.root) as memory:
            memory.meta['cursor'] = dict(file='unavailable', offset=500, turn='old')
        self.append(call('unknown'))
        self.sync()
        self.append(call('new'))
        self.sync()
        self.assertEqual([row['call_id'] for row in self.events()], ['new'])

    def test_older_writer_advancing_cursor_does_not_replay_index(self):
        self.append(call('first'))
        self.sync()
        self.append(call('during-downgrade'))
        with journal('one', self.root) as memory:
            # Old versions preserve unknown cursor keys when appending.
            memory.meta['cursor']['offset'] = self.log.stat().st_size
        self.append(call('second'))
        self.sync()
        self.assertEqual([row['call_id'] for row in self.events()], ['first', 'second'])

    def test_paused_partial_record_in_replacement_cannot_leak_on_second_sync(self):
        self.command('off')
        self.hook('UserPromptSubmit', prompt='paused', turn_id='paused')
        self.command('on')
        stale = call('paused').replace(b'2026-', b'2000-')
        replacement = self.root / 'new.jsonl'
        replacement.write_bytes(self.header + stale[:-1])
        replacement.replace(self.log)
        self.sync()
        self.append(b'\n', call('after'))
        self.sync()
        self.assertEqual([row['call_id'] for row in self.events()], ['after'])

    def test_no_private_payloads_media_or_synthetic_compaction(self):
        self.append(b'null\n', b'broken json\n', message('developer', 'internal'),
                    message('user', ':cs off'), message('user', '<environment_context>'),
                    message('assistant', 'internal', phase='analysis'),
                    line('response_item', type='message', role='user',
                         content=[dict(type='input_image', image_url='fixture')]),
                    line('response_item', type='reasoning', summary='internal'),
                    line('response_item', type='custom_tool_call', name='apply_patch', call_id='x', input='patch body'),
                    line('response_item', type='custom_tool_call_output', call_id='x', output='private text', truncated=True))
        self.hook('PreCompact')
        self.append(message('assistant', 'synthetic'), line(type='token_count'))
        self.sync()
        self.append(line('compacted', message='summary'), line(type='agent_message', phase='commentary', message='progress'))
        self.sync()
        events = self.events()
        self.assertEqual([row['field'] for row in events], ['input', 'output', 'message'])
        self.assertEqual(events[1]['integrity'], 'truncated')
        self.assertEqual(self.pairs(), [(1, 2)])
        for text in ('patch body', 'private text', 'progress'):
            self.assertNotIn(text, str(events))

    def test_event_write_failure_rolls_back_journal_and_cursor(self):
        offset = self.sync()
        with journal('one', self.root) as memory:
            memory.db.execute("""CREATE TRIGGER simulate_failure BEFORE INSERT ON history_events
                              WHEN NEW.kind='tool_call' BEGIN SELECT RAISE(ABORT,'test failure'); END""")
        self.append(line(type='user_message', message='before failure'), call('fail'))
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'test failure'):
            self.sync()
        self.assertEqual(self.events(), [])
        with journal('one', self.root) as memory:
            self.assertEqual(memory.meta['cursor']['offset'], offset)
            self.assertEqual(memory.recent(), [])
            memory.db.execute('DROP TRIGGER simulate_failure')
        self.sync()
        self.assertEqual(len(self.events()), 2)
