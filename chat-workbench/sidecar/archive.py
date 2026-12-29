"""Unified archive: append-only raw events projected into a searchable store.

The Electron host owns no native Node modules at all; archive reads and writes
go through this sidecar, so contributors need no MSVC toolchain.

Schema notes (version 2):

* A message is identified by ``(source, account, conversation, platform id)``.
  Platform ids are not guaranteed to be unique across conversations, so the
  conversation is part of the key. Re-importing the same message updates its
  body instead of silently keeping the first copy.
* ``raw_events`` keeps the original payload keyed the same way, so a later
  parser revision can re-project without asking the client again.
* The full-text index uses the ``trigram`` tokenizer, the only built-in
  tokenizer that can match Chinese substrings. Queries shorter than three
  characters fall back to ``instr()`` because trigram needs three.
"""

from __future__ import annotations

import base64
import json
import sqlite3
import time
from pathlib import Path
from typing import Any

import progress
from sqlcipher_export import SidecarError

SCHEMA_VERSION = 4

SCHEMA = """
CREATE TABLE IF NOT EXISTS import_batches (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  source TEXT NOT NULL,
  account_id TEXT NOT NULL,
  started_at INTEGER NOT NULL,
  finished_at INTEGER,
  status TEXT NOT NULL DEFAULT 'running',
  message_count INTEGER NOT NULL DEFAULT 0,
  error TEXT
);

CREATE TABLE IF NOT EXISTS raw_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  batch_id INTEGER NOT NULL,
  source TEXT NOT NULL,
  account_id TEXT NOT NULL,
  conversation_external TEXT NOT NULL,
  external_id TEXT NOT NULL,
  payload TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  UNIQUE (source, account_id, conversation_external, external_id)
);

CREATE TABLE IF NOT EXISTS conversations (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  source TEXT NOT NULL,
  account_id TEXT NOT NULL,
  external_id TEXT NOT NULL,
  title TEXT NOT NULL,
  message_count INTEGER NOT NULL DEFAULT 0,
  last_message_at INTEGER,
  UNIQUE (source, account_id, external_id)
);

CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  batch_id INTEGER NOT NULL,
  conversation_id INTEGER NOT NULL REFERENCES conversations(id),
  source TEXT NOT NULL,
  account_id TEXT NOT NULL,
  conversation_external TEXT NOT NULL,
  external_id TEXT NOT NULL,
  sender_name TEXT NOT NULL,
  sender_key TEXT NOT NULL DEFAULT '',
  sent_at INTEGER NOT NULL,
  kind TEXT NOT NULL,
  body TEXT NOT NULL,
  updated_at INTEGER,
  UNIQUE (source, account_id, conversation_external, external_id)
);

CREATE INDEX IF NOT EXISTS idx_messages_conversation ON messages(conversation_id, sent_at);
CREATE INDEX IF NOT EXISTS idx_conversations_source ON conversations(source);

-- Pictures recovered from the clients' own avatar caches, keyed by the same
-- identity messages and conversations use (wxid, NT uid, QQ number, g:<group>).
CREATE TABLE IF NOT EXISTS avatars (
  source TEXT NOT NULL,
  account_id TEXT NOT NULL,
  who TEXT NOT NULL,
  mime TEXT NOT NULL,
  blob BLOB NOT NULL,
  updated_at INTEGER NOT NULL,
  PRIMARY KEY (source, account_id, who)
);
"""

TRIGGERS = """
CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
  INSERT INTO messages_fts(rowid, body) VALUES (new.id, new.body);
END;

CREATE TRIGGER IF NOT EXISTS messages_au AFTER UPDATE ON messages BEGIN
  INSERT INTO messages_fts(messages_fts, rowid, body) VALUES ('delete', old.id, old.body);
  INSERT INTO messages_fts(rowid, body) VALUES (new.id, new.body);
END;

CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
  INSERT INTO messages_fts(messages_fts, rowid, body) VALUES ('delete', old.id, old.body);
END;
"""

_connections: dict[str, sqlite3.Connection] = {}
_trigram_tokenizer: dict[str, bool] = {}


def _table_sql(conn: sqlite3.Connection, name: str) -> str:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE name = ? AND type IN ('table', 'view')",
        (name,),
    ).fetchone()
    return (row["sql"] or "") if row else ""


