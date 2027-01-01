"""Smart Switch planning. Never trust a client path as a source of media."""

from __future__ import annotations

import hashlib
import json
import os
from collections import Counter, defaultdict
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from lllarge.db.store import StateStore
from lllarge.i18n import tr
from lllarge.platform.paths import to_os_path
from lllarge.scanner.metadata import STREAM_CHUNK_BYTES
from lllarge.scanner.smart_switch import SmartFile, SmartScan, scan_smart_switch

VIDEO_TYPES = {".mp4", ".mov", ".m4v", ".avi", ".3gp", ".mkv", ".webm"}


class SmartOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    backup_ids: list[str] | None = None
    folders: list[str] | None = None
    camera_only: bool = False
    media_type: Literal["all", "photo", "video"] = "all"
    favorites_only: bool = False
    include_origins: bool = False
    include_ordinary: bool = False
    allow_unlisted: bool = False
    from_date: date | None = None
    to_date: date | None = None
    include_undated: bool = True
    utc_offset_minutes: int | None = Field(default=None, ge=-840, le=840)
    excluded_files: list[str] = Field(default_factory=list)
    motion: Literal["original", "clip", "live", "pair"] = "original"
    albums: bool = False
    favorites: bool = False
    apply_existing: bool = False
    album_names: dict[str, str] = Field(default_factory=dict)
    album_ids: dict[str, str] = Field(default_factory=dict)
    date_overrides: dict[str, str] = Field(default_factory=dict)
    version_links: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_fields(self):
        if self.from_date and self.to_date and self.from_date > self.to_date:
            raise ValueError("Invalid date range")
        for value in self.date_overrides.values():
            parsed = datetime.fromisoformat(value)
            if (
                parsed.tzinfo is None
                or not 1900 <= parsed.year < 2100
                or abs(parsed.utcoffset().total_seconds()) > 14 * 3600
            ):
                raise ValueError("Missing UTC offset")
        for value in (*self.album_names.values(), *self.album_ids.values()):
            if len(value) > 255 or any(ord(c) < 32 for c in value):
                raise ValueError("Invalid album")
        return self

    def check(self, capabilities: dict, remote: bool) -> None:
        if (
            (self.albums and not capabilities.get("albums"))
            or (self.favorites and not capabilities.get("favorites"))
            or (self.motion == "clip" and not capabilities.get("clips"))
            or (self.motion == "pair" and not capabilities.get("live_pair"))
            or (self.motion == "live" and not capabilities.get("live_photo"))
            or (not remote and (self.albums or self.favorites))
        ):
            raise ValueError(tr("msg.smart_unavailable"))


def span_digest(path: Path, offset: int, length: int, *, whole: bool = False):
    """Read a clip, optionally hashing the whole original on the same pass."""
    media = hashlib.sha256()
    clip = hashlib.sha256()
    with to_os_path(path).open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        end = offset + length
        if offset < 0 or length <= 0 or end > size:
            raise OSError("Invalid media range")
        position = 0 if whole else stream.seek(offset)
        stop = size if whole else end
        while position < stop:
            block = stream.read(min(stop - position, STREAM_CHUNK_BYTES))
            if not block:
                raise OSError("Incomplete media")
            if whole:
                media.update(block)
            if position < end and position + len(block) > offset:
                clip.update(memoryview(block)[max(0, offset - position) : end - position])
            position += len(block)
    return media.hexdigest(), clip.hexdigest()


def checked_source(path: Path, info: dict):
    # Reject a replaced file or a directory changed to a reparse point since planning.
    if path.is_symlink() or path.is_junction() or path.resolve() != path.absolute():
        raise OSError("Smart Switch source changed")
    st = to_os_path(path).stat()
    if "inode" in info and (st.st_dev, st.st_ino) != (info["device"], info["inode"]):
        raise OSError("Smart Switch source replaced")
    if (st.st_size, st.st_mtime_ns) != (info["source_size"], info["mtime_ns"]):
        raise OSError("Smart Switch source changed")
    return st


