"""Synthetic end-to-end Smart Switch plans, uploads and recovery."""

import json
import struct
import time

import pytest
from fastapi.testclient import TestClient

from lllarge.backends.mock import FaultRule, MockFaultInjectionBackend
from lllarge.web.app import create_app

TOKEN = "offline-test"
STAMP = 1_701_234_567_123
PHOTO = b"\xff\xd8\xff\xd9"


def make_backup(root, items):
    root.mkdir(parents=True, exist_ok=True)
    (root / "SmartSwitchBackup.json").write_text("{}", encoding="utf-8")
    data = []
    for name, payload, favorite in items:
        path = root / "Photo" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        data.append(
            {
                "CategoryType": "PHOTO",
                "FilePath": "/mnt/sdcard/" + name,
                "FileName": path.name,
                "Taken": STAMP,
                "is_favorite": favorite,
                "Length": len(payload),
            }
        )
    manifest = root / "Photo" / "SmartSwitch" / "tmp" / "PHOTO" / "PHOTO_INFO.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps({"files": data, "categoryType": "PHOTO", "count": len(data)}))
    return manifest


@pytest.fixture
def service(app_paths):
    backend = MockFaultInjectionBackend(require_2fa_on_login=False)
    app = create_app(paths=app_paths, backend=backend, session_token=TOKEN)
    app.state.ctx.settings.warm_cloud_catalog = False
    with TestClient(app, base_url="http://127.0.0.1") as client:
        client.headers["X-LLLarge-Token"] = TOKEN
        yield client, backend, app.state.ctx


def plan(client, root, remote=True, **options):
    response = client.post(
        "/api/jobs/dry-run/upload",
        json={
            "paths": [str(root)],
            "check_remote": remote,
            "preview": True,
            "smart_switch": options,
        },
    )
    assert response.status_code == 200, response.text
    data = response.json()
    return f"/api/jobs/{data['job_id']}", data


def start(client, url, summary):
    response = client.post(
        url + "/start", params={"smart_revision": summary["smart_switch"]["revision"]}
    )
    assert response.status_code == 200, response.text
    for _ in range(200):
        job = client.get(url).json()
        if job["status"] != "running":
            assert job["status"] == "completed", job
            return job
        time.sleep(0.025)
    pytest.fail("Transfer did not finish")


def test_integrated_review_and_collections(service, tmp_path):
    client, backend, ctx = service
    root = tmp_path / "sources"
    make_backup(root / "a", [("DCIM/Camera/one.jpg", PHOTO, True)])
    make_backup(
        root / "b", [("Pictures/two.jpg", PHOTO, None), ("Pictures/other.jpg", PHOTO + b"2", False)]
    )
    hidden = root / "a" / "CATEGORY_ICON" / "x.jpg"
    hidden.parent.mkdir()
    hidden.write_bytes(PHOTO + b"icon")
    origin = root / "a" / "PHOTO_ORIGIN" / "editor.jpg"
    origin.parent.mkdir()
    origin.write_bytes(PHOTO + b"before")
    backend.seed_remote_asset(asset_id="already", filename="existing.jpg", payload=PHOTO + b"2")
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    response = client.post("/api/upload/sources", json={"paths": [str(root)]})
    assert len(response.json()["backups"]) == 2
    options = dict(include_origins=True, albums=True, favorites=True, apply_existing=True)
    url, data = plan(client, root, **options)
    summary = data["smart_switch"]
    assert data["discovered_files"] == 4
    assert data["to_transfer_count"] == 2
    assert summary["requires_review"] and summary["origins"] == 1
    assert summary["actions"] == 5 and summary["existing_actions"] == 1
    review = client.get(url + "/smart-switch", params={"filter": "favorites"}).json()
    assert review["total"] == 1
    preview = client.get(
        url + "/smart-switch/preview", params={"file_id": review["items"][0]["id"]}
    )
    assert preview.content == PHOTO
    assert client.post(url + "/start").status_code == 409
    assert not backend.upload_calls
    job = start(client, url, data)
    results = json.loads(job["config_json"])["smart_switch"]["results"]
    assert results["confirmed_actions"] == 5, results
    assert results["confirmed_dates"] >= 2
    assert len(backend.upload_calls) == 2
    assert backend.library_writes.count("create_album") == 3
    assert backend.library_writes.count("add_to_album") == 4
    assert backend.library_writes.count("mark_favorite") == 1
    assert all(p.read_bytes() == b for p, b in before.items())
    assert set(before) == {p for p in root.rglob("*") if p.is_file()}
    assert client.get("/api/smart-switch/collections").json()["total"] == 4
    report = client.get(url + "/report").json()
    assert all("smart_switch" in it for it in report["items"])
    assert "smart_switch" in client.get(url + "/report?format=csv").text
    assert client.post(url + "/smart-switch/recheck").status_code == 200
    repeat, data = plan(client, root, **options)
    assert data["to_transfer_count"] == 0
    start(client, repeat, data)
    assert len(backend.upload_calls) == 2 and len(backend.library_writes) == 8
    ctx.store.close_job(job["id"])
    assert client.get("/api/smart-switch/collections").json()["total"] == 4
    assert client.delete("/api/smart-switch/collections").json()["cleared"] == 4
    assert len(backend.remote_assets) == 3


