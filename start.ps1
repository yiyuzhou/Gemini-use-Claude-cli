param(
    [ValidateSet("pinggy", "cloudflare")]
    [string]$Tunnel = "pinggy"
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
$ProjectDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $ProjectDir

$LogsDir = Join-Path $ProjectDir "logs"
if (-not (Test-Path $LogsDir)) {
    New-Item -ItemType Directory -Path $LogsDir | Out-Null
}

$EnvFile = Join-Path $ProjectDir ".env"
$EnvExample = Join-Path $ProjectDir ".env.example"

if (-not (Test-Path $EnvFile)) {
    Copy-Item $EnvExample $EnvFile
}

# 读取 .env 并确保 SECRET_TOKEN 存在
$envLines = Get-Content $EnvFile -Encoding UTF8
$hasToken = $false
$token = ""
$port = "8765"

for ($i = 0; $i -lt $envLines.Count; $i++) {
    if ($envLines[$i] -match "^SECRET_TOKEN=(.*)$") {
        $val = $Matches[1].Trim()
        if ($val -ne "") {
            $hasToken = $true
            $token = $val
        } else {
            $bytes = New-Object byte[] 32
            [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
            $token = ($bytes | ForEach-Object { $_.ToString("x2") }) -join ""
            $envLines[$i] = "SECRET_TOKEN=$token"
            $hasToken = $true
        }
    } elseif ($envLines[$i] -match "^PORT=(.*)$") {
        $p = $Matches[1].Trim()
        if ($p -ne "") { $port = $p }
    }
}

if (-not $hasToken) {
    $bytes = New-Object byte[] 32
    [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    $token = ($bytes | ForEach-Object { $_.ToString("x2") }) -join ""
    $envLines += "SECRET_TOKEN=$token"
}

Set-Content -Path $EnvFile -Value $envLines -Encoding UTF8

$pythonExe = Join-Path $ProjectDir ".venv\Scripts\python.exe"
if (-not (Test-Path $pythonExe)) {
    Write-Error "未找到虚拟环境 Python: $pythonExe"
}

$serverOut = Join-Path $LogsDir "server.out.log"
$serverErr = Join-Path $LogsDir "server.err.log"

Write-Host "[1/3] 正在启动本地 Claude CLI MCP 服务 (127.0.0.1:$port)..." -ForegroundColor Cyan
$serverProc = Start-Process -FilePath $pythonExe `
    -ArgumentList "server.py" `
    -WorkingDirectory $ProjectDir `
    -RedirectStandardOutput $serverOut `
    -RedirectStandardError $serverErr `
    -PassThru `
    -NoNewWindow

try {
    $healthUrl = "http://127.0.0.1:$port/$token/health"
    $ready = $false
    for ($i = 0; $i -lt 30; $i++) {
        if ($serverProc.HasExited) {
            Write-Host "本地服务提前退出，错误日志如下：" -ForegroundColor Red
            Get-Content $serverErr -ErrorAction SilentlyContinue
            exit 1
        }
        try {
            $resp = Invoke-WebRequest -Uri $healthUrl -UseBasicParsing -TimeoutSec 2
            if ($resp.StatusCode -eq 200) {
                $ready = $true
                break
            }
        } catch {
            Start-Sleep -Milliseconds 400
        }
    }

    if (-not $ready) {
        Write-Host "本地服务启动超时，请检查 $serverErr" -ForegroundColor Red
        exit 1
    }

    Write-Host "[2/3] 本地服务已就绪: $healthUrl" -ForegroundColor Green

    $ErrorActionPreference = "Continue"
    $printedUrl = $false

    if ($Tunnel -eq "pinggy") {
        $sshCandidates = @(
            (Get-Command ssh.exe -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source -ErrorAction SilentlyContinue),
            "$env:WINDIR\System32\OpenSSH\ssh.exe"
        )
        $sshExe = $null
        foreach ($c in $sshCandidates) {
            if ($c -and (Test-Path $c)) { $sshExe = $c; break }
        }
        if (-not $sshExe) {
            Write-Error "未找到 ssh.exe，请安装 Windows OpenSSH 客户端或使用 .\start.ps1 -Tunnel cloudflare。"
        }

        Write-Host "[3/3] 正在启动 Pinggy 443 HTTPS 隧道（免注册，支持代理环境）..." -ForegroundColor Cyan
        & $sshExe -p 443 -o StrictHostKeyChecking=no -o ServerAliveInterval=30 -o ExitOnForwardFailure=yes -T -R "0:127.0.0.1:$port" a.pinggy.io 2>&1 | ForEach-Object {
            $line = "$_"
            if (-not $printedUrl -and $line -match "(https://[a-zA-Z0-9.-]+\.(?:pinggy-free\.link|pinggy\.net|pinggy\.link))") {
                $tunnelBase = $Matches[1]
                $printedUrl = $true
                Write-Host ""
                Write-Host "============================================================" -ForegroundColor Green
                Write-Host " Gemini 客户端「MCP 服务器网址」请填：" -ForegroundColor Yellow
                Write-Host " $tunnelBase/$token/mcp" -ForegroundColor Green
                Write-Host ""
                Write-Host " 本地健康检查: $healthUrl" -ForegroundColor Gray
                Write-Host " 提示: 免费 Pinggy 隧道单次有效 60 分钟，到期重跑 .\start.ps1 即可" -ForegroundColor Gray
                Write-Host "       如需 Cloudflare 隧道可运行: .\start.ps1 -Tunnel cloudflare" -ForegroundColor Gray
                Write-Host " 按 Ctrl+C 停止服务和隧道" -ForegroundColor Gray
                Write-Host "============================================================" -ForegroundColor Green
                Write-Host ""
            }
            Write-Host $line
        }
    } else {
        $cfCandidates = @(
            (Get-Command cloudflared -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source -ErrorAction SilentlyContinue),
            "$env:ProgramFiles\cloudflared\cloudflared.exe",
            "${env:ProgramFiles(x86)}\cloudflared\cloudflared.exe",
            "$env:LOCALAPPDATA\Microsoft\WinGet\Links\cloudflared.exe"
        )
        $cfExe = $null
        foreach ($c in $cfCandidates) {
            if ($c -and (Test-Path $c)) { $cfExe = $c; break }
        }
        if (-not $cfExe) {
            Write-Error "未找到 cloudflared.exe，请先安装 Cloudflare.cloudflared。"
        }

        Write-Host "[3/3] 正在启动 Cloudflare Quick Tunnel..." -ForegroundColor Cyan
        & $cfExe tunnel --url "http://127.0.0.1:$port" 2>&1 | ForEach-Object {
            $line = "$_"
            if (-not $printedUrl -and $line -match "(https://[a-zA-Z0-9-]+\.trycloudflare\.com)") {
                $tunnelBase = $Matches[1]
                $printedUrl = $true
                Write-Host ""
                Write-Host "============================================================" -ForegroundColor Green
                Write-Host " Gemini 客户端「MCP 服务器网址」请填：" -ForegroundColor Yellow
                Write-Host " $tunnelBase/$token/mcp" -ForegroundColor Green
                Write-Host ""
                Write-Host " 本地健康检查: $healthUrl" -ForegroundColor Gray
                Write-Host " 按 Ctrl+C 停止服务和隧道" -ForegroundColor Gray
                Write-Host "============================================================" -ForegroundColor Green
                Write-Host ""
            }
            Write-Host $line
        }
    }
}
finally {
    if ($serverProc -and -not $serverProc.HasExited) {
        Write-Host "`n正在停止本地 MCP 服务 (PID=$($serverProc.Id))..." -ForegroundColor Yellow
        Stop-Process -Id $serverProc.Id -Force -ErrorAction SilentlyContinue
    }
}
