"""在桌面创建“AI打印管家”快捷方式，使用 pythonw.exe 启动（无控制台黑框）。

运行：python tools/install_shortcut.py
"""
import os
import sys
import winreg
from pathlib import Path

import win32com.client

ROOT = Path(__file__).resolve().parent.parent
MAIN_PY = ROOT / "main.py"
ICON_PATH = ROOT / "assets" / "app.ico"
SHORTCUT_NAME = "AI打印管家.lnk"


def real_desktop() -> Path:
    """获取真实桌面路径（兼容 OneDrive 桌面重定向）。"""
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
        ) as key:
            value, _ = winreg.QueryValueEx(key, "Desktop")
            return Path(os.path.expandvars(value))
    except OSError:
        return Path.home() / "Desktop"


def pythonw_executable() -> Path:
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    return pythonw if pythonw.exists() else Path(sys.executable)


def main() -> None:
    if not ICON_PATH.exists():
        raise FileNotFoundError(f"找不到图标文件：{ICON_PATH}，请先运行 python tools/make_icon.py")
    if not MAIN_PY.exists():
        raise FileNotFoundError(f"找不到入口文件：{MAIN_PY}")

    shortcut_path = real_desktop() / SHORTCUT_NAME
    shell = win32com.client.Dispatch("WScript.Shell")
    shortcut = shell.CreateShortcut(str(shortcut_path))
    shortcut.TargetPath = str(pythonw_executable())
    shortcut.Arguments = f'"{MAIN_PY}"'
    shortcut.WorkingDirectory = str(ROOT)
    shortcut.Description = "AI 打印管家"
    shortcut.IconLocation = f"{ICON_PATH},0"
    shortcut.WindowStyle = 1
    shortcut.Save()

    print(f"已创建桌面快捷方式: {shortcut_path}")
    print(f"启动命令: {shortcut.TargetPath} {shortcut.Arguments}")
    print(f"图标: {ICON_PATH}")


if __name__ == "__main__":
    main()
