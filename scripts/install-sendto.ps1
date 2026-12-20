<#
.SYNOPSIS
  Optional user-initiated Windows "SendTo" integration for tg-comic-dl (Workflow #06).
  NEVER executed automatically; run manually only if you want right-click -> Send to -> 纸飞机资源下载器.
  Sends ONLY the selected file path to the running local server (127.0.0.1:18666) without spawning a second writer process.
#>
param(
  [switch]$Uninstall,
  [string]$ServerUrl = "http://127.0.0.1:18666"
)

$ErrorActionPreference = "Stop"
$SendToDir = [Environment]::GetFolderPath("SendTo")
$CmdPath = Join-Path $SendToDir "纸飞机资源下载器(导入清单).cmd"

if ($Uninstall) {
  if (Test-Path $CmdPath) {
    Remove-Item -Force $CmdPath
    Write-Host "已移除 Windows 发送到快捷入口：$CmdPath"
  } else {
    Write-Host "未找到已安装的发送到入口。"
  }
  exit 0
}

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$PyExe = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$CmdBody = @"
@echo off
chcp 65001 >nul
if "%~1"=="" exit /b 0
"$PyExe" -c "import json,pathlib,sys,urllib.request; p=pathlib.Path(sys.argv[1]); data=json.dumps({'filename':p.name,'content':p.read_text(encoding='utf-8-sig',errors='replace')}).encode('utf-8'); req=urllib.request.Request('$ServerUrl/api/import/file',data=data,headers={'Content-Type':'application/json'},method='POST'); print(urllib.request.urlopen(req,timeout=10).read().decode('utf-8'))" "%~1"
"@

[System.IO.File]::WriteAllText($CmdPath, $CmdBody.Replace("`n", "`r`n"), (New-Object System.Text.UTF8Encoding($false)))
Write-Host "已按需安装 Windows 发送到入口：$CmdPath"
Write-Host "说明：仅向运行中的本机窗口发送所选清单文件，不会启动第二套下载进程。运行 -Uninstall 可随时移除。"
