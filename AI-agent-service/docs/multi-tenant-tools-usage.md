# SCRM 多租户工具使用指南

## 工具概览

补全了桌面账户管理器和两个运维入口工具:

1. **`Launcher.exe` / `scrm_account_manager.py`** — 创建、查看、启动和停止一一绑定的 SCRM/V0 实例
2. **`scrm_registry_cli.py`** — 租户/binding 注册管理工具
3. **`scrm_runtime_server.py`** — MultiTenantRuntime HTTP 服务

## Windows 桌面首版

直接运行 `Launcher.exe` 会打开多账户管理器。点击“新增账户”后填写账户名称、
`account_id`、数字 `client_id`，以及四个互不重复的本机端口：SCRM HTTP、微灵
HTTP、微灵 TCP、微灵内部 WebSocket。管理器会为该 binding 创建独立目录、SQLite、微灵副本和
`config.ini`，之后可按账户单独启动、停止或打开 SCRM。启动必须按以下顺序进行：

1. 选择账户并点击“启动 V0/微灵”。
2. 在该 V0/微灵窗口中连接对应的企微账号，确认填写的数字 `client_id` 与该客户端一致。
3. 返回管理器点击“启动 SCRM”。管理器会先调用只读账号探针 `11035`；只有 V0、企微和
   `client_id` 均就绪时才启动 SCRM，监听成功后自动打开该账户的页面。

“打开 SCRM”只会打开已经健康运行的实例，不会打开未监听的空地址。

### 共享 V0 模式（推荐用于同机多账号）

如果一台电脑上的 V0 本身能够挂载多个企微账号，应使用管理器的“新增共享 V0
账户”。每次只填写新的 SCRM 端口、Account ID 和 V0 `Client ID`，并复用同一个
`ExecCommand` endpoint。每个账户仍使用独立的 SCRM 目录、SQLite 数据库和监听端口，
但不会复制或启动第二个 V0。

共享 V0 的回调不能直接填任意一个 SCRM 端口。管理器会在本机启动一个回调路由器
（默认 `127.0.0.1:18079/wecom`），按回调 JSON 顶层的 `client` 字段查找唯一的
`(weling_id, client_id)` binding，再转发到对应 SCRM。必须把 V0 的 `CallbackUrl`
设置为该路由地址；未知 Client ID 会返回错误，不会回退到其他账号。

启动顺序为：

1. 手动启动一个 V0，并在其中连接多个企微账号。
2. 在管理器中为每个企微账号新增一个共享 V0 账户，分别填写它们的数字 `Client ID`。
3. 选择账户点击“启动 V0/微灵”（共享模式只启动/确认本地路由器，不会再开 V0）。
4. 确认 V0 的 CallbackUrl 指向 `127.0.0.1:18079/wecom`，再点击“启动 SCRM”。

旧的“新增账户”仍保留独立 V0 副本模式，适合已经验证过 V0 内部端口和注入隔离的
环境；它不等同于共享模式，也不应与同一 V0 endpoint 混用。

### 编辑和删除

选中账户后可以编辑显示名称和 V0 `Client ID`。编辑前必须停止该账户的 SCRM；
`Account ID`、SCRM 端口和 V0 endpoint 不在原地修改，因为它们分别决定本地目录、
进程坐标和共享路由。如需更换这些坐标，应新建账户并迁移数据。

删除账户需要二次确认，并会先停止 SCRM。独立 V0 模式会永久删除该账户的 SCRM/V0
目录、SQLite 数据库、配置、日志、binding、任务和审计记录；共享 V0 模式只删除
当前账户的 SCRM 数据，其他账户仍在使用的共享 V0、endpoint 和 Client ID 绑定会保留。
只有共享 V0 已没有任何其他 binding 时，管理器才会清理它的注册表记录和本地路由器。
删除操作不可恢复，删除前应先导出需要保留的业务数据。

