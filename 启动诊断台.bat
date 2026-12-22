@echo off
chcp 65001 >nul
setlocal EnableExtensions DisableDelayedExpansion
pushd "%~dp0" || exit /b 1
set "URL=http://127.0.0.1:8765/"
set "PYTHON_CMD="
call :probe python
if not defined PYTHON_CMD call :probe py -3.12
if not defined PYTHON_CMD call :probe py -3.11
if not defined PYTHON_CMD call :probe py -3
if not defined PYTHON_CMD (
    echo 未找到 Python 3.11 或更高版本。请安装 Python 并将其加入 PATH。
    goto failed
)

call :listening
if not errorlevel 1 (
    echo 端口 8765 已被占用，将直接打开现有服务。若页面不是诊断台，请先释放该端口。
    goto open
)
%PYTHON_CMD% -B -c "import PIL, pymupdf" >nul 2>&1
if not errorlevel 1 goto launch
echo 缺少 Pillow 或 PyMuPDF，安装依赖需要联网。
choice /C YN /N /M "是否使用当前 Python 安装 requirements-web.txt 中的依赖？[Y/N] "
if errorlevel 2 goto failed
if not errorlevel 1 goto failed
%PYTHON_CMD% -m pip install -r "requirements-web.txt"
if errorlevel 1 goto failed
%PYTHON_CMD% -B -c "import PIL, pymupdf"
if errorlevel 1 goto failed

:launch
echo 正在后台启动 Board Agent 诊断台…
%PYTHON_CMD% -B -X utf8 -c "import subprocess,sys; p=subprocess.Popen([sys.executable,'-B','-X','utf8','-m','board_agent.web'],creationflags=subprocess.CREATE_NO_WINDOW); print('PID',p.pid)"
if errorlevel 1 goto failed
for /L %%I in (1,1,20) do (
    call :listening
    if not errorlevel 1 goto open
    timeout /t 1 /nobreak >nul
)
echo 等待服务超时，请检查 8765 端口或在项目目录运行以下命令查看报错：
echo %PYTHON_CMD% -X utf8 -m board_agent.web

:failed
echo 诊断台未启动。
popd
pause
exit /b 1

:open
start "" "%URL%"
popd
exit /b 0

:probe
%* -B -c "import sys; sys.exit(sys.version_info < (3,11))" >nul 2>&1
if not errorlevel 1 set "PYTHON_CMD=%*"
exit /b

:listening
%PYTHON_CMD% -B -c "import socket; s=socket.socket(); s.settimeout(0.5); raise SystemExit(int(s.connect_ex(('127.0.0.1',8765)) != 0))" >nul 2>&1
exit /b %errorlevel%
