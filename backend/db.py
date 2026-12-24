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


def _local_sqlite() -> Any:
    path = os.getenv("GAME_DB_PATH", _DEFAULT_DB_PATH)
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.execute(_SCHEMA)
    conn.commit()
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
            conn.execute(_SCHEMA)
            conn.commit()
            return conn, "Turso 云数据库（libsql 驱动）"
        except Exception as exc:
            logger.warning("libsql 驱动连接失败（%s），改用 Turso HTTP API", exc)
    conn = TursoHTTPConnection(url, token)
    conn.execute(_SCHEMA)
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