# Build a Windows MSI installer from the existing PyInstaller output.
#
# Usage (from repo root or anywhere):
#   .\packaging\build_msi.ps1
#   .\packaging\build_msi.ps1 -SkipHarvest      # reuse build\msi_components.wxs
#
# Output:
#   release\DocFlow-Setup-v<version>.msi
#   release\latest_msi.json
#
# WiX 3.14 tools are discovered in:
#   $env:DOCFLOW_WIX_TOOLS
#   %LOCALAPPDATA%\Temp\docflow-wix\wix314\tools
#   packaging\.tools\wix314\tools
# If none are found, the WiX NuGet package is downloaded to %LOCALAPPDATA%\Temp.

param(
    [switch]$SkipHarvest,
    [string]$Version = ""
)

$ErrorActionPreference = "Stop"

$root    = Split-Path $PSScriptRoot -Parent
$cfg     = Join-Path $root "backend\config.py"
$dist    = Join-Path $root "dist\DocFlow"
$build   = Join-Path $root "build\msi"
$relDir  = Join-Path $root "release"
$wxs     = Join-Path $PSScriptRoot "docflow.msi.wxs"
$comps   = Join-Path $root "build\msi_components.wxs"
$icon    = Join-Path $PSScriptRoot "app.ico"
$notice  = Join-Path $PSScriptRoot "msi_notice.rtf"
$loc     = Join-Path $PSScriptRoot "msi_locale.wxl"

function Step([string]$m) { Write-Host $m -ForegroundColor Cyan }

