# AI Customer Service Runtime

本目录是整理后的独立 Runtime 工程，供后续阅读、开发和构建。整理日期：2026-11-18。

**应用主体取自服务器上实际运行的18101 Runtime，Docker部署配套取自Z盘对应发布工作树。** 应用代码、提示词、技能和依赖的41个文件保持线上字节不变；没有把线上密钥、数据库、业务知识或日志带过来。

## 文件结构

```text
ai_customer_service/
├─ app/                   # FastAPI接口、AI流程、鉴权、知识审核
├─ prompts/               # 模型提示词与版本记录
├─ skills/                # 业务技能定义
├─ tests/                 # 对应发布工作树的既有测试
├─ requirements.txt       # 线上相同的Python依赖清单
├─ Dockerfile             # 标准Python 3.12构建入口
├─ compose.yaml           # Runtime + PostgreSQL
├─ .env.example           # 无真实凭据的配置模板
├─ .dockerignore
├─ .gitignore
├─ SOURCE-PROVENANCE.json  # 线上代码来源及原始哈希
└─ PROJECT-ASSEMBLY.json   # 本目录组装来源、配套和本机整理记录
```

不包含旧EXE/ZIP、构建缓存、.git历史、历史部署脚本、独立WeKnora部署栈或18101网关。源码中的WeKnora客户端仍完整保留，启用时需另有对应服务。

## 从哪里读

- `app/main.py`：HTTP接口及聊天入口。
- `app/graph.py`：6节点在线流程：理解判断后调用MCP ask，再由专用Qwen校验；保留离线旧方法和历史记录。
- `app/intent_selection.py`：根据独立评分、阈值和同名去重整理生效主次意图。
- `app/model_context.py`：模型参考数据白名单，包含主skill与次要求的投影。
- `app/model_service.py`、`app/rag_service.py`：模型与RAG接口，前者记录每次HTTP模型、角色、耗时和安全响应计数。
- `app/auth.py`、`app/business_policy.py`：签名校验、账号绑定与知识业务组。
- `app/config.py`：环境配置定义。

这份代码**基于 18101 快照，但已改为开放使用**：`POST /api/chat` 及控制台、工作台使用的审核查看与本地审核操作接口均不校验登录凭证，账号与绑定字段仅作记录标签。仅绑定本机 127.0.0.1 测试，不操作或修改远程服务器。

当前发布控件只弹出“模拟：写入成功”，不发起发布请求、不改变候选的发布状态。独立配置 `ALLOW_REMOTE_KNOWLEDGE_WRITES=false` 默认禁止旧 RAG 与 WeKnora 的新增、修改、删除及后台发布推进；审核页面设置不能改变此开关。真实检索与模型生成仍可使用。没有用户明确要求时，不开启线上知识写入，也不部署或重启远程服务。

## 本机 Docker 启动方法

以下是使用说明，本次仅整理文件，没有安装Docker、启动应用或运行测试。需要本机具备Docker及支持可选`env_file`的Compose版本（Compose 2.24+）。

在PowerShell中：

```powershell
Set-Location C:\project1\ai_customer_service
# 仅首次创建；已有.env不要覆盖。
Copy-Item .env.example .env
# 编辑.env完成下述配置后：
docker compose config --quiet
docker compose up -d --build
docker compose ps
```

首次使用应填写：

- `POSTGRES_PASSWORD`：独立数据库密码。
- `DATABASE_URL`：与上述密码保持一致。Compose内数据库主机是 `postgres:5432`，不是容器里的 `127.0.0.1`。若密码含特殊字符，连接串中需URL编码。
- `KNOWLEDGE_REVIEW_SECRET`：至少32个随机字符，工作台与Runtime配对使用；本目录不包含线上值。
- 也可按原项目的授权合同配置 `SCRM_ADMIN_PUBLIC_KEY` 等身份设置，不能把公钥当作HMAC配对密钥。

示例保留模型/RAG mock，WeKnora、Langfuse、播报和后台草稿默认关闭；不要求填写真实模型或知识凭据即可准备基础模拟环境。`.env.example`设置审核鉴权为true，所以审核页面/API的受保护操作仍需有效身份；不是免登录生产配置。

默认服务入口：

- `http://127.0.0.1:18100/health`：健康检查。
- `http://127.0.0.1:18100/test`：聊天测试台。
- `http://127.0.0.1:18100/knowledge-review`：独立知识审核工作台。
- `POST /api/chat`：客服处理接口。

