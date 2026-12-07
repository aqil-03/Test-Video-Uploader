@echo off
setlocal
cd /d "%~dp0"

if exist ".server-pid" (
  set /p PID=<".server-pid"
  if not "%PID%"=="" (
    taskkill /PID %PID% /F >nul 2>&1
  )
)

rem Fallback: kill a server.py started from this folder's port file
if exist ".server-port" (
  set /p PORT=<".server-port"
  powershell -NoProfile -Command "Get-NetTCPConnection -LocalPort %PORT% -ErrorAction SilentlyContinue | Select-Object -ExpandProperty OwningProcess -Unique | ForEach-Object { Stop-Process -Id $_ -Force -ErrorAction SilentlyContinue }" >nul 2>&1
)

del /q ".server-port" 2>nul
del /q ".server-pid" 2>nul
echo RTX Local stopped.
ping -n 3 127.0.0.1 >nul
