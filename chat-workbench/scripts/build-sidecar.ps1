# 构建 Python 解密侧车为单文件 exe，随安装包分发，用户无需安装 Python。
$ErrorActionPreference = 'Stop'
Set-Location (Split-Path -Parent $PSScriptRoot)

python -m pip install --disable-pip-version-check -r sidecar/requirements.txt pyinstaller==6.22.3
if ($LASTEXITCODE -ne 0) {
  throw 'Python build dependencies could not be installed.'
}
python -m PyInstaller `
  --noconfirm `
  --onefile `
  --name cw-sidecar `
  --distpath sidecar/dist `
  --workpath sidecar/build `
  --collect-all sqlcipher3 `
  --collect-all zstandard `
  sidecar/main.py
if ($LASTEXITCODE -ne 0) {
  throw 'PyInstaller failed to build the sidecar.'
}
if (-not (Test-Path 'sidecar/dist/cw-sidecar.exe')) {
  throw 'sidecar/dist/cw-sidecar.exe was not produced.'
}

Write-Output "Sidecar built: sidecar/dist/cw-sidecar.exe"
