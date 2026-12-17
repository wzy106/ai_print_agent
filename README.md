# AI 打印管家

面向传统打印店的本地智能化接单助手。店长可以通过桌面悬浮窗接收拖拽的文件，系统自动结合剪贴板文字需求（图片文件则由多模态视觉模型识别），解析打印参数，并调用底层打印引擎进行真实打印（无实体机时自动降级为静默输出 PDF 到桌面），极大减少前台重复操作。

当前版本已具备**桌面悬浮窗交互**、**剪贴板文字与聊天截图识别（15 秒时序防串台）**、**文件夹监控**、**本地 Ollama 多模态意图识别**、**订单台账（确认改参数 / 改价 / 取消 / 重打 / 收款对账）**、**多打印机现场选择**、**双轨制打印引擎**、**数据备份清理工具**与 **SQLite 日志落库**能力，并针对真实生产环境进行了深度防呆与容错设计，定位为店内可离线运行的商业级第一阶段原型。

---

## 📁 文件结构与每个文件的作用

用一家餐厅来类比：前端是**前台服务员**，`watch_print.py` 是**店长/调度中心**，`print_engine.py` 是**后厨与印刷机**，数据库是**账本**。

| 文件 | 角色 | 详细作用 |
| --- | --- | --- |
| `settings.py` | **配置中心**（数据模型 + 默认参数 + 本地设置 + 格式白名单 + 自定义报价表 + 扩展设置） | 锚定数据目录（源码运行=项目根，PyInstaller 打包后=`AIPrintShop.exe` 同级目录；只读资源目录 `BUNDLE_DIR` 指向解包目录 `_internal`、`ASSETS_DIR` 用于图标）；集中定义 `Config` 数据类、`default_config()`（叠加 `settings.json`：监控目录、打印机、价格表、Ollama 地址/模型/超时/重试、文件稳定等待、自动确认开关）、`PRICE_PER_SHEET` 默认报价表与 `PRICE_KEYS`、`parse_price_table()` / `load_price_table()`、`IMAGE_SUFFIXES / TEXT_SUFFIXES / OFFICE_SUFFIXES / SUPPORTED_SUFFIXES` 统一格式白名单、来源常量（含 `screenshot_vision / reprint`）；提供 `load_user_settings()` / `save_user_settings()` 读写 `settings.json`。GUI 与 CLI 共用同一份配置，默认值只维护一处。 |
| `pipeline.py` | **共享处理管线**（业务闭环） | 定义统一结果模型 `ProcessResult`（含 `order_no / quote / retryable / defer`）与 `ConfirmDecision`（含 `copies / color / sides / printer` 可选修改），核心函数 `process_file()` 完成“**剪贴板截图需求（视觉模型）** / 文字需求优先（正则 → 文本大模型联合文件名兜底）→ 意图解析 → 预转 PDF → 页数统计/报价/缩略图 → 创建或复用失败订单 → 确认回调（GUI 弹窗 / 后台自动确认 / 自动确认开关）→ **按确认框修改的参数重新计价、回写订单并下发引擎与本次打印机** → 打印 → 更新订单状态并写日志”；新增 `reprint_order()` 按订单台账保存的文件与参数重打（复用原订单号并记日志）；对永久性错误标记 `retryable=False`；对 Ollama 不可用返回 `defer=True`。GUI 与后台监控共用。 |
| `quote.py` | **报价与预览** | `count_pdf_pages()` 用 pypdf 统计页数；`calc_quote()` / `price_per_sheet()` 按 `pages/copies/color/sides` 与可选自定义价格表计算每份用纸张数、单价与总价（双面 `ceil(pages/2)` 张）；`make_thumbnail()` 为图片（Pillow，后缀白名单来自 settings）或 PDF/Office/文本转出的 PDF（pypdfium2 渲染第一页）生成首页缩略图；`build_quote()` 组合为 `Quote` 对象（支持传入 `prices`）。 |
| `orders.py` | **订单台账** | `OrderDB` 在同一个 `print_logs.db` 中维护 `orders` 表：订单号（当日流水 `YYYYMMDD-001`）、客户昵称/备注、文件名/路径、需求原文、页数、份数、颜色、单双面、用纸张数、单价、总价、状态（`pending_confirm / printed / picked / cancelled / failed`）、**收款状态 `paid / paid_at`（旧库自动迁移）**与时间戳；提供创建、改客户、改状态、**改报价 `update_quote()`**、**手动改价 `update_total_price()`**、**标记收款 `set_paid()`**、按关键字/状态**搜索 `search_orders()`**、**收款汇总 `summarize()`**、**导出 CSV `export_orders_csv()`**，以及 `find_failed_order()` / `reopen_order()` 供重试幂等复用失败订单。 |
| `floating_window.py` | **前台交互层**（PyQt5 GUI） | 无边框半透明悬浮窗 + 系统托盘常驻（托盘/窗口图标优先使用 `assets/app.ico`）；支持**多文件拖拽**（全部入 `pending_files` 队列，忽略文件夹并去重）与窗口拖动，**四边/四角可用鼠标拖拽缩放并记住窗口大小**；剪贴板文字按 15 秒时序窗口与队列文件**批量自动绑定**，**剪贴板截图自动保存临时 PNG 并交给视觉模型识别需求**（手动兜底按钮同时支持文字与截图）；`ParseWorker(QThread)` 把耗时处理交给共享 `pipeline.process_file()`，`ReprintWorker(QThread)` 后台重打；**打印前确认框排队**（`deque` + 活动标志，避免多个模态框叠罗汉），展示缩略图、页数、单价与预估金额、需求原文、客户昵称输入，并**可现场修改份数/颜色/单双面并实时重算金额、选择本次打印机**；任务列表反馈 `success / saved / fallback / ignored / cancelled / failed` 并显示订单号/金额；**📋 订单台账**对话框支持按状态筛选、**搜索订单号/客户/文件名**、标记已取件、**标记已收款**、**修改价格**、**取消订单**、**重打此单**、**导出 CSV** 与已收/待收汇总；启动时后台做 **Ollama/模型健康检查**；**⚙️ 设置面板**可配置监控目录、指定打印机、四项价格、Ollama 地址/文本模型/视觉模型/超时/重试、文件稳定等待与自动确认开关；**单实例保护**（Windows 命名互斥量，重复启动弹提示退出）；运行日志写入 `logs/app.log`；提供 `main()` 供统一入口调用。 |
| `watch_print.py` | **调度与解析引擎**（后台监控 + 核心纯逻辑库） | `FileTracker` 负责文件指纹去重、防抖、指数退避重试、死信熔断、**`defer_retry()` 指数延后重试（5s→10s→20s→40s→60s）不消耗失败计数**；`PrintLogDB` 以 SQLite WAL 模式并发落库（含 `mode / output_path / duration_ms / order_no` 字段与旧库自动迁移；时间为本地时区 ISO）；`parse_filename_intent` 正则优先解析需求，`analyze_print_intent` 在正则未命中时调用 Ollama 文本/视觉模型兜底，`analyze_requirement_intent` 解析剪贴板口语化需求，**`analyze_screenshot_requirement()` 解析剪贴板聊天截图**，连接失败/超时抛出 `OllamaUnavailableError`；`validate_intent` 强校验模型输出；`WatchService` 用 watchdog 监听目录（带定时全量扫描与轮询降级）、多线程队列消费，处理闭环委托 `pipeline.process_file()`；**不可重试失败（`retryable=False`）直接熔断写 `dead`**，**Ollama 不可用（`defer=True`）指数延后重试但不占用重试预算**；CLI 参数未显式指定时读取 `settings.json`（目录、Ollama、打印机、价格表）。 |
| `print_engine.py` | **底层打印引擎** | 读取注册表获取真实桌面路径（兼容 OneDrive 重定向）；探测打印机按“**本次任务指定打印机 → 设置指定打印机 → 系统默认打印机 → 枚举本地+网络打印机**”优先级并过滤虚拟打印机；`_normalize` 统一转临时 PDF：图片（Pillow，支持 jpg/png/bmp/webp/gif/tiff）、**纯文本/日志/网页等文本文件（`_text_to_pdf`：编码探测 + 中文字体 + A4 分页折行）**、Word/Excel/PPT（win32com，打开前禁宏）、PDF 透传；格式白名单统一来自 `settings`；提供 `prepare_pdf()` 预转换供报价/预览复用，`execute(..., prepared_pdf=..., printer=...)` 复用结果并支持本次指定打印机；持有 **进程内 + 跨进程（Windows 命名互斥量）** 互斥锁，返回统一 `ProcessResult`；双轨制：模式 A 返回 `saved` 存桌面、模式 B 调用 SumatraPDF 静默打印并通过 `query_printer_jobs()` 记录队列作业数；模式 B 内阶梯降级；彻底失败兜底存桌面返回 `fallback`。 |
| `test_watch_print.py` | **单元测试**（pytest，24 用例） | 覆盖文件名正则解析、`extract_json_object`、`validate_intent` 校验、中文数字 `_parse_cn_number` 边界、旧库 schema 自动迁移、`pipeline.process_file` 报价/订单/写库字段、`FileTracker` 指数退避/熔断/指纹去重、`PrintLogDB` 多线程并发写库、剪贴板需求 LLM 兜底路径、格式白名单单一来源、watch 不可重试失败直接熔断 dead、**Ollama 不可用 defer 指数退避与不消耗重试计数、截图需求视觉解析**。 |
| `test_print_engine.py` | **引擎单元测试**（pytest，7 用例） | 图片转 PDF、虚拟打印机过滤、指定打印机优先级、未知后缀 `failed`、无实体机模式 A 返回 `saved`、**文本转 PDF（中文多行）**、**tiff/gif 图片转 PDF**。依赖 Windows（`pytest.importorskip("win32print")` + `skipif`）。 |
| `test_orders_quote.py` | **报价/订单单元测试**（pytest，23 用例） | 报价计算、PDF 页数与缩略图、订单流水/状态/客户、确认框取消、确认打印、失败订单查找与重开、重试复用订单号、永久失败不可重试、自定义价格表与 settings.json 价格解析、确认框改份数/颜色/单双面后重算并回写订单与引擎意图、订单收款标记/搜索/汇总/CSV 导出、旧 orders 表自动迁移 paid 列、**截图需求解析、确认框指定打印机传递、重打订单（成功/缺失文件）、手动改价校验、扩展设置读取、数据库备份/清理/区间报表、打包后项目目录锚定 exe 同级目录**。 |
| `test_gui.py` | **GUI 自动化测试**（pytest，4 用例） | 使用 `QT_QPA_PLATFORM=offscreen` 离屏运行：确认框改参数实时重算金额与选择本次打印机；设置面板保存价格/Ollama/重试等字段；订单台账搜索、标记收款、改价、取消、触发重打信号；悬浮窗恢复/拖拽边缘缩放/最小尺寸限制/尺寸持久化。 |
| `check_db.py` | **账本查看与维护工具（CLI）** | 以项目目录为基准连接 `print_logs.db`，支持 `--limit`、`--status`（含 `cancelled`）、`--date`、`--stats`（状态/模式/耗时/订单金额/收款汇总）、`--orders`（含收款状态）、`--daily [YYYY-MM-DD]` 对账日报、**`--range START END` 区间报表**、**`--backup` 在线备份到 `backups/`**、**`--prune-logs DAYS` 清理旧处理日志**、**`--prune-orders DAYS` 清理旧已取件/已取消订单**。 |
| `main.py` | **统一入口** | `python main.py [gui\|watch\|stats]`：默认启动 GUI；`watch` 把后续参数透传给 `watch_print.py`；`stats` 把后续参数透传给 `check_db.py`。 |
| `build.bat` | **打包脚本** | 调用 PyInstaller 将 `main.py` 打包为 `dist\AIPrintShop\AIPrintShop.exe`（windowed，带应用图标与 pywin32/pypdfium2 hidden imports，`--add-data assets;assets` 打包图标资源），并把 `DEPLOY.md` 复制到发布目录；已实际执行打包并离屏启动验证成功（产物生成于 `dist/`，不入库）。 |
| `DEPLOY.md` | **部署与使用指南**（随包发布） | 面向门店目标电脑的完整说明书：要发送哪些文件、目标机需安装的 Ollama/模型/SumatraPDF/Office/WPS/打印机驱动、逐步安装与首次设置、试打验证、数据文件位置与备份、常见故障排查、升级与卸载；`build.bat` 会自动复制为 `dist\AIPrintShop\DEPLOY.md`。 |
| `tools/make_icon.py` | **图标生成脚本** | 用 Pillow 程序化绘制并生成多尺寸应用图标 `assets/app.ico`（256/128/64/48/32/16）。 |
| `tools/install_shortcut.py` | **桌面快捷方式安装脚本** | 在真实桌面（兼容 OneDrive 重定向）创建 `AI打印管家.lnk`：目标为 `pythonw.exe`，参数为 `main.py`，工作目录为项目根，图标为 `assets/app.ico`，实现双击无黑框启动。 |
| `assets/app.ico` | **应用图标** | 桌面快捷方式与窗口使用的小打印机图标。 |
| `requirements.txt` | **依赖清单** | watchdog（目录监控）、pywin32（Windows 打印/COM）、Pillow（图片转 PDF）、PyQt5（GUI）、pytest（测试）。 |
| `.gitignore` | **版本控制忽略规则** | 忽略 `__pycache__`、虚拟环境、`*.db`（数据库为本地运行数据，不提交）、`logs/` 日志目录与测试缓存。 |
| `print_logs.db` | **运行产物（不入库）** | SQLite 日志账本，由 `PrintLogDB` 自动创建，记录每次处理的文件名、参数、来源、状态、模式、输出路径、耗时、错误与时间。**内含真实客户文件名，请勿随源码外传。** |

