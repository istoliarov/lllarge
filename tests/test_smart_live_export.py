"""Exercise the same read-only input through direct export and reviewed job export."""

import os
import re
from pathlib import Path

import pytest

from lllarge.scanner.smart_switch import ScanCancelled
from lllarge.web.audit import _parts
from lllarge.web.live_export import export_live_photos
from synthetic_motion import motion_jpeg
from test_smart_switch_integration import PHOTO, STAMP, make_backup, plan, start
from test_smart_switch_integration import service as service

EXPORT = "/api/upload/live-photos"


@pytest.mark.parametrize("remote", [True, False])
def test_stream_motion_without_export_and_repeat(service, tmp_path, remote):
    client, backend, ctx = service
    root = tmp_path / "archive"
    image = motion_jpeg()
    make_backup(root, [("Camera/one.jpg", image, True)])
    original = root / "Photo/Camera/one.jpg"
    before = set(tmp_path.rglob("*.jpg"))
    options = dict(motion="pair", albums=remote, favorites=remote)
    url, data = plan(client, root, remote, **options)
    assert data["smart_switch"]["live_pairs"] == 1
    assert data["smart_switch"]["live_fallback"] == 0
    assert data["discovered_bytes"] == len(image) and data["to_transfer_count"] == 2
    rows = client.get(url + "/smart-switch").json()["items"]
    assert {r["item_kind"] for r in rows} == {"motion_still", "motion_movie"}
    assert client.get(url + "/smart-switch?filter=motion").json()["total"] == 1
    for row in rows:
        item = ctx.store.get_item(row["id"])
        assert _parts(item, verify=True) == [(item.total_size_bytes, item.sha256)]
        if item.item_kind == "motion_still":
            preview = client.get(url + "/smart-switch/preview", params={"file_id": item.id})
            assert preview.content == image
    job = start(client, url, data)
    assert job["completed_items"] == 2 and job["failed_items"] == 0, job
    assert job["breakdown"]["source"]["files"] == 1
    assert job["breakdown"]["source"]["bytes"] == len(image)
    assert job["breakdown"]["planned"]["files"] == 2
    assert job["breakdown"]["completed"]["bytes"] == data["to_transfer_bytes"]
    assert sorted(backend.upload_calls) == ["one.jpg", "one.mov"]
    assert original.read_bytes() == image
    assert set(tmp_path.rglob("*.jpg")) == before and not list(tmp_path.rglob("*.mov"))
    if remote:
        reviewed = client.get(url + "/smart-switch").json()["summary"]["results"]
        assert reviewed["live_separate"] == 1 and not reviewed["live_joined"]
        assert sorted(backend.library_writes) == ["add_to_album", "create_album", "mark_favorite"]
    again, repeated = plan(client, root, remote, **options)
    assert repeated["to_transfer_count"] == 0, repeated
    result = client.post(again + "/smart-switch/live-photos", json={"target_dir": str(tmp_path)})
    assert result.json()["created"] == 1
    exported = {f.read_bytes() for f in (tmp_path / "Live Photos").glob("*/*")}
    assert exported == set(backend.remote_payloads.values())
    assert image not in exported


def test_partial_pair_never_resends_confirmed_still(service, tmp_path):
    client, backend, _ = service
    root = tmp_path / "archive"
    make_backup(root, [("Camera/one.jpg", motion_jpeg(), True)])
    exported = export_live_photos(tmp_path, lambda: False, paths=[root])
    (folder,) = Path(exported["target_dir"]).iterdir()
    backend.seed_remote_asset(
        asset_id="present", filename="renamed.jpg", payload=(folder / "one.jpg").read_bytes()
    )
    url, data = plan(client, root, motion="pair")
    assert data["to_transfer_bytes"] == (folder / "one.mov").stat().st_size
    assert data["to_transfer_count"] == 1
    job = start(client, url, data)
    assert backend.upload_calls == ["one.mov"]
    assert job["breakdown"]["source"]["files"] == 1
    assert job["breakdown"]["completed"]["files"] == 1


