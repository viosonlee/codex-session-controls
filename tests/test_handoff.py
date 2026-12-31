import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from codex_session_controls import handoff
from codex_session_controls.commands import execute_command
from codex_session_controls.handoff import START_MARKER
from codex_session_controls.hook import dispatch
from codex_session_controls.lifecycle import handle
from codex_session_controls.memory import journal
from codex_session_controls.state import SCHEMA, HandoffPolicy, load_state, update_state


# Independent of the production outline and renderer. Commands and fenced blocks
# are recommended in the prompt, not required for an otherwise usable reply.
VALID_HANDOFF = """<!-- CS_SESSION_HANDOFF:v1 -->
# Session Handoff
## 1. 总体目标
实现交接。
## 2. 用户明确要求
保留历史。
## 3. 当前进度
### 已完成
设计
### 进行中
实现
### 未开始
回归
## 4. 关键决定
保留兼容性。
## 5. 约束
只读历史。
## 6. 文件状态
未知
## 7. 测试状态
未验证
## 8. 当前错误和阻塞
无
## 9. 下一步
执行测试。
## 10. Recall 方式
Recall: auto; scope: session; old session ID: sid
## 11. 新会话启动提示词
确认进度，继续执行测试。
<!-- /CS_SESSION_HANDOFF -->"""

SLOT_HANDOFF = VALID_HANDOFF.replace('Recall: auto; scope: session; old session ID: sid', '[CS_RECALL]')


