"""Recover avatars the chat clients already cached on this computer.

Nothing here goes online: QQ keeps plain JPEG/GIF/PNG caches under
``nt_data/avatar`` and WeChat keeps the original image bytes in a small
SQLCipher database ``db_storage/head_image/head_image.db``. Both are mapped back
to the conversation/sender identities already stored in the archive, so the
list, the reading pane and exported HTML can show the real pictures.

QQ NT cache names are a triple MD5 of the NT uid (not the QQ number)::

    hash = md5(md5(md5(uid) + uid) + uid)

The file lives at ``avatar/user/<hash[:2]>/s_<hash>`` (small) or ``b_<hash>``
(large); group avatars use the group number instead of the uid. WeChat rows are
``head_image(username, md5, image_buffer, update_time)`` where ``username`` is
the wxid or ``xxx@chatroom`` key used by messages and conversations.
"""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path
from typing import Any


def _md5(text: str) -> str:
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def qq_avatar_hash(identity: str) -> str:
    """The triple MD5 QQ NT uses for its local avatar cache file names."""
    return _md5(_md5(_md5(identity) + identity) + identity)


def sniff_mime(blob: bytes) -> str:
    if blob.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if blob.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if blob[:4] == b"RIFF" and blob[8:12] == b"WEBP":
        return "image/webp"
    return "image/jpeg"


def _qq_cache_file(root: Path, scope: str, identity: str) -> Path | None:
    digest = qq_avatar_hash(identity)
    directory = root / scope / digest[:2]
    # s_ is the small chat avatar (a few KB, quick to load); b_ is the large
    # one. Prefer the small file, fall back to the large one when it is absent.
    for prefix in ("s_", "b_"):
        candidate = directory / f"{prefix}{digest}"
        if candidate.is_file():
            return candidate
    return None


def _read_bytes(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError:
        return b""


def collect_qq_avatars(nt_qq_dir: Path, plain_dir: Path) -> list[dict[str, Any]]:
    """Return ``[{who, mime, blob}]`` entries from QQ's local avatar cache.

    User avatars are stored under both the NT uid and the QQ number so a
    conversation keyed by either identity still finds the picture.
    """
    avatar_root = Path(nt_qq_dir) / "nt_data" / "avatar"
    if not avatar_root.is_dir():
        return []
    entries: list[dict[str, Any]] = []

    profile = Path(plain_dir) / "profile_info.db"
    if profile.is_file():
        try:
            conn = sqlite3.connect(profile.resolve().as_uri() + "?mode=ro", uri=True)
        except sqlite3.Error:
            conn = None
        if conn is not None:
            try:
                columns = {
                    row[1] for row in conn.execute('PRAGMA table_info("profile_info_v6")')
                }
                if {"1000", "1002"} <= columns:
                    rows = [
                        (str(uid or "").strip(), str(uin or "").strip())
                        for uid, uin in conn.execute('SELECT "1000", "1002" FROM profile_info_v6')
                    ]
                    # The same QQ number can have more than one NT uid row (old
                    # and new device identities); the cached avatar may only sit
                    # under one of them, so share it across that QQ number.
                    by_uin: dict[str, list[str]] = {}
                    for uid_text, uin_text in rows:
                        if uid_text:
                            by_uin.setdefault(uin_text, []).append(uid_text)
                    own: dict[str, tuple[str, bytes]] = {}
                    for uid_text, _uin in dict.fromkeys(rows):
                        if not uid_text or uid_text in own:
                            continue
                        path = _qq_cache_file(avatar_root, "user", uid_text)
                        if path is None:
                            continue
                        blob = _read_bytes(path)
                        if blob:
                            own[uid_text] = (sniff_mime(blob), blob)
                    resolved: dict[str, tuple[str, bytes]] = dict(own)
                    for uid_text, uin_text in rows:
                        if not uid_text or not uin_text:
                            continue
                        siblings = by_uin.get(uin_text, [])
                        source = own.get(uid_text) or next(
                            (own[sibling] for sibling in siblings if sibling in own), None
                        )
                        if source is None:
                            continue
                        for name in (uid_text, uin_text, *siblings):
                            if name and name not in resolved:
                                resolved[name] = source
                    for name, (mime, blob) in resolved.items():
                        entries.append({"who": name, "mime": mime, "blob": blob})
            except sqlite3.Error:
                pass
            finally:
                conn.close()

    group = Path(plain_dir) / "group_info.db"
    if group.is_file():
        try:
            conn = sqlite3.connect(group.resolve().as_uri() + "?mode=ro", uri=True)
        except sqlite3.Error:
            conn = None
        if conn is not None:
            try:
                for (group_id,) in conn.execute('SELECT "60001" FROM group_avatar'):
                    text = str(group_id or "").strip()
                    if not text:
                        continue
                    path = _qq_cache_file(avatar_root, "group", text)
                    if path is None:
                        continue
                    blob = _read_bytes(path)
                    if blob:
                        entries.append(
                            {"who": f"g:{text}", "mime": sniff_mime(blob), "blob": blob}
                        )
            except sqlite3.Error:
                pass
            finally:
                conn.close()
    return entries


def collect_wechat_avatars(plain_dir: Path) -> list[dict[str, Any]]:
    """Return ``[{who, mime, blob}]`` entries from decrypted ``head_image.db``."""
    database = Path(plain_dir) / "head_image.db"
    if not database.is_file():
        return []
    try:
        conn = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
    except sqlite3.Error:
        return []
    entries: list[dict[str, Any]] = []
    try:
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if "head_image" not in tables:
            return []
        columns = {row[1] for row in conn.execute('PRAGMA table_info("head_image")')}
        if not {"username", "image_buffer"} <= columns:
            return []
        seen: set[str] = set()
        for username, blob in conn.execute(
            'SELECT "username", "image_buffer" FROM "head_image"'
        ):
            who = str(username or "").strip()
            if not who or who in seen or blob is None:
                continue
            data = bytes(blob)
            if not data:
                continue
            seen.add(who)
            entries.append({"who": who, "mime": sniff_mime(data), "blob": data})
    except sqlite3.Error:
        pass
    finally:
        conn.close()
    return entries