模块依赖关系（箭头为“导入/调用”）：

```text
                        ┌──────────────────────┐
                        │      settings.py     │  Config / default_config / 默认路径 / SOURCE_*
                        └──────────┬───────────┘
                                   │（两者都导入）
              ┌────────────────────┴─────────────────────┐
              ▼                                          ▼
   floating_window.py ──调用──▶ pipeline.py ◀──调用── watch_print.py
              │                 │ (process_file)            │
              │                 ▼                           │
              └──────────▶ print_engine.py ◀────────────────┘
                        （engine.execute 返回 ProcessResult）

main.py ──子命令分发──▶ floating_window.main / watch_print.main / check_db.main
test_watch_print.py ──导入──▶ watch_print.py / pipeline.py / settings.py
test_print_engine.py ──导入──▶ print_engine.py
test_orders_quote.py ──导入──▶ quote.py / orders.py / pipeline.py
```

新增模块在管线中的位置：

```text
pipeline.process_file()
   ├─ quote.build_quote() —— 页数统计、报价、缩略图（pypdf + pypdfium2 + Pillow）
   ├─ orders.OrderDB      —— 创建订单、记录客户/金额/状态（print_logs.db 的 orders 表）
   └─ confirm_callback    —— GUI: ConfirmPrintDialog；后台监控: 自动确认
```

> **依赖方向说明**：`print_engine.py` 顶层导入 `pipeline.ProcessResult`；`pipeline.py` 为避免与 `watch_print.py` 循环导入，只在 `process_file()` 函数内部延迟导入解析函数（`from watch_print import ...`）。整体保持“配置 ← 管线 ← 引擎/交互”的单向依赖。

---

## 🏗️ 核心架构与流程图

### 1. 整体业务数据流
店长拖入文件 + 复制文字需求 ➡️ 解析引擎提取结构化参数 ➡️ 打印引擎处理文件格式 ➡️ 落库并反馈 UI。

### 2. `floating_window.py` (GUI 交互流)

基于 PyQt5 的事件驱动模型，耗时操作全在 `QThread` 后台执行，且加入了**剪贴板 15 秒时序防抖**，杜绝历史脏数据误打。线程收尾监听的是 **QThread 内置 `finished` 信号**（自定义结果信号已改名 `result_ready`，避免遮蔽），退出时使用协作式中断而非强杀。

```mermaid
graph TD
    A["启动悬浮窗"] --> B("初始化 UI/托盘/剪贴板监听")
    B --> C{"事件监听"}
    
    C -->|"拖拽文件"| D["触发 dropEvent"]
    D --> E["暂存 current_file"]
    E --> F{"剪贴板15秒内有文字?"}
    
    F -->|"有"| G["直接自动绑定并解析"]
    F -->|"无"| H["状态变黄灯: 等待需求文字"]
    
    C -->|"复制文字"| I["触发 on_clipboard_changed"]
    I --> J{"是否包含打印关键词且已拖入文件?"}
    J -->|"是"| G
    J -->|"否"| C
    
    G --> K["启动 ParseWorker 后台线程"]
    K --> L["pipeline.process_file：解析 → 预转 PDF → 报价 → 建订单"]
    L --> Q{"主线程确认框：缩略图 / 页数 / 金额 / 客户"}
    Q -->|"确认"| R["engine.execute 打印（复用预转 PDF）"]
    Q -->|"取消"| S["订单 cancelled + 日志 cancelled"]
    R --> M["更新订单状态 + 写入 print_logs"]
    M --> N["result_ready 信号 → 主线程更新 UI"]
    N --> O["UI 更新: 绿灯成功 / 蓝灯存桌面 / 黄灯降级 / 红灯失败"]
    K -.->|"QThread.finished（run 完全结束）"| P["主线程从集合移除并 deleteLater"]
```

### 3. `watch_print.py` (后台监控与解析流)

包含流式读取防 OOM、死信熔断防死循环、以及真实的打印引擎路由。

```mermaid
graph TD
    A["启动监控"] --> B("初始化 FileTracker / SQLite / 打印引擎")
    B --> C["Watchdog 触发文件事件"]
    
    C --> D["submit 提交至队列"]
    D --> E["Worker 线程消费队列"]
    
    E --> F["wait_until_stable 等待文件写完"]
    F --> G{"analyze_print_intent 意图识别"}
    
    G -->|"文件自带参数"| H["正则直接解析"]
    G -->|"图片/文本"| I["流式读取前800字符 → 调用 Ollama"]
    
    H --> K["获取 PrintIntent"]
    I --> K
    
    K --> L{"need_print?"}
    L -->|"False"| M["记录 ignored, 结束"]
    L -->|"True"| N["调用 print_engine 真实/降级打印"]
    
    N -->|"成功"| O["记录 success"]
    N -->|"失败且未达上限"| P["指数退避重试"]
    N -->|"失败超10次"| Q["死信熔断, 记录 dead"]
```

### 4. `print_engine.py` (双轨制打印引擎流)

屏蔽底层 OS 差异，修复了 Office COM 接口，保证在无实体机的开发环境下也能完成闭环验证。

```mermaid
graph TD
    A["接收文件 file_path"] --> B{"环境探测"}
    
    B -->|"无实体打印机"| C["模式 A: 降级通道"]
    B -->|"有实体打印机"| D["模式 B: 真实打印通道"]
    
    C --> E["统一格式归一化"]
    D --> E
    
    E --> F{"判断文件格式"}
    F -->|"图片"| G["用 PIL 转临时 PDF"]
    F -->|"Word"| H1["Word COM 接口另存为 PDF"]
    F -->|"Excel"| H2["Excel COM 接口另存为 PDF"]
    F -->|"PPT"| H3["PPT 无窗口模式另存为 PDF"]
    F -->|"PDF"| I["直接透传"]
    
    G --> J{"当前处于哪种模式?"}
    H1 --> J
    H2 --> J
    H3 --> J
    I --> J
    
    J -->|"模式 A"| K["复制 PDF 到真实桌面路径"]
    J -->|"模式 B"| L["调用 SumatraPDF 静默打印"]
    
    L -->|"打印失败 (卡纸/离线)"| M["触发降级"]
    M --> K
    
    K --> N["清理临时文件"]
    L --> N
    N --> O["返回 success / fallback 状态"]
```

---

## ✨ 已实现功能

### 交互与捕获层 (`floating_window.py`)
| 能力 | 说明 |
| --- | --- |
| **桌面悬浮窗** | 无边框、半透明挂件，支持自由拖拽移动与**四边/四角鼠标拖拽缩放**（记住窗口大小），具备系统托盘常驻能力。 |
| **双向触发绑定** | 支持"先拖文件后复制"与"先复制后拖文件"两种顺序，内置 15 秒时序防串台机制；支持一次拖入多个文件入队，共享同一份需求文字批量处理，确认框依次排队弹出。 |
| **单实例保护** | 重复双击桌面图标不会出现第二个悬浮窗，而是提示已有实例在运行。 |
| **手动读取兜底** | 若剪贴板信号被输入法或其他软件拦截，提供手动读取按钮确保业务不断档。 |
| **状态灯与历史列表** | 严格区分真实出纸（绿）、存桌面（蓝）、降级（黄）、失败（红）、忽略等结果并展示最近任务。 |
| **启动健康检查** | 启动时后台探测 Ollama 连通性与文本/视觉模型是否就绪，结果写入任务列表，不阻塞界面。 |
| **设置面板** | ⚙️ 对话框选择监控目录与指定打印机，保存到 `settings.json` 并即时生效。 |
| **打印前确认** | 缩略图 + 页数/份数/颜色/单双面 + 单价与预估金额 + 客户昵称输入，确认后才出纸，取消不打印。 |
| **订单台账** | 📋 对话框查看订单、按状态筛选、把“已打印待取”标记为“已取件”。 |

