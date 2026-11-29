@echo off
echo Starting Flagsmith Release Agent Demo...
echo.
echo First make sure you have Node.js and Python installed.
echo.
echo Running demo server on ws://localhost:8766...
cd /d "%~dp0"
node demo-flagsmith.js
pause
