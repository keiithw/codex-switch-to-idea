# Codex Switch to IDEA

Windows 本机工具，支持从 Codex 预览跳转到 IntelliJ IDEA，并在 IDEA 中逐块审查保存的代码改动批次。

## 安装

1. 下载仓库 ZIP 并解压到固定目录，例如 `C:\Tools\CodexSwitch2IDEA`。
2. 在解压目录打开 PowerShell，执行下方安装命令。用 `-ProjectPath` 指定 Codex 工作区根目录（通常是打开 Codex 的目录，也可直接指定单个仓库根目录）。安装会自动备份并更新该目录的 `AGENTS.md`，写入每轮代码修改前 Start、修改及验证后 Finish 的完整命令规则。
3. IDEA 2025.3 中打开 Settings → Plugins → 齿轮 → Install Plugin from Disk，选择 `idea-inline-review/codex-batch-inline-review-0.4.3.zip`，重启 IDEA。

需要 Windows PowerShell 5.1、Git 和 IntelliJ IDEA。生成批次另需 PowerShell 7。插件当前兼容 IDEA 2025.3（253），其他版本尚未验证。

安装命令（替换成自己的项目路径）：

```powershell
.\Install.ps1 -ProjectPath 'C:\Projects\my-workspace'
# 多个工作区也可以一次安装规则：
# .\Install.ps1 -ProjectPath 'C:\Projects\workspace-a', 'D:\Projects\workspace-b'
```

未传 ProjectPath 时安装器会要求输入目标，避免把规则写到解压目录。运行脚本和批次统一放在 `%LOCALAPPDATA%\CodexSwitch2IDEA`。AGENTS.md 原文保留，首次修改前生成同目录备份，再次安装只更新带标记的规则段，避免重复追加。自动生成的规则段使用英文，兼容 Windows PowerShell 5.1 对无 BOM 脚本的读取，文档文件使用 UTF-8 无 BOM。

规则要求代理实际调用以下脚本，Start / Finish 是脚本参数：

```powershell
$review = "$env:LOCALAPPDATA\CodexSwitch2IDEA\Review-CodexBatch.ps1"
# 在 PowerShell 7 中执行，repo 使用实际修改代码的 Git 根目录。
& $review Start $repo $batch
# 本轮修改和验证完成后：
& $review Finish $repo $batch
```

安装规则后，在目标工作区开启新会话以确保代理加载 AGENTS.md。若全局指令禁止读取项目 AGENTS.md，需要在会话中明确要求遵守这份文件。现有会话应明确要求重新读取。该规则驱动代理记录批次，IDEA 本身不会自动捕获 Codex 的每轮编辑。

## 快捷键

| 快捷键 | 使用位置 | 功能 |
|---|---|---|
| Alt+Shift+O | Codex / ChatGPT 桌面端 | 打开预览文件，尽可能跳到鼠标悬停的源码行 |
| Alt+Shift+D | Codex / IDEA | 打开最近完成的本机批次，显示 before / after 对比窗口 |
| Alt+Shift+R | IDEA | 直接开始审查属于当前项目的最新批次 |
| F7 / Shift+F7 | IDEA 差异窗口 | 下一处 / 上一处差异 |

O 和 D 由后台脚本监听，安装后登录 Windows 自动启动。运行中退出时暂不自动拉起。先启动 IDEA，再使用跳转功能。

R 由 IDEA 插件提供。0.4.3 会在启动时绑定当前键位表，如果 Alt+Shift+R 已分配给其他 IDEA 动作，会将该组合改绑到本工具。

## 行内审查

绿底显示当前代码，红底显示旧代码，按钮位于差异下方。

- ← / → 在批次内跨文件浏览。
- ✓ 保留当前改动并标记已审，自动进入下一处未审。
- × 回撤当前改动，自动进入下一处未审。
- 所有块处理完成后工具栏消失。
- Completed 表示本次审查已处理的块数。
- 内容与批次结束快照不一致时显示只读快照。代码发生后续编辑时，回撤会检查匹配情况。
- 文件新增、删除支持文件级回撤。原型按 UTF-8 文本恢复删除文件，原字节、换行和特殊编码不保证原样恢复。
- 审查状态目前保留在当前会话内，重新打开批次会重新开始。

## 批次如何生成

安装器写入的 AGENTS.md 规则要求代理自动执行 Start / Finish 标记批次边界。下面命令也可手动运行。文件开始前已有的编辑作为基线。两次标记之间所有工作区编辑都会计入批次，因此期间应避免混入其他任务。

在 PowerShell 7 中运行，仓库路径和批次名替换为自己的值：

```powershell
$review = 'C:\Tools\CodexSwitch2IDEA\Review-CodexBatch.ps1'
$repo = 'C:\Projects\my-project'
& $review Start $repo change-001
# 让 Codex 完成本轮编辑
& $review Finish $repo change-001
```

回到 IDEA 按 Alt+Shift+R 开始行内审查。或者让 Codex 代执行开始与结束命令。

批次存在脚本旁的 `review-batches`。其中包含源码快照，应留在本机。工具尚未自动连接 Codex Last turn。Git 子模块和特殊编码未完整验证，暂存区内容不会作为独立审批对象。

## 更新、退出与卸载

更新前退出通知区域的 Codex to IDEA，再替换脚本，重新运行带 `-ProjectPath` 的 Install.ps1。插件通过 Install Plugin from Disk 更新，随后重启 IDEA。已有批次目录可以继续保留。

右键通知区域图标 → Exit Codex to IDEA 可退出后台监听。取消自启时，用 Win+R 打开 `shell:startup`，删除 Start Codex to IDEA.lnk。IDEA 插件可在 Settings → Plugins 卸载，手工改绑的 Alt+Shift+R 可在 Keymap 恢复。

## 故障处理

- O / D 没响应，先运行安装目录下 Start Codex to IDEA.lnk；检查 startup-error.log。启动报快捷键占用时，关闭冲突程序后重试。
- R 没响应，检查 IDEA 已加载 0.4.3 并完成重启，菜单 Tools → Review Latest Codex Batch 也可触发。
- 悬停跳转失效时，可复制绝对路径后按 O。支持 `C:\Projects\Example.java:42:8`。
- Codex 对自定义协议链接的唤起尚未验证成功，使用上述快捷键。

## 开发

`idea-inline-review/src` 是插件源码，`resources/META-INF/plugin.xml` 是注册配置。运行 Build-Plugin.ps1 时提供 JDK 21 和 IDEA 2025.3 安装路径。

本工具是本机原型。安装、编译和部分实际审批回撤已验证，全部编码、并发编辑和 IDE 版本组合尚未覆盖。