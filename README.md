---
# 以下为 ModelScope 创空间卡片信息（发布到魔搭时生效）
domain: #领域：cv/nlp/audio/multi-modal/AutoML
# - cv
tags: #自定义标签
- nlp
- chatbot
- game
- llm
datasets: #关联数据集
  evaluation:
  test:
  train:
models: #关联模型
- Qwen/Qwen3.5-35B-A3B
- deepseek-ai/DeepSeek-V4.1-Flash-1017
license: Apache License 2.0
sdk: docker #创空间按根目录 Dockerfile 构建
app_port: 7860 #容器服务端口（创空间固定 7860）
---

# 雾隐庄园 · 失控的NPC

AI 驱动的悬疑剧本杀网页游戏。玩家扮演被困雾中的侦探，盘问三位各怀秘密的庄园人物，通过对话提升信任、压低戒备，逐步解锁线索，在雾散之前找出真凶。

> 在线体验：https://www.modelscope.cn/studios/Daphne111/mystery-manor-rpg-mystery-manor-rpg-123

## 玩法特色

- **三位 NPC，三种秘密**：老管家约翰、女仆莉莉、侄子文森特，各有完整的人设、长期记忆与"真实/谎言时间线"——他们的证词滴水不漏，破绽只在追问中显现。
- **信任 / 戒备动态变化**：每个问题都会影响 NPC 对你的态度，信任足够才会松口，逼得太紧反而缄默。
- **7 条线索逐步解锁**：侦探笔记本实时记录，每一条都指向作案时间线上的关键一环。
- **电影感视觉呈现**：1930 年代欧式庄园写实风格素材（`frontend/assets/`）——NPC 肖像立绘、庄园与场景图、线索/证物卡插画，贴近实体剧本杀的卡牌体验；联机模式的地点卡与证物卡同样配图。
- **双模型架构**：Qwen 系模型负责 NPC 演戏（流式输出），DeepSeek 系模型担任幕后裁判（结构化 JSON 评估心理状态），分工清晰。
- **无密钥也能玩**：未配置任何模型密钥时自动降级为内置兜底台词，游戏完整可玩。
- **剧本数据驱动**：世界观、人设、时间线、线索全部定义在 `backend/scripts_data.json` 中，换一个 JSON 就能换一部新剧本。

## 快速开始

```bash
pip install -r backend/requirements.txt
python app.py
# 浏览器打开 http://127.0.0.1:7860（端口由环境变量 PORT 控制，默认 7860）
```

不配置任何环境变量即可游玩（兜底模式）。要接入真实大模型，见下文。

## 配置模型（可选）

复制模板并填写密钥：

```bash
cp backend/.env.example backend/.env   # .env 已被 .gitignore 排除，不会入库
```

| 变量 | 作用 |
| --- | --- |
| `QWEN_API_KEY` / `QWEN_BASE_URL` / `QWEN_MODEL` | 演戏模型（NPC 对话，需流式输出） |
| `DEEPSEEK_API_KEY` / `DEEPSEEK_BASE_URL` / `DEEPSEEK_MODEL` | 裁判模型（心理状态打分，需支持 JSON 输出） |
| `OPENAI_API_KEY` / `OPENAI_BASE_URL` / `MODEL_NAME` | 通用配置（ModelScope 创空间会自动注入后两者） |
| `MODELSCOPE_API_TOKEN` / `MODELSCOPE_API_KEY` / `MODELSCOPE_SDK_TOKEN` | 令牌备选变量名，优先级低于 `OPENAI_API_KEY` |
| `PORT` / `HOST` | 启动端口与监听地址 |
| `MODEL_TIMEOUT` | 模型调用超时秒数（默认 60） |
| `GAME_DB_PATH` | 本地存档数据库文件路径（默认 `backend/game.db`） |
| `TURSO_DATABASE_URL` / `TURSO_AUTH_TOKEN` | 云存档：两者都配置时自动改用 Turso 云数据库，替代本地 SQLite |
| `TURSO_HTTP_TIMEOUT` | Turso HTTP 回退路径的请求超时秒数（默认 15） |
| `MEMORY_TURNS` | 注入 prompt 的最近对话轮数（默认 10） |

