"""Generate transparent operational alerts from the DW and inventory CSV."""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[2]
DEFAULT_INVENTORY = ROOT / "data" / "processed" / "drug_inventory.csv"


BED_ALERTS_SQL = """
WITH latest AS (
    -- Anchor on the last admission date, not MAX(date) in fact_bed_occupancy:
    -- dim_date trails past the last admission (late discharge/bill dates), so
    -- the absolute last calendar day is a near-empty tail day (1/415 beds).
    -- Same anchor as the dashboard (src/app/queries.py).
    SELECT MAX(d.full_date) AS full_date
    FROM dw.fact_admission a
    JOIN dw.dim_date d ON d.date_key = a.admission_date_key
), ward_snapshot AS (
    SELECT w.ward_id, w.ward_name, d.full_date,
           SUM(f.occupied_bed_count)::INT AS occupied_beds,
           SUM(f.available_bed_count)::INT AS available_beds,
           SUM(f.capacity_bed_count)::INT AS capacity_beds
    FROM dw.fact_bed_occupancy f
    JOIN dw.dim_date d ON d.date_key = f.date_key
    JOIN dw.dim_ward w ON w.ward_key = f.ward_key
    CROSS JOIN latest l
    WHERE d.full_date = l.full_date
    GROUP BY w.ward_id, w.ward_name, d.full_date
), daily AS (
    -- Each ward's own daily occupancy over the 365 days before the snapshot,
    -- used as a relative baseline: absolute thresholds (70% / 85%) say
    -- nothing for a hospital whose wards never get that full, but a ward
    -- running above its own usual level still deserves a look.
    SELECT w.ward_id, d.full_date,
           SUM(f.occupied_bed_count)::NUMERIC / NULLIF(SUM(f.capacity_bed_count), 0) AS rate
    FROM dw.fact_bed_occupancy f
    JOIN dw.dim_date d ON d.date_key = f.date_key
    JOIN dw.dim_ward w ON w.ward_key = f.ward_key
    CROSS JOIN latest l
    WHERE d.full_date >= l.full_date - 365
      AND d.full_date < l.full_date
    GROUP BY w.ward_id, d.full_date
), baseline AS (
    SELECT ward_id,
           PERCENTILE_CONT(0.9) WITHIN GROUP (ORDER BY rate) AS p90_rate_365d,
           AVG(rate) AS avg_rate_365d
    FROM daily
    GROUP BY ward_id
)
SELECT s.ward_id, s.ward_name, s.full_date, s.occupied_beds, s.available_beds,
       s.capacity_beds,
       s.occupied_beds::NUMERIC / NULLIF(s.capacity_beds, 0) AS occupancy_rate,
       b.avg_rate_365d, b.p90_rate_365d
FROM ward_snapshot s
LEFT JOIN baseline b ON b.ward_id = s.ward_id
ORDER BY occupancy_rate DESC NULLS LAST, s.ward_name
"""


OCCUPANCY_HISTORY_SQL = """
WITH latest AS (
    -- Anchor on the last admission date, not MAX(date) in fact_bed_occupancy:
    -- dim_date trails past the last admission (late discharge/bill dates), so
    -- the absolute last calendar day is a near-empty tail day (1/415 beds).
    -- Same anchor as the dashboard (src/app/queries.py).
    SELECT MAX(d.full_date) AS full_date
    FROM dw.fact_admission a
    JOIN dw.dim_date d ON d.date_key = a.admission_date_key
)
SELECT w.ward_id, w.ward_name, d.full_date,
       SUM(f.occupied_bed_count)::NUMERIC / NULLIF(SUM(f.capacity_bed_count), 0) AS occupancy_rate
FROM dw.fact_bed_occupancy f
JOIN dw.dim_date d ON d.date_key = f.date_key
JOIN dw.dim_ward w ON w.ward_key = f.ward_key
CROSS JOIN latest l
WHERE d.full_date <= l.full_date
GROUP BY w.ward_id, w.ward_name, d.full_date
ORDER BY w.ward_id, d.full_date
"""


