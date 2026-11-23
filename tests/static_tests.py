# -*- coding: utf-8 -*-
"""Phase A3：魔搭创空间单端口连通性测试。

同一端口（仅一个 uvicorn 进程）：
- GET / 返回 frontend/index.html（Content-Type 含 text/html，页面含聊天输入与侦探笔记本标记）；
- GET /api/init、GET /api/clues 路径不被静态挂载遮蔽；
- 页面不依赖任何外部 CDN/域名（HTML 中无 http(s):// 外部引用）；
- 记录启动命令与 CORS 观察（同源部署无需 CORS；跨源调用会因无 ACAO 头失败）。
"""
import json
import re
from pathlib import Path

import httpx

from testlib import Results

ROOT = Path(__file__).resolve().parent.parent
FRONTEND_HTML = ROOT / "frontend" / "index.html"


def run(base: str, start_cmd: str = "") -> int:
    r = Results("A3 魔搭创空间单端口连通性（端口 8765）")
    with httpx.Client(base_url=base, timeout=30, trust_env=False) as client:
        # 首页
        resp = client.get("/")
        r.check("GET / 返回 200", resp.status_code == 200, f"got {resp.status_code}")
        ct = resp.headers.get("content-type", "")
        r.check("GET / Content-Type 含 text/html", "text/html" in ct, ct)
        body = resp.text
        r.check("首页含聊天输入标记（placeholder=输入你的问话…）", "输入你的问话" in body)
        r.check("首页含发送按钮标记", ">发送<" in body or "发送</button>" in body or 'id="sendBtn"' in body)
        r.check("首页含侦探笔记本标记", "侦探笔记本" in body)
        r.check("首页含 NPC 列表区标记", "庄园人物" in body)

        # 静态文件直接访问
        resp = client.get("/index.html")
        r.check("GET /index.html 直接访问返回 200", resp.status_code == 200, f"got {resp.status_code}")

        # API 不被静态挂载遮蔽
        resp = client.get("/api/init")
        r.check("GET /api/init 不被静态遮蔽（200 且为 JSON）",
                resp.status_code == 200 and "application/json" in resp.headers.get("content-type", ""),
                f"status={resp.status_code} ct={resp.headers.get('content-type', '')}")
        try:
            data = resp.json()
            r.check("/api/init 可解析且含 world 与 npcs", isinstance(data, dict) and "world" in data and "npcs" in data)
        except Exception:
            r.check("/api/init 可解析且含 world 与 npcs", False, "JSON 解析失败")

        resp = client.get("/api/clues?session_id=static-probe")
        r.check("GET /api/clues 不被静态遮蔽（200 且为 JSON）",
                resp.status_code == 200 and resp.json() == {"clues": []},
                f"status={resp.status_code} body={resp.text[:80]}")

        # POST /api/chat 路由可达（单端口全链路）
        resp = client.post("/api/chat", json={"player_input": "单端口链路自检", "target_npc_id": "npc_butler_john", "session_id": "static-probe"}, timeout=30)
        r.check("POST /api/chat 在单端口上可达（text/event-stream）",
                resp.status_code == 200 and "text/event-stream" in resp.headers.get("content-type", ""),
                f"status={resp.status_code}")

        # 不存在的路径 → 404（静态挂载不吞 API 之外的路径）
        resp = client.get("/definitely-not-exist-xyz")
        r.check("未知路径返回 404", resp.status_code == 404, f"got {resp.status_code}")

        # 外部依赖检查（读源文件）
        html_src = FRONTEND_HTML.read_text(encoding="utf-8")
        ext_abs = re.findall(r"https?://[^\s\"'<>]+", html_src)
        ext_rel = re.findall(r"//[a-zA-Z0-9._-]+\.[a-zA-Z]{2,}(?:/|$|\s|[\"'<>])", html_src)
        r.check("HTML 无 http(s):// 外部引用（不依赖外部 CDN/域名）", not ext_abs, str(ext_abs[:5]))
        r.check("HTML 无协议相对 //cdn 类外部引用", not ext_rel, str(ext_rel[:5]))
        r.check("HTML 无 <link href> 外部样式表",
                not re.search(r'<link[^>]+href\s*=\s*["\']https?://', html_src))
        r.check("HTML 无外部 <script src>",
                not re.search(r'<script[^>]+src\s*=\s*["\']https?://', html_src))

        # CORS 观察（同源单端口部署无需 CORS；跨源无 ACAO 头）
        resp = client.options("/api/chat", headers={"Origin": "http://evil.example", "Access-Control-Request-Method": "POST"})
        acao = resp.headers.get("access-control-allow-origin")
        r.info("CORS 观察：跨源预检无 Access-Control-Allow-Origin（同源单端口部署不依赖 CORS；若前端与 API 分域部署则需加 CORS 中间件）",
               f"OPTIONS status={resp.status_code}, ACAO={acao!r}")
        resp = client.get("/api/init", headers={"Origin": "http://evil.example"})
        r.info("CORS 观察：GET /api/init 响应不含 ACAO 头",
               f"ACAO={resp.headers.get('access-control-allow-origin')!r}")

    r.info("启动命令（单端口同时服务页面与 API）",
           start_cmd or "cd backend && .venv 下 python -m uvicorn main:app --host 0.0.0.0 --port 8765")
    return r.summary()


if __name__ == "__main__":
    import sys
    sys.exit(1 if run("http://127.0.0.1:8765") else 0)
