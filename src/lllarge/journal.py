"""Bounded diagnostics for the UI. Never ingest raw logs or event text."""

from __future__ import annotations

import json
import stat
import time
from collections import deque
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import RLock
from typing import Any

from lllarge import __version__
from lllarge.config import AppPaths
from lllarge.db.store import StateStore
from lllarge.i18n import current_language, tr
from lllarge.models import DryRunSummary

_LIMIT = 200
_STALE_TEMP_SECONDS = 24 * 60 * 60
_STAGES = {
    "reserve": "log.reserve",
    "bytes": "log.bytes",
    "register": "log.register",
    "confirm": "log.confirm",
    "reconcile": "log.reconcile",
    "catalog": "log.catalog",
    "download": "log.download",
}
# Append only. These indexes are stored in the numeric request_limit records.
_ENDPOINTS = {
    "reserve": "createUploadUrl",
    "bytes": "log.bytes",
    "register": "putAsset",
    "confirm": "records/lookup",
    "reconcile": "log.reconcile",
    "catalog": "log.catalog",
    "download": "log.download",
}
_SERVICES = ("photosupload", "cloudkit", "media")
_BODY_KINDS = {
    "empty": "log.empty",
    "html": "HTML",
    "json": "JSON",
    "text": "log.text",
    "other": "log.other",
}
_GAPS = (500, 750, 1000, 2000, 4000)
_AUDIT_FIELDS = ("verified", "missing", "different", "unknown", "unresolved", "copies")
_CODES = (
    "",
    "THROTTLED",
    "TRY_AGAIN_LATER",
    "SERVICE_UNAVAILABLE",
    "AUTHENTICATION_REQUIRED",
    "AUTHENTICATION_FAILED",
    "ACCESS_DENIED",
    "INTERNAL_ERROR",
)
_START = "log.startup"
_PLAN = "log.plan"
_JOB = "log.job"
_AUTO_REASONS = {
    "trial": ("info", "log.trial"),
    "plateau": ("info", "log.plateau"),
    "slow": ("info", "log.slow"),
    "memory": ("warning", "log.memory"),
    "network": ("warning", "log.network_error"),
    "throttle": ("warning", "log.throttle"),
    "unavailable": ("warning", "log.unavailable"),
}
_PACE_REASONS = {
    "faster": "log.faster",
    "recovered": "log.recovered",
    "slower": "log.slower",
}
# Only these constants and validated integers may reach the file or the UI.
_EVENTS = {
    **{
        "auto_" + reason: (level, "log.auto", message, "log.concurrency")
        for reason, (level, message) in _AUTO_REASONS.items()
    },
    **{
        "pace_" + reason: (
            "info",
            "log.auto",
            message,
            "log.pace",
        )
        for reason, message in _PACE_REASONS.items()
    },
    "start": ("info", "log.application", "log.started", _START),
    "demo": ("info", "log.application", "log.demo", _START),
    "auth": ("info", "log.account", "log.signed_in", "log.web_approved"),
    "auth_unknown": ("info", "log.account", "log.signed_in", "log.web_denied"),
    "code": ("info", "log.account", "log.code_required", "log.two_factor"),
    "logout": ("info", "log.account", "log.signed_out", ""),
    "auth_error": ("error", "log.account", "log.sign_in_failed", ""),
    "auth_expired": ("warning", "log.account", "log.sign_in_again", ""),
    "index": ("info", "log.catalog", "log.catalog_updated", "log.item_count"),
    "auto_growth": ("info", "log.auto", "log.limit_raised", "log.limit"),
    "auto_hold": ("warning", "log.auto", "log.hold", "log.hold_detail"),
    "manual": ("info", "log.transfer", "log.manual", "log.limit"),
    "automatic": ("info", "log.transfer", "log.automatic", ""),
    "pending": ("warning", "log.transfer", "log.pending", "log.file"),
    "audit": ("info", "log.catalog", "log.audit", "log.audit_detail"),
    "index_error": ("error", "log.catalog", "log.catalog_error", ""),
    "warm_error": ("warning", "log.catalog", "log.background_error", ""),
    "empty_index": ("info", "log.catalog", "log.empty_catalog", "log.nothing_to_compare"),
    "missing_hash": (
        "info",
        "log.catalog",
        "log.hashes",
        "log.missing_hash",
    ),
    "uncertain": ("warning", "log.catalog", "log.possible_copies", "log.unchecked"),
    "coverage": ("info", "log.catalog", "log.hashes_ready", "log.hash_count"),
    "upload": (
        "info",
        "log.analysis",
        "log.upload_plan",
        "log.upload_duplicates",
    ),
    "download": (
        "info",
        "log.analysis",
        "log.download_plan",
        "log.already_on_disk",
    ),
    "unreadable": ("warning", "log.analysis", "log.files_unavailable", "log.unreadable"),
    "space": ("warning", "log.analysis", "log.no_space", "log.space"),
    "read_error": ("error", "log.analysis", "log.read_error", ""),
    "running": ("info", "log.transfer", "log.started_transfer", _JOB),
    "paused": ("info", "log.transfer", "log.paused", _JOB),
    "cancelled": ("info", "log.transfer", "log.canceled", _JOB),
    "completed": ("info", "log.transfer", "log.completed", _JOB),
    "partial": ("warning", "log.transfer", "log.partial", _JOB),
    "item_failed": ("error", "log.transfer", "log.copy_failed", ""),
    "network_offline": (
        "warning",
        "log.network",
        "log.retry",
        "log.retry_delay",
    ),
    "network_online": ("info", "log.network", "log.online", ""),
    "service_wait": (
        "warning",
        "log.network",
        "log.unavailable",
        "log.wait",
    ),
    "confirmation_wait": (
        "warning",
        "log.network",
        "log.confirmation_wait",
        "log.verify_later",
    ),
}