每个账户的运行目录位于 `%LOCALAPPDATA%\AI-SCRM\multi-account\instances\`。
不要让两个账户复用微灵目录或端口。多账户托管实例不会触发 SCRM 原有的共享
微灵自动启动兜底。需要临时运行旧单账户模式时，可执行 `Launcher.exe --legacy`。

当前本地预览包关闭云端认证和 CloudSync；在 `scrm-admin` 的 binding-aware 版本
完成部署并回读 JWT `binding_id` 前，不应把本地预览状态描述为云端多账户验收完成。

客户维表投影与微灵联系人对账是独立结果：微灵不可用会记录对账异常，但不会再
阻止已经采集到本地的数据写入飞书 Base。

## 快速开始

### 1. 初始化 registry

```bash
python scrm_registry_cli.py init
```

默认位置:
- Registry DB: `~/.scrm/registry.db`
- 实例目录: `~/.scrm/instances/`

自定义路径:
```bash
python scrm_registry_cli.py --registry /path/to/registry.db --allowed-root /path/to/instances init
```

### 2. 注册第一个租户和管理员

```bash
# 注册租户
python scrm_registry_cli.py tenant-add tenant-a "转转测试租户"

# 注册管理员(记下 principal_id)
python scrm_registry_cli.py principal-add tenant-a tenant_admin
# 输出: {"principal_id": "abc123...", ...}
```

### 3. 创建第一个 binding(一键完成 scrm + weling + validate + bind)

```bash
python scrm_registry_cli.py binding-create \
  --tenant-id tenant-a \
  --listen-port 18881 \
  --weling-subject wecom-test-a \
  --weling-endpoint "https://qyapi.weixin.qq.com/cgi-bin/" \
  --weling-credential "your-corpid:your-secret" \
  --validation-key "随机密钥-务必记录" \
  --account-id "公司A账户ID" \
  --client-id "机器A标识" \
  --actor-id "abc123..." \
  --probe noop
```

**关键参数说明:**
- `--listen-port`: SCRM 实例监听端口,每个 binding 必须不同
- `--weling-subject`: 微灵实例唯一标识(如企微 corpid)
- `--weling-credential`: 微灵凭证引用,格式自定(建议 `corpid:secret`)
- `--validation-key`: 验证密钥,SCRM 启动时会用它回调验证身份
- `--probe noop`: 开发模式,跳过云端身份校验;生产用 `--probe http --validation-url https://your-scrm-admin.com/api/validate-weling`
- `--actor-id`: 操作人 principal_id(刚才 principal-add 返回的)

成功后输出:
```
✓ SCRM instance registered: ...
✓ Weling instance registered: ...
✓ Validation: ...
  ✓ directory_isolated
  ✓ db_isolated
  ✓ port_available
  ✓ identity
  ✓ credential_ref
✓ Binding created: binding-xxxxx
```

**记录 `binding_id`** — 后续启动实例时用。

### 4. 同机多开:创建第二个租户和 binding

```bash
# 第二个租户
python scrm_registry_cli.py tenant-add tenant-b "正式租户"
PRINCIPAL_B=$(python scrm_registry_cli.py principal-add tenant-b tenant_admin | jq -r .principal_id)

# 第二个 binding(端口 +1,避免冲突)
python scrm_registry_cli.py binding-create \
  --tenant-id tenant-b \
  --listen-port 18882 \
  --weling-subject wecom-prod-b \
  --weling-endpoint "https://qyapi.weixin.qq.com/cgi-bin/" \
  --weling-credential "corpid-b:secret-b" \
  --validation-key "另一个随机密钥" \
  --account-id "公司B账户ID" \
  --client-id "机器B标识" \
  --actor-id "$PRINCIPAL_B" \
  --probe noop
```

### 5. 列出所有 binding

```bash
python scrm_registry_cli.py binding-list
```

输出:
```
binding_id: binding-xxxxx
  tenant: tenant-a
  state: active
  scrm: 127.0.0.1:18881 @ /home/user/.scrm/instances/tenant-a/scrm-18881
  weling: wecom-test-a → https://qyapi.weixin.qq.com/cgi-bin/

binding_id: binding-yyyyy
  tenant: tenant-b
  state: active
  scrm: 127.0.0.1:18882 @ /home/user/.scrm/instances/tenant-b/scrm-18882
  weling: wecom-prod-b → https://qyapi.weixin.qq.com/cgi-bin/
```

JSON 格式:
```bash
python scrm_registry_cli.py binding-list --json
```

### 6. 启动 runtime 服务

```bash
python scrm_runtime_server.py --port 18880
```

输出:
```
SCRM Multi-Tenant Runtime Server
Listening on 127.0.0.1:18880
Registry: /home/user/.scrm/registry.db
Allowed root: /home/user/.scrm/instances

Endpoints:
  GET  /health        - Health check
  GET  /bindings      - List all bindings
  POST /start         - Start instance (principal_id, binding_id, command)
  POST /stop          - Stop instance (principal_id, binding_id)
  POST /dispatch      - Dispatch task (principal_id, binding_id, task_id)

Press Ctrl+C to stop.
```

