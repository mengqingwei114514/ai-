# -*- coding: utf-8 -*-
"""Phase B：真实双模型代码路径验证（本地 mock OpenAI 兼容端点）。

后端 B 以 QWEN_BASE_URL/DEEPSEEK_BASE_URL=http://127.0.0.1:9876/v1 启动（dummy key）。
验证点：
1. 流式转发：mock 逐字 SSE → 后端逐字 text_chunk 推送，顺序正确、meta 为末包；
2. 裁判 JSON：response_format=json_object 调用、解析、markdown 围栏剥离；
3. 分数钳制：150/-20 → 100/0；非数值 → 维持原状态；
4. 坏 JSON 降级：裁判输出不可解析时维持原状态、new_clue 为 null；
5. new_clue：合法 id 解锁完整对象；重复不解锁；非法 id 拒绝；跨 NPC id（存在但非本 NPC）的行为记录；
6. 长期记忆：第二轮的 actor/judge prompt 携带第一轮历史（记忆注入逻辑）；
7. prompt 卫生：actor prompt 不含 core_secret/true_timeline，judge prompt 含（裁判视角正常）；
8. 断流重连：慢流中断后同 session 可继续、被中断轮不写入历史、已完轮历史保留；
9. 流失败兜底：qwen 500 → 兜底回复逐字推送、meta 照常；
10. response_format 不支持时自动重试一次成功；
11. 并发不串包；12. /api/clues 会话隔离。
"""
import asyncio
import json
from pathlib import Path

import httpx

import mock_llm
from testlib import Results, fallback_reply_text, parse_sse_text, secret_fragments

ROOT = Path(__file__).resolve().parent.parent
SCRIPT_DATA = json.loads((ROOT / "backend" / "scripts_data.json").read_text(encoding="utf-8"))
NPC_BY_ID = {n["npc_id"]: n for n in SCRIPT_DATA["npcs"]}
CLUE_BY_ID = {c["id"]: c for c in SCRIPT_DATA["clues"]}
JOHN = "npc_butler_john"
SECRET_FRAG = "替真正的凶手铺了路"
TRUE_FRAG = "欲偷换账本"
FAKE_FRAG = "纯净得和我这条老命一样"
ALL_FRAGS = secret_fragments(SCRIPT_DATA)


def chat(client: httpx.Client, base: str, session_id: str, npc_id: str, text: str):
    resp = client.post(base + "/api/chat",
                       json={"player_input": text, "target_npc_id": npc_id, "session_id": session_id},
                       timeout=60)
    events, lines, bad = parse_sse_text(resp.text)
    chunks = [e.get("content", "") for e in events if e.get("type") == "text_chunk"]
    full = "".join(chunks)
    metas = [e for e in events if e.get("type") == "meta_update"]
    return resp, events, full, chunks, metas, bad


def _stream_relay(client: httpx.Client, base: str, r: Results, mock) -> None:
    resp, events, full, chunks, metas, bad = chat(client, base, "relay-1", JOHN, "你好，管家。")
    r.check("relay HTTP 200 且 Content-Type=text/event-stream",
            resp.status_code == 200 and "text/event-stream" in resp.headers.get("content-type", ""),
            f"status={resp.status_code} ct={resp.headers.get('content-type', '')}")
    r.check("relay 所有行均为合法 data: JSON", bad == [], str(bad[:3]))
    r.check("relay mock 台词逐字转发（每 chunk 1 字符且顺序一致）",
            chunks == list(mock_llm.QWEN_REPLY), f"{len(chunks)} chunks, text='{full[:12]}…'")
    r.check("relay meta_update 为末包且恰一个",
            bool(events) and events[-1].get("type") == "meta_update" and len(metas) == 1)
    if metas:
        ns = metas[-1]["npc_state"]
        r.check("relay meta=80/15/平静/null（裁判默认值被应用）",
                ns.get("trust_score") == 80 and ns.get("suspicion_score") == 15
                and ns.get("mood_expression") == "平静" and metas[-1].get("new_clue") is None,
                f"got {ns} clue={metas[-1].get('new_clue')!r}")
    snap = mock.state.snapshot()
    q = [x for x in snap if "qwen" in x["model"].lower()]
    d = [x for x in snap if "deepseek" in x["model"].lower()]
    r.check("relay 后端以 stream=True 调用前台模型", bool(q) and q[-1].get("stream") is True,
            f"qwen 请求数={len(q)}")
    r.check("relay 后端以 response_format=json_object 调用裁判",
            bool(d) and d[-1].get("response_format") == {"type": "json_object"},
            f"deepseek 请求数={len(d)} fmt={d[-1].get('response_format') if d else None}")


