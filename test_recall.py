import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from delegate import call_tool
from store import Store


class EvidenceRecallTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = Store(self.root / "test.sqlite")
        self.addCleanup(self.store.db.close)
        self.config = json.loads(Path(__file__).with_name("models.json").read_text())
        self.store.bind_project("codex", "chat", str(self.root))

    def task(self, evidence=None, thread="chat", client="codex", status="done"):
        plan = {"steps": [{"id": key, "needs": []} for key in ("inspect", "verify")]}
        task = self.store.create_task(thread, client, "focused", plan)
        if evidence:
            task = self.store.report(thread, client, task["id"], 1, "inspect", status, evidence,
                                     agent_name="worker")
        return task

    def handoff(self, task, **queries):
        args = dict(thread="chat", task_id=task["id"], revision=1, step_id="verify", **queries)
        with patch("delegate.ask", side_effect=AssertionError("unexpected model call")):
            return call_tool(self.store, self.config, "codex", "handoff", args)

    def test_opt_in_ranked_snippets_with_provenance(self):
        best = self.task("x" * 400 + " Parser precedence")
        self.task("parser older")
        recent = self.task("parser newer")
        target = self.task("parser precedence same task")
        for queries in ({}, {"memory_query": "parser"}, {"evidence_query": " "}):
            self.assertNotIn("prior_evidence", self.handoff(target, **queries))
        packet = self.handoff(target, evidence_query="parser precedence")
        self.assertEqual(packet["notes"], [])
        first, second = packet["prior_evidence"]
        self.assertEqual(first, dict(task_id=best["id"], revision=1, step_id="inspect",
                                     evidence=("x" * 400 + " Parser precedence")[-240:]))
        self.assertEqual(second["task_id"], recent["id"])
        self.assertEqual(self.handoff(target, evidence_query='*"()')['prior_evidence'], [])

    def test_scope_and_status(self):
        self.store.bind_project("codex", "other", str(self.root))
        self.store.bind_project("claude", "chat", str(self.root))
        self.task("parser", thread="other")
        self.task("parser", client="claude")
        self.task("parser", status="running")
        self.task("parser", status="blocked")
        self.task("parsers")
        self.store.bind_project("codex", "chat", "")
        self.task("parser")
        self.store.bind_project("codex", "chat", str(self.root / "other"))
        self.task("parser")
        self.store.bind_project("codex", "chat", str(self.root))
        self.assertEqual(self.handoff(self.task(), evidence_query="parser")["prior_evidence"], [])

    def test_project_switch_during_work(self):
        target = self.task()
        source = self.task()
        self.store.bind_project("codex", "chat", str(self.root / "other"))
        self.task("parser")
        self.assertEqual(self.store.prior_evidence(target, "parser"), [])
        self.store.report("chat", "codex", source["id"], 1, "inspect", "done", "parser")
        self.store.bind_project("codex", "chat", str(self.root))
        self.assertEqual(self.store.prior_evidence(target, "parser"), [])