### 打印引擎层 (`print_engine.py`)
| 能力 | 说明 |
| --- | --- |
| **环境与路径探测** | 自动识别实体机状态（优先系统默认打印机，枚举本地 + 网络打印机）；通过读取 Windows 注册表获取真实桌面路径（兼容 OneDrive 重定向）。 |
| **统一格式归一化** | 抹平差异，将图片 (PIL)、Word (SaveAs)、Excel (ExportAsFixedFormat)、PPT (WithWindow=False) 统一转为临时 PDF；打开 Office 文档前强制禁用宏。 |
| **双轨制执行** | 模式 A（静默复制 PDF 到桌面，返回 `saved`）；模式 B（调起 SumatraPDF 无感出纸，返回 `success`）。 |
| **并发安全** | 进程内互斥锁串行化 Office COM 转换与真实打印，避免多线程同时唤醒 Office 或作业交错。 |
| **阶梯降级与兜底** | 硬件不支持彩印/双面时逐级降级；模式 B 打印失败时自动降级保存文件至桌面，绝不丢失客户文件，并返回 `fallback` 状态。 |

### 解析与调度层 (`watch_print.py`)
| 能力 | 说明 |
| --- | --- |
| **多模态视觉识别** | 遇到图片自动调用 `qwen2.5vl`，不仅能看图猜测，还能提取图内文字指令。 |
| **正则 + 大模型双通道** | 文件名/需求文字命中关键词时零延迟正则解析；未命中时调用 Ollama 文本/视觉模型兜底。 |
| **剪贴板口语兜底** | 需求文字正则未命中时，结合文件名调用文本大模型解析（`source=clipboard_ollama`），输出仍经过严格校验。 |
| **死信熔断与防抖** | 指数退避重试（上限 60s），超 10 次失败自动熔断（标记 Dead）；利用文件大小与修改时间实现防半截文件打纸。 |
| **共享处理管线** | 与该监控链共用的解析/打印/落库逻辑统一在 `pipeline.process_file()`，与悬浮窗不再重复实现；数据库自动迁移新增字段。 |
| **可观测账本** | `PrintLogDB` 记录 mode / output_path / duration_ms；`check_db.py` 支持统计与按状态/日期筛选。 |

---

## 🛡️ 生产级高可用与防呆设计（核心工程亮点）

1. **杜绝 OOM（内存溢出）**：文本预览强制使用文件流 `f.read(N)` 按需读取前 800 字符；图片在读取前先用 `stat().st_size` 判断 20MB 上限，避免大文件全量加载导致内存飙升。
2. **QThread 生命周期管理**：前端使用 `worker` 集合持有线程引用；线程清理绑定在 QThread 内置 `finished` 信号上（`run()` 完全结束后），并在主线程中移除引用、`deleteLater()`，防止高频拖拽时后台线程被 Python 垃圾回收（GC）导致程序闪退。
3. **协作式退出**：退出时通过 `requestInterruption()` + 中断检查点 + `wait(timeout)` 让线程安全收尾，**不再调用 `terminate()` 强杀**，保护 SQLite 事务与临时文件完整性。
4. **状态精准可观测**：严格区分 `success`（真实出纸）、`saved`（模式 A 存桌面）、`fallback`（打印异常/降配后降级）状态。UI 对应绿/蓝/黄灯，数据库同步记录 `status + mode + output_path + duration_ms`，保证报表真实可靠。
5. **全局单例与并发安全**：`PrintEngine` 全局复用，避免反复探测环境；临时 PDF 采用 `uuid` 防多线程并发覆盖；桌面输出文件名精确到微秒防止同秒覆盖；引擎内部加锁串行化 COM 转换与打印。
6. **死信熔断账本完整**：所有失败路径（含引擎异常）都会检查重试计数，达到上限统一写入 `dead` 记录，防止坏文件无限循环消耗资源。
7. **依赖单一入口**：GUI 与后台监控共用 `pipeline.process_file()` 与 `settings.default_config()`，一套流程、一份配置，文档与实现不易漂移。
8. **配置与日志外置**：默认值集中在 `settings.py`；GUI 运行日志写入 `logs/app.log` 并自动轮转；`.gitignore` 已忽略 `logs/`。

---

## 🔧 本次修复记录（问题 → 修改策略）

| # | 发现的问题 | 位置 | 造成的后果 | 修改策略 |
| --- | --- | --- | --- | --- |
| 1 | 中文数字解析错误：`_parse_cn_number("一百")` 走"十"分支得到 1×10=10 | `watch_print.py` `_parse_cn_number` | 文件名/需求写"一百份"会被打成 **10 份** | 新增"百"位解析：按 `partition("百")` 拆百位与余数并递归解析余数，同时 `lstrip("零")` 处理"一百零五" |
| 2 | 自定义 `pyqtSignal` 命名为 `finished`，遮蔽了 QThread 内置 `finished`；清理逻辑绑在自定义信号上，`emit` 后 `run()` 的 `finally` 尚未执行 | `floating_window.py` `ParseWorker` / `trigger_processing` | 线程仍在运行时被移出集合可能被 GC → 崩溃；`safe_quit` 的 `terminate()` 可能破坏数据库/临时文件 | 自定义信号改名 `result_ready`；清理改绑 QThread 内置 `finished` → 主线程移除并 `deleteLater()`；删除 `terminate()`，改 `requestInterruption()` + 中断检查点 + `wait()` |
| 3 | 桌面降级输出文件名精确到秒：`print_YYYYmmdd_HHMMSS.pdf` | `print_engine.py` `_fallback_to_desktop` | 同一秒处理两个文件时相互覆盖，客户文件丢失 | 时间戳格式增加 `%f` 微秒：`%Y%m%d_%H%M%S_%f` |
| 4 | 引擎异常分支只调用 `release_for_retry` 未检查返回值 | `watch_print.py` `_handle_claimed` | 第 10 次失败触发熔断时不会写 `dead` 记录，账本不完整 | 检查 `delay == -1.0` 时补写一条 `status="dead"` 日志，并补 `delay > 0` 的重试提示 |
| 5 | 默认数据库路径为相对路径 `print_logs.db`，`check_db.py` 同样写死相对路径 | `watch_print.py` `DEFAULT_DB_PATH`、`check_db.py` | 从其他目录启动程序/脚本时，数据库"凭空消失"或写到错误位置 | 统一以 `Path(__file__).resolve().parent` 为基准锚定项目目录 |
| 6 | 图片大小检查发生在 `read_bytes()` 全量读取之后 | `watch_print.py` `_call_ollama_once` | 超大图片会先被完整读入内存才被拒绝，OOM 防护无效 | 先 `stat().st_size` 判断 `MAX_IMAGE_BYTES`，通过后才读取并 base64 编码 |
| 7 | 文档字符串未转义 `C:\Users\...`，被 Python 解析为非法 `\U` 转义 | `print_engine.py` `_get_real_desktop_path` | 模块编译期直接 `SyntaxError`，整个项目无法运行 | 文档字符串改为原始字符串 `r"""..."""` |

本次同时补充了中文数字与"一百份"文件名的回归测试（`test_watch_print.py` 由 7 个用例增至 10 个）。

### 关键修复代码对照

**① 中文数字"百"位解析（`watch_print.py`）**

```python
# 修复前：_parse_cn_number("一百") == 10
if "十" in text:
    left, _, right = text.partition("十")
    ...

# 修复后
text = text.lstrip("零") or "零"
if "百" in text:
    left, _, right = text.partition("百")
    hundreds = _CN_DIGITS.get(left, 1) if left else 1
    rest = _parse_cn_number(right) if right else 0
    if rest is None:
        return None
    return hundreds * 100 + rest
```

**② 线程清理与信号命名（`floating_window.py`）**

```python
class ParseWorker(QThread):
    # 不能叫 finished，会遮蔽 QThread.finished
    result_ready = pyqtSignal(dict, str, str)

def trigger_processing(self, file_path, text=None):
    worker = ParseWorker(file_path, text)
    worker.result_ready.connect(self.on_parse_finished)   # 自定义结果信号
    worker.finished.connect(self._on_worker_finished)    # Qt 内置：run() 完全结束后触发
    self._workers.add(worker)
    worker.start()

def _on_worker_finished(self):
    worker = self.sender()
    if isinstance(worker, ParseWorker):
        self._workers.discard(worker)
        worker.deleteLater()
```

---

## 🔁 P1 架构升级记录（目标 → 实现方式）

| # | 升级项 | 修改/新增位置 | 实现方式 | 收益 |
| --- | --- | --- | --- | --- |
| 1 | **抽取共享管线** | 新增 `pipeline.py` | 新增 `process_file(path, config, engine, db, requirement_text=None, cancel_check=None)`，统一完成“文字需求 → 意图解析 → 打印 → 落库”；`floating_window.ParseWorker.run` 与 `watch_print._handle_claimed` 都只调用它 | 消除两处重复的解析/打印/日志代码，流程只改一处 |
| 2 | **统一结果模型** | `pipeline.py`、`print_engine.py`、`floating_window.py`、`watch_print.py` | 定义 `ProcessResult(status, message, mode, output_path, intent, source)`；`PrintEngine.execute()` 返回 `ProcessResult`；新增 `saved` 状态区分“模式 A 存桌面”与“真实出纸 success”；UI 新增蓝灯 `💾` | 结果语义清晰、可观测，报表不再把存桌面记成打印成功 |
| 3 | **数据库字段扩展与迁移** | `watch_print.py` `PrintLogDB` | 表结构新增 `mode`、`output_path`、`duration_ms`；初始化时读取 `PRAGMA table_info`，缺失列自动 `ALTER TABLE ADD COLUMN`；`log()` 支持新字段与耗时 | 旧库无缝升级；能统计模式分布与单均耗时 |
| 4 | **并发互斥** | `print_engine.py` | `PrintEngine` 增加 `threading.Lock`，`execute()` 持锁调用 `_execute_unlocked()` | 串行化 Office COM 转换与 Sumatra 打印，避免多线程冲突/作业交错 |
| 5 | **打印机探测增强** | `print_engine.py` `_probe_physical_printer` | 先用 `win32print.GetDefaultPrinter()` 取默认打印机；失败则用 `EnumPrinters(PRINTER_ENUM_LOCAL \| PRINTER_ENUM_CONNECTIONS)` 枚举本地 + 网络打印机，并用 `_is_virtual_printer()` 过滤 | 多打印机店不再打错机；网络共享打印机也能识别 |
| 6 | **Office 禁宏** | `print_engine.py` `_disable_macros` | Word/Excel/PPT 在打开文档前设置 `app.AutomationSecurity = 3`（强制禁用宏） | 防止客户文档携带恶意宏在店内电脑执行 |
| 7 | **配置集中** | 新增 `settings.py` | 定义 `Config` 数据类、`default_config()`、`PROJECT_DIR`、默认路径/模型/来源常量；`floating_window.py` 用 `default_config()`，`watch_print.py` 从 `settings` 导入 | 默认值只维护一处，GUI 与 CLI 不再漂移 |
| 8 | **GUI 日志落文件** | `floating_window.py` `setup_gui_logging`、`.gitignore` | `RotatingFileHandler` 写入 `logs/app.log`（2MB × 3 份滚动）；无控制台（`pythonw`）不再丢日志；`.gitignore` 增加 `logs/` | 线上问题可回溯排查 |
| 9 | **日志查看器升级** | `check_db.py` | 改用 argparse：`--limit / --status / --date / --stats`；按实际存在的列动态查询，兼容旧库 | 快速查看最近日志、失败明细与状态汇总 |