@dataclass(slots=True)
class _StageStats:
    """Session totals only. Never keep request data or a history of samples."""

    count: int = 0
    seconds: float = 0.0
    waited: float = 0.0
    errors: int = 0
    http_503: int = 0
    body_503: int = 0
    deferred: int = 0

    def add(self, data: dict[str, Any]) -> bool:
        seconds, waited = data.get("seconds"), data.get("waited", 0)
        http = data.get("http_status")
        status = data.get("status", http)
        if any(type(t) not in (int, float) or not 0 <= t < 2**31 for t in (seconds, waited)):
            return False
        for code in (http, status, data.get("response_status")):
            if code is not None and (type(code) is not int or not 100 <= code <= 599):
                return False
        self.count += 1
        self.seconds += seconds
        self.waited += waited
        self.errors += status is None or not 200 <= status < 300
        self.http_503 += http == 503
        self.body_503 += status == 503 and http is not None and http != 503
        return True

    def snapshot(self, stage: str) -> dict[str, str | int]:
        return {
            "stage": stage,
            "label": tr(_STAGES[stage]),
            "count": self.count,
            "mean_ms": round(self.seconds * 1000 / self.count) if self.count else 0,
            "wait_ms": round(self.waited * 1000),
            "errors": self.errors,
            "http_503": self.http_503,
            "body_503": self.body_503,
            "deferred": self.deferred,
        }


@dataclass(slots=True)
class _Throughput:
    """One wall clock per group, shared by all concurrent transfers."""

    elapsed: float = 0.0
    since: float | None = None
    confirmed: int = 0
    volume: int = 0

    def stop(self, now: float) -> None:
        if self.since is not None:
            self.elapsed += now - self.since
            self.since = None

    def totals(self, now: float) -> dict[str, int]:
        seconds = self.elapsed + (now - self.since if self.since is not None else 0)
        return {
            "active_ms": round(seconds * 1000),
            "confirmed_items": self.confirmed,
            "confirmed_bytes": self.volume,
            "confirmed_bps": round(self.volume / seconds) if seconds > 0 else 0,
        }


@dataclass(slots=True)
class _LevelStats(_Throughput):
    requests: _StageStats = field(default_factory=_StageStats)

    def snapshot(self, auto: bool, limit: int, now: float) -> dict[str, int | str]:
        return {
            "mode": "auto" if auto else "manual",
            "limit": limit,
            **self.totals(now),
            "requests": self.requests.count,
            "errors": self.requests.errors,
            "http_503": self.requests.http_503,
            "body_503": self.requests.body_503,
        }


def _delay_field(value: Any) -> int:
    # Zero encodes a missing field. Preserve an explicit Retry-After: 0.
    if type(value) in (float, int) and 0 <= value < 2**31:
        return round(value * 1000) + 1
    return 0


