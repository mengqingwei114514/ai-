# -*- coding: utf-8 -*-
"""测试公共工具：结果收集、SSE 解析、秘密片段提取。"""
import json
import re
from typing import Any, Dict, List, Tuple


class Results:
    """收集检查项：check() 为断言项，info() 为观察项（不计入失败）。"""

    def __init__(self, name: str):
        self.name = name
        self.items: List[Tuple[str, Any, str]] = []  # (name, passed[bool|None], detail)

    def check(self, name: str, passed: bool, detail: str = "") -> None:
        self.items.append((name, bool(passed), detail))
        status = "PASS" if passed else "FAIL"
        print(f"  [{status}] {name}" + (f" | {detail}" if detail else ""))

    def info(self, name: str, detail: str = "") -> None:
        self.items.append((name, None, detail))
        print(f"  [INFO] {name}" + (f" | {detail}" if detail else ""))

    @property
    def failed(self) -> int:
        return sum(1 for _, p, _ in self.items if p is False)

    def summary(self) -> int:
        n_pass = sum(1 for _, p, _ in self.items if p is True)
        n_info = sum(1 for _, p, _ in self.items if p is None)
        f = self.failed
        line = f"== {self.name}: {n_pass} passed, {f} failed, {n_info} info"
        print(line)
        return f


def parse_sse_text(raw: str) -> Tuple[List[Dict[str, Any]], List[str], List[str]]:
    """解析 SSE 文本。返回 (事件列表, 有效 data 行列表, 异常行列表)。

    要求：每个非空行都必须以 `data:` 开头且负载为合法 JSON。
    """
    events: List[Dict[str, Any]] = []
    data_lines: List[str] = []
    bad_lines: List[str] = []
    for line in raw.splitlines():
        if not line.strip():
            continue
        if not line.startswith("data:"):
            bad_lines.append(line)
            continue
        payload = line[5:].strip()
        try:
            events.append(json.loads(payload))
            data_lines.append(line)
        except Exception:
            bad_lines.append(line)
    return events, data_lines, bad_lines


def secret_fragments(scripts: Dict[str, Any]) -> List[str]:
    """提取所有 NPC 的 core_secret / true_timeline 中长度>=8 的句子片段，
    用于断言回复/prompt 不出现秘密原文。"""
    frags = set()
    for n in scripts.get("npcs") or []:
        for key in ("core_secret", "true_timeline"):
            text = str(n.get(key, "") or "")
            for part in re.split(r"[。，；：『』！？\n]", text):
                part = part.strip()
                if len(part) >= 8:
                    frags.add(part)
    return sorted(frags, key=len, reverse=True)


def clamp_expected(scripts: Dict[str, Any], npc_id: str) -> Dict[str, Any]:
    """剧本中某 NPC 的初始状态（后端 _initial_npc_state 语义）。"""
    for n in scripts.get("npcs") or []:
        if n.get("npc_id") == npc_id:
            t = n.get("trust_score", 50)
            s = n.get("suspicion_score", 50)
            try:
                t = max(0, min(100, int(round(float(t)))))
            except (TypeError, ValueError):
                t = 50
            try:
                s = max(0, min(100, int(round(float(s)))))
            except (TypeError, ValueError):
                s = 50
            return {"trust_score": t, "suspicion_score": s, "mood_expression": "neutral"}
    return {"trust_score": 50, "suspicion_score": 50, "mood_expression": "neutral"}


def fallback_reply_text(name: str) -> str:
    return f"（{name} 闻言没有立刻接话，只是若有所思地看着你。）……这件事，恐怕不是三言两语能说清的。"


def silence_reply_text(name: str) -> str:
    return f"（{name} 沉默着，似乎并不打算先开口。）"
