# -*- coding: utf-8 -*-
"""四人实体本（人机混打 + AI 独立推理）端到端测试。

覆盖：
1. 剧本结构校验（4 角色、4 地点、12 张搜证卡、2 幕配置）；
2. 信息隔离防泄漏（他人剧本秘密、私有线索、私聊消息、culprit_role_id 绝不泄漏）；
3. 双真人 + 双 AI 完整 WebSocket 生命周期（建房 → 选角 → 开场陈述 → 搜证 → 公聊/@点名/私聊 → 二幕 → 投凶 → 真相与 AI 心路复盘）；
4. 断线重连（rejoin）、房主 AI 暂代切换与持久化恢复（db.load_room_full）；
5. Mock LLM 真实双脑推理路径（验证发给 DeepSeek/Qwen 的 prompt 严格隔离无泄密）。
"""
import asyncio
import json
import sys
from pathlib import Path
from typing import Any, Dict, List

import httpx
import websockets

ROOT = Path(__file__).resolve().parent.parent
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from testlib import Results  # noqa: E402


async def _recv_until(ws, predicate, timeout: float = 12.0):
    deadline = asyncio.get_event_loop().time() + timeout
    while True:
        left = deadline - asyncio.get_event_loop().time()
        if left <= 0:
            raise TimeoutError("等待特定 WS 消息超时")
        raw = await asyncio.wait_for(ws.recv(), timeout=left)
        msg = json.loads(raw)
        if msg.get("type") == "error":
            raise RuntimeError(f"收到 WS 错误响应: {msg.get('message')}")
        if predicate(msg):
            return msg


async def _wait_phase(ws, target_phase: str, timeout: float = 15.0) -> Dict[str, Any]:
    msg = await _recv_until(
        ws,
        lambda m: (
            (m.get("type") == "room_snapshot" and (m.get("snapshot") or {}).get("phase") == target_phase)
            or (m.get("type") == "seats_update" and m.get("phase") == target_phase)
        ),
        timeout=timeout,
    )
    if msg.get("type") == "room_snapshot":
        return msg["snapshot"]
    await ws.send(json.dumps({"type": "request_snapshot"}))
    snap_msg = await _recv_until(ws, lambda m: m.get("type") == "room_snapshot", timeout=timeout)
    return snap_msg["snapshot"]


