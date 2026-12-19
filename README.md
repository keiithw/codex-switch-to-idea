# Codex Switch to IDEA

Windows 本机工具，支持从 Codex 预览跳转到 IntelliJ IDEA，并在 IDEA 中逐块审查保存的代码改动批次。

<a id="live-follow"></a>

欢迎加入 QQ 群 1137378552，反馈使用问题、提出建议，帮助我们改进插件。

## 实时跟随与钩子升级

0.4.28 在同一回合累计显示补丁和 Shell 写入的差异，批次列表默认隐藏空批次。钩子按目录合并 Git 仓库查询，并在同一次写入前回调中复用查询结果。可选的 Codex 差异存储实验能减少 SQLite 临时快照。

0.4.27 批量读取 Git 基线，缩短跨仓库并发时的数据库写锁持有时间。冲突文件保留已采集的差异供审查。已确认归属的改动可按块撤销，目标行重叠且范围可定位时可使用 IDEA 三方合并。

0.4.24 按仓库、会话和回合独立审查，并修复同回合工具重叠的冲突误报。0.4.21 增加 Pending 批次强制收尾按钮。0.4.20 在 Marketplace Overview 中提供中英文能力说明。0.4.19 支持 Codex 的 `apply_patch` 和终端写入（含 PowerShell、Python）。终端写入返回时，钩子保存当时的文件内容，后台生成预览，IDEA 随后高亮本次变更。已识别的只读命令直接跳过快照处理，包括简单的 PowerShell 读取接 Select-Object -First 或 -Last。用 F7 / Shift+F7 在同文件不同位置及多个文件之间导航。批次录制中禁用 √ 和 ×，正式快照生成后恢复审查操作。

1. 下载并解压最新 GitHub 仓库 ZIP，在该目录执行 `.\Install.ps1`，一次更新配套脚本并合并所需 Hooks。
2. 在 Codex Settings → Hooks（CLI 为 `/hooks`）检查信任状态。Codex 提示有新增或更新的命令时，审阅后信任。
3. 在 IDEA 通过 Marketplace 更新到 0.4.28，或从磁盘安装本版 ZIP，然后重启。打开同一个 Git 项目，让 Codex 做一次小修改，确认实时预览和回合结束后的审查均可用。

终端预览在命令返回后比较文件内容。忽略规则排除的未跟踪文件和命令返回后才发生的后台写入不在实时预览范围内。

## AI 接入

把 [Agent 接入指南](AGENT-INTEGRATION.md) 交给 Codex 或其他 AI。指南包含可复制的安装提示、临时 Git 仓库验收步骤、Start / Finish / Open 命令和文件结构。

在 IDEA 按 **Alt+Shift+B** 打开批次预览。左侧选择批次和文件，右侧显示差异。**Ctrl+Alt+R** 打开当前项目的最新行内审查。

## 安装

1. 下载仓库 ZIP 并解压到固定目录，例如 `C:\Tools\CodexSwitch2IDEA`。
2. 在解压目录打开 PowerShell，运行下方安装命令。安装器会配置全局生命周期 Hooks，并创建 O/D 监听的登录自启项。
3. 在 IDEA 的 Marketplace 安装 Codex Diff Review 0.4.28，或从磁盘选择 `idea-inline-review/codex-batch-inline-review-0.4.28.zip`，然后重启 IDEA。
4. 在 Codex 打开 Settings → Hooks，或在 CLI 输入 `/hooks`，审阅并信任本工具的新命令。首次安装及命令更新后都需要确认信任，再重新开始一轮任务验证。
5. 安装器会自动执行安装检查。完成信任和重启 IDEA 后重新运行检查，并按 [安装后检查流程](INSTALL-CHECK.md) 完成功能验收。报告中的 PENDING 需要继续处理。

