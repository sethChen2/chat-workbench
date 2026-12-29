"""Export archived conversations as human-readable files.

Unlike ``export_tables`` (which dumps raw database tables), this writes what a
person actually wants to open: a readable HTML page, a spreadsheet, a text
transcript and so on, filtered by conversation and by time range.
"""

from __future__ import annotations

import base64
import csv
import json
import re
import sqlite3
from datetime import datetime
from html import escape
from pathlib import Path
from typing import Any, Iterable

from sqlcipher_export import SidecarError

FORMATS = {"html", "csv", "json", "jsonl", "txt", "markdown"}

FORMAT_SUFFIX = {
    "html": "html",
    "csv": "csv",
    "json": "json",
    "jsonl": "jsonl",
    "txt": "txt",
    "markdown": "md",
}

KIND_LABEL = {
    "text": "文字",
    "image": "图片",
    "voice": "语音",
    "video": "视频",
    "emoji": "表情",
    "file": "文件",
    "link": "链接",
    "system": "系统消息",
    "other": "消息",
}

# The renderer offers exactly these checkboxes, so an unknown kind is ignored
# instead of silently dropping nothing / everything.
KNOWN_KINDS = tuple(KIND_LABEL)

SOURCE_LABEL = {"wechat": "微信", "qq": "QQ"}

_INVALID = re.compile(r'[\\/:*?"<>|\r\n\t]+')


def _safe_name(title: str, fallback: str) -> str:
    cleaned = _INVALID.sub("_", (title or "").strip()).strip(" ._")
    if not cleaned:
        cleaned = fallback
    return cleaned[:48]


def _unique_path(directory: Path, stem: str, suffix: str) -> Path:
    candidate = directory / f"{stem}.{suffix}"
    index = 1
    while candidate.exists():
        candidate = directory / f"{stem} ({index}).{suffix}"
        index += 1
    return candidate


# Windows still enforces a 260-character path limit for programs without a long
# path manifest, and the sidecar is one of them. A long group name plus a deep
# export folder therefore has to be shortened here, not reported as a raw
# "文件名或扩展名太长".
MAX_EXPORT_PATH = 236


def _fit_stem(directory: Path, base: str, stamp: str, suffix: str) -> str:
    """Shorten the name part so `directory\\<stem>.<suffix>` still fits."""
    budget = MAX_EXPORT_PATH - len(str(directory)) - len(suffix) - len(stamp) - 8
    if 12 <= budget < len(base):
        base = base[:budget].rstrip(" ._-")
    return f"{base}-{stamp}" if base else stamp


START_LABEL = re.compile(r"^\[[^\]]{1,8}\]\s*")


def _without_kind_prefix(body: str, kind: str) -> str:
    """The HTML export already shows the kind as a chip: drop the duplicated tag."""
    label = KIND_LABEL.get(kind)
    if label and body.startswith(f"[{label}]"):
        return body[len(label) + 2 :].strip()
    return body


def _body_with_label(body: str, kind: str) -> str:
    """Plain-text formats keep a leading tag, but never two of them."""
    if kind == "text" or START_LABEL.match(body):
        return body
    label = KIND_LABEL.get(kind, kind)
    return f"[{label}] {body}"


def _iso(milliseconds: int) -> str:
    return datetime.fromtimestamp(milliseconds / 1000).strftime("%Y-%m-%d %H:%M:%S")


def _short(milliseconds: int) -> str:
    return datetime.fromtimestamp(milliseconds / 1000).strftime("%m-%d %H:%M")


def _open(path: Path) -> sqlite3.Connection:
    if not path.exists():
        raise SidecarError("找不到聊天归档文件，请先做一次一键备份。")
    # as_uri() percent-encodes `#`, `?` and `%`; a raw f-string would cut the
    # filename at the first `#` in a user's profile name.
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    return connection


def _avatar_key(source: str, external_id: str) -> str:
    external = external_id or ""
    if source == "qq":
        if external.startswith("c2c:"):
            return external[4:]
        if external.startswith("group:"):
            return "g:" + external[6:]
    return external


