"""Build an allowlisted online bundle without copying the local app or data directory."""

import json
import shutil
from datetime import date, datetime, timezone
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

from . import activities as av
from . import checkin as ci
from . import goals as gl
from . import fueling as fl
from . import training_plan as tp
from . import weekly_review as wr
from .paths import bundle_dir

PAGES = ("charts", "analytics", "activities", "goals", "plan", "daily", "review")
ACTIVITY_FIELDS = (
    "activity_id", "type", "name", "date", "start_time", "distance_meters",
    "duration_seconds", "moving_duration", "avg_hr", "max_hr", "calories",
    "elevation_gain", "avg_power", "avg_cadence", "source", "device_name",
    "cadence_unit", "aerobic_training_effect", "anaerobic_training_effect", "training_load",
    "estimated_water_loss_ml", "stride_length_cm", "steps", "hr_zone_seconds",
)


def build_payload(health_data: dict, settings: dict, history: dict, details: dict,
                  charts: dict, analytics: dict, today_payload: dict,
                  nutrition: dict | None = None) -> dict:
    """Export display data only; never serialize settings, raw Garmin, or chat."""
    if history.get("error"):
        raise ValueError("Activity sync failed; keeping the last online snapshot.")
    today = date.today()
    activities = activity_rows(history.get("activities") or [])
    goals = gl.load_goals()
    state = tp.plan_state(today)
    race = tp.infer_race(goals, settings.get("athlete_profile"), today, plan=state["plan"])
    fitness = tp.assess_fitness(activities, today)
    entry = ci.get_entry()
    entry.pop("note", None)
    habits = ci.habit_stats(days=30, end=today)
    habits.get("today", {}).pop("note", None)
    responses = {
        "/api/units": {"units": settings.get("units", "mi")},
        "/api/charts-data": charts,
        "/api/analytics": analytics,
        "/api/goals": {"goals": gl.compute_progress(goals, health_data, health_data.get("activities") or [])},
        "/api/plan": {
            **state, "fitness": fitness, "race": race,
            "feasibility": tp.assess_feasibility(fitness, race, today),
            "today": today_payload, "units": settings.get("units", "mi"),
            "options": [{"key": k, "label": v["label"]} for k, v in tp.RACES.items()],
        },
        "/api/weekly-review": {"reviews": wr.list_reviews()},
        "/api/checkin": {"entry": entry, **habits},
        "/api/fueling": fl.build(health_data, nutrition or {}, settings),
    }
    journal = {
        f"{days}:{lag}": {
            "series": ci.journal_series(days, today),
            "correlations": ci.journal_correlations(health_data, days, lag=lag, end=today),
        } for days in (30, 60, 90, 180, 365) for lag in (0, 1, 2)
    }
    return {
        "metadata": {
            "schema": 1, "captured_at": datetime.now(timezone.utc).isoformat(),
            "as_of_date": today.isoformat(),
            "garmin_fetched_at": max((r.get("date", "") for r in health_data.get("daily_stats", [])), default=""),
            "activities_fetched_at": history.get("fetched_at"),
        },
        "responses": responses, "activities": activities,
        "details": detail_rows(activities, details), "journal": journal,
    }


def activity_rows(rows: list[dict]) -> list[dict]:
    return [{key: row[key] for key in ACTIVITY_FIELDS if key in row} for row in rows]


def detail_rows(activities: list[dict], details: dict) -> dict:
    return {str(row["activity_id"]): av.detail_payload(row, details[str(row["activity_id"])])
            for row in activities if str(row.get("activity_id")) in details}


def write_bundle(payload: dict, output: Path) -> None:
    """An isolated deployment directory, never a copy of the repository."""
    if output.exists() and any(output.iterdir()):
        raise ValueError("Snapshot output directory must be empty.")
    output.mkdir(parents=True, exist_ok=True)
    root = bundle_dir()
    for directory in ("api", "private/pages", "private/static", "coach", "online"):
        (output / directory).mkdir(parents=True, exist_ok=True)
    (output / "private/snapshot.json").write_text(
        json.dumps(payload, ensure_ascii=False, allow_nan=False), encoding="utf-8",
    )
    for filename in ("style.css", "units.js"):
        shutil.copyfile(root / "static" / filename, output / "private/static" / filename)
    for filename in ("snapshot.js", "snapshot.css"):
        shutil.copyfile(root / "online" / filename, output / "private/static" / filename)
    shutil.copyfile(root / "coach/activities.py", output / "coach/activities.py")
    shutil.copyfile(root / "online/runtime.py", output / "online/runtime.py")
    for package in ("coach", "online"):
        (output / package / "__init__.py").write_text("")
    (output / "api/index.py").write_text(
        "from online.runtime import SnapshotHandler\n\nclass handler(SnapshotHandler):\n    pass\n",
    )
    # Only a function is deployed: private/ is bundled into it, not exposed as
    # static build output. The handler serves explicitly allowlisted assets.
    config = {
        "version": 2,
        "builds": [{"src": "api/index.py", "use": "@vercel/python",
                    "config": {"includeFiles": ["private/**", "online/**", "coach/**"]}}],
        "routes": [{"src": "/(.*)", "dest": "/api/index.py?__path=$1"}],
    }
    (output / "vercel.json").write_text(json.dumps(config))
    env = Environment(loader=FileSystemLoader(root / "templates"), autoescape=select_autoescape())
    env.globals["static_url"] = lambda filename: "/static/" + filename
    context = {"athlete_profile": {}, "units": payload["responses"]["/api/units"]["units"],
               "journal_fields": ci.JOURNAL_FIELDS, "suggested_habits": [], "snapshot": True}
    for name in ("index", *PAGES):
        html = ((root / "online/index.html").read_text() if name == "index"
                else env.get_template(name + ".html").render(**context))
        html = html.replace("<head>", '<head><meta name="robots" content="noindex,nofollow">'
                            '<script>window.GARMIN_SNAPSHOT_DATE='
                            + json.dumps(payload["metadata"]["as_of_date"]) + ';</script>'
                            '<script src="/static/snapshot.js"></script>'
                            '<link rel="stylesheet" href="/static/snapshot.css">', 1)
        html = html.replace("<body>", '<body class="snapshot"><aside class="snapshot-banner" '
                            'id="snapshot-stamp">Read-only snapshot. Loading capture time...</aside>', 1)
        (output / "private/pages" / (name + ".html")).write_text(html, encoding="utf-8")
