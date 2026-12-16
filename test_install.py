"""Installer lifecycle checks with disposable source archives and client settings."""

import asyncio
import errno
import fcntl
import hashlib
import importlib.util
import json
import os
import shutil
import selectors
import sqlite3
import struct
import subprocess
import sys
import tarfile
import tempfile
import termios
import time
import tomllib
import unittest
from contextlib import contextmanager
from pathlib import Path

from delegate import call_tool, dispatch, thread_key
from installer import FILES, curses, textual_graph
from store import Store


SOURCE = Path(__file__).resolve().parent


class InstallTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="deleg8r test ")
        self.addCleanup(temporary.cleanup)
        folder = Path(temporary.name).resolve()
        home = folder / "home"
        home.mkdir()
        self.codex = home / "codex"
        self.claude = home / "claude"
        self.source = folder / "source"
        self.source.mkdir()
        self.archives = folder / "archives"
        self.archives.mkdir()
        self.revision_file = folder / "revision.json"
        self.state = home / "app"
        self.launcher = home / "bin" / "deleg8r"
        self.env = dict(
            os.environ, HOME=str(home), CODEX_HOME=str(self.codex), CLAUDE_CONFIG_DIR=str(self.claude),
            XDG_CACHE_HOME=str(home / "cache"), XDG_CONFIG_HOME=str(home / "config"),
            DELEG8R_COMMIT_BASE=self.archives.as_uri() + "/commits",
            DELEG8R_TREE_BASE=self.archives.as_uri() + "/trees", DELEG8R_REVISION_URL=self.revision_file.as_uri(), DELEG8R_ARCHIVE_BASE=self.archives.as_uri(),
            DELEG8R_INSTALL_DIR=str(self.state), DELEG8R_BIN_DIR=str(self.launcher.parent),
            DELEG8R_PYTHON=os.environ.get("DELEG8R_TEST_PYTHON", sys.executable), PYTHONDONTWRITEBYTECODE="1",
        )
        self.env["SHELL"] = "/bin/sh"
        self.env.pop("ZDOTDIR", None)
        for name in FILES:
            shutil.copy2(SOURCE / name, self.source / name)
        self.original = self.publish("Initial fixture")

    def run_command(self, *argv, check=True, input=None):
        return subprocess.run(argv, env=self.env, cwd=self.env["HOME"], input=input,
                              text=True, capture_output=True, check=check, timeout=30)

    def publish(self, message):
        revision = hashlib.sha1(message.encode()).hexdigest()
        with tarfile.open(self.archives / revision, "w:gz") as archive:
            for name in FILES:
                archive.add(self.source / name, arcname=f"deleg8r-{revision}/{name}")
        commits = self.archives / "commits"
        commits.mkdir(exist_ok=True)
        (commits / revision).write_text(json.dumps(dict(
            sha=revision, tree=dict(sha=revision), verification=dict(verified=True, reason="valid"))))
        trees = self.archives / "trees"
        trees.mkdir(exist_ok=True)
        entries = []
        for name in FILES:
            data = (self.source / name).read_bytes()
            digest = hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()
            entries.append(dict(path=name, type="blob", sha=digest))
        (trees / revision).write_text(json.dumps(dict(sha=revision, tree=entries)))
        self.revision_file.write_text(json.dumps({"sha": revision}))
        return revision

    def install(self, *flags):
        return self.run_command("sh", "-s", "--", *flags, input=(SOURCE / "install.sh").read_text())

    def test_chat_controls(self):
        self.install("--no-setup")
        self.env.update(CODEX_THREAD_ID="same", CLAUDE_CODE_SESSION_ID="same", DELEG8R_CHAT="other")

        def toggle(client, action):
            return self.run_command(self.launcher, "toggle", "--client", client, action).stdout

        self.assertIn("is off", toggle("codex", "off"))
        self.assertIn("is on", toggle("claude", "status"))
        self.env["CODEX_THREAD_ID"] = "next"
        self.assertIn("is on", toggle("codex", "status"))
        self.env["CODEX_THREAD_ID"] = "same"
        self.assertIn("is off", toggle("codex", "status"))
        self.assertIn("is on", toggle("codex", "on"))
        del self.env["CODEX_THREAD_ID"]
        result = self.run_command(self.launcher, "toggle", "--client", "codex", "off", check=False)
        self.assertEqual(result.returncode, 2)
        self.assertIn("CODEX_THREAD_ID", result.stderr)

    @unittest.skipUnless(shutil.which("claude") and shutil.which("codex"), "needs both real client CLIs")
    def test_chat_skill_ownership(self):
        custom = self.codex / "skills/deleg8r-off/SKILL.md"
        custom.parent.mkdir(parents=True)
        custom.write_text("my skill")
        self.install()
        self.run_command(self.launcher, "hook")
        self.assertEqual(custom.read_text(), "my skill")
        self.env.update(CODEX_THREAD_ID="codex-chat", CLAUDE_SESSION_ID="claude-chat")
        for home in (self.codex, self.claude):
            for action in ("off", "status", "on"):
                skill = home / f"skills/deleg8r-{action}/SKILL.md"
                if skill == custom:
                    continue
                body = skill.read_text()
                if home == self.codex:
                    self.assertIn("allow_implicit_invocation: false", (skill.parent / "agents/openai.yaml").read_text())
                else:
                    self.assertIn("disable-model-invocation: true", body)
                command = body.split("```sh\n")[1].split("\n")[0]
                expected = "off" if home == self.claude and action != "on" else "on"
                self.assertIn(f"is {expected}", self.run_command("sh", "-c", command).stdout)
        edited = self.claude / "skills/deleg8r-off/SKILL.md"
        edited.write_text("edited")
        self.run_command(self.launcher, "unhook")
        self.assertEqual(custom.read_text(), "my skill")
        self.assertEqual(edited.read_text(), "edited")
        for home in (self.codex, self.claude):
            self.assertFalse((home / "skills/deleg8r-on").exists())
            self.assertFalse((home / "skills/deleg8r-status").exists())

    def test_upgrade_claude_dispatch_matcher(self):
        from installer import hook_settings
        path = self.state / "settings.json"
        path.parent.mkdir()
        data, _, _ = hook_settings(path, self.launcher, "claude", True)
        old = data["hooks"]["PreToolUse"][0]
        old["matcher"] = "^(Edit|Write|MultiEdit|NotebookEdit|apply_patch)$"
        other = {"type": "command", "command": "true"}
        old["hooks"].append(other)
        path.write_text(json.dumps(data))
        updated, _, changed = hook_settings(path, self.launcher, "claude", True)
        self.assertTrue(changed)
        legacy, current = updated["hooks"]["PreToolUse"]
        self.assertEqual(legacy, dict(old, hooks=[other]))
        self.assertRegex("Agent", current["matcher"])
        path.write_text(json.dumps(updated))
        self.assertFalse(hook_settings(path, self.launcher, "claude", True)[2])

    def test_standard_reports_and_plain_output(self):
        result = self.install("--no-setup", "--yes")
        self.assertIn("--add-path", result.stdout)
        self.assertFalse((Path(self.env["HOME"]) / ".profile").exists())
        self.assertIn("Verified Git blob checksums", result.stderr)
        self.assertIn("usage: deleg8r", self.run_command(self.launcher).stdout)
        self.assertIn("Part of Orimovo", self.run_command(self.launcher, "about").stdout)
        version = self.run_command(self.launcher, "version", "--short").stdout
        self.assertEqual(version, f"deleg8r {self.original[:12]}\n")
        self.env.pop("NO_COLOR", None)
        self.env["FORCE_COLOR"] = "3"
        self.assertIn("\033[38;2;", self.run_command(self.launcher, "about").stdout)
        for flag in ("--no-color", "--plain"):
            self.assertNotIn("\033", self.run_command(self.launcher, flag, "about").stdout)
        self.env["NO_COLOR"] = "1"
        self.assertNotIn("\033", self.run_command(self.launcher, "about").stdout)
        self.run_command(self.launcher, "stats")
        for args in (("stats",), ("monitor",), ("chats",), ("version",), ("about",),
                     ("dashboard", "--chat", "sample"), ("chat", "--chat", "sample")):
            with self.subTest(args=args):
                result = self.run_command(self.launcher, *args, "--json")
                self.assertNotIn("\033", result.stdout)
                json.loads(result.stdout)
        self.assertEqual(json.loads(self.run_command(self.launcher, "--json", "version").stdout)["revision"],
                         self.original)
        self.assertEqual(self.run_command(self.launcher, "monitor", "--tail", "-1", check=False).returncode, 2)

    def test_tagged_version_and_diagnostics(self):
        tags = self.archives / "tags.json"
        tags.write_text(json.dumps([dict(name="v1.2.3", commit=dict(sha=self.original))]))
        self.env["DELEG8R_TAGS_URL"] = tags.as_uri()
        commit = self.archives / "commits" / self.original
        data = json.loads(commit.read_text())
        data["committer"] = dict(date="2026-12-13T01:00:00Z")
        commit.write_text(json.dumps(data))
        self.env["XDG_BIN_HOME"] = self.env.pop("DELEG8R_BIN_DIR")
        self.install("--no-setup")
        self.assertEqual(self.run_command(self.launcher, "version").stdout,
                         f"deleg8r v1.2.3 [{self.original[:12]}, 2026-12-13]\n")
        self.env["PATH"] = str(self.launcher.parent)
        result = self.run_command(self.launcher, "doctor", "--json", check=False)
        self.assertEqual(result.returncode, 1)
        self.assertFalse(json.loads(result.stdout)["healthy"])

    def test_tampered_update_preserves_release(self):
        self.install("--no-setup")
        revision = self.publish("Corrupt archive")
        metadata = self.archives / "trees" / revision
        tree = json.loads(metadata.read_text())
        tree["tree"][0]["sha"] = "0" * 40
        metadata.write_text(json.dumps(tree))
        result = self.run_command(self.launcher, "update", check=False)
        self.assertEqual(result.returncode, 1)
        self.assertIn("checksum mismatch", result.stderr)
        self.assertEqual((self.state / "current").resolve().name, self.original)

        revision = self.publish("Unverified commit")
        metadata = self.archives / "commits" / revision
        commit = json.loads(metadata.read_text())
        commit["verification"] = dict(verified=False, reason="invalid")
        metadata.write_text(json.dumps(commit))
        result = self.run_command(self.launcher, "update", check=False)
        self.assertEqual(result.returncode, 1)
        self.assertIn("signature verification failed", result.stderr)
        self.assertEqual((self.state / "current").resolve().name, self.original)

    def test_menu_navigation_and_restore(self):
        self.install("--no-setup")
        self.env.pop("NO_COLOR", None)
        with self.terminal() as (master, process):
            self.expect_terminal(master, b"deleg8r doctor")
            os.write(master, b"j")
            self.expect_terminal(master, b"deleg8r stats")
            fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", 10, 70, 0, 0))
            self.expect_terminal(master, b"\033[10;1H")
            os.write(master, b"/about\r")
            self.expect_terminal(master, b"enter back to the menu")
            os.write(master, b"\r")
            self.expect_terminal(master, b"deleg8r doctor")
            os.write(master, b"q")
            self.expect_terminal(master, b"?1049l")
            self.assertEqual(process.wait(timeout=5), 0)
            self.assertTrue(termios.tcgetattr(master)[3] & termios.ICANON)
        with self.terminal("--no-color") as (master, process):
            self.expect_terminal(master, b"deleg8r doctor")
            os.write(master, b"\x1b")
            self.assertEqual(process.wait(timeout=5), 130)
        with self.terminal("--plain") as (master, process):
            self.expect_terminal(master, b"usage: deleg8r")
            self.assertEqual(process.wait(timeout=5), 0)

    @unittest.skipUnless(curses, "needs curses")
    def test_menu_live_views(self):
        self.install("--no-setup")
        with self.terminal() as (master, process):
            self.expect_terminal(master, b"deleg8r doctor")
            for key, marker in ((b"2", b"STATS"), (b"3", b"Timeline")):
                os.write(master, key + b"\r")
                self.expect_terminal(master, marker)
                os.write(master, b"q")
                self.expect_terminal(master, b"enter back to the menu")
                os.write(master, b"\r")
                self.expect_terminal(master, b"deleg8r doctor")
            process.send_signal(2)
            self.expect_terminal(master, b"?1049l")
            self.assertEqual(process.wait(timeout=5), 130)

    def test_menu_reports_and_cancel_web(self):
        self.install("--no-setup")
        self.run_command(self.launcher, "stats")
        self.env.update(PATH=str(self.launcher.parent), BROWSER="/bin/true")
        with self.terminal("--no-color") as (master, process):
            self.expect_terminal(master, b"deleg8r doctor")
            for key, marker in ((b"1", b"supported coding client"), (b"4", b"No matching chats")):
                os.write(master, key + b"\r")
                output = self.expect_terminal(master, b"enter back to the menu")
                self.assertIn(marker, output)
                os.write(master, b"\r")
                self.expect_terminal(master, b"deleg8r doctor")
            os.write(master, b"5\r")
            self.expect_terminal(master, b"http://127.0.0.1:")
            process.send_signal(2)
            self.expect_terminal(master, b"enter back to the menu")
            os.write(master, b"q")
            self.assertEqual(process.wait(timeout=5), 0)

    def test_update_from_pre_web_bootstrap(self):
        old = (SOURCE / "install.sh").read_text().replace(', "progress.py", "plans.html", "clikit.py", "logos.json"', '')
        self.assertNotIn("progress.py", old)
        self.run_command("sh", "-s", "--", "--update", "--no-setup", input=old)
        for name in ("progress.py", "plans.html", "clikit.py", "logos.json"):
            self.assertEqual((self.state / "current" / name).read_bytes(), (SOURCE / name).read_bytes())
        self.assertIn("--token", self.run_command(self.launcher, "web", "--help").stdout)

    def test_install_update_and_failed_upgrade(self):
        self.install("--no-setup")
        self.assertEqual(self.run_command(self.launcher, "version").stdout.strip(), f"deleg8r {self.original[:12]}")
        request = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                   "params": {"protocolVersion": "2025-11-25"}}
        response = self.run_command(self.launcher, "serve", "--client", "codex",
                                    input=json.dumps(request) + "\n")
        self.assertEqual(json.loads(response.stdout)["result"]["serverInfo"]["name"], "task-delegation")
        db = self.state / "state.sqlite3"
        before = db.read_bytes()
        custom = self.state / "models.json"
        custom.write_text("{}\n")
        (self.source / "README.md").write_text("Updated fixture\n")
        updated = self.publish("Update fixture")
        # The installed launcher retains its paths when update is called from an ordinary shell.
        self.env.pop("DELEG8R_INSTALL_DIR")
        self.env.pop("DELEG8R_BIN_DIR")
        self.run_command(self.launcher, "update")
        self.assertEqual(self.run_command(self.launcher, "version").stdout.strip(), f"deleg8r {updated[:12]}")
        self.assertEqual(db.read_bytes(), before)
        self.assertEqual(custom.read_text(), "{}\n")

        (self.source / "models.py").write_text("broken syntax =\n")
        self.publish("Broken release")
        failed = self.run_command(self.launcher, "update", check=False)
        self.assertNotEqual(failed.returncode, 0)
        self.assertEqual(self.run_command(self.launcher, "version").stdout.strip(), f"deleg8r {updated[:12]}")

    def test_live_mcp_update_preserves_buffered_requests(self):
        source = self.source / "delegate.py"
        original = source.read_text()
        # Hold the first ping while the installer switches the release under this process.
        held_ping = """if method == "ping" and params.get("hold"):
        marker = Path("started")
        with marker.open("a") as log:
            log.write("once")
        while not Path("resume").exists():
            time.sleep(0.02)
        return {"release": "old"}
    if method == "ping":"""
        source.write_text(original.replace('if method == "ping":', held_ping))
        self.publish("First live version")
        self.install("--no-setup")
        home = Path(self.env["HOME"])
        proc = subprocess.Popen([self.launcher, "serve", "--client", "codex"], cwd=home, env=self.env,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                bufsize=0, text=True)
        def request(number, method="ping", **params):
            frame = {"jsonrpc": "2.0", "method": method, "params": params}
            if number is not None:
                frame["id"] = number
            return json.dumps(frame) + "\n"

        try:
            proc.stdin.write(request(1, "initialize") + request(2, hold=True) +
                             request(None, "notifications/initialized") + request(3))
            proc.stdin.flush()
            deadline = time.monotonic() + 8
            while not (home / "started").exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue((home / "started").exists())
            source.write_text(original.replace('if method == "ping":',
                'if method == "ping":\n        return {"release": "new", "setting": config["marker"]}'))
            (self.source / "models.json").write_text('{"marker":"bundled"}')
            self.publish("Next live version")
            self.run_command(self.launcher, "update")
            (home / "resume").touch()
            self.assertTrue(json.loads(proc.stdout.readline())["result"]["capabilities"]["tools"]["listChanged"])
            self.assertEqual(json.loads(proc.stdout.readline())["result"], {"release": "old"})
            self.assertEqual(json.loads(proc.stdout.readline())["method"], "notifications/tools/list_changed")
            self.assertEqual(json.loads(proc.stdout.readline())["result"], {"release": "new", "setting": "bundled"})
            (self.state / "models.json").write_text("invalid")
            self.publish("Broken config")
            self.run_command(self.launcher, "update")
            proc.stdin.write(request(4))
            proc.stdin.flush()
            self.assertEqual(json.loads(proc.stdout.readline())["result"]["setting"], "bundled")
            (self.state / "models.json").write_text('{"marker":"override"}')
            proc.stdin.write(request(5))
            proc.stdin.flush()
            self.assertEqual(json.loads(proc.stdout.readline())["method"], "notifications/tools/list_changed")
            self.assertEqual(json.loads(proc.stdout.readline())["result"]["setting"], "override")
            (self.state / "models.json").write_text('{"marker":"refreshed"}')
            self.run_command(self.launcher, "update")
            remember = request(6, "tools/call", name="remember", arguments={
                "thread": "live-chat", "key": "k", "kind": "fact", "text": "private"})
            out, err = proc.communicate(remember + request(7), timeout=10)
            self.assertEqual(proc.returncode, 0, err)
            self.assertIn("reload failed", err)
            frames = [json.loads(line) for line in out.splitlines()]
            self.assertEqual([frame.get("id") for frame in frames], [None, 6, 7])
            self.assertEqual(frames[2]["result"]["setting"], "refreshed")
            self.assertEqual((home / "started").read_text(), "once")
            self.assertIn("live-chat", self.run_command(self.launcher, "chats").stdout)
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                pipe.close()

    def test_update_installs_missing_skills_for_hooked_clients_without_database(self):
        from installer import hook_settings

        self.install("--no-setup")
        settings = {}
        for client, path in (("claude", self.claude / "settings.json"), ("codex", self.codex / "hooks.json")):
            path.parent.mkdir()
            data, _, _ = hook_settings(path, self.launcher, client, install=True)
            settings[path] = json.dumps(data)
            path.write_text(settings[path])
        self.publish("Add chat controls")
        for _ in range(2):
            self.run_command(self.launcher, "update")
            self.assertFalse((self.state / "state.sqlite3").exists())
            for path, original in settings.items():
                self.assertEqual(path.read_text(), original)
                for action in ("off", "on", "status"):
                    skill = path.parent / "skills" / f"deleg8r-{action}" / "SKILL.md"
                    self.assertIn(str(self.launcher), skill.read_text())
            self.assertTrue((self.codex / "skills/deleg8r-off/agents/openai.yaml").is_file())
        self.assertFalse((self.claude / ".claude.json").exists())
        self.assertFalse((self.codex / "config.toml").exists())

    def test_update_preserves_custom_skills_and_skips_other_launchers(self):
        from installer import hook_settings

        self.install("--no-setup")
        custom = self.codex / "skills/deleg8r-on/SKILL.md"
        custom.parent.mkdir(parents=True)
        custom.write_text("My skill")
        self.claude.mkdir()
        for client, path, launcher in (
            ("claude", self.claude / "settings.json", self.launcher.with_name("other")),
            ("codex", self.codex / "hooks.json", self.launcher),
        ):
            data, _, _ = hook_settings(path, launcher, client, install=True)
            path.write_text(json.dumps(data))
        self.run_command(self.launcher, "update")
        self.assertEqual(custom.read_text(), "My skill")
        self.assertTrue((self.codex / "skills/deleg8r-off/SKILL.md").is_file())
        self.assertFalse((self.claude / "skills").exists())

    def test_update_migrates_client_defaults_without_touching_projects(self):
        self.install("--no-setup")
        store = Store(self.state / "state.sqlite3")
        self.addCleanup(store.db.close)
        project = Path(self.env["HOME"]) / "project"
        project.mkdir()
        store.bind_project("claude", "thread", str(project))
        custom = {"models": {"focused": "preferred"}, "parallel": 1}
        store.save_profile("claude", "", custom)
        store.save_profile("claude", str(project), {"parallel": 1})
        store.remember("thread", "keep", "fact", "private")
        self.publish("New release")
        for _ in range(2):
            self.assertIn("Checked client profiles", self.run_command(self.launcher, "update").stdout)
            _, client, saved = store.profiles("claude", "thread")
            self.assertEqual(client, {**custom, "version": 1})
            self.assertEqual(saved, {"parallel": 1})
            self.assertEqual(store.recall("thread", "private", 1)[0]["text"], "private")
            self.assertFalse((project / ".deleg8r").exists())

    def test_latest_tag_install_and_update(self):
        def point_at(sha, kind="commit", ref="refs/tags/latest"):
            self.revision_file.write_text(json.dumps({"ref": ref, "object": {"type": kind, "sha": sha}}))

        point_at(self.original)
        self.install("--no-setup")
        self.assertEqual(self.run_command(self.launcher, "version").stdout.strip(), f"deleg8r {self.original[:12]}")
        updated = self.publish("Tagged update")
        point_at(updated)
        self.run_command(self.launcher, "update")
        self.assertEqual(self.run_command(self.launcher, "version").stdout.strip(), f"deleg8r {updated[:12]}")
        for bad in (("invalid",), (self.original, "tag"), (self.original, "commit", "refs/heads/latest")):
            point_at(*bad)
            self.assertNotEqual(self.run_command(self.launcher, "update", check=False).returncode, 0)
            self.assertEqual(self.run_command(self.launcher, "version").stdout.strip(), f"deleg8r {updated[:12]}")

    def test_install_configures_path_in_fresh_shells(self):
        home = Path(self.env["HOME"])
        self.launcher = home / "bin with 'quotes' and [brackets]" / "deleg8r"
        self.env["DELEG8R_BIN_DIR"] = str(self.launcher.parent)
        for shell, startup, modes in (
            ("bash", ".bash_login", ("-lic", "-ic")),
            ("zsh", "zsh-config/.zshrc", ("-lic", "-ic")),
            ("fish", "config/fish/config.fish", ("-lic", "-ic")),
            ("sh", ".profile", ("-lic",)),
        ):
            binary = shutil.which(shell)
            if not binary:
                continue
            with self.subTest(shell=shell):
                self.env["SHELL"] = binary
                self.env["ZDOTDIR"] = str(home / "zsh-config")
                profile = home / startup
                profile.parent.mkdir(parents=True, exist_ok=True)
                original = b"# Existing user settings"
                profile.write_bytes(original)
                profile.chmod(0o640)
                self.install("--no-setup", "--add-path")
                configured = profile.read_bytes()
                self.assertTrue(configured.startswith(original + b"\n"))
                self.assertEqual(profile.stat().st_mode & 0o777, 0o640)
                profile.write_bytes(original)
                self.run_command(self.launcher, "update", "--add-path")
                self.assertEqual(profile.read_bytes(), configured)
                self.run_command(self.launcher, "update", "--add-path")
                self.assertEqual(profile.read_bytes(), configured)
                for mode in modes:
                    search = "-s" if shell == "fish" else "-v"
                    command = f"command {search} deleg8r && deleg8r version"
                    output = self.run_command(binary, mode, command).stdout.splitlines()
                    self.assertEqual(output, [str(self.launcher), f"deleg8r {self.original[:12]}"])

    def report_activity(self, store, task, status, **details):
        return call_tool(store, {}, "codex", "report", {
            "thread": "test", "task_id": task["id"], "revision": 1,
            "step_id": "implement", "status": status, "evidence": "private evidence", **details,
        })

    def test_stats_charts_follow_task_progress(self):
        self.install("--no-setup")
        initial = self.run_command(self.launcher, "stats").stdout
        self.assertIn("0 tasks", initial)
        self.assertRegex(initial, r"completed +0")
        store = Store(self.state / "state.sqlite3")
        self.addCleanup(store.db.close)
        store.set_prompt_gate("test", "turn", True, client="codex", route="focused")
        task = store.create_task("test", "codex", "focused", {
            "steps": [{"id": "implement", "mode": "write", "needs": []}],
        })
        self.report_activity(store, task, "running", agent_name="Dev Agent")
        self.report_activity(store, task, "done")
        output = self.run_command(self.launcher, "stats").stdout
        for label in ("completed", "focused", "codex", "write", "Dev Agent"):
            self.assertRegex(output, rf"{label} +1 +#")
        self.assertNotIn("private evidence", output)

    def test_monitor_follows_reports_and_keeps_agent_names(self):
        self.install("--no-setup")
        database = self.state / "state.sqlite3"
        store = Store(database)
        self.addCleanup(store.db.close)
        task = store.create_task("test", "codex", "focused", {
            "steps": [{"id": "implement", "mode": "write", "needs": []}],
        })
        with subprocess.Popen([self.launcher, "monitor", "--tail", "0"], env=self.env,
                              stdout=subprocess.PIPE, text=True) as monitor:
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(monitor.stdout, selectors.EVENT_READ)
                    self.assertTrue(selector.select(5), "Monitor did not start")
                    self.assertIn("Watching Deleg8r activity", monitor.stdout.readline())
                    self.report_activity(store, task, "running", agent_name="Dev Agent")
                    self.assertTrue(selector.select(5), "Monitor did not receive the live handoff")
                    line = monitor.stdout.readline()
                    for value in (task["id"], "implement", "running", "agent=Dev Agent"):
                        self.assertIn(value, line)
                    self.assertNotIn("private evidence", line)
                    self.report_activity(store, task, "done")
                    self.assertTrue(selector.select(5), "Monitor did not receive completion")
                    self.assertIn("agent=Dev Agent", monitor.stdout.readline())
            finally:
                monitor.terminate()
                monitor.wait(timeout=5)
        output = self.run_command(self.launcher, "monitor", "--once", "--tail", "1").stdout
        self.assertEqual(len(output.splitlines()), 1)
        self.assertIn("done", output)

    @contextmanager
    def terminal(self, *arguments):
        master, slave = os.openpty()
        try:
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 100, 0, 0))
            env = dict(self.env, TERM="xterm-256color", LC_ALL="C.UTF-8")
            with subprocess.Popen([self.launcher, *arguments], env=env, stdin=slave, stdout=slave,
                                  stderr=slave) as process:
                os.close(slave)
                slave = None
                try:
                    yield master, process
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.wait(timeout=5)
        finally:
            if slave is not None:
                os.close(slave)
            os.close(master)

    def expect_terminal(self, master, marker):
        output = b""
        end = time.monotonic() + 5
        with selectors.DefaultSelector() as selector:
            selector.register(master, selectors.EVENT_READ)
            while marker not in output and selector.select(max(0, end - time.monotonic())):
                try:
                    output += os.read(master, 65536)
                except OSError as error:
                    if error.errno != errno.EIO:
                        raise
                    break
                if time.monotonic() >= end:
                    break
        self.assertIn(marker, output)
        return output

    @unittest.skipUnless(curses, "needs curses")
    def test_interactive_activity_dashboards(self):
        self.install("--no-setup")
        store = Store(self.state / "state.sqlite3")
        self.addCleanup(store.db.close)
        store.set_prompt_gate("test", "turn", True, client="codex", route="focused")
        task = store.create_task("test", "codex", "focused", {
            "steps": [{"id": "implement", "mode": "write", "needs": []}],
        })
        with self.terminal("stats") as (master, process):
            self.expect_terminal(master, "█".encode())
            os.write(master, b"6")
            self.expect_terminal(master, b"Current steps by reported agent")
            os.write(master, b"q")
            self.expect_terminal(master, b"?1049l")
            self.assertEqual(process.wait(timeout=5), 0)
        with self.terminal("monitor", "--classic") as (master, process):
            self.expect_terminal(master, b"Timeline")
            self.report_activity(store, task, "running", agent_name="Dev Agent")
            self.expect_terminal(master, b"Dev Agent")
            os.write(master, b" ")
            self.expect_terminal(master, b"PAUSED")
            self.report_activity(store, task, "done")
            os.write(master, b" ")
            self.expect_terminal(master, b"done")
            os.write(master, b"f")
            self.expect_terminal(master, b"route")
            os.write(master, b"q")
            self.expect_terminal(master, b"?1049l")
            self.assertEqual(process.wait(timeout=5), 0)
        with self.terminal("stats", "--plain") as (master, process):
            self.expect_terminal(master, b"Deleg8r activity (1 tasks)")
            self.assertEqual(process.wait(timeout=5), 0)
        with self.terminal("monitor", "--once") as (master, process):
            self.expect_terminal(master, b"agent=Dev Agent")
            self.assertEqual(process.wait(timeout=5), 0)

    def test_chat_selection_and_index(self):
        self.install("--no-setup")
        store = Store(self.state / "state.sqlite3")
        self.addCleanup(store.db.close)
        for key in ("DELEG8R_CHAT", "CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID"):
            self.env.pop(key, None)
        def cli(*args, **kwargs):
            return self.run_command(self.launcher, *args, **kwargs).stdout.strip()

        root = self.env["HOME"]
        current = thread_key("codex", "current")
        other = thread_key("claude", "other")
        store.bind_project("codex", current, root)
        store.set_prompt_gate(current, "one", False, client="codex", route="direct")
        store.record_model_usage("codex", "triage", "private", current, "one", None, 1,
                                 {"input_tokens": 8, "output_tokens": 1})
        self.assertEqual(cli("chat"), current)
        store.bind_project("claude", other, root)
        store.create_task(other, "claude", "focused", {"goal": "PRIVATE", "steps": []})
        store.bind_project("codex", "abcd1234", root + "-sibling")
        store.bind_project("codex", "abcd5678", root + "-sibling")
        for options in ((), ("--chat", "abcd")):
            failed = self.run_command(self.launcher, "chat", *options, check=False)
            self.assertNotEqual(failed.returncode, 0)
            self.assertIn("deleg8r chats", failed.stderr)
        self.env["CODEX_THREAD_ID"] = "current"
        self.assertEqual(cli("chat"), current)
        self.assertEqual(json.loads(cli("usage"))["totals"]["known_tokens"], 9)
        self.assertEqual(json.loads(cli("transcript"))["totals"]["known_tokens"], 9)
        rows = json.loads(cli("index", "--here", "--json"))
        self.assertEqual(len(rows), 2)
        self.assertEqual([r["thread"] for r in rows if r["current"]], [current])
        self.assertEqual(sum(r["prompts"] for r in rows), 1)
        self.assertEqual(sum(r["tasks"] for r in rows), 1)
        self.assertNotIn("PRIVATE", cli("chats"))
        self.assertEqual(json.loads(cli("chats", "%", "--json")), [])
        self.assertEqual(len(json.loads(cli("chats", "SIBLING", "--json"))), 2)
        self.env["DELEG8R_CHAT"] = other
        self.assertEqual(cli("chat"), other)
        self.assertEqual(cli("chat", "--chat", current[:8]), current)
        self.env.pop("DELEG8R_CHAT")
        self.env.pop("CODEX_THREAD_ID")
        self.env["CLAUDE_CODE_SESSION_ID"] = "other"
        self.assertEqual(cli("chat"), other)

    def test_measure_worker_tokens(self):
        self.install("--no-setup")
        def measure(client, content, check=True):
            return self.run_command(self.launcher, "measure", "--client", client, input=content, check=check)

        event = json.dumps({"type": "turn.completed", "usage": {
            "input_tokens": 10, "cached_input_tokens": 2, "output_tokens": 5}})
        stream = '\n'.join([event, '{"type":"item.completed","text":"SECRET"}', event])
        self.assertEqual(json.loads(measure("codex", stream).stdout),
                         {"input_tokens": 20, "cached_input_tokens": 4, "output_tokens": 10})
        envelope = json.dumps({"result": "SECRET", "usage": {
            "input_tokens": 5, "cache_creation_input_tokens": 3, "cache_read_input_tokens": 2,
            "output_tokens": 0}})
        self.assertEqual(json.loads(measure("claude", envelope).stdout),
                         {"input_tokens": 10, "cached_input_tokens": 2, "output_tokens": 0})
        for bad in ("{}", event + '\n{"type":"turn.completed"}', event.replace('"input_tokens": 10', '"input_tokens": 1')):
            self.assertNotEqual(measure("codex", bad, False).returncode, 0)

    def test_measure_running_worker(self):
        self.install("--no-setup")
        database = self.state / "project.sqlite3"
        store = Store(database)
        self.addCleanup(store.db.close)
        for client in ("codex", "claude"):
            chat = thread_key(client, "sample")
            task = store.create_task(chat, client, "focused", {"goal": "Test", "requires_dispatch": True,
                                                               "steps": [{"id": "a", "needs": []}]})
            key = task["id"]
            command = (self.launcher, "measure", "--client", client, "--db", database,
                       "--chat", chat[:8], "--task", key, "--step", "a")
            flags = ("--revision", "1", "--agent-name", "qa")
            counts = {"input_tokens": 10, "output_tokens": 2}
            event = json.dumps({"type": "turn.completed", "result": "SECRET", "usage": counts})

            def rejected(*options, content=event):
                result = self.run_command(*command, *options, input=content, check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
                self.assertNotIn("SECRET", result.stderr)

            rejected(*flags)
            store.report(chat, client, key, 1, "a", "running", "In progress", agent_name="qa")
            rejected("--revision", "1")
            rejected("--revision", "2", "--agent-name", "qa")
            rejected("--revision", "1", "--agent-name", "other")
            rejected(*flags, "--chat", "wrong-chat")
            rejected(*flags, content=json.dumps({"type": "turn.completed",
                                                 "usage": {**counts, "input_tokens": 10**12 + 1}}))
            self.assertNotIn("usage", store.get_task(chat, client, key)["reports"]["a"])
            for _ in range(2):
                self.assertEqual(json.loads(self.run_command(*command, *flags, input=event).stdout), counts)
            report = store.get_task(chat, client, key)["reports"]["a"]
            self.assertEqual(report, {"status": "running", "evidence": "In progress", "agent_name": "qa",
                                      "usage": counts})
            self.assertEqual(store.usage_summary(chat, client, key)["by_agent"]["qa"]["known_tokens"], 12)
            runtime = json.loads(event)
            if client == "claude":
                runtime["modelUsage"] = {"sonnet-example": {}}
                expected = "sonnet-example"
            else:
                runtime["model"] = expected = "codex-example"
            self.run_command(*command, *flags, input=json.dumps(runtime))
            store.report(chat, client, key, 1, "a", "done", "Finished")
            self.assertEqual(store.get_task(chat, client, key)["reports"]["a"]["agent_model"], expected)
            rejected(*flags)

    def test_transcript_privacy_and_measurements(self):
        self.install("--no-setup")
        store = Store(self.state / "state.sqlite3")
        self.addCleanup(store.db.close)
        def trace(*flags):
            out = self.run_command(self.launcher, "transcript", "--chat", "SECRET-chat", *flags).stdout
            self.assertNotIn("SECRET", out)
            return json.loads(out)

        self.assertEqual(trace()["events"], [])
        self.assertNotEqual(self.run_command(self.launcher, "transcript", "--chat", "x",
                                             "--limit", "0", check=False).returncode, 0)
        store.set_prompt_gate("SECRET-chat", "SECRET-turn", True, client="codex", route="focused")
        task = store.create_task("SECRET-chat", "codex", "focused",
                                 {"goal": "SECRET-goal", "steps": [{"id": "secret", "needs": []}]}, "SECRET-turn")
        key = task["id"]
        store.record_model_usage("codex", "plan", "SECRET-model", "SECRET-chat", "SECRET-turn", key, 12,
                                 {"input_tokens": 30, "output_tokens": 8, "cached_input_tokens": 7})
        for status, count in (("running", 3), ("done", 10)):
            store.report("SECRET-chat", "codex", key, 1, "secret", status, "SECRET-evidence",
                         agent_name="SECRET-agent", usage={"input_tokens": count, "output_tokens": 2})
        store.remember("SECRET-chat", "SECRET-key", "fact", "SECRET-body é")
        result = dispatch(store, {}, "codex", "tools/call", {"name": "recall",
                          "arguments": {"thread": "SECRET-chat", "query": "SECRET"}})
        size = len(result["content"][0]["text"].encode("utf8"))
        for thread, client in (("other", "codex"), ("SECRET-chat", "claude")):
            store.record_model_usage(client, "triage", "other", thread, None, None, 1, {"input_tokens": 999})
        data = trace()
        self.assertEqual([item["event"] for item in data["events"]],
                         ["focused", "focused", "plan", "running", "done", "recall"])
        times = [item["time_ms"] for item in data["events"]]
        self.assertEqual(times, sorted(times))
        self.assertTrue(trace("--limit", "1")["truncated"])
        brief = trace("--for-llm")
        self.assertNotIn("events", brief)
        self.assertIn("instructions", brief)
        self.assertIsNone(brief["billing_cost"])
        self.assertEqual(brief["tool_metrics"]["recall"]["response_bytes"], size)
        self.assertEqual(brief["totals"]["known_tokens"], 50)
        self.assertEqual(brief["step_tokens"]["complete"], 1)
        self.assertNotIn(key, json.dumps(data))
        usage = json.loads(self.run_command(self.launcher, "usage", "--chat", "SECRET-chat", "--task", key).stdout)
        self.assertEqual(usage["by_agent"]["SECRET-agent"]["known_tokens"], 12)
        self.assertEqual(usage["coordination"]["known_tokens"], 38)
        self.assertEqual(usage, store.export_task(key)["usage_summary"])
        self.assertNotEqual(self.run_command(self.launcher, "usage", "--chat", "other", "--task", key,
                                             check=False).returncode, 0)

    @unittest.skipUnless(curses, "needs curses")
    def test_efficiency_dashboard_export_and_task_graph(self):
        self.install("--no-setup")
        store = Store(self.state / "state.sqlite3")
        self.addCleanup(store.db.close)
        store.set_prompt_gate("test", "turn", True, client="codex", route="focused")
        with self.terminal("monitor", "--classic") as (master, process):
            self.expect_terminal(master, b"Timeline")
            os.write(master, b"g")
            self.expect_terminal(master, b"Waiting for a plan")
            task = store.create_task("test", "codex", "focused", {
                "steps": [{"id": "implement", "mode": "write", "needs": []},
                          {"id": "verify", "mode": "read", "needs": ["implement"]}],
            }, turn="turn")
            task_id = task["id"]
            self.expect_terminal(master, b"Prompt (focused)")
            def tool(name, **arguments):
                response = dispatch(store, {}, "codex", "tools/call", {
                    "name": name, "arguments": {"thread": "test", "task_id": task_id, **arguments},
                })
                self.assertFalse(response.get("isError"), response)

            tool("report", revision=1, step_id="implement", status="running",
                 evidence="Started", agent_name="Dev Agent",
                 usage={"input_tokens": 5, "tools": [{"name": "Read", "calls": 1}]})
            self.expect_terminal(master, b"Dev Agent (running)")
            tool("remember", step_id="implement", key="test-note", kind="fact", text="Private note body")
            tool("recall", step_id="verify", query="test")
            self.expect_terminal(master, b"recall")
            os.write(master, b"q")
            self.expect_terminal(master, b"?1049l")
            self.assertEqual(process.wait(timeout=5), 0)

        tool("report", revision=1, step_id="implement", status="done",
             evidence="Finished", usage={"input_tokens": 20, "tools": [{"name": "Read", "calls": 3}]})
        store.record_model_usage("codex", "plan", "test-model", "test", "turn", task_id, 12,
                                 {"input_tokens": 30, "output_tokens": 8})
        tool("review", revision=1, snapshot="test-snapshot", integration_evidence="Test evidence")
        output = self.run_command(self.launcher, "stats").stdout
        for label, count in (("focused", 1), ("plan input", 30), ("worker input", 20),
                             ("MCP: recall", 1), ("Worker: Read", 3)):
            self.assertRegex(output, rf"{label} +{count} +#")
        with self.terminal("stats") as (master, process):
            self.expect_terminal(master, b"DELEG8R / STATS")
            os.write(master, b"7")
            self.expect_terminal(master, b"Measured tokens by phase")
            os.write(master, b"8")
            self.expect_terminal(master, b"Tool calls by name and source")
            os.write(master, b"q")
            self.expect_terminal(master, b"?1049l")
            self.assertEqual(process.wait(timeout=5), 0)

        snapshot = self.run_command(self.launcher, "monitor", "--task", task_id, "--once").stdout
        self.assertIn("[implement · Dev Agent (done)] ── dependency ──▶ [verify (pending)]", snapshot)
        self.assertIn("write ──▶ [Memory]", snapshot)
        self.assertIn("[Memory] ── recall ×1", snapshot)
        self.assertNotIn("Private note body", snapshot)
        exported = json.loads(self.run_command(self.launcher, "export", task_id).stdout)
        self.assertEqual(exported["plan"], task["plan"])
        self.assertEqual(exported["reviews"][0]["result"]["verdict"], "needs_work")
        self.assertEqual(exported["reviews"][0]["snapshot"], "test-snapshot")
        self.assertEqual(exported["model_calls"][0]["usage"]["input_tokens"], 30)
        self.assertEqual(exported["worker_usage"][0]["usage"]["input_tokens"], 20)
        self.assertEqual({row["name"]: row["calls"] for row in exported["tool_calls"]},
                         {"report": 2, "remember": 1, "recall": 1, "review": 1})

    @unittest.skipUnless(importlib.util.find_spec("textual"), "needs optional Textual dependency")
    def test_textual_graph_moves_real_task_nodes(self):
        store = Store(self.state / "state.sqlite3")
        self.addCleanup(store.db.close)
        task = store.create_task("test", "codex", "focused", {
            "steps": [{"id": "inspect", "needs": [], "mode": "read"},
                      {"id": "verify", "needs": ["inspect"], "mode": "read"}],
        })

        async def check_graph():
            app = textual_graph(store, task["id"])
            async with app.run_test(size=(72, 20)) as pilot:
                canvas = app.canvas
                self.assertEqual(list(canvas.nodes), ["@prompt", "@plan", "inspect", "verify", "@review"])
                initial_edges = str(canvas.edges.render())
                self.assertIn("►", initial_edges)
                plan = canvas.nodes["@plan"]
                before = (plan.x, plan.y)
                await pilot.press("tab", "down")
                self.assertTrue(plan.has_class("selected"))
                self.assertEqual((plan.x, plan.y), (before[0], before[1] + 1))
                self.assertNotEqual(str(canvas.edges.render()), initial_edges)
                await pilot.press("3")
                self.assertTrue(canvas.nodes["inspect"].has_class("selected"))
                self.assertGreater(canvas.parent.scroll_offset.x, 0)
                store.report("test", "codex", task["id"], 1, "inspect", "running", "",
                             agent_name="Scout Agent")
                store.record_tool_call("remember", task["id"], True, "test", "codex", "inspect")
                await app.refresh_task()
                self.assertEqual((plan.x, plan.y), (before[0], before[1] + 1))
                self.assertIn("Scout Agent", str(canvas.nodes["inspect"].render()))
                self.assertIn("@memory", canvas.nodes)
                self.assertIn(("@mcp", "@memory"), canvas.snapshot[1])
                await pilot.press("q")

        asyncio.run(check_graph())

    @unittest.skipUnless(importlib.util.find_spec("textual"), "needs optional Textual dependency")
    def test_dashboard_scopes_timeline_stats_and_graph_to_one_chat(self):
        database = self.state / "state.sqlite3"
        store = Store(database)
        self.addCleanup(store.db.close)

        def make_task(thread, turn, step, tokens):
            store.set_prompt_gate(thread, turn, True, client="codex", route="focused")
            task = store.create_task(thread, "codex", "focused", {
                "steps": [{"id": step, "needs": [], "mode": "read"}],
            }, turn=turn)
            store.record_model_usage("codex", "plan", "fixture", thread, turn, task["id"], 1,
                                     {"input_tokens": tokens})
            return task["id"]

        first = make_task("current", "first", "first-step", 11)
        second = make_task("current", "second", "second-step", 22)
        other = make_task("unrelated", "third", "private-step", 9999)
        store.record_tool_call("remember", first, True, "current", "codex", "first-step")
        store.record_tool_call("recall", other, True, "unrelated", "codex", "private-step")
        store.remember("current", "note", "fact", "Private memory body")

        async def check_dashboard():
            app = textual_graph(store, thread="current", path=database)
            async with app.run_test(size=(110, 28)) as pilot:
                self.assertEqual(app.tabs.active, "timeline")
                self.assertGreater(app.timeline.region.height, 4)
                self.assertEqual(app.query_one("Footer").region.height, 1)
                self.assertEqual({row["task_id"] for row in app.rows.values()}, {first, second})
                await pilot.press("f2")
                await pilot.pause()
                stats = str(app.stats_text.render())
                self.assertIn("2 tasks in this chat", stats)
                self.assertRegex(stats, r"plan input +33")
                self.assertIn("MCP: remember", stats)
                self.assertNotIn("MCP: recall", stats)
                self.assertNotIn("9999", stats)
                await pilot.press("f3")
                await pilot.pause()
                self.assertEqual(app.task_id, second)
                self.assertIn("second-step", app.canvas.nodes)
                await pilot.press("f1")
                index = next(index for index, row in enumerate(app.rows.values()) if row["task_id"] == first)
                app.timeline.move_cursor(row=index)
                await pilot.press("enter")
                await pilot.pause()
                self.assertEqual(app.tabs.active, "graph")
                self.assertEqual(app.task_id, first)
                self.assertIn("@memory", app.canvas.nodes)
                await pilot.press("f2", "f3")
                await pilot.pause()
                self.assertEqual(app.task_id, first)
                self.assertNotIn("private-step", app.canvas.nodes)
                self.assertNotIn("Private memory body", str(app.canvas.snapshot))
                await pilot.press("q")

        asyncio.run(check_dashboard())

    def test_activity_cli_opens_legacy_database(self):
        self.install("--no-setup")
        database = self.state / "state.sqlite3"
        with sqlite3.connect(database) as db:
            db.execute("""CREATE TABLE tasks (id TEXT PRIMARY KEY, thread TEXT NOT NULL,
                          client TEXT NOT NULL, tier TEXT NOT NULL, revision INTEGER NOT NULL,
                          generation INTEGER NOT NULL, plan TEXT NOT NULL, reports TEXT NOT NULL)""")
            row = (
                "legacy", "test", "claude", "complex", 1, 2,
                json.dumps({"steps": [{"id": "scout", "needs": [], "mode": "read"}]}),
                json.dumps({"scout": {"status": "done", "evidence": "original"}}),
            )
            db.execute("INSERT INTO tasks VALUES (?,?,?,?,?,?,?,?)", row)
        output = self.run_command(self.launcher, "stats", "--db", database).stdout
        for label in ("completed", "claude", "complex", "read"):
            self.assertRegex(output, rf"{label} +1 +#")
        self.assertEqual(self.run_command(self.launcher, "monitor", "--db", database, "--once").stdout, "")
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "status", "arguments": {"thread": "test", "task_id": "legacy"},
        }}
        response = self.run_command(self.launcher, "serve", "--client", "claude",
                                    input=json.dumps(request) + "\n")
        status = json.loads(json.loads(response.stdout)["result"]["content"][0]["text"])
        self.assertEqual(status["plan"], json.loads(row[6]))
        self.assertEqual(status["reports"], json.loads(row[7]))
        self.assertEqual(db.execute("SELECT * FROM tasks").fetchone(), row)
        db.close()

    def test_discovers_versioned_python_without_git(self):
        commands = Path(self.env["HOME"]) / "commands"
        commands.mkdir()
        for command in ("sh", "curl", "mktemp", "rm"):
            (commands / command).symlink_to(shutil.which(command))
        unsupported = commands / "python3"
        unsupported.write_text("#!/bin/sh\nexit 1\n")
        unsupported.chmod(0o755)
        (commands / "python3.10").symlink_to(self.env.pop("DELEG8R_PYTHON"))
        self.env["PATH"] = str(commands)
        self.install("--no-setup")
        self.assertEqual(self.run_command(self.launcher, "version").stdout.strip(), f"deleg8r {self.original[:12]}")

    @unittest.skipUnless(shutil.which("claude") and shutil.which("codex"), "needs both real client CLIs")
    def test_setup_preserves_configuration_and_is_idempotent(self):
        self.claude.mkdir()
        self.codex.mkdir()
        claude_settings = self.claude / "settings.json"
        codex_hooks = self.codex / "hooks.json"
        codex_config = self.codex / "config.toml"
        unrelated = {"hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command", "command": "true"}]}]}}
        for path in (claude_settings, codex_hooks):
            path.write_text(json.dumps(unrelated))
        codex_config.write_text('model = "gpt-6.1-sol"\n[features]\nundo = false\n')
        self.install()
        self.run_command(self.launcher, "setup")
        for path in (claude_settings, codex_hooks):
            settings = json.loads(path.read_text())["hooks"]
            self.assertEqual(settings["UserPromptSubmit"][0], unrelated["hooks"]["UserPromptSubmit"][0])
            self.assertEqual(len(settings["UserPromptSubmit"]), 2)
            self.assertEqual(len(settings["PreToolUse"]), 1)
        config = tomllib.loads(codex_config.read_text())
        self.assertEqual(config["model"], "gpt-6.1-sol")
        self.assertEqual(config["features"], {"undo": False, "hooks": True})
        server = config["mcp_servers"]["task_delegation"]
        self.assertEqual(server["command"], str(self.launcher))
        self.assertEqual(server["tool_timeout_sec"], 135)
        self.assertEqual(
            json.loads((self.claude / ".claude.json").read_text())["mcpServers"]["task_delegation"]["command"],
            str(self.launcher),
        )

    @unittest.skipUnless(shutil.which("claude") and shutil.which("codex"), "needs both real client CLIs")
    def test_doctor_hook_and_unhook(self):
        self.install("--no-setup")
        self.codex.mkdir()
        self.run_command("claude", "mcp", "add", "--scope", "user", "other", "--", "/bin/true")
        self.run_command("codex", "mcp", "add", "other", "--", "/bin/true")
        self.run_command(self.launcher, "hook")
        claude_registry = self.claude / ".claude.json"
        codex_config = self.codex / "config.toml"
        codex_hooks = self.codex / "hooks.json"
        claude_settings = self.claude / "settings.json"
        paths = (claude_registry, claude_settings, codex_config, codex_hooks)
        before = {path: path.read_bytes() for path in paths}
        report = self.run_command(self.launcher, "doctor", check=False)
        for client in ("claude", "codex"):
            self.assertIn(f"✓ {client} MCP registration", report.stdout)
            self.assertIn(f"✓ {client} hook registration (2/2 user hooks)", report.stdout)
            self.assertIn(f"✓ {client} local MCP handshake", report.stdout)
        self.assertEqual({path: path.read_bytes() for path in paths}, before)

        event = {"hook_event_name": "UserPromptSubmit", "session_id": "installer-test",
                 "prompt": "Fix a typo in README.md."}
        legacy = self.run_command(self.launcher, "hook", "--client", "codex", input=json.dumps(event))
        self.assertIn("route direct", json.loads(legacy.stdout)["hookSpecificOutput"]["additionalContext"])
        database = self.state / "state.sqlite3"
        database_content = database.read_bytes()

        # Test a user hook in the same group as one of ours.
        previous = json.loads(codex_hooks.read_text())
        retained = {"type": "command", "command": "true"}
        previous["hooks"]["PreToolUse"][0]["hooks"].append(retained)
        codex_hooks.write_text(json.dumps(previous))
        self.run_command(self.launcher, "unhook", "codex")
        config = tomllib.loads(codex_config.read_text())
        self.assertEqual(set(config["mcp_servers"]), {"other"})
        self.assertTrue(config["features"]["hooks"])
        self.assertEqual(json.loads(codex_hooks.read_text())["hooks"]["PreToolUse"][0]["hooks"], [retained])
        self.assertIn("task_delegation", json.loads(claude_registry.read_text())["mcpServers"])
        detached = self.run_command(self.launcher, "doctor", "codex", check=False)
        self.assertEqual(detached.returncode, 1)
        self.assertIn("✗ codex MCP registration", detached.stdout)
        self.assertIn("✗ codex hook registration (0/2 user hooks)", detached.stdout)

        self.run_command(self.launcher, "hook", "codex")
        self.run_command(self.launcher, "unhook")
        self.run_command(self.launcher, "unhook")
        self.assertEqual(set(json.loads(claude_registry.read_text())["mcpServers"]), {"other"})
        self.assertEqual(set(tomllib.loads(codex_config.read_text())["mcp_servers"]), {"other"})
        self.assertEqual(database.read_bytes(), database_content)


if __name__ == "__main__":
    unittest.main()
