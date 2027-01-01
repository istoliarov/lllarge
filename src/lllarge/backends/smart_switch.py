"""Optional metadata for a planned upload and explicit transport capabilities."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from lllarge.errors import PermanentAssetError

if TYPE_CHECKING:
    from lllarge.scanner.live_conversion import LiveResource


@dataclass(frozen=True, slots=True)
class UploadMetadata:
    """A verified time and one of a whole file, a clip or a generated resource."""

    captured_at: str | None = None
    offset_minutes: int | None = None
    offset: int = 0
    length: int | None = None
    filename: str | None = None
    resource: LiveResource | None = field(default=None, repr=False)
    resource_sha256: str | None = None

    def size(self, source_size: int) -> int:
        if type(self.offset) is not int or self.offset < 0:
            raise PermanentAssetError("Invalid upload offset")
        if self.resource_sha256 is not None and (
            self.resource is None or not re.fullmatch(r"[0-9a-fA-F]{64}", self.resource_sha256)
        ):
            raise PermanentAssetError("Invalid resource checksum")
        if self.resource is not None:
            size = self.resource.length
            if (
                self.offset
                or self.length is not None
                or type(size) is not int
                or not 0 < size < 2**63
            ):
                raise PermanentAssetError("Invalid generated resource length")
            return size
        if self.length is None:
            if self.offset:
                raise PermanentAssetError("Missing upload length")
            return source_size
        if type(self.length) is not int or not 0 < self.length <= source_size - self.offset:
            raise PermanentAssetError("Invalid upload range")
        return self.length

    def name(self, path: Path) -> str:
        if self.resource is None and self.filename is None:
            return path.name if self.length is None else path.with_suffix(".mp4").name
        name = self.filename
        if (
            not isinstance(name, str)
            or not name.strip()
            or name in (".", "..")
            or any(ch in name for ch in ("/", "\\", ":"))
            or any(ord(ch) < 32 for ch in name)
            or (self.length is not None and Path(name).suffix.lower() != ".mp4")
            or (
                self.resource is not None
                and (
                    self.resource.suffix not in (".jpg", ".heic", ".mov")
                    or Path(name).suffix.lower() != self.resource.suffix
                )
            )
        ):
            raise PermanentAssetError("Invalid upload filename")
        return name

    def registration_key(self) -> UploadMetadata | tuple:
        """Keep prepared movie headers out of the deferred-registration cache."""
        if self.resource is None or not self.resource_sha256:
            return self
        return (
            self.filename,
            self.captured_at,
            self.offset_minutes,
            self.resource.length,
            self.resource_sha256,
        )

    def capture_time(self) -> datetime | None:
        """Keep the original instant. Never infer the phone's zone from the PC."""
        minutes = self.offset_minutes
        if minutes is not None and (type(minutes) is not int or abs(minutes) > 14 * 60):
            raise PermanentAssetError("Invalid capture offset")
        if self.captured_at is None:
            return None
        try:
            when = datetime.fromisoformat(self.captured_at)
            if when.tzinfo is None and minutes is None:
                raise ValueError
            if minutes is not None:
                zone = timezone(timedelta(minutes=minutes))
                when = when.astimezone(zone) if when.tzinfo else when.replace(tzinfo=zone)
            offset = when.utcoffset()
            if offset is None or abs(offset) > timedelta(hours=14) or offset % timedelta(minutes=1):
                raise ValueError
            when.astimezone(UTC)  # Check representability before sending any bytes.
            return when
        except (ValueError, TypeError, OverflowError):
            raise PermanentAssetError("Invalid capture time") from None


def smart_capabilities(backend: object) -> dict[str, bool]:
    """Opt in per transport. A two-file upload cannot prove a native Live Photo."""
    features = getattr(backend, "smart_features", ())
    keys = ("albums", "favorites", "live_photo", "live_pair", "clips", "dates")
    return {key: key in features for key in keys}
