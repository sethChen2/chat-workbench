"""Turn decrypted WeChat 4.x databases into unified-archive messages.

WeChat 4.x (4.0 / 4.1 / 4.2 share this layout):

* Each conversation owns one table ``Msg_<md5(username)>``, spread across
  ``message/message_N.db`` shards. The same table name and overlapping rowids
  can occur in several shards (old and new history of one chat), so message
  identity must include the shard file name. ``Name2Id`` maps
  ``real_sender_id`` to the sender's username (wxid).
* ``create_time`` is unix seconds, ``sort_seq`` orders messages inside a second,
  ``local_type`` carries flag bits (mask with ``0xFFFFFFFF``).
* ``message_content`` is text, or a zstd blob when
  ``WCDB_CT_message_content = 4``. Group messages may start with
  ``"<sender wxid>:\\n"`` which is stripped.
* ``contact.db`` (``contact``, ``chat_room``) provides display names and group
  nicknames; ``session.db`` is not required for parsing.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from html import unescape
from pathlib import Path
from typing import Any

import progress
from archive import archive_ingest

try:  # Optional at import time; compressed long messages need it.
    import zstandard

    _zstd = zstandard.ZstdDecompressor()
except Exception:  # pragma: no cover - exercised only when dependency is absent
    _zstd = None

BATCH_SIZE = 2000
TYPE_MASK = 0xFFFFFFFF
SENDER_RE = re.compile(r"^([A-Za-z0-9_\-@.]{3,64}):\n")
TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.S)

TYPE_MAP: dict[int, tuple[str, str]] = {
    1: ("text", ""),
    3: ("image", "[图片]"),
    34: ("voice", "[语音]"),
    42: ("other", "[名片]"),
    43: ("video", "[视频]"),
    47: ("emoji", "[表情]"),
    48: ("location", "[位置]"),
    49: ("link", "[文件/链接]"),
    10000: ("system", ""),
}

VOICE_LENGTH = re.compile(r"<(?:voicemsg|voice)\b[^>]*?\b(?:voicelength|length)=\"(\d+)\"", re.I)
VIDEO_LENGTH = re.compile(r"<videomsg\b[^>]*?\bplaylength=\"(\d+)\"", re.I)
LOCATION_TAG = re.compile(r"<location\b[^>]*>", re.I)
CARD_TAG = re.compile(r"<msg\b[^>]*>", re.I)
HTML_TAG = re.compile(r"<[^>]+>")


def _attr(tag: str, name: str) -> str:
    match = re.search(rf'\b{name}="([^"]*)"', tag, re.I)
    return unescape(match.group(1)).strip() if match else ""


def _duration(value: str) -> str:
    """``length`` is milliseconds in some builds and seconds in others."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return ""
    seconds = number / 1000 if number >= 1000 else number
    if seconds <= 0:
        return ""
    return f"{seconds:.0f} 秒" if seconds >= 1 else "1 秒以内"


def plain_system_text(content: str) -> str:
    """Strip the tags WeChat puts in system notices.

    Customer-service notices arrive as ``当前为客服聊天<a href=...>了解更多</a>``;
    left as is, the raw markup shows up in every exported web page and table.
    """
    return unescape(HTML_TAG.sub("", content)).strip()


def describe_non_text(type_code: int, content: str) -> str:
    """Best-effort description for media messages.

    WeChat keeps a small XML/JSON payload in ``message_content`` even when the
    media file itself is not exported, so the voice duration, the place name and
    the shared card owner are still recoverable. Anything we do not recognise
    returns "" and the caller falls back to the plain placeholder.
    """
    if type_code == 34:
        match = VOICE_LENGTH.search(content)
        seconds = _duration(match.group(1)) if match else ""
        return f"[语音] {seconds}" if seconds else ""
    if type_code == 43:
        match = VIDEO_LENGTH.search(content)
        seconds = _duration(match.group(1)) if match else ""
        return f"[视频] {seconds}" if seconds else ""
    if type_code == 48:
        tag = LOCATION_TAG.search(content)
        place = ""
        if tag:
            place = _attr(tag.group(0), "poiname") or _attr(tag.group(0), "label")
        return f"[位置] {place}" if place else ""
    if type_code == 42:
        tag = CARD_TAG.search(content)
        who = _attr(tag.group(0), "nickname") if tag else ""
        return f"[名片] {who}" if who else ""
    return ""


