"""Read a Smart Switch index one record at a time, without trusting its paths."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import TextIO

from lllarge.platform.paths import normalize_filename

_BLOCK = 32 * 1024
_MAX_VALUE = 128 * 1024
_SPACE = re.compile(r"[ \n\r\t]*")


def path_key(value: str) -> str:
    return normalize_filename(value).casefold()


def record_key(row: dict) -> str | None:
    """A comparison key only. Never use an Android path to open anything."""
    path = row.get("FilePath")
    if not isinstance(path, str):
        return None
    path = path.replace("\\", "/")
    if not path.startswith("/mnt/sdcard/"):
        return None
    name = path[len("/mnt/sdcard/") :]
    if re.search(r'[<>:"|?*\x00-\x1f\ud800-\udfff]', name):
        return None
    if any(not part or part.endswith((" ", ".")) for part in name.split("/")):
        return None
    return path_key(name)


def integer(value: object) -> int | None:
    if isinstance(value, str) and re.fullmatch("[0-9]{1,19}", value):
        value = int(value)
    return value if type(value) is int and 0 <= value < 2**63 else None


def _unique(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate key")
    return result


def _reject_constant(_: str) -> None:
    raise ValueError("Non JSON number")


def _depth(value: object, remaining: int = 24) -> None:
    if not remaining:
        raise ValueError("Excessive nesting")
    if isinstance(value, (dict, list)):
        for item in value.values() if isinstance(value, dict) else value:
            if isinstance(item, (dict, list)):
                _depth(item, remaining - 1)


class _Reader:
    def __init__(self, stream: TextIO, check: Callable[[], None] | None) -> None:
        self.stream = stream
        self.check = check
        self.buf = ""
        self.pos = 0
        self.digest = hashlib.sha256()
        self.decoder = json.JSONDecoder(object_pairs_hook=_unique, parse_constant=_reject_constant)

    def _more(self) -> bool:
        if self.check:
            self.check()
        chunk = self.stream.read(_BLOCK)
        if not chunk:
            return False
        self.digest.update(chunk.encode("utf-8"))
        self.buf = self.buf[self.pos :] + chunk
        self.pos = 0
        return True

    def peek(self) -> str:
        while True:
            self.pos = _SPACE.match(self.buf, self.pos).end()
            if self.pos < len(self.buf):
                return self.buf[self.pos]
            if not self._more():
                return ""

    def take(self, char: str) -> None:
        if self.peek() != char:
            raise ValueError("Malformed index")
        self.pos += 1

    def value(self) -> object:
        if not self.peek():
            raise ValueError("Truncated index")
        while True:
            try:
                value, end = self.decoder.raw_decode(self.buf, self.pos)
            except (json.JSONDecodeError, RecursionError) as exc:
                if len(self.buf) - self.pos < _MAX_VALUE and self._more():
                    continue
                raise ValueError("Malformed or oversized record") from exc
            if end - self.pos > _MAX_VALUE:
                raise ValueError("Oversized record")
            # A numeric scalar can end exactly at the block boundary.
            if end == len(self.buf) and self._more():
                continue
            self.pos = end
            _depth(value)
            return value


def read_manifest(
    path: Path,
    category: str,
    accept: Callable[[object], None],
    check: Callable[[], None] | None = None,
) -> str:
    """Return the index fingerprint. Only publish accepted rows after successful return."""
    with path.open("r", encoding="utf-8-sig", newline="") as stream:
        reader = _Reader(stream, check)
        reader.take("{")
        seen: set[str] = set()
        declared = None
        count = 0
        while reader.peek() != "}":
            if seen:
                reader.take(",")
            key = reader.value()
            if not isinstance(key, str) or key in seen or len(key) > 256 or len(seen) >= 256:
                raise ValueError("Invalid index keys")
            seen.add(key)
            reader.take(":")
            if key == "files":
                reader.take("[")
                while reader.peek() != "]":
                    if count:
                        reader.take(",")
                    accept(reader.value())
                    count += 1
                reader.take("]")
            else:
                item = reader.value()
                if key == "categoryType" and item != category:
                    raise ValueError("Wrong category")
                if key == "count":
                    declared = integer(item)
        reader.take("}")
        if reader.peek() or not {"files", "categoryType"} <= seen:
            raise ValueError("Incomplete index")
        if count != declared:
            raise ValueError("Wrong record count")
        return reader.digest.hexdigest()
