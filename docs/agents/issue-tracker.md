# Issue tracker: Local Markdown

本项目的需求规格和任务保存在仓库内的 `.scratch/`，可纳入 Git 版本管理。

## 文件约定

- 每个功能一个目录：`.scratch/<feature-slug>/`。
- 需求规格：`.scratch/<feature-slug>/spec.md`。
- 实现任务：`.scratch/<feature-slug>/issues/<NN>-<slug>.md`，从 `01` 开始编号，每个任务一个文件。
- 普通实现任务在文件开头用 `Status:` 记录分流标签，标签见 `triage-labels.md`。
- 讨论和补充信息追加到文件底部的 `## Comments` 下。
- 初始化时不创建虚构任务；有具体需求后再创建相应目录和文件。

## 技能要求发布或读取任务时

- “发布到 issue tracker”：按上述约定创建或更新本地 Markdown 文件。
- “读取相关 ticket”：读取用户提供的文件路径；只有编号时，在对应功能目录内定位。

## Wayfinder 操作约定

仅在采用 Wayfinder 拆解大型或不确定工作时使用：

- Map：`.scratch/<effort>/map.md`，保留 Notes、Decisions-so-far 和 Fog。
- 子任务：`.scratch/<effort>/issues/<NN>-<slug>.md`，正文描述待解决的问题。
- 类型：文件开头用 `Type:` 记录 `research`、`prototype`、`grilling` 或 `task`。
- 执行状态：Wayfinder 子任务的 `Status:` 使用 `open`、`claimed`、`resolved`；与普通实现任务的分流标签分别解释。
- 依赖：用 `Blocked by: NN, NN` 记录；依赖任务全部为 `resolved` 时才解除阻塞。
- Frontier：从尚未认领、未解决且无阻塞的任务中，优先选择编号最小的任务。
- Claim：开始工作前先保存 `Status: claimed`。
- Resolve：在 `## Answer` 下追加结论，设置 `Status: resolved`，再将结论摘要和文件链接追加到 Map 的 Decisions-so-far。
