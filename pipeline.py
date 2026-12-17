"""共享处理管线：GUI（floating_window.py）与后台监控（watch_print.py）共用的
“解析意图 → 报价/确认 → 执行打印 → 写入订单与日志”闭环。
"""
from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable

from orders import ORDER_CANCELLED, ORDER_FAILED, ORDER_PRINTED, OrderDB
from quote import Quote, build_quote, calc_quote

log = logging.getLogger("pipeline")

# 永久性错误特征：命中这些信息说明重试也不会成功，应直接熔断而不是空转
PERMANENT_ERROR_HINTS = (
    "不支持", "未知格式", "损坏", "加密", "密码", "corrupt", "password", "invalid",
)


def _is_permanent_error(message: str) -> bool:
    lower = (message or "").lower()
    return any(hint in lower for hint in PERMANENT_ERROR_HINTS)


@dataclass(frozen=True)
class ProcessResult:
    """统一处理结果模型。

    status 取值：
    - success   : 真实打印成功出纸
    - saved     : 无实体打印机/缺少 SumatraPDF，已保存 PDF 到桌面（模式 A）
    - fallback  : 真实打印异常/硬件受限后降级（B->B 降配或 B->A 存桌面）
    - ignored   : 意图判定无需打印
    - cancelled : 店长在确认框中取消打印
    - failed    : 解析失败或处理异常
    """
    status: str
    message: str = ""
    mode: str | None = None
    output_path: str | None = None
    intent: Any = None
    source: str = ""
    order_no: str | None = None
    quote: Quote | None = None
    retryable: bool = True
    # 依赖服务（如 Ollama）暂不可用：稍后重试，但不消耗文件的重试/熔断计数
    defer: bool = False


@dataclass(frozen=True)
class ConfirmDecision:
    """确认框返回的决定：是否打印 + 客户昵称/备注 + 可选的打印参数修改。"""
    confirmed: bool
    customer: str = ""
    copies: int | None = None
    color: str | None = None
    sides: str | None = None
    printer: str | None = None  # 确认框现场指定打印机（None/空串表示自动）


def _elapsed_ms(start: float) -> int:
    return int((time.monotonic() - start) * 1000)


def _cleanup(*paths: str | None) -> None:
    for item in paths:
        if item and os.path.exists(item):
            try:
                os.remove(item)
            except OSError:
                pass


def _resolve_copies(value: Any, fallback: int) -> int:
    """校验确认框传入的份数（1~100），非法时回退原值。"""
    if value is None or isinstance(value, bool):
        return fallback
    try:
        copies = int(value)
    except (TypeError, ValueError):
        return fallback
    return min(100, max(1, copies))


