# Build Windows portable distribution: dist/xhs-insight/xhs-insight.exe
# Usage: powershell -ExecutionPolicy Bypass -File packaging\build.ps1
# 重建时会保留便携版目录中的运行数据（data/reports/.env/登录凭证），但不会打进发布 zip。
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

$python = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $python)) {
    throw "Missing .venv. Create it first: python -m venv .venv; .\.venv\Scripts\python.exe -m pip install -e .[dev,mcp]"
}

& $python -c "import PyInstaller" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host "Installing PyInstaller..."
    & $python -m pip install pyinstaller
    if ($LASTEXITCODE -ne 0) { throw "Failed to install PyInstaller" }
}

& $python -c "import playwright, bs4" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host "Installing browser worker dependencies (playwright + beautifulsoup4)..."
    & $python -c "import playwright" 2>$null
    if ($LASTEXITCODE -ne 0) {
        & $python -m pip install "playwright>=1.40"
        if ($LASTEXITCODE -ne 0) { throw "Failed to install playwright" }
    }
    & $python -c "import bs4" 2>$null
    if ($LASTEXITCODE -ne 0) {
        & $python -m pip install "beautifulsoup4>=4.12"
        if ($LASTEXITCODE -ne 0) { throw "Failed to install beautifulsoup4" }
    }
}

$dist = Join-Path $root "dist\xhs-insight"
$zipPath = Join-Path $root "dist\xhs-insight-windows-x64.zip"

# Preserve runtime files of an existing portable folder (never included in the clean zip)
$preserveRelPaths = @(
    "data",
    "reports",
    ".env",
    "cookies.json",
    "bili_credential.json",
    "config\config.yaml",
    "tools\bilibili-mcp\bili_credential.json"
)
$preserveRoot = Join-Path $env:TEMP ("xhs-insight-preserve-" + [guid]::NewGuid().ToString("N"))
$preserved = @()
if (Test-Path -LiteralPath $dist) {
    New-Item -ItemType Directory -Force -Path $preserveRoot | Out-Null
    foreach ($rel in $preserveRelPaths) {
        $src = Join-Path $dist $rel
        if (-not (Test-Path -LiteralPath $src)) { continue }
        $dest = Join-Path $preserveRoot $rel
        $destParent = Split-Path -Parent $dest
        if (-not (Test-Path -LiteralPath $destParent)) {
            New-Item -ItemType Directory -Force -Path $destParent | Out-Null
        }
        Copy-Item -LiteralPath $src -Destination $dest -Recurse -Force
        $preserved += $rel
    }
    if ($preserved.Count -gt 0) {
        Write-Host ("Preserving runtime files: " + ($preserved -join ", "))
    }
}

try {
    & $python -m PyInstaller --noconfirm --clean (Join-Path $root "packaging\xhs_insight.spec")
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed" }

    if (-not (Test-Path -LiteralPath $dist)) { throw "Build output directory missing: $dist" }

    # Config template and bundled tools (no .env, cookies or credentials)
    $configDir = Join-Path $dist "config"
    New-Item -ItemType Directory -Force -Path $configDir | Out-Null
    Copy-Item -LiteralPath (Join-Path $root "config\config.example.yaml") -Destination (Join-Path $configDir "config.example.yaml") -Force

    $xhsTools = Join-Path $root "tools\xiaohongshu-mcp"
    if (Test-Path -LiteralPath $xhsTools) {
        $target = Join-Path $dist "tools\xiaohongshu-mcp"
        New-Item -ItemType Directory -Force -Path $target | Out-Null
        foreach ($name in @("xiaohongshu-mcp.exe", "xiaohongshu-login.exe")) {
            $source = Join-Path $xhsTools $name
            if (Test-Path -LiteralPath $source) {
                Copy-Item -LiteralPath $source -Destination (Join-Path $target $name) -Force
            }
        }
    } else {
        Write-Warning "tools/xiaohongshu-mcp not found; bundled XHS MCP process will be unavailable"
    }

    $biliScript = Join-Path $root "tools\bilibili-mcp\mcp_server.py"
    if (Test-Path -LiteralPath $biliScript) {
        $target = Join-Path $dist "tools\bilibili-mcp"
        New-Item -ItemType Directory -Force -Path $target | Out-Null
        Copy-Item -LiteralPath $biliScript -Destination (Join-Path $target "mcp_server.py") -Force
    } else {
        Write-Warning "tools/bilibili-mcp/mcp_server.py not found; bundled Bilibili MCP will be unavailable"
    }

    # Privacy guard: never ship local secrets or login credentials in the clean package/zip
    $forbidden = Get-ChildItem -LiteralPath $dist -Recurse -Force -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -in @(".env", "cookies.json", "bili_credential.json", "storage_state.json") }
    if ($forbidden) {
        $forbidden | ForEach-Object { Remove-Item -LiteralPath $_.FullName -Force }
        Write-Warning "Removed local credential files from build output"
    }

    if (Test-Path -LiteralPath $zipPath) { Remove-Item -LiteralPath $zipPath -Force }
    Compress-Archive -Path $dist -DestinationPath $zipPath -Force
} finally {
    # Restore runtime files into the portable folder after clean zip is produced
    if ($preserved.Count -gt 0) {
        foreach ($rel in $preserved) {
            $src = Join-Path $preserveRoot $rel
            $dest = Join-Path $dist $rel
            if (Test-Path -LiteralPath $dest) { Remove-Item -LiteralPath $dest -Recurse -Force -ErrorAction SilentlyContinue }
            $destParent = Split-Path -Parent $dest
            if (-not (Test-Path -LiteralPath $destParent)) {
                New-Item -ItemType Directory -Force -Path $destParent | Out-Null
            }
            Copy-Item -LiteralPath $src -Destination $dest -Recurse -Force
        }
        Write-Host "Restored runtime files into dist folder (excluded from zip)"
    }
    if (Test-Path -LiteralPath $preserveRoot) {
        Remove-Item -LiteralPath $preserveRoot -Recurse -Force -ErrorAction SilentlyContinue
    }
}

Write-Host "Build complete: $dist"
Write-Host "Portable zip: $zipPath"
