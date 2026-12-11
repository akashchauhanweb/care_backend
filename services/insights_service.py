"""Insights (bonus tier) - an ADMIN-only analytics surface.

Two parts, both read-only and both reusing the derived SQL views where natural:

  GET /insights/overview        Server-computed aggregates for the main dashboard
                                panel (KPI tiles, cabin fill, collections trend,
                                guest age distribution, demand, booking-party mix)
                                plus the billing headline used by the admin home.

  GET /insights/analytics       Catalog of the business-analysis questions: each is
                                a fixed, named SQL statement with its business
                                question, the SQL technique it demonstrates, an
                                explanation, and the SQL text (for display only).
  GET /insights/analytics/{key} Execute ONE named query, chosen BY KEY.

SECURITY - named-query whitelist. The UI never sends SQL. Every analytics query is
stored server-side in the ANALYTICS registry below and is only ever run by looking it
up with the key the client passes; an unknown key is a 404. So the client can pick
which pre-written, reviewed query to run, but can never supply or alter SQL. The SQL
text returned by /insights/analytics is for on-screen display only - it is not an
input and is never executed from the client side.

All routes are ADMIN-only. Revenue framing is billing only - money collected, money
pending, and total business booked - never profit or cost.
"""
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, status

from utilities import db
from utilities.rbac import CurrentUser, require_permission

router = APIRouter(prefix="/insights", tags=["insights"])
require_admin = require_permission("ADMIN")


def _run_fixed(sql: str) -> list[dict]:
    """Run a query with NO bound parameters. We pass args=None so PyMySQL executes
    the SQL verbatim and does not treat a literal '%' (e.g. in a DATE_FORMAT spec or
    a 'Fill %' column alias) as a parameter placeholder. Safe because the SQL is
    fixed and server-side only - never client input."""
    conn = db.get_connection()
    with conn.cursor() as cur:
        cur.execute(sql)
        return cur.fetchall()


def _month_label(ym: str) -> str:
    try:
        return datetime.strptime(ym, "%Y-%m").strftime("%b %Y")
    except ValueError:
        return ym


