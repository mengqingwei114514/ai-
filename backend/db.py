# -*- coding: utf-8 -*-
"""存档持久化层：三级后端自动选择，任何一级失败都降级而不中断游戏。

后端优先级（配置 TURSO_DATABASE_URL + TURSO_AUTH_TOKEN 时启用云存档）：
1. Turso 原生驱动 libsql-experimental（import libsql）——性能最好，但只发布
   x86_64 manylinux / macOS wheel，容器架构或 Python 版本不匹配时装不上；
2. Turso SQL over HTTP（/v2/pipeline）——仅用标准库 urllib，零第三方依赖，
   跨架构、跨 Python 版本可用，是云端容器里的可靠兜底；
3. 本地 SQLite 文件（GAME_DB_PATH，默认 backend/game.db）——云存档完全不可用
   时保证游戏仍可玩；容器平台上该文件重启即丢失，日志会明确告警。

首次连接自动执行 CREATE TABLE IF NOT EXISTS，云库无需手工建表。
所有读写以全局锁串行化；调用方负责捕获异常降级——存档失败只记日志，不中断游戏。
环境变量在首次连接时惰性读取，确保 backend/.env 已被 main.py 加载后才生效。
"""
import base64
import json
import logging
import os
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger("jubensha.db")

_DEFAULT_DB_PATH = str(Path(__file__).resolve().parent / "game.db")
_HTTP_TIMEOUT = float(os.getenv("TURSO_HTTP_TIMEOUT", "15"))

