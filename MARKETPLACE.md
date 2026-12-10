# JetBrains Marketplace 首发资料

## 英文详情页草稿

**Name** · Codex Diff Review

**Summary** · Preview and review local changes from AI coding sessions in IntelliJ IDEA.

**Description**

Browse completed snapshots by batch and inspect file-by-file diffs before opening inline review. The batch chooser shows the repository, branch, and commit for each saved review. Use Alt+Shift+B to open the chooser, Ctrl+Alt+R for the current project’s latest batch (Alt+Shift+R is also available), and F7 to navigate changes.

The plugin declares compatibility with IntelliJ platform builds 253 through 263.* on Windows. IDEA starts the installed O/D listener if needed and stops only the process it started. Install the companion scripts to capture snapshots from Codex hooks or another AI agent. Snapshots are stored locally and can contain source code. Follow the installation and agent integration guides to create and verify your first batch.

## 发布操作

1. 确定发布者名称、支持邮箱、对外下载地址和许可证。有开源授权时填写源码链接。将下载入口添加到详情页，让 Marketplace 用户能取得配套脚本。截图使用临时测试项目。
2. 上传 `idea-inline-review/codex-batch-inline-review-0.4.16.zip`。配套下载提供工程发布包，里面包含脚本、源码和 Agent 指南。
3. 使用 Plugin Verifier 核对目标 IDEA 版本和内部 API 报告，再在干净 Windows 用户环境按接入文档走完验收。首次上传可用 Hidden 标记保留审核通过后再公开的选择。

- [首次上传](https://plugins.jetbrains.com/docs/marketplace/uploading-a-new-plugin.html)
- [审核标准](https://plugins.jetbrains.com/docs/marketplace/jetbrains-marketplace-approval-guidelines.html)
- [兼容性检查](https://plugins.jetbrains.com/docs/intellij/verifying-plugin-compatibility.html)
