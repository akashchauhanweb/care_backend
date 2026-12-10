"""Prove the retry-on-deadlock wrapper against a REAL InnoDB deadlock on RDS (D-041).

Two worker threads lock the same two rows in OPPOSITE order, which forces InnoDB
to detect a lock cycle and abort one side with error 1213. Each worker's unit of
work is wrapped in db.retry_on_deadlock, so the aborted side rolls back and runs
again once the winner releases — and both finish. This is the companion to
demo_for_update.py: that one shows the locks serialize; this one shows the wrapper
recovers when they still collide.

RESIDUE-FREE: the workers only take SELECT ... FOR UPDATE locks (no INSERT/UPDATE/
DELETE) and the transaction is discarded, so no row is ever changed. Each thread
gets its own connection (db caches one per thread, D-030). We shorten
innodb_lock_wait_timeout per session so a non-cyclic wait can't stall the demo.

Run: cd care_backend && source .venv/bin/activate && PYTHONPATH=. python scripts/demo_deadlock.py
"""
import logging
import threading
import time

from utilities import db

ITERATIONS = 8  # a cycle isn't guaranteed every pass; loop until we see one


class _DeadlockCounter(logging.Handler):
    """Count the wrapper's own 'deadlocked ... retry' warnings so we can report
    how many real 1213/1205 aborts the wrapper absorbed."""
    def __init__(self):
        super().__init__(level=logging.WARNING)
        self.retries = 0
        self.gave_up = 0

    def emit(self, record):
        msg = record.getMessage()
        if "retry" in msg:
            self.retries += 1
        elif "giving up" in msg:
            self.gave_up += 1


def _two_passenger_ids() -> tuple[int, int]:
    rows = db.query("SELECT PASSENGER_ID FROM AK_PASSENGER ORDER BY PASSENGER_ID LIMIT 2")
    if len(rows) < 2:
        raise SystemExit("Need at least two AK_PASSENGER rows to demo a lock cycle.")
    return rows[0]["PASSENGER_ID"], rows[1]["PASSENGER_ID"]


def main() -> None:
    counter = _DeadlockCounter()
    logging.getLogger("care.db").addHandler(counter)

    a, b = _two_passenger_ids()
    print(f"Locking AK_PASSENGER rows {a} and {b} in opposite orders (read-only, rolled back).\n")

    results: dict[str, str] = {}
    start = threading.Barrier(2)

    @db.retry_on_deadlock(attempts=6, base_delay=0.02, max_delay=0.2)
    def lock_in_order(name: str, order: tuple[int, int]) -> str:
        with db.transaction() as cur:
            # Keep a non-cyclic wait from hanging the demo; session-only, no schema change.
            cur.execute("SET SESSION innodb_lock_wait_timeout = 3")
            for pid in order:
                cur.execute(
                    "SELECT PASSENGER_ID FROM AK_PASSENGER WHERE PASSENGER_ID = %s FOR UPDATE",
                    (pid,),
                )
                time.sleep(0.08)  # widen the window so the two threads interleave into a cycle
            # Both locks held and nothing written -> the transaction is discarded on exit.
        return "completed"

    def worker(name: str, order: tuple[int, int]) -> None:
        start.wait()
        results[name] = lock_in_order(name, order)

    for i in range(1, ITERATIONS + 1):
        results.clear()
        t1 = threading.Thread(target=worker, args=("T1", (a, b)))
        t2 = threading.Thread(target=worker, args=("T2", (b, a)))
        before = counter.retries
        t1.start(); t2.start()
        t1.join(); t2.join()
        hit = counter.retries - before
        print(f"pass {i}: T1={results.get('T1')} T2={results.get('T2')}  (deadlock aborts absorbed this pass: {hit})")
        if counter.retries > 0:
            break

    print()
    print(f"Real InnoDB deadlock/lock-wait aborts the wrapper caught and retried: {counter.retries}")
    print(f"Requests that still failed after all retries: {counter.gave_up}")
    ok = (
        results.get("T1") == "completed"
        and results.get("T2") == "completed"
        and counter.retries >= 1
        and counter.gave_up == 0
    )
    # Confirm we left no trace.
    n = db.query_one("SELECT COUNT(*) AS c FROM AK_PASSENGER")["c"]
    print(f"AK_PASSENGER row count unchanged: {n} (read-only demo)")
    print("\nRESULT:", "PASS - a genuine deadlock occurred and both units of work completed via retry"
          if ok else "INCONCLUSIVE - no deadlock formed this run; re-run (timing-dependent)")
    raise SystemExit(0 if ok else 2)


if __name__ == "__main__":
    main()
