@echo off
chcp 936 >nul
setlocal
set "BAT_DIR=%~dp0"
cd /d "%BAT_DIR%"

set "PY=%BAT_DIR%.venv-jianying\Scripts\python.exe"
if not exist "%PY%" set "PY=python"

set "JSON_FILE="
set "VIDEO_FILE="

echo ============================================================
echo   生成剪映草稿
echo ============================================================
echo.

if "%~1"=="" goto :interactive

:scan
if "%~1"=="" goto :run
if /i "%~x1"==".json" (
    set "JSON_FILE=%~1"
) else (
    set "VIDEO_FILE=%~1"
)
shift
goto :scan

:interactive
echo 没有检测到拖入的文件，请手动输入路径（也可以直接把 .json 和视频一起拖到本文件上）。
echo.
set /p "JSON_FILE=把时间线 JSON 文件拖到这里，然后回车: "
set /p "VIDEO_FILE=把源视频文件拖到这里，然后回车: "

:run
set JSON_FILE=%JSON_FILE:"=%
set VIDEO_FILE=%VIDEO_FILE:"=%

if "%JSON_FILE%"=="" goto :needjson
if "%VIDEO_FILE%"=="" goto :needvideo

echo.
echo 时间线: %JSON_FILE%
echo 源视频: %VIDEO_FILE%
echo.
echo 提示：此脚本基于 pyJianYingDraft 生成草稿，如果你的剪映版本过高（如剪映7及以上），
echo 可能会导致草稿无法打开或报错。建议使用剪映6及以下版本。
echo.

"%PY%" -X utf8 "%BAT_DIR%make_jianying_draft.py" --json "%JSON_FILE%" --input "%VIDEO_FILE%"
set "RC=%ERRORLEVEL%"
chcp 936 >nul
echo.
if not "%NO_PAUSE%"=="1" pause
exit /b %RC%

:needjson
echo [错误] 没有提供时间线 JSON 文件。
echo 用法：把 .json 时间线和视频文件一起拖到本文件上，或直接运行后按提示输入。
if not "%NO_PAUSE%"=="1" pause
exit /b 1

:needvideo
echo [错误] 没有提供源视频文件。
echo 用法：把 .json 时间线和视频文件一起拖到本文件上，或直接运行后按提示输入。
if not "%NO_PAUSE%"=="1" pause
exit /b 1