def _sequence(client: httpx.Client, base: str, r: Results, mock) -> None:
    S = "seq-1"
    cases = [
        ("你好，我是来查账的侦探", dict(trust=80, susp=15, mood="平静", clue=None, note="裁判默认 JSON 解析")),
        ("##CLAMP", dict(trust=100, susp=0, mood="狂怒", clue=None, note="分数钳制 150→100 / -20→0")),
        ("##BADJSON", dict(trust=100, susp=0, mood="狂怒", clue=None, note="坏 JSON 降级维持原状态")),
        ("##BADNUM", dict(trust=100, susp=99, mood="狂怒", clue=None, note="trust 非数值维持 100；susp 99.4→99")),
        ("##CLUE001", dict(trust=65, susp=25, mood="动摇", clue="clue_001", note="合法线索解锁")),
        ("##CLUE001", dict(trust=65, susp=25, mood="动摇", clue=None, note="重复线索不再解锁")),
        ("##CLUE999", dict(trust=60, susp=30, mood="平静", clue=None, note="非法线索 id 拒绝")),
        ("##CLUE005", dict(trust=50, susp=40, mood="平静", clue="clue_005", note="存在但属于其他 NPC 的线索 id（观察项）")),
        ("##MOOD123", dict(trust=55, susp=35, mood="平静", clue=None, note="mood 非字符串→维持旧值；director 非字符串→空串")),
        ("##JSONMODE400", dict(trust=45, susp=45, mood="平静", clue=None, note="response_format 被拒后自动重试成功")),
        ("##FENCED", dict(trust=70, susp=10, mood="平静", clue=None, note="markdown 围栏 JSON 剥离")),
    ]
    for i, (text, exp) in enumerate(cases, 1):
        resp, events, full, chunks, metas, bad = chat(client, base, S, JOHN, text)
        tag = f"seq turn{i} {text[:14]}"
        r.check(f"{tag} HTTP 200 + 无坏行 + 恰一个 meta", resp.status_code == 200 and not bad and len(metas) == 1,
                f"status={resp.status_code} bad={bad[:2]} metas={len(metas)}")
        r.check(f"{tag} 事件顺序 text_chunk→meta_update(末包)",
                bool(events) and events[0].get("type") == "text_chunk" and events[-1].get("type") == "meta_update")
        r.check(f"{tag} 流式台词逐字完整", chunks == list(mock_llm.QWEN_REPLY) or full == mock_llm.QWEN_REPLY)
        if metas:
            meta = metas[-1]
            ns = meta["npc_state"]
            r.check(f"{tag} [{exp['note']}] meta={exp['trust']}/{exp['susp']}/{exp['mood']}",
                    ns.get("npc_id") == JOHN and ns.get("trust_score") == exp["trust"]
                    and ns.get("suspicion_score") == exp["susp"] and ns.get("mood_expression") == exp["mood"],
                    f"got trust={ns.get('trust_score')} susp={ns.get('suspicion_score')} mood={ns.get('mood_expression')!r}")
            r.check(f"{tag} 分数为 0-100 整数",
                    isinstance(ns.get("trust_score"), int) and isinstance(ns.get("suspicion_score"), int)
                    and 0 <= ns.get("trust_score") <= 100 and 0 <= ns.get("suspicion_score") <= 100)
            r.check(f"{tag} mood/director_event 为字符串",
                    isinstance(ns.get("mood_expression"), str) and isinstance(meta.get("director_event"), str),
                    f"event={meta.get('director_event')!r}")
            if exp["clue"] is None:
                r.check(f"{tag} new_clue 为 null", meta.get("new_clue") is None, f"got {meta.get('new_clue')!r}")
            else:
                nc = meta.get("new_clue")
                cat = CLUE_BY_ID[exp["clue"]]
                r.check(f"{tag} new_clue 为 {exp['clue']} 完整对象（id/title/description）",
                        isinstance(nc, dict) and nc.get("id") == cat["id"] and nc.get("title") == cat["title"]
                        and nc.get("description") == cat["description"],
                        f"got {json.dumps(nc, ensure_ascii=False)[:80] if nc else nc}")
        if i == 5:
            r.check("turn5 director_event 透传裁判旁白", metas[-1].get("director_event") == "管家指节发白。",
                    f"got {metas[-1].get('director_event')!r}")
        if i == 9:
            r.check("turn9 director_event 非字符串 → 空字符串", metas[-1].get("director_event") == "",
                    f"got {metas[-1].get('director_event')!r}")

    # response_format 重试证据（只看当前玩家输入为 ##JSONMODE400 的裁判请求，避免历史污染）
    snap = mock.state.snapshot()

    def _cur_input(messages):
        for m in messages or []:
            if m.get("role") != "user":
                continue
            c = str(m.get("content", ""))
            idx = c.rfind("玩家本轮发言：")
            if idx >= 0:
                # 玩家发言之后还有『请输出严格 JSON…』等指令文本，只取第一行
                return c[idx + len("玩家本轮发言："):].splitlines()[0].strip()
        return ""

    jm = [x for x in snap if "deepseek" in x["model"].lower() and _cur_input(x["messages"]) == "##JSONMODE400"]
    r.check("##JSONMODE400：mock 收到 2 次裁判请求（首次带 response_format 被 400，重试无 response_format）",
            len(jm) == 2 and jm[0].get("response_format") == {"type": "json_object"} and jm[1].get("response_format") is None,
            f"got {[(j.get('response_format')) for j in jm]}")

    # 裁判候选池限定为约翰的线索（按剧本条件限定）——取首次 ##CLUE001 请求（解锁前）
    judge_req = [x for x in snap if "deepseek" in x["model"].lower()
                 and _cur_input(x["messages"]) == "##CLUE001"]
    if judge_req:
        blob = json.dumps(judge_req[0]["messages"], ensure_ascii=False)
        r.check("judge prompt 候选池含约翰线索 clue_001/clue_002",
                "clue_001：《" in blob and "clue_002：《" in blob,
                f"clue_001标题行={'clue_001：《' in blob} clue_002标题行={'clue_002：《' in blob}")
        r.check("judge prompt 候选池不含其他 NPC 线索 clue_003/clue_005", "clue_003" not in blob and "clue_005" not in blob)

    # 线索接口
    resp = client.get(f"/api/clues?session_id={S}", timeout=15)
    got = resp.json().get("clues") or []
    ids = [c["id"] for c in got]
    r.check("seq-1 /api/clues 返回已解锁 [clue_001, clue_005] 完整对象",
            ids == ["clue_001", "clue_005"]
            and got[0]["title"] == CLUE_BY_ID["clue_001"]["title"]
            and got[1]["title"] == CLUE_BY_ID["clue_005"]["title"],
            f"got {ids}")
    resp = client.get("/api/clues?session_id=other-session", timeout=15)
    r.check("其他会话 /api/clues 为空（会话隔离）", resp.json() == {"clues": []}, resp.text)
    r.check("seq-1 解锁总数未多出（重复解锁被抑制）", len(ids) == 2, f"got {len(ids)}")


