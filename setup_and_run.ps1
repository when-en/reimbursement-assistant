param(
    [switch]$SetupOnly,
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"
$utf8 = New-Object System.Text.UTF8Encoding($false)
[Console]::OutputEncoding = $utf8
$OutputEncoding = $utf8
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"
$env:PIP_DISABLE_PIP_VERSION_CHECK = "1"

$projectDirectory = Split-Path -Parent $MyInvocation.MyCommand.Path
$venvDirectory = Join-Path $projectDirectory ".venv"
$venvPython = Join-Path $venvDirectory "Scripts\python.exe"
$requirementsPath = Join-Path $projectDirectory "requirements.txt"
$requirementsStamp = Join-Path $venvDirectory ".requirements.sha256"
$applicationPath = Join-Path $projectDirectory "reimbursement_automation.py"
$configPath = Join-Path $projectDirectory "报销配置.json"
$exampleConfigPath = Join-Path $projectDirectory "报销配置.example.json"

Set-Location -LiteralPath $projectDirectory

function Get-PythonInfo {
    param(
        [Parameter(Mandatory = $true)][string]$Command,
        [string[]]$PrefixArguments = @()
    )

    try {
        $probe = & $Command @PrefixArguments -c `
            "import json,sys; print(json.dumps({'executable':sys.executable,'version':list(sys.version_info[:3])}))" `
            2>$null
        if ($LASTEXITCODE -ne 0 -or -not $probe) {
            return $null
        }
        $info = ($probe | Select-Object -Last 1) | ConvertFrom-Json
        if ([int]$info.version[0] -lt 3 -or (
            [int]$info.version[0] -eq 3 -and [int]$info.version[1] -lt 10
        )) {
            return $null
        }
        return $info
    }
    catch {
        return $null
    }
}

function Resolve-BasePython {
    $launcher = Get-Command "py.exe" -ErrorAction SilentlyContinue
    if ($null -ne $launcher) {
        $info = Get-PythonInfo -Command $launcher.Source -PrefixArguments @("-3")
        if ($null -ne $info) {
            return $info
        }
    }

    $python = Get-Command "python.exe" -ErrorAction SilentlyContinue
    if ($null -ne $python) {
        $info = Get-PythonInfo -Command $python.Source
        if ($null -ne $info) {
            return $info
        }
    }

    return $null
}

function Invoke-NativeProgram {
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [string[]]$Arguments = @(),
        [Parameter(Mandatory = $true)][ref]$ExitCode,
        [switch]$SuppressOutput
    )

    $previousErrorActionPreference = $ErrorActionPreference
    try {
        $ErrorActionPreference = "Continue"
        if ($SuppressOutput) {
            & $FilePath @Arguments *> $null
        }
        else {
            & $FilePath @Arguments
        }
        $ExitCode.Value = [int]$LASTEXITCODE
    }
    finally {
        $ErrorActionPreference = $previousErrorActionPreference
    }
}

function Get-Sha256Hex {
    param([Parameter(Mandatory = $true)][string]$Path)

    $sha256 = [System.Security.Cryptography.SHA256]::Create()
    $stream = [System.IO.File]::OpenRead($Path)
    try {
        $hashBytes = $sha256.ComputeHash($stream)
        return (($hashBytes | ForEach-Object { $_.ToString("x2") }) -join "").ToUpperInvariant()
    }
    finally {
        $stream.Dispose()
        $sha256.Dispose()
    }
}

