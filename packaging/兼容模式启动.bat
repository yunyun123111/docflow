@echo off
setlocal
set "DOCFLOW_WEBVIEW_FLAGS=%DOCFLOW_WEBVIEW_FLAGS% --disable-gpu"
start "" "%~dp0DocFlow.exe" %*
endlocal