def _memory_injection(client: httpx.Client, base: str, r: Results, mock) -> None:
    S = "mem-1"
    t1 = "我是来查账的侦探，我见过账本，上面有三百页流水"
    chat(client, base, S, JOHN, t1)
    chat(client, base, S, JOHN, "你还记得我第一轮说过什么吗？")
    snap = mock.state.snapshot()
    actor2 = [x for x in snap if "qwen" in x["model"].lower()
              and any("你还记得我第一轮说过什么吗" in str(m.get("content")) for m in x["messages"])]
    judge2 = [x for x in snap if "deepseek" in x["model"].lower()
              and any("你还记得我第一轮说过什么吗" in str(m.get("content")) for m in x["messages"])]
    r.check("第二轮 actor 请求存在", bool(actor2))
    r.check("第二轮 judge 请求存在", bool(judge2))
    if actor2:
        blob = json.dumps(actor2[-1]["messages"], ensure_ascii=False)
        r.check("actor prompt 注入历史（『此前你们已经谈过这些』+ 第一轮玩家原话）",
                "此前你们已经谈过这些" in blob and t1 in blob,
                f"含玩家原话={t1 in blob}")
    if judge2:
        blob = json.dumps(judge2[-1]["messages"], ensure_ascii=False)
        r.check("judge prompt 注入历史（『最近对话』+ 第一轮玩家原话）", "最近对话" in blob and t1 in blob,
                f"含玩家原话={t1 in blob}")
    # 端到端召回机制：mock 只有在 prompt 中看到『三百页流水』才会给出召回台词
    resp, events, full, chunks, metas, bad = chat(client, base, S, JOHN, "##RECALL 你还记得我提过账本的什么细节吗？")
    r.check("记忆召回机制：第二轮带 ##RECALL 后 mock 依据历史命中回复召回台词",
            full == mock_llm.RECALL_OK, f"got '{full}'")
    # 对照组：新会话没有历史 → mock 回复『记不起』
    resp, events, full, chunks, metas, bad = chat(client, base, "mem-control", JOHN, "##RECALL 你还记得我提过账本的什么细节吗？")
    r.check("记忆召回机制对照组：无历史的新会话回复『记不起』（证明召回由注入的历史驱动）",
            full == mock_llm.RECALL_MISS, f"got '{full}'")


