"""Read-only plan snapshots shared by MCP Apps and the local browser."""
import hmac
import json
import sqlite3
import webbrowser
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

URI = "ui://deleg8r/plan.html"
RESOURCE = {"uri": URI, "name": "Deleg8r plan", "mimeType": "text/html;profile=mcp-app"}


def page(embedded=False):
    html = Path(__file__).with_name("plans.html").read_text(encoding="utf-8")
    return html.replace('data-mode="web"', 'data-mode="card"') if embedded else html


def snapshot(db, task_id, owner=None):
    """Read one revision consistently. Never expose chat keys or memory to the browser."""
    with db:
        db.execute("BEGIN")
        row = db.execute(
            """SELECT t.*, v.results FROM tasks t LEFT JOIN verification v ON v.task_id=t.id
               WHERE t.id=?""", (task_id,)
        ).fetchone()
        if not row or (owner and owner != (row["thread"], row["client"])):
            raise ValueError("Unknown task in this thread")
        key = (task_id, row["revision"])
        plan = json.loads(row["plan"])
        reports = json.loads(row["reports"])
        tests = json.loads(row["results"] or "{}")
        started = None
        times, events = {}, {}
        for event in db.execute(
            """SELECT kind,created,step_id,detail,agent_name FROM activity
               WHERE task_id=? AND revision=? ORDER BY id""", key
        ):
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
               LEFT JOIN review_versions ON review_id=id WHERE task_id=? AND revision=?
               ORDER BY id DESC LIMIT 1""", key
        ).fetchone()
        review = None
        if latest and latest["generation"] in (None, row["generation"]):
            review = dict(latest)
            review["result"] = json.loads(review["result"])
        states = [reports.get(step["id"], {}).get("status", "pending") for step in plan["steps"]]
        state = next((s for s in ("blocked", "running", "pending") if s in states), "awaiting review")
        if review:
            state = review["result"]["verdict"]
        return dict(id=task_id, client=row["client"], tier=row["tier"], revision=row["revision"],
                    goal=plan.get("goal", task_id), steps=plan["steps"], checks=plan.get("test_matrix", []),
                    reports=reports, tests=tests, times=times, events=events, started=started, review=review,
                    state=state, done=states.count("done"))


def catalog(db):
    return [dict(id=row["id"], client=row["client"], goal=json.loads(row["plan"]).get("goal", row["id"]))
            for row in db.execute("SELECT id,client,plan FROM tasks ORDER BY rowid DESC")]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # Never log user input.

    def reply(self, code, body="", mime="text/plain"):
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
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
            with closing(sqlite3.connect(self.server.database, uri=True)) as db:
                db.row_factory = sqlite3.Row
                if url.path == "/plans":
                    data = catalog(db)
                elif url.path == "/task":
                    data = snapshot(db, parse_qs(url.query).get("id", [""])[0])
                else:
                    return self.reply(404)
            self.reply(200, json.dumps(data), "application/json")
        except ValueError:
            self.reply(404)
        except sqlite3.Error:
            self.reply(503)


def server(path, port=0, token=None):
    http = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    http.database = path.resolve().as_uri() + "?mode=ro"
    http.token = token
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
