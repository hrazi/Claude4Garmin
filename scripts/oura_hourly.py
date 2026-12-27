#!/usr/bin/env python3
"""One scheduled attempt via the existing collector, never a competing BLE client."""
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from coach import open_health_link as link


def run() -> str:
    try:
        with urllib.request.urlopen("http://127.0.0.1:8000/api/open-health/status", timeout=5) as response:
            config = json.load(response)
        if not config.get("hourly_enabled"):
            return "paused"
        request = urllib.request.Request("http://127.0.0.1:8000/api/oura/sync", method="POST")
        with urllib.request.urlopen(request, timeout=390) as response:
            result = json.load(response)
        if result.get("state") != "imported":
            return "failed"
        handoff = (result.get("open_health") or {}).get("state")
        return "synced_and_transferred" if handoff == "updated" else "synced_handoff_" + str(handoff or "unknown")
    except urllib.error.HTTPError as error:
        try:
            detail = json.loads(error.read()).get("detail", "")
        except (ValueError, AttributeError):
            detail = ""
        if error.code == 409 and "already running" in detail:
            return "skipped_busy"
        if error.code == 409 and "Configured ring not found" in detail:
            return "ring_unavailable"
        return "failed"
    except (OSError, ValueError):
        return "collector_unavailable"


if __name__ == "__main__":
    try:
        with link.exclusive_lock(link.LOCK.with_name("oura_hourly.lock")):
            state = run()
            try:
                link.record_schedule(state)
            except (OSError, link.LinkError):
                print("Could not persist hourly sync status.", file=sys.stderr)
                sys.exit(1)
            print("Hourly Oura collector:", state)
            sys.exit(1 if state == "failed" or state.startswith("synced_handoff_error") else 0)
    except link.LinkBusy:
        print("Hourly Oura collector: skipped_overlap")