AREA_ATTENTION_SQL = """
WITH latest AS (
    -- Anchor on the last admission date, not MAX(date) in fact_bed_occupancy:
    -- dim_date trails past the last admission (late discharge/bill dates), so
    -- the absolute last calendar day is a near-empty tail day (1/415 beds).
    -- Same anchor as the dashboard (src/app/queries.py).
    SELECT MAX(d.full_date) AS full_date
    FROM dw.fact_admission a
    JOIN dw.dim_date d ON d.date_key = a.admission_date_key
), occupancy AS (
    SELECT w.ward_id,
           SUM(f.occupied_bed_count)::INT AS occupied_beds,
           SUM(f.capacity_bed_count)::INT AS capacity_beds
    FROM dw.fact_bed_occupancy f
    JOIN dw.dim_date d ON d.date_key = f.date_key
    JOIN dw.dim_ward w ON w.ward_key = f.ward_key
    CROSS JOIN latest l
    WHERE d.full_date = l.full_date
    GROUP BY w.ward_id
), admissions AS (
    SELECT w.ward_id,
           SUM(f.admission_count)::INT AS admissions_in_window,
           AVG(f.length_of_stay_days)::NUMERIC(10,2) AS avg_length_of_stay_days
    FROM dw.fact_admission f
    JOIN dw.dim_date d ON d.date_key = f.admission_date_key
    JOIN dw.dim_ward w ON w.ward_key = f.ward_key
    CROSS JOIN latest l
    WHERE d.full_date > l.full_date - (%(lookback_days)s * INTERVAL '1 day')
      AND d.full_date <= l.full_date
    GROUP BY w.ward_id
), staffing AS (
    SELECT w.ward_id, SUM(f.assignment_count)::INT AS staff_assignments
    FROM dw.fact_staff_assignment f
    JOIN dw.dim_ward w ON w.ward_key = f.ward_key
    GROUP BY w.ward_id
), metrics AS (
    -- One row per ward (durable ward_id), using the current SCD2 version for
    -- descriptive columns; facts from every version roll up via ward_id.
    SELECT w.ward_key, w.ward_id, w.ward_name,
           COALESCE(o.occupied_beds, 0) AS occupied_beds,
           COALESCE(o.capacity_beds, 0) AS capacity_beds,
           CASE WHEN COALESCE(o.capacity_beds, 0) = 0 THEN NULL
                ELSE o.occupied_beds::NUMERIC / o.capacity_beds END AS occupancy_rate,
           COALESCE(a.admissions_in_window, 0) AS admissions_in_window,
           a.avg_length_of_stay_days,
           COALESCE(s.staff_assignments, 0) AS staff_assignments
    FROM dw.dim_ward w
    LEFT JOIN occupancy o ON o.ward_id = w.ward_id
    LEFT JOIN admissions a ON a.ward_id = w.ward_id
    LEFT JOIN staffing s ON s.ward_id = w.ward_id
    WHERE w.is_current
), baselines AS (
    SELECT AVG(admissions_in_window)::NUMERIC AS avg_admissions,
           AVG(avg_length_of_stay_days)::NUMERIC AS avg_length_of_stay,
           AVG(staff_assignments)::NUMERIC AS avg_staff_assignments
    FROM metrics
), flags AS (
    SELECT m.*, l.full_date AS snapshot_date,
           COALESCE(m.occupancy_rate >= %(occupancy_threshold)s, FALSE) AS high_occupancy_flag,
           COALESCE(m.admissions_in_window > b.avg_admissions, FALSE) AS high_admissions_flag,
           COALESCE(m.avg_length_of_stay_days > b.avg_length_of_stay, FALSE) AS long_stay_flag,
           COALESCE(m.staff_assignments < b.avg_staff_assignments, FALSE) AS low_staffing_flag
    FROM metrics m
    CROSS JOIN baselines b
    CROSS JOIN latest l
)
SELECT *,
       (high_occupancy_flag::INT + high_admissions_flag::INT +
        long_stay_flag::INT + low_staffing_flag::INT) AS attention_score
FROM flags
ORDER BY attention_score DESC, occupancy_rate DESC NULLS LAST, ward_name
"""


