# -*- coding: utf-8 -*-
"""存档持久化层：默认本地 SQLite 文件，配置 Turso 变量后自动切换云数据库。

- 本地：GAME_DB_PATH 指定文件路径（默认 backend/game.db）
- 云端：同时配置 TURSO_DATABASE_URL + TURSO_AUTH_TOKEN 时改用 Turso（libsql 驱动，SQL 与 SQLite 一致）
所有读写以全局锁串行化；调用方负责捕获异常降级——存档失败只记日志，不中断游戏。
"""
import json
import logging
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger("jubensha.db")

GAME_DB_PATH = os.getenv("GAME_DB_PATH", str(Path(__file__).resolve().parent / "game.db"))
TURSO_DATABASE_URL = os.getenv("TURSO_DATABASE_URL", "").strip()
TURSO_AUTH_TOKEN = os.getenv("TURSO_AUTH_TOKEN", "").strip()

_lock = threading.Lock()
_conn: Optional[Any] = None

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id     TEXT PRIMARY KEY,
    npc_states     TEXT NOT NULL,
    unlocked_clues TEXT NOT NULL,
    history        TEXT NOT NULL,
    updated_at     TEXT NOT NULL
)
"""


def _connect() -> Any:
    global _conn
    if _conn is not None:
        return _conn
    if TURSO_DATABASE_URL and TURSO_AUTH_TOKEN:
        try:
            import libsql  # noqa: F401
        except ImportError as exc:
            raise RuntimeError(
                "已配置 Turso 环境变量但未安装 libsql-experimental（pip install libsql-experimental）"
            ) from exc
        _conn = libsql.connect(database=TURSO_DATABASE_URL, auth_token=TURSO_AUTH_TOKEN)
        logger.info("存档持久化：Turso 云数据库（%s）", TURSO_DATABASE_URL)
    else:
        _conn = sqlite3.connect(GAME_DB_PATH, check_same_thread=False)
        logger.info("存档持久化：本地 SQLite 文件（%s）", GAME_DB_PATH)
    with _lock:
        _conn.execute(_SCHEMA)
        _conn.commit()
    return _conn


def save_session(session_id: str, payload: Dict[str, Any]) -> None:
    """整局覆盖写。payload 需含 npc_states / unlocked_clues / history 三个键。"""
    conn = _connect()
    with _lock:
        conn.execute(
            "INSERT OR REPLACE INTO sessions (session_id, npc_states, unlocked_clues, history, updated_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (
                session_id,
                json.dumps(payload.get("npc_states") or {}, ensure_ascii=False),
                json.dumps(payload.get("unlocked_clues") or [], ensure_ascii=False),
                json.dumps(payload.get("history") or [], ensure_ascii=False),
                time.strftime("%Y-%m-%d %H:%M:%S"),
            ),
        )
        conn.commit()


def load_session(session_id: str) -> Optional[Dict[str, Any]]:
    conn = _connect()
    with _lock:
        row = conn.execute(
            "SELECT npc_states, unlocked_clues, history FROM sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
    if row is None:
        return None
    try:
        return {
            "npc_states": json.loads(row[0] or "{}"),
            "unlocked_clues": json.loads(row[1] or "[]"),
            "history": json.loads(row[2] or "[]"),
        }
    except (TypeError, ValueError):
        return None


def list_saves(ids: List[str]) -> List[Dict[str, Any]]:
    """按给定 session_id 列表返回存档概要（按 updated_at 倒序）。"""
    ids = [i for i in ids if isinstance(i, str) and i.strip()]
    if not ids:
        return []
    conn = _connect()
    marks = ",".join("?" for _ in ids)
    with _lock:
        rows = conn.execute(
            "SELECT session_id, unlocked_clues, updated_at FROM sessions"
            f" WHERE session_id IN ({marks}) ORDER BY updated_at DESC",
            tuple(ids),
        ).fetchall()
    saves = []
    for sid, clues_raw, updated_at in rows:
        try:
            clues_found = len(json.loads(clues_raw or "[]"))
        except (TypeError, ValueError):
            clues_found = 0
        saves.append({"session_id": sid, "clues_found": clues_found, "updated_at": updated_at})
    return saves
