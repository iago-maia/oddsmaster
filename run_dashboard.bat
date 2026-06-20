@echo off
cd /d "%~dp0"
"C:\Users\iagoa\AppData\Local\Programs\Python\Python312\python.exe" -m streamlit run dashboard.py --server.port 8501
pause
