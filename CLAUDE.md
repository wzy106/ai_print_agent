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
python -m pytest test_watch_print.py test_print_engine.py test_orders_quote.py -q   # 42 用例
```

## 模块速查

- `settings.py`：配置中心。`Config`/`default_config()`、项目路径、Ollama 模型、`PRICE_PER_SHEET` 默认报价表 + `PRICE_KEYS`/`load_price_table()`（settings.json 自定义价格）、格式白名单（IMAGE/TEXT/OFFICE/SUPPORTED_SUFFIXES）、`settings.json` 读写。
- `pipeline.py`：共享管线 `process_file()`：文字需求/意图解析 → `prepare_pdf` 预转 → 报价/缩略图 → 创建或复用失败订单 → 确认回调（可改份数/颜色/单双面并重算回写订单）→ 打印 → 更新订单与 print_logs。模型 `ProcessResult(status,message,mode,output_path,intent,source,order_no,quote,retryable,defer)`、`ConfirmDecision(confirmed,customer,copies,color,sides)`。Ollama 不可用返回 `defer=True`。
- `print_engine.py`：打印引擎。`_normalize` 统一转 PDF（图片/文本/Office COM 禁宏/PDF）；双轨制：模式 A 存桌面返回 `saved`，模式 B SumatraPDF 静默打印返回 `success`，阶梯降级与兜底 `fallback`；线程锁 + 跨进程命名互斥量；`prepare_pdf()` / `execute(..., prepared_pdf=...)`。
- `watch_print.py`：后台监控。`FileTracker`（指纹去重/防抖/指数退避/死信熔断/`defer_retry()` 不消耗失败计数）、`PrintLogDB`（print_logs 表，旧库自动迁移）、意图解析（文件名正则 + Ollama 文本/视觉 + 剪贴板需求兜底，不可用抛 `OllamaUnavailableError`）、`WatchService`（不可重试失败直接 dead；defer 短冷却延后重试）。
- `quote.py`：页数（pypdf）、报价计算（双面 ceil(pages/2)，支持自定义 `prices`）、首页缩略图（pypdfium2/Pillow）。
- `orders.py`：`OrderDB`（orders 表）。订单号 `YYYYMMDD-001`；状态 `pending_confirm / printed / picked / cancelled / failed`；`paid/paid_at` 收款字段（自动迁移）；`update_quote` / `set_paid` / `search_orders` / `summarize` / `export_orders_csv`；`find_failed_order` / `reopen_order` 用于重试幂等。
- `floating_window.py`：PyQt5 GUI。`ParseWorker(QThread)`、多文件拖入队列、确认框排队、`ConfirmPrintDialog`（可编辑份数/颜色/单双面实时重算）、`OrdersDialog`（搜索/标记取件/收款/导出 CSV）、设置面板（目录/打印机/价格表）、Ollama 健康检查、单实例互斥量、托盘图标 `assets/app.ico`、`main()`。
- `check_db.py`：日志/订单 CLI（`--stats` 收款汇总、`--daily [日期]` 对账日报、`--status` 含 `cancelled`）；`main.py`：统一入口（gui/watch/stats）；`tools/`：图标与快捷方式脚本。
- 数据：`print_logs.db`（print_logs + orders）；GUI 日志 `logs/app.log`；用户设置 `settings.json`（不入库）。

## 约定与易错点

- 交流用中文；改完后默认更新 README.md。
- 状态语义：success 真实出纸 / saved 模式 A 存桌面 / fallback 降级 / cancelled 取消 / ignored 无需打印 / failed 失败 / dead 熔断。
- QThread 自定义信号不要命名为 `finished`（会遮蔽内置信号）；线程清理绑 QThread 内置 `finished`。
- 新增 DB 列用 `PRAGMA table_info` + `ALTER TABLE ADD COLUMN` 自动迁移；时间戳存本地时区 aware ISO。
- Office COM 需每线程 `CoInitialize`，打开前 `AutomationSecurity=3` 禁宏；临时文件统一清理。
- 永久性错误（格式不支持/损坏/加密）标记 `retryable=False`，watcher 直接熔断。

## 已知待办（尚未实现）

收款方式/实收找零按渠道对账；订单改价/重打；剪贴板截图识别；GUI 自动化测试（pytest-qt）；`build.bat` 实机验证。
