"""
Persistent queue implementation using SQLite.

The SQLite database is the single source of truth, so a task queued by one
process (the bot) is visible to every other process that opens the same file
(the standalone workers started by ``worker.py``).  Survives container
restarts without losing pending tasks.

Delivery model:

* ``put()`` inserts a ``pending`` row and wakes any waiter in this process.
* ``get()`` atomically claims the oldest available ``pending`` row inside a
  ``BEGIN IMMEDIATE`` transaction, so two processes can never claim the same
  task.  When nothing is available it waits for a local wake-up or polls the
  database, which is how tasks queued by another process are picked up.
* A claimed task carries a lease (owner, per-claim token, expiry).  The owning
  process renews the lease while it holds the task.  Only tasks whose lease has
  expired (the owner crashed or was stopped) are returned to ``pending``, so a
  starting process no longer steals work that another live process is running.
* ``mark_done()`` / ``mark_failed()`` only change the row while the caller
  still holds that exact, unexpired claim.  A worker whose lease expired and
  whose task was reclaimed gets ``False`` back and leaves the new claim alone.
  This protects the queue row; it does not make the side effects of a task
  (Discord posts, generated media) exactly-once after a crash.
"""

import asyncio
import contextlib
import json
import logging
import os
import socket
import sqlite3
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

import aiosqlite

logger = logging.getLogger(__name__)

_TASK_COLUMNS = "id, type, payload, user_id, created_at, status, retries"

# Columns added after the original schema; created on initialize() if missing.
_EXTRA_COLUMNS = {
    "available_at": "REAL NOT NULL DEFAULT 0",
    "lease_owner": "TEXT",
    "lease_until": "REAL",
    "claim_token": "TEXT",
}

# A write by the claim holder only applies while that exact claim is current.
_OWNED_CLAIM = (
    "id = ? AND status = 'processing' AND claim_token = ? AND lease_until >= ?"
)


@dataclass
class Task:
    """Represents a queue task."""
    id: int | None
    type: str  # 'image' or 'message'
    payload: dict
    user_id: int
    created_at: float
    status: str = "pending"  # pending, processing, done, failed
    retries: int = 0
    claim_token: str | None = None  # set by get(); identifies this claim

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "type": self.type,
            "payload": json.dumps(self.payload),
            "user_id": self.user_id,
            "created_at": self.created_at,
            "status": self.status,
            "retries": self.retries,
        }

    @classmethod
    def from_row(cls, row) -> "Task":
        return cls(
            id=row[0],
            type=row[1],
            payload=json.loads(row[2]),
            user_id=row[3],
            created_at=row[4],
            status=row[5],
            retries=row[6],
        )


def _new_owner_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


