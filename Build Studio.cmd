@echo off
setlocal
cd /d "%~dp0"
set "fx=%SystemRoot%\Microsoft.NET\Framework64\v4.0.30319"
"%fx%\csc.exe" /nologo /target:winexe /platform:x64 /out:".venv\Airshift.exe" /r:System.Web.Extensions.dll /r:System.Xaml.dll /r:"%fx%\WPF\WindowsBase.dll" /r:"%fx%\WPF\PresentationCore.dll" /r:"%fx%\WPF\PresentationFramework.dll" Studio.cs Sky.cs
exit /b %errorlevel%
