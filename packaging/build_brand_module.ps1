# 把「署名封印」模块编译成二进制：让作者名不再以可读常量出现在解包产物里。
# 这是可选强化步骤。用法（在 docflow 目录）：
#   .\packaging\build_brand_module.ps1          编译并就地安装 .pyd（后续打包会自动携带）
#   .\packaging\build_brand_module.ps1 -Clean   删除 .pyd，退回源码形态
# 依赖：pip install nuitka，以及可用的 C 编译器（MSVC Build Tools / MinGW64）。
param(
    [switch]$Clean,
    [string]$OutputDir = "build\brandmod"
)
$ErrorActionPreference = "Stop"
$root = Split-Path $PSScriptRoot -Parent
$srcRel = Join-Path "backend\services" "brand_guard.py"
$dstDir = Join-Path $root "backend\services"

function Say($m, $c = "Cyan") { Write-Host $m -ForegroundColor $c }

Push-Location $root
try {
    if ($Clean) {
        $gone = Get-ChildItem (Join-Path $dstDir "brand_guard*.pyd") -ErrorAction SilentlyContinue
        if (-not $gone) { Say "没有已编译的封印模块，无需清理" "Gray"; return }
        $gone | Remove-Item -Force
        Say "已删除：$($gone.Name -join ', ') -> 退回源码形态" "Green"
        return
    }

    Say "[1/4] 检查 Nuitka 与 C 编译器"
    & python -m nuitka --version
    if ($LASTEXITCODE -ne 0) { throw "未安装 Nuitka：先跑 pip install nuitka" }

    Say "[2/4] 编译 $srcRel 为扩展模块"
    & python -m nuitka --module $srcRel `
        --nofollow-import-to=backend.config `
        --nofollow-import-to=backend.utils.logger `
        --output-dir=$OutputDir --remove-output
    if ($LASTEXITCODE -ne 0) { throw "Nuitka 编译失败" }

    $pyd = Get-ChildItem (Join-Path $root (Join-Path $OutputDir "brand_guard*.pyd")) |
        Sort-Object LastWriteTime -Descending | Select-Object -First 1
    if (-not $pyd) { throw "编译未产出 .pyd（检查上面的 Nuitka 输出）" }

    Say "[3/4] 安装到 backend\services 并验证加载的是二进制"
    Copy-Item $pyd.FullName $dstDir -Force
    & python -c "from backend.services import brand_guard as g; import sys; `
assert g.seal_compiled(), '仍然加载的是 .py 源码，编译未生效'; `
r = g.report(force=True); `
assert r['verified'] and not r['blocked'], r.get('reason'); `
print('  loader:', type(g.__loader__).__name__, '| checks:', sum(1 for c in r['checks'] if c['ok']), '/', len(r['checks']))"
    if ($LASTEXITCODE -ne 0) { throw "二进制封印自检未通过，已回滚" }

    Say "[4/4] 跑授权回归"
    & python -m pytest tests/test_brand_guard.py -q
    if ($LASTEXITCODE -ne 0) { throw "tests/test_brand_guard.py 失败" }

    Say "完成。接下来：
  - 正常发布：.\packaging\release.ps1 （docflow.spec 会自动改为携带 .pyd 并从字节码里摘掉该模块）
  - 恢复源码形态开发：.\packaging\build_brand_module.ps1 -Clean
  - 「关于与授权」页会显示 封印：二进制（Nuitka），这是判定是否真的强化了的最快办法" "Green"
}
finally { Pop-Location }