def norm_wxid(value: str) -> str:
    text = (value or "").strip().lower()
    if not text:
        return ""
    head, sep, tail = text.rpartition("_")
    if sep and head.startswith("wxid_") and 1 <= len(tail) <= 8 and tail.isalnum():
        return head
    return text


def is_self_wxid(sender: str, self_wxid: str) -> bool:
    if not sender or not self_wxid:
        return False
    a, b = norm_wxid(sender), norm_wxid(self_wxid)
    return bool(a and b and (a == b or a.startswith(b + "_") or b.startswith(a + "_")))


def _decode_content(raw: Any, content_type: Any) -> str:
    """Decode message_content, decompressing zstd blobs when flagged."""
    if raw is None:
        return ""
    if isinstance(raw, (bytes, bytearray, memoryview)):
        data = bytes(raw)
        if content_type == 4 and _zstd is not None:
            for mode in ("decompress", "stream"):
                try:
                    if mode == "decompress":
                        return _zstd.decompress(data).decode("utf-8", "replace")
                    return _zstd.decompressobj().decompress(data).decode("utf-8", "replace")
                except Exception:
                    continue
        return data.decode("utf-8", "replace")
    return str(raw)


def _brief_link(content: str) -> str:
    match = TITLE_RE.search(content)
    if match:
        title = unescape(re.sub(r"<[^>]+>", "", match.group(1))).strip()
        if title:
            return f"[链接] {title[:80]}"
    return "[文件/链接]"


# ---------------------------------------------------------------------------
# Contact / group-nickname loading
# ---------------------------------------------------------------------------


def _load_contacts(path: Path | None) -> tuple[dict[str, tuple[str, str]], dict[str, str]]:
    """Return (username → (remark, nick), group → {member: group nickname})."""
    contacts: dict[str, tuple[str, str]] = {}
    group_nicks: dict[str, str] = {}
    if path is None or not path.is_file():
        return contacts, group_nicks
    try:
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    except sqlite3.Error:
        return contacts, group_nicks
    try:
        try:
            rows = conn.execute("SELECT username, remark, nick_name FROM contact")
            for username, remark, nick in rows:
                name = str(username or "").strip()
                if name:
                    contacts[name] = (str(remark or "").strip(), str(nick or "").strip())
        except sqlite3.Error:
            pass
        try:
            for username, buffer in conn.execute("SELECT username, ext_buffer FROM chat_room"):
                if buffer and username:
                    parsed = _parse_chatroom_ext(bytes(buffer))
                    if parsed:
                        group_nicks[str(username)] = parsed
        except sqlite3.Error:
            pass
    finally:
        conn.close()
    return contacts, group_nicks


def _varint(buffer: bytes, index: int) -> tuple[int, int]:
    value = 0
    shift = 0
    while True:
        byte = buffer[index]
        index += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, index
        shift += 7
        if shift > 70:
            raise ValueError("varint too long")


def _chatroom_entry(buffer: bytes) -> tuple[str | None, str | None]:
    index = 0
    wxid: str | None = None
    nickname: str | None = None
    length = len(buffer)
    while index < length:
        try:
            tag, index = _varint(buffer, index)
        except (IndexError, ValueError):
            break
        field, wire = tag >> 3, tag & 7
        if wire == 2:
            try:
                size, index = _varint(buffer, index)
            except (IndexError, ValueError):
                break
            value = buffer[index : index + size]
            index += size
            if field == 1:
                wxid = value.decode("utf-8", "replace")
            elif field == 2:
                nickname = value.decode("utf-8", "replace")
        elif wire == 0:
            try:
                _, index = _varint(buffer, index)
            except (IndexError, ValueError):
                break
        elif wire == 5:
            index += 4
        elif wire == 1:
            index += 8
        else:
            break
    return wxid, nickname


