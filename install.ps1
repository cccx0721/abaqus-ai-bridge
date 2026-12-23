# One-click installer for Abaqus/CAE Standard AI Bridge Plug-in & MCP Server (Windows)
$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$PluginDest = Join-Path $env:USERPROFILE "abaqus_plugins\abaqus_ai_bridge"
$ClientDest = Join-Path $env:USERPROFILE ".abaqus_ai_bridge"
$McpScript = Join-Path $ClientDest "abaqus_mcp_server.py"

New-Item -ItemType Directory -Force -Path $PluginDest | Out-Null
New-Item -ItemType Directory -Force -Path $ClientDest | Out-Null

Copy-Item -Force (Join-Path $RepoRoot "plugin\abaqus_ai_bridge\abaqus_ai_bridge_plugin.py") $PluginDest
Copy-Item -Force (Join-Path $RepoRoot "plugin\abaqus_ai_bridge\abaqus_ai_bridge_kernel.py") $PluginDest
Copy-Item -Force (Join-Path $RepoRoot "client\abaqus_ai_client.py") $ClientDest
Copy-Item -Force (Join-Path $RepoRoot "mcp\abaqus_mcp_server.py") $ClientDest
Copy-Item -Force (Join-Path $RepoRoot "AI_HANDOFF.md") $ClientDest

Write-Host "Installed Abaqus AI Bridge Plug-in to: $PluginDest" -ForegroundColor Green
Write-Host "Installed universal CLI client to:     $ClientDest\abaqus_ai_client.py" -ForegroundColor Green
Write-Host "Installed standard MCP Server to:      $McpScript" -ForegroundColor Green
Write-Host ""
Write-Host "Next step: Restart Abaqus/CAE. The bridge auto-starts (~1.5s) under Plug-ins -> AI Bridge." -ForegroundColor Cyan
Write-Host "Optional MCP client config snippet (Cursor / Claude / Antigravity / Codex):" -ForegroundColor Yellow
$escaped = $McpScript.Replace("\", "\\")
Write-Host @"
{
  "mcpServers": {
    "abaqus": {
      "command": "python",
      "args": ["$escaped"]
    }
  }
}
"@
