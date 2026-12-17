@echo off
REM 打包为独立可执行程序（需先执行：pip install pyinstaller）
REM 生成目录：dist\AIPrintShop\AIPrintShop.exe
pyinstaller --noconfirm --windowed --name AIPrintShop ^
  --icon assets\app.ico ^
  --hidden-import win32timezone ^
  --hidden-import win32print ^
  --hidden-import win32api ^
  --hidden-import win32event ^
  --hidden-import win32com.client ^
  --hidden-import pythoncom ^
  --hidden-import pypdfium2 ^
  main.py