def _rows(cursor: Any) -> list[dict[str, Any]]:
    columns = [column.name for column in cursor.description]
    return [dict(zip(columns, row)) for row in cursor.fetchall()]


DEFAULT_WATCH = 0.70
DEFAULT_HIGH = 0.85
DEFAULT_MIN_SCORE = 2


def _rate(value: Any) -> float | None:
    """NUMERIC from PostgreSQL arrives as Decimal; compare as a rounded float so a
    rate of exactly 0.40 counts as reaching a 0.40 threshold."""
    return None if value is None else round(float(value), 9)


def _check_thresholds(watch: float, high: float) -> None:
    if not 0 < watch < high <= 1:
        raise ValueError("thresholds must satisfy 0 < watch < high <= 1")


def get_bed_occupancy_alerts(
    connection: Any,
    watch: float = DEFAULT_WATCH,
    high: float = DEFAULT_HIGH,
) -> list[dict[str, Any]]:
    """Return the latest occupancy snapshot classified by the M1 thresholds.

    watch/high default to the M1 values (70% / 85%) and can be changed for
    what-if analysis. Each row also carries the ward's own 365-day baseline
    (average and 90th percentile of its daily occupancy) and
    reaches_own_p90 = today's rate is at or above that ward's usual high level
    (only ~10% of its days in the past year were this full).
    """
    _check_thresholds(watch, high)
    with connection.cursor() as cursor:
        cursor.execute(BED_ALERTS_SQL)
        results = _rows(cursor)

    for row in results:
        rate = _rate(row["occupancy_rate"])
        if rate is None:
            row["alert_level"] = "NO_CAPACITY_DATA"
        elif rate < watch:
            row["alert_level"] = "NORMAL"
        elif rate < high:
            row["alert_level"] = "WATCH"
        else:
            row["alert_level"] = "HIGH_PRESSURE"
        p90 = _rate(row.get("p90_rate_365d"))
        row["reaches_own_p90"] = rate is not None and p90 is not None and rate >= p90
    return results


def get_occupancy_history(connection: Any) -> list[dict[str, Any]]:
    """Daily occupancy rate of every ward over the whole history (for what-if analysis)."""
    with connection.cursor() as cursor:
        cursor.execute(OCCUPANCY_HISTORY_SQL)
        return _rows(cursor)


def threshold_sensitivity(
    history: list[dict[str, Any]], thresholds: list[float]
) -> list[dict[str, Any]]:
    """For each candidate threshold: how many ward-days and how many wards reach it."""
    out = []
    for t in thresholds:
        hits = [r for r in history if r["occupancy_rate"] is not None and _rate(r["occupancy_rate"]) >= t]
        out.append({
            "threshold": t,
            "ward_days": len(hits),
            "wards": len({r["ward_id"] for r in hits}),
        })
    return out


