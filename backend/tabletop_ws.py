# -*- coding: utf-8 -*-
"""四人实体本 REST 与 WebSocket 路由层。"""
from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel

try:
    from .tabletop_engine import TabletopManager
except ImportError:
    from tabletop_engine import TabletopManager

logger = logging.getLogger("jubensha.tabletop_ws")


class CreateRoomRequest(BaseModel):
    host_nickname: str = "房主"


class ClaimRoleRequest(BaseModel):
    role_id: str
    nickname: str = ""
    player_id: str = ""
    is_host: bool = False


class RejoinRequest(BaseModel):
    token: str


def create_tabletop_router(manager: TabletopManager) -> APIRouter:
    router = APIRouter()

    @router.get("/api/tabletop/meta")
    async def tabletop_meta() -> Dict[str, Any]:
        """返回四人实体本公开元数据（绝不泄露真凶与角色秘密）。"""
        script = manager.script
        world = script.get("world") or {}
        return {
            "world": {
                "script_id": world.get("script_id", "manor_4p_v1"),
                "title": world.get("title", ""),
                "subtitle": world.get("subtitle", ""),
                "setting": world.get("setting", ""),
                "victim": world.get("victim", ""),
                "background": world.get("background", ""),
            },
            "roles": [
                {
                    "role_id": r["role_id"],
                    "name": r["name"],
                    "title": r["title"],
                    "avatar_key": r.get("avatar_key", "generic"),
                    "public_bio": r.get("public_bio", ""),
                }
                for r in (script.get("roles") or [])
            ],
            "locations": script.get("locations") or [],
            "acts_config": [
                {
                    "act": ac["act"],
                    "title": ac.get("title", ""),
                    "search_ap": ac.get("search_ap", 1),
                }
                for ac in (script.get("acts_config") or [])
            ],
        }

    @router.post("/api/tabletop/rooms")
    async def create_room(req: CreateRoomRequest) -> Dict[str, Any]:
        return await manager.create_room(host_nickname=req.host_nickname)

    @router.get("/api/tabletop/rooms/{room_id}")
    async def get_room_lobby(room_id: str) -> Dict[str, Any]:
        room = await manager.get_room(room_id)
        if room is None:
            raise HTTPException(status_code=404, detail="房间不存在")
        async with room.lock:
            return {
                "room_id": room.room_id,
                "phase": room.phase,
                "act": room.act,
                "host_player_id": room.host_player_id,
                "players": manager._public_seats(room),
            }

    @router.post("/api/tabletop/rooms/{room_id}/claim")
    async def claim_role(room_id: str, req: ClaimRoleRequest) -> Dict[str, Any]:
        try:
            return await manager.claim_role(
                room_id=room_id,
                role_id=req.role_id,
                nickname=req.nickname,
                player_id=req.player_id,
                is_host=req.is_host,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except PermissionError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @router.post("/api/tabletop/rooms/{room_id}/rejoin")
    async def rejoin_room(room_id: str, req: RejoinRequest) -> Dict[str, Any]:
        try:
            return await manager.rejoin_with_token(room_id=room_id, token=req.token)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc))

    @router.websocket("/ws/tabletop/{room_id}")
    async def tabletop_ws(ws: WebSocket, room_id: str, token: str = "") -> None:
        room = await manager.get_room(room_id)
        if room is None:
            await ws.close(code=4404, reason="room not found")
            return
        role_id = manager.authenticate_token(room, token)
        if role_id is None:
            await ws.close(code=4401, reason="invalid token")
            return

        await ws.accept()
        await manager.register_ws(room, role_id, ws)
        try:
            while True:
                data = await ws.receive_json()
                if not isinstance(data, dict):
                    continue
                action = str(data.get("type") or "")
                try:
                    if action == "ping":
                        await ws.send_json({"type": "pong"})
                    elif action == "request_snapshot":
                        async with room.lock:
                            snap = manager.build_player_snapshot(room, role_id)
                        await ws.send_json({"type": "room_snapshot", "snapshot": snap})
                    elif action == "start_game":
                        await manager.start_game(room.room_id, role_id)
                    elif action == "submit_intro":
                        await manager.submit_intro(room.room_id, role_id, str(data.get("content") or ""))
                    elif action == "search_location":
                        res = await manager.search_location(room.room_id, role_id, str(data.get("location_id") or ""))
                        await ws.send_json({"type": "search_result", **res})
                    elif action == "reveal_evidence":
                        await manager.reveal_evidence(
                            room.room_id,
                            role_id,
                            str(data.get("card_id") or ""),
                            target_role_id=data.get("target_role_id") or None,
                        )
                    elif action == "chat_public":
                        await manager.send_chat(room.room_id, role_id, str(data.get("content") or ""))
                    elif action == "chat_dm":
                        await manager.send_chat(
                            room.room_id,
                            role_id,
                            str(data.get("content") or ""),
                            target_role_id=str(data.get("target_role_id") or ""),
                        )
                    elif action == "advance_phase":
                        await manager.advance_phase(room.room_id, role_id)
                    elif action == "submit_vote":
                        await manager.submit_vote(
                            room.room_id,
                            role_id,
                            str(data.get("target_role_id") or ""),
                            str(data.get("reason") or ""),
                        )
                    elif action == "toggle_ai_takeover":
                        await manager.toggle_ai_takeover(
                            room.room_id,
                            role_id,
                            str(data.get("target_role_id") or ""),
                            bool(data.get("enable_ai", True)),
                        )
                    elif action == "reset_room":
                        await manager.reset_room(room.room_id, role_id)
                    else:
                        await ws.send_json({"type": "error", "message": f"未知指令: {action}"})
                except (ValueError, PermissionError, KeyError) as exc:
                    await ws.send_json({"type": "error", "message": str(exc)})
                except Exception as exc:
                    logger.exception("WS 处理异常(%s/%s): %s", room_id, role_id, exc)
                    await ws.send_json({"type": "error", "message": "服务器处理异常，请稍后重试"})
        except WebSocketDisconnect:
            pass
        finally:
            await manager.unregister_ws(room, role_id, ws)

    return router
