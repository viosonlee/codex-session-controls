import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest

from codex_session_controls import __version__
from codex_session_controls.commands import CommandError, execute_command, parse_command
from codex_session_controls.install import hook_command, install, registered, uninstall
from codex_session_controls.state import load_state, session_controls_home, session_path


class CommandTests(unittest.TestCase):
    def test_cli_reports_package_version_without_a_session(self):
        env = os.environ.copy()
        env.pop('CODEX_THREAD_ID', None)
        output = subprocess.check_output(
            [sys.executable, '-B', '-m', 'codex_session_controls.cli', '--version'],
            env=env, text=True)
        self.assertEqual(output.strip(), f'codex-session-controls {__version__}')

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_parser_accepts_colon_slash_and_bang(self):
        self.assertEqual(parse_command(":cs replies 75"), "replies 75")
        self.assertEqual(parse_command(" /CS status "), "status")
        self.assertEqual(parse_command("!cs on"), "on")
        self.assertIsNone(parse_command(":vcc replies 75"))
        self.assertIsNone(parse_command(" /VCC status "))
        self.assertIsNone(parse_command("!vcc on"))
        self.assertIsNone(parse_command("please use cs"))

    def test_help_is_multiline_and_default_command_works(self):
        help_text = execute_command("a", "help", self.root)
        self.assertIn("\n", help_text)
        self.assertNotIn(r"\n", help_text)
        self.assertIn(":cs update", help_text)
        self.assertNotIn(":vcc", help_text)
        self.assertIn("defaults updated", execute_command("a", "default context 90", self.root))

    def test_sessions_are_isolated(self):
        execute_command("a", "replies 75 keep 0", self.root)
        execute_command("a", "rule add use Chinese", self.root)
        execute_command("b", "context 80", self.root)
        a = load_state("a", self.root)
        b = load_state("b", self.root)
        self.assertEqual(a.compression.mode, "replies")
        self.assertEqual(a.compression.keep_replies, 0)
        self.assertEqual(len(a.rules), 1)
        self.assertEqual(b.compression.mode, "context")
        self.assertEqual(len(b.rules), 0)
        self.assertNotEqual(session_path("a", self.root), session_path("b", self.root))

    def test_rule_limit_and_updates(self):
        for i in range(10):
            execute_command("a", f"rule add rule-{i}", self.root)
        with self.assertRaises(CommandError):
            execute_command("a", "rule add overflow", self.root)
        execute_command("a", "rule edit 2 changed text", self.root)
        execute_command("a", "rule remove 1", self.root)
        state = load_state("a", self.root)
        self.assertEqual(len(state.rules), 9)
        self.assertEqual(next(rule for rule in state.rules if rule.id == 2).text, "changed text")

    def test_defaults_apply_only_to_new_sessions(self):
        execute_command("a", "replies 10", self.root)
        execute_command("x", "default context 90", self.root)
        self.assertEqual(load_state("new", self.root).compression.context_percent, 90)
        self.assertEqual(load_state("new", self.root).compression.mode, "context")
        self.assertEqual(load_state("a", self.root).compression.reply_threshold, 10)

    def test_reset_uses_defaults(self):
        execute_command("x", "default replies 100 keep 30", self.root)
        execute_command("a", "replies 10", self.root)
        execute_command("a", "rule add keep this", self.root)
        result = execute_command("a", "reset", self.root)
        self.assertIn("every 100", result)
        self.assertEqual(load_state("a", self.root).compression.reply_threshold, 100)
        self.assertEqual(load_state("a", self.root).rules, [])


class HookTests(unittest.TestCase):
    def test_hook_blocks_only_session_controls_commands(self):
        root = Path(tempfile.mkdtemp())
        try:
            env = os.environ.copy()
            env["CODEX_SESSION_CONTROLS_HOME"] = str(root)
            hook = Path(__file__).parents[1] / "codex_session_controls" / "hook.py"
            def run(prompt):
                process = subprocess.run(
                    [sys.executable, str(hook)],
                    input=json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": "sid-a", "prompt": prompt}),
                    text=True,
                    capture_output=True,
                    env=env,
                    check=True,
                )
                return json.loads(process.stdout)
            self.assertEqual(run("ordinary prompt"), {})
            result = run(":cs replies 75 keep 20")
            self.assertEqual(result["decision"], "block")
            self.assertIn("every 75", result["reason"])
            self.assertEqual(load_state("sid-a", root).compression.reply_threshold, 75)
            old_alias = run(":vcc status")
            self.assertNotIn("decision", old_alias)
            note = run(":cs memory set plan first line\nsecond line")
            self.assertEqual(note["decision"], "block")
            self.assertIn("first line second line", run(":cs memory list")["reason"])
            old_prefix = run('!VCC rule add "first line\nsecond line')
            self.assertNotIn("decision", old_prefix)
            self.assertNotIn(":cs memory", run(":cs memory list")["reason"])
            self.assertNotIn("decision", run(":css\nordinary text"))
        finally:
            import shutil
            shutil.rmtree(root)


