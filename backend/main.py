# -*- coding: utf-8 -*-
"""《剧本杀：失控的NPC》后端服务

双模型协同架构：
- 前台演戏模型（Qwen4-Max，OpenAI 兼容接口，默认 DashScope）：
  负责 NPC 角色扮演的流式对话生成。结合 NPC 人设、公开说辞（假时间线）、
  当前信任/戒备状态与长期记忆检索结果，以 SSE `text_chunk` 逐字推送。
- 后台导演裁判模型（DeepSeek-V4-Pro，OpenAI 兼容接口，默认 api.deepseek.com）：
  负责心理状态推演、JSON 裁判与线索提取。输出严格 JSON，合并为流结束时
  的 `meta_update` 包；任何超时/限流/解析失败都降级为安全默认值。

接口契约（严格遵守）：
- POST /api/chat
    请求 {"player_input": str, "target_npc_id": str, "session_id": str}
    响应 SSE：data: {"type":"text_chunk","content":"..."} * N
              + data: {"type":"meta_update","npc_state":{"npc_id","trust_score",
                       "suspicion_score","mood_expression"},"new_clue":{...}|null,
                       "director_event":"..."}
- GET /api/init
    返回 {"world": {...}, "npcs": [{npc_id,name,role,personality,
                                    trust_score,suspicion_score,mood_expression}]}
- GET /api/clues?session_id=...
    返回 {"clues": [{id,title,description}]}（该会话已解锁线索）

长期记忆：按 session_id 在内存中保存每轮对话历史、各 NPC 状态与已解锁线索。
配置：python-dotenv 读取 backend/.env（如存在）；所有密钥/端点均通过环境变量
注入，禁止硬编码。
"""

import asyncio
import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List, Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, field_validator

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("jubensha.backend")

# ---------------------------------------------------------------------------
# 路径
# ---------------------------------------------------------------------------
BACKEND_DIR = Path(__file__).resolve().parent
PROJECT_DIR = BACKEND_DIR.parent
SCRIPT_DATA_PATH = BACKEND_DIR / "scripts_data.json"
ENV_PATH = BACKEND_DIR / ".env"
FRONTEND_DIR = PROJECT_DIR / "frontend"

# 存档持久化层（backend/db.py）：Turso 原生驱动 → Turso HTTP API → 本地 SQLite 三级降级。
# db 在首次连接时才读取环境变量，因此此处早于 load_dotenv 导入也不会丢失 .env 配置。
try:
    from . import db  # 包方式运行（app.py → backend.main）
except ImportError:  # 单文件方式运行（uvicorn main:app，工作目录为 backend/）
    import db

# ---------------------------------------------------------------------------
# 配置加载（python-dotenv 读取 backend/.env，密钥禁止硬编码）
# ---------------------------------------------------------------------------
try:
    from dotenv import load_dotenv

    if ENV_PATH.exists():
        load_dotenv(dotenv_path=str(ENV_PATH))
        logger.info("已加载环境配置文件: %s", ENV_PATH)
except ImportError:
    # python-dotenv 不可用时的降级：手工解析 KEY=VALUE 行
    try:
        if ENV_PATH.exists():
            for _line in ENV_PATH.read_text(encoding="utf-8").splitlines():
                _line = _line.strip()
                if _line and not _line.startswith("#") and "=" in _line:
                    _key, _val = _line.split("=", 1)
                    os.environ.setdefault(_key.strip(), _val.strip().strip("\"'"))
    except Exception as _exc:  # pragma: no cover
        logger.warning("内置 .env 解析失败: %s", _exc)
    logger.warning("python-dotenv 未安装，已使用内置 .env 降级读取方案")


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


# 魔搭创空间免费推理额度适配：平台自动注入 OPENAI_BASE_URL / MODEL_NAME（可能还有令牌变量），
# 优先专用变量，其次创空间注入变量，最后才是默认值。
STUDIO_BASE_URL = os.getenv("OPENAI_BASE_URL", "").rstrip("/")
STUDIO_MODEL = os.getenv("MODEL_NAME", "")
STUDIO_TOKEN = (
    os.getenv("OPENAI_API_KEY")
    or os.getenv("MODELSCOPE_API_TOKEN")
    or os.getenv("MODELSCOPE_API_KEY")
    or os.getenv("MODELSCOPE_SDK_TOKEN")
    or ""
)

