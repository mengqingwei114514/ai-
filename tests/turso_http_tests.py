# -*- coding: utf-8 -*-
"""云存档回退路径测试：Turso SQL over HTTP 后端（零依赖）与三级降级。

线上事故复现：容器缺少 libsql-experimental 时，旧实现直接抛错，
CREATE TABLE 从未执行，Turso 控制台报「no such table: sessions」。
本套件用本地 mock Turso /v2/pipeline 端点验证：
- 缺驱动时自动走 HTTP，首次连接自动建表；
- 读写往返、参数绑定、存档概要与会话隔离；
- 鉴权失败 / 端点不可达时降级本地 SQLite，游戏读写仍可用。
只读 backend/ 与 frontend/，不修改任何业务文件。
"""
import json
import os
import sqlite3
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from testlib import Results

ROOT = Path(__file__).resolve().parent.parent
MOCK_PORT = 9877
TOKEN = "mock-turso-token"


def _encode(value: Any) -> Dict[str, Any]:
    if value is None:
        return {"type": "null"}
    if isinstance(value, int):
        return {"type": "integer", "value": str(value)}
    if isinstance(value, float):
        return {"type": "float", "value": value}
    if isinstance(value, (bytes, bytearray)):
        import base64
        return {"type": "blob", "base64": base64.b64encode(bytes(value)).decode("ascii")}
    return {"type": "text", "value": str(value)}


def _decode(arg: Dict[str, Any]) -> Any:
    kind = arg.get("type")
    if kind == "null":
        return None
    if kind == "integer":
        return int(arg["value"])
    if kind == "float":
        return float(arg["value"])
    if kind == "blob":
        import base64
        return base64.b64decode(arg.get("base64") or "")
    return arg.get("value")


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # 静音访问日志
        pass

    def _send(self, code: int, payload: Dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):  # noqa: N802
        srv = self.server
        if self.path != "/v2/pipeline":
            self._send(404, {"error": "not found"})
            return
        auth = self.headers.get("Authorization", "")
        srv.auth_headers.append(auth)
        if srv.reject_auth or auth != "Bearer " + TOKEN:
            self._send(401, {"error": "unauthorized"})
            return
        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception as exc:
            self._send(400, {"error": str(exc)})
            return

        results: List[Dict[str, Any]] = []
        for req in body.get("requests", []):
            if req.get("type") == "close":
                results.append({"type": "ok", "response": {"type": "close"}})
                continue
            stmt = req.get("stmt") or {}
            sql = stmt.get("sql", "")
            args = [_decode(a) for a in (stmt.get("args") or [])]
            srv.statements.append((sql, stmt.get("args") or []))
            try:
                with srv.db_lock:
                    cur = srv.db.execute(sql, args)
                    cols = [{"name": d[0]} for d in (cur.description or [])]
                    rows = [[_encode(v) for v in row] for row in cur.fetchall()]
                    affected = cur.rowcount
                    srv.db.commit()
                results.append({
                    "type": "ok",
                    "response": {
                        "type": "execute",
                        "result": {
                            "cols": cols, "rows": rows,
                            "affected_row_count": affected,
                            "last_insert_rowid": None,
                            "query_duration_ms": 0.1,
                        },
                    },
                })
            except Exception as exc:
                results.append({"type": "error", "error": {"message": str(exc)}})
        self._send(200, {"results": results})


class MockTurso:
    """最小 Turso HTTP 端点：把 /v2/pipeline 的 SQL 落到内存 SQLite。"""

    def __init__(self, port: int = MOCK_PORT):
        self.port = port
        self.httpd: Optional[ThreadingHTTPServer] = None
        self.thread: Optional[threading.Thread] = None

    def start(self) -> "MockTurso":
        self.httpd = ThreadingHTTPServer(("127.0.0.1", self.port), _Handler)
        self.httpd.db = sqlite3.connect(":memory:", check_same_thread=False)
        self.httpd.db_lock = threading.Lock()
        self.httpd.statements = []
        self.httpd.auth_headers = []
        self.httpd.reject_auth = False
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        return self

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def statements(self) -> List[Tuple[str, list]]:
        return self.httpd.statements

    def table_exists(self, name: str = "sessions") -> bool:
        with self.httpd.db_lock:
            row = self.httpd.db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (name,)
            ).fetchone()
        return row is not None

    def stop(self) -> None:
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()
            with self.httpd.db_lock:
                self.httpd.db.close()


