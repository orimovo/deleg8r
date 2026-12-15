"""Plan cards, review freshness and loopback access."""
import io
import json
import os
import select
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

import progress
from delegate import dispatch, hook_context
from models import worker_measurement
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

    def test_handoff_and_model_relay_on_both_hosts(self):
        step = dict(id="fix", needs=[], paths=["sync.py"], mode="write", brief="Replay edits",
                    done_when="Offline edits survive a reconnect")
        plan = dict(self.plan, steps=[step, dict(step, id="other", paths=["other.py"])],
                    planner=dict(source="cli", model="planner-only"), requires_dispatch=True)
        for client in ("codex", "claude"):
            with self.subTest(client=client):
                task = self.store.create_task("chat", client, "focused", plan)
                args = dict(thread="chat", task_id=task["id"], revision=1, step_id="fix")
                response = dispatch(self.store, self.config, client, "tools/call",
                                    dict(name="handoff", arguments=args))
                raw = response["content"][0]["text"]
                packet = json.loads(raw)
                self.assertEqual((packet["task_id"], packet["revision"]), (task["id"], 1))
                self.assertEqual((packet["goal"], packet["step"]), (plan["goal"], step))
                self.assertNotIn("other.py", raw)
                self.assertNotIn("planner-only", raw)
                instructions = packet["instructions"]
                for text in ("now and at completion", "task_id", "revision", "step_id", "agent_model",
                             "runtime model ID", "Never guess", "Do not delegate"):
                    self.assertIn(text, instructions)
                hook = hook_context(client, "chat", "turn", "focused", {"hypothesis": "Check sync"})
                context = hook["hookSpecificOutput"]["additionalContext"]
                for text in ("full handoff", "task goal", "assigned step", "model at startup and completion",
                             "agent_model from dispatch", "ask the worker now", "task_id, revision and step_id",
                             "running update", "immediately", "Never infer it from the planner", "report blocked"):
                    self.assertIn(text, context)

    def test_worker_model_must_be_unambiguous_runtime_metadata(self):
        counts = {"input_tokens": 30, "output_tokens": 15}
        for client, data in [
            ("codex", [{"type":"item.completed", "model":"ignore"},
                       {"type":"turn.completed", "usage":counts}]),
            ("codex", [{"type":"turn.started", "model":"a"},
                       {"type":"turn.completed", "model":"b", "usage":counts}]),
            ("claude", {"modelUsage":{"a":{}, "b":{}}, "usage":counts}),
            ("claude", {"model":"not a model id", "usage":counts}),
        ]:
            with self.subTest(client=client, data=data):
                stream = json.dumps(data) if client == "claude" else "\n".join(map(json.dumps, data))
                self.assertEqual(worker_measurement(client, io.StringIO(stream)), (counts, None))

    @unittest.skipUnless(shutil.which("node"), "Node required for plan views")
    def test_step_views(self):
        script = progress.page().split("<script>")[1].split("</script>")[0]
        helpers = (script[script.index("const WORDS"):script.index("const isMainSession")] +
                   script[script.index("const view ="):script.index("function timeline")])
        checks = """
            const assert = require('node:assert/strict');
            const task = {steps:['a','b','c','d'].map(id=>({id})), reports:{
              a:{status:'done'}, c:{status:'blocked',agent_name:'Sam'}, d:{status:'running',agent_name:'Sam'}
            },events:{a:[{at:5}], d:[{at:3},{at:4}], c:[{at:2}]}};
            const ids = opts=>Array.from(stepGroups(task,opts).values()).flat().map(s=>s.id);
            assert.deepEqual(ids(view),['a','b','c','d']);
            const live = {order:'Live',hide:true,group:'Status'};
            assert.deepEqual(ids(live),['d','c','b']);
            const groups = stepGroups(task,{...live,group:'Agent'});
            assert.deepEqual([...groups.keys()],['Sam','Unassigned']);
            assert.deepEqual(recentChanges(task,[...groups.values()].flat()).map(x=>x.event.at),[4,3,2]);
            task.reports.d.status='done';
            assert.deepEqual(ids(live),['c','b']);
            assert.deepEqual(ids(view),['a','b','c','d']);
        """
        subprocess.run(["node","-"], input=helpers+checks, text=True, check=True, timeout=5)

    def test_codex_model_and_effort(self):
        from delegate import thread_key
        from store import codex_runtime
        from datetime import datetime, timezone
        session = "12345678-1234-1234-1234-123456789abc"
        thread = thread_key("codex", session)
        now = datetime.now(timezone.utc)
        with patch.dict(os.environ, CODEX_HOME=str(self.path.parent), DELEG8R_TRANSCRIPTS="1"):
            root = self.path.parent / "sessions" / now.strftime("%Y/%m/%d")
            root.mkdir(parents=True)
            def write(name, meta, model):
                rows = [dict(type="session_meta", payload=meta, timestamp=now.isoformat()),
                        dict(type="turn_context", payload=dict(turn_id="current", model=model, effort="medium"))]
                (root / ("rollout-"+name+".jsonl")).write_text("".join(json.dumps(row)+"\n" for row in rows))
            write(session, dict(id=session), "gpt-6.3-astra")
            write("child", dict(id="child", parent_thread_id=session, agent_path="/root/a"), "gpt-6.1-sol")
            self.assertIsNone(codex_runtime(thread, "wrong"))
            with patch.dict(os.environ, DELEG8R_TRANSCRIPTS="0"):
                self.assertIsNone(codex_runtime(thread, "current"))
            runtime = codex_runtime(thread, "current")
            self.assertEqual(runtime, "gpt-6.3-astra (medium)")
            for agent, expected in [("Local Codex",runtime),("/root/a","gpt-6.1-sol (medium)")]:
                plan = dict(self.plan, coordinator_runtime=runtime)
                key = self.store.create_task(thread, "codex", "focused", plan)["id"]
                for state in ("running","done"):
                    task = self.store.report(thread,"codex",key,1,"sync",state,"ok",agent_name=agent,agent_model="GPT-6")
                    self.assertEqual(task["reports"]["sync"]["agent_model"], expected)

    def test_running_icons_animate_in_both_views(self):
        for embedded in (True, False):
            css = progress.page(embedded).split("</style>")[0]
            self.assertRegex(css, r"\.step\.running>\.rail>\.dot>svg,\.step\.running>\.box>\.head \.pill>svg\{[^}]*animation:spin [^}]*linear infinite")
            self.assertIn("@keyframes spin{to{transform:rotate(1turn)}}", css)
            self.assertIn("@media(prefers-reduced-motion:reduce){*,:before{animation:none!important", css)

    def test_incremental_lifecycle(self):
        self.rpc("initialize", capabilities={"extensions": {"io.modelcontextprotocol/ui": {}}})

        def read(**changes):
            return self.rpc("tools/call", name="plan_progress", arguments={**self.args, **changes})

        base = read()["structuredContent"]
        self.assertEqual(base["kind"], "full")
        cursor = base["cursor"]
        with patch("progress.json.loads", side_effect=AssertionError("decoded unchanged state")):
            self.assertEqual(read(since=cursor)["structuredContent"], {"kind": "unchanged", "cursor": cursor})
        for invalid in (dict(thread="other", since=cursor), dict(since=42), dict(since="malformed"),
                        dict(since=cursor, extra=True)):
            self.assertTrue(read(**invalid)["isError"])
        other = dispatch(self.store, self.config, "claude", "tools/call",
                         dict(name="plan_progress", arguments=dict(self.args, since=cursor)))
        self.assertTrue(other["isError"])
        frames = [base]

        def change():
            nonlocal base
            delta = read(since=base["cursor"])["structuredContent"]
            self.assertEqual(delta["kind"], "delta")
            self.assertEqual(delta["base"], base["cursor"])
            self.assertNotIn("steps", delta)
            self.assertNotIn("checks", delta)
            base = dict(base)
            for k,v in delta.items():
                if k in ("reports","times","events","tests"):
                    base[k] = {**base[k], **v}
                elif k not in ("kind","base"):
                    base[k] = v
            self.assertEqual(base, self.view())
            frames.extend([delta, base])
            return delta

        args = dict(self.args, revision=1, step_id="sync", evidence="working", agent_name="Worker")
        with patch("progress.snapshot", side_effect=AssertionError("full snapshot on report")):
            response = self.rpc("tools/call", name="report", arguments=dict(args, status="running"))
        self.assertIsNone(response["structuredContent"]["step"]["agent_model"])
        self.assertEqual(json.loads(response["content"][0]["text"]), response["structuredContent"])
        request = response["structuredContent"]["model_request"]
        for text in ("Ask this worker", "runtime model ID", "running again", "agent_model"):
            self.assertIn(text, request)
        change()
        report = self.rpc("tools/call", name="report", arguments=dict(args, status="running", agent_model="known"))
        self.assertEqual(report["structuredContent"]["step"]["agent_model"], "known")
        self.assertNotIn("model_request", report["structuredContent"])
        inherited = self.rpc("tools/call", name="report", arguments=dict(args, status="running"))
        self.assertEqual(inherited["structuredContent"], report["structuredContent"])
        model = change()
        self.assertEqual(model["reports"]["sync"]["agent_model"], "known")
        self.assertNotIn("events", model)
        self.assertTrue(self.rpc("tools/call", name="report", arguments=dict(
            args, status="done", agent_model="different"))["isError"])
        check = dict(check_ids=["check"], outcome="passed", evidence="tested", snapshot="v1")
        self.rpc("tools/call", name="report", arguments=dict(args, status="done", tests=[check]))
        self.assertEqual(change()["tests"]["check"]["outcome"], "passed")
        self.rpc("tools/call", name="review", arguments=dict(
            self.args, revision=1, snapshot="v1", integration_evidence="Verified"))
        only_review = change()
        self.assertEqual(only_review["state"], "complete")
        self.assertNotIn("reports", only_review)
        self.assertNotIn("tests", only_review)
        self.assertEqual(read(since=cursor)["structuredContent"]["state"], "complete")
        task = self.store.record_integration("chat", "codex", self.key, 1, [dict(check, outcome="failed")])
        self.assertIsNone(change()["review"])
        self.assertEqual(progress.Updates().read(self.store.db, self.key, since=cursor), self.view())
        self.store.revise(task, "focused", self.plan)
        self.assertEqual(read(since=base["cursor"])["structuredContent"], self.view())
        if shutil.which("node"):
            script = progress.page().split("<script>")[1].split("</script>")[0]
            merge = script[script.index("function mergeProgress"):script.index("function accept")]
            checks = """
                const assert = require('node:assert/strict');
                const [first, ...frames] = input;
                const id = first.id;
                let task = mergeProgress(null, first, id);
                const delta = frames[0];
                for (const bad of [{...first, done:1}, {...delta,base:'bad'}, {...delta,goal:'overwrite'},
                    {...delta,reports:{unknown:{status:'running'}}}, {...delta,state:'complete'},
                    {...delta,tests:{check:{outcome:'maybe'}}}, {...delta, reports:{sync:{status:'bad'}}}])
                  assert.throws(()=>mergeProgress(task,bad,id));
                for (let i=0;i<frames.length;i+=2) {
                  task = mergeProgress(task,frames[i],id);
                  assert.deepEqual(task,frames[i+1]);
                  assert.throws(()=>mergeProgress(task,frames[i],id));
                  assert.throws(()=>mergeProgress(task,first,id));
                  const same = {kind:'unchanged',cursor:task.cursor};
                  assert.equal(mergeProgress(task,same,id),task);
                }
            """
            subprocess.run(["node", "-"], input="const input="+json.dumps(frames)+";"+merge+checks,
                           text=True, check=True, timeout=5)

    @unittest.skipIf(os.name == "nt", "uses select on stdio pipes")
    def test_plan_does_not_block_card_resource(self):
        from test_flow import FAKE_MODEL
        root = self.path.parent
        binary = root / "codex"
        binary.write_text(FAKE_MODEL.replace("prompt = sys.stdin.read()", """
import time
while not Path(os.environ['RELEASE_PLAN']).exists():
    time.sleep(0.02)
prompt = sys.stdin.read()"""))
        binary.chmod(0o700)
        env = dict(os.environ, PATH=str(root)+os.pathsep+os.environ["PATH"],
                   RELEASE_PLAN=str(root/"resume"), DELEGATION_TEST_CALLS=str(root/"calls"))
        cmd = [sys.executable, str(Path(__file__).with_name("delegate.py")), "serve",
               "--client", "codex", "--db", str(self.path)]
        with subprocess.Popen(cmd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0) as proc:
            def send(n, method, **params):
                proc.stdin.write((json.dumps(dict(jsonrpc="2.0",id=n,method=method,params=params))+"\n").encode())

            def receive():
                self.assertTrue(select.select([proc.stdout], [], [], 5)[0], "blocked on planner")
                return json.loads(proc.stdout.readline())

            try:
                send(1, "initialize", capabilities={"extensions":{"io.modelcontextprotocol/ui":{}}})
                self.assertEqual(receive()["id"], 1)
                send(2, "tools/call", name="plan", _meta={"progressToken":0}, arguments=dict(
                    thread="chat", tier="focused", request="fix", hypothesis="key mismatch",
                    findings=[dict(source="board.py", observation="different keys")]))
                self.assertEqual(receive()["params"], dict(progressToken=0, progress=0, message="Creating plan"))
                send(3, "resources/read", uri=progress.URI)
                self.assertIn("Creating plan", receive()["result"]["contents"][0]["text"])
                send(4, "tools/call", name="plan_progress", arguments=self.args)
                self.assertEqual(receive()["result"]["structuredContent"]["id"], self.key)
                (root/"resume").touch()
                result = receive()["result"]
                planner = dict(source="cli", model=self.config["codex"]["focused"]["model"])
                self.assertEqual(result["_meta"]["plan"]["planner"], planner)
                self.assertEqual(result["structuredContent"]["checklist"], {"fix":"pending"})
            finally:
                (root/"resume").touch()
                proc.stdin.close()

    def test_lifecycle(self):
        with patch("store.time.time", return_value=12):
            response = self.rpc("tools/call", name="report", arguments=dict(
                self.args, revision=1, step_id="sync", status="running", evidence="",
                agent_name="River", agent_model="worker-v2"))
            self.assertNotIn("isError", response)
        payload = json.loads(response["content"][0]["text"])
        self.assertEqual(payload["step"], dict(id="sync", status="running", agent_name="River", agent_model="worker-v2"))
        self.assertNotIn("model_request", payload)
        self.assertEqual(payload, response["structuredContent"])
        self.assertEqual(self.view()["state"], "running")
        with patch("store.time.time", return_value=30):
            response = self.rpc("tools/call", name="report", arguments=dict(
                self.args, revision=1, step_id="sync", status="done", evidence="Fixed", changed_paths=["a.py"]))
            self.assertNotIn("isError", response)
            self.assertEqual(json.loads(response["content"][0]["text"])["signoff"],
                             {"agent": "River", "seconds": 18})
        self.assertEqual(response["structuredContent"]["step"], dict(
            id="sync", status="done", agent_name="River", agent_model="worker-v2", ended=30))
        self.assertEqual(response["structuredContent"]["done"], 1)
        self.assertNotIn("model_request", response["structuredContent"])
        data = self.view()
        self.assertEqual(data["state"], "integrating")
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
        self.assertEqual(response["structuredContent"]["verdict"], "complete")
        self.assertNotIn("checklist", response["content"][0]["text"])
        self.assertEqual(self.view()["state"], "complete")
        task = self.store.record_integration("chat", "codex", self.key, 1, [dict(check, outcome="failed")])
        self.assertIsNone(self.view()["review"])
        self.store.revise(task, "focused", self.plan)
        updated = self.view()
        self.assertEqual(updated["times"], data["times"])
        self.assertEqual(updated["events"], data["events"])
        self.assertEqual(updated["changes"], {"sync": "retained"})
        self.assertEqual(updated["state"], "integrating")
        self.assertEqual(updated["history"][0]["steps"], {"sync": "done"})
        self.assertIsNone(updated["history"][0]["verdict"])

    def test_fallback_even_if_card_host_cannot_render(self):
        self.rpc("initialize", capabilities={"extensions": {"io.modelcontextprotocol/ui": {}}})
        plan = dict(self.plan, steps=self.plan["steps"] + [dict(id="verify", needs=["sync"])])
        task = self.store.create_task("chat", "codex", "focused", plan)
        result = self.rpc("tools/call", name="report", arguments=dict(
            thread="chat", task_id=task["id"], revision=1, step_id="sync",
            status="blocked", evidence="Unavailable"))
        payload = json.loads(result["content"][0]["text"])
        self.assertEqual(payload["step"]["status"], "blocked")
        self.assertIsNone(payload["step"]["agent_model"])
        self.assertNotIn("model_request", payload)
        self.assertEqual((payload["done"], payload["total"]), (0, 2))
        self.assertNotIn("checklist", payload)
        self.assertNotIn("chat_update", payload)
        context = hook_context("codex","chat","turn","focused",{"hypothesis":"Check refresh"})
        self.assertIn("only changed steps", context["hookSpecificOutput"]["additionalContext"])
        status = self.rpc("tools/call", name="status", arguments=dict(thread="chat", task_id=task["id"]))
        self.assertEqual(status["structuredContent"]["checklist"], {"sync":"blocked", "verify":"pending"})

    def test_card_and_text(self):
        self.rpc("initialize")
        response = self.rpc("tools/call", name="status", arguments=self.args)
        summary = json.loads(response["content"][0]["text"])["progress"]
        self.assertEqual(summary["state"], "pending")
        self.assertEqual(summary["checklist"], {"sync": "pending"})
        self.rpc("initialize", capabilities={"extensions": {"io.modelcontextprotocol/ui": {}}})
        tools = {t["name"]: t for t in self.rpc("tools/list")["tools"]}
        for name in ("plan", "revise", "status"):
            self.assertEqual(tools[name]["_meta"]["ui"]["resourceUri"], progress.URI)
            self.assertEqual(tools[name]["_meta"]["ui"]["preferredModelDisplayMode"], "inline")
        self.assertEqual(tools["plan_progress"]["_meta"]["ui"]["visibility"], ["app"])
        report = tools["report"]["outputSchema"]
        self.assertIn("step", report["required"])
        self.assertEqual(report["properties"]["model_request"]["type"], "string")
        self.assertNotIn("model_request", report["required"])
        self.assertEqual(len(tools["plan_progress"]["outputSchema"]["oneOf"]), 3)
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

    @unittest.skipUnless(shutil.which("node"), "Node required for card JavaScript")
    def test_loading_transitions(self):
        script = progress.page(True).split("<script>")[1].split("</script>")[0]
        harness = """
            const assert = require('node:assert/strict');
            function scenario(reduced, outcome) {
              const nodes = new Map();
              let receive, clock=1, fades=0;
              const parent = {postMessage:()=>{}}, location = {hash:''};
              const addEventListener = (name,fn)=>{if (name==='message') receive=fn};
              const performance = {now:()=>clock};
              const matchMedia = ()=>({matches:reduced});
              const setInterval=()=>{}, setTimeout=()=>{}, clearTimeout=()=>{};
              const document = {documentElement:{dataset:{}},addEventListener:()=>{},
                querySelector:q=>{
                  if (!nodes.has(q)) nodes.set(q,{
                    classList:{contains:()=>false,toggle:()=>{},add:()=>{}},
                    animate:()=>{fades++;return {finished:{then:f=>f()}}}
                  });
                  return nodes.get(q);
                }};
        """
        checks = """
              const event = (name,params) => receive({source:parent,origin:'test',
                data:{jsonrpc:'2.0',method:'ui/notifications/'+name,params}});
              let draws = 0;
              draw = task=>{draws++; lastTask=task; status('Live')};
              const input = {arguments:{request:'private',thread:'test'}};
              event('tool-input-partial',input);
              assert.equal($('#loading b').textContent,'Creating plan…');
              event('tool-input',{arguments:{...input.arguments,task_id:'t1'}});
              assert.equal($('#loading b').textContent,'Revising plan…');
              assert(!$('#loading').hidden);
              if (outcome!=='instant') clock+=500;
              if (outcome==='cancel') event('tool-cancelled',{});
              else if (outcome==='error') event('tool-result',{isError:true});
              else event('tool-result',{_meta:{plan:{id:'t1'}}});
              assert($('#loading').hidden);
              assert.equal(draws,['cancel','error'].includes(outcome)?0:1);
              assert.equal(fades,!reduced && outcome==='delayed'?2:0);
            }
            for (const reduced of [true,false])
              for (const outcome of ['cancel','error','instant','delayed']) scenario(reduced,outcome);
        """
        subprocess.run(["node", "-"], input=harness+script+checks, text=True, check=True, timeout=5)

    @unittest.skipUnless(shutil.which("node"), "Node required for step details")
    def test_independent_step_disclosures(self):
        script = progress.page().split("<script>")[1].split("</script>")[0]
        harness = """
            const assert = require('node:assert/strict');
            const opened = new Set();
            function element(parent,tag,text,cls) {
              const node = {tag,text,cls,children:[],dataset:{},style:{},classList:{toggle:()=>{}},
                            setAttribute(key,value){this[key]=value}};
              if (parent) parent.children.push(node);
              return node;
            }
            const icon=()=>{},tokens=String,clockTime=String,stamp=String,WORDS={};
            const step={id:'one'};
            const task={reports:{one:{status:'running',usage:{tools:[{name:'test',calls:3}]}}},
                        events:{one:[{status:'running',at:1}]}};
            function headers() {
              const parent=element(null,'div');
              stepDetails(parent,task,step);
              return parent.children[0].children.filter(node=>node.cls==='history');
            }
        """
        functions = (script[script.index("function block("):script.index("function checkDetails(")] +
                     script[script.index("function inlineFold("):script.index("function stepRow(")])
        checks = """
            const [tools,activity]=headers();
            const button=section=>section.children[0];
            assert.equal(button(tools)['aria-expanded'],'false');
            assert.equal(button(activity)['aria-expanded'],'false');
            assert.equal(tools.children.length,1);
            button(tools).onclick();
            assert.equal(tools.children.length,2);
            assert.equal(button(activity)['aria-expanded'],'false');
            button(activity).onclick();
            button(tools).onclick();
            task.events.one.push({status:'done',at:2});
            const [a,b]=headers();
            assert.equal(button(a)['aria-expanded'],'false');
            assert.equal(button(b)['aria-expanded'],'true');
            assert.equal(button(b).children.find(n=>n.cls==='count').text,2);
            assert.equal(b.children[1].children[0].children.length,2);
            opened.clear();
            assert.equal(button(headers()[1])['aria-expanded'],'false');
        """
        subprocess.run(["node","-"], input=harness+functions+checks, text=True, check=True, timeout=5)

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
                            return response.status, response.read(), response.getheader("ETag")

                    for path in ("/plans", "/task?id=" + self.key):
                        if token:
                            self.assertEqual(get(path)[0], 401)
                            self.assertEqual(get(path, Authorization="Bearer wrong")[0], 401)
                        headers = {"Authorization": "Bearer " + token} if token else {}
                        code, body, tag = get(path, **headers)
                        if path == "/plans":
                            conditional = {**headers, "If-None-Match": tag}
                            self.assertEqual(get(path, **conditional)[:2], (304, b""))
                            if token:
                                self.assertEqual(get(path, **{"If-None-Match": tag})[0], 401)
                            old = self.store.get_task("chat", "codex", self.key)
                            self.store.revise(old, "focused", dict(self.plan, goal="Updated"))
                            self.assertEqual(get(path, **conditional)[0], 200)
                        else:
                            query = path + "&since=" + json.loads(body)["cursor"]
                            self.assertEqual(json.loads(get(query, **headers)[1])["kind"], "unchanged")
                            if token:
                                self.assertEqual(get(query)[0], 401)
                        self.assertEqual(code, 200)
                        self.assertIn(self.key.encode(), body)
                        self.assertNotIn(b'"thread"', body)
                        self.assertEqual(get(path, Host="example.com", **headers)[0], 403)
                        self.assertEqual(get(path, Origin="https://example.com", **headers)[0], 403)
                    self.assertNotIn(self.key.encode(), get("/")[1])
                finally:
                    server.shutdown()
                    thread.join()

    def test_local_worker_transcripts(self):
        from delegate import thread_key
        from datetime import datetime, timezone
        for client, name in (("codex", "/root/one"), ("claude", "worker1")):
            with self.subTest(client=client), tempfile.TemporaryDirectory() as tmp, patch.dict(
                    os.environ, CODEX_HOME=tmp, CLAUDE_CONFIG_DIR=tmp, DELEG8R_TRANSCRIPTS="1"):
                thread = thread_key(client, "parent")
                key = self.store.create_task(thread, client, "focused", self.plan)["id"]
                for state in ("running", "done"):
                    self.store.report(thread, client, key, 1, "sync", state, "ok", agent_name=name)
                now = datetime.fromtimestamp(self.store.db.execute(
                    "SELECT min(created) FROM activity WHERE task_id=? AND kind='step'", (key,)
                ).fetchone()[0], timezone.utc)
                if client == "codex":
                    path = Path(tmp) / "sessions" / now.strftime("%Y/%m/%d") / "rollout-test.jsonl"
                    rows = [dict(type="session_meta", payload=dict(parent_thread_id="parent",
                                 agent_path=name, id="child")), dict(type="turn_context", payload=dict(model="gpt-6"))]
                    for count in (5, 10):
                        rows.append(dict(type="event_msg", payload=dict(type="token_count", info=dict(
                            total_token_usage=dict(input_tokens=count, output_tokens=2, cached_input_tokens=4)))))
                else:
                    path = Path(tmp) / "projects/p/parent/subagents/agent-worker1.jsonl"
                    rows = [dict(type="assistant", sessionId="parent", agentId=name,
                                 message=dict(id="m1", model="sonnet", usage=dict(input_tokens=4, output_tokens=2,
                                              cache_creation_input_tokens=2, cache_read_input_tokens=4)))] * 2
                path.parent.mkdir(parents=True)
                payload = "".join(json.dumps(dict(row, timestamp=now.isoformat(), text="PRIVATE"))+"\n" for row in rows)
                path.write_text(payload.replace("parent", "unrelated"))
                def usage():
                    return self.store.usage_summary(thread, client, key)
                self.assertFalse(usage()["workers"])
                path.write_text(payload)
                with patch.dict(os.environ, DELEG8R_TRANSCRIPTS="0"):
                    self.assertFalse(usage()["workers"])
                summary = usage()
                self.assertEqual(summary["workers"]["known_tokens"], 12)
                self.assertEqual(summary["workers"]["cached_input_tokens"], 4)
                self.assertNotIn("PRIVATE", json.dumps(summary))
                self.assertEqual(summary["worker_sessions"][0]["models"], ["gpt-6" if client=="codex" else "sonnet"])
                self.assertEqual(usage(), summary)