def _avatar_lookup(
    connection: sqlite3.Connection, source: str, account_id: str, keys: list[str]
) -> dict[str, str]:
    wanted = list(dict.fromkeys(key for key in keys if key))[:900]
    if not wanted:
        return {}
    found: dict[str, str] = {}
    try:
        for start in range(0, len(wanted), 300):
            chunk = wanted[start : start + 300]
            sql = (
                "SELECT who, mime, blob FROM avatars WHERE source = ? AND account_id = ? "
                "AND who IN (" + ",".join("?" for _ in chunk) + ")"
            )
            for row in connection.execute(sql, [source, account_id, *chunk]):
                encoded = base64.b64encode(bytes(row["blob"])).decode("ascii")
                found[row["who"]] = f"data:{row['mime']};base64,{encoded}"
    except sqlite3.Error:
        return {}
    return found


def _load(
    archive: Path,
    conversation_ids: Iterable[int] | None,
    since: int | None,
    until: int | None,
    source: str | None = None,
    account_id: str | None = None,
    kinds: list[str] | None = None,
) -> list[dict[str, Any]]:
    connection = _open(archive)
    try:
        clauses: list[str] = []
        params: list[Any] = []
        ids = list(conversation_ids or [])
        if ids:
            clauses.append("id IN (" + ",".join("?" for _ in ids) + ")")
            params.extend(ids)
        # Even with explicit ids, keep the client/account scope: it stops a stale
        # selection from exporting another module's chat after a switch.
        if source:
            clauses.append("source = ?")
            params.append(source)
        if account_id:
            clauses.append("account_id = ?")
            params.append(account_id)
        sql = "SELECT id, source, account_id, external_id, title FROM conversations"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY last_message_at DESC, id DESC"
        conversations = connection.execute(sql, params).fetchall()

        output: list[dict[str, Any]] = []
        for conversation in conversations:
            conditions = ["conversation_id = ?"]
            message_params: list[Any] = [conversation["id"]]
            if since is not None:
                conditions.append("sent_at >= ?")
                message_params.append(int(since))
            if until is not None:
                conditions.append("sent_at <= ?")
                message_params.append(int(until))
            if kinds:
                conditions.append("kind IN (" + ",".join("?" for _ in kinds) + ")")
                message_params.extend(kinds)
            rows = connection.execute(
                f"""SELECT sender_name, sender_key, sent_at, kind, body FROM messages
                    WHERE {' AND '.join(conditions)}
                    ORDER BY sent_at ASC, id ASC""",
                message_params,
            ).fetchall()
            if not rows:
                continue
            cover_key = _avatar_key(conversation["source"], conversation["external_id"])
            messages = [
                {
                    "sender": row["sender_name"] or "未知",
                    "senderKey": row["sender_key"] or "",
                    "sentAt": int(row["sent_at"]),
                    "kind": row["kind"] or "text",
                    "body": row["body"] or "",
                }
                for row in rows
            ]
            member_keys: list[str] = []
            external = str(conversation["external_id"] or "")
            is_group = (
                (conversation["source"] == "qq" and external.startswith("group:"))
                or (conversation["source"] == "wechat" and external.endswith("@chatroom"))
            )
            if is_group:
                counts: dict[str, int] = {}
                for item in messages:
                    key = item["senderKey"]
                    if key:
                        counts[key] = counts.get(key, 0) + 1
                member_keys = [
                    key
                    for key, _count in sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))[:4]
                ]
            wanted = [cover_key] + member_keys + [item["senderKey"] for item in messages]
            avatars = _avatar_lookup(
                connection, conversation["source"], conversation["account_id"], wanted
            )
            output.append(
                {
                    "id": conversation["id"],
                    "source": conversation["source"],
                    "title": conversation["title"] or "未命名聊天",
                    "avatarKey": cover_key,
                    "memberKeys": member_keys,
                    "avatars": avatars,
                    "messages": messages,
                }
            )
        return output
    finally:
        connection.close()