def _drop_fts(conn: sqlite3.Connection) -> None:
    for trigger in ("messages_ai", "messages_au", "messages_ad"):
        conn.execute(f"DROP TRIGGER IF EXISTS {trigger}")
    conn.execute("DROP TABLE IF EXISTS messages_fts")


def _create_fts(conn: sqlite3.Connection) -> bool:
    """Create the trigram index, falling back on plain FTS5 when unsupported."""
    try:
        conn.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5("
            "body, content='messages', content_rowid='id', tokenize='trigram')"
        )
        trigram = True
    except sqlite3.OperationalError:
        conn.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5("
            "body, content='messages', content_rowid='id')"
        )
        trigram = False
    conn.executescript(TRIGGERS)
    return trigram


def _rebuild_messages(conn: sqlite3.Connection) -> None:
    """Replace the v1 messages table so the key includes the conversation."""
    conn.execute("ALTER TABLE messages RENAME TO messages_legacy")
    conn.execute(
        """CREATE TABLE messages (
             id INTEGER PRIMARY KEY AUTOINCREMENT,
             batch_id INTEGER NOT NULL,
             conversation_id INTEGER NOT NULL REFERENCES conversations(id),
             source TEXT NOT NULL,
             account_id TEXT NOT NULL,
             conversation_external TEXT NOT NULL,
             external_id TEXT NOT NULL,
             sender_name TEXT NOT NULL,
             sent_at INTEGER NOT NULL,
             kind TEXT NOT NULL,
             body TEXT NOT NULL,
             updated_at INTEGER,
             UNIQUE (source, account_id, conversation_external, external_id)
           )"""
    )
    conn.execute(
        """INSERT INTO messages
             (id, batch_id, conversation_id, source, account_id, conversation_external,
              external_id, sender_name, sent_at, kind, body, updated_at)
           SELECT m.id, m.batch_id, m.conversation_id, m.source, m.account_id,
                  COALESCE((SELECT c.external_id FROM conversations c WHERE c.id = m.conversation_id), ''),
                  m.external_id, m.sender_name, m.sent_at, m.kind, m.body, NULL
           FROM messages_legacy m"""
    )
    conn.execute("DROP TABLE messages_legacy")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_messages_conversation ON messages(conversation_id, sent_at)"
    )


def _rebuild_raw_events(conn: sqlite3.Connection) -> None:
    """Replace the v1 raw_events table so its key includes the conversation."""
    conn.execute("ALTER TABLE raw_events RENAME TO raw_events_legacy")
    conn.execute(
        """CREATE TABLE raw_events (
             id INTEGER PRIMARY KEY AUTOINCREMENT,
             batch_id INTEGER NOT NULL,
             source TEXT NOT NULL,
             account_id TEXT NOT NULL,
             conversation_external TEXT NOT NULL,
             external_id TEXT NOT NULL,
             payload TEXT NOT NULL,
             created_at INTEGER NOT NULL,
             UNIQUE (source, account_id, conversation_external, external_id)
           )"""
    )
    conn.execute(
        """INSERT OR IGNORE INTO raw_events
             (id, batch_id, source, account_id, conversation_external, external_id,
              payload, created_at)
           SELECT r.id, r.batch_id, r.source, r.account_id,
                  COALESCE((SELECT m.conversation_external FROM messages m
                            WHERE m.source = r.source AND m.account_id = r.account_id
                              AND m.external_id = r.external_id LIMIT 1), ''),
                  r.external_id, r.payload, r.created_at
           FROM raw_events_legacy r
           ORDER BY r.id"""
    )
    conn.execute("DROP TABLE raw_events_legacy")


