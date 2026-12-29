"""Recover SQLCipher keys from the *running* client's memory (read-only).

Ordinary users do not know database keys — the clients keep them in their own
process memory while they run. This module reads that memory and proves every
candidate against the real database before returning it.

Design constraints:

* Same privileges as the caller: no admin, no driver, no service.
* ``OpenProcess`` with ``PROCESS_VM_READ`` only. Nothing is written, no remote
  thread, no hook, no injection. Every page is read through
  ``ReadProcessMemory``.
* Candidates are validated against the database with sqlcipher3, so a hit is
  proven, not guessed.
* Keys are returned to the host, never logged and never written to disk.

Supported layouts (verified on this project's test machines):

* QQ NT: per-database 32-byte key stored as ``x'<64hex key><32hex salt>'`` in
  ``QQ.exe`` memory; database has a 1024-byte custom header (see
  ``sqlcipher_export.prepare_source``) and uses kdf_iter=4000 + HMAC_SHA1.
* WeChat 4.x: legacy ``x'<64hex key><32hex salt>'`` strings, plus the newer
  ``com.Tencent.WCDB.Config.Cipher`` object whose XOR-obfuscated blob holds the
  same string. Both are validated against the real database.
"""

from __future__ import annotations

import ctypes
import re
import struct
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Iterator

import progress
from sqlcipher_export import (
    QQ_MAGIC,
    SidecarError,
    _safe_open,
    normalize_key,
    prepare_source,
    profiles_for,
    read_salt,
)

IS_WINDOWS = sys.platform == "win32"

# Image names of the processes that hold the key we want.
WECHAT_IMAGES = ("weixin.exe", "wechat.exe", "weixin", "wechat")
QQ_IMAGES = ("qq.exe", "qq")
TARGET_IMAGES = WECHAT_IMAGES + QQ_IMAGES

# WCDB keeps its cipher configuration under this class name; a pointer to the
# string is a reliable anchor when the key is no longer stored as x'<hex>'.
WCDB_MARKER = b"com.Tencent.WCDB.Config.Cipher"
# XOR mask protecting the WCDB cipher blob (WeChat 4.1.11+ WCDB builds).
WCDB_MASK = bytes.fromhex(
    "d2c7442458020000004889442450488b450048844c2448488944254048584c24"
)

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
# VirtualQueryEx rejects a handle without PROCESS_QUERY_INFORMATION, even
# though reading memory itself only needs PROCESS_VM_READ.
PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_VM_READ = 0x0010

MEM_COMMIT = 0x1000
PAGE_NOACCESS = 0x0001
PAGE_GUARD = 0x0100
READABLE_PROTECTIONS = {0x0002, 0x0004, 0x0008, 0x0020, 0x0040, 0x0080}

CHUNK_SIZE = 4 * 1024 * 1024
OVERLAP = 256
DEFAULT_BUDGET_MB = 2048
MAX_CANDIDATES = 20000

QUOTED_KEY = re.compile(rb"[xX]'([0-9a-fA-F]{32,192})'")
HEX_64 = re.compile(rb"(?<![0-9a-fA-F])([0-9a-fA-F]{64})(?![0-9a-fA-F])")


class _MemoryBasicInformation(ctypes.Structure):
    _fields_ = [
        ("BaseAddress", ctypes.c_void_p),
        ("AllocationBase", ctypes.c_void_p),
        ("AllocationProtect", ctypes.c_uint32),
        ("RegionSize", ctypes.c_size_t),
        ("State", ctypes.c_uint32),
        ("Protect", ctypes.c_uint32),
        ("Type", ctypes.c_uint32),
    ]