### 关键升级代码对照

**① 共享管线与统一结果模型（`pipeline.py`）**

```python
@dataclass(frozen=True)
class ProcessResult:
    status: str                 # success / saved / fallback / ignored / failed
    message: str = ""
    mode: str | None = None     # A / B / B->B / B->A
    output_path: str | None = None
    intent: Any = None
    source: str = ""

def process_file(path, config, engine, db, requirement_text=None, cancel_check=None) -> ProcessResult:
    # 文字需求 → 正则/模型解析 → 引擎执行 → db.log(status, mode, output_path, duration_ms)
    ...
```

**② 引擎互斥与统一返回（`print_engine.py`）**

```python
self._lock = threading.Lock()

def execute(self, file_path: str, intent=None) -> ProcessResult:
    with self._lock:
        return self._execute_unlocked(file_path, intent)

# 模式 A（无实体机）
return ProcessResult(status="saved", mode="A", output_path=final_path, message=...)
# 模式 B（真实打印）
return ProcessResult(status="success", mode="B", message="已发送至打印机出纸")
```

**③ 数据库轻量自动迁移（`watch_print.py` `PrintLogDB`）**

```python
existing = {row["name"] for row in self._conn.execute("PRAGMA table_info(print_logs)")}
for column, ddl in (("mode", "TEXT"), ("output_path", "TEXT"), ("duration_ms", "INTEGER")):
    if column not in existing:
        self._conn.execute(f"ALTER TABLE print_logs ADD COLUMN {column} {ddl}")
```

**④ GUI 与后台监控共用同一管线（两端各自只需几行）**

```python
# floating_window.py — ParseWorker.run
result = process_file(path, config, global_print_engine, db,
                      requirement_text=self.requirement_text,
                      cancel_check=self.isInterruptionRequested)

# watch_print.py — WatchService._handle_claimed
result = process_file(path, self.config, self.print_engine, self.db)
```

---

## 🟣 P2 体验与工程化升级记录

| # | 升级项 | 修改/新增位置 | 实现方式 | 收益 |
| --- | --- | --- | --- | --- |
| 1 | **跨进程互斥** | `print_engine.py` `_InterProcessLock` | `threading.Lock` 保证线程互斥；再用 `win32event.CreateMutex(None, False, "Local\\AIPrintShop_PrintMutex")` + `WaitForSingleObject`（5 分钟超时，`WAIT_ABANDONED` 视为成功）+ `ReleaseMutex/CloseHandle` 保证同会话多进程互斥；无 pywin32 时自动退化为进程内锁 | GUI 与后台监控同时运行时也不会并发操作 COM/打印机 |
| 2 | **剪贴板口语化需求 LLM 兜底** | `watch_print.py` `build_requirement_prompt` / `analyze_requirement_intent`、`pipeline.py` | 需求文字正则未命中时，把“需求文字 + 文件名”交给文本大模型输出 JSON，经 `extract_json_object` + `validate_intent` 强校验；`source` 记为 `clipboard_ollama` | “弄三张出来”这类口语表达也能正确解析 |
| 3 | **GUI 启动健康检查** | `floating_window.py` `OllamaHealthWorker` | 启动时后台线程调 `/api/tags` 检查 Ollama 连通性与文本/视觉模型是否就绪，通过信号把结果写入任务列表，不阻塞界面 | 店长一眼看出模型是否可用 |
| 4 | **设置面板** | `floating_window.py` `SettingsDialog`、`settings.py` | ⚙️ 按钮打开 QDialog：选择监控目录（`QFileDialog` 浏览）、指定打印机（`QComboBox` 枚举本地+网络打印机）；保存到 `settings.json`，随后重建 `default_config()` 并调用 `global_print_engine.set_preferred_printer()` 即时生效 | 换店/换机无需改代码 |
| 5 | **指定打印机优先** | `print_engine.py`、`watch_print.py` `--printer` | 探测顺序变为：用户指定打印机 → 系统默认打印机 → 枚举本地+网络打印机；后台监控启动时读取 `settings.json` 或 `--printer` | 多打印机店铺可控选择 |
| 6 | **数据库本地时区时间** | `watch_print.py` `PrintLogDB.log` | `datetime.now().astimezone().isoformat()` 存储带本地时区偏移的 ISO 时间（如 `2026-12-15T20:00:00+08:00`） | 报表时间与本地实际一致（旧记录仍为 UTC `+00:00`） |
| 7 | **日志耗时/模式统计** | `check_db.py` `print_stats` | `--stats` 在状态分布基础上，按 `mode` 统计分布，并输出 `duration_ms` 的样本数/平均/最小/最大；缺列时自动跳过兼容旧库 | 直观看到降级占比与单均耗时 |
| 8 | **测试体系与统一入口** | `test_print_engine.py`、`test_watch_print.py`、`main.py`、`build.bat` | 引擎手工脚本改为 pytest（临时图片、`importorskip/skipif win32`）；新增 FileTracker 退避/熔断/去重、4 线程并发写库、剪贴板 LLM 兜底测试（共 21 用例）；新增统一 CLI 入口与 PyInstaller 打包脚本 | 核心行为可自动回归；单命令启动/分发 |

### 关键 P2 代码对照

**① 跨进程命名互斥量（`print_engine.py`）**

```python
import win32event
handle = win32event.CreateMutex(None, False, "Local\\AIPrintShop_PrintMutex")
result = win32event.WaitForSingleObject(handle, 5 * 60 * 1000)
if result not in (win32event.WAIT_OBJECT_0, win32event.WAIT_ABANDONED):
    raise TimeoutError("等待其他进程释放打印互斥量超时")
try:
    ...  # Office 转换 + 打印临界区
finally:
    win32event.ReleaseMutex(handle)
    win32api.CloseHandle(handle)
```

**② 剪贴板需求两级解析（`pipeline.py`）**

```python
if requirement_text:
    intent = parse_filename_intent(f"req_{requirement_text}.txt")   # 第一级：正则，零延迟
    if intent is not None:
        source = SOURCE_CLIPBOARD_TEXT
    else:
        intent = analyze_requirement_intent(requirement_text, path.name, config)  # 第二级：文本模型
        source = SOURCE_CLIPBOARD_OLLAMA
```

**③ 用户设置持久化（`settings.json`）**

```json
{
  "watch_dir": "D:\\打印接收",
  "printer_name": "HP LaserJet M1005"
}
```

> 说明：`build.bat` 已提供但本次**未实际执行打包**（需先 `pip install pyinstaller`），生成的 exe 需在目标机验证。

---

## 🧾 订单台账与打印前确认与报价（新增功能）

这是从“自动打印工具”迈向“店里能用的接单系统”的第一步：**每次出纸前有确认、有金额、有客户、有订单号，打完后能跟踪谁还没来取。**

### 1. 打印前确认（防打错 + 先报价）

店长拖入文件并给出需求后，不再直接出纸，而是先弹出一个确认框：

- **首页缩略图**：图片用 Pillow、PDF/Office（已统一转 PDF）用 pypdfium2 渲染第一页
- **参数与金额**：页数、份数、颜色（彩色/黑白）、单双面、每份用纸张数、每张单价、**预计总金额**
- **需求原文**：剪贴板里复制的文字原样展示，避免理解偏差
- **客户昵称/备注**：输入框可选填写（如微信昵称），写入订单台账
- 点击 **✅ 确认打印** 才真正调用打印引擎；点 **取消** 则订单标记为 `cancelled`，不出纸

> 后台目录监控（`watch` 模式）没有界面，保持自动确认直接打印，但同样会生成订单记录（客户为空）。

### 2. 报价规则（可在 `settings.py` 调整）

| 打印类型 | 单价（元/张纸，双面按一张纸计价） |
| --- | --- |
| 黑白单面 `mono/single` | 0.5 |
| 黑白双面 `mono/double` | 0.8 |
| 彩色单面 `color/single` | 2.0 |
| 彩色双面 `color/double` | 3.5 |

计算方式：`每份用纸张数 = pages（单面）或 ceil(pages / 2)（双面）`；`总价 = 单价 × 每份张数 × 份数`。
例如：3 页文档、彩色双面、2 份 → 每份 2 张纸 → `3.5 × 2 × 2 = ¥14.00`。
价格表集中在 `settings.py` 的 `PRICE_PER_SHEET`，改一行即可调价。

### 3. 订单台账（谁的单、多少钱、取没取）

- 每次处理自动生成**当日流水订单号**：`YYYYMMDD-001`、`YYYYMMDD-002`…
- 写入 `print_logs.db` 的 `orders` 表（与 `print_logs` 同库不同表，`print_logs.order_no` 可关联）
- 状态流转：

```text
pending_confirm（待确认） ──确认并打印──▶ printed（已打印待取） ──店长点“标记已取件”──▶ picked（已取件）
pending_confirm ──取消──▶ cancelled（已取消）
确认后打印失败（引擎返回 failed）──▶ failed（打印失败）
```

- 悬浮窗新增 **📋 订单台账** 按钮：
  - 按状态筛选：全部 / 已打印待取 / 已取件 / 待确认 / 已取消 / 打印失败
  - 顶部显示“当前显示 N 单；已打印待取 M 单”
  - 选中“已打印待取”的订单点击 **标记已取件** 即完成取件核销
- 任务列表的每条成功/降级/存桌面记录也会显示订单号、页数与金额。

### 4. 命令行查看订单

```powershell
python main.py stats --stats                          # 含订单状态分布与金额汇总
python main.py stats --orders                         # 最近订单
python main.py stats --orders --order-status printed  # 只看已打印待取
```

### 5. 数据字段（orders 表）

`order_no, customer, file_name, file_path, requirement, pages, copies, color, sides, sheets, unit_price, total_price, status, paid, paid_at, created_at, updated_at`

---

## 💳 本轮改进（确认框改参数 / 自定义价格 / 收款对账 / 容错增强）

### 1. 确认框现场修改打印参数

打印前确认框不再只是“看一下”，而是可以直接调整：

- **份数**（`QSpinBox`，1~100）、**颜色**（黑白/彩色）、**单双面**（单面/双面）可现场修改；
- 任何一项变化都会按当前价格表**实时重算**每份用纸张数、单价与预计金额；
- 确认后 `ConfirmDecision` 携带 `copies / color / sides` 回传给 `pipeline.process_file()`，流水线会：
  1. 校验并生成新的 `PrintIntent` 下发给打印引擎（真正按修改后的参数出纸）；
  2. 重新计算 `Quote`（保留首页缩略图）；
  3. 调用 `OrderDB.update_quote()` 把新参数与金额回写订单台账；
  4. 任务列表与结果对象返回更新后的份数/金额。
- 取消打印仍只标记 `cancelled`，不做任何修改。

### 2. 价格表进设置面板（`settings.json`）

- ⚙️ 设置面板新增四项价格编辑：黑白单面 / 黑白双面 / 彩色单面 / 彩色双面（元/张，支持两位小数）。
- 保存后写入 `settings.json` 的 `prices` 字段，并立即重建全局 `Config` 生效：