def _migrate(conn: sqlite3.Connection) -> bool:
    """Bring any older archive up to the current schema. Returns trigram state."""
    conn.executescript(SCHEMA)
    # Early 0.3 archives were created before import_batches.error existed;
    # CREATE TABLE IF NOT EXISTS cannot add the column, so do it explicitly.
    batch_columns = {row[1] for row in conn.execute("PRAGMA table_info(import_batches)")}
    if "error" not in batch_columns:
        conn.execute("ALTER TABLE import_batches ADD COLUMN error TEXT")
    messages_sql = _table_sql(conn, "messages")
    raw_sql = _table_sql(conn, "raw_events")
    legacy_messages = "conversation_external" not in messages_sql
    legacy_raw = "conversation_external" not in raw_sql
    if legacy_messages or legacy_raw:
        _drop_fts(conn)
    if legacy_messages:
        _rebuild_messages(conn)
    if legacy_raw:
        _rebuild_raw_events(conn)
    message_columns = {row[1] for row in conn.execute("PRAGMA table_info(messages)")}
    if "sender_key" not in message_columns:
        conn.execute("ALTER TABLE messages ADD COLUMN sender_key TEXT NOT NULL DEFAULT ''")
    fts_sql = _table_sql(conn, "messages_fts")
    if "trigram" in fts_sql.lower():
        trigram = True
        conn.executescript(TRIGGERS)
    else:
        # Missing, unicode61, or wiped by a rebuild: recreate and reindex.
        _drop_fts(conn)
        trigram = _create_fts(conn)
        conn.execute("INSERT INTO messages_fts(messages_fts) VALUES('rebuild')")
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    return trigram


def _connect(archive: str) -> sqlite3.Connection:
    if archive in _connections:
        return _connections[archive]
    path = Path(archive)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    _trigram_tokenizer[archive] = _migrate(conn)
    _connections[archive] = conn
    return conn


def archive_close(archive: str | None = None) -> dict[str, Any]:
    """Release cached connections so callers may move or delete archive files."""
    names = list(_connections) if archive is None else [archive]
    closed = 0
    for name in names:
        conn = _connections.pop(name, None)
        _trigram_tokenizer.pop(name, None)
        if conn is not None:
            conn.close()
            closed += 1
    return {"ok": True, "closed": closed}


def archive_clear(
    archive: str | None = None, source: str | None = None, accountId: str | None = None
) -> dict[str, Any]:
    """Clear the archive.

    Without ``source`` the whole archive file is deleted (both clients). With a
    source only that client's rows go away, so 微信 and QQ stay independent. With
    ``accountId`` as well only that login is dropped, matching what the reading
    pane is currently showing.
    """
    if archive is None:
        raise SidecarError("缺少归档路径。")
    if source is not None:
        if source not in {"wechat", "qq"}:
            raise SidecarError(f"未知数据源: {source}")
        conn = _connect(archive)
        deleted = {}
        where = "source = ?"
        params: list[Any] = [source]
        if accountId:
            where += " AND account_id = ?"
            params.append(accountId)
        # FTS 视图跟随 messages 的变化（触发器负责增删），这里只删主表。
        for table in ("messages", "conversations", "import_batches", "raw_events", "avatars"):
            columns = {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}
            # 老库可能还没有 account_id 列；那时该表不可能有该账号的行，跳过即可。
            if "source" not in columns or (accountId and "account_id" not in columns):
                continue
            cursor = conn.execute(f'DELETE FROM "{table}" WHERE {where}', tuple(params))
            deleted[table] = cursor.rowcount
        conn.commit()
        archive_close(archive)
        return {"ok": True, "removed": [], "source": source, "deleted": deleted}

    archive_close(archive)
    removed: list[str] = []
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(archive + suffix)
        try:
            candidate.unlink()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise SidecarError(f"无法删除归档文件: {exc}") from exc
        removed.append(str(candidate))
    return {"ok": True, "removed": removed}


