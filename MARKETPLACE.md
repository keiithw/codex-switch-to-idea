# JetBrains Marketplace 首发资料

## 英文详情页草稿

**Name** · Codex Diff Review

**Summary** · Preview and review local changes from AI coding sessions in IntelliJ IDEA.

**Description**

Browse and review local code snapshots in IntelliJ IDEA. IDEA shortcuts Alt+Shift+B — Browse batches and file diffs Ctrl+Alt+R / Alt+Shift+R — Open the latest inline review for the current project F7 / Shift+F7 — Next / previous change in the diff viewer Ctrl+Alt+Shift+F11 — Open the current IDEA file in Codex with its selected lines or caret line Ctrl+Alt+Shift+P — Open Codex in the current IDEA project directory Windows companion listener shortcuts Alt+Shift+O — Open a file from the Codex preview in IDEA and jump to the hovered line when available Alt+Shift+D — Open the latest completed local batch as a directory diff With Codex Hooks Capture and preview edits automatically. Reviews are grouped by repository, chat and turn, and finalize in the background. The review actions use locally saved snapshots. Install the companion scripts and configure Codex Hooks

The plugin declares compatibility with IntelliJ platform builds 253 through 263.* on Windows. IDEA starts the installed O/D listener if needed and stops only the process it started. Install the companion scripts to capture snapshots from Codex hooks or another AI agent. Snapshots are stored locally and can contain source code. Follow the installation and agent integration guides to create and verify your first batch.

Join QQ group 1137378552 to report issues, share suggestions, and help improve the plugin.

欢迎加入 QQ 群 1137378552，反馈使用问题、提出建议，帮助我们改进插件。

## 发布操作

1. 确定发布者名称、支持邮箱、对外下载地址和许可证。有开源授权时填写源码链接。将下载入口添加到详情页，让 Marketplace 用户能取得配套脚本。截图使用临时测试项目。
2. 上传 `idea-inline-review/codex-batch-inline-review-0.4.25.zip`。配套下载提供工程发布包，里面包含脚本、源码和 Agent 指南。
3. 使用 Plugin Verifier 核对目标 IDEA 版本和内部 API 报告，再在干净 Windows 用户环境按接入文档走完验收。首次上传可用 Hidden 标记保留审核通过后再公开的选择。

- [首次上传](https://plugins.jetbrains.com/docs/marketplace/uploading-a-new-plugin.html)
- [审核标准](https://plugins.jetbrains.com/docs/marketplace/jetbrains-marketplace-approval-guidelines.html)
- [兼容性检查](https://plugins.jetbrains.com/docs/intellij/verifying-plugin-compatibility.html)