@pytest.mark.parametrize("remote", [True, False])
def test_reject_changed_plan_and_invalid_selections(service, tmp_path, remote):
    client, backend, _ = service
    root = tmp_path / "root"
    manifest = make_backup(
        root, [("Pictures/x.jpg", PHOTO, False), ("DCIM/Camera/y.jpg", PHOTO, True)]
    )
    url, data = plan(client, root, remote, camera_only=True)
    assert data["discovered_files"] == 1
    assert client.get(url + "/exclusions?reason=smart_filtered").json()["total"] == 1
    manifest.write_text(manifest.read_text().replace(str(STAMP), str(STAMP + 1000)))
    res = client.post(url + "/start", params={"smart_revision": data["smart_switch"]["revision"]})
    assert res.status_code == 409
    assert not backend.upload_calls
    res = client.post(
        "/api/jobs/dry-run/upload",
        json={
            "paths": [str(root)],
            "smart_switch": {"motion": "live"},
        },
    )
    assert res.status_code == 409
    del client.headers["X-LLLarge-Token"]
    assert client.post("/api/upload/sources", json={"paths": [str(root)]}).status_code == 401
    assert client.get(url + "/smart-switch").status_code == 401
    assert client.get("/api/smart-switch/collections").status_code == 401


def test_lost_metadata_reply_recovers_without_reupload(service, tmp_path):
    client, backend, _ = service
    root = tmp_path / "root"
    make_backup(root, [("Camera/x.jpg", PHOTO, True)])
    backend.faults["after_create_album"] = FaultRule("transient")
    url, data = plan(client, root, albums=True)
    job = start(client, url, data)
    assert json.loads(job["config_json"])["smart_switch"]["results"]["incomplete_actions"] == 1
    assert client.post(url + "/smart-switch/recheck").status_code == 200
    assert backend.library_writes == ["create_album"]
    res = client.post(url + "/smart-switch/recheck?retry_actions=true")
    assert res.status_code == 200, res.text
    assert res.json()["summary"]["results"]["confirmed_actions"] == 1
    assert backend.upload_calls == ["x.jpg"]
    assert backend.library_writes == ["create_album", "add_to_album"]


def test_retry_album_when_network_failed_before_create(service, tmp_path):
    client, backend, _ = service
    root = tmp_path / "root"
    make_backup(root, [("Camera/a.jpg", PHOTO, True)])
    backend.faults["create_album"] = FaultRule("transient")
    url, data = plan(client, root, albums=True, album_names={"Camera": "Summer"})
    assert client.get(url + "/smart-switch").json()["items"][0]["album_name"] == "Summer"
    start(client, url, data)
    assert not backend.library_writes
    assert client.post(url + "/smart-switch/recheck").status_code == 200
    assert not backend.library_writes
    retry = url + "/smart-switch/recheck?retry_actions=true"
    for _ in range(2):
        res = client.post(retry)
        assert res.json()["summary"]["results"]["confirmed_actions"] == 1
    assert backend.library_writes == ["create_album", "add_to_album"]
    assert backend.upload_calls == ["a.jpg"]
    assert list(client.get("/api/upload/albums").json()["albums"].values()) == ["Summer"]
    # A subsequent removal by the owner must never trigger an automatic re-add.
    backend._library().members.clear()
    assert client.post(retry).json()["summary"]["results"]["incomplete_actions"] == 1
    assert client.post(retry).json()["summary"]["results"]["incomplete_actions"] == 1
    assert backend.library_writes == ["create_album", "add_to_album"]


