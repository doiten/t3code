#Requires -Version 7.4
# Bootstrap a personal Windows runtime from a draft release without installing Node or pnpm.
[CmdletBinding()]
param([string]$StageHome, [switch]$Automatic)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
$ProgressPreference = 'SilentlyContinue'
$root = Split-Path $PSScriptRoot -Parent
if (!$IsWindows -or [Runtime.InteropServices.RuntimeInformation]::OSArchitecture -ne 'X64') {
    throw 'Windows x64 is required.'
}
if ($Automatic) {
    if (!$StageHome) { throw 'Automatic checks require an explicit service home.' }
    $env:GCM_INTERACTIVE = 'never'
    $env:GIT_TERMINAL_PROMPT = '0'
}

$repo = 'doiten/t3code'
$repository = "https://api.github.com/repos/$repo"
$api = "$repository/releases"
$credential = ("protocol=https`nhost=github.com`npath=$repo.git`n`n" | git credential fill) | ConvertFrom-StringData
if (!$credential.password) { throw 'Sign in to GitHub with Git Credential Manager first.' }
$headers = @{ Authorization = "Bearer $($credential.password)"; Accept = 'application/vnd.github+json' }
function Get-ForkResource([string]$Path) {
    for ($attempt = 1; $attempt -le 3; $attempt++) {
        try {
            return Invoke-RestMethod -Uri "$repository/$Path" -Headers $headers -ConnectionTimeoutSeconds 20 -OperationTimeoutSeconds 40
        } catch {
            $status = [int]$_.Exception.Response.StatusCode
            if ($attempt -eq 3 -or ($status -ge 400 -and $status -lt 500)) { throw }
            Start-Sleep -Seconds $attempt
        }
    }
}

if ($Automatic) {
    $state = Get-Content -Raw -LiteralPath "$StageHome/runtime/service-state.json" | ConvertFrom-Json
    if ($state.update -and $state.update.status -ne 'committed') { return 'Busy' }
    if ($state.activeVersion -notmatch '^[0-9]+\.[0-9]+\.[0-9]+$') { throw 'Unexpected active version.' }
    $head = (Get-ForkResource 'git/ref/heads/main').object.sha
    if ($head -notmatch '^[0-9a-f]{40}$') { throw 'Missing main commit.' }
    $source = Get-ForkResource "contents/.github/jira-version?ref=$head"
    $version = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($source.content)).Trim()
} else {
    $version = (Get-Content -Raw -LiteralPath "$root/.github/jira-version").Trim()
}
if ($version -notmatch '^[0-9]+\.[0-9]+\.[0-9]+$') { throw 'Invalid stable version' }
if ($StageHome) {
    $versions = (Resolve-Path -LiteralPath "$StageHome/runtime/versions").Path
    $target = Join-Path $versions $version
    if ($Automatic -and [version]$version -le [version]$state.activeVersion) {
        return "Current $($state.activeVersion)"
    }
    if (!$Automatic -and (Test-Path -LiteralPath $target)) { throw "Runtime $version already exists. No changes made." }
}

$releases = Get-ForkResource 'releases?per_page=100'
$release = @($releases | Where-Object { $_.draft -and $_.tag_name -eq "jira-v$version" })
if ($release.Count -ne 1) { throw "Expected one draft for jira-v$version. Check GitHub Actions and repository access." }
$commit = $release[0].target_commitish
if ($commit -notmatch '^[0-9a-f]{40}$') { throw 'Missing release commit.' }
if ($Automatic) {
    if ($commit -ne $head -and (Get-ForkResource "compare/$commit...${head}?per_page=1").status -ne 'ahead') {
        throw 'The release is not part of main.'
    }
} else {
    git -C $root merge-base --is-ancestor $commit HEAD
}

