# 鱼跃云门智慧渔业养殖管理系统（后端）

基于 **IoT + AI Agent + RAG** 的智慧渔业后端：接收水质数据并清洗入库，指标异常时由 LLM Agent 自主决策下发设备控制指令，异常持续超过 1 小时自动升级人工；养殖问答基于本地知识库混合检索，支持 SSE 流式输出与会话持久化。另提供 `eval/` 离线检索评测。

前端仓库：https://github.com/Edgar-0919/Fishery-ui

## 核心功能

| 模块 | 说明 |
|------|------|
| 数据接入 | OneNET URL 验证 + 数据推送回调，7 项指标（温度、pH、溶解氧、氨氮、亚硝酸盐、浊度、水位） |
| 数据清洗 | 范围校验 + 波动率检测（突变 >50% 告警但不丢弃）+ 滑动窗口均值填充 |
| 三层防御 | 紧急规则（绕过 LLM 直接执行）→ Agent 决策（LLM 智能分析）→ 安全规则（执行前拦截） |
| Agent 决策 | ReAct 循环调用只读工具，经 `propose_action` 提议、Guard 校验后统一执行 |
| 规则引擎 | 5 条紧急规则 + 6 条安全规则 + 3 条效果跟踪规则 |
| 设备控制 | 增氧机 / 水泵 / 投饵机开关，冷却期保护（5 分钟），人工指令同样过安全规则 |
| 效果跟踪 | 执行后 15 分钟检查指标改善，未达标自动升级人工 |
| 告警追踪 | 每 30 秒扫描，超 60 分钟升级工单；连续 3 个采样点正常后自动关闭 |
| 知识库问答 | 10 篇养殖文档的向量 + BM25 混合检索（RRF 融合），回答附来源与相似度 |
| 会话管理 | `chat_sessions` / `chat_messages` 持久化多轮对话，按登录用户隔离 |
| 数据模拟器 | asyncio + aiohttp，正弦波模拟水质日变化，支持 6 种异常注入 |
| 检索评测 | 42 条分层评测集 + 三路消融脚本，量化混合检索收益 |

## 系统架构

```mermaid
flowchart LR
    FE["前端 (Vue 3)"]
    subgraph BE["后端 (FastAPI)"]
        API["接口层<br/>OneNET / 传感器 / Agent / 设备"]
        SVC["服务层<br/>DataProcessor / AgentPipeline<br/>AlertTracker / Executor"]
        RAG["RAG<br/>ChromaDB + BM25"]
    end
    DB[("MySQL 8.0")]
    FE -->|"REST / SSE"| API --> SVC
    SVC --> DB
    SVC -->|"混合检索"| RAG
```

核心链路：`传感器数据 → 清洗入库 → 阈值检测 → 紧急规则 / Agent 决策 → 安全校验 → 指令执行 → 效果跟踪 → 未达标升级人工`。

## 技术栈

| 分类 | 技术 |
|------|------|
| 框架 / 语言 | FastAPI + Python 3.12+（异步） |
| 数据库 | MySQL 8.0（业务表 + 时序表 + 会话表），`%s` 参数化查询 |
| 鉴权 | PyJWT (HS256) Bearer Token，密码 pbkdf2_sha256 哈希 |
| LLM | 智谱 GLM-4.5，OpenAI 兼容接口，原生 openai SDK |
| 向量检索 | ChromaDB + bge-small-zh-v1.5（本地持久化，Cosine 距离） |
| 关键词检索 | jieba + rank-bm25，与向量结果 RRF 融合 |
| 流式输出 | SSE（`meta` / `delta` / `error` / `done`） |
| 定时任务 | APScheduler（后台单进程） |
| 重试 | tenacity，问答侧指数退避（最多 2 次） |
| 测试 | pytest + pytest-asyncio（`asyncio_mode = auto`） |

## 快速开始（本地）

依赖本机 MySQL 8.0、Python 3.12+、Node.js 18+。RAG 首次启动会加载 embedding 模型（约 100MB 内存）。

### 1. 初始化数据库

```bash
cd Backend
mysql -uroot -p < sql/fishery_mysql.sql
```

脚本含 10 张业务表、`sensor_data` / `device_status` 时序表及初始设备数据，使用 `CREATE TABLE IF NOT EXISTS` + `INSERT IGNORE`，可重复执行。

### 2. 安装依赖

```bash
cd Backend
python -m venv venv
venv\Scripts\activate          # Windows；macOS/Linux: source venv/bin/activate
pip install -r requirements.txt
```

