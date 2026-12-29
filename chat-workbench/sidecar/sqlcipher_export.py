"""SQLCipher export primitives shared by the WeChat and QQ adapters.

The sidecar deliberately never invents page-level cryptography: SQLCipher itself
performs the decryption and exports a plain SQLite database through
``sqlcipher_export``. Keys are only held in memory for the duration of a call.
"""

from __future__ import annotations

import csv
import json
import os
import re
import shutil
import sqlite3
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from html import escape
from pathlib import Path
from typing import Any, TextIO

import sqlcipher3

import progress

SQLITE_MAGIC = b"SQLite format 3\x00"
# QQ NT databases carry a 1024-byte custom header ("SQLite header 3\0" + "QQ_NT DB")
# in front of a standard SQLCipher page stream. The salt lives at offset 1024.
QQ_HEADER_SIZE = 1024
QQ_MAGIC = b"SQLite header 3\x00"


class SidecarError(RuntimeError):
    """An error whose message is safe to show in the UI."""


def is_encrypted(path: Path) -> bool:
    with path.open("rb") as handle:
        head = handle.read(16)
    return head != SQLITE_MAGIC


def qq_header_size(path: Path) -> int:
    """Return 1024 for QQ NT databases, 0 for ordinary SQLCipher/SQLite files."""
    try:
        with path.open("rb") as handle:
            head = handle.read(64)
    except OSError:
        return 0
    if head[:16] == QQ_MAGIC and b"QQ_NT DB" in head:
        return QQ_HEADER_SIZE
    return 0


def prepare_source(path: Path, workdir: Path, with_wal: bool = True) -> Path:
    """Return a file that SQLCipher can open directly.

    QQ NT files are copied without their custom 1024-byte header into
    ``workdir``; their matching ``-wal`` is carried along so recent messages
    that only live in the write-ahead log are included. The original file is
    never modified.
    """
    header = qq_header_size(path)
    if not header:
        return path
    workdir.mkdir(parents=True, exist_ok=True)
    target = workdir / f"{path.stem}.stripped.db"
    with path.open("rb") as source, target.open("wb") as destination:
        source.seek(header)
        shutil.copyfileobj(source, destination, length=4 * 1024 * 1024)
    if with_wal:
        wal = path.with_name(path.name + "-wal")
        if wal.is_file():
            try:
                shutil.copyfile(wal, target.with_name(target.name + "-wal"))
            except OSError:
                pass
    return target


def probe_path(root: str, limit: int = 400) -> dict[str, Any]:
    """Read-only inventory of database files below ``root``."""
    base = Path(root)
    if not base.exists():
        raise SidecarError(f"目录不存在: {root}")
    files: list[dict[str, Any]] = []
    for current, _dirs, names in os.walk(base):
        for name in sorted(names):
            if not name.lower().endswith(".db"):
                continue
            path = Path(current) / name
            try:
                size = path.stat().st_size
            except OSError:
                continue
            if size < 4096:
                continue
            files.append(
                {
                    "path": str(path),
                    "size": size,
                    "encrypted": is_encrypted(path),
                    "pageMultiple4096": size % 4096 == 0,
                }
            )
            if len(files) >= limit:
                return {"root": str(base), "files": files, "truncated": True}
    return {"root": str(base), "files": files, "truncated": False}


def read_salt(path: Path) -> str:
    with path.open("rb") as handle:
        salt = handle.read(16)
    if len(salt) != 16:
        raise SidecarError("数据库文件头不足 16 字节，无法读取 salt。")
    return salt.hex()


RAW_KEY_LENGTHS = {
    32: "16 字节密钥",
    48: "16 字节密钥+salt",
    64: "32 字节密钥",
    96: "32 字节密钥+salt",
}