```json
{
  "watch_dir": "D:\\打印接收",
  "printer_name": "HP LaserJet M1005",
  "prices": {
    "mono_single": 0.5,
    "mono_double": 0.8,
    "color_single": 2.0,
    "color_double": 3.5
  }
}
```

- `settings.load_price_table()` 负责“默认价叠加用户价”，非法值（负数/非数字/布尔值/未知键）自动回退默认价；
- `watch_print.build_config()` 与 `default_config()` 都会读取用户价格表，GUI 报价、确认框改价、后台监控报价三处一致。

### 3. 收款状态与对账日报

- `orders` 表新增 `paid`（0/1）与 `paid_at` 字段；旧库在 `OrderDB.__init__` 中通过 `PRAGMA table_info` + `ALTER TABLE ADD COLUMN` 自动迁移。
- 订单台账中每条订单显示 **已收款/未收款**；选中已打印/已取件的订单可点击 **标记已收款**，记录收款时间。
- 台账顶部实时汇总：当前筛选结果的单数、已打印待取单数、**已收金额** 与 **待收金额**（已打印/已取件且未收款）。
- CLI 对账：

```powershell
python main.py stats --stats                # 含“收款汇总: 已收 / 待收 / 应收”
python main.py stats --daily                # 今日日报：订单数、金额、已收/待收、按收款时间的实收、日志分布
python main.py stats --daily 2026-12-15     # 指定日期日报
python main.py stats --status cancelled     # 查看取消的打印记录
```

### 4. 订单搜索与 CSV 导出

- 台账搜索框支持按 **订单号 / 客户昵称 / 文件名** 模糊搜索（`LIKE` 通配符 `%`、`_` 会被转义，避免误匹配），可与状态筛选叠加；
- **导出 CSV** 按当前搜索+筛选结果导出，UTF-8-SIG 编码（Excel 直接打开不乱码），列包含订单号、客户、文件、页数/份数、颜色/单双面、金额、状态、收款状态与时间等。

### 5. Ollama 不可用不再消耗文件重试计数

- `_ollama_request()` 把连接失败（`URLError`）、超时/网络错误与 HTTP 5xx 统一包装为 `OllamaUnavailableError`；模型输出非法 JSON 等仍按原逻辑处理。
- `analyze_print_intent()` / `analyze_requirement_intent()` 在全部尝试均为服务不可用错误时向上抛出该异常（不再继续无意义等待重试）。
- `pipeline.process_file()` 捕获后返回 `ProcessResult(status="failed", retryable=True, defer=True)`，并写一条 `failed` 日志便于排查。
- `WatchService` 遇到 `defer=True` 时调用 `FileTracker.defer_retry()`：只设置 5 秒短冷却并释放文件，**不增加失败计数、不触发 10 次熔断**；Ollama 恢复后同一文件自动继续处理。

### 6. 其他小改进

- 托盘与窗口图标优先加载 `assets/app.ico`，缺失时回退系统图标；
- `check_db --status` 补充 `cancelled`，`--orders` 展示收款状态，`--stats` 汇总收款金额；
- 新增回归测试 8 个（总数 34 → 42）。

---

## 🚀 本轮全面升级（截图需求 / 改价重打 / 多打印机 / 设置中心 / 数据维护 / 打包验证）

> 按门店实际：顾客直接扫码付到店家微信，不引入收款方式/找零/小票叫号（过度设计）；本轮聚焦“打得更准、改单更快、维护更省心”。

### 1. 剪贴板截图需求识别（视觉模型）

店长可以直接复制客户聊天截图（而不是文字），系统自动转成打印需求：

- `on_clipboard_changed` 检测到剪贴板含图片时，保存为临时 PNG（`%TEMP%\AI_Print_Shop\clip_*.png`，超过 1 天自动清理），记录 15 秒时间窗口；
- 有待处理文件时自动绑定截图；拖入文件时也会检查最近 15 秒内的截图需求；手动按钮“📋 手动读取需求（文字/截图）”同样支持图片；
- 工作线程把截图路径交给 `pipeline.process_file(..., requirement_image=...)`，由 `watch_print.analyze_screenshot_requirement()` 调用视觉模型（`config.ollama_vision_model`）读取截图中文字并输出严格校验后的 JSON 意图；
- 日志 `source=screenshot_vision`；若 Ollama 不可用则走 `defer=True` 延后重试，不消耗文件重试计数；
- 确认框的“需求原文”会显示“（截图需求，由视觉模型识别）”。

### 2. 订单台账：改价 / 取消 / 重打

订单台账新增三个操作按钮：

- **修改价格**：选中订单弹出金额输入框，`OrderDB.update_total_price()` 写入新总价（拒绝负数/布尔值），用于抹零、优惠；
- **取消订单**：二次确认后把订单置为 `cancelled`；
- **重打此单**：按台账中保存的**原文件、份数、颜色、单双面**重新走转换与打印（`pipeline.reprint_order()`），复用同一个订单号、写一条 `source=reprint` 的 `print_logs` 记录，成功后订单状态回到 `printed`；
  - 重打在后台 `ReprintWorker(QThread)` 执行，不阻塞台账窗口；
  - 原文件已不存在时返回不可重试失败并提示（不会把订单误标成成功）；
  - 预处理失败/引擎失败会把订单标为 `failed`，方便排查后再次重打。

### 3. 多打印机：确认框现场选择本次打印机

- 确认框新增“本次打印机”下拉框（默认“自动（设置指定/系统默认）”，也可选本机任一打印机）；
- `ConfirmDecision.printer` 随确认结果传给流水线，再通过 `engine.execute(..., printer=...)` 传给打印引擎；
- 引擎选机优先级变为：**本次指定 → 设置指定 → 系统默认 → 枚举本地+网络**，仍过滤虚拟打印机；
- 后台监控无界面时继续使用设置里的默认/指定打印机。

### 4. 设置面板完善（全部保存到 `settings.json`）

⚙️ 设置面板现在可配置：

| 分组 | 配置项 | settings.json 键 |
| --- | --- | --- |
| 目录/设备 | 监控目录、指定打印机 | `watch_dir` / `printer_name` |
| 报价 | 黑白/彩色 × 单面/双面 单价 | `prices` |
| Ollama | 地址、文本模型、视觉模型、超时(秒)、重试次数 | `ollama_host` / `ollama_model` / `ollama_vision_model` / `ollama_timeout` / `ollama_retries` |
| 行为 | 文件稳定等待(秒)、自动确认（跳过确认框直接打印） | `stable_seconds` / `auto_confirm` |

- 开启“自动确认”时会二次弹窗确认，避免误触直接出纸；
- `default_config()` 对数值做范围校验并回退默认值；
- 后台监控 CLI（`watch`）的参数未显式传入时也会读取 `settings.json`，GUI 里设置的监控目录、Ollama、打印机与价格表对后台同样生效。

### 5. 依赖服务容错与打印队列观测

- **指数延后重试**：Ollama 不可用时，`FileTracker.defer_retry()` 不再固定 5 秒，而是按连续延后次数 `5s → 10s → 20s → 40s → 60s（封顶）` 退避；不消耗失败计数，文件处理成功或发生真实失败后计数清零；
- **模拟调用重试短路**：连接失败/超时/HTTP 5xx 抛出 `OllamaUnavailableError` 后不再在解析层空等，直接交上层延后；
- **队列观测**：模式 B 提交成功后调用 `query_printer_jobs()`（`win32print.EnumJobs`）把当前打印机队列作业数写入日志，作为“提交成功”之外的补充观测（查询失败不影响结果判定）。

### 6. 数据维护工具（`check_db.py`）

```powershell
python main.py stats --range 2026-12-01 2026-12-15  # 区间订单/收款/日志报表
python main.py stats --backup                       # 在线备份到 backups/print_logs_时间戳.db（兼容 WAL）
python main.py stats --prune-logs 30                # 清理 30 天前的处理日志
python main.py stats --prune-orders 90              # 清理 90 天前的已取件/已取消订单（不动待取/待确认）
```

- 备份使用 SQLite 在线备份 API，得到一致性快照；`backups/` 已加入 `.gitignore`；
- 清理按日期前缀比较，简单安全；订单清理只针对已取件/已取消，未取件订单不会被误删；
- `--range` 同时输出订单状态/金额、已收/待收与处理日志状态分布。

### 7. 自动化测试与打包验证

- 新增 `test_gui.py`，以 `QT_QPA_PLATFORM=offscreen` 离屏测试确认框、设置面板、订单台账交互，无需真实桌面；
- 测试总数 **42 → 58**（watch 24 / engine 7 / orders+quote 23 / GUI 4）；
- 本机实际执行 `build.bat`（PyInstaller 6.22.3）打包成功：生成 `dist/AIPrintShop/AIPrintShop.exe`（约 9.3 MB，带应用图标与 pywin32/pypdfium2 hidden imports，产物不入库）；仍需在门店目标机启动一次确认 COM/打印机/托盘运行时行为。

### 8. 悬浮窗可用鼠标拖拽缩放大小

- 鼠标移到悬浮窗**四条边**或**四个角**（约 12 像素感应区）时，光标变为对应的双向箭头：左右 ↔、上下 ↕、两角 ⤡/⤢；
- 按住左键拖动即可像普通窗口一样改大/改小；四边与四角都支持，内部面板与控件随窗口同步缩放；
- 设有最小尺寸 **300 × 380**，避免拖太小把按钮挤没；拖动窗口本体（面板内部）仍保持原有的移动位置功能；
- 缩放结束后把 `window_size` 写入 `settings.json`，下次启动自动恢复上次大小：

```json
{
  "window_size": [420, 620]
}
```

- 离屏自动化测试覆盖：恢复保存尺寸、右下角放大、超过下限被最小尺寸限制、保存到设置且不覆盖其它设置项。

---


## 🔒 本轮稳定性修复（多文件 / 重试 / 格式 / 单实例）