def _label(value: str) -> str:
    # Protocol identifiers such as putAsset and JSON stay unchanged.
    return tr(value) if value.startswith("log.") else value


def _limit_text(http: int, counts: list[int]) -> tuple[str, str]:
    index, service, status, nested, code, header, body, starts, gap = counts[:9]
    if len(counts) not in (9, 13, 14, 16):
        raise ValueError
    if (
        index >= len(_ENDPOINTS)
        or service >= len(_SERVICES)
        or code >= len(_CODES)
        or status not in (409, 421, 429, 503)
        or (nested and not 100 <= nested <= 599)
    ):
        raise ValueError
    endpoint = _label(tuple(_ENDPOINTS.values())[index])
    message = tr("log.endpoint_code", endpoint, status)
    fields = [_SERVICES[service], f"HTTP {http}" if http else tr("log.no_response")]
    if nested:
        fields.append(f"response.status {nested}")
    if code:
        fields.append(_CODES[code])
    for label, delay in (("Retry-After", header), (tr("log.body_retry_after"), body)):
        if delay:
            fields.append(tr("log.retry_seconds", label, f"{(delay - 1) / 1000:g}"))
    if status != 409 and not header and not body:
        fields.append(tr("log.no_delay"))
    fields.append(tr("log.starts", starts))
    if len(counts) >= 13:
        serial, ten, minute, five = counts[9:13]
        if serial:
            fields.append(tr("log.serial", serial))
        fields.append(tr("log.recent_counts", ten, minute, five))
    if len(counts) >= 14 and counts[13]:
        fields.append(tr("log.start_interval", counts[13]))
    if gap:
        if len(counts) >= 14 and gap == counts[13]:
            fields.append(tr("log.unchanged"))
        else:
            fields.append(tr("log.new_interval", gap))
    if len(counts) == 16:
        kind, length = counts[14:]
        if kind >= len(_BODY_KINDS):
            raise ValueError
        fields.append(tr("log.response", _label(tuple(_BODY_KINDS.values())[kind]), length))
    return message, " · ".join(fields)


def _render(row: list[Any]) -> dict[str, str]:
    # Validate records on *both* write and reload. A malformed or edited log
    # cannot provide free-form strings, HTML or a path for the viewer to read.
    timestamp, kind, http, *counts = row
    if any(type(n) is not int or not 0 <= n < 2**63 for n in (timestamp, http, *counts)):
        raise ValueError
    if http and not 100 <= http <= 599:
        raise ValueError
    when = datetime.fromtimestamp(timestamp / 1000, UTC)
    if kind == "request_limit":
        level, category = "warning", tr("log.request")
        message, detail = _limit_text(http, counts)
    else:
        level, category_key, message_key, detail_key = _EVENTS[kind]
        category, message = tr(category_key), tr(message_key)
        template = tr(detail_key) if detail_key else ""
        if kind == "start":
            template = "iCloud Photos · " + template
        elif kind in ("upload", "download"):
            template = tr(_PLAN) + template
        if len(counts) != template.count("{"):
            raise ValueError
        detail = template.format(*counts)
        if current_language() == "ru-RU":
            detail = detail.replace(",", "\u202f")
        if http:
            prefix = tr("log.code_label") if http in (421, 429, 503) else "HTTP"
            detail = f"{prefix} {http}" + (f" · {detail}" if detail else "")
    return {
        "timestamp": when.isoformat(timespec="milliseconds"),
        "level": level,
        "category": category,
        "message": message,
        "detail": detail,
    }


