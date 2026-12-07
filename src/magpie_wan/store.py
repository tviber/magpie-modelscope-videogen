"""SQLite WAL 持久化存储：任务队列、事件历史与账号身份指纹。

为什么用加盐 HMAC 绑定账号指纹而不是存明文登录 ID：
既能防止多账号重排或端口变更后把任务发错账号，又避免在本地库里落盘个人账号信息。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path, PurePosixPath, PureWindowsPath

from .validation import ACTIVE_STATES, ServiceError


class JobStore:
    def __init__(self, data_dir):
        self.data_dir = Path(data_dir).expanduser().resolve()
        self.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.data_dir.chmod(0o700)
        self.jobs_dir = self.data_dir / "jobs"
        self.jobs_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.jobs_dir.chmod(0o700)
        self.db_path = self.data_dir / "jobs.sqlite3"
        self._initialize()

    @contextmanager
    def _connect(self):
        connection = sqlite3.connect(self.db_path, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 30000")
        try:
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def resolve_data_path(self, relative_path):
        if not isinstance(relative_path, str) or not relative_path:
            raise ServiceError("stored job path is invalid", 500, "server_error")
        portable = PurePosixPath(relative_path.replace("\\", "/"))
        if portable.is_absolute() or PureWindowsPath(relative_path).drive or ".." in portable.parts:
            raise ServiceError("stored job path is invalid", 500, "server_error")
        path = Path(*portable.parts)
        resolved = (self.data_dir / path).resolve()
        if resolved == self.data_dir or self.data_dir not in resolved.parents:
            raise ServiceError("stored job path is invalid", 500, "server_error")
        return resolved

    def relative_data_path(self, path):
        return Path(path).resolve().relative_to(self.data_dir).as_posix()

    def _initialize(self):
        with self._connect() as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.execute("""CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                prompt TEXT NOT NULL,
                first_frame TEXT NOT NULL,
                last_frame TEXT,
                model TEXT NOT NULL,
                seconds INTEGER NOT NULL,
                width INTEGER NOT NULL,
                height INTEGER NOT NULL,
                style TEXT,
                negative_prompt TEXT,
                seed INTEGER NOT NULL,
                input_fingerprint TEXT NOT NULL,
                idempotency_key TEXT UNIQUE,
                account TEXT NOT NULL,
                provider_task_id TEXT,
                provider_status TEXT,
                estimate TEXT,
                provider_url TEXT,
                result_path TEXT,
                actual_metadata TEXT,
                project TEXT,
                error TEXT
            )""")
            db.execute("CREATE INDEX IF NOT EXISTS jobs_queue ON jobs(account, status, created_at)")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(jobs)")}
            if "download_attempts" not in columns:
                db.execute("ALTER TABLE jobs ADD COLUMN download_attempts INTEGER NOT NULL DEFAULT 0")
            if "actual_metadata" not in columns:
                db.execute("ALTER TABLE jobs ADD COLUMN actual_metadata TEXT")
            if "project" not in columns:
                db.execute("ALTER TABLE jobs ADD COLUMN project TEXT")
            for name, kind in (
                ("shot", "TEXT"), ("input_metadata", "TEXT"),
                ("last_polled_at", "REAL"), ("started_at", "REAL"),
                ("completed_at", "REAL"), ("submitted_at", "REAL"),
                ("failure_details", "TEXT"), ("generation_params", "TEXT"),
            ):
                if name not in columns:
                    db.execute(f"ALTER TABLE jobs ADD COLUMN {name} {kind}")
            db.execute("CREATE INDEX IF NOT EXISTS jobs_project ON jobs(project, created_at)")
            db.execute("""CREATE TABLE IF NOT EXISTS job_events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL,
                at REAL NOT NULL, kind TEXT NOT NULL, details TEXT NOT NULL
            )""")
            db.execute("CREATE INDEX IF NOT EXISTS events_job ON job_events(job_id, seq)")
            db.execute("""CREATE TABLE IF NOT EXISTS accounts (
                id TEXT PRIMARY KEY, fingerprint TEXT UNIQUE, requires_binding INTEGER NOT NULL
            )""")
            db.execute("CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            db.execute("INSERT OR IGNORE INTO metadata VALUES ('identity_salt', ?)", (uuid.uuid4().hex,))
            # Old Windows paths are normalized in-place, in one transaction.
            for column in ("first_frame", "last_frame", "result_path"):
                db.execute(
                    f"UPDATE jobs SET {column}=replace({column}, ?, '/') WHERE instr({column}, ?) > 0",
                    ("\\", "\\"),
                )
        self.db_path.chmod(0o600)

    def configure_accounts(self, accounts):
        with self._connect() as db:
            for account in accounts:
                db.execute(
                    """INSERT OR IGNORE INTO accounts (id, requires_binding)
                    VALUES (?, EXISTS(SELECT 1 FROM jobs WHERE account=?))""",
                    (account, account),
                )

    def account_known(self, account):
        with self._connect() as db:
            row = db.execute("SELECT 1 FROM accounts WHERE id=?", (account,)).fetchone()
        return row is not None

    def verify_identity(self, account, identity, *, bind_legacy=False):
        with self._connect() as db:
            # Serialize first-time binding across workers; one login cannot serve two queues.
            db.execute("BEGIN IMMEDIATE")
            salt = db.execute("SELECT value FROM metadata WHERE key='identity_salt'").fetchone()[0]
            fingerprint = hmac.new(salt.encode(), identity.encode(), hashlib.sha256).hexdigest()
            row = db.execute("SELECT * FROM accounts WHERE id=?", (account,)).fetchone()
            if row["fingerprint"]:
                if not hmac.compare_digest(row["fingerprint"], fingerprint):
                    raise ServiceError(
                        f"ModelScope identity mismatch for {account}; restore its original login",
                        409, "account_identity_mismatch",
                    )
                return
            if row["requires_binding"] and not bind_legacy:
                raise ServiceError(
                    f"Legacy account {account} needs explicit --bind-accounts before resuming",
                    409, "account_binding_required",
                )
            try:
                db.execute(
                    "UPDATE accounts SET fingerprint=?, requires_binding=0 WHERE id=?",
                    (fingerprint, account),
                )
            except sqlite3.IntegrityError as exc:
                raise ServiceError(
                    "This ModelScope login is already bound to another account ID",
                    409, "duplicate_account_identity",
                ) from exc

    def account_for_identity(self, identity):
        """Resolve a verified login without changing any existing job ownership."""
        with self._connect() as db:
            salt = db.execute("SELECT value FROM metadata WHERE key='identity_salt'").fetchone()[0]
            fingerprint = hmac.new(salt.encode(), identity.encode(), hashlib.sha256).hexdigest()
            row = db.execute("SELECT id FROM accounts WHERE fingerprint=?", (fingerprint,)).fetchone()
            return row["id"] if row else None

    def recover(self):
        now = time.time()
        with self._connect() as db:
            interrupted = db.execute(
                "SELECT id,status FROM jobs WHERE status='uploading' OR (status='submitting' AND provider_task_id IS NULL)"
            ).fetchall()
            db.execute("UPDATE jobs SET status='queued', updated_at=?, error=NULL WHERE status='uploading'", (now,))
            db.execute(
                """UPDATE jobs SET status='unknown_submission', updated_at=?,
                error='The service stopped during submission; check ModelScope before retrying.'
                WHERE status='submitting' AND provider_task_id IS NULL""",
                (now,),
            )
            for job in interrupted:
                self._event(
                    db, job["id"], "service_recovery",
                    {
                        "previous_status": job["status"],
                        "action": "requeue_unsubmitted" if job["status"] == "uploading" else "reconcile_required",
                    },
                )

    def get_by_idempotency(self, key):
        if not key:
            return None
        with self._connect() as db:
            row = db.execute("SELECT * FROM jobs WHERE idempotency_key=?", (key,)).fetchone()
        return dict(row) if row else None

    def active_accounts(self):
        placeholders = ",".join("?" for _ in ACTIVE_STATES)
        with self._connect() as db:
            rows = db.execute(
                f"SELECT DISTINCT account FROM jobs WHERE status IN ({placeholders})",
                ACTIVE_STATES,
            ).fetchall()
        return {row["account"] for row in rows}

    def active_counts(self, accounts):
        placeholders = ",".join("?" for _ in ACTIVE_STATES)
        with self._connect() as db:
            rows = db.execute(
                f"SELECT account, COUNT(*) AS n FROM jobs WHERE status IN ({placeholders}) GROUP BY account",
                ACTIVE_STATES,
            ).fetchall()
        counts = {account: 0 for account in accounts}
        counts.update({row["account"]: row["n"] for row in rows})
        return counts

    def browser_accounts(self):
        """Accounts with work that actually needs a live browser session."""
        with self._connect() as db:
            rows = db.execute(
                """SELECT DISTINCT account FROM jobs
                WHERE status IN ('queued','uploading','submitting','in_progress','download_pending')"""
            ).fetchall()
        return {row["account"] for row in rows}

    def browser_counts(self, accounts):
        counts = {account: 0 for account in accounts}
        if not accounts:
            return counts
        placeholders = ",".join("?" for _ in accounts)
        with self._connect() as db:
            rows = db.execute(
                f"""SELECT account, COUNT(*) AS n FROM jobs
                WHERE status IN ('queued','uploading','submitting','in_progress','download_pending')
                AND account IN ({placeholders}) GROUP BY account""",
                tuple(accounts),
            ).fetchall()
        counts.update({row["account"]: row["n"] for row in rows})
        return counts

    def insert(self, row):
        columns = tuple(row)
        placeholders = ",".join("?" for _ in columns)
        with self._connect() as db:
            db.execute(f"INSERT INTO jobs ({','.join(columns)}) VALUES ({placeholders})", tuple(row.values()))
            self._event(db, row["id"], "queued", {"account": row["account"]})

    @staticmethod
    def _event(db, job_id, kind, details):
        db.execute(
            "INSERT INTO job_events(job_id,at,kind,details) VALUES(?,?,?,?)",
            (job_id, time.time(), kind, json.dumps(details, ensure_ascii=False)),
        )

    def events(self, job_id):
        with self._connect() as db:
            rows = db.execute(
                "SELECT at,kind,details FROM job_events WHERE job_id=? ORDER BY seq DESC LIMIT 100",
                (job_id,),
            ).fetchall()
        return [{"at": r["at"], "kind": r["kind"], **json.loads(r["details"])} for r in reversed(rows)]

    def get(self, job_id):
        with self._connect() as db:
            row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return dict(row) if row else None

    def list_jobs(self, project=None, limit=100, offset=0):
        with self._connect() as db:
            if project:
                rows = db.execute(
                    "SELECT * FROM jobs WHERE project=? ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
                    (project, limit, offset),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT * FROM jobs ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
                    (limit, offset),
                ).fetchall()
        return [dict(row) for row in rows]

    def queue_position(self, job):
        if job["status"] != "queued":
            return None
        with self._connect() as db:
            return db.execute(
                """SELECT COUNT(*) FROM jobs WHERE account=? AND
                (status IN ('uploading','submitting','in_progress','download_pending','unknown_submission')
                 OR (status='queued' AND (created_at<? OR (created_at=? AND id<=?))))""",
                (job["account"], job["created_at"], job["created_at"], job["id"]),
            ).fetchone()[0]

    def update(self, job_id, **fields):
        if not fields:
            return
        fields["updated_at"] = time.time()
        clause = ", ".join(f"{name}=?" for name in fields)
        with self._connect() as db:
            previous = db.execute("SELECT status,account FROM jobs WHERE id=?", (job_id,)).fetchone()
            db.execute(f"UPDATE jobs SET {clause} WHERE id=?", (*fields.values(), job_id))
            if previous and (
                fields.get("status", previous["status"]) != previous["status"]
                or fields.get("account", previous["account"]) != previous["account"]
            ):
                self._event(
                    db, job_id, fields.get("status", previous["status"]),
                    {
                        "account": fields.get("account", previous["account"]),
                        "previous_account": previous["account"],
                        "provider_task_id": fields.get("provider_task_id"),
                    },
                )

    def record_event(self, job_id, kind, **details):
        with self._connect() as db:
            self._event(db, job_id, kind, details)

    def account_jobs(self, account):
        with self._connect() as db:
            placeholders = ",".join("?" for _ in ACTIVE_STATES)
            rows = db.execute(
                f"SELECT * FROM jobs WHERE account=? AND status IN ({placeholders}) ORDER BY created_at,id",
                (account, *ACTIVE_STATES),
            ).fetchall()
        return [dict(row) for row in rows]

    def next_for_account(self, account):
        with self._connect() as db:
            blocked = db.execute(
                "SELECT 1 FROM jobs WHERE account=? AND status IN ('submitting', 'unknown_submission') LIMIT 1",
                (account,),
            ).fetchone()
            if blocked:
                return None
            row = db.execute(
                """SELECT * FROM jobs WHERE account=?
                AND status IN ('in_progress', 'download_pending') AND provider_task_id IS NOT NULL
                ORDER BY created_at LIMIT 1""",
                (account,),
            ).fetchone()
            if row is None:
                row = db.execute(
                    "SELECT * FROM jobs WHERE account=? AND status='queued' ORDER BY created_at LIMIT 1",
                    (account,),
                ).fetchone()
        return dict(row) if row else None
