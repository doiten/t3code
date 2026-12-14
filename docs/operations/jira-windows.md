# 在 Windows 上更新自用 Jira 版

这是基于 T3 Code 源码的非官方个人构建。适用于 Windows x64 计划任务托管的后台服务及其 Web 界面。Electron 外壳仍使用官方版本。

## 首次准备

下载云端构建只需要 PowerShell 7.4 以上版本和 Git。使用 Git Credential Manager 登录对 `doiten/t3code` 有写权限的账号。确认 `origin` 指向自己的 fork，`upstream` 指向 `https://github.com/pingdotgg/t3code.git`。

在后台服务所用的 `~/.t3/service.env` 中保留现有 Jira 设置，单独添加一行，重启后台服务后生效。

```dotenv
T3CODE_RELEASE_BASE_URL=https://github.com/doiten/t3code/releases/download
```

这样后台更新会先用已准备好的本地版本。缺少对应版本时，只会向 fork 请求。公开下载地址不能访问草稿，请等待本机任务准备好或使用下方手动下载命令。已有的官方缓存也会被复用，更新前务必确认准备步骤成功。受管理的更新策略可能覆盖此设置。单独运行的 `t3 update` 不读取该服务配置，请避免用它升级。恢复官方源时删除上面一行并重启服务。

## GitHub 自动同步与构建

[Jira Windows release](https://github.com/doiten/t3code/actions/workflows/jira-windows.yml) 每 6 小时检查一次 [官方最新稳定版](https://github.com/pingdotgg/t3code/releases/latest)，计划时间为北京时间 02:17、08:17、14:17、20:17。无需打开本机。也可以在 Actions 选择 **Run workflow** 和 `main` 立即检查。修改版本文件或该工作流并推送到 `main` 也会触发检查。

只有正式发布的 `v主版本.次版本.修订号` 才会进入构建。已有完整同版草稿时跳过。发现新版本后，工作流在临时环境合并官方标签，保留 fork 的 `.github/workflows/`，检查 Jira 配置项，运行测试、构建和独立启动验证。需要同步上游 Actions 变更时单独审查并合入。

验证通过后，工作流将合并提交和版本号一起推送到 `main`，再把 ZIP 和 `SHA256SUMS` 上传到 [Releases](https://github.com/doiten/t3code/releases) 的 `jira-v<版本>` 草稿。保留草稿状态，避免公开分发含有上游品牌的自用包。详见[品牌规则](../../TRADEMARK.md)。本机仍需在方便时准备并确认更新。

### 异常处理

- 合并冲突、测试或构建失败时，工作流不会推送。若构建期间 `main` 已更新，工作流不会强推。先看 Actions 日志，解决冲突后再重跑。
- 推送成功但尚未创建草稿时，下次检查会补建。已有草稿缺少附件时，先检查内容，确认残缺后删除该草稿并重跑。工作流不会覆盖已有版本。
- [GitHub 计划任务](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule)可能延迟。公开仓库连续 60 天没有活动时，GitHub 会停用定时工作流，届时可在 Actions 中重新启用。

## 本机自动准备更新

在仓库根目录执行一次以下命令。它将两个脚本复制到 `%LOCALAPPDATA%\Doiten\JiraUpdater`，以当前用户注册 Windows 计划任务并立即检查。更新脚本后重新执行即可替换本机副本。

```powershell
pwsh -File scripts/watch-jira-windows.ps1 -Register
```

任务在登录时和本地时间 02:47、08:47、14:47、20:47 运行。它直接读取 fork 的 `main`，无需拉取代码或切换本地分支。只有版本高于当前后台时，才下载维护者草稿并校验提交和附件。已安装的版本不会被覆盖，任务也不会重启服务。

收到 Windows 通知后，在 T3 中确认后台更新的目标版本与通知一致，再选择空闲时间更新。连续三次检查失败也会收到通知。用下面的命令查看最近一次检查结果或立即重试。

```powershell
Get-Content "$env:LOCALAPPDATA\Doiten\JiraUpdater\status.json"
Start-ScheduledTask -TaskName Doiten-Jira-Update
```

如需暂停，运行 `Disable-ScheduledTask -TaskName Doiten-Jira-Update`。恢复时运行 `Enable-ScheduledTask -TaskName Doiten-Jira-Update`。删除计划任务使用 `Unregister-ScheduledTask -TaskName Doiten-Jira-Update`，不会影响现有运行时。

## 手动下载和准备更新

在目标机器上同步 fork 后运行下列命令。脚本只接受当前分支历史中的构建，下载中断时尝试续传，核对 GitHub 附件摘要及压缩包校验和，并保存在 `release/cloud/v<版本>/`。省略 `-StageHome` 即可只下载。

```powershell
git pull --ff-only origin main
pwsh -File scripts/install-jira-windows.ps1 -StageHome "$HOME\.t3"
```

看到 `Staged` 后，尽快在应用里确认后台更新的目标版本与构建版本完全一致，再在空闲时更新。后台会在切换前检查兼容性，试运行失败时由启动器回退。重连后检查版本、Jira 项目列表、“分配给我”和类型前缀。若没有匹配的更新选项，请保留当前服务。

## 本地构建备用方案

安装 Vite+ 和根目录 `package.json` 指定的 Node、pnpm。可将这两个可执行文件放在本地 `.t3/jira-tools/`，脚本会优先使用它们。上游调整版本要求时同步更新。

先获取当前版本的官方标签。仅构建或重建时运行以下命令。

```powershell
$version = (Get-Content -Raw .github/jira-version).Trim()
git fetch --no-tags upstream "refs/tags/v${version}:refs/tags/v${version}"
pwsh -File scripts/jira-windows.ps1 --release $version
```

升级到**尚未安装**的新版本时，改用下面的命令。它在构建通过后将运行时放进指定 T3 主目录，不会切换版本或重启服务。

```powershell
pwsh -File scripts/jira-windows.ps1 --release $version --stage-home "$HOME\.t3"
```

脚本运行 Jira 相关测试，编译后台和网页，核验同版官方压缩包的 SHA-256，仅复用原生依赖和资源监视器。通过独立启动检查后，在 `release/jira/v<版本>/` 输出 ZIP 和 `SHA256SUMS`。若目标目录已存在，先查清来源，切勿覆盖正在使用的版本。

不要提交安装包、账号配置或服务数据。
