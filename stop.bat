@echo off
rem Stops the server (with its services and agent processes) and the tunnel; a message box confirms.
cd /d "%~dp0"
set PYW=pythonw
if exist .venv\Scripts\pythonw.exe set PYW=.venv\Scripts\pythonw.exe
start "" %PYW% "%~dp0start-hidden.pyw" stop