def archive_ingest(
    archive: str, source: str, accountId: str, items: list[dict[str, Any]]
) -> dict[str, Any]:
    """One import batch. Re-importing the same platform id updates in place."""
    if source not in {"wechat", "qq"}:
        raise SidecarError(f"未知数据源: {source}")
    conn = _connect(archive)
    started = int(time.time() * 1000)
    # Committed immediately and outside the data transaction, so a failure keeps
    # an auditable record instead of rolling the evidence away with the data.
    batch_id = conn.execute(
        "INSERT INTO import_batches (source, account_id, started_at) VALUES (?, ?, ?)",
        (source, accountId, started),
    ).lastrowid
    inserted = 0
    updated = 0
    touched: set[int] = set()
    try:
        conn.execute("BEGIN IMMEDIATE")
        for item in items:
            external_id = str(item["externalId"])
            conversation_external = str(item["conversationExternalId"])
            sent_at = int(item["sentAt"])
            conn.execute(
                """INSERT INTO raw_events
                     (batch_id, source, account_id, conversation_external, external_id,
                      payload, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT (source, account_id, conversation_external, external_id)
                   DO NOTHING""",
                (
                    batch_id,
                    source,
                    accountId,
                    conversation_external,
                    external_id,
                    json.dumps(item.get("rawPayload"), ensure_ascii=False, default=str),
                    int(time.time() * 1000),
                ),
            )
            conversation = conn.execute(
                """INSERT INTO conversations
                     (source, account_id, external_id, title, last_message_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT (source, account_id, external_id)
                   DO UPDATE SET title = excluded.title
                   RETURNING id""",
                (
                    source,
                    accountId,
                    conversation_external,
                    str(item.get("conversationTitle") or conversation_external),
                    sent_at,
                ),
            ).fetchone()
            conversation_id = int(conversation["id"])
            written = conn.execute(
                """INSERT INTO messages
                     (batch_id, conversation_id, source, account_id, conversation_external,
                      external_id, sender_name, sender_key, sent_at, kind, body)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT (source, account_id, conversation_external, external_id)
                   DO UPDATE SET
                     body = excluded.body,
                     sender_name = excluded.sender_name,
                     sender_key = excluded.sender_key,
                     kind = excluded.kind,
                     sent_at = excluded.sent_at,
                     batch_id = excluded.batch_id,
                     conversation_id = excluded.conversation_id,
                     updated_at = ?
                   WHERE messages.body <> excluded.body
                      OR messages.sender_name <> excluded.sender_name
                      OR messages.sender_key <> excluded.sender_key
                      OR messages.kind <> excluded.kind
                      OR messages.sent_at <> excluded.sent_at
                   RETURNING (updated_at IS NULL) AS fresh""",
                (
                    batch_id,
                    conversation_id,
                    source,
                    accountId,
                    conversation_external,
                    external_id,
                    str(item.get("senderName") or ""),
                    str(item.get("senderKey") or ""),
                    sent_at,
                    str(item.get("kind") or "text"),
                    str(item.get("body") or ""),
                    int(time.time() * 1000),
                ),
            ).fetchone()
            if written is not None:
                if written["fresh"]:
                    inserted += 1
                else:
                    updated += 1
            touched.add(conversation_id)

        for conversation_id in touched:
            conn.execute(
                """UPDATE conversations SET
                     message_count = (SELECT count(*) FROM messages WHERE conversation_id = ?),
                     last_message_at = (SELECT max(sent_at) FROM messages WHERE conversation_id = ?)
                   WHERE id = ?""",
                (conversation_id, conversation_id, conversation_id),
            )
        conn.execute(
            """UPDATE import_batches SET finished_at = ?, status = 'done', message_count = ?
               WHERE id = ?""",
            (int(time.time() * 1000), inserted + updated, batch_id),
        )
        conn.execute("COMMIT")
    except Exception as exc:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        conn.execute(
            """UPDATE import_batches SET finished_at = ?, status = 'error', error = ?
               WHERE id = ?""",
            (int(time.time() * 1000), f"{type(exc).__name__}: {exc}"[:800], batch_id),
        )
        raise SidecarError(f"导入归档失败: {exc}") from exc

    return {
        "ok": True,
        "batchId": batch_id,
        "inserted": inserted,
        "updated": updated,
        "received": len(items),
    }


def archive_conversations(
    archive: str, source: str | None = None, accountId: str | None = None
) -> dict[str, Any]:
    """List conversations, optionally narrowed to one client and one account.

    An account is the login identity (a QQ uin or a WeChat wxid). Switching
    account in the UI must change what can be read and exported, so the filter
    has to happen in SQL rather than in the renderer.
    """
    conn = _connect(archive)
    sql = """SELECT id, source, account_id, external_id, title, message_count, last_message_at
             FROM conversations"""
    clauses: list[str] = []
    params: list[Any] = []
    if source:
        clauses.append("source = ?")
        params.append(source)
    if accountId:
        clauses.append("account_id = ?")
        params.append(accountId)
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY last_message_at DESC, id DESC"
    rows = conn.execute(sql, params).fetchall()
    return {
        "ok": True,
        "conversations": [
            {
                "id": str(row["id"]),
                "source": row["source"],
                "accountId": row["account_id"],
                "title": row["title"],
                "avatarKey": _avatar_key(row["source"], row["external_id"]),
                "memberKeys": _group_member_keys(conn, row),
                "messageCount": row["message_count"],
                "lastMessageAt": row["last_message_at"],
            }
            for row in rows
        ],
    }


