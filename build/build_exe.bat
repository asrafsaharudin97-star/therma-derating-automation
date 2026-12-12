@echo off
setlocal

REM Configurable external release folder (sibling to project root, keeping source tree clean)
set "PROJECT_ROOT=%~dp0.."
for %%I in ("%PROJECT_ROOT%") do set "PROJECT_ROOT=%%~fI"
set "RELEASE_DIR=%~dp0..\..\IECEx_Thermal_Derating_Release"
for %%I in ("%RELEASE_DIR%") do set "RELEASE_DIR=%%~fI"

cd /d "%PROJECT_ROOT%"

echo Checking PyVISA / VISA runtime availability...
python -c "import pyvisa; rm = pyvisa.ResourceManager(); print('VISA OK:', rm.list_resources()); rm.close()"

echo Checking PyInstaller availability...
python -m PyInstaller --version >nul 2>&1
if errorlevel 1 (
  echo.
  echo [ERROR] PyInstaller is not installed for this Python environment.
  echo Run: python -m pip install pyinstaller
  pause
  exit /b 1
)

echo Checking application icon...
if not exist "%PROJECT_ROOT%\assets\thermal.ico" (
  echo.
  echo [ERROR] Application icon not found: %PROJECT_ROOT%\assets\thermal.ico
  echo Please place thermal.ico in the assets\ folder before building.
  pause
  exit /b 1
)

echo.
echo Building standalone executable into:
echo   %RELEASE_DIR%
echo.

python -m PyInstaller --noconfirm --onefile --windowed ^
  --name "IECEx_Thermal_Derating" ^
  --icon "%PROJECT_ROOT%\assets\thermal.ico" ^
  --distpath "%RELEASE_DIR%" ^
  --workpath "%RELEASE_DIR%\_build_temp\work" ^
  --specpath "%RELEASE_DIR%\_build_temp\spec" ^
  --collect-all customtkinter ^
  --hidden-import pyvisa ^
  --hidden-import openpyxl ^
  --hidden-import matplotlib.backends.backend_tkagg ^
  --hidden-import matplotlib.backends.backend_agg ^
  --add-data "%PROJECT_ROOT%\config\settings.json;config" ^
  --add-data "%PROJECT_ROOT%\assets\thermal.ico;assets" ^
  "%PROJECT_ROOT%\main.py"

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
