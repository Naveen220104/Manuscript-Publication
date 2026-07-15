@echo off
setlocal
cd /d "%~dp0document_optimizer"
if not exist "..\.venv\Scripts\python.exe" (
  echo Virtual environment not found. Run from project root:
  echo   python -m venv .venv
  echo   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
  exit /b 1
)
"..\.venv\Scripts\python.exe" -m uvicorn main:app --host 0.0.0.0 --port 8087 --reload