### 3. 配置环境变量

复制 `.env.example` 为 `.env`，必须修改：

```env
MYSQL_PASSWORD=你的本机 MySQL 密码
LLM_API_KEY=你的智谱 API Key
JWT_SECRET=改成一个长随机串
```

常用可选项：`LLM_MODEL`（默认 `glm-4.5-flash`）、`ONENET_VERIFY_MODE`（默认 `token`）、`RAG_ENABLED`（默认 `true`）、`AGENT_MAX_STEPS`（默认 6）、`AGENT_TIMEOUT_SECONDS`（默认 45）、`COOLDOWN_MINUTES`（默认 5）。完整清单见 `.env.example`，语义以 `app/core/config.py` 为准。

> `users` 表为空时首次启动会自动创建 `admin / admin123`，登录后请立即修改密码。

### 4. 构建 RAG 索引（推荐）

知识库位于 `knowledge/`（water_quality / diseases / breeding 三类，共 10 篇 Markdown）。文档变更后需重建：

```bash
python -m app.rag.build_index            # 增量构建
python -m app.rag.build_index --reset    # 全量重建
```

按标题层级切块（`chunk_size=500`、`overlap=50`）→ `bge-small-zh-v1.5` 向量化 → 写入 `chroma_data/`。模型优先读 `models/bge-small-zh-v1.5/`，缺失时才回退在线下载。索引缺失或依赖失败时 RAG 自动降级为空结果，不影响数据接收与告警。

### 5. 启动

```bash
# 后端（单进程）
python -m app.main

# 前端（另开终端）
cd ui && npm install && npm run dev

# 模拟器（可选）
python simulator.py --pond-id pond1 --interval 5 --anomaly-rate 0.05
```

| 服务 | 地址 |
|------|------|
| 前端 | http://localhost:3000 |
| 后端 | http://localhost:8000 |
| 接口文档 | http://localhost:8000/docs |

> 必须用 `python -m app.main`（直接运行 `app/main.py` 会导致 `from app.xxx` 绝对导入失败）。必须单进程：APScheduler 在每个进程启动，多进程会重复扫描告警、重复建单。

### 6. 验证

```bash
curl http://localhost:8000/health/live
curl http://localhost:8000/health/ready

pip install -r requirements-test.txt
pytest -q                                # 单元 / Agent 契约 / 性能基准
python -m eval.run_retrieval_eval        # RAG 检索评测（需已建索引）
```

| 路径 | 用途 |
|------|------|
| `GET /health/live` | 存活探针，不查依赖 |
| `GET /health/ready` | 就绪探针，检查 MySQL，异常返回 503 |
| `GET /health` | 依赖详情 + Agent 运行态（LLM 配置、RAG 依赖、fallback 占比） |

## 防御体系

### 第一层：紧急规则（绕过 LLM，直接执行）

| 条件 | 动作 |
|------|------|
| 溶解氧 < 1.0 mg/L | 立即开增氧机（60 分钟） |
| 水温 > 35℃ | 立即开增氧机降温 |
| pH < 6.0 或 > 9.5 | 立即报人工 |
| 氨氮 > 1.0 mg/L | 立即开水泵换水 |
| 水位 < 0.5m | 立即报人工 |

### 第二层：Agent 决策

critical 告警触发后，构建全局上下文（全部传感器 + 设备状态 + 近 10 分钟历史）→ ReAct 循环调用只读工具与 `search_knowledge` → `propose_action` 提议 → Guard 五道校验 → 统一执行出口。LLM 失败、超时、超预算或无合法提议时回退 `FALLBACK_ACTIONS` 规则兜底，并写 `agent_runs` 审计记录。

核心不变量：**LLM 只有提议权，执行器保留否决权**。紧急规则永不进入 Agent；Agent 只注册只读工具；所有动作必须经 `tools/executor.execute_with_check()`。

### 第三层：安全规则（执行前拦截）

| 规则 | 条件 | 动作 |
|------|------|------|
| DO 安全 | 溶解氧 < 3 mg/L | 禁止关闭增氧机 / 水泵 |
| 高温保护 | 水温 > 30℃ | 禁止关闭增氧机 |
| pH 保护 | pH < 6.5 或 > 8.5 | 禁止关闭水泵 |
| 高风险确认 | stop_aerator / stop_pump | 需人工确认 |

### 告警生命周期

