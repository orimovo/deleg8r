"""Local state shared by short-lived hooks and each client's MCP process."""

import contextlib
import fcntl
import hashlib
from datetime import datetime
import json
import os
import re
import sqlite3
import stat
import time
import uuid
from pathlib import Path

if __package__:
    from .models import MAX_STEPS, measured_tokens, valid_worker_model
else:
    from models import MAX_STEPS, measured_tokens, valid_worker_model


SCHEMA = """
CREATE TABLE IF NOT EXISTS notes (
    id INTEGER PRIMARY KEY,
    thread TEXT NOT NULL,
    key TEXT NOT NULL,
    kind TEXT NOT NULL,
    body TEXT NOT NULL,
    updated INTEGER NOT NULL,
    UNIQUE(thread, key)
);
CREATE VIRTUAL TABLE IF NOT EXISTS note_search USING fts5(
    key, body, content='notes', content_rowid='id', tokenize='unicode61'
);
CREATE TRIGGER IF NOT EXISTS notes_insert AFTER INSERT ON notes BEGIN
    INSERT INTO note_search(rowid, key, body) VALUES (new.id, new.key, new.body);
END;
CREATE TRIGGER IF NOT EXISTS notes_update AFTER UPDATE ON notes BEGIN
    INSERT INTO note_search(note_search, rowid, key, body)
        VALUES ('delete', old.id, old.key, old.body);
    INSERT INTO note_search(rowid, key, body) VALUES (new.id, new.key, new.body);
END;
CREATE TABLE IF NOT EXISTS projects (
    client TEXT NOT NULL,
    thread TEXT NOT NULL,
    root TEXT NOT NULL,
    PRIMARY KEY(client,thread)
);
CREATE TABLE IF NOT EXISTS profiles (
    client TEXT NOT NULL,
    root TEXT NOT NULL,
    settings TEXT NOT NULL,
    PRIMARY KEY(client,root)
);
CREATE TABLE IF NOT EXISTS routes (
    fingerprint TEXT PRIMARY KEY,
    complexity TEXT NOT NULL,
    created INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    thread TEXT NOT NULL,
    client TEXT NOT NULL,
    tier TEXT NOT NULL,
    revision INTEGER NOT NULL,
    generation INTEGER NOT NULL,
    plan TEXT NOT NULL,
    reports TEXT NOT NULL
);
-- A chat can switch projects. Never infer a legacy task's root from today's binding.
CREATE TABLE IF NOT EXISTS task_projects (
    task_id TEXT PRIMARY KEY,
    root TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS capture_task_project AFTER INSERT ON tasks BEGIN
    INSERT INTO task_projects SELECT new.id,root FROM projects
    WHERE client=new.client AND thread=new.thread AND root<>'';
END;
CREATE TRIGGER IF NOT EXISTS invalidate_task_project AFTER UPDATE OF reports,revision ON tasks BEGIN
    DELETE FROM task_projects WHERE task_id=new.id AND NOT EXISTS (
        SELECT 1 FROM projects WHERE client=new.client AND thread=new.thread AND root=task_projects.root
    );
END;
CREATE TABLE IF NOT EXISTS verification (
    task_id TEXT PRIMARY KEY,
    results TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS activity (
    id INTEGER PRIMARY KEY,
    created REAL NOT NULL,
    kind TEXT NOT NULL,
    client TEXT NOT NULL,
    detail TEXT NOT NULL,
    task_id TEXT,
    revision INTEGER,
    step_id TEXT,
    agent_name TEXT
);
CREATE TABLE IF NOT EXISTS prompt_activity (
    event_id INTEGER PRIMARY KEY,
    thread TEXT NOT NULL,
    client TEXT NOT NULL,
    turn TEXT NOT NULL,
    task_id TEXT
);
CREATE INDEX IF NOT EXISTS prompt_activity_turn ON prompt_activity(thread,client,turn);
CREATE INDEX IF NOT EXISTS prompt_activity_task ON prompt_activity(task_id);
CREATE TABLE IF NOT EXISTS skipped_triage (
    event_id INTEGER PRIMARY KEY,
    reason TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS tasks_owner ON tasks(thread,client);
CREATE TABLE IF NOT EXISTS model_usage (
    id INTEGER PRIMARY KEY,
    created REAL NOT NULL,
    client TEXT NOT NULL,
    phase TEXT NOT NULL,
    model TEXT NOT NULL,
    thread TEXT NOT NULL,
    turn TEXT,
    task_id TEXT,
    duration_ms INTEGER NOT NULL,
    usage TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS model_usage_task ON model_usage(task_id);
CREATE INDEX IF NOT EXISTS model_usage_turn ON model_usage(thread, client, turn);
CREATE TABLE IF NOT EXISTS revision_archive (
    task_id TEXT NOT NULL, revision INTEGER NOT NULL, created REAL NOT NULL, generation INTEGER NOT NULL,
    plan TEXT NOT NULL, reports TEXT NOT NULL, tests TEXT NOT NULL,
    PRIMARY KEY(task_id,revision)
);
CREATE TABLE IF NOT EXISTS worker_sessions (
    task_id TEXT NOT NULL, revision INTEGER NOT NULL, step_id TEXT NOT NULL,
    models TEXT NOT NULL, duration_ms INTEGER NOT NULL, PRIMARY KEY(task_id,revision,step_id)
);
CREATE TABLE IF NOT EXISTS worker_usage (
    task_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    step_id TEXT NOT NULL,
    agent_name TEXT,
    usage TEXT NOT NULL,
    PRIMARY KEY (task_id,revision,step_id)
);
CREATE TABLE IF NOT EXISTS tool_calls (
    id INTEGER PRIMARY KEY,
    task_id TEXT,
    name TEXT NOT NULL,
    step_id TEXT,
    success INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS tool_calls_task ON tool_calls(task_id);
CREATE TABLE IF NOT EXISTS tool_metrics (
    call_id INTEGER PRIMARY KEY,
    thread TEXT NOT NULL,
    client TEXT NOT NULL,
    created REAL NOT NULL,
    duration_ms INTEGER NOT NULL,
    response_bytes INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS tool_metrics_owner ON tool_metrics(thread,client,created);
CREATE TABLE IF NOT EXISTS unlinked_calls (
    thread TEXT NOT NULL,
    client TEXT NOT NULL,
    name TEXT NOT NULL,
    calls INTEGER NOT NULL,
    PRIMARY KEY(thread,client,name)
);
CREATE TABLE IF NOT EXISTS task_reviews (
    id INTEGER PRIMARY KEY,
    task_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    created REAL NOT NULL,
    snapshot TEXT NOT NULL,
    evidence TEXT NOT NULL,
    result TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS task_reviews_task ON task_reviews(task_id);
CREATE INDEX IF NOT EXISTS activity_revision ON activity(task_id,revision);
CREATE TABLE IF NOT EXISTS review_versions (
    review_id INTEGER PRIMARY KEY,
    generation INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS disabled_threads (
    thread TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS prompt_gates (
    thread TEXT PRIMARY KEY,
    turn TEXT NOT NULL,
    task_id TEXT
);
"""


