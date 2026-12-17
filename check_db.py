"""打印日志与订单查看工具。

用法：
    python check_db.py                      # 最近 10 条处理日志
    python check_db.py --limit 20
    python check_db.py --status failed
    python check_db.py --date 2026-11-09    # 按日期前缀筛选
    python check_db.py --stats              # 按状态/模式/耗时 + 订单汇总统计
    python check_db.py --orders             # 查看订单台账
    python check_db.py --orders --order-status printed
    python check_db.py --daily              # 今日对账日报
    python check_db.py --daily 2026-12-15   # 指定日期对账日报
    python check_db.py --range 2026-12-01 2026-12-15  # 区间报表
    python check_db.py --backup             # 备份数据库到 backups/
    python check_db.py --prune-logs 30      # 清理 30 天前的处理日志
    python check_db.py --prune-orders 90    # 清理 90 天前的已取件/已取消订单
"""
import argparse
import sqlite3
from datetime import datetime, timedelta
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
            order_cols = {row["name"] for row in conn.execute("PRAGMA table_info(orders)")}
            if "paid" in order_cols:
                money = conn.execute(
                    "SELECT COALESCE(SUM(CASE WHEN paid = 1 THEN total_price ELSE 0 END), 0) AS paid, "
                    "COALESCE(SUM(CASE WHEN paid = 0 AND status IN ('printed', 'picked') "
                    "THEN total_price ELSE 0 END), 0) AS unpaid FROM orders"
                ).fetchone()
                print(
                    f"收款汇总: 已收 ¥{money['paid']:.2f} | 待收 ¥{money['unpaid']:.2f} "
                    f"| 应收 ¥{money['paid'] + money['unpaid']:.2f}"
                )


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
        "sheets", "unit_price", "total_price", "status", "paid", "paid_at", "requirement",
        "created_at", "updated_at",
    )
    for row in rows:
        keys = row.keys()
        print("-" * 60)
        for col in columns:
            if col not in keys:
                continue
            value = row[col]
            if col == "status":
                value = f"{value} ({ORDER_STATUS_LABELS.get(value, value)})"
            elif col == "paid":
                value = "已收款" if value else "未收款"
            print(f"{col}: {value}")


def print_daily(conn: sqlite3.Connection, date: str) -> None:
    """按日期打印对账日报：订单数量/金额/收款情况 + 日志状态分布。"""
    print(f"=== 日报 {date} ===")
    prefix = f"{date}%"
    tables = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    if "orders" in tables:
        order_cols = {row["name"] for row in conn.execute("PRAGMA table_info(orders)")}
        rows = conn.execute(
            "SELECT status, COUNT(*) AS total, COALESCE(SUM(total_price), 0) AS amount "
            "FROM orders WHERE created_at LIKE ? GROUP BY status ORDER BY total DESC",
            (prefix,),
        ).fetchall()
        if not rows:
            print("当日无订单。")
        else:
            count = sum(row["total"] for row in rows)
            amount = sum(row["amount"] for row in rows)
            print(f"当日订单: {count} 单 | 合计金额 ¥{amount:.2f}")
            for row in rows:
                label = ORDER_STATUS_LABELS.get(row["status"], row["status"])
                print(f"  {label:<10} {row['total']} 单 | 金额 ¥{row['amount']:.2f}")
        if "paid" in order_cols:
            money = conn.execute(
                "SELECT "
                "COALESCE(SUM(CASE WHEN paid = 1 THEN total_price ELSE 0 END), 0) AS paid_new, "
                "COALESCE(SUM(CASE WHEN paid = 0 AND status IN ('printed', 'picked') "
                "THEN total_price ELSE 0 END), 0) AS unpaid_new FROM orders WHERE created_at LIKE ?",
                (prefix,),
            ).fetchone()
            paid_today = conn.execute(
                "SELECT COALESCE(SUM(total_price), 0) AS amount FROM orders WHERE paid_at LIKE ?",
                (prefix,),
            ).fetchone()
            print(
                f"当日订单收款: 已收 ¥{money['paid_new']:.2f} | 待收 ¥{money['unpaid_new']:.2f}"
            )
            print(f"当日实收（按收款时间）: ¥{paid_today['amount']:.2f}")
    else:
        print("暂无订单表。")

    log_columns = {row["name"] for row in conn.execute("PRAGMA table_info(print_logs)")}
    if log_columns and "created_at" in log_columns:
        log_rows = conn.execute(
            "SELECT status, COUNT(*) AS total FROM print_logs WHERE created_at LIKE ? "
            "GROUP BY status ORDER BY total DESC",
            (prefix,),
        ).fetchall()
        if log_rows:
            print("当日处理日志:")
            for row in log_rows:
                print(f"  {row['status']:<10} {row['total']}")


