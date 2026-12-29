"""Map arbitrary plain-database tables into the unified archive.

Adapters for a specific client version only need to supply a column mapping;
until then the same code powers user-configured imports from the UI.

Timestamps are the fragile part of generic imports: the same column may hold
seconds, milliseconds, microseconds, ``YYYYMMDD`` integers or ISO strings across
client versions. Units are detected from magnitude instead of assumed, and rows
that cannot be interpreted are skipped and counted rather than silently stamped
with 1970 or aborting the whole table.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

import progress
from archive import archive_ingest
from sqlcipher_export import SidecarError, _connect_plain, is_encrypted

REQUIRED_FIELDS = ("conversation", "timestamp", "body")
BATCH_SIZE = 1000

# Unix seconds in [1970, 2100]; anything below is most likely a date integer.
MIN_PLAUSIBLE_SECONDS = 0
MAX_PLAUSIBLE_SECONDS = 4_102_444_800
# Milliseconds in [1970, 2200]; used to reject garbage that survived unit scaling.
MAX_PLAUSIBLE_MS = 7_258_118_400_000

DATE_STRING_FORMATS = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y/%m/%d %H:%M:%S",
    "%Y/%m/%d %H:%M",
    "%Y-%m-%d",
    "%Y/%m/%d",
)


class RowError(ValueError):
    """A single row cannot be projected; the batch continues without it."""


def _date_integer(value: int) -> int | None:
    """Interpret ``20240131``-style integers as a calendar date."""
    if not 19_000_101 <= value <= 29_991_231:
        return None
    text = str(value)
    try:
        moment = datetime(
            int(text[0:4]), int(text[4:6]), int(text[6:8]), tzinfo=timezone.utc
        )
    except ValueError:
        return None
    return int(moment.timestamp() * 1000)


def _to_ms(value: Any) -> int:
    """Normalise seconds / milliseconds / microseconds / dates to epoch ms."""
    if value is None:
        raise RowError("时间列为空")
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise RowError("时间列为空")
        try:
            value = float(text)
        except ValueError:
            cleaned = text.replace("Z", "+00:00")
            try:
                moment = datetime.fromisoformat(cleaned)
            except ValueError:
                moment = None
                for layout in DATE_STRING_FORMATS:
                    try:
                        moment = datetime.strptime(text, layout)
                        break
                    except ValueError:
                        continue
                if moment is None:
                    raise RowError(f"无法识别的时间: {text!r}") from None
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
            return int(moment.timestamp() * 1000)
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise RowError(f"时间列不是数字: {value!r}") from exc
    if number <= 0:
        raise RowError(f"时间列不是有效时间戳: {value!r}")
    if number.is_integer():
        as_date = _date_integer(int(number))
        if as_date is not None:
            return as_date
    if number < 1e11:  # seconds
        if number > MAX_PLAUSIBLE_SECONDS:
            raise RowError(f"时间列超出可识别范围: {value!r}")
        result = int(number * 1000)
    elif number < 1e14:  # milliseconds
        result = int(number)
    else:  # microseconds
        result = int(number / 1000)
    if not 0 < result < MAX_PLAUSIBLE_MS:
        raise RowError(f"时间列超出可识别范围: {value!r}")
    return result


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).hex()
    return str(value)


def _json_cell(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).hex()
    return value


def import_table(
    archive: str,
    db: str,
    table: str,
    source: str,
    accountId: str,
    mapping: dict[str, str],
    limit: int | None = None,
) -> dict[str, Any]:
    path = Path(db)
    if is_encrypted(path):
        raise SidecarError("该文件仍是加密库，请先解密。")
    missing = [field for field in REQUIRED_FIELDS if not mapping.get(field)]
    if missing:
        raise SidecarError(f"缺少列映射: {', '.join(missing)}")

    conn = _connect_plain(path)
    inserted = 0
    updated = 0
    received = 0
    skipped = 0
    skipped_reasons: list[str] = []
    batches = 0
    try:
        safe = table.replace('"', '""')
        available = {row[1] for row in conn.execute(f'PRAGMA table_info("{safe}")')}
        used = {value for value in mapping.values() if value}
        unknown = sorted(used - available)
        if unknown:
            raise SidecarError(f"表中不存在这些列: {', '.join(unknown)}")

        total: int | None = None
        try:
            total = conn.execute(f'SELECT count(*) FROM "{safe}"').fetchone()[0]
            if limit:
                total = min(total, int(limit))
        except sqlite3.Error:
            total = None

        sql = f'SELECT rowid, * FROM "{safe}"'
        if limit:
            sql += f" LIMIT {int(limit)}"
        cursor = conn.execute(sql)
        columns = ["rowid"] + [item[0] for item in cursor.description[1:]]

        def build_one(record: dict[str, Any]) -> dict[str, Any]:
            external_id = (
                _text(record.get(mapping["messageId"])) if mapping.get("messageId") else ""
            )
            if not external_id:
                external_id = f"{table}:{record['rowid']}"
            conversation = _text(record.get(mapping["conversation"])) or "未知会话"
            return {
                "conversationExternalId": conversation,
                "conversationTitle": conversation,
                "externalId": external_id,
                "senderName": _text(record.get(mapping.get("sender", ""))),
                "sentAt": _to_ms(record.get(mapping["timestamp"])),
                "kind": _text(record.get(mapping.get("kind", ""))) or "text",
                "body": _text(record.get(mapping["body"])),
                "rawPayload": {key: _json_cell(value) for key, value in record.items()},
            }

        def build(rows: list[tuple]) -> Iterator[dict[str, Any]]:
            nonlocal skipped
            for row in rows:
                record = dict(zip(columns, row))
                try:
                    yield build_one(record)
                except RowError as exc:
                    skipped += 1
                    if len(skipped_reasons) < 5:
                        skipped_reasons.append(f"rowid {record.get('rowid')}: {exc}")

        while True:
            rows = cursor.fetchmany(BATCH_SIZE)
            if not rows:
                break
            items = list(build(rows))
            if items:
                result = archive_ingest(archive, source, accountId, items)
                inserted += result["inserted"]
                updated += result["updated"]
                received += len(items)
                batches += 1
            progress.emit(
                "project",
                f"{table}: 已读取 {received + skipped}/{total if total is not None else '?'} 行",
                received + skipped,
                total,
            )
        progress.emit(
            "project",
            f"{table}: 新增 {inserted}，更新 {updated}，跳过 {skipped}",
            received + skipped,
            total,
        )
        return {
            "ok": True,
            "table": table,
            "total": total,
            "received": received,
            "inserted": inserted,
            "updated": updated,
            "skipped": skipped,
            "skippedReasons": skipped_reasons,
            "batches": batches,
        }
    finally:
        conn.close()
