#Requires -Version 7.3
# Bootstrap the workspace before the Effect CLI and its dependencies can run.
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
$previousPath = $env:PATH
Push-Location (Split-Path $PSScriptRoot -Parent)
try {
    $env:PATH = "$PWD\.t3\jira-tools;$PWD\node_modules\.bin;$previousPath"
    $manifest = Get-Content -Raw package.json | ConvertFrom-Json
    if ((node --version) -ne "v$($manifest.engines.node)" -or
        "pnpm@$(pnpm --version)" -ne $manifest.packageManager) {
        throw "Use Node $($manifest.engines.node) and $($manifest.packageManager) from package.json."
    }
    vp i --frozen-lockfile --prefer-offline
    node scripts/jira-windows.ts @args
} finally {
    $env:PATH = $previousPath
    Pop-Location
}
