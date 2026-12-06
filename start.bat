@echo off
chcp 65001 >nul
title Meta Build -^> League
where py >nul 2>nul && (py -3 "%~dp0coachless_import.py" & goto end)
python -c "import sys" >nul 2>nul && (python "%~dp0coachless_import.py" & goto end)
echo.
echo  Python не найден.
echo  Установи Python 3 с https://www.python.org/downloads/
echo  (при установке поставь галочку "Add python.exe to PATH"), потом запусти start.bat снова.
echo.
:end
pause
