"""Stream a consistent SQLite snapshot without holding the writer's lock."""

from __future__ import annotations

import csv
import io
from collections.abc import Iterator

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
)


def report_chunks(job: JobRecord, items: Iterator[ItemRecord], fmt: str) -> Iterator[str]:
    buffer = io.StringIO()
    if fmt == "csv":
        writer = csv.writer(buffer)
        writer.writerow(COLUMNS)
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
                ]
            )
        else:
            if index:
                buffer.write(",")
            buffer.write(it.model_dump_json())
        if buffer.tell() >= 64 * 1024:
            yield buffer.getvalue()
            buffer.seek(0)
            buffer.truncate()
    if fmt != "csv":
        buffer.write("]}")
    if buffer.tell():
        yield buffer.getvalue()
