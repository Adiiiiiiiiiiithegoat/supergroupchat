import json
import os
import sqlite3
import threading
from datetime import datetime, timezone

DB_PATH = os.getenv("SGC_DB") or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "sgc.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs(
  id INTEGER PRIMARY KEY, workspace TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'discussing' CHECK(status IN ('discussing','running','paused','done','stopped')),
  round INTEGER NOT NULL DEFAULT 0, planner_session TEXT, executor_session TEXT, created_at TEXT NOT NULL,
  auto_resume_at REAL);
CREATE TABLE IF NOT EXISTS threads(
  id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL REFERENCES runs(id),
  kind TEXT NOT NULL CHECK(kind IN ('main','branch')), parent_message_id INTEGER,
  planner_session TEXT, status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','closed')));
CREATE TABLE IF NOT EXISTS messages(
  id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL REFERENCES runs(id), thread_id INTEGER NOT NULL REFERENCES threads(id),
  role TEXT NOT NULL CHECK(role IN ('aditya','planner','executor','system')),
  content TEXT NOT NULL, meta_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS messages_run ON messages(run_id);
CREATE INDEX IF NOT EXISTS messages_thread ON messages(thread_id);
CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT NOT NULL);  -- app-wide JSON values, e.g. the last usage limits
CREATE TABLE IF NOT EXISTS sessions(id TEXT PRIMARY KEY, expires_at REAL NOT NULL);  -- id = sha256(session id)
"""

lock = threading.RLock()


class Conn(sqlite3.Connection):
    """FastAPI runs plain `def` routes on worker threads, and two threads stepping the same statement get each other's
    rows or an InterfaceError. Reads also hold the lock while fetching, in one() and all_()."""
    def execute(self, *args):
        with lock:
            return super().execute(*args)


# ponytail: one shared connection behind one lock; a connection per thread if queries ever get slow
conn = sqlite3.connect(DB_PATH, check_same_thread=False, isolation_level=None, factory=Conn)
conn.row_factory = sqlite3.Row
conn.executescript(SCHEMA)
for col in ("auto_resume_at REAL",  # unix seconds; dbs created before auto-resume existed
            "archived INTEGER NOT NULL DEFAULT 0",
            "planner_model TEXT", "executor_model TEXT",  # NULL = the CLI default
            "mcp_servers TEXT",  # JSON list of MCP server names the Executor loads; NULL = none
            "name TEXT",  # display name; NULL = the workspace folder name
            "executor_bypass INTEGER NOT NULL DEFAULT 1",  # 1 = bypassPermissions (Aditya's terminal), 0 = ask
            "cap_base INTEGER NOT NULL DEFAULT 0",  # round at the last Start/Resume; the cap counts from here
            "executor_cut TEXT",  # JSON {msg: planner message id, started: unix ts} while an Executor turn is unfinished
            "planner_notes TEXT",  # JSON [planner session, model slug]: whose prompting notes that session already has
            "planner_handoff TEXT"):  # JSON {seen: message id, text}: the Planner's notes for a fresh session after a cold one
    try:
        conn.execute(f"ALTER TABLE runs ADD COLUMN {col}")
    except sqlite3.OperationalError:
        pass


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def row(r):
    if r is None:
        return None
    d = dict(r)
    if "meta_json" in d:
        d["meta"] = json.loads(d.pop("meta_json"))
    return d


def one(sql, *args):
    with lock:
        return row(conn.execute(sql, args).fetchone())


def all_(sql, *args):
    with lock:
        rows = conn.execute(sql, args).fetchall()
    return [row(r) for r in rows]


def insert(sql, *args):
    return conn.execute(sql, args).lastrowid


def get_run(run_id):
    return one("SELECT * FROM runs WHERE id=?", run_id)


def update_run(run_id, **fields):
    sets = ", ".join(f"{k}=?" for k in fields)
    conn.execute(f"UPDATE runs SET {sets} WHERE id=?", (*fields.values(), run_id))
    return get_run(run_id)


def kv_get(k):
    r = one("SELECT v FROM kv WHERE k=?", k)
    return json.loads(r["v"]) if r else None


def kv_set(k, v):
    conn.execute("INSERT INTO kv(k, v) VALUES(?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, json.dumps(v)))


def main_thread(run_id):
    return one("SELECT * FROM threads WHERE run_id=? AND kind='main'", run_id)


def add_message(run_id, thread_id, role, content, meta=None):
    mid = insert("INSERT INTO messages(run_id, thread_id, role, content, meta_json, created_at) VALUES(?,?,?,?,?,?)",
                 run_id, thread_id, role, content, json.dumps(meta or {}), now())
    return one("SELECT * FROM messages WHERE id=?", mid)