需要 Windows PowerShell 5.1、Python 3.10+、PowerShell 7、Git 和 IntelliJ IDEA。请确保 `python.exe`、`pwsh.exe` 和 `git.exe` 在 PATH 中可执行。插件声明支持 IntelliJ 平台构建 253 至 263.*。已在 IDEA 2025.3.3 和 2026.1 编译验证，并在 IDEA 2025.3.3 实测插件自动拉起监听器。

安装命令：

```powershell
.\Install.ps1
# 自定义 Codex 主目录时也可显式指定：
# .\Install.ps1 -CodexHome 'D:\CodexHome'
```

Hooks 默认写入 `%USERPROFILE%\.codex\hooks.json`；设置了 `CODEX_HOME` 时使用该目录，也可以通过 `-CodexHome` 指定。运行脚本和批次统一放在 `%LOCALAPPDATA%\CodexSwitch2IDEA`。

安装器备份已有 hooks.json，合并本工具的处理器并保留其他 Hooks；重复安装更新本工具的配置。快照处理命令会在同步回调中等待基线完成，避免代码先写入。Hooks 的信任由 Codex 管理，安装器不会代替用户信任命令。

Marketplace 更新的是 IDEA 插件。配套脚本和 Hooks 通过 GitHub 包里的 `Install.ps1` 更新，钩子条目由安装器统一配置。实时审查仍使用 `PreToolUse`、`PostToolUse` 和回合结束事件，Shell 写入仍捕获前后快照。

需要试用 Codex 差异存储时，安装后运行以下命令。钩子会尝试读取 `apply_patch` 的会话差异，校验失败或记录缺失时使用完整快照。该选项不增加钩子，删除开关文件即可关闭。

```powershell
$flag = Join-Path $env:LOCALAPPDATA 'CodexSwitch2IDEA\experimental-codex-diff'
New-Item -ItemType File -Path $flag -Force
```

旧版迁移：本版本通过 Hooks 记录批次，安装器不再写入 AGENTS.md。此前安装过规则的用户，请备份全局 AGENTS.md，并删除其中的 `项目代码改动批次自动记录` 一节，或删除 `codex-switch-to-idea:batch-recording:start/end` 标记之间的旧规则段，避免代理再次手动启动同一仓库的批次。

信任后先做一次小改动，等所有参与写入的聊天结束，在 IDEA 按 Ctrl+Alt+R 查看新批次。如果 Hooks 列表没有刷新，可重启 Codex 后检查配置来源、命令和信任状态。

## 可选的 Ding 完成通知

先安装并登录 DWS，再运行：

```powershell
.\Install.ps1 -EnableDing
```

安装器读取 DWS 当前账号，配置应用内 DING 给登录用户本人。会话每轮正常 `Stop` 时发送“Codex 会话《标题》本轮已完成”，按会话 ID 和回合 ID 去重。中断和会话关闭不发送完成通知，发送状态不明确时不自动重发。该新通知命令也需要在 Codex Hooks 界面审阅并信任。

标题优先读取本机 Codex 状态库，读取不到时使用会话 ID；状态库结构变动可能影响标题识别。个人接收人配置只保存在安装目录，发送命令读取 DWS 的现有登录态。更新安装时省略 EnableDing 会保留已有通知配置。

## 快捷键

| 快捷键 | 使用位置 | 功能 |
|---|---|---|
| Alt+Shift+O | Codex / ChatGPT 桌面端 | 打开预览文件，尽可能跳到鼠标悬停的源码行 |
| Alt+Shift+D | Codex / IDEA | 打开最近完成的本机批次，显示 before / after 对比窗口 |
| Alt+Shift+B | IDEA | 打开批次列表并查看文件差异 |
| Ctrl+Alt+R / Alt+Shift+R | IDEA | 直接开始审查属于当前项目的最新批次 |
| Ctrl+Alt+Shift+F11 | IDEA | 在 Codex 桌面端打开当前文件，带上选中行范围或光标行 |
| Ctrl+Alt+Shift+P | IDEA | 以当前项目目录为工作目录打开 Codex 桌面端 |
| F7 / Shift+F7 | IDEA 差异窗口 | 下一处 / 上一处差异 |

