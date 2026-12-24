@echo off
chcp 936 >nul
setlocal EnableExtensions
cd /d "%~dp0"
title 翻译工具 - 启动

rem 用法：
rem   双击                : 无控制台启动（推荐，跑当前源码，改动立即生效）
rem   命令行加 console    : 保留控制台看启动日志 / 报错，退出后不闪退
rem   命令行加 check      : 只检查 Python 与依赖，不启动程序
rem 解释器按「项目 .venv -> 本机 Python 3.11 -> py -3.11 -> PATH」自动探测，
rem 不写死用户名；找到的必须能 import PySide6 与 qfluentwidgets 才会启动。

set "PYCMD="
set "PYWCMD="

if exist "%~dp0.venv\Scripts\python.exe" (
    "%~dp0.venv\Scripts\python.exe" -c "import PySide6, qfluentwidgets" >nul 2>nul
    if not errorlevel 1 goto FOUND_VENV
)
if exist "%LOCALAPPDATA%\Programs\Python\Python311\python.exe" (
    "%LOCALAPPDATA%\Programs\Python\Python311\python.exe" -c "import PySide6, qfluentwidgets" >nul 2>nul
    if not errorlevel 1 goto FOUND_PY311
)
where py >nul 2>nul
if not errorlevel 1 (
    py -3.11 -c "import PySide6, qfluentwidgets" >nul 2>nul
    if not errorlevel 1 goto FOUND_PYL
)
where python >nul 2>nul
if not errorlevel 1 (
    python -c "import PySide6, qfluentwidgets" >nul 2>nul
    if not errorlevel 1 goto FOUND_PATH
)

echo [错误] 没找到能运行本程序的 Python（需要 PySide6 与 qfluentwidgets）。
echo.
echo 已尝试：项目 .venv、本机 Python 3.11、py -3.11、PATH 里的 python。
echo 可以先用 Python 3.11 安装依赖后重试：
echo     pip install PySide6 PySide6-Fluent-Widgets
echo.
echo 想看具体报错，请用命令行运行：  "%~nx0" console
pause
exit /b 1

:FOUND_VENV
set PYCMD="%~dp0.venv\Scripts\python.exe"
if exist "%~dp0.venv\Scripts\pythonw.exe" (
    set PYWCMD="%~dp0.venv\Scripts\pythonw.exe"
) else (
    set "PYWCMD=%PYCMD%"
)
goto READY

:FOUND_PY311
set "PY311=%LOCALAPPDATA%\Programs\Python\Python311"
set PYCMD="%PY311%\python.exe"
if exist "%PY311%\pythonw.exe" (
    set PYWCMD="%PY311%\pythonw.exe"
) else (
    set "PYWCMD=%PYCMD%"
)
goto READY

:FOUND_PYL
set "PYCMD=py -3.11"
where pyw >nul 2>nul
if not errorlevel 1 (
    set "PYWCMD=pyw -3.11"
) else (
    set "PYWCMD=%PYCMD%"
)
goto READY

:FOUND_PATH
set "PYCMD=python"
where pythonw >nul 2>nul
if not errorlevel 1 (
    set "PYWCMD=pythonw"
) else (
    set "PYWCMD=%PYCMD%"
)
goto READY

:READY
if /i "%~1"=="check" goto CHECK
if /i "%~1"=="console" goto CONSOLE
if /i "%~1"=="日志" goto CONSOLE

echo 正在启动翻译工具（当前源码）…
start "" %PYWCMD% main.py
if errorlevel 1 goto LAUNCH_FAIL
exit /b 0

:CONSOLE
echo 正在启动翻译工具（控制台日志模式）…
echo 提示：控制台里的 QFont / torch 弃用警告不是报错，可忽略。
echo.
%PYCMD% main.py
echo.
echo 程序已退出，退出码 %errorlevel%。按任意键关闭窗口。
pause >nul
exit /b 0

:CHECK
echo 已找到可用解释器：%PYCMD%
echo 无控制台启动命令：%PYWCMD%
%PYCMD% -c "import sys, PySide6, qfluentwidgets; print('Python', sys.version.split()[0], '| PySide6', PySide6.__version__, '| qfluentwidgets OK')"
if errorlevel 1 goto LAUNCH_FAIL
echo.
echo 环境检查通过。直接双击本文件即可启动，无需安装版 exe。
echo 按任意键关闭窗口。
pause >nul
exit /b 0

:LAUNCH_FAIL
echo.
echo [错误] 启动失败。可改用控制台模式看具体报错：
echo     "%~nx0" console
pause
exit /b 1