def file_details(file: SmartFile, options: dict, originals: dict[str, SmartFile]) -> dict:
    name = str(file.path)
    override = options.get("date_overrides", {}).get(name)
    linked = options.get("version_links", {}).get(name, file.linked_path)
    if linked and str(linked) not in originals and name not in options.get("version_links", {}):
        linked = None
    if linked:
        other = originals.get(str(linked))
        if (
            not file.origin
            or not other
            or other.origin
            or other.backup_id != file.backup_id
            or (other.path.suffix.lower() in VIDEO_TYPES)
            != (file.path.suffix.lower() in VIDEO_TYPES)
        ):
            raise ValueError(tr("msg.smart_changed"))
    captured = file.captured_at
    source = file.date_source
    offset = options.get("utc_offset_minutes") if file.date_local and source != "taken" else None
    if override:
        chosen = datetime.fromisoformat(override)
        offset = int(chosen.utcoffset().total_seconds() / 60)
        captured = chosen.astimezone(UTC).isoformat()
        source = "manual"
    if linked and (not captured or source in ("modified", "mtime", "unknown")):
        primary = originals[str(linked)]
        if primary.captured_at and primary.date_source not in ("modified", "mtime", "unknown"):
            captured = primary.captured_at
            source = "linked"
    return {
        "backup_id": file.backup_id,
        "folder": file.folder,
        "origin": file.origin,
        "linked_path": str(linked) if linked else None,
        "favorite": file.favorite,
        "video": file.path.suffix.lower() in VIDEO_TYPES,
        "date_source": source,
        "captured_at": captured,
        "alternate_dates": sorted(
            {value for value in (file.captured_at, file.embedded_at) if value and value != captured}
        ),
        "date_local": file.date_local,
        "motion": bool(file.motion),
        "motion_range": file.motion,
        "motion_time_us": file.motion_time_us,
        "warnings": [
            warning for warning in file.warnings if not (linked and warning.startswith("origin_"))
        ],
        "mtime_ns": file.mtime_ns,
        "source_size": file.size,
        "offset_minutes": offset,
        "date_status": "pending" if captured else "unknown",
        "album_status": "off",
        "favorite_status": "off",
    }


def collect_details(scan: SmartScan, options: dict, paths: set[Path]) -> dict[Path, dict]:
    files = {str(f.path): f for f in scan.files if f.path in paths}
    return {f.path: file_details(f, options, files) for f in files.values()}


def reconcile_dates(units) -> None:
    """Choose a deterministic date for equal media, retaining each source's provenance."""
    by_content = defaultdict(list)
    for u in units:
        if u.smart and u.item_kind != "motion_clip":
            by_content[(u.primary_size, u.sha256)].append(u)
    for group in by_content.values():
        if len(group) < 2:
            continue

        def rank(unit):
            origin = unit.smart["date_source"].lower()
            weight = {
                "manual": 0,
                "taken": 1,
                "exif": 2,
                "quicktime": 2,
                "linked": 3,
                "filename": 4,
            }.get(origin, 5)
            return (not unit.captured_at, weight, str(unit.primary_path))

        chosen = min(group, key=rank)
        dates = sorted({u.captured_at for u in group if u.captured_at})
        favorites = {u.smart["favorite"] for u in group} - {None}
        for u in group:
            if len(dates) > 1:
                u.smart["warnings"].append("date_conflict")
                u.smart["alternate_dates"] = [d for d in dates if d != chosen.captured_at]
                u.smart["original_date"] = u.captured_at
            if len(favorites) > 1:
                u.smart["warnings"].append("favorite_conflict")
            u.captured_at = chosen.captured_at
            u.smart["captured_at"] = chosen.captured_at
            u.smart["date_source"] = chosen.smart["date_source"]
            u.smart["offset_minutes"] = chosen.smart["offset_minutes"]


def operation(info: dict, options: dict) -> tuple[str, str | None]:
    key = "__origins__" if info["origin"] else info["folder"]
    default = tr("msg.smart_versions") if info["origin"] else key
    return (
        options.get("album_names", {}).get(key, default).strip(),
        options.get("album_ids", {}).get(key) or None,
    )


