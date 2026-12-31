# 部署与运行说明（DEPLOY.md）

项目：**雾隐庄园 · 失控的NPC** —— AI 驱动的悬疑剧本杀网页游戏（单人探案 RPG + 4 人实体本联机推理）。

- 在线体验（已部署）：<https://www.modelscope.cn/studios/Daphne111/mystery-manor-rpg-mystery-manor-rpg-123>
- 技术栈：FastAPI + 原生 JavaScript（零构建）+ SSE 流式输出 + WebSocket 联机 + SQLite / Turso 存档 + Docker
- 许可：Apache License 2.0

---

## 1. 环境要求

| 项 | 要求 |
| --- | --- |
| Python | 3.12（推荐，与线上 Docker 镜像一致；3.10+ 可运行） |
| 操作系统 | Windows / Linux / macOS 均可 |
| 浏览器 | Chrome / Edge 等现代浏览器（需支持 SSE 与 WebSocket） |
| 大模型密钥 | **可选**。不配置任何密钥也能完整游玩（内置兜底台词）；配置后 NPC 由真实大模型扮演 |
| 数据库 | 无需安装。默认内置 SQLite；云部署可选 Turso（免费额度即可） |

生产依赖（`backend/requirements.txt`，版本已锁定）：
`fastapi==0.165.0`、`uvicorn==0.54.0`、`websockets==17.4`、`openai==3.57.0`、`pydantic==2.14.4`、`python-dotenv==1.2.4`。

## 2. 本地运行（三步启动）

```bash
# ① 安装依赖（建议使用虚拟环境）
pip install -r backend/requirements.txt

# ② 启动服务（单端口同时提供前端页面与 /api/* 接口，无需 CORS）
python app.py

# ③ 浏览器打开
#    http://127.0.0.1:7860
```

- 端口由环境变量 `PORT` 控制（默认 7860），监听地址由 `HOST` 控制（默认 0.0.0.0）。
- 存档默认落在 `backend/game.db`，可用 `GAME_DB_PATH` 改路径。
- 4 人联机模式：页面右上角「🎭 4人实体本」→ 创建房间 → 认领角色 → 开局；空位由 AI 自动补位，1 名真人即可开局。其他玩家通过 `http://<主机IP>:7860/?room=<房间码>` 加入。

### 2.1 接入真实大模型（可选）

```bash
cp backend/.env.example backend/.env   # Windows 可用 copy；.env 不会入库
```

编辑 `backend/.env`，按需填写：

| 变量 | 作用 |
| --- | --- |
| `QWEN_API_KEY` / `QWEN_BASE_URL` / `QWEN_MODEL` | 演戏模型（NPC 对话，需流式输出） |
| `DEEPSEEK_API_KEY` / `DEEPSEEK_BASE_URL` / `DEEPSEEK_MODEL` | 裁判模型（心理状态打分，需支持 JSON 输出） |
| `OPENAI_API_KEY` / `OPENAI_BASE_URL` / `MODEL_NAME` | 通用配置，两个角色可共用同一 OpenAI 兼容端点 |
| `MODEL_TIMEOUT` | 模型调用超时秒数（默认 60） |
| `MEMORY_TURNS` | 注入 prompt 的最近对话轮数（默认 10） |

优先级：专用变量（`QWEN_*` / `DEEPSEEK_*`）> 通用变量（`OPENAI_*` / `MODEL_NAME`）> 内置默认值。
任何 OpenAI 兼容端点均可（DeepSeek、ModelScope 推理 API、通义、本地 Ollama 等）。

> 注意：演戏模型名必须与所配端点实际提供的模型一致，否则该路调用失败、NPC 只说兜底台词。可用 `GET /api/health` 查看两个模型的配置就绪情况。

### 2.2 云存档（可选）

配置 `TURSO_DATABASE_URL` + `TURSO_AUTH_TOKEN` 后，存档自动切换到 Turso 云数据库（SQLite 兼容），容器重启不丢档。存档后端按三级自动选择，任何一级失败都降级而不中断游戏：