def process_file(
    path: Path,
    config: Any,
    engine: Any,
    db: Any,
    requirement_text: str | None = None,
    cancel_check: Callable[[], bool] | None = None,
    confirm_callback: Callable[[Quote, str], ConfirmDecision] | None = None,
    orders_db: Any = None,
    requirement_image: str | None = None,
) -> ProcessResult:
    """统一处理入口。

    :param path: 待处理文件
    :param config: Config 对象
    :param engine: PrintEngine 实例
    :param db: PrintLogDB 实例
    :param requirement_text: 剪贴板/手动输入的需求文字（优先级高于模型解析）
    :param cancel_check: 可选取消回调（GUI 退出时返回 True 以中断任务）
    :param confirm_callback: 可选确认回调 (quote, order_no) -> ConfirmDecision；
                             为 None 时自动确认直接打印（后台监控模式）
    :param orders_db: 可选 OrderDB 实例；为 None 时内部创建并负责关闭
    :param requirement_image: 剪贴板需求截图路径（优先级最高，由视觉模型解析）
    """
    # 延迟导入，避免 watch_print ↔ pipeline 的循环导入
    from settings import SOURCE_CLIPBOARD_OLLAMA, SOURCE_CLIPBOARD_TEXT, SOURCE_SCREENSHOT_VISION
    from watch_print import (
        OllamaUnavailableError, analyze_print_intent, analyze_requirement_intent,
        analyze_screenshot_requirement, parse_filename_intent,
    )

    start = time.monotonic()
    intent = None
    source = ""
    printer_override: str | None = None

    try:
        # 【优先级 0】剪贴板需求截图：交给视觉模型读取聊天截图里的打印要求
        if requirement_image:
            intent = analyze_screenshot_requirement(requirement_image, config)
            source = SOURCE_SCREENSHOT_VISION
            if intent is None:
                db.log(
                    path, intent=None, source=source, status="failed",
                    error="截图未能解析出打印参数", duration_ms=_elapsed_ms(start),
                )
                return ProcessResult(status="failed", message="截图未能解析出打印参数", source=source)

        # 【优先级 1】文字需求：先正则解析（零延迟）；不明确时用文本大模型结合文件名联合解析
        elif requirement_text:
            fake_filename = f"req_{requirement_text}.txt"
            intent = parse_filename_intent(fake_filename)
            if intent is not None:
                source = SOURCE_CLIPBOARD_TEXT
            else:
                intent = analyze_requirement_intent(requirement_text, path.name, config)
                source = SOURCE_CLIPBOARD_OLLAMA
                if intent is None:
                    db.log(
                        path, intent=None, source=source, status="failed",
                        error="复制文字未能解析出打印参数", duration_ms=_elapsed_ms(start),
                    )
                    return ProcessResult(status="failed", message="复制文字未能解析出打印参数", source=source)

        # 【优先级 2】文件名正则 → Ollama 文本/视觉模型兜底
        if intent is None:
            intent, source = analyze_print_intent(path, config)

        if intent is None:
            db.log(
                path, intent=None, source=source, status="failed",
                error="意图解析失败", duration_ms=_elapsed_ms(start),
            )
            return ProcessResult(status="failed", message="意图解析失败", source=source)

        if not intent.need_print:
            db.log(path, intent=intent, source=source, status="ignored", duration_ms=_elapsed_ms(start))
            return ProcessResult(status="ignored", message="无需打印", intent=intent, source=source)

        if intent.inferred:
            log.warning("文件名未包含明确需求，按推断执行。文件=%s", path.name)

        if cancel_check and cancel_check():
            db.log(
                path, intent=intent, source=source, status="failed",
                error="用户退出，任务已取消", duration_ms=_elapsed_ms(start),
            )
            return ProcessResult(status="failed", message="任务已取消", intent=intent, source=source)

        # 【报价前置】统一转成 PDF 一次；页数统计、缩略图预览与最终打印都复用这个 PDF
        try:
            prepared_pdf = engine.prepare_pdf(str(path))
        except Exception as exc:
            message = str(exc)
            retryable = not isinstance(exc, ValueError) and not _is_permanent_error(message)
            db.log(
                path, intent=intent, source=source, status="failed",
                error=message, duration_ms=_elapsed_ms(start),
            )
            return ProcessResult(
                status="failed", message=message, intent=intent, source=source, retryable=retryable,
            )

        thumb_path = None
        owns_orders = False
        try:
            if orders_db is None:
                orders_db = OrderDB(config.db_path)
                owns_orders = True

            quote = build_quote(
                path, intent, prepared_pdf,
                temp_dir=Path(prepared_pdf).parent,
                make_preview=confirm_callback is not None,
                prices=getattr(config, "prices", None),
            )
            thumb_path = quote.thumbnail_path

            # 重试幂等：同一文件 + 同一需求上次失败时，复用原订单而不是重复建单
            existing_failed = orders_db.find_failed_order(str(path), requirement_text or "")
            if existing_failed is not None:
                order_no = existing_failed["order_no"]
                orders_db.reopen_order(order_no, quote)
            else:
                order_no = orders_db.create_order(
                    file_name=path.name, file_path=str(path),
                    requirement=requirement_text or "", intent=intent, quote=quote,
                )

            confirmed, customer = True, ""
            if confirm_callback is not None:
                decision = confirm_callback(quote, order_no)
                confirmed = bool(decision.confirmed)
                customer = (decision.customer or "").strip()
                if customer:
                    orders_db.update_customer(order_no, customer)
                if confirmed:
                    # 确认框可修改份数/颜色/单双面与指定打印机：重新计价、回写订单并下发给打印引擎
                    new_copies = _resolve_copies(decision.copies, quote.copies)
                    new_color = decision.color if decision.color in ("mono", "color") else quote.color
                    new_sides = decision.sides if decision.sides in ("single", "double") else quote.sides
                    if isinstance(decision.printer, str) and decision.printer.strip():
                        printer_override = decision.printer.strip()
                    if (new_copies, new_color, new_sides) != (quote.copies, quote.color, quote.sides):
                        intent = replace(intent, copies=new_copies, color=new_color, sides=new_sides)
                        new_quote = calc_quote(
                            quote.pages, new_copies, new_color, new_sides,
                            prices=getattr(config, "prices", None),
                        )
                        quote = replace(new_quote, thumbnail_path=quote.thumbnail_path)
                        orders_db.update_quote(order_no, quote)

            if not confirmed:
                orders_db.set_status(order_no, ORDER_CANCELLED)
                db.log(
                    path, intent=intent, source=source, status="cancelled",
                    error="用户取消打印", duration_ms=_elapsed_ms(start), order_no=order_no,
                )
                return ProcessResult(
                    status="cancelled", message="已取消打印", intent=intent, source=source,
                    order_no=order_no, quote=quote,
                )

            # 【执行打印】把 intent 下发给底层引擎（复用预转换 PDF）
            execute_kwargs: dict[str, Any] = {}
            if printer_override:
                execute_kwargs["printer"] = printer_override
            engine_result = engine.execute(str(path), intent, prepared_pdf=prepared_pdf, **execute_kwargs)
            duration_ms = _elapsed_ms(start)
            error = engine_result.message if engine_result.status in ("failed", "fallback") else None
            order_status = ORDER_FAILED if engine_result.status == "failed" else ORDER_PRINTED
            orders_db.set_status(order_no, order_status)
            db.log(
                path, intent=intent, source=source, status=engine_result.status, error=error,
                mode=engine_result.mode, output_path=engine_result.output_path,
                duration_ms=duration_ms, order_no=order_no,
            )
            retryable = not (engine_result.status == "failed" and _is_permanent_error(engine_result.message))
            return ProcessResult(
                status=engine_result.status,
                message=engine_result.message,
                mode=engine_result.mode,
                output_path=engine_result.output_path,
                intent=intent,
                source=source,
                order_no=order_no,
                quote=quote,
                retryable=retryable,
            )
        finally:
            _cleanup(prepared_pdf, thumb_path)
            if owns_orders and orders_db is not None:
                orders_db.close()

    except OllamaUnavailableError as exc:
        # Ollama 暂不可用属于环境问题，不应消耗文件重试计数导致死信熔断
        log.warning("Ollama 不可用，稍后重试：%s | %s", path.name, exc)
        message = f"Ollama 不可用：{exc}"
        try:
            db.log(
                path, intent=intent, source=source or "system", status="failed",
                error=message, duration_ms=_elapsed_ms(start),
            )
        except Exception:
            log.exception("写入失败日志异常：%s", path.name)
        return ProcessResult(status="failed", message=message, intent=intent, source=source, defer=True)

    except Exception as exc:
        log.exception("处理文件异常：%s", path.name)
        try:
            db.log(
                path, intent=intent, source=source or "system", status="failed",
                error=str(exc), duration_ms=_elapsed_ms(start),
            )
        except Exception:
            log.exception("写入失败日志异常：%s", path.name)
        return ProcessResult(status="failed", message=str(exc), intent=intent, source=source)