PROFILE_VERSION = 1
CONFIG_LIMIT = 32768


def lock_project(directory):
    # Concurrent hosts share this directory. Bound the wait for a stalled writer.
    deadline = time.monotonic() + 1
    while True:
        try:
            fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.01)


@contextlib.contextmanager
def project_file(root):
    """Serialize local edits without following a checkout's .deleg8r symlink."""
    path = Path(root) / ".deleg8r"
    path.mkdir(mode=0o755, exist_ok=True)
    directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        lock_project(directory)
        try:
            fd = os.open("config.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        except FileNotFoundError:
            data = {}
        else:
            with os.fdopen(fd, "rb") as source:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise ValueError("Expected a regular project config")
                raw = source.read(CONFIG_LIMIT + 1)
            if len(raw) > CONFIG_LIMIT:
                raise ValueError("Project config too large")
            data = json.loads(raw)
        original = json.dumps(data, sort_keys=True)
        yield data
        if json.dumps(data, sort_keys=True) != original:
            write_project_file(directory, data)
    finally:
        os.close(directory)


def project_sample(path):
    """Bound optional discovery reads and ignore links, devices and unavailable files."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as source:
            if stat.S_ISREG(os.fstat(fd).st_mode):
                return source.read(16384).decode("utf-8", errors="ignore")
    except OSError:
        pass
    return ""


def write_project_file(directory, data):
    raw = (json.dumps(data, indent=2, sort_keys=True) + "\n").encode()
    if len(raw) > CONFIG_LIMIT:
        raise ValueError("Project config too large")
    tmp = f".config-{uuid.uuid4().hex}"
    fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o644, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as target:
            target.write(raw)
        os.replace(tmp, "config.json", src_dir_fd=directory, dst_dir_fd=directory)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp, dir_fd=directory)


def revision_changes(previous, plan, rerun):
    old = {s["id"]: s for s in previous["plan"]["steps"]}
    changes = {key: "retired" for key in old}
    retained = {}
    if rerun - {s["id"] for s in plan["steps"]}:
        raise ValueError("rerun must refer to steps in the revised plan")
    # Plan validation orders dependencies before their consumers.
    for step in plan["steps"]:
        key = step["id"]
        report = previous["reports"].get(key, {})
        if key not in old:
            changes[key] = "added"
        elif (key not in rerun and step == old[key] and report.get("status") == "done"
              and all(dep in retained for dep in step.get("needs", []))):
            changes[key] = "retained"
            retained[key] = dict(report, retained_from=report.get("retained_from", previous["revision"]))
        else:
            changes[key] = "modified" if key in rerun or step != old[key] or report.get("status") == "done" else "pending"
    return changes, retained


def ready_steps(task, parallel, available_slots=MAX_STEPS):
    reports = task["reports"]
    capacity = min(parallel, task["plan"].get("host_capacity", MAX_STEPS))
    running = sum(r["status"] == "running" for r in reports.values())
    slots = min(available_slots, max(0, capacity - running))
    return [
        step["id"] for step in task["plan"]["steps"]
        if step["id"] not in reports and all(
            reports.get(dep, {}).get("status") == "done" for dep in step["needs"]
        )
    ][:slots]


def check_worker_capacity(reports, parallel):
    if sum(report["status"] == "running" for report in reports.values()) >= parallel:
        raise ValueError("Worker limit reached. Wait for a running step.")


def merge_worker_usage(old, usage):
    usage = {**old, **usage}
    if any(usage[key] < old[key] for key in old if key != "tools"):
        raise ValueError("Cumulative token counts cannot decrease")
    if "input_tokens" in usage and usage.get("cached_input_tokens", 0) > usage["input_tokens"]:
        raise ValueError("Cached tokens cannot exceed input tokens")
    tools = {item["name"]: item["calls"] for item in usage.get("tools", [])}
    if len(tools) != len(usage.get("tools", [])) or any(
        tools.get(item["name"], -1) < item["calls"] for item in old.get("tools", [])
    ):
        raise ValueError("Supply unique cumulative tool counts without decreases")
    return usage


def transcript_candidates(client, thread, windows):
    """Only open local native worker logs belonging to this parent session."""
    if client == "codex":
        root = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"
        days = {time.strftime("%Y/%m/%d", time.gmtime(start - offset))
                for start, end in windows for offset in (0, 300)}
        paths = (p for day in days for p in (root / day).glob("rollout-*.jsonl"))
    elif client == "claude":
        root = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"
        paths = root.glob("*/*/subagents/agent-*.jsonl")
    else:
        return
    for path in paths:
        with contextlib.suppress(OSError, ValueError, TypeError, AttributeError, KeyError):
            if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(root.resolve()):
                continue
            if client == "claude":
                parent = path.parent.parent.name
                names = [path.stem.removeprefix("agent-")]
                session = names[0]
            else:
                with path.open("rb") as stream:
                    first = json.loads(stream.readline(1024 * 1024))
                if first.get("type") != "session_meta":
                    continue
                meta = first["payload"]
                source = meta.get("source")
                spawn = source.get("subagent", {}).get("thread_spawn", {}) if isinstance(source, dict) else {}
                parent = meta.get("parent_thread_id") or spawn.get("parent_thread_id")
                names = [meta.get(k) or spawn.get(k) for k in ("agent_path", "agent_nickname")]
                session = meta["id"]
            if isinstance(parent, str) and parent and session and hashlib.sha256(f"{client}\0{parent}".encode()).hexdigest()[:32] == thread:
                yield path, names, parent, session


def runtime_label(payload):
    model, effort = payload.get("model"), payload.get("effort")
    if not valid_worker_model(model, id_only=True):
        return None
    if isinstance(effort, str) and re.fullmatch("[a-z]{1,16}", effort):
        label = f"{model} ({effort})"
        if valid_worker_model(label):
            return label
    return model


def codex_runtime(thread, turn):
    """Match the coordinator by hashed session ID and exact turn, including resumed chats."""
    if not turn or os.environ.get("DELEG8R_TRANSCRIPTS") == "0":
        return None
    root = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"
    for path in root.glob("*/*/*/rollout-*.jsonl"):
        session = path.stem[-36:]
        if hashlib.sha256(f"codex\0{session}".encode()).hexdigest()[:32] != thread:
            continue
        with contextlib.suppress(OSError, ValueError, AttributeError, TypeError):
            if path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
                continue
            with path.open("rb") as stream:
                first = json.loads(stream.readline(1024 * 1024))
                if first.get("type") != "session_meta" or first.get("payload", {}).get("id") != session:
                    continue
                for line in stream:
                    if b'"turn_context"' not in line:
                        continue
                    event = json.loads(line)
                    payload = event.get("payload", {})
                    if event.get("type") == "turn_context" and payload.get("turn_id") == turn:
                        return runtime_label(payload)
    return None


def codex_worker_runtime(thread, name, started):
    """Use only an unambiguous new child of this thread, never its parent's model."""
    if not name or os.environ.get("DELEG8R_TRANSCRIPTS") == "0" or not re.fullmatch("[0-9a-f]{32}", thread):
        return None
    hits = []
    for path, names, _, session in transcript_candidates("codex", thread, [(started, started)]):
        if name not in (*names, session):
            continue
        with contextlib.suppress(OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
            with path.open("rb") as stream:
                first = json.loads(stream.readline(1024 * 1024))
                created = datetime.fromisoformat(first["timestamp"].replace("Z", "+00:00")).timestamp()
                if not started - 300 <= created <= started + 5:
                    continue
                for line in stream:
                    if b'"turn_context"' in line:
                        event = json.loads(line)
                        if event.get("type") == "turn_context":
                            hits.append(runtime_label(event["payload"]))
                            break
    return hits[0] if len(hits) == 1 else None


def transcript_measurement(client, path, parent, session):
    # Codex emits cumulative counters. Claude can stream the same message ID repeatedly.
    messages, models = {}, set()
    first = last = None
    with path.open("rb") as stream:
        for line in stream:
            if not line.strip():
                continue
            event = json.loads(line)
            if event.get("timestamp"):
                stamp = datetime.fromisoformat(event["timestamp"].replace("Z", "+00:00")).timestamp()
                if first is None:
                    first = stamp
                last = stamp
            if client == "codex":
                payload = event.get("payload", {})
                if event.get("type") == "turn_context":
                    models.add(runtime_label(payload))
                if event.get("type") == "event_msg" and payload.get("type") == "token_count":
                    counts = (payload.get("info") or {}).get("total_token_usage")
                    if counts:
                        messages[session] = measured_tokens(client, counts)
            elif event.get("type") == "assistant":
                if event.get("sessionId") != parent or event.get("agentId") != session:
                    return
                message = event["message"]
                if message.get("usage"):
                    models.add(message.get("model"))
                    messages[message["id"]] = measured_tokens(client, message["usage"])
    if not messages or first is None or last < first:
        return
    keys = set.intersection(*(set(m) for m in messages.values()))
    totals = {key: sum(m[key] for m in messages.values()) for key in keys
              if key in ("input_tokens", "output_tokens", "cached_input_tokens")}
    if {"input_tokens", "output_tokens"} <= totals.keys():
        return first, last, totals, sorted(m for m in models if valid_worker_model(m))


class Store:
    def __init__(self, path):
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = sqlite3.connect(path, timeout=4)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def remember(self, thread, key, kind, text):
        with self.db:
            self.db.execute(
                """INSERT INTO notes(thread,key,kind,body,updated) VALUES (?,?,?,?,?)
                   ON CONFLICT(thread,key) DO UPDATE SET
                   kind=excluded.kind, body=excluded.body, updated=excluded.updated""",
                (thread, key, kind, text, time.time_ns()),
            )
        return {"key": key, "saved": True}

    def recall(self, thread, query, limit):
        output = "n.key, n.kind, n.body AS text"
        tokens = list(dict.fromkeys(re.findall(r"[^\W_]+", query)))[:12]
        if tokens:
            expression = " OR ".join(f'"{term}"' for term in tokens)
            rows = self.db.execute(
                f"""SELECT {output} FROM note_search JOIN notes n ON n.id=note_search.rowid
                    WHERE note_search MATCH ? AND n.thread=?
                    ORDER BY bm25(note_search, 2.0, 1.0), n.updated DESC LIMIT ?""",
                (expression, thread, limit),
            )
        elif query.strip():
            return []
        else:
            rows = self.db.execute(
                f"SELECT {output} FROM notes n WHERE n.thread=? ORDER BY n.updated DESC LIMIT ?",
                (thread, limit),
            )
        return [dict(row) for row in rows]

    def prior_evidence(self, task, query):
        """Rank completed reports by distinct keyword hits, preferring recent tasks on ties."""
        terms = set(re.findall(r"[^\W_]+", query.casefold())[:12])
        if not terms:
            return []
        rows = self.db.execute(
            """SELECT t.id,t.revision,t.reports FROM tasks t
               JOIN projects p USING(thread,client)
               JOIN task_projects source ON source.task_id=t.id AND source.root=p.root
               JOIN task_projects target ON target.task_id=? AND target.root=p.root
               WHERE t.thread=? AND t.client=? AND t.id<>target.task_id AND t.reports<>'{}'
               ORDER BY t.rowid DESC LIMIT 64""",
            (task["id"], task["thread"], task["client"]),
        )
        matches = []
        for row in rows:
            for step, report in json.loads(row["reports"]).items():
                if report["status"] != "done":
                    continue
                text = report["evidence"]
                hits = [word for word in re.finditer(r"[^\W_]+", text) if word[0].casefold() in terms]
                if not hits:
                    continue
                focus = max(hits[0].start() - 60, hits[0].end() - 240)
                start = max(0, min(focus, len(text) - 240))
                score = len({word[0].casefold() for word in hits})
                matches.append((score, {
                    "task_id": row["id"], "revision": row["revision"], "step_id": step,
                    "evidence": text[start:start + 240],
                }))
        matches.sort(key=lambda item: item[0], reverse=True)
        return [item for _, item in matches[:2]]

    def upgrade_clients(self, client=None):
        """Upgrade existing overrides, initializing only a client actually in use."""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if client:
                self.db.execute("INSERT OR IGNORE INTO profiles VALUES (?, '', ?)",
                                (client, json.dumps({"version": PROFILE_VERSION})))
            rows = self.db.execute("SELECT client,settings FROM profiles WHERE root=''").fetchall()
            for name, raw in rows:
                settings = json.loads(raw)
                if settings.get("version", 0) < PROFILE_VERSION:
                    settings["version"] = PROFILE_VERSION
                    self.db.execute("UPDATE profiles SET settings=? WHERE client=? AND root=''",
                                    (json.dumps(settings), name))

    def chat_index(self):
        """Group activity by owner without reading prompts, task plans or memory."""
        return [dict(row) for row in self.db.execute(
            """WITH events AS (
                 SELECT client,thread,NULL stamp,0 prompt,0 task FROM projects
                 UNION ALL SELECT p.client,p.thread,a.created,1,0
                     FROM prompt_activity p JOIN activity a ON a.id=p.event_id
                 UNION ALL SELECT client,thread,NULL,0,1 FROM tasks
                 UNION ALL SELECT t.client,t.thread,a.created,0,0
                     FROM activity a JOIN tasks t ON t.id=a.task_id
                 UNION ALL SELECT client,thread,created,0,0 FROM model_usage
                 UNION ALL SELECT client,thread,created,0,0 FROM tool_metrics
                 UNION ALL SELECT t.client,t.thread,r.created,0,0
                     FROM task_reviews r JOIN tasks t ON t.id=r.task_id
               )
               SELECT client,thread,coalesce(root,'') root,max(stamp) updated,
                      sum(prompt) prompts,sum(task) tasks
               FROM events LEFT JOIN projects USING(client,thread)
               GROUP BY client,thread ORDER BY updated DESC,client,thread"""
        )]

    def bind_project(self, client, thread, root):
        with self.db:
            self.db.execute(
                """INSERT INTO projects VALUES (?,?,?) ON CONFLICT(client,thread)
                   DO UPDATE SET root=excluded.root WHERE root<>excluded.root""",
                (client, thread, root),
            )

    def profiles(self, client, thread):
        row = self.db.execute("SELECT root FROM projects WHERE client=? AND thread=?",
                              (client, thread)).fetchone()
        root = row[0] if row else ""
        settings = {key: json.loads(data) for key, data in self.db.execute(
            "SELECT root,settings FROM profiles WHERE client=? AND root IN ('',?)", (client, root)
        )}
        return root, settings.get(""), settings.get(root) if root else None

    def save_profile(self, client, root, settings):
        with self.db:
            if settings is None:
                self.db.execute("DELETE FROM profiles WHERE client=? AND root=?", (client, root))
            else:
                self.db.execute("INSERT OR REPLACE INTO profiles VALUES (?,?,?)",
                                (client, root, json.dumps(settings)))

    def cached_route(self, fingerprint):
        entry = self.db.execute(
            "SELECT complexity FROM routes WHERE fingerprint=? AND created>?",
            (fingerprint, int(time.time()) - 3600),
        ).fetchone()
        if not entry:
            return None
        cached = entry["complexity"]
        return json.loads(cached) if cached.startswith("{") else None

    def cache_route(self, fingerprint, complexity):
        now = int(time.time())
        with self.db:
            self.db.execute("DELETE FROM routes WHERE created<=?", (now - 3600,))
            self.db.execute("INSERT OR REPLACE INTO routes VALUES (?,?,?)", (fingerprint, json.dumps(complexity), now))

    def record_activity(self, kind, client, detail, *, task_id=None, revision=None, step_id=None, agent_name=None):
        return self.db.execute(
            """INSERT INTO activity (created,kind,client,detail,task_id,revision,step_id,agent_name)
               VALUES (?,?,?,?,?,?,?,?)""",
            (time.time(), kind, client, detail, task_id, revision, step_id, agent_name),
        ).lastrowid

    def collect_worker_usage(self, thread, client, task_id=None):
        """Match a unique worker session to a completed assignment, never to a host step."""
        if not re.fullmatch("[0-9a-f]{32}", thread) or os.environ.get("DELEG8R_TRANSCRIPTS") == "0":
            return
        pending = {}
        for row in self.db.execute("""
            SELECT a.task_id,a.revision,a.step_id,a.agent_name,
                   min(CASE WHEN a.detail='running' THEN a.created END) start,
                   max(CASE WHEN a.detail='done' THEN a.created END) end, w.usage
            FROM activity a JOIN tasks t ON t.id=a.task_id
            LEFT JOIN worker_usage w ON w.task_id=a.task_id AND w.revision=a.revision AND w.step_id=a.step_id
            WHERE t.thread=? AND t.client=? AND a.kind='step' AND a.agent_name IS NOT NULL
            AND a.agent_name NOT IN ('Local Codex','Local Claude')
            GROUP BY a.task_id,a.revision,a.step_id,a.agent_name
            HAVING start IS NOT NULL AND end IS NOT NULL
        """, (thread, client)):
            pending[tuple(row[:3])] = row
        targets = {k for k, r in pending.items() if (not task_id or k[0] == task_id)
                   and not {"input_tokens", "output_tokens"} <= json.loads(r["usage"] or "{}").keys()}
        if not targets:
            return
        matches = {}
        windows = [(pending[k]["start"], pending[k]["end"]) for k in targets]
        for path, names, parent, session in transcript_candidates(client, thread, windows):
            possible = [k for k, row in pending.items() if row["agent_name"] in names]
            if not targets.intersection(possible):
                continue
            try:
                result = transcript_measurement(client, path, parent, session)
                if not result:
                    continue
                first, last, usage, models = result
                keys = [k for k in possible if pending[k]["start"] - 300 <= first <= pending[k]["end"]
                        and pending[k]["start"] - 30 <= last <= pending[k]["end"] + 60]
                if len(keys) == 1 and keys[0] in targets:
                    matches.setdefault(keys[0], []).append((usage, models, round(1000 * (last - first))))
            except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
                continue
        for key, hits in matches.items():
            if len(hits) != 1:
                continue
            usage, models, duration_ms = hits[0]
            row = pending[key]
            old = json.loads(row["usage"] or "{}")
            try:
                merged = merge_worker_usage(old, {**old, **usage})
            except ValueError:
                continue
            updated = self.db.execute("""
                INSERT INTO worker_usage VALUES (?,?,?,?,?)
                ON CONFLICT(task_id,revision,step_id) DO UPDATE SET usage=excluded.usage
                WHERE worker_usage.usage IS ?
            """, (*key, row["agent_name"], json.dumps(merged), row["usage"]))
            if not updated.rowcount:
                continue
            self.db.execute("INSERT OR IGNORE INTO worker_sessions VALUES (?,?,?,?,?)",
                            (*key, json.dumps(models), duration_ms))

    def usage_summary(self, thread, client, task_id=None):
        if not self.db.in_transaction:
            with self.db:
                self.collect_worker_usage(thread, client, task_id)
        scope = (thread, client)
        clause = " AND task_id=?" if task_id else ""
        params = (*scope, task_id) if task_id else scope
        phases = {}
        totals = {}

        def add(group, usage, *extra):
            for target in (group, totals, *extra):
                target["records"] = target.get("records", 0) + 1
                if not {"input_tokens", "output_tokens"} <= usage.keys():
                    target["incomplete"] = target.get("incomplete", 0) + 1
                for key in ("input_tokens", "output_tokens", "cached_input_tokens"):
                    if key in usage:
                        target[key] = target.get(key, 0) + usage[key]
                target["known_tokens"] = target.get("input_tokens", 0) + target.get("output_tokens", 0)

        coordination = {}
        for row in self.db.execute(
            "SELECT phase,usage FROM model_usage WHERE thread=? AND client=?" + clause, params
        ):
            usage = json.loads(row["usage"])
            add(phases.setdefault(row["phase"], {}), usage, coordination)
        workers = {}
        worker_tools = 0
        by_agent = {}
        complete_steps = 0
        for row in self.db.execute(
            """SELECT agent_name,usage FROM worker_usage JOIN tasks ON tasks.id=task_id
               WHERE thread=? AND client=?""" + clause, params
        ):
            usage = json.loads(row["usage"])
            add(workers, usage, by_agent.setdefault(row["agent_name"] or "(unreported)", {}))
            complete_steps += {"input_tokens", "output_tokens"} <= usage.keys()
            worker_tools += sum(tool["calls"] for tool in usage.get("tools", []))
        steps = self.db.execute(
            """SELECT count(*) FROM (SELECT DISTINCT task_id,activity.revision,step_id FROM activity
               JOIN tasks ON tasks.id=task_id WHERE tasks.thread=? AND tasks.client=?
               AND kind='step'""" + clause + ")", params
        ).fetchone()[0]
        skipped = dict(self.db.execute(
            """SELECT reason,count(*) FROM skipped_triage JOIN prompt_activity USING(event_id)
               WHERE thread=? AND client=?""" + clause + " GROUP BY reason", params
        ))
        calls = dict(self.db.execute(
            """SELECT name,count(*) FROM tool_calls JOIN tasks ON tasks.id=task_id
               WHERE thread=? AND client=?""" + clause + " GROUP BY name", params
        ))
        if not task_id:
            for name, count in self.db.execute(
                "SELECT name,calls FROM unlinked_calls WHERE thread=? AND client=?", scope
            ):
                calls[name] = calls.get(name, 0) + count

        # A cached task may have no triage call of its own. Use the same thread baseline.
        samples = []
        for row in self.db.execute(
            "SELECT usage FROM model_usage WHERE thread=? AND client=? AND phase='triage'", scope
        ):
            usage = json.loads(row[0])
            if {"input_tokens", "output_tokens"} <= usage.keys():
                samples.append(usage["input_tokens"] + usage["output_tokens"])
        saved = 0
        if skipped:
            saved = round(sum(samples) * sum(skipped.values()) / len(samples)) if samples else None
        sessions = [dict(task_id=r[0], revision=r[1], step_id=r[2], models=json.loads(r[3]), duration_ms=r[4])
                    for r in self.db.execute("SELECT s.* FROM worker_sessions s JOIN tasks ON tasks.id=s.task_id "
                                             "WHERE thread=? AND client=?" + clause, params)]
        comparisons = {}
        if task_id:
            for event in self.db.execute("""
                SELECT a.revision,min(a.created) started,max(a.created) ended,
                       count(DISTINCT CASE WHEN a.kind='step' AND a.detail='done' THEN a.step_id END) finished
                FROM activity a JOIN tasks t ON t.id=a.task_id
                WHERE a.task_id=? AND t.thread=? AND t.client=? GROUP BY a.revision ORDER BY a.revision
            """, (task_id, thread, client)):
                comparisons[str(event["revision"])] = dict(
                    seconds_to_last_event=round(event["ended"] - event["started"], 3),
                    signed_off=event["finished"], measured_steps=0, known_worker_tokens=0, cached_input_tokens=0)
            for row in self.db.execute("SELECT revision,usage FROM worker_usage WHERE task_id=?", (task_id,)):
                target = comparisons.get(str(row["revision"]))
                if target is None:
                    continue
                measured = json.loads(row["usage"])
                target["measured_steps"] += {"input_tokens", "output_tokens"} <= measured.keys()
                target["known_worker_tokens"] += measured.get("input_tokens", 0) + measured.get("output_tokens", 0)
                target["cached_input_tokens"] += measured.get("cached_input_tokens", 0)
        return {"revision_comparison": comparisons, "worker_sessions": sessions, "phases": phases, "workers": workers, "totals": totals,
                "coordination": coordination, "by_agent": by_agent,
                "step_tokens": {"reported": steps, "complete": complete_steps,
                                "missing_or_partial": max(0, steps - complete_steps)},
                "steps_without_usage": max(0, steps - workers.get("records", 0)),
                "worker_tool_calls": worker_tools, "mcp_calls": calls,
                "skipped_triage": skipped, "triage_samples": len(samples),
                "estimated_tokens_saved": saved}

    def model_budget(self, thread, client, limits):
        remaining = {}
        if "model_calls" in limits or "model_tokens" in limits:
            calls = tokens = 0
            unknown = False
            for row in self.db.execute(
                "SELECT usage FROM model_usage WHERE thread=? AND client=?", (thread, client)
            ):
                usage = json.loads(row[0])
                calls += 1
                unknown |= not {"input_tokens", "output_tokens"} <= usage.keys()
                tokens += usage.get("input_tokens", 0) + usage.get("output_tokens", 0)
            if "model_calls" in limits:
                remaining["model_calls"] = max(0, limits["model_calls"] - calls)
            if "model_tokens" in limits:
                remaining["model_tokens"] = None if unknown else max(0, limits["model_tokens"] - tokens)
        return remaining

    def reserve_model(self, thread, client, limits, phase, turn, task_id):
        # Serialize admission across hook and server without locking during inference.
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            remaining = self.model_budget(thread, client, limits)
            if not all(remaining.values()):
                raise ValueError("Thread model budget exhausted or usage unknown. Continue locally.")
            return self.record_model_usage(client, phase, "", thread, turn, task_id, 0, {})

    def finish_model(self, row, model, duration, usage):
        with self.db:
            self.db.execute("UPDATE model_usage SET model=?,duration_ms=?,usage=? WHERE id=?",
                            (model, duration, json.dumps(usage), row))

    def record_model_usage(self, client, phase, model, thread, turn, task_id, duration_ms, usage):
        with self.db:
            return self.db.execute(
                """INSERT INTO model_usage (created,client,phase,model,thread,turn,task_id,duration_ms,usage)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (time.time(), client, phase, model, thread, turn, task_id, duration_ms, json.dumps(usage)),
            ).lastrowid

    def link_prompt(self, thread, client, turn, task_id, model_call):
        if model_call is not None:
            self.db.execute("UPDATE model_usage SET task_id=? WHERE id=?", (task_id, model_call))
        if turn:
            self.db.execute(
                "UPDATE prompt_activity SET task_id=? WHERE thread=? AND client=? AND turn=? AND task_id IS NULL",
                (task_id, thread, client, turn),
            )
            self.db.execute(
                """UPDATE model_usage SET task_id=?
                   WHERE thread=? AND client=? AND turn=? AND phase='triage' AND task_id IS NULL""",
                (task_id, thread, client, turn),
            )

    def record_tool_call(self, name, task_id, success, thread, client, step_id=None, *, metrics=None):
        with self.db:
            call = self.db.execute(
                """INSERT INTO tool_calls (name,task_id,step_id,success)
                   VALUES (?, (SELECT id FROM tasks WHERE id=? AND thread=? AND client=?), ?, ?)""",
                (name, task_id, thread, client, step_id, success),
            )

            if thread and metrics is not None:
                self.db.execute("INSERT INTO tool_metrics VALUES (?,?,?,?,?,?)",
                                (call.lastrowid, thread, client, time.time(), *metrics))
            if thread and (not task_id or not self.db.execute(
                "SELECT task_id FROM tool_calls WHERE id=?", (call.lastrowid,)
            ).fetchone()[0]):
                self.db.execute(
                    """INSERT INTO unlinked_calls VALUES (?,?,?,1)
                       ON CONFLICT(thread,client,name) DO UPDATE SET calls=calls+1""",
                    (thread, client, name),
                )

    def save_review(self, task, snapshot, evidence, result):
        with self.db:
            review = self.db.execute(
                """INSERT INTO task_reviews (task_id,revision,created,snapshot,evidence,result)
                   SELECT id,revision,?,?,?,? FROM tasks WHERE id=? AND generation=?""",
                (time.time(), snapshot, evidence, json.dumps(result), task["id"], task["generation"]),
            )
            if not review.rowcount:
                raise ValueError("Progress changed during review. Fetch status and retry.")
            self.db.execute("INSERT INTO review_versions VALUES (?,?)", (review.lastrowid, task["generation"]))
        return result

    def export_task(self, task_id):
        with self.db:
            owner = self.db.execute("SELECT thread,client FROM tasks WHERE id=?", (task_id,)).fetchone()
            if owner:
                self.collect_worker_usage(*owner, task_id)
        with self.db:
            self.db.execute("BEGIN")
            owner = self.db.execute("SELECT thread,client FROM tasks WHERE id=?", (task_id,)).fetchone()
            if owner is None:
                raise ValueError("Unknown task ID")
            task = self.get_task(owner["thread"], owner["client"], task_id)
            reviews = [dict(row) for row in self.db.execute(
                "SELECT revision,created,snapshot,evidence,result FROM task_reviews WHERE task_id=? ORDER BY id",
                (task_id,),
            )]
            for review in reviews:
                review["result"] = json.loads(review["result"])
            calls = [dict(row) for row in self.db.execute(
                """SELECT name,count(*) AS calls,sum(1-success) AS errors
                   FROM tool_calls WHERE task_id=? GROUP BY name ORDER BY name""", (task_id,),
            )]
            usage = [dict(row) for row in self.db.execute(
                """SELECT created,client,phase,model,duration_ms,usage FROM model_usage
                   WHERE task_id=? ORDER BY id""", (task_id,),
            )]
            workers = [dict(row) for row in self.db.execute(
                """SELECT revision,step_id,agent_name,usage FROM worker_usage
                   WHERE task_id=? ORDER BY revision,step_id""", (task_id,),
            )]
            for record in (*usage, *workers):
                record["usage"] = json.loads(record["usage"])
            history = [dict(revision=r["revision"], ended=r["created"],
                            **{k: json.loads(r[k]) for k in ("plan", "reports", "tests")})
                       for r in self.db.execute("SELECT * FROM revision_archive WHERE task_id=? ORDER BY revision",
                                                (task_id,))]
            return {"history": history, "task_id": task_id, "client": task["client"], "tier": task["tier"],
                    "revision": task["revision"], "plan": task["plan"], "reports": task["reports"],
                    "tests": task["tests"], "reviews": reviews, "model_calls": usage, "tool_calls": calls,
                    "worker_usage": workers,
                    "usage_summary": self.usage_summary(task["thread"], task["client"], task_id)}

    def task_for_prompt(self, event_id):
        row = self.db.execute("SELECT task_id FROM prompt_activity WHERE event_id=?", (event_id,)).fetchone()
        return row["task_id"] if row else None

    def chat_timeline(self, thread, limit=300):
        return self.db.execute(
            """WITH owned AS (SELECT id,client FROM tasks WHERE thread=?)
               SELECT 'a' || activity.id AS key, activity.created, activity.client, activity.kind,
                      activity.detail, coalesce(activity.task_id,prompt_activity.task_id) AS task_id,
                      prompt_activity.event_id AS prompt_id, activity.step_id, activity.agent_name
               FROM activity LEFT JOIN prompt_activity ON prompt_activity.event_id=activity.id
               WHERE prompt_activity.thread=? OR activity.task_id IN (SELECT id FROM owned)
               UNION ALL
               SELECT 'r' || task_reviews.id, task_reviews.created, owned.client, 'review',
                      json_extract(result,'$.verdict'), task_reviews.task_id, NULL, NULL, NULL
               FROM task_reviews JOIN owned ON owned.id=task_reviews.task_id
               ORDER BY created DESC, key DESC LIMIT ?""",
            (thread, thread, limit),
        ).fetchall()

    def graph_activity(self, task_id):
        with self.db:
            self.db.execute("BEGIN")
            task = self.db.execute(
                """SELECT revision,plan,reports,(
                     SELECT result FROM task_reviews
                     WHERE task_id=tasks.id AND revision=tasks.revision ORDER BY id DESC LIMIT 1
                   ) AS review FROM tasks WHERE id=?""", (task_id,),
            ).fetchone()
            if task is None:
                raise ValueError("Unknown task ID")
            prompts = [row["detail"] for row in self.db.execute(
                """SELECT detail FROM prompt_activity JOIN activity ON activity.id=event_id
                   WHERE prompt_activity.task_id=? ORDER BY event_id""", (task_id,),
            )]
            calls = self.db.execute(
                """SELECT step_id,name,count(*) AS calls,sum(success) AS successes
                   FROM tool_calls WHERE task_id=? GROUP BY step_id,name ORDER BY step_id,name""", (task_id,),
            ).fetchall()
        return task, prompts, calls

    def is_enabled(self, thread):
        return self.db.execute("SELECT 1 FROM disabled_threads WHERE thread=?", (thread,)).fetchone() is None

    def set_enabled(self, thread, enabled):
        with self.db:
            if enabled:
                self.db.execute("DELETE FROM disabled_threads WHERE thread=?", (thread,))
            else:
                self.db.execute("INSERT OR IGNORE INTO disabled_threads VALUES (?)", (thread,))
                self.db.execute("DELETE FROM prompt_gates WHERE thread=?", (thread,))

    def set_prompt_gate(self, thread, turn, required, *, client, route, skipped=None):
        with self.db:
            if required:
                self.db.execute(
                    # A slower classifier can finish after this chat was switched off.
                    """INSERT OR IGNORE INTO prompt_gates SELECT ?,?,NULL
                       WHERE NOT EXISTS (SELECT 1 FROM disabled_threads WHERE thread=?)""",
                    (thread, turn, thread),
                )
                self.db.execute(
                    "UPDATE prompt_gates SET turn=?,task_id=NULL WHERE thread=? AND turn<>?",
                    (turn, thread, turn),
                )
            else:
                self.db.execute("DELETE FROM prompt_gates WHERE thread=?", (thread,))
            event_id = self.record_activity("route", client, route)
            self.db.execute("INSERT INTO prompt_activity VALUES (?,?,?,?,NULL)", (event_id, thread, client, turn))
            if skipped:
                self.db.execute("INSERT INTO skipped_triage VALUES (?,?)", (event_id, skipped))

    def release_budget_gate(self, thread, turn):
        with self.db:
            self.db.execute("DELETE FROM prompt_gates WHERE thread=? AND turn=? AND task_id IS NULL",
                            (thread, turn))

    def bind_prompt_task(self, thread, turn, task_id):
        if turn:
            self.db.execute(
                "UPDATE prompt_gates SET task_id=? WHERE thread=? AND turn=?",
                (task_id, thread, turn),
            )

    def dispatch_requires_plan(self, thread):
        # A worker must launch before its running report can be recorded.
        return self.db.execute(
            "SELECT 1 FROM prompt_gates WHERE thread=? AND task_id IS NULL", (thread,)
        ).fetchone() is not None

    def edit_requires_plan(self, thread, turn):
        row = self.db.execute(
            """SELECT g.turn, t.plan, t.reports FROM prompt_gates g
               LEFT JOIN tasks t ON t.id=g.task_id AND t.thread=g.thread WHERE g.thread=?""", (thread,),
        ).fetchone()
        if row is None or (turn is not None and row["turn"] != turn):
            return False
        if row["plan"] is None:
            return True
        return bool(json.loads(row["plan"]).get("requires_dispatch") and not json.loads(row["reports"]))

    def get_task(self, thread, client, task_id):
        row = self.db.execute(
            """SELECT tasks.*,COALESCE(verification.results,'{}') AS tests
               FROM tasks LEFT JOIN verification ON verification.task_id=tasks.id
               WHERE thread=? AND client=? AND id=?""", (thread, client, task_id),
        ).fetchone()
        if row is None:
            raise ValueError("Unknown task in this thread")
        result = dict(row)
        for key in ("plan", "reports", "tests"):
            result[key] = json.loads(result[key])
        return result

    def create_task(self, thread, client, tier, plan, turn=None, model_call=None):
        task_id = uuid.uuid4().hex
        with self.db:
            self.db.execute(
                "INSERT INTO tasks VALUES (?,?,?,?,?,?,?,?)",
                (task_id, thread, client, tier, 1, 1, json.dumps(plan), "{}"),
            )
            self.bind_prompt_task(thread, turn, task_id)
            self.link_prompt(thread, client, turn, task_id, model_call)
            self.record_activity("plan", client, tier, task_id=task_id, revision=1)
        return self.get_task(thread, client, task_id)

    def reuse_plan(self, previous, turn, capacity=None):
        thread, client, task_id = previous["thread"], previous["client"], previous["id"]
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            task = self.get_task(thread, client, task_id)
            if task["generation"] != previous["generation"]:
                raise ValueError("Progress changed during replanning. Fetch status and retry.")
            if capacity is not None and capacity != task["plan"].get("host_capacity"):
                task["plan"]["host_capacity"] = capacity
                self.db.execute("UPDATE tasks SET plan=?,generation=generation+1 WHERE id=?",
                                (json.dumps(task["plan"]), task_id))
                task["generation"] += 1
            self.bind_prompt_task(thread, turn, task_id)
            self.link_prompt(thread, client, turn, task_id, None)
            return task

    def append_work(self, previous, plan, turn):
        with self.db:
            changed = self.db.execute(
                "UPDATE tasks SET plan=?,generation=generation+1 WHERE id=? AND revision=? AND generation=?",
                (json.dumps(plan), previous["id"], previous["revision"], previous["generation"]))
            if not changed.rowcount:
                raise ValueError("Progress changed while appending. Fetch status and retry.")
            self.bind_prompt_task(previous["thread"], turn, previous["id"])
            self.link_prompt(previous["thread"], previous["client"], turn, previous["id"], None)
            self.record_activity("append", previous["client"], "added", task_id=previous["id"],
                                 revision=previous["revision"])
        return self.get_task(previous["thread"], previous["client"], previous["id"])

    def revise(self, previous, tier, plan, turn=None, model_call=None, rerun=()):
        changes, reports = revision_changes(previous, plan, set(rerun))
        plan = dict(plan, changes=changes)
        with self.db:
            changed = self.db.execute(
                """UPDATE tasks SET tier=?,revision=revision+1,generation=generation+1,plan=?,reports=?
                   WHERE id=? AND generation=?""",
                (tier, json.dumps(plan), json.dumps(reports), previous["id"], previous["generation"]),
            ).rowcount
            if not changed:
                raise ValueError("Progress changed during replanning. Fetch status and retry.")
            self.db.execute("INSERT INTO revision_archive VALUES (?,?,?,?,?,?,?)",
                            (previous["id"], previous["revision"], time.time(), previous["generation"],
                             json.dumps(previous["plan"]), json.dumps(previous["reports"]),
                             json.dumps(previous["tests"])))
            old_rows = {row["id"]: row for row in previous["plan"].get("test_matrix", [])}
            retained = {
                row["id"]: previous["tests"][row["id"]] for row in plan["test_matrix"]
                if row == old_rows.get(row["id"]) and row["id"] in previous["tests"]
                and previous["tests"][row["id"]]["outcome"] != "running"
            }
            self.save_tests(previous["id"], retained)
            self.bind_prompt_task(previous["thread"], turn, previous["id"])
            self.link_prompt(previous["thread"], previous["client"], turn, previous["id"], model_call)
            self.record_activity("revise", previous["client"], tier,
                                 task_id=previous["id"], revision=previous["revision"] + 1)
        return self.get_task(previous["thread"], previous["client"], previous["id"])

    def save_tests(self, task_id, results):
        self.db.execute("INSERT OR REPLACE INTO verification VALUES (?,?)", (task_id, json.dumps(results)))

    def merge_tests(self, task, tests):
        ids = {row["id"] for row in task["plan"].get("test_matrix", [])}
        seen = set()
        merged = task["tests"].copy()
        for result in tests:
            checks = set(result["check_ids"])
            if checks - ids or checks & seen or len(checks) != len(result["check_ids"]):
                raise ValueError("Test results must refer to distinct matrix row IDs")
            seen.update(checks)
            record = {key: value for key, value in result.items() if key != "check_ids"}
            for check in checks:
                merged[check] = record
        return merged

    def record_integration(self, thread, client, task_id, revision, tests):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            task = self.get_task(thread, client, task_id)
            if task["revision"] != revision:
                raise ValueError("Stale revision. Fetch status before reviewing.")
            merged = self.merge_tests(task, tests)
            if task["tests"] != merged:
                self.save_tests(task_id, merged)
                self.db.execute("UPDATE tasks SET generation=generation+1 WHERE id=?", (task_id,))
                task["tests"] = merged
                task["generation"] += 1
            return task

    def report(self, thread, client, task_id, revision, step_id, status, evidence, tests=(), agent_name=None, usage=None, parallel=MAX_STEPS, *, usage_only=False, changed_paths=None, agent_model=None):
        runtime = None
        if client == "codex" and agent_name and agent_name != "Local Codex" and status == "running" and not usage_only:
            runtime = codex_worker_runtime(thread, agent_name, time.time())
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            task = self.get_task(thread, client, task_id)
            if revision != task["revision"]:
                raise ValueError("Stale revision. Fetch status before reporting again.")
            steps = {step["id"]: step for step in task["plan"]["steps"]}
            if step_id not in steps:
                raise ValueError("Unknown step in this revision")
            reports = task["reports"]
            update = {"status": status, "evidence": evidence}
            previous = reports.get(step_id, {})
            if "retained_from" in previous:
                raise ValueError("Step already retained. Use revise with rerun to repeat it.")
            if changed_paths is None:
                changed_paths = previous.get("changed_paths")
            if changed_paths is not None:
                update["changed_paths"] = changed_paths
            if usage_only:
                if status != "running" or previous.get("status") != "running":
                    raise ValueError("Usage measurement requires a running step")
                if not agent_name or agent_name != previous.get("agent_name"):
                    raise ValueError("Worker identity does not match the running step")
                if tests or evidence or not usage:
                    raise ValueError("Measurement accepts only usage counters")
                update = previous.copy()
            requires_dispatch = task["plan"].get("requires_dispatch")
            if requires_dispatch:
                # A named worker may already have started before the host reported it.
                # Capacity gates handoff. Dependencies still gate every running report below.
                if not previous and status != "running" and step_id not in ready_steps(task, parallel):
                    raise ValueError("Dispatch only a ready step")
                if status == "blocked" and not evidence.strip():
                    raise ValueError("Explain why the worker is blocked")
                if status == "done" and previous.get("status") not in {"running", "done"}:
                    raise ValueError("Report the named worker running before completion")
                if agent_name is not None:
                    agent_name = agent_name.strip()
                    if agent_name.lower() in {"", "/root", "coordinator", "host", "main"}:
                        raise ValueError("Supply the native worker name")
                    if previous.get("agent_name") not in (None, agent_name):
                        raise ValueError("Worker identity changed. Revise before reassigning.")
                if status == "running" and not (agent_name or previous.get("agent_name")):
                    raise ValueError("Supply agent_name when dispatching a worker")
            agent_name = agent_name or previous.get("agent_name")
            if agent_name:
                update["agent_name"] = agent_name
            stored_model = previous.get("agent_model")
            if client == "codex" and agent_name == "Local Codex" and task["plan"].get("coordinator_runtime"):
                runtime = task["plan"]["coordinator_runtime"]
            if runtime and not stored_model:
                agent_model = runtime
            elif client == "codex" and stored_model and isinstance(agent_model, str):
                # A host may repeat the shorter launch label when signing off.
                supplied = agent_model.strip().lower()
                exact = stored_model.lower().split(" (", 1)[0]
                if supplied == exact or (supplied == "gpt-6" and exact.startswith(("gpt-6.", "gpt-6-"))):
                    agent_model = stored_model
            # Older running reports may contain placeholders. Allow the worker to correct them.
            if requires_dispatch and not valid_worker_model(stored_model):
                stored_model = None
                update.pop("agent_model", None)
            if agent_model is not None:
                if isinstance(agent_model, str):
                    agent_model = agent_model.strip()
                if not valid_worker_model(agent_model):
                    raise ValueError("Supply the worker's runtime model as agent_model. Omit it while pending.")
                if stored_model and stored_model != agent_model:
                    raise ValueError("Supply a consistent worker model for this step")
            if agent_model or stored_model:
                update["agent_model"] = agent_model or stored_model
            elif status == "done" and requires_dispatch:
                raise ValueError("Ask the worker for its runtime agent_model before reporting done. "
                                 "If unavailable, report blocked with a reason.")
            if status == "running" and not agent_name and previous.get("status") != "running":
                check_worker_capacity(reports, parallel)
            if usage is not None:
                usage = merge_worker_usage(previous.get("usage", {}), usage)
            else:
                usage = previous.get("usage")
            if usage is not None:
                update["usage"] = usage
            merged = self.merge_tests(task, tests)
            if previous == update and task["tests"] == merged:
                return task
            if previous.get("status") == "done" and previous != update:
                raise ValueError("Completed steps require a new plan revision to change")
            if status in {"running", "done"} and not all(
                reports.get(dep, {}).get("status") == "done" for dep in steps[step_id]["needs"]
            ):
                raise ValueError("Finish this step's dependencies first")
            reports[step_id] = update
            self.db.execute(
                "UPDATE tasks SET reports=?,generation=generation+1 WHERE id=?",
                (json.dumps(reports), task_id),
            )
            if task["tests"] != merged:
                self.save_tests(task_id, merged)
            if usage is not None:
                self.db.execute(
                    """INSERT OR REPLACE INTO worker_usage VALUES (?,?,?,?,?)""",
                    (task_id, revision, step_id, agent_name, json.dumps(usage)),
                )
            if (status, agent_name) != (previous.get("status"), previous.get("agent_name")):
                self.record_activity("step", client, status, task_id=task_id, revision=revision,
                                     step_id=step_id, agent_name=agent_name)
            task["tests"] = merged
            task["generation"] += 1
        return task
