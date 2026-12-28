<#
.SYNOPSIS
    Deterministic ultra-slim Windows 11 build & verification pipeline for ClipAtlas Studio v0.3.0.
.DESCRIPTION
    1. Resolves .venv Python, app version (from pyproject.toml), and Inno Setup 6 ISCC.exe
    2. Builds ultra-slim dist\ClipAtlasStudio\ClipAtlasStudio.exe via PyInstaller (--onedir,
       custom .ico, PE version, rthook_slim.py). By default excludes 735 MB CUDA cuBLAS and
       201 MB static FFmpeg/FFprobe (use -WithCuda and/or -BundleFfmpeg for offline full builds).
    3. Audits required core assets/binaries AND asserts pruned bloat is absent in slim mode
    4. Smoke-tests dist\ClipAtlasStudio\ClipAtlasStudio.exe --smoke-check (exit 0 & JSON health)
    5. Compiles Output\ClipAtlasStudio-Setup-Win11-x64.exe via Inno Setup 6 (lzma2/ultra64 solid)
    6. Optionally performs a real silent Inno Setup install into %TEMP%\ClipAtlasStudioInstallTestV03
       -> measures installed folder size -> runs installed --smoke-check -> clean silent uninstall
    7. Prints exact file sizes, version info, and SHA-256 hashes
