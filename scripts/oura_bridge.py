#!/usr/bin/env python3
"""Bounded Ring 4 history reader using the pinned open_oura Python protocol.

No reset, pairing, raw-sampler or firmware commands are available here.
Run with data/oura/python-env/bin/python; never prints keys or event payloads.
"""

import argparse
import asyncio
import hashlib
import importlib.util
import json
import os
import sqlite3
import struct
import sys
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from coach.oura_local import SCHEMA
from coach.oura_protocol import decode_event, validate_batch
from coach.open_health_link import exclusive_lock, LinkBusy

PROTOCOL_SHA256 = "0f63f0df9d96499a2c941bdc13084c2647e8e5915016f8338bf7dde5d6e23cee"


def protocol(root):
    path = root / "open_oura/tools/oura_protocol.py"
    if hashlib.sha256(path.read_bytes()).hexdigest() != PROTOCOL_SHA256:
        raise RuntimeError("Pinned protocol source changed; review it before syncing.")
    spec = importlib.util.spec_from_file_location("pinned_oura_protocol", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class Link:
    def __init__(self, client, p):
        self.client, self.p = client, p
        self.queue = asyncio.Queue()
        self.buffer = bytearray()

    def notification(self, sender, data):
        self.buffer.extend(data)
        while len(self.buffer) >= 2:
            size = self.buffer[1] + 2
            if len(self.buffer) < size:
                break
            frame = bytes(self.buffer[:size])
            del self.buffer[:size]
            self.queue.put_nowait((frame[0], frame[2:]))

    async def request(self, frame, terminal, timeout=20):
        while not self.queue.empty():
            self.queue.get_nowait()
        if self.buffer:
            raise RuntimeError("Incomplete prior notification; reconnect before syncing.")
        await self.client.write_gatt_char(self.p.OURA_WRITE, frame, response=True)
        out = []
        async with asyncio.timeout(timeout):
            while True:
                item = await self.queue.get()
                out.append(item)
                if len(out) > 2048:
                    raise RuntimeError("Unexpected oversized history batch")
                if terminal(*item):
                    return out

    async def tag(self, frame, tag):
        return await self.request(frame, lambda t, p: t == tag)

    async def extended(self, frame, subtag):
        rows = await self.request(frame, lambda t, p: t == 0x2f and p and p[0] == subtag)
        return rows[-1][1]


async def main(args):
    os.umask(0o077)
    root = args.root.resolve()
    p = protocol(root)
    config = json.loads((root / "config.json").read_text())
    key_file = root / "ring.key"
    if key_file.stat().st_mode & 0o077:
        raise RuntimeError("Key file permissions must be 0600.")
    key = bytes.fromhex(key_file.read_text().strip())
    if len(key) != 16:
        raise RuntimeError("Invalid Bluetooth key")
    from bleak import BleakClient, BleakScanner
    device = await BleakScanner.find_device_by_address(config["address"], timeout=15)
    if device is None:
        raise RuntimeError("Configured ring not found.")
    async with BleakClient(device, timeout=30) as client:
        link = Link(client, p)
        await client.start_notify(p.OURA_NOTIFY, link.notification)
        try:
            nonce = await link.extended(p.COMMANDS["auth_nonce"].request, 0x2c)
            encrypted = p.AES.new(key, p.AES.MODE_ECB).encrypt(p.pad(nonce[1:], 16))
            reply = await link.extended(p.packet(0x2f, b"\x2d" + encrypted), 0x2e)
            if len(reply) < 2 or reply[1] != 0:
                raise RuntimeError("Ring authentication failed.")
            serial_reply = (await link.tag(p.COMMANDS["serial"].request, 0x19))[-1][1]
            serial = serial_reply[1:].rstrip(b"\x00").decode("ascii")
            if not serial_reply or serial_reply[0] != 0 or serial != config["serial"]:
                raise RuntimeError("Connected ring does not match the configured identity.")
            if args.enable_spo2:
                reply = await link.extended(p.packet(0x2f, bytes([0x22, 4, 1])), 0x23)
                if len(reply) < 3 or reply[1:3] != b"\x04\x00":
                    raise RuntimeError("Ring did not confirm SpO2 automatic mode.")
                state = await link.extended(p.COMMANDS["feature_spo2"].request, 0x21)
                if len(state) < 3 or state[1:3] != b"\x04\x01":
                    raise RuntimeError("SpO2 mode verification failed.")
                print(json.dumps({"ok": True, "spo2_mode": "automatic"}))
                return
            firmware = (await link.tag(p.COMMANDS["firmware"].request, 0x09))[-1][1]
            battery = (await link.tag(p.COMMANDS["battery"].request, 0x0d))[-1][1]
            feature_modes = {}
            for name in ("feature_daytime_hr", "feature_spo2", "feature_resting_hr"):
                state = await link.extended(p.COMMANDS[name].request, 0x21)
                if len(state) >= 6:
                    feature_modes[name] = state[2]
            # Time alignment and non-forced postprocessing follow upstream sync.
            offset = int(datetime.now().astimezone().utcoffset().total_seconds() / 1800)
            await link.tag(p.sync_time(timezone_half_hours=offset), 0x13)
            await link.tag(p.COMMANDS["check_sleep_analysis"].request, 0x29)
            path = root / "oura.db"
            with closing(sqlite3.connect(path, timeout=5)) as db:
                path.chmod(0o600)
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("PRAGMA synchronous=FULL")
                db.executescript(SCHEMA)
                now = int(time.time())
                db.execute("INSERT OR REPLACE INTO device(serial,firmware,api_version,updated_unix) VALUES(?,?,?,?)",
                           (serial, ".".join(str(v) for v in firmware[3:6]),
                            ".".join(str(v) for v in firmware[:3]), now))
                if battery and 0 <= battery[0] <= 100:
                    db.execute("INSERT INTO readings(serial,kind,value,unit,captured_unix) VALUES(?,?,?,?,?)",
                               (serial, "battery", battery[0], "%", now))
                db.commit()
                row = db.execute("SELECT next_cursor,last_sync_unix FROM sync_state WHERE serial=?", (serial,)).fetchone()
                cursor, last_success = row if row else (0, 0)
                inserted, tail = 0, 0
                sync_mode = "drained"
                for batch in range(1000):
                    frames = await link.tag(p.get_events(cursor, 255), 0x11)
                    events, next_cursor, left = validate_batch(frames, cursor)
                    if not events and left == 0:
                        break
                    with db:
                        for tag, ds, body, decoded in events:
                            changed = db.execute(
                                "INSERT OR IGNORE INTO events(serial,tag,name,ring_timestamp,body,decoded_json,captured_unix) VALUES(?,?,?,?,?,?,?)",
                                (serial, tag, p.EVENT_TAGS.get(tag, f"tag_{tag:02x}"), ds, body,
                                 json.dumps(decoded) if decoded is not None else None, int(time.time())),
                            ).rowcount
                            inserted += changed
                        db.execute("INSERT OR REPLACE INTO sync_state VALUES(?,?,?)",
                                   (serial, next_cursor, last_success))
                    cursor = next_cursor
                    tail = tail + 1 if left == 0 and len(events) < 8 else 0
                    if tail >= 3:
                        # Mirrors upstream's bounded tail rule without claiming the
                        # live ring has stopped generating new events.
                        sync_mode = "live_tail"
                        break
                else:
                    raise RuntimeError("History batch limit reached; resume on next sync.")
                with db:
                    db.execute("INSERT OR REPLACE INTO sync_state VALUES(?,?,?)",
                               (serial, cursor, int(time.time())))
                    db.execute("INSERT OR REPLACE INTO store_meta VALUES('ghc_sync_mode',?)", (sync_mode,))
                print(json.dumps({"ok": True, "events_added": inserted,
                                  "feature_modes": feature_modes, "sync_mode": sync_mode}))
        finally:
            await client.stop_notify(p.OURA_NOTIFY)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--enable-spo2", action="store_true",
                        help="Explicitly approved one-time automatic SpO2 enablement")
    args = parser.parse_args()
    try:
        with exclusive_lock(args.root.resolve() / "ble-operation.lock"):
            asyncio.run(asyncio.wait_for(main(args), timeout=210))
    except Exception as error:
        # No BLE payload, serial, path or key material in app-visible output.
        reason = "Bluetooth operation failed"
        text = str(error).lower()
        if isinstance(error, LinkBusy):
            reason = "Another local Oura operation is already running."
        elif type(error) in (RuntimeError, ValueError):
            reason = str(error)
        elif "not authorized" in text or "not authorised" in text or "permission" in text:
            reason = "Bluetooth permission is missing for the app's background process."
        elif "turned off" in text or "powered off" in text:
            reason = "Bluetooth is turned off for this process."
        elif isinstance(error, TimeoutError):
            reason = "Bluetooth operation timed out."
        print(json.dumps({"ok": False, "error_type": type(error).__name__,
                          "reason": reason}),
              file=sys.stderr)
        sys.exit(1)