def _is_group(source: str, external_id: str) -> bool:
    if source == "qq":
        return (external_id or "").startswith("group:")
    return (external_id or "").endswith("@chatroom")


def _group_member_keys(conn: sqlite3.Connection, row: sqlite3.Row, limit: int = 4) -> list[str]:
    """Frequent group senders whose avatars can compose a WeChat-style group icon."""
    if not _is_group(row["source"], row["external_id"]):
        return []
    try:
        found = conn.execute(
            """SELECT sender_key, count(*) AS n FROM messages
               WHERE conversation_id = ? AND sender_key <> ''
               GROUP BY sender_key ORDER BY n DESC, sender_key ASC LIMIT ?""",
            (row["id"], int(limit)),
        ).fetchall()
    except sqlite3.Error:
        return []
    return [item["sender_key"] for item in found if item["sender_key"]]


def _avatar_key(source: str, external_id: str) -> str:
    """Map a conversation id to the identity used by the avatar table."""
    external = external_id or ""
    if source == "qq":
        if external.startswith("c2c:"):
            return external[4:]
        if external.startswith("group:"):
            return "g:" + external[6:]
    return external


def archive_put_avatars(
    archive: str, source: str, accountId: str, entries: list[dict[str, Any]]
) -> dict[str, Any]:
    """Merge recovered avatars into the archive; older rows stay if not re-read."""
    if source not in {"wechat", "qq"}:
        raise SidecarError(f"未知数据源: {source}")
    if not entries:
        return {"ok": True, "stored": 0}
    conn = _connect(archive)
    stored = 0
    now = int(time.time() * 1000)
    try:
        conn.execute("BEGIN IMMEDIATE")
        for entry in entries:
            who = str(entry.get("who") or "").strip()
            blob = entry.get("blob")
            if not who or not isinstance(blob, (bytes, bytearray, memoryview)) or not blob:
                continue
            conn.execute(
                """INSERT INTO avatars (source, account_id, who, mime, blob, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT (source, account_id, who) DO UPDATE SET
                     mime = excluded.mime,
                     blob = excluded.blob,
                     updated_at = excluded.updated_at""",
                (
                    source,
                    accountId,
                    who,
                    str(entry.get("mime") or "image/jpeg"),
                    sqlite3.Binary(bytes(blob)),
                    now,
                ),
            )
            stored += 1
        conn.execute("COMMIT")
    except Exception as exc:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise SidecarError(f"保存头像失败: {exc}") from exc
    return {"ok": True, "stored": stored}


def archive_avatars(
    archive: str,
    source: str | None = None,
    accountId: str | None = None,
    keys: list[str] | None = None,
    limit: int = 900,
) -> dict[str, Any]:
    """Return ``{who: data URL}`` for the requested identities (or a whole account)."""
    conn = _connect(archive)
    clauses: list[str] = []
    params: list[Any] = []
    if source:
        clauses.append("source = ?")
        params.append(source)
    if accountId:
        clauses.append("account_id = ?")
        params.append(accountId)
    wanted = list(dict.fromkeys(str(key) for key in (keys or []) if key))[: int(limit)]
    if wanted:
        clauses.append("who IN (" + ",".join("?" for _ in wanted) + ")")
        params.extend(wanted)
    elif not (source or accountId):
        raise SidecarError("缺少头像范围。")
    sql = "SELECT who, mime, blob FROM avatars"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    rows = conn.execute(sql, params).fetchall()
    return {
        "ok": True,
        "avatars": {
            row["who"]: f"data:{row['mime']};base64,{base64.b64encode(bytes(row['blob'])).decode('ascii')}"
            for row in rows
        },
    }


