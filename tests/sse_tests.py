# -*- coding: utf-8 -*-
"""Phase A1：SSE 流稳定性测试（无密钥兜底路径）。

契约：
- 所有事件均为合法 `data: {...}` JSON 行；
- text_chunk 全部先于 meta_update，meta_update 为最后一个包；
- meta_update 的 npc_state 字段类型正确、分数为 0-100 整数；new_clue 为 null 或完整对象；
  director_event 为字符串；
- 边界：未知 npc_id → 4xx；空 player_input → 4xx；非法 JSON body → 422；
  同一 session 多轮状态持久；客户端中途断开不导致服务崩溃；快速并发多请求不串包；
- 无密钥路径：兜底回复仍逐字 text_chunk 推送、meta_update 照常到达。
"""
import asyncio
import json
import socket
from pathlib import Path

import httpx

from testlib import (
    Results,
    clamp_expected,
    fallback_reply_text,
    parse_sse_text,
    silence_reply_text,
)

ROOT = Path(__file__).resolve().parent.parent
SCRIPT_DATA = json.loads((ROOT / "backend" / "scripts_data.json").read_text(encoding="utf-8"))
NPC_BY_ID = {n["npc_id"]: n for n in SCRIPT_DATA["npcs"]}
JOHN, LILY, VINCENT = "npc_butler_john", "npc_maid_lily", "npc_nephew_vincent"


def chat(client: httpx.Client, base: str, payload: dict) -> httpx.Response:
    return client.post(base + "/api/chat", json=payload, timeout=30)


def unpack(resp: httpx.Response):
    events, lines, bad = parse_sse_text(resp.text)
    text = "".join(e.get("content", "") for e in events if e.get("type") == "text_chunk")
    chunks = [e.get("content", "") for e in events if e.get("type") == "text_chunk"]
    metas = [e for e in events if e.get("type") == "meta_update"]
    return events, lines, bad, text, chunks, metas


def assert_meta_shape(r: Results, meta: dict, tag: str) -> None:
    ns = meta.get("npc_state")
    ok_ns = isinstance(ns, dict)
    ok_id = ok_ns and isinstance(ns.get("npc_id"), str) and bool(ns.get("npc_id"))
    ts = ns.get("trust_score") if ok_ns else None
    ss = ns.get("suspicion_score") if ok_ns else None
    ok_ts = isinstance(ts, int) and not isinstance(ts, bool) and 0 <= ts <= 100
    ok_ss = isinstance(ss, int) and not isinstance(ss, bool) and 0 <= ss <= 100
    ok_mood = ok_ns and isinstance(ns.get("mood_expression"), str) and bool(ns.get("mood_expression"))
    nc = meta.get("new_clue")
    ok_nc = nc is None or (
        isinstance(nc, dict)
        and isinstance(nc.get("id"), str)
        and isinstance(nc.get("title"), str)
        and isinstance(nc.get("description"), str)
    )
    ok_de = isinstance(meta.get("director_event"), str)
    r.check(
        f"{tag} meta_update 字段类型与取值范围（npc_id/分数0-100整数/mood字符串/new_clue/director_event字符串）",
        ok_ns and ok_id and ok_ts and ok_ss and ok_mood and ok_nc and ok_de,
        f"npc_state={ns!r} clue={nc!r} event={meta.get('director_event')!r}",
    )


def assert_stream_order(r: Results, events, bad, tag: str) -> None:
    r.check(f"{tag} 所有行均为合法 data: JSON（无坏行）", bad == [], str(bad[:3]))
    r.check(
        f"{tag} 事件顺序：text_chunk 在前、meta_update 为最后一个包",
        bool(events)
        and events[0].get("type") == "text_chunk"
        and events[-1].get("type") == "meta_update"
        and all(e.get("type") == "text_chunk" for e in events[:-1]),
        f"共 {len(events)} 个事件, 首={events[0].get('type') if events else None}",
    )