`active` 持续 60 分钟 → `escalated`（生成人工工单）；指标恢复 → `resolved`。恢复判定要求连续 3 个采样点正常，另有 5 分钟兜底扫描覆盖重启丢计数场景；最新数据超时视为设备离线，不做恢复判断。告警关闭后工单保留，需人工确认。

### 健康度监控

LLM 整体退化表现为 `agent_runs.outcome='fallback'` 占比抬升（此时设备由规则兜底，静默降级）。后台每 5 分钟统计最近 30 分钟占比，样本 ≥10 且占比 >0.5 时记 warning，并通过 `GET /health` 的 `agent.decision_health` 暴露；`/health` 不查库。

## 阈值配置

阈值集中在 `app/core/config.py`，按防线分层：

| 配置项 | 使用方 | 语义 |
|--------|--------|------|
| `ALERT_THRESHOLDS` | `detector` | 告警临界值 / 预警值 |
| `EMERGENCY_THRESHOLDS` | `rules.check_emergency_rules` | 第一道防线，命中绕过 LLM |
| `SAFETY_THRESHOLDS` | `rules.check_safety_rules` | 执行前校验 |
| `EFFECT_THRESHOLDS` | `rules.check_effect_tracking_rule` | 执行后效果判定 |
| `FALLBACK_ACTIONS` | `decision` | LLM 不可用时按「指标 + 方向」查表 |

| 指标 | critical | warning |
|------|----------|---------|
| 溶解氧 | < 3.0 mg/L | < 5.0 mg/L |
| 水温 | < 15℃ / > 32℃ | > 28℃ |
| pH | < 6.5 / > 8.5 | — |
| 氨氮 | > 0.5 mg/L | > 0.2 mg/L |
| 亚硝酸盐 | > 0.3 mg/L | > 0.1 mg/L |
| 浊度 | > 500 NTU | — |
| 水位 | < 1.0m / > 3.0m | — |

趋势预警取最近 5 个采样点，首尾变化 >3% 且方向单调才触发，同类告警 600 秒内只入库一次。

## RAG 检索评测

```bash
python -m eval.run_retrieval_eval                     # 沿用 RAG_TOP_K / RAG_SCORE_THRESHOLD
python -m eval.run_retrieval_eval --top-k 5 --json
python -m eval.run_retrieval_eval --gate-hit-rate 0.8 # 低于阈值退出码 1
RUN_RAG_EVAL=1 pytest tests/agent/test_rag_eval.py -v # 回归门禁（默认跳过）
```

评测集 `eval/dataset/retrieval_cases.jsonl` 共 42 条，分 `exact`(18) / `paraphrase`(14) / `multi_hop`(10) 三桶。`top_k=3`、`score_threshold=0.5` 基线：

| 策略 | Hit@3 | Recall@3 | MRR@3 |
|------|-------|----------|-------|
| 纯向量 | 0.714 | 0.786 | 0.635 |
| 纯 BM25 | 0.810 | 0.857 | 0.631 |
| **RRF 混合** | **0.810** | **0.857** | **0.722** |

结论：混合检索的价值在排序质量而非命中率（MRR 比单路分别 +8.7pt / +9.1pt）。已知问题：`multi_hop` 桶 Recall 受 RRF 同文档多 chunk 挤占影响，低于纯 BM25，可用文档级配额缓解。

## 主要接口

基础路径 `/api/`，除登录、OneNET 回调与 `/health/*` 外均需 `Authorization: Bearer <token>`。

| 模块 | 路径 | 说明 |
|------|------|------|
| 认证 | `POST /api/auth/login`、`GET /api/auth/me`、`POST /api/auth/change-password` | JWT 登录与密码管理 |
| OneNET | `GET/POST /onenet/callback` | URL 验证与数据接收（令牌 / MD5 签名校验） |
| 传感器 | `GET /api/sensor-data`、`GET /api/sensor-data/history` | 最新数据 / 历史查询 |
| 问答 | `POST /api/agent/chat`、`POST /api/agent/chat/stream` | 一次性问答 / SSE 流式问答 |
| 会话 | `GET/POST /api/agent/sessions`、`GET/DELETE /api/agent/sessions/{id}` | 会话列表、历史回放、删除 |
| 告警 | `GET /api/alerts/active`、`GET /api/alerts/escalated` | 活跃 / 已升级告警 |
| 工单 | `GET /api/manual-tasks`、`POST /api/manual-tasks/{id}/process`、`/resolve` | 状态流转 |
| 设备 | `GET /api/control-devices`、`POST /api/control-devices/{identifier}/command` | 设备列表与手动指令 |

