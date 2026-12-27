"""Build the standalone macOS reader. Only --install registers it with launchd."""

import argparse
import os
import plistlib
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LABEL = "com.garminhealthcoach.journal-reader"
NAME = "Garmin Journal Reader"
BUILD = ROOT / "desktop" / f"{NAME}.app"
APP = Path.home() / "Applications" / BUILD.name
SOCKET_DIR = Path.home() / "Library/Application Support/GarminJournalReader"
AGENT = Path.home() / "Library/LaunchAgents" / f"{LABEL}.plist"


def build() -> None:
    cli = shutil.which("journal-cli", path="/opt/homebrew/bin:/usr/local/bin")
    if not cli:
        raise SystemExit("Install journal-cli with brew install omarshahine/tap/journal-cli")
    contents = BUILD / "Contents"
    (contents / "MacOS").mkdir(parents=True, exist_ok=True)
    (contents / "Helpers").mkdir(exist_ok=True)
    info = {
        "CFBundleName": NAME,
        "CFBundleIdentifier": LABEL,
        "CFBundleExecutable": "JournalReader",
        "CFBundlePackageType": "APPL",
        "CFBundleVersion": "1",
        "CFBundleShortVersionString": "1.0",
        "LSBackgroundOnly": True,
    }
    (contents / "Info.plist").write_bytes(plistlib.dumps(info))
    helper = contents / "Helpers/journal-cli"
    helper.unlink(missing_ok=True)
    shutil.copy2(cli, helper)
    subprocess.run(
        [
            "xcrun", "swiftc", "-O", ROOT / "scripts/JournalReader.swift",
            "-o", contents / "MacOS/JournalReader",
        ],
        check=True,
    )
    for target in (helper, BUILD):
        subprocess.run(
            ["codesign", "--force", "--sign", "-", "--options", "runtime", target],
            check=True,
        )
    subprocess.run(["codesign", "--verify", "--deep", "--strict", BUILD], check=True)
    print(f"Built {BUILD}")


def agent_config() -> dict:
    return {
        "Label": LABEL,
        "ProgramArguments": [str(APP / "Contents/MacOS/JournalReader")],
        "inetdCompatibility": {"Wait": False},
        "Sockets": {
            "Listener": {
                "SockPathName": str(SOCKET_DIR / "reader.sock"),
                "SockPathMode": 0o600,
            }
        },
    }


def install() -> None:
    if APP.exists() or AGENT.exists():
        raise SystemExit("Reader already installed. Refusing to overwrite it.")
    SOCKET_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    if SOCKET_DIR.is_symlink() or SOCKET_DIR.stat().st_mode & 0o077:
        raise SystemExit("Reader socket directory must be private.")
    APP.parent.mkdir(parents=True, exist_ok=True)
    AGENT.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(BUILD, APP)
    with AGENT.open("xb") as stream:
        plistlib.dump(agent_config(), stream)
    subprocess.run(["launchctl", "bootstrap", f"gui/{os.getuid()}", AGENT], check=True)
    print(f"Select {APP} in System Settings > Privacy & Security > Full Disk Access.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--install", action="store_true")
    args = parser.parse_args()
    build()
    if args.install:
        install()