class HandoffFormatTests(unittest.TestCase):
    recall = dict(enabled=True, mode='auto', scope='session', old_session_id='sid')

    def test_recall_slot_is_only_expanded_for_a_complete_section_in_a_new_reply(self):
        recall = dict(self.recall, keywords=['keyword'], history_refs=['sid#1', 'sid#29'],
                      commands=[':cs scope session', ':cs recall auto'])
        self.assertFalse(handoff.is_handoff_output(SLOT_HANDOFF, recall))
        filled = handoff.fill_recall_slot(SLOT_HANDOFF.replace('[CS_RECALL]', '\n [CS_RECALL]  \n'), recall)
        self.assertTrue(handoff.is_handoff_output(filled, recall))
        self.assertEqual(handoff.fill_recall_slot(SLOT_HANDOFF.replace('[CS_RECALL]', '`[CS_RECALL]`'), recall),
                         filled)
        self.assertNotIn('[CS_RECALL]', filled)
        for text in ('keyword', 'sid#1', 'sid#29', ':cs scope session', ':cs recall auto', '实现交接。'):
            self.assertIn(text, filled)
        for invalid in (SLOT_HANDOFF.replace('[CS_RECALL]', '[CS_RECALL]\nscope project'),
                        SLOT_HANDOFF.replace('[CS_RECALL]', '[CS_RECALL]\n[CS_RECALL]'),
                        SLOT_HANDOFF.replace('## 6. 文件状态', '## 10. Recall 方式'),
                        SLOT_HANDOFF.replace('## 10. Recall 方式', '')):
            with self.subTest(invalid=invalid):
                self.assertEqual(handoff.fill_recall_slot(invalid, recall), invalid)
                self.assertFalse(handoff.is_handoff_output(invalid, recall))

    def test_legacy_recall_table_binds_values_and_reports_conflicts(self):
        table = VALID_HANDOFF.replace('Recall: auto; scope: session; old session ID: sid',
                                      '| Recall | auto |\n| scope | session |\n| 旧 session ID | sid |')
        self.assertTrue(handoff.is_handoff_output(table, self.recall))
        self.assertFalse(handoff.is_handoff_output(table.replace('旧 session ID | sid', '关键词 | session ID sid'),
                                                   self.recall))
        for before, after, expected in (
                ('旧 session ID', 'old', 'recall_session_missing'),
                ('sid', 'private_detail', 'recall_session_conflict'),
                ('session |', 'project |', 'recall_scope'),
                ('auto', 'deep', 'recall_mode'),
                ('auto', 'off', 'recall_switch'),
                ('sid |', 'sid |\n:cs recall private_detail', 'recall_command')):
            with self.subTest(expected=expected):
                result = handoff.validate_handoff_output(table.replace(before, after), self.recall)
                self.assertEqual((result.error_code, result.section), ('invalid_recall', expected))
                message = handoff.handoff_error_message(result.error_code, result.section)
                self.assertIn('Recall 校验失败', message)
                self.assertNotIn('private_detail', message)
        self.assertNotIn('private_detail', handoff.handoff_error_message('invalid_recall', 'private_detail'))

    def test_independent_reply_and_disabled_recall(self):
        self.assertTrue(handoff.is_handoff_output(VALID_HANDOFF, self.recall))
        chinese = VALID_HANDOFF.replace('Recall: auto; scope: session', 'Recall：开启，模式为 auto，scope为session')
        self.assertTrue(handoff.is_handoff_output(chinese, self.recall))
        disabled = VALID_HANDOFF.replace('Recall: auto; scope: session',
                                         'Recall: off; scope: `project`')
        self.assertTrue(handoff.is_handoff_output(disabled, dict(self.recall, enabled=False, scope='project')))
        self.assertFalse(handoff.is_handoff_output(VALID_HANDOFF, dict(self.recall, enabled=False)))

    def test_rejects_individual_format_violations_even_with_valid_markers(self):
        cases = (
            (None, 'missing_reply'),
            ('   ', 'missing_reply'),
            ('ordinary text', 'invalid_markers'),
            ('prefix ' + VALID_HANDOFF, 'invalid_markers'),
            (VALID_HANDOFF + ' suffix', 'invalid_markers'),
            (handoff.START_MARKER + VALID_HANDOFF, 'invalid_markers'),
            (VALID_HANDOFF + handoff.END_MARKER, 'invalid_markers'),
            (VALID_HANDOFF.replace('# Session Handoff', '# Other'), 'invalid_title'),
            (VALID_HANDOFF.replace('## 6. 文件状态', ''), 'invalid_sections'),
            (VALID_HANDOFF.replace('### 未开始', ''), 'invalid_sections'),
            (VALID_HANDOFF.replace('## 4. 关键决定', '## 4. 关键决定\n## 4. 关键决定'), 'invalid_sections'),
            (VALID_HANDOFF.replace('### 已完成\n设计\n### 进行中',
                                   '### 进行中\n设计\n### 已完成'), 'invalid_sections'),
            (VALID_HANDOFF.replace('实现交接。', '   '), 'empty_section'),
            (VALID_HANDOFF.replace('设计', '```text\n```'), 'empty_section'),
            (VALID_HANDOFF.replace('scope: session', 'scope: project'), 'invalid_recall'),
            (VALID_HANDOFF.replace('scope: session', 'scope: project\n:cs scope session'), 'invalid_recall'),
            (VALID_HANDOFF.replace('Recall: auto', 'Recall: deep\n:cs recall auto'), 'invalid_recall'),
            (VALID_HANDOFF.replace('Recall: auto', 'Recall: automatic'), 'invalid_recall'),
            (VALID_HANDOFF.replace('ID: sid', 'ID: sid-other'), 'invalid_recall'),
        )
        for index, (reply, error) in enumerate(cases):
            with self.subTest(index=index, error=error):
                self.assertFalse(handoff.is_handoff_output(reply, self.recall))
                self.assertEqual(handoff.validate_handoff_output(reply, self.recall).error_code, error)

    def test_recall_binds_the_switch_and_id_to_their_own_fields(self):
        def reply(details):
            return VALID_HANDOFF.replace('Recall: auto; scope: session; old session ID: sid', details)

        for details in (
            'recall 关闭，模式 auto\nscope session\n旧 session ID sid\n:cs recall auto',
            'Recall: disabled; mode: auto; scope: session; old session ID: sid',
            'Recall: auto; scope: session; old session ID: wrong\n- 检索关键词 sid',
            'Recall: auto; scope: session; old session ID: wrong; keywords: sid',
            'Recall: auto; scope: session; old session ID: wrong\n旧 session ID sid',
            'Recall: auto; scope: session; old session ID: sid\n:cs scope sessions',
            'Recall: auto; scope: session; old session ID: sid\n:cs recall unknown',
        ):
            with self.subTest(details=details):
                self.assertEqual(handoff.validate_handoff_output(reply(details), self.recall).error_code,
                                 'invalid_recall')

        self.assertTrue(handoff.is_handoff_output(
            reply('Recall: enabled (auto); scope: session; old session ID: sid.'), self.recall))
        disabled = dict(self.recall, enabled=False)
        self.assertFalse(handoff.is_handoff_output(
            reply('recall 开启，模式 auto\nscope session\n旧 session ID sid\n:cs recall off'), disabled))
        self.assertTrue(handoff.is_handoff_output(
            reply('recall 关闭，模式 auto\nscope session\n旧 session ID sid'), disabled))
        self.assertTrue(handoff.is_handoff_output(
            reply('**Recall**: on; mode=auto; scope: session; old_session_id: `sid`\n'
                  'keywords: scope project, recall deep, session ID wrong'), self.recall))

    def test_renderer_output_uses_frozen_recall_and_ignores_quoted_notes(self):
        for scope in ('session', 'project', 'global'):
            for mode in ('auto', 'deep', 'passive', 'off'):
                with self.subTest(scope=scope, mode=mode):
                    recall = dict(self.recall, scope=scope, enabled=mode != 'off',
                                  mode=mode if mode != 'off' else 'auto', keywords=['scope', 'session'],
                                  commands=[f':cs scope {scope}', f':cs recall {mode}'])
                    material = dict.fromkeys(('goal', 'latest_request', 'progress', 'pending',
                                              'constraints', 'decisions'))
                    material.update(recall=recall, recent_messages=[], rules=[],
                                    shared_notes=[dict(label='example', text=':cs scope project\n:cs recall deep')])
                    reply = handoff.render_deterministic_handoff(material)
                    self.assertTrue(handoff.is_handoff_output(reply, recall))


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.root = Path(self.temp.name)
        env = patch.dict(os.environ, CODEX_HOME=str(self.root), CODEX_SESSION_CONTROLS_HOME=str(self.root))
        env.start()
        self.addCleanup(env.stop)

    def tearDown(self):
        self.temp.cleanup()

    def policy(self, **changes):
        def change(state):
            # These threshold tests explicitly enable handoff without a model.
            values = {**state.handoff.__dict__, 'mode': 'manual', 'enabled': True, **changes}
            state.handoff = HandoffPolicy(**values)
        update_state('sid', change, self.root)

    def test_wrong_recall_fields_fail_the_final_stop(self):
        execute_command('sid', 'handoff config attempts 1', self.root)
        for before, after in (('recall 开启', 'recall 关闭'),
                              ('旧 session ID sid', '旧 session ID wrong\n关键词 sid')):
            with self.subTest(before=before):
                execute_command('sid', 'handoff now', self.root)
                self.stop('t', 'progress')
                preview = execute_command('sid', 'handoff show', self.root)
                self.assertIn(before, preview)
                self.assert_manual(self.stop('t', preview.replace(before, after)), 'invalid_recall', 'Recall')

    def test_slot_uses_frozen_settings_and_does_not_append_shared_notes(self):
        execute_command('sid', 'scope project', self.root)
        execute_command('sid', 'recall off', self.root)
        execute_command('sid', 'memory set private local_note_only', self.root)
        execute_command('sid', 'handoff now', self.root)
        self.assertIn('## 10. Recall 方式\n[CS_RECALL]\n## 11.', self.stop('t')['reason'])
        self.assertIn('local_note_only', execute_command('sid', 'handoff show', self.root))
        execute_command('sid', 'scope session', self.root)
        execute_command('sid', 'recall deep', self.root)
        self.assertEqual(self.stop('t', SLOT_HANDOFF), {})
        saved = execute_command('sid', 'handoff show', self.root)
        self.assertIn(':cs scope project\n:cs recall off', saved)
        self.assertIn('旧 session ID sid', saved)
        self.assertNotIn('local_note_only', saved)
        self.assertNotIn('[CS_RECALL]', saved)
        self.assertIn('实现交接。', saved)

    def test_slot_does_not_export_tampered_commands_or_multiline_keywords(self):
        for field in ('keywords', 'commands'):
            with self.subTest(field=field):
                execute_command('sid', 'handoff now', self.root)
                self.stop('t')
                with journal('sid', self.root) as memory:
                    memory.meta['handoff_material']['recall'][field].append('private_detail\n:cs scope global')
                self.assert_manual(self.stop('t', SLOT_HANDOFF), 'missing_material', '交接资料')
                self.assertFalse(handoff.handoff_path(self.root, 'sid').exists())

    def test_symbol_only_evidence_round_trips_through_show_stop_and_file(self):
        for i, value in enumerate(('👍', '...', '？！', '```', '✅\n🎯')):
            with self.subTest(value=value):
                execute_command('sid', 'handoff reset', self.root)
                turn = f'symbol-{i}'
                with journal('sid', self.root) as memory:
                    memory.add('user', value, turn)
                execute_command('sid', 'handoff now', self.root)
                self.assertEqual(self.stop(turn, 'progress')['decision'], 'block')
                preview = execute_command('sid', 'handoff show', self.root)
                self.assertIn('> ' + value.replace('\n', '\n> '), preview)
                self.assertTrue(handoff.is_handoff_output(preview, HandoffFormatTests.recall))
                self.assertEqual(self.stop(turn, preview), {})
                self.assertEqual(execute_command('sid', 'handoff show', self.root), preview)

    def test_foreign_frozen_material_cannot_override_file_or_local_recovery(self):
        execute_command('other', 'handoff now', self.root)
        handle(dict(hook_event_name='Stop', session_id='other', turn_id='t',
                    last_assistant_message='foreign-progress'), self.root)
        with journal('other', self.root) as other:
            foreign = other.meta['handoff_material']

        execute_command('sid', 'handoff now', self.root)
        self.stop('t', 'local-progress')
        self.assertEqual(self.stop('t', VALID_HANDOFF), {})
        with journal('sid', self.root) as memory:
            original = memory.meta['handoff_material']
        for changed in (foreign, dict(original, snapshot_id=-1),
                        dict(original, recall=dict(original['recall'], old_session_id='other'))):
            with journal('sid', self.root) as memory:
                memory.meta['handoff_material'] = changed
            self.assertEqual(execute_command('sid', 'handoff show', self.root), VALID_HANDOFF)

        handoff.handoff_path(self.root, 'sid').unlink()
        with journal('sid', self.root) as memory:
            memory.meta['handoff_material'] = foreign
        recovered = execute_command('sid', 'handoff show', self.root)
        self.assertIn('local-progress', recovered)
        self.assertNotIn('foreign-progress', recovered)
        self.assertNotIn('旧 session ID other', recovered)

        execute_command('sid', 'handoff now', self.root)
        self.stop('next', 'new local work')
        with journal('sid', self.root) as memory:
            memory.meta['handoff_material'] = foreign
        self.assert_manual(self.stop('next', VALID_HANDOFF), 'missing_material', '交接资料')
        self.assertFalse(handoff.handoff_path(self.root, 'sid').exists())

    def test_saved_final_survives_absent_or_corrupt_database_material(self):
        execute_command('sid', 'handoff now', self.root)
        self.stop('t', 'journal progress')
        final = VALID_HANDOFF.replace('实现交接。', 'assistant-only summary')
        self.assertEqual(self.stop('t', final), {})
        path = handoff.handoff_path(self.root, 'sid')
        original = path.read_bytes()
        execute_command('sid', 'scope project', self.root)  # Recovery uses the saved settings.
        for damaged in (None, [], {}, {'recall': None}):
            with self.subTest(damaged=damaged):
                with journal('sid', self.root) as memory:
                    if damaged is None:
                        memory.meta.pop('handoff_material', None)
                    else:
                        memory.meta['handoff_material'] = damaged
                self.assertEqual(execute_command('sid', 'handoff show', self.root), final)
                self.assertEqual(path.read_bytes(), original)

    def test_recovery_without_database_material_rejects_wrong_or_unsafe_archives(self):
        execute_command('sid', 'handoff now', self.root)
        self.stop('t', 'journal progress')
        final = VALID_HANDOFF.replace('实现交接。', 'assistant-only summary')
        self.assertEqual(self.stop('t', final), {})
        path = handoff.handoff_path(self.root, 'sid')
        original = path.read_text(encoding='utf-8')
        with journal('sid', self.root) as memory:
            material = memory.meta.pop('handoff_material')
        encoded = handoff.encode_material(material)
        self.assertIn(encoded, original)
        changes = {
            'legacy': {k: v for k, v in material.items() if k != 'redaction_version'},
            'invalid_version': dict(material, redaction_version=True),
            'session': dict(material, session_id='other'),
            'snapshot': dict(material, snapshot_id=-1),
            'recall': dict(material, recall=dict(material['recall'], old_session_id='other')),
            'damaged': dict(material, recent_messages=[None]),
            'unmasked': dict(material, rules=[{'text': 'MY_TOKEN=democanary'}]),
        }
        files = {name: original.replace(encoded, handoff.encode_material(updated))
                 for name, updated in changes.items()}
        files.update(malformed=original.replace(encoded, '{'), epoch=original.replace('epoch: 1', 'epoch: 2'),
                     wrong_scope=original.replace('scope: session', 'scope: project'))
        for case, content in files.items():
            with self.subTest(case=case):
                self.assertNotEqual(content, original)
                path.write_text(content, encoding='utf-8')
                recovered = execute_command('sid', 'handoff show', self.root)
                self.assertIn('journal progress', recovered)
                self.assertNotIn('assistant-only summary', recovered)
                self.assertNotIn('democanary', recovered)

    def test_corrupt_saved_final_falls_back_to_frozen_material(self):
        execute_command('sid', 'handoff now', self.root)
        self.stop('t', 'recoverable progress')
        self.assertEqual(self.stop('t', VALID_HANDOFF), {})
        self.assertEqual(execute_command('sid', 'handoff show', self.root), VALID_HANDOFF)
        path = handoff.handoff_path(self.root, 'sid')
        original = path.read_text(encoding='utf-8')
        for corrupted in (original.replace('## 6. 文件状态', ''), original.replace('scope: session', 'scope: project')):
            with self.subTest():
                path.write_text(corrupted, encoding='utf-8')
                recovered = execute_command('sid', 'handoff show', self.root)
                self.assertIn('recoverable progress', recovered)
                self.assertTrue(handoff.is_handoff_output(recovered, HandoffFormatTests.recall))

    def test_token_threshold_uses_reserve_and_only_requests_once(self):
        self.policy(token_threshold=100, reserve_tokens=10, turn_threshold=1000)
        with journal('sid', self.root) as memory:
            memory.meta.update(last_total_tokens=89, last_context_window=1000)
        self.assertEqual(handle({'hook_event_name': 'Stop', 'session_id': 'sid'}, self.root), {})
        with journal('sid', self.root) as memory:
            memory.meta['last_total_tokens'] = 90
        first = handle({'hook_event_name': 'Stop', 'session_id': 'sid', 'turn_id': 'a',
                        'last_assistant_message': 'normal'}, self.root)
        self.assertEqual(first['decision'], 'block')
        self.assertIn(START_MARKER, first['reason'])
        self.assertEqual(load_state('sid', self.root).handoff.token_threshold, 100)

        final = execute_command('sid', 'handoff show', self.root)
        self.assertEqual(handle({'hook_event_name': 'Stop', 'session_id': 'sid',
                                 'last_assistant_message': final}, self.root), {})
        with journal('sid', self.root) as memory:
            self.assertEqual(memory.meta['handoff_state'], 'delivered')
            self.assertEqual(memory.meta['handoff_attempts'], 1)
        self.assertTrue((self.root / 'handoffs' / 'sid.md').is_file())
        self.assertEqual(handle({'hook_event_name': 'Stop', 'session_id': 'sid',
                                 'last_assistant_message': 'again'}, self.root), {})

    def stop(self, turn, message=None, **kwargs):
        return handle(dict(hook_event_name='Stop', session_id='sid', turn_id=turn,
                           last_assistant_message=message or f'answer {turn}', **kwargs), self.root)

    def test_prompt_uses_actual_template_at_exact_limit_and_one_byte_over(self):
        for reset in (False, True):
            with self.subTest(reset=reset):
                material = {'rules': [{'id': 1, 'text': '保留规则'}],
                            'recent_messages': [{'id': 2, 'text': '中文🎯"\\\n'}]}
                prefix = handoff._PROMPT
                if reset:
                    material['reset_after_message_id'] = 0
                    prefix = handoff._RESET_SCOPE + prefix
                remaining = handoff.PROMPT_BYTES - len((prefix + handoff.encode_material(material)).encode())
                material['recent_messages'][0]['text'] += 'a' * remaining
                exact = prefix + handoff.encode_material(material)
                self.assertEqual(len(exact.encode()), 7500)
                self.assertEqual(handoff.render_handoff_prompt(material), exact)

                material['recent_messages'][0]['text'] += 'b'
                before = handoff.encode_material(material)
                prompt = handoff.render_handoff_prompt(material)
                self.assertTrue(prompt.startswith(prefix))
                self.assertLessEqual(len(prompt.encode()), handoff.PROMPT_BYTES)
                sent = json.loads(prompt[len(prefix):])
                self.assertTrue(sent['truncated'])
                self.assertEqual(sent['recent_messages'], [])
                self.assertEqual(sent['rules'], material['rules'])
                self.assertEqual(handoff.encode_material(material), before)

    def test_prompt_removes_duplicate_then_notes_old_messages_and_keywords(self):
        goal = {'id': 3, 'text': 'goal'}
        older = {'id': 1, 'text': 'earlier'}
        newer = {'id': 2, 'text': 'later'}
        notes = [{'id': 3, 'text': 'unrelated shared note'}]
        material = {'goal': goal, 'recent_messages': [older, newer, goal], 'shared_notes': notes,
                    'recall': {'keywords': ['first', 'last'], 'commands': [':cs recall auto']}}
        for recent, shared, keywords in [([older, newer], notes, ['first', 'last']),
                                        ([older, newer], [], ['first', 'last']),
                                        ([newer], [], ['first', 'last']),
                                        ([], [], ['first'])]:
            expected = dict(material, truncated=True, recent_messages=recent, shared_notes=shared,
                            recall=dict(material['recall'], keywords=keywords))
            prompt = handoff._PROMPT + handoff.encode_material(expected)
            with self.subTest(expected=expected), patch.object(handoff, 'PROMPT_BYTES', len(prompt.encode())):
                self.assertEqual(handoff.render_handoff_prompt(material), prompt)

    def test_final_check_requires_room_for_rules_and_essential_evidence_together(self):
        material = {'rules': [{'id': 1, 'text': '保留规则'}],
                    'recall': {'scope': 'project', 'old_session_id': 'sid',
                               'commands': [':cs scope project', ':cs recall auto']},
                    'goal': {'id': 2, 'text': '🎯' * 360}}
        minimum = dict(material, goal={'id': 2, 'text': '🎯' * handoff._MIN_HIGHLIGHT_CHARS + '…'},
                       truncated=True)
        prompt = handoff._PROMPT + handoff.encode_material(minimum)
        with patch.object(handoff, 'PROMPT_BYTES', len(prompt.encode())):
            self.assertEqual(handoff.render_handoff_prompt(material), prompt)
        with patch.object(handoff, 'PROMPT_BYTES', len(prompt.encode()) - 1):
            self.assertIsNone(handoff.render_handoff_prompt(material))
        self.assertEqual(material['goal']['text'], '🎯' * 360)

    def test_long_handoff_trims_only_prompt_and_preserves_reset_and_recovery(self):
        self.policy(turn_threshold=2, reserve_turns=1)
        execute_command('sid', 'rule add 始终保留此规则', self.root)
        for turn in ('automatic', 'manual'):
            prefix = handoff._PROMPT
            if turn == 'manual':
                execute_command('sid', 'handoff reset', self.root)
                execute_command('sid', 'handoff now', self.root)
                prefix = handoff._RESET_SCOPE + prefix
            query = (turn + '必须验证' + '中文🎯"\\\n' * 60)[:360]
            reply = ('决定下一步' + '进度🧪' * 120)[:360]
            handle(dict(hook_event_name='UserPromptSubmit', session_id='sid', turn_id=turn,
                        prompt=query), self.root)
            result = self.stop(turn, reply)
            self.assertEqual(result['decision'], 'block')
            prompt = result['reason']
            self.assertTrue(prompt.startswith(prefix))
            self.assertLessEqual(len(prompt.encode()), handoff.PROMPT_BYTES)
            sent = json.loads(prompt[len(prefix):])
            with journal('sid', self.root) as memory:
                frozen = memory.meta['handoff_material']
                self.assertEqual(memory.meta['handoff_state'], 'requested')
            self.assertGreater(len((prefix + handoff.encode_material(frozen)).encode()), handoff.PROMPT_BYTES)
            self.assertTrue(sent['truncated'])
            self.assertEqual(sent['rules'], frozen['rules'])
            self.assertEqual(sent['recall'], dict(frozen['recall'], keywords=[]))
            self.assertEqual(frozen['goal']['text'], query)
            self.assertTrue(sent['goal']['text'].startswith(turn))
            self.assertTrue(sent['goal']['text'].endswith('…'))
            self.assertLess(len(sent['decisions']['text']), len(sent['progress']['text']))
            if turn == 'manual':
                self.assertNotIn('automatic', prompt)
                self.assertEqual(sent['reset_after_message_id'], frozen['reset_after_message_id'])
            final = execute_command('sid', 'handoff show', self.root)
            self.assertIn('\n'.join('> ' + line for line in query.splitlines()), final)
            self.assertEqual(self.stop(turn, final), {})
            saved = (self.root / 'handoffs' / 'sid.md').read_text()
            self.assertIn(handoff.encode_material(frozen), saved)
            self.assertEqual(execute_command('sid', 'handoff show', self.root), final)

    def test_unfit_rules_require_manual_recovery_without_block_or_retry(self):
        self.policy(turn_threshold=2, reserve_turns=1)
        rule = '不可丢失的规则' * 450
        execute_command('sid', 'rule add ' + rule, self.root)
        result = self.stop('first', 'original work')
        self.assertEqual(set(result), {'systemMessage'})
        self.assert_manual(result, 'prompt_budget_exceeded', '交接提示词超出长度预算')
        self.assertIn(':cs handoff show', result['systemMessage'])
        self.assertNotIn('不可丢失', result['systemMessage'])
        self.assertEqual(self.stop('next', 'unrelated work'), {})
        with journal('sid', self.root) as memory:
            self.assertEqual(memory.meta['handoff_state'], 'manual_required')
            self.assertEqual(memory.meta['handoff_attempts'], 1)
            self.assertIn('budget', memory.meta['handoff_error'])
            self.assertNotIn('不可丢失', memory.meta['handoff_error'])
            self.assertEqual(memory.meta['handoff_material']['rules'][0]['text'], rule)
        shown = execute_command('sid', 'handoff show', self.root)
        self.assertIn(rule, shown)
        self.assertIn('original work', shown)
        self.assertNotIn('unrelated work', shown)

    def test_reset_before_first_handoff_counts_only_new_distinct_turns(self):
        self.policy(turn_threshold=4, reserve_turns=1)
        self.stop('old1')
        self.stop('old2')
        status = execute_command('sid', 'handoff reset', self.root)
        self.assertIn('epoch turns: 0 / 3 (exact)', status)
        self.assertIn('session turns: 2 (exact)', status)
        with journal('sid', self.root) as memory:
            self.assertEqual(memory.meta['turn_count'], 0)
            self.assertTrue(memory.meta['handoff_epoch_started_at'])
        self.assertEqual(self.stop('old2', 'late retry'), {})
        self.assertEqual(self.stop('new1'), {})
        self.assertEqual(self.stop('new1', 'retry'), {})
        self.assertEqual(self.stop('new2'), {})
        self.assertIn('epoch turns: 2 / 3', execute_command('sid', 'handoff status', self.root))
        self.assertEqual(self.stop('new3').get('decision'), 'block')
        with journal('sid', self.root) as memory:
            self.assertEqual(memory.turn_stats(), (5, 'exact'))
            self.assertEqual(memory.meta['handoff_turn_baseline'], 2)
            self.assertEqual(memory.meta['handoff_trigger'], 'turn')
            self.assertEqual(memory.meta['turn_count'], 3)
            self.assertEqual(memory.meta['handoff_material']['turn_count'], 3)

    def test_reset_after_delivery_clears_request_but_keeps_history(self):
        self.policy(turn_threshold=3, reserve_turns=1)
        self.stop('one')
        self.assertEqual(self.stop('two').get('decision'), 'block')
        final = execute_command('sid', 'handoff show', self.root)
        self.assertEqual(self.stop('two', final), {})
        with journal('sid', self.root) as memory:
            self.assertEqual(memory.meta['handoff_state'], 'delivered')
            snapshot = memory.meta['handoff_snapshot_id']
        status = execute_command('sid', 'handoff reset', self.root)
        self.assertIn('state: idle', status)
        self.assertIn('attempts: 0', status)
        self.assertIn('epoch turns: 0 / 2', status)
        with journal('sid', self.root) as memory:
            self.assertNotIn('handoff_material', memory.meta)
            self.assertNotIn('handoff_baseline_turn', memory.meta)
            self.assertIsNone(memory.meta['handoff_snapshot_id'])
            self.assertTrue(memory.restore(snapshot))
            self.assertTrue(memory.search('answer', 2))
        self.assertTrue((self.root / 'handoffs' / 'sid.md').is_file())
        self.assertEqual(self.stop('three'), {})
        self.assertIn('answer three', execute_command('sid', 'handoff show', self.root))
        self.assertEqual(self.stop('four').get('decision'), 'block')

    def test_reset_starts_empty_even_without_previous_messages_or_snapshot(self):
        execute_command('sid', 'handoff reset', self.root)
        shown = execute_command('sid', 'handoff show', self.root)
        self.assertIn('当前交接周期暂无可用资料', shown)
        self.assertNotIn(START_MARKER, shown)
        with journal('sid', self.root) as memory:
            memory.add('user', 'first task', 'first')
        self.assertIn('first task', execute_command('sid', 'handoff show', self.root))
        execute_command('sid', 'handoff reset', self.root)
        self.assertNotIn('first task', execute_command('sid', 'handoff show', self.root))

    def test_reset_isolates_show_manual_prompt_and_recovery_from_old_snapshot(self):
        with journal('sid', self.root) as memory:
            memory.add('user', 'oldgoal must keep oldconstraint', 'old')
        execute_command('sid', 'handoff now', self.root)
        self.stop('old', 'oldwork decided oldplan next step oldtodo')
        final = execute_command('sid', 'handoff show', self.root)
        self.stop('old', final)
        path = self.root / 'handoffs' / 'sid.md'
        saved = path.read_bytes()
        execute_command('sid', 'rule add pinned preference', self.root)
        execute_command('sid', 'handoff reset', self.root)
        self.assertIn('当前交接周期暂无可用资料', execute_command('sid', 'handoff show', self.root))
        self.assertEqual(path.read_bytes(), saved)
        with journal('sid', self.root) as memory:
            memory.add('user', 'newgoal', 'new')
            memory.add('assistant', 'newprogress', 'new')
        shown = execute_command('sid', 'handoff show', self.root)
        self.assertIn('newgoal', shown)
        self.assertIn('newprogress', shown)
        self.assertIn('pinned preference', shown)
        self.assertNotIn('old', shown)
        execute_command('sid', 'handoff now', self.root)
        prompt = self.stop('next', 'newreply')['reason']
        self.assertIn('handoff reset', prompt)
        self.assertNotIn('oldgoal', prompt)
        with journal('sid', self.root) as memory:
            material = memory.meta['handoff_material']
            self.assertEqual(material['goal']['text'], 'newgoal')
            self.assertEqual(material['progress']['text'], 'newreply')
            for key in ('decisions', 'constraints', 'pending'):
                self.assertIsNone(material[key])
            self.assertNotIn('old', str(material['recent_messages']))
            self.assertNotIn('oldgoal', material['recall']['keywords'])
            self.assertIn('oldgoal', str(memory.restore()))
            self.assertTrue(memory.search('oldgoal', 1))
        self.stop('next', 'missing markers')
        recovered = execute_command('sid', 'handoff show', self.root)
        self.assertIn('newreply', recovered)
        self.assertNotIn('old', recovered)

    def test_automatic_handoff_rebuilds_epoch_highlights_beyond_recent_window(self):
        self.policy(turn_threshold=10, reserve_turns=1)
        with journal('sid', self.root) as memory:
            memory.add('user', 'stalegoal must keep stalelimit', 'prior')
            memory.add('assistant', 'decided staleplan todo staletask', 'prior')
            memory.snapshot('manual', 20)
        execute_command('sid', 'handoff reset', self.root)
        with journal('sid', self.root) as memory:
            memory.add('user', 'currentgoal must keep limit', '0')
            memory.add('assistant', 'decided newplan todo check', '0')
            for i in range(1, 8):
                memory.add('user', f'request {i}', str(i))
                memory.add('assistant', f'answer {i}', str(i))
            memory.snapshot('manual', 20)
        result = self.stop('8')
        self.assertEqual(result['decision'], 'block')
        self.assertNotIn('stale', result['reason'])
        with journal('sid', self.root) as memory:
            material = memory.meta['handoff_material']
            self.assertNotIn('currentgoal', str(material['recent_messages']))
            self.assertEqual(material['goal']['text'], 'currentgoal must keep limit')
            self.assertEqual(material['latest_request']['text'], 'request 7')
            self.assertEqual(material['progress']['text'], 'answer 8')
            self.assertEqual(material['constraints']['id'], material['goal']['id'])
            self.assertEqual(material['decisions']['text'], 'decided newplan todo check')
            self.assertEqual(material['pending']['id'], material['decisions']['id'])
            self.assertEqual(material['turn_count'], 9)
        self.stop('8', execute_command('sid', 'handoff show', self.root))
        self.assertNotIn('stale', (self.root / 'handoffs' / 'sid.md').read_text())

    def test_reset_excludes_late_old_turns_and_keeps_manual_request_armed(self):
        self.stop('old', 'prior reply')
        with journal('sid', self.root) as memory:
            memory.mark_turn_completed('completion-only')
        execute_command('sid', 'handoff reset', self.root)
        execute_command('sid', 'handoff now', self.root)
        self.assertEqual(self.stop('old', 'late retry'), {})
        self.assertIn('state: armed', execute_command('sid', 'handoff status', self.root))
        log = self.root / 'rollout.jsonl'
        log.write_text(json.dumps({'type': 'event_msg', 'payload': {
            'type': 'agent_message', 'turn_id': 'completion-only', 'message': 'late transcript'}}) + '\n')
        result = self.stop('new', 'current reply', transcript_path=str(log), stop_hook_active=True)
        self.assertIn('systemMessage', result)
        shown = execute_command('sid', 'handoff show', self.root)
        self.assertIn('current reply', shown)
        self.assertNotIn('late', shown)
        with journal('sid', self.root) as memory:
            self.assertTrue(memory.search('late', 2))
            self.assertEqual(memory.meta['handoff_material']['turn_count'], 1)

    def test_reset_filters_delayed_rollout_without_losing_legacy_messages(self):
        log = self.root / 'rollout.jsonl'
        def line(kind, body, **extra):
            return json.dumps({'type': 'event_msg', 'payload': {'type': kind, 'message': body}, **extra}) + '\n'
        tail = line('agent_message', 'prior tail', timestamp='2001-01-01T00:00:00Z')
        log.write_text(line('user_message', 'prior prompt') + tail[:-1])
        execute_command('sid', 'handoff reset', self.root, transcript_path=str(log))
        # The last line was incomplete at reset. Its timestamp, unlike its new
        # journal ID, still identifies it as pre-reset history.
        with log.open('a') as stream:
            stream.write('\n' + line('user_message', 'current prompt'))
        self.stop('current', 'current reply', transcript_path=str(log))
        shown = execute_command('sid', 'handoff show', self.root)
        self.assertIn('current prompt', shown)
        self.assertIn('current reply', shown)
        self.assertNotIn('prior', shown)
        self.assertIn('prior tail', execute_command('sid', 'memory list', self.root))

    def test_reset_rejects_previous_final_while_waiting_for_transcript_reply(self):
        execute_command('sid', 'handoff now', self.root)
        self.stop('old', 'previous reply')
        previous = execute_command('sid', 'handoff show', self.root)
        execute_command('sid', 'handoff reset', self.root)
        execute_command('sid', 'handoff now', self.root)
        self.stop('new', 'current reply')
        final = execute_command('sid', 'handoff show', self.root)
        self.assertEqual(self.stop('old', previous), {})
        self.assertIn('state: requested', execute_command('sid', 'handoff status', self.root))
        with journal('sid', self.root) as memory:
            memory.add('assistant', final, 'new')
            memory.add('assistant', previous, 'old')
            memory.add('assistant', previous, created='2001-01-01T00:00:00Z')
        self.assertEqual(handle({'hook_event_name': 'Stop', 'session_id': 'sid'}, self.root), {})
        self.assertIn('state: delivered', execute_command('sid', 'handoff status', self.root))
        self.assertEqual(execute_command('sid', 'handoff show', self.root), final)

    def test_reset_does_not_copy_shared_history_or_disable_shared_recall(self):
        execute_command('sid', 'scope project', self.root, cwd=self.root)
        execute_command('sid', 'memory set design staleproject', self.root, cwd=self.root)
        self.assertIn('staleproject', execute_command('sid', 'handoff show', self.root, cwd=self.root))
        execute_command('sid', 'handoff reset', self.root, cwd=self.root)
        self.stop('new', 'new work', cwd=str(self.root))
        shown = execute_command('sid', 'handoff show', self.root, cwd=self.root)
        self.assertNotIn('staleproject', shown)
        self.assertIn(':cs scope project', shown)
        self.assertIn('staleproject', execute_command('sid', 'memory list', self.root, cwd=self.root))

    def test_repeated_reset_and_reenable_keep_latest_baseline(self):
        self.policy(turn_threshold=3, reserve_turns=1)
        self.stop('one')
        execute_command('sid', 'handoff reset', self.root)
        self.assertEqual(self.stop('two'), {})
        execute_command('sid', 'handoff off', self.root)
        execute_command('sid', 'handoff reset', self.root)
        status = execute_command('sid', 'handoff on', self.root)
        self.assertIn('baseline turn: 2', status)
        self.assertIn('epoch turns: 0 / 2', status)
        self.assertIn('当前交接周期暂无可用资料', execute_command('sid', 'handoff show', self.root))
        self.assertEqual(self.stop('three'), {})
        prompt = self.stop('four')['reason']
        self.assertIn('answer three', prompt)
        self.assertNotIn('answer two', prompt)
        self.assertNotIn('answer one', prompt)

    def test_existing_baseline_without_epoch_timestamp_survives_stop(self):
        self.policy(turn_threshold=3, reserve_turns=1)
        with journal('sid', self.root) as memory:
            memory.mark_turn_completed('old')
            memory.meta.update(handoff_epoch=1, handoff_turn_baseline=1)
        self.assertEqual(self.stop('new'), {})
        self.assertEqual(self.stop('new', 'retry'), {})
        self.assertEqual(self.stop('last').get('decision'), 'block')
        with journal('sid', self.root) as memory:
            self.assertEqual(memory.meta['handoff_turn_baseline'], 1)

    def test_reset_syncs_pending_rollout_before_capturing_baseline(self):
        self.policy(turn_threshold=3, reserve_turns=1)
        log = self.root / 'rollout.jsonl'
        def complete(turn):
            with log.open('a') as stream:
                print(json.dumps({'type': 'event_msg', 'payload': {
                    'type': 'task_complete', 'turn_id': turn}}), file=stream)
        complete('old1')
        complete('old2')
        result = dispatch(dict(hook_event_name='UserPromptSubmit', session_id='sid',
                               prompt=':cs handoff reset', transcript_path=str(log)))
        self.assertEqual(result.get('decision'), 'block')
        self.assertIn('baseline turn: 2', result['reason'])
        complete('late')
        # A CLI reset has no hook path, but can reuse the saved cursor.
        self.assertIn('baseline turn: 3', execute_command('sid', 'handoff reset', self.root))
        self.assertEqual(self.stop('new', transcript_path=str(log)), {})
        self.assertEqual(self.stop('last', transcript_path=str(log)).get('decision'), 'block')

    def test_reset_keeps_token_guard_until_usage_drops(self):
        self.policy(token_threshold=100, reserve_tokens=10)
        with journal('sid', self.root) as memory:
            memory.meta['last_total_tokens'] = 90
        self.assertEqual(self.stop('first').get('decision'), 'block')
        execute_command('sid', 'handoff reset', self.root)
        self.assertEqual(self.stop('still-high'), {})
        with journal('sid', self.root) as memory:
            memory.meta['last_total_tokens'] = 89
        self.assertEqual(self.stop('below'), {})
        with journal('sid', self.root) as memory:
            memory.meta['last_total_tokens'] = 90
        self.assertEqual(self.stop('high-again').get('decision'), 'block')
        with journal('sid', self.root) as memory:
            self.assertEqual(memory.meta['handoff_trigger'], 'token')

    def test_reset_uses_unique_rollout_and_reports_fallback_quality(self):
        log = self.root / 'sessions' / 'rollout-2026-sid.jsonl'
        log.parent.mkdir()
        log.write_text(json.dumps({'type': 'event_msg', 'payload': {
            'type': 'agent_message', 'message': 'legacy reply'}}) + '\n')
        status = execute_command('sid', 'handoff reset', self.root)
        self.assertIn('epoch turns: 0 / 89 (fallback)', status)
        self.assertIn('session turns: 1 (fallback)', status)
        with journal('sid', self.root) as memory:
            self.assertEqual(memory.meta['turn_count_quality'], 'fallback')

    def test_reset_respects_paused_recording(self):
        self.policy(turn_threshold=3, reserve_turns=1)
        self.stop('old')
        execute_command('sid', 'off', self.root)
        log = self.root / 'rollout.jsonl'
        log.write_text(json.dumps({'type': 'event_msg', 'payload': {
            'type': 'agent_message', 'turn_id': 'paused', 'message': 'paused reply'}}) + '\n')
        status = execute_command('sid', 'handoff reset', self.root, transcript_path=str(log))
        self.assertIn('baseline turn: 1', status)
        self.assertNotIn('paused reply', execute_command('sid', 'memory list', self.root))

    def test_token_and_turn_thresholds_report_combined_trigger(self):
        self.policy(token_threshold=100, reserve_tokens=10, turn_threshold=3, reserve_turns=1)
        with journal('sid', self.root) as memory:
            memory.meta.update(last_total_tokens=90, last_context_window=1000)
            for turn in ('a', 'b'):
                memory.add('user', f'prompt {turn}', turn)
                memory.add('assistant', f'answer {turn}', turn)
        result = handle({'hook_event_name': 'Stop', 'session_id': 'sid',
                         'last_assistant_message': 'final', 'turn_id': 'c'}, self.root)
        self.assertEqual(result.get('decision'), 'block')
        self.assertIn('trigger: token_and_turn', execute_command('sid', 'handoff status', self.root))

    def test_default_handoff_reserves_last_of_90_turns(self):
        self.assertIn('250000 tokens/90 turns', execute_command('sid', 'default', self.root))
        status = execute_command('sid', 'handoff on', self.root)
        self.assertIn('turn threshold: 90', status)
        self.assertIn('turns remaining: 89', status)
        with journal('sid', self.root) as memory:
            for i in range(87):
                memory.add('assistant', f'answer {i}', f't{i}')
        self.assertEqual(self.stop('t87'), {})
        self.assertIn('turns remaining: 1', execute_command('sid', 'handoff status', self.root))
        self.assertEqual(self.stop('t88')['decision'], 'block')
        self.assertIn('trigger: turn', execute_command('sid', 'handoff status', self.root))

    def test_turn_id_deduplicates_retries_and_respects_explicit_100_turns(self):
        self.policy(token_threshold=1000000, turn_threshold=100, reserve_turns=1)
        for turn in ('a', 'b'):
            with journal('sid', self.root) as memory:
                memory.add('user', f'prompt {turn}', turn)
                memory.add('assistant', f'answer {turn}', turn)
                memory.add('assistant', f'retry {turn}', turn)
        with journal('sid', self.root) as memory:
            self.assertEqual(memory.turn_stats()[0], 2)
            for index in range(95):
                turn = f't{index}'
                memory.add('user', f'prompt {turn}', turn)
                memory.add('assistant', f'answer {turn}', turn)
        self.assertEqual(self.stop('penultimate'), {})
        self.assertIn('epoch turns: 98 / 99', execute_command('sid', 'handoff status', self.root))
        result = handle({'hook_event_name': 'Stop', 'session_id': 'sid',
                         'last_assistant_message': 'final', 'turn_id': 'last'}, self.root)
        self.assertEqual(result['decision'], 'block')
        self.assertIn('turn', result['reason'])

    def assert_manual(self, result, code, hint):
        self.assertEqual(set(result), {'systemMessage'})
        message = result['systemMessage']
        self.assertIn(hint, message)
        self.assertIn(':cs handoff show', message)
        status = execute_command('sid', 'handoff status', self.root)
        self.assertIn('state: manual_required', status)
        self.assertIn(code, status)
        self.assertIn(hint, status)
        with journal('sid', self.root) as memory:
            self.assertEqual(memory.meta['handoff_error_code'], code)
            self.assertNotIn('private_detail', memory.meta['handoff_error'])
        self.assertNotIn('private_detail', message + status)

    def test_format_failure_messages_identify_the_failed_check(self):
        execute_command('sid', 'handoff config attempts 1', self.root)
        cases = (
            ('# Session Handoff', '# private_detail', 'invalid_title', '主标题'),
            ('## 6. 文件状态', '', 'invalid_sections', '文件状态'),
            ('### 已完成', '### 已完成\n### 已完成', 'invalid_sections', '重复'),
            ('未验证', '', 'empty_section', '测试状态'),
            ('scope: session', 'scope: project', 'invalid_recall', 'Recall'),
        )
        for original, replacement, code, hint in cases:
            with self.subTest(code=code):
                execute_command('sid', 'handoff now', self.root)
                self.assertEqual(self.stop('t')['decision'], 'block')
                result = self.stop('t', VALID_HANDOFF.replace(original, replacement))
                self.assert_manual(result, code, hint)
                self.assertEqual(self.stop('t', 'no retry'), {})

    def test_missing_or_damaged_material_is_recoverable(self):
        for turn, damaged in enumerate((None, [], {}, {'recall': None}, {'recall': {}})):
            with self.subTest(damaged=damaged):
                execute_command('sid', 'handoff now', self.root)
                self.assertEqual(self.stop(str(turn), 'work to recover')['decision'], 'block')
                with journal('sid', self.root) as memory:
                    memory.meta['handoff_material'] = damaged
                result = self.stop(str(turn), VALID_HANDOFF)
                self.assert_manual(result, 'missing_material', '交接资料')
                self.assertIn('work to recover', execute_command('sid', 'handoff show', self.root))

    def test_damaged_nested_evidence_does_not_leave_the_request_pending(self):
        execute_command('sid', 'handoff now', self.root)
        self.stop('t', 'recoverable')
        with journal('sid', self.root) as memory:
            memory.meta['handoff_material']['recent_messages'] = [None]
        self.assert_manual(self.stop('t', VALID_HANDOFF), 'missing_material', '交接资料')
        self.assertIn('recoverable', execute_command('sid', 'handoff show', self.root))

    def test_save_failure_keeps_recovery_private_and_never_reblocks(self):
        execute_command('sid', 'handoff now', self.root)
        self.stop('t', 'frozen progress')
        with journal('sid', self.root) as memory:
            memory.meta['handoff_output_path'] = 'previous recovery file'
        with patch('codex_session_controls.lifecycle.save_handoff', side_effect=OSError('private_detail')):
            result = self.stop('t', VALID_HANDOFF)
        self.assert_manual(result, 'save_failed', '保存失败')
        self.assertIn('output: none', execute_command('sid', 'handoff status', self.root))
        self.assertEqual(self.stop('t', 'do not retry'), {})
        self.assertIn('frozen progress', execute_command('sid', 'handoff show', self.root))
        self.assertFalse(handoff.handoff_path(self.root, 'sid').exists())

    def test_legacy_error_text_is_never_displayed_and_new_requests_clear_errors(self):
        for action in ('now', 'on', 'reset'):
            with self.subTest(action=action):
                with journal('sid', self.root) as memory:
                    memory.meta.update(handoff_state='failed', handoff_error='private_detail',
                                       handoff_error_code='private_detail')
                self.assertNotIn('private_detail', execute_command('sid', 'handoff status', self.root))
                status = execute_command('sid', 'handoff ' + action, self.root)
                self.assertNotIn('error:', status)
                with journal('sid', self.root) as memory:
                    self.assertIsNone(memory.meta.get('handoff_error'))
                    self.assertIsNone(memory.meta.get('handoff_error_code'))
        execute_command('sid', 'handoff now', self.root)
        self.stop('new', 'new work')
        with journal('sid', self.root) as memory:
            memory.meta.update(handoff_error='stale', handoff_error_code='invalid_markers')
        self.assertEqual(self.stop('new', VALID_HANDOFF), {})
        with journal('sid', self.root) as memory:
            self.assertEqual(memory.meta['handoff_state'], 'delivered')
            self.assertIsNone(memory.meta.get('handoff_error'))
            self.assertIsNone(memory.meta.get('handoff_error_code'))

    def test_missing_marker_is_manual_and_show_recovers(self):
        self.policy(token_threshold=10, reserve_tokens=1, turn_threshold=1000)
        with journal('sid', self.root) as memory:
            memory.meta.update(last_total_tokens=9, last_context_window=100)
            memory.add('user', 'implement handoff', 'turn-1')
        handle({'hook_event_name': 'Stop', 'session_id': 'sid', 'last_assistant_message': 'normal'}, self.root)
        result = handle({'hook_event_name': 'Stop', 'session_id': 'sid',
                         'last_assistant_message': 'missing markers'}, self.root)
        self.assert_manual(result, 'invalid_markers', '标记')
        with journal('sid', self.root) as memory:
            self.assertEqual(memory.meta['handoff_state'], 'manual_required')
        shown = execute_command('sid', 'handoff show', self.root)
        self.assertIn(START_MARKER, shown)
        self.assertIn('implement handoff', shown)

    def test_configured_attempts_retry_invalid_replies_with_the_same_snapshot(self):
        execute_command('sid', 'handoff config turn 2 attempts 3', self.root)
        execute_command('sid', 'handoff on', self.root)
        self.assertEqual(self.stop('t', 'original progress')['decision'], 'block')
        preview = execute_command('sid', 'handoff show', self.root)
        with journal('sid', self.root) as memory:
            frozen = memory.meta['handoff_material']
            snapshot = memory.meta['handoff_snapshot_id']
        for attempt in (2, 3):
            retry = self.stop('t', 'private_detail', stop_hook_active=True)
            self.assertEqual(retry.get('decision'), 'block')
            self.assertIn('original progress', retry['reason'])
            self.assertNotIn('private_detail', retry['reason'])
            self.assertLessEqual(len(retry['reason'].encode()), handoff.PROMPT_BYTES)
            with journal('sid', self.root) as memory:
                self.assertEqual(memory.meta['handoff_attempts'], attempt)
                self.assertEqual(memory.meta['handoff_state'], 'requested')
                self.assertEqual(memory.meta['handoff_material'], frozen)
                self.assertEqual(memory.meta['handoff_snapshot_id'], snapshot)
        self.assert_manual(self.stop('t', 'invalid again', stop_hook_active=True), 'invalid_markers', '标记')
        self.assertEqual(self.stop('next'), {})
        self.assertEqual(execute_command('sid', 'handoff show', self.root), preview)

    def test_default_retry_reports_specific_errors_and_stops_after_three_attempts(self):
        execute_command('sid', 'handoff now', self.root)
        self.assertEqual(load_state('sid', self.root).handoff.max_attempts, 3)
        self.assertEqual(self.stop('t')['decision'], 'block')
        for original, replacement, hint in (('ID: sid', 'ID: private_detail', '旧会话 ID'),
                                            ('scope: session', 'scope: global', 'scope')):
            retry = self.stop('t', VALID_HANDOFF.replace(original, replacement), stop_hook_active=True)
            self.assertEqual(retry['decision'], 'block')
            status = execute_command('sid', 'handoff status', self.root)
            self.assertIn('retry reason: invalid_recall', status)
            for text in (status, retry['reason']):
                self.assertIn(hint, text)
                self.assertNotIn('private_detail', text)
        self.assert_manual(self.stop('t', VALID_HANDOFF.replace('auto', 'deep')), 'invalid_recall', '模式')
        self.assertEqual(self.stop('t', SLOT_HANDOFF), {})
        self.assertFalse(handoff.handoff_path(self.root, 'sid').exists())

    def test_saved_attempt_limits_and_new_session_defaults_are_independent(self):
        execute_command('sid', 'default handoff attempts 1', self.root)
        handle(dict(hook_event_name='SessionStart', session_id='sid'), self.root)
        self.assertEqual(load_state('sid', self.root).handoff.max_attempts, 1)
        summary = execute_command('sid', 'default handoff attempts 3', self.root)
        self.assertIn('handoff attempts: 3', summary)
        self.assertEqual(load_state('sid', self.root).handoff.max_attempts, 1)
        self.assertEqual(load_state('next', self.root).handoff.max_attempts, 3)
        for invalid in ('', ' 0', ' -1', ' 2 extra'):
            with self.assertRaises(ValueError):
                execute_command('sid', 'default handoff attempts' + invalid, self.root)
        self.assertEqual(load_state('next', self.root).handoff.max_attempts, 3)

    def test_retry_after_missing_reply_can_deliver_and_stops_early(self):
        execute_command('sid', 'handoff config attempts 3', self.root)
        execute_command('sid', 'handoff now', self.root)
        self.assertEqual(self.stop('t')['decision'], 'block')
        retry = handle(dict(hook_event_name='Stop', session_id='sid', turn_id='t',
                            stop_hook_active=True), self.root)
        self.assertEqual(retry.get('decision'), 'block')
        self.assertEqual(self.stop('t', VALID_HANDOFF, stop_hook_active=True), {})
        self.assertEqual(self.stop('next'), {})
        status = execute_command('sid', 'handoff status', self.root)
        self.assertIn('state: delivered', status)
        self.assertIn('\nattempts: 2\n', status)
        self.assertNotIn('error:', status)

    def test_attempts_never_reblock_an_unrelated_stop_hook_on_bad_reply(self):
        execute_command('sid', 'handoff config attempts 3', self.root)
        for turn in ('other', None):
            with self.subTest(turn=turn):
                execute_command('sid', 'handoff now', self.root)
                self.assertEqual(self.stop('t')['decision'], 'block')
                result = self.stop(turn, 'invalid', stop_hook_active=True)
                self.assert_manual(result, 'invalid_markers', '标记')
                self.assertEqual(self.stop('t'), {})
                self.assertIn('\nattempts: 1\n', execute_command('sid', 'handoff status', self.root))

    def test_configured_attempts_do_not_start_a_request_on_a_competing_continuation(self):
        execute_command('sid', 'handoff config attempts 3', self.root)
        execute_command('sid', 'handoff now', self.root)
        self.assert_manual(self.stop('t', stop_hook_active=True), 'stop_hook_active', 'Stop Hook')
        self.assertEqual(self.stop('t'), {})

    def test_missing_assistant_output_is_manual_required(self):
        self.policy(token_threshold=10, reserve_tokens=1, turn_threshold=1000)
        with journal('sid', self.root) as memory:
            memory.meta.update(last_total_tokens=9, last_context_window=100)
        first = handle({'hook_event_name': 'Stop', 'session_id': 'sid',
                        'last_assistant_message': 'normal'}, self.root)
        self.assertEqual(first['decision'], 'block')
        result = handle({'hook_event_name': 'Stop', 'session_id': 'sid'}, self.root)
        self.assert_manual(result, 'missing_reply', '未收到')
        with journal('sid', self.root) as memory:
            self.assertEqual(memory.meta['handoff_state'], 'manual_required')

    def test_requested_handoff_blocks_normal_prompt_even_when_memory_is_paused(self):
        self.policy(token_threshold=10, reserve_tokens=1, turn_threshold=1000)
        with journal('sid', self.root) as memory:
            memory.meta.update(last_total_tokens=9, last_context_window=100)
        update = handle({'hook_event_name': 'Stop', 'session_id': 'sid'}, self.root)
        self.assertEqual(update['decision'], 'block')
        execute_command('sid', 'off', self.root)
        result = handle({'hook_event_name': 'UserPromptSubmit', 'session_id': 'sid',
                         'prompt': 'continue business work'}, self.root)
        self.assertIn('additionalContext', result['hookSpecificOutput'])
        self.assertIn('SESSION_HANDOFF', result['hookSpecificOutput']['additionalContext'])

    def test_commands_and_old_schema_migrate(self):
        status = execute_command('sid', 'handoff status', self.root)
        self.assertIn('token threshold: 250000', status)
        self.assertIn('state: idle', status)
        self.assertIn('state: armed', execute_command('sid', 'handoff now', self.root))
        self.assertIn('state: idle', execute_command('sid', 'handoff reset', self.root))
        path = self.root / 'sessions' / 'legacy.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({'schema': 1, 'recall': False}))
        migrated = load_state('legacy', self.root)
        self.assertEqual(migrated.schema, SCHEMA)
        self.assertFalse(migrated.recall)
        self.assertEqual(migrated.pirten, load_state('fresh', self.root).pirten)
        self.assertEqual(json.loads(path.read_text())['schema'], SCHEMA)

    def test_handoff_config_updates_thresholds_and_status_budget(self):
        status = execute_command('sid', 'handoff config token 120 turn 12 reserve-tokens 20 reserve-turns 2 attempts 3', self.root)
        self.assertIn('token threshold: 120', status)
        self.assertIn('turn threshold: 12', status)
        self.assertIn('tokens remaining: unknown', status)
        self.assertEqual(load_state('sid', self.root).handoff.max_attempts, 3)
        with self.assertRaises(ValueError):
            execute_command('sid', 'handoff config unknown 1', self.root)

    def test_config_validates_both_merged_reserves_before_saving(self):
        execute_command('sid', 'handoff on', self.root)
        path = self.root / 'sessions' / 'sid.json'
        original = path.read_bytes()
        for args, field in (
                ('turn 90 reserve-turns 90', 'reserve-turns'),
                ('reserve-turns 91 attempts 3', 'reserve-turns'),
                ('turn 1', 'reserve-turns'),
                ('token 100 reserve-tokens 101', 'reserve-tokens'),
                ('reserve-tokens 250000', 'reserve-tokens'),
                ('token 12000 turn 20', 'reserve-tokens')):
            with self.subTest(args=args):
                with self.assertRaisesRegex(ValueError, field):
                    execute_command('sid', 'handoff config ' + args, self.root)
                self.assertEqual(path.read_bytes(), original)
        self.assertEqual(self.stop('first'), {})
        # Individually these thresholds conflict with the old reserves.
        status = execute_command('sid', 'handoff config turn 1 token 5 reserve-turns 0 reserve-tokens 0',
                                 self.root)
        self.assertIn('turn threshold: 1', status)
        self.assertIn('token cutoff: 5', status)
        self.assertIn('handoff: on', status)

    def test_legacy_invalid_reserves_suspend_automatic_handoff_until_corrected(self):
        for field, bad, fix in (('reserve_turns', 90, 'reserve-turns 1'),
                                ('reserve_tokens', 250001, 'reserve-tokens 1000')):
            for enabled in (True, False):
                with self.subTest(field=field, enabled=enabled):
                    sid = field + str(enabled)
                    execute_command(sid, 'handoff off', self.root)
                    path = self.root / 'sessions' / f'{sid}.json'
                    config = json.loads(path.read_text())
                    config['handoff'].update({'enabled': enabled, field: bad})
                    path.write_text(json.dumps(config))
                    original = path.read_bytes()
                    with journal(sid, self.root) as memory:
                        memory.meta['last_total_tokens'] = 100
                    event = dict(hook_event_name='Stop', session_id=sid, turn_id='t',
                                 last_assistant_message='first answer')
                    self.assertEqual(handle(event, self.root), {})
                    status = execute_command(sid, 'handoff status', self.root)
                    self.assertIn('handoff: off', status)
                    self.assertIn('handoff config', status)
                    self.assertIn(field.replace('_', '-'), status)
                    with self.assertRaisesRegex(ValueError, field.replace('_', '-')):
                        execute_command(sid, 'handoff on', self.root)
                    self.assertEqual(path.read_bytes(), original)
                    status = execute_command(sid, 'handoff config ' + fix, self.root)
                    self.assertIn('handoff: off', status)
                    self.assertNotIn('config error', status)
                    self.assertIn('handoff: on', execute_command(sid, 'handoff on', self.root))
                    self.assertEqual(handle(event, self.root), {})

    def test_replacing_handoff_archives_previous_file(self):
        from datetime import datetime, timezone
        material = {'goal': None, 'latest_request': None, 'progress': None, 'decisions': None,
                    'constraints': None, 'pending': None,
                    'recall': {'enabled': False, 'mode': 'auto', 'scope': 'session',
                               'old_session_id': 'sid', 'keywords': [], 'commands': [':cs scope session', ':cs recall off']},
                    'recent_messages': [], 'shared_notes': [], 'rules': []}
        first = handoff.render_deterministic_handoff(material)
        stamp = datetime.now(timezone.utc).isoformat()
        handoff.save_handoff(self.root, 'sid', trigger='manual', snapshot_id=1,
                             material=material, final_output=first, created_at=stamp, epoch=1)
        handoff.save_handoff(self.root, 'sid', trigger='manual', snapshot_id=2,
                             material=material, final_output=first, created_at=stamp + 'x', epoch=2)
        archives = list((self.root / 'handoffs' / 'history' / 'sid').glob('*.md'))
        self.assertEqual(len(archives), 1)
        self.assertIn(first, archives[0].read_text())

    def test_manual_now_overrides_disabled_automatic_policy(self):
        self.assertIn('handoff: off', execute_command('sid', 'handoff off', self.root))
        execute_command('sid', 'handoff now', self.root)
        result = handle({'hook_event_name': 'Stop', 'session_id': 'sid',
                         'last_assistant_message': 'normal'}, self.root)
        self.assertEqual(result.get('decision'), 'block')

    def test_active_stop_hook_keeps_a_recoverable_snapshot(self):
        self.policy(token_threshold=10, reserve_tokens=1, turn_threshold=1000)
        with journal('sid', self.root) as memory:
            memory.meta.update(last_total_tokens=9, last_context_window=100)
            memory.add('user', 'recover this work', 'turn-1')
        result = handle({'hook_event_name': 'Stop', 'session_id': 'sid',
                         'last_assistant_message': 'normal',
                         'stop_hook_active': True}, self.root)
        self.assert_manual(result, 'stop_hook_active', 'Stop Hook')
        shown = execute_command('sid', 'handoff show', self.root)
        self.assertIn('recover this work', shown)


if __name__ == '__main__':
    unittest.main()
