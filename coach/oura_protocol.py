"""Limited event decoding from open_oura's documented Ring 4 protocol.

Reference: Th0rgal/open_oura ef5d6c3, crates/oura-protocol/src/events.rs.
Unknown bodies remain raw. No proprietary models or fabricated Oura scores.
"""

import struct


def packets(data: bytes) -> list[tuple[int, bytes]]:
    out, offset = [], 0
    while offset < len(data):
        if offset + 2 > len(data):
            raise ValueError("Truncated BLE frame")
        tag, length = data[offset:offset + 2]
        end = offset + 2 + length
        if end > len(data):
            raise ValueError("Truncated BLE payload")
        out.append((tag, data[offset + 2:end]))
        offset = end
    return out


def decode_event(tag: int, body: bytes) -> dict | None:
    if tag in (0x42, 0x85) and len(body) >= 4:
        return {"unix_time": struct.unpack_from("<I", body)[0]}
    if tag == 0x5D and body and len(body) % 2 == 0:
        return {"hr_bpm": list(body[::2]), "rmssd_ms": list(body[1::2]), "interval_min": 5}
    if tag in (0x46, 0x69, 0x75) and body and len(body) % 2 == 0:
        return {"temps_c": [v[0] / 100 for v in struct.iter_unpack("<h", body)]}
    if tag == 0x76 and len(body) >= 8:
        start, end = struct.unpack_from("<II", body)
        return {"bedtime_start_ds": start, "bedtime_end_ds": end}
    # Raw IBI, SpO2 R/PI, sleep stages and activity METs remain uninterpreted
    # until device-specific validation. A ratio is not an SpO2 percentage.
    return None


def validate_batch(frames: list[tuple[int, bytes]], cursor: int) -> tuple[list, int, int]:
    summaries = [p for tag, p in frames if tag == 0x11 and len(p) >= 6]
    if not summaries:
        raise ValueError("History batch has no completion marker; cursor preserved")
    left = struct.unpack_from("<I", summaries[-1], 2)[0]
    rows = []
    for tag, payload in frames:
        if tag < 0x41:
            continue
        if len(payload) < 4:
            raise ValueError("Invalid history envelope; cursor preserved")
        timestamp = struct.unpack_from("<I", payload)[0]
        if timestamp > 5 * 365 * 86400 * 10:
            raise ValueError("Implausible ring timestamp; cursor preserved")
        if timestamp < cursor:
            continue
        if cursor and timestamp > cursor + 180 * 86400 * 10:
            raise ValueError("Implausible cursor jump; cursor preserved")
        body = payload[4:]
        rows.append((tag, timestamp, body, decode_event(tag, body)))
    if not rows and left:
        raise ValueError("Ring reports pending history but returned no progress")
    return rows, max((r[1] + 1 for r in rows), default=cursor), left