| # | 发现的问题 | 位置 | 造成的后果 | 修改策略 |
| --- | --- | --- | --- | --- |
| 1 | 拖拽只取 `urls()[0]`，`current_file` 只能存一个文件 | `floating_window.py` `dropEvent` / 剪贴板绑定 | 一次拖多个文件只处理第一个，其余静默丢失 | 改为 `pending_files` 队列：遍历全部 URL（仅文件、去重、忽略文件夹）；剪贴板/手动读取触发 `_trigger_batch()` 为每个文件启动任务并共享需求文字；确认框进入 `deque` 队列依次弹出（`_confirm_active` 防重入） |
| 2 | 后台重试每次重新建单 | `pipeline.py` / `orders.py` | 失败重试会产生多条重复订单，台账混乱 | 新增 `OrderDB.find_failed_order(file_path, requirement)` 与 `reopen_order()`；`process_file()` 建单前先找同文件同需求的失败订单，有则复用订单号并刷新报价，否则才新建 |
| 3 | 坏文件/不支持格式也重试 10 次 | `pipeline.py` / `watch_print.py` | 非法文件占用 worker 与日志，几十秒后才熔断 | `ProcessResult` 增加 `retryable` 字段；`ValueError` 及命中 `PERMANENT_ERROR_HINTS`（不支持/未知格式/损坏/加密/密码等）标记 `retryable=False`；watcher 收到不可重试失败直接写 `dead` 并 `tracker.complete()` |
| 4 | 格式白名单三处不一致（watch 认 gif/tiff/txt，引擎不认） | `settings.py` / `print_engine.py` / `watch_print.py` / `quote.py` | `.gif/.tiff/.txt` 解析成功却在转换阶段失败并重试 | `settings.py` 统一定义 `IMAGE_SUFFIXES / TEXT_SUFFIXES / OFFICE_SUFFIXES / SUPPORTED_SUFFIXES`；各模块引用同一集合；引擎图片支持补齐 gif/tiff，新增 `_text_to_pdf()`（编码探测 → 中文字体 → A4@150dpi 自动折行分页，500 页上限） |
| 5 | 没有单实例保护 | `floating_window.py` `main()` | 双击两次图标出现两个悬浮窗、重复建单 | `acquire_single_instance()` 用命名互斥量 `Local\\AIPrintShop_GuiInstance` + `WaitForSingleObject(handle, 0)` 非阻塞检测；已有实例则弹提示并退出，`finally` 中释放互斥量 |

> 说明：单实例互斥已用跨进程实测（子进程获取返回 `False`）；多文件拖拽与确认框排队的 GUI 交互已通过编译与离屏冒烟，建议在桌面手动拖一次多个文件实际体验。

---

## 📚 知识点补充

### 1. Python / PyQt 线程模型
- **信号遮蔽**：在 Qt 子类里定义与基类同名的 Python 属性（如 `finished = pyqtSignal(...)`）会覆盖基类描述符，导致 `worker.finished` 不再指向 QThread 内置信号。命名自定义信号时要避开 `finished`、`started`、`terminated` 等内置名字。
- **`QThread.finished` 的触发时机**：它在 `run()` 返回后由 Qt 自动发射，是清理线程引用的安全时点；而自定义信号在 `run()` 内部 `emit` 时，`finally` 收尾（关数据库、`CoUninitialize`）还没执行。
- **GC 与 QThread**：Python 包装对象被回收而底层 C++ 线程仍在运行，会触发 `QThread: Destroyed while thread is still running` 并可能直接崩溃。持有引用直到 `finished` 再 `deleteLater()` 是标准做法。
- **`terminate()` 的危险性**：强制终止线程不会执行清理代码，可能留下写了一半的 SQLite 事务、未删除的临时文件、未释放的 COM 引用。协作式退出 = `requestInterruption()` 设置标志 + 线程在安全点检查 `isInterruptionRequested()` + 主线程 `wait(timeout)`。
- **跨线程信号连接**：Qt 的 `AutoConnection` 在发射线程与接收对象所属线程不同时会自动转为 `QueuedConnection`，槽函数在接收者所在线程（通常是主线程）的事件循环中执行，这正是"子线程发信号、主线程刷 UI"安全的原因。

### 2. Windows COM（Office 自动化）
- **`CoInitialize` 是按线程的**：每个新线程调用 Office COM 前必须 `pythoncom.CoInitialize()`，否则报 `(-2147221008, '尚未调用 CoInitialize。')`；退出前 `CoUninitialize()` 与初始化配对（引用计数）。
- **Office 转换要点**：Word `SaveAs(..., FileFormat=17)`、Excel `ExportAsFixedFormat(0, ...)`、PPT `Presentations.Open(..., WithWindow=False)` + `SaveAs(..., 32)`；操作完必须 `app.Quit()` 防止残留 WINWORD/EXCEL 幽灵进程。
- **安全提醒（后续可加）**：打开客户文档前可设置 `app.AutomationSecurity = 3`（强制禁用宏），并拒绝 `.docm/.xlsm/.pptm`。

### 3. 打印链路与降级
- **双轨制**：把"打印"与"保存 PDF"解耦成两条轨道，无实体机/未装 SumatraPDF 时走模式 A，保证开发与无打印机环境也能完成业务闭环。
- **阶梯降级**：SumatraPDF `-print-settings` 支持 `copiesx,color|monochrome,duplex|simplex`，从最理想配置逐级降级尝试，硬件能力受限时自动退回可执行项。
- **状态语义**：`success`（真实出纸）、`fallback`（异常降级存桌面）、`failed`、`ignored`、`dead` 各有明确含义，数据库与 UI 才能对齐——这也是下一步要把模式 A 的 `success` 与真实打印区分开的原因。
- **OneDrive 重定向**：桌面路径应读注册表 `HKCU\...\User Shell Folders` 的 `Desktop` 值并 `expandvars`，不能简单拼接 `~/Desktop`。

### 4. 容错与可靠性
- **文件指纹去重**：`(size, mtime_ns)` 能区分"同一文件重复事件"与"文件被修改后重新拖入"，是幂等处理的基础。
- **写稳定性检测**：每秒采样文件大小与 mtime，连续稳定 N 秒才处理，避免把复制中的半截文件送去打印。
- **指数退避与死信熔断**：失败后等待 `2s → 4s → 8s ...`（上限 60s）再重试；失败计数达到 10 次即熔断并记录 `dead`，防止坏文件无限占用 worker。
- **OOM 防护**：能先看元数据就不能先读内容——`stat().st_size` 判断大小、`f.read(N)` 只读前 N 字节，都是"先估算、后读取"的思路。
- **并发命名冲突**：中间 PDF 用短 uuid，桌面输出用微秒时间戳，避免并发/同秒覆盖。
- **SQLite 并发**：`PRAGMA journal_mode=WAL` 允许读写并行，`busy_timeout` 应对写锁等待，进程内再用 `threading.Lock` 串行化提交。

### 5. 意图解析与模型校验
- **中文数字解析算法**：按"百 → 十 → 个位"位权递归拆分，例如"一百零五" = 1×100 + `_parse_cn_number("零五")` = 1×100 + 5 = 105。
- **正则优先 + LLM 兜底**：明确关键词命中时用确定性的正则，零延迟、可测试；未命中再交给大模型，控制调用成本。
- **模型输出强校验**：大模型输出不可信，`_coerce_bool/_coerce_copies/_coerce_choice` 做类型、范围（1~100）与枚举校验，拒绝 `float`/`bool` 伪装整数，越界直接抛 `ValueError`。
- **JSON 提取**：模型常把 JSON 包在 Markdown 代码块或解释文字里，先用正则剥代码块，再截取首个 `{` 到末个 `}` 解析。

### 6. 工程实践
- **路径锚定**：相对路径依赖当前工作目录（cwd），定时任务、双击启动、IDE 启动的 cwd 各不相同；用 `Path(__file__).resolve().parent` 锚定脚本所在目录最稳妥。
- **`\U` 转义坑**：Python 普通字符串中的 `\Users` 会被当作 Unicode 转义序列而报错，含 Windows 路径的字符串/文档字符串应使用原始字符串 `r"..."`。
- **pytest 回归测试**：每个 Bug 修复后补一条最小复现用例（如"一百份"解析），保证未来不回归。

### 7. 架构分层与模块依赖（P1 新增）
- **单向依赖与避免循环导入**：`settings.py` 不依赖任何业务模块；`pipeline.py` 依赖 `settings`，其中的 `process_file()` 在函数内部延迟导入 `watch_print` 的解析函数。如果 `pipeline` 在顶层导入 `watch_print`，而 `watch_print` 顶层又导入 `pipeline`，模块加载会读到“半初始化”的对象并可能抛 `ImportError`。把导入放进函数体（调用时才解析）是打破循环依赖最轻量的做法。
- **不可变数据模型**：`Config`、`ProcessResult`、`PrintIntent` 都用 `@dataclass(frozen=True)`，天然线程安全、可哈希、不会被下游意外修改；属性访问比 dict 键更早暴露拼写错误。
- **结果模型与状态机**：`ProcessResult.status` 是一个小型状态机（`success / saved / fallback / ignored / failed`），调用方按状态分支处理重试或完成，避免“魔法字符串 + 字典键”散落各处。
- **单一事实来源（Single Source of Truth）**：默认配置只在 `settings.py` 定义一次，GUI 与 CLI 各自调用 `default_config()` / 引用常量，防止两边默认值漂移。

### 8. 数据库演进与轻量迁移（P1 新增）
- **`PRAGMA table_info(table)`**：SQLite 内置语句，返回表的列名、类型、是否非空等元信息；用它对比期望列集合即可判断旧库缺哪些列。
- **`ALTER TABLE ... ADD COLUMN`**：SQLite 支持追加列而不重写数据，适合在不丢失历史日志的前提下给旧库升级；迁移逻辑放在 `PrintLogDB.__init__` 中幂等执行，每次启动都安全。
- **可观测字段**：新增 `mode`（A/B/B->B/B->A）、`output_path`（桌面输出路径）、`duration_ms`（处理耗时）让日志能回答“走没走降级、文件存哪了、平均一单多久”。

### 9. 并发与锁（P1 新增）
- **`threading.Lock` 与临界区**：`PrintEngine.execute()` 用 `with self._lock:` 把“Office COM 转换 + 打印”整段包成临界区，同一时刻只有一个线程操作 COM 与打印机。Office 自动化对象对线程/实例冲突敏感（两个 Word 实例抢同一文档、RPC 调用失败），Sumatra 并发提交也会让两份作业的页面交错；打印店场景吞吐不是瓶颈，串行化换稳定性。
- **锁的粒度权衡**：锁整个 `execute()` 会降低并发度，但远小于出纸耗时占比；若未来需要高并发，可拆成“转换锁”和“打印锁”分别控制。
- **进程内锁 vs 跨进程锁**：`threading.Lock` 只对同一进程内的 GUI 线程/监控 worker 有效。如果同时启动 `floating_window.py` 和 `watch_print.py` 两个进程，需要文件锁或 Windows 命名互斥量才能跨进程互斥——目前尚未实现，列入 Roadmap。

### 10. Windows 打印 API 与 Office 安全（P1 新增）
- **默认打印机**：`win32print.GetDefaultPrinter()` 返回系统设置的默认打印机名；无默认打印机时可能抛异常，需要 `try/except` 回退。
- **枚举标志位**：`win32print.EnumPrinters(flags)` 的 `flags` 是位掩码——`PRINTER_ENUM_LOCAL(2)` 本地打印机、`PRINTER_ENUM_CONNECTIONS(4)` 网络连接打印机，用 `2 | 4` 同时枚举；返回元组中 `p[2]` 是打印机名字。
- **Office 自动化安全**：`Application.AutomationSecurity = 3` 对应 `msoAutomationSecurityForceDisable`，在通过 COM 打开文档前设置，可强制禁用文档中的宏，防止恶意宏在店内电脑执行；PPT 同样支持该属性。