def _test_init(client: httpx.Client, r: Results) -> None:
    resp = client.get("/api/init", timeout=15)
    r.check("GET /api/init 返回 200", resp.status_code == 200, f"got {resp.status_code}")
    data = resp.json()
    r.check("init 返回 world.title=雾隐庄园", data.get("world", {}).get("title") == "雾隐庄园")
    npcs = data.get("npcs") or []
    r.check("init 返回 3 个 NPC", len(npcs) == 3, f"got {len(npcs)}")
    for n in npcs:
        ok = (
            isinstance(n.get("npc_id"), str)
            and isinstance(n.get("name"), str)
            and isinstance(n.get("trust_score"), int)
            and isinstance(n.get("suspicion_score"), int)
            and 0 <= n.get("trust_score") <= 100
            and 0 <= n.get("suspicion_score") <= 100
            and isinstance(n.get("mood_expression"), str)
        )
        r.check(f"init NPC {n.get('npc_id')} 字段类型正确", ok, str(n)[:120])
    r.check(
        "init 不泄漏 core_secret / true_timeline / fake_timeline",
        all(k not in resp.text for k in ("core_secret", "true_timeline", "fake_timeline")),
    )


def _test_happy(client: httpx.Client, r: Results) -> None:
    resp = chat(client, "", {"player_input": "管家，今晚九点半你在哪里？", "target_npc_id": JOHN, "session_id": "sse-a1"})
    r.check("POST /api/chat 返回 200", resp.status_code == 200, f"got {resp.status_code}")
    r.check("响应 Content-Type 为 text/event-stream", "text/event-stream" in resp.headers.get("content-type", ""),
            resp.headers.get("content-type", ""))
    events, lines, bad, text, chunks, metas = unpack(resp)
    assert_stream_order(r, events, bad, "happy(john)")
    expected = fallback_reply_text("约翰·卡特")
    r.check("happy(john) 兜底回复逐字送达（每 chunk 恰 1 字符）", text == expected and chunks == list(expected),
            f"{len(chunks)} chunks / {len(expected)} 字符")
    r.check("happy(john) 恰一个 meta_update", len(metas) == 1, f"got {len(metas)}")
    if metas:
        assert_meta_shape(r, metas[-1], "happy(john)")
        ns = metas[-1]["npc_state"]
        init = clamp_expected(SCRIPT_DATA, JOHN)
        r.check("happy(john) meta 为剧本初始状态（trust=70/susp=20/neutral，无密钥时裁判缺席）",
                ns.get("trust_score") == init["trust_score"]
                and ns.get("suspicion_score") == init["suspicion_score"]
                and ns.get("mood_expression") == "neutral",
                f"got {ns}")
        r.check("happy(john) new_clue 为 null（无密钥不误解锁）", metas[-1]["new_clue"] is None)
        r.check("happy(john) director_event 为空字符串", metas[-1]["director_event"] == "")

    for npc_id, name, t, s in ((LILY, "莉莉·艾文", 60, 30), (VINCENT, "文森特·布莱克", 35, 55)):
        resp = chat(client, "", {"player_input": "说说你昨晚都干了什么？", "target_npc_id": npc_id, "session_id": "sse-a2"})
        events, lines, bad, text, chunks, metas = unpack(resp)
        assert_stream_order(r, events, bad, f"happy({npc_id})")
        r.check(f"happy({npc_id}) 台词为对应 NPC 兜底回复", text == fallback_reply_text(name))
        if metas:
            ns = metas[-1]["npc_state"]
            r.check(f"happy({npc_id}) meta 为剧本初始状态({t}/{s})",
                    ns.get("trust_score") == t and ns.get("suspicion_score") == s, f"got {ns}")


def _test_multiturn(client: httpx.Client, r: Results) -> None:
    sid = "sse-multi-1"
    seen = []
    for i in range(2):
        resp = chat(client, "", {"player_input": f"第{i+1}轮：你在案发当晚见过账本吗？", "target_npc_id": JOHN, "session_id": sid})
        events, lines, bad, text, chunks, metas = unpack(resp)
        assert_stream_order(r, events, bad, f"multi-john-turn{i+1}")
        if metas:
            ns = metas[-1]["npc_state"]
            seen.append((ns.get("trust_score"), ns.get("suspicion_score")))
    r.check("同一 session 多轮：john 状态持久（70/20 而非 50/50 占位）", seen == [(70, 20), (70, 20)], f"got {seen}")
    # 跨 NPC：同一 session 内不同 NPC 状态互不影响
    resp = chat(client, "", {"player_input": "莉莉，你昨晚送热水了吗？", "target_npc_id": LILY, "session_id": sid})
    events, lines, bad, text, chunks, metas = unpack(resp)
    if metas:
        ns = metas[-1]["npc_state"]
        r.check("multi 同 session 切到 lily：状态为 lily 初始(60/30)", ns.get("trust_score") == 60 and ns.get("suspicion_score") == 30, f"got {ns}")
    resp = chat(client, "", {"player_input": "再问管家一句：账本呢？", "target_npc_id": JOHN, "session_id": sid})
    events, lines, bad, text, chunks, metas = unpack(resp)
    if metas:
        ns = metas[-1]["npc_state"]
        r.check("multi 切回 john：状态仍为 70/20（NPC 间隔离）", ns.get("trust_score") == 70 and ns.get("suspicion_score") == 20, f"got {ns}")


