"""
Tests for cross-process delivery in PersistentQueue.

The bot enqueues tasks and standalone workers (worker.py) consume them from
the same SQLite files. These tests stand in for those processes with separate
queue instances and real child processes; no Discord or Redis is involved.
"""

import asyncio
import json
import os
import sqlite3
import sys
import textwrap
import time
from pathlib import Path

import aiosqlite
import pytest

from core.persistent_queue import PersistentQueue, Task

REPO_ROOT = Path(__file__).resolve().parents[3]


def _task(idx: int = 0) -> Task:
    return Task(id=None, type="image", payload={"idx": idx}, user_id=42, created_at=time.time())


def _fast_queue(db_path: Path, **kwargs) -> PersistentQueue:
    kwargs.setdefault("poll_interval", 0.05)
    return PersistentQueue(str(db_path), **kwargs)


async def _status(db_path: Path, task_id: int) -> tuple:
    async with aiosqlite.connect(db_path) as db, db.execute(
        "SELECT status, lease_owner FROM tasks WHERE id = ?", (task_id,)
    ) as cursor:
        return await cursor.fetchone()


@pytest.mark.asyncio
class TestCrossInstanceDelivery:
    async def test_consumer_sees_task_put_by_another_instance(self, temp_data_dir: Path):
        """A worker waiting on its own instance receives the bot's later put()."""
        db_path = temp_data_dir / "image_queue.db"
        bot_side = _fast_queue(db_path)
        worker_side = _fast_queue(db_path)
        await bot_side.initialize()
        await worker_side.initialize()

        waiter = asyncio.create_task(worker_side.get())
        await asyncio.sleep(0.1)  # worker is idle before the task exists
        assert not waiter.done()

        task_id = await bot_side.put(_task(7))
        got = await asyncio.wait_for(waiter, timeout=3)

        assert got.id == task_id
        assert got.payload == {"idx": 7}
        status, owner = await _status(db_path, task_id)
        assert status == "processing"
        assert owner == worker_side.owner_id
        await worker_side.mark_done(got)
        await worker_side.close()

    async def test_each_task_claimed_once_across_instances(self, temp_data_dir: Path):
        db_path = temp_data_dir / "shared.db"
        producer = _fast_queue(db_path)
        consumers = [_fast_queue(db_path) for _ in range(3)]
        for q in [producer, *consumers]:
            await q.initialize()

        for i in range(30):
            await producer.put(_task(i))

        claimed: list[int] = []

        async def drain(q: PersistentQueue):
            while True:
                try:
                    t = await asyncio.wait_for(q.get(), timeout=0.5)
                except asyncio.TimeoutError:
                    return
                claimed.append(t.id)
                await q.mark_done(t)

        await asyncio.gather(*(drain(q) for q in consumers))

        assert len(claimed) == 30
        assert len(set(claimed)) == 30
        for q in consumers:
            await q.close()

    async def test_tasks_delivered_in_fifo_order(self, temp_data_dir: Path):
        db_path = temp_data_dir / "fifo.db"
        producer = _fast_queue(db_path)
        consumer = _fast_queue(db_path)
        ids = [await producer.put(_task(i)) for i in range(5)]

        got = []
        for _ in ids:
            t = await asyncio.wait_for(consumer.get(), timeout=2)
            got.append(t.id)
            await consumer.mark_done(t)
        assert got == ids
        await consumer.close()


