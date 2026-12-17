@echo off
REM 打包为独立可执行程序（需先执行：pip install pyinstaller）
REM 生成目录：dist\AIPrintShop\AIPrintShop.exe
pyinstaller --noconfirm --windowed --name AIPrintShop ^
  --icon assets\app.ico ^
  --add-data "assets;assets" ^
  --hidden-import win32timezone ^
  --hidden-import win32print ^
  --hidden-import win32api ^
  --hidden-import win32event ^
  --hidden-import win32com.client ^
  --hidden-import pythoncom ^
  --hidden-import pypdfium2 ^
  main.py

REM 把部署说明文档一并放进发布目录
if exist "DEPLOY.md" copy /Y "DEPLOY.md" "dist\AIPrintShop\DEPLOY.md" >nul
echo 打包完成：dist\AIPrintShop\AIPrintShop.exe
echo 请把整个 dist\AIPrintShop 文件夹发给目标电脑（详见 DEPLOY.md）
