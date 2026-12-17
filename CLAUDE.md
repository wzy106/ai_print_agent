# AI 打印管家（D:\ai_print_shop）项目速查

面向打印店的本地接单助手（Windows / Python / PyQt5 / Ollama / SQLite）。
完整架构、文件职责、每轮修改记录与知识点见 `README.md`。**改完代码后默认同步更新 README.md**（用户明确要求）。

## 常用命令

```powershell
python main.py                                  # 启动桌面悬浮窗（桌面快捷方式等效）
python main.py watch --dir "C:\打印接收"        # 后台目录监控
python main.py stats --stats                    # 日志/订单统计 + 收款汇总
python main.py stats --orders --order-status printed
python main.py stats --daily                    # 当日对账日报
python main.py stats --range 2026-12-01 2026-12-15  # 区间报表
python main.py stats --backup                   # 备份到 backups/
python main.py stats --prune-logs 30            # 清理旧日志
python main.py stats --prune-orders 90          # 清理旧已取件/已取消订单
python -m pytest test_watch_print.py test_print_engine.py test_orders_quote.py test_gui.py -q   # 58 用例
```

## 模块速查

- `settings.py`：配置中心。数据目录 `PROJECT_DIR` 源码运行=项目根、PyInstaller 打包后=exe 同级目录；只读资源 `BUNDLE_DIR`（解包 `_internal`）/`ASSETS_DIR`；`Config`/`default_config()`（叠加 settings.json：目录/打印机/价格/Ollama 地址模型超时重试/稳定等待/auto_confirm）、`PRICE_PER_SHEET` + `PRICE_KEYS`/`load_price_table()`、格式白名单、source 常量（含 `screenshot_vision`/`reprint`）。
- `pipeline.py`：共享管线 `process_file()`：截图/文字需求/意图解析 → `prepare_pdf` 预转 → 报价/缩略图 → 创建或复用失败订单 → 确认回调（可改份数/颜色/单双面/本次打印机并重算回写订单）→ 打印 → 更新订单与 print_logs；另含 `reprint_order()` 按订单保存参数重打。模型 `ProcessResult(...,retryable,defer)`、`ConfirmDecision(confirmed,customer,copies,color,sides,printer)`。Ollama 不可用返回 `defer=True`。
- `print_engine.py`：打印引擎。`_normalize` 统一转 PDF（图片/文本/Office COM 禁宏/PDF）；选机优先级：本次指定 > 设置指定 > 默认 > 枚举；双轨制：模式 A 存桌面 `saved`，模式 B SumatraPDF 静默打印 `success` 并 `query_printer_jobs()` 记录队列作业数，阶梯降级与兜底 `fallback`；线程锁 + 跨进程命名互斥量；`prepare_pdf()` / `execute(..., prepared_pdf=..., printer=...)`。
- `watch_print.py`：后台监控。`FileTracker`（指纹去重/防抖/指数退避/死信熔断/`defer_retry()` 指数 5→60s 延后不消耗失败计数）、`PrintLogDB`、意图解析（文件名正则 + Ollama 文本/视觉 + 剪贴板文字/截图需求，不可用抛 `OllamaUnavailableError`）、`WatchService`（不可重试失败直接 dead；defer 延后重试）；CLI 未显式传参时读取 settings.json。
- `quote.py`：页数（pypdf）、报价计算（双面 ceil(pages/2)，支持自定义 `prices`）、首页缩略图（pypdfium2/Pillow）。
- `orders.py`：`OrderDB`（orders 表）。订单号 `YYYYMMDD-001`；状态 `pending_confirm / printed / picked / cancelled / failed`；`paid/paid_at` 收款字段（自动迁移）；`update_quote` / `update_total_price` / `set_paid` / `search_orders` / `summarize` / `export_orders_csv`；`find_failed_order` / `reopen_order` 重试幂等。
- `floating_window.py`：PyQt5 GUI。`ParseWorker`/`ReprintWorker`、多文件队列、剪贴板文字与截图监听、确认框排队、`ConfirmPrintDialog`（改份数/颜色/单双面/本次打印机并实时重算）、`OrdersDialog`（搜索/取件/收款/改价/取消/重打/导出 CSV）、设置面板（目录/打印机/价格/Ollama/稳定等待/自动确认）、Ollama 健康检查、单实例、托盘图标 `assets/app.ico`、悬浮窗四边/四角拖拽缩放与 `window_size` 尺寸记忆、`main()`。
- `check_db.py`：日志/订单 CLI（`--stats` 收款汇总、`--daily [日期]`、`--range START END`、`--backup`、`--prune-logs DAYS`、`--prune-orders DAYS`、`--status` 含 `cancelled`）；`main.py`：统一入口（gui/watch/stats）；`tools/`：图标与快捷方式脚本。
- `test_gui.py`：离屏 GUI 自动化测试（`QT_QPA_PLATFORM=offscreen`），覆盖确认框、设置面板、订单台账、悬浮窗缩放与尺寸持久化。
- `DEPLOY.md` / `build.bat`：打包脚本带 `--add-data assets;assets` 并自动把 `DEPLOY.md` 复制进 `dist\AIPrintShop\`；注意 `.bat` 必须 CRLF 换行，Linux/LF 下 cmd 的 `^` 续行会失效。
- 数据：`print_logs.db`（print_logs + orders）；GUI 日志 `logs/app.log`；用户设置 `settings.json`（不入库）。

## 约定与易错点

- 交流用中文；改完后默认更新 README.md。
- 状态语义：success 真实出纸 / saved 模式 A 存桌面 / fallback 降级 / cancelled 取消 / ignored 无需打印 / failed 失败 / dead 熔断。
- QThread 自定义信号不要命名为 `finished`（会遮蔽内置信号）；线程清理绑 QThread 内置 `finished`。
- 新增 DB 列用 `PRAGMA table_info` + `ALTER TABLE ADD COLUMN` 自动迁移；时间戳存本地时区 aware ISO。
- Office COM 需每线程 `CoInitialize`，打开前 `AutomationSecurity=3` 禁宏；临时文件统一清理。
- 永久性错误（格式不支持/损坏/加密）标记 `retryable=False`，watcher 直接熔断。

## 已知待办（尚未实现）

微信收件目录自动探测一键接入；按文件类型/份数的自动打印机路由；出纸确认异步轮询；CSV 订单导入；`floating_window.py` 拆分重构；目标机 exe 运行时实机验证（本机 PyInstaller 打包已成功）。
明确不做（店方要求）：收款渠道/找零、小票/叫号。
