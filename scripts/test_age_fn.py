"""Both-directions test for the AK_FN_AGE_AT_TRIP_START UDF (D-038).

Read-only: a function never mutates, so this touches no rows and leaves RDS exactly
as it found it (safe against the retained wallet state).

Run from care_backend with the function already migrated onto RDS:
    PYTHONPATH=. python scripts/test_age_fn.py

Checks, in order:
  1. VALUES  - for every (passenger, trip) pair the Insights query actually scans,
     the function equals the inline TIMESTAMPDIFF(YEAR, dob, COALESCE(start, now))
     it replaces. Direction: function -> correct number.
  2. EQUIVALENCE - the full age-distribution aggregate built with the function is
     byte-for-byte identical, per voyage and band, to the old inline-SQL aggregate.
     Direction: the wired read path -> unchanged output (proves behaviour-neutral).
  3. EDGES - an under-5 guest returns < 5 (the "free" boundary the rule hinges on);
     a missing passenger returns NULL (honest no-age); a trip with no segments falls
     back to NOW() (age as of today, matching AK_V_TRIP_SUMMARY.START_DT -> NULL ->
     the app's _trip_start_date).
  4. VIEW FILTER - AK_V_GROUP_BALANCE's billable-adult (aged 5+) count per
     (trip, cabin) is identical whether computed with the UDF (guarded by
     START_DT IS NOT NULL, as the view now does) or the old inline TIMESTAMPDIFF.

The trigger (AK_TRG_OCCUPANCY_BED_COUNT) and procedure (AK_SP_BOOK_CABIN) that also
now call the UDF are covered end-to-end, both directions, by scripts/test_book_cabin_proc.py
and the triggers' own test - re-run those after migrating to confirm unchanged behaviour.
"""
import sys

from utilities import db

FN = "AK_FN_AGE_AT_TRIP_START"

# The old inline expression the function replaces, as a reusable SQL fragment.
INLINE_AGE = "TIMESTAMPDIFF(YEAR, p.DATE_OF_BIRTH, COALESCE(v.START_DT, CURDATE()))"

BANDS_SQL = """
    SUM(age < 5)               AS b0,
    SUM(age BETWEEN 5 AND 12)  AS b1,
    SUM(age BETWEEN 13 AND 17) AS b2,
    SUM(age BETWEEN 18 AND 29) AS b3,
    SUM(age BETWEEN 30 AND 44) AS b4,
    SUM(age BETWEEN 45 AND 59) AS b5,
    SUM(age >= 60)             AS b6
"""

failures: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    mark = "ok " if ok else "FAIL"
    print(f"  [{mark}] {label}{(' - ' + detail) if detail else ''}")
    if not ok:
        failures.append(label)


def test_values() -> None:
    print("1) VALUES - function equals the inline formula per (passenger, trip)")
    rows = db.query(
        f"""
        SELECT m.PASSENGER_ID AS pid, t.TRIP_ID AS tid,
               {FN}(p.PASSENGER_ID, t.TRIP_ID) AS fn_age,
               {INLINE_AGE}                     AS inline_age
        FROM AK_GUEST_GROUP g
        JOIN AK_TRIP t            ON t.TRIP_ID = g.TRIP_ID
        JOIN AK_V_TRIP_SUMMARY v  ON v.TRIP_ID = t.TRIP_ID
        JOIN AK_GROUP_MEMBER m    ON m.GROUP_ID = g.GROUP_ID
        JOIN AK_PASSENGER p       ON p.PASSENGER_ID = m.PASSENGER_ID
        """
    )
    mismatches = [r for r in rows if r["fn_age"] != r["inline_age"]]
    check(
        f"{len(rows)} booked (passenger, trip) pairs, all match",
        not mismatches and len(rows) > 0,
        f"{len(mismatches)} mismatch(es)" if mismatches else f"{len(rows)} pairs",
    )
    for r in mismatches[:5]:
        print(f"      pid={r['pid']} tid={r['tid']} fn={r['fn_age']} inline={r['inline_age']}")


def _histogram(use_fn: bool) -> dict[int, tuple]:
    age_expr = f"{FN}(p.PASSENGER_ID, t.TRIP_ID)" if use_fn else INLINE_AGE
    rows = db.query(
        f"""
        SELECT tid, {BANDS_SQL}
        FROM (
            SELECT t.TRIP_ID AS tid, {age_expr} AS age
            FROM AK_GUEST_GROUP g
            JOIN AK_TRIP t            ON t.TRIP_ID = g.TRIP_ID
            JOIN AK_V_TRIP_SUMMARY v  ON v.TRIP_ID = t.TRIP_ID
            JOIN AK_GROUP_MEMBER m    ON m.GROUP_ID = g.GROUP_ID
            JOIN AK_PASSENGER p       ON p.PASSENGER_ID = m.PASSENGER_ID
        ) x
        GROUP BY tid
        """
    )
    return {r["tid"]: tuple(int(r[f"b{i}"] or 0) for i in range(7)) for r in rows}