class StatePathTests(unittest.TestCase):
    def test_default_and_legacy_state_directory_selection(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            env = {"CODEX_HOME": str(home)}
            self.assertEqual(session_controls_home(env), home / "session-controls")
            legacy = home / "vcc"
            legacy.mkdir()
            self.assertEqual(session_controls_home(env), legacy)
            (home / "session-controls").mkdir()
            self.assertEqual(session_controls_home(env), home / "session-controls")

    def test_explicit_state_directory_takes_precedence(self):
        override = Path("/tmp/csc-state-override")
        self.assertEqual(session_controls_home({"CODEX_SESSION_CONTROLS_HOME": str(override)}), override)
        self.assertEqual(session_controls_home({"VCC_HOME": str(override)}), override)


class InstallTests(unittest.TestCase):
    def test_cleanup_targets_only_legacy_handler_in_this_checkout(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            path = home / "hooks.json"
            checkout = Path(__file__).resolve().parents[1]
            def legacy(repo):
                command = shlex.join([sys.executable, str(repo / "codex_vcc" / "hook.py")])
                return {"type": "command", "command": command, "statusMessage": "Applying VCC command"}
            other = legacy(home)
            group = {"hooks": [legacy(checkout), other], "description": "keep"}
            old = {"hooks": {"UserPromptSubmit": [group]}}
            path.write_text(json.dumps(old))
            self.assertNotIn("UserPromptSubmit", registered(home))
            self.assertTrue(install(home)[1])
            self.assertFalse(install(home)[1])
            groups = json.loads(path.read_text())["hooks"]["UserPromptSubmit"]
            self.assertEqual(groups, [{"hooks": [other], "description": "keep"},
                                      {"hooks": [{"type": "command", "command": hook_command()}]}])
            self.assertTrue(uninstall(home)[1])
            remaining = json.loads(path.read_text())
            self.assertEqual(remaining, {"hooks": {"UserPromptSubmit": [groups[0]]}})
            path.write_text(json.dumps(old))
            self.assertTrue(uninstall(home)[1])
            self.assertEqual(json.loads(path.read_text()), remaining)

    def test_install_keeps_model_prefixes_and_gateway_settings_local(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            root = home / "session-controls"
            install(home)
            self.assertFalse(root.exists())
            self.assertEqual(load_state("clean", root).handoff.model_prefixes, [])
            execute_command("clean", "default handoff model-prefix local-only/", root)
            (root / "magpie.json").write_text('{"providers":["local-only"]}')
            settings = {p: p.read_bytes() for p in (root / "defaults.json", root / "magpie.json")}
            uninstall(home)
            install(home)
            self.assertEqual(settings, {p: p.read_bytes() for p in settings})
            self.assertEqual(load_state("new", root).handoff.model_prefixes, ["local-only/"])

    def test_install_upgrades_only_the_previous_managed_matcher(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            path = home / "hooks.json"
            old = (r"^(?:Agent|(?:collaboration\.)?(?:spawn_agent|spawn_agents_on_csv|"
                   r"resume_agent|followup_task|send_input|send_message))$")
            ours = {"type": "command", "command": hook_command()}
            other = {"matcher": old, "hooks": [{"type": "command", "command": "other"}]}
            path.write_text(json.dumps({"hooks": {"PreToolUse": [other, {"matcher": old, "hooks": [ours]}]}}))
            self.assertTrue(install(home)[1])
            groups = json.loads(path.read_text())["hooks"]["PreToolUse"]
            self.assertEqual(groups[0], other)
            self.assertEqual(len(groups), 2)
            self.assertRegex("collaborationspawn_agent", groups[1]["matcher"])
            self.assertFalse(install(home)[1])

    def test_install_merges_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            path = home / "hooks.json"
            path.write_text(json.dumps({"description": "keep me", "hooks": {"Stop": [{"hooks": []}]}}))
            first_path, changed = install(home)
            self.assertTrue(changed)
            self.assertEqual(first_path, path)
            data = json.loads(path.read_text())
            self.assertEqual(data["description"], "keep me")
            self.assertEqual(data["hooks"]["PostModelRequest"],
                             [{"hooks": [{"type": "command", "command": hook_command()}]}])
            matcher = data["hooks"]["PreToolUse"][0]["matcher"]
            self.assertRegex("spawn_agent", matcher)
            self.assertRegex("collaboration.spawn_agent", matcher)
            self.assertRegex("collaborationspawn_agent", matcher)
            self.assertRegex("multi_agent_v1send_input", matcher)
            self.assertNotRegex("collaborationstop_agent", matcher)
            self.assertNotRegex("Bash", matcher)
            self.assertNotRegex("mcp__external__spawn_agent", matcher)
            self.assertEqual(len(data["hooks"]["UserPromptSubmit"]), 1)
            command = data["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"]
            self.assertTrue(command.endswith("codex_session_controls/hook.py"))
            self.assertNotIn("install.py/hook.py", command)
            self.assertFalse(install(home)[1])
            self.assertTrue(uninstall(home)[1])
            self.assertFalse(uninstall(home)[1])
            self.assertNotIn("UserPromptSubmit", json.loads(path.read_text())["hooks"])


if __name__ == "__main__":
    unittest.main()