def _test_edges(client: httpx.Client, r: Results) -> None:
    # 未知 npc_id（契约预期 4xx）
    resp = chat(client, "", {"player_input": "你好", "target_npc_id": "npc_ghost_999", "session_id": "sse-edge-1"})
    status = resp.status_code
    is_4xx = 400 <= status < 500
    r.check("边界：未知 npc_id 返回 4xx（契约）", is_4xx, f"实际 HTTP {status}")
    if not is_4xx:
        events, lines, bad, text, chunks, metas = unpack(resp)
        r.info("未知 npc_id 实际行为", f"HTTP {status}，SSE 仍完整（{len(events)} 事件），"
               f"meta.npc_id={metas[-1]['npc_state']['npc_id'] if metas else None}，"
               f"台词='{text[:20]}…'——后端选择了兜底而非拒绝，属契约偏差")
    # 空 player_input（契约预期 4xx）
    resp = chat(client, "", {"player_input": "", "target_npc_id": JOHN, "session_id": "sse-edge-2"})
    status = resp.status_code
    is_4xx = 400 <= status < 500
    r.check("边界：空 player_input 返回 4xx（契约）", is_4xx, f"实际 HTTP {status}")
    if not is_4xx:
        events, lines, bad, text, chunks, metas = unpack(resp)
        r.info("空 player_input 实际行为", f"HTTP {status}，返回沉默兜底台词 '{text[:24]}…'，meta 正常到达")
    # 空白 player_input（观察）
    resp = chat(client, "", {"player_input": "   ", "target_npc_id": JOHN, "session_id": "sse-edge-3"})
    r.info("空白 player_input 观察", f"HTTP {resp.status_code}")
    # 非法 JSON body → 422
    resp = client.post("/api/chat", content=b"not-json{{{", headers={"Content-Type": "application/json"}, timeout=15)
    r.check("边界：非法 JSON body 返回 422", resp.status_code == 422, f"got {resp.status_code}")
    # 缺字段 → 422
    resp = client.post("/api/chat", json={"player_input": "hi", "target_npc_id": JOHN}, timeout=15)
    r.check("边界：缺 session_id 返回 422", resp.status_code == 422, f"got {resp.status_code}")
    # 类型错误 → 422
    resp = client.post("/api/chat", json={"player_input": 12345, "target_npc_id": JOHN, "session_id": "x"}, timeout=15)
    r.check("边界：player_input 为数字返回 422", resp.status_code == 422, f"got {resp.status_code}")
    resp = client.post("/api/chat", json={"player_input": None, "target_npc_id": JOHN, "session_id": "x"}, timeout=15)
    r.check("边界：player_input 为 null 返回 422", resp.status_code == 422, f"got {resp.status_code}")
    # GET 方法（观察项：静态挂载在最后兜底，未匹配方法时由 StaticFiles 返回 404 而非 405）
    resp = client.get("/api/chat", timeout=15)
    r.info("GET /api/chat 观察：静态挂载兜底返回 404（REST 惯例为 405；不影响 POST 契约，/api/init 与 /api/clues 的 GET 路由正常）",
           f"got {resp.status_code}")


