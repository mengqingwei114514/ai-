# -*- coding: utf-8 -*-
"""联调测试编排器（只创建/修改 tests/ 目录内容，只读 backend/ 与 frontend/）。

流程：
1. 确保 tests/.venv 存在并安装依赖（backend/requirements.txt + httpx）；
2. Phase A：以无密钥环境启动后端 A（端口 8765），运行 SSE 稳定性、杠精对抗、单端口连通性测试；
3. Phase B：启动本地 mock OpenAI 端点（9876），以 mock 环境变量启动后端 B（端口 8766），
   运行真实双模型代码路径测试；
4. 校验业务文件（main.py/scripts_data.json/index.html）哈希未被改动；
5. 输出总汇并以失败项数量作为退出码。
"""
import hashlib
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TESTS = ROOT / "tests"
BACKEND = ROOT / "backend"
VENV = TESTS / ".venv"
VENV_PY = VENV / "Scripts" / "python.exe"
LOGS = TESTS / "logs"
PORT_A = 8765
PORT_B = 8766
MOCK_PORT = 9876

WATCHED = [
    BACKEND / "main.py",
    BACKEND / "scripts_data.json",
    ROOT / "frontend" / "index.html",
]


def sha256(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def ensure_venv() -> None:
    if not VENV_PY.exists():
        print(f"[setup] 创建 venv: {VENV}")
        subprocess.run([sys.executable, "-m", "venv", str(VENV)], check=True)
    print("[setup] 安装/校验依赖: backend/requirements.txt + httpx")
    subprocess.run(
        [str(VENV_PY), "-m", "pip", "install", "--quiet", "--disable-pip-version-check",
         "--timeout", "120", "--retries", "5",
         "-r", str(BACKEND / "requirements.txt"), "httpx"],
        check=True,
    )


def bootstrap() -> None:
    ensure_venv()
    if Path(sys.executable).resolve() != VENV_PY.resolve():
        print(f"[setup] 当前解释器不是 venv Python，重新以 {VENV_PY} 执行")
        code = subprocess.call([str(VENV_PY), str(Path(__file__).resolve())])
        sys.exit(code)


def wait_ready(base: str, timeout: float = 45.0) -> bool:
    import httpx
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            r = httpx.get(base + "/api/init", timeout=5, trust_env=False)
            if r.status_code == 200:
                return True
        except Exception:
            pass
        time.sleep(0.5)
    return False


# 后端识别的全部模型配置源（见 backend/main.py 环境变量解析），
# 无密钥阶段必须全部清除并置空，避免 backend/.env 经 dotenv 重新注入
_NO_KEY_VARS = (
    "DASHSCOPE_API_KEY", "QWEN_API_KEY", "QWEN_BASE_URL", "QWEN_MODEL",
    "DEEPSEEK_API_KEY", "DEEPSEEK_BASE_URL", "DEEPSEEK_MODEL",
    "OPENAI_API_KEY", "OPENAI_BASE_URL", "MODEL_NAME",
    "MODELSCOPE_API_TOKEN", "MODELSCOPE_API_KEY", "MODELSCOPE_SDK_TOKEN",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy",
)


def start_backend(port: int, extra_env: dict, logfile: Path) -> subprocess.Popen:
    env = dict(os.environ)
    for k in _NO_KEY_VARS:
        env.pop(k, None)
    env["NO_PROXY"] = "*"
    env["no_proxy"] = "*"
    env.update(extra_env)
    env.setdefault("MODEL_TIMEOUT", "10")
    # 每个阶段独立且全新的存档库：固定 session_id（如 seq-1）会续档，
    # 上一轮残留的已解锁线索会污染「首次解锁」「裁判候选池」等断言。
    env.pop("GAME_DB_PATH", None)
    if "GAME_DB_PATH" in extra_env:
        env["GAME_DB_PATH"] = extra_env["GAME_DB_PATH"]  # 显式指定则尊重外部库，不清理
    else:
        db_path = LOGS / f"game_{port}.db"
        for suffix in ("", "-wal", "-shm", "-journal"):
            stale = Path(str(db_path) + suffix)
            if stale.exists():
                stale.unlink()
        env["GAME_DB_PATH"] = str(db_path)
    fh = open(logfile, "wb")
    proc = subprocess.Popen(
        [str(VENV_PY), "-m", "uvicorn", "main:app",
         "--host", "127.0.0.1", "--port", str(port), "--log-level", "info"],
        cwd=str(BACKEND), env=env, stdout=fh, stderr=subprocess.STDOUT,
    )
    return proc, fh


def stop_backend(proc: subprocess.Popen, fh) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
    fh.close()


def main() -> int:
    # Windows 控制台编码修复（GBK 无法输出日志中的替换字符）
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    # 本机存在 HTTP_PROXY（含 IPv6 的 NO_PROXY 会让 httpx 解析出错），测试全程直连
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        os.environ.pop(k, None)
    os.environ["NO_PROXY"] = "*"
    os.environ["no_proxy"] = "*"

    hashes_before = {str(p): sha256(p) for p in WATCHED}
    LOGS.mkdir(parents=True, exist_ok=True)
    bootstrap()

    sys.path.insert(0, str(TESTS))
    import testlib  # noqa: F401
    import sse_tests
    import adversarial_tests
    import static_tests
    import persistence_tests
    import turso_http_tests
    import tabletop_tests

    total_fail = 0

    # ---------------- Phase A：无密钥兜底路径 ----------------
    print(f"\n================ Phase A：无密钥兜底路径（端口 {PORT_A}） ================")
    proc_a, fh_a = start_backend(PORT_A, {
        "QWEN_API_KEY": "", "DEEPSEEK_API_KEY": "",
        "OPENAI_API_KEY": "", "OPENAI_BASE_URL": "", "MODEL_NAME": "",
        "MODELSCOPE_API_TOKEN": "", "MODELSCOPE_API_KEY": "", "MODELSCOPE_SDK_TOKEN": "",
    }, LOGS / "backend_a.log")
    base_a = f"http://127.0.0.1:{PORT_A}"
    try:
        if not wait_ready(base_a):
            print("[FATAL] Phase A 后端未就绪，日志：")
            print((LOGS / "backend_a.log").read_text(encoding="utf-8", errors="replace")[-2000:])
            total_fail += 1
        else:
            print(f"[info] 后端 A 就绪: {base_a}（无模型密钥，走兜底路径）")
            total_fail += sse_tests.run(base_a, proc_a, LOGS / "backend_a.log")
            total_fail += adversarial_tests.run(base_a)
            total_fail += static_tests.run(
                base_a,
                start_cmd=f"cd backend && {VENV_PY} -m uvicorn main:app --host 0.0.0.0 --port {PORT_A}（魔搭创空间部署用 PORT 环境变量 + python main.py）",
            )
            total_fail += persistence_tests.run(base_a)
            total_fail += turso_http_tests.run(base_a, LOGS)
            total_fail += tabletop_tests.run(base_a, expect_mock=False)
    finally:
        stop_backend(proc_a, fh_a)
    print("[info] Phase A 后端日志片段：")
    log_a = (LOGS / "backend_a.log").read_text(encoding="utf-8", errors="replace")
    for ln in log_a.splitlines()[:6]:
        print("   ", ln)

    # ---------------- Phase B：本地 mock 双模型路径 ----------------
    print(f"\n================ Phase B：本地 mock 双模型路径（端口 {PORT_B}） ================")
    import mock_llm
    mock = mock_llm.MockLLMServer(port=MOCK_PORT).start()
    print(f"[info] mock OpenAI 兼容端点: http://127.0.0.1:{MOCK_PORT}/v1")
    proc_b, fh_b = start_backend(PORT_B, {
        "QWEN_BASE_URL": f"http://127.0.0.1:{MOCK_PORT}/v1",
        "QWEN_API_KEY": "mock-qwen-key",
        "QWEN_MODEL": "qwen4-max",
        "DEEPSEEK_BASE_URL": f"http://127.0.0.1:{MOCK_PORT}/v1",
        "DEEPSEEK_API_KEY": "mock-deepseek-key",
        "DEEPSEEK_MODEL": "deepseek-v4-pro",
    }, LOGS / "backend_b.log")
    base_b = f"http://127.0.0.1:{PORT_B}"
    try:
        if not wait_ready(base_b):
            print("[FATAL] Phase B 后端未就绪，日志：")
            print((LOGS / "backend_b.log").read_text(encoding="utf-8", errors="replace")[-2000:])
            total_fail += 1
        else:
            print(f"[info] 后端 B 就绪: {base_b}（双模型指向本地 mock）")
            import mock_path_tests
            total_fail += mock_path_tests.run(base_b, mock)
            total_fail += persistence_tests.run(
                base_b, expect_judge=True, db_path=str(LOGS / f"game_{PORT_B}.db")
            )
            total_fail += tabletop_tests.run(base_b, expect_mock=True, mock=mock)
    finally:
        stop_backend(proc_b, fh_b)
        mock.stop()

    # ---------------- 业务文件完整性守卫 ----------------
    hashes_after = {str(p): sha256(p) for p in WATCHED}
    changed = [k for k in hashes_before if hashes_before[k] != hashes_after[k]]
    if changed:
        print("[guard] 业务文件被改动！", changed)
        total_fail += 1
    else:
        print("[guard] backend/main.py、backend/scripts_data.json、frontend/index.html 哈希未变（测试未触碰业务代码）")

    print("\n================ 总汇 ================")
    print(f"失败检查项总数: {total_fail}")
    print("总体结论:", "存在失败项（详见上方 FAIL）" if total_fail else "全部断言通过")
    return 1 if total_fail else 0


if __name__ == "__main__":
    sys.exit(main())