# 前台演戏模型（默认 Qwen4-Max；创空间内自动切换为免费额度模型）
QWEN_BASE_URL = os.getenv("QWEN_BASE_URL") or STUDIO_BASE_URL or "https://dashscope.aliyuncs.com/compatible-mode/v1"
QWEN_MODEL = os.getenv("QWEN_MODEL") or STUDIO_MODEL or "qwen4-max"
QWEN_API_KEY = os.getenv("DASHSCOPE_API_KEY") or os.getenv("QWEN_API_KEY") or STUDIO_TOKEN

# 后台导演裁判模型（默认 DeepSeek-V4-Pro；创空间内自动切换为免费额度模型）
DEEPSEEK_BASE_URL = os.getenv("DEEPSEEK_BASE_URL") or STUDIO_BASE_URL or "https://api.deepseek.com"
DEEPSEEK_MODEL = os.getenv("DEEPSEEK_MODEL") or STUDIO_MODEL or "deepseek-v4-pro"
DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY") or STUDIO_TOKEN

logger.info(
    "模型配置：演戏模型=%s（%s），裁判模型=%s（%s）",
    QWEN_MODEL, QWEN_BASE_URL, DEEPSEEK_MODEL, DEEPSEEK_BASE_URL,
)
if not QWEN_API_KEY:
    logger.warning(
        "未检测到任何模型密钥（DASHSCOPE_API_KEY/QWEN_API_KEY/OPENAI_API_KEY/"
        "MODELSCOPE_API_TOKEN/MODELSCOPE_API_KEY/MODELSCOPE_SDK_TOKEN），将使用兜底台词"
    )

# 长期记忆与超时
MEMORY_TURNS = max(0, _env_int("MEMORY_TURNS", 10))
MODEL_TIMEOUT = max(5.0, _env_float("MODEL_TIMEOUT", 60.0))

# openai 库缺失时的优雅降级
try:
    from openai import AsyncOpenAI

    OPENAI_AVAILABLE = True
except ImportError:  # pragma: no cover
    OPENAI_AVAILABLE = False
    AsyncOpenAI = None  # type: ignore
    logger.warning("openai 库未安装，大模型调用将降级为本地兜底回复")

# ---------------------------------------------------------------------------
# 剧本数据（按 scripts_data.json 实际结构读取：
#   world {title,setting,player_role,background,duration_minutes}
#   npcs  [{npc_id,name,role,personality,core_secret,true_timeline,
#           fake_timeline,trust_score,suspicion_score,clues:[线索id]}]
#   clues [{id,title,description,related_npc_id}]
# 注意：scripts_data.json 中 NPC 没有 mood_expression 字段，代码内默认 "neutral"）
# ---------------------------------------------------------------------------


def _load_scripts() -> Dict[str, Any]:
    try:
        with open(SCRIPT_DATA_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            raise ValueError("scripts_data.json 顶层不是 JSON 对象")
        return data
    except FileNotFoundError:
        logger.warning("剧本数据文件缺失: %s，接口将以空数据降级运行", SCRIPT_DATA_PATH)
    except Exception as exc:
        logger.warning("剧本数据读取失败（%s），接口将以空数据降级运行", exc)
    return {"world": {}, "npcs": [], "clues": []}


SCRIPTS = _load_scripts()
WORLD: Dict[str, Any] = SCRIPTS.get("world") or {}
NPC_LIST: List[Dict[str, Any]] = SCRIPTS.get("npcs") or []
CLUE_LIST: List[Dict[str, Any]] = SCRIPTS.get("clues") or []

NPC_BY_ID: Dict[str, Dict[str, Any]] = {
    n.get("npc_id"): n for n in NPC_LIST if isinstance(n, dict) and n.get("npc_id")
}
CLUE_BY_ID: Dict[str, Dict[str, Any]] = {
    c.get("id"): c for c in CLUE_LIST if isinstance(c, dict) and c.get("id")
}

if not NPC_LIST:
    logger.warning("剧本数据缺少 npcs 字段或为空，NPC 相关功能降级")
if not CLUE_LIST:
    logger.warning("剧本数据缺少 clues 字段或为空，线索功能降级")

# ---------------------------------------------------------------------------
# 长期记忆：session_id -> 对话历史 + 各 NPC 状态 + 已解锁线索（内存存储）
# ---------------------------------------------------------------------------


@dataclass
class SessionState:
    history: List[Dict[str, Any]] = field(default_factory=list)
    npc_states: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    unlocked_clues: List[str] = field(default_factory=list)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "npc_states": self.npc_states,
            "unlocked_clues": self.unlocked_clues,
            "history": self.history,
        }

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "SessionState":
        if not isinstance(data, dict):
            return cls()
        return cls(
            history=list(data.get("history") or []),
            npc_states=dict(data.get("npc_states") or {}),
            unlocked_clues=list(data.get("unlocked_clues") or []),
        )


