# -*- coding: utf-8 -*-
"""存档持久化测试：会话落库、/api/init 续档、/api/saves 概要、跨进程恢复。

- expect_judge=False（Phase A 无密钥）：只验证接口形状与会话隔离；
- expect_judge=True（Phase B mock）：用 ##CLUE001 让裁判改变数值并解锁线索，
  再以全新进程身份（重新导入 backend.main）从数据库文件恢复，验证持久化真伪。
"""
import asyncio
import os
import sys
import time
from pathlib import Path

import httpx

from testlib import Results, parse_sse_text

ROOT = Path(__file__).resolve().parent.parent
BUTLER = "npc_butler_john"


def _post_chat(base: str, session_id: str, text: str) -> str:
    with httpx.Client(base_url=base, timeout=45, trust_env=False) as c:
        r = c.post("/api/chat", json={
            "player_input": text,
            "target_npc_id": BUTLER,
            "session_id": session_id,
        })
        r.raise_for_status()
        return r.text


def _get_json(base: str, path: str, params=None):
    with httpx.Client(base_url=base, timeout=30, trust_env=False) as c:
        r = c.get(path, params=params)
        r.raise_for_status()
        return r.json()


def _init(base: str, session_id: str):
    return _get_json(base, "/api/init", {"session_id": session_id})


def _saves(base: str, ids):
    return _get_json(base, "/api/saves", {"ids": ",".join(ids)}).get("saves", [])


def run(base: str, expect_judge: bool = False, db_path: str = "") -> int:
    r = Results("存档持久化")
    tag = "b" if expect_judge else "a"
    sid = f"save-{int(time.time() * 1000)}-{tag}"

    # 1) 新会话 /api/init 携带会话字段与初始状态
    data = _init(base, sid)
    r.check("/api/init?session_id= 新会话返回空 unlocked_clues",
            isinstance(data.get("unlocked_clues"), list) and not data.get("unlocked_clues"))
    butler = next((n for n in data.get("npcs", []) if n.get("npc_id") == BUTLER), None)
    r.check("/api/init 返回管家初始状态（信任 70 / 戒备 20）",
            butler is not None
            and butler.get("trust_score") == 70
            and butler.get("suspicion_score") == 20)

    # 2) 一轮对话后落库，/api/saves 可见
    text = "##CLUE001" if expect_judge else "昨晚的睡前白兰地是谁准备的？"
    raw = _post_chat(base, sid, text)
    events, _, bad = parse_sse_text(raw)
    r.check("SSE 正常（含 meta_update、无坏行）",
            not bad and any(e.get("type") == "meta_update" for e in events))

    saves = _saves(base, [sid])
    r.check("/api/saves 返回该会话概要",
            len(saves) == 1 and saves[0].get("session_id") == sid)
    r.check("概要 clues_found 为整数",
            bool(saves) and isinstance(saves[0].get("clues_found"), int))

    # 3) 会话隔离与边界
    other = f"save-other-{int(time.time() * 1000)}"
    _init(base, other)
    r.check("/api/saves 会话隔离（新会话无记录）", _saves(base, [other]) == [])
    r.check("/api/saves 空 ids 返回空列表", _saves(base, []) == [])

    # 4) 裁判数值变化与线索解锁后的续档恢复
    if expect_judge:
        data2 = _init(base, sid)
        b2 = next((n for n in data2.get("npcs", []) if n.get("npc_id") == BUTLER), {})
        r.check("续档返回裁判更新后的信任度 65", b2.get("trust_score") == 65)
        r.check("续档返回裁判更新后的戒备度 25", b2.get("suspicion_score") == 25)
        ids2 = [c.get("id") for c in data2.get("unlocked_clues", [])]
        r.check("续档已解锁线索包含 clue_001", "clue_001" in ids2)
        saves2 = _saves(base, [sid])
        r.check("/api/saves clues_found 更新为 1",
                bool(saves2) and saves2[0].get("clues_found") == 1)

        # 5) 跨进程恢复：独立导入 backend.main，从数据库文件恢复会话
        #    （当前进程内存中没有任何会话，只能来自磁盘/数据库）
        try:
            if db_path:
                os.environ["GAME_DB_PATH"] = str(Path(db_path))
            sys.path.insert(0, str(ROOT))
            from backend.main import _get_session as backend_get_session  # noqa: E402

            restored = asyncio.run(backend_get_session(sid))
            st = restored.npc_states.get(BUTLER, {})
            r.check("跨进程从数据库恢复信任度 65", st.get("trust_score") == 65)
            r.check("跨进程从数据库恢复解锁线索 clue_001", "clue_001" in restored.unlocked_clues)
            r.check("跨进程恢复历史含本轮对话",
                    bool(restored.history)
                    and restored.history[-1].get("npc_id") == BUTLER)
        except Exception as exc:
            r.check("跨进程恢复验证可用", False, f"导入/恢复异常: {exc}")

    return r.summary()
