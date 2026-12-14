#Requires -Version 7.4
# Bootstrap a personal Windows runtime from a draft release without installing Node or pnpm.
[CmdletBinding()]
param([string]$StageHome)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
$ProgressPreference = 'SilentlyContinue'
$root = Split-Path $PSScriptRoot -Parent
$version = (Get-Content -Raw -LiteralPath "$root/.github/jira-version").Trim()
if ($version -notmatch '^[0-9]+\.[0-9]+\.[0-9]+$') { throw 'Invalid stable version' }
if (!$IsWindows -or [Runtime.InteropServices.RuntimeInformation]::OSArchitecture -ne 'X64') {
    throw 'Windows x64 is required.'
}
if ($StageHome) {
    $versions = (Resolve-Path -LiteralPath "$StageHome/runtime/versions").Path
    $target = Join-Path $versions $version
    if (Test-Path -LiteralPath $target) { throw "Runtime $version already exists. No changes made." }
}

$repo = 'doiten/t3code'
$api = "https://api.github.com/repos/$repo/releases"
$credential = ("protocol=https`nhost=github.com`npath=$repo.git`n`n" | git credential fill) | ConvertFrom-StringData
if (!$credential.password) { throw 'Sign in to GitHub with Git Credential Manager first.' }
$headers = @{ Authorization = "Bearer $($credential.password)"; Accept = 'application/vnd.github+json' }
$releases = Invoke-RestMethod -Uri "${api}?per_page=100" -Headers $headers
$release = @($releases | Where-Object { $_.draft -and $_.tag_name -eq "jira-v$version" })
if ($release.Count -ne 1) { throw "Expected one draft for jira-v$version. Check GitHub Actions and repository access." }
$commit = $release[0].target_commitish
if ($commit -notmatch '^[0-9a-f]{40}$') { throw 'Missing release commit.' }
git -C $root merge-base --is-ancestor $commit HEAD

$stem = "t3-$version-win32-x64"
$archive = "$stem.zip"
$output = Join-Path $root "release/cloud/v$version"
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
$scratch = Join-Path $versions ('.staging-jira-' + [guid]::NewGuid())
[IO.Directory]::CreateDirectory($scratch) | Out-Null
try {
    & "$env:SystemRoot/System32/tar.exe" -xf "$output/$archive" -C $scratch --strip-components=1
    foreach ($required in @('t3.exe', 'client/index.html', 'client/.vite/manifest.json', 'node_modules/node-pty', 'resource-monitor/win32-x64/t3-resource-monitor.exe')) {
        if (!(Test-Path -LiteralPath "$scratch/$required")) { throw "Missing $required" }
    }
    [IO.File]::WriteAllText("$scratch/.install-complete", "$version`n")
    for ($attempt = 1; $attempt -le 15; $attempt++) {
        try {
            [IO.Directory]::Move($scratch, $target)
            break
        } catch [IO.IOException], [UnauthorizedAccessException] {
            if ($attempt -eq 15 -or (Test-Path -LiteralPath $target)) { throw }
            Start-Sleep -Milliseconds 300
        }
    }
    Write-Host "Staged $version. Apply the matching server update in the app when ready."
} finally {
    $folder = Get-Item -LiteralPath $scratch -Force -ErrorAction SilentlyContinue
    if ($folder -and $folder.Parent.FullName -eq $versions -and !$folder.LinkType -and $folder.Name -like '.staging-jira-*') {
        Remove-Item -LiteralPath $folder.FullName -Recurse -Force
    }
}
