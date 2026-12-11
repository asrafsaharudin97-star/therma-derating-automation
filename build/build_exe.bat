@echo off
setlocal
cd /d "%~dp0.."

echo Checking PyVISA / VISA runtime availability...
python -c "import pyvisa; rm = pyvisa.ResourceManager(); print('VISA OK:', rm.list_resources()); rm.close()"

echo Building standalone executable with PyInstaller...
pyinstaller --noconfirm --onefile --windowed --name "IECEx_Thermal_Derating" --add-data "config/settings.json;config" main.py

echo Build complete. Check dist\IECEx_Thermal_Derating.exe
endlocal
