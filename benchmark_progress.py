"""Offline, paired MCP benchmark. All data is synthetic. No provider calls."""
import argparse
import json
import statistics
import sys
import tempfile
import time
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch


def measure(samples, fn):
    durations = []
    for _ in range(samples):
        start = time.perf_counter_ns()
        value = fn()
        durations.append((time.perf_counter_ns() - start) / 1000)
    return round(statistics.median(durations), 1), value


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--source", type=Path, default=Path(__file__).resolve().parent,
                     help="Source checkout to measure")
    args = cli.parse_args()
    sys.path.insert(0, str(args.source.resolve()))
    import delegate
    from store import Store

    config = json.loads((args.source / "models.json").read_text())
    proposal = dict(goal="Fix sync", retired_checks=[], steps=[
        dict(id=key, brief="Verify board state. " * 10, mode="write", needs=[],
             paths=[key + ".py"], done_when="Sync correctly on reconnect.")
        for key in ("sync", "tests")], test_matrix=[
        dict(id="warm", scenario="Reconnect", expected="Preserves edits", finding="f1", required="yes")])
    request = dict(thread="bench", tier="focused", request="Fix sync", hypothesis="Old key",
                   findings=[dict(source="sync.py", observation="Old key")])
    result = {}

    def call(name, **arguments):
        reply = delegate.dispatch(store, config, "codex", "tools/call", dict(name=name, arguments=arguments))
        assert not reply.get("isError"), reply
        return reply

    def wire(data):
        return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()

    with tempfile.TemporaryDirectory() as directory:
        store = Store(Path(directory)/"bench.sqlite3")
        delegate.dispatch(store, config, "codex", "initialize",
                          {"capabilities":{"extensions":{"io.modelcontextprotocol/ui":{}}}})
        result["tool_list_bytes"] = len(wire(delegate.dispatch(store, config, "codex", "tools/list", {})))
        if "proposal" in delegate.TOOLS["plan"][1]["properties"]:
            request["proposal"] = proposal
        with patch.object(delegate, "ask", side_effect=lambda *a, **kw: deepcopy(proposal)) as model:
            result["plan_us_excluding_model"], plan = measure(20, lambda: call("plan", **request))
            result["planner_calls_per_plan"] = model.call_count / 20
        card = plan["_meta"]["plan"]
        task = dict(task_id=card["id"], thread="bench")

        def poll():
            return call("plan_progress", **task, **({"since":card["cursor"]} if "cursor" in card else {}))

        result["plan_text_bytes"] = len(plan["content"][0]["text"].encode())
        result["plan_wire_bytes"] = len(wire(plan))
        result["unchanged_us"], payload = measure(1000, lambda: wire(poll()))
        result["unchanged_bytes"] = len(payload)
        result["full_bytes"] = len(wire(call("plan_progress", **task)))
        if hasattr(delegate, "chat_checklist"):
            result["format_markdown_us"], _ = measure(1000, lambda: delegate.chat_checklist(card))
        total = report_bytes = 0
        for status in ("running", "done"):
            report = call("report", **task, revision=1, step_id="sync", status=status, agent_name="Test",
                          agent_model="example", evidence=status)
            total += len(report["content"][0]["text"].encode())
            report_bytes += len(wire(report))
            change = poll()
            result[status+"_poll_bytes"] = len(wire(change))
            card = call("plan_progress", **task)["structuredContent"]
            assert card["reports"]["sync"]["status"] == status
        result["report_text_bytes"] = total
        result["report_wire_bytes"] = report_bytes
        store.db.close()
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
