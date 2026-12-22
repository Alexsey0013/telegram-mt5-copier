@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo === Установка библиотек ===
py -m pip install --upgrade -r requirements.txt pyinstaller || goto error
echo === Сборка tg2mt5.exe ===
py -m PyInstaller --noconfirm --clean --onefile --windowed --name tg2mt5 --collect-submodules telethon gui.py || goto error
copy /y dist\tg2mt5.exe tg2mt5.exe >nul
echo.
echo Готово: %~dp0tg2mt5.exe
echo Настройки, журнал и файл сессии будут лежать рядом с ним.
pause
exit /b 0
:error
echo.
echo Сборка не удалась. Причина в тексте выше.
pause
exit /b 1
