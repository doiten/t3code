# 在 Windows 上更新自用 Jira 版

这是基于 T3 Code 源码的非官方个人构建。适用于 Windows x64 计划任务托管的后台服务及其 Web 界面。Electron 外壳仍使用官方版本。

## 首次准备

下载云端构建只需要 PowerShell 7.4 以上版本和 Git。使用 Git Credential Manager 登录对 `doiten/t3code` 有写权限的账号。确认 `origin` 指向自己的 fork，`upstream` 指向 `https://github.com/pingdotgg/t3code.git`。

在后台服务所用的 `~/.t3/service.env` 中保留现有 Jira 设置，单独添加一行，重启后台服务后生效。

```dotenv
T3CODE_RELEASE_BASE_URL=https://github.com/doiten/t3code/releases/download
```

这样后台更新会先用已准备好的本地版本。缺少对应版本时，只会向 fork 请求。公开下载地址不能访问草稿，因此需要先运行下方下载脚本。已有的官方缓存也会被复用，更新前务必确认准备步骤成功。受管理的更新策略可能覆盖此设置。单独运行的 `t3 update` 不读取该服务配置，请避免用它升级。恢复官方源时删除上面一行并重启服务。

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

## GitHub 自动构建

合并上游后，将版本号与合并结果一起推到 fork 的 `main`。只有版本文件或工作流发生变化才会自动触发。上游发布新版不会自动修改 fork。

```powershell
Set-Content .github/jira-version $version -Encoding ascii
git add .github/jira-version
git commit -m "build: prepare Jira $version"
vp run check:changed "v$version"
git push origin main
```

[Jira Windows release](https://github.com/doiten/t3code/actions/workflows/jira-windows.yml) 会检查上游标签是否已合入，运行 Jira 测试、构建并在独立目录启动验证。随后将 ZIP 和 `SHA256SUMS` 上传到 [Releases](https://github.com/doiten/t3code/releases) 中的 `jira-v<版本>` 草稿。保留草稿状态，避免公开分发含有上游品牌的自用包。详见[品牌规则](../../TRADEMARK.md)。

未触发或失败时，在 Actions 的 **Run workflow** 中选择 `main` 重试。流程会跳过同名版本。若上传中断，先核对草稿中的两个附件，确认残缺后再删除该草稿并重跑。

## 下载和准备更新

在目标机器上同步 fork 后运行下列命令。脚本只接受当前分支历史中的构建，下载中断时尝试续传，核对 GitHub 附件摘要及压缩包校验和，并保存在 `release/cloud/v<版本>/`。省略 `-StageHome` 即可只下载。

```powershell
git pull --ff-only origin main
pwsh -File scripts/install-jira-windows.ps1 -StageHome "$HOME\.t3"
```

看到 `Staged` 后，尽快在应用里确认后台更新的目标版本与构建版本完全一致，再在空闲时更新。后台会在切换前检查兼容性，试运行失败时由启动器回退。重连后检查版本、Jira 项目列表、“分配给我”和类型前缀。若没有匹配的更新选项，请保留当前服务。

## 本地构建备用方案

安装 Vite+ 和根目录 `package.json` 指定的 Node、pnpm。可将这两个可执行文件放在本地 `.t3/jira-tools/`，脚本会优先使用它们。上游调整版本要求时同步更新。

仅构建或重建当前版本时运行以下命令。

```powershell
pwsh -File scripts/jira-windows.ps1 --release $version
```

升级到**尚未安装**的新版本时，改用下面的命令。它在构建通过后将运行时放进指定 T3 主目录，不会切换版本或重启服务。

```powershell
pwsh -File scripts/jira-windows.ps1 --release $version --stage-home "$HOME\.t3"
```

脚本运行 Jira 相关测试，编译后台和网页，核验同版官方压缩包的 SHA-256，仅复用原生依赖和资源监视器。通过独立启动检查后，在 `release/jira/v<版本>/` 输出 ZIP 和 `SHA256SUMS`。若目标目录已存在，先查清来源，切勿覆盖正在使用的版本。

不要提交安装包、账号配置或服务数据。