如本机18100已占用，修改 `.env` 的 `RUNTIME_PORT`，SCRM中的 `ai_runtime_url` 同步指向该基址。容器内服务仍监听8000。PostgreSQL只在Compose网络中访问，数据位于项目专属命名卷；审核知识输出位于 `outputs/approved_knowledge`。

停止服务并保留数据：

```powershell
docker compose stop
```

不要用 `docker compose down -v` 作为普通停止方式，它会删除数据库卷。

## 连接真实模型或工作台前

- `MODEL_API_URL`/`MODEL_TOKEN`/`MODEL_NAME`配置主模型；在线仅理解判断使用此连接，HTTP角色记为 `generation`；客服答案由远端MCP ask生成，本地不再调用planner、grader或generator。验证后再将`MODEL_MOCK_MODE`改为false。模型请求显式发送 `enable_thinking=false`，关闭支持该参数模型的默认思考模式。
- 回答校验角色为 `verification`，由 `Settings.verification_model_*` 配置逐项覆盖主连接，对应 `VERIFICATION_MODEL_NAME`、`VERIFICATION_MODEL_API_URL`、`VERIFICATION_MODEL_TOKEN`、`VERIFICATION_MODEL_AUTH_HEADER`，以及超时、重试、并发、mock和代理选项；未配置项沿用主模型设置。`OnlineReplyGraph.verifier_model` 可持有专用校验连接，全部未配置时沿用主连接。更换校验API地址须显式配置校验Token，避免向另一地址沿用主凭据。
- `INTENT_CONFIDENCE_THRESHOLD` 对应 `Settings.intent_confidence_threshold`，默认 `0.75`，允许范围0–1；主次意图分别达到阈值（含等于）才生效。该分数表示独立诉求是否成立，与生成答案自评分分别记录。
- 模型空答案或非合法JSON时，`MODEL_JSON_MAX_RETRIES` 默认最多重试1次，且共用 `MODEL_MAX_RETRIES` 总预算。重试保持业务消息不变；只解析最终content，不用reasoning_content充当答案。Trace的模型提交记录在格式异常时保存响应类型、长度、结束原因及是否重试，不记录完整原始返回。有限重试仍失败则保留明确格式错误，不把自由文本绕过结构校验直接输出。
- RAG同理配置`RAG_*`，再关闭`RAG_MOCK_MODE`。容器中的127.0.0.1只指容器自身，示例模型/RAG地址不是现成可用服务。
- 在线问答直接使用已配置的 RAG 服务，不再按账号、绑定或业务组白名单拦截；`KNOWLEDGE_BUSINESS_GROUPS_JSON` 仅继续约束知识发布等原有写操作。
- 默认只绑定本机。供其他电脑使用时，明确配置监听地址、网络规则及鉴权后再开放访问。
- 不把旧主机的`.env`、DPAPI、数据库或线上密钥直接装进镜像。

## MCP ask 在线问答与图片能力

图版本 `3.0.0` 只有 `load_context → input_guard → understand_and_decide → mcp_ask → answer_verifier → finalize` 六个在线节点，共10条连接。输入处理和理解判断保留固定回复、有效请求澄清、拒绝及人工出口；其他需要生成的答案（包括寒暄）统一 `workflow=ask`、`answer_source=mcp_ask`。没有在线本地规划、检索、知识评分、生成、补查或生成重试。

私有配置使用 `RAG_BACKEND=mcp`、`RAG_MCP_URL`、`RAG_MCP_TOKEN` 和 `RAG_MOCK_MODE=false`。`RAG_MCP_ASK_TIMEOUT_SECONDS` 默认180秒、最大600秒，是本次问答调用的总预算；原 `RAG_MCP_TIMEOUT_SECONDS` 是保留的旧检索配置。所有凭据只留本机私有配置。

当前实际工具schema为 `ask(question?: string, images?: {data: string}[], session_id?: string, knowledge_base_ids?: string[])`，顶层字段均可选。`images` 最多5项，每项仅允许必填的 `data`，内容为 Base64 data URI 或原始 Base64 图片字节；服务端支持 PNG／JPEG／GIF／WebP，单张上限10 MiB。Runtime提交完整 `question`，有图时按 `images=[{data: "data:image/png;base64,..."}]` 发送校验后的原图，不复用另一请求的远端会话，也不猜图片上传URL。ask可能保存服务端对话，因此不能宣称只读；用户授权的是指定ask工具，不允许知识库新增、修改、删除等远端写工具。每次在线问答只调用一次ask且不重试，故障不回退旧检索或本地生成。

