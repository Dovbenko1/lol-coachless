@echo off
chcp 65001 >nul
rem Включает запуск Meta Build вместе с Windows, а при повторном запуске - выключает.
set "MB_DIR=%~dp0"
set "MB_LINK=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\Meta Build.lnk"
if exist "%MB_LINK%" (
  del "%MB_LINK%"
  echo Автозапуск выключен.
  goto end
)
powershell -NoProfile -ExecutionPolicy Bypass -Command "$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:MB_LINK); $s.TargetPath=$env:MB_DIR+'start.bat'; $s.WorkingDirectory=$env:MB_DIR; $s.WindowStyle=7; $s.Save()"
if exist "%MB_LINK%" (echo Готово: Meta Build будет запускаться вместе с Windows в свёрнутом окне.) else (echo Не получилось создать ярлык.)
:end
pause
