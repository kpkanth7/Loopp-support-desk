"""Short transactions shared by the local and hosted runtimes."""

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from .scenarios import SCENARIOS

ROOT = Path(__file__).resolve().parent
LOCAL = ROOT.parent / ".local" / "loopp-support-desk.sqlite3"


class Conflict(Exception):
    pass


class Limit(Exception):
    pass


class Tx:
    def __init__(self, conn, postgres):
        self.conn = conn
        self.postgres = postgres

    def run(self, query, args=()):
        return self.conn.execute(
            query.replace("?", "%s") if self.postgres else query, args
        )

    def one(self, query, args=()):
        row = self.run(query, args).fetchone()
        return dict(row) if row is not None else None

    def all(self, query, args=()):
        return [dict(row) for row in self.run(query, args).fetchall()]

    def lock(self, query, args):
        return self.one(query + (" FOR UPDATE" if self.postgres else ""), args)


class Store:
    def __init__(self, path=LOCAL, dsn=None):
        self.path = Path(path)
        self.dsn = dsn if dsn is not None else os.environ.get("DATABASE_URL", "")
        if os.environ.get("VERCEL") and not self.dsn:
            raise RuntimeError(
                "Configure persistent Postgres storage before deployment."
            )

    @contextmanager
    def transaction(self, write=False):
        if self.dsn:
            import psycopg
            from psycopg.rows import dict_row

            tls = {}
            if (urlsplit(self.dsn).hostname or "").endswith(".pooler.supabase.com"):
                tls = {
                    "sslmode": "verify-full",
                    "sslrootcert": str(ROOT / "supabase-ca.crt"),
                }
            conn = psycopg.connect(
                self.dsn,
                row_factory=dict_row,
                connect_timeout=5,
                prepare_threshold=None,
                **tls,
            )
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self.path, timeout=5)
            conn.row_factory = sqlite3.Row
        try:
            if self.dsn:
                conn.execute("SET LOCAL search_path TO loopp_support_desk, extensions, public")
            elif write:
                conn.execute("BEGIN IMMEDIATE")
            yield Tx(conn, bool(self.dsn))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def initialize(self):
        with self.transaction(True) as tx:
            if tx.postgres:
                tx.run("CREATE SCHEMA IF NOT EXISTS loopp_support_desk")
                tx.run("CREATE SCHEMA IF NOT EXISTS extensions")
                tx.run("CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA extensions")
            for query in (ROOT / "schema.sql").read_text().split(";"):
                if query.strip():
                    tx.run(
                        query.replace(
                            "VECTOR_TYPE", "vector(256)" if tx.postgres else "TEXT"
                        )
                    )
            if tx.postgres:
                tx.run("ALTER TABLE sessions ADD COLUMN IF NOT EXISTS chat_cleared_at DOUBLE PRECISION NOT NULL DEFAULT 0")
            elif "chat_cleared_at" not in {r["name"] for r in tx.all("PRAGMA table_info(sessions)")}:
                tx.run("ALTER TABLE sessions ADD COLUMN chat_cleared_at DOUBLE PRECISION NOT NULL DEFAULT 0")
            for pool, cap in (("development", 1_000_000), ("reviewers", 0)):
                tx.run(
                    "INSERT INTO budgets VALUES(?, ?, 0) ON CONFLICT DO NOTHING",
                    (pool, cap),
                )

    def reserve(self, pool, amount, kind, trace):
        if amount <= 0:
            raise ValueError("A reservation must be positive.")
        key = secrets.token_hex(12)
        with self.transaction(True) as tx:
            updated = tx.run(
                """UPDATE budgets SET used=used+? WHERE pool=? AND used+?<=
                CASE WHEN pool='reviewers' AND cap>2000000 THEN 2000000 ELSE cap END""",
                (amount, pool, amount),
            )
            if updated.rowcount != 1:
                raise Limit("The demo has reached its API allowance.")
            tx.run(
                "INSERT INTO usage VALUES(?,?,?,?,?,?)",
                (key, pool, kind, trace, amount, 0),
            )
        return key

    def settle(self, key, actual):
        with self.transaction(True) as tx:
            row = tx.lock("SELECT * FROM usage WHERE id=?", (key,))
            if row and not row["settled"]:
                tx.run(
                    "UPDATE budgets SET used=used+? WHERE pool=?",
                    (actual - row["amount"], row["pool"]),
                )
                tx.run("UPDATE usage SET amount=?, settled=1 WHERE id=?", (actual, key))

    def rate(self, key, limit, window=60):
        bucket = int(time.time()) // window
        with self.transaction(True) as tx:
            tx.run("DELETE FROM rates WHERE expires<?", (time.time(),))
            row = tx.one(
                """INSERT INTO rates VALUES(?,?,1,?) ON CONFLICT(k,bucket)
                DO UPDATE SET n=rates.n+1 RETURNING n""",
                (key, bucket, (bucket + 1) * window),
            )
            if row["n"] > limit:
                raise Limit("Too many requests. Try again in a minute.")

    def create(self, tier):
        scenario = SCENARIOS[tier]
        token = secrets.token_urlsafe(32)
        sid = session_id(token)
        now = time.time()
        with self.transaction(True) as tx:
            tx.run(
                "INSERT INTO sessions(id,tier,contract,invoice,amount,billed,created) VALUES(?,?,?,?,?,?,?)",
                (
                    sid,
                    "Pro" if tier == "Contract" else tier,
                    "negotiated" if tier == "Contract" else "active",
                    "INV-" + secrets.token_hex(3).upper(),
                    scenario.amount,
                    int(now) - scenario.days_ago * 86400,
                    now,
                ),
            )
        return token

    def session(self, sid):
        with self.transaction() as tx:
            return tx.one("SELECT * FROM sessions WHERE id=?", (sid,))

    def begin(self, sid, turn, text, mode):
        with self.transaction(True) as tx:
            session = tx.lock("SELECT * FROM sessions WHERE id=?", (sid,))
            now = time.time()
            existing = tx.one("SELECT * FROM turns WHERE sid=? AND id=?", (sid, turn))
            if session["active"] and session["lease"] > now:
                raise Conflict("A turn is still running. Try again shortly.")
            if session["active"]:
                tx.run(
                    "UPDATE turns SET status='interrupted' WHERE sid=? AND id=? AND status='running'",
                    (sid, session["active"]),
                )
            if existing:
                if existing["created"] <= session["chat_cleared_at"]:
                    raise Conflict("This turn belongs to a cleared conversation.")
                if existing["question"] != text or existing["mode"] != mode:
                    raise Conflict("That turn ID already belongs to another message.")
                if existing["status"] == "running":
                    existing["status"] = "interrupted"
                return existing
            tx.run(
                "UPDATE sessions SET active=?,lease=? WHERE id=?", (turn, now + 35, sid)
            )
            tx.run(
                "INSERT INTO turns VALUES(?,?,?,?,?,?,?)",
                (sid, turn, text, mode, now, "running", "[]"),
            )
        return None

    def event(self, sid, turn, event, terminal=None):
        with self.transaction(True) as tx:
            session = tx.lock("SELECT active FROM sessions WHERE id=?", (sid,))
            if session["active"] != turn:
                raise Conflict("This turn was interrupted.")
            row = tx.one("SELECT events FROM turns WHERE sid=? AND id=?", (sid, turn))
            events = json.loads(row["events"])
            event["seq"] = len(events) + 1
            events.append(event)
            tx.run(
                "UPDATE turns SET events=?,status=? WHERE sid=? AND id=?",
                (json.dumps(events), terminal or "running", sid, turn),
            )
            if terminal:
                tx.run("UPDATE sessions SET active=NULL,lease=0 WHERE id=?", (sid,))

    def cancel(self, sid, turn):
        with self.transaction(True) as tx:
            session = tx.lock("SELECT active FROM sessions WHERE id=?", (sid,))
            if session["active"] == turn:
                tx.run("UPDATE sessions SET active=NULL,lease=0 WHERE id=?", (sid,))
                tx.run(
                    "UPDATE turns SET status='interrupted' WHERE sid=? AND id=?",
                    (sid, turn),
                )
                return True
        return False

    def clear_chat(self, sid):
        with self.transaction(True) as tx:
            session = tx.lock("SELECT active,lease FROM sessions WHERE id=?", (sid,))
            now = time.time()
            if session["active"] and session["lease"] > now:
                raise Conflict("Wait for the current reply to finish before clearing chat.")
            tx.run(
                "UPDATE sessions SET chat_cleared_at=?,pending=NULL,expires=0 WHERE id=?",
                (now, sid),
            )

    def history(self, sid, limit=24):
        with self.transaction() as tx:
            rows = tx.all(
                """SELECT t.* FROM turns t JOIN sessions s ON s.id=t.sid
                WHERE t.sid=? AND t.created>s.chat_cleared_at ORDER BY t.created DESC LIMIT ?""",
                (sid, limit),
            )
            if not rows:
                return []
            signals = tx.all(
                """SELECT turn,kind,seq,ms FROM observations WHERE sid=? AND turn IN
                (SELECT id FROM turns WHERE sid=? ORDER BY created DESC LIMIT ?) ORDER BY ms""",
                (sid, sid, limit),
            )
        for row in rows:
            row.pop("sid")
            row["events"] = json.loads(row["events"])
            row["observations"] = [s for s in signals if s["turn"] == row["id"]]
        return list(reversed(rows))


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def session_id(token):
    # A cookie issued to a public visitor cannot authorize private development usage.
    code = os.getenv("REVIEWER_CODE")
    if code:
        return hmac.new(code.encode(), token.encode(), hashlib.sha256).hexdigest()
    return digest(token)
