"""One-click backup: find → unlock → decrypt → organize, without user jargon.

The renderer only passes the source, account and database directory; every
technical choice (which files hold messages, where keys live, how tables map to
the archive) is made here. Progress messages are written for ordinary users.
"""

from __future__ import annotations

import re
import shutil
import time
from pathlib import Path
from typing import Any

import progress
from archive import archive_ingest, archive_put_avatars
from avatars import collect_qq_avatars, collect_wechat_avatars
from keyrecover import recover_keys_for_dbs
from qqimport import import_qq
from sqlcipher_export import SidecarError, decrypt_database
from wechatimport import import_wechat


def _safe_name(text: str) -> str:
    return re.sub(r"[^0-9A-Za-z_.-]", "_", text)[:64] or "account"


_CACHE_DIR_PATTERN = re.compile(r"^(wechat|qq)-")


def _free_bytes(path: Path) -> int | None:
    """Free space on the volume that has to hold the temporary copies."""
    candidate = path
    while not candidate.exists():
        parent = candidate.parent
        if parent == candidate:
            return None
        candidate = parent
    try:
        return shutil.disk_usage(candidate).free
    except OSError:
        return None


def _cleanup_cache(cache_root: Path) -> None:
    """Drop work directories left behind by a crashed or killed import.

    They hold plaintext copies of the chat databases, so they must not survive a
    crash — and they occupy exactly the space the next import needs.
    """
    try:
        entries = list(cache_root.iterdir())
    except OSError:
        return
    for entry in entries:
        if entry.is_dir() and _CACHE_DIR_PATTERN.match(entry.name):
            shutil.rmtree(entry, ignore_errors=True)


def _total_size(paths: list[Path]) -> int:
    total = 0
    for path in paths:
        try:
            total += path.stat().st_size
        except OSError:
            # A file the client is rotating right now simply does not count.
            continue
    return total


def _gb(size: int) -> str:
    return f"{size / (1024 ** 3):.1f} GB"


def _same_file_bytes(a: Path, b: Path) -> bool:
    """Stream-compare two files without loading them into memory."""
    if a.stat().st_size != b.stat().st_size:
        return False
    with a.open("rb") as fa, b.open("rb") as fb:
        while True:
            ca = fa.read(4 * 1024 * 1024)
            cb = fb.read(4 * 1024 * 1024)
            if ca != cb:
                return False
            if not ca:
                return True


def _snapshot(source: Path, directory: Path, with_wal: bool = True) -> tuple[Path, bool]:
    """Copy a database and its write-ahead log so reading never disturbs the client.

    The ``-shm`` index belongs to the live client process: copying it can point
    SQLite at frames that are not in the copied WAL, so it is never carried over.

    Returns ``(path, consistent)``. ``consistent`` is False when the source kept
    changing while we copied (the client checkpointed mid-copy): the main copy is
    compared byte-for-byte against the source after the WAL copy, and any write
    during the window is caught. A torn WAL *tail* is harmless in comparison —
    recovery simply replays the checksum-valid prefix — so only the main file is
    re-verified. The flag is informational: a client that checkpoints every few
    milliseconds makes every copy differ from the source while still being
    readable, so callers must verify the copy by exporting it instead of
    rejecting it up front.
    """
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / source.name
    shutil.copyfile(source, target)
    wal = source.with_name(source.name + "-wal")
    dest_wal = target.with_name(target.name + "-wal")
    if with_wal and wal.is_file():
        shutil.copyfile(wal, dest_wal)
    else:
        dest_wal.unlink(missing_ok=True)
    target.with_name(target.name + "-shm").unlink(missing_ok=True)
    consistent = _same_file_bytes(target, source)
    if not consistent:
        dest_wal.unlink(missing_ok=True)
    return target, consistent


def _friendly_data_error(error: Exception) -> str:
    text = str(error).lower()
    if "malformed" in text or "corrupt" in text:
        return "聊天数据快照不完整"
    if "not a database" in text or "hmac" in text or "encrypted" in text or "密钥" in text:
        return "数据文件暂时无法解锁"
    return str(error)