def _parse_chatroom_ext(buffer: bytes) -> dict[str, str]:
    """Group member wxid → group nickname (protobuf stored in chat_room)."""
    result: dict[str, str] = {}
    index = 0
    length = len(buffer)
    while index < length:
        try:
            tag, index = _varint(buffer, index)
        except (IndexError, ValueError):
            break
        field, wire = tag >> 3, tag & 7
        if wire == 2:
            try:
                size, index = _varint(buffer, index)
            except (IndexError, ValueError):
                break
            value = buffer[index : index + size]
            index += size
            if field == 1:
                wxid, nickname = _chatroom_entry(bytes(value))
                if wxid and nickname:
                    result[wxid] = nickname
        elif wire == 0:
            try:
                _, index = _varint(buffer, index)
            except (IndexError, ValueError):
                break
        elif wire == 5:
            index += 4
        elif wire == 1:
            index += 8
        else:
            break
    return result


# ---------------------------------------------------------------------------
# Import
# ---------------------------------------------------------------------------


def import_wechat(
    archive: str,
    account_id: str,
    plain_dir: str | Path,
    limit: int | None = None,
) -> dict[str, Any]:
    """Import decrypted WeChat message shards from ``plain_dir``.

    ``plain_dir`` should contain the flattened decrypted databases:
    ``contact.db``, ``message_0.db``, ``message_1.db`` …
    """
    base = Path(plain_dir)
    contact_path = base / "contact.db"
    contacts, group_nick_map = _load_contacts(contact_path)

    md5_to_user: dict[str, str] = {}
    for username in contacts:
        md5_to_user[hashlib.md5(username.encode("utf-8")).hexdigest()] = username

    def display_name(username: str) -> str:
        remark, nick = contacts.get(username, ("", ""))
        return remark or nick or username

    shards: list[tuple[int, Path]] = []
    for path in base.glob("message_*.db"):
        suffix = path.stem.rsplit("_", 1)[-1]
        if suffix.isdigit():
            shards.append((int(suffix), path))
    shards.sort()

    inserted = 0
    updated = 0
    skipped = 0
    conversations: set[str] = set()
    placeholders = 0

    for _index, shard in shards:
        try:
            conn = sqlite3.connect(shard.resolve().as_uri() + "?mode=ro", uri=True)
        except sqlite3.Error:
            continue
        try:
            tables = [
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%' ORDER BY name"
                )
            ]
            name2id: dict[int, str] = {}
            try:
                for rid, username in conn.execute("SELECT rowid, user_name FROM Name2Id"):
                    name2id[int(rid)] = str(username or "")
            except sqlite3.Error:
                pass

            for table in tables:
                suffix = table[4:]
                username = md5_to_user.get(suffix.lower()) or md5_to_user.get(suffix)
                if not username:
                    # Try a case-sensitive lookup as fallback.
                    username = next(
                        (user for user in contacts if hashlib.md5(user.encode("utf-8")).hexdigest() == suffix),
                        f"wechat_{suffix[:10]}",
                    )
                title = display_name(username)
                is_group = username.endswith("@chatroom")
                group_nicks = group_nick_map.get(username, {})
                safe_table = table.replace('"', '""')
                columns = {row[1] for row in conn.execute(f'PRAGMA table_info("{safe_table}")')}
                if not {"create_time", "local_type", "message_content"} <= columns:
                    continue

                def column(name: str, default: str) -> str:
                    return f'"{name}"' if name in columns else default

                sql = (
                    f'SELECT rowid, {column("create_time", "0")}, {column("sort_seq", "0")}, '
                    f'{column("real_sender_id", "0")}, {column("local_type", "0")}, '
                    f'{column("message_content", "NULL")}, {column("WCDB_CT_message_content", "0")} '
                    f'FROM "{safe_table}" ORDER BY create_time, sort_seq'
                )
                try:
                    total = conn.execute(f'SELECT count(*) FROM "{safe_table}"').fetchone()[0]
                except sqlite3.Error:
                    continue
                if limit:
                    total = min(total, int(limit))
                pending: list[dict[str, Any]] = []
                processed = 0

                def flush() -> None:
                    nonlocal inserted, updated, pending
                    if not pending:
                        return
                    result = archive_ingest(archive, "wechat", account_id, pending)
                    inserted += result["inserted"]
                    updated += result["updated"]
                    pending = []

                try:
                    cursor = conn.execute(sql)
                except sqlite3.Error:
                    continue
                while True:
                    rows = cursor.fetchmany(BATCH_SIZE)
                    if not rows:
                        break
                    for rowid, create_time, _sort_seq, sender_id, local_type, raw, content_type in rows:
                        processed += 1
                        try:
                            timestamp = int(create_time or 0)
                            type_code = int(local_type or 0) & TYPE_MASK
                        except (TypeError, ValueError):
                            skipped += 1
                            continue
                        if timestamp <= 0:
                            skipped += 1
                            continue
                        content = _decode_content(raw, content_type)
                        sender = name2id.get(int(sender_id or 0), "")
                        match = SENDER_RE.match(content)
                        if not sender and match:
                            sender = match.group(1)
                        if match:
                            content = content[match.end() :]

                        mine = is_self_wxid(sender, account_id)
                        self_wxid = norm_wxid(account_id)
                        if type_code == 10000:
                            sender_name = "系统"
                            sender_key = ""
                        elif is_group:
                            if not sender or mine:
                                sender_name = "我"
                                sender_key = self_wxid
                            else:
                                remark, nick = contacts.get(sender, ("", ""))
                                sender_name = group_nicks.get(sender) or remark or nick or sender
                                sender_key = norm_wxid(sender)
                        else:
                            if sender and sender == username and not mine:
                                sender_name = title
                                sender_key = norm_wxid(username)
                            else:
                                sender_name = "我"
                                sender_key = self_wxid

                        kind, placeholder = TYPE_MAP.get(type_code, ("other", "[其他消息]"))
                        if kind == "text":
                            body = content.strip() or "[文字消息]"
                        elif kind == "system":
                            body = plain_system_text(content) or "[系统消息]"
                        elif kind == "link":
                            body = _brief_link(content)
                        else:
                            body = describe_non_text(type_code, content) or placeholder
                            placeholders += 1
                        conversations.add(username)
                        pending.append(
                            {
                                "conversationExternalId": username,
                                "conversationTitle": title,
                                "externalId": f"{shard.stem}:{table}:{rowid}",
                                "senderName": sender_name,
                                "senderKey": sender_key,
                                "sentAt": timestamp * 1000,
                                "kind": kind,
                                "body": body,
                                "rawPayload": {
                                    "type": type_code,
                                    "sender": sender,
                                    "shard": shard.name,
                                    "table": table,
                                    "rowid": rowid,
                                },
                            }
                        )
                        if len(pending) >= BATCH_SIZE:
                            flush()
                    progress.emit(
                        "project",
                        f"正在整理微信聊天记录 {processed}/{total}",
                        processed,
                        total,
                    )
                flush()
        finally:
            conn.close()

    warnings: list[str] = []
    if skipped:
        warnings.append(f"有 {skipped} 条微信消息缺少有效时间，已跳过。")
    if placeholders:
        warnings.append("图片、语音、视频等非文字消息只保留了文字标记，原文件暂未导出。")
    return {
        "ok": True,
        "conversations": len(conversations),
        "messages": inserted + updated,
        "inserted": inserted,
        "updated": updated,
        "skipped": skipped,
        "warnings": warnings,
    }
