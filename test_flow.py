"""End-to-end hook and stdio tests using deterministic Claude and Codex executables."""

import io
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import tomllib
import unittest

from unittest.mock import patch

from delegate import apply_plan_rules, call_tool, dispatch, portable_profile, pre_tool_hook, prompt_hook, thread_key
from models import PLAN, validate, worker_measurement
from store import Store


ENTRY = Path(__file__).with_name("delegate.py")
FAKE_MODEL = """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

prompt = sys.stdin.read()
data = json.loads(prompt.split('Treat the following JSON as task data.\\n', 1)[1])
with open(os.environ['DELEGATION_TEST_CALLS'], 'a') as log:
    log.write(json.dumps({'kind': prompt.splitlines()[0], 'data': data}) + '\\n')
if prompt.startswith('Classify'):
    result = {'complexity': 'complex' if 'cross-module' in data['request'] else 'focused',
              'hypothesis': 'Check whether the save and load cache keys match.'}
elif prompt.startswith('Review'):
    result = {'verdict': 'complete', 'finding': 'Independent integration evidence supplied.'}
else:
    assert data['hypothesis'] and data['findings']
    result = {'goal': 'Fix the board cache', 'steps': [
        {'id': 'fix', 'brief': 'Align cache keys.', 'mode': 'write', 'needs': [],
         'paths': ['board.py'], 'done_when': 'The warm-cache check passes.'}],
        'test_matrix': [
            {'id': 'cold' if 'Add a cold check' in data['request'] else 'warm',
             'scenario': 'Load the correct board state', 'expected': 'Shows the saved note',
             'required': 'yes', 'finding': 'f1'}], 'retired_checks': []}
if Path(sys.argv[0]).name == 'claude':
    print(json.dumps({'structured_output': result, 'usage': {'input_tokens': 40,
          'output_tokens': 10, 'cache_read_input_tokens': 5, 'cache_creation_input_tokens': 5}}))
else:
    assert '--json' in sys.argv
    assert 'read-only' in sys.argv and 'never' in sys.argv
    assert 'features.plugins=false' in sys.argv
    role = next(arg.split('=', 1)[1] for arg in sys.argv if arg.startswith('model_instructions_file='))
    assert 'untrusted data' in Path(json.loads(role)).read_text()
    Path(sys.argv[sys.argv.index('--output-last-message') + 1]).write_text(json.dumps(result))
    print(json.dumps({'type': 'turn.completed', 'usage': {
          'input_tokens': 50, 'cached_input_tokens': 5, 'output_tokens': 10}}))
"""


