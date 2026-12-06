@echo off
cd /d "%~dp0"
py save_time_machine.py
if errorlevel 1 pause