if IS_WINDOWS:
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    try:
        _EnumProcesses = _kernel32.K32EnumProcesses
    except AttributeError:  # Very old Windows builds.
        _EnumProcesses = ctypes.WinDLL("psapi", use_last_error=True).EnumProcesses

    _EnumProcesses.argtypes = [ctypes.POINTER(ctypes.c_uint32), ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32)]
    _EnumProcesses.restype = ctypes.c_int
    _kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    _kernel32.OpenProcess.restype = ctypes.c_void_p
    _kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    _kernel32.CloseHandle.restype = ctypes.c_int
    _kernel32.VirtualQueryEx.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.POINTER(_MemoryBasicInformation),
        ctypes.c_size_t,
    ]
    _kernel32.VirtualQueryEx.restype = ctypes.c_size_t
    _kernel32.ReadProcessMemory.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.POINTER(ctypes.c_size_t),
    ]
    _kernel32.ReadProcessMemory.restype = ctypes.c_int
    _kernel32.QueryFullProcessImageNameW.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_wchar_p,
        ctypes.POINTER(ctypes.c_uint32),
    ]
    _kernel32.QueryFullProcessImageNameW.restype = ctypes.c_int


def _require_windows() -> None:
    if not IS_WINDOWS:
        raise SidecarError("自动读取密钥目前只支持 Windows；其它平台请手动输入密钥。")


def _image_name(handle: int) -> str:
    buffer = ctypes.create_unicode_buffer(1024)
    size = ctypes.c_uint32(len(buffer))
    if not _kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
        return ""
    return Path(buffer.value).name


def _enumerate_processes() -> list[dict[str, Any]]:
    """Every process we can name, so an explicit image name still resolves."""
    _require_windows()
    capacity = 4096
    while True:
        array = (ctypes.c_uint32 * capacity)()
        needed = ctypes.c_uint32()
        if not _EnumProcesses(array, ctypes.sizeof(array), ctypes.byref(needed)):
            raise SidecarError("无法读取系统进程列表。")
        count = needed.value // ctypes.sizeof(ctypes.c_uint32)
        if count < capacity:
            break
        capacity *= 2

    own = _kernel32.GetCurrentProcessId()
    found: list[dict[str, Any]] = []
    for index in range(count):
        pid = int(array[index])
        if pid <= 0 or pid == own:
            continue
        handle = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid)
        if not handle:
            continue
        try:
            name = _image_name(handle)
        finally:
            _kernel32.CloseHandle(handle)
        if name:
            found.append({"pid": pid, "name": name})
    return found


def list_target_processes(source: str | None = None) -> list[dict[str, Any]]:
    """Running processes that belong to the given client (or both)."""
    allowed = WECHAT_IMAGES if source == "wechat" else QQ_IMAGES if source == "qq" else TARGET_IMAGES
    return [item for item in _enumerate_processes() if item["name"].lower() in allowed]


def client_running(source: str) -> bool:
    """Whether the client process exists right now; never raises."""
    try:
        return bool(list_target_processes(source))
    except Exception:
        return False


def _readable_regions(handle: int) -> Iterator[tuple[int, int]]:
    # Address 0 is not a valid query target (VirtualQueryEx returns 0 there),
    # so start at the lowest address a user-mode allocation can occupy.
    address = 0x10000
    limit = 0x7FFF_FFFF_FFFF if struct.calcsize("P") == 8 else 0x7FFF_FFFF
    while address < limit:
        info = _MemoryBasicInformation()
        if not _kernel32.VirtualQueryEx(handle, ctypes.c_void_p(address), ctypes.byref(info), ctypes.sizeof(info)):
            break
        base = info.BaseAddress or 0
        size = int(info.RegionSize)
        if size <= 0 or base < 0:
            break
        protection = int(info.Protect) & 0xFF
        if (
            info.State == MEM_COMMIT
            and protection in READABLE_PROTECTIONS
            and not (int(info.Protect) & (PAGE_NOACCESS | PAGE_GUARD))
        ):
            yield base, size
        address = base + size


def _read_chunk(handle: int, base: int, size: int) -> bytes:
    buffer = ctypes.create_string_buffer(size)
    got = ctypes.c_size_t(0)
    if not _kernel32.ReadProcessMemory(handle, ctypes.c_void_p(base), buffer, size, ctypes.byref(got)):
        return b""
    return buffer.raw[: got.value]


