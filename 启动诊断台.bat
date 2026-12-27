@echo off
chcp 65001 >nul
setlocal EnableExtensions DisableDelayedExpansion
pushd "%~dp0" || exit /b 1
set "PYTHON_CMD="
call :probe python
if not defined PYTHON_CMD call :probe py -3.12
if not defined PYTHON_CMD call :probe py -3.11
if not defined PYTHON_CMD call :probe py -3
if not defined PYTHON_CMD (
    echo 未找到 Python 3.11 或更高版本。请安装 Python 并将其加入 PATH。
    goto failed
)

echo 正在检查本机 Board Agent 服务…
%PYTHON_CMD% -B -X utf8 -m board_agent.launcher --background
if errorlevel 1 goto failed
popd
exit /b 0

:failed
echo 诊断台未启动。
popd
pause
exit /b 1

:probe
%* -B -c "import sys; sys.exit(sys.version_info < (3,11))" >nul 2>&1
if not errorlevel 1 set "PYTHON_CMD=%*"
exit /b
