"""Local continuations and incremental revisions against a real task store."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from delegate import PLAN, REPORT_OUTPUT, native_capacity, call_tool, thread_key, validate
from store import Store


class RevisionTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        host = patch.dict(os.environ, CODEX_HOME=folder.name, DELEG8R_HOST_CAPACITY="")
        host.start()
        self.addCleanup(host.stop)
        self.store = Store(Path(folder.name) / "state.db")
        self.addCleanup(self.store.db.close)
        self.thread = thread_key("codex", "session")
        self.config = {"codex": {"limits": {}}}
        self.row = dict(id="warm", scenario="Load", expected="Fresh", required="yes", finding="f1")
        self.step = dict(id="fix", brief="Fix without schema changes", mode="write", paths=["cache.py"],
                         needs=[], done_when="Fresh on reload")
        plan = dict(goal="Fix cache", hypothesis="Stale entry", requires_dispatch=True,
                    steps=[dict(self.step, role="implementer", agent="native")],
                    test_matrix=[self.row, dict(self.row, id="cold")],
                    findings=[dict(id="f1", source="cache.py", observation="Wrong key")])
        self.task = self.store.create_task(self.thread, "codex", "focused", plan)
        self.args = dict(thread=self.thread, task_id=self.task["id"], revision=1, request="Continue.")
        self.test = dict(check_ids=["warm", "cold"], snapshot="abc", outcome="failed",
                         evidence="stale", baseline="already failed")

    def revise(self, **changes):
        return call_tool(self.store, self.config, "codex", "revise", {**self.args, **changes})

    def dispatch(self):
        self.store.report(self.thread, "codex", self.task["id"], 1, "fix", "running",
                          "Checking keys", agent_name="worker", tests=[self.test])

    def gate(self):
        self.store.set_prompt_gate(self.thread, "next", True, client="codex", route="focused")

    def test_reuse_keeps_progress_and_gate_without_model_budget(self):
        self.config["codex"]["limits"]["model_calls"] = 0
        self.gate()
        with patch("delegate.ask") as ask:
            self.assertEqual(self.revise(turn="next")["ready"], ["fix"])
            self.assertTrue(self.store.edit_requires_plan(self.thread, "next"))
            self.dispatch()
            self.assertFalse(self.store.edit_requires_plan(self.thread, "next"))
            current = call_tool(self.store, self.config, "codex", "status",
                                dict(thread=self.thread, task_id=self.task["id"]))
            self.assertEqual(self.revise(request=" Keep going! ", tier="focused"), current)
            with self.assertRaisesRegex(ValueError, "Stale revision"):
                self.revise(revision=2)
            ask.assert_not_called()

    def test_stale_selection_cannot_bind_a_new_turn(self):
        self.dispatch()
        self.gate()
        with self.assertRaisesRegex(ValueError, "Progress changed"):
            self.store.reuse_plan(self.task, "next")
        self.assertTrue(self.store.edit_requires_plan(self.thread, "next"))

    def test_changes_require_a_planner(self):
        for changes in (dict(request="Continue, but add tests."), dict(tier="complex"),
                        dict(hypothesis="New cause"), dict(memory_query="constraints"),
                        dict(findings=[dict(source="test", observation="Failed")])):
            with self.subTest(changes=changes), patch("delegate.ask", side_effect=ValueError("planner")):
                with self.assertRaisesRegex(ValueError, "planner"):
                    self.revise(**changes)

    def test_revision_deduplicates_evidence_and_keeps_referenced_sources(self):
        self.dispatch()
        findings = [dict(source="test", observation=str(i)) for i in range(8)]
        response = dict(goal="Fix reload", steps=[self.step.copy()], test_matrix=[self.row], retired_checks=[])
        with patch("delegate.ask", return_value=response) as ask:
            revised = self.revise(request="Also fix reload", findings=findings)
        data = ask.call_args.args[4]
        self.assertEqual(data["findings"], revised["plan"]["findings"])
        prior = data["previous"]
        self.assertEqual(len(prior["tests"]), 1)
        result = prior["tests"][0]
        self.assertEqual({**result, "check_ids": sorted(result["check_ids"])},
                         {**self.test, "check_ids": ["cold", "warm"]})
        self.assertEqual(prior["reports"]["fix"], dict(status="running", evidence="Checking keys"))
        self.assertEqual(prior["plan"]["steps"], [self.step])
        self.assertEqual(prior["plan"]["test_matrix"], self.task["plan"]["test_matrix"])
        self.assertEqual(revised["revision"], 2)
        self.assertEqual(revised["tests"]["cold"]["baseline"], "already failed")

    def test_empty_matrix_delta_keeps_required_rows(self):
        response = dict(goal="Fix reload", steps=[self.step.copy()], test_matrix=[], retired_checks=[])
        def model(*args, **kwargs):
            validate(response, args[5])
            return response

        with patch("delegate.ask", side_effect=model):
            revised = self.revise(request="Fix reload as well")
        self.assertEqual(revised["plan"]["test_matrix"], self.task["plan"]["test_matrix"])
        self.assertEqual(PLAN["properties"]["test_matrix"]["minItems"], 1)

    def test_coordinator_proposal_uses_dispatch_and_verification_without_cli(self):
        args = dict(thread=self.thread, turn="next", tier="focused", request="Fix cache",
                    hypothesis="Bad key", findings=[dict(source="cache.py", observation="Wrong key")],
                    proposal=dict(goal="Fresh cache", coordinator_model="native-example",
                                  steps=[self.step, dict(self.step, id="second")],
                                  test_matrix=[self.row]))
        self.gate()
        with patch("delegate.ask", side_effect=AssertionError("unexpected planner")):
            task = call_tool(self.store, self.config, "codex", "plan", args)
            self.assertEqual(task["ready"], ["fix"])
            self.assertTrue(self.store.edit_requires_plan(self.thread, "next"))
            self.assertEqual(task["plan"]["planner"], {"source": "coordinator", "model": "native-example"})
            self.assertEqual(task["plan"]["steps"][1]["needs"], ["fix"])
            self.assertNotIn("role", self.step)
            self.assertNotIn("requires_dispatch", args["proposal"])
            review = call_tool(self.store, self.config, "codex", "review",
                               dict(thread=self.thread, task_id=task["task_id"], revision=1, snapshot="s",
                                    integration_evidence="Unchecked"))
            self.assertEqual(review["pending_checks"], {"warm": "missing"})
            self.assertEqual(review["unfinished_steps"], ["fix","second"])
            updated = self.revise(proposal=dict(goal="Revised", steps=[self.step], test_matrix=[]))
            self.assertEqual(updated["revision"], 2)
            self.assertEqual(updated["plan"]["planner"], {"source": "coordinator"})
            self.assertEqual(updated["plan"]["test_matrix"], self.task["plan"]["test_matrix"])
            self.assertEqual(self.store.db.execute("SELECT count(*) FROM model_usage").fetchone()[0], 0)

    def test_invalid_proposals_fail_closed_without_replanning(self):
        valid = dict(goal="Revised", steps=[self.step], test_matrix=[self.row])
        with patch("delegate.ask", side_effect=AssertionError("unexpected planner")):
            for invalid in [dict(steps=[]), dict(steps=[self.step]*3), dict(steps=[dict(self.step, paths=["../x"])]),
                            dict(steps=[dict(self.step, needs=["unknown"])]), dict(extra=True),
                            dict(test_matrix=[dict(self.row, finding="bad")]),
                            dict(test_matrix=[dict(self.row, required="no")]), dict(retired_checks=["unknown"])]:
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    self.revise(proposal={**valid, **invalid})
            for options in [dict(tier="complex"), dict(memory_query="trust"), dict(revision=2)]:
                with self.assertRaises(ValueError):
                    self.revise(proposal=valid, **options)
            self.assertEqual(self.store.get_task(self.thread, "codex", self.task["id"]), self.task)

    def test_four_workers_on_extended_focused_plan(self):
        key = dict(thread=self.thread, task_id=self.task["id"])
        def tool(name, **changes):
            return call_tool(self.store, self.config, "codex", name, dict(key, revision=1, **changes))

        self.dispatch()
        ids = ["parser", "syntax", "values"]
        steps = [dict(self.step, id=name, paths=[name + ".py"]) for name in ids]
        ready = tool("append", steps=steps)["ready"]
        for name in reversed(ids):
            tool("report", step_id=name, status="running", agent_name=name, evidence="")
        self.assertEqual(ready, ids)
        reports = call_tool(self.store, self.config, "codex", "status", key)["reports"]
        self.assertEqual({k: r["status"] for k, r in reports.items()},
                         dict.fromkeys(["fix", *ids], "running"))

    def test_four_step_focused_proposal_respects_explicit_limit(self):
        self.config["codex"]["limits"]["parallel"] = 2
        ids = ["parser", "syntax", "values", "tests"]
        steps = [dict(self.step, id=name, paths=[name + ".py"]) for name in ids]
        result = self.revise(proposal=dict(goal="Cover parser", steps=steps, test_matrix=[]))
        self.assertEqual(result["ready"], ids[:2])
        def start(name):
            return call_tool(self.store, self.config, "codex", "report",
                             dict(thread=self.thread, task_id=self.task["id"], revision=2,
                                  step_id=name, status="running", agent_name=name, evidence=""))
        start("parser")
        self.assertEqual(start("syntax")["ready"], [])
        key = dict(thread=self.thread, task_id=self.task["id"], revision=2)
        with self.assertRaisesRegex(ValueError, "ready"):
            call_tool(self.store, self.config, "codex", "handoff", dict(key, step_id="values"))
        self.assertEqual(start("values")["ready"], [])
        for name, expected in [("values", []), ("parser", ["tests"])]:
            result = call_tool(self.store, self.config, "codex", "report",
                               dict(key, step_id=name, status="done", agent_model="native", evidence="ok"))
            self.assertEqual(result["ready"], expected)

    def test_native_limits_and_dynamic_free_slots(self):
        config = Path(os.environ["CODEX_HOME"]) / "config.toml"
        config.write_text("[agents]\nmax_threads = 9\n")
        self.assertEqual(native_capacity("codex"), 9)
        self.assertEqual(native_capacity("claude"), 32)
        with patch.dict(os.environ, DELEG8R_HOST_CAPACITY="7"):
            self.assertEqual(native_capacity("codex"), 7)
            self.assertEqual(native_capacity("claude"), 7)
        config.write_text("invalid")
        self.assertEqual(native_capacity("codex"), 32)
        ids = ["w" + str(i) for i in range(12)]
        steps = [dict(self.step, id=i, paths=[i]) for i in ids]
        result = self.revise(host_capacity=8, proposal=dict(goal="Check", steps=steps, test_matrix=[]))
        self.assertEqual(result["ready"], ids[:8])
        def tool(name, **args):
            return call_tool(self.store, self.config, "codex", name,
                             dict(thread=self.thread, task_id=self.task["id"], revision=2, **args))
        tool("report", step_id="w0", agent_name="one", status="running", evidence="")
        self.assertEqual(tool("status", available_slots=2)["ready"], ids[1:3])
        with self.assertRaisesRegex(ValueError, "ready"):
            tool("handoff", available_slots=0, step_id="w1")
        self.assertEqual(tool("status")["ready"], ids[1:8])
        updated = self.revise(revision=2, host_capacity=3)
        self.assertEqual(updated["revision"], 2)
        self.assertEqual(tool("status")["ready"], ids[1:3])
        self.assertEqual(tool("status")["reports"]["w0"]["status"], "running")

    def test_32_workers_and_fan_in(self):
        ids = ["w" + str(i) for i in range(32)]
        steps = [dict(self.step, id=i, paths=[i]) for i in ids]
        proposal = dict(goal="Check", steps=steps, test_matrix=[self.row])
        result = call_tool(self.store, self.config, "codex", "plan", dict(
            thread=self.thread, tier="focused", hypothesis="Gap", request="Cover",
            findings=[dict(source="tests", observation="Gap")], proposal=proposal))
        self.assertEqual(result["ready"], ids)
        def tool(name, **args):
            return call_tool(self.store, self.config, "codex", name,
                             dict(thread=self.thread, task_id=result["task_id"], revision=1, **args))
        with self.assertRaisesRegex(ValueError, "too many"):
            tool("append", steps=[self.step])
        for index, name in enumerate(ids):
            report = tool("report", step_id=name, status="running", agent_name=name, evidence="")
            self.assertEqual(report["ready"], ids[index+1:])
            self.assertLessEqual(len(report["ready"]), REPORT_OUTPUT["properties"]["ready"]["maxItems"])
        self.assertEqual(len(tool("status")["reports"]), 32)
        steps[-1]["needs"] = ids[:-1]
        self.revise(proposal=proposal)
        with self.assertRaisesRegex(ValueError, "dependencies"):
            call_tool(self.store, self.config, "codex", "report", dict(
                thread=self.thread, task_id=self.task["id"], revision=2, step_id=ids[-1],
                status="running", agent_name="late", evidence=""))

    def test_late_report_cannot_bypass_implicit_path_dependencies(self):
        self.dispatch()
        args = dict(thread=self.thread, task_id=self.task["id"], revision=1)
        steps = [dict(self.step, id="w" + str(i)) for i in range(31)]
        result = call_tool(self.store, self.config, "codex", "append", dict(args, steps=steps))
        self.assertEqual(result["ready"], [])
        with self.assertRaisesRegex(ValueError, "dependencies"):
            call_tool(self.store, self.config, "codex", "report", dict(
                args, step_id="w30", status="running", agent_name="late", evidence=""))

    def test_append_during_work_and_after_review(self):
        import progress
        key = self.task["id"]
        updates = progress.Updates()
        def tool(name, **changes):
            return call_tool(self.store, self.config, "codex", name,
                             dict(thread=self.thread, task_id=key, revision=1, **changes))
        self.dispatch()
        before = updates.read(self.store.db, key)
        with patch("delegate.ask", side_effect=AssertionError("No planner needed")):
            result = tool("append", steps=[dict(self.step, id="more")],
                          criteria=[dict(id="ac", step_id="fix", text="Fresh cache")],
                          checks=[dict(self.row, id="smoke")])
        self.assertEqual(result["ready"], [])
        self.assertEqual(result["unchecked"], ["smoke", "ac"])
        after = updates.read(self.store.db, key, since=before["cursor"])
        self.assertEqual(after["kind"], "full")
        self.assertEqual(after["reports"], before["reports"])
        self.assertEqual(after["tests"], before["tests"])
        self.assertEqual(after["steps"][-1]["needs"], ["fix"])
        for invalid in [dict(steps=[self.step]), dict(criteria=[dict(id="x", step_id="bad", text="fail")]),
                        dict(checks=[self.row]), dict(steps=[dict(self.step, id="bad", paths=[".."])]), {}]:
            with self.assertRaises(ValueError):
                tool("append", **invalid)
            self.assertEqual(updates.read(self.store.db, key), after)
        with self.assertRaisesRegex(ValueError, "Progress changed"):
            self.store.append_work(self.task, self.task["plan"], None)
        tool("report", step_id="fix", status="done", agent_model="worker-v2", evidence="fixed")
        self.assertEqual(tool("status")["ready"], ["more"])
        tool("report", step_id="more", status="running", agent_model="worker-v2", agent_name="another", evidence="")
        tool("report", step_id="more", status="done", evidence="ready")
        review = dict(snapshot="b", integration_evidence="all tested")
        test = dict(snapshot="b", check_ids=["warm","cold","smoke","ac"], outcome="passed", evidence="ok")
        self.assertEqual(tool("review", tests=[test], **review)["verdict"], "complete")
        tool("append", criteria=[dict(id="extra", step_id="more", text="More checks")])
        self.assertIsNone(updates.read(self.store.db, key)["review"])
        self.assertEqual(tool("review", **review)["pending_checks"], {"extra": "missing"})
        tool("integration", tests=[dict(test, check_ids=["extra"], outcome="running")])
        self.assertEqual(updates.read(self.store.db, key)["state"], "integrating")
        tool("integration", tests=[dict(test, check_ids=["extra"])])
        self.assertEqual(updates.read(self.store.db, key)["state"], "awaiting review")
        self.assertEqual(tool("review", **review)["verdict"], "complete")
        self.assertEqual(tool("status")["revision"], 1)

    def test_rerun_invalidates_dependents_and_preserves_independent_work(self):
        key = self.task["id"]
        plan = dict(self.task["plan"], steps=[self.step, dict(self.step, id="dep", needs=["fix"]),
                                              dict(self.step, id="other")])
        task = self.store.revise(self.task, "complex", plan)
        for step in plan["steps"]:
            for state in ("running", "done"):
                task = self.store.report(self.thread, "codex", key, 2, step["id"], state, "ok",
                                         agent_name="worker", agent_model="gpt-6")
        with patch("delegate.ask", side_effect=AssertionError("Unexpected replan")):
            updated = self.revise(revision=2, rerun=["fix"])
        self.assertEqual(updated["ready"], ["fix"])
        self.assertEqual(updated["plan"]["changes"], dict(fix="modified", dep="modified", other="retained"))
        self.assertEqual(updated["reports"]["other"]["retained_from"], 2)
        self.assertEqual(len(self.store.export_task(key)["history"]), 2)
        self.assertEqual(self.store.usage_summary(self.thread, "codex", key)["step_tokens"]["reported"], 3)

    def test_merged_matrix_retry_is_bounded(self):
        self.config["codex"]["focused"] = {"seconds": 60}
        plan = dict(goal="Update", steps=[self.step], retired_checks=[],
                    test_matrix=[dict(self.row, id="new-"+str(i)) for i in range(7)])
        with patch("delegate.ask", side_effect=[plan, dict(plan, test_matrix=[])]) as ask:
            self.revise(request="Add checks")
        self.assertIn("Merged matrix has 9", ask.call_args.args[3])
        self.assertEqual(ask.call_count, 2)
