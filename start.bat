@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"

set PYTHONIOENCODING=utf-8
set PYTHONUTF8=1

if not exist ".venv\Scripts\python.exe" (
    echo [1/3] 创建虚拟环境...
    python -m venv .venv
    if errorlevel 1 goto :err
)

echo [2/3] 安装依赖...
".venv\Scripts\python.exe" -m pip install --quiet --disable-pip-version-check -r requirements.txt
if errorlevel 1 goto :err

echo [3/3] 启动 doubao2api ...
echo.
".venv\Scripts\python.exe" run.py %*
goto :eof

:err
echo.
echo 启动失败，请检查上面的错误信息。
pause
exit /b 1