`POST /api/chat` 仍接受 `multimodal_v1` 和原有图片校验、预算、本机保存；调用ask前从安全本机引用加载当前轮图片数据。Runtime保持更严格的默认上限：最多5张、单张8 MiB、总计20 MiB，请求体上限32 MiB；当前无效图片仍返回422／413，历史跳过原因仍记录。JPEG使用固定依赖Pillow实际解码校验，允许有效图片在结束标记后携带附加数据（包括工作台图片的24字节尾数据），保留原始字节；损坏、截断和超过4000万像素的图片仍拒绝。若发现旧纯文本工具schema不支持图片，明确记录 `images_unsupported` 并转人工，不能丢弃图片后仅发文字，也不能把本机引用或OCR摘要当作远端已接收原图。图片安全引用和历史预览保留，Trace不保存Base64或图片字节。

实际 `question` 由 `prompts/customer_reply_style.jinja2` 的固定可信客服表达要求、`\n\n[本轮问题数据 JSON]\n` 和JSON问题数据组成。数据中的 `current_question` 为 `resolved_query`（无补全则为 `query`）；仅当完整问题与当前原话不同时加入 `original_message`，且只保存当前原话，不拼接历史。原state的 `query`、`resolved_query` 保持不变；图片仍经单独的 `images` 参数发送，工具字段不变。

ask实际返回原始答案和来源正文。`mcp_ask_request={question,image_count,images:安全引用}` 供Trace核对，其中 `question` 是实际组合请求；images只含元数据，实际工具参数的 `images[].data` 不进入Trace。`mcp_ask_result` 记录 `tool=ask`、`status`、`duration_ms`、`protocol_version`、可选 `server_session_id`／`agent_id`、原始 `answer`、`reply_style_version`、`evidence_status` 及引用元信息。ask须按实际引用保留kb标签和 `references` 协议，客服纯文本要求只约束面向客户的正文，不要求远端丢弃引用证据。先保存原始 `answer` 与实际证据，再仅对 `draft_answer` 在校验前由 `app/reply_format.py` 的 `plain_reply` 确定性整理为纯文本，移除kb标签及Markdown格式，同时保留表格字段与值、链接、价格和适用条件，不调用本地生成模型。`retrieved_documents` 只保存实际返回的正文。`<kb .../>` 引用标题、片段ID和知识库ID不能补造成正文证据。远端Agent标识不能当模型名，不伪造本地答案自评分。

共享表达要求版本 `customer_reply_style=1.0.1` 同时用于ask请求和 `answer_verifier=2.7.2`：回答自然、礼貌、简洁，称呼用“您”，不写报告式标题或Markdown；`【】`、`「」` 是普通标点，不属于Markdown。不主动扩展未问范围，只问资格时不附整套材料清单或替代方案；不因精简而删减事实、价格、条件或例外。没有统一硬字数上限，也不以压缩篇幅替代事实与范围校验。

`ANSWER_VERIFICATION_ENABLED` 默认 `true`（`.env.example` 保持开启）。本机临时设为 `false` 后重启Runtime即可跳过回答模型校验，恢复 `true` 并重启即可回退；`FORCE_MANUAL_REVIEW=true` 保持。六节点和图版本不变，answer_verifier节点程序记录 `answer_evaluation.status=skipped`、`decision=skipped`，不记录 `passed`，不发送校验模型HTTP请求。非空候选草稿即使缺来源正文也以 `reply` 返回，标记 `answer_review_required=true` 并强制 `auto_send=false`，由人工客服审核；输入守卫、服务故障和空答案仍终止。`/health` 公开 `answer_verification_enabled` 和生效的 `manual_review_required`；关闭校验时后者始终为true。

以下专用Qwen校验及事实证据守卫仅在开关为 `true` 时应用。专用Qwen回答校验连接及事实发布标准沿用，增加上述表达检查。成功的纯文本草稿校验一次，采纳时最终回复使用校验过的同一份 `draft_answer`，不在校验后重新格式化；业务无来源正文时，即使模型建议publish也必须转人工，纯寒暄保留原无文档标准。拒绝、retry、无效澄清或校验故障一次转人工，只沿固定边进入finalize，不执行本地重写或重复ask，不新增模型调用或图节点。转人工清空最终回复，但原始远端答案和候选草稿仍可在Trace查看。