def archive_batches(archive: str, limit: int = 50) -> dict[str, Any]:
    """Recent import batches, failed ones included."""
    conn = _connect(archive)
    rows = conn.execute(
        """SELECT id, source, account_id, started_at, finished_at, status, message_count, error
           FROM import_batches ORDER BY id DESC LIMIT ?""",
        (int(limit),),
    ).fetchall()
    return {
        "ok": True,
        "batches": [
            {
                "id": row["id"],
                "source": row["source"],
                "accountId": row["account_id"],
                "startedAt": row["started_at"],
                "finishedAt": row["finished_at"],
                "status": row["status"],
                "messageCount": row["message_count"],
                "error": row["error"],
            }
            for row in rows
        ],
    }


MESSAGE_COLUMNS = (
    "m.id, m.conversation_id, m.source, m.sender_name, m.sender_key, m.sent_at, m.kind, m.body"
)


def _rows_to_messages(rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    return [
        {
            "id": str(row["id"]),
            "conversationId": str(row["conversation_id"]),
            "source": row["source"],
            "senderName": row["sender_name"],
            "senderKey": row["sender_key"] or "",
            "sentAt": row["sent_at"],
            "kind": row["kind"],
            "body": row["body"],
        }
        for row in rows
    ]


def archive_messages(archive: str, conversationId: str, limit: int = 2000) -> dict[str, Any]:
    conn = _connect(archive)
    rows = conn.execute(
        """SELECT id, conversation_id, source, sender_name, sender_key, sent_at, kind, body
           FROM (
             SELECT * FROM messages WHERE conversation_id = ?
             ORDER BY sent_at DESC, id DESC LIMIT ?
           ) ORDER BY sent_at ASC, id ASC""",
        (int(conversationId), int(limit)),
    ).fetchall()
    return {"ok": True, "messages": _rows_to_messages(rows)}


def _search_by_substring(
    conn: sqlite3.Connection,
    terms: list[str],
    source: str | None,
    limit: int,
    accountId: str | None = None,
) -> list[sqlite3.Row]:
    """Substring scan: the only correct option for 1-2 character terms."""
    clauses = []
    params: list[Any] = []
    for term in terms:
        clauses.append("instr(lower(m.body), lower(?)) > 0")
        params.append(term)
    sql = f"SELECT {MESSAGE_COLUMNS} FROM messages m WHERE " + " AND ".join(clauses)
    if source:
        sql += " AND m.source = ?"
        params.append(source)
    if accountId:
        sql += " AND m.account_id = ?"
        params.append(accountId)
    sql += " ORDER BY m.sent_at DESC, m.id DESC LIMIT ?"
    params.append(int(limit))
    return conn.execute(sql, params).fetchall()


def _search_by_index(
    conn: sqlite3.Connection,
    terms: list[str],
    source: str | None,
    limit: int,
    accountId: str | None = None,
) -> list[sqlite3.Row]:
    match = " AND ".join('"' + term.replace('"', '""') + '"' for term in terms)
    sql = f"""SELECT {MESSAGE_COLUMNS}
              FROM messages_fts f JOIN messages m ON m.id = f.rowid
              WHERE messages_fts MATCH ?"""
    params: list[Any] = [match]
    if source:
        sql += " AND m.source = ?"
        params.append(source)
    if accountId:
        sql += " AND m.account_id = ?"
        params.append(accountId)
    sql += " ORDER BY m.sent_at DESC, m.id DESC LIMIT ?"
    params.append(int(limit))
    return conn.execute(sql, params).fetchall()


def archive_search(
    archive: str,
    query: str,
    limit: int = 200,
    source: str | None = None,
    accountId: str | None = None,
) -> dict[str, Any]:
    """Full-text search that also works for Chinese.

    Trigram handles substrings of three or more characters; anything shorter (and
    any build without the trigram tokenizer) scans with ``instr`` instead.
    """
    terms = [term for term in query.split() if term]
    if not terms:
        raise SidecarError("搜索关键词不能为空。")
    conn = _connect(archive)
    rows: list[sqlite3.Row] | None = None
    if _trigram_tokenizer.get(archive, False) and all(len(term) >= 3 for term in terms):
        try:
            rows = _search_by_index(conn, terms, source, limit, accountId)
        except sqlite3.OperationalError:
            rows = None
    if rows is None:
        rows = _search_by_substring(conn, terms, source, limit, accountId)
    return {"ok": True, "messages": _rows_to_messages(rows)}