### 11. 日志轮转与命令行工具（P1 新增）
- **`RotatingFileHandler`**：按 `maxBytes` 写满后自动重命名为 `.1/.2...` 并新建文件，`backupCount` 控制保留份数（当前 2MB × 3），防止日志无限增长。
- **`pythonw` 无控制台**：GUI 用 `pythonw` 启动时 `sys.stderr` 可能为 `None`，直接加 `StreamHandler` 可能报错；先判断 `sys.stderr is not None` 再添加；`logging.basicConfig(..., force=True)` 确保覆盖已有 handler。
- **`argparse` 过滤与统计**：`choices` 限定合法状态值；`LIKE '2026-11-09%'` 做日期前缀筛选；`GROUP BY status / mode` 做分布统计，`AVG/MIN/MAX(duration_ms)` 做耗时聚合。

### 12. 跨进程同步：命名互斥量（P2 新增）
- **为什么线程锁不够**：`threading.Lock` 只在一段 Python 进程地址空间内有效；`floating_window.py` 和 `watch_print.py` 两个进程会各自持锁，仍可能同时操作 COM 与打印机。
- **Windows 命名互斥量**：`win32event.CreateMutex(None, False, name)` 创建/打开一个由内核按名字寻址的互斥对象，同登录会话内所有进程共享（`Local\` 前缀表示会话级；`Global\` 可跨会话但需权限）。
- **返回值语义**：`WaitForSingleObject` 返回 `WAIT_OBJECT_0` 表示成功获得所有权；`WAIT_ABANDONED` 表示上一个持有进程崩溃前没有释放——系统会把所有权交给你，但共享资源可能处于不一致状态，当前实现按成功处理并依赖幂等的打印/临时文件流程兜底；`WAIT_TIMEOUT` 则抛出 `TimeoutError`。
- **超时与清理**：等待上限 5 分钟，避免对端卡死后无限等；临界区退出时必须 `ReleaseMutex` + `CloseHandle`，否则互斥量泄漏。

### 13. 正则与 LLM 的分层兜底（P2 新增）
- **成本分层**：正则确定性高、零延迟、可单测，优先走；口语化需求（如“弄三张出来”）再交给文本大模型，避免每单都付模型推理延迟。
- **联合上下文**：单给需求文字不够，模型还需要文件名来辅助推断（结合后缀/关键词），所以 Prompt 同时传入两者。
- **输出仍然强校验**：模型返回仍经 `extract_json_object` + `validate_intent`，不因为换了入口就放松校验；`temperature=0` + `format=json` 提升稳定性；`source` 区分 `clipboard_text` 与 `clipboard_ollama` 便于统计。

### 14. 本地时区时间（P2 新增）
- **naive vs aware datetime**：`datetime.now()` 是无时区的 naive 时间，直接 `isoformat()` 看不出是哪国时间；`datetime.now().astimezone()` 返回带本地时区偏移的 aware 时间（如 `+08:00`），`isoformat()` 会带上偏移量。
- **兼容历史数据**：旧记录以 UTC（`+00:00`）存储，新记录为本地时区，同一张表会同时存在两种偏移；按日期前缀筛选时需留意跨天边界，后续如需严格比较可在展示层统一解析转换。

### 15. GUI 设置持久化与不可变配置重载（P2 新增）
- **JSON 配置文件**：`settings.json` 与源码同目录，`load_user_settings()` 用 `try/except (OSError, json.JSONDecodeError)` 容错，损坏时回退空字典；`default_config()` 在默认值上叠加用户设置，显式参数（如 `db_path` 测试注入）优先级最高。
- **frozen dataclass 重载**：`Config` 不可原地修改；保存设置后在 GUI 中通过 `global config; config = default_config()` 重新绑定模块级变量。`ParseWorker` 运行时查的是模块全局 `config`，因此新任务立即用新配置；打印机的切换则通过 `set_preferred_printer()` 直接改引擎实例。

### 16. 打包与测试工程化（P2 新增）
- **PyInstaller**：`--windowed` 隐藏控制台适合桌面 GUI；pywin32 的 COM/互斥量是动态加载的，需要 `--hidden-import win32timezone`（pywin32 运行时依赖）以及 `win32com.client`、`pythoncom`；建议打包后在目标机实测。`build.bat` 假设已 `pip install pyinstaller`。
- **pytest 技巧**：`pytest.importorskip("win32print")` 在依赖缺失时跳过整个模块；`pytestmark = pytest.mark.skipif(sys.platform != "win32", ...)` 按平台跳过；`tmp_path` 提供隔离临时目录；`monkeypatch.setattr` 替换 LLM/打印函数让测试无网络、无硬件、可重复；多线程写库测试验证 WAL + `busy_timeout` 下的并发正确性。
- **统一入口参数透传**：`argparse` 的 `parse_known_args()` 把子命令之后未识别的参数收集到 `passthrough`，再拼回 `sys.argv` 交给子模块自己的 `argparse`，实现 `main.py watch --dir ...`、`main.py stats --stats` 这类透传。

### 17. 报价模型、预转换复用与跨线程确认（新增）
- **用纸张数 ≠ 页数**：单面打印每页一张纸；双面打印一张纸印两面，所以 `sheets = ceil(pages / 2)`（3 页双面要用 2 张纸）。总价 = 每张纸单价 × 每份张数 × 份数；价格表集中配置，逻辑与价格解耦。
- **页数与缩略图**：`pypdf.PdfReader` 读取页数；PDF/Office 的第一页由 `pypdfium2` 渲染为位图再交给 Pillow 缩放保存 PNG（图片文件直接用 Pillow 生成缩略图）；缺少渲染依赖时优雅降级为“暂无预览图”。
- **预转换 PDF 复用**：Word/Excel/PPT 要通过 COM 转换，是整条链路最慢的一步。报价需要知道页数、打印也需要 PDF，所以新增 `engine.prepare_pdf()` 先统一转一次，`engine.execute(..., prepared_pdf=...)` 直接复用；取消或结束后统一清理临时文件，避免“报价转一遍、打印再转一遍”。
- **跨线程确认**：工作线程不能直接操作 GUI。`ParseWorker` 发出 `confirm_requested` 信号（跨线程自动排队到主线程），主线程弹出模态 `QDialog` 并 `exec_()`；工作线程用 `threading.Event.wait(0.2)` 循环等待，期间检查 `isInterruptionRequested()` 支持协作式退出；主线程关闭对话框后调用 `provide_confirm_result()` 写入决定并 `set()` 事件唤醒工作线程。注意模态对话框会进入嵌套事件循环，但不会阻塞主线程处理其他信号。
- **订单号并发安全**：按当天日期前缀查询最大流水号 +1 生成 `YYYYMMDD-001`；多连接同时创建可能撞号，靠 `order_no UNIQUE` 约束捕获 `sqlite3.IntegrityError` 后重新生成重试（最多 5 次）。
- **同库分表**：业务订单 `orders` 与处理日志 `print_logs` 同在一个 SQLite 文件中，通过 `print_logs.order_no` 关联；WAL 模式 + 每连接锁继续保证并发写安全。

### 18. 批量交互、错误分类与单实例（本轮新增）
- **批量队列与模态框排队**：多文件拖入用列表暂存，剪贴板需求到达后统一分发；`QDialog.exec_()` 是模态阻塞的，若多个任务同时发出确认请求会产生嵌套弹窗，用 `deque` 待确认队列 + `_confirm_active` 标志保证一次只弹一个，关闭后再取下一个。
- **可重试 vs 永久失败**：瞬态错误（打印机忙、COM 短暂失败）值得退避重试；永久错误（格式不支持、文件损坏/加密）重试 100 次也没用。用 `ProcessResult.retryable` 显式表达，watcher 对 `retryable=False` 直接写 `dead` 熔断并 `tracker.complete()`（把该指纹记为已处理，阻止再次抢占）。
- **幂等键与订单复用**：以 `(file_path, requirement)` 作为幂等查询条件，重试时找到上一次 `failed` 订单并 `reopen_order()` 重置为 `pending_confirm`，反复失败/成功都只对应同一订单号，避免台账重复。
- **文本渲染为 PDF**：先按 `utf-8-sig → utf-8 → gbk → gb18030` 探测解码；在 Windows 字体目录寻找 `msyh.ttc / simhei.ttf / simsun.ttc`（最后回退 arial）；A4@150dpi 像素为 1240×1754，用 `ImageDraw.textlength()` 逐字量宽折行；按行高切分多页，`Pillow.save(..., save_all=True, append_images=pages[1:])` 一次写出多页 PDF。
- **非阻塞单实例锁**：`CreateMutex` 后 `WaitForSingleObject(handle, 0)` 立即返回：`WAIT_OBJECT_0/WAIT_ABANDONED` 表示拿到所有权（首次启动），`WAIT_TIMEOUT` 表示别的进程正持有（已有实例）；与打印用的阻塞互斥量不同，这里绝不能让新进程排队等待，而要立刻告知并退出。

### 19. 可编辑确认、价格配置与订单对账（本轮新增）
- **不可变意图的“改参数”**：`PrintIntent` 是 `@dataclass(frozen=True)`，不能原地修改；用 `dataclasses.replace(intent, copies=..., color=..., sides=...)` 生成新实例，再重新 `calc_quote()`，并同时更新订单与传给引擎的意图，避免“界面改了但实际按旧参数打印”或“订单金额与出纸不符”。
- **确认框实时重算**：GUI 不直接复用工作线程算好的 `Quote`，而是拿到页数 + 价格表后在前端用同一个纯函数 `calc_quote()` 重算；前后端共用同一报价函数与价格表，保证显示金额与落库金额一致（单一事实来源）。
- **价格表叠加与校验**：`parse_price_table()` 只接受四个已知 `(color, sides)` 组合，拒绝 `bool`（`bool` 是 `int` 子类，`float(True) == 1.0` 需显式排除）、非数字与负数，非法键值回退默认价；配置保存在 `settings.json` 的 `prices` 字段，不修改代码。
- **`LIKE` 通配符注入/误匹配**：用户搜索词里的 `%`、`_`、`\` 会被 SQLite `LIKE` 当作通配符；先转义为 `\%`、`\_`、`\\` 并使用 `ESCAPE '\'`，搜索 `%` 才不会被当成“匹配所有”。
- **SQLite 布尔字段**：SQLite 没有原生 `BOOLEAN`，用 `INTEGER NOT NULL DEFAULT 0` 存 0/1；迁移同样走 `PRAGMA table_info` + `ALTER TABLE ADD COLUMN`，对旧库幂等。
- **CSV 中文不乱码**：Excel 默认按系统 ANSI 编码打开 `.csv`；使用 `utf-8-sig`（UTF-8 with BOM）写入，Excel 能正确识别 UTF-8 中文。
- **失败分类三态**：`retryable=False`（永久错误 → 熔断 `dead`）、`retryable=True`（瞬时业务错误 → 指数退避并消耗重试计数）、`defer=True`（依赖服务不可用 → 短冷却后重试，不消耗计数）。把“文件/内容的问题”和“环境的问题”分开，才能既不空转又不会因 Ollama 暂时停摆把正常文件熔断。
- **异常类型携带语义**：`OllamaUnavailableError` 继承 `RuntimeError`，在请求层根据异常种类（`URLError/TimeoutError/OSError/HTTP 5xx`）抛出；解析层在全部尝试均属该异常时继续向上抛出，由 `pipeline` 转成 `ProcessResult(defer=True)`。用异常子类而不是字符串匹配来区分环境故障，避免错误消息改一个字就失效。
- **非阻塞短冷却**：`defer_retry()` 只写 `_retry_after` 不写 `_fail_counts`，因此反复多次延后也不会累计到 `MAX_FAIL_RETRIES`；冷却窗口防止 watchdog 的定时扫描/重复事件造成忙等。