def _read_exact(handle: int, address: int, size: int) -> bytes:
    if size <= 0 or address < 0x10000:
        return b""
    data = _read_chunk(handle, address, size)
    return data if len(data) == size else b""


def _iter_chunks(
    handle: int, budget: int, deadline: float, emitted: list[float] | None = None
) -> Iterator[tuple[int, bytes]]:
    """Yield readable memory in bounded chunks with a slight overlap."""
    scanned = 0
    for base, size in _readable_regions(handle):
        offset = 0
        while offset < size:
            if scanned >= budget or time.monotonic() > deadline:
                return
            take = min(CHUNK_SIZE + OVERLAP, size - offset)
            data = _read_chunk(handle, base + offset, take)
            if data:
                scanned += len(data)
                if emitted is not None:
                    emitted[0] = scanned
                yield base + offset, data
            if take <= OVERLAP:
                break
            offset += CHUNK_SIZE


# ---------------------------------------------------------------------------
# Candidate extraction
# ---------------------------------------------------------------------------


def _hex_starts(length: int) -> Iterator[int]:
    yield 0
    if length > 96:
        for start in range(0, length - 63, 32):
            yield start
        yield length - 64


def _split_hex_run(run: str) -> list[tuple[str, str | None]]:
    """Split a quoted hex run into (key_hex, salt_hex) candidates."""
    run = run.lower()
    length = len(run)
    result: list[tuple[str, str | None]] = []
    if length <= 96:
        if length == 32:
            result.append((run, None))
        elif length == 48:
            result.append((run[:32], run[32:48]))
        elif length == 64:
            result.append((run, None))
        elif length == 96:
            result.append((run[:64], run[64:96]))
        elif length > 64:
            result.append((run[:64], run[64:96]))
        return result
    for start in _hex_starts(length):
        key = run[start : start + 64]
        if len(key) != 64:
            continue
        salt = run[start + 64 : start + 96] if len(run) >= start + 96 else None
        result.append((key, salt))
    return result


def _collect_quoted_candidates(
    handle: int, budget: int, deadline: float, counter: list[int], include_bare: bool = True
) -> tuple[list[tuple[str, str | None, str]], float]:
    """Read ``x'<hex>'`` key strings (and optionally bare 64-hex strings)."""
    candidates: list[tuple[str, str | None, str]] = []
    seen: set[tuple[str, str | None]] = set()
    scanned = [0]
    for _base, data in _iter_chunks(handle, budget, deadline, scanned):
        for match in QUOTED_KEY.finditer(data):
            for key, salt in _split_hex_run(match.group(1).decode("ascii")):
                identity = (key, salt)
                if identity in seen:
                    continue
                seen.add(identity)
                candidates.append((key, salt, "内存中的密钥"))
                if len(candidates) >= MAX_CANDIDATES:
                    return candidates, scanned[0] / (1024 * 1024)
        if include_bare and len(candidates) < MAX_CANDIDATES:
            for match in HEX_64.finditer(data):
                key = match.group(1).decode("ascii").lower()
                identity = (key, None)
                if identity in seen:
                    continue
                seen.add(identity)
                candidates.append((key, None, "内存中的密钥"))
                if len(candidates) >= MAX_CANDIDATES:
                    return candidates, scanned[0] / (1024 * 1024)
    return candidates, scanned[0] / (1024 * 1024)


def _xor_repeat(data: bytes, mask: bytes) -> bytes:
    if not mask:
        return data
    return bytes(value ^ mask[index % len(mask)] for index, value in enumerate(data))