优先级：专用变量（QWEN_* / DEEPSEEK_*）> 通用变量（OPENAI_* / MODEL_NAME）> 内置默认值。两个模型可分别指向不同服务商，也可共用同一 OpenAI 兼容端点。

## 存档系统

每轮对话结束后自动把玩家状态（各 NPC 信任/戒备/情绪、已解锁线索、对话记忆）落库；同一浏览器再次进入自动续档，点右上角「存档」可切换存档或新开一局（每局一行，互不影响）。

存档后端按三级自动选择，任何一级失败都降级而不中断游戏：

1. **Turso 原生驱动**（`libsql-experimental`）：配置 `TURSO_DATABASE_URL` + `TURSO_AUTH_TOKEN` 后优先使用，性能最好；
2. **Turso HTTP API**（`/v2/pipeline`）：驱动缺失或连接失败时自动接管，**只用 Python 标准库，零第三方依赖**。该驱动只发布 x86_64 manylinux / macOS wheel，容器架构或 Python 版本不匹配时装不上——有了这条回退路径，云存档不再依赖它；
3. **本地 SQLite**：云存档完全不可用时兜底，数据在 `backend/game.db`（可用 `GAME_DB_PATH` 改路径，`*.db` 已被 .gitignore 排除）。容器平台上该文件重启即丢失，日志会明确告警。

首次连接自动执行 `CREATE TABLE IF NOT EXISTS`，**无需在 Turso 控制台手工建表**。

- **存档接口**：`GET /api/init?session_id=...` 返回该存档的当前状态与已解锁线索，`GET /api/saves?ids=...` 返回存档概要。
- **部署自检**：`GET /api/health` 返回当前存档后端、云配置是否就绪、两个模型的密钥/SDK 就绪情况与剧本加载数量（不返回任何密钥）。线上排查「存档不生效」「NPC 只说兜底台词」时先看这个端点。

## 运行测试

```bash
python tests/run_all.py
```

首次运行会自动创建 `tests/.venv` 并安装依赖。测试分两阶段：

- **Phase A**：无密钥环境下启动真实后端，验证 SSE 流式稳定性、兜底台词、杠精对抗、单端口连通性、存档持久化与 `/api/health`；
- **Phase B**：启动本地 mock 大模型端点，验证双模型真实代码路径。

另含云存档专项（`tests/turso_http_tests.py`）：用本地 mock Turso `/v2/pipeline` 端点验证「缺驱动自动走 HTTP、首次连接自动建表、读写往返与参数绑定」，以及鉴权失败／端点不可达时降级本地 SQLite 仍可读写的完整链路。

另含业务文件哈希守卫，确保测试不会触碰 `backend/main.py`、`backend/scripts_data.json`、`frontend/index.html`。

## 部署

### ModelScope 创空间（免费推理额度）

平台自动注入 `OPENAI_BASE_URL` 与 `MODEL_NAME` 两个明文变量，令牌需自行添加密文变量 `OPENAI_API_KEY`（魔搭访问令牌，授权"大模型推理"）。免费额度约 2000 次/天；若日志出现 `Model id ... has no provider supported`，说明该模型已轮换下线，把 `MODEL_NAME` 换成列表中的新模型 ID（通常带日期后缀）后重启即可。日志在创空间「设置 → 查看日志」。

### Docker

```bash
docker build -t jubensha .
docker run -p 7860:7860 jubensha
```

## 目录结构

```
.
├── app.py                   # 启动入口：单端口同时提供前端页面与 /api/* 接口
├── backend/
│   ├── main.py              # FastAPI 后端：双模型调度、SSE 流、记忆与信任算法
│   ├── db.py                # 存档持久化：本地 SQLite / Turso 云数据库
│   ├── scripts_data.json    # 剧本数据：世界观 / NPC 人设 / 时间线 / 线索
│   └── requirements.txt     # 生产依赖（版本锁定）
├── frontend/
│   └── index.html           # 暗黑悬疑风单页前端（原生 JS，零构建）
├── tests/                   # 联调测试套件，入口 run_all.py
├── .qoder/agents/           # Qoder 多智能体协作定义（剧本 / 逻辑 / 视觉 / QA）
├── Dockerfile
└── requirements.txt         # 云端构建用依赖清单
```

## 许可

[Apache License 2.0](LICENSE)
