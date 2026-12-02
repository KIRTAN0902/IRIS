@echo off
title Launching IRIS Desktop App...
cd /d "%~dp0"

:: Launch IRIS Desktop Application (Electron owns and manages the single backend process)
start "" "%~dp0desktop\dist\IRIS-win32-x64\IRIS.exe"
