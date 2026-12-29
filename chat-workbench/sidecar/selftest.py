"""Self-test for the decrypt pipeline.

Creates encrypted databases with known credentials, exports them through the
sidecar and compares the plain output with the standard sqlite3 driver.
Run with: python sidecar/selftest.py
"""

from __future__ import annotations

import json
import csv
import hashlib
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import sqlcipher3
import zstandard

sys.path.insert(0, str(Path(__file__).resolve().parent))

import auto_import
from export_chat import MAX_EXPORT_PATH, _fit_stem, export_chats
from archive import (
    SCHEMA_VERSION,
    archive_avatars,
    archive_batches,
    archive_clear,
    archive_close,
    archive_conversations,
    archive_ingest,
    archive_messages,
    archive_put_avatars,
    archive_search,
)
from avatars import collect_qq_avatars, collect_wechat_avatars, qq_avatar_hash, sniff_mime
from importer import RowError, _to_ms, import_table
from keyrecover import _infer_source, recover_key, recover_keys_for_dbs
from qqimport import decode_body, import_qq, markdown_to_text
from sqlcipher_export import (
    QQ_HEADER_SIZE,
    SidecarError,
    decrypt_database,
    export_tables,
    list_tables,
    prepare_source,
    probe_path,
    qq_header_size,
    verify_key,
)
from wechatimport import (
    _parse_chatroom_ext,
    describe_non_text,
    import_wechat,
    plain_system_text,
)

PASSPHRASE = "workbench-selftest-口令"
RAW_KEY = "0123456789abcdef" * 4  # 64 hex chars, salt is appended from the file header.
QQ_RAW_KEY = "abcdef0123456789" * 4  # 64 hex chars, QQ NT profile.
ROWS = [("1", "你好，世界"), ("2", "second message"), ("3", "语音消息占位")]


def create_encrypted(path: Path, key_literal: str) -> None:
    conn = sqlcipher3.connect(str(path))
    conn.execute("PRAGMA cipher_compatibility = 4")
    conn.execute(f"PRAGMA key = {key_literal}")
    conn.execute("CREATE TABLE messages (id TEXT, body TEXT)")
    conn.executemany("INSERT INTO messages VALUES (?, ?)", ROWS)
    conn.commit()
    conn.close()


def _varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _pb_int(field: int, value: int) -> bytes:
    return _varint(field << 3) + _varint(value)


def _pb_bytes(field: int, data: bytes) -> bytes:
    return _varint((field << 3) | 2) + _varint(len(data)) + data


def create_qq_encrypted(path: Path, raw_key: str, fill) -> None:
    """Create a database with QQ NT's cipher profile and its 1024-byte header."""
    conn = sqlcipher3.connect(str(path))
    conn.execute(f"PRAGMA key = \"x'{raw_key}'\"")
    conn.execute("PRAGMA kdf_iter = 4000")
    conn.execute("PRAGMA cipher_hmac_algorithm = HMAC_SHA1")
    conn.execute("PRAGMA cipher_hmac_kdf_iter = 2")
    fill(conn)
    conn.commit()
    conn.close()
    payload = path.read_bytes()
    header = bytearray(QQ_HEADER_SIZE)
    header[:16] = b"SQLite header 3\x00"
    header[16:24] = b"QQ_NT DB"
    path.write_bytes(bytes(header) + payload)


# 卡片消息：内容类型 14，正文是 markdown 源码（48701），标题在 48705。
QQ_CARD_BLOB = (
    _pb_int(45002, 14)
    + _pb_bytes(48701, "[闪传](mqqapi://markdown/node?json=%7B%7D)".encode("utf-8"))
    + _pb_bytes(48705, "[QQ闪传] 会议材料.pdf".encode("utf-8"))
)


def _fill_qq_tables(conn) -> None:
    """Minimal QQ NT message tables with one private and one group chat."""
    conn.execute(
        'CREATE TABLE "c2c_msg_table" ("40001" TEXT, "40020" TEXT, "40021" TEXT, '
        '"40030" TEXT, "40033" TEXT, "40050" INTEGER, "40800" BLOB)'
    )
    conn.execute(
        'CREATE TABLE "group_msg_table" ("40001" TEXT, "40020" TEXT, "40021" TEXT, '
        '"40030" TEXT, "40033" TEXT, "40050" INTEGER, "40800" BLOB)'
    )
    text_blob = _pb_int(45002, 1) + _pb_bytes(45101, "好呀，老地方见".encode("utf-8"))
    ask_blob = _pb_int(45002, 1) + _pb_bytes(45101, "明天一起吃饭吗".encode("utf-8"))
    image_blob = _pb_int(45002, 2)
    meeting_blob = _pb_int(45002, 1) + _pb_bytes(45101, "大家下午三点开会".encode("utf-8"))
    group_blob = _pb_int(45002, 1) + _pb_bytes(45101, "群里收到".encode("utf-8"))
    conn.executemany(
        'INSERT INTO "c2c_msg_table" VALUES (?, ?, ?, ?, ?, ?, ?)',
        [
            ("1001", "u_friend", "u_friend", "12345", "12345", 1700000100, ask_blob),
            ("1002", "u_me", "u_friend", "12345", "30001", 1700000101, text_blob),
            ("1003", "u_friend", "u_friend", "12345", "12345", 0, None),  # 无时间，应跳过
        ],
    )
    conn.executemany(
        'INSERT INTO "group_msg_table" VALUES (?, ?, ?, ?, ?, ?, ?)',
        [
            ("2001", "u_member", "g_100", "100", "40002", 1700000102, image_blob),
            ("2002", "u_member", "g_100", "100", "40002", 1700000103, meeting_blob),
            ("2003", "u_me", "g_100", "100", "30001", 1700000104, group_blob),
            ("2004", "u_member", "g_100", "100", "40002", 1700000105, QQ_CARD_BLOB),
        ],
    )


