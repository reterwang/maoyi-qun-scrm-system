# WeKnora 接入与本机验证环境

目标为接入已有 WeKnora 服务器，并逐步关闭旧 RAG。本文的独立 Compose 项目仅用于本机验证，不改写旧 RAG。文档记录服务器为 `192.168.24.143`，已知 MCP 入口 `http://192.168.24.143:8787/mcp`；REST 地址和鉴权兼容性尚待核验，不可直接填入当前 REST 配置。迁移清单工具、仅 WeKnora 配置及切换/回退见 [迁移说明](../../docs/WEKNORA_MIGRATION.md)。生产部署、真实业务授权和真实客户试答不包含在本机初始化中。

## 启动

在仓库根目录运行（Windows Python 3.12）：

```powershell
py -3.12 ai_customer_service/weknora/setup.py
py -3.12 ai_customer_service/weknora/setup.py --apply --start --pull-model --smoke
py -3.12 ai_customer_service/weknora/bootstrap_demo.py --apply
```

第一条是无副作用预览。第二条生成本目录忽略的 `.env`，拉取固定摘要镜像，等待容器健康，下载 CPU `bge-m3`，并用虚构文本验证实际 1024 维向量。第三条创建随机 `.invalid` 用户、虚构工作空间、独立文档库和仅有 `retrieve` / `ingest` 能力的工作空间 API key；不会创建平台 API key，也不会授权管理用户、模型或系统。首次注册仅短暂开放本项目本机 API，结束时恢复禁注册。中断后可重跑；知识库或 key 创建结果不确定时会暂停，避免重复创建。不要在终端打印初始化文件。

v0.8.3 的 `AuthorizeTenantAPIKeyKnowledgeTargets` 对设置了知识库白名单的 key 拒绝所有 `knowledge_ids` 查询，即使请求同时提供正确知识库。因此初始化 key 限于独立工作空间及 `retrieve` / `ingest` 能力，库级业务授权由 Runtime 执行；每次检索仍必须发送业务库 ID 和已启用文档 ID 白名单，并对结果再次过滤。不得为绕过该限制改成全库检索或全权限平台 key。不要把真实业务文档放进虚构工作空间。

| 服务 | 本机入口 |
|---|---|
| WeKnora 管理页面 | http://127.0.0.1:18111 |
| WeKnora API | http://127.0.0.1:18110/api/v1 |
| Ollama | http://127.0.0.1:18112 |

PostgreSQL、Redis、解析服务无宿主机端口。项目名固定 `scrm-weknora-local`；数据、缓存、文件和模型分别使用该项目独立卷。未启用 GraphRAG、联网搜索、额外 IM、Sandbox 或 Agent 工具。不要挂载 Docker socket。

CPU 模型首轮加载、文档索引可能较慢；`--command-timeout` 控制 Docker 命令总等待（默认 1800 秒，最大 7200）。下载中断可重跑 `--apply --pull-model`，已有模型层可续传。健康检查通过不代表知识索引或答案验收完成。

## Runtime 配置与业务隔离

初始化输出 `.bootstrap.json`（虚构管理员登录信息、库 ID 和 API key）与 `.runtime.env`（Runtime 配置片段），均被 Git 忽略。`.runtime.env` 默认保持总开关和业务开关关闭，不自动写入现有 Runtime 环境文件。

Runtime 服务端使用：

```dotenv
WEKNORA_ENABLED=false
WEKNORA_API_URL=http://127.0.0.1:18110/api/v1
WEKNORA_API_KEY=
WEKNORA_TIMEOUT_SECONDS=15
KNOWLEDGE_BUSINESS_GROUPS_JSON=[]
```

若 Runtime 在容器内，宿主机 API 地址改为 `http://host.docker.internal:18110/api/v1`，并确认实际 Docker 网络可达性。API key 只在 Runtime 服务端配置，不下发给 SCRM 浏览器。