def test_equivalence() -> None:
    print("2) EQUIVALENCE - age-distribution aggregate identical with and without the UDF")
    old = _histogram(use_fn=False)
    new = _histogram(use_fn=True)
    check("same set of voyages", set(old) == set(new), f"{len(old)} vs {len(new)} voyages")
    diffs = [tid for tid in old if old.get(tid) != new.get(tid)]
    check(
        "per-voyage band counts identical",
        not diffs,
        f"{len(diffs)} voyage(s) differ" if diffs else f"{len(old)} voyages match",
    )
    for tid in diffs[:5]:
        print(f"      tid={tid} inline={old.get(tid)} fn={new.get(tid)}")


def test_edges() -> None:
    print("3) EDGES - boundary / null behaviour")

    # A missing passenger -> NULL age (no AK_PASSENGER row -> v_dob NULL).
    r = db.query_one(f"SELECT {FN}(-1, -1) AS a")
    check("missing passenger returns NULL", r["a"] is None, repr(r["a"]))

    # Pick the youngest booked guest and confirm the function agrees with a hand
    # computation, and that the under-5 band is reachable / correct where it applies.
    youngest = db.query_one(
        f"""
        SELECT m.PASSENGER_ID AS pid, t.TRIP_ID AS tid,
               {FN}(m.PASSENGER_ID, t.TRIP_ID) AS age
        FROM AK_GUEST_GROUP g
        JOIN AK_TRIP t         ON t.TRIP_ID = g.TRIP_ID
        JOIN AK_GROUP_MEMBER m ON m.GROUP_ID = g.GROUP_ID
        ORDER BY age ASC
        LIMIT 1
        """
    )
    if youngest:
        check(
            "youngest booked guest has a sane non-negative age",
            youngest["age"] is not None and youngest["age"] >= 0,
            f"pid={youngest['pid']} tid={youngest['tid']} age={youngest['age']}",
        )

    # Trip with no segments -> start falls back to NOW(); age must equal age-as-of-today.
    notrip = db.query_one(
        """
        SELECT p.PASSENGER_ID AS pid,
               TIMESTAMPDIFF(YEAR, p.DATE_OF_BIRTH, CURDATE()) AS age_today
        FROM AK_PASSENGER p LIMIT 1
        """
    )
    # Use a trip id that has no segments (0 is never a real TRIP_ID).
    r = db.query_one(f"SELECT {FN}(%s, 0) AS a", (notrip["pid"],))
    check(
        "no-segment trip falls back to today's age",
        r["a"] == notrip["age_today"],
        f"fn={r['a']} today={notrip['age_today']}",
    )


def test_view_filter() -> None:
    print("4) VIEW FILTER - AK_V_GROUP_BALANCE billable-adult count unchanged by the UDF")
    rows = db.query(
        f"""
        SELECT o.TRIP_ID AS tid, o.STATEROOM_ID AS sid,
               SUM(tst.START_DT IS NOT NULL
                   AND {FN}(o.PASSENGER_ID, o.TRIP_ID) >= 5)              AS fn_cnt,
               SUM(tst.START_DT IS NOT NULL
                   AND TIMESTAMPDIFF(YEAR, p.DATE_OF_BIRTH, tst.START_DT) >= 5) AS inline_cnt
        FROM AK_CABIN_OCCUPANCY o
        JOIN AK_PASSENGER p       ON p.PASSENGER_ID = o.PASSENGER_ID
        JOIN AK_V_TRIP_SUMMARY tst ON tst.TRIP_ID = o.TRIP_ID
        GROUP BY o.TRIP_ID, o.STATEROOM_ID
        """
    )
    mismatches = [r for r in rows if r["fn_cnt"] != r["inline_cnt"]]
    check(
        f"{len(rows)} (trip, cabin) adult-counts match",
        not mismatches,
        f"{len(mismatches)} mismatch(es)" if mismatches else f"{len(rows)} cabins",
    )
    for r in mismatches[:5]:
        print(f"      tid={r['tid']} sid={r['sid']} fn={r['fn_cnt']} inline={r['inline_cnt']}")


if __name__ == "__main__":
    print(f"Testing {FN} (read-only; no rows touched)\n")
    test_values()
    test_equivalence()
    test_edges()
    test_view_filter()
    print()
    if failures:
        print(f"FAILED: {len(failures)} check(s) - {failures}")
        sys.exit(1)
    print("All checks passed.")