SESSIONS: Dict[str, SessionState] = {}
SESSIONS_GUARD = asyncio.Lock()


def _clamp_score(value: Any, fallback: int) -> int:
    """把裁判给出的信任/戒备值钳制为 0-100 整数；非数值回退安全默认值。"""
    if isinstance(value, bool):
        return fallback
    if isinstance(value, (int, float)):
        return max(0, min(100, int(round(value))))
    return fallback


def _initial_npc_state(npc: Dict[str, Any]) -> Dict[str, Any]:
    """以 scripts_data.json 中的初始值为准；mood_expression 统一初始为 neutral。"""
    return {
        "trust_score": _clamp_score(npc.get("trust_score"), 50),
        "suspicion_score": _clamp_score(npc.get("suspicion_score"), 50),
        "mood_expression": "neutral",
    }


async def _get_session(session_id: str) -> SessionState:
    async with SESSIONS_GUARD:
        session = SESSIONS.get(session_id)
        if session is None:
            try:
                restored = db.load_session(session_id)
            except Exception as exc:
                logger.warning("读取存档失败（%s），按新会话处理: %s", session_id, exc)
                restored = None
            session = SessionState.from_dict(restored)
            SESSIONS[session_id] = session
        return session


# ---------------------------------------------------------------------------
# 大模型客户端（懒初始化，密钥缺失时返回 None 触发降级）
# ---------------------------------------------------------------------------
_qwen_client: Optional[Any] = None
_qwen_client_ready = False
_deepseek_client: Optional[Any] = None
_deepseek_client_ready = False


def _get_qwen_client() -> Optional[Any]:
    global _qwen_client, _qwen_client_ready
    if _qwen_client_ready:
        return _qwen_client
    _qwen_client_ready = True
    if not OPENAI_AVAILABLE:
        logger.warning("openai 库不可用，前台演戏模型（Qwen）降级为兜底回复")
        return None
    if not QWEN_API_KEY:
        logger.warning("缺少 DASHSCOPE_API_KEY 环境变量，前台演戏模型（Qwen）降级为兜底回复")
        return None
    try:
        _qwen_client = AsyncOpenAI(
            api_key=QWEN_API_KEY, base_url=QWEN_BASE_URL, timeout=MODEL_TIMEOUT
        )
    except Exception as exc:
        logger.warning("初始化 Qwen 客户端失败: %s", exc)
        _qwen_client = None
    return _qwen_client


def _get_deepseek_client() -> Optional[Any]:
    global _deepseek_client, _deepseek_client_ready
    if _deepseek_client_ready:
        return _deepseek_client
    _deepseek_client_ready = True
    if not OPENAI_AVAILABLE:
        logger.warning("openai 库不可用，后台裁判模型（DeepSeek）降级为安全默认值")
        return None
    if not DEEPSEEK_API_KEY:
        logger.warning("缺少 DEEPSEEK_API_KEY 环境变量，后台裁判模型（DeepSeek）降级为安全默认值")
        return None
    try:
        _deepseek_client = AsyncOpenAI(
            api_key=DEEPSEEK_API_KEY, base_url=DEEPSEEK_BASE_URL, timeout=MODEL_TIMEOUT
        )
    except Exception as exc:
        logger.warning("初始化 DeepSeek 客户端失败: %s", exc)
        _deepseek_client = None
    return _deepseek_client


# ---------------------------------------------------------------------------
# Prompt 构造（长期记忆：最近 MEMORY_TURNS 轮对话）
# ---------------------------------------------------------------------------


def _summarize(text: Any, limit: int = 600) -> str:
    if not isinstance(text, str):
        return ""
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[:limit] + "……（截断）"


def _history_lines(session: SessionState) -> List[str]:
    lines: List[str] = []
    for turn in session.history[-MEMORY_TURNS:]:
        lines.append("侦探：" + str(turn.get("player", "")))
        lines.append(str(turn.get("npc_name", "NPC")) + "：" + str(turn.get("npc_reply", "")))
    return lines


