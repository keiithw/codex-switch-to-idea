# AI Agent 接入

本工具用 Git 记录改动前后的工作树，IDEA 负责展示本地快照。运行环境为 Windows、Git、PowerShell 7 和 IntelliJ IDEA 2025.3。Codex 自动接入另需 Python 3.10+。

## 把这段提示交给 Codex

> 请在当前 Windows 用户下接入 Codex Batch Inline Review。先读取发布目录的 README.md、AGENT-INTEGRATION.md 和 INSTALL-CHECK.md，检查 Git、Python 3.10+、PowerShell 7 和 IDEA 2025.3。检查当前是否有活动批次，等活动批次正常收尾后，从解压目录执行 Install.ps1。合并已有 Hooks，保留其他处理器。使用对应的 Codex Home，省略 EnableDing。安装同目录的 IDEA 插件 ZIP，并重启 IDEA 加载插件。Codex 提示信任时，请让我在 Settings → Hooks 或 CLI 的 /hooks 中亲自核对并信任脚本。信任后在新一轮中对临时 Git 仓库执行下面的自动快照验收。给出仓库路径、批次 ID、review.json 和前后内容的校验证据，分别报告 Hooks 配置、已信任状态、快照和 IDEA 界面结果。已有活动批次只通过生命周期事件收尾。

### 自动快照验收

1. 在临时目录新建独立 Git 仓库，提交一份只有一行 `before` 的 `README.md`。在 IDEA 打开该仓库，在 Codex 中以它作为工作目录开启新一轮。
2. 让 Codex 把 `before` 改为 `after`。用下方命令核对 `active` 中的仓库、批次和参与者。检查批次内的 `baseline.json`。如果要验证共享行为，可让两个回合在同一个临时仓库分别修改不同文件。
3. 让该回合正常结束，然后从另一个终端查看结果。最后一位参与者退出后应出现 `review.json`。核对 `Files` 包含 `README.md`，`before/README.md` 和 `after/README.md` 分别包含预期文本。只有基线时，用 `--status` 检查活动参与者，再看 `hook-worker.log`。
4. 在 IDEA 按 **Alt+Shift+B**，选择测试批次，核对默认文件、差异及分支。以测试仓库为 IDEA 当前项目时，可按 **Alt+Shift+R** 进入行内审查。

```powershell
python -X utf8 "$env:LOCALAPPDATA\CodexSwitch2IDEA\codex-batch-hooks.py" --status
python -X utf8 "$env:LOCALAPPDATA\CodexSwitch2IDEA\check-install.py"
```

使用自定义 Codex Home 时把实际目录传给 `Install.ps1 -CodexHome` 和 `check-install.py --codex-home`。标题读取进程的 `CODEX_HOME` 或默认目录，缺少标题时用会话 ID 前缀。Hooks 信任以 Codex 界面或本机诊断返回为准。

## 其他 AI 或自建 Agent

无需为其他客户端构造 Codex 事件。把发布包中的 `Review-CodexBatch.ps1` 放到 `%LOCALAPPDATA%\CodexSwitch2IDEA`。如果那里已有安装，复用已安装脚本。用于验证的仓库应有至少一个提交，并且没有正在记录的共享批次。

1. 在第一次写入前执行 `Start`，记录实际 Git 根目录和唯一批次 ID。同一个仓库由一个生命周期所有者协调。接入自建并发 Agent 时，所有写入者共享这份基线，并在最后一位结束后收尾。
2. 运行实际编辑，保持仓库和分支一致。最后一次写入完成后调用 `Finish`。错误或中断时可由应用的终止回调完成快照，并按产物确认结果。导出失败时，保留原批次 ID 和目录以便重试。
3. 检查 `review.json`、`before` 和 `after`。出现 `branch-conflict.json` 时，该批次只能留作诊断。按 **Alt+Shift+B** 在 IDEA 预览，或调用脚本的 `Open` 打开目录差异。

```powershell
$runtime = Join-Path $env:LOCALAPPDATA 'CodexSwitch2IDEA'
$script = Join-Path $runtime 'Review-CodexBatch.ps1'
$repo = (git rev-parse --show-toplevel).Trim()
$batch = 'agent-' + [guid]::NewGuid().ToString('N')
pwsh -NoProfile -File $script Start $repo $batch
# 在基线写成后执行编辑，再结束批次。
pwsh -NoProfile -File $script Finish $repo $batch
$folder = Join-Path $runtime "review-batches\$batch"
Get-Content -LiteralPath (Join-Path $folder 'review.json') -Raw
# 可选，在 IDEA 已启动时打开对比窗口。
pwsh -NoProfile -File $script Open $repo $batch
```

自动适配时根据文件而非仅根据退出码判断结果。Start 应产出 `baseline.json`。Finish 的正常审查产物为 `review.json`。直接脚本在无变化时可生成 `Files` 为空的结果，Codex 编排层会将空批次标记为 `no-changes.json`。先核对状态，再使用新的唯一 ID 发起下一批。

## 文件结构

| 文件或目录 | 作用 |
|---|---|
| `Install.ps1` / `setup-hooks.py` | 安装运行脚本、注册 O/D 监听并合并 Codex Hooks |
| `codex-batch-hooks.py` | 同步建立基线，管理每个仓库的参与者，最后退出时收尾 |
| `Review-CodexBatch.ps1` | 提供 Start、Finish、Open，适用于 Codex 及其他 Agent |
| `check-install.py` / `INSTALL-CHECK.md` | 安装诊断和人工验收 |
| `Switch-CodexToIdea.ps1` | Windows 的 O/D 热键监听 |
| `idea-inline-review/src` / `resources/META-INF` | IDEA 源码、动作与键位描述、图标 |
| `review-batches/<id>/baseline.json` | 仓库绝对路径、基线树、分支与 HEAD |
| `pending-finish.json` / `review.json` | 冻结的结束树，以及对 IDEA 发布的路径清单和 Git 版本信息 |
| `before/` / `after/` | 按仓库相对路径存储的差异两侧源码。新增和删除只有一侧 |
| `index` / `objects/` / `changed.bin` | 临时 Git 索引、对象和 NUL 分隔的变更路径 |
| `hook-sessions.sqlite` / `hook-sessions.json` / `hook-worker.log` | 共享批次状态、收尾参与记录、工作进程日志 |
| `review-history/` | IDEA 清理历史时归档的批次 |

最后七行属于运行目录或批次目录。发布包只包含源码、文档、安装脚本、测试和插件 ZIP。运行目录中的快照、数据库、日志和个人配置留在本机。