def _write_html(path: Path, conversation: dict[str, Any]) -> None:
    title = escape(conversation["title"])
    source = escape(SOURCE_LABEL.get(conversation["source"], conversation["source"]))
    count = len(conversation["messages"])
    avatars = conversation.get("avatars") or {}
    # Each avatar is declared once in a style rule; messages then only carry a
    # short class name, so a 5000-message group export stays a few megabytes
    # instead of repeating the same base64 image thousands of times.
    styles: list[str] = []
    avatar_class: dict[str, str] = {}

    def avatar_declare(key: str) -> str:
        src = avatars.get(key) if key else None
        if not src:
            return ""
        name_class = avatar_class.get(key)
        if name_class is None:
            name_class = f"av-{len(avatar_class)}"
            avatar_class[key] = name_class
            styles.append(f'.{name_class}{{background-image:url("{src}")}}')
        return name_class

    def avatar_span(key: str) -> str:
        name_class = avatar_declare(key)
        return f'<span class="ava {name_class}"></span>' if name_class else ""

    def cover_html() -> str:
        own = avatar_declare(conversation.get("avatarKey") or "")
        if own:
            return f'<span class="ava big {own}"></span>'
        # No cached group avatar: assemble a member mosaic so every group still
        # has a recognisable icon in the exported page.
        members = [
            avatar_declare(key) for key in (conversation.get("memberKeys") or [])
        ]
        members = [name for name in members if name][:4]
        if not members:
            return ""
        cols = 3 if len(members) == 3 else 2 if len(members) >= 2 else 1
        cells = "".join(f'<span class="{name}"></span>' for name in members)
        return (
            f'<span class="ava big mosaic" style="grid-template-columns:repeat({cols},1fr)">'
            f"{cells}</span>"
        )

    parts = [
        "<!doctype html>",
        '<html lang="zh-CN"><head><meta charset="utf-8">',
        f"<title>{title} · 聊天记录</title>",
        "<style>",
        ":root{color-scheme:light}",
        "body{margin:0;background:#f5f7f5;color:#1d2a24;font-family:'Microsoft YaHei UI','Microsoft YaHei','PingFang SC',sans-serif;font-size:14px;line-height:1.7}",
        ".page{max-width:860px;margin:0 auto;padding:32px 24px 64px}",
        "header{display:flex;align-items:center;gap:14px;padding:22px 24px;border-radius:14px;background:linear-gradient(160deg,#e8f3ec,#dcece3);border:1px solid #cfe3d7}",
        "h1{margin:0 0 6px;font-size:22px}",
        ".meta{color:#5d7168;font-size:12px}",
        ".day{margin:26px 0 12px;text-align:center;color:#7b8e84;font-size:12px}",
        ".day span{padding:3px 12px;border-radius:999px;background:#e6eee9}",
        ".ava{display:block;flex:none;width:28px;height:28px;margin-top:2px;border-radius:9px;border:1px solid #e1ebe5;background:#eef4f0;background-size:cover;background-position:center}",
        "header .ava{width:52px;height:52px;margin:0;border-radius:15px;border-color:#cfe3d7}",
        ".ava.mosaic{display:grid;grid-auto-rows:1fr;gap:1px;padding:0;overflow:hidden;background:#fff;background-image:none}",
        ".ava.mosaic span{display:block;min-height:0;background-size:cover;background-position:center;background-color:#eef4f0}",
        ".msg{margin:0 0 14px;display:flex;gap:9px;align-items:flex-start}",
        ".msg .main{flex:1;min-width:0}",
        ".who{display:flex;align-items:baseline;gap:8px;margin-bottom:4px}",
        ".who strong{font-size:12.5px;color:#2c6a4e}",
        ".who span{font-size:11px;color:#8b9c93}",
        ".body{padding:10px 12px;border-radius:10px;background:#fff;border:1px solid #e2eae5;white-space:pre-wrap;word-break:break-word}",
        ".kind{display:inline-block;margin-right:6px;padding:0 5px;border-radius:4px;background:#eef4f0;color:#628073;font-size:10px}",
        "footer{margin-top:36px;color:#8b9c93;font-size:11px;text-align:center}",
    ]
    cover = cover_html()
    messages_html: list[str] = []
    last_day = ""
    for message in conversation["messages"]:
        day = datetime.fromtimestamp(message["sentAt"] / 1000).strftime("%Y年%m月%d日")
        if day != last_day:
            messages_html.append(f'<div class="day"><span>{day}</span></div>')
            last_day = day
        kind = KIND_LABEL.get(message["kind"], message["kind"])
        kind_tag = "" if message["kind"] == "text" else f'<span class="kind">{escape(kind)}</span>'
        avatar_tag = avatar_span(message.get("senderKey") or "")
        body_text = _without_kind_prefix(message["body"], message["kind"])
        messages_html.append(
            '<div class="msg">'
            f"{avatar_tag}"
            '<div class="main"><div class="who">'
            f"<strong>{escape(message['sender'])}</strong>"
            f"<span>{_short(message['sentAt'])}</span></div>"
            f'<div class="body">{kind_tag}{escape(body_text)}</div></div></div>'
        )
    parts.extend(styles)
    parts.append("</style></head><body><div class=\"page\">")
    parts.append(
        f'<header>{cover}<div><h1>{title}</h1><div class="meta">{source} · 共 {count} 条消息 · 导出于 '
        f"{datetime.now().strftime('%Y-%m-%d %H:%M')}</div></div></header>"
    )
    parts.extend(messages_html)
    parts.append(
        f'<footer>由 Chat Workbench 于 {datetime.now().strftime("%Y-%m-%d %H:%M")} 导出</footer>'
        "</div></body></html>"
    )
    path.write_text("\n".join(parts), encoding="utf-8")