def _build_actor_messages(
    npc: Dict[str, Any],
    session: SessionState,
    player_input: str,
    state: Dict[str, Any],
) -> List[Dict[str, str]]:
    """前台演戏模型 prompt：只携带公开信息（人设 + 假时间线），不泄漏核心秘密与真实时间线。"""
    world_title = str(WORLD.get("title", "雾隐庄园"))
    world_setting = _summarize(WORLD.get("setting", ""), 200)
    persona = _summarize(npc.get("personality", ""), 600)
    fake_timeline = _summarize(npc.get("fake_timeline", ""), 600)

    system = (
        f"你正在参加一场剧本杀沉浸式角色扮演，故事发生在《{world_title}》。"
        "你必须全程入戏：完全以目标角色的身份、口吻与措辞说话，使用第一人称，绝不跳出角色，"
        "绝不提及『模型』『AI』『数值』『分数』『游戏机制』『剧本』等场外词汇。"
        "你只掌握自己的公开说辞，不知道命案的任何真相；被追问时用公开说辞掩饰，"
        "可以慌张、恼怒、回避或转移话题，但绝不能承认任何你没做过的事。"
        "回复保持 2-5 句，动作或神态描写放在括号中，直接输出台词，不要任何前缀或解释。\n\n"
        f"世界观：{world_setting}\n\n"
        f"你的身份：{npc.get('name', '')}，{npc.get('role', '')}\n"
        f"人物性格：{persona}\n"
        f"你的公开说辞（被质疑时的掩护）：{fake_timeline}\n\n"
        f"当前情绪：{state.get('mood_expression', 'neutral')}；"
        f"当前对侦探的信任度 {state.get('trust_score', 50)}/100、"
        f"戒备度 {state.get('suspicion_score', 50)}/100。"
        "用这两个数值调整态度（信任低则疏离、戒备高则惜字如金），但绝不能说出数字。"
    )

    user_parts: List[str] = []
    memory = _history_lines(session)
    if memory:
        user_parts.append("此前你们已经谈过这些：\n" + "\n".join(memory))
    user_parts.append("侦探此刻对你说：" + (player_input or "（沉默）"))
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": "\n\n".join(user_parts)},
    ]


def _build_judge_messages(
    npc: Dict[str, Any],
    session: SessionState,
    player_input: str,
    state: Dict[str, Any],
) -> List[Dict[str, str]]:
    """后台裁判 prompt：携带目标 NPC 的人设/核心秘密/时间线摘要与最近 N 轮对话。"""
    world_title = str(WORLD.get("title", "雾隐庄园"))
    background = _summarize(WORLD.get("background", ""), 500)
    persona = _summarize(npc.get("personality", ""), 600)
    core_secret = _summarize(npc.get("core_secret", ""), 800)
    true_timeline = _summarize(npc.get("true_timeline", ""), 800)
    fake_timeline = _summarize(npc.get("fake_timeline", ""), 600)

    unlocked = list(session.unlocked_clues)
    locked = [c for c in CLUE_LIST if c.get("id") not in unlocked]
    # 按实际数据结构：每个 NPC 自带 clues 字段（该 NPC 可揭示的线索 id 列表，
    # 与每条线索的 related_npc_id 对应），裁判候选池优先限定为目标 NPC 的线索。
    npc_clue_ids = npc.get("clues")
    if isinstance(npc_clue_ids, list) and npc_clue_ids:
        locked = [c for c in locked if c.get("id") in npc_clue_ids]
    candidate_lines = [f"{c.get('id')}：《{c.get('title', '')}》" for c in locked]
    memory = _history_lines(session)

    system = (
        f"你是剧本杀《{world_title}》的导演裁判模型（DeepSeek-V4-Pro）。"
        "你负责后台心理推演：根据玩家发言更新目标 NPC 的信任度/戒备度/情绪，"
        "判定是否解锁新线索，并在重大剧情节点触发导演事件。"
        "你只输出一个严格 JSON 对象，不要输出任何解释、markdown 代码块或多余文字。"
    )
    user = (
        f"世界观与案情：{background}\n\n"
        f"目标 NPC：{npc.get('name', '')}（{npc.get('role', '')}）\n"
        f"人设：{persona}\n"
        f"核心秘密：{core_secret}\n"
        f"真实时间线：{true_timeline}\n"
        f"公开说辞（假时间线）：{fake_timeline}\n\n"
        f"当前状态：trust_score={state.get('trust_score', 50)}，"
        f"suspicion_score={state.get('suspicion_score', 50)}，"
        f"mood_expression={state.get('mood_expression', 'neutral')}\n\n"
        f"已解锁线索：{unlocked if unlocked else '无'}\n"
        f"尚未解锁的候选线索（只可从下列 id 中选择）：\n"
        f"{chr(10).join(candidate_lines) if candidate_lines else '无'}\n\n"
        f"最近对话：\n{chr(10).join(memory) if memory else '（无）'}\n\n"
        f"玩家本轮发言：{player_input}\n\n"
        "请输出严格 JSON（不要 markdown 代码块），字段如下：\n"
        "{\n"
        '  "trust_score": <0-100 整数，本轮后目标 NPC 对玩家的信任度>,\n'
        '  "suspicion_score": <0-100 整数，本轮后目标 NPC 对玩家的戒备度>,\n'
        '  "mood_expression": "<不超过 12 字的中文情绪短语>",\n'
        '  "new_clue": {"id": "<候选线索id>"} 或 null,\n'
        '  "director_event": "<剧情节点的导演旁白，无则空字符串>"\n'
        "}\n"
        "规则：\n"
        "1. trust_score 与 suspicion_score 相互独立，不必相加为 100，必须为 0-100 整数。\n"
        "2. new_clue 只有当玩家本轮确实触发了对应线索（如揭穿谎言、出示关键证据、"
        "逼问出关键细节）时才给出，且 id 必须来自候选列表，否则为 null。\n"
        "3. director_event 仅在重大剧情节点（如真相逼近、NPC 心理防线松动）时给出"
        "不超过两句话的旁白，否则为空字符串。"
    )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