def print_range(conn: sqlite3.Connection, start: str, end: str) -> None:
    """按日期区间（含首尾）输出订单与日志汇总。"""
    print(f"=== 区间报表 {start} ~ {end} ===")
    tables = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "orders" in tables:
        order_cols = {row["name"] for row in conn.execute("PRAGMA table_info(orders)")}
        rows = conn.execute(
            "SELECT status, COUNT(*) AS total, COALESCE(SUM(total_price), 0) AS amount "
            "FROM orders WHERE substr(created_at, 1, 10) BETWEEN ? AND ? "
            "GROUP BY status ORDER BY total DESC",
            (start, end),
        ).fetchall()
        if rows:
            count = sum(row["total"] for row in rows)
            amount = sum(row["amount"] for row in rows)
            print(f"订单合计: {count} 单 | 金额 ¥{amount:.2f}")
            for row in rows:
                label = ORDER_STATUS_LABELS.get(row["status"], row["status"])
                print(f"  {label:<10} {row['total']} 单 | 金额 ¥{row['amount']:.2f}")
        else:
            print("区间内无订单。")
        if "paid" in order_cols:
            money = conn.execute(
                "SELECT "
                "COALESCE(SUM(CASE WHEN paid = 1 THEN total_price ELSE 0 END), 0) AS paid, "
                "COALESCE(SUM(CASE WHEN paid = 0 AND status IN ('printed', 'picked') "
                "THEN total_price ELSE 0 END), 0) AS unpaid "
                "FROM orders WHERE substr(created_at, 1, 10) BETWEEN ? AND ?",
                (start, end),
            ).fetchone()
            print(f"收款汇总: 已收 ¥{money['paid']:.2f} | 待收 ¥{money['unpaid']:.2f}")
    log_columns = {row["name"] for row in conn.execute("PRAGMA table_info(print_logs)")}
    if log_columns and "created_at" in log_columns:
        log_rows = conn.execute(
            "SELECT status, COUNT(*) AS total FROM print_logs "
            "WHERE substr(created_at, 1, 10) BETWEEN ? AND ? GROUP BY status ORDER BY total DESC",
            (start, end),
        ).fetchall()
        if log_rows:
            print("处理日志:")
            for row in log_rows:
                print(f"  {row['status']:<10} {row['total']}")


def backup_database(conn: sqlite3.Connection, dest: Path) -> Path:
    """使用 SQLite 在线备份 API 生成一致性快照（兼容 WAL 模式）。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    target = sqlite3.connect(str(dest))
    try:
        conn.backup(target)
    finally:
        target.close()
    return dest


def prune_logs(conn: sqlite3.Connection, days: int) -> int:
    """删除早于 N 天的 print_logs 记录，返回删除行数。"""
    cutoff = (datetime.now().date() - timedelta(days=max(0, days))).isoformat()
    cur = conn.execute("DELETE FROM print_logs WHERE substr(created_at, 1, 10) < ?", (cutoff,))
    conn.commit()
    return max(0, cur.rowcount)


def prune_orders(conn: sqlite3.Connection, days: int) -> int:
    """删除早于 N 天的已取件/已取消订单，返回删除行数（未取件/待确认订单不会被删）。"""
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "orders" not in tables:
        return 0
    cutoff = (datetime.now().date() - timedelta(days=max(0, days))).isoformat()
    cur = conn.execute(
        "DELETE FROM orders WHERE status IN ('picked', 'cancelled') AND substr(created_at, 1, 10) < ?",
        (cutoff,),
    )
    conn.commit()
    return max(0, cur.rowcount)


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
        "--status", choices=["success", "saved", "fallback", "ignored", "cancelled", "failed", "dead"],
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
    parser.add_argument(
        "--daily", nargs="?", const="__today__", default=None, metavar="DATE",
        help="打印对账日报（默认今天，可指定 YYYY-MM-DD）",
    )
    parser.add_argument("--range", nargs=2, metavar=("START", "END"), help="按日期区间输出报表（YYYY-MM-DD）")
    parser.add_argument("--backup", action="store_true", help="把数据库备份到 backups/ 目录")
    parser.add_argument("--prune-logs", type=int, metavar="DAYS", help="删除 N 天前的处理日志")
    parser.add_argument("--prune-orders", type=int, metavar="DAYS", help="删除 N 天前的已取件/已取消订单")
    args = parser.parse_args()

    if not DB_PATH.exists():
        print(f"未找到数据库：{DB_PATH}")
        return 1

    conn = connect()
    try:
        maintenance = False
        if args.backup:
            dest = DB_PATH.parent / "backups" / f"print_logs_{datetime.now().strftime('%Y%m%d_%H%M%S')}.db"
            backup_database(conn, dest)
            print(f"已备份数据库：{dest}")
            maintenance = True
        if args.prune_logs is not None:
            deleted = prune_logs(conn, args.prune_logs)
            print(f"已清理 {deleted} 条早于 {args.prune_logs} 天的处理日志")
            maintenance = True
        if args.prune_orders is not None:
            deleted = prune_orders(conn, args.prune_orders)
            print(f"已清理 {deleted} 条早于 {args.prune_orders} 天的已取件/已取消订单")
            maintenance = True

        if args.range:
            print_range(conn, args.range[0], args.range[1])
        elif args.daily is not None:
            date = datetime.now().strftime("%Y-%m-%d") if args.daily == "__today__" else args.daily
            print_daily(conn, date)
        elif args.stats:
            print_stats(conn)
        elif args.orders:
            print_orders(conn, max(1, args.limit), args.order_status)
        elif not maintenance:
            print_recent(conn, max(1, args.limit), args.status, args.date)
    except (sqlite3.Error, OSError) as exc:
        print(f"操作失败：{exc}")
        return 1
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
