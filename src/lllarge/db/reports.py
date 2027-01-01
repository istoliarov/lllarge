"""Stream a consistent SQLite snapshot without holding the writer's lock."""

from __future__ import annotations

import csv
import io
import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path

from lllarge.models import ItemRecord, JobRecord

COLUMNS = (
    "id",
    "item_kind",
    "filename",
    "primary_path",
    "companion_path",
    "total_size_bytes",
    "status",
    "skip_reason",
    "duplicate_of_path",
    "remote_asset_id",
    "companion_remote_asset_id",
    "retry_count",
    "error_user_message",
    "error_detail",
    "audit_status",
    "upload_uncertain",
)


def report_chunks(
    job: JobRecord, items: Iterator[ItemRecord], fmt: str, exclusions: Iterator[sqlite3.Row]
) -> Iterator[str]:
    buffer = io.StringIO()
    smart = bool(json.loads(job.config_json).get("smart_switch"))
    columns = COLUMNS + (("smart_switch",) if smart else ())
    if fmt == "csv":
        writer = csv.writer(buffer)
        writer.writerow(columns)
    else:
        buffer.write('{"job":' + job.model_dump_json() + ',"items":[')
    yield buffer.getvalue()
    buffer.seek(0)
    buffer.truncate()
    for index, it in enumerate(items):
        if fmt == "csv":
            writer.writerow(
                [
                    it.id,
                    it.item_kind,
                    it.filename,
                    it.primary_path,
                    it.companion_path or "",
                    it.total_size_bytes,
                    it.status,
                    it.skip_reason or "",
                    it.duplicate_of_path or "",
                    it.remote_asset_id or "",
                    it.companion_remote_asset_id or "",
                    it.retry_count,
                    it.last_error_user_message or "",
                    it.last_error_message or "",
                    it.audit_status or "",
                    it.upload_uncertain,
                    *([it.smart_json or ""] if smart else []),
                ]
            )
        else:
            if index:
                buffer.write(",")
            if it.smart_json:
                buffer.write(
                    json.dumps(
                        {**it.model_dump(), "smart_switch": json.loads(it.smart_json)},
                        ensure_ascii=False,
                    )
                )
            else:
                buffer.write(it.model_dump_json())
        if buffer.tell() >= 64 * 1024:
            yield buffer.getvalue()
            buffer.seek(0)
            buffer.truncate()
    if fmt != "csv" and job.breakdown and job.breakdown.scan_recorded:
        buffer.write('],"excluded_files":[')
    excluded_csv = csv.DictWriter(buffer, fieldnames=columns)
    for index, row in enumerate(exclusions):
        if fmt == "csv":
            excluded_csv.writerow(
                {
                    "item_kind": "excluded",
                    "filename": Path(row["path"]).name,
                    "primary_path": row["path"],
                    "total_size_bytes": row["size_bytes"],
                    "status": "skipped",
                    "skip_reason": row["reason"],
                }
            )
        else:
            if index:
                buffer.write(",")
            buffer.write(json.dumps(dict(row), ensure_ascii=False))
        if buffer.tell() >= 64 * 1024:
            yield buffer.getvalue()
            buffer.seek(0)
            buffer.truncate()
    if fmt != "csv":
        buffer.write("]}")
    if buffer.tell():
        yield buffer.getvalue()