业务组示例（库 ID 和身份必须替换为服务端已核验的真实绑定，不能把演示身份当作授权依据）：

```json
[{
  "business_id": "synthetic-demo",
  "knowledge_base_id": "REPLACE_WITH_KB_ID",
  "enabled": false,
  "members": [{"account_id": "synthetic-reviewer", "binding_id": "synthetic-binding"}],
  "publishers": [{"account_id": "synthetic-reviewer", "binding_id": "synthetic-binding"}],
  "legacy_enabled": false,
  "legacy_document_ids": []
}]
```

`publishers` 必须属于 `members`；同一身份绑定只能属于一个业务。客户端不能指定业务库，AI 的 `business_line` 不能授权。仅当明确确认业务可访问的旧 RAG 文档后，才能设置 `legacy_enabled=true`，并必须提供非空 `legacy_document_ids` 显式白名单。缺少旧库业务边界时保持关闭。

WeKnora 页面直接创建的文档不自动参与线上回答；Runtime 只检索本地已验证启用的版本。关闭试点时保留已确认过时条目的屏蔽，避免旧规则重新进入回答。

## 验证

```powershell
py -3.12 ai_customer_service/weknora/setup.py --apply --smoke
py -3.12 -m pytest -q ai_customer_service/weknora
```

答案验收工具 `verify_answers.py` 使用独立本机测试 Runtime `127.0.0.1:18113` 的模拟会话，不发送真实客户消息。`answer_cases.json` 使用虚构“演示商家计划，7 天提现”规则以及同义、无关、冲突问题。需要单独配置真实模型且强制人工审核；检索命中本身不能替代答案关键事实验收。详见脚本 `--help`。

也可使用 `smoke_publication.py --apply --answer-model qwen2.5:3b` 在真实上传后直接验收上述虚构问题，再执行版本切换和撤回。需专用本机可丢弃 PostgreSQL `127.0.0.1:15543/postgres`，以及该项目 Ollama 中预先安装的回答模型；仅访问本机 `18112`，不读取既有业务模型凭据。失败返回非零退出码；默认不执行写入，也不启用真实模型。小模型的通过或失败均不能代替真实业务和指定生产模型验收。

## 备份和回滚

备份数据库、Redis、文件、模型卷与本目录 `.env` / `.bootstrap.json`，按凭据保护。`SYSTEM_AES_KEY`、`SYSTEM_SIGNING_KEY` 和 `JWT_SECRET` 与原数据库匹配；不能为了重试重新生成，否则已加密配置或会话可能失效。不要使用 `down -v` 删除卷。

停用只操作本项目：

```powershell
docker compose --project-name scrm-weknora-local --project-directory ai_customer_service/weknora --env-file ai_customer_service/weknora/.env -f ai_customer_service/weknora/compose.yaml stop
```

重新启动重跑 `setup.py --apply --start`；该命令保留原密钥和数据。停止 WeKnora 与撤回知识不同：知识启用、版本切换与回滚由 Runtime 本地事务决定，远端删除异步执行。

## 固定版本与接口依据

镜像 tag 与 Docker Registry 清单摘要于 2026-10-21 核对并固定在 `compose.yaml`：WeKnora app / UI / docreader `v0.8.3`，ParadeDB `v0.25.11-pg17`，Redis `7.0-alpine`，Ollama `0.6.8`。升级需要重新核对接口和迁移后替换摘要，不使用 `latest`。

接口依据为 [WeKnora v0.8.3 源码](https://github.com/Tencent/WeKnora/tree/v0.8.3)：`internal/router/routes_auth_tenant.go`、`internal/handler/tenant.go`、`internal/handler/knowledge.go`、`internal/handler/session/qa.go` 及 `docs/swagger.yaml`。文档 ID 为搜索结果 `knowledge_id`，片段 ID 为 `id`；异步索引完成后还必须按原问题检索验证，再启用本地版本。