1. Turso 原生驱动 `libsql-experimental`（可选安装，仅 x86_64 Linux / macOS 有 wheel）；
2. **Turso HTTP API**（只用 Python 标准库，零第三方依赖，驱动缺失时自动接管）；
3. 本地 SQLite 兜底。

首次连接自动建表，无需手工初始化。`TURSO_HTTP_TIMEOUT` 可调 HTTP 回退超时（默认 15 秒）。

## 3. Docker 部署

```bash
docker build -t jubensha .
docker run -p 7860:7860 jubensha
# 需要真实模型时注入环境变量：
docker run -p 7860:7860 \
  -e OPENAI_API_KEY=<你的密钥> \
  -e OPENAI_BASE_URL=<OpenAI兼容端点> \
  -e MODEL_NAME=<模型ID> \
  jubensha
```

镜像基于 `python:3.12-slim`，已开启 `PYTHONUTF8=1`；`libsql-experimental` 为可选安装，失败不阻断构建（自动走 Turso HTTP 回退）。

## 4. ModelScope 创空间部署（线上实际方式）

1. 在魔搭创建创空间，选择 **Docker（自定义镜像）** 类型；仓库根目录 `README.md` 头部已声明 `sdk: docker`、`app_port: 7860`，平台按根目录 `Dockerfile` 构建。
2. 推送代码到创空间 Git 远端的 **`master`** 分支（平台部署分支；若本地分支名为 main，用 `git push modelscope main:master`）。
3. 在创空间「设置 → 环境变量」添加**密文变量** `OPENAI_API_KEY`（魔搭访问令牌，需授权「大模型推理」）。平台会自动注入明文变量 `OPENAI_BASE_URL` 与 `MODEL_NAME`，无需手工配置。
4. 重启空间，等待构建完成。免费推理额度约 2000 次/天。
5. 如需云存档，另加 `TURSO_DATABASE_URL` / `TURSO_AUTH_TOKEN` 两个变量。

常见问题：

- 日志出现 `Model id ... has no provider supported`：平台模型已轮换下线，把 `MODEL_NAME` 换成模型列表中新的 ID（通常带日期后缀）后重启。
- 日志中的 `POST /invoke 405`、`GET /service/status 404`：平台探活请求，属正常现象，非应用故障。
- 运行日志入口：创空间「设置 → 查看日志」。

## 5. 部署自检与测试

- **健康诊断**：`GET /api/health` 返回当前存档后端（local-sqlite / turso-http / turso-native）、云配置就绪情况、两个模型的密钥/SDK 状态、剧本加载数量（不返回任何密钥）。线上排查「存档不生效」「NPC 只说兜底台词」先看它。
- **存档接口**：`GET /api/init?session_id=...` 续档；`GET /api/saves?ids=...` 存档概要。
- **联调测试**：`python tests/run_all.py`（首次自动创建 `tests/.venv`）。Phase A 无密钥验证 SSE / 兜底 / 存档 / health；Phase B 用本地 mock 模型验证双模型真实路径；另含 Turso HTTP 回退专项与 4 人联机模式测试。

## 6. 目录结构

```
.
├── app.py                        # 启动入口：单端口提供前端与 API
├── backend/
│   ├── main.py                   # FastAPI：双模型调度、SSE、信任算法
│   ├── db.py                     # 存档：SQLite / Turso 三级后端
│   ├── agent_brain.py            # 联机模式 AI 独立推理大脑
│   ├── tabletop_engine.py        # 4 人实体本回合引擎
│   ├── tabletop_ws.py            # 联机 WebSocket 通道
│   ├── scripts_data.json         # 单人剧本数据
│   ├── scripts_tabletop_manor.json  # 4 人实体本剧本数据
│   └── requirements.txt          # 生产依赖（版本锁定）
├── frontend/
│   ├── index.html                # 单人探案界面（原生 JS，零构建）
│   ├── tabletop.js / tabletop.css   # 4 人联机模式界面
├── tests/                        # 联调测试套件，入口 run_all.py
├── Dockerfile                    # 云端构建
└── requirements.txt              # 云端构建依赖清单
```