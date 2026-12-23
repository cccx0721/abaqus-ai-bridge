# Clean uninstaller for Abaqus/CAE Standard AI Bridge Plug-in & MCP Server (Windows)
# Only removes the two user-local bridge folders; touches no registry, env vars, or proxy settings.
$ErrorActionPreference = "Stop"

$PluginDest = Join-Path $env:USERPROFILE "abaqus_plugins\abaqus_ai_bridge"
$ClientDest = Join-Path $env:USERPROFILE ".abaqus_ai_bridge"

foreach ($dir in @($PluginDest, $ClientDest)) {
    if (Test-Path $dir) {
        Remove-Item -Recurse -Force $dir
        Write-Host "Removed: $dir" -ForegroundColor Green
    } else {
        Write-Host "Not present (already clean): $dir" -ForegroundColor DarkGray
    }
}

Write-Host "Uninstall complete. If you registered 'abaqus' in your AI client's mcp_config.json, remove that entry manually." -ForegroundColor Cyan