def reprint_order(
    order_no: str,
    config: Any,
    engine: Any,
    db: Any,
    orders_db: Any = None,
) -> ProcessResult:
    """按订单台账里保存的文件、份数/颜色/单双面重新打印一次（复用同一订单号并记日志）。"""
    from settings import SOURCE_REPRINT
    from watch_print import PrintIntent

    start = time.monotonic()
    owns_orders = False
    prepared_pdf = None
    try:
        if orders_db is None:
            orders_db = OrderDB(config.db_path)
            owns_orders = True
        order = orders_db.get_order(order_no)
        if order is None:
            return ProcessResult(status="failed", message=f"订单不存在：{order_no}", source=SOURCE_REPRINT)
        path = Path(order["file_path"])
        if not path.is_file():
            return ProcessResult(
                status="failed", message=f"原文件已不存在，无法重打：{path.name}",
                order_no=order_no, source=SOURCE_REPRINT, retryable=False,
            )
        intent = PrintIntent(
            need_print=True,
            copies=max(1, int(order["copies"] or 1)),
            color=order["color"] if order["color"] in ("mono", "color") else "mono",
            sides=order["sides"] if order["sides"] in ("single", "double") else "single",
        )
        quote = Quote(
            pages=max(1, int(order["pages"] or 1)),
            copies=intent.copies, color=intent.color, sides=intent.sides,
            sheets=int(order["sheets"] or 0),
            unit_price=float(order["unit_price"] or 0),
            total_price=float(order["total_price"] or 0),
        )
        try:
            prepared_pdf = engine.prepare_pdf(str(path))
        except Exception as exc:
            message = str(exc)
            orders_db.set_status(order_no, ORDER_FAILED)
            db.log(
                path, intent=intent, source=SOURCE_REPRINT, status="failed",
                error=message, duration_ms=_elapsed_ms(start), order_no=order_no,
            )
            return ProcessResult(
                status="failed", message=message, intent=intent, source=SOURCE_REPRINT,
                order_no=order_no, quote=quote,
                retryable=not isinstance(exc, ValueError) and not _is_permanent_error(message),
            )

        engine_result = engine.execute(str(path), intent, prepared_pdf=prepared_pdf)
        duration_ms = _elapsed_ms(start)
        error = engine_result.message if engine_result.status in ("failed", "fallback") else None
        order_status = ORDER_FAILED if engine_result.status == "failed" else ORDER_PRINTED
        orders_db.set_status(order_no, order_status)
        db.log(
            path, intent=intent, source=SOURCE_REPRINT, status=engine_result.status, error=error,
            mode=engine_result.mode, output_path=engine_result.output_path,
            duration_ms=duration_ms, order_no=order_no,
        )
        return ProcessResult(
            status=engine_result.status, message=engine_result.message,
            mode=engine_result.mode, output_path=engine_result.output_path,
            intent=intent, source=SOURCE_REPRINT, order_no=order_no, quote=quote,
        )
    except Exception as exc:
        log.exception("重打订单异常：%s", order_no)
        try:
            db.log(
                Path("unknown"), intent=None, source=SOURCE_REPRINT, status="failed",
                error=str(exc), duration_ms=_elapsed_ms(start), order_no=order_no,
            )
        except Exception:
            log.exception("写入重打失败日志异常：%s", order_no)
        return ProcessResult(status="failed", message=str(exc), source=SOURCE_REPRINT, order_no=order_no)
    finally:
        _cleanup(prepared_pdf)
        if owns_orders and orders_db is not None:
            orders_db.close()
