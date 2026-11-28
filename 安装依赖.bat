@echo off
chcp 65001 >nul
echo ==========================================
echo  视频粗剪 - 安装依赖
echo ==========================================
echo.

where python >nul 2>nul
if errorlevel 1 (
  echo [错误] 没有找到 python，请先安装 Python 3.10 或更高版本
  echo 下载地址: https://www.python.org/downloads/
  echo 安装时请勾选 "Add Python to PATH"
  pause
  exit /b 1
)

echo [1/2] 创建虚拟环境 .venv ...
if not exist ".venv" python -m venv .venv
if errorlevel 1 ( echo [错误] 创建虚拟环境失败 & pause & exit /b 1 )

echo [2/2] 安装依赖（首次约 1-3 分钟）...
".venv\Scripts\python.exe" -m pip install --upgrade pip
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 ( echo [错误] 依赖安装失败，请检查网络 & pause & exit /b 1 )

echo.
echo ==========================================
echo  完成。现在可以双击「启动GUI.bat」
echo ==========================================
echo.
echo 注意：离线识别需要模型文件，放在
echo   %%USERPROFILE%%\.dsh\speech-to-text\sensevoice\models
echo 详见 README 的「本地识别」一节。
pause