def _write_markdown(path: Path, conversation: dict[str, Any]) -> None:
    title = conversation["title"].replace("\n", " ")
    source = SOURCE_LABEL.get(conversation["source"], conversation["source"])
    lines = [
        f"# {title}",
        "",
        f"> {source} · 共 {len(conversation['messages'])} 条消息",
        "",
    ]
    last_day = ""
    for message in conversation["messages"]:
        day = datetime.fromtimestamp(message["sentAt"] / 1000).strftime("%Y-%m-%d")
        if day != last_day:
            lines.extend([f"## {day}", ""])
            last_day = day
        body = _body_with_label(message["body"].replace("\r", ""), message["kind"])
        lines.extend([f"**{message['sender']}** · {_short(message['sentAt'])}", "", body, ""])
    path.write_text("\n".join(lines), encoding="utf-8")


def _write_txt(path: Path, conversation: dict[str, Any]) -> None:
    source = SOURCE_LABEL.get(conversation["source"], conversation["source"])
    lines = [conversation["title"], f"{source} · 共 {len(conversation['messages'])} 条消息", ""]
    last_day = ""
    for message in conversation["messages"]:
        day = datetime.fromtimestamp(message["sentAt"] / 1000).strftime("%Y-%m-%d")
        if day != last_day:
            lines.extend([f"===== {day} =====", ""])
            last_day = day
        body = _body_with_label(message["body"].replace("\r", ""), message["kind"])
        lines.append(f"[{_iso(message['sentAt'])}] {message['sender']}: {body}")
    path.write_text("\n".join(lines), encoding="utf-8")


def _write_csv(path: Path, conversations: list[dict[str, Any]]) -> int:
    rows = 0
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["聊天", "来源", "发送者", "时间", "类型", "内容"])
        for conversation in conversations:
            source = SOURCE_LABEL.get(conversation["source"], conversation["source"])
            for message in conversation["messages"]:
                body = message["body"]
                if isinstance(body, str) and body.startswith(("=", "+", "-", "@", "\t", "\r", "\n")):
                    body = "'" + body
                writer.writerow(
                    [
                        conversation["title"],
                        source,
                        message["sender"],
                        _iso(message["sentAt"]),
                        KIND_LABEL.get(message["kind"], message["kind"]),
                        body,
                    ]
                )
                rows += 1
    return rows


