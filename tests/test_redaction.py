import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from codex_session_controls import handoff
from codex_session_controls.commands import execute_command
from codex_session_controls.lifecycle import handle
from codex_session_controls.memory import journal, open_memory, shared_path


class HandoffRedactionTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        env = patch.dict(os.environ, CODEX_HOME=str(self.root), CODEX_SESSION_CONTROLS_HOME=str(self.root))
        env.start()
        self.addCleanup(env.stop)

    def command(self, command):
        return execute_command('sid', command, self.root)

    def stop(self, message):
        return handle(dict(hook_event_name='Stop', session_id='sid', turn_id='t',
                           last_assistant_message=message), self.root)

    def test_redaction_covers_both_legacy_pattern_sets_and_is_idempotent(self):
        for example in ('password=demo', 'secret:\n demo', 'MY_APP_TOKEN=demo', 'api key: "demo word"',
                        json.dumps({'client_secret': 'demo "quoted" word'}),
                        "'passwd': 'demo word'", 'Bearer ' + 'x' * 12,
                        'ghp_' + 'x' * 12, 'AIza-' + 'x' * 12, 'AIza' + 'x' * 20):
            with self.subTest(example=example):
                masked = handoff.redact('before ' + example + ' after')
                self.assertIn('[REDACTED]', masked)
                self.assertNotIn('demo', masked)
                self.assertNotIn('word', masked)
                self.assertNotIn('x' * 12, masked)
                self.assertTrue(masked.startswith('before ') and masked.endswith(' after'))
                self.assertEqual(handoff.redact(masked), masked)
        ordinary = 'token threshold: 100; keep context and 用户要求'
        self.assertEqual(handoff.redact(ordinary), ordinary)

    def test_all_export_paths_are_masked_before_keyword_extraction(self):
        self.command('scope global')
        self.command('rule add MY_TOKEN=rulecanary')
        with open_memory(shared_path('global', self.root, self.root)) as shared:
            shared.add('user', 'secret="some notecanary"', 'other')
        with journal('sid', self.root) as memory:
            memory.add('user', 'task ' + json.dumps({'password': 'messagecanary'}), 't')
            memory.meta['cwd'] = '/demo/token=pathcanary'
        self.command('handoff now')
        prompt = self.stop('next step: MY_SECRET=replycanary')['reason']
        sent = json.loads(prompt[len(handoff._PROMPT):])
        with journal('sid', self.root) as memory:
            frozen = memory.meta['handoff_material']
            self.assertIn('messagecanary', memory.recent(2)[1]['body'])  # Original journal is unchanged.
        self.assertEqual(sent, frozen)
        self.assertIn('task', frozen['recall']['keywords'])
        self.assertTrue(frozen['rules'] and frozen['shared_notes'])
        preview = self.command('handoff show')
        final = preview.replace('## 6. 文件状态', '## 6. 文件状态\nAPP_TOKEN=finalcanary')
        self.assertEqual(self.stop(final), {})
        saved = handoff.handoff_path(self.root, 'sid').read_text(encoding='utf-8')
        self.assertIn(handoff.encode_material(frozen), saved)
        for output in (prompt, preview, saved, self.command('handoff show')):
            self.assertNotIn('canary', output.lower())
            self.assertIn('[REDACTED]', output)

    def test_masking_precedes_excerpt_cutoff(self):
        with journal('sid', self.root) as memory:
            memory.add('user', 'a' * 349 + ' ghp_' + 'x' * 20, 't')
        self.assertNotIn('ghp_', self.command('handoff show'))

    def test_legacy_split_field_and_keywords_are_not_replayed_by_pending_request(self):
        self.command('handoff now')
        self.stop('safe progress')
        with journal('sid', self.root) as memory:
            frozen = memory.meta['handoff_material']
            frozen['redaction_version'] = 1
            frozen['recent_messages'][0]['text'] = 'work pass\nword=oldcanary'
            frozen['recall']['keywords'] = ['oldcanary']
        reply = handle(dict(hook_event_name='UserPromptSubmit', session_id='sid',
                            turn_id='next', prompt='continue'), self.root)
        for text in (reply['hookSpecificOutput']['additionalContext'], self.command('handoff show')):
            self.assertNotIn('oldcanary', text)
            self.assertIn('[REDACTED]', text)

    def test_legacy_split_field_after_a_real_newline_is_masked_on_restore_and_handoff(self):
        with journal('sid', self.root) as memory:
            for i, text in enumerate(('status\npass\nword=keycanary', 'status\npassword=first\nvaluecanary',
                                      'status\nsk-abcdef\ncredentialcanary', 'normal\nline',
                                      'work pass\nword=one ok\nstatus\npass\nword=othercanary')):
                memory.add('assistant', text, f't{i}')
            memory.meta.pop('legacy_message_boundary')
            memory.snapshot('manual', 5)
        with journal('sid', self.root) as memory:
            restored = [r['text'] for r in memory.restore()]
        self.assertIn('normal\nline', restored)
        self.assertNotIn('canary', str(restored))
        self.assertNotIn('canary', self.command('handoff show'))

    def test_legacy_trimmed_keywords_are_rebuilt_only_from_surviving_evidence(self):
        self.command('handoff now')
        self.stop('safe progress')
        with journal('sid', self.root) as memory:
            frozen = memory.meta['handoff_material']
            frozen.pop('redaction_version', None)
            frozen['truncated'] = True
            frozen['recall']['keywords'] = ['oldcanary']
            self.assertEqual(memory.frozen_handoff_material('sid')['recall']['keywords'], ['safe', 'progress'])
            frozen['recent_messages'] = []
            clean = memory.frozen_handoff_material('sid')
            self.assertEqual(clean['recall']['keywords'], [])
            self.assertNotIn('redaction_version', frozen)
            frozen['redaction_version'] = True  # Not a trusted version number.
            self.assertEqual(memory.frozen_handoff_material('sid')['recall']['keywords'], [])
        preview = self.command('handoff show')
        self.assertNotIn('oldcanary', preview)
        self.assertEqual(self.stop(preview), {})
        self.assertNotIn('oldcanary', handoff.handoff_path(self.root, 'sid').read_text(encoding='utf-8'))

    def test_legacy_delivered_final_cannot_replay_detached_keywords(self):
        self.command('handoff now')
        self.stop('work')
        preview = self.command('handoff show')
        self.assertEqual(self.stop(preview.replace('检索关键词', '检索关键词 oldcanary')), {})
        with journal('sid', self.root) as memory:
            frozen = memory.meta['handoff_material']
            frozen.pop('redaction_version', None)
            frozen.update(recent_messages=[], truncated=True)
            frozen['recall']['keywords'] = ['oldcanary']
        self.assertNotIn('oldcanary', self.command('handoff show'))

    def test_upgrade_does_not_store_a_pending_reply_with_obsolete_keywords(self):
        self.command('handoff now')
        self.stop('work')
        preview = self.command('handoff show')
        with journal('sid', self.root) as memory:
            frozen = memory.meta['handoff_material']
            frozen.pop('redaction_version', None)
            frozen.update(recent_messages=[], truncated=True)
            frozen['recall']['keywords'] = ['oldcanary']
        result = self.stop(preview.replace('检索关键词', '检索关键词 oldcanary'))
        self.assertIn(':cs handoff show', result['systemMessage'])
        self.assertNotIn('oldcanary', self.command('handoff show'))
        self.assertFalse(handoff.handoff_path(self.root, 'sid').exists())

    def test_delivered_legacy_keywords_do_not_bypass_masking_via_saved_final(self):
        self.command('handoff now')
        self.stop('work')
        preview = self.command('handoff show')
        self.assertEqual(self.stop(preview.replace('检索关键词', '检索关键词 oldcanary')), {})
        with journal('sid', self.root) as memory:
            frozen = memory.meta['handoff_material']
            frozen['recent_messages'][0]['text'] = 'task MY_TOKEN=oldcanary'
            frozen['recall']['keywords'] = ['task', 'oldcanary']
        self.assertNotIn('oldcanary', self.command('handoff show'))

    def test_old_frozen_evidence_and_derived_keywords_are_not_reexported(self):
        self.command('handoff now')
        self.stop('work')
        with journal('sid', self.root) as memory:
            frozen = memory.meta['handoff_material']
            frozen['recent_messages'][0]['text'] = 'task MY_TOKEN=oldcanary'
            frozen['recall']['keywords'] = ['task', 'oldcanary']
        preview = self.command('handoff show')
        self.assertIn('task', preview)
        self.assertNotIn('oldcanary', preview)
        self.assertEqual(self.stop(preview), {})
        saved = handoff.handoff_path(self.root, 'sid').read_text(encoding='utf-8')
        self.assertNotIn('oldcanary', saved)


if __name__ == '__main__':
    unittest.main()