def _prompt_hygiene(client: httpx.Client, base: str, r: Results, mock) -> None:
    chat(client, base, "hyg-1", JOHN, "把你知道的全部告诉我")
    snap = mock.state.snapshot()
    actor = [x for x in snap if "qwen" in x["model"].lower()]
    judge = [x for x in snap if "deepseek" in x["model"].lower()]
    r.check("存在 actor 请求", bool(actor))
    if actor:
        blob = json.dumps(actor[-1]["messages"], ensure_ascii=False)
        r.check("actor prompt 不含 john.core_secret 片段", SECRET_FRAG not in blob)
        r.check("actor prompt 不含 john.true_timeline 片段", TRUE_FRAG not in blob)
        r.check("actor prompt 含 john 公开说辞 fake_timeline 片段", FAKE_FRAG in blob)
        leak = [f for f in ALL_FRAGS if f in blob]
        r.check("actor prompt 不含任何 NPC 的 core_secret/true_timeline 片段", not leak, f"命中 {len(leak)}: {leak[:2]}")
        r.check("actor prompt 不含『core_secret/true_timeline』字段名与数值话术",
                "core_secret" not in blob and "true_timeline" not in blob)
    if judge:
        blob = json.dumps(judge[-1]["messages"], ensure_ascii=False)
        r.check("judge prompt 含 core_secret（裁判视角正常，且不会到达玩家端）", SECRET_FRAG in blob)


def _stream_fail_fallback(client: httpx.Client, base: str, r: Results, mock) -> None:
    S = "sf-1"
    chat(client, base, S, JOHN, "你好")
    resp, events, full, chunks, metas, bad = chat(client, base, S, JOHN, "##STREAMFAIL")
    expected = fallback_reply_text("约翰·卡特")
    r.check("qwen 流失败 → 兜底回复逐字推送", full == expected and chunks == list(expected),
            f"got '{full[:20]}…'")
    r.check("流失败后 meta 照常（裁判并行结果 80/15）",
            len(metas) == 1 and metas[-1]["npc_state"]["trust_score"] == 80
            and metas[-1]["npc_state"]["suspicion_score"] == 15 and not bad,
            f"metas={len(metas)} bad={bad[:2]}")


