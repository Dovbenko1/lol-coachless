@echo off
chcp 65001 >nul
cd /d "%~dp0"
python meta_collector.py
pause
