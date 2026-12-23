# One-click installer for Abaqus/CAE Standard AI Bridge Plug-in & MCP Server (Windows)
$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$PluginDest = Join-Path $env:USERPROFILE "abaqus_plugins\abaqus_ai_bridge"
$ClientDest = Join-Path $env:USERPROFILE ".abaqus_ai_bridge"
$McpScript = Join-Path $ClientDest "abaqus_mcp_server.py"

function Find-RealPython3 {
    $ErrorActionPreference = "Continue"

    # 1. Check python / python3 on PATH, skipping Microsoft Store WindowsApps stub
    $cmds = @(Get-Command python, python3 -CommandType Application -ErrorAction SilentlyContinue)
    foreach ($cmd in $cmds) {
        $src = $cmd.Source
        if (-not $src -or ($src -match '\\WindowsApps\\')) {
            continue
        }
        try {
            $ver = & $src -c "import sys; print(sys.executable) if sys.version_info[0] >= 3 else sys.exit(1)" 2>$null
            if ($LASTEXITCODE -eq 0 -and $ver) {
                return ($ver | Select-Object -First 1).Trim()
            }
        } catch {}
    }

    # 2. Try Windows Python Launcher (py -3)
    $pyLauncher = Get-Command py -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($pyLauncher -and $pyLauncher.Source) {
        try {
            $ver = & $pyLauncher.Source -3 -c "import sys; print(sys.executable)" 2>$null
            if ($LASTEXITCODE -eq 0 -and $ver) {
                $exe = ($ver | Select-Object -First 1).Trim()
                if (Test-Path $exe) { return $exe }
            }
        } catch {}
    }

    return "python"
}

New-Item -ItemType Directory -Force -Path $PluginDest | Out-Null
New-Item -ItemType Directory -Force -Path $ClientDest | Out-Null

# Clear stale compiled bytecode caches safely (ignore locked files if Abaqus/MCP is currently open)
foreach ($cacheDir in @((Join-Path $PluginDest "__pycache__"), (Join-Path $ClientDest "__pycache__"))) {
    if (Test-Path $cacheDir) {
        Remove-Item -Recurse -Force $cacheDir -ErrorAction SilentlyContinue
    }
}

Copy-Item -Force (Join-Path $RepoRoot "plugin\abaqus_ai_bridge\abaqus_ai_bridge_plugin.py") $PluginDest
Copy-Item -Force (Join-Path $RepoRoot "plugin\abaqus_ai_bridge\abaqus_ai_bridge_kernel.py") $PluginDest
Copy-Item -Force (Join-Path $RepoRoot "client\abaqus_ai_client.py") $ClientDest
Copy-Item -Force (Join-Path $RepoRoot "mcp\abaqus_mcp_server.py") $ClientDest
Copy-Item -Force (Join-Path $RepoRoot "AI_HANDOFF.md") $ClientDest
Copy-Item -Force (Join-Path $RepoRoot "README.md") $ClientDest

$PythonCmd = Find-RealPython3
$escapedPy = $PythonCmd.Replace("\", "\\")
$escapedMcp = $McpScript.Replace("\", "\\")

Write-Host "Installed Abaqus AI Bridge Plug-in to: $PluginDest" -ForegroundColor Green
Write-Host "Installed universal CLI client to:     $ClientDest\abaqus_ai_client.py" -ForegroundColor Green
Write-Host "Installed standard MCP Server to:      $McpScript" -ForegroundColor Green
Write-Host "Detected Python 3 executable:          $PythonCmd" -ForegroundColor Green
Write-Host ""
Write-Host "Next step: Restart Abaqus/CAE. The bridge auto-starts (~1.5s) under Plug-ins -> AI Bridge." -ForegroundColor Cyan
Write-Host "Optional MCP client config snippet (Cursor / Claude / Antigravity / Codex):" -ForegroundColor Yellow
Write-Host @"
{
  "mcpServers": {
    "abaqus": {
      "command": "$escapedPy",
      "args": ["$escapedMcp"]
    }
  }
}
"@