def _as_json(conversations: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "exportedAt": datetime.now().isoformat(timespec="seconds"),
        "conversations": [
            {
                "title": conversation["title"],
                "source": conversation["source"],
                "messages": [
                    {
                        "sender": message["sender"],
                        "sentAt": message["sentAt"],
                        "time": _iso(message["sentAt"]),
                        "kind": message["kind"],
                        "body": message["body"],
                    }
                    for message in conversation["messages"]
                ],
            }
            for conversation in conversations
        ],
    }


def export_chats(
    archive: str,
    outDir: str,
    format: str = "html",
    conversationIds: list[str] | None = None,
    since: int | None = None,
    until: int | None = None,
    source: str | None = None,
    accountId: str | None = None,
    kinds: list[str] | None = None,
) -> dict[str, Any]:
    """Export selected conversations (optionally time-bounded) for humans.

    ``source``/``accountId`` scope the export. Without them an empty selection
    means "everything in the archive", which used to leak the other client's
    chats into an export started from the QQ module.

    ``kinds`` narrows the content, e.g. ``["text"]`` for a text-only transcript
    or ``["voice", "emoji"]`` to check what media was sent. ``None`` means all.
    """
    fmt = (format or "html").lower()
    if fmt not in FORMATS:
        raise SidecarError(f"不支持的导出格式：{format}")
    try:
        ids = [int(value) for value in (conversationIds or [])]
    except (TypeError, ValueError):
        raise SidecarError("导出范围参数无效。") from None
    selected_kinds = [kind for kind in dict.fromkeys(kinds or []) if kind in KIND_LABEL]
    if kinds is not None and not selected_kinds:
        raise SidecarError("请至少勾选一种要导出的内容。")
    target_dir = Path(outDir)
    target_dir.mkdir(parents=True, exist_ok=True)
    conversations = _load(
        Path(archive), ids or None, since, until, source, accountId, selected_kinds or None
    )
    if not conversations:
        raise SidecarError("这个范围里没有可以导出的消息，请换一个聊天或时间范围。")
    total = sum(len(item["messages"]) for item in conversations)
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    files: list[dict[str, Any]] = []
    suffix = FORMAT_SUFFIX[fmt]

    if fmt in {"html", "markdown", "txt"}:
        writers = {"html": _write_html, "markdown": _write_markdown, "txt": _write_txt}
        writer = writers[fmt]
        for index, conversation in enumerate(conversations):
            fallback = f"聊天-{conversation['source']}-{conversation['id']}"
            stem = _fit_stem(
                target_dir, _safe_name(conversation["title"], fallback), stamp, suffix
            )
            path = _unique_path(target_dir, stem, suffix)
            writer(path, conversation)
            files.append({"path": str(path), "rows": len(conversation["messages"])})
    elif fmt == "csv":
        path = _unique_path(target_dir, f"聊天记录-{stamp}", suffix)
        rows = _write_csv(path, conversations)
        files.append({"path": str(path), "rows": rows})
    elif fmt == "json":
        path = _unique_path(target_dir, f"聊天记录-{stamp}", suffix)
        path.write_text(json.dumps(_as_json(conversations), ensure_ascii=False, indent=2), encoding="utf-8")
        files.append({"path": str(path), "rows": total})
    else:  # jsonl
        path = _unique_path(target_dir, f"聊天记录-{stamp}", suffix)
        with path.open("w", encoding="utf-8") as stream:
            for conversation in conversations:
                for message in conversation["messages"]:
                    stream.write(
                        json.dumps(
                            {
                                "conversation": conversation["title"],
                                "source": conversation["source"],
                                "sender": message["sender"],
                                "sentAt": message["sentAt"],
                                "time": _iso(message["sentAt"]),
                                "kind": message["kind"],
                                "body": message["body"],
                            },
                            ensure_ascii=False,
                        )
                        + "\n"
                    )
        files.append({"path": str(path), "rows": total})

    return {
        "ok": True,
        "format": fmt,
        "conversations": len(conversations),
        "messages": total,
        "files": files,
    }
