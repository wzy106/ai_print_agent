"""订单台账：把每次打印与客户、金额、取件状态关联起来。

订单状态流转：
    pending_confirm（待确认）→ printed（已打印待取）→ picked（已取件）
    pending_confirm → cancelled（用户取消）
    printed 前打印失败 → failed（打印失败）
"""
from __future__ import annotations

import csv
import logging
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

log = logging.getLogger("orders")

ORDER_PENDING = "pending_confirm"
ORDER_PRINTED = "printed"
ORDER_PICKED = "picked"
ORDER_CANCELLED = "cancelled"
ORDER_FAILED = "failed"

ORDER_STATUS_LABELS = {
    ORDER_PENDING: "待确认",
    ORDER_PRINTED: "已打印待取",
    ORDER_PICKED: "已取件",
    ORDER_CANCELLED: "已取消",
    ORDER_FAILED: "打印失败",
}


class OrderDB:
    """SQLite 订单表（与 print_logs 同在 print_logs.db，独立 orders 表）。"""
    def __init__(self, db_path: Path) -> None:
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS orders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    order_no TEXT NOT NULL UNIQUE,
                    customer TEXT NOT NULL DEFAULT '',
                    file_name TEXT NOT NULL,
                    file_path TEXT NOT NULL,
                    requirement TEXT NOT NULL DEFAULT '',
                    pages INTEGER NOT NULL DEFAULT 0,
                    copies INTEGER NOT NULL DEFAULT 1,
                    color TEXT NOT NULL DEFAULT 'mono',
                    sides TEXT NOT NULL DEFAULT 'single',
                    sheets INTEGER NOT NULL DEFAULT 0,
                    unit_price REAL NOT NULL DEFAULT 0,
                    total_price REAL NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'pending_confirm',
                    paid INTEGER NOT NULL DEFAULT 0,
                    paid_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
            """)
            self._migrate_locked()
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status)")
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_created ON orders(created_at)")
            self._conn.commit()

    def _migrate_locked(self) -> None:
        """旧库自动迁移：补齐 paid / paid_at 列。"""
        existing = {row["name"] for row in self._conn.execute("PRAGMA table_info(orders)")}
        for column, ddl in (("paid", "INTEGER NOT NULL DEFAULT 0"), ("paid_at", "TEXT")):
            if column not in existing:
                self._conn.execute(f"ALTER TABLE orders ADD COLUMN {column} {ddl}")

    def _new_order_no_locked(self) -> str:
        """生成当日流水订单号：YYYYMMDD-001。"""
        today = datetime.now().strftime("%Y%m%d")
        row = self._conn.execute(
            "SELECT order_no FROM orders WHERE order_no LIKE ? ORDER BY order_no DESC LIMIT 1",
            (f"{today}-%",),
        ).fetchone()
        seq = 1
        if row is not None:
            try:
                seq = int(str(row["order_no"]).rsplit("-", 1)[1]) + 1
            except (IndexError, ValueError):
                seq = 1
        return f"{today}-{seq:03d}"

    def create_order(
        self, *, file_name: str, file_path: str, requirement: str,
        intent: Any, quote: Any, customer: str = "", status: str = ORDER_PENDING,
    ) -> str:
        """创建订单并返回订单号（多条连接并发时靠 UNIQUE 约束重试）。"""
        now = datetime.now().astimezone().isoformat()
        with self._lock:
            for _ in range(5):
                order_no = self._new_order_no_locked()
                try:
                    self._conn.execute("""
                        INSERT INTO orders
                        (order_no, customer, file_name, file_path, requirement, pages, copies, color, sides,
                         sheets, unit_price, total_price, status, created_at, updated_at)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """, (
                        order_no, customer, file_name, file_path, requirement,
                        quote.pages, quote.copies, quote.color, quote.sides,
                        quote.sheets, quote.unit_price, quote.total_price,
                        status, now, now,
                    ))
                    self._conn.commit()
                    return order_no
                except sqlite3.IntegrityError:
                    self._conn.rollback()
            raise sqlite3.IntegrityError("无法生成唯一订单号")

    def update_customer(self, order_no: str, customer: str) -> None:
        self._update(order_no, "customer", customer)

    def set_status(self, order_no: str, status: str) -> None:
        self._update(order_no, "status", status)

    def update_quote(self, order_no: str, quote: Any) -> None:
        """确认框改过份数/颜色/单双面后，回写更新后的报价字段。"""
        now = datetime.now().astimezone().isoformat()
        with self._lock:
            try:
                self._conn.execute(
                    "UPDATE orders SET pages = ?, copies = ?, color = ?, sides = ?, sheets = ?, "
                    "unit_price = ?, total_price = ?, updated_at = ? WHERE order_no = ?",
                    (
                        quote.pages, quote.copies, quote.color, quote.sides, quote.sheets,
                        quote.unit_price, quote.total_price, now, order_no,
                    ),
                )
                self._conn.commit()
            except sqlite3.Error:
                log.exception("更新订单报价失败：%s", order_no)

    def update_total_price(self, order_no: str, total_price: float) -> None:
        """手动改价：更新订单总价（用于优惠/抹零等场景）。"""
        if isinstance(total_price, bool):
            raise ValueError("订单金额必须是非负数字")
        price = round(float(total_price), 2)
        if price < 0:
            raise ValueError("订单金额必须是非负数字")
        now = datetime.now().astimezone().isoformat()
        with self._lock:
            try:
                self._conn.execute(
                    "UPDATE orders SET total_price = ?, updated_at = ? WHERE order_no = ?",
                    (price, now, order_no),
                )
                self._conn.commit()
            except sqlite3.Error:
                log.exception("更新订单金额失败：%s", order_no)

    def set_paid(self, order_no: str, paid: bool = True) -> None:
        """标记订单已收款/未收款（记录收款时间，用于日报对账）。"""
        now = datetime.now().astimezone().isoformat()
        with self._lock:
            try:
                self._conn.execute(
                    "UPDATE orders SET paid = ?, paid_at = ?, updated_at = ? WHERE order_no = ?",
                    (1 if paid else 0, now if paid else None, now, order_no),
                )
                self._conn.commit()
            except sqlite3.Error:
                log.exception("更新订单收款状态失败：%s", order_no)

    def _update(self, order_no: str, field: str, value: str) -> None:
        if field not in ("customer", "status"):
            raise ValueError(f"不允许更新的字段: {field}")
        now = datetime.now().astimezone().isoformat()
        with self._lock:
            try:
                self._conn.execute(
                    f"UPDATE orders SET {field} = ?, updated_at = ? WHERE order_no = ?",
                    (value, now, order_no),
                )
                self._conn.commit()
            except sqlite3.Error:
                log.exception("更新订单失败：%s", order_no)

    def list_orders(self, status: str | None = None, limit: int = 100) -> list[sqlite3.Row]:
        return self.search_orders(keyword="", status=status, limit=limit)

    @staticmethod
    def _like_escape(keyword: str) -> str:
        escaped = keyword.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return f"%{escaped}%"

    def search_orders(
        self, keyword: str = "", status: str | None = None, limit: int = 100,
    ) -> list[sqlite3.Row]:
        """按订单号/客户/文件名模糊搜索，并可选按状态筛选。"""
        sql = "SELECT * FROM orders"
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status)
        keyword = (keyword or "").strip()
        if keyword:
            pattern = self._like_escape(keyword)
            clauses.append(
                "(order_no LIKE ? ESCAPE '\\' OR customer LIKE ? ESCAPE '\\' "
                "OR file_name LIKE ? ESCAPE '\\')"
            )
            params.extend([pattern, pattern, pattern])
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(max(1, limit))
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    def summarize(self, keyword: str = "", status: str | None = None) -> dict[str, float]:
        """汇总符合条件的订单数量与收款金额（已收/未收）。"""
        sql = "SELECT COUNT(*) AS total, " \
              "COALESCE(SUM(CASE WHEN paid = 1 THEN total_price ELSE 0 END), 0) AS paid_amount, " \
              "COALESCE(SUM(CASE WHEN paid = 0 AND status IN ('printed', 'picked') THEN total_price ELSE 0 END), 0) AS unpaid_amount " \
              "FROM orders"
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status)
        keyword = (keyword or "").strip()
        if keyword:
            pattern = self._like_escape(keyword)
            clauses.append(
                "(order_no LIKE ? ESCAPE '\\' OR customer LIKE ? ESCAPE '\\' "
                "OR file_name LIKE ? ESCAPE '\\')"
            )
            params.extend([pattern, pattern, pattern])
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        with self._lock:
            row = self._conn.execute(sql, params).fetchone()
        return {
            "total": int(row["total"]),
            "paid_amount": float(row["paid_amount"]),
            "unpaid_amount": float(row["unpaid_amount"]),
        }

    def get_order(self, order_no: str) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute("SELECT * FROM orders WHERE order_no = ?", (order_no,)).fetchone()

    def find_failed_order(self, file_path: str, requirement: str = "") -> sqlite3.Row | None:
        """查找同一文件+同一需求最近一次失败订单，用于重试时复用（避免重复建单）。"""
        with self._lock:
            return self._conn.execute(
                "SELECT * FROM orders WHERE file_path = ? AND requirement = ? AND status = ? "
                "ORDER BY id DESC LIMIT 1",
                (file_path, requirement or "", ORDER_FAILED),
            ).fetchone()

    def reopen_order(self, order_no: str, quote: Any) -> None:
        """把失败订单重新打开为待确认，并刷新报价字段。"""
        now = datetime.now().astimezone().isoformat()
        with self._lock:
            try:
                self._conn.execute(
                    "UPDATE orders SET pages = ?, copies = ?, color = ?, sides = ?, sheets = ?, "
                    "unit_price = ?, total_price = ?, status = ?, updated_at = ? WHERE order_no = ?",
                    (
                        quote.pages, quote.copies, quote.color, quote.sides, quote.sheets,
                        quote.unit_price, quote.total_price, ORDER_PENDING, now, order_no,
                    ),
                )
                self._conn.commit()
            except sqlite3.Error:
                log.exception("重开订单失败：%s", order_no)

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass


EXPORT_COLUMNS = (
    "order_no", "customer", "file_name", "requirement", "pages", "copies", "color", "sides",
    "sheets", "unit_price", "total_price", "status", "paid", "paid_at", "created_at", "updated_at",
)


def export_orders_csv(rows: Iterable[sqlite3.Row], path: str | Path) -> int:
    """把订单导成 UTF-8-SIG CSV（Excel 可直接打开），返回导出行数。"""
    count = 0
    out_path = Path(path)
    with out_path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.writer(handle)
        writer.writerow(EXPORT_COLUMNS)
        for row in rows:
            keys = row.keys()
            writer.writerow([row[col] if col in keys else "" for col in EXPORT_COLUMNS])
            count += 1
    return count