@pytest.mark.asyncio
class TestLeases:
    async def test_starting_instance_does_not_reset_live_claims(self, temp_data_dir: Path):
        """A worker starting up must not re-queue a task another process is running."""
        db_path = temp_data_dir / "lease.db"
        running = _fast_queue(db_path)
        await running.put(_task())
        held = await running.get()

        late_starter = _fast_queue(db_path)
        await late_starter.initialize()

        status, owner = await _status(db_path, held.id)
        assert status == "processing"
        assert owner == running.owner_id
        assert late_starter.qsize() == 0
        await running.close()

    async def test_heartbeat_keeps_long_task_leased(self, temp_data_dir: Path):
        db_path = temp_data_dir / "heartbeat.db"
        running = _fast_queue(db_path, lease_seconds=0.3)
        await running.put(_task())
        held = await running.get()

        await asyncio.sleep(1.0)  # > 3 leases; heartbeat renews every 0.1s

        other = _fast_queue(db_path, lease_seconds=0.3)
        await other.initialize()
        assert await other._reclaim_expired() == 0
        status, owner = await _status(db_path, held.id)
        assert (status, owner) == ("processing", running.owner_id)
        await running.mark_done(held)
        await running.close()

    async def test_expired_claim_is_recovered_by_another_worker(self, temp_data_dir: Path):
        """If a worker dies mid-task, another worker picks the task up after the lease."""
        db_path = temp_data_dir / "crash.db"
        crashed = _fast_queue(db_path, lease_seconds=0.2)
        task_id = await crashed.put(_task())
        await crashed.get()
        await crashed.close()  # stops renewing, like a dead process

        survivor = _fast_queue(db_path, lease_seconds=0.2)
        await survivor.initialize()
        got = await asyncio.wait_for(survivor.get(), timeout=3)

        assert got.id == task_id
        status, owner = await _status(db_path, task_id)
        assert (status, owner) == ("processing", survivor.owner_id)
        await survivor.close()

    async def test_legacy_processing_rows_are_migrated_and_recovered(self, temp_data_dir: Path):
        """A database from the old schema gets the new columns and its stranded rows back."""
        db_path = temp_data_dir / "legacy.db"
        conn = sqlite3.connect(db_path)
        conn.execute("""
            CREATE TABLE tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT, type TEXT NOT NULL,
                payload TEXT NOT NULL, user_id INTEGER NOT NULL,
                created_at REAL NOT NULL, status TEXT DEFAULT 'pending',
                retries INTEGER DEFAULT 0)
        """)
        conn.execute(
            "INSERT INTO tasks (type, payload, user_id, created_at, status, retries) "
            "VALUES ('image', ?, 1, ?, 'processing', 0)",
            (json.dumps({"idx": 1}), time.time()),
        )
        conn.commit()
        conn.close()

        queue = _fast_queue(db_path)
        await queue.initialize()

        cols = {r[1] for r in sqlite3.connect(db_path).execute("PRAGMA table_info(tasks)")}
        assert {"available_at", "lease_owner", "lease_until"} <= cols
        got = await asyncio.wait_for(queue.get(), timeout=2)
        assert got.payload == {"idx": 1}
        await queue.close()


async def _row(db_path: Path, task_id: int) -> tuple:
    async with aiosqlite.connect(db_path) as db, db.execute(
        "SELECT status, retries, payload, lease_owner, lease_until, claim_token "
        "FROM tasks WHERE id = ?", (task_id,)
    ) as cursor:
        return await cursor.fetchone()


async def _stale_and_reclaimed(db_path: Path, max_retries: int = 3):
    """Worker A's lease expires mid-task and worker B reclaims the row."""
    a = _fast_queue(db_path, lease_seconds=0.2, max_retries=max_retries)
    b = _fast_queue(db_path, lease_seconds=0.2, max_retries=max_retries)
    await a.put(_task())
    stale = await a.get()
    await a.close()  # A stalls: no more lease renewal
    await asyncio.sleep(0.3)
    current = await asyncio.wait_for(b.get(), timeout=3)
    assert current.id == stale.id
    assert current.claim_token != stale.claim_token
    return a, b, stale, current


@pytest.mark.asyncio
class TestClaimOwnership:
    """A worker that lost its claim must not change the row for the new owner."""

    async def test_late_mark_done_leaves_new_claim_untouched(self, temp_data_dir: Path):
        db_path = temp_data_dir / "late_done.db"
        a, b, stale, current = await _stale_and_reclaimed(db_path)
        before = await _row(db_path, current.id)

        assert await a.mark_done(stale) is False
        assert await _row(db_path, current.id) == before
        assert before[0] == "processing" and before[3] == b.owner_id

        assert await b.mark_done(current) is True
        assert (await _row(db_path, current.id))[0] == "done"
        await b.close()

    async def test_late_retry_and_permanent_failure_leave_new_claim_untouched(
        self, temp_data_dir: Path
    ):
        """Both mark_failed branches: requeue (retries left) and permanent failure."""
        for max_retries, name in ((3, "late_retry.db"), (1, "late_fail.db")):
            db_path = temp_data_dir / name
            a, b, stale, current = await _stale_and_reclaimed(db_path, max_retries)
            before = await _row(db_path, current.id)

            assert await a.mark_failed(stale, "late error") is False
            assert await _row(db_path, current.id) == before, name
            assert stale.retries == 0  # nothing was recorded for the lost claim

            assert await b.mark_done(current) is True
            await b.close()

    async def test_expired_claim_cannot_finish_even_before_reclaim(self, temp_data_dir: Path):
        db_path = temp_data_dir / "expired.db"
        a = _fast_queue(db_path, lease_seconds=0.2)
        await a.put(_task())
        stale = await a.get()
        await a.close()
        await asyncio.sleep(0.3)

        assert await a.mark_done(stale) is False
        status = (await _row(db_path, stale.id))[0]
        assert status == "processing"  # left for the next reclaim

        b = _fast_queue(db_path, lease_seconds=0.2)
        again = await asyncio.wait_for(b.get(), timeout=3)
        assert again.id == stale.id
        await b.mark_done(again)
        await b.close()

    async def test_heartbeat_does_not_extend_a_reclaimed_claim(self, temp_data_dir: Path):
        db_path = temp_data_dir / "renew.db"
        a, b, stale, current = await _stale_and_reclaimed(db_path)
        before = await _row(db_path, current.id)

        await a.renew_leases()  # a late heartbeat from A

        assert await _row(db_path, current.id) == before
        assert stale.id not in a._held
        await b.mark_done(current)
        await b.close()