旧HTTP RAG、search/read/list、媒体与知识库资产实现继续保留供离线或历史用途。`RAG_MCP_MODE`、`LIMIT`、图片补取、HyDE以及 `RAG_MAX_RETRIES`／`GENERATION_MAX_RETRIES` 不控制当前在线ask链路，切回http也不会自动启用旧图。历史图片、附件、document-assets.v1及检索来源记录仍可阅读，不改写旧Trace，不重新补取历史资源。

## 知识审核

`/knowledge-review` 是桌面端独立审核工作台，处理待补充、待审核和已处理记录。队列与单条详情始终并排、分别滚动；筛选、选中项和阶段可由地址定位。聊天页只保留审核入口、标记缺口和缺口定位链接，不再加载审核队列。审核页不包含效果观测、转人工记录或旧“回答知识源”切换，也不调用这些数据接口。

知识正文统一为三个字段：**问题、回答、说明（可选）**。模型基于当前事件和已有上下文重写问题、消解指代，只采用有依据的信息；回答不得把个案、特批或个人实时结果改成通用规则；说明仅填写必要前提、限制或例外，无补充时留空。缺少依据时保留待补充状态，不生成强制场景／步骤模板。

候选的 `knowledge_question` 与原始缺口问题分开保存，回答沿用 `standard_answer`，说明沿用 `notes`。审核采纳按人工编辑值保存；候选的“保存修改”使用独立 `PUT /api/knowledge-candidates/{candidate_id}`，要求当前 `revision`，冲突返回 409，保存不改变发布状态、不调用模型或远端知识写入。问题、回答、说明均检查隐私标识。原会话、证据和历史条件可在次级详情查看；旧候选未确认转换前保留原字段，历史已发布版本不批量重渲染。

新生成或明确保存的知识正文使用问答格式，非空说明才输出，自动知识 ID 和来源元信息继续保留。模拟发布、验证与回滚继续保持原保护，不会因“保存修改”或页面设置而启用线上写入。移除旧来源界面不改变当前 MCP／RAG 检索后端。

## Trace 记录查看

`/traces` 是统一Trace入口，默认新版；旧版切换保留筛选条件。历史 `legacy` 和 `merged` 记录按原流程标记读取，不按时间猜测、不改写节点，也不把旧记录拼成六节点。列表可按时间、来源账号、动作、状态和关键词筛选。

详情将 **MCP ask调用** 与 **本地模型HTTP消息** 分开：展示实际ask请求（新请求包含客服表达要求与本轮问题JSON）、原始远端答案（kb标签按纯文本）、供校验的候选草稿、正文证据状态、引用元信息、协议、服务端会话、远端Agent标识、耗时及安全错误。`reply_style_version` 为非空字符串时，草稿标注“纯文本整理后”（包括1.0.0与1.0.1）；旧记录无标记时保留原去标签说明，不补造已整理状态。即使最终转人工仍保留草稿可见。references为空或正文未提供时明确显示缺证据；引用不是独立来源文档。跳过记录显示“模型校验已跳过，候选回复待人工客服审核”，`decision_summary.answer` 保存 `verification_status=skipped`、`review_required=true`、`verifier_decision=skipped`，不显示校验通过；只按已保存节点或响应判断，历史校验结果和缺失模型消息不补造。响应 `decision_summary.knowledge` 使用 `source=mcp_ask`、`status`、`evidence_status` 及 `ask` 元数据，不把校验模型名当答案生成模型。

本地实际调用记录 `model_execution=[{model,role,attempt,http_duration_ms}]`，节点输入state与真实messages分别折叠展示。图片字节、签名地址、凭据及reasoning正文不进入展示；固定／mock未发送HTTP时不补造请求。旧Trace继续保留本地检索、轮次、来源SHA-256、图片、附件与资源状态展示；缺字段显示未记录，不重新调用任何模型、MCP或资源服务。

工作台最终结果通过 `POST /api/reply-feedback` 回传，独立写入追加事件表 `ai_reply_feedback_events`。事件按稳定来源、回复记录、发送尝试和序号幂等关联原 Trace；会话、账号、绑定及模拟标签不一致返回冲突，不覆盖 `ai_traces.final_answer`。无关联建议的纯人工消息允许独立留档。反馈仅保存处理事实，不触发生成、知识发布或训练。

