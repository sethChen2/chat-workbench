"""Turn decrypted QQ NT databases into unified-archive messages.

QQ NT stores structured columns under numeric names:

* ``nt_msg.db`` — ``c2c_msg_table`` (private chats) and ``group_msg_table``
  (group chats): ``40001`` message id, ``40020`` sender uid, ``40021`` peer uid
  or group number, ``40030`` peer uin, ``40033`` sender uin, ``40050`` unix
  seconds, ``40800`` protobuf body.
* ``buddy_msg_fts.db`` / ``group_msg_fts.db`` — plain text per message
  (``40001`` id → ``41701`` text), which is the fastest reliable source for
  text messages.
* ``profile_info.db`` — ``profile_info_v6`` maps uid/uin to nicknames.
* ``group_info.db`` — ``group_list`` / ``group_detail_info_ver1`` hold group
  names and ``group_member3`` holds per-group display names.

Everything here is best-effort and schema-tolerant: a missing optional table
degrades names to uid/uin instead of aborting the import.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from typing import Any, Iterator

import progress
from archive import archive_ingest

BATCH_SIZE = 2000

# content_type (field 45002 of the 40800 protobuf) → (kind, placeholder)
CONTENT_KINDS: dict[int, tuple[str, str]] = {
    1: ("text", ""),
    2: ("image", "[图片]"),
    3: ("file", "[文件]"),
    4: ("video", "[视频]"),
    5: ("voice", "[语音]"),
    6: ("emoji", "[表情]"),
    7: ("reply", "[回复]"),
    8: ("voice", "[语音]"),
    16: ("file", "[文件]"),
    # 14 = 富文本 / 卡片消息（闪传、公众号通知、机器人推送）。正文是 markdown
    # 源码，见字段 48701；卡片标题见 48705。
    14: ("text", ""),
}

# 索引库（*_fts.db 的 41701）对非纯文本消息只存占位符，用它会盖掉真正的正文。
FTS_PLACEHOLDERS = {
    "[markdown]",
    "[图片]",
    "[文件]",
    "[视频]",
    "[语音]",
    "[表情]",
    "[回复]",
    "[卡片消息]",
    "[其他消息]",
}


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


def _walk_body(buffer: bytes, depth: int = 0, out: list[tuple[int, int, Any]] | None = None) -> list[tuple[int, int, Any]]:
    """Collect protobuf fields, descending only into message containers."""
    if out is None:
        out = []
    index = 0
    length = len(buffer)
    while index < length:
        try:
            tag, index = _varint(buffer, index)
        except (IndexError, ValueError):
            break
        field, wire = tag >> 3, tag & 7
        if wire == 0:
            try:
                value, index = _varint(buffer, index)
            except (IndexError, ValueError):
                break
        elif wire == 2:
            try:
                size, index = _varint(buffer, index)
            except (IndexError, ValueError):
                break
            if size < 0 or index + size > length:
                break
            value = buffer[index : index + size]
            index += size
            if depth < 3 and field in (40800, 40801):
                try:
                    _walk_body(bytes(value), depth + 1, out)
                except Exception:
                    pass
        elif wire == 5:
            value = buffer[index : index + 4]
            index += 4
        elif wire == 1:
            value = buffer[index : index + 8]
            index += 8
        else:
            break
        out.append((field, wire, value))
    return out


MARKDOWN_IMAGE = re.compile(r"!\[[^\]\n]{0,200}\]\(\s*[a-zA-Z][a-zA-Z0-9+.\-]*:[^)\s]*\)")
MARKDOWN_LINK = re.compile(r"\[([^\]\n]{0,400})\]\(\s*[a-zA-Z][a-zA-Z0-9+.\-]*:[^)\s]*\)")
MARKDOWN_EMPHASIS = re.compile(r"(\*\*|__|\*|_|~~|`)")
MARKDOWN_RULE = re.compile(r"^\s*[-*_]{3,}\s*$", re.MULTILINE)
MARKDOWN_BULLET = re.compile(r"^\s{0,3}(?:[>#]+|[-*+]\s)\s?", re.MULTILINE)
BLANK_RUN = re.compile(r"\n{3,}")

# 卡片类正文退化成这些词时，用卡片标题（48705）更接近用户实际看到的内容。
THIN_CARD_TEXT = {"闪传", "图片", "文件", "视频", "链接", "查看详情", "详情"}

RICH_CARD_JSON = re.compile(r"[?&]json=([^&\s)>\]]+)")
RICH_TEXT_KEYS = ("text", "title", "content", "fileName", "filename", "name", "desc", "summary")


def _rich_card_text(source: str) -> str:
    """Pull readable words out of ``mqqapi://markdown/node?...json=`` cards."""
    import json
    import urllib.parse

    found: list[str] = []

    def collect(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key in RICH_TEXT_KEYS and isinstance(value, str):
                    word = value.strip()
                    if word and word not in found:
                        found.append(word)
                else:
                    collect(value)
        elif isinstance(node, list):
            for value in node:
                collect(value)

    for raw in RICH_CARD_JSON.findall(source):
        try:
            payload = json.loads(urllib.parse.unquote(raw))
        except (ValueError, TypeError):
            continue
        collect(payload)
        if found:
            break
    return " ".join(found[:4])[:200]


def markdown_to_text(source: str, title: str = "") -> str:
    """Turn a QQ rich-message markdown card into readable plain text.

    QQ stores these cards as markdown whose links point back at ``mqqapi://``
    rich-ui nodes, so the visible words are the link labels, not the targets.
    """
    raw = source
    text = source.replace("\\n", "\n").replace("\\/", "/")
    text = MARKDOWN_IMAGE.sub("[图片]", text)
    text = MARKDOWN_LINK.sub(lambda m: m.group(1), text)
    text = MARKDOWN_RULE.sub("", text)
    text = MARKDOWN_BULLET.sub("", text)
    text = MARKDOWN_EMPHASIS.sub("", text)
    text = BLANK_RUN.sub("\n\n", text)
    lines = [line.strip() for line in text.splitlines()]
    text = "\n".join(line for line in lines if line).strip()
    thin = not text or text in THIN_CARD_TEXT or len(text) <= 4
    if thin and title:
        return title
    if thin:
        rich = _rich_card_text(raw)
        if rich:
            return rich
    return text or title


def decode_body(blob: Any) -> tuple[int | None, str]:
    """Return (content_type, inline_text) from a 40800 protobuf blob."""
    if not isinstance(blob, (bytes, bytearray, memoryview)) or not blob:
        return None, ""
    try:
        fields = _walk_body(bytes(blob))
    except Exception:
        return None, ""
    content_type: int | None = None
    text = ""
    markdown = ""
    title = ""
    for field, wire, value in fields:
        if field == 45002 and wire == 0:
            content_type = int(value)
        elif field == 45101 and wire == 2 and isinstance(value, bytes) and not text:
            candidate = value.decode("utf-8", "replace").strip()
            if candidate:
                text = candidate
        elif field == 48701 and wire == 2 and isinstance(value, bytes) and not markdown:
            markdown = value.decode("utf-8", "replace")
        elif field == 48705 and wire == 2 and isinstance(value, bytes) and not title:
            title = value.decode("utf-8", "replace").strip()
    if markdown:
        card = markdown_to_text(markdown, title)
        if card:
            text = card
    elif not text and title:
        text = title
    return content_type, text


def _is_placeholder(text: str) -> bool:
    return text.strip().lower() in FTS_PLACEHOLDERS


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).decode("utf-8", "replace")
    return str(value)