# Each profile is tried in order. Values are emitted verbatim after the
# ``PRAGMA name =`` so identifiers such as HMAC_SHA1 stay unquoted.
# * Standard SQLCipher databases use the compatibility presets.
# * QQ NT uses a custom key derivation: PBKDF2-HMAC-SHA512 with 4000 rounds
#   and page HMAC-SHA1 (verified against QQ NT on Windows).
KEY_PROFILES: tuple[tuple[str, dict[str, int | str]], ...] = (
    ("SQLCipher 4 默认", {"cipher_compatibility": 4}),
    ("SQLCipher 3 默认", {"cipher_compatibility": 3}),
    ("SQLCipher 2 默认", {"cipher_compatibility": 2}),
    ("SQLCipher 3 + 1024 页", {"cipher_compatibility": 3, "cipher_page_size": 1024}),
    (
        "QQ NT",
        {
            "kdf_iter": 4000,
            "cipher_hmac_algorithm": "HMAC_SHA1",
            "cipher_hmac_kdf_iter": 2,
        },
    ),
)


def normalize_key(
    path: Path, raw_key: str | None = None, passphrase: str | None = None
) -> tuple[str, bool]:
    """Return a PRAGMA key literal and whether it is a raw key.

    ``path`` must be the file SQLCipher opens (for QQ NT that is the header
    stripped copy), because a 64-hex raw key is completed with that file's salt.
    """
    if raw_key:
        candidate = raw_key.strip().lower().removeprefix("x'").removesuffix("'")
        if len(candidate) not in RAW_KEY_LENGTHS or not re.fullmatch(r"[0-9a-f]+", candidate):
            raise SidecarError(
                "密钥格式不正确，请检查是否复制完整（应为 32/64 位十六进制，或 48/96 位含 salt）。"
            )
        if len(candidate) == 48 or len(candidate) == 96:
            return f"\"x'{candidate}'\"", True
        if len(candidate) == 32:
            # A 16-byte raw key: SQLCipher reads the salt from the file header.
            return f"\"x'{candidate}'\"", True
        return f"\"x'{candidate}{read_salt(path)}'\"", True
    if passphrase:
        escaped = passphrase.replace("'", "''")
        return f"'{escaped}'", False
    raise SidecarError("缺少密钥。")


def _safe_open(path: Path, key_literal: str, label: str, pragmas: dict[str, int | str]):
    conn = sqlcipher3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        # SQLCipher requires PRAGMA key first, then the cipher parameters.
        conn.execute(f"PRAGMA key = {key_literal}")
        for name, value in pragmas.items():
            conn.execute(f"PRAGMA {name} = {value}")
        conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
        return conn, label
    except Exception:
        try:
            conn.close()
        except Exception:
            pass
        return None, ""


def _open_encrypted(
    path: Path,
    key_literal: str,
    profiles: tuple[tuple[str, dict[str, int | str]], ...] | None = None,
) -> tuple[sqlcipher3.Connection, str]:
    """Open read-only, trying the known SQLCipher parameter profiles in turn.

    A 3.x database opened with 4.x parameters reports "hmac check failed", which
    reads to users as "wrong key". Trying the profiles turns that into either a
    success or an honest, specific error.
    """
    if not path.is_file():
        raise SidecarError(f"找不到数据文件: {path}")
    candidates = profiles or KEY_PROFILES
    for label, pragmas in candidates:
        conn, hit = _safe_open(path, key_literal, label, pragmas)
        if conn is not None:
            return conn, hit
    raise SidecarError("没能解开这个数据库：密钥不正确，或者文件与密钥不匹配。")


def verify_key(
    db: str,
    raw_key: str | None = None,
    passphrase: str | None = None,
    source: str | None = None,
) -> dict[str, Any]:
    path = Path(db)
    with tempfile.TemporaryDirectory(prefix="cw-verify-") as workdir:
        prepared = prepare_source(path, Path(workdir), with_wal=False)
        key_literal, is_raw = normalize_key(prepared, raw_key, passphrase)
        conn, profile = _open_encrypted(prepared, key_literal, profiles_for(source))
        try:
            rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
            ).fetchall()
            return {
                "ok": True,
                "rawKey": is_raw,
                "profile": profile,
                "tables": [row[0] for row in rows],
            }
        finally:
            conn.close()


