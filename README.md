# SuperMew · 喵喵助手

SuperMew 是一个桌面端知识库助手。上传一份产品手册，试着问「节能模式能用多久」，你可以在同一个对话里看到它找了哪些段落、为什么需要追问，以及回答里的每个数字来自哪里。

[运行示例](#用一份手册看懂检索) · [源码导读](#从一次提问读源码) · [部署与升级](docs/runbooks/deployment.md) · [存储与回放](docs/adr/0027-storage-and-replay.md) · [Ask Zread](https://zread.ai/icey1287/SuperMew)

- **查原文**　点击答案中的 `[n]` 或右侧「知识脉络」里的来源卡片，跳到文件、页码或章节和完整段落。展开检索过程，还能对照改写前后的候选和每个子问题的证据。
- **多 Agent 并行**　复杂问题由 LangGraph 拆为子问题。每个分支独立检索并判断证据。合并时按各分支的名次交错取证、去重，再组织回答。
- **人工澄清（HITL）**　当问题缺少关键条件时，助手会停下来请你补充。等待你回答的时间不占用执行预算。刷新页面或重启服务后，仍可从原来的 Run 继续。
- **工具与模型**　通过能力中心切换知识库问答、网页调研、只读 SQL，也可以使用天气查询和管理员配置的 Skill、HTTPS JSON 工具。模型中心分别管理回答、规划和证据判断。

## 本地启动

准备 Python 3.12+、[uv](https://docs.astral.sh/uv/)、Node.js 20.19.x 或 22.12+、npm 10+ 和 Docker Compose。以下命令在仓库根目录执行。

> **首次运行需要空库。** 本分支从 `0001_initial` 开始，不读取以前版本的账号、对话或知识库。已有部署请先按[新存储初始化步骤](docs/runbooks/deployment.md#使用新存储初始化)隔离数据。新创建的对话可以重放，文档换版后仍能查看回答当时的段落。

### 1. 配置本地环境

```bash
cp -n .env.example .env
openssl rand -hex 32
```

编辑本机 `.env`。把刚生成的随机值填给 `JWT_SECRET_KEY`，再单独生成一个值作为 `ADMIN_INVITE_CODE`，用于注册管理知识库的账号。留空会关闭管理员注册。模型密钥填入 `ARK_API_KEY`，不要把密钥写进前端、示例文件或 Git。

[配置模板](.env.example)给出了 Intern 服务的示例。`MODEL`、`FAST_MODEL` 和 `GRADE_MODEL` 分别是 Answer、Fast 和 Grader 首次初始化的默认值。

```dotenv
BASE_URL=https://discovery-api.intern-ai.org.cn/v1
MODEL=deepseek-v4.1-flash-1017
FAST_MODEL=deepseek-v4.1-flash-1017
GRADE_MODEL=deepseek-v4.1-flash-1017
SYSTEM_ONE_MODEL=intern-decision-4b
```

已有模型分配请在「模型中心」切换。一次 Run 开始时会固定模型快照，澄清恢复和重试继续使用该快照。如果换到不支持 `/v1/systemone` 的服务，请将 `SYSTEM_ONE_MODEL` 留空。[模型分工与调用条件](docs/adr/0024-model-control.md)

### 2. 启动依赖，构建前端

```bash
docker compose up -d
docker compose ps
uv sync --locked --dev
(cd frontend && npm ci && npm run build:check)
uv run --locked alembic upgrade head
uv run --locked alembic check
uv run --locked python -m backend.tools.registry_cli validate
```

开发用 Compose 启动 PostgreSQL、Redis、Milvus、etcd、MinIO 和 Attu。模板里的连接地址与开发环境一致。先确认 PostgreSQL 和 Milvus 就绪。默认使用 [Milvus 2.5.27 与 PyMilvus 2.5.18](https://milvus.io/docs/v2.5.x/release_notes.md)。部分平台的 SDK 会同时安装 Milvus Lite，本项目连接独立的 Milvus 服务。生产环境使用[独立配置](docs/runbooks/deployment.md)。

### 3. 启动助手

```bash
./scripts/start.sh --host 127.0.0.1 --no-reload
```

启动器会同时运行 FastAPI 和索引 worker。第一次运行需要加载 [IBM Granite 97M](https://huggingface.co/ibm-granite/granite-embedding-97m-multilingual-r2) 的固定版本。查询和文档统一使用 FP32，默认在 CPU 上运行。等[就绪检查](http://127.0.0.1:8000/health/ready)通过，打开[喵喵助手](http://127.0.0.1:8000)，选择管理员并填入邀请码。开发前端可另开终端，在 `frontend` 中运行 `npm run dev`，访问 [Vite](http://127.0.0.1:3000)。

## 文件如何入库和更新

上传面板分别显示已计算向量和已写入 Milvus 的片段数。首批完成后继续采样，随后显示平滑速度和预计剩余的计算时间。核对完成后，文件才可检索。

更新同名文件期间，当前内容仍可查询。更新成功会替换当前内容并清理旧文件和索引。最终失败只清理本次上传，刷新后仍能查看失败原因。已有回答中的引用保留当时的原文。详见[替换流程](docs/adr/0015-document-version-publication.md)和[本机编码与检索对照](docs/adr/0013-async-provider-runtime.md#本机编码与检索对照)。

## 用一份手册看懂检索

把下列内容以 UTF-8 存成 `星野投影仪.html`。这是一个虚构的产品示例。

```html
<!doctype html>
<meta charset="utf-8">
<title>星野投影仪使用说明</title>
<h1>星野系列</h1>
<h2>P2 续航与充电</h2>
<p>星野 P2 在节能模式下最长续航 135 分钟，标准模式可连续播放 90 分钟。请使用随附的 65 W 适配器。</p>
<h2>Mini 电池信息</h2>
<p>星野 Mini 在节能模式下最长续航 180 分钟，标准模式可连续播放 110 分钟。请使用 45 W 适配器。</p>
```

1. 在「知识库」中上传文件，等索引发布完成。进入「智能对话」，在欢迎页点击「知识库」进入「知识库问答」。
2. 问 **星野 P2 在节能模式下最长续航多久？请引用原文。** 点击引用编号，在「P2 续航与充电」里核对 135 分钟。
3. 新开对话，问 **星野 P2 和星野 Mini 的节能续航和适配器功率分别是多少？** 如果发生拆题，展开检索过程，查看各分支找到的段落。再单独问 **我的星野投影仪能用多久？** 若助手请求澄清，刷新页面后补充「Mini，节能模式」，观察同一轮对话继续执行。
4. 将 135 改为 150，以相同文件名重新上传。发布后新开对话再问 P2。新回答应引用 150 分钟，第一轮对话仍能展开当时的 135 分钟原文。模型是否拆题或追问取决于问题、历史和命中的证据。

## 从一次提问读源码

用户明确选择内置知识库模式，且首问没有历史、长期记忆或超长输入时，直接把原问题交给知识库工具。这省去一次让模型选择工具和改写查询的请求。工具仍通过 LangChain 的调用限制、权限检查和审计。普通聊天、带历史的追问以及改过指令的 Skill 继续由模型选择工具。

用上面的手册在同一台机器上对照六个首问，`run.created` 到 `tool.started` 的中位耗时从 678 ms 降到约 80 ms。这段时间只包含启动检索之前的工作。整轮延迟还受检索、模型、网络和是否追问影响。

| 想弄清的事 | 阅读顺序 |
| --- | --- |
| 一次请求怎么变成可恢复的对话 | [路由](backend/api/routes/runs.py) → [Run 服务](backend/runs/service.py) → [执行器](backend/runs/agent_executor.py) |
| 模型如何获得工具 | [Agent 工厂](backend/agent/factory.py) → [工具目录](backend/tools/catalog.py) → [知识库工具](backend/tools/knowledge.py) |
| 谁来决定拆题、改写和追问 | [RAG 图](backend/rag/pipeline.py) 中的 `_build_rag_graph`、`classify_complexity`、`rag_sub_agent`、`grade_documents_node` 和 `synthesis` |
| 引用为什么能定位到原文 | [候选合并](backend/rag/utils.py) → [证据编号与预算](backend/rag/evidence.py) → [历史快照](backend/db/rag_trace.py) → [引用面板](frontend/src/components/Chat/References.vue) |
| 用户补充信息后怎样续跑 | [HITL 断点](backend/rag/checkpoint_runner.py) → [恢复事务](backend/runs/resume.py) → [执行器](backend/runs/agent_executor.py) |
| 为什么刷新页面还能看到过程 | [事件日志](backend/events/journal.py) → [SSE](backend/events/sse.py) → [前端事件处理](frontend/src/events/runEventReducer.ts) |

### 知识库怎样保留上下文

[索引 worker](backend/workers/indexing.py)读取 PDF、Word、Excel 或 HTML。[分块器](backend/indexing/document_loader.py)在页、章节或工作表内递归切分。默认 L1、L2、L3 大小分别是 2,400、1,600、800 个字符，层内重叠上限依次为 400、200、100。

上传面板分别显示已计算、已写入的片段数。默认每算完 4 个片段更新一次进度，每 32 个片段写入一次 Milvus。首批完成后还需要再采集一批，才显示速度和预计剩余时间。遇到超时，索引进程先缩小编码批次。批次配置与故障排查见[入库手册](docs/runbooks/persistent-indexing-worker.md#向量计算与写入)。

1. **写入与发布。** 文档按页或章节分为三级，HTML 标题与每层首段一起保存。L3 叶子进入 [Milvus](backend/indexing/milvus_client.py)，L1、L2 父块写入 [PostgreSQL](backend/indexing/parent_chunk_store.py)。短章节的 L2 若与所属 L1 完全相同，数据库和缓存各存一份父块正文，两个层级保留各自的 ID。[发布流程](backend/documents/publication.py)核对文件、父块和向量后，在数据库事务中切换可见版本。构建失败时，上一版仍可检索。
2. **召回与合并。** 先确定当前可见的文档版本。Milvus 同时用 Granite 的 384 维向量和原生 BM25 进行检索，RRF 按排名融合两路结果。多个叶子指向同一父段落时，按阈值逐级合并。Redis 批量读取父块，缺失的部分统一从 PostgreSQL 回填。
3. **判断与回答。** 可选 [Rerank](backend/rag/reranking.py) 给合并后的候选重新排序。重排服务异常时保留召回次序，跳过精排阈值。首轮问题明确且证据充分时，System One 可以提前完成判断。其余情况由 Grader 判断证据。单问题检索最多做一次 Step-back 或 HyDE 改写，并行分支把部分证据交给合并节点。组装上下文时，放不下的长段落会被跳过，其他段落保留桌面端的引用编号。

**三个序号各自表示什么？** `rrf_rank` 是本次查询在单个 Milvus 集合里的名次，合并后的父块沿用得分最高的叶子的名次。`candidate_rank` 是该分支合并后、送去重排前的位置。回答里的 `[n]` 则始终指向最后引用列表的第 n 个段落。多分支轮流贡献候选，同一块只占第一次出现的位置，保留获选分支的整条分数记录。见[候选合并](backend/rag/utils.py)和[引用编号](backend/rag/evidence.py)。

有些状态需要独立保存。用于检索的新版本可以替换旧索引，但旧消息需要保留当时的原文。投递失败的事件需要重试，已经完成的对话无需再写一份完整回答。为什么索引、校验清单、清理和退役分开管理，以及怎样减少重复存储，见[数据库表与实测数据](docs/adr/0027-storage-and-replay.md)。

[![SuperMew 系统架构](docs/architecture/assets/supermew-system-architecture.png)](docs/architecture/supermew-system-architecture.html)

[本地打开交互图](docs/architecture/supermew-system-architecture.html) · [架构图源文件](docs/architecture/supermew-system-architecture.archify.json) · [领域术语](CONTEXT.md)

## 按需开启能力

| 能力 | 使用方式 |
| --- | --- |
| 知识库 | `/knowledge-base`。默认每次最多拆 4 个子问题，同时检索 2 个，由 `RAG_MAX_SUBQUERIES` 和 `RAG_MAX_CONCURRENT_SUBQUERIES` 控制。外部精排需要设置 `RERANK_MODEL`、`RERANK_BINDING_HOST`、`RERANK_API_KEY` |
| 网页调研 | `/web-research`。管理员在「Skill / Tool」启用后可用 `web_search` 和 `web_fetch`，网页引用使用本次 Run 的来源编号。[联网配置](docs/runbooks/web-research.md) |
| 只读 SQL | `/sql-assistant`。独立的 PostgreSQL 只读账号、允许访问的表和管理员权限共同决定可查询范围。[配置与示例](docs/runbooks/sql-assistant.md) |
| 天气 | 服务端配置 `AMAP_API_KEY` 后，可调用 `get_current_weather` |
| 自定义工具 | 管理员配置 Skill、HTTPS JSON 工具和服务端密钥名。需确认的工具按单次 Run 授权。[工具注册](docs/runbooks/skill-tool-registry.md) · [授权规则](docs/runbooks/tool-authorization.md) |

## 用 API 接入

启动后打开 [OpenAPI 文档](http://127.0.0.1:8000/docs)查看请求与响应。使用 `POST /auth/login` 登录，业务请求携带返回的 Bearer token。浏览器使用 HttpOnly Cookie 刷新会话。

| 操作 | 接口与关键字段 |
| --- | --- |
| 创建对话、读取历史 | `POST /v1/threads`、`GET /v1/threads/{thread_id}/messages` |
| 创建并订阅一次执行 | `POST /v1/threads/{thread_id}/runs/stream`，传 `message` 和 `idempotency_key`。只创建时使用 `/runs` |
| 断线续接 | `GET /v1/runs/{run_id}/stream`，用 `Last-Event-ID` 传最后收到的序号。也可用 `GET /v1/runs/{run_id}/events?after=序号` 分页回放 |
| 回答追问、停止执行 | `POST /v1/runs/{run_id}/resume`，传 `hitl_token`、`answer` 和 `idempotency_key`。停止时用 `POST /v1/runs/{run_id}/cancel` |
| 上传与查进度 | 管理员以表单字段 `file` 调用 `POST /documents/upload/async`，按 `GET /documents/upload/jobs/{job_id}` 查询 |

## 开发验证

```bash
uv run --locked ruff check .
uv run --locked mypy
uv run --locked python scripts/generate_contract_types.py --check
uv run --locked pytest -q
(cd frontend && npm run lint && npm run test:unit && npm run build:check)
(cd frontend && npm run test:e2e:install && npm run test:e2e)
```

[后端与存储验证](docs/runbooks/repository-quality-gates.md) · [前端验证](docs/runbooks/frontend-quality-gates.md) · [索引任务排障](docs/runbooks/persistent-indexing-worker.md) · [认证维护](docs/runbooks/auth-token-lifecycle.md)