def _collect_config_cipher_candidates(
    handle: int, budget: int, deadline: float, counter: list[int]
) -> tuple[list[tuple[str, str | None, str]], int]:
    """Walk ``com.Tencent.WCDB.Config.Cipher`` objects for XOR-obfuscated keys.

    Layout verified against WeChat 4.1.11+ WCDB builds: a pointer+length pair
    referencing the class-name literal sits in a node; node+0x28 points to the
    config object; config+0x88 is a blob descriptor (data pointer + length);
    the blob is XOR masked with a repeating 32-byte key.
    """
    needle_length = len(WCDB_MARKER)
    needle_addresses: set[int] = set()
    for base, data in _iter_chunks(handle, budget, deadline, counter):
        position = data.find(WCDB_MARKER)
        while position != -1 and len(needle_addresses) < 128:
            needle_addresses.add(base + position)
            position = data.find(WCDB_MARKER, position + 1)
    if not needle_addresses:
        return [], 0

    patterns = [struct.pack("<QQ", address, needle_length) for address in needle_addresses]
    blobs: list[bytes] = []
    seen_blobs: set[tuple[int, int]] = set()
    limit = 0x7FFF_FFFF_FFFF if struct.calcsize("P") == 8 else 0x7FFF_FFFF
    for base, data in _iter_chunks(handle, budget, deadline, counter):
        for pattern in patterns:
            position = data.find(pattern)
            while position != -1:
                qaddr = base + position
                node = _read_exact(handle, qaddr - 0x10, 0x50)
                if len(node) >= 0x40:
                    if (
                        struct.unpack_from("<Q", node, 0x10)[0] in needle_addresses
                        and struct.unpack_from("<Q", node, 0x18)[0] == needle_length
                    ):
                        config_ptr = struct.unpack_from("<Q", node, 0x28)[0]
                        if 0x10000 <= config_ptr < limit:
                            obj = _read_exact(handle, config_ptr + 0x88, 0x28)
                            if len(obj) >= 0x18:
                                data_ptr = struct.unpack_from("<Q", obj, 0x08)[0]
                                data_len = struct.unpack_from("<Q", obj, 0x10)[0]
                                identity = (data_ptr, int(data_len))
                                if (
                                    0 < data_len <= 1024
                                    and 0x10000 <= data_ptr < limit
                                    and identity not in seen_blobs
                                ):
                                    seen_blobs.add(identity)
                                    blob = _read_exact(handle, data_ptr, int(data_len))
                                    if blob:
                                        blobs.append(blob)
                position = data.find(pattern, position + 1)

    candidates: list[tuple[str, str | None, str]] = []
    seen: set[tuple[str, str | None]] = set()
    for blob in blobs:
        for mask in (WCDB_MASK, b""):
            decoded = _xor_repeat(blob, mask) if mask else blob
            for match in QUOTED_KEY.finditer(decoded):
                for key, salt in _split_hex_run(match.group(1).decode("ascii")):
                    identity = (key, salt)
                    if identity in seen:
                        continue
                    seen.add(identity)
                    candidates.append((key, salt, "微信 WCDB 配置对象"))
    return candidates, len(blobs)


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def _validate_candidate(
    prepared: Path, key_hex: str, salt_hex: str | None, source: str | None
) -> str | None:
    """Return the profile label that opens the database, or None."""
    raw = key_hex
    if salt_hex and len(key_hex) == 64 and len(salt_hex) == 32:
        raw = key_hex + salt_hex
    try:
        literal, _ = normalize_key(prepared, raw_key=raw)
    except SidecarError:
        return None
    for label, pragmas in profiles_for(source):
        conn, hit = _safe_open(prepared, literal, label, pragmas)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
            return hit
    return None


def _infer_source(db_paths: list[str]) -> str | None:
    for raw in db_paths:
        name = Path(raw).name.lower()
        low = raw.lower().replace("\\", "/")
        if name == "nt_msg.db" or "/nt_db/" in low or "/nt_qq/" in low:
            return "qq"
        if "/db_storage/" in low or "xwechat_files" in low or name.startswith("message_"):
            return "wechat"
    return None