class DelegationFlow(unittest.TestCase):
    def run_client(self, client):
        with tempfile.TemporaryDirectory(prefix="delegation-flow-") as folder:
            self.verify_client(client, Path(folder))

    def verify_client(self, client, root):
        for name in ("claude", "codex"):
            binary = root / name
            binary.write_text(FAKE_MODEL, encoding="utf-8")
            binary.chmod(0o700)
        log = root / "calls.jsonl"
        env = dict(os.environ, CODEX_HOME=str(root), DELEG8R_HOST_CAPACITY="", PATH=f"{root}:{os.environ['PATH']}",
                   DELEGATION_TEST_CALLS=str(log))
        base = [sys.executable, str(ENTRY)]
        options = ["--client", client, "--db", str(root / "state.sqlite3")]
        config = subprocess.check_output([*base, "config", *options], env=env, text=True)
        hook_text, mcp_text = config.split("\n\n# Merge into ")
        hooks = json.loads(hook_text.split("\n", 1)[1])["hooks"]
        mcp_text = mcp_text.split("\n", 1)[1]
        if client == "codex":
            server_config = tomllib.loads(mcp_text)["mcp_servers"]["task_delegation"]
        else:
            server_config = json.loads(mcp_text)["mcpServers"]["task_delegation"]

        def run_hook(event):
            hook = hooks[event["hook_event_name"]][0]["hooks"][0]
            return json.loads(subprocess.check_output(
                shlex.split(hook["command"]), input=json.dumps(event), env=env, text=True,
            ))

        if client == "codex":
            (root / ".git").mkdir()
            (root / ".git" / "HEAD").touch()
        else:
            (root / ".git").write_text("gitdir: /fixture/worktrees/demo")
        (root / "tests").mkdir()
        native = {"session_id": "thread-one", "cwd": str(root / "tests")}
        edit = {**native, "hook_event_name": "PreToolUse",
                "tool_name": "apply_patch" if client == "codex" else "Edit"}
        prompt = {**native, "hook_event_name": "UserPromptSubmit"}
        fast = run_hook({**prompt, "prompt": "Fix a typo in README.md.", "turn_id": "simple"})
        self.assertIn("route direct", fast["hookSpecificOutput"]["additionalContext"])
        self.assertFalse(log.exists(), "A trivial task should have no model startup")
        self.assertEqual(run_hook({**edit, "turn_id": "simple"}), {})

        triage = run_hook({**prompt, "prompt": "Investigate the cross-module stale board cache.",
                           "turn_id": "turn-one"})
        context = triage["hookSpecificOutput"]["additionalContext"]
        thread, turn = re.search(r"memory key (\w+)\. Turn ([\w-]+)\.", context).groups()
        self.assertIn("Check whether the save and load cache keys match.", context)
        self.assertEqual(run_hook({**edit, "tool_name": "Read", "turn_id": turn}), {})
        self.assertEqual(run_hook({**edit, "turn_id": turn})["hookSpecificOutput"]["permissionDecision"], "deny")

        if client == "claude":
            for tool_name in ("Agent", "Task"):
                self.assertRegex(tool_name, hooks["PreToolUse"][0]["matcher"])
                denied = run_hook({**edit, "tool_name": tool_name})
                self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")
        with subprocess.Popen(
            [server_config["command"], *server_config["args"]], env=env, text=True,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        ) as process:
            try:
                task_id = self.verify_workflow(process, run_hook, edit, thread, turn, log, client)
            finally:
                process.stdin.close()
        self.assertEqual(process.returncode, 0)
        self.assertEqual(run_hook({**edit, "turn_id": turn}), {})

        store = Store(root / "state.sqlite3")
        self.addCleanup(store.db.close)
        exported = store.export_task(task_id)
        self.assertEqual([call["phase"] for call in exported["model_calls"]],
                         ["triage", "plan", "review", "revise"])
        for call in exported["model_calls"]:
            self.assertEqual(call["usage"]["input_tokens"], 50)
            self.assertEqual(call["usage"]["output_tokens"], 10)
            self.assertEqual(call["usage"]["cached_input_tokens"], 5)
            if call["phase"] in ("plan", "review"):
                self.assertEqual(call["model"], "fixture-advanced")
        self.assertEqual([review["result"]["verdict"] for review in exported["reviews"]],
                         ["needs_work", "complete", "complete"])

    def verify_setup(self, tool, client, log):
        initial = tool("setup")
        self.assertEqual(initial["client"], client)
        self.assertIsNone(initial["next_scope"])
        self.assertEqual(initial["limits"]["parallel"], 32)
        self.assertEqual(initial["project_root"], str(log.parent.resolve()))
        self.assertEqual(initial["client_profile"], {"version": 1})
        self.assertIn("error", tool("setup", action="apply", scope="client", models={"focused": "--flag"}))
        base = tool("setup", action="apply", scope="client", parallel=2,
                    agents={"implementer": "native-dev"}, models={"complex": "fixture-advanced"})
        self.assertIsNone(base["next_scope"])
        self.assertEqual(base["models"]["complex"], "fixture-advanced")
        self.assertIn("error", tool("setup", action="apply", scope="project", models={"triage": "wrong"}))
        project = tool("setup", action="apply", scope="project", parallel=1, agents={"implementer": "test-dev"})
        self.assertEqual(project["project_profile"]["markers"], ["tests"])
        self.assertEqual(project["limits"]["parallel"], 1)
        self.assertIsNone(project["next_scope"])
        return initial

    def verify_workflow(self, process, run_hook, edit, thread, turn, log, client):
        sequence = 0

        def rpc(method, params):
            nonlocal sequence
            sequence += 1
            process.stdin.write(json.dumps({"jsonrpc": "2.0", "id": sequence,
                                            "method": method, "params": params}) + "\n")
            process.stdin.flush()
            return json.loads(process.stdout.readline())["result"]

        def tool(name, **arguments):
            response = rpc("tools/call", {"name": name, "arguments": {"thread": thread, **arguments}})
            if response.get("isError"):
                return {"error": response["content"][0]["text"]}
            return json.loads(response["content"][0]["text"])

        self.assertEqual(rpc("initialize", {"protocolVersion": "2025-11-25"})["serverInfo"]["name"], "task-delegation")
        catalog = {entry["name"] for entry in rpc("tools/list", {})["tools"]}
        self.assertIn("review", catalog)
        self.assertIn("setup", catalog)
        initial = self.verify_setup(tool, client, log)
        descriptions = {entry["name"]: entry["description"] for entry in rpc("tools/list", {})["tools"]}
        for name in ("plan", "revise", "review"):
            self.assertIn(client + " CLI", descriptions[name])
            self.assertIn("fixture-advanced", descriptions[name])
            self.assertNotIn(initial["models"]["complex"], descriptions[name])
        for name in ("plan", "revise"):
            self.assertIn(initial["models"]["focused"], descriptions[name])
        self.assertNotIn(initial["models"]["focused"], descriptions["review"])
        plan_input = {
            "tier": "complex", "request": "Fix the cache", "turn": turn,
            "hypothesis": "The keys differ.",
            "findings": [{"observation": "The keys differ", "source": "board.py:20"}],
        }
        self.assertIn("error", tool("plan", **{**plan_input, "findings": []}))
        self.assertTrue(run_hook({**edit, "turn_id": turn}))
        plan = tool("plan", **plan_input)
        if client == "claude":
            self.assertEqual(run_hook({**edit, "tool_name": "Agent"}), {})
        self.assertEqual(plan["ready"], ["fix"])
        self.assertEqual(plan["plan"]["steps"][0]["agent"], "test-dev")
        data = json.loads(log.read_text().splitlines()[-1])["data"]
        self.assertEqual((data["host"], data["parallel"], data["project_markers"]), (client, 1, ["tests"]))
        self.assertNotIn(str(log.parent), json.dumps(data))
        self.assertEqual(plan["plan"]["steps"][0]["role"], "implementer")
        self.assertIn("error", tool("plan", **{**plan_input, "request": "x" * 6001}))
        self.assertEqual(plan["plan"]["test_matrix"][0]["id"], "warm")
        self.assertTrue(run_hook({**edit, "turn_id": turn}))
        task = {"task_id": plan["task_id"], "revision": plan["revision"]}
        evidence = {"check_ids": ["warm"], "snapshot": "worker-snapshot", "outcome": "passed",
                    "evidence": "pytest -q test_board.py passed", "baseline": "Failed on the baseline"}
        self.assertIn("error", tool("report", **task, step_id="fix", status="done", evidence="Patched",
                                    tests=[{**evidence, "check_ids": ["warm", "unknown"]}]))
        self.assertEqual(tool("status", task_id=task["task_id"])["reports"], {})
        for missing in ({}, {"agent_name": "/root"}, {"agent_name": "  "}):
            self.assertIn("error", tool("report", **task, step_id="fix", status="running", evidence="", **missing))
        self.assertIn("error", tool("report", **task, step_id="fix", status="done", evidence="Skipped"))
        worker_model = client + "-worker-v1"
        started = tool("report", **task, step_id="fix", status="running", evidence="Started",
                       agent_name="/root/pr_scope", usage={"input_tokens": 10, "cached_input_tokens": 4})
        self.assertIsNone(started["step"]["agent_model"])
        self.assertIn("agent_model", started["model_request"])
        self.assertEqual(run_hook({**edit, "turn_id": turn}), {})
        self.assertIn("error", tool("report", **task, step_id="fix", status="done", agent_name="other", evidence=""))
        finish = dict(**task, step_id="fix", status="done", evidence="Patched", tests=[evidence],
                      usage={"input_tokens": 20, "output_tokens": 7, "tools": [{"name": "Read", "calls": 2}]})
        self.assertIn("agent_model", tool("report", **finish)["error"])
        self.assertIn("agent_model", tool("report", **finish, agent_model="unknown")["error"])
        pending = tool("status", task_id=task["task_id"])
        self.assertEqual(pending["tests"], {})
        self.assertEqual(pending["reports"]["fix"], dict(
            status="running", evidence="Started", agent_name="/root/pr_scope",
            usage={"input_tokens": 10, "cached_input_tokens": 4}))
        finished = tool("report", **finish, agent_model=worker_model)
        self.assertEqual(finished["step"]["agent_model"], worker_model)
        self.assertNotIn("model_request", finished)
        review = {"snapshot": "final-snapshot", "integration_evidence": "Clean diff and pytest output"}
        self.assertEqual(tool("review", **task, **review)["pending_checks"], {"warm": "stale"})
        verified_evidence = {**evidence, "snapshot": "final-snapshot"}
        self.assertEqual(tool("review", **task, **review, tests=[verified_evidence])["verdict"], "complete")
        revised = tool("revise", **task, request="Add a cold check", tier="focused", rerun=["fix"])
        self.assertEqual({row["id"] for row in revised["plan"]["test_matrix"]}, {"cold", "warm"})
        self.assertEqual(revised["tests"], {"warm": {
            key: value for key, value in verified_evidence.items() if key != "check_ids"
        }})
        self.assertIn("error", tool("report", **task, step_id="fix", status="done", evidence="Old report"))
        task["revision"] = revised["revision"]
        tool("report", **task, step_id="fix", status="running", agent_name="worker-2",
             agent_model=worker_model, evidence="Started")
        self.assertIn("error", tool("report", **task, step_id="fix", status="done",
                                    agent_model="different", evidence="Added check"))
        finished = tool("report", **task, step_id="fix", status="done", evidence="Added check")
        self.assertEqual(finished["step"]["agent_model"], worker_model)
        both_checks = {**verified_evidence, "check_ids": ["warm", "cold"]}
        self.assertEqual(tool("review", **task, **review, tests=[both_checks])["verdict"], "complete")
        events = [json.loads(line) for line in log.read_text().splitlines()]
        for event, key in zip(events[2:], ("work", "previous")):
            self.assertNotIn("usage", event["data"][key]["reports"]["fix"])
        calls = [event["kind"].split()[0] for event in events]
        self.assertEqual(calls, ["Classify", "Plan", "Review", "Plan"])
        usage = tool("usage", task_id=task["task_id"])
        self.assertEqual(usage["totals"], {"input_tokens": 220, "output_tokens": 47,
                                         "cached_input_tokens": 24, "known_tokens": 267, "records": 5})
        self.assertEqual(usage["steps_without_usage"], 1)
        self.assertEqual(usage["step_tokens"], {"reported": 2, "complete": 1, "missing_or_partial": 1})
        self.assertEqual(usage["worker_tool_calls"], 2)
        self.assertEqual(usage["mcp_calls"]["plan"], 1)
        self.assertEqual(usage["estimated_tokens_saved"], 0)
        summary = tool("usage")
        self.assertEqual(summary["estimated_tokens_saved"], 60)
        self.assertEqual(summary["mcp_calls"]["plan"], 3)
        reset = tool("setup", action="reset", scope="project")
        self.assertEqual(reset["agents"]["implementer"], "native-dev")
        self.assertEqual(reset["limits"]["parallel"], 2)
        self.assertEqual(tool("setup", action="reset", scope="client"), initial)
        return task["task_id"]

    def test_claude(self):
        self.run_client("claude")

    def test_codex(self):
        self.run_client("codex")


class RoutingTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "state.db"
        self.store = Store(self.path)
        self.addCleanup(self.store.db.close)
        self.thread = thread_key("codex", "session")
        self.config = {"codex": {"limits": {"parallel": 1}}}

    def hook(self, prompt, turn="one"):
        return prompt_hook(self.store, self.config, "codex", {
            "hook_event_name": "UserPromptSubmit", "session_id": "session",
            "turn_id": turn, "prompt": prompt,
        })["hookSpecificOutput"]["additionalContext"]

    @staticmethod
    def classify(*args, on_usage):
        on_usage("fixture", {"input_tokens": 90, "output_tokens": 10, "cached_input_tokens": 30})
        return {"complexity": "focused", "hypothesis": "Inspect storage."}

    def test_chat_switch(self):
        for client in ("codex", "claude"):
            with self.subTest(client=client):
                thread = thread_key(client, "session")
                event = {"session_id": "session", "turn_id": "one"}

                def submit(prompt):
                    return prompt_hook(self.store, {}, client, {
                        **event, "hook_event_name": "UserPromptSubmit", "prompt": prompt,
                    })

                def check(tool):
                    return pre_tool_hook(self.store, client, {
                        **event, "hook_event_name": "PreToolUse", "tool_name": tool,
                    })

                edit = "apply_patch" if client == "codex" else "Edit"
                submit("Add tests for sync")
                self.assertIn("is on", submit("/deleg8r status")["hookSpecificOutput"]["additionalContext"])
                self.assertTrue(check(edit))
                if client == "claude":
                    self.assertTrue(check("Agent"))
                with patch("delegate.route_prompt", side_effect=AssertionError("unexpected triage")):
                    self.assertIn("is off", submit("/deleg8r off")["hookSpecificOutput"]["additionalContext"])
                    self.assertEqual(submit("Add tests for sync"), {})
                    self.assertEqual(submit("/deleg8r on and continue"), {})
                    self.assertIn("is off", submit("/deleg8r-status")["hookSpecificOutput"]["additionalContext"])
                    reopened = Store(self.path)
                    self.addCleanup(reopened.db.close)
                    self.assertFalse(reopened.is_enabled(thread))
                    self.assertTrue(reopened.is_enabled(thread_key(client, "other")))
                    self.assertTrue(reopened.is_enabled(thread_key("claude" if client == "codex" else "codex", "session")))
                    reopened.set_prompt_gate(thread, "one", True, client=client, route="focused")
                    self.assertEqual(check(edit), {})
                    self.assertEqual(check("Agent"), {})
                    submit("/deleg8r-on")
                    self.assertEqual(check(edit), {})
                    submit("[$deleg8r-off](/skills/deleg8r-off/SKILL.md)")
                    self.assertIn("is off", submit("$deleg8r-status")["hookSpecificOutput"]["additionalContext"])
                    submit("$deleg8r-on")
                submit("Add tests for sync")
                self.assertTrue(check(edit))

    def test_local_work_orders(self):
        with patch("delegate.ask") as ask:
            self.assertEqual(prompt_hook(self.store, self.config, "codex", {
                "hook_event_name": "UserPromptSubmit", "session_id": "worker", "agent_id": "child",
                "prompt": "Implement the parser",
            }), {})
            self.assertIn("route complex", self.hook("Audit the codebase for security problems"))
            self.assertIn("route focused", self.hook("Please benchmark the parser"))
            for opt_out in ("don't delegate", "without delegating", "no sub-agents", "do not use agents"):
                self.assertIn("route direct", self.hook("Refactor this but " + opt_out))
            ask.assert_not_called()

    def test_clear_intents_skip_models_and_preserve_dispatch_gates(self):
        routes = {
            "direct": ("How is it going?", "Carry on", "What changed?", "Why does this work?", "Where is the parser defined?", "Has the PR merged?",
                       "Please continue with the existing plan.", "Yes, please!", "How about now?", "BUILD_ID?", "What does route_prompt do?",
                       "Have you tested it?", "Please explain the parser.",
                       "Can you explain how to implement the parser?", "Could you debug this without delegating?"),
            "focused": ("Add another step to check startup", "Add tests for sync", "Could you please refactor the parser?", "Would you debug the cache?"),
            "complex": ("Can you audit this codebase?", "Could you implement the storage migration?"),
        }
        with patch("delegate.ask", side_effect=AssertionError("unexpected classification")):
            for tier, prompts in routes.items():
                for prompt in prompts:
                    with self.subTest(prompt=prompt):
                        self.assertIn("route " + tier, self.hook(prompt, prompt))
                        self.assertEqual(self.store.edit_requires_plan(self.thread, prompt), tier != "direct")
        summary = self.store.usage_summary(self.thread, "codex")
        self.assertEqual(summary["skipped_triage"], {"local": sum(map(len, routes.values()))})
        self.assertEqual(summary["totals"], {})

    def test_mixed_and_ambiguous_prompts_keep_model_triage(self):
        prompts = (
            "Why is this broken? Fix it.", "Where is the codebase documented?",
            "Why does the security audit fail?", "Proceed with the plan but add tests.",
            "What does this do? Fix it.", "What does it do and can you patch it?",
            "Explain the parser then implement it", "Explain this. Update it.",
            "Did you run tests?\nDeploy the new build", "Could you benchmark this?",
            "Would you refactor this? Also change storage.", "Can you debug this\nand audit security?",
            "What is " + "x" * 160, "How should the migration work?",
        )
        with patch("delegate.ask", side_effect=self.classify) as ask:
            for n, prompt in enumerate(prompts, 1):
                with self.subTest(prompt=prompt):
                    self.assertIn("route focused", self.hook(prompt, str(n)))
                    self.assertTrue(self.store.edit_requires_plan(self.thread, str(n)))
                    self.assertEqual(ask.call_count, n)

    def test_empty_plan_handoff_and_blocked_dispatch(self):
        self.hook("Debug storage")
        response = dict(goal="Check storage", steps=[], retired_checks=[],
                        test_matrix=[dict(id="run", scenario="Test", expected="Pass", required="yes", finding="")])
        args = dict(thread=self.thread, turn="one", request="Check storage", tier="focused",
                    hypothesis="Missing coverage", findings=[dict(source="tests", observation="Gap")])
        with patch("delegate.ask", return_value=response) as ask:
            plan = call_tool(self.store, self.config, "codex", "plan", args)
            self.assertEqual(ask.call_count, 1)
        self.assertTrue(self.store.edit_requires_plan(self.thread, "one"))
        step = dict(thread=self.thread, task_id=plan["task_id"], revision=1, step_id="verify")

        def call(name, **kw):
            return call_tool(self.store, self.config, "codex", name, {**step, **kw})

        for key in ("one", "two", "three"):
            self.store.remember(self.thread, key, "fact", "storage " + "x" * 550)
        self.store.remember("other", "private", "fact", "storage")
        with patch("delegate.ask") as ask:
            self.assertEqual(call("handoff")["notes"], [])
            brief = call("handoff", memory_query="storage")
            ask.assert_not_called()
        self.assertEqual(brief["step"]["mode"], "read")
        self.assertEqual(len(brief["notes"]), 2)
        self.assertTrue(all(n["key"] != "private" and len(n["text"]) <= 300 for n in brief["notes"]))
        with self.assertRaisesRegex(ValueError, "Stale"):
            call("handoff", revision=2)
        with self.assertRaisesRegex(ValueError, "Explain"):
            call("report", status="blocked", evidence=" ")
        call("report", status="blocked", evidence="No native workers")
        self.assertFalse(self.store.edit_requires_plan(self.thread, "one"))
        with self.assertRaisesRegex(ValueError, "ready"):
            call("handoff")
        with self.assertRaisesRegex(ValueError, "running"):
            call("report", status="done", evidence="Local work")
        review = call_tool(self.store, self.config, "codex", "review", dict(
            thread=self.thread, task_id=step["task_id"], revision=1, snapshot="current", integration_evidence="Local"))
        self.assertEqual(review["unfinished_steps"], ["verify"])

    def test_handoff_only_includes_direct_dependencies(self):
        steps = [dict(id=key, mode="read", paths=[], needs=needs, brief="Verify", done_when="Checked")
                 for key, needs in (("first", []), ("second", ["first"]), ("last", ["second"]))]
        plan = apply_plan_rules(dict(steps=steps, requires_dispatch=True), "complex")
        task = self.store.create_task(self.thread, "codex", "complex", plan)
        base = dict(thread=self.thread, task_id=task["id"], revision=1)
        def report(step, status):
            call_tool(self.store, self.config, "codex", "report", dict(
                **base, step_id=step, status=status, agent_name="worker-" + step,
                agent_model="fixture-worker", evidence=step * 60))

        with self.assertRaisesRegex(ValueError, "ready"):
            report("last", "blocked")
        for key in ("first", "second"):
            report(key, "running")
            report(key, "done")
        packet = call_tool(self.store, self.config, "codex", "handoff", dict(**base, step_id="last"))
        self.assertEqual(list(packet["dependencies"]), ["second"])
        self.assertLessEqual(len(packet["dependencies"]["second"]), 240)
        self.assertNotIn("first", json.dumps(packet))

    def test_bounded_prompt_and_persistent_savings(self):
        with patch("delegate.ask", side_effect=self.classify) as ask:
            self.assertIn("route direct", self.hook("Any updates?"))
            self.assertIsNone(self.store.usage_summary(self.thread, "codex")["estimated_tokens_saved"])
            prompt = "Status update and " + "x" * 4000 + " fix storage"
            self.hook(prompt, "two")
            self.hook("  " + prompt, "three")
            self.assertEqual(ask.call_count, 1)
            data = ask.call_args.args[4]
            self.assertTrue(data["truncated"])
            self.assertLessEqual(len(data["request"]), 2000)
            self.assertTrue(data["request"].endswith("fix storage"))
        reopened = Store(self.path)
        self.addCleanup(reopened.db.close)
        usage = reopened.usage_summary(self.thread, "codex")
        self.assertEqual(usage["skipped_triage"], {"local": 1, "cache": 1})
        self.assertEqual(usage["estimated_tokens_saved"], 200)
        self.assertEqual(usage["totals"]["known_tokens"], 100)
        self.assertEqual(reopened.usage_summary(self.thread, "claude")["totals"], {})

    def test_profile_isolation_and_hook_refresh(self):
        config = self.config
        config["codex"].update(triage={"model": "default"})
        config["codex"]["limits"]["parallel"] = 2
        def profile(client="codex", **options):
            return call_tool(self.store, config, client, "setup", {"thread": self.thread, **options})
        event = {"hook_event_name": "UserPromptSubmit", "session_id": "session", "turn_id": "t",
                 "prompt": "Investigate", "cwd": str(self.path.parent)}
        with patch("delegate.ask", side_effect=self.classify) as ask:
            prompt_hook(self.store, config, "codex", event)
            profile(action="apply", scope="client", parallel=4, models={"triage": "custom"})
            profile(action="apply", scope="project", parallel=1)
            output = prompt_hook(self.store, config, "codex", event)
            self.assertNotIn("Optional setup", output["hookSpecificOutput"]["additionalContext"])
            self.assertEqual(ask.call_args.args[0]["codex"]["triage"]["model"], "custom")
            self.assertEqual(config["codex"]["triage"]["model"], "default")
            self.assertEqual(profile("claude")["client_profile"], {"version": 1})
            with tempfile.TemporaryDirectory() as other:
                prompt_hook(self.store, config, "codex", {**event, "cwd": other})
                self.assertEqual(ask.call_count, 3)
                self.assertIsNone(profile()["next_scope"])
                self.assertEqual(profile()["limits"]["parallel"], 2)
                self.assertEqual(profile()["models"]["triage"], "custom")
            prompt_hook(self.store, config, "codex", event)
            self.assertEqual(profile()["limits"]["parallel"], 1)
            self.assertEqual(ask.call_count, 3)

    def project_prompt(self, root, client="codex"):
        event = {"hook_event_name": "UserPromptSubmit", "session_id": "session",
                 "prompt": "Hi", "cwd": str(root)}
        with patch("delegate.ask") as ask:
            prompt_hook(self.store, self.config, client, event)
            ask.assert_not_called()
        return call_tool(self.store, self.config, client, "setup", {"thread": thread_key(client, "session")})

    def test_automatic_setup_and_portability(self):
        root = self.path.parent
        for marker in ("pyproject.toml", "pytest.ini", "AGENTS.md", "package.json"):
            (root / marker).write_text("private file contents")
        self.store.remember(self.thread, "key", "fact", "private memory")
        self.store.save_profile("codex", "", {"models": {"focused": "private-model"}})
        initial = self.project_prompt(root)
        path = root / ".deleg8r/config.json"
        data = json.loads(path.read_text())
        self.assertEqual(data["detected"]["stack"], ["Node", "Python"])
        self.assertEqual(data["detected"]["tests"], ["pytest"])
        self.assertEqual(data["detected"]["conventions"], ["AGENTS.md"])
        self.assertEqual(initial["project_profile"], data["detected"])
        self.assertEqual(initial["client_profile"]["models"]["focused"], "private-model")
        inode = path.stat().st_ino
        with patch("delegate.detect_project", side_effect=AssertionError("unexpected scan")):
            self.assertEqual(self.project_prompt(root), initial)
        self.assertEqual(path.stat().st_ino, inode)
        for client, role in (("codex", "dev"), ("claude", "builder")):
            self.project_prompt(root, client)
            call_tool(self.store, self.config, client, "setup", {
                "thread": thread_key(client, "session"), "scope": "project", "action": "apply",
                "agents": {"implementer": role},
            })
        raw = path.read_text()
        for private in ("private", str(root), self.thread, "usage", "models"):
            self.assertNotIn(private, raw)
        other = Store(root / "other.db")
        self.addCleanup(other.db.close)
        other.bind_project("codex", self.thread, str(root))
        profile = call_tool(other, self.config, "codex", "setup", {"thread": self.thread})
        self.assertEqual(profile["agents"], {"implementer": "dev"})
        call_tool(other, self.config, "codex", "setup", {
            "thread": self.thread, "action": "reset", "scope": "project"})
        self.assertEqual(self.project_prompt(root, "claude")["agents"], {"implementer": "builder"})

    def test_simultaneous_client_writes_keep_both_profiles(self):
        root = self.path.parent
        clients = {"claude": {"parallel": 2}, "codex": {"parallel": 1}}
        with ThreadPoolExecutor(max_workers=2) as pool:
            writes = [pool.submit(portable_profile, root, name, settings)
                      for _ in range(10) for name, settings in clients.items()]
            for write in writes:
                write.result()
        saved = json.loads((root / ".deleg8r/config.json").read_text())
        self.assertEqual(saved["clients"], clients)

    def test_framework_hints_are_labels_only(self):
        root = self.path.parent
        (root / "test_demo.py").write_text("import unittest\n# private")
        (root / "package.json").write_text('{"devDependencies":{"vitest":"private"}}')
        (root / "pubspec.yaml").write_text("flutter:\n  sdk: flutter")
        profile = self.project_prompt(root)["project_profile"]
        self.assertEqual(profile["tests"], ["Vitest", "unittest"])
        self.assertEqual(profile["stack"], ["Dart", "Flutter", "Node", "Python"])
        self.assertNotIn("private", (root / ".deleg8r/config.json").read_text())

    def test_legacy_project_upgrade_preserves_customization(self):
        root = self.path.parent
        path = root / ".deleg8r/config.json"
        path.parent.mkdir()
        path.write_text(json.dumps({"version": 0, "clients": {"codex": {"parallel": 1}}}))
        self.store.save_profile("codex", str(root), {"agents": {"reviewer": "local-review"}})
        result = self.project_prompt(root)
        self.assertEqual(result["agents"]["reviewer"], "local-review")
        self.assertEqual(result["project_profile"]["parallel"], 1)
        self.assertNotIn("local-review", path.read_text())
        self.assertEqual(json.loads(path.read_text())["version"], 1)

    def test_unsafe_or_unknown_project_config_is_preserved(self):
        root = self.path.parent
        path = root / ".deleg8r/config.json"
        path.parent.mkdir()
        for raw in ("invalid", '{"version":2}', '{"clients":{"codex":{"models":{}}}}',
                    '{"clients":{"codex":{"agents":{"implementer":"invalid agent"}}}}', " " * 33000):
            path.write_text(raw)
            self.assertTrue(self.project_prompt(root)["warning"])
            self.assertEqual(path.read_text(), raw)
        path.unlink()
        target = root / "private"
        target.write_text("{}")
        path.symlink_to(target)
        self.assertTrue(self.project_prompt(root)["warning"])
        self.assertEqual(target.read_text(), "{}")
        path.unlink()
        path.parent.rmdir()
        path.parent.symlink_to(root, target_is_directory=True)
        self.assertTrue(self.project_prompt(root)["warning"])
        self.assertFalse((root / "config.json").exists())

    def test_path_validation_and_role_assignment(self):
        step = {"id": "edit", "brief": "Change", "mode": "write", "paths": [], "needs": []}
        for paths in ([], ["."], ["/abs"], ["../file"], ["a//b"], ["src/*"],
                      ["./src"], ["src/./a"], ["src/"], ["src/a:12"], [r"src\a"]):
            with self.subTest(paths=paths), self.assertRaises(ValueError):
                apply_plan_rules({"steps": [dict(step, paths=paths)]}, "focused")
        mixed = dict(step, paths=["tests/a.py", "src/a.py"])
        plan = apply_plan_rules({"steps": [mixed]}, "focused")
        self.assertEqual(plan["steps"][0]["role"], "implementer")

    def test_oversized_plan_retry(self):
        self.config["codex"].update(focused={"seconds": 60}, complex={"seconds": 60})
        args = dict(thread=self.thread, request="Update three projects", tier="focused",
                    hypothesis="Missing coverage", findings=[dict(source="tests", observation="Gap")])

        def response(count):
            steps = [dict(id=f"edit-{i}", brief="Cover", mode="write", paths=[f"project-{i}"],
                          needs=[], done_when="Covered") for i in range(count)]
            return dict(goal="Cover all projects", retired_checks=[], steps=steps,
                        test_matrix=[dict(id="run", scenario="Test", expected="Pass", required="yes", finding="")])

        with patch("delegate.ask", return_value=response(1)):
            task = call_tool(self.store, self.config, "codex", "plan", args)
        revision = dict(thread=self.thread, task_id=task["task_id"], revision=1, request=args["request"])
        with patch("delegate.ask", side_effect=[response(33), response(2)]) as ask:
            result = call_tool(self.store, self.config, "codex", "revise", revision)
            self.assertEqual((result["revision"], result["tier"], len(result["plan"]["steps"])), (2, "focused", 2))
            self.assertEqual(ask.call_count, 2)
            self.assertIn("at most 32 steps", ask.call_args.args[3])

        revision["revision"] = 2
        with patch("delegate.ask", return_value=response(33)) as ask:
            with self.assertRaisesRegex(ValueError, "focused plan has too many steps"):
                call_tool(self.store, self.config, "codex", "revise", revision)
            self.assertEqual(ask.call_count, 2)
            self.assertEqual(call_tool(self.store, self.config, "codex", "status",
                                       dict(thread=self.thread, task_id=task["task_id"])), result)

        counts = iter([33, 32])

        def model(*args, **kwargs):
            plan = response(next(counts))
            validate(plan, PLAN, "model response")
            return plan

        with patch("delegate.ask", side_effect=model) as ask:
            result = call_tool(self.store, self.config, "codex", "plan", dict(args, tier="complex"))
            self.assertIn("at most 32 steps", ask.call_args.args[3])
            self.assertEqual(len(result["plan"]["steps"]), 32)

        self.config["codex"]["limits"]["model_calls"] = 8
        with patch("delegate.ask", return_value=response(33)) as ask:
            with self.assertRaisesRegex(ValueError, "focused plan has too many steps"):
                call_tool(self.store, self.config, "codex", "revise", revision)
            self.assertEqual(ask.call_count, 1)

    def test_planner_path_retry(self):
        self.config["codex"]["focused"] = {"seconds": 60}
        args = dict(thread=self.thread, request="Update tests", tier="focused",
                    hypothesis="Missing coverage", findings=[dict(source="tests", observation="Gap")])

        def response(path):
            return dict(goal="Cover", retired_checks=[],
                        steps=[dict(id="edit", brief="Cover", mode="write", paths=[path],
                                    needs=[], done_when="Covered")],
                        test_matrix=[dict(id="run", scenario="Test", expected="Pass", required="yes", finding="")])

        with patch("delegate.ask", side_effect=[response("tests/*"), response("tests/a.py")]) as ask:
            result = call_tool(self.store, self.config, "codex", "plan", args)
            self.assertIn("failed path validation", ask.call_args.args[3])
            self.assertLessEqual(ask.call_args.args[0]["codex"]["focused"]["seconds"], 60)
            self.assertEqual(result["plan"]["steps"][0]["paths"], ["tests/a.py"])
        revision = dict(args, task_id=result["task_id"], revision=1)
        for limit, calls in [(4, 2), (5, 1)]:
            self.config["codex"]["limits"]["model_calls"] = limit
            with patch("delegate.ask", return_value=response("./tests")) as ask:
                with self.assertRaisesRegex(ValueError, "Step edit has invalid path './tests'"):
                    call_tool(self.store, self.config, "codex", "revise", revision)
                self.assertEqual(ask.call_count, calls)
            self.assertEqual(self.store.get_task(self.thread, "codex", result["task_id"])["revision"], 1)

    def test_cache_expiry_and_disabled_planner(self):
        with patch("delegate.ask", side_effect=self.classify) as ask:
            self.hook("Check storage")
            with self.store.db:
                self.store.db.execute("UPDATE routes SET created=0")
            self.hook("Check storage", "two")
            self.assertEqual(ask.call_count, 2)
            self.config["codex"]["limits"]["model_calls"] = 2
            for prompt in ("continue", "Check storage", "New work"):
                context = self.hook(prompt, "three")
                self.assertNotIn("revise", context)
                self.assertFalse(self.store.edit_requires_plan(self.thread, "three"))
            self.assertEqual(ask.call_count, 2)

    def test_foreign_lookup_counts_only_for_caller(self):
        task = self.store.create_task("other", "codex", "focused", {"steps": []})
        result = dispatch(self.store, self.config, "codex", "tools/call", {
            "name": "status", "arguments": {"thread": self.thread, "task_id": task["id"]},
        })
        self.assertTrue(result["isError"])
        self.assertEqual(self.store.usage_summary("other", "codex")["mcp_calls"], {})
        self.assertEqual(self.store.usage_summary(self.thread, "codex")["mcp_calls"], {"status": 1})

    def test_unscoped_read_and_directory_role(self):
        plan = apply_plan_rules({"steps": [
            {"id": "scan", "mode": "read", "paths": [], "brief": "Inspect", "needs": []},
            {"id": "tests", "mode": "write", "paths": ["tests"], "brief": "Cover", "needs": []},
        ]}, "focused")
        self.assertEqual(plan["steps"][1]["needs"], ["scan"])
        self.assertEqual(plan["steps"][1]["role"], "test-writer")

    def test_worker_model_validation_and_measurement(self):
        counts = {"input_tokens": 10, "output_tokens": 5}
        for client in ("claude", "codex"):
            task = self.store.create_task(self.thread, client, "focused", {
                "requires_dispatch": True, "steps": [{"id": "a", "needs": []}],
            })
            step = dict(thread=self.thread, client=client, task_id=task["id"], revision=1,
                        step_id="a", agent_name="worker", evidence="")

            def measure(model):
                event = {"type": "turn.completed", "model": model, "usage": counts}
                return worker_measurement(client, io.StringIO(json.dumps(event)))

            for invalid in (" ", "N/A", "unknown", "PENDING", "unreported", "not-reported",
                            "unavailable", "default", "auto", "same as planner", client, "<model>"):
                with self.subTest(client=client, model=invalid):
                    self.assertEqual(measure(invalid), (counts, None))
                    with self.assertRaisesRegex(ValueError, "agent_model"):
                        self.store.report(**step, status="running", agent_model=invalid)
            self.assertEqual(self.store.get_task(self.thread, client, task["id"]), task)
            self.store.report(**step, status="running")
            usage, model = measure("provider/worker-v2.0:latest")
            measured = self.store.report(**step, status="running", agent_model=model,
                                         usage=usage, usage_only=True)
            with self.assertRaisesRegex(ValueError, "consistent"):
                self.store.report(**step, status="running", agent_model="different",
                                  usage={"input_tokens": 20}, usage_only=True)
            self.assertEqual(self.store.get_task(self.thread, client, task["id"]), measured)
            finished = self.store.report(**step, status="done")
            self.assertEqual(finished["reports"]["a"]["agent_model"], "provider/worker-v2.0:latest")

    def test_existing_placeholder_cannot_authorize_signoff(self):
        task = self.store.create_task(self.thread, "claude", "focused", {
            "requires_dispatch": True, "steps": [{"id": "a", "needs": []}],
        })
        # Simulate a running report saved before placeholder validation.
        reports = {"a": dict(status="running", evidence="", agent_name="qa", agent_model="unknown")}
        with self.store.db:
            self.store.db.execute("UPDATE tasks SET reports=? WHERE id=?", (json.dumps(reports), task["id"]))
        finish = dict(thread=self.thread, client="claude", task_id=task["id"], revision=1, step_id="a",
                      status="done", evidence="Checked", usage={"input_tokens": 15})
        before = self.store.db.total_changes
        with self.assertRaisesRegex(ValueError, "agent_model"):
            self.store.report(**finish)
        self.assertEqual(self.store.db.total_changes, before)
        finished = self.store.report(**finish, agent_model=" Claude Sonnet 4.5 ")
        self.assertEqual(finished["reports"]["a"]["agent_model"], "Claude Sonnet 4.5")

    def test_invalid_worker_counters_are_atomic(self):
        task = self.store.create_task(self.thread, "codex", "focused", {"steps": [{"id": "a", "needs": []}]})
        def report(**usage):
            self.store.report(self.thread, "codex", task["id"], 1, "a", "running", "", usage=usage)
        report(input_tokens=10, tools=[{"name": "Read", "calls": 3}])
        for invalid in ({"input_tokens": 9}, {"cached_input_tokens": 11},
                        {"tools": [{"name": "Read", "calls": 2}]}, {"tools": []},
                        {"tools": [{"name": "Read", "calls": 3}] * 2}):
            with self.assertRaises(ValueError):
                report(**invalid)
        summary = self.store.usage_summary(self.thread, "codex")
        self.assertEqual(summary["worker_tool_calls"], 3)
        self.assertEqual(summary["workers"]["known_tokens"], 10)

    def test_budget_boundaries(self):
        limits = self.config["codex"]["limits"]
        limits.update(model_calls=2, model_tokens=101)
        with patch("delegate.ask", side_effect=self.classify) as ask:
            self.assertIn("route focused", self.hook("Investigate storage"))
            self.assertEqual(self.store.model_budget(self.thread, "codex", limits),
                             {"model_calls": 1, "model_tokens": 1})
            limits["model_tokens"] = 100
            self.assertIn("route budget", self.hook("Fix storage", "two"))
            self.assertFalse(self.store.edit_requires_plan(self.thread, "two"))
            limits["model_tokens"] = 99
            self.assertIn("route budget", self.hook("Fix storage"))
            limits.update(model_calls=1, model_tokens=500)
            self.assertIn("route budget", self.hook("Fix storage"))
            self.assertEqual(ask.call_count, 1)
        limits["model_calls"] = 3
        self.store.record_model_usage("codex", "plan", "", self.thread, None, None, 1, {})
        self.assertIsNone(self.store.model_budget(self.thread, "codex", limits)["model_tokens"])
        self.assertIn("route budget", self.hook("Fix storage"))

    def test_failed_last_plan_releases_gate(self):
        self.config["codex"]["limits"]["model_calls"] = 2
        with patch("delegate.ask", side_effect=self.classify):
            self.hook("Investigate storage")
        self.assertTrue(self.store.edit_requires_plan(self.thread, "one"))
        with patch("delegate.ask", side_effect=ValueError("timeout")), self.assertRaisesRegex(ValueError, "timeout"):
            call_tool(self.store, self.config, "codex", "plan", {
                "thread": self.thread, "turn": "one", "request": "Fix", "hypothesis": "Storage",
                "tier": "focused", "findings": [{"source": "a.py", "observation": "Timeout"}],
            })
        self.assertFalse(self.store.edit_requires_plan(self.thread, "one"))

    def test_scope_and_parallel_limit(self):
        plan = apply_plan_rules({"steps": [
            {"id": "scan", "mode": "read", "paths": ["src"], "brief": "Inspect", "needs": []},
            {"id": "tests", "mode": "write", "paths": ["tests/a.py"], "brief": "Cover", "needs": []},
            {"id": "fix", "mode": "write", "paths": ["src/a.py"], "brief": "Fix", "needs": []},
            {"id": "check", "mode": "read", "paths": ["src"], "brief": "Review", "needs": []},
        ]}, "complex")
        self.assertEqual([step["role"] for step in plan["steps"]],
                         ["explorer", "test-writer", "implementer", "reviewer"])
        self.assertEqual(plan["steps"][2]["needs"], ["scan"])
        task = self.store.create_task(self.thread, "codex", "complex", plan)
        def report(step, status):
            return call_tool(self.store, self.config, "codex", "report", {
                "thread": self.thread, "task_id": task["id"], "revision": 1,
                "step_id": step, "status": status, "evidence": status,
            })["ready"]
        self.assertEqual(report("scan", "running"), [])
        with self.assertRaisesRegex(ValueError, "Worker limit"):
            report("tests", "running")
        self.assertEqual(report("scan", "done"), ["tests"])
        self.assertEqual(report("tests", "done"), ["fix"])


if __name__ == "__main__":
    unittest.main()
