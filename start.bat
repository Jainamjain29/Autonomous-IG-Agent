@echo off
title Autonomous IG Agent Dashboard
echo Starting the Autonomous IG Agent Dashboard on localhost...
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -m streamlit run dashboard\app.py --server.address localhost
) else (
    python -m streamlit run dashboard\app.py --server.address localhost
)
pause