def attention_sensitivity(area_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """How many wards Rule 3 would flag for each possible minimum score (1-4)."""
    return [
        {"min_score": k, "flagged_wards": sum(r["attention_score"] >= k for r in area_rows)}
        for k in range(1, 5)
    ]


def get_low_stock_alerts(inventory_csv: Path = DEFAULT_INVENTORY) -> list[dict[str, Any]]:
    """Return medicines whose current stock is below their configured reorder level."""
    with inventory_csv.open("r", newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        required = {"drug_id", "current_stock", "reorder_level"}
        missing = required - set(reader.fieldnames or [])
        if missing:
            raise ValueError(f"{inventory_csv}: missing column(s): {', '.join(sorted(missing))}")

        alerts = []
        for line, row in enumerate(reader, start=2):
            try:
                stock = int(row["current_stock"])
                reorder = int(row["reorder_level"])
                drug_id = int(row["drug_id"])
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{inventory_csv}:{line}: invalid inventory quantity or drug_id") from exc
            if stock < reorder:
                alerts.append({
                    "drug_id": drug_id,
                    "drug_name": row.get("drug_name") or None,
                    "current_stock": stock,
                    "reorder_level": reorder,
                    "shortfall": reorder - stock,
                    "alert_level": "LOW_STOCK",
                })
    return alerts


def get_area_attention(
    connection: Any,
    lookback_days: int = 30,
    occupancy_threshold: float = DEFAULT_WATCH,
    min_score: int = DEFAULT_MIN_SCORE,
) -> list[dict[str, Any]]:
    """Rank wards using occupancy, recent admissions/LOS, and assigned staff.

    Since M1 defines no numeric thresholds for this combined alert, each of the
    four indicators is compared with the hospital-wide ward average. A ward is
    flagged when at least min_score (default 2) indicators are adverse. The
    occupancy indicator uses occupancy_threshold (default: Rule 1 watch level).
    This is a DSS heuristic, not a clinical or staffing standard.
    """
    if lookback_days < 1:
        raise ValueError("lookback_days must be at least 1")
    if not 1 <= min_score <= 4:
        raise ValueError("min_score must be between 1 and 4")
    if not 0 < occupancy_threshold <= 1:
        raise ValueError("occupancy_threshold must be in (0, 1]")

    with connection.cursor() as cursor:
        cursor.execute(AREA_ATTENTION_SQL, {
            "lookback_days": lookback_days,
            "occupancy_threshold": occupancy_threshold,
        })
        results = _rows(cursor)

    reason_labels = {
        "high_occupancy_flag": f"occupancy >= {occupancy_threshold:.0%}",
        "high_admissions_flag": f"admissions above ward average in {lookback_days}-day window",
        "long_stay_flag": "average LOS above hospital ward average",
        "low_staffing_flag": "staff assignments below ward average",
    }
    for row in results:
        row["attention_flag"] = row["attention_score"] >= min_score
        row["reasons"] = [
            label for key, label in reason_labels.items() if row[key]
        ]
    return results


def build_dss_report(
    connection: Any,
    inventory_csv: Path = DEFAULT_INVENTORY,
    lookback_days: int = 30,
    watch: float = DEFAULT_WATCH,
    high: float = DEFAULT_HIGH,
    min_score: int = DEFAULT_MIN_SCORE,
    occupancy_threshold: float | None = None,
) -> dict[str, Any]:
    """Build all three alert outputs. Defaults reproduce the M1 rules exactly;
    the threshold arguments exist for what-if analysis."""
    occupancy_threshold = watch if occupancy_threshold is None else occupancy_threshold
    low_stock = get_low_stock_alerts(inventory_csv)
    if low_stock:
        drug_ids = [row["drug_id"] for row in low_stock]
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT drug_id, drug_name FROM dw.dim_drug WHERE drug_id = ANY(%s)",
                (drug_ids,),
            )
            names = {drug_id: drug_name for drug_id, drug_name in cursor.fetchall()}
        for row in low_stock:
            row["drug_name"] = names.get(row["drug_id"])

    return {
        "bed_occupancy_alerts": get_bed_occupancy_alerts(connection, watch, high),
        "low_stock_alerts": low_stock,
        "area_attention": get_area_attention(connection, lookback_days, occupancy_threshold, min_score),
        "notes": {
            "area_attention_rule": (
                f"Flag when at least {min_score} of 4 indicators are adverse "
                f"(occupancy >= {occupancy_threshold:.0%}; admissions, LOS, staffing versus ward averages); "
                "heuristic for management review, not a clinical standard."
            ),
            "admission_lookback_days": lookback_days,
            "thresholds": {"watch": watch, "high": high, "min_score": min_score,
                           "occupancy_threshold": occupancy_threshold},
        },
    }