def _make_plain_qq(directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    msg = sqlite3.connect(str(directory / "nt_msg.db"))
    _fill_qq_tables(msg)
    msg.commit()
    msg.close()

    fts = sqlite3.connect(str(directory / "buddy_msg_fts.db"))
    fts.execute('CREATE TABLE "buddy_msg_fts" ("40001" TEXT, "41701" TEXT)')
    fts.execute('INSERT INTO "buddy_msg_fts" VALUES (?, ?)', ("1001", "FTS 里的私聊文字"))
    fts.commit()
    fts.close()

    gfts = sqlite3.connect(str(directory / "group_msg_fts.db"))
    gfts.execute('CREATE TABLE "group_msg_fts" ("40001" TEXT, "41701" TEXT)')
    gfts.execute('INSERT INTO "group_msg_fts" VALUES (?, ?)', ("2002", "FTS 里的群聊文字"))
    # 索引库对卡片消息只存占位符，导入时必须让位给 protobuf 里的真正文。
    gfts.execute('INSERT INTO "group_msg_fts" VALUES (?, ?)', ("2004", "[Markdown]"))
    gfts.commit()
    gfts.close()

    prof = sqlite3.connect(str(directory / "profile_info.db"))
    prof.execute('CREATE TABLE "profile_info_v6" ("1000" TEXT, "1002" TEXT, "20002" TEXT)')
    prof.executemany(
        'INSERT INTO "profile_info_v6" VALUES (?, ?, ?)',
        [("u_me", "30001", "我自己"), ("u_friend", "12345", "好友小王")],
    )
    prof.commit()
    prof.close()

    grp = sqlite3.connect(str(directory / "group_info.db"))
    grp.execute('CREATE TABLE "group_detail_info_ver1" ("60001" TEXT, "60007" TEXT)')
    grp.execute(
        'CREATE TABLE "group_member3" ("60001" TEXT, "1000" TEXT, "64003" TEXT, "20002" TEXT)'
    )
    grp.execute('INSERT INTO "group_detail_info_ver1" VALUES (?, ?)', ("g_100", "项目讨论组"))
    grp.execute(
        'INSERT INTO "group_member3" VALUES (?, ?, ?, ?)', ("g_100", "u_member", "小李", "")
    )
    grp.commit()
    grp.close()
    return directory


def _make_plain_wechat(directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    contact = sqlite3.connect(str(directory / "contact.db"))
    contact.execute("CREATE TABLE contact (username TEXT, alias TEXT, remark TEXT, nick_name TEXT)")
    contact.executemany(
        "INSERT INTO contact VALUES (?, ?, ?, ?)",
        [
            ("wxid_friend", "f_alias", "老同学", "阿明"),
            ("wxid_me", "", "", "我"),
            ("chat_room_001@chatroom", "", "", "项目群"),
        ],
    )
    entry = _pb_bytes(1, b"wxid_friend") + _pb_bytes(2, "小明同学".encode("utf-8"))
    contact.execute("CREATE TABLE chat_room (username TEXT, ext_buffer BLOB)")
    contact.execute(
        "INSERT INTO chat_room VALUES (?, ?)",
        ("chat_room_001@chatroom", _pb_bytes(1, entry)),
    )
    contact.commit()
    contact.close()

    shard = sqlite3.connect(str(directory / "message_0.db"))
    shard.execute("CREATE TABLE Name2Id (user_name TEXT)")
    shard.executemany(
        "INSERT INTO Name2Id (rowid, user_name) VALUES (?, ?)",
        [(1, "wxid_friend"), (2, "wxid_me")],
    )

    def table_for(username: str) -> str:
        return "Msg_" + hashlib.md5(username.encode("utf-8")).hexdigest()

    friend_table = table_for("wxid_friend")
    group_table = table_for("chat_room_001@chatroom")
    for name in (friend_table, group_table):
        shard.execute(
            f'CREATE TABLE "{name}" (create_time INTEGER, sort_seq INTEGER, '
            "real_sender_id INTEGER, local_type INTEGER, message_content, "
            "WCDB_CT_message_content INTEGER)"
        )
    compressed = zstandard.ZstdCompressor().compress("压缩过的长消息，看看能不能解开".encode("utf-8"))
    shard.executemany(
        f'INSERT INTO "{friend_table}" VALUES (?, ?, ?, ?, ?, ?)',
        [
            (1700000200, 1, 1, 1, "在吗？明天有空吗", 0),
            (1700000201, 1, 2, 1, "有的，几点？", 0),
            (1700000202, 1, 1, 1, compressed, 4),
            (1700000203, 1, 1, 3, "<img src='x'>", 0),
            (1700000204, 1, 1, 49, "<msg><appmsg><title>一篇文章</title></appmsg></msg>", 0),
            (1700000205, 1, 1, 10000, "对方撤回了一条消息", 0),
        ],
    )
    shard.executemany(
        f'INSERT INTO "{group_table}" VALUES (?, ?, ?, ?, ?, ?)',
        [
            (1700000300, 1, 1, 1, "wxid_friend:\n群里大家好", 0),
            (1700000301, 1, 2, 1, "收到", 0),
        ],
    )
    shard.commit()
    shard.close()

    # 第二个分片：同一会话表名、rowid 重新从 1 开始（旧/新历史分片并存）。
    newer = sqlite3.connect(str(directory / "message_1.db"))
    newer.execute("CREATE TABLE Name2Id (user_name TEXT)")
    newer.executemany(
        "INSERT INTO Name2Id (rowid, user_name) VALUES (?, ?)",
        [(1, "wxid_friend"), (2, "wxid_me")],
    )
    newer.execute(
        f'CREATE TABLE "{friend_table}" (create_time INTEGER, sort_seq INTEGER, '
        "real_sender_id INTEGER, local_type INTEGER, message_content, "
        "WCDB_CT_message_content INTEGER)"
    )
    newer.executemany(
        f'INSERT INTO "{friend_table}" VALUES (?, ?, ?, ?, ?, ?)',
        [
            (1700000400, 1, 1, 1, "第二个分片里的新消息", 0),
            (1700000401, 1, 2, 1, "我也在", 0),
        ],
    )
    newer.commit()
    newer.close()
    return directory


def assert_plain_matches(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    try:
        rows = conn.execute("SELECT id, body FROM messages ORDER BY id").fetchall()
        assert rows == ROWS, f"明文内容不一致: {rows}"
    finally:
        conn.close()


def main() -> int:
    checks: list[str] = []
    # Windows keeps the archive file locked while the cached connection lives;
    # a failing assertion must still surface instead of a cleanup PermissionError.
    with tempfile.TemporaryDirectory(prefix="cw-sidecar-", ignore_cleanup_errors=True) as tmp:
        base = Path(tmp)

        pass_db = base / "pass.db"
        create_encrypted(pass_db, f"'{PASSPHRASE}'")
        info = verify_key(str(pass_db), passphrase=PASSPHRASE)
        assert info["ok"] and "messages" in info["tables"]
        checks.append("口令验证通过")

        try:
            verify_key(str(pass_db), passphrase="wrong-password")
        except Exception:
            checks.append("错误口令被拒绝")
        else:
            raise AssertionError("错误口令竟然通过了验证")

        raw_db = base / "raw.db"
        create_encrypted(raw_db, f"\"x'{RAW_KEY}'\"")
        salt = raw_db.read_bytes()[:16].hex()
        info = verify_key(str(raw_db), raw_key=RAW_KEY + salt)
        assert info["ok"]
        checks.append("96 位 raw key（密钥+salt）验证通过")

        info = verify_key(str(raw_db), raw_key=RAW_KEY)
        assert info["ok"]
        checks.append("64 位 raw key 自动拼接文件头 salt")

        out = base / "plain" / "messages.db"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"old output must only be replaced after success")
        source_before = raw_db.read_bytes()
        decrypt_database(str(raw_db), str(out), raw_key=RAW_KEY)
        assert raw_db.read_bytes() == source_before
        assert_plain_matches(out)
        checks.append("sqlcipher_export 导出的明文库内容一致")

        tables = list_tables(str(out))
        assert tables["tables"][0]["name"] == "messages"
        assert tables["tables"][0]["rows"] == len(ROWS)
        checks.append("明文库表结构与行数可读")

        inventory = probe_path(str(base))
        assert len(inventory["files"]) == 3
        encrypted = {Path(item["path"]).name: item["encrypted"] for item in inventory["files"]}
        assert encrypted == {"pass.db": True, "raw.db": True, "messages.db": False}
        checks.append("只读探测正确区分加密库与明文库")

        protected = base / "protected.txt"
        protected.write_bytes(b"do not delete")
        try:
            decrypt_database(str(pass_db), str(protected), passphrase="wrong-password")
        except Exception:
            pass
        else:
            raise AssertionError("错误口令不应进入导出阶段")
        assert protected.read_bytes() == b"do not delete"
        checks.append("错误密钥不会删除或截断已有输出文件")

        export_dir = base / "export"
        result = export_tables(str(out), str(export_dir), fmt="csv")
        csv_path = Path(result["files"][0]["path"])
        with csv_path.open(encoding="utf-8-sig", newline="") as stream:
            csv_rows = list(csv.reader(stream))
        assert csv_rows[0] == ["id", "body"]
        assert [tuple(row) for row in csv_rows[1:]] == ROWS
        checks.append("CSV 导出与原始消息逐行一致")

        result = export_tables(str(out), str(export_dir), fmt="jsonl")
        jsonl_path = Path(result["files"][0]["path"])
        records = [
            json.loads(line)
            for line in jsonl_path.read_text(encoding="utf-8").splitlines()
        ]
        assert [(record["id"], record["body"]) for record in records] == ROWS
        checks.append("JSONL 导出保留字段名与中文内容")

        for fmt in ("html", "json", "txt", "markdown"):
            result = export_tables(str(out), str(export_dir), fmt=fmt)
            exported = Path(result["files"][0]["path"])
            text = exported.read_text(encoding="utf-8")
            assert "你好，世界" in text and "second message" in text
            if fmt == "json":
                assert len(json.loads(text)) == len(ROWS)
            elif fmt == "txt":
                with exported.open(encoding="utf-8", newline="") as stream:
                    assert len(list(csv.reader(stream, delimiter="\t"))) == len(ROWS) + 1
            elif fmt == "html":
                assert "<meta charset=\"utf-8\">" in text and "<table>" in text
            else:
                assert "| id | body |" in text
        checks.append("HTML / JSON / TXT / Markdown 导出内容与原始消息一致")

        hostile_db = base / "hostile.db"
        hostile = sqlite3.connect(str(hostile_db))
        hostile.execute('CREATE TABLE messages ("=header" TEXT, body TEXT)')
        hostile.executemany(
            "INSERT INTO messages VALUES (?, ?)",
            [("safe", "<img src=x onerror=alert(1)>"), ("safe", "=1+1")],
        )
        hostile.commit()
        hostile.close()
        markdown_result = export_tables(str(hostile_db), str(export_dir), fmt="markdown")
        markdown_text = Path(markdown_result["files"][0]["path"]).read_text(encoding="utf-8")
        assert "&lt;img" in markdown_text and "<img" not in markdown_text
        original_csv = csv_path.read_bytes()
        hostile_csv = export_tables(str(hostile_db), str(export_dir), fmt="csv")
        hostile_path = Path(hostile_csv["files"][0]["path"])
        assert hostile_path != csv_path and csv_path.read_bytes() == original_csv
        with hostile_path.open(encoding="utf-8-sig", newline="") as stream:
            hostile_rows = list(csv.reader(stream))
        assert hostile_rows[0][0] == "'=header"
        assert hostile_rows[2][1] == "'=1+1"
        checks.append("恶意 HTML / 公式被中和，同名导出不覆盖旧文件")

        archive_db = base / "archive" / "workbench.db"
        items = [
            {
                "conversationExternalId": "conv-1",
                "conversationTitle": "文件传输助手",
                "externalId": f"msg-{index}",
                "senderName": "我",
                "sentAt": 1700000000000 + index,
                "kind": "text",
                "body": body,
                "rawPayload": {"id": f"msg-{index}"},
            }
            for index, (_, body) in enumerate(ROWS)
        ]
        first = archive_ingest(str(archive_db), "wechat", "wxid_test", items)
        assert first["inserted"] == len(ROWS)
        second = archive_ingest(str(archive_db), "wechat", "wxid_test", items)
        assert second["inserted"] == 0
        checks.append("归档导入幂等：重复批次不产生重复消息")

        conversations = archive_conversations(str(archive_db))["conversations"]
        assert conversations[0]["messageCount"] == len(ROWS)
        messages = archive_messages(str(archive_db), conversations[0]["id"])["messages"]
        assert [message["body"] for message in messages] == [body for _, body in ROWS]
        checks.append("归档会话与消息可按时间序读回")

        hits = archive_search(str(archive_db), "second")["messages"]
        assert len(hits) == 1 and hits[0]["body"] == "second message"
        assert archive_search(str(archive_db), "second", source="qq")["messages"] == []
        assert len(archive_search(str(archive_db), "second", source="wechat")["messages"]) == 1
        assert archive_search(str(archive_db), 'second" OR')["messages"] == []
        archive_export = export_tables(
            str(archive_db),
            str(base / "archive-export"),
            tables=["conversations", "messages"],
            fmt="jsonl",
        )
        assert {item["table"]: item["rows"] for item in archive_export["files"]} == {
            "conversations": 1,
            "messages": 3,
        }
        checks.append("FTS5 支持正文与来源筛选，统一归档可导出")

        mapped_db = base / "mapped.db"
        conn = sqlite3.connect(str(mapped_db))
        conn.execute(
            "CREATE TABLE chat (id TEXT, talker TEXT, sender TEXT, ts INTEGER, content TEXT)"
        )
        conn.executemany(
            "INSERT INTO chat VALUES (?, ?, ?, ?, ?)",
            [
                ("a1", "friend_01", "我", 1700000000, "第一条"),
                ("a2", "friend_01", "friend_01", 1700000001, "第二条"),
                ("", "friend_01", "我", 1700000002, "空 ID 也应导入"),
            ],
        )
        conn.commit()
        conn.close()
        mapping = {
            "conversation": "talker",
            "sender": "sender",
            "timestamp": "ts",
            "body": "content",
            "messageId": "id",
        }
        mapped = import_table(
            str(archive_db), str(mapped_db), "chat", "qq", "qq_10001", mapping
        )
        assert mapped["inserted"] == 3
        repeated = import_table(
            str(archive_db), str(mapped_db), "chat", "qq", "qq_10001", mapping
        )
        assert repeated["inserted"] == 0
        qq_conversations = archive_conversations(str(archive_db), "qq")["conversations"]
        assert qq_conversations[0]["title"] == "friend_01"
        assert qq_conversations[0]["messageCount"] == 3
        checks.append("通用列映射导入可用，空 ID 回退 rowid 且重复导入去重")

        # --- v2 regressions: Chinese search, per-conversation identity, audit ---
        zh_db = base / "zh" / "workbench.db"
        zh_items = [
            {
                "conversationExternalId": "conv-zh-1",
                "conversationTitle": "项目群",
                "externalId": "z1",
                "senderName": "小林",
                "sentAt": 1700000200000,
                "kind": "text",
                "body": "明天下午三点见，记得带上资料",
                "rawPayload": {},
            },
            {
                "conversationExternalId": "conv-zh-1",
                "conversationTitle": "项目群",
                "externalId": "z2",
                "senderName": "我",
                "sentAt": 1700000300000,
                "kind": "text",
                "body": "好的，明天见",
                "rawPayload": {},
            },
        ]
        archive_ingest(str(zh_db), "wechat", "wxid_zh", zh_items)
        assert len(archive_search(str(zh_db), "明天")["messages"]) == 2
        assert len(archive_search(str(zh_db), "下午三")["messages"]) == 1
        assert len(archive_search(str(zh_db), "带上资料")["messages"]) == 1
        assert archive_search(str(zh_db), "完全不相干的词")["messages"] == []
        checks.append("中文检索：2 字走子串兜底、3 字以上走 trigram 索引")

        dup_items = [
            {
                "conversationExternalId": "conv-a",
                "conversationTitle": "会话 A",
                "externalId": "same-id",
                "senderName": "甲",
                "sentAt": 1700000400000,
                "kind": "text",
                "body": "会话 A 的内容",
                "rawPayload": {},
            },
            {
                "conversationExternalId": "conv-b",
                "conversationTitle": "会话 B",
                "externalId": "same-id",
                "senderName": "乙",
                "sentAt": 1700000500000,
                "kind": "text",
                "body": "会话 B 的内容",
                "rawPayload": {},
            },
        ]
        dup_result = archive_ingest(str(zh_db), "wechat", "wxid_zh", dup_items)
        assert dup_result["inserted"] == 2, dup_result
        assert len(archive_search(str(zh_db), "会话")["messages"]) == 2
        checks.append("跨会话复用同一平台消息 ID 不再互相覆盖")

        edited = dict(zh_items[0], body="明天下午三点见，资料改成线上共享")
        updated_result = archive_ingest(str(zh_db), "wechat", "wxid_zh", [edited])
        assert updated_result["inserted"] == 0 and updated_result["updated"] == 1
        assert len(archive_search(str(zh_db), "线上共享")["messages"]) == 1
        assert archive_search(str(zh_db), "带上资料")["messages"] == []
        repeat = archive_ingest(str(zh_db), "wechat", "wxid_zh", [edited])
        assert repeat["inserted"] == 0 and repeat["updated"] == 0
        checks.append("重导更新正文并同步全文索引，未变更的行不计数")

        try:
            archive_ingest(
                str(zh_db),
                "wechat",
                "wxid_zh",
                [{"conversationExternalId": "conv-a", "externalId": "broken", "body": "缺时间"}],
            )
        except Exception:
            pass
        else:
            raise AssertionError("缺少 sentAt 的条目本应失败")
        latest = archive_batches(str(zh_db))["batches"][0]
        assert latest["status"] == "error" and "sentAt" in (latest["error"] or ""), latest
        checks.append("失败批次留下可追溯的 error 审计记录")

        assert _to_ms(1700000000) == 1700000000000
        assert _to_ms(1700000000123) == 1700000000123
        assert _to_ms(1700000000123456) == 1700000000123
        assert _to_ms(20240131) == 1706659200000
        assert _to_ms("2024-01-31 08:00:00") == 1706688000000
        for bad in (None, "", "not-a-date", 0, -5, 999999999999999999):
            try:
                _to_ms(bad)
            except RowError:
                continue
            raise AssertionError(f"坏时间戳本应被拒绝: {bad!r}")
        checks.append("时间戳识别秒/毫秒/微秒/YYYYMMDD/ISO，坏值被拒绝")

        skip_db = base / "skip.db"
        conn = sqlite3.connect(str(skip_db))
        conn.execute("CREATE TABLE chat (id TEXT, talker TEXT, ts TEXT, content TEXT)")
        conn.executemany(
            "INSERT INTO chat VALUES (?, ?, ?, ?)",
            [
                ("k1", "friend_02", "1700000000", "第一条可用"),
                ("k2", "friend_02", "not-a-time", "坏时间应被跳过"),
                ("k3", "friend_02", "1700000001", "第二条可用"),
            ],
        )
        conn.commit()
        conn.close()
        skipped_result = import_table(
            str(zh_db),
            str(skip_db),
            "chat",
            "qq",
            "qq_skip",
            {"conversation": "talker", "timestamp": "ts", "body": "content", "messageId": "id"},
        )
        assert skipped_result["inserted"] == 2 and skipped_result["skipped"] == 1
        assert skipped_result["skippedReasons"]
        checks.append("单行坏时间只跳过该行并回报原因，不中断整表导入")

        legacy_db = base / "legacy" / "workbench.db"
        legacy_db.parent.mkdir(parents=True, exist_ok=True)
        legacy = sqlite3.connect(str(legacy_db))
        legacy.executescript(
            """
            CREATE TABLE import_batches (
              id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, account_id TEXT NOT NULL,
              started_at INTEGER NOT NULL, finished_at INTEGER,
              status TEXT NOT NULL DEFAULT 'running', message_count INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE raw_events (
              id INTEGER PRIMARY KEY AUTOINCREMENT, batch_id INTEGER NOT NULL, source TEXT NOT NULL,
              account_id TEXT NOT NULL, external_id TEXT NOT NULL, payload TEXT NOT NULL,
              created_at INTEGER NOT NULL, UNIQUE (source, account_id, external_id));
            CREATE TABLE conversations (
              id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, account_id TEXT NOT NULL,
              external_id TEXT NOT NULL, title TEXT NOT NULL, message_count INTEGER NOT NULL DEFAULT 0,
              last_message_at INTEGER, UNIQUE (source, account_id, external_id));
            CREATE TABLE messages (
              id INTEGER PRIMARY KEY AUTOINCREMENT, batch_id INTEGER NOT NULL,
              conversation_id INTEGER NOT NULL, source TEXT NOT NULL, account_id TEXT NOT NULL,
              external_id TEXT NOT NULL, sender_name TEXT NOT NULL, sent_at INTEGER NOT NULL,
              kind TEXT NOT NULL, body TEXT NOT NULL, UNIQUE (source, account_id, external_id));
            CREATE VIRTUAL TABLE messages_fts USING fts5(body, content='messages', content_rowid='id');
            CREATE TRIGGER messages_ai AFTER INSERT ON messages BEGIN
              INSERT INTO messages_fts(rowid, body) VALUES (new.id, new.body); END;
            """
        )
        legacy.execute(
            "INSERT INTO conversations (source, account_id, external_id, title, message_count, last_message_at)"
            " VALUES ('wechat', 'wxid_old', 'old-conv', '老会话', 1, 1700000000000)"
        )
        legacy.execute(
            "INSERT INTO messages (batch_id, conversation_id, source, account_id, external_id,"
            " sender_name, sent_at, kind, body) VALUES"
            " (1, 1, 'wechat', 'wxid_old', 'old-1', '老友', 1700000000000, 'text', '老归档里的中文消息')"
        )
        legacy.commit()
        legacy.close()
        assert len(archive_search(str(legacy_db), "中文消息")["messages"]) == 1
        migrated = sqlite3.connect(str(legacy_db))
        assert migrated.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        migrated.close()
        checks.append("旧版归档自动迁移到 v2 并重建可用的中文索引")

        short_db = base / "short.db"
        create_encrypted(short_db, f"\"x'{RAW_KEY[:32]}'\"")
        assert verify_key(str(short_db), raw_key=RAW_KEY[:32])["ok"]
        checks.append("32 位 raw key（16 字节，QQ NT 形态）可直接使用")

        archive_export_v2 = export_tables(
            str(zh_db),
            str(base / "archive-export-v2"),
            tables=["conversations", "messages", "raw_events"],
            fmt="jsonl",
        )
        assert {item["table"] for item in archive_export_v2["files"]} == {
            "conversations",
            "messages",
            "raw_events",
        }
        checks.append("统一归档导出包含原始事件表，不再只导出投影结果")

        archive_clear(str(zh_db))
        assert not zh_db.exists()
        checks.append("清空归档会删除库文件与 WAL 旁文件")

        # 微信与 QQ 是两个独立模块：只清一个来源，另一个必须原样保留。
        split_db = base / "split" / "workbench.db"
        archive_ingest(
            str(split_db),
            "wechat",
            "wxid_me",
            [
                {
                    "conversationExternalId": "c2c:wxid_friend",
                    "conversationTitle": "微信好友",
                    "externalId": "wx-1",
                    "senderName": "好友",
                    "sentAt": 1700000200,
                    "kind": "text",
                    "body": "微信这条要留下",
                    "rawPayload": {},
                }
            ],
        )
        archive_ingest(
            str(split_db),
            "qq",
            "30001",
            [
                {
                    "conversationExternalId": "c2c:u_friend",
                    "conversationTitle": "QQ 好友",
                    "externalId": "qq-1",
                    "senderName": "好友",
                    "sentAt": 1700000300,
                    "kind": "text",
                    "body": "QQ 这条要被清掉",
                    "rawPayload": {},
                }
            ],
        )
        cleared = archive_clear(str(split_db), "qq")
        assert cleared["deleted"]["messages"] == 1, cleared
        assert archive_search(str(split_db), "微信这条")["messages"], "微信备份被误删"
        assert not archive_search(str(split_db), "QQ 这条")["messages"], cleared
        assert split_db.exists()
        checks.append("按来源清空备份：只删所选客户端，另一个模块不受影响")

        proc = subprocess.run(
            [
                sys.executable,
                str(Path(__file__).with_name("main.py")),
                "--request",
                json.dumps({"id": 1, "op": "tables", "args": {"db": str(out)}}),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        payload = json.loads(proc.stdout.strip().splitlines()[-1])
        assert payload["ok"] and payload["result"]["tables"][0]["rows"] == len(ROWS)
        checks.append("JSON 请求协议可用")

        # --- 自动读取密钥 -------------------------------------------------
        # A real child process holds the key string in its own memory; the
        # scanner has to find it there and prove it against the database.
        if sys.platform == "win32":
            key_db = Path(tmp) / "keytarget.db"
            create_encrypted(key_db, f"\"x'{RAW_KEY}'\"")
            holder = subprocess.Popen(
                [sys.executable, "-c", f"import time\nsecret = \"x'{RAW_KEY}'\"\ntime.sleep(60)"]
            )
            try:
                time.sleep(1.5)
                recovered = recover_key(
                    str(key_db), process=str(holder.pid), budget_mb=128, timeout_s=40
                )
                assert recovered["ok"], recovered
                assert recovered["key"].lower().startswith(RAW_KEY[:32]), recovered.get("key")
                assert recovered["profile"], recovered
                checks.append("自动读取密钥：从进程内存取到并验证")
            finally:
                holder.terminate()
                holder.wait(timeout=10)

            blank = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
            try:
                time.sleep(1.0)
                missed = recover_key(
                    str(key_db), process=str(blank.pid), budget_mb=32, timeout_s=20, deep=False
                )
                assert missed["ok"] is False, missed
                assert missed.get("reason"), missed
                checks.append("自动读取密钥：未命中时返回可读原因")
            finally:
                blank.terminate()
                blank.wait(timeout=10)

            plain_db = Path(tmp) / "not-encrypted.db"
            sqlite3.connect(str(plain_db)).execute("CREATE TABLE t (x TEXT)")
            try:
                recover_key(str(plain_db), budget_mb=8)
                raise AssertionError("明文库不应被当作加密库扫描")
            except SidecarError as exc:
                assert "没有加密" in str(exc), str(exc)
                checks.append("自动读取密钥：明文库直接拒绝")

            qq_key_db = Path(tmp) / "keytarget_qq.db"
            create_qq_encrypted(qq_key_db, QQ_RAW_KEY, _fill_qq_tables)
            qq_salt = qq_key_db.read_bytes()[QQ_HEADER_SIZE : QQ_HEADER_SIZE + 16].hex()
            holder = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    'import time\nsecret = "x\'%s%s\'"\ntime.sleep(60)' % (QQ_RAW_KEY, qq_salt),
                ]
            )
            try:
                time.sleep(1.5)
                outcome = recover_keys_for_dbs(
                    [str(qq_key_db)],
                    source="qq",
                    budget_mb=128,
                    timeout_s=40,
                    process=str(holder.pid),
                )
                hit = outcome["keys"].get(str(qq_key_db))
                assert hit and hit["profile"] == "QQ NT", outcome
                assert hit["key"].lower() == QQ_RAW_KEY.lower(), hit
                checks.append("自动读取密钥（QQ NT 多库接口）：按 salt 匹配并验证 QQ 参数通过")
            finally:
                holder.terminate()
                holder.wait(timeout=10)

        # --- QQ NT 头剥离、参数与自动导入 ---------------------------------
        qq_target = base / "qq-encrypted" / "nt_msg.db"
        qq_target.parent.mkdir(parents=True, exist_ok=True)
        create_qq_encrypted(qq_target, QQ_RAW_KEY, _fill_qq_tables)
        assert qq_header_size(qq_target) == QQ_HEADER_SIZE
        assert qq_header_size(out) == 0
        qq_info = verify_key(str(qq_target), raw_key=QQ_RAW_KEY, source="qq")
        assert qq_info["ok"] and qq_info["profile"] == "QQ NT", qq_info
        qq_out = base / "qq-plain" / "nt_msg.db"
        qq_plain_result = decrypt_database(
            str(qq_target), str(qq_out), raw_key=QQ_RAW_KEY, source="qq"
        )
        assert qq_plain_result["profile"] == "QQ NT", qq_plain_result
        conn = sqlite3.connect(str(qq_out))
        try:
            assert conn.execute('SELECT count(*) FROM "c2c_msg_table"').fetchone()[0] == 3
            assert conn.execute('SELECT count(*) FROM "group_msg_table"').fetchone()[0] == 4
        finally:
            conn.close()
        stripped = prepare_source(qq_target, base / "qq-stripped")
        assert stripped.read_bytes()[:16] != b"SQLite header 3\x00"
        assert qq_target.stat().st_size == stripped.stat().st_size + QQ_HEADER_SIZE
        checks.append("QQ NT：识别并剥离 1024 字节头，按 kdf_iter=4000/HMAC_SHA1 解密成功")

        assert decode_body(_pb_int(45002, 1) + _pb_bytes(45101, "内联".encode("utf-8"))) == (
            1,
            "内联",
        )
        assert decode_body(_pb_int(45002, 2)) == (2, "")
        assert decode_body(None) == (None, "")
        card_type, card_text = decode_body(QQ_CARD_BLOB)
        assert card_type == 14 and card_text == "[QQ闪传] 会议材料.pdf", (card_type, card_text)
        assert markdown_to_text("# 通知\\n\\n- 时间：**周三**") == "通知\n时间：周三"
        checks.append("QQ 40800 protobuf 能取到内容类型、内联文本与卡片正文")

        qq_plain_dir = _make_plain_qq(base / "qq-src")
        qq_archive = base / "qq-import" / "workbench.db"
        qq_imported = import_qq(str(qq_archive), "30001", str(qq_plain_dir))
        assert qq_imported["conversations"] == 2 and qq_imported["inserted"] == 6, qq_imported
        assert qq_imported["skipped"] == 1 and qq_imported["updated"] == 0, qq_imported
        qq_titles = {
            item["title"]: item["messageCount"]
            for item in archive_conversations(str(qq_archive), "qq")["conversations"]
        }
        assert qq_titles == {"好友小王": 2, "项目讨论组": 4}, qq_titles
        card_hits = archive_search(str(qq_archive), "会议材料")["messages"]
        assert len(card_hits) == 1 and card_hits[0]["body"] == "[QQ闪传] 会议材料.pdf", card_hits
        assert not archive_search(str(qq_archive), "Markdown")["messages"]
        qq_hits = archive_search(str(qq_archive), "老地方")["messages"]
        assert len(qq_hits) == 1 and qq_hits[0]["senderName"] == "我", qq_hits
        assert len(archive_search(str(qq_archive), "私聊文字")["messages"]) == 1
        assert len(archive_search(str(qq_archive), "群聊文字")["messages"]) == 1
        image_hit = archive_search(str(qq_archive), "图片")["messages"]
        assert len(image_hit) == 1 and image_hit[0]["kind"] == "image", image_hit
        assert image_hit[0]["senderName"] == "小李", image_hit
        assert qq_hits[0].get("senderKey") == "u_me", qq_hits
        assert image_hit[0].get("senderKey") == "u_member", image_hit
        qq_again = import_qq(str(qq_archive), "30001", str(qq_plain_dir))
        assert qq_again["inserted"] == 0 and qq_again["updated"] == 0, qq_again
        checks.append("QQ 导入：昵称/群名/群名片、FTS 优先与内联回退、占位符、重导幂等")

        # --- 微信 4.x 导入 ------------------------------------------------
        sample_ext = _pb_bytes(
            1, _pb_bytes(1, b"wxid_friend") + _pb_bytes(2, "小明同学".encode("utf-8"))
        )
        assert _parse_chatroom_ext(sample_ext) == {"wxid_friend": "小明同学"}
        checks.append("微信群昵称扩展字段（protobuf）解析正确")

        wechat_plain_dir = _make_plain_wechat(base / "wechat-src")
        wechat_archive = base / "wechat-import" / "workbench.db"
        wechat_imported = import_wechat(str(wechat_archive), "wxid_me", str(wechat_plain_dir))
        assert wechat_imported["conversations"] == 2, wechat_imported
        assert wechat_imported["inserted"] == 10, wechat_imported
        assert wechat_imported["updated"] == 0, wechat_imported
        assert any("非文字" in warning for warning in wechat_imported["warnings"]), wechat_imported
        wechat_titles = {
            item["title"]: item["messageCount"]
            for item in archive_conversations(str(wechat_archive), "wechat")["conversations"]
        }
        assert wechat_titles == {"老同学": 8, "项目群": 2}, wechat_titles
        assert len(archive_search(str(wechat_archive), "压缩过")["messages"]) == 1
        assert len(archive_search(str(wechat_archive), "第二个分片")["messages"]) == 1
        assert len(archive_search(str(wechat_archive), "在吗")["messages"]) == 1
        group_hit = archive_search(str(wechat_archive), "群里大家好")["messages"]
        assert len(group_hit) == 1 and group_hit[0]["senderName"] == "小明同学", group_hit
        assert group_hit[0].get("senderKey") == "wxid_friend", group_hit
        self_hit = archive_search(str(wechat_archive), "我也在")["messages"]
        assert self_hit and self_hit[0].get("senderKey") == "wxid_me", self_hit
        link_hit = archive_search(str(wechat_archive), "一篇文章")["messages"]
        assert len(link_hit) == 1 and link_hit[0]["kind"] == "link", link_hit
        assert link_hit[0]["body"] == "[链接] 一篇文章", link_hit
        wechat_again = import_wechat(str(wechat_archive), "wxid_me", str(wechat_plain_dir))
        assert wechat_again["inserted"] == 0 and wechat_again["updated"] == 0, wechat_again
        checks.append(
            "微信 4.x 导入：md5 表反查会话、发送者映射、zstd 解压、群昵称、链接标题、"
            "跨分片同名表不互相覆盖"
        )

        export_dir = base / "chat-exports"
        old_friend = next(
            item
            for item in archive_conversations(str(wechat_archive), "wechat")["conversations"]
            if item["title"] == "老同学"
        )
        html_export = export_chats(
            str(wechat_archive), str(export_dir), "html", [str(old_friend["id"])]
        )
        assert html_export["messages"] == 8 and html_export["conversations"] == 1, html_export
        html_text = Path(html_export["files"][0]["path"]).read_text(encoding="utf-8")
        assert "压缩过" in html_text and old_friend["title"] in html_text, "HTML 导出缺少聊天标题或内容"
        csv_export = export_chats(
            str(wechat_archive), str(export_dir), "csv", [str(old_friend["id"])]
        )
        csv_path = Path(csv_export["files"][0]["path"])
        assert csv_export["messages"] == 8, csv_export
        with csv_path.open(encoding="utf-8-sig", newline="") as stream:
            csv_rows = list(csv.reader(stream))
        assert len(csv_rows) == 9 and csv_rows[0][0] == "聊天", csv_rows[:2]
        checks.append("按聊天导出：只导出选中的聊天，HTML 内容完整、CSV 带 BOM 且行数正确")

        # --- 按内容类型导出：文字 / 语音 / 表情 / 图片 分开勾选 --------------
        assert (
            describe_non_text(34, '<msg><voicemsg voicelength="3200" endflag="1"/></msg>')
            == "[语音] 3 秒"
        )
        assert describe_non_text(34, '<msg><voicemsg length="2513"/></msg>') == "[语音] 3 秒"
        assert describe_non_text(43, '<msg><videomsg playlength="12"/></msg>') == "[视频] 12 秒"
        assert (
            describe_non_text(
                48, '<msg><location x="39.9" y="116.3" poiname="望京SOHO"/></msg>'
            )
            == "[位置] 望京SOHO"
        )
        assert (
            describe_non_text(42, '<msg username="wxid_x" nickname="张三"/>') == "[名片] 张三"
        )
        assert describe_non_text(34, "<msg/>") == ""
        assert (
            plain_system_text('当前为客服聊天<a href="https://x/y">了解更多</a>')
            == "当前为客服聊天了解更多"
        )
        checks.append("语音/视频时长、位置地名、名片主人从消息体里解析出来，系统通知去掉 HTML")

        only_image = export_chats(
            str(wechat_archive), str(export_dir), "txt", [str(old_friend["id"])], kinds=["image"]
        )
        assert only_image["messages"] == 1, only_image
        image_text = Path(only_image["files"][0]["path"]).read_text(encoding="utf-8")
        assert image_text.count("[图片]") == 1, image_text
        only_link = export_chats(
            str(wechat_archive), str(export_dir), "csv", [str(old_friend["id"])], kinds=["link"]
        )
        assert only_link["messages"] == 1, only_link
        text_only = export_chats(
            str(wechat_archive), str(export_dir), "json", [str(old_friend["id"])], kinds=["text"]
        )
        assert text_only["messages"] == 5, text_only
        try:
            export_chats(
                str(wechat_archive), str(export_dir), "json", [str(old_friend["id"])], kinds=[]
            )
        except SidecarError as exc:
            assert "至少" in str(exc), str(exc)
        else:
            raise AssertionError("一个内容都没勾选时应当报错，而不是导出空文件")
        checks.append("按内容类型导出：只写入勾选的类别，一个都没勾时直接报错")

        # --- 账号隔离：切换账号必须真的换掉可读、可搜索、可导出的范围 -------
        acct_db = base / "accounts" / "workbench.db"

        def _seed(source: str, account: str, conv: str, title: str, ext: str, body: str) -> None:
            archive_ingest(
                str(acct_db),
                source,
                account,
                [
                    {
                        "conversationExternalId": conv,
                        "conversationTitle": title,
                        "externalId": ext,
                        "senderName": "好友",
                        "sentAt": 1700000300000,
                        "kind": "text",
                        "body": body,
                        "rawPayload": {},
                    }
                ],
            )

        _seed("qq", "10001", "c2c:a", "甲账号的聊天", "m1", "甲账号独有内容")
        _seed("qq", "20002", "c2c:b", "乙账号的聊天", "m2", "乙账号独有内容")
        _seed("wechat", "wxid_me", "c2c:w", "微信的聊天", "m3", "微信独有内容")

        only_a = archive_conversations(str(acct_db), "qq", "10001")["conversations"]
        assert [item["title"] for item in only_a] == ["甲账号的聊天"], only_a
        assert only_a[0]["accountId"] == "10001", only_a
        only_b = archive_conversations(str(acct_db), "qq", "20002")["conversations"]
        assert [item["title"] for item in only_b] == ["乙账号的聊天"], only_b
        assert archive_conversations(str(acct_db), "qq", "99999")["conversations"] == []
        assert len(archive_conversations(str(acct_db), "qq")["conversations"]) == 2
        checks.append("按账号列出聊天：只返回该登录的会话，账号不存在时为空")

        assert len(archive_search(str(acct_db), "独有内容", source="qq", accountId="10001")["messages"]) == 1
        assert archive_search(str(acct_db), "乙账号独有", source="qq", accountId="10001")["messages"] == []
        assert archive_search(str(acct_db), "乙账号独有", source="qq", accountId="20002")["messages"]
        assert archive_search(str(acct_db), "甲账号独有", source="wechat")["messages"] == []
        checks.append("按账号搜索：搜索不会越到同一个客户端的其他账号")

        scoped_dir = base / "account-export"
        # 空选择 + 来源/账号：这里以前会把整库（含微信、含其他账号）一起导出。
        scoped = export_chats(
            str(acct_db), str(scoped_dir), "json", None, None, None, "qq", "10001"
        )
        assert scoped["conversations"] == 1 and scoped["messages"] == 1, scoped
        payload = json.loads(Path(scoped["files"][0]["path"]).read_text(encoding="utf-8"))
        bodies = [m["body"] for chat in payload["conversations"] for m in chat["messages"]]
        assert bodies == ["甲账号独有内容"], bodies
        everything = export_chats(str(acct_db), str(scoped_dir), "json")
        assert everything["conversations"] == 3, everything
        checks.append("按账号导出：空选择时只导出该账号，不串到其他账号或微信")

        cleared_acct = archive_clear(str(acct_db), "qq", "10001")
        assert cleared_acct["deleted"]["messages"] == 1, cleared_acct
        assert archive_conversations(str(acct_db), "qq", "20002")["conversations"], "另一个账号被误删"
        assert archive_search(str(acct_db), "乙账号独有")["messages"]
        assert archive_search(str(acct_db), "微信独有")["messages"]
        assert archive_search(str(acct_db), "甲账号独有")["messages"] == []
        checks.append("按账号清空备份：只删该账号，同客户端其他账号与微信都不受影响")

        # --- 一键备份流程（钥匙查找以桩替代，其余走真实解密与入库） ----------
        auto_src = base / "qq-auto-src"
        auto_src.mkdir(parents=True, exist_ok=True)
        create_qq_encrypted(auto_src / "nt_msg.db", QQ_RAW_KEY, _fill_qq_tables)
        seen_calls: list[tuple[list[str], str | None]] = []

        def _fake_recover(paths, source=None, **kwargs):
            seen_calls.append((list(paths), source))
            return {
                "keys": {
                    str(path): {"key": QQ_RAW_KEY, "strategy": "test", "profile": "QQ NT"}
                    for path in paths
                },
                "scannedMb": 0.0,
                "candidates": 1,
                "tried": 1,
                "targets": [],
            }

        original_recover = auto_import.recover_keys_for_dbs
        auto_import.recover_keys_for_dbs = _fake_recover
        try:
            auto_archive = base / "auto-import" / "workbench.db"
            cache_dir = base / "auto-cache"
            auto_result = auto_import.auto_import(
                str(auto_archive), "qq", "30001", str(auto_src), str(cache_dir)
            )
        finally:
            auto_import.recover_keys_for_dbs = original_recover
        assert auto_result["ok"] and auto_result["conversations"] == 2, auto_result
        assert auto_result["messages"] == 6 and auto_result["inserted"] == 6, auto_result
        assert seen_calls and seen_calls[0][1] == "qq", seen_calls
        assert any("图片" in warning for warning in auto_result["warnings"]), auto_result["warnings"]
        assert not (cache_dir / "qq-30001").exists(), "解密用的临时目录应在结束后删除"
        assert len(archive_search(str(auto_archive), "老地方")["messages"]) == 1
        assert len(archive_search(str(auto_archive), "明天一起吃饭")["messages"]) == 1
        empty_dir = base / "qq-empty"
        empty_dir.mkdir(parents=True, exist_ok=True)
        try:
            auto_import.auto_import(
                str(base / "auto-empty" / "workbench.db"),
                "qq",
                "30001",
                str(empty_dir),
                str(cache_dir),
            )
        except SidecarError as exc:
            assert "nt_msg.db" in str(exc), str(exc)
        else:
            raise AssertionError("缺少 nt_msg.db 时本应给出中文提示")
        checks.append("一键备份：取钥匙→快照解密→入库→清理临时明文，缺数据时给出中文提示")

        # --- 快照一致性：不拷 -shm、可选库损坏不挡消息、消息库失败给可重试提示 ---
        snap_src = base / "snap-src"
        snap_src.mkdir(parents=True, exist_ok=True)
        (snap_src / "x.db").write_bytes(b"db-bytes")
        (snap_src / "x.db-wal").write_bytes(b"wal-bytes")
        (snap_src / "x.db-shm").write_bytes(b"shm-bytes")
        snap_dir = base / "snap-out"
        snap_full, snap_consistent = auto_import._snapshot(snap_src / "x.db", snap_dir)
        assert snap_consistent, "静态文件复制出来本应判定为一致"
        assert snap_full.read_bytes() == b"db-bytes"
        assert (snap_dir / "x.db-wal").read_bytes() == b"wal-bytes"
        assert not (snap_dir / "x.db-shm").exists(), "不应复制客户端进程自己的 -shm 索引"
        _snap_again, snap_consistent = auto_import._snapshot(snap_src / "x.db", snap_dir, with_wal=False)
        assert snap_consistent
        assert not (snap_dir / "x.db-wal").exists() and not (snap_dir / "x.db-shm").exists()
        assert (
            auto_import._friendly_data_error(RuntimeError("database disk image is malformed"))
            == "聊天数据快照不完整"
        )

        # 客户端一直在写时，复制出来的快照与源文件必然不同（consistent=False）；
        # 这种快照只要能读就必须继续解密，不能被"必须一致"直接否掉。
        live_src = base / "qq-live-src"
        live_src.mkdir(parents=True, exist_ok=True)
        create_qq_encrypted(live_src / "nt_msg.db", QQ_RAW_KEY, _fill_qq_tables)
        original_snapshot = auto_import._snapshot

        def _busy_snapshot(source, directory, with_wal=True):
            path, _stable = original_snapshot(source, directory, with_wal=with_wal)
            return path, False  # 模拟复制窗口内客户端改写了主库

        auto_import._snapshot = _busy_snapshot
        auto_import.recover_keys_for_dbs = _fake_recover
        try:
            busy_result = auto_import.auto_import(
                str(base / "auto-busy" / "workbench.db"),
                "qq",
                "30001",
                str(live_src),
                str(cache_dir),
            )
        finally:
            auto_import._snapshot = original_snapshot
            auto_import.recover_keys_for_dbs = original_recover
        assert busy_result["ok"] and busy_result["messages"] == 6, busy_result
        checks.append("客户端持续写入时：快照与源文件不同也照常解密，不因“不稳定”直接失败")

        flaky_src = base / "qq-flaky-src"
        flaky_src.mkdir(parents=True, exist_ok=True)
        create_qq_encrypted(flaky_src / "nt_msg.db", QQ_RAW_KEY, _fill_qq_tables)
        (flaky_src / "profile_info.db").write_bytes(b"this is not a database" * 80)
        auto_import.recover_keys_for_dbs = _fake_recover
        try:
            flaky_result = auto_import.auto_import(
                str(base / "auto-flaky" / "workbench.db"),
                "qq",
                "30001",
                str(flaky_src),
                str(cache_dir),
            )
        finally:
            auto_import.recover_keys_for_dbs = original_recover
        assert flaky_result["ok"] and flaky_result["conversations"] == 2, flaky_result
        assert any("附加资料" in warning for warning in flaky_result["warnings"]), flaky_result[
            "warnings"
        ]
        assert not (cache_dir / "qq-30001").exists()

        broken_src = base / "qq-broken-src"
        broken_src.mkdir(parents=True, exist_ok=True)
        (broken_src / "nt_msg.db").write_bytes(b"broken" * 400)
        auto_import.recover_keys_for_dbs = _fake_recover
        try:
            try:
                auto_import.auto_import(
                    str(base / "auto-broken" / "workbench.db"),
                    "qq",
                    "30001",
                    str(broken_src),
                    str(cache_dir),
                )
            except SidecarError as exc:
                assert "nt_msg.db" in str(exc) and "database disk image" not in str(exc), str(exc)
                assert "一键备份" in str(exc) or "损坏" in str(exc), str(exc)
            else:
                raise AssertionError("消息库完全读不出来时应给出中文提示")
        finally:
            auto_import.recover_keys_for_dbs = original_recover
        checks.append("快照不带 -shm 且逐库隔离：可选库损坏只警告，消息库失败给出可重试提示")

        assert _infer_source([r"D:\QQ\nt_db\nt_msg.db"]) == "qq"
        assert _infer_source([r"D:\xwechat_files\wxid_x\db_storage\message\message_0.db"]) == "wechat"
        assert _infer_source([r"C:\data\unknown.db"]) is None
        checks.append("按数据库路径推断客户端来源")

        # --- 头像还原：本地缓存 → 归档 → 会话/导出 -------------------------
        jpeg_blob = b"\xff\xd8\xff\xe0" + b"avatar-jpeg"
        png_blob = b"\x89PNG\r\n\x1a\n" + b"avatar-png"
        assert sniff_mime(jpeg_blob) == "image/jpeg" and sniff_mime(png_blob) == "image/png"
        assert sniff_mime(b"GIF89a...") == "image/gif"
        assert sniff_mime(b"RIFF1234WEBP....") == "image/webp"
        assert qq_avatar_hash("u_demo") == qq_avatar_hash("u_demo") and len(qq_avatar_hash("u_demo")) == 32

        qq_avatar_root = base / "qq-cache" / "nt_data" / "avatar"

        def _seed_qq_avatar(scope: str, identity: str, payload: bytes) -> None:
            digest = qq_avatar_hash(identity)
            target = qq_avatar_root / scope / digest[:2] / f"s_{digest}"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(payload)

        _seed_qq_avatar("user", "u_shared", jpeg_blob)
        _seed_qq_avatar("user", "u_other", png_blob)
        _seed_qq_avatar("group", "888001", png_blob)
        qq_avatar_plain = base / "qq-cache-plain"
        qq_avatar_plain.mkdir(parents=True, exist_ok=True)
        profile_db = sqlite3.connect(str(qq_avatar_plain / "profile_info.db"))
        profile_db.execute('CREATE TABLE profile_info_v6 ("1000" TEXT, "1002" TEXT)')
        profile_db.executemany(
            'INSERT INTO profile_info_v6 VALUES (?, ?)',
            [("u_self", "30001"), ("u_shared", "30001"), ("u_other", "40002")],
        )
        profile_db.commit()
        profile_db.close()
        group_db = sqlite3.connect(str(qq_avatar_plain / "group_info.db"))
        group_db.execute('CREATE TABLE group_avatar ("60001" TEXT)')
        group_db.executemany('INSERT INTO group_avatar VALUES (?)', [("888001",), ("999002",)])
        group_db.commit()
        group_db.close()
        qq_avatar_entries = {
            item["who"]: item
            for item in collect_qq_avatars(base / "qq-cache", qq_avatar_plain)
        }
        assert set(qq_avatar_entries) == {
            "u_self", "u_shared", "30001", "u_other", "40002", "g:888001"
        }, sorted(qq_avatar_entries)
        # 同号另一 NT UID 有缓存时共享给本号所有 UID 与 QQ 号本身
        assert qq_avatar_entries["u_self"]["blob"] == jpeg_blob
        assert qq_avatar_entries["30001"]["blob"] == jpeg_blob
        assert qq_avatar_entries["u_other"]["mime"] == "image/png"
        assert qq_avatar_entries["40002"]["mime"] == "image/png"
        assert qq_avatar_entries["g:888001"]["mime"] == "image/png"
        checks.append("QQ 头像缓存：三重 MD5 命中用户/群文件，同号多 UID 共享，缺失不报错")

        wx_avatar_plain = base / "wx-av-plain"
        wx_avatar_plain.mkdir(parents=True, exist_ok=True)
        wx_avatar_db = sqlite3.connect(str(wx_avatar_plain / "head_image.db"))
        wx_avatar_db.execute(
            "CREATE TABLE head_image (username TEXT, md5 TEXT, image_buffer BLOB, update_time INTEGER)"
        )
        wx_avatar_db.execute(
            "INSERT INTO head_image VALUES (?, '', ?, 0)", ("wxid_friend", png_blob)
        )
        wx_avatar_db.execute(
            "INSERT INTO head_image VALUES (?, '', ?, 0)", ("12345@chatroom", jpeg_blob)
        )
        wx_avatar_db.commit()
        wx_avatar_db.close()
        wx_avatar_entries = {item["who"]: item for item in collect_wechat_avatars(wx_avatar_plain)}
        assert set(wx_avatar_entries) == {"wxid_friend", "12345@chatroom"}, wx_avatar_entries
        assert wx_avatar_entries["wxid_friend"]["mime"] == "image/png"
        assert collect_wechat_avatars(base / "no-such-plain") == []
        checks.append("微信头像：从解密后的 head_image.db 读出好友与群头像，按魔数判断格式")

        avatar_db = base / "avatars" / "workbench.db"
        archive_ingest(
            str(avatar_db),
            "qq",
            "30001",
            [
                {
                    "conversationExternalId": "group:888",
                    "conversationTitle": "拼图测试群",
                    "externalId": f"ga-{index}",
                    "senderName": f"成员{index}",
                    "senderKey": f"u_member{index}",
                    "sentAt": 1700000400000 + index,
                    "kind": "text",
                    "body": f"群聊消息{index}",
                    "rawPayload": {},
                }
                for index in range(5)
            ],
        )
        stored = archive_put_avatars(
            str(avatar_db),
            "qq",
            "30001",
            [
                {"who": f"u_member{index}", "mime": "image/png", "blob": png_blob}
                for index in range(4)
            ],
        )
        assert stored == {"ok": True, "stored": 4}, stored
        got_avatars = archive_avatars(
            str(avatar_db), "qq", "30001", keys=["g:888", "u_member0", "missing"]
        )["avatars"]
        assert set(got_avatars) == {"u_member0"}, got_avatars
        assert got_avatars["u_member0"].startswith("data:image/png;base64,")
        assert archive_avatars(str(avatar_db), "qq", "99999", keys=["u_member0"])["avatars"] == {}
        assert archive_avatars(str(avatar_db), "wechat", keys=["u_member0"])["avatars"] == {}
        assert len(archive_avatars(str(avatar_db), "qq", "30001")["avatars"]) == 4
        archive_put_avatars(
            str(avatar_db),
            "qq",
            "30001",
            [{"who": "u_member0", "mime": "image/jpeg", "blob": jpeg_blob}],
        )
        assert archive_avatars(str(avatar_db), "qq", "30001", keys=["u_member0"])["avatars"][
            "u_member0"
        ].startswith("data:image/jpeg;base64,")
        assert len(archive_avatars(str(avatar_db), "qq", "30001")["avatars"]) == 4
        checks.append("头像入库与读取：按来源/账号隔离、可覆盖更新、缺的键不返回")

        avatar_convs = archive_conversations(str(avatar_db), "qq", "30001")["conversations"]
        assert len(avatar_convs) == 1, avatar_convs
        group_conv = avatar_convs[0]
        assert group_conv["avatarKey"] == "g:888", group_conv
        assert group_conv["memberKeys"] == [
            "u_member0", "u_member1", "u_member2", "u_member3"
        ], group_conv
        group_messages = archive_messages(str(avatar_db), group_conv["id"])["messages"]
        assert {item["senderKey"] for item in group_messages} == {
            f"u_member{index}" for index in range(5)
        }, group_messages
        mosaic_export = export_chats(
            str(avatar_db), str(base / "avatar-export"), "html", [str(group_conv["id"])]
        )
        mosaic_text = Path(mosaic_export["files"][0]["path"]).read_text(encoding="utf-8")
        assert mosaic_text.count('class="ava big mosaic"') == 1, "无群头像的群导出应有成员拼图封面"
        assert "grid-template-columns:repeat(2,1fr)" in mosaic_text
        assert 'class="ava big av-' not in mosaic_text
        assert mosaic_text.count("background-image:url(") == 4, "每个头像在样式里只应声明一次"
        checks.append("群聊拼图头像：无群头像时取最活跃 4 位成员，会话与 HTML 导出都显示拼图")

        # --- 换台电脑就会踩到的坑 ---------------------------------------------
        deep_dir = Path("C:/" + "很长的导出目录" * 20)
        long_title = "群名称" * 30
        long_stem = _fit_stem(deep_dir, long_title, "20260101-1200", "html")
        assert len(long_stem) < len(long_title), long_stem
        assert long_stem.endswith("20260101-1200"), long_stem
        assert len(str(deep_dir / f"{long_stem}.html")) <= MAX_EXPORT_PATH
        assert _fit_stem(base, "短群名", "20260101-1200", "html") == "短群名-20260101-1200"
        checks.append("导出长群名：路径逼近 Windows 260 字符上限时自动缩短，时间戳仍保留")

        stale_cache = base / "stale-cache"
        (stale_cache / "qq-30001" / "plain").mkdir(parents=True, exist_ok=True)
        (stale_cache / "qq-30001" / "plain" / "nt_msg.db").write_bytes(b"plain")
        (stale_cache / "wechat-wxid_me" / "snap").mkdir(parents=True, exist_ok=True)
        (stale_cache / "keep.txt").write_text("x", encoding="utf-8")
        auto_import._cleanup_cache(stale_cache)
        assert not (stale_cache / "qq-30001").exists()
        assert not (stale_cache / "wechat-wxid_me").exists()
        assert (stale_cache / "keep.txt").exists(), "缓存目录里的其它文件不应被删"
        checks.append("崩溃后残留的临时明文：下次备份前先清掉，不占空间也不留解密副本")

        space_src = base / "wx-space-src"
        (space_src / "message").mkdir(parents=True, exist_ok=True)
        (space_src / "message" / "message_0.db").write_bytes(b"x" * 8192)
        space_original = auto_import._free_bytes
        auto_import._free_bytes = lambda _path: 1024
        try:
            try:
                auto_import.auto_import(
                    str(base / "auto-space" / "workbench.db"),
                    "wechat",
                    "wxid_space",
                    str(space_src),
                    str(base / "space-cache"),
                )
            except SidecarError as exc:
                assert "空间不够" in str(exc), str(exc)
            else:
                raise AssertionError("磁盘空间不足时应给出中文提示，而不是直接抛 OSError")
        finally:
            auto_import._free_bytes = space_original
        checks.append("系统盘空间不足：复制前就说清“需要多少 / 还剩多少”，不再中途失败")

        hash_archive = base / "hash#dir" / "workbench.db"
        archive_ingest(
            str(hash_archive),
            "qq",
            "30001",
            [
                {
                    "conversationExternalId": "c2c:u_hash",
                    "conversationTitle": "带井号的目录",
                    "externalId": "hash-1",
                    "senderName": "我",
                    "senderKey": "u_hash",
                    "sentAt": 1700000500000,
                    "kind": "text",
                    "body": "路径里有 # 也要能导出",
                    "rawPayload": {},
                }
            ],
        )
        hash_export = export_chats(str(hash_archive), str(base / "hash-out"), "json")
        assert hash_export["messages"] == 1, hash_export
        checks.append("归档路径含 # 等特殊字符（用户名里很常见）时仍能读能导")

        cleared_avatar = archive_clear(str(avatar_db), "qq", "30001")
        assert cleared_avatar["deleted"].get("avatars") == 4, cleared_avatar

        archive_close()

    for index, message in enumerate(checks, start=1):
        print(f"[{index}/{len(checks)}] {message}")
    print("SELFTEST PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
