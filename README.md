# Codex 到 IntelliJ IDEA 快捷跳转

在 Windows 的 Codex 桌面端打开本地代码文件预览，按 **Alt+Shift+O**，在 IntelliJ IDEA 中打开当前文件。

## 安装与启动

1. 下载本仓库，把 `Switch-CodexToIdea.ps1` 放到一个固定目录。
2. 先启动 IntelliJ IDEA。
3. 在脚本所在目录打开终端，运行下方命令。启动后，Windows 通知区域会显示 **Codex to IDEA** 图标。

```powershell
powershell.exe -NoProfile -STA -WindowStyle Hidden -File ".\Switch-CodexToIdea.ps1"
```

## 使用

- 在 Codex 中点开文件，让代码预览实际显示出来。把鼠标停在目标代码行上，再按 **Alt+Shift+O**，IDEA 会跳到对应源码行。
- 没有活动预览时，可以复制一个绝对文件路径再按快捷键。剪贴板路径支持可选的 `:行号:列号`。鼠标停在空白区域或无法确认行号时，快捷键仍会打开文件。
- 快捷键在 Codex 或 ChatGPT 桌面窗口处于前台时触发。若启动提示快捷键已被占用，先退出占用该键的工具。
- 脚本通过 Windows UI Automation 读取预览文件路径。Codex 更新界面后，如果直跳失效，可以继续使用复制路径的方式。

## 登录 Windows 后自动启动

1. 按 **Win+R**，输入 `shell:startup` 并回车。
2. 在打开的目录中新建快捷方式。目标填入下面这行，替换成脚本的实际绝对路径。

```text
powershell.exe -NoProfile -STA -WindowStyle Hidden -File "C:\Tools\CodexSwitch2IDEA\Switch-CodexToIdea.ps1"
```

## 退出与卸载

在通知区域右键 **Codex to IDEA** 并选择 **Exit Codex to IDEA**。删除启动文件夹中的快捷方式即可取消自启，随后可删除脚本。