# =========================================================================== #
# Main panel - server-computed aggregates
# =========================================================================== #
@router.get("/overview")
def overview(_: CurrentUser = Depends(require_admin)):
    # Headline billing band (from the group-balance view): total business booked,
    # money collected (payments net of refunds), and money still pending. Used by
    # the admin home dashboard.
    head = db.query_one(
        """
        SELECT COALESCE(SUM(CHARGES_TOTAL), 0)                  AS business_done,
               COALESCE(SUM(PAYMENTS_TOTAL - REFUNDS_TOTAL), 0) AS collected,
               COALESCE(SUM(BALANCE_DUE), 0)                    AS pending,
               SUM(BALANCE_DUE > 0)                             AS groups_with_balance,
               COUNT(*)                                         AS groups_total
        FROM AK_V_GROUP_BALANCE
        """
    )

    # Fleet KPI tiles.
    fleet = db.query_one(
        """
        SELECT COUNT(*)                            AS voyages,
               COALESCE(SUM(PRICED_CABIN_COUNT), 0) AS cabins_offered,
               COALESCE(SUM(BOOKED_CABIN_COUNT), 0) AS cabins_booked
        FROM AK_V_TRIP_SUMMARY
        """
    )
    guests_booked = db.query_one("SELECT COUNT(*) AS c FROM AK_CABIN_OCCUPANCY")["c"]
    offered = int(fleet["cabins_offered"] or 0)
    booked = int(fleet["cabins_booked"] or 0)
    kpis = {
        "voyages": int(fleet["voyages"] or 0),
        "cabins_offered": offered,
        "cabins_booked": booked,
        "fill_pct": round(booked / offered * 100) if offered else 0,
        "guests_booked": int(guests_booked or 0),
    }

    # Canonical voyage set for the per-voyage charts: "locked" (on-sale) voyages,
    # i.e. those with an itinerary (segments) AND priced cabins - the same rule the
    # app uses to mark a trip ON_SALE vs DRAFT. Voyages still in planning (draft) are
    # excluded here; planning_voyages tells the UI how many are hidden. Both the cabin
    # fill and age-distribution charts iterate THIS list, so they always match.
    voyages = _run_fixed(
        """
        SELECT TRIP_ID AS tid, TRIP_NAME AS trip_name, SHIP_NAME AS ship_name,
               START_DT AS start_dt, NIGHTS AS nights,
               PRICED_CABIN_COUNT AS priced, BOOKED_CABIN_COUNT AS booked
        FROM AK_V_TRIP_SUMMARY
        WHERE SEGMENT_COUNT > 0 AND PRICED_CABIN_COUNT > 0
        ORDER BY START_DT, TRIP_NAME
        """
    )
    total_trips = int(db.query_one("SELECT COUNT(*) AS c FROM AK_TRIP")["c"])
    planning_voyages = total_trips - len(voyages)
    occupancy = [
        {
            "trip_name": v["trip_name"], "ship_name": v["ship_name"], "start_dt": v["start_dt"],
            "nights": v["nights"], "priced": v["priced"], "booked": v["booked"],
        }
        for v in voyages
    ]

    # Collections over time - payments (net of refunds) by month.
    coll_rows = _run_fixed(
        """
        SELECT DATE_FORMAT(PAYMENT_DATE, '%Y-%m') AS ym,
               SUM(CASE WHEN PAYMENT_TYPE = 'PAYMENT' THEN AMOUNT_USD ELSE 0 END) AS payments,
               SUM(CASE WHEN PAYMENT_TYPE = 'REFUND'  THEN AMOUNT_USD ELSE 0 END) AS refunds
        FROM AK_PAYMENT
        GROUP BY ym
        ORDER BY ym
        """
    )
    collections = [
        {
            "ym": r["ym"],
            "label": _month_label(r["ym"]),
            "net": float((r["payments"] or 0) - (r["refunds"] or 0)),
        }
        for r in coll_rows
    ]

    # Guest age distribution per voyage - booked guests bucketed by age at the
    # voyage start. age_by_voyage drives the per-voyage stacked bars; age_hist is the
    # same guests summed across all voyages. (Both measure booked guests, so the two
    # toggle views stay consistent.)
    # Age at trip start comes from the AK_FN_AGE_AT_TRIP_START UDF (the single SQL
    # source for that rule, D-038) - identical to the old inline
    # TIMESTAMPDIFF(YEAR, dob, COALESCE(AK_V_TRIP_SUMMARY.START_DT, CURDATE())).
    bands = ["Under 5", "5–12", "13–17", "18–29", "30–44", "45–59", "60+"]
    age_rows = _run_fixed(
        """
        SELECT tid,
               SUM(age < 5)               AS b0,
               SUM(age BETWEEN 5 AND 12)  AS b1,
               SUM(age BETWEEN 13 AND 17) AS b2,
               SUM(age BETWEEN 18 AND 29) AS b3,
               SUM(age BETWEEN 30 AND 44) AS b4,
               SUM(age BETWEEN 45 AND 59) AS b5,
               SUM(age >= 60)             AS b6
        FROM (
            SELECT t.TRIP_ID AS tid,
                   AK_FN_AGE_AT_TRIP_START(p.PASSENGER_ID, t.TRIP_ID) AS age
            FROM AK_GUEST_GROUP g
            JOIN AK_TRIP t            ON t.TRIP_ID = g.TRIP_ID
            JOIN AK_GROUP_MEMBER m    ON m.GROUP_ID = g.GROUP_ID
            JOIN AK_PASSENGER p       ON p.PASSENGER_ID = m.PASSENGER_ID
        ) x
        GROUP BY tid
        """
    )
    age_map = {r["tid"]: [int(r[f"b{i}"] or 0) for i in range(7)] for r in age_rows}
    # Same voyage set and order as `occupancy` so the two charts line up exactly.
    age_by_voyage = [
        {
            "trip": v["trip_name"],
            "label": str(v["trip_name"]).replace("Voyage ", "V"),
            "counts": age_map.get(v["tid"], [0] * 7),
        }
        for v in voyages
    ]
    age_hist = [
        {"band": bands[i], "count": sum(x["counts"][i] for x in age_by_voyage)}
        for i in range(7)
    ]

    # Entertainment demand - guests booked onto each activity (capacity/staffing).
    demand = db.query(
        """
        SELECT e.ENTERTAINMENT_NAME AS activity, COUNT(rg.PASSENGER_ID) AS guests
        FROM AK_ENTERTAINMENT e
        LEFT JOIN AK_ENT_RESERVATION r       ON r.ENTERTAINMENT_ID = e.ENTERTAINMENT_ID
        LEFT JOIN AK_ENT_RESERVATION_GUEST rg ON rg.RESERVATION_ID = r.RESERVATION_ID
        GROUP BY e.ENTERTAINMENT_ID, e.ENTERTAINMENT_NAME
        HAVING guests > 0
        ORDER BY guests DESC, activity
        LIMIT 8
        """
    )

    # Package adoption by category - distinct guests holding each category.
    adoption = db.query(
        """
        SELECT pk.PACKAGE_CATEGORY AS category, COUNT(DISTINCT pp.PASSENGER_ID) AS holders
        FROM AK_PACKAGE pk
        LEFT JOIN AK_PASSENGER_PACKAGE pp ON pp.PACKAGE_ID = pk.PACKAGE_ID
        GROUP BY pk.PACKAGE_CATEGORY
        ORDER BY holders DESC, category
        """
    )

    # Booking-party mix - groups and guests by party type.
    group_mix = db.query(
        """
        SELECT COALESCE(g.GROUP_TYPE, 'Unspecified') AS group_type,
               COUNT(*)                              AS group_count,
               SUM(m.cnt)                            AS guests
        FROM AK_GUEST_GROUP g
        JOIN (SELECT GROUP_ID, COUNT(*) AS cnt FROM AK_GROUP_MEMBER GROUP BY GROUP_ID) m
          ON m.GROUP_ID = g.GROUP_ID
        GROUP BY COALESCE(g.GROUP_TYPE, 'Unspecified')
        ORDER BY group_count DESC, group_type
        """
    )

    return {
        "success": True,
        "data": {
            "headline": head,
            "kpis": kpis,
            "planning_voyages": planning_voyages,
            "occupancy": occupancy,
            "collections": collections,
            "age_bands": bands,
            "age_hist": age_hist,
            "age_by_voyage": age_by_voyage,
            "entertainment_demand": demand,
            "package_adoption": adoption,
            "group_mix": group_mix,
        },
    }


