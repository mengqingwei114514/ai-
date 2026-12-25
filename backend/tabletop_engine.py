# -*- coding: utf-8 -*-
"""四人实体本房间状态机与导演调度引擎。

核心能力：
1. 管理 4 人房间生命周期：
   lobby -> act1_intro -> act1_search -> act1_discuss -> act2_search -> act2_discuss -> voting -> reveal
2. 角色席位认领与 AI 自动补位 / 真人断线 AI 接管 / 重连收回席位。
3. 搜证行动点（AP）与实体卡私有/公开/定向分享管理。
4. 受控导演唤醒机制（proactive_budget + 防死循环 chain_depth），防止 AI 互相刷屏。
5. 严格按 viewer_role_id 裁剪的下行快照与 WS 定向推送。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import random
import string
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

try:
    from . import agent_brain, db
except ImportError:
    import agent_brain
    import db

logger = logging.getLogger("jubensha.tabletop")

BACKEND_DIR = Path(__file__).resolve().parent
TABLETOP_SCRIPT_PATH = BACKEND_DIR / "scripts_tabletop_manor.json"

PHASE_ORDER = (
    "lobby",
    "act1_intro",
    "act1_search",
    "act1_discuss",
    "act2_search",
    "act2_discuss",
    "voting",
    "reveal",
)


def load_tabletop_script() -> Dict[str, Any]:
    with open(TABLETOP_SCRIPT_PATH, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError("scripts_tabletop_manor.json 顶层必须为对象")
    return data


TABLETOP_SCRIPT: Dict[str, Any] = load_tabletop_script()


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _gen_room_id() -> str:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "".join(random.choices(alphabet, k=6))


def _act_cfg(script: Dict[str, Any], act: int) -> Dict[str, Any]:
    for ac in script.get("acts_config") or []:
        if int(ac.get("act", 0)) == act:
            return ac
    return {"act": act, "search_ap": 1, "search_duration_sec": 150, "discuss_duration_sec": 300, "ai_proactive_budget": 2}


def _role_catalog(script: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {r["role_id"]: r for r in (script.get("roles") or [])}


def _card_catalog(script: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {c["card_id"]: c for c in (script.get("evidence_cards") or [])}


@dataclass
class TabletopRoom:
    room_id: str
    script_id: str
    phase: str = "lobby"
    act: int = 1
    host_player_id: str = ""
    deadline_at: float = 0.0
    intro_done: List[str] = field(default_factory=list)
    version: int = 1
    players: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    evidence: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    messages: List[Dict[str, Any]] = field(default_factory=list)
    beliefs: Dict[str, Dict[int, Dict[str, Any]]] = field(default_factory=dict)
    # 运行时状态（无需落库）
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    ai_proactive_used: Dict[str, int] = field(default_factory=dict)  # key: f"{act}:{role_id}"
    ai_busy_roles: Set[str] = field(default_factory=set)
    last_human_chat_ts: Dict[str, float] = field(default_factory=dict)
    connections: Dict[str, Set[Any]] = field(default_factory=dict)  # role_id -> set[WebSocket]
    bg_tasks: Set[asyncio.Task] = field(default_factory=set)
    timer_task: Optional[asyncio.Task] = None

    def to_state_dict(self) -> Dict[str, Any]:
        return {
            "room_id": self.room_id,
            "script_id": self.script_id,
            "phase": self.phase,
            "act": self.act,
            "host_player_id": self.host_player_id,
            "deadline_at": self.deadline_at,
            "intro_done": list(self.intro_done),
            "version": self.version,
            "players": self.players,
            "evidence": self.evidence,
            "messages": self.messages,
            "beliefs": self.beliefs,
        }


class TabletopManager:
    """管理所有四人实体本房间实例及 AI 导演逻辑。"""

    def __init__(self, llm_provider: agent_brain.LLMProvider, script: Optional[Dict[str, Any]] = None) -> None:
        self.script: Dict[str, Any] = script or TABLETOP_SCRIPT
        self.llm = llm_provider
        self.rooms: Dict[str, TabletopRoom] = {}
        self.guard = asyncio.Lock()

    # ------------------------------------------------------------------
    # 房间创建、加载、席位管理
    # ------------------------------------------------------------------

    def _init_seats(self) -> Dict[str, Dict[str, Any]]:
        seats: Dict[str, Dict[str, Any]] = {}
        for r in self.script.get("roles") or []:
            rid = r["role_id"]
            seats[rid] = {
                "role_id": rid,
                "player_id": "",
                "nickname": f"{r['name']}（AI）",
                "token_hash": "",
                "is_ai": True,
                "is_online": False,
                "ap_left": 0,
                "vote_target": "",
                "vote_reason": "",
            }
        return seats

    async def create_room(self, host_nickname: str = "房主") -> Dict[str, Any]:
        async with self.guard:
            room_id = _gen_room_id()
            while room_id in self.rooms or db.load_room_full(room_id) is not None:
                room_id = _gen_room_id()
            host_player_id = "p-" + uuid.uuid4().hex[:10]
            room = TabletopRoom(
                room_id=room_id,
                script_id=(self.script.get("world") or {}).get("script_id", "manor_4p_v1"),
                host_player_id=host_player_id,
                players=self._init_seats(),
            )
            self.rooms[room_id] = room
            self._persist_meta(room)
            for p in room.players.values():
                self._persist_player(room_id, p)
        return {
            "room_id": room_id,
            "host_player_id": host_player_id,
            "host_nickname": host_nickname.strip() or "房主",
        }

    async def get_room(self, room_id: str) -> Optional[TabletopRoom]:
        rid = (room_id or "").strip().upper()
        if not rid:
            return None
        async with self.guard:
            room = self.rooms.get(rid)
            if room is not None:
                return room
            loaded = db.load_room_full(rid)
            if loaded is None:
                return None
            room = TabletopRoom(
                room_id=loaded["room_id"],
                script_id=loaded["script_id"],
                phase=loaded["phase"],
                act=loaded["act"],
                host_player_id=loaded["host_player_id"],
                deadline_at=loaded["deadline_at"],
                intro_done=loaded["intro_done"],
                version=loaded["version"],
                players=loaded["players"] or self._init_seats(),
                evidence=loaded["evidence"],
                messages=loaded["messages"],
                beliefs=loaded["beliefs"],
            )
            self.rooms[rid] = room
            return room

    async def claim_role(
        self,
        room_id: str,
        role_id: str,
        nickname: str,
        player_id: str = "",
        is_host: bool = False,
    ) -> Dict[str, Any]:
        room = await self.get_room(room_id)
        if room is None:
            raise KeyError("房间不存在")
        roles = _role_catalog(self.script)
        if role_id not in roles:
            raise ValueError("未知角色席位")
        clean_name = (nickname or "").strip()[:20] or roles[role_id]["name"]

        async with room.lock:
            seat = room.players.get(role_id)
            if seat is None:
                raise ValueError("席位异常")
            # 若同一房间大厅已由别人认领，拒绝顶号
            if not seat["is_ai"] and seat["player_id"] and seat["player_id"] != player_id:
                raise PermissionError(f"{roles[role_id]['name']} 已被 {seat['nickname']} 认领")

            pid = player_id.strip() or ("p-" + uuid.uuid4().hex[:10])
            # 若该玩家之前已认领过别的席位（仅在大厅阶段允许换座），先释放旧席位
            if room.phase == "lobby":
                for old_rid, old_seat in room.players.items():
                    if old_rid != role_id and old_seat.get("player_id") == pid:
                        r_cat = roles[old_rid]
                        old_seat.update(
                            {
                                "player_id": "",
                                "nickname": f"{r_cat['name']}（AI）",
                                "token_hash": "",
                                "is_ai": True,
                                "is_online": False,
                            }
                        )
                        self._persist_player(room.room_id, old_seat)

            token = uuid.uuid4().hex
            if is_host or not room.host_player_id:
                room.host_player_id = pid
                self._persist_meta(room)
            elif not any(not p["is_ai"] for p in room.players.values()):
                room.host_player_id = pid
                self._persist_meta(room)

            seat["player_id"] = pid
            seat["nickname"] = clean_name
            seat["token_hash"] = _hash_token(token)
            seat["is_ai"] = False
            seat["is_online"] = True
            room.version += 1
            self._persist_player(room.room_id, seat)
            self._persist_meta(room)
            snapshot = self.build_player_snapshot(room, role_id)

        await self._broadcast_lobby_update(room)
        return {
            "room_id": room.room_id,
            "role_id": role_id,
            "player_id": pid,
            "player_token": token,
            "snapshot": snapshot,
        }

    def authenticate_token(self, room: TabletopRoom, token: str) -> Optional[str]:
        if not token:
            return None
        th = _hash_token(token)
        for rid, seat in room.players.items():
            if seat.get("token_hash") == th and seat.get("player_id"):
                return rid
        return None

    async def rejoin_with_token(self, room_id: str, token: str) -> Dict[str, Any]:
        room = await self.get_room(room_id)
        if room is None:
            raise KeyError("房间不存在")
        role_id = self.authenticate_token(room, token)
        if role_id is None:
            raise PermissionError("无效的房间凭证")
        async with room.lock:
            seat = room.players[role_id]
            seat["is_online"] = True
            seat["is_ai"] = False
            self._persist_player(room.room_id, seat)
            snapshot = self.build_player_snapshot(room, role_id)
        return {
            "room_id": room.room_id,
            "role_id": role_id,
            "player_id": seat["player_id"],
            "snapshot": snapshot,
        }

    # ------------------------------------------------------------------
    # WebSocket 注册与定向推送
    # ------------------------------------------------------------------

    async def register_ws(self, room: TabletopRoom, role_id: str, ws: Any) -> None:
        async with room.lock:
            room.connections.setdefault(role_id, set()).add(ws)
            seat = room.players.get(role_id)
            if seat:
                seat["is_online"] = True
                self._persist_player(room.room_id, seat)
            snap = self.build_player_snapshot(room, role_id)
        await self._send_ws(ws, {"type": "room_snapshot", "snapshot": snap})
        await self._broadcast_lobby_update(room)

    async def unregister_ws(self, room: TabletopRoom, role_id: str, ws: Any) -> None:
        async with room.lock:
            conns = room.connections.get(role_id)
            if conns:
                conns.discard(ws)
            still_online = bool(conns)
            seat = room.players.get(role_id)
            if seat and not still_online:
                seat["is_online"] = False
                self._persist_player(room.room_id, seat)
        await self._broadcast_lobby_update(room)

    async def _send_ws(self, ws: Any, payload: Dict[str, Any]) -> None:
        try:
            await ws.send_json(payload)
        except Exception:
            pass

    async def _send_to_roles(self, room: TabletopRoom, role_ids: Set[str], payload: Dict[str, Any]) -> None:
        targets: List[Any] = []
        for rid in role_ids:
            targets.extend(list(room.connections.get(rid) or []))
        for ws in targets:
            await self._send_ws(ws, payload)

    async def _broadcast_public(self, room: TabletopRoom, payload: Dict[str, Any]) -> None:
        targets: List[Any] = []
        for conns in room.connections.values():
            targets.extend(list(conns))
        for ws in targets:
            await self._send_ws(ws, payload)

    async def _broadcast_snapshots(self, room: TabletopRoom) -> None:
        async with room.lock:
            pairs = [
                (rid, list(conns), self.build_player_snapshot(room, rid))
                for rid, conns in room.connections.items()
                if conns
            ]
        for _, conns, snap in pairs:
            for ws in conns:
                await self._send_ws(ws, {"type": "room_snapshot", "snapshot": snap})

    async def _broadcast_lobby_update(self, room: TabletopRoom) -> None:
        async with room.lock:
            seats = self._public_seats(room)
            phase = room.phase
            host_pid = room.host_player_id
        await self._broadcast_public(
            room,
            {"type": "seats_update", "phase": phase, "host_player_id": host_pid, "players": seats},
        )

    # ------------------------------------------------------------------
    # 严格信息隔离快照（核心安全边界）
    # ------------------------------------------------------------------

    def _public_seats(self, room: TabletopRoom) -> List[Dict[str, Any]]:
        roles = _role_catalog(self.script)
        out: List[Dict[str, Any]] = []
        for r in self.script.get("roles") or []:
            rid = r["role_id"]
            p = room.players.get(rid) or {}
            out.append(
                {
                    "role_id": rid,
                    "name": r["name"],
                    "title": r["title"],
                    "avatar_key": r.get("avatar_key", "generic"),
                    "public_bio": r.get("public_bio", ""),
                    "player_id": p.get("player_id", ""),
                    "nickname": p.get("nickname", r["name"]),
                    "is_ai": bool(p.get("is_ai", True)),
                    "is_online": bool(p.get("is_online", False)),
                    "ap_left": int(p.get("ap_left", 0)),
                    "has_voted": bool(p.get("vote_target")),
                    "intro_done": rid in room.intro_done,
                }
            )
        return out

    def build_player_snapshot(self, room: TabletopRoom, viewer_role_id: str) -> Dict[str, Any]:
        """构建发给特定玩家前端的完整快照：严格过滤他人剧本、私有线索、他人私聊、以及真凶与AI内心账本。"""
        roles = _role_catalog(self.script)
        cards = _card_catalog(self.script)
        world = self.script.get("world") or {}
        my_raw = roles.get(viewer_role_id) or {}
        act = int(room.act)

        my_script: Dict[str, Any] = {
            "role_id": viewer_role_id,
            "name": my_raw.get("name", ""),
            "title": my_raw.get("title", ""),
            "is_culprit": bool(my_raw.get("is_culprit", False)),
            "core_secret": my_raw.get("core_secret", ""),
            "true_timeline": my_raw.get("true_timeline", ""),
            "fake_timeline": my_raw.get("fake_timeline", ""),
            "default_intro": my_raw.get("default_intro", ""),
            "act1_script": my_raw.get("act1_script", ""),
            "act2_script": my_raw.get("act2_script", "") if act >= 2 else "",
            "side_goals": list(my_raw.get("side_goals") or []),
        }

        bulletins = [
            {"act": ac["act"], "title": ac.get("title", ""), "bulletin": ac.get("public_bulletin", "")}
            for ac in (self.script.get("acts_config") or [])
            if int(ac.get("act", 1)) <= act
        ]

        # 每个地点剩余可摸卡牌数（仅按 current act 可见池统计）
        location_counts: Dict[str, int] = {}
        for loc in self.script.get("locations") or []:
            lid = loc["location_id"]
            remaining = sum(
                1
                for c in (self.script.get("evidence_cards") or [])
                if c["location_id"] == lid
                and int(c.get("act_available", 1)) <= act
                and c["card_id"] not in room.evidence
            )
            location_counts[lid] = remaining

        visible_evidence: List[Dict[str, Any]] = []
        for ev in room.evidence.values():
            if not agent_brain.is_evidence_visible_to(ev, viewer_role_id):
                continue
            cat = cards.get(ev["card_id"]) or {}
            holder_seat = room.players.get(ev["holder_role_id"]) or {}
            visible_evidence.append(
                {
                    "card_id": ev["card_id"],
                    "location_id": cat.get("location_id", ""),
                    "title": cat.get("title", ev["card_id"]),
                    "description": cat.get("description", ""),
                    "holder_role_id": ev["holder_role_id"],
                    "holder_name": (roles.get(ev["holder_role_id"]) or {}).get("name", ""),
                    "holder_nickname": holder_seat.get("nickname", ""),
                    "visibility": ev.get("visibility", "private"),
                    "shared_to": list(ev.get("shared_to") or []),
                    "discovered_act": ev.get("discovered_act", 1),
                }
            )

        visible_messages = [
            m for m in room.messages if agent_brain.is_message_visible_to(m, viewer_role_id)
        ]

        snapshot: Dict[str, Any] = {
            "room_id": room.room_id,
            "phase": room.phase,
            "act": act,
            "host_player_id": room.host_player_id,
            "deadline_at": room.deadline_at,
            "version": room.version,
            "world": {
                "title": world.get("title", ""),
                "subtitle": world.get("subtitle", ""),
                "setting": world.get("setting", ""),
                "victim": world.get("victim", ""),
                "background": world.get("background", ""),
            },
            "viewer_role_id": viewer_role_id,
            "my_script": my_script,
            "bulletins": bulletins,
            "locations": [
                {**loc, "remaining": location_counts.get(loc["location_id"], 0)}
                for loc in (self.script.get("locations") or [])
            ],
            "players": self._public_seats(room),
            "evidence": visible_evidence,
            "messages": visible_messages,
            "reveal_data": None,
        }

        if room.phase == "reveal":
            culprit_id = world.get("culprit_role_id", "role_lily")
            votes = [
                {
                    "voter_role_id": rid,
                    "voter_name": (roles.get(rid) or {}).get("name", rid),
                    "is_ai": bool(p.get("is_ai", True)),
                    "target_role_id": p.get("vote_target", ""),
                    "target_name": (roles.get(p.get("vote_target", "")) or {}).get("name", ""),
                    "reason": p.get("vote_reason", ""),
                }
                for rid, p in room.players.items()
            ]
            culprit_votes = sum(1 for v in votes if v["target_role_id"] == culprit_id)
            snapshot["reveal_data"] = {
                "culprit_role_id": culprit_id,
                "culprit_name": (roles.get(culprit_id) or {}).get("name", culprit_id),
                "truth_summary": world.get("truth_summary", ""),
                "detectives_win": culprit_votes >= 2,
                "votes": votes,
                "all_roles": [
                    {
                        "role_id": r["role_id"],
                        "name": r["name"],
                        "title": r["title"],
                        "is_culprit": bool(r.get("is_culprit", False)),
                        "core_secret": r.get("core_secret", ""),
                        "true_timeline": r.get("true_timeline", ""),
                        "side_goals": r.get("side_goals", []),
                    }
                    for r in (self.script.get("roles") or [])
                ],
                "ai_beliefs": room.beliefs,
            }

        return snapshot

    # ------------------------------------------------------------------
    # 游戏状态机操作
    # ------------------------------------------------------------------

    async def start_game(self, room_id: str, actor_role_id: str) -> None:
        room = await self.get_room(room_id)
        if room is None:
            raise KeyError("房间不存在")
        async with room.lock:
            actor = room.players.get(actor_role_id)
            if not actor or actor.get("player_id") != room.host_player_id:
                raise PermissionError("仅房主可以开始游戏")
            if room.phase != "lobby":
                raise ValueError("游戏已经开始")
            room.phase = "act1_intro"
            room.act = 1
            room.intro_done = []
            room.deadline_at = time.time() + 180
            room.version += 1
            self._persist_meta(room)
        await self._broadcast_snapshots(room)
        await self._append_system_msg(room, "第一幕开启！请各位查看各自剧本，并依次完成开场行踪陈述。")
        self._spawn(room, self._run_ai_intros(room))
        self._ensure_timer(room)

    async def submit_intro(self, room_id: str, role_id: str, content: str) -> None:
        room = await self.get_room(room_id)
        if room is None:
            raise KeyError("房间不存在")
        clean = (content or "").strip()
        if not clean:
            raise ValueError("陈述内容不能为空")
        roles = _role_catalog(self.script)
        async with room.lock:
            if room.phase != "act1_intro":
                raise ValueError("当前不在开场陈述阶段")
            if role_id in room.intro_done:
                raise ValueError("你已完成开场陈述")
            room.intro_done.append(role_id)
            self._persist_meta(room)
        await self._append_role_msg(room, "public", role_id, f"【开场陈述】{clean}")
        all_done = len(room.intro_done) >= len(roles)
        if all_done:
            await self._enter_phase(room, "act1_search")
        else:
            await self._broadcast_lobby_update(room)

    async def search_location(self, room_id: str, role_id: str, location_id: str) -> Dict[str, Any]:
        room = await self.get_room(room_id)
        if room is None:
            raise KeyError("房间不存在")
        cards = _card_catalog(self.script)
        async with room.lock:
            if room.phase not in ("act1_search", "act2_search"):
                raise ValueError("当前不是搜证阶段")
            seat = room.players.get(role_id)
            if not seat or int(seat.get("ap_left", 0)) <= 0:
                raise ValueError("本幕搜证行动点已用完")
            pool = [
                c
                for c in (self.script.get("evidence_cards") or [])
                if c["location_id"] == location_id
                and int(c.get("act_available", 1)) <= room.act
                and c["card_id"] not in room.evidence
            ]
            if not pool:
                raise ValueError("该地点本幕已无可搜查的线索")
            picked = pool[0]
            cid = picked["card_id"]
            ev = {
                "card_id": cid,
                "holder_role_id": role_id,
                "visibility": "private",
                "shared_to": [],
                "discovered_act": room.act,
            }
            room.evidence[cid] = ev
            seat["ap_left"] = int(seat["ap_left"]) - 1
            room.version += 1
            self._persist_evidence(room.room_id, ev)
            self._persist_player(room.room_id, seat)
            self._persist_meta(room)
            snap = self.build_player_snapshot(room, role_id)

        await self._send_to_roles(room, {role_id}, {"type": "room_snapshot", "snapshot": snap})
        await self._broadcast_lobby_update(room)
        # 检查是否全员 AP 都已耗尽，若是且全员为真人或 AI 已搜完则可提示房主
        return {"card": picked, "ap_left": seat["ap_left"]}

    async def reveal_evidence(
        self,
        room_id: str,
        role_id: str,
        card_id: str,
        target_role_id: Optional[str] = None,
    ) -> None:
        room = await self.get_room(room_id)
        if room is None:
            raise KeyError("房间不存在")
        roles = _role_catalog(self.script)
        cards = _card_catalog(self.script)
        async with room.lock:
            ev = room.evidence.get(card_id)
            if not ev:
                raise KeyError("线索卡不存在")
            if ev["holder_role_id"] != role_id:
                raise PermissionError("只能操作自己搜到的线索卡")
            if target_role_id:
                if target_role_id not in roles or target_role_id == role_id:
                    raise ValueError("分享目标无效")
                shared = set(ev.get("shared_to") or [])
                shared.add(target_role_id)
                ev["shared_to"] = sorted(shared)
            else:
                ev["visibility"] = "public"
            room.version += 1
            self._persist_evidence(room.room_id, ev)
            self._persist_meta(room)

        card_title = (cards.get(card_id) or {}).get("title", card_id)
        actor_name = (roles.get(role_id) or {}).get("name", role_id)
        if target_role_id:
            target_name = (roles.get(target_role_id) or {}).get("name", target_role_id)
            await self._append_role_msg(
                room,
                agent_brain.dm_channel(role_id, target_role_id),
                role_id,
                f"（向 {target_name} 私下出示了线索【{card_title}】）",
            )
            await self._broadcast_snapshots(room)
        else:
            await self._append_system_msg(room, f"{actor_name} 将线索【{card_title}】公开摆上了圆桌！")
            await self._broadcast_snapshots(room)
            if room.phase in ("act1_discuss", "act2_discuss"):
                self._spawn(room, self._on_public_evidence_revealed(room, role_id, card_id))

    async def send_chat(
        self,
        room_id: str,
        role_id: str,
        content: str,
        target_role_id: Optional[str] = None,
    ) -> None:
        room = await self.get_room(room_id)
        if room is None:
            raise KeyError("房间不存在")
        clean = (content or "").strip()
        if not clean:
            raise ValueError("消息不能为空")
        roles = _role_catalog(self.script)
        if target_role_id and (target_role_id not in roles or target_role_id == role_id):
            raise ValueError("私聊对象无效")

        async with room.lock:
            if room.phase in ("lobby", "reveal"):
                raise ValueError("当前阶段不可发言")
            now = time.time()
            cooldown = max(0.0, float(os.getenv("TABLETOP_CHAT_COOLDOWN", "0.5")))
            cd_key = f"{role_id}:{'dm' if target_role_id else 'pub'}"
            last_ts = room.last_human_chat_ts.get(cd_key, 0.0)
            if cooldown > 0 and now - last_ts < cooldown:
                raise ValueError("发言过快，请稍候片刻")
            room.last_human_chat_ts[cd_key] = now

        channel = agent_brain.dm_channel(role_id, target_role_id) if target_role_id else "public"
        await self._append_role_msg(room, channel, role_id, clean)

        if target_role_id:
            target_seat = room.players.get(target_role_id)
            if target_seat and target_seat.get("is_ai"):
                self._spawn(room, self._reply_dm(room, target_role_id, role_id, clean))
        else:
            self._spawn(room, self._on_public_human_message(room, role_id, clean))

    async def advance_phase(self, room_id: str, actor_role_id: str, force: bool = False) -> str:
        room = await self.get_room(room_id)
        if room is None:
            raise KeyError("房间不存在")
        async with room.lock:
            if not force:
                actor = room.players.get(actor_role_id)
                if not actor or actor.get("player_id") != room.host_player_id:
                    raise PermissionError("仅房主可以推进阶段")
            idx = PHASE_ORDER.index(room.phase) if room.phase in PHASE_ORDER else 0
            if idx >= len(PHASE_ORDER) - 1:
                return room.phase
            next_phase = PHASE_ORDER[idx + 1]
        await self._enter_phase(room, next_phase)
        return next_phase

    async def submit_vote(self, room_id: str, role_id: str, target_role_id: str, reason: str = "") -> None:
        room = await self.get_room(room_id)
        if room is None:
            raise KeyError("房间不存在")
        roles = _role_catalog(self.script)
        if target_role_id not in roles:
            raise ValueError("无效的投票目标")
        async with room.lock:
            if room.phase != "voting":
                raise ValueError("当前不是投票阶段")
            seat = room.players.get(role_id)
            if not seat:
                raise ValueError("席位不存在")
            seat["vote_target"] = target_role_id
            seat["vote_reason"] = (reason or "").strip()[:160] or "综合全场证据指认。"
            room.version += 1
            self._persist_player(room.room_id, seat)
            self._persist_meta(room)
            all_voted = all(bool(p.get("vote_target")) for p in room.players.values())

        await self._broadcast_lobby_update(room)
        if all_voted:
            await self._enter_phase(room, "reveal")

    async def toggle_ai_takeover(self, room_id: str, actor_role_id: str, target_role_id: str, enable_ai: bool) -> None:
        room = await self.get_room(room_id)
        if room is None:
            raise KeyError("房间不存在")
        roles = _role_catalog(self.script)
        if target_role_id not in roles:
            raise ValueError("未知角色")
        async with room.lock:
            actor = room.players.get(actor_role_id)
            if not actor or actor.get("player_id") != room.host_player_id:
                raise PermissionError("仅房主可切换 AI 托管")
            seat = room.players[target_role_id]
            seat["is_ai"] = bool(enable_ai)
            if enable_ai and not seat.get("player_id"):
                seat["nickname"] = f"{roles[target_role_id]['name']}（AI）"
            self._persist_player(room.room_id, seat)
        await self._broadcast_lobby_update(room)
        await self._append_system_msg(
            room,
            f"{roles[target_role_id]['name']} 已切换为 {'AI 推理托管' if enable_ai else '真人控制'}。",
        )

    async def reset_room(self, room_id: str, actor_role_id: str) -> None:
        """房主触发再来一局：保留当前房间码与 4 席位归属，清空线索/对话/投票/AI 推理并回到 lobby。"""
        room = await self.get_room(room_id)
        if room is None:
            raise KeyError("房间不存在")
        async with room.lock:
            actor = room.players.get(actor_role_id)
            if not actor or actor.get("player_id") != room.host_player_id:
                raise PermissionError("仅房主可以重开一局")
            if room.timer_task and not room.timer_task.done():
                room.timer_task.cancel()
            room.timer_task = None
            room.phase = "lobby"
            room.act = 1
            room.deadline_at = 0.0
            room.intro_done = []
            room.evidence = {}
            room.messages = []
            room.beliefs = {}
            room.ai_proactive_used = {}
            room.ai_busy_roles = set()
            room.last_human_chat_ts = {}
            room.version += 1
            for p in room.players.values():
                p["ap_left"] = 0
                p["vote_target"] = ""
                p["vote_reason"] = ""
            try:
                db.reset_room_data(room.room_id, room.version)
            except Exception as exc:
                logger.warning("重置房间数据库失败: %s", exc)
        await self._broadcast_snapshots(room)

    # ------------------------------------------------------------------
    # 阶段流转与 AI 导演编排
    # ------------------------------------------------------------------

    async def _enter_phase(self, room: TabletopRoom, next_phase: str) -> None:
        async with room.lock:
            if room.phase == next_phase:
                return
            room.phase = next_phase
            now = time.time()
            if next_phase == "act1_search":
                room.act = 1
                cfg = _act_cfg(self.script, 1)
                for p in room.players.values():
                    p["ap_left"] = int(cfg.get("search_ap", 2))
                    self._persist_player(room.room_id, p)
                room.deadline_at = now + int(cfg.get("search_duration_sec", 180))
            elif next_phase == "act1_discuss":
                room.act = 1
                cfg = _act_cfg(self.script, 1)
                room.deadline_at = now + int(cfg.get("discuss_duration_sec", 300))
            elif next_phase == "act2_search":
                room.act = 2
                cfg = _act_cfg(self.script, 2)
                for p in room.players.values():
                    p["ap_left"] = int(cfg.get("search_ap", 1))
                    self._persist_player(room.room_id, p)
                room.deadline_at = now + int(cfg.get("search_duration_sec", 150))
            elif next_phase == "act2_discuss":
                room.act = 2
                cfg = _act_cfg(self.script, 2)
                room.deadline_at = now + int(cfg.get("discuss_duration_sec", 360))
            elif next_phase == "voting":
                room.deadline_at = now + 120
            elif next_phase == "reveal":
                room.deadline_at = 0.0
            room.version += 1
            self._persist_meta(room)

        await self._broadcast_snapshots(room)

        if next_phase == "act1_search":
            await self._append_system_msg(room, "第一幕搜证开始！每位玩家有 2 点行动点，可选择地点摸牌并决定是否公开。")
            self._spawn(room, self._run_ai_searches(room))
        elif next_phase == "act1_discuss":
            await self._append_system_msg(room, "第一幕圆桌质证开始！可公聊 @点名 质疑，或点击角色发起 1v1 私聊。")
            self._spawn(room, self._refresh_all_ai_beliefs_and_open(room))
        elif next_phase == "act2_search":
            await self._append_system_msg(room, "第二幕开启！补充剧本与二轮现场物证已解锁，每位玩家再获得 1 点搜证行动点。")
            self._spawn(room, self._run_ai_searches(room))
        elif next_phase == "act2_discuss":
            await self._append_system_msg(room, "终极圆桌对质开始！请结合两轮物证核查时间线矛盾。")
            self._spawn(room, self._refresh_all_ai_beliefs_and_open(room))
        elif next_phase == "voting":
            await self._append_system_msg(room, "讨论结束，进入最终投票阶段！请选择你认为的真凶并附上一句理由。")
            self._spawn(room, self._run_ai_votes(room))
        elif next_phase == "reveal":
            await self._append_system_msg(room, "全员投票完毕，真相与 AI 推理心路已揭晓！")
            if room.timer_task and not room.timer_task.done():
                room.timer_task.cancel()

    async def _run_ai_intros(self, room: TabletopRoom) -> None:
        for r in self.script.get("roles") or []:
            rid = r["role_id"]
            if room.phase != "act1_intro":
                return
            seat = room.players.get(rid)
            if not seat or not seat.get("is_ai"):
                continue
            if rid in room.intro_done:
                continue
            await asyncio.sleep(0.35)
            await self._refresh_ai_belief(room, rid)
            text = await self._stream_ai_message(room, rid, "public", "intro", "开场自述今晚行踪")
            async with room.lock:
                if rid not in room.intro_done:
                    room.intro_done.append(rid)
                    self._persist_meta(room)
            await self._broadcast_lobby_update(room)

        # 若全部 4 位都已陈述完毕（如全 AI 或真人也提前提交了），自动推进到一轮搜证
        if room.phase == "act1_intro" and len(room.intro_done) >= len(self.script.get("roles") or []):
            await self._enter_phase(room, "act1_search")

    async def _run_ai_searches(self, room: TabletopRoom) -> None:
        expected_phase = room.phase
        for r in self.script.get("roles") or []:
            rid = r["role_id"]
            if room.phase != expected_phase:
                return
            seat = room.players.get(rid)
            if not seat or not seat.get("is_ai"):
                continue
            while seat.get("ap_left", 0) > 0 and room.phase == expected_phase:
                await asyncio.sleep(0.3)
                # 选择还有剩余卡牌的地点
                candidates = [
                    loc["location_id"]
                    for loc in (self.script.get("locations") or [])
                    if any(
                        c["location_id"] == loc["location_id"]
                        and int(c.get("act_available", 1)) <= room.act
                        and c["card_id"] not in room.evidence
                        for c in (self.script.get("evidence_cards") or [])
                    )
                ]
                if not candidates:
                    break
                chosen_loc = random.choice(candidates)
                try:
                    res = await self.search_location(room.room_id, rid, chosen_loc)
                except Exception:
                    break
                card_id = res["card"]["card_id"]
                vis = agent_brain.decide_evidence_visibility(self.script, rid, card_id)
                if vis == "public":
                    await asyncio.sleep(0.25)
                    try:
                        await self.reveal_evidence(room.room_id, rid, card_id)
                    except Exception:
                        pass
            await self._refresh_ai_belief(room, rid)

    async def _refresh_all_ai_beliefs_and_open(self, room: TabletopRoom) -> None:
        ai_roles = [rid for rid, p in room.players.items() if p.get("is_ai")]
        for rid in ai_roles:
            await self._refresh_ai_belief(room, rid)
        # 挑 1 位（优先侦探或矛盾最多的角色）主动抛出第一句讨论切入点，防止冷场
        if ai_roles and room.phase in ("act1_discuss", "act2_discuss"):
            starter = "role_detective" if "role_detective" in ai_roles else ai_roles[0]
            if self._consume_budget(room, starter):
                await self._stream_ai_message(
                    room,
                    starter,
                    "public",
                    "proactive_discussion",
                    "刚进入圆桌讨论，结合刚刚公开的物证与开场白率先指出疑点并点名一人提问",
                )

    async def _on_public_evidence_revealed(self, room: TabletopRoom, sharer_id: str, card_id: str) -> None:
        card = _card_catalog(self.script).get(card_id) or {}
        rel_id = card.get("related_role_id", "")
        ai_roles = [rid for rid, p in room.players.items() if p.get("is_ai")]
        for rid in ai_roles:
            await self._refresh_ai_belief(room, rid)

        # 优先让“物证指向的 AI（自辩）”或“侦探 AI（追问）”响应 1 条，严控预算
        responder = ""
        if rel_id and rel_id != sharer_id and rel_id in ai_roles and self._consume_budget(room, rel_id):
            responder = rel_id
        elif "role_detective" in ai_roles and "role_detective" != sharer_id and self._consume_budget(room, "role_detective"):
            responder = "role_detective"
        if responder:
            await self._stream_ai_message(
                room,
                responder,
                "public",
                "evidence_reaction",
                f"刚刚公开了线索【{card.get('title', card_id)}】，请对此作出自辩或追问",
            )

    async def _on_public_human_message(self, room: TabletopRoom, sender_role_id: str, content: str) -> None:
        roles = _role_catalog(self.script)
        ai_roles = [rid for rid, p in room.players.items() if p.get("is_ai") and rid != sender_role_id]
        if not ai_roles:
            return

        # 检查是否明确 @某AI 或提到其名字
        mentioned: List[str] = []
        for rid in ai_roles:
            name = roles[rid]["name"]
            short_name = name.split("·")[0]
            title = roles[rid]["title"]
            if f"@{name}" in content or f"@{short_name}" in content or short_name in content or title in content:
                mentioned.append(rid)

        target_ai = mentioned[0] if mentioned else ""
        if target_ai:
            await self._refresh_ai_belief(room, target_ai)
            await self._stream_ai_message(
                room,
                target_ai,
                "public",
                "addressed_in_public",
                f"{roles[sender_role_id]['name']}刚才在公聊中提到/质疑你：{content}",
            )
            return

        # 未明确点名：仅在预算允许时挑选 1 位最有话说的 AI 回应，避免群起刷屏
        for rid in ai_roles:
            if self._consume_budget(room, rid):
                await self._refresh_ai_belief(room, rid)
                await self._stream_ai_message(
                    room,
                    rid,
                    "public",
                    "public_reply",
                    f"{roles[sender_role_id]['name']}刚刚发言：{content}",
                )
                break

    async def _reply_dm(self, room: TabletopRoom, ai_role_id: str, human_role_id: str, content: str) -> None:
        roles = _role_catalog(self.script)
        await self._refresh_ai_belief(room, ai_role_id)
        channel = agent_brain.dm_channel(ai_role_id, human_role_id)
        await self._stream_ai_message(
            room,
            ai_role_id,
            channel,
            "private_dm",
            f"{roles[human_role_id]['name']}私下对你说道：{content}",
            recipients={ai_role_id, human_role_id},
        )

    async def _run_ai_votes(self, room: TabletopRoom) -> None:
        for r in self.script.get("roles") or []:
            rid = r["role_id"]
            seat = room.players.get(rid)
            if not seat or not seat.get("is_ai"):
                continue
            if seat.get("vote_target"):
                continue
            belief = await self._refresh_ai_belief(room, rid)
            target = belief.get("vote_target")
            valid_others = [x["role_id"] for x in (self.script.get("roles") or []) if x["role_id"] != rid]
            if target not in valid_others:
                target = valid_others[0]
            reason = belief.get("vote_reason") or "综合时间线与物证作出的判断。"
            try:
                await self.submit_vote(room.room_id, rid, target, reason)
            except Exception as exc:
                logger.warning("AI投票失败(%s): %s", rid, exc)

    # ------------------------------------------------------------------
    # AI 调用与持久化辅助
    # ------------------------------------------------------------------

    def _consume_budget(self, room: TabletopRoom, role_id: str) -> bool:
        cfg = _act_cfg(self.script, room.act)
        cap = int(cfg.get("ai_proactive_budget", 2))
        key = f"{room.act}:{role_id}"
        used = room.ai_proactive_used.get(key, 0)
        if used >= cap:
            return False
        room.ai_proactive_used[key] = used + 1
        return True

    async def _refresh_ai_belief(self, room: TabletopRoom, role_id: str) -> Dict[str, Any]:
        async with room.lock:
            state_snap = room.to_state_dict()
        belief = await agent_brain.update_agent_belief(self.script, state_snap, role_id, self.llm)
        async with room.lock:
            room.beliefs.setdefault(role_id, {})[room.act] = belief
            try:
                db.save_ai_belief(room.room_id, role_id, room.act, belief)
            except Exception as exc:
                logger.warning("保存 AI belief 失败: %s", exc)
        return belief

    async def _stream_ai_message(
        self,
        room: TabletopRoom,
        role_id: str,
        channel: str,
        trigger: str,
        prompt_hint: str = "",
        recipients: Optional[Set[str]] = None,
    ) -> str:
        if role_id in room.ai_busy_roles:
            return ""
        room.ai_busy_roles.add(role_id)
        stream_id = "msg-" + uuid.uuid4().hex[:8]
        roles = _role_catalog(self.script)
        sender_name = (roles.get(role_id) or {}).get("name", role_id)
        try:
            start_pkt = {
                "type": "ai_stream_start",
                "stream_id": stream_id,
                "channel": channel,
                "sender_role_id": role_id,
                "sender_name": sender_name,
            }
            if recipients:
                await self._send_to_roles(room, recipients, start_pkt)
            else:
                await self._broadcast_public(room, start_pkt)

            async with room.lock:
                state_snap = room.to_state_dict()

            async def on_chunk(ch: str) -> None:
                pkt = {
                    "type": "ai_stream_chunk",
                    "stream_id": stream_id,
                    "channel": channel,
                    "sender_role_id": role_id,
                    "content": ch,
                }
                if recipients:
                    await self._send_to_roles(room, recipients, pkt)
                else:
                    await self._broadcast_public(room, pkt)

            text = await agent_brain.generate_agent_reply(
                self.script, state_snap, role_id, trigger, self.llm, prompt_hint=prompt_hint, stream_cb=on_chunk
            )
            msg = await self._store_message(room, channel, role_id, sender_name, text)
            end_pkt = {"type": "ai_stream_end", "stream_id": stream_id, "message": msg}
            if recipients:
                await self._send_to_roles(room, recipients, end_pkt)
            else:
                await self._broadcast_public(room, end_pkt)
            return text
        finally:
            room.ai_busy_roles.discard(role_id)

    async def _store_message(
        self,
        room: TabletopRoom,
        channel: str,
        sender_role_id: str,
        sender_name: str,
        content: str,
    ) -> Dict[str, Any]:
        msg = {
            "id": 0,
            "act": room.act,
            "channel": channel,
            "sender_role_id": sender_role_id,
            "sender_name": sender_name,
            "content": content,
            "created_at": time.strftime("%H:%M:%S"),
        }
        async with room.lock:
            try:
                msg_id = db.append_room_message(room.room_id, msg)
            except Exception as exc:
                logger.warning("保存房间消息失败: %s", exc)
                msg_id = len(room.messages) + 1
            msg["id"] = msg_id
            room.messages.append(msg)
        return msg

    async def _append_role_msg(self, room: TabletopRoom, channel: str, role_id: str, content: str) -> None:
        roles = _role_catalog(self.script)
        seat = room.players.get(role_id) or {}
        role_name = (roles.get(role_id) or {}).get("name", role_id)
        nick = seat.get("nickname", "")
        label = role_name if seat.get("is_ai") or not nick or nick == role_name else f"{role_name}（{nick}）"
        msg = await self._store_message(room, channel, role_id, label, content)
        pkt = {"type": "chat_message", "message": msg}
        if channel.startswith("dm:"):
            parts = channel.split(":")
            await self._send_to_roles(room, {parts[1], parts[2]}, pkt)
        else:
            await self._broadcast_public(room, pkt)

    async def _append_system_msg(self, room: TabletopRoom, content: str) -> None:
        msg = await self._store_message(room, "public", "system", "导演", content)
        await self._broadcast_public(room, {"type": "chat_message", "message": msg})

    def _spawn(self, room: TabletopRoom, coro: Any) -> None:
        task = asyncio.create_task(coro)
        room.bg_tasks.add(task)
        task.add_done_callback(lambda t: room.bg_tasks.discard(t))

    def _ensure_timer(self, room: TabletopRoom) -> None:
        if room.timer_task is not None and not room.timer_task.done():
            return

        async def _watch() -> None:
            try:
                while room.phase != "reveal":
                    await asyncio.sleep(2.0)
                    if room.deadline_at > 0 and time.time() >= room.deadline_at:
                        if room.phase in ("act1_intro", "act1_search", "act1_discuss", "act2_search", "act2_discuss", "voting"):
                            await self.advance_phase(room.room_id, "", force=True)
            except asyncio.CancelledError:
                pass

        room.timer_task = asyncio.create_task(_watch())

    def _persist_meta(self, room: TabletopRoom) -> None:
        try:
            db.save_room_meta(room.to_state_dict())
        except Exception as exc:
            logger.warning("保存房间元数据失败: %s", exc)

    def _persist_player(self, room_id: str, player: Dict[str, Any]) -> None:
        try:
            db.upsert_room_player(room_id, player)
        except Exception as exc:
            logger.warning("保存玩家席位失败: %s", exc)

    def _persist_evidence(self, room_id: str, ev: Dict[str, Any]) -> None:
        try:
            db.upsert_room_evidence(room_id, ev)
        except Exception as exc:
            logger.warning("保存线索卡失败: %s", exc)
