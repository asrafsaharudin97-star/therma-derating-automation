@echo off
setlocal

REM Configurable external release folder (sibling to project root, keeping source tree clean)
set "RELEASE_DIR=%~dp0..\..\IECEx_Thermal_Derating_Release"
for %%I in ("%RELEASE_DIR%") do set "RELEASE_DIR=%%~fI"

cd /d "%~dp0.."

echo Checking PyVISA / VISA runtime availability...
python -c "import pyvisa; rm = pyvisa.ResourceManager(); print('VISA OK:', rm.list_resources()); rm.close()"

echo.
echo Building standalone executable into:
echo   %RELEASE_DIR%
echo.

pyinstaller --noconfirm --onefile --windowed ^
  --name "IECEx_Thermal_Derating" ^
  --distpath "%RELEASE_DIR%" ^
  --workpath "%RELEASE_DIR%\_build_temp\work" ^
  --specpath "%RELEASE_DIR%\_build_temp\spec" ^
  --collect-all customtkinter ^
  --hidden-import pyvisa ^
  --hidden-import openpyxl ^
  --hidden-import matplotlib.backends.backend_tkagg ^
  --hidden-import matplotlib.backends.backend_agg ^
  --add-data "config/settings.json;config" ^
  main.py

if errorlevel 1 (
  echo.
  echo [ERROR] PyInstaller build failed. See output above for details.
  pause
  exit /b 1
)

if not exist "%RELEASE_DIR%\config" mkdir "%RELEASE_DIR%\config"
if not exist "%RELEASE_DIR%\config\settings.json" (
  copy /Y "config\settings.json" "%RELEASE_DIR%\config\settings.json" >nul
  echo Copied default config\settings.json to %RELEASE_DIR%\config\settings.json
) else (
  echo Preserved existing %RELEASE_DIR%\config\settings.json
)

if exist "%RELEASE_DIR%\_build_temp" (
  rmdir /s /q "%RELEASE_DIR%\_build_temp"
)

echo.
echo Build complete!
echo Executable: %RELEASE_DIR%\IECEx_Thermal_Derating.exe
endlocal