# ---------------------------------------------------------------------------
# 后台裁判模型调用与结果校验
# ---------------------------------------------------------------------------


def _extract_json_object(text: str) -> Dict[str, Any]:
    """从裁判输出中提取严格 JSON 对象；失败抛异常（由上层降级）。"""
    if not isinstance(text, str):
        raise ValueError("裁判输出不是文本")
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        if cleaned.lower().startswith("json"):
            cleaned = cleaned[4:]
        cleaned = cleaned.strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise ValueError("裁判输出中未找到 JSON 对象")
    data = json.loads(cleaned[start : end + 1])
    if not isinstance(data, dict):
        raise ValueError("裁判 JSON 顶层不是对象")
    return data


async def _judge_round(
    npc: Dict[str, Any],
    session: SessionState,
    player_input: str,
    state: Dict[str, Any],
) -> Dict[str, Any]:
    client = _get_deepseek_client()
    if client is None:
        raise RuntimeError("DeepSeek 客户端不可用（缺少密钥或 openai 库）")
    messages = _build_judge_messages(npc, session, player_input, state)
    content: Optional[str] = None
    last_error: Optional[Exception] = None
    # 先按契约要求使用 response_format=json_object；若接口不支持则重试一次
    for use_json_mode in (True, False):
        kwargs: Dict[str, Any] = {
            "model": DEEPSEEK_MODEL,
            "messages": messages,
            "temperature": 0.3,
            "timeout": MODEL_TIMEOUT,
        }
        if use_json_mode:
            kwargs["response_format"] = {"type": "json_object"}
        try:
            resp = await client.chat.completions.create(**kwargs)
            content = ""
            if getattr(resp, "choices", None):
                msg = resp.choices[0].message
                content = getattr(msg, "content", "") or ""
            break
        except Exception as exc:
            last_error = exc
            logger.warning(
                "DeepSeek 裁判调用失败（response_format=%s）: %s",
                "json_object" if use_json_mode else "无",
                exc,
            )
            if not use_json_mode:
                break
    if content is None:
        raise RuntimeError(f"DeepSeek 裁判调用失败: {last_error}")
    return _extract_json_object(content)


async def _safe_judge(
    npc: Dict[str, Any],
    session: SessionState,
    player_input: str,
    state: Dict[str, Any],
) -> Dict[str, Any]:
    """裁判调用安全包装：任何异常都降级为安全默认值（维持原状态、new_clue 为 null）。"""
    try:
        return await _judge_round(npc, session, player_input, state)
    except Exception as exc:
        logger.warning("后台裁判降级为安全默认值（维持原状态）: %s", exc)
        return {}


