"""Opt-in live triage benchmark. Run from each checkout with the same models.json."""
import argparse
import json
import tempfile
from pathlib import Path

from delegate import route_prompt
from store import Store


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path, help="JSON array of prompts approved for live Codex classification")
    args = parser.parse_args()
    prompts = json.loads(args.file.read_text(encoding="utf-8"))
    if not isinstance(prompts, list) or not prompts or not all(isinstance(x, str) and x.strip() for x in prompts):
        parser.error("Expected a non-empty JSON array of non-blank prompt strings")
    config = json.loads(Path(__file__).with_name("models.json").read_text())
    with tempfile.TemporaryDirectory() as directory:
        store = Store(Path(directory) / "bench.sqlite3")
        totals = {"calls": 0, "input_tokens": 0, "output_tokens": 0, "cached_input_tokens": 0}
        for n, prompt in enumerate(prompts, 1):
            route, skipped = route_prompt(store, config, "codex", "bench", str(n), "", prompt.strip())
            phase = store.usage_summary("bench", "codex")["phases"].get("triage", {})
            if route["complexity"] == "unavailable" or phase.get("incomplete"):
                raise RuntimeError(f"Prompt {n} failed or has incomplete counters. Discard this run.")
            measured = {key: phase.get(key, 0) for key in totals}
            measured["calls"] = phase.get("records", 0)
            delta = {key: measured[key] - totals[key] for key in totals}
            print(json.dumps(dict(n=n, route=route["complexity"], source=skipped or "model", **delta)), flush=True)
            totals = measured
        store.db.close()
        print(json.dumps(dict(model=config["codex"]["triage"]["model"], **totals,
                              tokens=totals["input_tokens"] + totals["output_tokens"])))


if __name__ == "__main__":
    main()
