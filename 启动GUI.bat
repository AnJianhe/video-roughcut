@echo off
chcp 65001 >nul
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" gui\app.py
) else (
  echo 还没有安装依赖，请先双击「安装依赖.bat」
  pause
)