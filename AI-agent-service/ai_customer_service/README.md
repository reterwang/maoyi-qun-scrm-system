# Local AI Customer Service Runtime

第一阶段本地 AI 客服 Runtime。现有 Windows SCRM 通过 `http://127.0.0.1:18100/api/chat` 调用，不依赖 Dify。

## 本地测试模式

默认配置面向本地审核流程测试：`MODEL_MOCK_MODE=true`、`RAG_MOCK_MODE=true`，不会连接云端模型或 RAG；知识发布只写入 `outputs/approved_knowledge`，不会上传远端知识库。Runtime 仍只监听 `127.0.0.1:18100`。确认本地链路稳定后，再在未提交的 `.env` 中显式关闭 mock 并填写云端地址和凭证。

## Langfuse 可观测性

Runtime 可选向自建 Langfuse 上报请求 Trace、图节点 Span 和模型 Generation。上报使用后台队列，Langfuse 超时、拒绝或不可用不会阻塞客服回复；原 PostgreSQL Trace 仍是本系统的审计事实来源。

在未提交的 `.env` 中配置：

```dotenv
LANGFUSE_ENABLED=true
LANGFUSE_HOST=http://192.168.24.90:3000
LANGFUSE_PUBLIC_KEY=由 Langfuse 项目生成
LANGFUSE_SECRET_KEY=由 Langfuse 项目生成
LANGFUSE_ENVIRONMENT=production
LANGFUSE_CAPTURE_CONTENT=false
LANGFUSE_QUALITY_CONTENT=false
```

默认两个内容开关均为 `false`，只上报决策、耗时、错误、知识缺失、转人工结果和 token 用量，不上传客户问题、回复正文、历史消息或知识正文。`LANGFUSE_CAPTURE_CONTENT=true` 用于查看当前问题和最终回复；`LANGFUSE_QUALITY_CONTENT=true` 用于人工效果分析，会上传当前问题、自然语言意图结果以及有限长度的召回知识摘录，但仍不上传历史消息。内容开关只能在受控项目中按数据权限开启。

系统内「效果观测」按当前账号与绑定范围展示问题、AI 意图、最终回复和召回知识，并自动统计各知识源原始 Top1 相似度和检索工具调用成功率。意图准确率、知识召回率与回答准确率在业务完成标注前保持“待人工评审”，不生成推测百分比；报告可按最近 24 小时、7 天、30 天或全部时间导出为 Markdown。`/health` 的 `langfuse` 字段可查看是否配置、队列深度、Trace 丢弃数、Score 丢弃数和脱敏后的最近错误。

## 配置

复制 `.env.example` 为 `.env`。本地 mock 流程不需要模型、RAG 或云端上传凭证；只有切换到真实服务时才需要填写：

- `POSTGRES_PASSWORD`
- `DATABASE_URL` 中对应的密码
- `MODEL_TOKEN`
- `RAG_TOKEN`

密钥只保存在本机 `.env`，不要提交到 Git。

## WeKnora 增量知识

可保留现有 RAG，通过 WeKnora 保存审核后的新增知识和修订版本，按已验证账号的业务授权检索。默认关闭，不自动迁移存量知识或启用真实业务。

知识审核页支持按业务切换“旧知识库 / WeKnora / 双库过渡”，仅业务发布管理员可操作。部署文档记录已有服务器为 `192.168.24.143`，MCP 与当前 REST 适配仍需核验；迁移准备工具和切换说明见 [WeKnora 迁移](../docs/WEKNORA_MIGRATION.md)。

本机独立部署见 [WeKnora 部署说明](weknora/README.md)；版本发布、权限配置、迁移回滚及验证边界见 [接入交付记录](../docs/WEKNORA_INTEGRATION.md)。

## 转人工后生成内部草稿

设置 `SUPPORT_DRAFTS_ENABLED=true` 后，转人工不等待模型，后台生成回复建议与知识草稿；客服确认后进入原有待发布流程，不自动发送或发布。默认关闭，兼容原有人工回复入口。

操作、指标、迁移与回滚说明见 [草稿与知识沉淀](../docs/SUPPORT_DRAFT_WORKFLOW.md)。使用虚构数据查看效果可运行 `py -3.12 scripts/preview_support_drafts.py --apply`，需要说明中指定的专用临时数据库。

## 启动

```powershell
Set-Location C:\Users\admin\Desktop\wecom\ai_customer_service
docker compose up -d --build
docker compose ps
Invoke-RestMethod http://127.0.0.1:18100/health
```

## 知识审核日报播报设置