def _reset_db_module(db, env: Dict[str, str]) -> None:
    """重置 db 模块的单例连接并按场景注入环境变量。"""
    for key in ("TURSO_DATABASE_URL", "TURSO_AUTH_TOKEN", "GAME_DB_PATH"):
        os.environ.pop(key, None)
    os.environ.update(env)
    db._conn = None
    db._backend_name = "未初始化"


def run(base: str = "", logs_dir: Optional[Path] = None) -> int:
    r = Results("云存档 Turso HTTP 回退与降级")
    sys.path.insert(0, str(ROOT))
    try:
        from backend import db  # noqa: E402
    except Exception as exc:
        r.check("可导入 backend.db", False, f"{exc}")
        return r.summary()

    saved_env = {k: os.environ.get(k) for k in ("TURSO_DATABASE_URL", "TURSO_AUTH_TOKEN", "GAME_DB_PATH")}
    saved_conn, saved_name = db._conn, db._backend_name
    logs = Path(logs_dir) if logs_dir else Path(__file__).resolve().parent / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    fallback_db = logs / "turso_fallback.db"
    if fallback_db.exists():
        fallback_db.unlink()

    mock = MockTurso().start()
    payload = {
        "npc_states": {"npc_butler_john": {"trust_score": 65, "suspicion_score": 25, "mood_expression": "动摇"}},
        "unlocked_clues": ["clue_001", "clue_002"],
        "history": [{"player": "酒壶里的镇静剂你怎么解释？", "npc_id": "npc_butler_john",
                     "npc_name": "约翰·卡特", "npc_reply": "（指尖一顿）恕我直言，那酒纯净得很。"}],
    }
    try:
        # ---------- 场景 1：缺驱动 → HTTP 后端 + 自动建表 ----------
        _reset_db_module(db, {
            "TURSO_DATABASE_URL": mock.url,
            "TURSO_AUTH_TOKEN": TOKEN,
            "GAME_DB_PATH": str(fallback_db),
        })
        db.save_session("cloud-1", payload)
        r.check("缺 libsql 驱动时自动启用 Turso HTTP 后端",
                "HTTP" in db.backend_name(), db.backend_name())
        r.check("首次连接自动建表（无需控制台手工建 sessions 表）",
                mock.table_exists("sessions")
                and any("CREATE TABLE IF NOT EXISTS sessions" in s for s, _ in mock.statements))
        r.check("请求携带 Bearer 鉴权头",
                any(h == "Bearer " + TOKEN for h in mock.httpd.auth_headers))

        got = db.load_session("cloud-1")
        r.check("云端读写往返一致（中文/嵌套 JSON 无损）", got == payload,
                f"got={json.dumps(got, ensure_ascii=False)[:120]}")

        # 参数绑定：全部以占位符 + args 传参，不做字符串拼接
        insert_args = [a for s, a in mock.statements if s.startswith("INSERT OR REPLACE")]
        r.check("写入使用参数绑定（5 个 text 参数，无 SQL 拼接）",
                bool(insert_args) and len(insert_args[0]) == 5
                and all(x.get("type") == "text" for x in insert_args[0]),
                f"args_types={[x.get('type') for x in (insert_args[0] if insert_args else [])]}")

        db.save_session("cloud-2", {**payload, "unlocked_clues": ["clue_003"]})
        saves = db.list_saves(["cloud-1", "cloud-2", "ghost"])
        r.check("存档概要返回两条且不含未知会话",
                len(saves) == 2 and {s["session_id"] for s in saves} == {"cloud-1", "cloud-2"},
                f"got={[s['session_id'] for s in saves]}")
        by_id = {s["session_id"]: s for s in saves}
        r.check("概要 clues_found 正确（cloud-1=2 / cloud-2=1）",
                by_id.get("cloud-1", {}).get("clues_found") == 2
                and by_id.get("cloud-2", {}).get("clues_found") == 1)
        r.check("未知会话 load 返回 None", db.load_session("ghost") is None)
        try:
            db.ping()
            r.check("ping 连通性探测通过", True)
        except Exception as exc:
            r.check("ping 连通性探测通过", False, str(exc))

        # ---------- 场景 2：鉴权失败 → 降级本地 SQLite，游戏仍可玩 ----------
        mock.httpd.reject_auth = True
        _reset_db_module(db, {
            "TURSO_DATABASE_URL": mock.url,
            "TURSO_AUTH_TOKEN": "wrong-token",
            "GAME_DB_PATH": str(fallback_db),
        })
        db.save_session("local-1", payload)
        r.check("云库鉴权失败时降级本地 SQLite（不再抛错中断）",
                "本地" in db.backend_name(), db.backend_name())
        r.check("降级后读写仍完整可用", db.load_session("local-1") == payload)
        mock.httpd.reject_auth = False

        # ---------- 场景 3：端点不可达 → 同样降级 ----------
        _reset_db_module(db, {
            "TURSO_DATABASE_URL": "http://127.0.0.1:9899",
            "TURSO_AUTH_TOKEN": TOKEN,
            "GAME_DB_PATH": str(fallback_db),
        })
        db.save_session("local-2", payload)
        r.check("云库不可达时降级本地 SQLite", "本地" in db.backend_name(), db.backend_name())
        r.check("降级后历史存档不丢（同库可读回先前会话）",
                db.load_session("local-1") == payload and db.load_session("local-2") == payload)

        # ---------- 场景 4：未配置云变量 → 本地 SQLite ----------
        _reset_db_module(db, {"GAME_DB_PATH": str(fallback_db)})
        db.save_session("local-3", payload)
        r.check("未配置 Turso 时使用本地 SQLite", "本地" in db.backend_name(), db.backend_name())

        # ---------- 场景 5：/api/health 诊断端点 ----------
        if base:
            import httpx
            try:
                with httpx.Client(base_url=base, timeout=30, trust_env=False) as c:
                    resp = c.get("/api/health")
                data = resp.json()
                r.check("GET /api/health 返回 200", resp.status_code == 200, f"got {resp.status_code}")
                storage = data.get("storage") or {}
                models = data.get("models") or {}
                r.check("health 含存档后端与连通状态",
                        isinstance(storage.get("backend"), str) and storage.get("backend")
                        and isinstance(storage.get("ok"), bool),
                        f"storage={storage}")
                r.check("health 含双模型就绪情况",
                        all(k in models for k in ("actor", "judge"))
                        and isinstance(models["actor"].get("key_ready"), bool)
                        and isinstance(models["judge"].get("key_ready"), bool))
                r.check("health 剧本统计正确（3 NPC / 7 线索）",
                        (data.get("script") or {}).get("npc_count") == 3
                        and (data.get("script") or {}).get("clue_count") == 7,
                        f"script={data.get('script')}")
                r.check("health 不泄漏任何密钥字段",
                        not any(k in resp.text.lower() for k in ("api_key", "auth_token", "apikey", "token=")))
            except Exception as exc:
                r.check("/api/health 可访问", False, str(exc))
        else:
            r.info("/api/health 检查", "未提供后端地址，跳过（由 run_all 传入）")
    finally:
        mock.stop()
        _reset_db_module(db, {})
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        db._conn, db._backend_name = saved_conn, saved_name

    return r.summary()


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        os.environ.pop(k, None)
    os.environ["NO_PROXY"] = "*"
    os.environ["no_proxy"] = "*"
    sys.exit(run())