def _decrypt_with_retry(
    entry: dict[str, Any],
    snap_dir: Path,
    plain_dir: Path,
    raw_key: str,
    source: str,
    attempts: tuple[bool, ...],
) -> tuple[SidecarError | None, bool, bool]:
    """Decrypt one database from fresh snapshots until one reads out cleanly.

    QQ keeps writing while we copy, so a copy can mix pages from before and
    after a checkpoint. Whether it did cannot be decided by comparing bytes:
    a client that checkpoints every few milliseconds makes *every* copy differ
    from the source while the copy itself is still perfectly readable, so that
    check must never veto an attempt. The snapshot is therefore verified the
    only way that matters — by exporting it — and a failed export simply gets
    a fresh copy. The last attempts drop the WAL and read the main file alone,
    which is always a valid database and only misses the newest messages.

    Returns ``(error, used_wal, saw_stable_copy)``. ``saw_stable_copy`` tells
    the caller whether any copy was byte-identical to the source, which decides
    between "the client is busy writing" and "this file looks damaged".
    """
    path = entry["path"]
    target = plain_dir / path.name
    last_error: SidecarError | None = None
    saw_stable_copy = False
    unstable_before = False
    for index, with_wal in enumerate(attempts):
        if index and unstable_before:
            # Give an actively writing client a moment to finish its checkpoint.
            time.sleep(min(1.5 * index, 6.0))
        target.unlink(missing_ok=True)
        try:
            snapshot, stable = _snapshot(path, snap_dir, with_wal=with_wal)
        except OSError as exc:
            last_error = SidecarError(f"复制数据文件失败: {exc}")
            unstable_before = True
            continue
        saw_stable_copy = saw_stable_copy or stable
        unstable_before = not stable
        try:
            decrypt_database(str(snapshot), str(target), raw_key=raw_key, source=source)
            return None, with_wal, saw_stable_copy
        except SidecarError as exc:
            last_error = exc
        except Exception as exc:  # noqa: BLE001 - surface as a readable error below
            last_error = SidecarError(f"整理数据失败: {exc}")
    target.unlink(missing_ok=True)
    return last_error, False, saw_stable_copy


def _plan_qq(database_dir: Path) -> list[dict[str, Any]]:
    """QQ NT files: required message DB plus optional text/profile helpers."""
    return [
        {"role": "messages", "path": database_dir / "nt_msg.db", "required": True},
        {"role": "buddy_text", "path": database_dir / "buddy_msg_fts.db", "required": False},
        {"role": "group_text", "path": database_dir / "group_msg_fts.db", "required": False},
        {"role": "profile", "path": database_dir / "profile_info.db", "required": False},
        {"role": "group_info", "path": database_dir / "group_info.db", "required": False},
    ]


def _plan_wechat(database_dir: Path) -> list[dict[str, Any]]:
    """WeChat 4.x files: message shards plus contact/session metadata."""
    plan: list[dict[str, Any]] = []
    message_dir = database_dir / "message"
    shards: list[tuple[int, Path]] = []
    if message_dir.is_dir():
        for path in message_dir.glob("message_*.db"):
            suffix = path.stem.rsplit("_", 1)[-1]
            if suffix.isdigit():
                shards.append((int(suffix), path))
    shards.sort()
    for _index, path in shards:
        plan.append({"role": "messages", "path": path, "required": False})
    if not shards:
        raise SidecarError("没有找到微信的聊天记录文件，请确认选择的是当前微信账号的数据文件夹。")
    plan.append({"role": "contact", "path": database_dir / "contact" / "contact.db", "required": False})
    plan.append({"role": "session", "path": database_dir / "session" / "session.db", "required": False})
    plan.append(
        {"role": "avatar", "path": database_dir / "head_image" / "head_image.db", "required": False}
    )
    return plan


