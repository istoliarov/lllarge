"""Synthetic backups only. No real photos, sessions, databases or external tools."""

import json
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

from lllarge.scanner.smart_manifest import read_manifest
from lllarge.scanner.smart_switch import ScanCancelled, scan_smart_switch

JPEG = b"\xff\xd8\xff\xd9"
DAY = 1_577_836_800_123


def write(path: Path, data: bytes = JPEG) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def row(name: str, data: bytes = JPEG, **params) -> dict:
    return {
        "FilePath": "/mnt/sdcard/" + name,
        "FileName": Path(name).name,
        "Length": len(data),
        **params,
    }


def manifest(root: Path, rows: list[dict], kind: str = "PHOTO", **params) -> Path:
    path = root / kind.title() / "SmartSwitch" / "tmp" / kind / f"{kind}_INFO.json"
    src = {"files": rows, "count": len(rows), "categoryType": kind, **params}
    return write(path, json.dumps(src).encode())


def test_discovery_multiple_partial_and_no_media_open(tmp_path, monkeypatch):
    a, b = tmp_path / "a", tmp_path / "b"
    camera = "DCIM/Camera/a.jpg"
    downloads = "Downloads/b.jpg"
    good = write(a / "Photo" / camera)
    other = write(a / "Photo" / downloads)
    last = write(b / "Photo" / camera)
    ordinary = write(tmp_path / "random" / "Photo" / "image.jpg")
    blocked = write(a / "SECUREFOLDER" / "secret.jpg")
    write(a / "APKFILE" / "icon.jpg")
    write(a / "CATEGORY_ICON" / "icon.jpg")
    write(a / "Photo" / "SmartSwitch" / "icon.jpg")
    write(a / "SmartSwitchBackup.json", b"{}")
    manifest(a, [row(camera, is_favorite=True, Taken=DAY), row(downloads)])
    manifest(b, [row(camera)])
    opened = []
    original = Path.open

    def traced(path, *args, **kwargs):
        opened.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", traced)
    sources = [tmp_path, a, good.parent, blocked]
    scan = scan_smart_switch(sources, {})
    assert len(scan.backups) == 2
    assert [f.path for f in scan.files] == [good, other, last]
    assert scan.backups[0]["favorites"] == 1
    assert scan.backups[0]["photos"] == 2 and scan.backups[0]["bytes"] == len(JPEG) * 2
    assert not scan.ordinary and not scan.exclusions
    assert opened and all(path.name == "PHOTO_INFO.json" for path in opened)
    reverse = scan_smart_switch(sources[::-1], {}, inspect_media=True)
    assert scan.revision == reverse.revision
    assert set(opened) - {p for p in opened if p.suffix == ".json"} == {good, other, last}
    assert scan_smart_switch([tmp_path], {"include_ordinary": True}).ordinary == [ordinary]
    assert scan_smart_switch([ordinary.parent], {}).ordinary == [ordinary.parent]
    assert not scan_smart_switch([blocked], {"allow_unlisted": True}).files
    partial = scan_smart_switch([good.parent], {})
    assert [f.path for f in partial.files] == [good]
    assert not partial.backups[0]["missing_files"]
    assert [f.path for f in scan_smart_switch([a], {"camera_only": True}).files] == [good]
    selected = scan_smart_switch([tmp_path], {"backup_ids": [scan.backups[1]["id"]]})
    assert [f.path for f in selected.files] == [last]
    assert scan_smart_switch([tmp_path], {"backup_ids": []}).files == []


def test_reasons_and_invalid_paths(tmp_path):
    root = tmp_path / "backup"
    files = [write(root / "Photo" / f"{i}.jpg") for i in range(5)]
    write(files[4], b"oops")
    rows = [
        row("0.jpg", Length=400),
        row("1.jpg"),
        row("1.jpg"),
        row("2.jpg", FileName="other.jpg"),
        row("4.jpg"),
        row("absent.jpg"),
        row("../3.jpg"),
        row("a/../../evil.jpg"),
        row("C:/x.jpg"),
        row("bad.jpg", FilePath="//host/share/bad.jpg"),
    ]
    manifest(root, rows)
    scan = scan_smart_switch([root], {}, inspect_media=True)
    assert not scan.files
    assert [scan.exclusions[f][0] for f in files] == [
        "smart_size",
        "smart_ambiguous",
        "smart_ambiguous",
        "smart_unlisted",
        "smart_invalid_media",
    ]
    assert scan.backups[0]["missing_files"] == 1 and scan.backups[0]["invalid_records"] == 4
    relaxed = scan_smart_switch([root], {"allow_unlisted": True}, inspect_media=True)
    assert [f.path for f in relaxed.files] == [files[3]]
    assert relaxed.files[0].favorite is None
    assert "unlisted" in relaxed.files[0].warnings