_lock = threading.Lock()
_conn: Optional[Any] = None
_backend_name = "未初始化"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id     TEXT PRIMARY KEY,
    npc_states     TEXT NOT NULL,
    unlocked_clues TEXT NOT NULL,
    history        TEXT NOT NULL,
    updated_at     TEXT NOT NULL
)
"""

_TABLETOP_SCHEMAS = (
    """
    CREATE TABLE IF NOT EXISTS rooms (
        room_id        TEXT PRIMARY KEY,
        script_id      TEXT NOT NULL,
        phase          TEXT NOT NULL,
        act            INTEGER NOT NULL,
        host_player_id TEXT NOT NULL,
        deadline_at    REAL NOT NULL,
        intro_done     TEXT NOT NULL,
        version        INTEGER NOT NULL,
        updated_at     TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS room_players (
        room_id     TEXT NOT NULL,
        role_id     TEXT NOT NULL,
        player_id   TEXT NOT NULL,
        nickname    TEXT NOT NULL,
        token_hash  TEXT NOT NULL,
        is_ai       INTEGER NOT NULL,
        is_online   INTEGER NOT NULL,
        ap_left     INTEGER NOT NULL,
        vote_target TEXT NOT NULL,
        vote_reason TEXT NOT NULL,
        PRIMARY KEY (room_id, role_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS room_evidence (
        room_id        TEXT NOT NULL,
        card_id        TEXT NOT NULL,
        holder_role_id TEXT NOT NULL,
        visibility     TEXT NOT NULL,
        shared_to      TEXT NOT NULL,
        discovered_act INTEGER NOT NULL,
        PRIMARY KEY (room_id, card_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS room_messages (
        id             INTEGER PRIMARY KEY AUTOINCREMENT,
        room_id        TEXT NOT NULL,
        act            INTEGER NOT NULL,
        channel        TEXT NOT NULL,
        sender_role_id TEXT NOT NULL,
        sender_name    TEXT NOT NULL,
        content        TEXT NOT NULL,
        created_at     TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ai_beliefs (
        room_id     TEXT NOT NULL,
        role_id     TEXT NOT NULL,
        act         INTEGER NOT NULL,
        belief_json TEXT NOT NULL,
        updated_at  TEXT NOT NULL,
        PRIMARY KEY (room_id, role_id, act)
    )
    """,
)


def backend_name() -> str:
    """当前存档后端描述（供 /api/health 诊断，不含任何密钥）。"""
    return _backend_name


# ---------------------------------------------------------------------------
# Turso SQL over HTTP 后端（标准库实现，接口对齐 sqlite3.Connection 的用法）
# 协议见 https://docs.turso.tech/sdk/http/reference
# ---------------------------------------------------------------------------


def _http_arg(value: Any) -> Dict[str, Any]:
    """把 Python 值编码为 Turso HTTP 绑定参数。"""
    if value is None:
        return {"type": "null"}
    if isinstance(value, bool):
        return {"type": "integer", "value": str(int(value))}
    if isinstance(value, int):
        return {"type": "integer", "value": str(value)}
    if isinstance(value, float):
        return {"type": "float", "value": value}
    if isinstance(value, (bytes, bytearray)):
        return {"type": "blob", "base64": base64.b64encode(bytes(value)).decode("ascii")}
    return {"type": "text", "value": str(value)}


def _http_value(cell: Any) -> Any:
    """把 Turso HTTP 返回值解码为 Python 值。"""
    if not isinstance(cell, dict):
        return cell
    kind = cell.get("type")
    if kind == "null":
        return None
    if kind == "integer":
        try:
            return int(cell.get("value"))
        except (TypeError, ValueError):
            return None
    if kind == "float":
        try:
            return float(cell.get("value"))
        except (TypeError, ValueError):
            return None
    if kind == "blob":
        try:
            return base64.b64decode(cell.get("base64") or "")
        except Exception:
            return b""
    return cell.get("value")


class _HttpResult:
    """对齐 sqlite3 游标的 fetchone / fetchall 用法。"""

    def __init__(self, rows: List[Tuple[Any, ...]]) -> None:
        self._rows = rows
        self._pos = 0

    def fetchone(self) -> Optional[Tuple[Any, ...]]:
        if self._pos >= len(self._rows):
            return None
        row = self._rows[self._pos]
        self._pos += 1
        return row

    def fetchall(self) -> List[Tuple[Any, ...]]:
        rows = self._rows[self._pos:]
        self._pos = len(self._rows)
        return rows


class TursoHTTPConnection:
    """通过 Turso /v2/pipeline 执行 SQL；无状态、无需安装任何驱动。"""

    def __init__(self, database_url: str, auth_token: str) -> None:
        base = database_url.strip().rstrip("/")
        # libsql:// / turso:// 是 Turso 的原生协议写法，HTTP 访问需换成 https://
        for scheme in ("libsql://", "turso://"):
            if base.startswith(scheme):
                base = "https://" + base[len(scheme):]
                break
        # 显式写出的 http:// 予以保留（自建 libsql 服务 / 本地联调）
        if not base.startswith(("https://", "http://")):
            base = "https://" + base
        self._endpoint = base + "/v2/pipeline"
        self._token = auth_token.strip()
        # 显式禁用系统代理：容器内直连 Turso，避免平台代理变量导致连接异常
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def execute(self, sql: str, params: Sequence[Any] = ()) -> _HttpResult:
        stmt: Dict[str, Any] = {"sql": sql}
        if params:
            stmt["args"] = [_http_arg(v) for v in params]
        body = json.dumps(
            {"requests": [{"type": "execute", "stmt": stmt}, {"type": "close"}]},
            ensure_ascii=False,
        ).encode("utf-8")

        last_error: Optional[Exception] = None
        for attempt in (1, 2):  # 网络抖动重试一次
            req = urllib.request.Request(
                self._endpoint,
                data=body,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "Authorization": "Bearer " + self._token,
                },
            )
            try:
                with self._opener.open(req, timeout=_HTTP_TIMEOUT) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                return self._parse(payload)
            except urllib.error.HTTPError as exc:
                detail = ""
                try:
                    detail = exc.read().decode("utf-8", errors="replace")[:300]
                except Exception:
                    pass
                # 4xx 为鉴权/语句错误，重试无意义
                raise RuntimeError(f"Turso HTTP {exc.code}: {detail}") from exc
            except Exception as exc:
                last_error = exc
                if attempt == 1:
                    time.sleep(0.3)
        raise RuntimeError(f"Turso HTTP 请求失败: {last_error}")

    @staticmethod
    def _parse(payload: Dict[str, Any]) -> _HttpResult:
        results = payload.get("results") or []
        if not results:
            raise RuntimeError("Turso HTTP 响应缺少 results")
        first = results[0]
        if first.get("type") == "error":
            err = first.get("error") or {}
            raise RuntimeError(f"Turso SQL 错误: {err.get('message') or err}")
        # 标准 hrana-over-HTTP 结构：{"type":"ok","response":{"type":"execute","result":{...}}}
        # 兼容部分网关返回的扁平结构：{"type":"ok","cols":[...],"rows":[...]}
        response = first.get("response") or {}
        result = response.get("result") or first
        rows = [tuple(_http_value(cell) for cell in row) for row in (result.get("rows") or [])]
        return _HttpResult(rows)

    def commit(self) -> None:
        """每条语句随 close 自动提交，无需显式事务。"""

    def close(self) -> None:
        """HTTP 无长连接，无需关闭。"""


# ---------------------------------------------------------------------------
# 后端选择与建表
# ---------------------------------------------------------------------------


def _init_schema(conn: Any) -> None:
    conn.execute(_SCHEMA)
    for ddl in _TABLETOP_SCHEMAS:
        conn.execute(ddl)
    conn.commit()


def _local_sqlite() -> Any:
    path = os.getenv("GAME_DB_PATH", _DEFAULT_DB_PATH)
    conn = sqlite3.connect(path, check_same_thread=False)
    _init_schema(conn)
    return conn, f"本地 SQLite（{path}）"


def _cloud_conn(url: str, token: str) -> Tuple[Any, str]:
    """云存档：优先原生驱动，缺驱动时自动改用零依赖 HTTP。"""
    try:
        import libsql  # noqa: F401
    except ImportError:
        logger.info("未安装 libsql-experimental，改用 Turso HTTP API（零依赖，功能等价）")
    else:
        try:
            conn = libsql.connect(database=url, auth_token=token)
            _init_schema(conn)
            return conn, "Turso 云数据库（libsql 驱动）"
        except Exception as exc:
            logger.warning("libsql 驱动连接失败（%s），改用 Turso HTTP API", exc)
    conn = TursoHTTPConnection(url, token)
    _init_schema(conn)
    return conn, "Turso 云数据库（HTTP API）"


def _connect() -> Any:
    global _conn, _backend_name
    if _conn is not None:
        return _conn
    with _lock:
        if _conn is not None:
            return _conn
        url = os.getenv("TURSO_DATABASE_URL", "").strip()
        token = os.getenv("TURSO_AUTH_TOKEN", "").strip()
        if url and token:
            try:
                _conn, _backend_name = _cloud_conn(url, token)
                logger.info("存档持久化：%s", _backend_name)
                return _conn
            except Exception as exc:
                logger.warning(
                    "云存档不可用（%s），降级为本地 SQLite；容器平台上重启后存档会丢失，"
                    "请检查 TURSO_DATABASE_URL / TURSO_AUTH_TOKEN 与数据库状态", exc,
                )
        _conn, _backend_name = _local_sqlite()
        logger.info("存档持久化：%s", _backend_name)
        return _conn


# ---------------------------------------------------------------------------
# 对外读写接口
# ---------------------------------------------------------------------------


def ping() -> None:
    """轻量连通性探测（供 /api/health）；失败抛异常由调用方处理。"""
    conn = _connect()
    with _lock:
        conn.execute("SELECT 1").fetchone()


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


# ---------------------------------------------------------------------------
# 四人实体本持久化接口（rooms / room_players / room_evidence / room_messages / ai_beliefs）
# ---------------------------------------------------------------------------


def save_room_meta(room: Dict[str, Any]) -> None:
    """保存或更新房间主状态元数据。"""
    conn = _connect()
    with _lock:
        conn.execute(
            "INSERT OR REPLACE INTO rooms "
            "(room_id, script_id, phase, act, host_player_id, deadline_at, intro_done, version, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                room["room_id"],
                room.get("script_id", "manor_4p_v1"),
                room["phase"],
                int(room.get("act", 1)),
                room.get("host_player_id", ""),
                float(room.get("deadline_at", 0.0)),
                json.dumps(list(room.get("intro_done") or []), ensure_ascii=False),
                int(room.get("version", 1)),
                time.strftime("%Y-%m-%d %H:%M:%S"),
            ),
        )
        conn.commit()


def upsert_room_player(room_id: str, player: Dict[str, Any]) -> None:
    """写入或更新房间内某个角色席位的归属与状态。"""
    conn = _connect()
    with _lock:
        conn.execute(
            "INSERT OR REPLACE INTO room_players "
            "(room_id, role_id, player_id, nickname, token_hash, is_ai, is_online, ap_left, vote_target, vote_reason) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                room_id,
                player["role_id"],
                player.get("player_id", ""),
                player.get("nickname", ""),
                player.get("token_hash", ""),
                1 if player.get("is_ai") else 0,
                1 if player.get("is_online") else 0,
                int(player.get("ap_left", 0)),
                player.get("vote_target", ""),
                player.get("vote_reason", ""),
            ),
        )
        conn.commit()


def upsert_room_evidence(room_id: str, ev: Dict[str, Any]) -> None:
    """写入或更新一张搜证卡的持有与可见性。"""
    conn = _connect()
    with _lock:
        conn.execute(
            "INSERT OR REPLACE INTO room_evidence "
            "(room_id, card_id, holder_role_id, visibility, shared_to, discovered_act) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                room_id,
                ev["card_id"],
                ev["holder_role_id"],
                ev.get("visibility", "private"),
                json.dumps(list(ev.get("shared_to") or []), ensure_ascii=False),
                int(ev.get("discovered_act", 1)),
            ),
        )
        conn.commit()


def append_room_message(room_id: str, msg: Dict[str, Any]) -> int:
    """追加一条公聊或私聊消息，返回自增 id（失败时返回 0）。"""
    conn = _connect()
    created_at = msg.get("created_at") or time.strftime("%Y-%m-%d %H:%M:%S")
    with _lock:
        cur = conn.execute(
            "INSERT INTO room_messages (room_id, act, channel, sender_role_id, sender_name, content, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                room_id,
                int(msg.get("act", 1)),
                msg.get("channel", "public"),
                msg.get("sender_role_id", ""),
                msg.get("sender_name", ""),
                msg.get("content", ""),
                created_at,
            ),
        )
        conn.commit()
        last_id = getattr(cur, "lastrowid", None)
        if isinstance(last_id, int) and last_id > 0:
            return last_id
        row = conn.execute(
            "SELECT MAX(id) FROM room_messages WHERE room_id = ?", (room_id,)
        ).fetchone()
        return int(row[0]) if row and row[0] is not None else 0


def save_ai_belief(room_id: str, role_id: str, act: int, belief: Dict[str, Any]) -> None:
    """保存 AI 角色在当前幕的私有推理账本。"""
    conn = _connect()
    with _lock:
        conn.execute(
            "INSERT OR REPLACE INTO ai_beliefs (room_id, role_id, act, belief_json, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                room_id,
                role_id,
                int(act),
                json.dumps(belief, ensure_ascii=False),
                time.strftime("%Y-%m-%d %H:%M:%S"),
            ),
        )
        conn.commit()


def load_room_full(room_id: str) -> Optional[Dict[str, Any]]:
    """按 room_id 加载完整的实体本房间状态（含席位、线索、消息、AI 推理）。"""
    conn = _connect()
    with _lock:
        room_row = conn.execute(
            "SELECT room_id, script_id, phase, act, host_player_id, deadline_at, intro_done, version "
            "FROM rooms WHERE room_id = ?",
            (room_id,),
        ).fetchone()
        if room_row is None:
            return None
        player_rows = conn.execute(
            "SELECT role_id, player_id, nickname, token_hash, is_ai, is_online, ap_left, vote_target, vote_reason "
            "FROM room_players WHERE room_id = ?",
            (room_id,),
        ).fetchall()
        ev_rows = conn.execute(
            "SELECT card_id, holder_role_id, visibility, shared_to, discovered_act "
            "FROM room_evidence WHERE room_id = ?",
            (room_id,),
        ).fetchall()
        msg_rows = conn.execute(
            "SELECT id, act, channel, sender_role_id, sender_name, content, created_at "
            "FROM room_messages WHERE room_id = ? ORDER BY id ASC",
            (room_id,),
        ).fetchall()
        belief_rows = conn.execute(
            "SELECT role_id, act, belief_json FROM ai_beliefs WHERE room_id = ? ORDER BY act ASC",
            (room_id,),
        ).fetchall()

    try:
        intro_done = json.loads(room_row[6] or "[]")
    except (TypeError, ValueError):
        intro_done = []

    players: Dict[str, Dict[str, Any]] = {}
    for r in player_rows:
        players[r[0]] = {
            "role_id": r[0],
            "player_id": r[1],
            "nickname": r[2],
            "token_hash": r[3],
            "is_ai": bool(r[4]),
            "is_online": bool(r[5]),
            "ap_left": int(r[6]),
            "vote_target": r[7] or "",
            "vote_reason": r[8] or "",
        }

    evidence: Dict[str, Dict[str, Any]] = {}
    for r in ev_rows:
        try:
            shared_to = json.loads(r[3] or "[]")
        except (TypeError, ValueError):
            shared_to = []
        evidence[r[0]] = {
            "card_id": r[0],
            "holder_role_id": r[1],
            "visibility": r[2],
            "shared_to": shared_to,
            "discovered_act": int(r[4]),
        }

    messages: List[Dict[str, Any]] = [
        {
            "id": int(r[0]),
            "act": int(r[1]),
            "channel": r[2],
            "sender_role_id": r[3],
            "sender_name": r[4],
            "content": r[5],
            "created_at": r[6],
        }
        for r in msg_rows
    ]

    beliefs: Dict[str, Dict[int, Dict[str, Any]]] = {}
    for role_id, act_num, b_raw in belief_rows:
        try:
            b_obj = json.loads(b_raw or "{}")
        except (TypeError, ValueError):
            b_obj = {}
        beliefs.setdefault(role_id, {})[int(act_num)] = b_obj

    return {
        "room_id": room_row[0],
        "script_id": room_row[1],
        "phase": room_row[2],
        "act": int(room_row[3]),
        "host_player_id": room_row[4],
        "deadline_at": float(room_row[5]),
        "intro_done": intro_done,
        "version": int(room_row[7]),
        "players": players,
        "evidence": evidence,
        "messages": messages,
        "beliefs": beliefs,
    }


def reset_room_data(room_id: str, version: int) -> None:
    """清空房间历史线索、聊天、AI 推理与投票，保留玩家席位并重置为 lobby。"""
    conn = _connect()
    now_str = time.strftime("%Y-%m-%d %H:%M:%S")
    with _lock:
        conn.execute("DELETE FROM room_evidence WHERE room_id = ?", (room_id,))
        conn.execute("DELETE FROM room_messages WHERE room_id = ?", (room_id,))
        conn.execute("DELETE FROM ai_beliefs WHERE room_id = ?", (room_id,))
        conn.execute(
            "UPDATE room_players SET ap_left = 0, vote_target = '', vote_reason = '' WHERE room_id = ?",
            (room_id,),
        )
        conn.execute(
            "UPDATE rooms SET phase = 'lobby', act = 1, deadline_at = 0.0, intro_done = '[]', "
            "version = ?, updated_at = ? WHERE room_id = ?",
            (int(version), now_str, room_id),
        )
        conn.commit()