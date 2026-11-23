"""云端部署启动入口。

用法:
    python app.py

- 监听 0.0.0.0，端口取环境变量 PORT（默认 8000，可用 HOST 覆盖监听地址）。
- 单端口同时提供前端页面（frontend/）与 /api/* 接口，无需 CORS 配置。
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from backend.main import app  # noqa: E402

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host=os.getenv("HOST", "0.0.0.0"),
        port=int(os.getenv("PORT", "8000")),
    )
