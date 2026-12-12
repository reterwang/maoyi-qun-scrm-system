# AI Runtime 服务器连接与部署约定

本文件补充 `C:\project1\AGENTS.md`，不替代根目录约定。连接方式及部署位置于 2026-12-10 核实；后续操作前仍需确认实际连接状态和目标容器。

## 服务器与登录路径

- Runtime 服务器：`192.168.24.70`，Linux，主机名 `tjtx168-24-70`（完整名称 `tjtx168-24-70.zhuanos.com`）。
- 堡垒机：`rig.zhuanos.com`，登录用户 `linsenxuan`。
- 堡垒机中的目标选择：`work@192.168.24.70`。
- 已验证的管理路径为：本机 WSL → 堡垒机 SSH → 密码及按需动态认证 → 目标服务器。HTTP 可直连不等于 SSH 可直连；不要把堡垒机交互入口擅自当作普通 `ProxyJump`。
- 本机现有 `id_ed25519` 私钥此前未获堡垒机接受；不要假定可以免交互登录，也不要套用 `10.238.123.62` 的 `Administrator` 私钥连接方式。

## 用户登录与共享终端

本机使用 WSL 发行版 `Ubuntu-24.04`，共享会话名为 `airuntime70`。代理通过同一个 tmux 会话复用用户已完成认证的远端终端。

1. 用户在本机 PowerShell 或 Windows Terminal 中接入共享会话：

   ```powershell
   wsl.exe -d Ubuntu-24.04 -- tmux attach -t airuntime70
   ```

   仅当会话不存在时创建：

   ```powershell
   wsl.exe -d Ubuntu-24.04 -- tmux new-session -s airuntime70
   ```

2. 若共享终端停在本机 WSL 提示符，例如 `admin@ZZ-20261102BIBG:/mnt/c/project1$`，执行：

   ```bash
   ssh -o ServerAliveInterval=30 linsenxuan@rig.zhuanos.com
   ```

   用户直接在终端完成密码和当次动态口令认证；不要让用户把这些内容发到聊天中。

3. **只有堡垒机出现 `INPUT:` 提示后**，才输入：

   ```text
   work@192.168.24.70
   ```

   它是堡垒机的目标选择文本，不是本机 shell 命令。在本机 `$` 提示符直接输入会报 `command not found`。

4. 进入成功后提示符类似：

   ```text
   [work(linsenxuan)@tjtx168-24-70 ~]$
   ```

   用户告知已进入后，代理先确认共享终端状态，再继续已获授权的任务。用户可保持窗口打开，也可按 `Ctrl+B`、松开后按 `D` 脱离 tmux；不要用 `exit` 代替脱离。

## 代理复用规则

- 使用本机 Bash 工具调用 `wsl.exe -d Ubuntu-24.04 -- ...`，通过 `tmux capture-pane` 观察、`tmux send-keys -l` 和单独的 `Enter` 提交命令。已有认证会话不要求用户重复登录。
- 先确认 pane 在目标服务器 shell，且没有其他命令运行。停在密码、动态认证、`INPUT:` 或其他交互提示时，不发送部署命令，也不盲目重发上一次命令。
- 如堡垒机断开、终端退回本机，先向用户说明需要重新认证，再按上述流程恢复；保活参数不保证会话永不过期。
- 观察终端只取必要范围，不回显或保存认证记录、密码、动态口令、令牌及私有配置；认证过程中优先只判断所处阶段。
- Git Bash 会转换传给 Windows 程序的路径。调用 `wsl.exe` 并传入 `/mnt/c/...` 脚本参数时，使用 `MSYS_NO_PATHCONV=1`，例如：

   ```bash
   MSYS_NO_PATHCONV=1 wsl.exe -d Ubuntu-24.04 -- python3 -I /mnt/c/project1/<本机脚本路径>
   ```

- 不绕过堡垒机认证，不复制用户私钥或动态口令到远端。共享终端只用于当前明确授权的目标和操作。

## 当前 Runtime 端口与部署位置

| 端口 | 用途 | 部署位置／容器 |
|---|---|---|
| `18100` | 原有主 Runtime | `ai-customer-runtime-ai-runtime-1` |
| `18101` | 原有预览 Runtime，经网关访问 | `leef3-review-preview-gateway` → `leef3-review-preview-runtime` |
| `18119` | 当前本地工程已部署的实例，最近更新了工作台状态反馈 | `/home/work/airuntime-18119/payload`；项目 `airuntime-18119`；文件 `compose.18119.yaml` |
| `12120` | 此前 JPEG 校验修复的独立实例 | `/home/work/airuntime-12120/payload`；项目 `airuntime-12120`；文件 `compose.12120.yaml` |

- 服务基址为 `http://192.168.24.70:<端口>`；常用入口为 `/health`、`/test`、`/traces`。
- `18119` 应用容器为 `airuntime-18119-runtime-1`，数据库容器为 `airuntime-18119-postgres-1`。现有主模型并发配置为 8；升级时保留服务器私有配置，不用本机 `.env` 覆盖。
- `18119` 历史图片已迁入持久卷 `airuntime-18119_media`，挂载到 `/srv/airuntime18119/data`；数据库、知识输出和媒体均需保留。
- `18119` 最近一次升级与回退说明：`/home/work/airuntime-18119/releases/20261210T115607Z/UPGRADE-RUNBOOK.md`。后续升级应记录各自的新发布目录，不把该路径视为永远最新。

## 操作边界与最小检查

- 连接方式记录不是长期部署授权。未经当前任务明确授权，不部署、不重启、不修改其他服务，不改变服务器权限，也不发送真实消息。
- 替换某端口只操作对应 Compose 项目和 Runtime 服务。更新 `18119` 不触碰 `18100`、`18101`、`12120`，不顺带重启数据库；明确使用项目名、Compose 文件和服务名，避免在未知目录执行无目标的 Compose 命令。
- 替换前记录相关容器 ID、启动时间、重启次数，备份数据库和部署文件，保留旧镜像；检查并保存容器内尚未持久化的文件。
- 运行配置使用服务器已有私有文件；不要打印 `runtime.private.env`、`database.private.env`，不要把凭据放进镜像或日志。Compose 检查使用 `config --quiet`，避免展开输出真实值。
- 示例：只读查看 `18119` 状态：

   ```bash
   docker compose -p airuntime-18119 \
     -f /home/work/airuntime-18119/payload/compose.18119.yaml ps
   ```

- 验证以本次改动的实际功能和最小定向检查为准；不默认全量测试或并发压测。反馈接口验收仅使用合成数据，不把接口接收成功说成工作台已自动回传或消息已真实送达。
- 不使用 `docker compose down -v` 作普通停止或升级方式，不自动提交或推送本地改动。