def profiles_for(source: str | None, prefixed: bool = True) -> tuple[tuple[str, dict[str, int | str]], ...]:
    """Order profiles so the most likely one for this source is tried first."""
    if source == "qq":
        qq = [item for item in KEY_PROFILES if item[0] == "QQ NT"]
        rest = [item for item in KEY_PROFILES if item[0] != "QQ NT"]
        return tuple(qq + rest) if prefixed else tuple(qq + rest)
    return KEY_PROFILES


def decrypt_database(
    db: str,
    out: str,
    raw_key: str | None = None,
    passphrase: str | None = None,
    source: str | None = None,
) -> dict[str, Any]:
    """Export an encrypted database to a plain SQLite file atomically."""
    source_path = Path(db)
    target = Path(out)
    if source_path.resolve() == target.resolve():
        raise SidecarError("输出路径不能与源数据库相同。")

    temporary: Path | None = None
    try:
        with tempfile.TemporaryDirectory(prefix="cw-src-") as workdir:
            prepared = prepare_source(source_path, Path(workdir))
            key_literal, _ = normalize_key(prepared, raw_key, passphrase)
            progress.emit("decrypt", "正在验证密钥并打开数据文件…")
            conn, profile = _open_encrypted(prepared, key_literal, profiles_for(source))
            progress.emit("decrypt", f"正在整理聊天记录（{profile}）…")
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                descriptor, temp_name = tempfile.mkstemp(
                    prefix=".cw-decrypt-", suffix=".tmp", dir=target.parent
                )
                os.close(descriptor)
                temporary = Path(temp_name)
                temporary.unlink()
                conn.execute("ATTACH DATABASE ? AS plaintext KEY ''", (str(temporary),))
                conn.execute("SELECT sqlcipher_export('plaintext')")
                conn.execute("DETACH DATABASE plaintext")
                os.replace(temporary, target)
            except Exception as exc:
                raise SidecarError(f"整理数据失败（{source_path.name}）: {exc}") from exc
            finally:
                conn.close()
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
    except SidecarError:
        raise
    return {
        "ok": True,
        "output": str(target),
        "size": target.stat().st_size,
        "profile": profile,
    }


def _connect_plain(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise SidecarError(f"数据库文件不存在: {path}")
    try:
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
        return conn
    except sqlite3.Error as exc:
        raise SidecarError(f"无法以只读方式打开明文库: {exc}") from exc


def list_tables(db: str) -> dict[str, Any]:
    """Inspect a plain (already decrypted) database with the stdlib driver."""
    path = Path(db)
    if is_encrypted(path):
        raise SidecarError("该文件仍是加密库，请先解密。")
    conn = _connect_plain(path)
    try:
        tables = []
        for (name,) in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
        ):
            safe = name.replace('"', '""')
            count = conn.execute(f'SELECT count(*) FROM "{safe}"').fetchone()[0]
            columns = [
                row[1] for row in conn.execute(f'PRAGMA table_info("{safe}")').fetchall()
            ]
            tables.append({"name": name, "rows": count, "columns": columns})
        return {"ok": True, "tables": tables}
    finally:
        conn.close()


def _cell(value: Any) -> Any:
    # BLOBs are exported as hex so no message payload is silently lost.
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).hex()
    return value


def _safe_filename(name: str) -> str:
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)[:120] or "table"


def _available_target(path: Path) -> Path:
    candidate = path
    index = 1
    while candidate.exists():
        candidate = path.with_name(f"{path.stem} ({index}){path.suffix}")
        index += 1
    return candidate


def _spreadsheet_cell(value: Any) -> Any:
    value = _cell(value)
    if isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\t", "\r", "\n")):
        return "'" + value
    return value


@contextmanager
def _atomic_text_writer(target: Path, encoding: str = "utf-8") -> Iterator[TextIO]:
    descriptor, temp_name = tempfile.mkstemp(
        prefix=".cw-export-", suffix=".tmp", dir=target.parent
    )
    os.close(descriptor)
    temporary = Path(temp_name)
    try:
        with temporary.open("w", encoding=encoding, newline="") as stream:
            yield stream
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


EXPORT_FORMATS = {"csv", "jsonl", "html", "json", "txt", "markdown"}
EXPORT_SUFFIXES = {
    "csv": "csv",
    "jsonl": "jsonl",
    "html": "html",
    "json": "json",
    "txt": "txt",
    "markdown": "md",
}