def plan_summary(
    scan: SmartScan,
    options: dict,
    capabilities: dict,
    rows: list[dict],
    job_id: str,
) -> dict:
    counts = Counter()
    warnings = set()
    actions, existing = set(), set()
    prior = {
        r.get("sha256"): r.get("remote_asset_id")
        for r in rows
        if r.get("skip_reason") in ("already_in_icloud", "already_uploaded_local")
    }
    for row in rows:
        info = row.pop("smart", None)
        if not info:
            continue
        if row["item_kind"] == "motion_clip":
            counts["clips"] += 1
            if row["status"] == "queued":
                counts["clip_bytes"] += row["total_size_bytes"]
        elif row["item_kind"] == "motion_movie":
            info["date_status"] = "off"
        else:
            counts["live_pairs"] += int(row["item_kind"] == "motion_still")
            if options.get("motion") == "pair":
                counts["live_fallback"] += int(
                    bool(
                        {"live_unsupported", "motion_invalid", "motion_conflict"}.intersection(
                            info["warnings"]
                        )
                    )
                )
            counts["live_inferred"] += int("live_inferred" in info["warnings"])
            video = Path(row["filename"]).suffix.lower() in VIDEO_TYPES
            counts["videos" if video else "photos"] += 1
            counts["motion_photos"] += int(bool(info.get("motion")))
            counts["origins"] += int(info["origin"])
            counts["favorites"] += int(info["favorite"] is True)
            counts["undated"] += int(
                not info["captured_at"] or info["date_source"] in ("mtime", "modified", "unknown")
            )
            counts["conflicts"] += int(
                any("conflict" in w or "ambiguous" in w for w in info["warnings"])
            )
            warnings.update(info["warnings"])
            digest = row.get("sha256")
            seen = digest in prior
            info["existing"] = seen
            info["existing_id"] = prior.get(digest)
            album, album_id = operation(info, options)
            if options.get("albums"):
                info.update(album_name=album, album_id=album_id)
            for enabled, key, identity in (
                (options.get("albums") and album, "album", album_id or album),
                (options.get("favorites") and info["favorite"] is True, "favorite", ""),
            ):
                if not enabled or not digest:
                    continue
                if seen and not options.get("apply_existing"):
                    info[key + "_status"] = "skipped"
                elif info.get("ambiguous"):
                    info[key + "_status"] = "uncertain"
                    warnings.add("ambiguous_remote")
                else:
                    action = (digest, key, identity)
                    actions.add(action)
                    if seen:
                        existing.add(action)
                    info[key + "_status"] = "pending"
        row["smart_json"] = json.dumps(info, ensure_ascii=False, separators=(",", ":"))
    return {
        "revision": hashlib.sha256((job_id + scan.revision).encode()).hexdigest(),
        "requires_review": True,
        "backups": scan.backups,
        "capabilities": capabilities,
        "actions": len(actions),
        "existing_actions": len(existing),
        "warnings": sorted(warnings),
        **{
            k: counts[k]
            for k in (
                "photos",
                "motion_photos",
                "live_pairs",
                "live_fallback",
                "live_inferred",
                "videos",
                "origins",
                "favorites",
                "clips",
                "clip_bytes",
                "conflicts",
                "undated",
            )
        },
    }


def save_plan(
    store: StateStore, job_id: str, sources: list[Path], opts: dict, scan: SmartScan, summary: dict
) -> None:
    with store.transaction() as conn:
        conn.execute(
            "INSERT INTO smart_plans(job_id,sources,options,revision) VALUES(?,?,?,?)",
            (
                job_id,
                json.dumps([str(p.absolute()) for p in sources]),
                json.dumps(opts),
                scan.revision,
            ),
        )
        conn.execute(
            """UPDATE jobs SET config_json=json_set(config_json,'$.smart_switch',json(?))
               WHERE id=?""",
            (json.dumps(summary, ensure_ascii=False), job_id),
        )


def validate_plan(store: StateStore, job_id: str, config: dict, revision: str | None) -> None:
    with store.transaction() as conn:
        entry = conn.execute("SELECT * FROM smart_plans WHERE job_id=?", (job_id,)).fetchone()
    if not entry:
        raise ValueError(tr("msg.smart_changed"))
    if entry["confirmed"]:
        return
    if not revision or config["smart_switch"]["revision"] != revision:
        raise ValueError(tr("msg.smart_confirm"))
    sources = [Path(p) for p in json.loads(entry["sources"])]
    try:
        current = scan_smart_switch(sources, json.loads(entry["options"]), inspect_media=False)
    except OSError as exc:
        raise ValueError(tr("msg.smart_changed")) from exc
    if current.revision != entry["revision"] or not current.backups:
        raise ValueError(tr("msg.smart_changed"))