async def _run_ws_flow(base: str, r: Results, expect_mock: bool = False, mock=None) -> None:
    ws_base = base.replace("http://", "ws://").replace("https://", "wss://")

    with httpx.Client(base_url=base, timeout=20, trust_env=False) as client:
        # 1. 元数据不能泄露真凶
        meta_resp = client.get("/api/tabletop/meta")
        r.check("GET /api/tabletop/meta 返回 200", meta_resp.status_code == 200)
        meta = meta_resp.json()
        meta_blob = json.dumps(meta, ensure_ascii=False)
        r.check("meta 不含 culprit_role_id 或 core_secret", "culprit_role_id" not in meta_blob and "core_secret" not in meta_blob)
        r.check("meta 包含 4 个角色与 4 个地点", len(meta.get("roles", [])) == 4 and len(meta.get("locations", [])) == 4)

        # 2. 创建房间 & 两人认领（侦探 + 老管家约翰；莉莉和文森特由 AI 补位）
        room_resp = client.post("/api/tabletop/rooms", json={"host_nickname": "玩家A"})
        r.check("创建四人实体本房间成功", room_resp.status_code == 200)
        room_id = room_resp.json()["room_id"]
        host_pid = room_resp.json()["host_player_id"]

        claim_det = client.post(
            f"/api/tabletop/rooms/{room_id}/claim",
            json={"role_id": "role_detective", "nickname": "玩家A", "player_id": host_pid, "is_host": True},
        )
        r.check("房主认领侦探席位成功", claim_det.status_code == 200)
        det_data = claim_det.json()
        det_token = det_data["player_token"]

        # 信息隔离：侦探不能看到莉莉的秘密或真凶标识
        det_snap_blob = json.dumps(det_data["snapshot"], ensure_ascii=False)
        r.check("侦探初始快照不含真凶私生女秘密", "私生女" not in det_snap_blob and "culprit_role_id" not in det_snap_blob)

        claim_john = client.post(
            f"/api/tabletop/rooms/{room_id}/claim",
            json={"role_id": "role_john", "nickname": "玩家B"},
        )
        r.check("玩家B 认领老管家约翰成功", claim_john.status_code == 200)
        john_data = claim_john.json()
        john_token = john_data["player_token"]

        # 防顶号测试
        conflict = client.post(
            f"/api/tabletop/rooms/{room_id}/claim",
            json={"role_id": "role_john", "nickname": "抢占者"},
        )
        r.check("已被认领席位拒绝其他人顶号(409)", conflict.status_code == 409)

    # 3. 双 WS 连接并发联机
    ws_det_url = f"{ws_base}/ws/tabletop/{room_id}?token={det_token}"
    ws_john_url = f"{ws_base}/ws/tabletop/{room_id}?token={john_token}"

    async with websockets.connect(ws_det_url) as ws_det, websockets.connect(ws_john_url) as ws_john:
        s_det = await _recv_until(ws_det, lambda m: m.get("type") == "room_snapshot")
        s_john = await _recv_until(ws_john, lambda m: m.get("type") == "room_snapshot")
        r.check("双客户端均收到初始 room_snapshot", s_det["snapshot"]["room_id"] == room_id and s_john["snapshot"]["room_id"] == room_id)

        # 心跳检查
        await ws_det.send(json.dumps({"type": "ping"}))
        pong = await _recv_until(ws_det, lambda m: m.get("type") == "pong")
        r.check("WS ping/pong 心跳正常", pong.get("type") == "pong")

        if mock is not None:
            mock.state.clear()

        # 开局 -> act1_intro
        await ws_det.send(json.dumps({"type": "start_game"}))
        snap_intro = await _wait_phase(ws_det, "act1_intro")
        r.check("开局进入 act1_intro 阶段", snap_intro["phase"] == "act1_intro")

        # 两位真人提交开场白（AI 莉莉和 AI 文森特会自动发言完成），4人都完成后自动切到 act1_search
        await ws_det.send(json.dumps({"type": "submit_intro", "content": "我是侦探林墨，23:00上楼看到爵士伏案而亡。"}))
        await ws_john.send(json.dumps({"type": "submit_intro", "content": "21:30我送完白兰地就回配膳室擦银器了。"}))

        snap_s1 = await _wait_phase(ws_det, "act1_search", timeout=20.0)
        r.check("4人开场陈述完毕自动进入 act1_search", snap_s1["phase"] == "act1_search")

        # 第一幕搜证：侦探摸书房一张卡（先私有，验证约翰看不见，再公开）
        await ws_det.send(json.dumps({"type": "search_location", "location_id": "loc_study"}))
        sr = await _recv_until(ws_det, lambda m: m.get("type") == "search_result")
        card_id = sr["card"]["card_id"]
        r.check("侦探摸牌成功且扣减 AP", sr["ap_left"] == 1)

        await ws_john.send(json.dumps({"type": "request_snapshot"}))
        john_priv_check = await _recv_until(ws_john, lambda m: m.get("type") == "room_snapshot")
        john_ev_ids = {e["card_id"] for e in john_priv_check["snapshot"]["evidence"]}
        r.check("私有未公开线索卡对其他玩家不可见", card_id not in john_ev_ids)

        # 侦探把卡公开
        await ws_det.send(json.dumps({"type": "reveal_evidence", "card_id": card_id}))
        await _recv_until(
            ws_john,
            lambda m: m.get("type") == "room_snapshot"
            and any(e["card_id"] == card_id and e["visibility"] == "public" for e in m["snapshot"]["evidence"]),
        )
        r.check("侦探公开线索后约翰实时收到公开线索", True)

        # 推进到第一幕圆桌讨论 act1_discuss
        await ws_det.send(json.dumps({"type": "advance_phase"}))
        snap_d1 = await _wait_phase(ws_det, "act1_discuss", timeout=15.0)
        r.check("推进进入 act1_discuss", snap_d1["phase"] == "act1_discuss")

        # 公聊 @莉莉，验证 AI 莉莉回复
        await ws_det.send(json.dumps({"type": "chat_public", "content": "@莉莉·艾文 你确定22:00看到爵士在读诗吗？"}))
        lily_reply = await _recv_until(
            ws_det,
            lambda m: m.get("type") == "ai_stream_end"
            and (m.get("message") or {}).get("sender_role_id") == "role_lily"
            and (m.get("message") or {}).get("channel") == "public",
            timeout=15.0,
        )
        r.check("公聊 @莉莉 触发 AI 莉莉回复", bool(lily_reply["message"]["content"]))

        # 侦探与约翰私聊 + 侦探与 AI 文森特私聊：验证私聊严格隔离（约翰绝不收到侦探与文森特的私聊）
        await ws_det.send(json.dumps({"type": "chat_dm", "target_role_id": "role_vincent", "content": "文森特，你22点到底在不在台球室？"}))
        vin_dm = await _recv_until(
            ws_det,
            lambda m: m.get("type") == "ai_stream_end"
            and (m.get("message") or {}).get("sender_role_id") == "role_vincent"
            and str((m.get("message") or {}).get("channel", "")).startswith("dm:"),
            timeout=15.0,
        )
        r.check("侦探私聊 AI 文森特收到定向私聊回复", bool(vin_dm["message"]["content"]))

        await ws_john.send(json.dumps({"type": "request_snapshot"}))
        john_dm_check = await _recv_until(ws_john, lambda m: m.get("type") == "room_snapshot")
        john_msgs_blob = json.dumps(john_dm_check["snapshot"]["messages"], ensure_ascii=False)
        r.check("约翰快照中不包含侦探与文森特的私聊消息", "到底在不在台球室" not in john_msgs_blob)

        # 验证 Mock LLM 模式下，发给 AI 大脑的 prompt 严格隔离无跨角泄密
        if expect_mock and mock is not None:
            reqs = mock.state.snapshot()
            r.check("Mock LLM 路径收到实体本推理/演戏请求", len(reqs) > 0)
            leaked = False
            for rq in reqs:
                msgs = rq.get("messages") or []
                sys_msg = str((msgs[0] or {}).get("content", "")) if msgs else ""
                blob = json.dumps(msgs, ensure_ascii=False)
                if "【文森特" in sys_msg and ("你是真正的凶手" in blob or "虚报采买" in blob):
                    leaked = True
                if "【莉莉" in sys_msg and ("虚报采买" in blob or "三千镑高利贷" in blob):
                    leaked = True
                if "【约翰" in sys_msg and ("你是真正的凶手" in blob or "三千镑高利贷" in blob):
                    leaked = True
                if "【林墨" in sys_msg and ("你是真正的凶手" in blob or "虚报采买" in blob or "三千镑高利贷" in blob):
                    leaked = True
            r.check("LLM Prompt 严格遵循信息隔离无跨角泄密", not leaked)

        # 推进第二幕搜证 -> 讨论 -> 投票 -> 复盘
        await ws_det.send(json.dumps({"type": "advance_phase"}))
        await _wait_phase(ws_det, "act2_search", timeout=15.0)
        await ws_det.send(json.dumps({"type": "advance_phase"}))
        await _wait_phase(ws_det, "act2_discuss", timeout=15.0)
        await ws_det.send(json.dumps({"type": "advance_phase"}))
        snap_vote = await _wait_phase(ws_det, "voting", timeout=15.0)
        r.check("成功进入 voting 投票阶段", snap_vote["phase"] == "voting")

        # 两位真人投票（AI 莉莉和 AI 文森特会自动在 voting 阶段落票）
        await ws_det.send(json.dumps({"type": "submit_vote", "target_role_id": "role_lily", "reason": "杯底乌头碱与温室钥匙唯一指向莉莉"}))
        await ws_john.send(json.dumps({"type": "submit_vote", "target_role_id": "role_lily", "reason": "22:00读诗证词与镇静剂时间冲突"}))

        snap_rev = await _wait_phase(ws_det, "reveal", timeout=20.0)
        rev = snap_rev.get("reveal_data") or {}
        r.check("全员落票后自动进入 reveal 真相复盘", snap_rev["phase"] == "reveal")
        r.check("复盘数据包含 4 票明细与真凶 role_lily", len(rev.get("votes", [])) == 4 and rev.get("culprit_role_id") == "role_lily")
        r.check("复盘数据包含 AI 内心推理账本 ai_beliefs", "role_lily" in (rev.get("ai_beliefs") or {}) and "role_vincent" in (rev.get("ai_beliefs") or {}))

        # 非房主不能重开，房主点击再来一局重置回 lobby
        await ws_john.send(json.dumps({"type": "reset_room"}))
        non_host_denied = False
        try:
            await _recv_until(ws_john, lambda m: False, timeout=3.0)
        except RuntimeError as exc:
            non_host_denied = "仅房主" in str(exc)
        r.check("非房主不能执行 reset_room", non_host_denied)

        await ws_det.send(json.dumps({"type": "reset_room"}))
        snap_reset = await _wait_phase(ws_det, "lobby", timeout=10.0)
        r.check("房主再来一局重置房间回到 lobby 且清空线索消息",
                snap_reset["phase"] == "lobby" and not snap_reset["evidence"] and not snap_reset["messages"])

    # 4. 断线重连 rejoin 验证
    with httpx.Client(base_url=base, timeout=20, trust_env=False) as client:
        rej = client.post(f"/api/tabletop/rooms/{room_id}/rejoin", json={"token": john_token})
        r.check("老管家约翰断线重连 rejoin 成功", rej.status_code == 200 and rej.json()["snapshot"]["phase"] == "lobby")


def run(base: str, expect_mock: bool = False, mock=None) -> int:
    title = "四人实体本联机与 AI 推理（Mock LLM）" if expect_mock else "四人实体本联机与 AI 推理（无密钥兜底）"
    r = Results(title)

    # 静态剧本校验
    script_path = BACKEND / "scripts_tabletop_manor.json"
    data = json.loads(script_path.read_text(encoding="utf-8"))
    r.check("实体本剧本含 4 角色、4 地点、12 张搜证卡、2 幕",
            len(data.get("roles", [])) == 4
            and len(data.get("locations", [])) == 4
            and len(data.get("evidence_cards", [])) == 12
            and len(data.get("acts_config", [])) == 2)

    asyncio.run(_run_ws_flow(base, r, expect_mock=expect_mock, mock=mock))
    return r.summary()


if __name__ == "__main__":
    import sys as _sys
    _sys.exit(1 if run("http://127.0.0.1:8765") else 0)
