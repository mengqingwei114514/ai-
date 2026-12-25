# -*- coding: utf-8 -*-
"""四人实体本 AI 角色大脑（严格信息隔离 + 双层推理架构）。

设计原则：
1. 信息隔离（Epistemic Isolation）：
   `build_visible_view` 严格按 role_id 裁剪视野——AI 只能看见：
   - 自己的分幕剧本、秘密、时间线
   - 场上已公开的搜证卡 + 自己持有的私有搜证卡 + 别人定向分享给自己的卡
   - 公聊记录 + 自己参与的私聊记录
   绝不传入其他角色的秘密、时间线或上帝视角的 culprit_role_id。
2. 双层认知：
   - DeepSeek（内隐推理账本）：输出结构化 JSON（嫌疑分、时间线矛盾、自保风险、行动策略、投票目标）
   - Qwen（外显演戏嘴替）：读取内隐策略，以角色第一人称流式输出自然台词。
3. 零密钥可用：未配置 API Key 或模型超时时，自动降级为基于可见证据的启发式推理与角色化兜底台词。
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, List, Optional

logger = logging.getLogger("jubensha.agent_brain")


@dataclass
class LLMProvider:
    """注入式大模型访问适配器，避免与 backend.main 循环引用。"""

    get_qwen_client: Callable[[], Optional[Any]]
    get_deepseek_client: Callable[[], Optional[Any]]
    qwen_model: str
    deepseek_model: str
    timeout: float = 45.0


def dm_channel(role_a: str, role_b: str) -> str:
    """生成规范化的 1v1 私聊频道名。"""
    a, b = sorted([str(role_a), str(role_b)])
    return f"dm:{a}:{b}"


def is_message_visible_to(msg: Dict[str, Any], role_id: str) -> bool:
    """判断一条消息是否对指定角色可见。"""
    ch = str(msg.get("channel", "public"))
    if ch == "public":
        return True
    if ch.startswith("dm:"):
        parts = ch.split(":")
        return len(parts) == 3 and role_id in (parts[1], parts[2])
    return False


def is_evidence_visible_to(ev: Dict[str, Any], role_id: str) -> bool:
    """判断一张搜证卡是否对指定角色可见。"""
    if ev.get("visibility") == "public":
        return True
    if ev.get("holder_role_id") == role_id:
        return True
    return role_id in (ev.get("shared_to") or [])


def _role_map(script: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {r["role_id"]: r for r in (script.get("roles") or []) if r.get("role_id")}


def _card_map(script: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {c["card_id"]: c for c in (script.get("evidence_cards") or []) if c.get("card_id")}


def build_visible_view(
    script: Dict[str, Any],
    room_state: Dict[str, Any],
    role_id: str,
) -> Dict[str, Any]:
    """构建严格受限的角色认知视野（绝不泄露他人的秘密与上帝真凶）。"""
    roles = _role_map(script)
    cards = _card_map(script)
    my_raw = roles.get(role_id) or {}
    act = int(room_state.get("act", 1))
    world_raw = script.get("world") or {}

    bulletins: List[str] = []
    for ac in script.get("acts_config") or []:
        if int(ac.get("act", 1)) <= act and ac.get("public_bulletin"):
            bulletins.append(f"[第{ac['act']}幕通报] {ac['public_bulletin']}")

    my_role: Dict[str, Any] = {
        "role_id": role_id,
        "name": my_raw.get("name", role_id),
        "title": my_raw.get("title", ""),
        "personality": my_raw.get("personality", ""),
        "is_culprit": bool(my_raw.get("is_culprit", False)),
        "core_secret": my_raw.get("core_secret", ""),
        "true_timeline": my_raw.get("true_timeline", ""),
        "fake_timeline": my_raw.get("fake_timeline", ""),
        "act1_script": my_raw.get("act1_script", ""),
        "act2_script": my_raw.get("act2_script", "") if act >= 2 else "",
        "side_goals": list(my_raw.get("side_goals") or []),
    }

    players = room_state.get("players") or {}
    other_roles: List[Dict[str, Any]] = []
    for rid, r in roles.items():
        if rid == role_id:
            continue
        p = players.get(rid) or {}
        other_roles.append(
            {
                "role_id": rid,
                "name": r.get("name", rid),
                "title": r.get("title", ""),
                "public_bio": r.get("public_bio", ""),
                "controller_name": p.get("nickname", r.get("name", rid)),
                "is_ai": bool(p.get("is_ai", True)),
            }
        )

    visible_evidence: List[Dict[str, Any]] = []
    for ev in (room_state.get("evidence") or {}).values():
        if not is_evidence_visible_to(ev, role_id):
            continue
        cat = cards.get(ev["card_id"]) or {}
        visible_evidence.append(
            {
                "card_id": ev["card_id"],
                "title": cat.get("title", ev["card_id"]),
                "description": cat.get("description", ""),
                "location_id": cat.get("location_id", ""),
                "related_role_id": cat.get("related_role_id", ""),
                "visibility": ev.get("visibility", "private"),
                "holder_role_id": ev.get("holder_role_id", ""),
            }
        )

    visible_messages: List[Dict[str, Any]] = [
        m
        for m in (room_state.get("messages") or [])
        if is_message_visible_to(m, role_id)
    ][-30:]

    belief_by_act = (room_state.get("beliefs") or {}).get(role_id) or {}
    latest_belief = belief_by_act.get(act) or belief_by_act.get(1) or {}

    return {
        "world": {
            "title": world_raw.get("title", ""),
            "setting": world_raw.get("setting", ""),
            "victim": world_raw.get("victim", ""),
            "background": world_raw.get("background", ""),
        },
        "act": act,
        "phase": room_state.get("phase", "lobby"),
        "bulletins": bulletins,
        "my_role": my_role,
        "other_roles": other_roles,
        "visible_evidence": visible_evidence,
        "visible_messages": visible_messages,
        "my_belief": latest_belief,
    }


def _extract_json(text: str) -> Dict[str, Any]:
    cleaned = (text or "").strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        if cleaned.lower().startswith("json"):
            cleaned = cleaned[4:]
        cleaned = cleaned.strip()
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise ValueError("未找到有效 JSON")
    obj = json.loads(cleaned[start : end + 1])
    if not isinstance(obj, dict):
        raise ValueError("JSON 顶层不是对象")
    return obj


def _clamp(val: Any, default: int = 50) -> int:
    if isinstance(val, bool):
        return default
    if isinstance(val, (int, float)):
        return max(0, min(100, int(round(val))))
    return default


def _heuristic_belief(script: Dict[str, Any], view: Dict[str, Any]) -> Dict[str, Any]:
    """无模型或模型失败时的启发式推理账本（严格仅基于可见线索与可见发言）。"""
    my_role = view["my_role"]
    my_id = my_role["role_id"]
    is_culprit = bool(my_role.get("is_culprit"))
    other_ids = [o["role_id"] for o in view["other_roles"]]
    other_names = {o["role_id"]: o["name"] for o in view["other_roles"]}

    suspicion: Dict[str, int] = {rid: 25 for rid in other_ids}
    contradictions: List[str] = []

    evidence_hits: Dict[str, int] = {}
    for ev in view["visible_evidence"]:
        rel = ev.get("related_role_id")
        if rel and rel in suspicion:
            evidence_hits[rel] = evidence_hits.get(rel, 0) + 1
            if is_culprit:
                # 真凶把火力集中引向有客观物证的嫌疑人
                suspicion[rel] = min(95, suspicion[rel] + 22)
            else:
                suspicion[rel] = min(95, suspicion[rel] + 18)

    # 识别关键时间线矛盾（严格基于自己剧本 + 他人公开发言）
    lily_said_reading = any(
        m.get("sender_role_id") == "role_lily"
        and any(k in str(m.get("content", "")) for k in ("读诗", "诗集", "精神不错", "精神很好", "22:00"))
        for m in view["visible_messages"]
    )
    if my_id == "role_john" and lily_said_reading:
        if "role_lily" in suspicion:
            suspicion["role_lily"] = min(96, suspicion["role_lily"] + 30)
        contradictions.append("我21:30在白兰地壶下了镇静剂，21:45爵士理应昏睡，莉莉却称22:00见爵士清醒读诗。")

    if my_id == "role_vincent" and any(
        ev["card_id"] in ("ev_brandy_glass", "ev_aconite_note") for ev in view["visible_evidence"]
    ):
        if "role_lily" in suspicion:
            suspicion["role_lily"] = min(92, suspicion["role_lily"] + 24)
        contradictions.append("22:05我离开书房时爵士还活着，真正致死的是后来杯底的乌头碱。")

    if any(ev["card_id"] == "ev_brandy_glass" for ev in view["visible_evidence"]) and any(
        ev["card_id"] in ("ev_poison_log", "ev_greenhouse_keys") for ev in view["visible_evidence"]
    ):
        if not is_culprit and "role_lily" in suspicion:
            suspicion["role_lily"] = min(98, suspicion["role_lily"] + 32)
            contradictions.append("致死毒物是杯底乌头碱而非酒壶镇静剂，温室钥匙仅爵士与莉莉持有。")

    if is_culprit:
        # 真凶绝不推自己，把主要嫌疑转嫁给文森特或约翰
        if "role_vincent" in suspicion:
            suspicion["role_vincent"] = max(suspicion["role_vincent"], 78)
        if "role_john" in suspicion:
            suspicion["role_john"] = max(suspicion["role_john"], 68)
        if "role_detective" in suspicion:
            suspicion["role_detective"] = min(suspicion["role_detective"], 15)
        strategy = "强调自己22:00只送了毛巾且不碰酒水，把质疑重点引向翻窗潜入的文森特或经手酒壶的约翰。"
        risk = "高：需防他人对照21:45昏睡与温室钥匙。" if evidence_hits.get("role_lily") else "中等：目前尚有不在场掩护。"
    else:
        if "role_detective" in suspicion:
            suspicion["role_detective"] = min(suspicion["role_detective"], 15)
        top_target = max(other_ids, key=lambda rid: suspicion.get(rid, 0)) if other_ids else ""
        strategy = (
            f"重点追问{other_names.get(top_target, top_target)}的时间线漏洞，并隐藏自身无关杀人的秘密。"
            if top_target
            else "继续搜集线索梳理时间线。"
        )
        risk = "中等：需防止自身隐瞒事项被误认为作案动机。" if my_id != "role_detective" else "低：局外调查者。"

    sorted_targets = sorted(other_ids, key=lambda rid: suspicion.get(rid, 0), reverse=True)
    vote_target = sorted_targets[0] if sorted_targets else ""
    next_target = vote_target

    if contradictions:
        vote_reason = contradictions[0]
    elif vote_target:
        vote_reason = f"综合桌面物证与时间线，{other_names.get(vote_target, vote_target)}的作案条件与疑点最集中。"
    else:
        vote_reason = "综合现场情况作出判断。"

    return {
        "suspicion": suspicion,
        "discovered_contradictions": contradictions[:4],
        "self_exposure_risk": risk,
        "strategy": strategy,
        "next_action": "frame" if is_culprit else "question",
        "target_role_id": next_target,
        "vote_target": vote_target,
        "vote_reason": vote_reason,
    }


def _normalize_belief(
    raw: Dict[str, Any],
    fallback: Dict[str, Any],
    other_ids: List[str],
) -> Dict[str, Any]:
    raw_susp = raw.get("suspicion") if isinstance(raw.get("suspicion"), dict) else {}
    suspicion = {
        rid: _clamp(raw_susp.get(rid), fallback["suspicion"].get(rid, 30))
        for rid in other_ids
    }
    raw_contra = raw.get("discovered_contradictions")
    if isinstance(raw_contra, list):
        contradictions = [str(x).strip()[:160] for x in raw_contra if str(x).strip()][:5]
    else:
        contradictions = list(fallback["discovered_contradictions"])

    action = str(raw.get("next_action") or fallback["next_action"]).strip().lower()
    if action not in ("question", "defend", "frame", "share_clue", "pass"):
        action = fallback["next_action"]

    target = str(raw.get("target_role_id") or "")
    if target not in other_ids:
        target = fallback["target_role_id"]

    vote_target = str(raw.get("vote_target") or "")
    if vote_target not in other_ids:
        vote_target = max(other_ids, key=lambda r: suspicion.get(r, 0)) if other_ids else ""

    vote_reason = str(raw.get("vote_reason") or "").strip()[:160] or fallback["vote_reason"]
    risk = str(raw.get("self_exposure_risk") or "").strip()[:120] or fallback["self_exposure_risk"]
    strategy = str(raw.get("strategy") or "").strip()[:180] or fallback["strategy"]

    return {
        "suspicion": suspicion,
        "discovered_contradictions": contradictions,
        "self_exposure_risk": risk,
        "strategy": strategy,
        "next_action": action,
        "target_role_id": target,
        "vote_target": vote_target,
        "vote_reason": vote_reason,
    }


def _build_belief_messages(view: Dict[str, Any]) -> List[Dict[str, str]]:
    my_role = view["my_role"]
    other_lines = [
        f"- {o['role_id']}（{o['name']}，{o['title']}）：{o['public_bio']}"
        for o in view["other_roles"]
    ]
    ev_lines = [
        f"- [{ev['visibility']}] {ev['title']}：{ev['description']}"
        for ev in view["visible_evidence"]
    ]
    msg_lines = [
        f"[{m.get('channel', 'public')}] {m.get('sender_name', m.get('sender_role_id'))}：{m.get('content', '')}"
        for m in view["visible_messages"][-18:]
    ]
    other_ids = [o["role_id"] for o in view["other_roles"]]

    system = (
        f"你是四人实体剧本杀中的角色【{my_role['name']}（{my_role['title']}）】的内心推理引擎。"
        "你只能根据自己掌握的剧本秘密、公开通报、目前可见的物证以及自己听到的对话做推理，绝不能假设未公开的事实。"
        "如果你自己是真凶（is_culprit=true），你的推理目标是隐藏自己、识别暴露风险并推选最适合背锅的投票对象；"
        "如果你不是真凶，你要隐藏与杀人无关的自身秘密（如有），同时找出真正投毒杀害爵士的凶手。"
        "只输出一个严格 JSON 对象，不要包含 markdown 代码块或任何多余文字。"
    )
    user = (
        f"案件背景：{view['world']['background']}\n"
        f"当前第 {view['act']} 幕（阶段：{view['phase']}）\n"
        f"官方通报：\n" + ("\n".join(view["bulletins"]) or "无") + "\n\n"
        f"你的身份：{my_role['role_id']} - {my_role['name']}（is_culprit={my_role['is_culprit']}）\n"
        f"你的剧本：\n{my_role['act1_script']}\n{my_role['act2_script']}\n"
        f"你的核心秘密：{my_role['core_secret']}\n"
        f"你的真实时间线：{my_role['true_timeline']}\n"
        f"你的公开伪装：{my_role['fake_timeline']}\n\n"
        f"在场其他角色：\n" + "\n".join(other_lines) + "\n\n"
        f"你目前可见的物证：\n" + ("\n".join(ev_lines) if ev_lines else "暂无") + "\n\n"
        f"你听到的最近对话：\n" + ("\n".join(msg_lines) if msg_lines else "暂无") + "\n\n"
        f"请输出严格 JSON（嫌疑分与目标只能从 {other_ids} 中选择）：\n"
        "{\n"
        '  "suspicion": {"<role_id>": <0-100整数>},\n'
        '  "discovered_contradictions": ["已发现的矛盾点1", ...],\n'
        '  "self_exposure_risk": "<一句话评估自身暴露风险>",\n'
        '  "strategy": "<下一步发言或甩锅策略>",\n'
        '  "next_action": "question|defend|frame|share_clue|pass",\n'
        '  "target_role_id": "<最想质疑或投票的role_id>",\n'
        '  "vote_target": "<最终投票指认的role_id>",\n'
        '  "vote_reason": "<不超过40字的投票理由>"\n'
        "}"
    )
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


async def update_agent_belief(
    script: Dict[str, Any],
    room_state: Dict[str, Any],
    role_id: str,
    llm: LLMProvider,
) -> Dict[str, Any]:
    """刷新单个 AI 角色的内心推理账本（严格基于可见视野）。"""
    view = build_visible_view(script, room_state, role_id)
    fallback = _heuristic_belief(script, view)
    other_ids = [o["role_id"] for o in view["other_roles"]]

    client = llm.get_deepseek_client()
    if client is None:
        return fallback

    messages = _build_belief_messages(view)
    content: Optional[str] = None
    for use_json_mode in (True, False):
        kwargs: Dict[str, Any] = {
            "model": llm.deepseek_model,
            "messages": messages,
            "temperature": 0.25,
            "timeout": llm.timeout,
        }
        if use_json_mode:
            kwargs["response_format"] = {"type": "json_object"}
        try:
            resp = await client.chat.completions.create(**kwargs)
            if getattr(resp, "choices", None):
                content = getattr(resp.choices[0].message, "content", "") or ""
            break
        except Exception as exc:
            logger.warning("AI推理引擎调用失败(%s, json_mode=%s): %s", role_id, use_json_mode, exc)
            if not use_json_mode:
                break

    if not content:
        return fallback
    try:
        parsed = _extract_json(content)
        return _normalize_belief(parsed, fallback, other_ids)
    except Exception as exc:
        logger.warning("AI推理JSON解析失败(%s): %s", role_id, exc)
        return fallback


def _fallback_utterance(
    script: Dict[str, Any],
    view: Dict[str, Any],
    belief: Dict[str, Any],
    trigger: str,
) -> str:
    my_role = view["my_role"]
    my_id = my_role["role_id"]
    roles = _role_map(script)
    raw = roles.get(my_id) or {}
    if trigger == "intro":
        return str(raw.get("default_intro") or my_role["fake_timeline"] or "我今晚一直在自己的房间里。")

    target_id = belief.get("target_role_id") or belief.get("vote_target") or ""
    target_name = (roles.get(target_id) or {}).get("name", "各位")
    contradictions = belief.get("discovered_contradictions") or []
    if contradictions:
        if my_id == "role_john" and "21:30" in contradictions[0]:
            return f"恕我直言，@{target_name}，爵士年纪大了十点前早该歇下了，你说的22:00精神很好读诗……未免太蹊跷了吧？"
        return f"我注意到一处矛盾：{contradictions[0]} @{target_name}，对此你怎么解释？"
    if my_role.get("is_culprit"):
        return f"我不过是个照看书房和花房的女仆，规矩森严不敢越矩。倒是@{target_name}今晚的行踪与动机，似乎还交代得不够清楚吧？"
    return f"就目前桌上的线索来看，我觉得@{target_name}还有几处时间点没有说清，大家不妨核对一下。"


def _build_actor_messages(
    view: Dict[str, Any],
    belief: Dict[str, Any],
    trigger: str,
    prompt_hint: str = "",
) -> List[Dict[str, str]]:
    my_role = view["my_role"]
    roles_desc = "\n".join(
        f"- {o['name']}（{o['title']}，id={o['role_id']}）" for o in view["other_roles"]
    )
    ev_lines = [
        f"- {ev['title']}：{ev['description']}"
        for ev in view["visible_evidence"]
    ]
    msg_lines = [
        f"[{m.get('channel', 'public')}] {m.get('sender_name', m.get('sender_role_id'))}：{m.get('content', '')}"
        for m in view["visible_messages"][-16:]
    ]

    system = (
        f"你正在参加四人实体剧本杀《{view['world']['title']}》，扮演【{my_role['name']}（{my_role['title']}）】。"
        "你必须完全入戏：使用第一人称，符合人物性格，绝不提及AI、模型、剧本、游戏机制、JSON或数值。"
        "绝不主动承认自己的核心秘密（除非已被物证逼入绝境且为了洗脱杀人罪名才做策略性有限坦白）。"
        "发言控制在2-4句，简练有力，可以直接点名 @某位角色 追问或反驳。直接输出台词，不要前缀。\n\n"
        f"人物性格：{my_role['personality']}\n"
        f"你的秘密（绝不可直接泄底）：{my_role['core_secret']}\n"
        f"你的真实时间线：{my_role['true_timeline']}\n"
        f"你的公开说辞：{my_role['fake_timeline']}\n"
        f"你的当前内心策略：{belief.get('strategy', '')}\n"
        f"你注意到的矛盾：{'; '.join(belief.get('discovered_contradictions') or []) or '暂无'}"
    )
    user = (
        f"当前第{view['act']}幕（阶段：{view['phase']}）\n"
        f"在场其他角色：\n{roles_desc}\n\n"
        f"目前可见的线索：\n" + ("\n".join(ev_lines) if ev_lines else "暂无") + "\n\n"
        f"近期对话：\n" + ("\n".join(msg_lines) if msg_lines else "暂无") + "\n\n"
        f"当前发言触发原因：{trigger}"
        + (f"\n补充情境：{prompt_hint}" if prompt_hint else "")
    )
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


async def generate_agent_reply(
    script: Dict[str, Any],
    room_state: Dict[str, Any],
    role_id: str,
    trigger: str,
    llm: LLMProvider,
    prompt_hint: str = "",
    stream_cb: Optional[Callable[[str], Awaitable[None]]] = None,
) -> str:
    """为 AI 角色生成入戏发言（支持流式推送与无密钥兜底）。"""
    view = build_visible_view(script, room_state, role_id)
    belief = view.get("my_belief") or _heuristic_belief(script, view)

    client = llm.get_qwen_client()
    if client is None:
        text = _fallback_utterance(script, view, belief, trigger)
        if stream_cb is not None:
            for ch in text:
                await stream_cb(ch)
        return text

    messages = _build_actor_messages(view, belief, trigger, prompt_hint)
    full_text = ""
    try:
        stream = await client.chat.completions.create(
            model=llm.qwen_model,
            messages=messages,
            temperature=0.85,
            stream=True,
            timeout=llm.timeout,
        )
        async for chunk in stream:
            content = None
            if getattr(chunk, "choices", None):
                content = getattr(chunk.choices[0].delta, "content", None)
            if content:
                full_text += content
                if stream_cb is not None:
                    for ch in content:
                        await stream_cb(ch)
    except Exception as exc:
        logger.warning("AI角色发言生成失败(%s): %s", role_id, exc)
        full_text = ""

    if not full_text.strip():
        full_text = _fallback_utterance(script, view, belief, trigger)
        if stream_cb is not None:
            for ch in full_text:
                await stream_cb(ch)
    return full_text.strip()


def decide_evidence_visibility(
    script: Dict[str, Any],
    role_id: str,
    card_id: str,
) -> str:
    """AI 搜证摸牌后决定是否公开：侦探全公开；嫌疑人藏起直指自己的卡，公开指向他人的卡。"""
    if role_id == "role_detective":
        return "public"
    card = _card_map(script).get(card_id) or {}
    if card.get("related_role_id") == role_id:
        return "private"
    return "public"