def _describe_targets(targets: list[dict[str, Any]]) -> str:
    names = sorted({item["name"] for item in targets})
    return " / ".join(names) if names else "客户端"


def recover_keys_for_dbs(
    db_paths: list[str],
    source: str | None = None,
    budget_mb: int = DEFAULT_BUDGET_MB,
    timeout_s: int = 180,
    deep: bool = True,
    process: str | None = None,
) -> dict[str, Any]:
    """Recover and verify keys for one or more databases in a single scan.

    Returns ``{"keys": {path: {"key", "strategy", "profile"}}, ...}``. Databases
    whose key could not be verified are simply absent from ``keys``; callers
    decide whether that is a hard error. Raises ``SidecarError`` only when
    scanning is impossible (plain database, client not running, no access).
    """
    _require_windows()
    unique_paths = list(dict.fromkeys(str(path) for path in db_paths))
    if not unique_paths:
        raise SidecarError("没有需要读取的数据文件。")
    if source is None:
        source = _infer_source(unique_paths)

    working: list[dict[str, Any]] = []
    for raw in unique_paths:
        path = Path(raw)
        if not path.is_file():
            raise SidecarError(f"找不到数据文件: {path}")
        with path.open("rb") as handle:
            head = handle.read(16)
        if head[:16] == b"SQLite format 3\x00":
            raise SidecarError("这个数据库没有加密，不需要密钥——可以直接导入。")
        if len(head) < 16:
            raise SidecarError("数据文件不完整，无法读取。")
        working.append({"path": path, "qq": head == QQ_MAGIC})

    budget = max(16, int(budget_mb)) * 1024 * 1024
    deadline = time.monotonic() + max(10, int(timeout_s))
    scanned_mb = 0.0
    tried = 0
    total_candidates = 0

    running = _enumerate_processes()
    if process:
        needle = process.strip().lower()
        targets = (
            [item for item in running if item["pid"] == int(needle)]
            if needle.isdigit()
            else [item for item in running if needle in item["name"].lower()]
        )
    else:
        client_images = (
            WECHAT_IMAGES if source == "wechat" else QQ_IMAGES if source == "qq" else TARGET_IMAGES
        )
        targets = [item for item in running if item["name"].lower() in client_images]
    if not targets:
        client = "微信" if source == "wechat" else "QQ" if source == "qq" else "微信或 QQ"
        raise SidecarError(
            f"没有检测到正在运行的{client}。请先打开并登录{client}，保持它开着，再点“开始备份”。"
        )

    with tempfile.TemporaryDirectory(prefix="cw-keys-") as workdir:
        work = Path(workdir)
        for index, entry in enumerate(working):
            entry["prepared"] = prepare_source(entry["path"], work / f"k{index}", with_wal=False)
            entry["salt"] = read_salt(entry["prepared"]).lower()
            entry["key"] = None
            entry["strategy"] = None
            entry["profile"] = None

        remaining = lambda: [entry for entry in working if entry["key"] is None]

        def try_candidate(entry: dict[str, Any], key_hex: str, salt_hex: str | None, strategy: str) -> bool:
            nonlocal tried
            tried += 1
            profile = _validate_candidate(entry["prepared"], key_hex, salt_hex, source)
            if profile:
                entry["key"] = key_hex
                entry["strategy"] = strategy
                entry["profile"] = profile
                return True
            return False

        opened_any = False
        for target in targets:
            if not remaining() or time.monotonic() > deadline:
                break
            handle = _kernel32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, 0, target["pid"])
            if not handle:
                handle = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_VM_READ, 0, target["pid"])
            if not handle:
                continue
            opened_any = True
            try:
                progress.emit("key", f"正在自动读取密钥（{target['name']}，只读，无需你输入任何内容）…")
                counter = [0]
                candidates, scanned = _collect_quoted_candidates(
                    handle, budget, deadline, counter, include_bare=source != "qq"
                )
                scanned_mb += scanned
                if deep and source == "wechat" and remaining() and time.monotonic() < deadline:
                    more, blob_count = _collect_config_cipher_candidates(handle, budget, deadline, counter)
                    if more:
                        candidates.extend(more)
                    if blob_count:
                        progress.emit("key", f"已定位 {blob_count} 个 WCDB 密钥配置，正在核对…")
                total_candidates += len(candidates)

                # Fast path: a candidate that carries a salt only needs to be
                # tried against databases with that exact salt.
                by_salt: dict[str, list[tuple[str, str | None, str]]] = {}
                saltless: list[tuple[str, str | None, str]] = []
                seen_c: set[tuple[str, str | None]] = set()
                for item in candidates:
                    key_hex, salt_hex, strategy = item
                    if salt_hex:
                        by_salt.setdefault(salt_hex.lower(), []).append(item)
                    else:
                        identity = (key_hex, salt_hex)
                        if identity not in seen_c:
                            seen_c.add(identity)
                            saltless.append(item)

                for entry in remaining():
                    for item in by_salt.get(entry["salt"], [])[:64]:
                        if try_candidate(entry, item[0], item[1], item[2]):
                            break
                for entry in remaining():
                    if time.monotonic() > deadline:
                        break
                    for item in saltless[:512]:
                        if try_candidate(entry, item[0], item[1], item[2]):
                            break
                if remaining():
                    # Fallback: try every remaining candidate against every
                    # remaining database; validation decides, never the format.
                    for entry in remaining():
                        if time.monotonic() > deadline:
                            break
                        for item in candidates[:512]:
                            if item[1] and item[1].lower() != entry["salt"]:
                                continue
                            if try_candidate(entry, item[0], item[1], item[2]):
                                break
            finally:
                _kernel32.CloseHandle(handle)
            if not remaining():
                break

        if not opened_any:
            client = "微信" if source == "wechat" else "QQ" if source == "qq" else "客户端"
            raise SidecarError(
                f"无法读取{client}进程的内存。请确认{client}已登录并与本程序以同一用户身份运行。"
            )

        keys = {
            str(entry["path"]): {
                "key": entry["key"],
                "strategy": entry["strategy"],
                "profile": entry["profile"],
            }
            for entry in working
            if entry["key"]
        }
        return {
            "keys": keys,
            "scannedMb": round(scanned_mb, 1),
            "candidates": total_candidates,
            "tried": tried,
            "targets": targets,
        }


