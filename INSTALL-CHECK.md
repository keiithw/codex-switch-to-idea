# 安装后检查流程

安装器最后自动运行 `check-install.py`。完成插件安装、重启和 Hooks 信任后，再运行一次，确认状态变化。

```powershell
python -X utf8 "$env:LOCALAPPDATA\CodexSwitch2IDEA\check-install.py"
# Codex 不在 PATH 且没有运行时，指定实际可执行文件：
# python -X utf8 .\check-install.py --codex 'C:\Tools\Codex\codex.exe'
```

自定义 CODEX_HOME 时传 `--codex-home`。结果保存到运行目录的 `installation-check.json`。该检查读取本机配置和进程，不信任命令、不改快捷键、不发送通知、不修改项目代码。

## 自动检查项目

| 项目 | 自动核对的证据 | 未通过时处理 |
|---|---|---|
| 下载和运行目录 | O/D 脚本、快照脚本、Hooks 脚本和设置文件存在 | 重新完整解压仓库 ZIP，运行 Install.ps1 |
| 依赖 | Python 3.10+、Git、PowerShell 7 可找到 | 安装依赖并配置 PATH |
| O/D 自启 | 当前用户 Startup 快捷方式指向本次安装脚本 | 重新运行 Install.ps1 |
| O/D 监听 | 恰好一个对应 PowerShell 进程、启动错误日志 | 退出旧监听后启动快捷方式，检查端口以外的快捷键冲突 |
| R 插件 | 安装 JAR 中的版本和 Ctrl+Alt+R 动作声明 | IDEA 中 Install Plugin from Disk |
| IDEA 实际加载 | 最近启动日志里的插件版本匹配磁盘版本 | 重启对应 IDEA 实例 |
| Codex Hooks | 通过本机 app-server hooks/list 查询安装器注册的生命周期事件和重复项 | 检查 hooks.json 来源、错误信息及配置重复 |
| Hooks 信任 | Codex 返回的 trustStatus | Settings → Hooks 审阅并信任，CLI 可用 /hooks |
| 可选 Ding | 通知 Hook 启用、已信任，本机设置存在 | 登录 DWS，再运行 Install.ps1 -EnableDing |

PASS 表示该项证据通过。FAIL 表示配置缺失或冲突。PENDING 表示仍需信任、重启或实际操作验证。WARN 表示需要查看日志。SKIP 表示未启用可选功能。脚本退出 0 只表示未发现硬失败，仍需处理 PENDING，不能据此认定全部功能已通过。

Hooks 必须由本人在 Codex 中信任。安装器不写信任状态，也不使用绕过信任的参数。新增或修改命令后应重新检查。无法连接 app-server 时只报告待检查，不能把 hooks.json 存在视为已信任。

## 功能验收顺序

1. 打开 IDEA 项目和 Codex，在 Codex 预览一份真实源码。悬停目标行按 Alt+Shift+O，确认 IDEA 的文件和行号正确。脚本读取不到位置时可能只打开文件。
2. 在可回撤的测试仓库开始一轮小改动。检查 `python -X utf8 "$env:LOCALAPPDATA\CodexSwitch2IDEA\codex-batch-hooks.py" --status`，确认仓库、批次和当前参与列表正确。普通聊天不应加入，复杂 Shell 可能保守加入。
3. 同一回合先用补丁改一个文件，再用 Shell 改另一个文件。检查 IDEA 的实时预览由一个文件累积到两个文件。本轮结束后核对同一份 `review.json`，并在 IDEA 回撤一个测试改动，确认另一个文件保留原改动。
4. 按 Alt+Shift+D，确认 before/after 弹窗的文件和增删改范围正确。按 IDEA 的 Ctrl+Alt+R，确认打开对应项目最新批次，使用同一文件至少两处改动测试逐块导航。
5. 在测试文件分别点 ✓ 和 ×，确认自动跳下一处未审、完成后工具栏消失。× 后保存文件，核对磁盘与 Git diff。新增和删除文件也分别验证。测试结束后恢复本轮全部临时改动，保留用户已有改动。

分支测试放在可丢弃的测试仓库进行。快照期间切分支或重写历史后，应出现 branch-conflict.json，旧批次退出审查列表；下一次写入从当前分支重建。历史记录没有分支信息的批次应只读。不要为验证切换正在开发的业务仓库分支。

启用 Ding 时，正常回复结束应收到“Codex 会话《标题》本轮已完成”。中断不应发送完成通知。同一回合重复 Stop 只通知一次。发送记录见 ding-notifications.sqlite；未知发送状态不能盲目重发。自检不会发送测试 DING。

## 自启和故障补充

登录 Windows 后再次运行检查，确认 O/D 监听已经启动。登录自启无法证明运行中崩溃会自动恢复，当前工具没有进程守护。退出监听器后重启 IDEA，验证插件能自动启动 O/D 监听器。退出 IDEA 后检查由该实例启动的监听进程已停止。R 随 IDEA 插件加载。

安装运行检查不能证明系统没有拦截快捷键。输入法、截图工具、IDEA 自定义 Keymap 都可能占键，必须实际按键验证。Alt+Shift+R 是备用键，可能与 IDEA 的 Rerun Tests 共用。

多个 IDEA 版本要分别安装插件并检查对应日志。插件目前声明兼容 IDEA 2025.3。批次状态异常时先看 --status 和 hook-worker.log，保留原快照与数据库，不直接删除活动会话。

仓库 ZIP 应包含插件 ZIP、源码、Install.ps1、setup-hooks.py、check-install.py、两份运行脚本、Hooks 脚本及本指引。不要把个人 Ding 设置、Hooks 状态数据库、项目源码快照或账号凭据上传到公开仓库。
