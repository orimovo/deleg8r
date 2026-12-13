"""Plan cards, review freshness and loopback access."""
import json
import shutil
import subprocess
import tempfile
import threading
import unittest
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

import progress
from delegate import dispatch
from store import Store


class PlanTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "plans.sqlite3"
        self.store = Store(self.path)
        self.addCleanup(self.store.db.close)
        self.config = json.loads(Path(__file__).with_name("models.json").read_text())
        self.plan = dict(goal="Fix sync", steps=[dict(id="sync", needs=[], paths=["a.py"])],
                         test_matrix=[dict(id="check", required="yes")])
        with patch("store.time.time", return_value=10):
            task = self.store.create_task("chat", "codex", "focused", self.plan)
        self.key = task["id"]
        self.args = dict(task_id=self.key, thread="chat")

    def rpc(self, method, **params):
        return dispatch(self.store, self.config, "codex", method, params)

    def view(self):
        return progress.snapshot(self.store.db, self.key)

    def test_lifecycle(self):
        with patch("store.time.time", return_value=12):
            response = self.rpc("tools/call", name="report", arguments=dict(
                self.args, revision=1, step_id="sync", status="running", evidence="",
                agent_name="River", agent_model="worker-v2"))
            self.assertNotIn("isError", response)
        self.assertIn("[ ] sync · running · River · worker-v2",
                      json.loads(response["content"][0]["text"])["checklist"])
        self.assertEqual(self.view()["state"], "running")
        with patch("store.time.time", return_value=30):
            response = self.rpc("tools/call", name="report", arguments=dict(
                self.args, revision=1, step_id="sync", status="done", evidence="Fixed", changed_paths=["a.py"]))
            self.assertNotIn("isError", response)
            self.assertEqual(json.loads(response["content"][0]["text"])["signoff"],
                             {"agent": "River", "seconds": 18})
        self.assertIn("[x] sync · done · River · worker-v2 · 00:00:30 UTC · 18s",
                      json.loads(response["content"][0]["text"])["checklist"])
        data = self.view()
        self.assertEqual(data["state"], "awaiting review")
        self.assertEqual(data["started"], 10)
        self.assertEqual(data["times"]["sync"], {"start": 12, "end": 30})
        self.assertEqual(data["events"]["sync"], [dict(status="running", agent="River", at=12),
                                                  dict(status="done", agent="River", at=30)])
        self.assertEqual(data["reports"]["sync"]["agent_name"], "River")
        self.assertEqual(data["reports"]["sync"]["agent_model"], "worker-v2")
        self.assertEqual(data["reports"]["sync"]["changed_paths"], ["a.py"])
        check = dict(check_ids=["check"], outcome="passed", evidence="tested", snapshot="v1")
        response = self.rpc("tools/call", name="review", arguments=dict(
            self.args, revision=1, snapshot="v1", integration_evidence="Verified", tests=[check]))
        self.assertIn("1/1 · complete", json.loads(response["content"][0]["text"])["checklist"])
        self.assertEqual(self.view()["state"], "complete")
        task = self.store.record_integration("chat", "codex", self.key, 1, [dict(check, outcome="failed")])
        self.assertIsNone(self.view()["review"])
        self.store.revise(task, "focused", self.plan)
        self.assertEqual(self.view()["times"], {})
        self.assertEqual(self.view()["state"], "pending")

    def test_fallback_even_if_card_host_cannot_render(self):
        self.rpc("initialize", capabilities={"extensions": {"io.modelcontextprotocol/ui": {}}})
        plan = dict(self.plan, steps=self.plan["steps"] + [dict(id="verify", needs=["sync"])])
        task = self.store.create_task("chat", "codex", "focused", plan)
        result = self.rpc("tools/call", name="report", arguments=dict(
            thread="chat", task_id=task["id"], revision=1, step_id="sync",
            status="blocked", evidence="Unavailable"))
        payload = json.loads(result["content"][0]["text"])
        self.assertIn("[ ] sync · blocked", payload["checklist"])
        self.assertIn("[ ] verify · pending", payload["checklist"])
        self.assertIn("updated checklist", payload["chat_update"])

    def test_card_and_text(self):
        self.rpc("initialize")
        response = self.rpc("tools/call", name="status", arguments=self.args)
        self.assertEqual(json.loads(response["content"][0]["text"])["progress"]["state"], "pending")
        self.rpc("initialize", capabilities={"extensions": {"io.modelcontextprotocol/ui": {}}})
        tools = {t["name"]: t for t in self.rpc("tools/list")["tools"]}
        for name in ("plan", "revise", "status"):
            self.assertEqual(tools[name]["_meta"]["ui"]["resourceUri"], progress.URI)
            self.assertEqual(tools[name]["_meta"]["ui"]["preferredModelDisplayMode"], "inline")
        self.assertEqual(tools["plan_progress"]["_meta"]["ui"]["visibility"], ["app"])
        page = self.rpc("resources/read", uri=progress.URI)["contents"][0]
        self.assertIn('data-mode="card"', page["text"])
        response = self.rpc("tools/call", name="status", arguments=self.args)
        self.assertEqual(response["_meta"]["plan"], self.view())
        refresh = self.rpc("tools/call", name="plan_progress", arguments=self.args)
        self.assertEqual(refresh["structuredContent"], self.view())
        other = self.rpc("tools/call", name="plan_progress", arguments=dict(self.args, thread="other"))
        self.assertTrue(other["isError"])

    @unittest.skipUnless(shutil.which("node"), "Node required for card JavaScript")
    def test_wrapped_card_handshake(self):
        page = self.rpc("resources/read", uri=progress.URI)["contents"][0]["text"]
        body = page.split("</style>", 1)[1]
        self.assertIn('<header data-mode="card">', body)
        script = body.split("<script>", 1)[1].split("</script>", 1)[0]
        harness = """
            const assert = require('node:assert/strict');
            const sent = [];
            const parent = {postMessage: (msg, origin) => sent.push([msg, origin])};
            let receive;
            const addEventListener = (name, fn) => { if (name === 'message') receive = fn };
            const location = {hash:''};
            const document = {documentElement:{dataset:{}}, querySelector:()=>({}),
                              addEventListener:()=>{}};
            const setInterval = ()=>{};
        """
        checks = """
            const [[request]] = sent;
            assert.equal(request.method, 'ui/initialize');
            const origin = 'https://host.example';
            receive({source:parent, origin, data:{jsonrpc:'2.0', id:request.id, result:{}}});
            assert.deepEqual(sent[1], [
                {jsonrpc:'2.0', method:'ui/notifications/initialized', params:{}}, origin
            ]);
            // Result first, then input: the card must still draw and start polling.
            const drawn = [];
            draw = task => drawn.push(task.id);
            const host = data => receive({source:parent, origin, data:{jsonrpc:'2.0', ...data}});
            host({method:'ui/notifications/tool-result', params:{_meta:{plan:{id:'t1'}}}});
            assert.deepEqual(drawn, ['t1']);
            assert.equal(sent.length, 2);
            host({method:'ui/notifications/tool-input', params:{arguments:{thread:'x'}}});
            assert.deepEqual(sent[2][0].params.arguments, {task_id:'t1', thread:'x'});
            host({method:'ui/resource-teardown', id:9});
        """
        subprocess.run(["node", "-"], input=harness + script + checks, text=True,
                       check=True, timeout=5)

    def test_loopback(self):
        for token in (None, "test-token"):
            with progress.server(self.path, token=token) as server:
                thread = threading.Thread(target=server.serve_forever)
                thread.start()
                try:
                    def get(path, **headers):
                        with closing(HTTPConnection(*server.server_address, timeout=3)) as conn:
                            conn.request("GET", path, headers=headers)
                            response = conn.getresponse()
                            return response.status, response.read()

                    for path in ("/plans", "/task?id=" + self.key):
                        if token:
                            self.assertEqual(get(path)[0], 401)
                            self.assertEqual(get(path, Authorization="Bearer wrong")[0], 401)
                        headers = {"Authorization": "Bearer " + token} if token else {}
                        code, body = get(path, **headers)
                        self.assertEqual(code, 200)
                        self.assertIn(self.key.encode(), body)
                        self.assertNotIn(b'"thread"', body)
                        self.assertEqual(get(path, Host="example.com", **headers)[0], 403)
                        self.assertEqual(get(path, Origin="https://example.com", **headers)[0], 403)
                    self.assertNotIn(self.key.encode(), get("/")[1])
                finally:
                    server.shutdown()
                    thread.join()