**生产部署建议用 systemd/supervisor 托管这个进程。**

### 7. 通过 HTTP API 启动 SCRM 实例

```bash
curl -X POST http://127.0.0.1:18880/start \
  -H "Content-Type: application/json" \
  -d '{
    "principal_id": "abc123...",
    "binding_id": "binding-xxxxx",
    "command": ["python", "wecom_customer_service_demo.py"],
    "callback_url": "http://127.0.0.1:18880/callback"
  }'
```

成功返回:
```json
{
  "instance_id": "...",
  "pid": 12345,
  "manifest": {
    "base_dir": "/home/user/.scrm/instances/tenant-a/scrm-18881",
    "listen_port": 18881,
    "binding_id": "binding-xxxxx",
    "tenant_id": "tenant-a",
    ...
  }
}
```

### 8. 停止实例

```bash
curl -X POST http://127.0.0.1:18880/stop \
  -H "Content-Type: application/json" \
  -d '{
    "principal_id": "abc123...",
    "binding_id": "binding-xxxxx"
  }'
```

---

## 命令参考

### `scrm_registry_cli.py`

| 命令 | 说明 |
|------|------|
| `init` | 初始化 registry 数据库 |
| `tenant-add <tenant_id> <display_name>` | 注册租户 |
| `principal-add <tenant_id> <role>` | 注册操作员 |
| `binding-create ...` | 创建 binding(见上方示例) |
| `binding-list [--json]` | 列出所有 binding |
| `binding-inspect <binding_id>` | 查看 binding 详情 |
| `binding-pause <binding_id> <actor_id>` | 暂停 binding |
| `binding-resume <binding_id> <actor_id>` | 恢复 binding |

### `scrm_runtime_server.py`

| 端点 | 方法 | 说明 |
|------|------|------|
| `/health` | GET | 健康检查 |
| `/bindings` | GET | 列出所有 binding |
| `/start` | POST | 启动实例 |
| `/stop` | POST | 停止实例 |
| `/dispatch` | POST | 派发任务 |

---

## 与 scrm-admin 集成

当前 **scrm-admin(云端认证服务) 和 MultiTenantRuntime(本地编排) 是独立的**:

### scrm-admin 需要补的授权逻辑(见前面的"短期方案")

1. `apply()` 时写入 `users.binding_id`
2. `login()` 时校验 `users.binding_id == body.binding_id`

### 生产身份探针(HttpProbe)

当前 `--probe noop` 跳过身份校验,生产应该:

1. **scrm-admin 暴露验证端点**:
   ```python
   @application.post("/api/validate-weling")
   def validate_weling(body: dict):
       # 校验 weling_id + validation_key 是否匹配
       # 可以查内部表或调企微 API 验证 corpid
       return {"valid": True/False}
   ```

2. **registry CLI 用 `--probe http`**:
   ```bash
   python scrm_registry_cli.py binding-create \
     ... \
     --probe http \
     --validation-url "https://your-scrm-admin.com/api/validate-weling"
   ```

---

## 典型工作流

### 场景:一台机器跑测试环境 + 正式环境

1. **初始化**(一次性):
   ```bash
   python scrm_registry_cli.py init
   ```

2. **注册两个租户**:
   ```bash
   python scrm_registry_cli.py tenant-add tenant-test "测试"
   python scrm_registry_cli.py tenant-add tenant-prod "正式"
   ```

3. **创建两个 binding**(端口不冲突):
   ```bash
   # 测试环境
   PRINCIPAL_TEST=$(python scrm_registry_cli.py principal-add tenant-test tenant_admin | jq -r .principal_id)
   python scrm_registry_cli.py binding-create \
     --tenant-id tenant-test \
     --listen-port 18881 \
     --weling-subject test-corpid \
     --weling-endpoint "https://qyapi.weixin.qq.com/cgi-bin/" \
     --weling-credential "test-corpid:test-secret" \
     --validation-key "test-key-001" \
     --account-id "test-account" \
     --client-id "test-client" \
     --actor-id "$PRINCIPAL_TEST" \
     --probe noop

   # 正式环境
   PRINCIPAL_PROD=$(python scrm_registry_cli.py principal-add tenant-prod tenant_admin | jq -r .principal_id)
   python scrm_registry_cli.py binding-create \
     --tenant-id tenant-prod \
     --listen-port 18882 \
     --weling-subject prod-corpid \
     --weling-endpoint "https://qyapi.weixin.qq.com/cgi-bin/" \
     --weling-credential "prod-corpid:prod-secret" \
     --validation-key "prod-key-001" \
     --account-id "prod-account" \
     --client-id "prod-client" \
     --actor-id "$PRINCIPAL_PROD" \
     --probe noop
   ```