@pytest.mark.asyncio
class TestRetryBackoff:
    async def test_retry_is_not_delivered_before_backoff(self, temp_data_dir: Path):
        db_path = temp_data_dir / "backoff.db"
        queue = _fast_queue(db_path, max_backoff_seconds=1)
        await queue.put(_task())
        first = await queue.get()

        await queue.mark_failed(first, "boom")
        assert await queue._claim_next() is None  # still backing off

        started = time.monotonic()
        retry = await asyncio.wait_for(queue.get(), timeout=3)
        assert retry.id == first.id
        assert retry.retries == 1
        assert time.monotonic() - started >= 0.5
        await queue.close()

    async def test_retry_can_go_to_a_different_worker(self, temp_data_dir: Path):
        db_path = temp_data_dir / "retry_other.db"
        a = _fast_queue(db_path, max_backoff_seconds=0)
        b = _fast_queue(db_path, max_backoff_seconds=0)
        await a.put(_task())
        t = await a.get()
        await a.mark_failed(t, "transient")

        again = await asyncio.wait_for(b.get(), timeout=2)
        assert again.id == t.id
        assert again.retries == 1
        await a.close()
        await b.close()


CONSUMER_SCRIPT = textwrap.dedent("""
    import asyncio, sys
    from core.persistent_queue import PersistentQueue

    async def main(db_path, ready_path):
        q = PersistentQueue(db_path, poll_interval=0.05)
        await q.initialize()
        open(ready_path, "w").close()
        while True:
            try:
                t = await asyncio.wait_for(q.get(), timeout=2.0)
            except asyncio.TimeoutError:
                break
            print(t.id, flush=True)
            await q.mark_done(t)
        await q.close()

    asyncio.run(main(sys.argv[1], sys.argv[2]))
""")


@pytest.mark.asyncio
class TestSeparateProcesses:
    async def test_worker_processes_receive_tasks_put_after_they_started(self, temp_data_dir: Path):
        """Real OS processes stand in for jennifer-worker-* containers."""
        db_path = temp_data_dir / "image_queue.db"
        producer = _fast_queue(db_path)
        await producer.initialize()

        env = {**os.environ, "PYTHONPATH": str(REPO_ROOT)}
        procs, ready_files = [], []
        for n in range(2):
            ready = temp_data_dir / f"ready{n}"
            ready_files.append(ready)
            procs.append(await asyncio.create_subprocess_exec(
                sys.executable, "-c", CONSUMER_SCRIPT, str(db_path), str(ready),
                cwd=str(temp_data_dir), env=env,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            ))

        deadline = time.monotonic() + 20
        while not all(f.exists() for f in ready_files):
            assert time.monotonic() < deadline, "worker processes did not start"
            await asyncio.sleep(0.05)

        # Queue only after both workers are idle, like the bot does at runtime.
        ids = [await producer.put(_task(i)) for i in range(20)]

        seen: list[int] = []
        for proc in procs:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=30)
            assert proc.returncode == 0, err.decode()
            seen += [int(line) for line in out.decode().split()]

        assert sorted(seen) == sorted(ids)  # every task, exactly once
        stats = await producer.get_stats()
        assert stats["done"] == 20
        assert stats["pending"] == stats["processing"] == 0