def test_same_size_change_blocks_both_streams(service, tmp_path):
    client, backend, _ = service
    root = tmp_path / "archive"
    image = motion_jpeg()
    make_backup(root, [("Camera/one.jpg", image, True)])
    url, data = plan(client, root, motion="pair", albums=True)
    source = root / "Photo/Camera/one.jpg"
    stamp = source.stat().st_mtime_ns
    source.write_bytes(image[:-1] + bytes([image[-1] ^ 1]))
    os.utime(source, ns=(stamp, stamp))
    job = start(client, url, data)
    assert job["failed_items"] == 2
    assert not backend.upload_calls and not backend.library_writes


def test_pair_status_requires_both_resources_under_one_unambiguous_id(service, tmp_path):
    client, backend, _ = service
    root = tmp_path / "archive"
    make_backup(root, [("Camera/shot.jpg", motion_jpeg(), True)])
    saved = export_live_photos(tmp_path, lambda: False, paths=[root])
    (folder,) = Path(saved["target_dir"]).iterdir()
    still = (folder / "shot.jpg").read_bytes()
    movie = (folder / "shot.mov").read_bytes()
    backend.seed_remote_asset(asset_id="live", filename="shot.jpg", payload=still, live_video=movie)
    url, data = plan(client, root, motion="pair")
    assert data["to_transfer_count"] == 0
    start(client, url, data)
    rows = client.get(url + "/smart-switch").json()
    assert rows["summary"]["results"]["live_joined"] == 1
    assert {r["live_status"] for r in rows["items"]} == {"joined"}
    backend.seed_remote_asset(asset_id="duplicate", filename="other.jpg", payload=still)
    summary = client.post(url + "/smart-switch/recheck").json()["summary"]
    assert summary["results"]["live_unverified"] == 1
    assert summary["results"]["live_joined"] == 0
    assert not backend.upload_calls and not backend.library_writes


@pytest.mark.parametrize("invalid", [True, False])
def test_unsupported_motion_preserved_in_upload(service, tmp_path, invalid):
    client, backend, _ = service
    root = tmp_path / "archive"
    image = motion_jpeg(codec=b"abcd")
    if invalid:
        image = image.replace(b"ftyp", b"fail")
    make_backup(root, [("Camera/one.jpg", image, True)])
    url, data = plan(client, root, motion="pair")
    assert data["smart_switch"]["live_fallback"] == 1
    assert ("motion_invalid" if invalid else "live_unsupported") in data["smart_switch"]["warnings"]
    assert data["to_transfer_count"] == 1 and data["to_transfer_bytes"] == len(image)
    start(client, url, data)
    assert list(backend.remote_payloads.values()) == [image]


def _request(root, target, **options):
    return {"paths": [str(root)], "target_dir": str(target), "smart_switch": options}


def test_direct_offline_export_identifiers_filters_and_existing(service, tmp_path):
    client, backend, _ = service
    backend._authenticated = False
    root = tmp_path / "archive"
    image = motion_jpeg()
    make_backup(
        root / "a",
        [
            ("DCIM/Camera/shot.jpg", image, True),
            ("DCIM/Camera/still.jpg", PHOTO, True),
            ("Pictures/other.jpg", motion_jpeg(fast_start=True), True),
        ],
    )
    make_backup(root / "b", [("DCIM/Camera/copy.jpg", image, True)])
    request = _request(root, tmp_path, camera_only=True)
    response = client.post(EXPORT, json=request)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["created"] == data["skipped"] == 1, data
    assert data["failed"] == data["estimated"] == 0
    destination = Path(data["target_dir"])
    assert destination == tmp_path / "Live Photos"
    (folder,) = destination.iterdir()
    (jpg,) = folder.glob("*.jpg")
    (mov,) = folder.glob("*.mov")
    assert jpg.stem == mov.stem
    assert data["bytes"] == jpg.stat().st_size + mov.stat().st_size
    assert abs(jpg.stat().st_mtime - STAMP / 1000) < 0.01
    assert b"Apple iOS" in jpg.read_bytes()
    (ident,) = re.findall(rb"[A-F0-9]{8}-(?:[A-F0-9]{4}-){3}[A-F0-9]{12}", jpg.read_bytes())
    assert ident in mov.read_bytes() and b"com.apple.quicktime.still-image-time" in mov.read_bytes()
    assert client.post(EXPORT, json=request).json()["existing"] == 1
    mov.write_bytes(b"x" * mov.stat().st_size)
    result = client.post(EXPORT, json=request).json()
    assert result["issues"][0]["reason"] == "conflict"
    assert mov.read_bytes() == b"x" * mov.stat().st_size
    assert (root / "a/Photo/DCIM/Camera/shot.jpg").read_bytes() == image
    assert not backend.upload_calls and not backend.library_writes