def motion_photo():
    def box(name, payload):
        return struct.pack(">I4s", len(payload) + 8, name) + payload

    track = box(b"trak", box(b"mdia", box(b"hdlr", bytes(8) + b"vide")))
    video = (
        box(b"ftyp", b"isom" + bytes(4))
        + box(b"mdat", b"frames")
        + box(b"moov", box(b"mvhd", bytes(8)) + track)
    )
    code = b"\0\0\x30\x0a"
    block = code + struct.pack("<I", 16) + b"MotionPhoto_Data" + video
    index = b"SEFH" + struct.pack("<II", 1, 1) + code + struct.pack("<II", len(block), len(block))
    return PHOTO + block + index + struct.pack("<I", len(index)) + b"SEFT", video


@pytest.mark.parametrize("exists", [True, False])
def test_clip_is_distinct_resource_not_another_photo(service, tmp_path, exists):
    client, backend, _ = service
    image, video = motion_photo()
    root = tmp_path / "motion"
    make_backup(root, [("Camera/shot.jpg", image, True)])
    if exists:
        backend.seed_remote_asset(asset_id="clip", filename="other.mp4", payload=video)
    url, data = plan(client, root, motion="clip")
    assert data["smart_switch"]["clips"] == 1
    assert data["smart_switch"]["clip_bytes"] == (0 if exists else len(video))
    assert data["discovered_bytes"] == len(image)
    job = start(client, url, data)
    assert job["breakdown"]["source"]["bytes"] == len(image)
    assert job["breakdown"]["derived"]["bytes"] == (0 if exists else len(video))
    assert sorted(backend.remote_payloads.values()) == sorted([image, video])
    assert backend.upload_calls.count("shot.motion.mp4") == int(not exists)
    assert client.get("/api/smart-switch/collections").json()["total"] == 1


def test_date_override_version_links_and_stale_backup(service, tmp_path):
    client, backend, _ = service
    root = tmp_path / "root"
    make_backup(root, [("Camera/one.jpg", PHOTO, True)])
    photo = root / "Photo" / "Camera" / "one.jpg"
    origin = root / "PHOTO_ORIGIN" / "orig.jpg"
    origin.parent.mkdir()
    origin.write_bytes(PHOTO + b"before")
    options = dict(
        include_origins=True,
        version_links={str(origin): str(photo)},
        date_overrides={str(photo): "2024-01-01T01:05:11.456+03:00"},
    )
    url, data = plan(client, root, **options)
    page = client.get(url + "/smart-switch?filter=origins").json()
    assert page["items"][0]["linked_path"] == str(photo)
    assert client.get(url + "/smart-switch?filter=photos").json()["total"] == 2
    start(client, url, data)
    assert any(
        a.created_at.startswith("2023-12-31T22:05:11.456") for a in backend.remote_assets.values()
    )
    assert client.get("/api/smart-switch/collections?filter=origins").json()["items"][0][
        "linked_remote_id"
    ]
    res = client.post(
        "/api/jobs/dry-run/upload",
        json={"paths": [str(root)], "smart_switch": {"backup_ids": ["different"]}},
    )
    assert res.status_code == 409


def test_existing_favorite_requires_explicit_selection_and_unique_target(service, tmp_path):
    client, backend, _ = service
    root = tmp_path / "root"
    make_backup(root, [("Camera/one.jpg", PHOTO, True)])
    backend.seed_remote_asset(asset_id="first", filename="same.jpg", payload=PHOTO)
    url, data = plan(client, root, favorites=True)
    assert data["smart_switch"]["actions"] == 0
    start(client, url, data)
    backend.seed_remote_asset(asset_id="second", filename="different.jpg", payload=PHOTO)
    url, data = plan(client, root, favorites=True, apply_existing=True)
    assert "ambiguous_remote" in data["smart_switch"]["warnings"]
    start(client, url, data)
    assert not backend.upload_calls and not backend.library_writes