# ---------- 安装向导许可页：由 LICENSE.zh.txt 现生成 RTF ----------
# 装完即显示、且与仓库许可同源；手改一份 RTF 迟早会和 LICENSE.zh.txt 对不上。
function ConvertTo-Rtf([string]$text) {
    $sb = New-Object Text.StringBuilder
    [void]$sb.Append('{\rtf1\ansi\ansicpg936\deff0\deflang2052{\fonttbl{\f0\fnil\fcharset134 SimSun;}}')
    [void]$sb.Append('\viewkind4\uc1\pard\f0\fs20 ')
    foreach ($line in ($text -split "`r?`n")) {
        foreach ($ch in $line.ToCharArray()) {
            $o = [int]$ch
            if ($o -in @(92, 123, 125)) { [void]$sb.Append('\').Append([string]$ch) }
            elseif ($o -lt 128) { [void]$sb.Append([string]$ch) }
            else {
                $v = if ($o -gt 32767) { $o - 65536 } else { $o }
                [void]$sb.Append('\u').Append([string]$v).Append('?')
            }
        }
        # '\par ' 的尾随空格不能省：RTF 控制字以空白结束，写成 "\parDocFlow"
        # 会被解析成一个未知控制字，整段换行就丢了。
        [void]$sb.Append('\par ')
    }
    [void]$sb.Append('}')
    return $sb.ToString()
}

# ---------- version: backend\config.py is the single source of truth ----------
if (-not $Version) {
    $m = [regex]::Match((Get-Content $cfg -Raw), '(?m)^VERSION\s*=\s*[''"`]([^''"`]+)[''"`]')
    if (-not $m.Success) { throw "VERSION not found in $cfg" }
    $Version = $m.Groups[1].Value.Trim()
}
if ($Version -notmatch "^\d+\.\d+\.\d+$") { throw "Invalid version: $Version" }
$tag = "v$Version"

if (-not (Test-Path (Join-Path $dist "DocFlow.exe"))) {
    throw "PyInstaller output missing: $dist\DocFlow.exe. Run release.ps1 first."
}
if (-not (Test-Path $notice)) { throw "License/notice RTF missing: $notice" }
if (-not (Test-Path $loc)) { throw "Localization file missing: $loc" }

New-Item -ItemType Directory -Force -Path $build, $relDir | Out-Null

# 许可页优先用 LICENSE.zh.txt 生成的全文；缺失才退回旧的使用须知
$licSrc = Join-Path $root "LICENSE.zh.txt"
$licRtf = Join-Path $build "license.rtf"
if (Test-Path $licSrc) {
    $zh = [IO.File]::ReadAllText($licSrc, (New-Object Text.UTF8Encoding $true))
    $head = @(
        'DocFlow 文流 - 授权与许可条款（PolyForm Noncommercial License 1.0.0）',
        'Copyright (c) 2026 yunyun123111  https://github.com/yunyun123111/docflow',
        '',
        '点击「下一步」即表示你已阅读并同意以下条款。具法律效力的英文原文以随包 LICENSE 文件为准。',
        '',
        '----------------------------------------------------------------',
        ''
    ) -join "`r`n"
    [IO.File]::WriteAllText($licRtf, (ConvertTo-Rtf ($head + "`r`n" + $zh)), [Text.Encoding]::ASCII)
    $notice = $licRtf
    Step "      License page generated from LICENSE.zh.txt"
} else {
    Write-Host "      WARN: LICENSE.zh.txt missing, falling back to msi_notice.rtf" -ForegroundColor Yellow
}

# ---------- locate WiX 3.x tools ----------
Step "[1/4] Locate WiX tools"
$wix = $null
$candidates = @()
if ($env:DOCFLOW_WIX_TOOLS) { $candidates += $env:DOCFLOW_WIX_TOOLS }
$candidates += (Join-Path $env:LOCALAPPDATA "Temp\docflow-wix\wix314\tools")
$candidates += (Join-Path $PSScriptRoot ".tools\wix314\tools")
foreach ($c in $candidates) {
    if ($c -and (Test-Path (Join-Path $c "candle.exe")) -and (Test-Path (Join-Path $c "light.exe"))) {
        $wix = $c
        break
    }
}
if (-not $wix) {
    Step "      WiX not found; downloading WiX 3.14.1 from NuGet"
    $cache = Join-Path $env:LOCALAPPDATA "Temp\docflow-wix"
    $nupkg = Join-Path $cache "wix.nupkg"
    $target = Join-Path $cache "wix314"
    New-Item -ItemType Directory -Force -Path $cache | Out-Null
    if (-not (Test-Path $nupkg)) {
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        Invoke-WebRequest -Uri "https://api.nuget.org/v3-flatcontainer/wix/3.14.1/wix.3.14.1.nupkg" -OutFile $nupkg -TimeoutSec 300
    }
    if (-not (Test-Path (Join-Path $target "tools\candle.exe"))) {
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        [IO.Compression.ZipFile]::ExtractToDirectory($nupkg, $target, $true)
    }
    $wix = Join-Path $target "tools"
}
Write-Host "      $wix" -ForegroundColor Green
$candle = Join-Path $wix "candle.exe"
$light  = Join-Path $wix "light.exe"
$heat   = Join-Path $wix "heat.exe"

# ---------- harvest files from dist\DocFlow ----------
if ($SkipHarvest -and (Test-Path $comps)) {
    Step "[2/4] Reuse harvested components: $comps"
} else {
    Step "[2/4] Harvest dist\DocFlow into component group"
    & $heat dir $dist -cg DocFlowFiles -gg -scom -sreg -srd -dr INSTALLFOLDER -var var.SourceDir -nologo -out $comps
    if ($LASTEXITCODE -ne 0) { throw "heat.exe failed" }
}

# ---------- compile ----------
Step "[3/4] Compile WiX sources"
Get-ChildItem $build -Filter *.wixobj -ErrorAction SilentlyContinue | Remove-Item -Force
& $candle -nologo "-dProductVersion=$Version" "-dSourceDir=$dist" "-dIconPath=$icon" "-dNoticeRtf=$notice" -ext WixUIExtension -out "$build\" $wxs $comps
if ($LASTEXITCODE -ne 0) { throw "candle.exe failed" }

# ---------- link + embed cabinet ----------
Step "[4/4] Link MSI with embedded cabinet"
$msi = Join-Path $relDir "DocFlow-Setup-$tag.msi"
if (Test-Path $msi) { Remove-Item $msi -Force }
# -sice:ICE60：ICE60 要求带版本信息的文件在 File 表 Language 列有值。它只命中随包的
# 4 个 pdf.js LiberationSans 字体，而 heat 无法标注（WiX 3 的 File 元素没有 Language 属性，
# 硬塞会直接 CNDL0004）。这条检查是为补丁包(.msp)的文件版本规则服务的，而 DocFlow 只发整包
# MSI、靠 MajorUpgrade 升级，从来不打补丁，所以这里静音噪音，而不是绕过真实问题。
& $light -nologo -sice:ICE60 -ext WixUIExtension -loc $loc -out $msi -b $dist (Join-Path $build "docflow.msi.wixobj") (Join-Path $build "msi_components.wixobj")
if ($LASTEXITCODE -ne 0) { throw "light.exe failed" }

# ---------- 修正摘要流里的版权元数据 ----------
# WiX 按 en-us 固定给摘要流写 1252 码页，Subject/Comments 里的中文落地成 0x7F，
# 所以在资源管理器看 msi 的「属性-详细信息」是一片乱码（表体本身是 936，安装界面不受影响）。
# 这里只补摘要，不动 Product/@Language：那是 ProductLanguage，从 1033 改成 2052 会让已装用户
# 检测不到旧版本，升级变成并存两份。将来若加 Authenticode 签名，这一步必须排在签名之前。
Step "      Fixing summary metadata (codepage 936 + copyright strings)"
$msiApi = Join-Path $wix "Microsoft.Deployment.WindowsInstaller.dll"
if (-not (Test-Path -LiteralPath $msiApi)) {
    Write-Host "      WARN: $msiApi missing, summary metadata kept as WiX wrote it" -ForegroundColor Yellow
} else {
    Add-Type -LiteralPath $msiApi
    $openDirect = [Microsoft.Deployment.WindowsInstaller.DatabaseOpenMode]::Direct
    $openRead   = [Microsoft.Deployment.WindowsInstaller.DatabaseOpenMode]::ReadOnly
    $dbSum = New-Object Microsoft.Deployment.WindowsInstaller.Database($msi, $openDirect)
    try {
        $sum = $dbSum.SummaryInfo
        $sum.CodePage = [int16]936
        $sum.Author   = "yunyun123111"
        $sum.Subject  = "DocFlow 文流 · 智能文档整理"
        $sum.Comments = "本地优先，数据不出机器 · Copyright (c) 2026 yunyun123111 · PolyForm Noncommercial License 1.0.0"
        $dbSum.Commit()
    } finally { $dbSum.Dispose() }
    # 回读一遍再认账，别把「以为写进去了」当成写进去了
    $dbCheck = New-Object Microsoft.Deployment.WindowsInstaller.Database($msi, $openRead)
    try {
        $back = $dbCheck.SummaryInfo
        if ($back.CodePage -ne 936 -or -not $back.Subject.Contains("文流")) {
            throw "摘要元数据回读失败: codepage=$($back.CodePage) subject=$($back.Subject)"
        }
    } finally { $dbCheck.Dispose() }
}

$item = Get-Item $msi
$sha  = (Get-FileHash -Algorithm SHA256 $msi).Hash.ToLower()
$latest = [ordered]@{
    version  = $Version
    tag      = $tag
    asset    = $item.Name
    sha256   = $sha
    size     = $item.Length
    built_at = (Get-Date).ToString("yyyy-MM-dd HH:mm:ss")
    format   = "msi"
}
[IO.File]::WriteAllText((Join-Path $relDir "latest_msi.json"), ($latest | ConvertTo-Json), (New-Object System.Text.UTF8Encoding($false)))

Write-Host ""
Write-Host ("OK -> {0}" -f $msi) -ForegroundColor Green
Write-Host ("      {0:N1} MB | sha256 {1}" -f ($item.Length / 1MB), $sha.Substring(0, 12)) -ForegroundColor Green
