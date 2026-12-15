"""打印日志与订单查看工具。

用法：
    python check_db.py                      # 最近 10 条处理日志
    python check_db.py --limit 20
    python check_db.py --status failed
    python check_db.py --date 2026-11-09    # 按日期前缀筛选
    python check_db.py --stats              # 按状态/模式/耗时 + 订单汇总统计
    python check_db.py --orders             # 查看订单台账
    python check_db.py --orders --order-status printed
"""
import argparse
import sqlite3
from pathlib import Path

from orders import ORDER_STATUS_LABELS

DB_PATH = Path(__file__).resolve().parent / "print_logs.db"

DISPLAY_COLUMNS = (
    "id", "file_name", "copies", "color", "sides", "source",
    "status", "mode", "output_path", "duration_ms", "error", "created_at",
)


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def print_stats(conn: sqlite3.Connection) -> None:
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(print_logs)")}
    if not columns:
        print("数据库尚未初始化（没有 print_logs 表）。")
        return

    rows = conn.execute(
        "SELECT status, COUNT(*) AS total FROM print_logs GROUP BY status ORDER BY total DESC"
    ).fetchall()
    if not rows:
        print("数据库为空，暂无日志。")
        return
    total = sum(row["total"] for row in rows)
    print(f"总记录数: {total}")
    print("按状态分布:")
    for row in rows:
        print(f"  {row['status']:<10} {row['total']}")

    if "mode" in columns:
        mode_rows = conn.execute(
            "SELECT COALESCE(mode, '-') AS mode, COUNT(*) AS total FROM print_logs GROUP BY mode ORDER BY total DESC"
        ).fetchall()
        print("按模式分布:")
        for row in mode_rows:
            print(f"  {row['mode']:<6} {row['total']}")

    if "duration_ms" in columns:
        stats = conn.execute(
            "SELECT COUNT(duration_ms) AS n, AVG(duration_ms) AS avg_ms, "
            "MIN(duration_ms) AS min_ms, MAX(duration_ms) AS max_ms FROM print_logs"
        ).fetchone()
        if stats["n"]:
            avg_ms = stats["avg_ms"] or 0.0
            print(f"耗时统计(ms): 平均 {avg_ms:.0f} | 最小 {stats['min_ms']} | 最大 {stats['max_ms']} | 样本 {stats['n']}")

    tables = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "orders" in tables:
        order_rows = conn.execute(
            "SELECT status, COUNT(*) AS total, COALESCE(SUM(total_price), 0) AS amount "
            "FROM orders GROUP BY status ORDER BY total DESC"
        ).fetchall()
        if order_rows:
            print("订单状态分布:")
            for row in order_rows:
                label = ORDER_STATUS_LABELS.get(row["status"], row["status"])
                print(f"  {label:<10} {row['total']} 单 | 金额 ¥{row['amount']:.2f}")


def print_orders(conn: sqlite3.Connection, limit: int, status: str | None) -> None:
    tables = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "orders" not in tables:
        print("暂无订单记录（orders 表尚未创建）。")
        return

    sql = "SELECT * FROM orders"
    params = []
    if status:
        sql += " WHERE status = ?"
        params.append(status)
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(limit)
    rows = conn.execute(sql, params).fetchall()
    if not rows:
        print("没有符合条件的订单。")
        return

    columns = (
        "order_no", "customer", "file_name", "pages", "copies", "color", "sides",
        "sheets", "unit_price", "total_price", "status", "requirement", "created_at", "updated_at",
    )
    for row in rows:
        print("-" * 60)
        for col in columns:
            value = row[col]
            if col == "status":
                value = f"{value} ({ORDER_STATUS_LABELS.get(value, value)})"
            print(f"{col}: {value}")


def print_recent(conn: sqlite3.Connection, limit: int, status: str | None, date: str | None) -> None:
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(print_logs)")}
    if not columns:
        print("数据库尚未初始化（没有 print_logs 表）。")
        return

    selected = [col for col in DISPLAY_COLUMNS if col in columns]
    clauses, params = [], []
    if status:
        clauses.append("status = ?")
        params.append(status)
    if date:
        clauses.append("created_at LIKE ?")
        params.append(f"{date}%")
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""

    sql = f"SELECT {', '.join(selected)} FROM print_logs{where} ORDER BY id DESC LIMIT ?"
    params.append(limit)
    rows = conn.execute(sql, params).fetchall()
    if not rows:
        print("没有符合条件的记录。")
        return

    for row in rows:
        print("-" * 60)
        for col in selected:
            print(f"{col}: {row[col]}")


def main() -> int:
    parser = argparse.ArgumentParser(description="查看 AI 打印管家日志")
    parser.add_argument("--limit", type=int, default=10, help="显示最近 N 条记录")
    parser.add_argument(
        "--status", choices=["success", "saved", "fallback", "ignored", "failed", "dead"],
        help="按状态筛选",
    )
    parser.add_argument("--date", help="按日期前缀筛选（如 2026-11-09；新记录为本地时区，旧记录为 UTC）")
    parser.add_argument("--stats", action="store_true", help="按状态/模式/耗时及订单汇总统计")
    parser.add_argument("--orders", action="store_true", help="查看订单台账")
    parser.add_argument(
        "--order-status",
        choices=["pending_confirm", "printed", "picked", "cancelled", "failed"],
        help="按订单状态筛选（配合 --orders 使用）",
    )
    args = parser.parse_args()

    if not DB_PATH.exists():
        print(f"未找到数据库：{DB_PATH}")
        return 1

    conn = connect()
    try:
        if args.stats:
            print_stats(conn)
        elif args.orders:
            print_orders(conn, max(1, args.limit), args.order_status)
        else:
            print_recent(conn, max(1, args.limit), args.status, args.date)
    except sqlite3.Error as exc:
        print(f"查询失败：{exc}")
        return 1
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
