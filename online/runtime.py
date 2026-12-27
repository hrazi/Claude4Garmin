"""Serve immutable snapshot files with the same read APIs as the desktop UI."""

import json
from datetime import date
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from coach import activities as av

ROOT = Path(__file__).resolve().parents[1] / "private"
PAGES = {"charts", "analytics", "activities", "plan", "goals", "daily", "review"}
ASSETS = {"style.css", "units.js", "snapshot.js", "snapshot.css"}


def asset_path(path: str) -> str | None:
    if path == "/":
        return "pages/index.html"
    if path.strip("/") in PAGES and path in ("/" + path.strip("/"), "/" + path.strip("/") + "/"):
        return f"pages/{path.strip('/')}.html"
    if path.startswith("/static/") and path[8:] in ASSETS:
        return "static/" + path[8:]
    return None


def api_response(data: dict, path: str, params: dict, method: str = "GET") -> tuple[int, dict]:
    if method not in ("GET", "HEAD"):
        return 405, {"error": "Read-only snapshot. Make changes in the app on your Mac."}
    if path == "/api/snapshot":
        return 200, data["metadata"]
    if path in ("/api/activities", "/api/activities/weeks"):
        rows = data["activities"]
        filters = {key: params.get(key, [""])[0] for key in ("group", "year", "search")}
        try:
            limit = max(1, min(200, int(params.get("limit", ["50"])[0])))
            offset = max(0, int(params.get("offset", ["0"])[0]))
            desc = bool(int(params.get("desc", ["1"])[0]))
        except (ValueError, TypeError):
            return 400, {"error": "Invalid pagination or sort parameter."}
        filtered = av.query(rows, **filters, limit=max(len(rows), 1))["activities"]
        shared = {
            "facets": av.facets(rows),
            "fetched_at": data["metadata"].get("activities_fetched_at"),
            "streaks": av.weekly_streaks(filtered, date.fromisoformat(data["metadata"]["as_of_date"])),
        }
        if path.endswith("/weeks"):
            return 200, {**shared, "weeks": av.weekly_buckets(filtered), "total": len(filtered)}
        result = av.query(rows, **filters, sort=params.get("sort", ["date"])[0],
                          desc=desc, limit=limit, offset=offset)
        return 200, {**result, **shared, "detailed": list(data["details"])}
    if path.startswith("/api/activities/"):
        activity_id = unquote(path[len("/api/activities/"):])
        activity = av.find(data["activities"], activity_id)
        if activity is None:
            return 404, {"error": "Activity not included in this snapshot."}
        detail = data["details"].get(activity_id)
        return 200, {**(detail or av.detail_payload(activity, None)),
                     "cached": detail is not None, "fetched_now": False,
                     "snapshot_detail_missing": detail is None}
    if path == "/api/checkin/journal":
        key = params.get("days", ["90"])[0] + ":" + params.get("lag", ["1"])[0]
        if key not in data.get("journal", {}):
            return 400, {"error": "This journal range was not exported."}
        return 200, data["journal"][key]
    if path in data["responses"]:
        return 200, data["responses"][path]
    return 404, {"error": "This endpoint is not available in the read-only companion."}


class SnapshotHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        parsed = urlsplit(self.path)
        params = parse_qs(parsed.query)
        path = "/" + params.pop("__path", [""])[0].lstrip("/") if "__path" in params else parsed.path
        if path == "/training-log":
            self.send_response(308)
            self.send_header("Location", "/activities?view=grid")
            self.end_headers()
            return
        asset = asset_path(path)
        if asset:
            mime = ("text/html; charset=utf-8" if asset.endswith(".html")
                    else "text/css" if asset.endswith(".css") else "text/javascript")
            self._send(200, (ROOT / asset).read_bytes(), mime)
            return
        data = json.loads((ROOT / "snapshot.json").read_text())
        status, body = api_response(data, path, params)
        self._send(status, json.dumps(body, allow_nan=False).encode(), "application/json")

    def _send(self, status: int, body: bytes, mime: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Robots-Tag", "noindex, nofollow, noarchive")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_HEAD(self) -> None:
        self.do_GET()

    def do_POST(self) -> None:
        self._send(405, b'{"error":"Read-only snapshot"}', "application/json")

    do_PUT = do_PATCH = do_DELETE = do_OPTIONS = do_POST

    def log_message(self, format: str, *args: object) -> None:
        # Avoid logging activity identifiers and query text in cloud request logs.
        return