新版 Trace 列表展示反馈摘要，详情“最终处理结果”显示采用方式、最终文本、附件元信息、消息 ID 和时间线。接口已接受、渠道回显确认、失败、部分成功、结果未知及模拟分别记录；回显不表示客户已读。无反馈的历史记录显示“暂无反馈”，不推断未采用；晚到旧尝试的结果不覆盖新尝试，模拟发送不作为真实送达证据。初始化会创建新表、固定宽度作用域唯一键及不可变事件触发器，要求 PostgreSQL 14 及以上（现有配套使用 16）。

## 模型输入边界

入口 `message_context` 继续按显式消息ID、direction／role及精确assistant状态占位规范上下文；显式空history不回退。`load_context` 保存规范request、history和 `context_cleanup`；实际模型与澄清守卫使用同一份规范历史。

本地在线模型只有decision理解判断与verification校验。messages按静态system、规范history、参考数据、当前query排列；参考对象由 `project_reference` 白名单投影，空对象省略、False／0保留。校验顶层 `current_question` 始终是本轮完整目标，文档保留实际来源完整正文与有效资源定位，不发送下载URL、分数、图片字节或Trace计数。主skill与次要求只约束已提出的真实诉求，不由模板创造任务。request澄清凭用户原话，业务条件澄清凭本次正文精确引文；已知／已问、防重问及安全守卫保持。

## Agent 流程与决策规则

`/flow` 为桌面固定窗口工作台，左侧只有六个当前处理阶段及资料导航，默认“理解与处理判断”。页签保留“执行顺序／模型判断／输入输出与兜底”，完整图按共享规格显示6节点10连接（入口与结束只作边界连线）。没有移动端适配扩展。

当前metadata只公开六节点相关规则、意图阶段说明、decision与verification契约以及ask参数／结果契约。原意图推荐、固定快捷条件、独立分数、阈值、去重、兼容来源编码和主次回答要求保持；workflow由代码统一为stop或ask。不再把离线planner、retrieval、grader、generator、补查与生成重试规则展示成当前在线步骤。

实际连接由 `app/flow_spec.py` 与运行图共享：guard返回understand_and_decide／finalize，decision返回mcp_ask／finalize，ask返回answer_verifier／finalize；校验固定finalize。规则和展示分别在 `flow_rules.py`、`flow_stage_views.py`、`flow_intents.py`、`flow_metadata.py` 和 `flow_contracts.py`。页面只读 `/api/flow`，只公开后端名称、answer_source、ask超时、回答模型校验开关和强制审核开关，不返回URL或凭据，不执行聊天或工具调用。

`/flow/legacy` 继续读取冻结的 `app/legacy/flow_v1.json`；旧展示与manifest不修改。原图版本2的已保存Trace节点、资源和来源信息仍按原样展示；不冻结或重写既有历史为新流程。

## 来源与整理边界

1. 41个应用/提示词/技能/依赖文件来自 `C:\project\ai-runtime-18101`，它是服务器 `192.168.24.70` 的 `leef3-review-preview-runtime` 容器 `/service` 中取回的精确快照，镜像来源见`SOURCE-PROVENANCE.json`。
2. `Dockerfile`、`compose.yaml`、原始`.env.example`及14个既有测试来自 `Z:\AI-agent-service\.release-worktrees\group-whitelist-only\ai_customer_service`；另一份`pick-image-readiness`的Runtime配套相同。
3. `.env.example`只做独立目录必需的整理：数据库主机改为Compose服务名`postgres`，版本示例统一为1.3.1，移除指向未搬入旧安装脚本/文档的注释。没有修改`app/`、`prompts/`、`skills/`和`requirements.txt`。
4. 新增README、忽略规则和组装清单。没有Git初始化、提交、部署或远端操作。
5. 此目录可作为后续开发/构建的工程结构，但不是原服务器完整运行环境。Docker构建、真实模型、数据库初始化及账户业务授权尚未在此新目录验收。

## 验证约定

按用户要求，以实际功能跑通和最小必要检查为主。本次只核对复制哈希、必需文件和Docker COPY输入、配置结构、源码语法；保留已有测试是为了完整性，**没有运行全量测试**。以后按具体改动选择验证，不继承其他目录或历史部署的通过结论。