def recover_key(
    db: str,
    process: str | None = None,
    budget_mb: int = DEFAULT_BUDGET_MB,
    deep: bool = True,
    timeout_s: int = 180,
    source: str | None = None,
) -> dict[str, Any]:
    """Single-database variant kept for the advanced panel and the self-test."""
    _require_windows()
    try:
        outcome = recover_keys_for_dbs(
            [db], source=source, budget_mb=budget_mb, timeout_s=timeout_s, deep=deep, process=process
        )
    except SidecarError:
        raise
    hit = outcome["keys"].get(str(Path(db)))
    targets = outcome.get("targets", [])
    if hit:
        return {
            "ok": True,
            "key": hit["key"],
            "strategy": hit["strategy"],
            "profile": hit["profile"],
            "process": targets[0] if targets else None,
            "candidates": outcome["tried"],
            "scannedMb": outcome["scannedMb"],
        }
    return {
        "ok": False,
        "reason": (
            "已经扫描了运行中的客户端，但没能自动读到这个文件的密钥。"
            "请确认客户端保持登录并打开过聊天窗口后重试；仍然不行可在高级选项里手动填写。"
        ),
        "candidates": outcome["tried"],
        "scannedMb": outcome["scannedMb"],
        "targets": targets,
    }


def key_targets(source: str | None = None) -> dict[str, Any]:
    """Report which clients are running, for the UI to name them."""
    _require_windows()
    return {"ok": True, "processes": list_target_processes(source)}