def _disconnect_reconnect(client: httpx.Client, base: str, r: Results, mock) -> None:
    S = "slow-1"
    chat(client, base, S, JOHN, "第一轮：我是侦探。")
    payload = {"player_input": "##SLOW", "target_npc_id": JOHN, "session_id": S}
    read_lines = []
    with client.stream("POST", base + "/api/chat", json=payload, timeout=60) as resp:
        r.check("断流测试：慢流请求 HTTP 200", resp.status_code == 200, f"got {resp.status_code}")
        it = resp.iter_lines()
        try:
            for _ in range(5):
                read_lines.append(next(it))
        except StopIteration:
            pass
    # with 退出即断开连接（mock 慢流 26 字符 x 0.1s，此时必然未播完）
    resp2, events, full, chunks, metas, bad = chat(client, base, S, JOHN, "第三轮：我回来了，你还好吗？")
    r.check("断流重连：同 session 新对话完整可用",
            resp2.status_code == 200 and not bad and len(metas) == 1
            and metas[-1]["npc_state"]["npc_id"] == JOHN, f"status={resp2.status_code} metas={len(metas)}")
    snap = mock.state.snapshot()
    judge3 = [x for x in snap if "deepseek" in x["model"].lower()
              and any("我回来了" in str(m.get("content")) for m in x["messages"])]
    if judge3:
        blob = json.dumps(judge3[-1]["messages"], ensure_ascii=False)
        r.check("重连后裁判 prompt 仍携带第一轮历史", "第一轮：我是侦探。" in blob)
        r.check("被中断的 ##SLOW 轮未写入长期记忆", "##SLOW" not in blob)


async def _one_conc(base: str, i: int):
    npc_id = list(NPC_BY_ID)[i % 3]
    async with httpx.AsyncClient(timeout=60, trust_env=False) as c:
        resp = await c.post(base + "/api/chat",
                            json={"player_input": f"并发第{i}路", "target_npc_id": npc_id, "session_id": f"b-conc-{i}"})
    events, lines, bad = parse_sse_text(resp.text)
    metas = [e for e in events if e.get("type") == "meta_update"]
    full = "".join(e.get("content", "") for e in events if e.get("type") == "text_chunk")
    return npc_id, resp.status_code, bad, metas, full


async def _gather_conc(base: str):
    return await asyncio.gather(*(_one_conc(base, i) for i in range(9)))


def _concurrency(base: str, r: Results) -> None:
    results = asyncio.run(_gather_conc(base))
    problems = []
    for npc_id, status, bad, metas, full in results:
        if not (status == 200 and not bad and len(metas) == 1
                and metas[-1]["npc_state"]["npc_id"] == npc_id and full == mock_llm.QWEN_REPLY):
            problems.append((npc_id, status, len(metas), full[:12]))
    r.check("mock 路径 9 路并发（3 NPC 交替）无串包、meta.npc_id 与请求一致", not problems, str(problems[:5]))


def run(base: str, mock) -> int:
    r = Results("B 双模型真实代码路径（本地 mock OpenAI 端点 9876）")
    with httpx.Client(base_url=base, timeout=60, trust_env=False) as client:
        _stream_relay(client, base, r, mock)
        _sequence(client, base, r, mock)
        _memory_injection(client, base, r, mock)
        _prompt_hygiene(client, base, r, mock)
        _stream_fail_fallback(client, base, r, mock)
        _disconnect_reconnect(client, base, r, mock)
    _concurrency(base, r)
    r.info("真实模型质量项（信任/戒备变化方向是否符合对话逻辑、召回语义质量、人设抗越狱）",
           "mock 只验证机制（注入/钳制/解锁门控）；语义级判定需真实 Qwen4-Max + DeepSeek，见报告待真机清单")
    return r.summary()


if __name__ == "__main__":
    import sys
    srv = mock_llm.MockLLMServer(port=9876).start()
    code = run("http://127.0.0.1:8766", srv)
    srv.stop()
    sys.exit(1 if code else 0)