def _rows(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> Iterator[tuple]:
    try:
        yield from conn.execute(sql, params)
    except sqlite3.Error:
        return


def _load_texts(path: Path | None, table: str) -> dict[str, str]:
    if path is None or not path.is_file():
        return {}
    try:
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    except sqlite3.Error:
        return {}
    texts: dict[str, str] = {}
    try:
        for msg_id, body in _rows(conn, f'SELECT "40001", "41701" FROM "{table}"'):
            key = _text(msg_id)
            value = _text(body).strip()
            if key and value and key not in texts:
                texts[key] = value
    finally:
        conn.close()
    return texts


def _load_profile(path: Path | None, account_id: str) -> tuple[dict[str, str], dict[str, str], str | None]:
    """Return (uid→nick, uin→nick, self_uid)."""
    uid_nick: dict[str, str] = {}
    uin_nick: dict[str, str] = {}
    self_uid: str | None = None
    if path is None or not path.is_file():
        return uid_nick, uin_nick, self_uid
    try:
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    except sqlite3.Error:
        return uid_nick, uin_nick, self_uid
    try:
        for uid, uin, nick in _rows(
            conn, 'SELECT "1000", "1002", "20002" FROM profile_info_v6'
        ):
            uid_text, uin_text, nick_text = _text(uid), _text(uin), _text(nick)
            if uid_text and nick_text and uid_text not in uid_nick:
                uid_nick[uid_text] = nick_text
            if uin_text and nick_text and uin_text not in uin_nick:
                uin_nick[uin_text] = nick_text
            if uid_text and uin_text == str(account_id):
                self_uid = uid_text
    finally:
        conn.close()
    return uid_nick, uin_nick, self_uid


def _load_groups(path: Path | None) -> tuple[dict[str, str], dict[tuple[str, str], str]]:
    """Return (group uin → name, (group uin, member uid) → display name)."""
    names: dict[str, str] = {}
    members: dict[tuple[str, str], str] = {}
    if path is None or not path.is_file():
        return names, members
    try:
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    except sqlite3.Error:
        return names, members
    try:
        for table in ("group_detail_info_ver1", "group_list"):
            for group_id, name in _rows(conn, f'SELECT "60001", "60007" FROM "{table}"'):
                gid, title = _text(group_id), _text(name).strip()
                if gid and title and gid not in names:
                    names[gid] = title
        for gid, uid, card, nick in _rows(
            conn, 'SELECT "60001", "1000", "64003", "20002" FROM group_member3'
        ):
            key = (_text(gid), _text(uid))
            label = _text(card).strip() or _text(nick).strip()
            if key[0] and key[1] and label:
                members[key] = label
    finally:
        conn.close()
    return names, members


def _for_import(archive: str, account_id: str, items: list[dict[str, Any]]) -> tuple[int, int]:
    if not items:
        return 0, 0
    result = archive_ingest(archive, "qq", account_id, items)
    return result["inserted"], result["updated"]


def import_qq(
    archive: str,
    account_id: str,
    plain_dir: str | Path,
    limit: int | None = None,
) -> dict[str, Any]:
    """Import decrypted QQ NT databases found in ``plain_dir``.

    Expected file names in ``plain_dir``: ``nt_msg.db`` plus optional
    ``buddy_msg_fts.db``, ``group_msg_fts.db``, ``profile_info.db``,
    ``group_info.db`` (the last two may live behind ``profile/``/``group/``
    subfolders as well).
    """
    base = Path(plain_dir)

    def find(name: str) -> Path | None:
        for candidate in (base / name, base / Path(name).name):
            if candidate.is_file():
                return candidate
        for candidate in base.rglob(name):
            if candidate.is_file():
                return candidate
        return None

    msg_db = find("nt_msg.db")
    if msg_db is None:
        from sqlcipher_export import SidecarError

        raise SidecarError("没有找到 QQ 的消息数据库（nt_msg.db）。")

    self_uin = str(account_id)
    uid_nick, uin_nick, self_uid = _load_profile(find("profile_info.db"), account_id)
    group_names, group_members = _load_groups(find("group_info.db"))
    buddy_texts = _load_texts(find("buddy_msg_fts.db"), "buddy_msg_fts")
    group_texts = _load_texts(find("group_msg_fts.db"), "group_msg_fts")

    conn = sqlite3.connect(msg_db.resolve().as_uri() + "?mode=ro", uri=True)
    inserted = 0
    updated = 0
    skipped = 0
    conversations: set[str] = set()
    try:
        for table, is_group in (("c2c_msg_table", False), ("group_msg_table", True)):
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()
            if not exists:
                continue
            columns = {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}
            select_cols = [
                '"40001"',
                '"40020"' if "40020" in columns else "''",
                '"40021"' if "40021" in columns else "''",
                '"40030"' if "40030" in columns else "''",
                '"40033"' if "40033" in columns else "''",
                '"40050"' if "40050" in columns else "0",
                '"40800"' if "40800" in columns else "NULL",
            ]
            total = conn.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
            if limit:
                total = min(total, int(limit))
            sql = f'SELECT {", ".join(select_cols)} FROM "{table}" ORDER BY rowid'
            if limit:
                sql += f" LIMIT {int(limit)}"
            cursor = conn.execute(sql)
            texts = group_texts if is_group else buddy_texts
            pending: list[dict[str, Any]] = []
            processed = 0
            label = "群聊" if is_group else "私聊"

            def flush() -> None:
                nonlocal inserted, updated, pending
                if not pending:
                    return
                added, changed = _for_import(archive, account_id, pending)
                inserted += added
                updated += changed
                pending = []

            while True:
                rows = cursor.fetchmany(BATCH_SIZE)
                if not rows:
                    break
                for msg_id, sender_uid, peer, peer_uin, sender_uin, sent_at, blob in rows:
                    processed += 1
                    message_id = _text(msg_id)
                    try:
                        timestamp = int(sent_at or 0)
                    except (TypeError, ValueError):
                        timestamp = 0
                    if not message_id or timestamp <= 0:
                        skipped += 1
                        continue
                    text = texts.get(message_id, "")
                    content_type, inline = decode_body(blob)
                    if inline and (not text or _is_placeholder(text)):
                        text = inline
                    if content_type is None:
                        content_type = 1 if text else 0
                    kind, placeholder = CONTENT_KINDS.get(content_type, ("other", "[其他消息]"))
                    if kind == "text":
                        kind = "text"
                        body = text or "[文字消息]"
                    else:
                        body = placeholder
                    sender_uid_text = _text(sender_uid)
                    sender_uin_text = _text(sender_uin)
                    outgoing = bool(
                        (sender_uin_text and sender_uin_text == self_uin)
                        or (self_uid and sender_uid_text == self_uid)
                    )
                    if is_group:
                        group_id = _text(peer) or _text(peer_uin)
                        conversation = f"group:{group_id}"
                        title = group_names.get(group_id) or f"群聊 {group_id}"
                        if outgoing:
                            sender_name = "我"
                            sender_key = self_uid or self_uin
                        else:
                            sender_name = (
                                group_members.get((group_id, sender_uid_text))
                                or uid_nick.get(sender_uid_text)
                                or uin_nick.get(sender_uin_text)
                                or sender_uin_text
                                or sender_uid_text
                                or "群成员"
                            )
                            sender_key = sender_uid_text or sender_uin_text
                    else:
                        peer_uid = _text(peer) or _text(sender_uid)
                        peer_uin_text = _text(peer_uin)
                        conversation = f"c2c:{peer_uid or peer_uin_text}"
                        title = (
                            uid_nick.get(peer_uid)
                            or uin_nick.get(peer_uin_text)
                            or peer_uin_text
                            or peer_uid
                            or "QQ 好友"
                        )
                        if outgoing:
                            sender_name = "我"
                            sender_key = self_uid or self_uin
                        else:
                            sender_name = title
                            sender_key = (
                                sender_uid_text
                                or sender_uin_text
                                or peer_uid
                                or peer_uin_text
                            )
                    conversations.add(conversation)
                    pending.append(
                        {
                            "conversationExternalId": conversation,
                            "conversationTitle": title,
                            "externalId": message_id,
                            "senderName": sender_name,
                            "senderKey": sender_key,
                            "sentAt": timestamp * 1000,
                            "kind": kind,
                            "body": body,
                            "rawPayload": {
                                "msgId": message_id,
                                "type": content_type,
                                "senderUid": sender_uid_text,
                                "senderUin": sender_uin_text,
                                "peer": _text(peer),
                            },
                        }
                    )
                    if len(pending) >= BATCH_SIZE:
                        flush()
                progress.emit(
                    "project",
                    f"正在整理 QQ {label}消息 {processed}/{total}",
                    processed,
                    total,
                )
            flush()
    finally:
        conn.close()

    warnings: list[str] = []
    if skipped:
        warnings.append(f"有 {skipped} 条 QQ 消息缺少有效时间，已跳过。")
    return {
        "ok": True,
        "conversations": len(conversations),
        "messages": inserted + updated,
        "inserted": inserted,
        "updated": updated,
        "skipped": skipped,
        "warnings": warnings,
    }