4. **启动 runtime 服务**:
   ```bash
   python scrm_runtime_server.py --port 18880
   ```

5. **客户端登录时传入对应 binding_id**:
   - 测试客服登录时传 `binding_id=binding-test-xxxxx`
   - 正式客服登录时传 `binding_id=binding-prod-yyyyy`

6. **客户端调 runtime API 启动实例**:
   ```bash
   # 测试环境
   curl -X POST http://127.0.0.1:18880/start -d '{"principal_id":"...","binding_id":"binding-test-xxxxx","command":["python","wecom_customer_service_demo.py"]}'

   # 正式环境
   curl -X POST http://127.0.0.1:18880/start -d '{"principal_id":"...","binding_id":"binding-prod-yyyyy","command":["python","wecom_customer_service_demo.py"]}'
   ```

**两个实例同时运行,端口 18881 vs 18882,数据库完全隔离。**

---

## 验证

两个工具已实测通过。

### 注册 CLI

- ✅ `init` 初始化 registry
- ✅ 注册 2 个租户 + 2 个 principal
- ✅ `binding-create` 一键完成 scrm 注册 → weling 注册 → validate(5 项检查全过)→ bind
- ✅ 同机多开:两个 binding 分别占用 18881 / 18882,目录互不重叠
- ✅ `binding-list` / `binding-inspect` / `binding-pause` / `binding-resume`

### Runtime HTTP 服务

用同进程线程化 server 实测(不依赖后台托管):

- ✅ `GET /health` → 200
- ✅ `GET /bindings` → 200,返回 2 个 binding
- ✅ `GET /nope` → 404
- ✅ `POST /start` 缺字段 → 400,错误信息明确
- ✅ **`POST /start` 用未授权 principal → 500 `FORBIDDEN: principal cannot access this binding`**(本地授权链生效)
- ✅ `POST /start` 用授权 principal → 200,真实拉起子进程(PID 51136,`alive: true`)
- ✅ 子进程实测打印出 `SCRM_TENANT_ID=tenant-a`,确认租户环境变量真的注入到了进程
- ✅ manifest 正确携带 `tenant_id` 和 `binding_id`
- ✅ `POST /stop` → 200,`alive: false`,PID 释放

### 生产托管注意

Windows Bash 下 `nohup` 行为与 Linux 不同,直接 `nohup ... &` 起不来。生产请用:
- Windows: NSSM / Windows Service / 计划任务
- Linux/Docker: systemd / supervisor /容器 entrypoint

不要依赖 shell 后台作业托管这个服务。

---

## 下一步(自动发现,留待下一版本)

当前需要**显式指定 binding_id**。自动发现需要:

1. **V0 暴露发现 API**:
   - V0 启动时监听 `http://127.0.0.1:<动态端口>/v0/info`
   - 返回 `{"corpid": "...", "endpoint": "...", "port": ...}`

2. **SCRM 启动时扫描**:
   - 遍历 `127.0.0.1:3000-4000` 探测 `/v0/info`
   - 匹配 corpid,自动选择对应 binding

3. **风险**:多个 V0 同时运行时可能误绑,需要额外的"绑定确认"机制。

**建议先用显式 binding_id 跑通流程,下一版本再迭代自动发现。**
# 局域网访问

多账户管理器创建的新 SCRM 实例默认监听 `0.0.0.0`，可被同一局域网的其他设备访问。管理器账户列表中的 SCRM 地址会自动显示本机局域网 IP（例如 `http://192.168.1.23:18080`），该地址就是其他设备应使用的访问地址。每个账户使用独立端口，因此多个 SCRM 可以同时运行。

首次使用时，需要在 Windows 防火墙中允许对应 SCRM 端口的入站 TCP 连接；如果网络配置为“公用网络”，应将当前网络设为“专用网络”或由管理员配置受限规则。旧版本已经创建的账户仍保持原有监听地址，需停止后在账户配置中迁移时才会改变。
