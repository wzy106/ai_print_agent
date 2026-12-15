@echo off
REM 打包为独立可执行程序（需先执行：pip install pyinstaller）
REM 生成目录：dist\AIPrintShop\AIPrintShop.exe
pyinstaller --noconfirm --windowed --name AIPrintShop ^
  --hidden-import win32timezone ^
  --hidden-import win32com.client ^
  --hidden-import pythoncom ^
  main.py