O 和 D 由后台脚本监听，安装后登录 Windows 自动启动。运行中退出时暂不自动拉起。先启动 IDEA，再使用跳转功能。

R 由 IDEA 插件提供。优先使用 Ctrl+Alt+R，Alt+Shift+R 也可用作备用键，可能与 IDEA 的 Rerun Tests 共用。IDEA 启动时会启动已安装的 O/D 监听器，或复用正在运行的监听器。IDEA 退出时只停止自己启动的监听器。Windows 登录自启仍可使用。

## 行内审查

绿底显示当前代码，红底显示旧代码，按钮位于差异下方。

- ← / → 在批次内跨文件浏览。
- ✓ 保留当前改动并标记已审，自动进入下一处未审。
- × 回撤当前改动，自动进入下一处未审。
- 所有块处理完成后工具栏消失。
- Completed 表示本次审查已处理的块数。
- 内容与批次结束快照不一致时显示只读快照。代码发生后续编辑时，回撤会检查匹配情况。
- 0.4.4 在打开源码和执行 × 前检查分支及结束时的 HEAD。切分支或后来提交后，旧批次转为只读快照；缺少版本信息的旧批次同样只读。标记为分支冲突的批次不能用于正常审查。
- 文件新增、删除支持文件级回撤。原型按 UTF-8 文本恢复删除文件，原字节、换行和特殊编码不保证原样恢复。
- 审查状态目前保留在当前会话内，重新打开批次会重新开始。

## 批次如何生成

`UserPromptSubmit` 不加入写入列表。`PreToolUse` 按目标文件所属的 Git 仓库建立或加入批次。一个会话修改多个仓库时，每个仓库各有一个批次。已识别的只读 Shell 命令跳过快照，Codex 内部目录默认排除。

Shell 命令按会话选定的仓库取快照。未设置时，使用命令工作目录所属的 Git 仓库。从 dev3 一类多仓库父目录发起 Shell 写入时，请先指定这条命令可能写入的仓库。会话 ID 可从 Codex 聊天链接取得。只传会话 ID 可清除选择。

```powershell
python -X utf8 "$env:LOCALAPPDATA\CodexSwitch2IDEA\codex-batch-hooks.py" --select-repositories "<会话ID>" "E:\project\fresh\dev3\call_dev3" "E:\project\fresh\dev3\miyi_dev3"
```

IDEA 批次列表在批次名称旁显示快照所属仓库的完整路径，包括 Pending 批次。

批次按仓库、会话和回合独立记录。每次写入只累积该回合配对的写前与写后内容。并行工具可能写到同一文件、写入前后内容无法连续对应，或工具缺失结束记录时，相关路径标记为归属冲突。Stop 将本回合的批次移入收尾队列，后台生成审查结果。旧版共享批次在同仓库的首次新版写入前固定结束树。

查看活动批次和会话列表：

```powershell
python -X utf8 "$env:LOCALAPPDATA\CodexSwitch2IDEA\codex-batch-hooks.py" --status
```

批次关闭后，回到对应 IDEA 项目按 Ctrl+Alt+R 开始审查。相同仓库里的人工编辑也可能进入该时间段的快照。空改动批次不替换最新可审查结果。启用 Hooks 后不要再为同一仓库手动 Start / Finish。

Pending 批次确认其他参与会话已结束后，可在 IDEA 批次列表强制收尾。新版批次强制收尾只使用已经记录的本回合改动，后台生成审查结果。旧版共享批次使用当前仓库状态固定结束树。批次存在脚本旁的 `review-batches`。其中包含源码快照，应留在本机。共享批次由 Hooks 的参与列表决定，与 Codex Last turn 的范围可能不同。Git 子模块和特殊编码未完整验证，暂存区内容不会作为独立审批对象。

