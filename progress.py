"""Read-only plan snapshots shared by MCP Apps and the local browser."""
import hmac
import json
import re
import sqlite3
import webbrowser
from collections import OrderedDict
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock
from urllib.parse import parse_qs, quote, urlsplit

URI = "ui://deleg8r/plan.html"
RESOURCE = {"uri": URI, "name": "Deleg8r plan", "mimeType": "text/html;profile=mcp-app"}
CURSOR = r"v1:[0-9a-f]{32}:[0-9]{1,19}:[0-9]{1,19}:[0-9]{1,19}"
MAPS = ("reports", "tests", "times", "events")

# The card can validate the wire format before merging. Entries are keyed by
# the step/check IDs from the full revision. Only a review may be cleared.
_VERSION = {"type": "string", "pattern": "^" + CURSOR + "$"}
_CHANGES = {
    "cursor": _VERSION, "state": {"enum": ["pending", "running", "blocked", "integrating", "awaiting review",
                                         "complete", "needs_work"]},
    "done": {"type": "integer", "minimum": 0},
    "review": {"type": ["object", "null"]},
    **{name: {"type": "object"} for name in MAPS},
}
_FULL = {**_CHANGES, "kind": {"const": "full"}, "id": {"type": "string"}, "revision": {"type": "integer"},
         "client": {"type": "string"}, "tier": {"type": "string"}, "goal": {"type": "string"},
         "planner": {"type": ["object", "null"]}, "started": {"type": ["number", "null"]},
         "history": {"type": "array"}, "changes": {"type": "object"},
         "steps": {"type": "array"}, "checks": {"type": "array"}}
OUTPUT_SCHEMA = {"type": "object", "oneOf": [
    {"properties": _FULL, "required": list(_FULL), "additionalProperties": False},
    {"properties": {**_CHANGES, "kind": {"const": "delta"}, "base": _VERSION},
     "required": ["kind", "cursor", "base", "state", "done"], "additionalProperties": False},
    {"properties": {"kind": {"const": "unchanged"}, "cursor": _VERSION},
     "required": ["kind", "cursor"], "additionalProperties": False},
]}


def page(embedded=False):
    html = Path(__file__).with_name("plans.html").read_text(encoding="utf-8")
    return html.replace('data-mode="web"', 'data-mode="card"') if embedded else html


class Updates:
    """Small, per-server window for clients at different points in the same plan."""

    def __init__(self):
        self.lock = Lock()
        self.recent = OrderedDict()

    def read(self, db, task_id, owner=None, since=None):
        current = snapshot(db, task_id, owner, since)
        if current["kind"] == "unchanged":
            return current
        with self.lock:
            previous = self.recent.get(since)
            self.recent[current["cursor"]] = current
            if len(self.recent) > 32:
                self.recent.popitem(last=False)
        if not previous or previous["id"] != task_id or previous["revision"] != current["revision"]:
            return current
        # An append changes the plan in place. Send its new shape to every active card.
        if previous["steps"] != current["steps"] or previous["checks"] != current["checks"]:
            return current
        # Within a revision
        # map entries are replaced by ID, never partially merged or deleted.
        change = dict(kind="delta", base=since, cursor=current["cursor"],
                      state=current["state"], done=current["done"])
        for field in MAPS:
            if previous[field].keys() - current[field].keys():
                return current
            if previous[field] != current[field]:
                change[field] = {k: v for k, v in current[field].items() if v != previous[field].get(k)}
        if previous["review"] != current["review"]:
            change["review"] = current["review"]
        return change


def revision_history(db, task_id):
    # Summaries only. The local task export holds the full historical evidence.
    rows = db.execute("""
        SELECT r.*, (SELECT min(created) FROM activity a WHERE a.task_id=r.task_id
                     AND a.revision=r.revision AND a.kind IN ('plan','revise')) started,
               (SELECT result FROM task_reviews v JOIN review_versions g ON g.review_id=v.id
                WHERE v.task_id=r.task_id AND v.revision=r.revision
                AND g.generation=r.generation ORDER BY v.id DESC LIMIT 1) verdict
        FROM revision_archive r WHERE r.task_id=? ORDER BY revision DESC LIMIT 20
    """, (task_id,))
    result = []
    for row in rows:
        plan = json.loads(row["plan"])
        reports = json.loads(row["reports"])
        tests = json.loads(row["tests"])
        result.append(dict(revision=row["revision"], goal=plan["goal"], start=row["started"],
                           end=row["created"], verdict=json.loads(row["verdict"] or "{}").get("verdict"),
                           steps={s["id"]: reports.get(s["id"], {}).get("status", "pending")
                                  for s in plan["steps"]},
                           passed=sum(t["outcome"] == "passed" for t in tests.values()),
                           checks=len(plan.get("test_matrix", []))))
    return result


