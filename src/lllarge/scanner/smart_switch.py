"""Read-only Samsung Smart Switch discovery, preview and upload selection."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

from lllarge.platform.paths import is_system_junk, normalize_filename
from lllarge.scanner.smart_manifest import integer, path_key, read_manifest, record_key
from lllarge.scanner.smart_media import PHOTO_EXTS, VIDEO_EXTS, Probe, filename_date, probe_media
from lllarge.scanner.smart_roots import Boundary, checked_stat, discover

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_ORIGIN_REF = re.compile(r"([a-fA-F0-9]{64})/(\d{1,19})")
_ORIGIN_FILE = re.compile(r"([a-fA-F0-9]{64})_(\d{1,19})")


class ScanCancelled(RuntimeError):
    """Local discovery stopped before a plan was published."""


@dataclass(slots=True)
class SmartFile:
    path: Path
    backup_id: str
    folder: str
    captured_at: str | None = None
    date_source: str = "unknown"
    favorite: bool | None = None
    origin: bool = False
    motion: tuple[int, int] | None = None
    warnings: list[str] = field(default_factory=list)
    linked_path: str | None = None
    date_local: str | None = None
    embedded_at: str | None = None
    motion_time_us: int | None = None
    size: int = 0
    mtime_ns: int = 0


@dataclass(slots=True)
class SmartScan:
    backups: list[dict] = field(default_factory=list)
    files: list[SmartFile] = field(default_factory=list)
    exclusions: dict[Path, tuple[str, int | None]] = field(default_factory=dict)
    ordinary: list[Path] = field(default_factory=list)
    revision: str = ""


@dataclass(slots=True)
class _Entry:
    file: SmartFile
    reason: str | None = None
    taken: int | None = None
    modified: int | None = None
    origin_ref: tuple[str, int] | None = None
    motion_hint: bool = False
    matched: bool = False
    parent_folder: str | None = None

    def match(self, row: dict, category: str) -> None:
        name = row.get("FileName")
        if (
            self.matched
            or row.get("CategoryType", category) != category
            or not isinstance(name, str)
            or path_key(name) != path_key(self.file.path.name)
        ):
            self.reason = "smart_ambiguous"
        elif integer(row.get("Length")) != self.file.size:
            self.reason = "smart_size"
        self.matched = True
        if self.reason:
            return
        self.taken = integer(row.get("Taken"))
        if row.get("Taken") is not None and self.taken is None:
            self.taken = 0
        self.modified = integer(row.get("DateModified"))
        favorite = row.get("is_favorite")
        self.file.favorite = favorite if isinstance(favorite, bool) else None
        origin = row.get("OriginHash")
        ref = _ORIGIN_REF.fullmatch(origin) if isinstance(origin, str) else None
        length = integer(row.get("OriginSize"))
        if ref and length and int(ref[2]) == length:
            self.origin_ref = (ref[1].lower(), length)
        self.motion_hint = any(
            row.get(k) not in (None, False, "0", "", [], -1, "-1")
            for k in ("SefType", "SefSubType", "SefTypes")
        )


def _date(ms: int | None, *, modified: bool = False) -> datetime | None:
    if ms is None:
        return None
    if modified and 100_000_000 <= ms < 10_000_000_000:
        ms *= 1000
    if 10_000_000_000 <= ms < 4_102_444_800_000:
        return _EPOCH + timedelta(milliseconds=ms)
    return None


def _iso(day: datetime) -> str:
    return day.astimezone(UTC).isoformat(timespec="milliseconds")


def _set_date(entry: _Entry, probe: Probe, offset: int | None) -> None:
    file = entry.file
    taken = _date(entry.taken)
    embedded = probe.date
    if entry.taken is not None and not taken:
        file.warnings.append("taken_invalid")
    if embedded and not 1900 <= embedded.year < 2100:
        embedded = None
    if embedded:
        source = "quicktime" if file.path.suffix.lower() in VIDEO_EXTS else "exif"
    else:
        source = "filename"
    fallback = embedded or (None if taken else filename_date(file.path.stem))
    if fallback and not 1900 <= fallback.year < 2100:
        fallback = None
    if fallback and fallback.tzinfo is None:
        file.date_local = fallback.isoformat(timespec="milliseconds")
        if offset is not None and -840 <= offset <= 840:
            fallback = fallback.replace(tzinfo=timezone(timedelta(minutes=offset)))
    if embedded and fallback and fallback.tzinfo:
        file.embedded_at = _iso(fallback)
        if taken and abs(taken - fallback) >= timedelta(seconds=1):
            file.warnings.append("date_conflict")
    if taken:
        file.date_source = "taken"
        file.captured_at = _iso(taken)
    elif fallback:
        file.date_source = source
        if fallback.tzinfo:
            file.captured_at = _iso(fallback)
        else:
            file.warnings.append("date_local")
    else:
        modified = _date(entry.modified, modified=True)
        day = modified or _date(file.mtime_ns // 1_000_000)
        if day:
            file.captured_at = _iso(day)
            file.date_source = "modified" if modified else "mtime"
        file.warnings.append("date_approximate")


def _date_match(file: SmartFile, options: dict) -> bool:
    chosen = options.get("date_overrides", {}).get(str(file.path))
    if chosen:
        day = _iso(datetime.fromisoformat(chosen))[:10]
        return (options.get("from_date") or "") <= day <= (options.get("to_date") or "9999")
    uncertain = file.date_source in ("modified", "mtime", "unknown") or not file.captured_at
    if uncertain and not options.get("include_undated", True):
        return False
    value = file.captured_at or file.date_local
    if not value or file.date_source in ("modified", "mtime"):
        return True
    return (options.get("from_date") or "") <= value[:10] <= (options.get("to_date") or "9999")


def _root_id(root: Path) -> str:
    return hashlib.sha256(os.path.normcase(str(root)).encode("utf-8")).hexdigest()[:24]


class _Scanner:
    def __init__(self, options: dict, inspect_media: bool, should_stop: Callable[[], bool] | None):
        self.result = SmartScan()
        self.should_stop = should_stop
        self.inspect = inspect_media
        self.options = options
        self.hash = hashlib.sha256()
        self.excluded = {Path(p) for p in options.get("excluded_files") or []}
        self.folders = {path_key(p) for p in options.get("folders") or []}
        self.extensions = {p.lower() for p in options.get("allowed_extensions") or []}
        self.stamp(
            {
                k: sorted(v) if isinstance(v, list) and all(isinstance(p, str) for p in v) else v
                for k, v in options.items()
            }
        )

    def stamp(self, value: object) -> None:
        self.hash.update(json.dumps(value, sort_keys=True, default=str).encode() + b"\n")

    def check(self) -> None:
        if self.should_stop and self.should_stop():
            raise ScanCancelled("Smart Switch scan cancelled")

    def scan(self, sources: list[Path]) -> SmartScan:
        self.check()
        roots, ordinary = discover(sources, self.options.get("include_ordinary", False), self.check)
        self.result.ordinary = ordinary
        self.stamp(sorted(set(str(s.absolute()) for s in sources)))
        for index, root in enumerate(roots):
            self.backup(root, index + 1)
        if roots:
            for path in ordinary:
                self.check()
                info = path.lstat()
                self.stamp((path, info.st_size, info.st_mtime_ns))
        self.result.revision = self.hash.hexdigest()
        self.check()
        return self.result

    def backup(self, scope: Boundary, number: int) -> None:
        root = scope.root
        key = _root_id(root)
        summary = {
            "id": key,
            "label": f"Smart Switch {number}",
            "path": str(root),
            "photos": 0,
            "videos": 0,
            "bytes": 0,
            "favorites": 0,
            "has_origins": False,
            "origins": 0,
            "origin_bytes": 0,
            "first_date": None,
            "last_date": None,
            "missing_files": 0,
            "invalid_records": 0,
        }
        self.stamp(root)
        for name in ("SmartSwitchBackup.json", "SECUREFOLDER"):
            try:
                marker = (root / name).lstat()
                self.stamp((name, marker.st_size, marker.st_mtime_ns))
                if name == "SECUREFOLDER":
                    scope.warnings.add("protected")
            except FileNotFoundError:
                pass
            except OSError:
                scope.warnings.add("unreadable")
        self.found_folders: set[str] = set()
        known = False
        for category in ("PHOTO", "VIDEO"):
            self.references: dict[tuple[str, int], list[SmartFile]] = {}
            for origin in (False, True):
                base = root / (category + "_ORIGIN" if origin else category.title())
                if not scope.covers(base):
                    continue
                try:
                    info = checked_stat(base, root)
                except FileNotFoundError:
                    continue
                except ValueError:
                    scope.warnings.add("unsafe_path")
                    continue
                except OSError:
                    scope.warnings.add("unreadable")
                    continue
                if not stat.S_ISDIR(info.st_mode):
                    continue
                known = True
                self.stamp(base)
                if origin:
                    summary["has_origins"] = True
                    if not self.options.get("include_origins"):
                        continue
                entries = self.category(scope, base, category, origin, summary)
                if origin:
                    self.link_origins(entries)
                for entry in entries:
                    self.check()
                    if entry.origin_ref and not entry.reason:
                        self.references.setdefault(entry.origin_ref, []).append(entry.file)
                    self.consider(scope, category, entry, summary)
        if not known:
            scope.warnings.add("unknown_structure")
        if summary["missing_files"]:
            scope.warnings.add("missing_files")
        if summary["invalid_records"]:
            scope.warnings.add("invalid_records")
        summary["folders"] = sorted(self.found_folders)
        summary["warnings"] = sorted(scope.warnings)
        self.result.backups.append(summary)

    def category(
        self, scope: Boundary, base: Path, category: str, origin: bool, summary: dict
    ) -> list[_Entry]:
        entries = []
        indexed: dict[str, _Entry] = {}
        for path, stat_info in scope.walk(base, self.check):
            size = stat_info.st_size
            self.stamp((path, size, stat_info.st_mtime_ns, stat_info.st_ino))
            rel = path.relative_to(base)
            key = path_key(rel.as_posix())
            folder = normalize_filename(rel.parent.as_posix()) if not origin else base.name
            file = SmartFile(
                path,
                summary["id"],
                folder,
                origin=origin,
                size=size,
                mtime_ns=stat_info.st_mtime_ns,
            )
            entry = _Entry(file)
            entries.append(entry)
            if key in indexed:
                indexed[key].reason = entry.reason = "smart_ambiguous"
            else:
                indexed[key] = entry
        if origin:
            return entries
        manifest = base / "SmartSwitch" / "tmp" / category / f"{category}_INFO.json"
        missing = invalid = 0
        whole = any(base.is_relative_to(p) for p in scope.scopes)
        prefixes = [
            path_key(p.relative_to(base).as_posix()) for p in scope.scopes if p.is_relative_to(base)
        ]
        excluded_keys = {
            path_key(p.relative_to(base).as_posix())
            for p in self.excluded
            if p.is_relative_to(base)
        }

        def accept(row: object) -> None:
            nonlocal missing, invalid
            self.check()
            if not isinstance(row, dict) or not (key := record_key(row)):
                invalid += 1
                return
            if key in indexed:
                indexed[key].match(row, category)
                return
            if key in excluded_keys or not (
                whole or any(key == p or key.startswith(p + "/") for p in prefixes)
            ):
                return
            # Never turn a manifest path into a path to open, even for missing records.
            folder = key.rpartition("/")[0] or "."
            if not self.selected(summary["id"], category, folder, row.get("is_favorite")):
                return
            if self.options.get("from_date") or self.options.get("to_date"):
                taken = _date(integer(row.get("Taken")))
                if taken and not (
                    (self.options.get("from_date") or "")
                    <= taken.date().isoformat()
                    <= (self.options.get("to_date") or "9999")
                ):
                    return
            missing += 1

        try:
            info = checked_stat(manifest, scope.root)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("Invalid manifest file")
            self.stamp((manifest, info.st_mtime_ns, info.st_size))
            signature = read_manifest(manifest, category, accept, self.check)
            self.stamp(signature)
            after = checked_stat(manifest, scope.root)
            if (after.st_mtime_ns, after.st_size) != (info.st_mtime_ns, info.st_size):
                raise ValueError("Index changed")
        except (OSError, ValueError):
            scope.warnings.add(category.lower() + "_manifest")
            self.stamp("invalid")
            # Nothing from a partially parsed document can survive, even for manual fallback.
            for entry in entries:
                file = entry.file
                file.favorite = entry.taken = entry.modified = entry.origin_ref = None
                entry.motion_hint = False
                entry.matched = False
                if entry.reason not in ("smart_ambiguous", "smart_size"):
                    entry.reason = "smart_manifest"
        else:
            summary["missing_files"] += missing
            summary["invalid_records"] += invalid
        for entry in entries:
            self.check()
            if not entry.matched:
                if self.options.get("allow_unlisted") and entry.reason in (None, "smart_manifest"):
                    entry.reason = None
                    entry.file.warnings.append("unlisted")
                elif not entry.reason:
                    entry.reason = "smart_unlisted"
        return entries

    def link_origins(self, entries: list[_Entry]) -> None:
        by_ref: dict[tuple[str, int], list[_Entry]] = {}
        for entry in entries:
            self.check()
            file = entry.file
            match = _ORIGIN_FILE.fullmatch(file.path.stem)
            if match and int(match[2]) == file.size:
                by_ref.setdefault((match[1].lower(), file.size), []).append(entry)
            else:
                file.warnings.append("origin_unlinked")
        for key, group in by_ref.items():
            matches = self.references.get(key, [])
            if len(group) == len(matches) == 1:
                primary = matches[0]
                group[0].parent_folder = primary.folder
                if primary.path not in self.result.exclusions:
                    group[0].file.linked_path = str(primary.path)
                else:
                    group[0].file.warnings.append("origin_unlinked")
            else:
                for entry in group:
                    reason = "origin_ambiguous" if matches else "origin_unlinked"
                    entry.file.warnings.append(reason)

    def selected(
        self, backup_id: str, category: str, folder: str | None, favorite: bool | None
    ) -> bool:
        opts = self.options
        if opts.get("backup_ids") is not None and backup_id not in opts["backup_ids"]:
            return False
        if opts.get("media_type", "all") not in ("all", category.lower()):
            return False
        if opts.get("favorites_only") and favorite is not True:
            return False
        # An unlinked original is an independent, explicit selection. Never infer that
        # it came from the camera. A linked original follows its primary's folder.
        if opts.get("folders") is not None and folder and path_key(folder) not in self.folders:
            return False
        if opts.get("camera_only"):
            folder = path_key(folder or "")
            if folder != "dcim/camera" and not folder.startswith("dcim/camera/"):
                return False
        return True

    def consider(self, scope: Boundary, category: str, entry: _Entry, summary: dict) -> None:
        file = entry.file
        ext = file.path.suffix.lower()
        valid = PHOTO_EXTS if category == "PHOTO" else VIDEO_EXTS
        reason = entry.reason
        if self.options.get("ignore_system_files", True) and is_system_junk(file.path):
            reason = "system_file"
        elif ext not in valid or (self.extensions and ext not in self.extensions):
            reason = "excluded_format"
        if not reason:
            self.found_folders.add(file.folder)
            summary["photos" if category == "PHOTO" else "videos"] += 1
            summary["bytes"] += file.size
            summary["favorites"] += int(file.favorite is True)
            if file.origin:
                summary["origins"] += 1
                summary["origin_bytes"] += file.size
            folder = entry.parent_folder if file.origin else file.folder
            if file.path in self.excluded or not self.selected(
                file.backup_id, category, folder, file.favorite
            ):
                reason = "smart_filtered"
        probe = Probe()
        if not reason and self.inspect:
            try:
                info = checked_stat(file.path, scope.root)
                if (info.st_size, info.st_mtime_ns) != (file.size, file.mtime_ns):
                    raise OSError("File changed")
            except ValueError:
                reason = "smart_unsafe"
            except OSError:
                reason = "smart_unreadable"
            if not reason:
                try:
                    probe = probe_media(file.path, file.size)
                except ValueError:
                    reason = "smart_invalid_media"
                except OSError:
                    reason = "smart_unreadable"
                file.motion = probe.motion
                file.motion_time_us = probe.motion_time_us
                if probe.warning:
                    file.warnings.append(probe.warning)
                elif entry.motion_hint and not probe.motion and category == "PHOTO":
                    file.warnings.append("motion_unknown")
        if not reason:
            _set_date(entry, probe, self.options.get("utc_offset_minutes"))
            day = file.captured_at or file.date_local
            if day and file.date_source not in ("modified", "mtime"):
                summary["first_date"] = min(summary["first_date"] or day, day)
                summary["last_date"] = max(summary["last_date"] or day, day)
            if not _date_match(file, self.options):
                reason = "smart_filtered"
        if reason:
            self.result.exclusions[file.path] = (reason, file.size)
        else:
            self.result.files.append(file)


def scan_smart_switch(
    sources: list[Path],
    options: dict,
    *,
    inspect_media: bool = False,
    should_stop: Callable[[], bool] | None = None,
) -> SmartScan:
    """Survey without opening media by default. Only explicit inspection probes headers."""
    return _Scanner(options, inspect_media, should_stop).scan(sources)
