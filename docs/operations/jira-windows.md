# 在 Windows 上更新自用 Jira 版

这是基于 T3 Code 源码的非官方个人构建。适用于 Windows x64 计划任务托管的后台服务及其 Web 界面。Electron 外壳仍使用官方版本。构建包仅保存在本机。

## 首次准备

使用 PowerShell 7.3 以上版本、Git、Vite+ 和根目录 `package.json` 指定的 Node、pnpm。可将这两个可执行文件放在本地 `.t3/jira-tools/`，脚本会优先使用它们。上游调整版本要求时同步更新。确认 `origin` 指向自己的 fork，`upstream` 指向 `https://github.com/pingdotgg/t3code.git`。

在后台服务所用的 `~/.t3/service.env` 中保留现有 Jira 设置，单独添加一行，重启后台服务后生效。

```dotenv
T3CODE_RELEASE_BASE_URL=https://github.com/doiten/t3code/releases/download
```

这样后台更新会先用已准备好的本地版本。缺少对应版本时，只会向 fork 请求，找不到就停止。已有的官方缓存也会被复用，更新前务必确认准备步骤成功。受管理的更新策略可能覆盖此设置。单独运行的 `t3 update` 不读取该服务配置，请避免用它升级。恢复官方源时删除上面一行并重启服务。

## 合入稳定版

在干净的仓库根目录运行，替换示例版本号。每条命令成功后再继续。发生冲突时先解决并提交，或用 `git merge --abort` 取消这次合并。

```powershell
$version = '0.1.16'
git switch main
git pull --ff-only origin main
git fetch --no-tags upstream "refs/tags/v${version}:refs/tags/v${version}"
git merge --no-ff --no-edit "v$version"
git diff --stat "v$version" HEAD
```

## 构建和切换

仅构建或重建当前版本时运行以下命令。

```powershell
pwsh -File scripts/jira-windows.ps1 --release $version
```

升级到**尚未安装**的新版本时，改用下面的命令。它在构建通过后将运行时放进指定 T3 主目录，不会切换版本或重启服务。

```powershell
pwsh -File scripts/jira-windows.ps1 --release $version --stage-home "$HOME\.t3"
```

脚本运行 Jira 相关测试，编译后台和网页，核验同版官方压缩包的 SHA-256，仅复用原生依赖和资源监视器。通过独立启动检查后，在 `release/jira/v<版本>/` 输出 ZIP 和 `SHA256SUMS`。若目标目录已存在，先查清来源，切勿覆盖正在使用的版本。

看到 `Staged` 后，尽快在应用里确认后台更新的目标版本与构建版本完全一致，再在空闲时更新。后台会在切换前检查兼容性，试运行失败时由启动器回退。重连后检查版本、Jira 项目列表、“分配给我”和类型前缀。若没有匹配的更新选项，请保留当前服务。

最后用 `vp run check:changed "v$version"` 检查 fork 的改动，确认后执行 `git push origin main`。不要提交安装包、账号配置或服务数据。
