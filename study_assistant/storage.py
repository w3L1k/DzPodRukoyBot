import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from datetime import datetime


SCHEMA = """
CREATE TABLE IF NOT EXISTS homework (
    id INTEGER PRIMARY KEY,
    subject TEXT NOT NULL,
    description TEXT NOT NULL,
    due_at INTEGER,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'submitted'))
);
CREATE TABLE IF NOT EXISTS attachments (
    homework_id INTEGER NOT NULL REFERENCES homework(id) ON DELETE CASCADE,
    path TEXT NOT NULL,
    PRIMARY KEY (homework_id, path)
);
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('turn', 'reminder')),
    source TEXT NOT NULL,
    body TEXT NOT NULL,
    due_at INTEGER NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'running', 'done', 'failed', 'canceled')),
    reply TEXT,
    telegram_chat TEXT,
    telegram_parts_sent INTEGER NOT NULL DEFAULT 0,
    delivered_at INTEGER,
    next_delivery_at INTEGER NOT NULL DEFAULT 0,
    delivery_errors INTEGER NOT NULL DEFAULT 0,
    homework_id INTEGER REFERENCES homework(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS jobs_ready ON jobs(kind, state, due_at);
CREATE TABLE IF NOT EXISTS turns (
    id INTEGER PRIMARY KEY,
    messages TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS summary (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    through_turn INTEGER NOT NULL,
    text TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS memories (
    id INTEGER PRIMARY KEY,
    text TEXT NOT NULL,
    model TEXT NOT NULL,
    vector TEXT NOT NULL,
    UNIQUE (text, model)
);
CREATE TABLE IF NOT EXISTS usage (
    id INTEGER PRIMARY KEY,
    recorded_at INTEGER NOT NULL,
    trace_id TEXT NOT NULL,
    operation TEXT NOT NULL,
    model TEXT NOT NULL,
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    cost REAL
);
CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def unix_time():
    return int(time.time())


def public_job(row):
    return {key: row[key] for key in ("id", "kind", "state", "body", "due_at", "reply")} if row else None


class Store:
    def __init__(self, path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript(SCHEMA)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    def recover(self):
        with self.connect() as db:
            db.execute("""
                UPDATE jobs SET state = 'failed',
                    reply = 'Выполнение прервалось. Проверьте уже сделанные изменения перед повтором.'
                WHERE kind = 'turn' AND state = 'running'
            """)

    def set_meta(self, key, value):
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO metadata VALUES (?, ?)", (key, value))

    def get_meta(self, key, default=""):
        with self.connect() as db:
            row = db.execute("SELECT value FROM metadata WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else default

    def enqueue(self, text, source, telegram_chat=None, job_id=None):
        job_id = job_id or uuid.uuid4().hex
        with self.connect() as db:
            db.execute("""
                INSERT INTO jobs (id, kind, source, body, due_at, telegram_chat)
                VALUES (?, 'turn', ?, ?, ?, ?) ON CONFLICT(id) DO NOTHING
            """, (job_id, source, text, unix_time(), telegram_chat))
        return job_id

    def enqueue_reminder(self, text, due_at, homework_id, telegram_chat):
        job_id = uuid.uuid4().hex
        with self.connect() as db:
            db.execute("""
                INSERT INTO jobs (id, kind, source, body, due_at, telegram_chat, homework_id)
                VALUES (?, 'reminder', 'tool', ?, ?, ?, ?)
            """, (job_id, text, due_at, telegram_chat, homework_id))
        return job_id

    def claim_turn(self):
        with self.connect() as db:
            return db.execute("""
                UPDATE jobs SET state = 'running' WHERE id = (
                    SELECT id FROM jobs
                    WHERE state = 'pending' AND kind = 'turn' AND due_at <= ?
                    ORDER BY due_at, rowid LIMIT 1
                ) RETURNING *
            """, (unix_time(),)).fetchone()

    def finish_turn(self, job_id, reply, messages=None):
        with self.connect() as db:
            db.execute("UPDATE jobs SET state = ?, reply = ? WHERE id = ?",
                       ("done" if messages else "failed", reply, job_id))
            if messages:
                db.execute("INSERT INTO turns(messages) VALUES (?)", (json.dumps(messages, ensure_ascii=False),))

    def release_reminders(self):
        with self.connect() as db:
            return db.execute("""
                UPDATE jobs SET state = 'done', reply = body
                WHERE kind = 'reminder' AND state = 'pending' AND due_at <= ? RETURNING id
            """, (unix_time(),)).fetchall()

    def job(self, job_id):
        with self.connect() as db:
            return public_job(db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone())

    def reminders(self):
        with self.connect() as db:
            return [public_job(row) for row in db.execute(
                "SELECT * FROM jobs WHERE kind = 'reminder' ORDER BY due_at DESC LIMIT 50"
            )]

    def next_delivery(self, chat):
        with self.connect() as db:
            return db.execute("""
                SELECT * FROM jobs
                WHERE state IN ('done', 'failed') AND telegram_chat = ? AND delivered_at IS NULL
                    AND next_delivery_at <= ?
                ORDER BY due_at, rowid LIMIT 1
            """, (chat, unix_time())).fetchone()

    def delivery_progress(self, job_id, parts_sent, complete):
        with self.connect() as db:
            db.execute("""
                UPDATE jobs SET telegram_parts_sent = ?, delivered_at = ?, delivery_errors = 0
                WHERE id = ?
            """, (parts_sent, unix_time() if complete else None, job_id))
            if complete:
                db.execute("DELETE FROM metadata WHERE key = ?", (f"telegram_delivery:{job_id}",))

    def delay_delivery(self, row, retry_after=0):
        delay = max(retry_after, min(600, 2 ** min(row["delivery_errors"] + 1, 10)))
        with self.connect() as db:
            db.execute("""
                UPDATE jobs SET next_delivery_at = ?, delivery_errors = delivery_errors + 1 WHERE id = ?
            """, (unix_time() + delay, row["id"]))

    def create_homework(self, subject, description, due_at):
        with self.connect() as db:
            cursor = db.execute("INSERT INTO homework(subject, description, due_at) VALUES (?, ?, ?)",
                                (subject, description, due_at))
            return cursor.lastrowid

    def list_homework(self, status=None):
        condition = "WHERE status = ?" if status else ""
        with self.connect() as db:
            rows = db.execute(
                f"SELECT * FROM homework {condition} ORDER BY due_at IS NULL, due_at, id LIMIT 50",
                (status,) if status else (),
            )
            return [dict(row) for row in rows]

    def homework(self, homework_id):
        with self.connect() as db:
            row = db.execute("SELECT * FROM homework WHERE id = ?", (homework_id,)).fetchone()
            if not row:
                raise ValueError(f"ДЗ #{homework_id} не найдено")
            return dict(row)

    def submit_homework(self, homework_id):
        with self.connect() as db:
            if not db.execute("UPDATE homework SET status = 'submitted' WHERE id = ?", (homework_id,)).rowcount:
                raise ValueError(f"ДЗ #{homework_id} не найдено")
            db.execute("""
                UPDATE jobs SET state = 'canceled'
                WHERE homework_id = ? AND kind = 'reminder'
                    AND (state = 'pending' OR (state = 'done' AND delivered_at IS NULL))
            """, (homework_id,))

    def attach(self, homework_id, path):
        self.homework(homework_id)
        with self.connect() as db:
            db.execute("INSERT OR IGNORE INTO attachments VALUES (?, ?)", (homework_id, path))

    def attachments(self, homework_id):
        self.homework(homework_id)
        with self.connect() as db:
            return [row["path"] for row in db.execute(
                "SELECT path FROM attachments WHERE homework_id = ? ORDER BY path", (homework_id,)
            )]

    def history(self):
        with self.connect() as db:
            summary = db.execute("SELECT * FROM summary WHERE id = 1").fetchone()
            cutoff = summary["through_turn"] if summary else 0
            turns = db.execute("SELECT * FROM turns WHERE id > ? ORDER BY id", (cutoff,)).fetchall()
            return summary["text"] if summary else "", [
                (row["id"], json.loads(row["messages"])) for row in turns
            ]

    def save_summary(self, through_turn, text):
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO summary VALUES (1, ?, ?)", (through_turn, text))

    def remember(self, text, model, vector):
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO memories(text, model, vector) VALUES (?, ?, ?)",
                       (text, model, json.dumps(vector)))

    def memories(self, model):
        with self.connect() as db:
            return [(row["text"], json.loads(row["vector"])) for row in db.execute(
                "SELECT text, vector FROM memories WHERE model = ? ORDER BY id DESC LIMIT 500", (model,)
            )]

    def record_usage(self, trace_id, operation, model, input_tokens, output_tokens, cost):
        with self.connect() as db:
            db.execute("INSERT INTO usage VALUES (NULL, ?, ?, ?, ?, ?, ?, ?)",
                       (unix_time(), trace_id, operation, model, input_tokens, output_tokens, cost))

    def stats(self):
        with self.connect() as db:
            totals = db.execute("""
                SELECT COUNT(*) AS calls, COALESCE(SUM(input_tokens),0) AS input_tokens,
                    COALESCE(SUM(output_tokens),0) AS output_tokens, SUM(cost) AS reported_cost_usd,
                    COUNT(cost) AS calls_with_cost FROM usage
            """).fetchone()
            recent = db.execute("""
                SELECT trace_id, operation, model, input_tokens, output_tokens, cost, recorded_at
                FROM usage ORDER BY id DESC LIMIT 25
            """)
            return {**dict(totals), "recent": [dict(row) for row in recent]}


def parse_date(value, timezone):
    if not value:
        return None
    try:
        date = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("Укажите дату ISO 8601, например 2026-12-11T18:00") from exc
    if "T" not in value and " " not in value:
        raise ValueError("Укажите и дату, и время")
    if date.tzinfo is None:
        date = date.replace(tzinfo=timezone)
    return int(date.timestamp())


def format_date(value, timezone):
    return datetime.fromtimestamp(value, timezone).isoformat(timespec="minutes") if value is not None else None