def _apply_judge_result(
    session: SessionState,
    npc: Dict[str, Any],
    raw: Dict[str, Any],
    target_npc_id: str,
) -> Dict[str, Any]:
    """严格校验裁判 JSON：分数钳制 0-100 整数；字段缺失时维持原状态；
    new_clue 仅在 id 真实存在且尚未解锁时生效。"""
    npc_id = npc.get("npc_id") or target_npc_id
    old = session.npc_states.get(npc_id) or _initial_npc_state(npc)

    trust = _clamp_score(raw.get("trust_score"), old["trust_score"])
    suspicion = _clamp_score(raw.get("suspicion_score"), old["suspicion_score"])

    mood_raw = raw.get("mood_expression")
    if isinstance(mood_raw, str) and mood_raw.strip():
        mood = mood_raw.strip()[:50]
    else:
        mood = old["mood_expression"]

    new_clue: Optional[Dict[str, str]] = None
    clue_field = raw.get("new_clue")
    if isinstance(clue_field, dict):
        clue_id = clue_field.get("id")
        if (
            isinstance(clue_id, str)
            and clue_id in CLUE_BY_ID
            and clue_id not in session.unlocked_clues
        ):
            session.unlocked_clues.append(clue_id)
            catalog = CLUE_BY_ID[clue_id]
            new_clue = {
                "id": str(catalog.get("id", clue_id)),
                "title": str(catalog.get("title", "")),
                "description": str(catalog.get("description", "")),
            }

    director_raw = raw.get("director_event")
    director_event = director_raw.strip()[:300] if isinstance(director_raw, str) else ""

    new_state = {
        "trust_score": trust,
        "suspicion_score": suspicion,
        "mood_expression": mood,
    }
    session.npc_states[npc_id] = new_state

    return {
        "npc_state": {
            "npc_id": npc_id,
            "trust_score": trust,
            "suspicion_score": suspicion,
            "mood_expression": mood,
        },
        "new_clue": new_clue,
        "director_event": director_event,
    }


# ---------------------------------------------------------------------------
# 前台演戏模型流式调用
# ---------------------------------------------------------------------------


async def _actor_stream(
    npc: Dict[str, Any],
    session: SessionState,
    player_input: str,
    state: Dict[str, Any],
) -> AsyncIterator[str]:
    """Qwen4-Max 流式生成，逐字产出文本。失败由上层捕获并降级为兜底回复。"""
    client = _get_qwen_client()
    if client is None:
        raise RuntimeError("Qwen 客户端不可用（缺少密钥或 openai 库）")
    messages = _build_actor_messages(npc, session, player_input, state)
    stream = await client.chat.completions.create(
        model=QWEN_MODEL,
        messages=messages,
        temperature=0.9,
        stream=True,
        timeout=MODEL_TIMEOUT,
    )
    async for chunk in stream:
        content = None
        try:
            if getattr(chunk, "choices", None):
                delta = chunk.choices[0].delta
                content = getattr(delta, "content", None)
        except Exception:
            content = None
        if content:
            for ch in content:
                yield ch


def _fallback_reply(npc: Optional[Dict[str, Any]], player_input: str) -> str:
    """前台模型不可用时的兜底回复（不中断 SSE 流）。"""
    name = npc.get("name", "对方") if npc else "对方"
    if not player_input or not player_input.strip():
        return f"（{name} 沉默着，似乎并不打算先开口。）"
    return (
        f"（{name} 闻言没有立刻接话，只是若有所思地看着你。）"
        "……这件事，恐怕不是三言两语能说清的。"
    )


# ---------------------------------------------------------------------------
# FastAPI 应用与接口
# ---------------------------------------------------------------------------
app = FastAPI(title="剧本杀：失控的NPC 后端", version="1.0.0")


