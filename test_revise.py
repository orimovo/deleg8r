"""Local continuations and incremental revisions against a real task store."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from delegate import PLAN, call_tool, thread_key, validate
from store import Store


class RevisionTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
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