# =========================================================================== #
# Business Analytics - fixed, named, whitelisted queries
# =========================================================================== #
# Each entry: the business question, the SQL technique it demonstrates, a plain
# explanation, and the SQL. The SQL is NEVER taken from the client - the client
# passes only the key; this dict is the single place a query can come from.
ANALYTICS: dict[str, dict] = {
    "roster_by_voyage": {
        "title": "Group roster by voyage",
        "question": "Which booking parties are sailing on which voyage and ship, and who leads each?",
        "technique": "Join of 5 tables",
        "explanation": "Joins groups, trips, ships and the lead member to the passenger to give operations a single roster of who is sailing where, with each party's guest count.",
        "sql": """
            SELECT g.GROUP_NAME                                   AS `Group`,
                   t.TRIP_NAME                                    AS Voyage,
                   s.SHIP_NAME                                    AS Ship,
                   CONCAT(p.FIRST_NAME, ' ', p.LAST_NAME)         AS `Lead`,
                   (SELECT COUNT(*) FROM AK_GROUP_MEMBER gm
                     WHERE gm.GROUP_ID = g.GROUP_ID)              AS Guests
            FROM AK_GUEST_GROUP g
            JOIN AK_TRIP t        ON t.TRIP_ID = g.TRIP_ID
            JOIN AK_SHIP s        ON s.SHIP_ID = t.SHIP_ID
            JOIN AK_GROUP_MEMBER m ON m.GROUP_ID = g.GROUP_ID AND m.IS_LEAD = 'T'
            JOIN AK_PASSENGER p   ON p.PASSENGER_ID = m.PASSENGER_ID
            ORDER BY s.SHIP_NAME, t.TRIP_NAME, g.GROUP_NAME
        """,
    },
    "guests_without_package": {
        "title": "Guests with no package (upsell list)",
        "question": "Which guests have not bought any package yet?",
        "technique": "Multi-row subquery (NOT IN)",
        "explanation": "Finds passengers whose id is NOT IN the set of passengers that hold any package, the upsell list for beverage, internet or dining add-ons.",
        "sql": """
            SELECT CONCAT(p.FIRST_NAME, ' ', p.LAST_NAME)              AS Guest,
                   p.EMAIL                                             AS Email,
                   TIMESTAMPDIFF(YEAR, p.DATE_OF_BIRTH, CURDATE())     AS Age
            FROM AK_PASSENGER p
            WHERE p.PASSENGER_ID NOT IN (
                SELECT DISTINCT PASSENGER_ID FROM AK_PASSENGER_PACKAGE
            )
            ORDER BY Age DESC, Guest
        """,
    },
    "top_account_per_voyage": {
        "title": "Largest account on each voyage",
        "question": "On each voyage, which group has the highest outstanding balance?",
        "technique": "Correlated subquery",
        "explanation": "For each group, compares its balance to the MAX balance among groups on the SAME voyage (the subquery references the outer row's trip), the biggest collections target per sailing.",
        "sql": """
            SELECT t.TRIP_NAME         AS Voyage,
                   g.GROUP_NAME        AS `Top account`,
                   gb.BALANCE_DUE      AS `Balance due`
            FROM AK_GUEST_GROUP g
            JOIN AK_TRIP t           ON t.TRIP_ID = g.TRIP_ID
            JOIN AK_V_GROUP_BALANCE gb ON gb.GROUP_ID = g.GROUP_ID
            WHERE gb.BALANCE_DUE > 0
              AND gb.BALANCE_DUE = (
                  SELECT MAX(gb2.BALANCE_DUE)
                  FROM AK_V_GROUP_BALANCE gb2
                  JOIN AK_GUEST_GROUP g2 ON g2.GROUP_ID = gb2.GROUP_ID
                  WHERE g2.TRIP_ID = g.TRIP_ID
              )
            ORDER BY `Balance due` DESC
        """,
    },
    "gateway_ports": {
        "title": "Gateway ports",
        "question": "Which ports do we use as an embarkation or a disembarkation point?",
        "technique": "SET operator (UNION)",
        "explanation": "The set of embarkation ports UNION the set of disembarkation ports (derived from the trip-summary view), the port footprint operations must staff and provision.",
        "sql": """
            SELECT UPPER(po.PORT_NAME) AS Port, 'Embarkation' AS Role
            FROM AK_PORT po
            WHERE po.PORT_ID IN (SELECT START_PORT_ID FROM AK_V_TRIP_SUMMARY WHERE START_PORT_ID IS NOT NULL)
            UNION
            SELECT UPPER(po.PORT_NAME) AS Port, 'Disembarkation' AS Role
            FROM AK_PORT po
            WHERE po.PORT_ID IN (SELECT END_PORT_ID FROM AK_V_TRIP_SUMMARY WHERE END_PORT_ID IS NOT NULL)
            ORDER BY Port, Role
        """,
    },
    "package_adoption": {
        "title": "Package adoption by category",
        "question": "What share of guests holds a package in each category?",
        "technique": "Inline view / WITH clause",
        "explanation": "A WITH clause counts distinct holders per package category, then divides by the total guest count to give an adoption rate, showing which product lines are landing.",
        "sql": """
            WITH holders AS (
                SELECT pk.PACKAGE_CATEGORY            AS category,
                       COUNT(DISTINCT pp.PASSENGER_ID) AS holders
                FROM AK_PACKAGE pk
                LEFT JOIN AK_PASSENGER_PACKAGE pp ON pp.PACKAGE_ID = pk.PACKAGE_ID
                GROUP BY pk.PACKAGE_CATEGORY
            ),
            base AS (SELECT COUNT(*) AS total FROM AK_PASSENGER)
            SELECT h.category                                   AS Category,
                   h.holders                                    AS Holders,
                   ROUND(100 * h.holders / NULLIF(b.total, 0), 1) AS `Adoption %`
            FROM holders h CROSS JOIN base b
            ORDER BY h.holders DESC, Category
        """,
    },
    "top_voyages_booked": {
        "title": "Top 5 voyages by cabins booked",
        "question": "Which voyages have sold the most cabins?",
        "technique": "Top-N query (ORDER BY with LIMIT)",
        "explanation": "Ranks voyages by cabins booked (with the fill rate against cabins offered) and keeps the top five, the best-selling sailings.",
        "sql": """
            SELECT t.TRIP_NAME                                             AS Voyage,
                   s.SHIP_NAME                                             AS Ship,
                   v.BOOKED_CABIN_COUNT                                    AS `Cabins booked`,
                   v.PRICED_CABIN_COUNT                                    AS `Cabins offered`,
                   ROUND(100 * v.BOOKED_CABIN_COUNT / NULLIF(v.PRICED_CABIN_COUNT, 0), 0) AS `Fill %`
            FROM AK_V_TRIP_SUMMARY v
            JOIN AK_TRIP t ON t.TRIP_ID = v.TRIP_ID
            JOIN AK_SHIP s ON s.SHIP_ID = v.SHIP_ID
            ORDER BY v.BOOKED_CABIN_COUNT DESC, `Fill %` DESC, Voyage
            LIMIT 5
        """,
    },
}


def _catalog_entry(key: str) -> dict:
    e = ANALYTICS[key]
    return {
        "key": key,
        "title": e["title"],
        "question": e["question"],
        "technique": e["technique"],
        "explanation": e["explanation"],
        "sql": " ".join(e["sql"].split()),  # collapse whitespace for display
    }


@router.get("/analytics")
def list_analytics(_: CurrentUser = Depends(require_admin)):
    """The catalog of named questions (metadata + SQL text for display only)."""
    return {"success": True, "data": [_catalog_entry(k) for k in ANALYTICS]}


@router.get("/analytics/{key}")
def run_analytics(key: str, _: CurrentUser = Depends(require_admin)):
    """Execute ONE whitelisted query, chosen by key. The client never sends SQL."""
    entry = ANALYTICS.get(key)
    if entry is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Unknown analytics query")
    rows = _run_fixed(entry["sql"])  # fixed SQL from the registry; no client input
    columns = list(rows[0].keys()) if rows else []
    return {
        "success": True,
        "data": {
            "key": key,
            "title": entry["title"],
            "columns": columns,
            "rows": rows,
            "row_count": len(rows),
        },
    }
