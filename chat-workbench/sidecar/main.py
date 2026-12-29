"""JSON-lines sidecar entry point.

Protocol: one JSON request per line on stdin, one JSON response per line on
stdout. stderr is reserved for diagnostics and is never parsed by the host.

Responses carry the request ``id``. Progress messages are separate lines with
``"event": "progress"`` and the originating ``requestId``, so the host can show
long imports without disturbing request/response correlation.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Callable

# Windows 下 Python 管道默认用 GBK 编码，而主进程按 UTF-8 读取，
# 会把中文进度、报错和聊天内容全部读成乱码。这里统一强制 UTF-8。
for _stream in (sys.stdin, sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    except Exception:
        pass

import progress
from archive import (
    archive_avatars,
    archive_batches,
    archive_clear,
    archive_close,
    archive_conversations,
    archive_ingest,
    archive_messages,
    archive_search,
)
from auto_import import auto_import
from export_chat import export_chats
from importer import import_table
from keyrecover import client_running, key_targets, recover_key
from sqlcipher_export import (
    SidecarError,
    decrypt_database,
    export_tables,
    list_tables,
    probe_path,
    verify_key,
)

Handler = Callable[..., dict[str, Any]]

OPERATIONS: dict[str, Handler] = {
    "probe": probe_path,
    "verify": verify_key,
    "decrypt": decrypt_database,
    "tables": list_tables,
    "export": export_tables,
    "export_chats": export_chats,
    "recover_key": recover_key,
    "key_targets": key_targets,
    "client_status": lambda source=None: {"ok": True, "running": client_running(source) if source else (client_running("wechat") or client_running("qq"))},
    "auto_import": auto_import,
    "archive_ingest": archive_ingest,
    "archive_conversations": archive_conversations,
    "archive_avatars": archive_avatars,
    "archive_messages": archive_messages,
    "archive_search": archive_search,
    "archive_batches": archive_batches,
    "archive_close": archive_close,
    "archive_clear": archive_clear,
    "import_table": import_table,
}

_current_request_id: Any = None


def respond(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def emit_progress(payload: dict[str, Any]) -> None:
    respond({"event": "progress", "requestId": _current_request_id, **payload})


def handle(request: dict[str, Any]) -> dict[str, Any]:
    global _current_request_id
    operation = request.get("op")
    handler = OPERATIONS.get(operation)
    if handler is None:
        raise SidecarError(f"未知操作: {operation}")
    arguments = request.get("args") or {}
    _current_request_id = request.get("id")
    result = handler(**arguments)
    return {"id": request.get("id"), "ok": True, "result": result}


def fail(request: dict[str, Any], message: str) -> None:
    respond({"id": request.get("id"), "ok": False, "error": message})


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--request", help="执行单个 JSON 请求后退出，便于手动调试。")
    parser.add_argument(
        "--request-file",
        help="从 UTF-8 文件读取单个 JSON 请求；Windows 命令行下比内联 JSON 可靠。",
    )
    args = parser.parse_args()

    progress.set_emitter(emit_progress)

    if args.request_file:
        # utf-8-sig: a request file saved by Notepad starts with a BOM, which
        # json.load rejects with an unreadable traceback.
        with open(args.request_file, encoding="utf-8-sig") as stream:
            requests = [json.load(stream)]
    elif args.request:
        requests = [json.loads(args.request)]
    else:
        requests = (json.loads(line) for line in sys.stdin if line.strip())

    for request in requests:
        try:
            respond(handle(request))
        except SidecarError as exc:
            fail(request, str(exc))
        except Exception as exc:  # Keep the protocol intact on unexpected errors.
            fail(request, f"{type(exc).__name__}: {exc}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
