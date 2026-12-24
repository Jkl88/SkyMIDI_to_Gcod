@echo off
rem Сборка одного exe-файла из gui.py (нужны Python и pip install -r requirements.txt)
python -m pip install pyinstaller
python -m PyInstaller --noconfirm --onefile --windowed --name MidiToGcode --distpath dist --workpath build --specpath build gui.py
echo.
echo Готово: dist\MidiToGcode.exe
pause