问答请求：`{"message": "当前水质怎么样？", "session_id": "可选"}`；响应含 `reply` 与 `sources`（来源文档、相似度、召回片段）。流式事件依次为 `meta` → `delta` → `done`，失败推 `error`；流式不重试，前端可降级到非流式接口。

设备指令：`start_aerator` / `stop_aerator`、`start_pump` / `stop_pump`、`start_feeder` / `stop_feeder`。人工指令不受冷却期限制，但硬性安全规则不可绕过（如 DO < 3 mg/L 关增氧机会被拦截）。

> 当前 demo 闭环止于写入 `device_commands`：`app/agent/gateway.py` 的 `DeviceGateway.dispatch` 仍是桩实现，`result` 标注 `[STUB]`，`status=executed` 仅表示链路侧登记完成，非设备回执。接入硬件前需保持 `EFFECT_CHECK_MINUTES` 较大值（如 1440），否则会把「未执行」误判为「控制无效」。

## 代码结构

```
Backend/
├── app/
│   ├── main.py                # FastAPI 入口、路由注册、lifespan（含 RAG 预热）
│   ├── api/v1/                # 路由：onenet / sensor / chat / alert / task / device / auth / health
│   ├── core/                  # config.py 配置、db.py MySQL 连接池、security.py 鉴权
│   ├── agent/                 # LLM 客户端、问答、ReAct 循环、guard、审计、会话记忆、gateway
│   ├── rag/                   # embeddings / vector_store / retriever / build_index
│   ├── tools/                 # detector 检测、rules 规则、executor 执行、alert_tracker 追踪
│   ├── services/              # data_processor 清洗入库、agent_pipeline 决策线程池
│   └── models/                # schemas DTO、domain 实体
├── knowledge/                 # 养殖知识库（10 篇 md）
├── models/bge-small-zh-v1.5/  # 本地 embedding 模型
├── chroma_data/               # ChromaDB 持久化（构建索引后生成，不进 git）
├── sql/fishery_mysql.sql      # 全库 DDL + 初始化数据
├── scripts/                   # verify_llm_backend.py、replay_agent.py
├── eval/                      # 检索评测集与脚本
├── tests/                     # unit / agent / performance 三层
└── simulator.py               # 数据模拟器
```

## 开发规范

- 密钥只从 `.env` 读取，不进代码、不进 git；数据库变更先改 SQL 脚本再改代码。
- SQL 一律 `%s` 参数化，动态列名 / 表名用 `safe_identifier()` 白名单化。
- Agent 侧只能新增只读工具；执行类动作必须经 `propose_action` + `execute_with_check()`。
- 会话读写统一走 `app/agent/memory.py`，API 层不直接操作会话表。
- 知识文档或检索参数（RRF、chunk、top_k、阈值）变更后，重建索引并跑 `eval.run_retrieval_eval` 与门禁对比基线。
- 流式接口沿用 SSE 事件约定，`data` 保持单行 JSON。
- 改完代码执行 `python -m app.main` 启动验证，再跑 `pytest -q`。

## 常见问题

**表不存在 / 查询失败？** 确认已执行 `sql/fishery_mysql.sql`，并检查 `MYSQL_*` 变量与本机 MySQL 服务。

**LLM 调用失败？** 检查 `LLM_API_KEY`、`LLM_BASE_URL`、`LLM_MODEL`；单次失败自动规则兜底，持续性失败会体现在 `/health` 的 `decision_health`，可先用 `python scripts/replay_agent.py --limit 20` 离线复现。

**问答没有「回答依据」？** 依次确认 `knowledge/` 有文档、执行过 `build_index`、`RAG_ENABLED=true`、`chroma_data/` 已生成，再看 `/health` 的 `agent.rag_dependencies` 是否缺包。

**会话刷新后丢失？** 依赖 `chat_sessions` / `chat_messages` 两张表，未建表时只在进程内记忆；会话按 `user_id` 隔离，需同一账号登录。

**模拟器上报失败？** 确认后端已启动（默认 `http://127.0.0.1:8000`），模拟器会用 `admin/admin123` 登录换取令牌，账号不一致会提示登录失败。

**流式输出变成一次性返回？** 检查是否有反向代理缓冲（后端已返回 `Cache-Control: no-cache, no-transform` 与 `X-Accel-Buffering: no`）；前端在流式不可用时自动降级。
