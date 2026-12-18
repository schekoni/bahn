"""Small JSON feed for the iPhone/Mac widget (data/widget.json).

The widget cannot read SQLite, so every collector run writes the few values
it shows: today's main trains per route, the car time and the refund accrued
this month. The estimate uses the same code as the monthly claim mail.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import monthly_claim_report as claim_report

ROUTES = {
    "morning": {
        "label": "Morning Freiburg->Offenburg",
        "car_label": "Car Morning Freiburg->Offenburg",
        "title": "Freiburg → Offenburg",
        "trains": ["ICE376", "ECE8"],
    },
    "evening": {
        "label": "Afternoon Offenburg->Freiburg",
        "car_label": "Car Afternoon Offenburg->Freiburg",
        "title": "Offenburg → Freiburg",
        "trains": ["ICE73", "ICE373", "RE5339"],
    },
}


def _hhmm(raw: str | None) -> str | None:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw).strftime("%H:%M")
    except ValueError:
        return None


def _train_status(row: sqlite3.Row, now_local: datetime) -> dict:
    flagged = bool(row["canceled"] or row["canceled_arrival"])
    arrived = bool(row["arrival_observed"]) and row["actual_arrival"] is not None
    delay = max(0, int(row["arrival_schedule_deviation_minutes"] or 0)) if arrived else None
    if flagged and (delay is None or delay < 20):
        status, delay = "canceled", None
    elif arrived:
        status = "arrived"
    else:
        departure = datetime.fromisoformat(row["planned_departure"])
        status = "planned" if departure > now_local.replace(tzinfo=None) else "running"
    return {
        "name": row["train_name"],
        "dep": _hhmm(row["planned_departure"]),
        "arr": _hhmm(row["planned_arrival"]),
        "actual": _hhmm(row["actual_arrival"]) if status == "arrived" else None,
        "delay": delay,
        "depDelay": int(row["schedule_deviation_minutes"] or 0),
        "status": status,
    }


def _car(con: sqlite3.Connection, car_label: str, day: date) -> dict | None:
    columns = {r[1] for r in con.execute("PRAGMA table_info(car_observations)")}
    if not columns:
        return None
    source = "source" if "source" in columns else "'live'"
    row = con.execute(
        f"""SELECT service_date, target_departure_time, duration_minutes, {source} AS source
            FROM car_observations
            WHERE route_label = ? AND service_date >= ?
            ORDER BY service_date, ({source} = 'live') DESC LIMIT 1""",
        (car_label, day.isoformat()),
    ).fetchone()
    if row is None:
        return None
    return {"date": row[0], "dep": row[1], "minutes": int(row[2]), "kind": row[3]}


def build_feed(database: Path, timezone: str, now: datetime | None = None) -> dict:
    tz = ZoneInfo(timezone)
    now_local = now or datetime.now(tz)
    today = now_local.date()
    feed: dict = {"generated": now_local.isoformat(timespec="minutes"), "routes": {}}

    with sqlite3.connect(database) as con:
        con.row_factory = sqlite3.Row
        for key, route in ROUTES.items():
            marks = ",".join("?" * len(route["trains"]))
            day_row = con.execute(
                f"""SELECT MAX(service_date) FROM observations
                    WHERE route_label = ? AND train_name IN ({marks}) AND service_date <= ?""",
                (route["label"], *route["trains"], today.isoformat()),
            ).fetchone()
            day = day_row[0]
            trains = []
            if day:
                rows = con.execute(
                    f"""SELECT * FROM observations
                        WHERE route_label = ? AND train_name IN ({marks}) AND service_date = ?
                        ORDER BY planned_departure""",
                    (route["label"], *route["trains"], day),
                ).fetchall()
                trains = [_train_status(r, now_local) for r in rows]
            feed["routes"][key] = {
                "title": route["title"],
                "date": day,
                "trains": trains,
                "car": _car(con, route["car_label"], today),
            }

    month_start = today.replace(day=1)
    month_end = (month_start.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    cases, _, _ = claim_report.read_month(database, month_start, month_end)
    estimate = claim_report.estimate_compensation(cases)
    feed["refund"] = {
        "month": month_start.strftime("%Y-%m"),
        "eur": round(estimate.payable, 2),
        "cases60": estimate.full_cases,
        "cases20": sum(
            1 for c in cases
            if not c.canceled and c.delay_minutes is not None and 20 <= c.delay_minutes < 60
        ),
        "canceled": estimate.canceled_open,
    }
    return feed


def write_feed(database: Path, out_path: Path, timezone: str) -> Path:
    feed = build_feed(database, timezone)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(feed, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return out_path
