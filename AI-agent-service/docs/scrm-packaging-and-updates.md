# SCRM 打包、登录和更新约定

当前鉴权与中心同步服务已部署为 `scrm-admin:0.2.0`，客户端当前构建为 `AI-SCRM 1.0.53`，一键更新功能自 `1.0.51` 起提供。管理后台账号列表支持审核、拒绝、停用、启用、解绑设备和重置密码；重置密码后用户下次登录必须使用新密码。

## 运行边界

- 首次安装包：`SCRM.exe`、`Update.exe`、`Launcher.exe`、`StartWeiling.bat`，以及 `weiling/` 下的微灵 EXE、DLL、`config.ini`。
- `Launcher.exe` 默认先拉起微灵再启动 SCRM。即使旧安装通过在线更新只替换了 `SCRM.exe`，新版 SCRM 在真实主动加人配置启用且微灵未就绪时也会在进程启动时拉起一次；调度循环不会重复拉起或请求提权。
- SCRM 的运行数据库、配置、日志和 DPAPI 授权状态写入 `%LOCALAPPDATA%\AI-SCRM`；安装包不包含线上数据库、令牌或管理员初始密码。
- 微灵只随首次安装和完整安装包发布，不参与 SCRM 的自动更新。
- 当前微灵本体仍可能因 `.NET HttpListener` 监听失败而启动后退出；手动入口只负责启动并显示失败提示，不代表该本体故障已经修复。
- 冻结包默认连接 `http://192.168.24.70:18880`。正式 IP HTTPS 上线后，只改打包配置里的地址并重新构建。
- 冻结包的 AI Runtime 默认连接 `http://192.168.24.70:18119`；包内模板会在启动时覆盖实例中的 Runtime 地址。

## 客户数据同步

- 登录成功后，客户端每 30 秒扫描本机业务表的增量变化，批量上传到鉴权服务的 `/api/sync/batch`；断网或服务器不可达时保留本地同步状态，恢复后自动重试。
- 服务端按账号、绑定设备、本地表名和主键幂等保存，重复上传不会产生重复记录。管理员可通过 `/api/admin/sync/summary` 和 `/api/admin/sync/rows` 查询汇总与原始 JSON 数据。
- 同步范围包括会话、消息、回复结果、回复审核、反馈标注、商户诉求、群成员、质检结果和媒体元数据。`settings`、DPAPI 登录状态、密码、Token、本地文件路径和媒体解密材料不会上传。
- 图片消息在本地入库后自动通过微灵 11170/11171 持久化到本地媒体目录；`media_files` 记录消息 ID、路径、大小、哈希和下载状态。聊天 CSV 直接写入图片的 `file:///` 本地链接，不生成 ZIP；完整 AI 节点 Trace 已由服务器 Runtime 写入 PostgreSQL，并通过回复记录里的 `trace_id` 关联。
- 本地媒体默认保存到 `%LOCALAPPDATA%\AI-SCRM\media`（源码模式为 `SCRM_BASE_DIR\media`）；可用 `media_directory` 指定其他目录。启动时默认补偿最多 100 条历史失败或缺失图片，可用 `media_retry_startup_limit` 调整。

## 账号与设备

客户端只收集用户名和密码，申请时自动带上本机设备标识。管理员在 `http://192.168.24.70:18880/admin` 审核申请；一个账号同一时间只允许绑定一台电脑。未审核账号只能申请/登录页，不能打开工作台或调用业务 API。

登录令牌为 Ed25519 签名，生命周期 72 小时，`refresh_after` 为 24 小时。客户端后台续签；服务器不可达时允许继续使用到令牌过期，服务器返回禁用/撤销后立即清理本地授权状态。

## 每次发布

1. 使用 `scripts/build_windows_package.ps1 -Version 1.0.53` 生成完整安装包和 `scrm-update-1.0.53.zip`；后续版本替换命令中的版本号。
2. 把更新 ZIP 发布到 GitHub Releases。`scripts/publish_scrm_release.ps1` 使用 `-GithubToken` 或环境变量 `GITHUB_TOKEN`，在 `reterwang/AI-agent-service` 创建/复用 `v<版本号>` Release，上传 ZIP，计算 SHA-256，并把 GitHub 下载地址、哈希、版本和更新说明写入 SCRM Admin；不再依赖 zzcli。
3. 客户端登录后会静默检查更新，也可以点击“检查更新”。发现新版本后同一按钮变为“确认更新”；确认后客户端从服务端审核的 GitHub Release 地址下载并校验 SHA-256，然后启动 `Update.exe`。更新器等待 SCRM 进程退出，只替换 `SCRM.exe`，旧文件保留为 `SCRM.exe.previous` 以便回滚。
4. 若更新器失败，删除新 `SCRM.exe` 并把 `SCRM.exe.previous` 改回 `SCRM.exe`，再启动 `Launcher.exe`。微灵目录不会被更新器触碰。

## 本地验证

```powershell
$py = Join-Path $env:TEMP 'codex-scrm-admin-venv\Scripts\python.exe'
& $py -m unittest .\scrm_admin\tests\test_admin.py .\scrm_admin\tests\test_client_auth.py .\test_scrm_local_auth.py .\test_scrm_updater.py -v
```