### 20. 截图识别、改价重打与维护工具（本轮新增）
- **剪贴板图片的保存时机**：`QClipboard.dataChanged` 触发时立即读取 `mimeData().hasImage()` 与 `clipboard.image()`，再 `QImage.save(..., "PNG")` 落盘为临时文件；因为 Qt 的剪贴板内容随时会被下一次复制覆盖，必须立刻拷贝出来。临时目录按时间戳命名并定期清理 1 天前的文件，避免长期运行堆积。
- **需求来源优先级链**：`process_file(requirement_image=...)` > `requirement_text` > 文件名正则 > Ollama 文本/视觉。截图与文字共用同一套严格 `validate_intent()` 校验与确认/报价流程，不新增旁路。
- **重打为什么复用一个订单号**：重打是同一笔业务的再次执行，不是新订单；`reprint_order()` 读取订单表中已保存的 `file_path / copies / color / sides`，重新 `prepare_pdf()` + `execute()`，只追加一条 `source=reprint` 的日志并恢复订单状态，台账不会出现重复订单。原文件已删除属于不可重试失败，直接提示而非空转。
- **逐任务打印机覆盖**：`execute(..., printer=...)` 把“本次指定”作为最高优先级传入 `_probe_physical_printer(override)`，不修改引擎实例上的全局 `preferred_printer`，因此多线程并发时不会互相污染默认打印机设置。
- **SQLite 在线备份**：不要直接复制正在写入的 `.db` 文件（WAL 模式下还有 `-wal`/`-shm`）；`sqlite3.Connection.backup()` 通过 SQLite 备份 API 读取一致快照，生成的备份文件可直接恢复。
- **删除的历史边界**：`substr(created_at, 1, 10) < cutoff` 用 ISO 日期前缀做纯文本比较，避免解析不同时区偏移（旧 UTC / 新本地时区）带来的复杂度；清理订单只允许 `picked/cancelled` 状态，保护未取件资产。
- **离屏 GUI 测试**：在导入 `PyQt5` 前设置 `QT_QPA_PLATFORM=offscreen`，`QApplication` 无需真实显示器即可创建对话框并触发控件信号；对 `QInputDialog` / `QMessageBox` 这类模态静态方法用 `monkeypatch` 替换返回值，就能自动测试“改价/取消/重打”交互路径。
- **PyInstaller hidden imports**：`win32print/win32api/win32event`、`win32com.client`、`pythoncom`、`pypdfium2` 属于运行时动态加载或子模块，静态分析容易漏掉；显式 `--hidden-import` 并在 `--windowed` 下加 `--icon` 才能得到完整可执行目录。
- **无边框窗口缩放（Frameless resize）**：`Qt.FramelessWindowHint` 去掉了系统边框，也失去了系统自带的缩放边缘。需要自己实现“命中测试 + 拖动改几何”：`_resize_edges_at(pos)` 判断鼠标靠近面板哪条边（用面板几何 `rect` + 感应边距），按下时记录起始几何与全局坐标，移动时按位移修正左/右/上/下边界并用 `WINDOW_MIN_WIDTH/HEIGHT` 钳制，`resizeEvent` 把内部 `main_widget` 同步到 `width/height - 2*边距`；鼠标悬停通过 `setMouseTracking(True)` 配合光标形状（`SizeHorCursor/SizeVerCursor/SizeFDiagCursor/SizeBDiagCursor`）给出反馈。
- **`QRect.right()` 是闭区间**：Qt 的 `QRect.right() == x + width - 1`，所以计算宽度用 `right - left + 1`，最小尺寸限制用 `start.right() - (MIN_W - 1)`，直接把 `right` 当 `x+width` 会差 1 像素。尺寸持久化在缩放释放时写一次 `settings.json`，避免拖动过程中每个鼠标事件都写盘。

---

## 🚀 快速开始

```powershell
# 1. 安装依赖
pip install -r requirements.txt
ollama serve

# 2. 拉取模型
ollama pull qwen2.5:3b
ollama pull qwen2.5vl:3b

# 3. 启动桌面悬浮窗（推荐日常使用，支持拖拽与剪贴板）
python main.py
# 或直接：python floating_window.py

# 或者：纯后台启动目录监控（拖入 C:\打印接收 文件夹触发）
python main.py watch --dir "C:\打印接收"
# 可指定打印机：python main.py watch --dir "D:\打印接收" --printer "HP LaserJet M1005"
# 或直接：python watch_print.py --dir "C:\打印接收"

# 4. 查看打印日志与订单（统计 / 筛选 / 最近记录 / 订单台账 / 日报）
python main.py stats --stats
python main.py stats --status failed --limit 20
python main.py stats --status cancelled
python main.py stats --date 2026-11-09
python main.py stats --orders
python main.py stats --orders --order-status printed
python main.py stats --daily                # 今日对账日报
python main.py stats --daily 2026-12-15     # 指定日期日报
python main.py stats --range 2026-12-01 2026-12-15  # 区间报表
python main.py stats --backup               # 备份到 backups/
python main.py stats --prune-logs 30        # 清理 30 天前日志
python main.py stats --prune-orders 90      # 清理 90 天前已取件/已取消订单
# 或直接：python check_db.py --stats / --orders / --daily

# 5. 打包 exe（需先安装 PyInstaller）
pip install pyinstaller
build.bat
```

> 默认数据库 `print_logs.db` 固定在项目根目录（以 `settings.py` 所在目录为基准），无论从哪个工作目录启动都保持一致；GUI 运行日志写入 `logs/app.log`；悬浮窗 ⚙️ 设置面板可配置监控目录、打印机、价格表、Ollama 模型/超时/重试、文件稳定等待与自动确认开关，保存到 `settings.json`（不入库）；`watch` 命令行未显式传参时也会读取这些设置。
>
> **分发给别的电脑**：把 `dist\AIPrintShop` 整个文件夹（含 exe、`_internal` 与 `DEPLOY.md`）压缩发过去即可，目标机的 Ollama、模型、SumatraPDF、Office/WPS、打印机驱动等安装步骤与排障说明见 `DEPLOY.md`。打包版的数据目录已改为 exe 同级目录，`settings.json` / `print_logs.db` / `logs` 都生成在 exe 旁边。

### 🖥️ 桌面快捷方式（一键启动，无黑框）

无需打包 exe，直接用 Python 环境即可获得“像普通软件一样”的桌面图标：

```powershell
cd D:\ai_print_shop
python tools/make_icon.py        # 生成 assets/app.ico
python tools/install_shortcut.py # 在桌面创建“AI打印管家.lnk”
```

- 快捷方式实际执行：`D:\dev\python\pythonw.exe "D:\ai_print_shop\main.py"`，`pythonw` 不弹出控制台窗口，日志写入 `logs/app.log`。
- 双击桌面 **AI打印管家** 图标即可启动悬浮窗。
- 如果项目目录移动了或换了 Python 环境，重新运行 `python tools/install_shortcut.py` 即可更新快捷方式。
- 快捷方式目标使用 `pythonw.exe` 而非 exe 打包，优点是秒开、无需额外安装 PyInstaller；缺点是依赖本机 Python 环境。

## 🧪 单元测试

本项目使用 `pytest` 进行核心逻辑与引擎行为的回归测试：

```powershell
pip install pytest
pytest test_watch_print.py test_print_engine.py test_orders_quote.py test_gui.py -v
```

当前共 **58 个用例**：

- `test_watch_print.py`（24 个）：文件名意图解析、JSON 提取、`validate_intent` 校验、`_parse_cn_number` 边界、`一百份` 解析、旧库迁移、`pipeline.process_file` 报价/订单/写库、`FileTracker` 退避/熔断/去重、并发写库、剪贴板 LLM 兜底、格式白名单单一来源、watch 不可重试失败直接 dead、Ollama 不可用 defer 且不消耗重试计数、**defer 指数退避、截图需求视觉解析及服务不可用异常**。
- `test_print_engine.py`（7 个）：图片转 PDF、虚拟打印机过滤、指定打印机优先级、未知后缀 `failed`、模式 A 返回 `saved`、文本转 PDF、tiff/gif 转 PDF（依赖 Windows，非 Windows 自动跳过）。
- `test_orders_quote.py`（23 个）：报价计算、PDF 页数与缩略图、订单流水/状态/客户、确认取消、确认打印、失败订单查找与重开、重试复用同一订单号、prepare 永久失败不可重试、引擎失败消息判永久错误、自定义价格表与 settings.json 价格解析、确认框改参数重算并回写订单/引擎意图、收款标记/搜索/汇总/CSV 导出、orders 表 paid 列自动迁移、**截图需求流程与 defer、确认框指定打印机传递、重打订单成功/缺失文件、手动改价校验、扩展用户设置、备份/清理/区间报表、打包态数据目录指向 exe 同级**。
- `test_gui.py`（4 个，离屏）：**确认框改参数实时重算与选择打印机、设置面板保存全部字段、订单台账搜索/收款/改价/取消/重打信号、悬浮窗边缘缩放与尺寸记忆**。

## 🗺️ 后续可选优化

> 已完成：订单台账、确认框改参数、自定义价格、收款标记与对账、剪贴板截图识别、订单改价/取消/重打、多打印机现场选择、设置中心、数据维护工具、GUI 离屏测试与 build.bat 打包验证。
> 明确不做（按门店实际）：顾客直接微信付款，**不做收款渠道/找零**；打印即可，**不做小票/叫号**。

- **微信收件目录一键接入**：现在已可通过设置面板把监控目录指向微信文件保存目录；后续可自动探测常见目录并提供“一键设为监控目录”。
- **打印机自动路由**：当前支持店长在确认框现场选打印机；后续可按文件类型/颜色/份数额外配置自动路由规则。
- **出纸确认增强**：当前已通过 `EnumJobs` 记录队列作业数；如需严格“真的出纸”，需引入异步轮询队列清空 + 打印机状态事件，注意避免状态查询异常误判。
- **CSV 订单导入与历史迁移**：目前支持导出 CSV，后续可做导入/合并旧账本。
- **代码拆分重构**：`floating_window.py` 已接近 1200 行，后续可拆出 `dialogs.py` / `workers.py` 降低维护成本。
- **目标机实机验证**：本机已用 PyInstaller 打包成功；仍需在门店电脑启动一次 exe，确认托盘图标、COM 转换与真实打印机出纸正常。
- **PyInstaller 体积优化**：当前打包约 9.3 MB 主程序 + 依赖目录，可按需排除未用 Qt 模块。