#>
[CmdletBinding()]
param(
    [string]$Version = "",
    [switch]$Clean,
    [switch]$WithCuda,
    [switch]$BundleFfmpeg,
    [switch]$SkipSmokeCheck,
    [switch]$SkipInstaller,
    [switch]$VerifySilentInstall,
    [string]$SilentInstallDir = ""
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$PackagingDir = $PSScriptRoot
$ProjectRoot = Split-Path -Parent $PackagingDir
$PythonExe = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
$PyprojectFile = Join-Path $ProjectRoot "pyproject.toml"
$SpecFile = Join-Path $PackagingDir "clip_atlas_studio.spec"
$IssFile = Join-Path $PackagingDir "installer.iss"
$DistDir = Join-Path $ProjectRoot "dist\ClipAtlasStudio"
$InternalDir = Join-Path $DistDir "_internal"
$BuildDir = Join-Path $ProjectRoot "build"
$OutputDir = Join-Path $ProjectRoot "Output"
$AppExe = Join-Path $DistDir "ClipAtlasStudio.exe"
$InstallerExe = Join-Path $OutputDir "ClipAtlasStudio-Setup-Win11-x64.exe"

if (-not $Version) {
    $Version = "0.3.0"
    if (Test-Path $PyprojectFile) {
        $match = Select-String -Path $PyprojectFile -Pattern '^\s*version\s*=\s*"([^"]+)"' | Select-Object -First 1
        if ($match) {
            $Version = $match.Matches[0].Groups[1].Value
        }
    }
}

function Resolve-ToolPath {
    param(
        [string]$EnvName,
        [string]$CommandName
    )
    $envVal = [Environment]::GetEnvironmentVariable($EnvName)
    if ($envVal -and (Test-Path $envVal)) {
        return (Resolve-Path $envVal).Path
    }
    $cmd = Get-Command $CommandName -ErrorAction SilentlyContinue
    if ($cmd) {
        return $cmd.Source
    }
    throw "Required tool '$CommandName' not found on PATH and $EnvName is unset."
}

function Resolve-IsccPath {
    $cmd = Get-Command "ISCC.exe" -ErrorAction SilentlyContinue
    if ($cmd) {
        return $cmd.Source
    }
    $candidates = @(
        (Join-Path $env:LOCALAPPDATA "Programs\Inno Setup 6\ISCC.exe"),
        (Join-Path ${env:ProgramFiles(x86)} "Inno Setup 6\ISCC.exe"),
        (Join-Path $env:ProgramFiles "Inno Setup 6\ISCC.exe")
    )
    foreach ($candidate in $candidates) {
        if ($candidate -and (Test-Path $candidate)) {
            return $candidate
        }
    }
    throw "Inno Setup 6 ISCC.exe not found. Install JRSoftware.InnoSetup via winget."
}

function Invoke-ExeSmokeCheck {
    param(
        [string]$ExePath,
        [string]$ExpectedVersion,
        [bool]$RequireBundledFfmpeg = $false
    )
    $stdoutFile = Join-Path $env:TEMP ("clipatlas_smoke_out_{0}.txt" -f [guid]::NewGuid().ToString("N"))
    $stderrFile = Join-Path $env:TEMP ("clipatlas_smoke_err_{0}.txt" -f [guid]::NewGuid().ToString("N"))
    $prevPyIo = $env:PYTHONIOENCODING
    $env:PYTHONIOENCODING = "utf-8"
    try {
        $proc = Start-Process -FilePath $ExePath -ArgumentList "--smoke-check" `
            -RedirectStandardOutput $stdoutFile -RedirectStandardError $stderrFile `
            -PassThru -WindowStyle Hidden
        $null = $proc.Handle
        $finished = $proc.WaitForExit(60000)
        if (-not $finished) {
            try { $proc.Kill() } catch {}
            throw "Smoke check timed out after 60s for $ExePath"
        }
        $proc.Refresh()
        $exitCode = $proc.ExitCode
        $stdoutText = if (Test-Path $stdoutFile) { (Get-Content -Raw -Encoding UTF8 $stdoutFile) } else { "" }
        $stderrText = if (Test-Path $stderrFile) { (Get-Content -Raw -Encoding UTF8 $stderrFile) } else { "" }
        if ($null -eq $exitCode -or $exitCode -ne 0) {
            throw "Smoke check failed (exit $exitCode) for $ExePath`nSTDOUT: $stdoutText`nSTDERR: $stderrText"
        }
        $jsonLine = ($stdoutText -split "`r?`n" | Where-Object { $_.Trim().StartsWith("{") } | Select-Object -Last 1)
        if (-not $jsonLine) {
            throw "Smoke check did not emit JSON health payload for $ExePath`nSTDOUT: $stdoutText`nSTDERR: $stderrText"
        }
        $parsed = $jsonLine | ConvertFrom-Json
        if ($parsed.smoke_check -ne "ok" -or $parsed.health.ok -ne $true) {
            throw "Smoke check payload invalid: $jsonLine"
        }
        if ($RequireBundledFfmpeg -and $parsed.health.ffmpeg_ok -ne $true) {
            throw "Bundled ffmpeg_ok is false in smoke check: $jsonLine"
        }
        $rssMb = if ($parsed.health.PSObject.Properties["memory_rss_mb"]) { $parsed.health.memory_rss_mb } else { "n/a" }
        $cudaSrc = if ($parsed.health.PSObject.Properties["cuda_runtime_source"]) { $parsed.health.cuda_runtime_source } else { "n/a" }
        Write-Host ("  Health OK : version={0} rss={1}MB gpu={2} cuda_ready={3} cuda_src={4} wasapi={5} ffmpeg={6}" -f `
            $parsed.health.version, $rssMb, $parsed.health.gpu_name, $parsed.health.cuda_ready, `
            $cudaSrc, $parsed.health.wasapi_ok, $parsed.health.ffmpeg_ok)
        if ($ExpectedVersion -and $parsed.health.version -and $parsed.health.version -ne $ExpectedVersion) {
            Write-Warning "Smoke check version ($($parsed.health.version)) differs from build version ($ExpectedVersion)."
        }
        Write-Host "  Smoke check PASSED (exit code 0): $ExePath"
    }
    finally {
        $env:PYTHONIOENCODING = $prevPyIo
        Remove-Item -Force -ErrorAction SilentlyContinue $stdoutFile, $stderrFile
    }
}

function Invoke-ExeGuiSmokeCheck {
    param(
        [string]$ExePath
    )
    $stdoutFile = Join-Path $env:TEMP ("clipatlas_guismoke_out_{0}.txt" -f [guid]::NewGuid().ToString("N"))
    $stderrFile = Join-Path $env:TEMP ("clipatlas_guismoke_err_{0}.txt" -f [guid]::NewGuid().ToString("N"))
    $prevPyIo = $env:PYTHONIOENCODING
    $env:PYTHONIOENCODING = "utf-8"
    try {
        $proc = Start-Process -FilePath $ExePath -ArgumentList "--gui-smoke-check" `
            -RedirectStandardOutput $stdoutFile -RedirectStandardError $stderrFile `
            -PassThru
        $null = $proc.Handle
        $finished = $proc.WaitForExit(45000)
        if (-not $finished) {
            try { $proc.Kill() } catch {}
            $outSnap = if (Test-Path $stdoutFile) { (Get-Content -Raw -Encoding UTF8 $stdoutFile) } else { "" }
            $errSnap = if (Test-Path $stderrFile) { (Get-Content -Raw -Encoding UTF8 $stderrFile) } else { "" }
            throw "GUI smoke check timed out after 45s for $ExePath`nSTDOUT: $outSnap`nSTDERR: $errSnap"
        }
        $proc.Refresh()
        $exitCode = $proc.ExitCode
        $stdoutText = if (Test-Path $stdoutFile) { (Get-Content -Raw -Encoding UTF8 $stdoutFile) } else { "" }
        $stderrText = if (Test-Path $stderrFile) { (Get-Content -Raw -Encoding UTF8 $stderrFile) } else { "" }
        if ($null -eq $exitCode -or $exitCode -ne 0) {
            throw "GUI smoke check failed (exit $exitCode) for $ExePath`nSTDOUT: $stdoutText`nSTDERR: $stderrText"
        }
        $jsonLine = ($stdoutText -split "`r?`n" | Where-Object { $_.Trim().StartsWith("{") } | Select-Object -Last 1)
        if (-not $jsonLine) {
            throw "GUI smoke check did not emit JSON payload for $ExePath`nSTDOUT: $stdoutText`nSTDERR: $stderrText"
        }
        $parsed = $jsonLine | ConvertFrom-Json
        if ($parsed.gui_smoke_check -ne "ok") {
            throw "GUI smoke check payload invalid: $jsonLine"
        }
        Write-Host ("  GUI Smoke OK: title='{0}' pywebview_api={1} overlay_ok={2} renderer={3}" -f `
            $parsed.title, $parsed.has_pywebview_api, $parsed.overlay_ok, $parsed.renderer)
        Write-Host "  GUI smoke check PASSED (exit code 0): $ExePath"
    }
    finally {
        $env:PYTHONIOENCODING = $prevPyIo
        Remove-Item -Force -ErrorAction SilentlyContinue $stdoutFile, $stderrFile
    }
}

$swTotal = [System.Diagnostics.Stopwatch]::StartNew()
Write-Host "=== ClipAtlas Studio Win11 Ultra-Slim Build (v$Version) ==="
Write-Host "Project root  : $ProjectRoot"

if (-not (Test-Path $PythonExe)) {
    throw "Desktop venv python not found: $PythonExe"
}
if (-not (Test-Path $SpecFile)) {
    throw "PyInstaller spec not found: $SpecFile"
}

$env:CLIP_ATLAS_VERSION = $Version
$env:CLIP_ATLAS_BUNDLE_CUDA = if ($WithCuda) { "1" } else { "0" }
$env:CLIP_ATLAS_BUNDLE_FFMPEG = if ($BundleFfmpeg) { "1" } else { "0" }

if ($BundleFfmpeg) {
    $FfmpegPath = Resolve-ToolPath -EnvName "CLIP_ATLAS_FFMPEG" -CommandName "ffmpeg"
    $FfprobePath = Resolve-ToolPath -EnvName "CLIP_ATLAS_FFPROBE" -CommandName "ffprobe"
    $env:CLIP_ATLAS_FFMPEG = $FfmpegPath
    $env:CLIP_ATLAS_FFPROBE = $FfprobePath
    Write-Host "Bundle FFmpeg : YES ($FfmpegPath)"
}
else {
    Remove-Item Env:CLIP_ATLAS_FFMPEG -ErrorAction SilentlyContinue
    Remove-Item Env:CLIP_ATLAS_FFPROBE -ErrorAction SilentlyContinue
    Write-Host "Bundle FFmpeg : NO (ultra-slim default; resolves system PATH / user tools / wave)"
}

Write-Host "Python        : $PythonExe"
Write-Host ("Bundle CUDA   : {0}" -f $(if ($WithCuda) { "YES (-WithCuda)" } else { "NO (ultra-slim default; on-demand Settings pack + auto-discovery)" }))

if ($Clean) {
    foreach ($dir in @($BuildDir, $DistDir)) {
        if (Test-Path $dir) {
            Write-Host "Cleaning $dir ..."
            Remove-Item -Recurse -Force $dir
        }
    }
    if (Test-Path $InstallerExe) {
        Remove-Item -Force $InstallerExe
    }
}

Write-Host "`n[1/4] Running PyInstaller (--onedir)..."
Push-Location $ProjectRoot
try {
    & $PythonExe -m PyInstaller --noconfirm --clean $SpecFile
    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller failed with exit code $LASTEXITCODE"
    }
}
finally {
    Pop-Location
}

if (-not (Test-Path $AppExe)) {
    throw "Expected executable not found after build: $AppExe"
}

Write-Host "`n[2/4] Auditing bundled core assets, binaries & slimness invariants..."
$requiredBundleFiles = @(
    "ui\index.html",
    "ui\overlay.html",
    "ui\app.js",
    "ui\overlay.js",
    "ui\styles.css",
    "assets\clip_atlas_studio.ico",
    "clip_atlas\render\templates\base.html",
    "ctranslate2\ctranslate2.dll",
    "ctranslate2\cudnn64_9.dll",
    "onnxruntime\capi\onnxruntime.dll",
    "onnxruntime\capi\onnxruntime_pybind11_state.pyd",
    "webview\lib\Microsoft.Web.WebView2.Core.dll",
    "webview\lib\Microsoft.Web.WebView2.WinForms.dll",
    "webview\lib\runtimes\win-arm64\native\WebView2Loader.dll",
    "webview\lib\runtimes\win-x64\native\WebView2Loader.dll",
    "webview\lib\runtimes\win-x86\native\WebView2Loader.dll"
)
if ($BundleFfmpeg) {
    $requiredBundleFiles += @("ffmpeg.exe", "ffprobe.exe")
}
foreach ($rel in $requiredBundleFiles) {
    $full = Join-Path $InternalDir $rel
    if (-not (Test-Path $full)) {
        throw "Required bundled file missing: $full"
    }
}

$vadOnnx = Get-ChildItem -Path $InternalDir -Recurse -Filter "*silero_vad*.onnx" -ErrorAction SilentlyContinue | Select-Object -First 1
if (-not $vadOnnx) {
    throw "Silero VAD .onnx model missing from _internal bundle!"
}
$wv2 = Get-ChildItem -Path $InternalDir -Recurse -Filter "WebView2Loader.dll" -ErrorAction SilentlyContinue | Select-Object -First 1
if (-not $wv2) {
    throw "WebView2Loader.dll missing from _internal bundle!"
}

# Verify pruned bloat is absent in slim mode
$forbiddenPaths = @("av", "av.libs", "scipy", "scipy.libs", "pywt", "hf_xet")
if (-not $WithCuda) {
    $forbiddenPaths += @("nvidia")
}
if (-not $BundleFfmpeg) {
    $forbiddenPaths += @("ffmpeg.exe", "ffprobe.exe")
}
foreach ($rel in $forbiddenPaths) {
    $check = Join-Path $InternalDir $rel
    if (Test-Path $check) {
        throw "Slimness audit failed: pruned bloat leaked into bundle: $check"
    }
}

$cublasDir = Join-Path $InternalDir "nvidia\cublas\bin"
$cublasDll = Join-Path $cublasDir "cublas64_12.dll"
$cublasLtDll = Join-Path $cublasDir "cublasLt64_12.dll"
if ($WithCuda) {
    if (-not ((Test-Path $cublasDll) -and (Test-Path $cublasLtDll))) {
        throw "CUDA bundling enabled (-WithCuda) but cublas64_12.dll / cublasLt64_12.dll missing from $cublasDir"
    }
    $cudaMb = ((Get-Item $cublasDll).Length + (Get-Item $cublasLtDll).Length) / 1MB
    Write-Host ("  CUDA DLLs   : bundled ({0:N2} MB) + ctranslate2\cudnn64_9.dll" -f $cudaMb)
}
else {
    Write-Host "  CUDA DLLs   : excluded (ultra-slim); ctranslate2\cudnn64_9.dll kept (0.25 MB) for 1-click GPU pack"
}
Write-Host ("  Silero VAD  : {0}" -f $vadOnnx.Name)
Write-Host ("  WebView2    : {0}" -f $wv2.FullName.Substring($InternalDir.Length + 1))

$distBytes = (Get-ChildItem -Recurse -File $DistDir | Measure-Object -Property Length -Sum).Sum
$appInfo = Get-Item $AppExe
$appHash = (Get-FileHash -Path $AppExe -Algorithm SHA256).Hash
$fileVer = $appInfo.VersionInfo.FileVersion
Write-Host ("  Built exe   : {0} ({1:N0} bytes / {2:N2} MB, FileVersion={3})" -f $AppExe, $appInfo.Length, ($appInfo.Length / 1MB), $fileVer)
Write-Host ("  Bundle dir  : {0} ({1:N0} bytes / {2:N2} MB)" -f $DistDir, $distBytes, ($distBytes / 1MB))
Write-Host ("  App SHA-256 : {0}" -f $appHash)

if (-not $SkipSmokeCheck) {
    Write-Host "`n[3/4] Smoke-testing dist\ClipAtlasStudio\ClipAtlasStudio.exe (--smoke-check + --gui-smoke-check) ..."
    Invoke-ExeSmokeCheck -ExePath $AppExe -ExpectedVersion $Version -RequireBundledFfmpeg ([bool]$BundleFfmpeg)
    Invoke-ExeGuiSmokeCheck -ExePath $AppExe
}
else {
    Write-Host "`n[3/4] Skipping smoke check (-SkipSmokeCheck)."
}

if (-not $SkipInstaller) {
    Write-Host "`n[4/4] Compiling Inno Setup 6 installer (lzma2/ultra64 solid)..."
    $IsccExe = Resolve-IsccPath
    Write-Host "  ISCC        : $IsccExe"
    if (-not (Test-Path $OutputDir)) {
        New-Item -ItemType Directory -Force -Path $OutputDir | Out-Null
    }
    & $IsccExe "/DMyAppVersion=$Version" $IssFile
    if ($LASTEXITCODE -ne 0) {
        throw "ISCC.exe failed with exit code $LASTEXITCODE"
    }
    if (-not (Test-Path $InstallerExe)) {
        throw "Expected installer not found after ISCC build: $InstallerExe"
    }
    $instInfo = Get-Item $InstallerExe
    $instHash = (Get-FileHash -Path $InstallerExe -Algorithm SHA256).Hash
    Write-Host "`n=== Build Artifacts Summary ==="
    Write-Host ("Installer     : {0}" -f $InstallerExe)
    Write-Host ("Installer size: {0:N0} bytes ({1:N2} MB)" -f $instInfo.Length, ($instInfo.Length / 1MB))
    Write-Host ("SHA-256       : {0}" -f $instHash)

    if ($VerifySilentInstall) {
        Write-Host "`n=== Silent Inno Setup Install -> Smoke-Check -> Uninstall Verification ==="
        $installDir = if ($SilentInstallDir) { $SilentInstallDir } else { Join-Path $env:TEMP "ClipAtlasStudioInstallTestV03" }
        if (Test-Path $installDir) {
            Remove-Item -Recurse -Force $installDir
        }
        $instProc = Start-Process -FilePath $InstallerExe `
            -ArgumentList "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/SP-", "/DIR=`"$installDir`"" `
            -PassThru
        $null = $instProc.Handle
        $instProc.WaitForExit()
        $instProc.Refresh()
        if ($null -eq $instProc.ExitCode -or $instProc.ExitCode -ne 0) {
            throw "Silent installer failed with exit code $($instProc.ExitCode)"
        }
        $installedExe = Join-Path $installDir "ClipAtlasStudio.exe"
        $uninsExe = Join-Path $installDir "unins000.exe"
        if (-not (Test-Path $installedExe)) {
            throw "Installed ClipAtlasStudio.exe missing at $installedExe"
        }
        $installedBytes = (Get-ChildItem -Recurse -File $installDir | Measure-Object -Property Length -Sum).Sum
        Write-Host ("  Installed dir : {0} ({1:N0} bytes / {2:N2} MB)" -f $installDir, $installedBytes, ($installedBytes / 1MB))
        Invoke-ExeSmokeCheck -ExePath $installedExe -ExpectedVersion $Version -RequireBundledFfmpeg ([bool]$BundleFfmpeg)
        Invoke-ExeGuiSmokeCheck -ExePath $installedExe

        if (-not (Test-Path $uninsExe)) {
            throw "Uninstaller unins000.exe missing at $uninsExe"
        }
        $uninsProc = Start-Process -FilePath $uninsExe `
            -ArgumentList "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART" `
            -PassThru
        $null = $uninsProc.Handle
        $uninsProc.WaitForExit()
        $uninsProc.Refresh()
        if ($null -eq $uninsProc.ExitCode -or $uninsProc.ExitCode -ne 0) {
            throw "Silent uninstaller failed with exit code $($uninsProc.ExitCode)"
        }
        Start-Sleep -Seconds 2
        if (Test-Path $installDir) {
            Remove-Item -Recurse -Force $installDir
        }
        Write-Host "Silent install, installed --smoke-check, and clean uninstall PASSED."
    }
}
else {
    Write-Host "`n[4/4] Skipping Inno Setup installer (-SkipInstaller)."
}

$swTotal.Stop()
Write-Host ("`nBuild completed successfully in {0:N1}s." -f $swTotal.Elapsed.TotalSeconds)
