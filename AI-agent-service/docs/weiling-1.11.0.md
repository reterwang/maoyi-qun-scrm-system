# 微灵 1.11.0 本地适配

供应来源：`D:/dev/feishu/Weiling-1.11.0-local`。原供应目录保持不变。
供应 EXE SHA-256：`58b6be329260d7c6f272c6d33bbbfd543ef02d2e06ce62470d0b60bef4fe6310`。

## 运行与打包

- 使用共享模式，HTTP API 为 `18160`，企微接口为 `/api/client/ExecCommand`，回调为 `http://127.0.0.1:18079/wecom`，个人微信 TCP 为 `18065`。
- `WeComVersion=5.0.13.6005` 使用 `dll/951a724492438030be27ba5f6461b352` 桥接，不要求不存在的同版本 Helper/Loader。
- 保留全部 DLL/EXE、根目录 `PersonalTcpBridge.exe` 及桥接 `build-info.json`。打包前验证桥接版本和核心/代理 DLL 哈希；缺失依赖直接失败。
- 旧版 Helper/Loader 和旧二进制端口补丁路径继续兼容。新版不修改 EXE 字节。
- `scripts/build_windows_package.ps1` 继续通过 `prepare_weiling_bundle.py` 打包；默认读取仓库 `weiling`，可用 `-WeilingSource` 覆盖。
- 干净打包只生成无凭据配置，不带日志或账号数据。本机切换在候选目录中保留旧配置字段，覆盖新版版本及共享连接参数；不要分发本机运行目录作为干净包。

准备干净运行包：

```powershell
py -3.12 scripts/prepare_weiling_bundle.py --source D:/dev/feishu/Weiling-1.11.0-local --target .build/weiling-1.11.0-clean
```

## 本机切换与回滚

源码候选目录：`.build/weiling-1.11.0-20261103`。
旧源码 junction 保留在 `.build/weiling-link-before-1.11.0-20261103`。
当前使用的迁移包中，旧 `程序/weiling` 保留为 `程序/weiling-before-1.11.0-20261103`。
历史归档包不覆盖。切换记录位于 `.build/weiling-1.11.0-adaptation`。

回滚前退出当前微灵并确认进程停止，将源码 `weiling` junction 改名保留，
把旧 junction 移回原处；同样将当前迁移包 `程序/weiling` 改名保留，
把 `程序/weiling-before-1.11.0-20261103` 移回 `程序/weiling`，再启动原入口。
只移动已核实的路径，不递归删除 junction 目标。新旧版不可同时占用相同端口。

无数据库结构迁移，不修改账号绑定、客户数据或独立 AI Runtime。
供应桥接元数据标注 `experimental_send=true`、`proxy_mode=load_only`，
静态校验和端口监听不能证明登录、注入及真实收发已通过，需单独验收。

## 2026-11-03 验证

- 相关测试：90 passed；全量测试：1514 passed、53 skipped。跳过项不作为验收通过。
- 已执行安全扫描、Python 编译及 `git diff --check`；独立只读审查无实证问题。
- 已切换源码 junction 和正在使用的迁移包微灵目录，并启动新版；HTTP 18160、个人 TCP 18065 有监听，18079 回调服务仍在。
- 新旧切换前后企微 `11035` 和个人微信 `Clients` 查询均可响应，在线账号数均为 0；未做真实发送。
- 两个入口均核对程序文件哈希。微灵启动会重写 `config.ini`，因此运行后的配置不再等于打包时哈希；运行配置仅检查必要连接参数，不据此声称程序损坏。
- 未重新构建 SCRM/Launcher EXE，未发布或合并；本次替换其外置微灵运行目录，打包脚本后续读取新版。
