"""Append-only event streams: one JSON file per event, never rewritten.

Each file is created exclusively with the store's atomic write, so two writers
cannot take the same sequence number and a reader never sees half an event.
Anything unreadable makes the stream unreadable: callers fail closed.
"""

import json
import re
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..models import format_timestamp
from ..storage import (
    CorruptFile,
    StorageError,
    contained_directory,
    create_file_atomically,
    read_json,
)
from .paths import PortalPaths

_NAME = re.compile(r"([0-9]{6})\.json")
_PART = re.compile(r"[A-Za-z0-9_-]{1,64}")
_ATTEMPTS = 20


def _directory(paths: PortalPaths, stream: tuple[str, ...]) -> Path:
    if not stream or not all(_PART.fullmatch(part) for part in stream):
        raise StorageError("refused: invalid event stream name")
    return contained_directory(paths, paths.events.joinpath(*stream))


def _numbered(directory: Path) -> list[tuple[int, Path]]:
    try:
        files = list(directory.iterdir()) if directory.exists() else []
    except OSError as error:
        raise StorageError(f"events cannot be read ({error.strerror})") from None
    found = ((_NAME.fullmatch(f.name), f) for f in files)
    return sorted((int(m.group(1)), f) for m, f in found if m)


def append(
    paths: PortalPaths,
    stream: tuple[str, ...],
    event: dict[str, Any],
    clock: Callable[[], datetime] | None = None,
) -> dict[str, Any]:
    """Add one event and return it with its sequence number and time."""
    directory = _directory(paths, stream)
    now = clock() if clock else datetime.now(timezone.utc)
    for _ in range(_ATTEMPTS):
        existing = _numbered(directory)
        sequence = existing[-1][0] + 1 if existing else 1
        content = {**event, "seq": sequence, "time": format_timestamp(now)}
        try:
            create_file_atomically(
                directory / f"{sequence:06d}.json",
                json.dumps(content, ensure_ascii=False, indent=2) + "\n",
            )
        except FileExistsError:
            continue
        except OSError as error:
            raise StorageError(f"an event cannot be saved ({error.strerror})") from None
        return content
    raise StorageError("an event cannot be saved: the stream is busy")


def read(paths: PortalPaths, stream: tuple[str, ...]) -> list[dict[str, Any]]:
    """All events of a stream, oldest first."""
    events = []
    for sequence, file in _numbered(_directory(paths, stream)):
        content = read_json(file)
        if not (
            isinstance(content, dict)
            and content.get("seq") == sequence
            and isinstance(content.get("type"), str)
            and isinstance(content.get("time"), str)
        ):
            raise CorruptFile(f"event {file.name}: not a valid event")
        events.append(content)
    return events


def substreams(paths: PortalPaths, name: str) -> list[str]:
    directory = _directory(paths, (name,))
    if not directory.exists():
        return []
    try:
        return sorted(
            p.name for p in directory.iterdir() if p.is_dir() and _PART.fullmatch(p.name)
        )
    except OSError as error:
        raise StorageError(f"events cannot be read ({error.strerror})") from None