def snapshot(db, task_id, owner=None, since=None):
    """Read one revision consistently. Never expose chat keys or memory to the browser."""
    with db:
        db.execute("BEGIN")
        # A review can change without incrementing generation. Authorize every
        # poll, including hits, before touching cached data or returning a cursor.
        version = db.execute(
            """SELECT thread,client,revision,generation,
                      (SELECT max(id) FROM task_reviews WHERE task_id=t.id AND revision=t.revision) AS review_id
               FROM tasks t WHERE id=?""", (task_id,)
        ).fetchone()
        if not version or (owner and owner != (version["thread"], version["client"])):
            raise ValueError("Unknown task in this thread")
        cursor = f"v1:{task_id}:{version['revision']}:{version['generation']}:{version['review_id'] or 0}"
        if since is not None:
            if not re.fullmatch(CURSOR, since):
                raise ValueError("Invalid progress cursor")
            if since == cursor:
                return dict(kind="unchanged", cursor=cursor)
        row = db.execute(
            """SELECT t.*, v.results FROM tasks t LEFT JOIN verification v ON v.task_id=t.id
               WHERE t.id=?""", (task_id,)
        ).fetchone()
        plan = json.loads(row["plan"])
        reports = json.loads(row["reports"])
        tests = json.loads(row["results"] or "{}")
        started = None
        times, events = {}, {}
        origins = {step: report.get("retained_from", row["revision"]) for step, report in reports.items()}
        revisions = sorted(set(origins.values()) | {row["revision"]})
        for event in db.execute(
            f"""SELECT revision,kind,created,step_id,detail,agent_name FROM activity
                WHERE task_id=? AND revision IN ({','.join('?' for _ in revisions)}) ORDER BY id""",
            (task_id, *revisions)
        ):
            if event["revision"] != origins.get(event["step_id"], row["revision"]):
                continue
            if event["kind"] in ("plan", "revise"):
                started = event["created"]
            elif event["kind"] == "step":
                events.setdefault(event["step_id"], []).append(
                    dict(status=event["detail"], agent=event["agent_name"], at=event["created"]))
                clock = times.setdefault(event["step_id"], {})
                if event["detail"] == "running":
                    clock.update(start=event["created"], end=None)
                else:
                    clock["end"] = event["created"]
        latest = db.execute(
            """SELECT created,snapshot,evidence,result,generation FROM task_reviews
               LEFT JOIN review_versions ON review_id=id WHERE id=?""", (version["review_id"],)
        ).fetchone() if version["review_id"] else None
        review = None
        if latest and latest["generation"] in (None, row["generation"]):
            review = dict(latest)
            review["result"] = json.loads(review["result"])
        states = [reports.get(step["id"], {}).get("status", "pending") for step in plan["steps"]]
        state = next((s for s in ("blocked", "running", "pending") if s in states), "awaiting review")
        if state == "awaiting review" and (any(t["outcome"] == "running" for t in tests.values())
                or any(c.get("required") == "yes" and tests.get(c["id"], {}).get("outcome") != "passed"
                       for c in plan.get("test_matrix", []))):
            state = "integrating"
        if review:
            state = review["result"]["verdict"]
        return dict(kind="full", cursor=cursor, id=task_id, client=row["client"], tier=row["tier"],
                    changes=plan.get("changes", {}),
                    history=revision_history(db, task_id) if "changes" in plan else [],
                    revision=row["revision"], planner=plan.get("planner"),
                    goal=plan.get("goal", task_id), steps=plan["steps"], checks=plan.get("test_matrix", []),
                    reports=reports, tests=tests, times=times, events=events, started=started, review=review,
                    state=state, done=states.count("done"))


def catalog(db):
    return [dict(id=row["id"], client=row["client"], goal=json.loads(row["plan"]).get("goal", row["id"]))
            for row in db.execute("SELECT id,client,plan FROM tasks ORDER BY rowid DESC")]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # Never log user input.

    def reply(self, code, body="", mime="text/plain", etag=None):
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        if code != 304:
            self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        if etag:
            self.send_header("ETag", etag)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                         "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        host = f"127.0.0.1:{self.server.server_port}"
        if self.headers.get("Host") != host or self.headers.get("Origin", "http://" + host) != "http://" + host:
            return self.reply(403)
        if self.path == "/":
            return self.reply(200, page(), "text/html")
        token = self.server.token
        if token is not None and not hmac.compare_digest(
            self.headers.get("Authorization", "").encode(), ("Bearer " + token).encode()
        ):
            return self.reply(401)
        try:
            url = urlsplit(self.path)
            etag = None
            with closing(sqlite3.connect(self.server.database, uri=True)) as db:
                db.row_factory = sqlite3.Row
                if url.path == "/plans":
                    db.execute("BEGIN")
                    # Only plan creation and revision can change catalog entries.
                    last = db.execute("SELECT max(id) FROM activity WHERE kind IN ('plan','revise')").fetchone()[0]
                    etag = f'"plans-{last or 0}"'
                    if self.headers.get("If-None-Match") == etag:
                        return self.reply(304, etag=etag)
                    data = catalog(db)
                elif url.path == "/task":
                    query = parse_qs(url.query)
                    data = self.server.updates.read(db, query.get("id", [""])[0],
                                                    since=query.get("since", [None])[0])
                else:
                    return self.reply(404)
            self.reply(200, json.dumps(data, separators=(",", ":")), "application/json", etag)
        except ValueError:
            self.reply(404)
        except sqlite3.Error:
            self.reply(503)


def server(path, port=0, token=None):
    http = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    http.database = path.resolve().as_uri() + "?mode=ro"
    http.token = token
    http.updates = Updates()
    return http


def launch(path, args):
    with server(path, args.port, args.token) as http:
        url = f"http://127.0.0.1:{http.server_port}/"
        if args.task:
            url += "#" + quote(args.task)
        print(f"  Deleg8r plans  {url}  (Ctrl+C to stop)", flush=True)
        if not args.no_open:
            webbrowser.open(url)
        http.serve_forever()
