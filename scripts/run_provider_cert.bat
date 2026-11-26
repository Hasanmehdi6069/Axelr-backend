@echo off
echo Starting AXELR Provider Certification Harness...
cd /d "%~dp0.."
python -m scripts.provider_certification_harness
pause
