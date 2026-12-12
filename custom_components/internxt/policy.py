"""Rules for verified backup pairs. No network or Home Assistant dependencies."""

from __future__ import annotations

from typing import Any

ARCHIVE = "archive"
TRASH = "trash"
STANDARD = "standard"
DEFAULTS = {
    "deletion_mode": ARCHIVE,
    "archive_days": 0,
    "minimum_copies": 5,
    "full_verify": False,
    "upload_retries": 2,
}


def fingerprint(file: Any) -> list:
    """Identify a specific revision even after a restart."""
    return [file.uuid, file.file_id, file.folder_uuid, file.name, file.size, file.modification_time]


def candidates(records: dict, files: list, folder: str, now: float,
               days: int, minimum: int, newest: str) -> list[str]:
    """Only retire locally verified, unchanged pairs, oldest first."""
    if days <= 0 or minimum < 1:
        return []
    current = {f.uuid: fingerprint(f) for f in files if f.folder_uuid == folder}
    eligible = []
    seen = set()
    for key, record in records.items():
        tar, meta = record["tar"], record["meta"]
        if current.get(key) != tar or current.get(meta[0]) != meta:
            continue
        if key in seen or meta[0] in seen or tar[0] == meta[0]:
            return []
        seen.update((key, meta[0]))
        eligible.append((record["time"], key))
    eligible.sort(reverse=True)
    if newest not in {key for _, key in eligible[:minimum]}:
        return []
    return [key for timestamp, key in reversed(eligible[minimum:])
            if timestamp < now - days * 86400 and key != newest]
