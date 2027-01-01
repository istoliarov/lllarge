"""Discover Smart Switch boundaries before the normal scanner can enter a backup."""

from __future__ import annotations

import os
import stat
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from lllarge.scanner.smart_manifest import path_key

_FORBIDDEN = {"smartswitch", "securefolder", "apkfile", "category_icon"}
_MARKER = "SmartSwitchBackup.json"


def ordered(paths: list[Path] | set[Path]) -> list[Path]:
    return sorted(paths, key=lambda p: (path_key(str(p)), str(p)))


def _linked(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def checked_stat(path: Path, root: Path) -> os.stat_result:
    """Check each segment without resolving through a symlink or a Windows junction."""
    parts = path.relative_to(root).parts
    info = root.lstat()
    if _linked(info):
        raise ValueError("Unsafe root")
    current = root
    for part in parts:
        current = current / part
        info = current.lstat()
        if _linked(info):
            raise ValueError("Unsafe path")
    return info


def _marker(folder: Path) -> bool:
    if os.path.lexists(folder / _MARKER):
        return True
    if os.path.lexists(folder / "APKFILE") and os.path.lexists(folder / "CATEGORY_ICON"):
        return True
    for group in ("Photo", "Video"):
        try:
            info = (folder / group).lstat()
        except FileNotFoundError:
            continue
        if not _linked(info) and stat.S_ISDIR(info.st_mode):
            if os.path.lexists(folder / group / "SmartSwitch"):
                return True
    return False


def inside_backup(path: Path) -> bool:
    return any(_marker(p) for p in (path, *path.parents))


def _entry_order(entry: os.DirEntry) -> tuple[str, str]:
    return path_key(entry.name), entry.name


def _entries(folder: Path, check: Callable[[], None]) -> list[os.DirEntry]:
    check()
    with os.scandir(folder) as entries:
        items = []
        for index, entry in enumerate(entries):
            if index % 256 == 0:
                check()
            items.append(entry)
        return sorted(items, key=_entry_order)


@dataclass(slots=True)
class Boundary:
    root: Path
    scopes: set[Path] = field(default_factory=set)
    warnings: set[str] = field(default_factory=set)

    def covers(self, path: Path) -> bool:
        # True for both a selected descendant and the ancestors leading to it.
        return any(path.is_relative_to(p) or p.is_relative_to(path) for p in self.scopes)

    def walk(
        self, folder: Path, check: Callable[[], None]
    ) -> Iterator[tuple[Path, os.stat_result]]:
        stack = [folder]
        while stack:
            directory = stack.pop()
            try:
                entries = _entries(directory, check)
            except OSError:
                self.warnings.add("unreadable")
                continue
            if any(item.name.casefold() == _MARKER.casefold() for item in entries):
                self.warnings.add("unknown_structure")
                continue
            children = []
            for entry in entries:
                check()
                if entry.name.casefold() in _FORBIDDEN:
                    continue
                path = Path(entry.path)
                if not self.covers(path):
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    self.warnings.add("unreadable")
                    continue
                if _linked(info):
                    self.warnings.add("unsafe_path")
                elif stat.S_ISDIR(info.st_mode):
                    children.append(path)
                elif stat.S_ISREG(info.st_mode):
                    yield path, info
            stack.extend(reversed(children))


def discover(
    sources: list[Path], include_ordinary: bool, check: Callable[[], None]
) -> tuple[list[Boundary], list[Path]]:
    roots: dict[Path, Boundary] = {}
    ordinary: list[Path] = []
    paths = {Path(os.path.abspath(src)) for src in sources}
    chosen = [p for p in ordered(paths) if not any(parent in paths for parent in p.parents)]
    visited: set[Path] = set()
    blocked = False
    for source in chosen:
        check()
        # Stop at the OUTERMOST backup. A nested marker cannot release a protected subtree.
        for parent in reversed(source.parents):
            if parent in visited:
                continue
            if _linked(parent.lstat()):
                blocked = True
                break
            if _marker(parent):
                roots.setdefault(parent, Boundary(parent)).scopes.add(source)
                break
            visited.add(parent)
        else:
            info = source.lstat()
            if _linked(info):
                blocked = True
                continue
            if stat.S_ISREG(info.st_mode):
                if include_ordinary:
                    ordinary.append(source)
                continue
            stack = [source]
            while stack:
                current = stack.pop()
                entries = _entries(current, check)
                names = {entry.name.casefold() for entry in entries}
                if (
                    _MARKER.casefold() in names
                    or (names & {"photo", "video"} and _marker(current))
                    or {"apkfile", "category_icon"} <= names
                ):
                    roots[current] = Boundary(current, {current})
                    continue
                for entry in entries:
                    check()
                    if entry.is_symlink() or (
                        os.name == "nt" and _linked(entry.stat(follow_symlinks=False))
                    ):
                        blocked = True
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(Path(entry.path))
                    elif include_ordinary and entry.is_file(follow_symlinks=False):
                        ordinary.append(Path(entry.path))
    if not roots:
        if blocked and not include_ordinary:
            # Preserve safe siblings without allowing the generic walker to follow a link.
            return discover(sources, True, check)
        if not blocked:
            ordinary = sources
    return [roots[p] for p in ordered(set(roots))], ordinary
