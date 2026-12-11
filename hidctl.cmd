@echo off
rem Compatibility shim: the tool was renamed to sitlctl.
rem This forwards all arguments; please use sitlctl.cmd directly.
call "%~dp0sitlctl.cmd" %*
exit /b %errorlevel%
