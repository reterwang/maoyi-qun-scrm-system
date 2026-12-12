# AI-agent-service 精简开发工程

来源：C:/project/AI-agent-service，基线 86e042c，保留 Windows 原生弹窗功能（1.0.87 构建所用应用源码）。这是开发源码，不是完整安装包。

## 范围

保留 SCRM 主程序和模块、SQL schema、Runtime 应用/提示词/skills、Admin及静态资源、构建与运维脚本、依赖声明、必要功能文档。排除旧 .git、测试脚本、历史交接资料、压缩包、迁移包、EXE/DLL、环境、缓存、日志、数据库和真实配置/凭据。旧测试和历史完整保留于原 project；部分保留文档中的测试路径为历史描述。

同级 ../ai_customer_service 是以18101容器源码提取结果为起点的独立Runtime工程，已有后续本地修改，本轮最终结果反馈接收端也位于该工程；本目录 ai_customer_service 是随原SCRM仓库提供的源码，不能据此认定与实际Runtime服务代码完全一致。SCRM默认连接 http://192.168.24.70:18119；工作台不自动启动Runtime。

## 开发启动

使用 Python 3.12，安装 requirements.txt。复制 source-debug-config.example.json 到一个新的独立数据目录并命名 customer_service_config.json，设置环境变量 SCRM_BASE_DIR 指向该目录、SCRM_DB_PATH 指向其中 customer_service.db，再运行 python wecom_customer_service_demo.py。默认调试端口18090，打开 http://127.0.0.1:18090/dashboard。调试模板关闭自动接待，发送模式dry_run，不接真实微灵。不要导入旧账号数据库或DPAPI文件。

源码运行、打包程序的默认值及三个配置模板均使用 ai_runtime_url=http://192.168.24.70:18119。源码运行时已存在实例优先使用自身保存的配置：若仍连接旧服务，在工作台“系统设置”中将AI Runtime地址改为 http://192.168.24.70:18119 并保存即可热加载。打包版保留原有启动覆盖机制：包内模板的Runtime地址会在启动时覆盖实例中的该字段，因此使用本模板重新打包的程序启动时也连接该服务。模板中部署专用的飞书目标和共享更新路径已清空，实际使用时另行配置。

## 消息处理起始时间

`customer_service_config.json` 的 `message_processing_start_time` 指定固定处理边界，例如 `"2026-12-10T12:00:00+08:00"`。此时刻及之后发送、通过原有去重和接待开关的回调消息会正常处理，即使早于本次启动；更早的消息仅入库作上下文，不触发 AI、未读或通知。设置保留到下次启动，不被包内默认值覆盖；基础设置也可修改并立即保存生效。未带时区的时间按北京时间解释，留空时沿用每次启动时刻为边界。

这个配置不会主动补拉或重放数据库中已经处理的消息，仍依赖渠道回调；原消息 ID 去重继续生效。

## 工作台会话提示

`客户消息未查看` 表示本浏览器尚未显示该会话的新入站消息。打开对应会话、消息成功加载且页面可见并获得焦点后消除；仅刷新会话列表、后台标签页或消息加载失败不会消除。查看水位保存于本浏览器的本地存储，使用消息入库序号区分同一秒的新消息，沿用上述消息处理时间边界。会话列表保留待确认，不再显示未回复、失败或 private/group/unknown 类型徽标；顶部不再显示审核地址。

`对方未读` 按会话循环切换：我方真实发送文本、图片或群 @ 消息成功后显示，收到对应会话的“已读上报”后隐藏，再次发送时重新显示。企微客户端直接发送的消息也通过出站回调更新；打开工作台会话、客户发来新消息均不消除此状态。模拟发送和发送失败不触发，已关联的发送回显及重复消息不重复触发。状态保存在本机数据库 `conversation_peer_read_state`，与本浏览器的“客户消息未查看”分别计算。

渠道“已读上报”同时去重保存到本机数据库 `channel_read_receipts`，不作为普通聊天消息、不触发 AI 或通知，也不进入 Runtime 反馈。按回调中的 `conversation_id`（或 `room_conversation_id`）清除对应会话的提示，不要求匹配某条发送消息；缺少会话标识的上报仅留存。

定向离线验证：`scripts/verify_conversation_visibility.py` 使用合成消息、临时 SQLite 和提取的前端函数检查查看水位、发送／已读循环、界面标签和本地回执保存，不导入或启动完整应用。可用 `--serve --port 18096` 启动仅含合成数据的页面预览。

## AI 回复最终结果反馈

工作台将新生成建议的接收、原样采用、编辑采用、人工输入、驳回和实际发送证据写入本地 `runtime_reply_feedback_outbox`，后台调用生成时对应 Runtime 的 `POST /api/reply-feedback`。草稿来源固定到开始操作时的回复记录与 Trace，编辑后附图、后台转人工草稿也保留关联；没有建议的人工输入独立留档，不强挂最近一条 Trace。

接口成功与渠道回显分别记录，回显不代表客户已读。超时及中断保留结果未知，图文部分成功单独标记；重复回调与反馈重试不重发客户消息。Runtime 暂不可用时反馈保留到恢复后重试。旧记录不推断采用结果；没有明确关联的工作台外消息保留未关联。反馈不会自动发布知识。

本地离线检查：`scripts/verify_runtime_feedback.py` 使用 AST 提取、临时 SQLite 和本机模拟 HTTP，不导入完整工作台，不接真实渠道。支持 `--scope module|workbench|all` 与 `--cases`。部署需同时更新工作台和同级独立 Runtime；当前源码修改不表示线上已生效。

## 构建与外部组件

安装 requirements-build.txt，使用 scripts/build_windows_package.ps1 显式指定 -Version，勿使用脚本历史默认版本。推荐标准Windows Python（含Tcl/Tk）；原脚本不兼容Miniforge Tcl/Tk布局，需另做构建环境适配。脚本按固定SHA256下载SILK解码器。微灵是外部第三方组件，用 -WeilingSource 指定已有组件目录，或者 -SkipWeiling 仅生成程序；不把微灵EXE/DLL提交进代码库。仅替换桌面SCRM.exe的部署指南见部署指南.txt。

## 管理与验证

未复制或初始化Git，未提交或推送。SOURCE-PROVENANCE.json包含源文件哈希、精简清单及模板调整。应用源码与来源逐文件校验；本次仅进行必要静态检查与隔离启动验证，不重复全量回归。不安装依赖、不改桌面部署、不操作远端服务。
