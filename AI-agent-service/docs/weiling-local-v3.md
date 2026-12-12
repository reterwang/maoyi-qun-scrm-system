# Weiling local-v3 接入

> 本文记录历史 local-v3 迁移。当前 1.11.0 适配及回滚见 [weiling-1.11.0.md](weiling-1.11.0.md)。

当前源码入口 `weiling/` 使用本机提供的 `local-edition-v3-normal` 程序。
该包包含企微 5.0.0.6008、5.0.3.6005 的 Helper/Loader，默认选择 5.0.0.6008。
部署前需确认本机企微版本与 `WeComVersion` 和对应 DLL 一致。

## 适配方式

- 使用现有共享微灵、多账户管理器流程：API `18160`，回调 `http://127.0.0.1:18079/wecom`。
- 保持 HTTP 回调，`WeComUseWebSocket=false`。个人微信 TCP 为 `18065`。
- 完整携带 `dll/` 内程序依赖；新版 EXE 保持供应文件原始字节，不执行旧版 8061 → 9067 补丁。
- 旧版打包仍检查并应用旧端口补丁；未知格式直接报错。
- 打包默认从仓库 `weiling/` 读取，也可用 `-WeilingSource` 指定其他目录。
- 不复制源包的凭据、回调配置、日志和客户数据，生成共享模式配置和 SHA-256 文件清单。

独立准备程序目录（目标必须不存在）：

```powershell
py -3.12 scripts/prepare_weiling_bundle.py --source D:/dev/feishu/local-edition-v3-normal --target .build/weiling-candidate
```

新版使用共享模式；旧式每账户独立 EXE 的二进制端口隔离未验收，不应将新版当作已验证的独立实例模板。
此变更不修改数据库结构和账号绑定，也不更新独立 AI Runtime。

## 本机切换与回滚

2026-10-30，仓库 `weiling` junction 切换至 `.build/weiling-local-v3-20261030`。
旧 junction 保存在 `.build/weiling-link-before-v3-20261030`，原旧迁移包目录未覆盖。
用户提供的 `D:/dev/feishu/local-edition-v3-normal` 原始文件未修改。

回滚时先退出新版微灵，确认进程已退出，再将仓库 `weiling` junction 改名保留，
把 `.build/weiling-link-before-v3-20261030` 移回仓库 `weiling`，随后通过多账户管理器启动。
仅移动 junction 本身，不递归删除链接目标。不要同时运行新旧两版占用同一 API 端口。

历史迁移包的独立 Launcher 仍使用其旁边的旧微灵。源码入口的切换不代表所有历史包均已升级。
正常版供应说明注明启动会执行其原有开机自启及禁用企微更新逻辑；本次不改写这些供应程序行为。

## 本次验证结果

- 初始相关测试 89 passed；最终 bundle 测试 8 passed，管理器与 bundle 组合测试 41 passed。
- 全量运行 1302 passed、53 skipped，无失败；最后补充的配置覆盖、旧包命名与共享模式提示另行通过目标测试。
- 安全扫描、Python 编译、PowerShell 解析与 `git diff --check` 通过。
- 实际 staging 包 8 个文件哈希通过，新版 EXE 与供应 EXE SHA-256 一致。
- 正常模式微灵进程启动，18160 API 响应；现有 `probe_client_directory` 识别 1 个已登录账号。
- 自动审批检查以 `blocked by policy` 阻止源码管理器启动，故尚未验收 18079 回调和真实收发；没有完整重建或发布 SCRM 安装包。

从仓库手动打开源码多账户管理器：

```powershell
py -3.12 scrm_launcher.py --root D:/dev/feishu/AI-agent-service
```

在管理器确认企微账号后选择所需工作台。不要用历史迁移包里的 Launcher 验证此次源码接入。
