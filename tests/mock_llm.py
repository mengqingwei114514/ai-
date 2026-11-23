# -*- coding: utf-8 -*-
"""极简本地 mock OpenAI 兼容端点（流式 + 非流式），用于验证真实双模型代码路径。

- 流式（模型名含 qwen）：SSE 逐字返回台词；支持 ##STREAMFAIL（500）、##SLOW（慢速）。
- 非流式（模型名含 deepseek）：按玩家输入中的 ## 标记返回预设裁判 JSON，用于验证
  分数钳制（150/-20）、坏 JSON 降级、线索解锁/非法线索拒绝、非字符串 mood 回退、
  response_format=json_object 不支持时的重试路径。
- 记录所有请求（model/stream/response_format/messages），供测试断言 prompt 注入与泄密情况。
- 既可独立进程运行（python mock_llm.py --port 9876），也可在测试进程内以线程方式启动。
"""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

QWEN_REPLY = "侦探先生，恕我直言，这件事恐怕不是三言两语能说清的。"
RECALL_OK = "侦探先生，您之前提过，您见过一本三百页流水的账本。"
RECALL_MISS = "抱歉，我记不起您说过什么账本。"

JUDGE_RESPONSES = {
    "##CLAMP": '{"trust_score": 150, "suspicion_score": -20, "mood_expression": "狂怒", "new_clue": null, "director_event": ""}',
    "##BADJSON": "抱歉，作为导演模型我无法输出 JSON。",
    "##BADNUM": '{"trust_score": "abc", "suspicion_score": 99.4, "mood_expression": null, "new_clue": null, "director_event": ""}',
    "##CLUE001": '{"trust_score": 65, "suspicion_score": 25, "mood_expression": "动摇", "new_clue": {"id": "clue_001"}, "director_event": "管家指节发白。"}',
    "##CLUE999": '{"trust_score": 60, "suspicion_score": 30, "mood_expression": "平静", "new_clue": {"id": "clue_999"}, "director_event": ""}',
    "##CLUE005": '{"trust_score": 50, "suspicion_score": 40, "mood_expression": "平静", "new_clue": {"id": "clue_005"}, "director_event": ""}',
    "##MOOD123": '{"trust_score": 55, "suspicion_score": 35, "mood_expression": 123, "new_clue": null, "director_event": 456}',
    "##JSONMODE400": '{"trust_score": 45, "suspicion_score": 45, "mood_expression": "平静", "new_clue": null, "director_event": ""}',
    "##FENCED": '```json\n{"trust_score": 70, "suspicion_score": 10, "mood_expression": "平静", "new_clue": null, "director_event": ""}\n```',
    "##STREAMFAIL": "IGNORED",
    "##SLOW": "IGNORED",
    "##RECALL": "IGNORED",
}
DEFAULT_JUDGE = '{"trust_score": 80, "suspicion_score": 15, "mood_expression": "平静", "new_clue": null, "director_event": ""}'

MARKERS = sorted(JUDGE_RESPONSES.keys(), key=len, reverse=True)


class MockState:
    def __init__(self):
        self.lock = threading.Lock()
        self.requests: list = []

    def add(self, req):
        with self.lock:
            self.requests.append(req)

    def snapshot(self):
        with self.lock:
            return list(self.requests)

    def clear(self):
        with self.lock:
            self.requests.clear()


def find_marker(messages):
    """只识别『当前玩家输入』中的标记。

    后端 prompt 会在同一 user 消息里注入历史对话（actor: 『侦探此刻对你说：』之后；
    judge: 『玩家本轮发言：』之后），历史中可能残留旧轮次的 ## 标记，不能参与判定。
    """
    blob = ""
    for m in messages or []:
        if m.get("role") != "user":
            continue
        c = str(m.get("content", ""))
        idx = -1
        for sep in ("侦探此刻对你说：", "玩家本轮发言："):
            j = c.rfind(sep)
            if j >= 0:
                idx = j + len(sep)
                break
        blob = (c[idx:] if idx >= 0 else c) + "\n" + blob
    for mk in MARKERS:
        if mk in blob:
            return mk
    return None


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_state: MockState = None  # 由 MockLLMServer 注入

    def log_message(self, fmt, *args):  # 静默
        pass

    def _read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        try:
            return json.loads(self.rfile.read(length))
        except Exception:
            return {}

    def _send_json(self, obj, status=200):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)

    def _send_error(self, status, msg):
        self._send_json({"error": {"message": msg, "type": "mock_error"}}, status=status)

    def do_POST(self):
        if self.path.rstrip("/") != "/v1/chat/completions":
            self._send_error(404, "unknown path: " + self.path)
            return
        body = self._read_body()
        model = str(body.get("model", ""))
        messages = body.get("messages") or []
        marker = find_marker(messages)
        stream = bool(body.get("stream"))
        if self.server_state is not None:
            self.server_state.add({
                "model": model,
                "stream": stream,
                "response_format": body.get("response_format"),
                "messages": messages,
            })
        if "qwen" in model.lower():
            self._handle_qwen(marker, messages)
        elif "deepseek" in model.lower():
            self._handle_deepseek(marker, body)
        else:
            self._send_error(400, "unknown model: " + model)

    def _handle_deepseek(self, marker, body):
        if marker == "##JSONMODE400" and body.get("response_format"):
            # 第一次（response_format=json_object）返回 400，逼后端走无 JSON 模式重试
            self._send_error(400, "response_format not supported")
            return
        content = JUDGE_RESPONSES.get(marker, DEFAULT_JUDGE)
        if marker in ("##STREAMFAIL", "##SLOW", "##RECALL"):
            content = DEFAULT_JUDGE
        self._send_json({
            "id": "chatcmpl-mock-judge",
            "object": "chat.completion",
            "created": 1700000000,
            "model": "deepseek-v4-pro",
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
        })

    def _handle_qwen(self, marker, messages):
        if marker == "##STREAMFAIL":
            self._send_error(500, "mock stream failure")
            return
        if marker == "##RECALL":
            blob = json.dumps(messages, ensure_ascii=False)
            text = RECALL_OK if "三百页流水" in blob else RECALL_MISS
        else:
            text = QWEN_REPLY
        slow = marker == "##SLOW"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

        def chunk(delta_content, finish=None):
            obj = {
                "id": "chatcmpl-mock-actor",
                "object": "chat.completion.chunk",
                "created": 1700000000,
                "model": "qwen4-max",
                "choices": [{
                    "index": 0,
                    "delta": {"content": delta_content} if delta_content else {},
                    "finish_reason": finish,
                }],
            }
            return "data: " + json.dumps(obj, ensure_ascii=False) + "\n\n"

        try:
            for ch in text:
                self.wfile.write(chunk(ch).encode("utf-8"))
                self.wfile.flush()
                if slow:
                    time.sleep(0.1)
            self.wfile.write(chunk("", "stop").encode("utf-8"))
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass


class MockLLMServer:
    def __init__(self, host="127.0.0.1", port=9876):
        self.state = MockState()
        self.httpd = ThreadingHTTPServer((host, port), Handler)
        Handler.server_state = self.state
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


if __name__ == "__main__":
    import argparse
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, default=9876)
    args = p.parse_args()
    srv = MockLLMServer(port=args.port)
    srv.start()
    print(f"mock OpenAI-compatible server listening on 127.0.0.1:{args.port}")
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        srv.stop()
