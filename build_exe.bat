@echo off
chcp 65001 >nul
rem ============================================================
rem 书渡（电子书转换器）PyInstaller 打包脚本（可选，M4）
rem 产物：dist\书渡.exe（单文件，含服务层与静态资源）
rem 依赖：pip install pyinstaller
rem ============================================================
cd /d "%~dp0"

python -m PyInstaller --onefile --name "书渡" ^
  --add-data "webapp\static;webapp\static" ^
  --hidden-import "webapp.tasks" ^
  --icon "webapp\static\img\book.ico" ^
  --noconfirm ^
  run_webapp.py

if errorlevel 1 (
  echo 打包失败，请检查上方错误信息。
  pause
  goto :eof
)
echo 打包完成：dist\书渡.exe

rem ------------------------------------------------------------
rem 刷新 Windows 图标缓存
rem 原因：exe 换了图标后，资源管理器仍会复用旧缓存，
rem       导致桌面快捷方式、开始菜单显示的还是旧图标。
rem 这里只让 Shell 重新读取，不结束 explorer 进程，无副作用。
rem ------------------------------------------------------------
echo 正在刷新图标缓存...
"%SystemRoot%\System32\ie4uinit.exe" -ClearIconCache >nul 2>&1
"%SystemRoot%\System32\ie4uinit.exe" -show >nul 2>&1
echo 图标缓存已刷新。

echo.
echo 若桌面快捷方式仍显示旧图标，可在任务管理器里
echo 重启「Windows 资源管理器」，或注销后重新登录。
pause