class Journal:
    """Store only small numeric summaries. Persistence is best effort."""

    def __init__(self, paths: AppPaths, store: StateStore, *, demo: bool, recovered: int) -> None:
        self._store = store
        self._path = paths.logs_dir / ("journal-demo.jsonl" if demo else "journal.jsonl")
        self._temp_prefix = f".lllarge-{self._path.name}-"
        self._rows: deque[list[Any]] = deque(maxlen=_LIMIT)
        self._stages = {stage: _StageStats() for stage in _STAGES}
        self._intervals: dict[tuple[int, str], _StageStats] = {}
        self._last_gap_ms: int | None = None
        self._speeds: dict[int, _Throughput] = {}
        self._gap_active: _Throughput | None = None
        self._checks = dict.fromkeys(("scheduled", "verified", "unresolved"), 0)
        self._checksum_hints = 0
        self._bodies: dict[tuple[str, str], dict[str, int]] = {}
        self._audit_checks = dict.fromkeys(("verified", "unresolved", "live_video"), 0)
        self._last_audit: dict[str, int] | None = None
        self._registration_503 = dict.fromkeys(
            (
                "pair",
                "missing",
                "partial",
                "invalid",
                "object",
                "non_json",
                "unexpected",
            ),
            0,
        )
        self._levels: dict[tuple[bool, int], _LevelStats] = {}
        self._active: _LevelStats | None = None
        self._receipts = dict.fromkeys(("saved", "restored", "expired", "evicted"), 0)
        self._confirmations = dict.fromkeys(("confirmed", "failed", "timeout", "deferred"), 0)
        self._confirm_seconds = self._confirm_max = 0.0
        self._peaks = dict.fromkeys(_SERVICES, 0)
        self._windows = {name: (0, 0, 0) for name in _SERVICES}
        self._scans = dict.fromkeys(("plan", "resume", "final", "background", "manual"), 0)
        self._files: dict[int, int] = {}
        self._serial = 0
        self._started = time.monotonic()
        self._confirmed: deque[tuple[int, int]] = deque(maxlen=901)
        self._hashed = self._retry_bytes = self._recovery_ms = 0
        self._outage: float | None = None
        self._lock = RLock()
        self._recent: dict[str, float] = {}
        self._account_state = ""
        self._persisted = False
        with suppress(OSError):
            self._clean_stale_temps()
        with suppress(OSError):
            if self._path.is_file() and not self._path.is_symlink():
                self._load()
        with suppress(OSError, ValueError):
            version = [int(part) for part in __version__.split(".")]
            self.record("demo" if demo else "start", *version, paths.db_size_bytes(), recovered)

    def _clean_stale_temps(self) -> None:
        # An interrupted atomic replace can leave a snapshot behind. Allow
        # other instances to finish, and never guess who owns legacy tmp* files.
        directory = self._path.parent
        if directory.is_symlink() or directory.is_junction():
            return
        cutoff = time.time() - _STALE_TEMP_SECONDS
        for path in directory.glob(f"{self._temp_prefix}????????.tmp"):
            with suppress(OSError):
                info = path.lstat()
                if stat.S_ISREG(info.st_mode) and info.st_mtime < cutoff:
                    path.unlink()

    def _load(self) -> None:
        with self._path.open("rb") as stream:
            for line in stream.read(128 * 1024).splitlines()[-_LIMIT:]:
                with suppress(ValueError, KeyError, TypeError, OverflowError, RecursionError):
                    row = json.loads(line)
                    if isinstance(row, list):
                        _render(row)
                        self._rows.append(row)

    def _save(self) -> None:
        # Replace the whole, small ring atomically so a crash leaves the last
        # complete snapshot. No database, raw log or user file is opened here.
        if self._path.is_symlink():
            raise OSError
        tmp = NamedTemporaryFile(
            dir=self._path.parent,
            prefix=self._temp_prefix,
            suffix=".tmp",
            mode="w",
            encoding="ascii",
            delete=False,
        )
        try:
            with tmp:
                for row in self._rows:
                    tmp.write(json.dumps(row) + "\n")
            Path(tmp.name).replace(self._path)
        except OSError:
            Path(tmp.name).unlink(missing_ok=True)
            raise

    def record(self, kind: str, *counts: int, http: int | None = None) -> None:
        with self._lock, suppress(ValueError, KeyError, TypeError, OSError, OverflowError):
            row = [time.time_ns() // 1_000_000, kind, http or 0, *counts]
            _render(row)
            self._rows.append(row)
            self._persisted = False
            self._save()
            self._persisted = True

    def _switch_gap(self, now: float) -> None:
        if self._gap_active:
            self._gap_active.stop(now)
        self._gap_active = None
        if self._active:
            self._gap_active = self._speeds.setdefault(self._last_gap_ms or 500, _Throughput())
            self._gap_active.since = now

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            now = time.monotonic()
            return {
                "registration_cache": dict(self._receipts),
                "registration_checks": dict(self._checks),
                "checksum_hints": self._checksum_hints,
                "photosupload_503": [
                    {"stage": stage, "kind": kind, **stats}
                    for (stage, kind), stats in sorted(self._bodies.items())
                ],
                "audit_checks": dict(self._audit_checks),
                "last_audit": dict(self._last_audit) if self._last_audit else None,
                "registration_503": dict(self._registration_503),
                "confirmation_attempts": {
                    **self._confirmations,
                    "mean_ms": round(
                        1000 * self._confirm_seconds / max(1, self._confirmations["confirmed"])
                    ),
                    "max_ms": round(1000 * self._confirm_max),
                },
                "photosupload_gap_ms": self._last_gap_ms,
                "photosupload_throughput": [
                    {"gap_ms": gap, **stats.totals(now)}
                    for gap, stats in sorted(self._speeds.items())
                    if self._last_gap_ms
                ],
                "photosupload_intervals": [
                    {
                        "gap_ms": gap,
                        **stats.snapshot(stage),
                        "successes": stats.count - stats.errors,
                    }
                    for (gap, stage), stats in sorted(self._intervals.items())
                ],
                "upload_limits": [
                    stats.snapshot(auto, limit, now)
                    for (auto, limit), stats in sorted(self._levels.items())
                ],
                "items": [_render(row) for row in reversed(self._rows)],
                "persisted": self._persisted,
                "upload_stages": [
                    stats.snapshot(stage)
                    for stage, stats in self._stages.items()
                    if stats.count or stats.deferred
                ],
                "service_peaks": dict(self._peaks),
                "peaks_10_60_300s": dict(self._windows),
                "full_scans": dict(self._scans),
                "catalog_hashed_bytes": self._hashed,
                "retried_bytes": self._retry_bytes,
                "last_recovery_ms": self._recovery_ms,
                "confirmed_bytes_per_sec": {
                    str(window): round(
                        sum(size for t, size in self._confirmed if t > now - window)
                        / max(1, min(window, now - self._started))
                    )
                    for window in (60, 300, 900)
                },
            }

    def plan(self, summary: DryRunSummary) -> None:
        counts = (
            summary.discovered_files,
            summary.to_transfer_count,
            summary.to_transfer_bytes,
            summary.live_pairs_to_transfer,
            summary.max_file_bytes,
        )
        if summary.direction == "upload":
            if summary.unverified_upload_files:
                self.record("uncertain", summary.unverified_upload_files)
            self.record(
                "upload",
                *counts,
                summary.in_batch_duplicate_count,
                summary.local_db_duplicate_count,
                summary.remote_duplicate_count,
            )
            if summary.catalog_total == 0:
                self.record("empty_index")
            elif summary.catalog_total:
                if summary.catalog_missing_hashes:
                    self.record(
                        "missing_hash", summary.catalog_missing_hashes, summary.catalog_total
                    )
                else:
                    self.record("coverage", summary.catalog_total)
        else:
            self.record("download", *counts, summary.local_db_duplicate_count)
        if summary.unreadable_count:
            self.record("unreadable", summary.unreadable_count)
        if not summary.quota_sufficient and summary.quota_available_bytes is not None:
            self.record("space", summary.to_transfer_bytes, summary.quota_available_bytes)

    def account(
        self, *, authenticated: bool, requires_2fa: bool, web_access_ok: bool | None
    ) -> None:
        kind = "code" if requires_2fa else "logout"
        if authenticated:
            kind = "auth" if web_access_ok else "auth_unknown"
        if kind != self._account_state:
            if kind != "logout" or self._account_state:
                self.record(kind)
            self._account_state = kind

    def _number(self, data: dict) -> int:
        item = data.get("item_id")
        if type(item) is not int or item <= 0:
            return 0
        if item not in self._files:
            self._serial += 1
            if len(self._files) >= 2048:
                del self._files[next(iter(self._files))]
            self._files[item] = self._serial
        return self._files[item]

    def observe(self, event: str, data: dict[str, Any]) -> None:
        if event == "transfer_level":
            auto, limit = data.get("auto"), data.get("limit")
            if type(auto) is not bool or type(limit) is not int or not 0 <= limit <= 6:
                return
            with self._lock:
                now = time.monotonic()
                if self._active:
                    self._active.stop(now)
                self._active = None
                if limit:
                    self._active = self._levels.setdefault((auto, limit), _LevelStats())
                    self._active.since = now
                self._switch_gap(now)
        elif event == "confirmation_result":
            outcome, seconds = data.get("outcome"), data.get("seconds")
            if type(outcome) is not str or outcome not in self._confirmations:
                return
            if type(seconds) not in (float, int) or not 0 <= seconds < 2**31:
                return
            with self._lock:
                self._confirmations[outcome] += 1
                if outcome == "confirmed":
                    self._confirm_seconds += seconds
                    self._confirm_max = max(self._confirm_max, seconds)
        elif event == "registration_cache":
            action = data.get("action")
            if action == "checksum_hint":
                with self._lock:
                    self._checksum_hints += 1
            elif type(action) is str and action in self._receipts:
                with self._lock:
                    self._receipts[action] += 1
            elif type(action) is str and action in self._checks:
                with self._lock:
                    self._checks[action] += 1
        elif event == "auto_hold":
            self.record(event, data["previous"], data["minutes"], http=503)
        elif event in ("item_completed", "retry_bytes", "catalog_hashed"):
            amount = data.get("confirmed_bytes" if event == "item_completed" else "bytes")
            if type(amount) is not int or not 0 <= amount < 2**63:
                return
            with self._lock:
                if event == "retry_bytes":
                    self._retry_bytes += amount
                elif event == "catalog_hashed":
                    self._hashed += amount
                else:
                    if self._active and data.get("direction") == "upload":
                        self._active.confirmed += 1
                        self._active.volume += amount
                        if self._gap_active:
                            self._gap_active.confirmed += 1
                            self._gap_active.volume += amount
                    now = int(time.monotonic())
                    if self._confirmed and self._confirmed[-1][0] == now:
                        amount += self._confirmed.pop()[1]
                    self._confirmed.append((now, amount))
        elif event == "catalog_scan" and data.get("reason") in self._scans:
            self._scans[data["reason"]] += 1
        elif event == "auto_growth":
            self.record(event, data["limit"])
        elif event == "transfer_mode":
            if data.get("mode") == "auto":
                self.record("automatic")
            else:
                self.record("manual", data["mode"])
        elif event == "audit_pending":
            with self._lock:
                self.record("pending", self._number(data), http=data.get("http_status"))
        elif event in ("audit_result", "audit_checks"):
            fields = _AUDIT_FIELDS if event == "audit_result" else self._audit_checks.keys()
            counts = {k: data.get(k, 0) for k in fields}
            if any(type(n) is not int or not 0 <= n < 2**63 for n in counts.values()):
                return
            with self._lock:
                if event == "audit_result":
                    self._last_audit = counts
                    self.record("audit", *counts.values())
                else:
                    for key, value in counts.items():
                        self._audit_checks[key] += value
        elif event == "auto_reduced":
            reason = data.get("reason")
            if type(reason) is str and reason in _AUTO_REASONS:
                self.record(
                    "auto_" + reason, data["previous"], data["limit"], http=data.get("http_status")
                )
        elif event in ("upload_stage", "upload_deferred"):
            stage = data.get("stage")
            if type(stage) is str and stage in self._stages:
                with self._lock:
                    if event == "upload_deferred":
                        self._stages[stage].deferred += 1
                        return
                    if not self._stages[stage].add(data):
                        return
                    if self._active and stage in ("reserve", "bytes", "register", "confirm"):
                        self._active.requests.add(data)
                    service = data.get("service")
                    starts = data.get("starts", 0)
                    if (
                        type(service) is not str
                        or service not in _SERVICES
                        or type(starts) is not int
                        or not 0 <= starts < 2**31
                    ):
                        return
                    # The new interval returned in an error describes the *next* request.
                    gap = data.get("start_gap_ms")
                    if (
                        service == "photosupload"
                        and stage in ("reserve", "register")
                        and type(gap) is int
                        and gap in _GAPS
                    ):
                        self._intervals.setdefault((gap, stage), _StageStats()).add(data)
                        after = data.get("gap_ms")
                        if type(after) is int and after in _GAPS:
                            if after != self._last_gap_ms:
                                self._last_gap_ms = after
                                self._switch_gap(time.monotonic())
                            reason = data.get("pace_change")
                            if type(reason) is str and reason in _PACE_REASONS:
                                self.record("pace_" + reason, gap, after, data.get("confirmed_bps"))
                    else:
                        gap = 0
                    self._peaks[service] = max(self._peaks[service], starts)
                    windows = data.get("windows", (0, 0, 0))
                    if (
                        type(windows) is not tuple
                        or len(windows) != 3
                        or any(type(n) is not int or not 0 <= n < 2**31 for n in windows)
                    ):
                        return
                    self._windows[service] = tuple(map(max, self._windows[service], windows))
                    status = data.get("status") or data.get("http_status")
                    if stage == "register" and status == 503:
                        hint = data.get("registration_hint")
                        if type(hint) is not str or hint not in self._registration_503:
                            hint = "unexpected"
                        self._registration_503[hint] += 1
                    if status not in (421, 429, 503) and data.get("response_status") == 409:
                        status = 409
                    if status == 503 and self._outage is None:
                        self._outage = time.monotonic()
                    if status in (409, 421, 429, 503):
                        extra = ()
                        kind, length = data.get("response_kind"), data.get("response_bytes")
                        if (
                            stage in ("register", "reserve")
                            and data.get("http_status") == 503
                            and type(kind) is str
                            and kind in _BODY_KINDS
                            and type(length) is int
                            and 0 <= length < 2**63
                        ):
                            extra = (tuple(_BODY_KINDS).index(kind), length)
                            stats = self._bodies.setdefault(
                                (stage, kind),
                                {
                                    "count": 0,
                                    "min_bytes": length,
                                    "max_bytes": length,
                                },
                            )
                            stats["count"] += 1
                            stats["min_bytes"] = min(stats["min_bytes"], length)
                            stats["max_bytes"] = max(stats["max_bytes"], length)
                        code = data.get("server_code")
                        self.record(
                            "request_limit",
                            tuple(_ENDPOINTS).index(stage),
                            _SERVICES.index(service),
                            status,
                            data.get("response_status") or 0,
                            _CODES.index(code) if code in _CODES else 0,
                            _delay_field(data.get("header_after")),
                            _delay_field(data.get("body_after")),
                            starts,
                            data.get("gap_ms", 0),
                            self._number(data),
                            *windows,
                            gap,
                            *extra,
                            http=data.get("http_status"),
                        )
        elif event == "job_status":
            status = data["status"]
            if status not in ("running", "paused", "cancelled", "completed"):
                return
            job = self._store.get_job(data["job_id"])
            if job is not None:
                self.record(
                    "partial" if status == "completed" and job.failed_items else status,
                    job.completed_items,
                    job.total_items - job.skipped_items,
                    job.transferred_bytes,
                    job.skipped_items,
                    job.failed_items,
                )
        elif event == "auth_updated":
            self.account(
                authenticated=data["authenticated"],
                requires_2fa=data.get("requires_2fa", False),
                web_access_ok=data.get("web_access_ok"),
            )
        elif event == "auth_expired":
            self._account_state = ""
            self.record("auth_expired", http=data.get("http_status"))
        elif event == "remote_index_synced":
            self.record("index", data["indexed"])
        elif event == "catalog_failed":
            self.record(
                "warm_error" if data.get("background") else "index_error",
                http=data.get("http_status"),
            )
        elif event in ("item_failed", "network_offline", "network_online"):
            if event == "network_online" and self._outage is not None:
                self._recovery_ms = round(1000 * (time.monotonic() - self._outage))
                self._outage = None
            if event == "network_offline" and data.get("http_status") == 503:
                event = "confirmation_wait" if data.get("confirming") is True else "service_wait"
            # Bound disk writes even if every file in a large
            # batch fails. Job summaries above still include exact totals.
            now = time.monotonic()
            if now < self._recent.get(event, 0):
                return
            self._recent[event] = now + 10
            if event == "network_online":
                self.record(event)
                return
            http = data.get("http_status")
            if event in ("service_wait", "confirmation_wait"):
                self.record(event, round(data["retry_in_sec"]), http=http)
            elif event == "item_failed":
                self.record(event, http=http)
            else:
                self.record(event, data["attempt"], round(data["retry_in_sec"] * 1000), http=http)
