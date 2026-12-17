"""集中配置模块：项目路径锚定、默认参数、数据模型与来源常量。
GUI（floating_window.py）与后台监控（watch_print.py）共用，避免默认值两处漂移。
"""
from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path


def _resolve_project_dir() -> Path:
    """数据目录锚点：源码运行取项目根；PyInstaller 打包后取 exe 所在目录。

    PyInstaller 运行时 ``__file__`` 位于 ``_internal`` 里，若继续用它，
    数据库/settings.json/logs 会被藏进 ``_internal``；打包后改为 exe 同级目录更直观。
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


# 项目根目录/数据目录（源码运行=源码目录；打包运行=exe 同级目录）
PROJECT_DIR = _resolve_project_dir()
# 只读资源目录：源码运行=项目根；PyInstaller 运行=解包目录（_internal）
BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", PROJECT_DIR))
ASSETS_DIR = BUNDLE_DIR / "assets"

DEFAULT_WATCH_DIR = Path(r"C:\打印接收")
DEFAULT_OLLAMA_HOST = os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434").rstrip("/")
DEFAULT_OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "qwen2.5:3b")
DEFAULT_VISION_MODEL = os.environ.get("OLLAMA_VISION_MODEL", "qwen2.5vl:3b")
DEFAULT_DB_PATH = PROJECT_DIR / "print_logs.db"
DEFAULT_LOG_DIR = PROJECT_DIR / "logs"
SETTINGS_FILE = PROJECT_DIR / "settings.json"

# 支持直接打印的文件后缀（watch_print / print_engine / quote 共用同一份白名单）
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".bmp", ".webp", ".gif", ".tiff", ".tif"}
TEXT_SUFFIXES = {".txt", ".md", ".csv", ".log", ".json", ".xml", ".html", ".htm"}
OFFICE_SUFFIXES = {".docx", ".doc", ".xlsx", ".xls", ".pptx", ".ppt"}
SUPPORTED_SUFFIXES = IMAGE_SUFFIXES | TEXT_SUFFIXES | OFFICE_SUFFIXES | {".pdf"}

# 打印报价表（元/张）：键为 (color, sides)；双面按一张纸两面计费
PRICE_PER_SHEET = {
    ("mono", "single"): 0.5,
    ("mono", "double"): 0.8,
    ("color", "single"): 2.0,
    ("color", "double"): 3.5,
}

# settings.json 中价格字段名与 (color, sides) 的映射
PRICE_KEYS = {
    ("mono", "single"): "mono_single",
    ("mono", "double"): "mono_double",
    ("color", "single"): "color_single",
    ("color", "double"): "color_double",
}

# 日志 source 取值
SOURCE_FILENAME = "filename"
SOURCE_OLLAMA_TEXT = "ollama_text"
SOURCE_OLLAMA_VISION = "ollama_vision"
SOURCE_CLIPBOARD_TEXT = "clipboard_text"
SOURCE_CLIPBOARD_OLLAMA = "clipboard_ollama"
SOURCE_SCREENSHOT_VISION = "screenshot_vision"
SOURCE_REPRINT = "reprint"


def load_user_settings() -> dict:
    """读取用户设置（settings.json）；文件不存在或损坏时返回空字典。"""
    try:
        data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_user_settings(data: dict) -> None:
    """保存用户设置到 settings.json（UTF-8、缩进 2）。"""
    SETTINGS_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def parse_price_table(raw: object) -> dict[tuple[str, str], float]:
    """把 settings.json 的 prices 字典解析为 {(color, sides): 单价}，非法值回退默认价。"""
    table = dict(PRICE_PER_SHEET)
    if not isinstance(raw, dict):
        return table
    for key, value in raw.items():
        # 同时兼容 "mono_single" 与嵌套写法 {"mono": {"single": 0.5}}
        if isinstance(key, tuple) and len(key) == 2:
            pair = (str(key[0]), str(key[1]))
        elif isinstance(key, str) and "_" in key:
            color, _, sides = key.partition("_")
            pair = (color, sides)
        elif isinstance(key, str) and isinstance(value, dict):
            for sides_key, sub_value in value.items():
                pair = (key, str(sides_key))
                _apply_price(table, pair, sub_value)
            continue
        else:
            continue
        resolved = value if pair in PRICE_PER_SHEET else None
        if resolved is not None:
            _apply_price(table, pair, resolved)
    return table


def _apply_price(table: dict[tuple[str, str], float], pair: tuple[str, str], value: object) -> None:
    if pair not in PRICE_PER_SHEET:
        return
    if isinstance(value, bool):
        return
    try:
        price = float(value)
    except (TypeError, ValueError):
        return
    if price >= 0:
        table[pair] = round(price, 4)


def load_price_table() -> dict[tuple[str, str], float]:
    """读取报价表：默认价叠加 settings.json 中的用户自定义价格。"""
    return parse_price_table(load_user_settings().get("prices"))


@dataclass(frozen=True)
class Config:
    """【配置类】保存全局运行参数，实例化后不可更改（frozen=True）。"""
    watch_dir: Path
    ollama_host: str
    ollama_model: str
    ollama_vision_model: str
    ollama_timeout: float
    ollama_retries: int
    stable_seconds: float
    stable_timeout: float
    poll_interval: float
    workers: int
    include_existing: bool
    processed_ttl: float
    processed_max: int
    log_level: str
    db_path: Path
    printer_name: str | None = None
    prices: dict[tuple[str, str], float] = field(default_factory=lambda: dict(PRICE_PER_SHEET))
    auto_confirm: bool = False  # GUI：跳过确认框直接打印（默认关闭）


def _user_float(user: dict, key: str, current: float, minimum: float) -> float:
    value = user.get(key)
    if value is None or isinstance(value, bool):
        return current
    try:
        return max(minimum, float(value))
    except (TypeError, ValueError):
        return current


def _user_int(user: dict, key: str, current: int, minimum: int, maximum: int | None = None) -> int:
    value = user.get(key)
    if value is None or isinstance(value, bool):
        return current
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return current
    parsed = max(minimum, parsed)
    return min(maximum, parsed) if maximum is not None else parsed


def default_config(**overrides) -> Config:
    """返回一份带默认值的 Config，可覆盖任意字段（GUI 与 CLI 共用）。

    默认值之上会叠加 settings.json 中的用户设置（监控目录、打印机、Ollama、确认策略等）。
    """
    values = dict(
        watch_dir=Path(DEFAULT_WATCH_DIR),
        ollama_host=DEFAULT_OLLAMA_HOST,
        ollama_model=DEFAULT_OLLAMA_MODEL,
        ollama_vision_model=DEFAULT_VISION_MODEL,
        ollama_timeout=60.0,
        ollama_retries=3,
        stable_seconds=0.8,
        stable_timeout=60.0,
        poll_interval=1.0,
        workers=2,
        include_existing=False,
        processed_ttl=86400.0,
        processed_max=20000,
        log_level="INFO",
        db_path=Path(DEFAULT_DB_PATH),
        printer_name=None,
        prices=load_price_table(),
        auto_confirm=False,
    )
    user = load_user_settings()
    if user.get("watch_dir"):
        values["watch_dir"] = Path(user["watch_dir"])
    if user.get("printer_name"):
        values["printer_name"] = user["printer_name"]
    if isinstance(user.get("ollama_host"), str) and user["ollama_host"].strip():
        values["ollama_host"] = user["ollama_host"].strip().rstrip("/")
    if isinstance(user.get("ollama_model"), str) and user["ollama_model"].strip():
        values["ollama_model"] = user["ollama_model"].strip()
    if isinstance(user.get("ollama_vision_model"), str) and user["ollama_vision_model"].strip():
        values["ollama_vision_model"] = user["ollama_vision_model"].strip()
    values["ollama_timeout"] = _user_float(user, "ollama_timeout", values["ollama_timeout"], 1.0)
    values["ollama_retries"] = _user_int(user, "ollama_retries", values["ollama_retries"], 1, 10)
    values["stable_seconds"] = _user_float(user, "stable_seconds", values["stable_seconds"], 0.1)
    values["auto_confirm"] = bool(user.get("auto_confirm", False))
    values.update(overrides)
    return Config(**values)