def test_corrupt_manifest_clears_partial_rows(tmp_path):
    photo = write(tmp_path / "Photo" / "image.jpg")
    index = manifest(tmp_path, [row("image.jpg", is_favorite=True, Taken=DAY)], count=2)
    video = write(tmp_path / "Video" / "movie.mp4", b"\x00\x00\x00\x0cftypisom")
    manifest(tmp_path, [row("movie.mp4", Length=video.stat().st_size)], "VIDEO")
    for broken in [index.read_bytes(), index.read_bytes()[:-1], b'{"categoryType": "VIDEO"}']:
        write(index, broken)
        scan = scan_smart_switch([tmp_path], {})
        assert [f.path for f in scan.files] == [video]
        assert "photo_manifest" in scan.backups[0]["warnings"]
        assert scan.exclusions[photo][0] == "smart_manifest"
        override = scan_smart_switch([tmp_path], {"allow_unlisted": True}, inspect_media=True)
        assert override.files[0].favorite is None and override.files[0].date_source == "mtime"
        assert [f.path for f in override.files] == [photo, video]


def test_revision_filters_and_dates(tmp_path):
    path = write(tmp_path / "Photo" / "Pictures" / "image.jpg")
    record = row("Pictures/image.jpg", Taken=DAY, is_favorite=True)
    manifest(tmp_path, [record])
    scan = scan_smart_switch([tmp_path], {})
    assert scan.files[0].captured_at == "2020-01-01T00:00:00.123+00:00"
    assert scan.files[0].date_source == "taken"
    for opts in (
        {"media_type": "video"},
        {"folders": []},
        {"excluded_files": [str(path)]},
        {"to_date": "2019-12-31"},
        {"from_date": "2020-01-02"},
        {"allowed_extensions": [".png"]},
    ):
        filtered = scan_smart_switch([tmp_path], opts)
        assert not filtered.files and filtered.revision != scan.revision
    options = {"folders": ["Pictures"], "from_date": "2020-01-01", "favorites_only": True}
    assert len(scan_smart_switch([tmp_path], options).files) == 1
    manifest(tmp_path, [dict(record, Taken=DAY + 1)])
    assert scan_smart_switch([tmp_path], {}).revision != scan.revision
    baseline = scan_smart_switch([tmp_path], {}).revision
    path.write_bytes(JPEG + b"more")
    assert scan_smart_switch([tmp_path], {}).revision != baseline


def test_camera_link_and_independent_versions(tmp_path):
    name = "DCIM/Camera/photo.jpg"
    photo = write(tmp_path / "Photo" / name)
    versions = tmp_path / "PHOTO_ORIGIN" / "data" / "sec" / "photoeditor" / "0"
    linked = write(versions / ("a" * 64 + "_4.jpg"))
    other = write(versions / ("b" * 64 + "_4.jpg"))
    manifest(tmp_path, [row(name, OriginHash="a" * 64 + "/4", OriginSize=4, is_favorite=True)])
    scan = scan_smart_switch([tmp_path], {})
    assert scan.backups[0]["has_origins"] and [f.path for f in scan.files] == [photo]
    all_files = scan_smart_switch([tmp_path], {"include_origins": True}, inspect_media=True)
    assert [f.path for f in all_files.files] == [photo, linked, other]
    assert all_files.files[1].linked_path == str(photo) and all_files.files[1].favorite is None
    assert all_files.files[2].linked_path is None
    only = scan_smart_switch([tmp_path], {"include_origins": True, "camera_only": True})
    assert [f.path for f in only.files] == [photo, linked]
    picked = scan_smart_switch([tmp_path], {"include_origins": True, "folders": ["DCIM/Camera"]})
    assert [f.path for f in picked.files] == [photo, linked, other]
    picked = scan_smart_switch([tmp_path], {"include_origins": True, "folders": ["Pictures"]})
    assert [f.path for f in picked.files] == [other]
    partial = scan_smart_switch([other], {"include_origins": True})
    assert [f.path for f in partial.files] == [other] and not partial.files[0].linked_path