def test_review_motion_selection_rechecks_hash_and_pairs_are_discoverable(service, tmp_path):
    client, backend, _ = service
    root = tmp_path / "archive"
    image = motion_jpeg()
    make_backup(root, [("Camera/one.jpg", image, True), ("Camera/two.jpg", PHOTO, False)])
    url, summary = plan(client, root, motion="clip")
    assert summary["smart_switch"]["motion_photos"] == 1
    rows = client.get(url + "/smart-switch?filter=motion").json()
    assert rows["total"] == 1
    (item,) = rows["items"]
    assert item["motion"] and item["item_kind"] == "file"
    route = url + "/smart-switch/live-photos"
    req = {"target_dir": str(tmp_path)}
    assert client.post(route, json=dict(req, file_id=999)).status_code == 404
    res = client.post(route, json=dict(req, file_id=item["id"])).json()
    assert res["created"] == 1, res
    assert client.post(route, json=req).json()["existing"] == 1
    source = Path(item["path"])
    ts = source.stat().st_mtime_ns
    source.write_bytes(image[:-1] + bytes([image[-1] ^ 1]))
    os.utime(source, ns=(ts, ts))
    changed = client.post(route, json=req).json()
    assert changed["issues"] == [{"filename": "one.jpg", "reason": "changed"}]
    _, fresh = plan(client, res["target_dir"])
    assert fresh["live_pairs_to_transfer"] == 1
    assert not backend.upload_calls
    backend._authenticated = False
    assert client.post(route, json=req).status_code == 401


def test_destination_and_token_guards(service, tmp_path):
    client, _, _ = service
    root = tmp_path / "archive"
    make_backup(root, [("Camera/test.jpg", motion_jpeg(), True)])
    source = root / "Photo/Camera"
    for target in [root, source, root / "Photo", tmp_path / "missing", "."]:
        assert client.post(EXPORT, json=_request(source, target)).status_code == 400
    assert not list(root.rglob("Live Photos"))
    (tmp_path / "Live Photos").write_bytes(b"unrelated")
    assert client.post(EXPORT, json=_request(root, tmp_path)).status_code == 400
    del client.headers["X-LLLarge-Token"]
    assert client.post(EXPORT, json=_request(root, tmp_path)).status_code == 401


def test_cancel_and_space_shortage_never_publish_partial_pairs(tmp_path, monkeypatch):
    root = tmp_path / "archive"
    make_backup(root, [("Camera/a.jpg", motion_jpeg(), True)])
    output = tmp_path / "Live Photos"

    def cancel():
        return output.exists() and any(output.rglob("*.jpg"))

    with pytest.raises(ScanCancelled):
        export_live_photos(tmp_path, cancel, paths=[root])
    assert not list(output.iterdir())
    monkeypatch.setattr("lllarge.web.live_export.get_free_disk_bytes", lambda _: 0)
    res = export_live_photos(tmp_path, lambda: False, paths=[root])
    assert res["failed"] == 1 and res["issues"][0]["reason"] == "disk"
    assert not list(output.iterdir())


def test_malformed_clip_does_not_block_other_exports(tmp_path):
    root = tmp_path / "archive"
    good = motion_jpeg()
    make_backup(
        root,
        [
            ("Camera/corrupt.jpg", good.replace(b"ftyp", b"fail"), True),
            ("Camera/unsupported.jpg", motion_jpeg(codec=b"abcd"), False),
            (
                "Camera/ok.jpg",
                good.replace(
                    b"MotionPhotoPresentationTimestampUs", b"XotionPhotoPresentationTimestampUs"
                ),
                True,
            ),
        ],
    )
    res = export_live_photos(tmp_path, lambda: False, paths=[root])
    assert res["created"] == 1 and res["failed"] == 2, res
    assert sorted(row["reason"] for row in res["issues"]) == ["invalid", "unsupported"]
    assert res["estimated"] == 1