class PersistentQueue:
    """
    Async, multi-process task queue backed by SQLite.

    Any number of processes may open the same ``db_path``; each task is
    delivered to exactly one consumer at a time.
    """

    def __init__(self, db_path: str = "/app/data/queue.db", max_retries: int = 3,
                 max_backoff_seconds: int = 60, poll_interval: float = 1.0,
                 lease_seconds: float = 120.0):
        self.db_path = Path(db_path)
        self.max_retries = max_retries
        self.max_backoff_seconds = max_backoff_seconds
        self.poll_interval = poll_interval
        self.lease_seconds = lease_seconds
        self.owner_id = _new_owner_id()
        self._wakeup = asyncio.Event()
        self._initialized = False
        self._init_lock = asyncio.Lock()
        self._held: dict[int, str] = {}  # task id -> claim token
        self._heartbeat_task: asyncio.Task | None = None
        self._last_reclaim = 0.0
        self._shutdown = False

    # ------------------------------------------------------------------
    # Setup
    # ------------------------------------------------------------------

    def _connect(self, **kwargs) -> aiosqlite.Connection:
        # Generous busy timeout: several processes share the file.
        return aiosqlite.connect(self.db_path, timeout=30.0, **kwargs)

    async def initialize(self):
        """Initialize the database and return expired claims to pending."""
        if self._initialized:
            return
        async with self._init_lock:
            if self._initialized:
                return

            self.db_path.parent.mkdir(parents=True, exist_ok=True)

            async with self._connect() as db:
                await db.execute("PRAGMA journal_mode=WAL")
                await db.execute("PRAGMA synchronous=NORMAL")
                await db.execute("""
                    CREATE TABLE IF NOT EXISTS tasks (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        type TEXT NOT NULL,
                        payload TEXT NOT NULL,
                        user_id INTEGER NOT NULL,
                        created_at REAL NOT NULL,
                        status TEXT DEFAULT 'pending',
                        retries INTEGER DEFAULT 0
                    )
                """)
                async with db.execute("PRAGMA table_info(tasks)") as cursor:
                    existing = {row[1] async for row in cursor}
                for name, decl in _EXTRA_COLUMNS.items():
                    if name not in existing:
                        with contextlib.suppress(sqlite3.OperationalError):
                            # Another process may have added it first.
                            await db.execute(f"ALTER TABLE tasks ADD COLUMN {name} {decl}")
                await db.execute("CREATE INDEX IF NOT EXISTS idx_status ON tasks(status)")
                await db.commit()

            self._initialized = True
            await self._reclaim_expired()

            pending = await self._count_status("pending")
            if pending:
                logger.info("[Queue] %s has %d pending tasks", self.db_path.name, pending)

    async def _reclaim_expired(self) -> int:
        """Return tasks whose lease expired (owner gone) to ``pending``.

        Rows claimed before leases existed have no ``lease_until`` and are
        treated as expired, matching the old crash-recovery behaviour.
        """
        now = time.time()
        self._last_reclaim = now
        async with self._connect() as db:
            cursor = await db.execute(
                """UPDATE tasks
                   SET status = 'pending', lease_owner = NULL, lease_until = NULL,
                       claim_token = NULL
                   WHERE status = 'processing'
                     AND (lease_until IS NULL OR lease_until < ?)""",
                (now,),
            )
            await db.commit()
            count = cursor.rowcount or 0
        if count > 0:
            logger.warning("[Queue] Reset %d interrupted tasks to pending", count)
            self._wakeup.set()
        return count

    # ------------------------------------------------------------------
    # Producer side
    # ------------------------------------------------------------------

    async def put(self, task: Task) -> int:
        """Add task to queue. Returns task ID."""
        if not self._initialized:
            await self.initialize()

        now = time.time()
        async with self._connect() as db:
            cursor = await db.execute(
                """INSERT INTO tasks
                   (type, payload, user_id, created_at, status, retries, available_at)
                   VALUES (?, ?, ?, ?, 'pending', 0, ?)""",
                (task.type, json.dumps(task.payload), task.user_id, now, now),
            )
            await db.commit()
            task.id = cursor.lastrowid

        # The queue stamps insertion time; consumers in any process see this.
        task.created_at = now
        task.status = "pending"
        task.retries = 0
        self._wakeup.set()
        return task.id

    # ------------------------------------------------------------------
    # Consumer side
    # ------------------------------------------------------------------

    async def _claim_next(self) -> Task | None:
        """Atomically claim the oldest available pending task, if any."""
        now = time.time()
        token = uuid.uuid4().hex
        async with self._connect(isolation_level=None) as db:
            # BEGIN IMMEDIATE takes the write lock up front, so the select and
            # update below cannot interleave with another process's claim.
            await db.execute("BEGIN IMMEDIATE")
            try:
                async with db.execute(
                    f"""SELECT {_TASK_COLUMNS} FROM tasks
                        WHERE status = 'pending' AND available_at <= ?
                        ORDER BY created_at, id LIMIT 1""",
                    (now,),
                ) as cursor:
                    row = await cursor.fetchone()
                if row is None:
                    await db.execute("COMMIT")
                    return None
                await db.execute(
                    """UPDATE tasks
                       SET status = 'processing', lease_owner = ?, lease_until = ?,
                           claim_token = ?
                       WHERE id = ?""",
                    (self.owner_id, now + self.lease_seconds, token, row[0]),
                )
                await db.execute("COMMIT")
            except BaseException:
                with contextlib.suppress(Exception):
                    await db.execute("ROLLBACK")
                raise

        task = Task.from_row(row)
        task.status = "processing"
        task.claim_token = token
        self._held[task.id] = token
        self._ensure_heartbeat()
        return task

    async def _seconds_until_next_available(self) -> float | None:
        async with self._connect() as db, db.execute(
            "SELECT MIN(available_at) FROM tasks WHERE status = 'pending'"
        ) as cursor:
            row = await cursor.fetchone()
        if not row or row[0] is None:
            return None
        return max(0.0, row[0] - time.time())

    async def get(self) -> Task:
        """Wait for and claim the next task (from any process's ``put``)."""
        if not self._initialized:
            await self.initialize()

        while True:
            # Clear before claiming: a put() that lands after this point sets
            # the event again, so its task cannot be missed.
            self._wakeup.clear()

            if time.time() - self._last_reclaim >= self.lease_seconds:
                await self._reclaim_expired()

            task = await self._claim_next()
            if task is not None:
                return task

            timeout = self.poll_interval
            delay = await self._seconds_until_next_available()
            if delay is not None:
                timeout = min(timeout, delay)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._wakeup.wait(), timeout=max(timeout, 0.01))

    def _lost_claim(self, task: Task, action: str) -> bool:
        self._held.pop(task.id, None)
        logger.warning(
            "[Queue] %s: task %s is no longer claimed by this worker (lease expired "
            "or reclaimed); not marking it %s", self.db_path.name, task.id, action,
        )
        return False

    async def mark_done(self, task: Task) -> bool:
        """Mark task as completed.

        Returns False, and changes nothing, if this worker no longer holds the
        task's current claim (its lease expired or another worker reclaimed it).
        """
        async with self._connect() as db:
            cursor = await db.execute(
                f"""UPDATE tasks
                    SET status = 'done', lease_owner = NULL, lease_until = NULL,
                        claim_token = NULL
                    WHERE {_OWNED_CLAIM}""",
                (task.id, task.claim_token, time.time()),
            )
            await db.commit()
            owned = cursor.rowcount == 1
        if not owned:
            return self._lost_claim(task, "done")
        task.status = "done"
        task.claim_token = None
        self._held.pop(task.id, None)
        return True

    async def mark_failed(self, task: Task, error: str) -> bool:
        """Mark task as failed, with retry logic.

        Retries are scheduled with ``available_at`` (capped exponential
        backoff) so neither this worker nor any other blocks while waiting.
        Returns False, and changes nothing, if this worker no longer holds the
        task's current claim.
        """
        retries = task.retries + 1
        now = time.time()

        async with self._connect() as db:
            if retries >= self.max_retries:
                new_status = "failed"
                cursor = await db.execute(
                    f"""UPDATE tasks
                        SET status = 'failed', payload = ?, retries = ?,
                            lease_owner = NULL, lease_until = NULL, claim_token = NULL
                        WHERE {_OWNED_CLAIM}""",
                    (json.dumps({"error": error, "original": task.payload}), retries,
                     task.id, task.claim_token, now),
                )
            else:
                new_status = "pending"
                delay = min(2 ** retries, self.max_backoff_seconds)
                cursor = await db.execute(
                    f"""UPDATE tasks
                        SET status = 'pending', retries = ?, available_at = ?,
                            lease_owner = NULL, lease_until = NULL, claim_token = NULL
                        WHERE {_OWNED_CLAIM}""",
                    (retries, now + delay, task.id, task.claim_token, now),
                )
            await db.commit()
            owned = cursor.rowcount == 1

        if not owned:
            return self._lost_claim(task, "failed")
        task.retries = retries
        task.status = new_status
        task.claim_token = None
        self._held.pop(task.id, None)
        self._wakeup.set()
        return True

    # ------------------------------------------------------------------
    # Lease renewal
    # ------------------------------------------------------------------

    def _ensure_heartbeat(self) -> None:
        if self._heartbeat_task is None or self._heartbeat_task.done():
            self._heartbeat_task = asyncio.get_running_loop().create_task(
                self._heartbeat()
            )

    async def renew_leases(self) -> None:
        """Extend the lease on every claim this queue instance still holds.

        A claim that was reclaimed elsewhere (token no longer matches) is
        dropped from the held set instead of being extended.
        """
        if not self._held:
            return
        expires = time.time() + self.lease_seconds
        lost = []
        async with self._connect() as db:
            for task_id, token in list(self._held.items()):
                cursor = await db.execute(
                    """UPDATE tasks SET lease_until = ?
                       WHERE id = ? AND status = 'processing' AND claim_token = ?""",
                    (expires, task_id, token),
                )
                if cursor.rowcount != 1:
                    lost.append((task_id, token))
            await db.commit()
        for task_id, token in lost:
            if self._held.get(task_id) == token:  # not finished meanwhile
                self._held.pop(task_id, None)
                logger.warning(
                    "[Queue] %s: lost claim on task %s (reclaimed by another worker)",
                    self.db_path.name, task_id,
                )

    async def _heartbeat(self) -> None:
        interval = max(self.lease_seconds / 3, 0.05)
        while self._held and not self._shutdown:
            await asyncio.sleep(interval)
            try:
                await self.renew_leases()
            except Exception as e:  # keep renewing; a missed beat is not fatal
                logger.error("[Queue] Lease renewal failed for %s: %s", self.db_path.name, e)

    async def close(self) -> None:
        """Stop lease renewal. Held tasks expire and are recovered elsewhere."""
        self._shutdown = True
        if self._heartbeat_task is not None:
            self._heartbeat_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._heartbeat_task
            self._heartbeat_task = None

    # ------------------------------------------------------------------
    # Introspection
    # ------------------------------------------------------------------

    def qsize(self) -> int:
        """Number of tasks waiting in the database (across all processes).

        Synchronous for callers like metrics and health checks; it is a single
        indexed COUNT on a local WAL database, which does not block on writers.
        """
        if not self._initialized or not self.db_path.exists():
            return 0
        try:
            with contextlib.closing(sqlite3.connect(self.db_path, timeout=5.0)) as conn:
                row = conn.execute(
                    "SELECT COUNT(*) FROM tasks WHERE status = 'pending'"
                ).fetchone()
            return row[0] if row else 0
        except sqlite3.Error as e:
            logger.error("[Queue] qsize failed for %s: %s", self.db_path.name, e)
            return 0

    async def _count_status(self, status: str) -> int:
        async with self._connect() as db, db.execute(
            "SELECT COUNT(*) FROM tasks WHERE status = ?", (status,)
        ) as cursor:
            row = await cursor.fetchone()
            return row[0] if row else 0

    async def pending_count(self) -> int:
        """Return the number of pending and in-progress tasks from the database."""
        async with self._connect() as db, db.execute(
            "SELECT COUNT(*) FROM tasks WHERE status IN ('pending', 'processing')"
        ) as cursor:
            row = await cursor.fetchone()
            return row[0] if row else 0

    def empty(self) -> bool:
        """True when no task is waiting (see qsize())."""
        return self.qsize() == 0

    async def get_stats(self) -> dict:
        """Get queue statistics."""
        stats = {}
        for status in ["pending", "processing", "done", "failed"]:
            stats[status] = await self._count_status(status)
        return stats

    async def cleanup_old_tasks(self, max_age_hours: int = 24):
        """Remove completed/failed tasks older than specified hours."""
        cutoff = time.time() - (max_age_hours * 3600)
        async with self._connect() as db:
            await db.execute(
                "DELETE FROM tasks WHERE status IN ('done', 'failed') AND created_at < ?",
                (cutoff,)
            )
            await db.commit()


class TaskManager:
    """Manages multiple persistent queues for different task types."""

    def __init__(self, data_dir: str = "/app/data"):
        self.data_dir = Path(data_dir)
        self.queues: dict[str, PersistentQueue] = {}

    def get_queue(self, name: str) -> PersistentQueue:
        """Get or create named queue."""
        if name not in self.queues:
            db_path = self.data_dir / f"{name}_queue.db"
            self.queues[name] = PersistentQueue(str(db_path))
        return self.queues[name]

    async def initialize_all(self):
        """Initialize all queues."""
        for queue in self.queues.values():
            await queue.initialize()

    async def close_all(self):
        """Stop lease renewal on all queues."""
        for queue in self.queues.values():
            await queue.close()

    async def get_all_stats(self) -> dict:
        """Get stats for all queues."""
        stats = {}
        for name, queue in self.queues.items():
            stats[name] = await queue.get_stats()
        return stats