try {
    Write-Host "========================================"
    Write-Host "  报销材料自动化工具"
    Write-Host "========================================"
    Write-Host ""

    Write-Host "[1/4] 检查 Python 3.10+..."
    $basePython = Resolve-BasePython
    if ($null -eq $basePython) {
        throw @"
未找到 Python 3.10 或更高版本。
请先安装 64 位 Python，安装时勾选“Add Python to PATH”：
https://www.python.org/downloads/windows/

也可在 Windows 终端执行：
winget install -e --id Python.Python.3.12
"@
    }
    $versionText = ($basePython.version -join ".")
    Write-Host "已找到 Python $versionText：$($basePython.executable)"

    Write-Host ""
    Write-Host "[2/4] 检查项目虚拟环境..."
    if (-not (Test-Path -LiteralPath $venvPython)) {
        if (Test-Path -LiteralPath $venvDirectory) {
            throw ("检测到不完整的 .venv。请删除 '{0}' 后重新双击 BAT。" -f $venvDirectory)
        }
        Write-Host "正在创建 .venv（只需创建一次）..."
        $nativeExitCode = 0
        Invoke-NativeProgram -FilePath $basePython.executable `
            -Arguments @("-m", "venv", $venvDirectory) `
            -ExitCode ([ref]$nativeExitCode)
        if ($nativeExitCode -ne 0 -or -not (Test-Path -LiteralPath $venvPython)) {
            throw "创建 .venv 失败。"
        }
    }
    Write-Host "虚拟环境：$venvDirectory"

    Write-Host ""
    Write-Host "[3/4] 检查 Python 依赖..."
    if (-not (Test-Path -LiteralPath $requirementsPath)) {
        throw "缺少 requirements.txt：$requirementsPath"
    }

    $requirementsHash = Get-Sha256Hex -Path $requirementsPath
    $savedHash = ""
    if (Test-Path -LiteralPath $requirementsStamp) {
        $savedHash = ([string](Get-Content -LiteralPath $requirementsStamp -Raw)).Trim()
    }

    $nativeExitCode = 0
    Invoke-NativeProgram -FilePath $venvPython `
        -Arguments @("-c", "import openpyxl, pdfplumber") `
        -ExitCode ([ref]$nativeExitCode) `
        -SuppressOutput
    $importsAvailable = ($nativeExitCode -eq 0)
    if ($savedHash -ne $requirementsHash -or -not $importsAvailable) {
        Write-Host "正在安装 requirements.txt 中的依赖（首次需联网）..."
        Invoke-NativeProgram -FilePath $venvPython `
            -Arguments @("-m", "pip", "install", "--disable-pip-version-check", "-r", $requirementsPath) `
            -ExitCode ([ref]$nativeExitCode)
        if ($nativeExitCode -ne 0) {
            throw "依赖安装失败。请检查网络、pip 镜像或代理设置。"
        }
        [System.IO.File]::WriteAllText($requirementsStamp, $requirementsHash, $utf8)
    }
    else {
        Write-Host "依赖已就绪，无需重复安装。"
    }

    if (-not (Test-Path -LiteralPath $configPath)) {
        if (-not (Test-Path -LiteralPath $exampleConfigPath)) {
            throw "缺少报销配置.json，也没有找到示例配置。"
        }
        Copy-Item -LiteralPath $exampleConfigPath -Destination $configPath
        Write-Host ""
        Write-Host "已根据示例创建：$configPath" -ForegroundColor Yellow
        Write-Host "请先修改其中的发票、模板、输出路径、姓名和银行卡号，然后重新运行。" -ForegroundColor Yellow
        exit 2
    }

    if ($SetupOnly) {
        Write-Host ""
        Write-Host "环境配置完成。"
        exit 0
    }

    Write-Host ""
    Write-Host "[4/4] 启动报销脚本..."
    $applicationArguments = @($applicationPath, "--config", $configPath)
    if ($DryRun) {
        $applicationArguments += "--dry-run"
    }
    $applicationExitCode = 0
    Invoke-NativeProgram -FilePath $venvPython `
        -Arguments $applicationArguments `
        -ExitCode ([ref]$applicationExitCode)
    if ($applicationExitCode -ne 0) {
        exit $applicationExitCode
    }

    exit 0
}
catch {
    Write-Host ""
    Write-Host "[错误] $($_.Exception.Message)" -ForegroundColor Red
    exit 1
}
