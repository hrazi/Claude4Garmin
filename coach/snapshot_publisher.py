"""Guarded, atomic Vercel publication of an isolated read-only snapshot."""

import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from .paths import user_data_dir
from .snapshot import write_bundle

log = logging.getLogger(__name__)
STATUS_FILE = user_data_dir() / "snapshot_publish_status.json"


class PublishError(RuntimeError):
    pass


def load_status() -> dict:
    if not STATUS_FILE.exists():
        return {"state": "never", "last_success": None, "url": None}
    try:
        return json.loads(STATUS_FILE.read_text())
    except (OSError, ValueError):
        log.exception("Cannot read online snapshot publication status")
        return {"state": "error", "error": "Could not read local publication status."}


def save_status(**updates: object) -> dict:
    state = {**load_status(), **updates, "updated_at": datetime.now(timezone.utc).isoformat()}
    STATUS_FILE.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=STATUS_FILE.parent, delete=False) as stream:
        path = Path(stream.name)
        json.dump(state, stream)
    try:
        path.replace(STATUS_FILE)
    finally:
        path.unlink(missing_ok=True)
    return state


def run_cli(args: list[str], cwd: Path | None = None, timeout: int = 60) -> str:
    executable = shutil.which("vercel")
    if not executable:
        for path in (Path("/opt/homebrew/bin/vercel"), Path.home() / ".local/bin/vercel"):
            if path.is_file():
                executable = str(path)
                break
    if not executable:
        raise PublishError("Vercel CLI is unavailable to the app. Install it and sign in locally.")
    # Cloud publishing never inherits Garmin/AI credentials or provider overrides.
    allowed = {"HOME", "PATH", "USERPROFILE", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR",
               "LANG", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "NODE_EXTRA_CA_CERTS"}
    env = {k: v for k, v in os.environ.items() if k in allowed}
    try:
        result = subprocess.run([executable, *args], cwd=cwd, env=env, capture_output=True,
                                text=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise PublishError("Vercel command failed or timed out; the previous snapshot remains online.") from error
    if result.returncode:
        # CLI output may contain account or path details. Do not persist raw logs.
        raise PublishError("Vercel rejected publication. Check CLI login, project access and deployment protection.")
    return result.stdout.strip()


def require_private_project(settings: dict) -> dict:
    project = settings.get("snapshot_project_id", "")
    team = settings.get("snapshot_team_id", "")
    if not re.fullmatch(r"prj_[A-Za-z0-9]+", project) or not re.fullmatch(r"team_[A-Za-z0-9]+", team):
        raise PublishError("Configure a Vercel project and team before enabling publication.")
    try:
        metadata = json.loads(run_cli(["api", f"/v9/projects/{project}", "--scope", team, "--raw"]))
    except ValueError as error:
        raise PublishError("Could not verify Vercel deployment protection.") from error
    if (metadata.get("id") != project or metadata.get("accountId") != team
            or (metadata.get("ssoProtection") or {}).get("deploymentType") != "all"):
        raise PublishError("Publication blocked: Vercel Authentication must protect ALL deployment URLs.")
    return metadata


def publish(payload: dict, settings: dict) -> dict:
    """Deploy only after protection verification; failures retain last-success metadata."""
    save_status(state="publishing", error=None)
    try:
        project = require_private_project(settings)
        with tempfile.TemporaryDirectory(prefix="garmin-online-") as directory:
            staging = Path(directory)
            write_bundle(payload, staging)
            (staging / ".vercel").mkdir()
            (staging / ".vercel/project.json").write_text(json.dumps({
                "projectId": project["id"], "orgId": project["accountId"],
                "projectName": project["name"],
            }))
            require_private_project(settings)
            output = run_cli(["deploy", "--prod", "--yes", "--scope", project["accountId"]],
                             cwd=staging, timeout=300)
        urls = re.findall(r"https://[a-zA-Z0-9.-]+\.vercel\.app", output)
        if not urls:
            raise PublishError("Vercel did not report a deployment URL; verify the project before retrying.")
        require_private_project(settings)
        return save_status(state="published", error=None, url=f"https://{project['name']}.vercel.app",
                           deployment_url=urls[-1], last_success=payload["metadata"]["captured_at"])
    except Exception as error:
        save_status(state="error", error=str(error) if isinstance(error, PublishError)
                    else "Snapshot export failed. See the local app logs; the previous snapshot remains online.")
        log.error("Online snapshot publication failed: %s", type(error).__name__)
        raise