class ChatRequest(BaseModel):
    player_input: str
    target_npc_id: str
    session_id: str

    @field_validator("player_input")
    @classmethod
    def _non_blank(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("player_input 不能为空")
        return v


def _sse(payload: Dict[str, Any]) -> str:
    return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"


@app.post("/api/chat")
async def api_chat(req: ChatRequest) -> StreamingResponse:
    npc = NPC_BY_ID.get(req.target_npc_id)
    if npc is None:
        logger.warning("收到未知 NPC id 的对话请求: %s", req.target_npc_id)
        raise HTTPException(status_code=404, detail="未找到目标 NPC")
    session = await _get_session(req.session_id)

    async def event_stream() -> AsyncIterator[str]:
        judge_task: Optional[asyncio.Task] = None
        try:
            # 后台裁判与前台流式回复并行：先启动裁判任务，再逐字推送台词
            if npc is not None:
                state = session.npc_states.get(npc["npc_id"]) or _initial_npc_state(npc)
                judge_task = asyncio.create_task(
                    _safe_judge(npc, session, req.player_input, state)
                )

            full_text = ""
            got_text = False
            if npc is not None:
                state_for_actor = (
                    session.npc_states.get(npc["npc_id"]) or _initial_npc_state(npc)
                )
                try:
                    async for ch in _actor_stream(npc, session, req.player_input, state_for_actor):
                        got_text = True
                        full_text += ch
                        yield _sse({"type": "text_chunk", "content": ch})
                except Exception as exc:
                    logger.warning("前台演戏模型调用失败，使用兜底回复: %s", exc)
            if not got_text:
                for ch in _fallback_reply(npc, req.player_input):
                    full_text += ch
                    yield _sse({"type": "text_chunk", "content": ch})

            # 流结束：合并裁判结果为最后一个 meta_update 包
            meta: Dict[str, Any] = {
                "npc_state": {
                    "npc_id": req.target_npc_id,
                    "trust_score": 50,
                    "suspicion_score": 50,
                    "mood_expression": "neutral",
                },
                "new_clue": None,
                "director_event": "",
            }
            if npc is not None:
                raw: Dict[str, Any] = {}
                if judge_task is not None:
                    try:
                        raw = await judge_task
                    except Exception as exc:
                        logger.warning("裁判任务异常，维持原状态: %s", exc)
                async with session.lock:
                    meta = _apply_judge_result(session, npc, raw, req.target_npc_id)
                    session.history.append(
                        {
                            "player": req.player_input,
                            "npc_id": req.target_npc_id,
                            "npc_name": npc.get("name", "对方"),
                            "npc_reply": full_text,
                        }
                    )
            else:
                async with session.lock:
                    session.history.append(
                        {
                            "player": req.player_input,
                            "npc_id": req.target_npc_id,
                            "npc_name": "对方",
                            "npc_reply": full_text,
                        }
                    )
            # 每轮对话结束落库；失败只记日志，不中断游戏
            async with session.lock:
                snapshot = session.to_dict()
            try:
                db.save_session(req.session_id, snapshot)
            except Exception as exc:
                logger.warning("存档失败（%s）: %s", req.session_id, exc)
            yield _sse({"type": "meta_update", **meta})
        finally:
            if judge_task is not None and not judge_task.done():
                judge_task.cancel()

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/api/init")
async def api_init(session_id: str = "") -> Dict[str, Any]:
    """返回世界观与所有 NPC 状态；不泄漏 core_secret 与任何时间线。

    携带 session_id 时返回该存档的当前状态（信任/戒备/情绪）与已解锁线索，
    用于玩家再次进入时续档；不带时返回剧本初始状态。
    """
    session = None
    if session_id:
        session = await _get_session(session_id)
    npcs: List[Dict[str, Any]] = []
    for n in NPC_LIST:
        base = _initial_npc_state(n)
        if session is not None:
            base = session.npc_states.get(n.get("npc_id"), base)
        npcs.append(
            {
                "npc_id": n.get("npc_id", ""),
                "name": n.get("name", ""),
                "role": n.get("role", ""),
                "personality": n.get("personality", ""),
                "trust_score": base.get("trust_score"),
                "suspicion_score": base.get("suspicion_score"),
                "mood_expression": base.get("mood_expression"),
            }
        )
    unlocked: List[Dict[str, Any]] = []
    if session is not None:
        async with session.lock:
            for cid in session.unlocked_clues:
                clue = CLUE_BY_ID.get(cid)
                if clue:
                    unlocked.append(
                        {"id": cid, "title": clue.get("title", ""), "description": clue.get("description", "")}
                    )
    result: Dict[str, Any] = {"world": WORLD, "npcs": npcs}
    if session_id:
        result["unlocked_clues"] = unlocked
    return result


@app.get("/api/health")
async def api_health() -> Dict[str, Any]:
    """只读诊断端点：存档后端、模型配置就绪情况、剧本加载状态。

    不返回任何密钥；用于创空间等云部署上快速定位「存档不生效／模型走兜底」问题。
    """
    storage: Dict[str, Any] = {
        "backend": db.backend_name(),
        "cloud_configured": bool(os.getenv("TURSO_DATABASE_URL") and os.getenv("TURSO_AUTH_TOKEN")),
        "ok": True,
        "error": None,
    }
    try:
        db.ping()
        storage["backend"] = db.backend_name()
    except Exception as exc:
        storage["ok"] = False
        storage["error"] = str(exc)[:200]
    return {
        "status": "ok",
        "storage": storage,
        "models": {
            "actor": {
                "model": QWEN_MODEL,
                "base_url": QWEN_BASE_URL,
                "key_ready": bool(QWEN_API_KEY),
                "sdk_available": OPENAI_AVAILABLE,
            },
            "judge": {
                "model": DEEPSEEK_MODEL,
                "base_url": DEEPSEEK_BASE_URL,
                "key_ready": bool(DEEPSEEK_API_KEY),
                "sdk_available": OPENAI_AVAILABLE,
            },
        },
        "script": {
            "title": WORLD.get("title", ""),
            "npc_count": len(NPC_LIST),
            "clue_count": len(CLUE_LIST),
        },
    }


@app.get("/api/saves")
async def api_saves(ids: str = "") -> Dict[str, Any]:
    """返回指定存档的概要（线索数与更新时间）；ids 为逗号分隔的 session_id 列表。"""
    try:
        saves = db.list_saves([i.strip() for i in ids.split(",")])
    except Exception as exc:
        logger.warning("读取存档概要失败: %s", exc)
        saves = []
    return {"saves": saves}


@app.get("/api/clues")
async def api_clues(session_id: str = "") -> Dict[str, Any]:
    """返回该会话已解锁线索（按剧本线索顺序）。"""
    if not session_id:
        return {"clues": []}
    session = SESSIONS.get(session_id)
    if session is None:
        return {"clues": []}
    async with session.lock:
        unlocked = list(session.unlocked_clues)
    clues: List[Dict[str, str]] = []
    for cid in unlocked:
        catalog = CLUE_BY_ID.get(cid)
        if catalog:
            clues.append(
                {
                    "id": str(catalog.get("id", cid)),
                    "title": str(catalog.get("title", "")),
                    "description": str(catalog.get("description", "")),
                }
            )
    return {"clues": clues}


# ---------------------------------------------------------------------------
# 四人实体本联机模块（挂载在静态目录之前，不破坏既有单人接口）
# ---------------------------------------------------------------------------
try:
    from . import agent_brain as _tt_brain  # noqa: E402
    from .tabletop_engine import TabletopManager as _TabletopManager  # noqa: E402
    from .tabletop_ws import create_tabletop_router as _create_tt_router  # noqa: E402
except ImportError:
    import agent_brain as _tt_brain  # noqa: E402
    from tabletop_engine import TabletopManager as _TabletopManager  # noqa: E402
    from tabletop_ws import create_tabletop_router as _create_tt_router  # noqa: E402

_tabletop_llm = _tt_brain.LLMProvider(
    get_qwen_client=_get_qwen_client,
    get_deepseek_client=_get_deepseek_client,
    qwen_model=QWEN_MODEL,
    deepseek_model=DEEPSEEK_MODEL,
    timeout=MODEL_TIMEOUT,
)
TABLETOP_MANAGER = _TabletopManager(llm_provider=_tabletop_llm)
app.include_router(_create_tt_router(TABLETOP_MANAGER))


# ---------------------------------------------------------------------------
# 静态托管：挂载 ../frontend（存在时），单端口同时服务前端页面与 API
# ---------------------------------------------------------------------------
if FRONTEND_DIR.is_dir():
    app.mount("/", StaticFiles(directory=str(FRONTEND_DIR), html=True), name="frontend")
    logger.info("已挂载前端静态目录: %s", FRONTEND_DIR)
else:
    logger.warning("前端目录不存在，跳过静态挂载: %s", FRONTEND_DIR)


if __name__ == "__main__":  # pragma: no cover
    import uvicorn

    uvicorn.run(
        app,
        host=os.getenv("HOST", "0.0.0.0"),
        port=_env_int("PORT", 8000),
    )
