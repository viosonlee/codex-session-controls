"""Synthetic launch clients only. Never create or send to a real session."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from codex_session_controls import launch_native, launcher, paseo
from codex_session_controls.commands import execute_command
from codex_session_controls.handoff import handoff_path
from codex_session_controls.hook import dispatch
from codex_session_controls.state import load_state


class LaunchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.log = self.root / 'rollout.jsonl'
        env = patch.dict(os.environ, CODEX_HOME=tmp.name, CODEX_SESSION_CONTROLS_HOME=tmp.name,
                         CODEX_SESSION_CONTROLS_LAUNCH_DEPTH='',
                         CODEX_THREAD_ID='sid', PASEO_HOME='', PASEO_AGENT_ID='', PASEO_WORKSPACE_ID='')
        env.start()
        self.addCleanup(env.stop)
        self.model = 'demo/large'
        self.native = self.mock('codex_session_controls.launch_native.start', 'queued')
        self.paseo = self.mock('codex_session_controls.paseo.launch', 'sent')
        self.command('default handoff model-prefix demo')

    def mock(self, name, result):
        p = patch(name, return_value=result)
        self.addCleanup(p.stop)
        return p.start()

    def command(self, text, sid='sid', **kwargs):
        return execute_command(sid, text, self.root, cwd=self.root, transcript_path=str(self.log), **kwargs)

    def event(self, name, **kwargs):
        event = dict(hook_event_name=name, session_id='sid', turn_id='turn', cwd=str(self.root),
                     transcript_path=str(self.log), model=self.model)
        return dispatch(dict(event, **kwargs))

    def request(self, prompt='please finish'):
        self.command('handoff config turn 1 reserve-turns 0')
        self.event('UserPromptSubmit', prompt=prompt)
        result = self.event('Stop', last_assistant_message='a result')
        self.assertEqual(result['decision'], 'block')
        self.paseo.assert_not_called()
        return self.command('handoff show')

    def deliver(self, final, **kwargs):
        return self.event('Stop', stop_hook_active=True, last_assistant_message=final, **kwargs)

    def context(self, **overrides):
        data = dict(model=self.model, effort='high', turn_id='turn', sandbox_policy={'type': 'workspace-write'})
        with self.log.open('a') as log:
            print(json.dumps(dict(type='turn_context', payload=dict(data, **overrides))), file=log)

    def bind_paseo(self, **overrides):
        agent = '11111111-2222-4333-8444-555555555555'
        os.environ.update(PASEO_HOME=str(self.root), PASEO_AGENT_ID=agent, PASEO_WORKSPACE_ID='ws')
        path = self.root / 'agents' / 'group' / (agent + '.json')
        path.parent.mkdir(parents=True, exist_ok=True)
        data = dict(id=agent, provider='codex', cwd=str(self.root), workspaceId='ws',
                    runtimeInfo=dict(model='demo/model', thinkingOptionId='high', sessionId='sid'),
                    persistence=dict(sessionId='sid'))
        path.write_text(json.dumps(dict(data, **overrides)))
        return path

    def test_prefix_requires_explicit_launch_opt_in_and_defaults_are_isolated(self):
        self.event('SessionStart')
        self.command('default handoff auto-launch auto')
        self.command('default launch mode native')
        self.assertEqual(load_state('sid', self.root).handoff.auto_launch, 'off')
        self.assertEqual(load_state('next', self.root).handoff.auto_launch, 'auto')
        self.assertEqual(load_state('next', self.root).handoff.launch_mode, 'native')
        self.assertEqual(self.deliver(self.request()), {})
        self.paseo.assert_not_called()
        self.native.assert_not_called()
        for invalid in ('launch mode remote', 'handoff auto-launch enable', 'default launch mode bad',
                        'handoff launch extra', 'launch check extra', 'default handoff auto-launch'):
            with self.assertRaises(ValueError):
                self.command(invalid)

    def test_automatic_delivery_after_commit_coalesces_stop_and_manual_launch(self):
        self.command('handoff auto-launch auto')
        final = self.request()
        self.context()
        self.context(model='foreign', effort='low', session_id='other')
        result = self.deliver(final)
        self.assertIn('paseo | sent', result['systemMessage'])
        job, _ = self.paseo.call_args.args
        self.assertEqual((job['model'], job['effort']), (self.model, 'high'))
        self.assertIn(final, job['prompt'])
        self.assertTrue(job['prompt'].startswith('[cs handoff depth=1]'))
        self.assertNotIn('deterministic_material', job['prompt'])
        self.assertEqual(self.deliver(final), {})
        self.assertIn('already requested', self.command('handoff launch'))
        self.assertIn(job['key'], self.command('handoff status'))
        self.assertNotIn('please finish', self.command('launch status'))
        self.paseo.assert_called_once()
        self.native.assert_not_called()

    def test_manual_launch_requires_current_verified_final_not_show_fallback(self):
        final = self.request()
        with self.assertRaises(ValueError):
            self.command('handoff launch')
        self.deliver(final)
        path = handoff_path(self.root, 'sid')
        original = path.read_bytes()
        path.write_bytes(b'corrupt')
        with self.assertRaises(ValueError):
            self.command('handoff launch')
        self.paseo.assert_not_called()
        path.write_bytes(original)
        self.assertIn('sent', self.command('handoff launch'))
        self.command('handoff reset')
        with self.assertRaises(ValueError):
            self.command('handoff launch')
        self.paseo.assert_called_once()

    def test_model_override_or_invalid_answer_never_launch(self):
        self.command('handoff auto-launch auto')
        final = self.request()
        self.deliver(final, model='Demo/large')
        self.event('Stop', last_assistant_message='stale')
        self.paseo.assert_not_called()
        self.command('handoff on')
        self.command('handoff auto-launch on')
        self.event('Stop', turn_id='again', last_assistant_message='progress')
        self.deliver('not a valid handoff', turn_id='again')
        self.paseo.assert_not_called()

    def test_auto_launch_on_is_independent_of_prefix_and_off_keeps_manual(self):
        self.model = 'other'
        self.command('handoff on')
        self.command('handoff auto-launch on')
        self.deliver(self.request(), effort='xhigh')
        self.assertEqual(self.paseo.call_args.args[0]['effort'], 'xhigh')
        self.command('handoff auto-launch off')
        self.assertIn('auto-launch: off', self.command('launch status'))
        self.assertIn('sent', self.command('new next', model=self.model))

    def test_depth_limit_still_permits_manual_continuation(self):
        self.command('handoff auto-launch auto')
        result = self.deliver(self.request('[cs handoff depth=3]\nprior task'))
        self.assertIn('depth limit', result['systemMessage'])
        self.paseo.assert_not_called()
        self.assertIn('sent', self.command('handoff launch'))
        self.assertTrue(self.paseo.call_args.args[0]['prompt'].startswith('[cs handoff depth=0]'))

    def test_local_limit_allows_tenth_automatic_continuation(self):
        self.assertIn('automatic depth: 0 / 3', self.command('handoff auto-launch auto'))
        (self.root / 'launch.json').write_text('{"max_auto_depth": 10}')
        final = self.request('[cs handoff depth=9]\nprior task')
        self.assertIn('automatic depth: 9 / 10', self.command('handoff status'))
        self.deliver(final)
        self.paseo.assert_called_once()
        self.assertTrue(self.paseo.call_args.args[0]['prompt'].startswith('[cs handoff depth=10]'))

    def test_local_limit_blocks_eleventh_automatic_continuation(self):
        (self.root / 'launch.json').write_text('{"max_auto_depth": 10}')
        self.command('handoff auto-launch auto')
        result = self.deliver(self.request('[cs handoff depth=10]\nprior task'))
        self.assertIn('depth limit', result['systemMessage'])
        status = self.command('launch status')
        self.assertIn('automatic depth: 10 / 10', status)
        self.assertIn('effective: off', status)
        self.paseo.assert_not_called()
        self.native.assert_not_called()

    def test_invalid_local_depth_uses_default(self):
        for value in ('{', '[]', '{"max_auto_depth": true}', '{"max_auto_depth": 11}'):
            with self.subTest(value=value):
                (self.root / 'launch.json').write_text(value)
                self.assertIn('automatic depth: 0 / 3', self.command('launch status'))

    def test_child_stop_never_launches(self):
        self.command('handoff auto-launch on')
        self.deliver(self.request(), agent_id='child')
        self.paseo.assert_not_called()
        self.native.assert_not_called()

    def test_hook_passes_task_verbatim_and_rejects_consent_replay(self):
        task = """Don't change "settings".\nCheck C:\\folder and 'quotes'."""
        self.event('UserPromptSubmit', prompt=':cs new ' + task)
        self.assertEqual(self.paseo.call_args.args[0]['prompt'], task)
        result = self.event('UserPromptSubmit', prompt=':cs new 授权当前会话读取旧会话 demo 的历史')
        self.assertIn('history access', result['reason'])
        self.paseo.assert_called_once()

    def test_different_working_directory_cannot_reuse_a_final(self):
        self.deliver(self.request())
        other = self.root / 'different'
        other.mkdir()
        result = self.event('UserPromptSubmit', cwd=str(other), prompt=':cs handoff launch')
        self.assertIn('workspace mismatch', result['reason'])
        self.paseo.assert_not_called()

    def test_interrupted_launch_has_no_native_retry(self):
        self.command('handoff auto-launch auto')
        self.paseo.return_value = 'unknown'
        self.assertIn('unknown', self.deliver(self.request())['systemMessage'])
        self.assertIn('already requested', self.command('handoff launch'))
        self.paseo.assert_called_once()
        self.native.assert_not_called()

    def test_blank_and_task_requests_are_independent_and_obey_live_settings(self):
        self.context()
        self.paseo.return_value = 'created'
        self.event('UserPromptSubmit', prompt=':cs new', reasoning_effort='low')
        job, _ = self.paseo.call_args.args
        self.assertEqual((job['prompt'], job['model'], job['effort']), ('', self.model, 'low'))
        self.assertIn('already requested', self.command('new', turn_id='turn'))
        self.paseo.assert_called_once()
        self.command('new "test -- $(no-shell)"', turn_id='second')
        self.assertEqual(self.paseo.call_args.args[0]['prompt'], 'test -- $(no-shell)')
        with self.assertRaises(ValueError):
            self.command('new :cs handoff now')
        with self.assertRaises(ValueError):
            self.command('new task', model='demo_token=synthetic-canary')
        self.assertNotIn('synthetic-canary', self.command('launch status'))

    def test_only_precreation_unavailability_allows_native_fallback(self):
        self.context()
        for outcome in ('blocked', 'created', 'unknown', 'delivery_unknown', 'sent'):
            self.paseo.return_value = outcome
            self.assertIn(outcome, self.command('new task'))
            self.native.assert_not_called()
        self.paseo.return_value = 'unavailable'
        self.assertIn('Paseo unavailable', self.command('new task'))
        job = self.native.call_args.args[0]
        self.assertEqual((job['model'], job['effort'], job['sandbox']), (self.model, 'high', 'workspace-write'))
        self.command('launch mode paseo')
        self.assertIn('paseo | unavailable', self.command('new task'))
        self.native.assert_called_once()
        self.paseo.reset_mock()
        self.command('launch mode native')
        self.assertIn('native | queued', self.command('new task'))
        self.paseo.assert_not_called()

    def test_mismatched_paseo_binding_blocks_both_backends(self):
        for change in (dict(id='other'), dict(provider='other'), dict(workspaceId='other'),
                       dict(cwd=str(self.root.parent)), dict(runtimeInfo=dict(sessionId='other')),
                       dict(persistence=dict(sessionId='other'))):
            with self.subTest(change=change):
                self.bind_paseo(**change)
                with self.assertRaisesRegex(ValueError, 'Paseo session or workspace mismatch'):
                    self.command('new task')
                self.paseo.assert_not_called()
                self.native.assert_not_called()

    def test_ambiguous_paseo_binding_blocks_both_backends(self):
        path = self.bind_paseo()
        other = path.parent.with_name('other')
        other.mkdir()
        shutil.copy(path, other)
        with self.assertRaisesRegex(ValueError, 'ambiguous Paseo binding'):
            self.command('new task')
        self.paseo.assert_not_called()
        self.native.assert_not_called()

    def test_old_worker_cannot_replace_a_later_result(self):
        self.command('launch mode native')
        self.command('new first')
        job = self.native.call_args.args[0]
        self.command('new second')
        self.assertIn('superseded', launcher.save_result(job, 'native', 'completed', 'old-target'))
        self.assertNotIn('old-target', self.command('launch status'))

    def test_mismatched_transcript_never_selects_model_or_starts(self):
        self.log.write_text(json.dumps(dict(type='session_meta', payload={'id': 'other'})) + '\n')
        with self.assertRaises(ValueError):
            self.command('new test')
        self.paseo.assert_not_called()
        self.native.assert_not_called()

    def test_native_blank_no_terminal_and_prompt_stdin(self):
        self.command('launch mode native')
        self.command('new', model=self.model, effort='high')
        job = self.native.call_args.args[0]
        with patch.dict(os.environ, TMUX='', DISPLAY='', WAYLAND_DISPLAY=''):
            self.assertEqual(launch_native.command(job), [])
        job.update(prompt='synthetic task')
        args = launch_native.command(job)
        self.assertEqual(args[:3], ['codex', 'exec', '--json'])
        self.assertNotIn(job['prompt'], args)
        self.assertIn('model_reasoning_effort="high"', args)

    @unittest.skipUnless(os.name == 'posix', 'test CLI uses a shebang')
    def test_native_worker_reads_real_json_lines_from_synthetic_cli(self):
        self.context()
        self.command('launch mode native')
        self.command('new "synthetic task"')
        job = self.native.call_args.args[0]
        cli = self.root / 'codex'
        cli.write_text("""#!/usr/bin/env python3
import sys, os, json
assert not os.getenv('CODEX_THREAD_ID') and not os.getenv('PASEO_AGENT_ID')
assert sys.stdin.read() == 'synthetic task'
assert sys.argv[sys.argv.index('--model')+1] == 'demo/large'
print(json.dumps({'type':'thread.started','thread_id':'native-test'}))
print(json.dumps({'type':'turn.completed'}))
""")
        cli.chmod(0o700)
        env = dict(launch_native.environment(), PATH=str(self.root) + os.pathsep + os.environ['PATH'])
        subprocess.run([os.sys.executable, '-I', '-B', launch_native.__file__],
                       input=json.dumps(job).encode(),
                       env=env, check=True, timeout=10)
        self.assertIn('native | completed | target native-test', self.command('launch status'))

    @contextmanager
    def synthetic_workspace(self):
        if os.name != 'posix' or not shutil.which('node'):
            self.skipTest('local Node SDK bridge')
        home = self.root
        agent = self.bind_paseo().stem
        (home / 'owner.sock').touch()
        (home / 'paseo.pid').write_text(json.dumps(dict(ownerEndpoint=str(home / 'owner.sock'), serverId='server')))
        (home / 'paseo').touch(mode=0o700)
        os.environ['PATH'] = str(home) + os.pathsep + os.environ['PATH']
        sdk = home / 'node_modules' / '@getpaseo' / 'client'
        sdk.mkdir(parents=True)
        (home / 'node_modules' / 'ws.js').write_text('module.exports = class {}')
        (sdk / 'index.js').write_text("""
const fs = require('fs')
const cwd = process.env.PASEO_HOME
const workspace = {id:'ws', directory:cwd, refresh:async()=>{}, agents:{create:async options=>{
  fs.writeFileSync(cwd+'/request', JSON.stringify(options))
  fs.appendFileSync(cwd+'/creates', options.agentId+'\\n')
  if (options.prompt === 'disconnect') throw new Error('lost connection after submission')
  if (options.prompt) {
    options.onEvent({phase:'agent_ready', agentId:options.agentId, workspaceId:'ws'})
    const id = options.prompt === 'no receipt' ? 'other' : options.agentId
    options.onEvent({phase:'prompt_started', agentId:id, workspaceId:'ws'})
  }
  return {id:options.agentId, workspaceId:'ws', send:async value=>fs.writeFileSync(cwd+'/sent',value)}
}}}
exports.createPaseoClient = () => ({
  connect:async()=>{}, close:async()=>{},
  workspaces:{ref:()=>workspace}, agents:{ref:()=>({refresh:async()=>{},cwd,workspaceId:'ws',
    address:{serverId:'server'},runtimeInfo:{provider:'codex',sessionId:'sid'}})}
})
""")
        with patch('codex_session_controls.paseo.launch', self.paseo_impl), patch.object(
                Path, 'is_socket', return_value=True):
            yield agent

    def test_sdk_bridge_with_synthetic_workspace(self):
        home = self.root
        with self.synthetic_workspace() as agent:
            self.assertIn('ready', self.command('launch check'))
            self.assertFalse((home / 'request').exists())
            self.assertIn('created', self.command('new'))
            blank = json.loads((home / 'request').read_text())
            self.assertNotIn('prompt', blank)
            self.assertNotIn('clientMessageId', blank)
            self.assertFalse((home / 'sent').exists())
            self.assertIn('sent', self.command('new hello'))
            options = json.loads((home / 'request').read_text())
            self.assertEqual(options['config'], dict(provider='codex/demo/model', thinkingOptionId='high'))
            self.assertNotIn('parent', options)
            self.assertEqual(options['prompt'], 'hello')
            self.assertEqual(options['agentId'], options['idempotencyKey'])
            self.assertEqual(options['clientMessageId'], options['agentId'])
            self.assertIn('delivery_unknown', self.command('new "no receipt"'))
            self.assertIn('paseo | unknown', self.command('new disconnect'))
            self.assertEqual(json.loads((home / 'request').read_text())['prompt'], 'disconnect')
            self.assertFalse((home / 'sent').exists())
            self.native.assert_not_called()
            with patch.object(subprocess, 'run', side_effect=subprocess.TimeoutExpired('fake', 1)):
                self.assertEqual(self.paseo_impl({'model': self.model}, {'source': agent}), 'unknown')

    def test_token_cutoff_through_paseo_first_prompt(self):
        with self.synthetic_workspace():
            self.command('handoff auto-launch auto')
            self.event('UserPromptSubmit', prompt='finish export')
            info = dict(model_context_window=380000, last_token_usage=dict(total_tokens=238125))
            self.log.write_text(json.dumps(dict(type='event_msg', payload=dict(type='token_count', info=info))) + '\n')
            self.assertIn('238125 Token', self.event('PostToolUse')['hookSpecificOutput']['additionalContext'])
            self.assertEqual(self.event('Stop', last_assistant_message='export checked')['decision'], 'block')
            self.assertIn('trigger: token', self.command('handoff status'))
            self.assertFalse((self.root / 'request').exists())
            final = self.command('handoff show')
            self.assertIn('paseo | sent', self.deliver(final)['systemMessage'])
            options = json.loads((self.root / 'request').read_text())
            self.assertTrue(options['prompt'].startswith('[cs handoff depth=1]'))
            self.assertIn(final, options['prompt'])
            self.assertEqual(options['env']['CODEX_SESSION_CONTROLS_LAUNCH_DEPTH'], '1')
            self.assertEqual(self.deliver(final), {})
            self.assertIn('already requested', self.command('handoff launch'))
            self.assertEqual((self.root / 'creates').read_text().splitlines(), [options['agentId']])
            self.assertFalse((self.root / 'sent').exists())
            self.native.assert_not_called()

    paseo_impl = staticmethod(paseo.launch)