def auto_import(
    archive: str,
    source: str,
    accountId: str,
    databaseDir: str,
    cacheDir: str,
) -> dict[str, Any]:
    """Back up all text messages of one account into the unified archive."""
    if source not in {"qq", "wechat"}:
        raise SidecarError("未知的数据类型。")
    started = time.time()
    base = Path(databaseDir)
    if not base.is_dir():
        raise SidecarError("找不到聊天记录文件夹，请确认软件仍能自动识别账号，或在高级选项中重新选择。")

    plan = _plan_qq(base) if source == "qq" else _plan_wechat(base)
    existing = [entry for entry in plan if entry["path"].is_file()]
    client = "QQ" if source == "qq" else "微信"
    if source == "qq" and not any(entry["role"] == "messages" for entry in existing):
        raise SidecarError("没有找到 QQ 的消息数据（nt_msg.db），请确认 QQ 已登录过这个账号。")

    # 0) Temporary space. The work directory ends up holding a snapshot of every
    # database *and* its decrypted copy, so the peak is roughly twice the source
    # size — and the cache lives under %APPDATA%, which on a small system drive
    # a multi-gigabyte WeChat folder overflows. Say so before copying, instead of
    # dying halfway with a raw OSError.
    cache_root = Path(cacheDir)
    _cleanup_cache(cache_root)
    needed = int(_total_size([entry["path"] for entry in existing]) * 2.1) + 128 * 1024 * 1024
    free = _free_bytes(cache_root)
    if free is not None and free < needed:
        raise SidecarError(
            f"这台电脑的可用空间不够：整理{client}聊天记录大约需要 {_gb(needed)} 临时空间，"
            f"软件所在的磁盘只剩 {_gb(free)}。请先清理一些文件，然后再点一次“一键备份”。"
        )

    # 1) Locate keys. One memory scan covers every database of the account.
    progress.emit("key", f"正在自动读取{client}的钥匙（只读，不需要你输入任何内容）…")
    outcome = recover_keys_for_dbs([str(entry["path"]) for entry in existing], source=source)
    keys: dict[str, dict[str, Any]] = outcome["keys"]

    required_missing = [
        entry["path"]
        for entry in existing
        if entry.get("required") and str(entry["path"]) not in keys
    ]
    if required_missing:
        raise SidecarError(
            f"没能自动读取{client}的钥匙。请确认{client}已经登录账号 {accountId} 并保持运行，然后重试；"
            "如果仍然不行，可以在“高级选项”里手动填写。"
        )
    if not keys:
        raise SidecarError(
            f"没能从运行中的{client}读取当前账号的钥匙。请确认{client}已登录账号 {accountId}，"
            "并在聊天列表里打开任意一个聊天后重试。"
        )

    # 2) Snapshot & decrypt. Plain copies are transient: they live only for the
    # duration of the import and are removed afterwards, even on failure.
    work_root = cache_root / f"{source}-{_safe_name(accountId)}"
    snap_dir = work_root / "snap"
    plain_dir = work_root / "plain"
    shutil.rmtree(work_root, ignore_errors=True)
    plain_dir.mkdir(parents=True, exist_ok=True)
    try:
        to_decrypt = [entry for entry in existing if str(entry["path"]) in keys]
        missing_optional = [
            entry
            for entry in existing
            if str(entry["path"]) not in keys
            and not entry.get("required")
            and entry.get("role") != "avatar"
        ]
        warnings: list[str] = []
        optional_failed: list[str] = []
        main_without_wal = False
        total_steps = len(to_decrypt)
        for index, entry in enumerate(to_decrypt, start=1):
            name = entry["path"].name
            progress.emit(
                "decrypt",
                f"正在准备{client}聊天记录（{index}/{total_steps}）",
                index,
                total_steps,
            )
            key = keys[str(entry["path"])]
            is_messages = entry.get("role") == "messages"
            attempts = (True, True, True, True, False, False) if is_messages else (True, True, False)
            error, used_wal, saw_stable_copy = _decrypt_with_retry(
                entry, snap_dir, plain_dir, key["key"], source, attempts
            )
            if error is not None:
                # A single unreadable optional helper (names, index, avatars)
                # must never block the actual chat messages.
                if not is_messages:
                    optional_failed.append(entry)
                    continue
                if saw_stable_copy:
                    raise SidecarError(
                        f"整理{client}聊天记录失败（{name}）：{_friendly_data_error(error)}。"
                        "连只读主文件也读不出来，这份数据文件可能已经损坏，"
                        f"可以尝试重启{client}让它自我修复后再备份。"
                    ) from error
                raise SidecarError(
                    f"整理{client}聊天记录失败（{name}）：{_friendly_data_error(error)}。"
                    f"{client}一直在写入数据，没能拿到稳定的快照。"
                    f"请保持{client}登录并稍等几分钟（刚登录时{client}会集中同步消息），"
                    f"等它安静下来后再点一次“一键备份”；多试几次仍不行，可以重启{client}后再试。"
                ) from error
            if is_messages and not used_wal:
                main_without_wal = True

        # 3) Organize messages into the archive.
        skipped_helpers = [
            item["path"].name for item in optional_failed if item.get("role") != "avatar"
        ]
        if missing_optional or skipped_helpers:
            warnings.append("部分附加资料没能读取，部分联系人/群名称可能显示为号码。")
        if main_without_wal:
            warnings.append("这次只读到了聊天记录的主体，最新少量消息可能还没包含，稍后再点一次“更新备份”即可补全。")
        if source == "qq":
            result = import_qq(archive, accountId, plain_dir)
        else:
            result = import_wechat(archive, accountId, plain_dir)
        warnings.extend(result.get("warnings", []))

        # 3b) Recover avatars from the client's own cache (best effort, offline).
        avatar_count = 0
        try:
            progress.emit("project", f"正在整理{client}头像…")
            if source == "qq":
                entries = collect_qq_avatars(base.parent, plain_dir)
            else:
                entries = collect_wechat_avatars(plain_dir)
            if entries:
                stored = archive_put_avatars(archive, source, accountId, entries)
                avatar_count = int(stored.get("stored") or 0)
        except Exception:
            warnings.append("头像没能读取，聊天里会先用文字头像代替，不影响查看聊天。")

        warnings.append("图片、语音、视频、文件等非文字消息暂未导出原文件，会在聊天中显示为文字标记。")

        summary = {
            "ok": True,
            "source": source,
            "accountId": accountId,
            "conversations": result["conversations"],
            "messages": result["messages"],
            "inserted": result["inserted"],
            "updated": result["updated"],
            "skipped": result["skipped"],
            "avatars": avatar_count,
            "warnings": warnings,
            "durationMs": int((time.time() - started) * 1000),
        }
        progress.emit(
            "done",
            f"备份完成：整理了 {summary['conversations']} 个会话、{summary['messages']} 条消息。",
        )
        return summary
    finally:
        shutil.rmtree(work_root, ignore_errors=True)