从 SCRM 打开知识审核，在审核面板顶部点击「播报设置」。可选择播报群、按名称或群 ID 筛选、刷新群列表、检查机器人群成员身份，设置每日开关、时间、时区和空日报开关。这里只配置群聊，不配置通知人。检查和保存都不发送消息。

群聊模式需在 **Runtime 服务器**环境中配置 `KNOWLEDGE_BROADCAST_APP_ID`、`KNOWLEDGE_BROADCAST_APP_SECRET`，重启 Runtime 后生效；不要将凭据填入浏览器或提交到仓库。应用需启用机器人能力，开通群信息读取（`im:chat:readonly` 或对应群读取权限）、群成员读取（`im:chat.members:read`）、机器人发消息（`im:message:send_as_bot`）权限并发布。将同一个应用机器人加入目标群。列表只包含应用机器人可访问的群；检查通过表示在群中，发送权限需在应用后台确认。

配置沿用现有知识审核身份校验，所有能够进入知识审核的用户均可读取或修改播报设置、枚举群聊和手动发送全局日报。配置属于此 Runtime 的全局设置，不是某个 SCRM 账号的独立设置，因此任一审核用户保存后都会影响所有实例。日报统一统计所有账号的真实会话审核结果，不包含模拟记录。每个统计日期仍共用一次发送记录；切换目标群不会重复自动发送。每天按所选时区播报前一天，错过时间不补发。关闭播报不依赖飞书连接，飞书故障时也可以停用。

兼容与回滚：首次启动自动创建 `knowledge_broadcast_settings` 单例表；未保存页面设置前继续使用原 `KNOWLEDGE_BROADCAST_*` 环境配置及 Webhook。保存后的非敏感配置持久化在 PostgreSQL，所有 worker 在每次轮询时读取，不需要重启。旧 Webhook 可在页面中继续选择，且不会和群聊方式同时发送。回滚旧版本时新表可保留，旧版本继续使用环境变量；已发送日期记录保留。此功能需要更新服务端 Runtime，仅替换本地 SCRM.exe 不会更新服务器页面。

## 运行测试

```powershell
docker compose run --rm ai-runtime python -m pytest -q
```

## SCRM 灰度开关

Runtime 验证完成后，在 `customer_service_config.json` 中设置：

```json
{
  "ai_reply_provider": "local_runtime",
  "ai_runtime_url": "http://127.0.0.1:18100",
  "ai_runtime_timeout_seconds": 60,
  "ai_runtime_fallback_provider": "local_rules",
  "manual_review_before_send": true
}
```

默认 `FORCE_MANUAL_REVIEW=true`，即使模型建议自动发送，Runtime 也会返回 `auto_send=false`。

## 电脑 B 一键部署

1. 将整个 `ai_customer_service` 文件夹复制到电脑 B。
2. 确认根目录 `.env` 已填写模型、RAG 和数据库配置。
3. 双击 `scripts\install_server.cmd`，允许管理员权限。
4. 按提示输入电脑 A 的局域网 IPv4 地址。

安装器会安装并启动 Docker Desktop、启用 OpenSSH Server、把项目部署到
`C:\AIService\ai_customer_service`、启动容器，并且只允许电脑 A 访问 Runtime
端口。主要参数集中在 `scripts\install_server.ps1` 顶部的 `USER_CONFIG` 中；
命令行参数会覆盖默认值。

首次部署时，如果 PostgreSQL 仍使用示例密码，安装器会自动生成本机数据库
密码并同步更新 `DATABASE_URL`；模型和 RAG Token 仍需提前放在 `.env` 中。

建议在路由器中为电脑 B 设置 DHCP 地址保留。脚本也支持 Windows 静态 IP，
但默认关闭，避免错误的网关或 DNS 配置导致电脑 B 断网。

安装窗口遇到错误时不会自动关闭，并会显示具体原因。完整日志保存在电脑 B 的
`C:\ProgramData\AIService\logs\install-*.log`。

## 生成完整离线包

在已运行 Docker 的电脑 A 上执行：

```powershell
.\scripts\build_offline_package.ps1 -Force
```

输出目录默认为 `C:\Users\admin\Desktop\AI_Runtime_Server_Package`，其中包含
Docker Desktop 完整安装程序、Runtime/PostgreSQL 镜像、项目和 `.env`。把整个
目录复制到电脑 B，双击 `INSTALL_ON_COMPUTER_B.cmd` 即可。该目录包含内部 API
密钥，只能在可信设备和公司局域网内保存、传输。