$stem = "t3-$version-win32-x64"
$archive = "$stem.zip"
$output = if ($Automatic) { Join-Path $env:LOCALAPPDATA "Doiten/JiraUpdater/cache/v$version" } else { Join-Path $root "release/cloud/v$version" }
if ($Automatic -and (Test-Path -LiteralPath $target)) {
    $expected = @($release[0].assets | Where-Object name -ceq $archive)
    if ($expected.Count -eq 1 -and $expected[0].digest -match '^sha256:[0-9a-f]{64}$' -and
        (Get-Content -LiteralPath "$target/.jira-digest" -Raw).Trim() -eq $expected[0].digest -and
        (Get-Content -LiteralPath "$target/.install-complete" -Raw).Trim() -eq $version -and
        (Test-Path -LiteralPath "$target/t3.exe")) {
        return "Ready $version"
    }
    throw "Another runtime already occupies $version. No changes made."
}
[IO.Directory]::CreateDirectory($output) | Out-Null
$headers.Accept = 'application/octet-stream'
foreach ($name in @('SHA256SUMS', $archive)) {
    $asset = @($release[0].assets | Where-Object { $_.name -ceq $name -and $_.state -eq 'uploaded' })
    if ($asset.Count -ne 1 -or $asset[0].digest -notmatch '^sha256:[0-9a-f]{64}$') {
        throw "Missing or incomplete release asset $name."
    }
    $file = Join-Path $output $name
    $digest = $asset[0].digest
    if (!(Test-Path -LiteralPath $file) -or "sha256:$((Get-FileHash -LiteralPath $file).Hash)" -ne $digest) {
        $id = [long]$asset[0].id
        for ($attempt = 1; $attempt -le 3; $attempt++) {
            $partial = Get-Item -LiteralPath $file -ErrorAction SilentlyContinue
            $resume = $partial.Length -gt 0 -and $partial.Length -lt $asset[0].size
            try {
                Invoke-WebRequest -Uri "$api/assets/$id" -Headers $headers -OutFile $file -Resume:$resume `
                    -ConnectionTimeoutSeconds 30 -OperationTimeoutSeconds 60
                break
            } catch {
                if ($attempt -eq 3) { throw "Could not download $name after three attempts." }
                Write-Warning "Retrying $name after an interrupted download."
            }
        }
        if ("sha256:$((Get-FileHash -LiteralPath $file).Hash)" -ne $digest) { throw "Invalid digest for $name." }
    }
}
$hash = (Get-FileHash -LiteralPath "$output/$archive").Hash
if ((Get-Content -Raw -LiteralPath "$output/SHA256SUMS").Trim() -ne "$hash  $archive") {
    throw 'Archive checksum mismatch.'
}
Write-Host "Verified $output/$archive from $commit"
if (!$StageHome) { return }

# Only the final rename publishes the runtime. The service launcher owns activation and rollback.
$scratch = Join-Path $versions ('.staging-jira-' + [IO.Path]::GetRandomFileName())
[IO.Directory]::CreateDirectory($scratch) | Out-Null
try {
    & "$env:SystemRoot/System32/tar.exe" -xf "$output/$archive" -C $scratch --strip-components=1
    foreach ($required in @('t3.exe', 'client/index.html', 'client/.vite/manifest.json', 'node_modules/node-pty', 'resource-monitor/win32-x64/t3-resource-monitor.exe')) {
        if (!(Test-Path -LiteralPath "$scratch/$required")) { throw "Missing $required" }
    }
    [IO.File]::WriteAllText("$scratch/.jira-digest", "sha256:$hash`n")
    [IO.File]::WriteAllText("$scratch/.install-complete", "$version`n")
    # Windows can hold newly extracted binaries open for several seconds.
    for ($attempt = 1; $attempt -le 60; $attempt++) {
        try {
            [IO.Directory]::Move($scratch, $target)
            break
        } catch [IO.IOException], [UnauthorizedAccessException] {
            if ($attempt -eq 60 -or (Test-Path -LiteralPath $target)) { throw }
            Start-Sleep -Milliseconds 500
        }
    }
    Write-Host "Staged $version. Apply the matching server update in the app when ready."
    if ($Automatic) { return "Ready $version" }
} finally {
    $folder = Get-Item -LiteralPath $scratch -Force -ErrorAction SilentlyContinue
    if ($folder -and $folder.Parent.FullName -eq $versions -and !$folder.LinkType -and $folder.Name -like '.staging-jira-*') {
        Remove-Item -LiteralPath $folder.FullName -Recurse -Force
    }
}