大量文件通过 NUL 分隔的标准输入导出，避免 Windows 命令行长度限制。Finish 会先保存 `pending-finish.json` 固定结束树，导出失败后的重试复用这份结束内容。旧版失败批次没有保存结束树时，首次修复重试只能使用原基线与重试时的工作区内容。

分支边界：基线和结束内容记录分支名、HEAD。独立的 `git switch` 或经确认的分支 checkout 不触发代码基线；第一次真正编辑前才捕获。批次期间切分支、重写历史或缺少旧版分支信息时，旧批次标记为 `branch-conflict.json` 并退出审查列表，保留诊断快照。下一次编辑在当前分支创建新基线，仍活动的写入会话继续加入新批次。同分支普通提交可以完成快照。

切换前没有完成的改动不能自动精确拆回原任务。一次复杂 Shell 中同时切分支和写代码时，Hooks 无法在两步之间记录，批次会被分支检查隔离。源码不会因这些检查被回撤或切换分支。

## 更新、退出与卸载

更新前退出通知区域的 Codex to IDEA，再替换脚本，重新运行 Install.ps1。插件通过 Install Plugin from Disk 更新，随后重启 IDEA。已有批次目录可以继续保留。

更新 Hooks 后到 Codex Settings → Hooks 检查信任状态。卸载 Hooks 时仅移除本工具命令（或标记 `codex-switch-to-idea:shared-batch`、`codex-switch-to-idea:completion-ding`）对应的处理器，保留其他 Hooks。应先等活动快照收尾，再删除运行目录。

右键通知区域图标 → Exit Codex to IDEA 可退出后台监听。取消自启时，用 Win+R 打开 `shell:startup`，删除 Start Codex to IDEA.lnk。IDEA 插件可在 Settings → Plugins 卸载，自定义的 R 键位可在 Keymap 恢复。

## 测量 Codex 钩子耗时

在独立的 PowerShell 窗口开始采样，然后在 Codex 中执行一次代表性的会话任务。跑完后返回同一个 PowerShell 窗口查看报告。

```powershell
$hookScript = Join-Path $env:LOCALAPPDATA 'CodexSwitch2IDEA\codex-batch-hooks.py'
python $hookScript --diagnostics start
# Codex 会话任务结束后
python $hookScript --diagnostics stop
```

采样默认关闭，开启后 15 分钟自动结束。`--diagnostics report` 可随时查看已完成的样本，包括跨出采样窗口后才完成的钩子。报告按事件列出次数、累计耗时和最慢一次。Python 耗时从脚本入口开始。能读取到 PowerShell 父进程时，Shell 耗时从 PowerShell 创建到钩子处理完成，已包含 Python 耗时。报告只计算已完成的钩子和后台工作进程，会话总耗时需单独计时。后台耗时可与前台重叠。采样窗口会覆盖本机所有会话执行的这组钩子，仅存事件、工具类型和耗时在安装目录的 `hook-diagnostics`。

## 故障处理

- O / D 没响应，先运行安装目录下 Start Codex to IDEA.lnk；检查 startup-error.log。启动报快捷键占用时，关闭冲突程序后重试。
- R 没响应，检查 IDEA 已加载 0.4.4 并完成重启，菜单 Tools → Review Latest Codex Batch 也可触发。
- 悬停跳转失效时，可复制绝对路径后按 O。支持 `C:\Projects\Example.java:42:8`。
- Codex 对自定义协议链接的唤起尚未验证成功，使用上述快捷键。
- 没有新批次，先检查 Codex Hooks 信任状态，再运行上面的 --status，确认是否还有其他写入会话或 Finish 失败；失败详情也记录在 hook-sessions.sqlite。不要直接删除仍活动的列表。

## 开发

`idea-inline-review/src` 是插件源码，`resources/META-INF/plugin.xml` 是注册配置。运行 Build-Plugin.ps1 时提供 JDK 21 和 IDEA 2025.3 安装路径。

本工具是本机原型。安装、编译和部分实际审批回撤已验证，全部编码、并发编辑和 IDE 版本组合尚未覆盖。
