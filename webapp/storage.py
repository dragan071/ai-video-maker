"""SQLite persistence, local accounts, and encrypted provider credentials."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from cryptography.fernet import Fernet
from PIL import Image
from webapp.media import validate_video


PROVIDERS = ("openrouter", "grok", "google")
ACTIVE = ("queued", "submitting", "running", "downloading")


def password_hash(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=16384, r=8, p=1)
    return f"{salt.hex()}:{digest.hex()}"


def password_matches(password: str, encoded: str) -> bool:
    salt, _ = encoded.split(":")
    return hmac.compare_digest(password_hash(password, bytes.fromhex(salt)), encoded)


class Store:
    def __init__(self, root: Path):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.root.chmod(0o700)
        for name in ("uploads", "videos", "images"):
            (self.root / name).mkdir(exist_ok=True, mode=0o700)
        key_path = self.root / "secret.key"
        if not key_path.exists():
            if (self.root / "studio.sqlite3").exists():
                raise RuntimeError("secret.key is missing. Restore it from your data backup.")
            with key_path.open("xb") as destination:
                os.chmod(key_path, 0o600)
                destination.write(Fernet.generate_key())
        self.cipher = Fernet(key_path.read_bytes())
        self.path = self.root / "studio.sqlite3"
        with self.db() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS users (
                    id TEXT PRIMARY KEY, username TEXT UNIQUE NOT NULL,
                    password TEXT NOT NULL, created REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    token TEXT PRIMARY KEY, user_id TEXT NOT NULL,
                    csrf TEXT NOT NULL, expires REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS credentials (
                    user_id TEXT NOT NULL, provider TEXT NOT NULL, secret TEXT NOT NULL,
                    PRIMARY KEY(user_id, provider)
                );
                CREATE TABLE IF NOT EXISTS uploads (
                    id TEXT PRIMARY KEY, user_id TEXT NOT NULL, filename TEXT NOT NULL,
                    mime TEXT NOT NULL, created REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY, user_id TEXT NOT NULL,
                    provider TEXT NOT NULL, params TEXT NOT NULL,
                    secret TEXT NOT NULL, state TEXT NOT NULL,
                    message TEXT NOT NULL DEFAULT '', remote TEXT,
                    created REAL NOT NULL, updated REAL NOT NULL,
                    filename TEXT, progress INTEGER, cost REAL
                );
                CREATE INDEX IF NOT EXISTS jobs_owner ON jobs(user_id, created);
                CREATE TABLE IF NOT EXISTS pending_deletions (path TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS deferred_resumes (id TEXT PRIMARY KEY);
                CREATE UNIQUE INDEX IF NOT EXISTS jobs_request ON jobs(user_id,json_extract(params,'$.request_id'))
                    WHERE json_extract(params,'$.request_id') IS NOT NULL;
            """)
            for row in db.execute("""SELECT id,params FROM jobs
                    WHERE json_extract(params,'$.video_url') IS NOT NULL""").fetchall():
                params = json.loads(row["params"])
                params["encrypted_url"] = self.encrypt(params.pop("video_url"))
                db.execute("UPDATE jobs SET params=? WHERE id=?", (json.dumps(params), row["id"]))
        self.path.chmod(0o600)

    @contextmanager
    def db(self):
        connection = sqlite3.connect(self.path, timeout=15)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def create_user(self, username: str, password: str) -> str:
        if not 1 <= len(username) <= 40 or not all(c.isalnum() or c in "_-" for c in username):
            raise ValueError("Use 1–40 letters, numbers, underscores or hyphens for the username.")
        if not 12 <= len(password) <= 256:
            raise ValueError("Use a password between 12 and 256 characters.")
        user_id = uuid.uuid4().hex
        with self.db() as db:
            db.execute("INSERT INTO users VALUES (?, ?, ?, ?)",
                       (user_id, username, password_hash(password), time.time()))
        return user_id

    def bootstrap(self):
        with self.db() as db:
            exists = db.execute("SELECT 1 FROM users LIMIT 1").fetchone()
        if not exists:
            password = secrets.token_urlsafe(18)
            self.create_user("admin", password)
            path = self.root / "first-login.txt"
            with path.open("x", encoding="utf-8") as destination:
                path.chmod(0o600)
                destination.write(f"Username: admin\nPassword: {password}\n")
                destination.write("\nChange this password in Settings after signing in.\n")

    def login(self, username: str, password: str) -> tuple[str, str] | None:
        with self.db() as db:
            user = db.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
            if not user or not password_matches(password, user["password"]):
                return None
            token = secrets.token_urlsafe(32)
            csrf = secrets.token_urlsafe(32)
            db.execute("DELETE FROM sessions WHERE expires < ?", (time.time(),))
            db.execute("INSERT INTO sessions VALUES (?, ?, ?, ?)",
                       (hashlib.sha256(token.encode()).hexdigest(), user["id"], csrf,
                        time.time() + 7 * 86400))
        return token, csrf

    def session(self, token: str):
        if not token:
            return None
        with self.db() as db:
            row = db.execute("""
                SELECT users.id, users.username, sessions.csrf
                FROM sessions JOIN users ON users.id=sessions.user_id
                WHERE token=? AND expires>?
            """, (hashlib.sha256(token.encode()).hexdigest(), time.time())).fetchone()
        return dict(row) if row else None

    def logout(self, token: str):
        with self.db() as db:
            db.execute("DELETE FROM sessions WHERE token=?",
                       (hashlib.sha256(token.encode()).hexdigest(),))

    def change_password(self, user_id: str, old: str, new: str):
        if not 12 <= len(new) <= 256:
            raise ValueError("Use a password between 12 and 256 characters.")
        with self.db() as db:
            user = db.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
            if not password_matches(old, user["password"]):
                raise ValueError("The current password is incorrect.")
            db.execute("UPDATE users SET password=? WHERE id=?", (password_hash(new), user_id))
            db.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
        if user["username"] == "admin":
            (self.root / "first-login.txt").unlink(missing_ok=True)

    def encrypt(self, value: str) -> str:
        return self.cipher.encrypt(value.encode()).decode()

    def decrypt(self, value: str) -> str:
        return self.cipher.decrypt(value.encode()).decode()

    def set_key(self, user_id: str, provider: str, key: str):
        if provider not in PROVIDERS:
            raise ValueError("Unknown provider.")
        with self.db() as db:
            if key.strip():
                db.execute("INSERT OR REPLACE INTO credentials VALUES (?, ?, ?)",
                           (user_id, provider, self.encrypt(key.strip())))
            else:
                db.execute("DELETE FROM credentials WHERE user_id=? AND provider=?",
                           (user_id, provider))

    def get_key(self, user_id: str, provider: str) -> str:
        with self.db() as db:
            row = db.execute("SELECT secret FROM credentials WHERE user_id=? AND provider=?",
                             (user_id, provider)).fetchone()
        return self.decrypt(row["secret"]) if row else ""

    def key_status(self, user_id: str) -> dict:
        with self.db() as db:
            saved = {r["provider"] for r in db.execute(
                "SELECT provider FROM credentials WHERE user_id=?", (user_id,))}
        return {p: p in saved for p in PROVIDERS}

    def add_upload(self, user_id: str, upload_id: str, filename: str, mime: str):
        with self.db() as db:
            db.execute("INSERT INTO uploads VALUES (?, ?, ?, ?, ?)",
                       (upload_id, user_id, filename, mime, time.time()))

    def upload(self, user_id: str, upload_id: str):
        with self.db() as db:
            row = db.execute("SELECT * FROM uploads WHERE id=? AND user_id=?",
                             (upload_id, user_id)).fetchone()
        return dict(row) if row else None

    @staticmethod
    def _check_capacity(db, user_id):
        count = db.execute(
            "SELECT COUNT(*) FROM jobs WHERE user_id=? AND state IN (?, ?, ?, ?)",
            (user_id, *ACTIVE)).fetchone()[0]
        if count >= 4:
            raise ValueError("You already have four active jobs. Wait for one to finish.")

    def create_job(self, user_id: str, params: dict) -> str:
        job_id = uuid.uuid4().hex
        now = time.time()
        params = params.copy()
        repeat = params.pop("allow_repeat", False)
        request_id = params.pop("request_id", None)
        fingerprint = hashlib.sha256(json.dumps(params, sort_keys=True).encode()).hexdigest()
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if request_id:
                previous = db.execute("""SELECT id,params FROM jobs WHERE user_id=?
                    AND json_extract(params,'$.request_id')=?""", (user_id, request_id)).fetchone()
                if previous:
                    if json.loads(previous["params"]).get("fingerprint") != fingerprint:
                        raise ValueError("This request ID belongs to another job.")
                    return previous["id"]
                params["request_id"] = request_id
            if not repeat and db.execute("""SELECT 1 FROM jobs WHERE user_id=? AND created>=?
                    AND json_extract(params,'$.fingerprint')=? LIMIT 1""",
                    (user_id, now - 30, fingerprint)).fetchone():
                raise DuplicateJob("An identical job was submitted in the last 30 seconds.")
            params["fingerprint"] = fingerprint
            if params.get("video_url"):
                params["encrypted_url"] = self.encrypt(params.pop("video_url"))
            if params.get("audio_url"):
                params["encrypted_audio"] = self.encrypt(params.pop("audio_url"))
            self._check_capacity(db, user_id)
            for upload_id in self._upload_ids(params):
                upload = db.execute("SELECT filename,mime FROM uploads WHERE user_id=? AND id=?",
                                    (user_id, upload_id)).fetchone()
                expected = "video/" if upload_id == params.get("video_id") else "image/"
                if upload_id == params.get("audio_id"):
                    expected = "audio/"
                if expected != "image/" and upload_id in [params.get("image_id"), params.get("last_image_id"), *params.get("image_ids", [])]:
                    raise ValueError("Each source must have the correct media type.")
                if (not upload or not upload["mime"].startswith(expected)
                        or not (self.root / "uploads" / upload["filename"]).is_file()):
                    raise ValueError("An upload is no longer available. Upload it again.")
            credential = db.execute("SELECT secret FROM credentials WHERE user_id=? AND provider=?",
                                    (user_id, params["provider"])).fetchone()
            if not credential:
                raise ValueError("Add your API key for this provider in Settings first.")
            db.execute("""INSERT INTO jobs
                (id,user_id,provider,params,secret,state,created,updated,message)
                VALUES (?,?,?,?,?,'queued',?,?,'Waiting in queue')
            """, (job_id, user_id, params["provider"], json.dumps(params),
                  credential["secret"], now, now))
        return job_id

    @staticmethod
    def decode_job(row):
        if not row:
            return None
        job = dict(row)
        job["params"] = json.loads(job["params"])
        job["remote"] = json.loads(job["remote"]) if job["remote"] else None
        return job

    def job(self, user_id: str, job_id: str):
        with self.db() as db:
            row = db.execute("SELECT * FROM jobs WHERE id=? AND user_id=?",
                             (job_id, user_id)).fetchone()
        return self.decode_job(row)

    def list_jobs(self, user_id: str):
        with self.db() as db:
            return [self.decode_job(row) for row in db.execute(
                "SELECT * FROM jobs WHERE user_id=? ORDER BY state IN ('queued','submitting','running','downloading') DESC, created DESC LIMIT 100",
                (user_id,))]

    def library_page(self, user_id, page, query, media, status):
        filters = ["user_id=?"]
        args = [user_id]
        if media != "all":
            filters.append("coalesce(json_extract(params,'$.output'),'video')=?")
            args.append(media)
        if status == "active":
            filters.append("state IN (?,?,?,?)")
            args.extend(ACTIVE)
        elif status == "failed":
            filters.append("state IN ('failed','interrupted')")
        elif status == "completed":
            filters.append("state='completed'")
        if query:
            filters.append("instr(casefold(json_extract(params,'$.prompt')||' '||json_extract(params,'$.model')),?)>0")
            args.append(query.casefold())
        where = " AND ".join(filters)
        with self.db() as db:
            db.create_function("casefold", 1, str.casefold)
            db.execute("BEGIN")
            total = db.execute("SELECT count(*) FROM jobs WHERE " + where, args).fetchone()[0]
            pages = max(1, (total + 23) // 24)
            page = min(page, pages)
            rows = db.execute("SELECT * FROM jobs WHERE " + where +
                              " ORDER BY created DESC,id DESC LIMIT 24 OFFSET ?", (*args, 24 * (page - 1)))
            return {"jobs": [self.public_job(self.decode_job(row)) for row in rows],
                    "page": page, "pages": pages, "total": total}

    def storage_usage(self, user_id, cleanup=False):
        paths = set()
        removed = []
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE" if cleanup else "BEGIN")
            referenced = set()
            for row in db.execute("SELECT params FROM jobs WHERE user_id=?", (user_id,)):
                referenced.update(self._upload_ids(json.loads(row["params"])))
            cutoff = time.time() - 86400
            for row in db.execute("SELECT id,filename FROM uploads WHERE user_id=? AND created<?",
                                  (user_id, cutoff)).fetchall():
                if row["id"] not in referenced:
                    paths.add(self.root / "uploads" / row["filename"])
                    if cleanup:
                        db.execute("DELETE FROM uploads WHERE user_id=? AND id=?", (user_id, row["id"]))
                        removed.append(row["id"])
            if cleanup:
                self._schedule_deletions(db, paths)
        if cleanup:
            self._finish_deletions()
            return {"removed": len(removed), "removed_uploads": removed}
        def size(path):
            try:
                return path.stat().st_size
            except FileNotFoundError:
                return 0
        return {"unused": len(paths), "unused_bytes": sum(map(size, paths)),
                "bytes": sum(size(path) for folder in ("images", "videos", "uploads")
                             for path in (self.root / folder).iterdir() if path.is_file())}

    def update_job(self, job_id: str, **fields):
        allowed = {"state", "message", "remote", "filename", "progress", "cost", "secret"}
        if not fields or set(fields) - allowed:
            raise ValueError("Invalid job update.")
        if "remote" in fields:
            fields["remote"] = json.dumps(fields["remote"])
        fields["updated"] = time.time()
        with self.db() as db:
            db.execute("UPDATE jobs SET " + ",".join(f"{k}=?" for k in fields) + " WHERE id=?",
                       (*fields.values(), job_id))
            if fields.get("state") in ("failed", "interrupted", "completed"):
                db.execute("""UPDATE jobs SET secret='' WHERE id=? AND
                    (state='completed' OR remote IS NULL OR json_extract(remote,'$.terminal')=1)""",
                           (job_id,))

    def recover(self):
        # A crashed submission may already have been billed: never resubmit it.
        self._finish_deletions()
        with self.db() as db:
            candidates = db.execute("""SELECT id,params FROM jobs WHERE filename IS NULL
                AND state IN ('downloading','interrupted','failed')""").fetchall()
        # Older releases only verified the header. Decode outside the write lock.
        for row in candidates:
            is_image = json.loads(row["params"]).get("output") == "image"
            filename = row["id"] + (".png" if is_image else ".mp4")
            path = self.root / ("images" if is_image else "videos") / filename
            if not path.is_file():
                continue
            try:
                if is_image:
                    with Image.open(path) as source:
                        source.verify()
                else:
                    validate_video(path)
            except (ValueError, OSError, SyntaxError):
                continue
            with self.db() as db:
                db.execute("""UPDATE jobs SET state='completed', filename=?, progress=100,
                    message='Ready to view', secret='', updated=? WHERE id=? AND filename IS NULL
                    AND state IN ('downloading','interrupted','failed')""",
                           (filename, time.time(), row["id"]))
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""UPDATE jobs SET state='queued', message='Resuming saved request'
                WHERE remote IS NOT NULL AND state IN
                    ('running','downloading','submitting')""")
            db.execute("""UPDATE jobs SET state='interrupted',
                message='Server stopped during submission. Check your provider before generating again.'
                WHERE state IN ('submitting','running','downloading') AND remote IS NULL""")
            db.execute("""UPDATE jobs SET secret='' WHERE state IN ('interrupted','failed')
                AND (remote IS NULL OR json_extract(remote,'$.terminal')=1)""")
            db.execute("DELETE FROM deferred_resumes")
            db.execute("""INSERT INTO deferred_resumes SELECT id FROM jobs WHERE state='interrupted'
                    AND remote IS NOT NULL AND secret!=''""")
            self._resume_waiting(db)

    def _resume_waiting(self, db):
        # Only retry requests deferred at startup, never loop on a fresh worker error.
        for row in db.execute("""SELECT d.id,j.user_id,j.state FROM deferred_resumes d
                LEFT JOIN jobs j ON d.id=j.id ORDER BY j.created""").fetchall():
            if row["state"] == "interrupted":
                try:
                    self._check_capacity(db, row["user_id"])
                except ValueError:
                    continue
                db.execute("UPDATE jobs SET state='queued', message='Resuming saved request' WHERE id=?",
                           (row["id"],))
            db.execute("DELETE FROM deferred_resumes WHERE id=?", (row["id"],))

    def claim(self):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            self._resume_waiting(db)
            row = db.execute("SELECT * FROM jobs WHERE state='queued' ORDER BY created LIMIT 1").fetchone()
            if row:
                db.execute("UPDATE jobs SET state='submitting', updated=? WHERE id=?",
                           (time.time(), row["id"]))
        return self.decode_job(row)

    def retry(self, user_id: str, job_id: str):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            job = self.decode_job(db.execute("SELECT * FROM jobs WHERE id=? AND user_id=?",
                                            (job_id, user_id)).fetchone())
            if not job or job["state"] not in ("failed", "interrupted") or not job["remote"]:
                raise ValueError("This job has no saved request to resume.")
            if job["remote"].get("terminal"):
                raise ValueError("The provider has ended this job. Create a new video instead.")
            self._check_capacity(db, user_id)
            db.execute("UPDATE jobs SET state='queued', message='Resuming saved request' WHERE id=?",
                       (job_id,))

    @staticmethod
    def _upload_ids(params: dict) -> set[str]:
        ids = set()
        for key in ("image_id", "last_image_id", "video_id", "audio_id"):
            value = params.get(key)
            if isinstance(value, str) and value:
                ids.add(value)
        values = params.get("image_ids")
        if isinstance(values, list):
            ids.update(value for value in values if isinstance(value, str) and value)
        return ids

    def _output_paths(self, row):
        is_image = json.loads(row["params"]).get("output") == "image"
        folder = self.root / ("images" if is_image else "videos")
        name = row["id"] + (".png" if is_image else ".mp4")
        paths = {folder / name, folder / (name + ".part")}
        if row["filename"]:
            paths.add(folder / row["filename"])
        return paths

    def _schedule_deletions(self, db, paths):
        db.executemany("INSERT OR IGNORE INTO pending_deletions VALUES (?)",
                       ((str(path.relative_to(self.root)),) for path in paths))

    def _finish_deletions(self):
        with self.db() as db:
            pending = db.execute("SELECT path FROM pending_deletions").fetchall()
        done = []
        for row in pending:
            path = self.root / row["path"]
            if path.parent not in (self.root / "uploads", self.root / "videos", self.root / "images"):
                continue
            try:
                path.unlink(missing_ok=True)
            except OSError:
                continue  # Retry on the next cleanup or restart.
            done.append((row["path"],))
        if done:
            with self.db() as db:
                db.executemany("DELETE FROM pending_deletions WHERE path=?", done)

    def delete_job(self, user_id: str, job_id: str):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM jobs WHERE id=? AND user_id=?",
                             (job_id, user_id)).fetchone()
            if not row:
                raise ValueError("Video not found.")
            if row["state"] in ACTIVE:
                raise ValueError("Wait for this job to finish before deleting it.")
            db.execute("DELETE FROM jobs WHERE id=?", (job_id,))
            remaining = db.execute("SELECT params FROM jobs WHERE user_id=?",
                                   (user_id,)).fetchall()
            paths = self._output_paths(row)
            unused = self._upload_ids(json.loads(row["params"]))
            for other in remaining:
                unused -= self._upload_ids(json.loads(other["params"]))
            for upload_id in unused:
                upload = db.execute("DELETE FROM uploads WHERE id=? AND user_id=? RETURNING filename",
                                    (upload_id, user_id)).fetchone()
                if upload:
                    paths.add(self.root / "uploads" / upload["filename"])
            self._schedule_deletions(db, paths)
        self._finish_deletions()
        return sorted(unused)

    def clear_library(self, user_id: str, clear_keys: bool = False) -> dict:
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            active = db.execute(
                "SELECT COUNT(*) FROM jobs WHERE user_id=? AND state IN (?, ?, ?, ?)",
                (user_id, *ACTIVE)).fetchone()[0]
            if active:
                raise ValueError("Wait for active jobs to finish before clearing the library.")
            paths = set()
            for row in db.execute("DELETE FROM jobs WHERE user_id=? RETURNING id,filename,params", (user_id,)):
                paths.update(self._output_paths(row))
            for row in db.execute("DELETE FROM uploads WHERE user_id=? RETURNING filename", (user_id,)):
                paths.add(self.root / "uploads" / row["filename"])
            if clear_keys:
                db.execute("DELETE FROM credentials WHERE user_id=?", (user_id,))
            self._schedule_deletions(db, paths)
        self._finish_deletions()
        return self.key_status(user_id)

    @staticmethod
    def public_job(job: dict) -> dict:
        remote = job["remote"] or {}
        image = job["params"].get("output") == "image"
        params = {k: v for k, v in job["params"].items()
                  if k not in ("video_url", "encrypted_url", "audio_url", "encrypted_audio", "request_id", "fingerprint")}
        if job["params"].get("encrypted_audio"):
            params["has_audio_url"] = True
        return {"params": params, **{k: job[k] for k in (
            "id", "provider", "state", "created", "updated", "progress", "cost"
        )}, "message": re.sub(r"https?://\S+", "[provider URL]", job["message"], flags=re.I),
            "has_video": bool(job["filename"]) and not image,
            "has_image": bool(job["filename"]) and image,
            "can_resume": bool(remote) and not remote.get("terminal", False)
                           and job["state"] in ("failed", "interrupted")}


class DuplicateJob(ValueError):
    pass