def export_tables(
    db: str, out_dir: str, tables: list[str] | None = None, fmt: str = "csv"
) -> dict[str, Any]:
    """Export plain-database tables without schema knowledge."""
    path = Path(db)
    if is_encrypted(path):
        raise SidecarError("该文件仍是加密库，请先解密。")
    if fmt not in EXPORT_FORMATS:
        raise SidecarError(f"fmt 只支持 {', '.join(sorted(EXPORT_FORMATS))}。")
    target_dir = Path(out_dir)
    target_dir.mkdir(parents=True, exist_ok=True)

    conn = _connect_plain(path)
    try:
        available = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
            )
        ]
        selected = tables or available
        missing = sorted(set(selected) - set(available))
        if missing:
            raise SidecarError(f"表不存在: {', '.join(missing)}")

        written: list[dict[str, Any]] = []
        for name in selected:
            safe = name.replace('"', '""')
            cursor = conn.execute(f'SELECT * FROM "{safe}"')
            columns = [item[0] for item in cursor.description]
            target = _available_target(
                target_dir / f"{_safe_filename(name)}.{EXPORT_SUFFIXES[fmt]}"
            )
            count = 0
            with _atomic_text_writer(
                target, "utf-8-sig" if fmt == "csv" else "utf-8"
            ) as stream:
                if fmt in {"csv", "txt"}:
                    writer = csv.writer(stream, delimiter="\t" if fmt == "txt" else ",")
                    writer.writerow([_spreadsheet_cell(column) for column in columns])
                    for row in cursor:
                        writer.writerow([_spreadsheet_cell(value) for value in row])
                        count += 1
                elif fmt == "jsonl":
                    for row in cursor:
                        record = dict(zip(columns, [_cell(value) for value in row]))
                        stream.write(json.dumps(record, ensure_ascii=False) + "\n")
                        count += 1
                elif fmt == "json":
                    stream.write("[\n")
                    for row in cursor:
                        record = dict(zip(columns, [_cell(value) for value in row]))
                        if count:
                            stream.write(",\n")
                        stream.write(json.dumps(record, ensure_ascii=False))
                        count += 1
                    stream.write("\n]\n")
                elif fmt == "markdown":
                    header = [escape(str(column)).replace("|", "\\|") for column in columns]
                    stream.write("| " + " | ".join(header) + " |\n")
                    stream.write("| " + " | ".join("---" for _ in columns) + " |\n")
                    for row in cursor:
                        cells = []
                        for value in row:
                            text = escape(str(_cell(value) if value is not None else ""))
                            text = text.replace("\\", "\\\\").replace("|", "\\|")
                            cells.append(text.replace("\r\n", "<br>").replace("\n", "<br>"))
                        stream.write("| " + " | ".join(cells) + " |\n")
                        count += 1
                else:
                    stream.write("<!doctype html>\n<html lang=\"zh-CN\"><head><meta charset=\"utf-8\">\n")
                    stream.write(f"<title>{escape(name)}</title>\n")
                    stream.write(
                        "<style>body{font:14px system-ui;margin:24px;background:#11151b;color:#e8eaf0}"
                        "table{border-collapse:collapse;width:100%}th,td{border:1px solid #394150;"
                        "padding:8px;text-align:left;vertical-align:top;white-space:pre-wrap;"
                        "word-break:break-word}th{background:#1d2530}</style></head><body>\n"
                    )
                    stream.write(f"<h1>{escape(name)}</h1>\n<table><thead><tr>")
                    for column in columns:
                        stream.write(f"<th>{escape(str(column))}</th>")
                    stream.write("</tr></thead><tbody>\n")
                    for row in cursor:
                        stream.write("<tr>")
                        for value in row:
                            text = str(_cell(value) if value is not None else "")
                            stream.write(f"<td>{escape(text)}</td>")
                        stream.write("</tr>\n")
                        count += 1
                    stream.write("</tbody></table></body></html>\n")
            written.append({"table": name, "rows": count, "path": str(target)})
        return {"ok": True, "format": fmt, "files": written}
    finally:
        conn.close()