def test_dates_without_timezone_and_invalid_units(tmp_path):
    name = "IMG_20200229_003045.jpg"
    write(tmp_path / "Photo" / name)
    write(tmp_path / "Photo" / "another.jpg")
    manifest(tmp_path, [row(name, Taken=1_570_000_000), row("another.jpg", DateModified=DAY)])
    files = scan_smart_switch([tmp_path], {}).files
    assert files[0].date_source == "modified" and files[0].captured_at.startswith("2020-01-01")
    assert files[1].date_source == "filename" and files[1].captured_at is None
    assert "taken_invalid" in files[1].warnings
    assert files[1].date_local == "2020-02-29T00:30:45.000"
    opts = {"include_undated": False, "utc_offset_minutes": 60}
    files = scan_smart_switch([tmp_path], opts).files
    assert len(files) == 1
    assert datetime.fromisoformat(files[0].captured_at) == datetime(
        2020, 2, 28, 23, 30, 45, tzinfo=UTC
    )


def test_unsafe_links(tmp_path):
    root = tmp_path / "backup"
    external = write(tmp_path / "outside" / "bad.jpg")
    manifest(root, [row("link/bad.jpg")])
    link = root / "Photo" / "link"
    try:
        os.symlink(external.parent, link, target_is_directory=True)
    except OSError:
        pytest.skip("This account cannot create symlinks")
    scan = scan_smart_switch([root, link], {"allow_unlisted": True}, inspect_media=True)
    assert not scan.files and "unsafe_path" in scan.backups[0]["warnings"]
    assert not scan_smart_switch([link / "bad.jpg"], {}).files


def test_streaming_and_malformed_json(tmp_path):
    path = manifest(tmp_path, [row(str(i) + ".jpg") for i in range(3000)])
    seen = []
    assert len(read_manifest(path, "PHOTO", lambda item: seen.append(item["FileName"]))) == 64
    assert seen[-1] == "2999.jpg" and len(seen) == 3000
    with pytest.raises(ValueError):
        read_manifest(path, "VIDEO", lambda _: None)
    for data in [
        b'{"files":[],"count":0,"count":0,"categoryType":"PHOTO"}',
        b'{"files":[],"count":0,"categoryType":"PHOTO"} extra',
        b'{"files":[],"count":true,"categoryType":"PHOTO"}',
        b'{"files":[' + b"[" * 30 + b"]" * 30 + b'],"count":1,"categoryType":"PHOTO"}',
        b'{"files":["' + b"x" * 150_000 + b'"],"count":1,"categoryType":"PHOTO"}',
    ]:
        write(path, data)
        with pytest.raises(ValueError):
            read_manifest(path, "PHOTO", lambda _: None)


def test_unicode_collision_and_scan_cancellation(tmp_path):
    name = "caf\u00e9.jpg"
    path = write(tmp_path / "Photo" / name)
    manifest(tmp_path, [row(name), row("cafe\u0301.jpg")])
    scan = scan_smart_switch([tmp_path], {"allow_unlisted": True})
    assert not scan.files and scan.exclusions[path][0] == "smart_ambiguous"
    manifest(tmp_path, [row(str(i) + ".jpg") for i in range(3000)])
    checks = 0

    def stopped():
        nonlocal checks
        checks += 1
        return checks == 400

    with pytest.raises(ScanCancelled):
        scan_smart_switch([tmp_path], {}, should_stop=stopped)
    assert checks == 400
    assert scan_smart_switch([tmp_path], {}).backups[0]["missing_files"] == 3000


def test_missing_files_count_only_selected_scope(tmp_path):
    manifest(
        tmp_path,
        [
            row("DCIM/Camera/a.jpg", Taken=DAY, is_favorite=True),
            row("DCIM/Screenshots/b.jpg", Taken=DAY),
            row("Downloads/c.jpg", Taken=DAY + 86_400_000),
        ],
    )
    for options, expected in [
        ({}, 3),
        ({"camera_only": True}, 1),
        ({"media_type": "video"}, 0),
        ({"favorites_only": True}, 1),
        ({"folders": ["Downloads"]}, 1),
        ({"to_date": "2020-01-01"}, 2),
        ({"backup_ids": []}, 0),
    ]:
        summary = scan_smart_switch([tmp_path], options).backups[0]
        assert summary["missing_files"] == expected