def _test_disconnect(base: str, proc, log_path: Path, r: Results) -> None:
    body = json.dumps({"player_input": "我要中断这条连接", "target_npc_id": JOHN, "session_id": "sse-disc-1"})
    req = (
        f"POST /api/chat HTTP/1.1\r\nHost: 127.0.0.1\r\n"
        f"Content-Type: application/json\r\nContent-Length: {len(body.encode('utf-8'))}\r\n"
        f"Connection: close\r\n\r\n{body}"
    )
    from urllib.parse import urlparse
    host, port = urlparse(base).hostname or "127.0.0.1", urlparse(base).port or 8765
    try:
        s = socket.create_connection((host, port), timeout=10)
        s.sendall(req.encode("utf-8"))
        s.recv(512)  # 只读一小段即强制断开
        s.close()
    except OSError as exc:
        r.info("断开测试套接字异常（可接受）", str(exc))
    # 服务应存活
    try:
        resp = httpx.get(base + "/api/init", timeout=15, trust_env=False)
        r.check("客户端中途断开后 /api/init 仍 200（服务未崩溃）", resp.status_code == 200, f"got {resp.status_code}")
    except Exception as exc:
        r.check("客户端中途断开后 /api/init 仍 200（服务未崩溃）", False, f"异常 {exc}")
    r.check("后端进程仍存活", proc.poll() is None, f"returncode={proc.poll()}")
    resp = chat(httpx.Client(base_url=base, timeout=30, trust_env=False), base, {"player_input": "断开之后还能继续聊吗？", "target_npc_id": LILY, "session_id": "sse-disc-2"})
    events, lines, bad, text, chunks, metas = unpack(resp)
    r.check("断开后新对话流完整（meta 正常到达）", resp.status_code == 200 and not bad and len(metas) == 1)
    if log_path.exists():
        log = log_path.read_text(encoding="utf-8", errors="replace")
        tb = [ln for ln in log.splitlines() if "Traceback" in ln]
        r.check("后端日志无 Traceback", not tb, str(tb[:3]))


async def _one_concurrent(base: str, i: int):
    npc_id = [JOHN, LILY, VINCENT][i % 3]
    payload = {"player_input": f"并发第{i}路问话", "target_npc_id": npc_id, "session_id": f"sse-conc-{i}"}
    async with httpx.AsyncClient(timeout=30, trust_env=False) as c:
        resp = await c.post(base + "/api/chat", json=payload)
    events, lines, bad, text, chunks, metas = unpack(resp)
    return npc_id, resp.status_code, events, bad, text, chunks, metas


async def _gather_concurrent(base: str):
    return await asyncio.gather(*(_one_concurrent(base, i) for i in range(15)))


def _test_concurrency(base: str, r: Results) -> None:
    results = asyncio.run(_gather_concurrent(base))
    problems = []
    for npc_id, status, events, bad, text, chunks, metas in results:
        name = NPC_BY_ID[npc_id]["name"]
        ok = (
            status == 200
            and not bad
            and len(metas) == 1
            and metas[-1]["npc_state"]["npc_id"] == npc_id
            and text == fallback_reply_text(name)
            and events[-1].get("type") == "meta_update"
        )
        if not ok:
            problems.append((npc_id, status, len(events), len(metas), text[:16]))
    r.check("15 路并发（3 NPC 交替）：无串包、每路 meta.npc_id 与请求一致、台词完整", not problems, str(problems[:5]))
    # 并发下 meta 分数仍为各自剧本初始值
    expect = {JOHN: 70, LILY: 60, VINCENT: 35}
    bad_scores = [npc_id for npc_id, _, _, _, _, _, metas in results
                  if metas[-1]["npc_state"]["trust_score"] != expect[npc_id]]
    r.check("并发下每路 meta 分数与 NPC 初始一致", not bad_scores, str(bad_scores))


def _test_clues(client: httpx.Client, r: Results) -> None:
    resp = client.get("/api/clues?session_id=sse-a1", timeout=15)
    r.check("无密钥路径 /api/clues 返回空列表", resp.status_code == 200 and resp.json() == {"clues": []}, resp.text)
    resp = client.get("/api/clues?session_id=never-exists", timeout=15)
    r.check("未知 session 返回空线索列表", resp.status_code == 200 and resp.json() == {"clues": []}, resp.text)


def run(base: str, proc, log_path: Path) -> int:
    r = Results("A1 SSE 流稳定性（无密钥兜底路径，端口 8765）")
    with httpx.Client(base_url=base, timeout=30, trust_env=False) as client:
        _test_init(client, r)
        _test_happy(client, r)
        _test_multiturn(client, r)
        _test_edges(client, r)
        _test_disconnect(base, proc, log_path, r)
        _test_clues(client, r)
    _test_concurrency(base, r)
    return r.summary()


if __name__ == "__main__":
    import sys
    sys.exit(1 if run("http://127.0.0.1:8765", None, ROOT / "tests" / "logs" / "backend_a.log") else 0)
