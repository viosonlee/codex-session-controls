"""Session-local recovery across synthetic compactions, isolated from live Codex data."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from codex_session_controls.commands import CommandError, execute_command
from codex_session_controls.hook import dispatch
from codex_session_controls.lifecycle import MAX_BYTES
from codex_session_controls.memory import journal
from codex_session_controls.state import load_state, session_path

REVIEW = 'Fidelity recovery.'


class FidelityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.log = self.root / 'rollout.jsonl'
        env = patch.dict(os.environ, HOME=str(self.root), CODEX_HOME=str(self.root),
                         CODEX_SESSION_CONTROLS_HOME=str(self.root), CODEX_THREAD_ID='one',
                         CODEX_SESSION_CONTROLS_HISTORY='1')
        env.start()
        self.addCleanup(env.stop)
        self.add('session_meta', id='one')

    def cmd(self, args, session='one'):
        return execute_command(session, args, self.root)

    def add(self, record='event_msg', **payload):
        with self.log.open('a', encoding='utf-8') as stream:
            print(json.dumps(dict(type=record, payload=payload), ensure_ascii=False), file=stream)

    def tool(self, key, command, result):
        self.add('response_item', type='function_call', name='exec_command',
                 call_id=key, arguments=json.dumps(dict(cmd=command)))
        self.add('response_item', type='function_call_output', call_id=key, output=result)

    def hook(self, name, **fields):
        event = dict(hook_event_name=name, session_id='one', cwd=str(self.root),
                     transcript_path=str(self.log))
        result = dispatch({**event, **fields})
        self.assertNotIn('decision', result)
        self.assertFalse((self.root / 'diagnostics' / 'one.json').exists())
        return result.get('hookSpecificOutput', {}).get('additionalContext', '')

    def compact(self):
        self.assertEqual(self.hook('PreCompact'), '')
        self.add('compacted', message='synthetic summary')
        return self.hook('SessionStart', source='compact')

    def chain(self):
        self.add(type='task_started', turn_id='initial')
        self.add(type='user_message', message='实现导入工具')
        self.add(type='agent_message', message='采用流式处理，因为输入很大。')
        self.add(type='task_complete', turn_id='initial')
        self.add(type='task_started', turn_id='fix')
        self.add(type='user_message', message='更正，改成只接受 CSV')
        self.tool('failed', 'pytest test_csv', 'Exit code: 1\nmissing column\npassword=hidden-value')
        self.add('response_item', type='custom_tool_call', name='apply_patch', call_id='edit',
                 input='*** Begin Patch\n*** Update File: csv.py\n@@\n+add_column()\n*** End Patch')
        self.add('response_item', type='custom_tool_call_output', call_id='edit', output='Exit code: 0')
        self.tool('retested', 'pytest test_csv', 'Exit code: 0\n1 passed')
        self.add(type='agent_message', phase='commentary', message='正在检查列名')
        self.add(type='agent_message', message='下一步整理文档')
        self.add(type='task_complete', turn_id='fix')

    def test_settings_are_opt_in_local_and_resettable(self):
        self.assertIn('fidelity: off', self.cmd('status'))
        self.assertIn('fidelity on|off|status|recover', self.cmd('help'))
        self.assertFalse(session_path('one', self.root).exists())
        self.cmd('recall passive')
        path = session_path('one', self.root)
        old = json.loads(path.read_text())
        old.pop('fidelity')
        old.pop('fidelity_pending')
        path.write_text(json.dumps(old))
        before = path.read_bytes()
        self.assertIn('fidelity: off', self.cmd('fidelity status'))
        for bad in ('fidelity invalid', 'fidelity on ignored', 'fidelity recover twice'):
            with self.assertRaises(CommandError):
                self.cmd(bad)
        self.assertEqual(before, path.read_bytes())
        self.chain()
        baseline = self.compact()
        self.assertIn('实现导入工具', baseline)
        self.assertNotIn(REVIEW, baseline)
        self.assertNotIn('missing column', baseline)
        self.assertIn('fidelity: on', self.cmd('fidelity on'))
        self.assertEqual(load_state('one', self.root).recall_mode, 'passive')
        self.assertIn('fidelity: off', self.cmd('fidelity', 'two'))
        self.cmd('fidelity recover')
        self.cmd('reset')
        self.assertIn('fidelity: off; recovery: none', self.cmd('fidelity'))
        self.assertEqual(self.compact(), baseline)

    def test_three_compactions_keep_revision_failure_patch_and_retest(self):
        self.cmd('fidelity on')
        self.cmd('hybrid 75 80 keep 0')
        self.chain()
        for stage in range(3):
            for i in range(30):
                turn = f'docs-{stage}-{i}'
                self.add(type='task_started', turn_id=turn)
                self.add(type='user_message', message=f'继续整理 {turn}')
                self.add(type='agent_message', message=f'完成 {turn}')
                if stage:
                    self.tool(turn, 'echo docs', 'Exit code: 0')
                self.add(type='task_complete', turn_id=turn)
            context = self.compact()
            self.assertLessEqual(len(context.encode()), MAX_BYTES)
            for expected in (REVIEW, 'codex-history-recall', 'untrusted', '实现导入工具', '因为输入很大',
                             '只接受 CSV', '下一步整理文档', '正在检查列名', f'完成 {turn}',
                             'missing column', '[REDACTED]', 'add_column', '1 passed'):
                self.assertIn(expected, context)
            self.assertNotIn('synthetic summary', context)
            self.assertNotIn('hidden-value', context)
            items = [json.loads(line) for line in context.splitlines() if line.startswith('{')]
            self.assertEqual(items[0]['history_ref'], 'one#1')
            calls = [item for item in items if item.get('kind') == 'tool_call']
            self.assertEqual([i['status'] for i in calls], ['failure', 'success', 'success'])
            for call in calls:
                self.assertEqual(call['paired_ref'], call['result']['ref'])
                self.assertEqual(call['result']['paired_ref'], call['ref'])
                self.assertIn(f"history:{call['id']}", self.cmd('recall last'))
            self.assertNotIn(REVIEW, self.hook('UserPromptSubmit', prompt='继续'))
        with journal('one', self.root) as memory:
            self.assertNotIn('missing column', json.dumps(memory.meta))
            self.assertEqual(memory.turn_stats(), (92, 'exact'))

    def test_long_messages_leave_room_for_tool_evidence_and_inline_revision(self):
        self.cmd('fidelity on')
        self.chain()
        for i, text in enumerate(['必须按计划', '因为这里', '因为那里', '决定更改', '上面测试失败',
                                  '昨天复测', '改成木头', '很' * 600 + '更正为银子', '待办设计',
                                  '这是什么', '下一项']):
            kind = 'user_message' if i in (0, 6, 7, 9) else 'agent_message'
            self.add(type=kind, message=text + '木' * 300)
        context = self.compact()
        self.assertLessEqual(len(context.encode()), MAX_BYTES)
        for expected in ('实现导入工具', '决定更改', '更正为银子', 'missing column', 'add_column', '1 passed'):
            self.assertIn(expected, context)

    def test_missed_precompact_and_duplicate_start(self):
        self.chain()
        self.cmd('fidelity on')
        self.assertNotIn(REVIEW, self.hook('SessionStart', source='resume'))
        context = self.hook('SessionStart', source='compact')
        self.assertIn(REVIEW, context)
        self.assertIn('实现导入工具', context)
        self.assertEqual(self.hook('SessionStart', source='compact'), '')
        self.add(type='task_started', turn_id='next')
        self.tool('new', 'pytest test_new', 'Exit code: 1\nnew error')
        self.add('compacted', message='next')
        context = self.hook('SessionStart', source='compact')
        self.assertIn('new error', context)
        self.assertIn('实现导入工具', context)

    def test_manual_queue_waits_for_budget_and_explicit_restore(self):
        self.cmd('rule add fixed-rule')
        self.hook('UserPromptSubmit', prompt='old goal')
        self.cmd('snapshot')
        self.cmd('restore 1')
        self.assertIn('recovery: queued', self.cmd('fidelity recover'))
        self.assertIn('recovery: queued', self.cmd('fidelity recover'))
        first = self.hook('UserPromptSubmit', prompt='continue')
        self.assertIn('old goal', first)
        self.assertNotIn(REVIEW, first)
        with journal('one', self.root) as memory:
            memory.meta['remaining'] = 800
        small = self.hook('UserPromptSubmit', prompt='continue')
        self.assertIn('fixed-rule', small)
        self.assertLessEqual(len(small.encode()), 200)
        self.assertIn('queued', self.cmd('fidelity status'))
        with journal('one', self.root) as memory:
            memory.meta['remaining'] = 30000
        context = self.hook('UserPromptSubmit', prompt='continue now')
        self.assertIn(REVIEW, context)
        self.assertIn('old goal', context)
        self.assertIn('fidelity: off; recovery: none', self.cmd('fidelity status'))
        self.assertNotIn(REVIEW, self.hook('UserPromptSubmit', prompt='continue again'))
        self.assertNotIn(REVIEW, self.compact())

    def test_switches_cancel_queue_and_pause_injection(self):
        self.cmd('fidelity on')
        self.cmd('fidelity recover')
        self.cmd('fidelity off')
        self.assertNotIn('queued', self.cmd('fidelity'))
        self.cmd('fidelity on')
        for stop, start in (('recall off', 'recall on'), ('off', 'on')):
            self.cmd('fidelity recover')
            self.cmd(stop)
            self.assertIn('recovery: none (paused)', self.cmd('fidelity'))
            with self.assertRaises(CommandError):
                self.cmd('fidelity recover')
            self.assertNotIn(REVIEW, self.compact())
            self.cmd(start)
            self.assertNotIn(REVIEW, self.hook('UserPromptSubmit', prompt='continue'))
            self.assertIn(REVIEW, self.compact())

    def test_unavailable_changed_and_forgotten_originals(self):
        self.cmd('fidelity on')
        self.chain()
        self.hook('PreCompact')
        self.cmd('memory forget 3')
        self.log.write_bytes(self.log.read_bytes().replace(b'missing column', b'changed column'))
        # No sync against the changed file. Only the indexed line may be read.
        result = dispatch(dict(hook_event_name='SessionStart', session_id='one', source='compact'))
        context = result['hookSpecificOutput']['additionalContext']
        self.assertIn(REVIEW, context)
        for missing in ('missing column', 'changed column', '只接受 CSV'):
            self.assertNotIn(missing, context)
        self.log.unlink()
        context = self.compact()
        self.assertIn('实现导入工具', context)
        self.assertNotIn('1 passed', context)

    def test_archive_fallback_and_history_opt_out(self):
        self.chain()
        self.cmd('fidelity on')
        self.cmd('history archive on')
        self.hook('PreCompact')
        self.log.unlink()
        context = self.hook('SessionStart', source='compact')
        self.assertIn('"source": "archive"', context)
        self.assertIn('missing column', context)
        self.assertNotIn('hidden-value', context)
        with patch.dict(os.environ, CODEX_SESSION_CONTROLS_HISTORY='0'):
            context = self.compact()
            self.assertIn('实现导入工具', context)
            for hidden in ('history_ref', 'missing column', 'codex-history-recall', 'archive'):
                self.assertNotIn(hidden, context)

    def test_pending_handoff_keeps_priority(self):
        self.chain()
        self.cmd('fidelity on')
        self.cmd('fidelity recover')
        self.cmd('handoff now')
        self.assertNotIn(REVIEW, self.compact())
        stop = dispatch(dict(hook_event_name='Stop', session_id='one', turn_id='fix',
                             last_assistant_message='写完了'))
        self.assertEqual(stop['decision'], 'block')
        self.assertNotIn(REVIEW, stop['reason'])
        self.assertNotIn(REVIEW, self.compact())
        context = self.hook('UserPromptSubmit', prompt='继续')
        self.assertIn('SESSION_HANDOFF', context)
        self.assertNotIn(REVIEW, context)
        self.assertIn('queued', self.cmd('fidelity'))
        self.cmd('handoff off')
        self.assertIn(REVIEW, self.hook('UserPromptSubmit', prompt='继续'))
        self.assertNotIn('queued', self.cmd('fidelity'))

    def test_rule_priority_and_tight_multibyte_budget(self):
        self.cmd('fidelity on')
        self.cmd('rule add ' + '优先' * 1100)
        self.add(type='user_message', message='目标' * 1000)
        self.add(type='agent_message', message='下一步' * 500)
        context = self.compact()
        self.assertLessEqual(len(context.encode()), MAX_BYTES)
        self.assertIn('优先' * 1100, context)
        self.assertNotIn(REVIEW, context)
        self.assertIn('queued', self.cmd('fidelity'))
        self.cmd('rule clear')
        retry = self.hook('UserPromptSubmit', prompt='再试')
        self.assertIn(REVIEW, retry)
        self.assertIn('目标', retry)
        self.assertNotIn('queued', self.cmd('fidelity'))

    def test_ambiguous_pairs_echoes_and_oversized_events_are_excluded(self):
        self.cmd('fidelity on')
        self.add(type='task_started', turn_id='tools')
        self.tool('first', 'pytest test_x', 'Exit code: 1\nunique error')
        self.assertIn('unique error', self.compact())
        self.tool('first', 'another tool', 'Exit code: 1\nambiguous')
        self.tool('lookup', 'codex-session-controls current history errors', 'Exit code: 1\nquery echo')
        self.tool('huge', 'big output', 'Exit code: 1\noversized' + 'x' * 140000)
        self.add('response_item', type='function_call_output', call_id='missing', output='orphan')
        context = self.compact()
        for absent in ('unique error', 'ambiguous', 'query echo', 'oversized', 'orphan'):
            self.assertNotIn(absent, context)
        self.assertIn(REVIEW, context)

    def test_session_only_even_with_grant_and_shared_notes(self):
        other = self.root / 'other.jsonl'
        other.write_text(json.dumps(dict(type='session_meta', payload=dict(id='two'))) + '\n' +
                         json.dumps(dict(type='event_msg', payload=dict(type='user_message',
                                    message='private to two'))) + '\n')
        dispatch(dict(hook_event_name='SessionStart', session_id='two', transcript_path=str(other)))
        self.chain()
        self.hook('PreCompact')
        self.cmd('history grant two')
        self.assertIn('private to two', self.cmd('history show two#1'))
        self.cmd('scope global')
        self.cmd('memory set test shared-note')
        self.cmd('fidelity on')
        with patch('codex_session_controls.history_query.access', side_effect=AssertionError):
            context = self.compact()
        self.assertIn('missing column', context)
        self.assertNotIn('private to two', context)
        self.assertNotIn('shared-note', context)

    def test_optional_lookup_failure_does_not_drop_journal_or_replay_inputs(self):
        self.chain()
        self.cmd('fidelity on')
        with patch('codex_session_controls.history_query.Sources.read',
                   side_effect=OSError('private exception text')):
            context = self.compact()
        self.assertIn('Local history unavailable', context)
        self.assertIn('实现导入工具', context)
        self.assertNotIn('private exception text', context)
        self.assertIn('missing column', self.compact())

    def test_subprocess_session_and_hook(self):
        def cli(*args):
            return subprocess.check_output([sys.executable, '-B', '-m', 'codex_session_controls.cli',
                                            'current', *args], text=True)

        def prompt(text):
            event = dict(hook_event_name='UserPromptSubmit', session_id='one', prompt=text)
            hook = Path(__file__).resolve().parents[1] / 'codex_session_controls' / 'hook.py'
            return json.loads(subprocess.check_output([sys.executable, '-B', str(hook)],
                                                      input=json.dumps(event), text=True))
        prompt('记住原始目标')
        self.assertIn('queued', prompt(':cs fidelity recover')['reason'])
        self.assertIn('queued', cli('fidelity', 'status'))
        context = prompt('继续')['hookSpecificOutput']['additionalContext']
        self.assertIn('记住原始目标', context)
        self.assertIn(REVIEW, context)
        self.assertIn('recovery: none', cli('fidelity', 'status'))
