"""AI 打印管家统一入口。

用法：
    python main.py                             # 等价于 gui
    python main.py gui                         # 启动桌面悬浮窗
    python main.py watch --dir "C:\\打印接收"  # 启动后台目录监控（参数透传给 watch_print）
    python main.py stats --stats               # 查看日志（参数透传给 check_db）
"""
import argparse
import sys


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AI 打印管家")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("gui", help="启动桌面悬浮窗（默认）")
    sub.add_parser("watch", help="启动后台目录监控（其余参数透传给 watch_print.py）")
    sub.add_parser("stats", help="查看打印日志（其余参数透传给 check_db.py）")

    args, passthrough = parser.parse_known_args(argv)
    command = args.command or "gui"

    if command == "gui":
        import floating_window
        return floating_window.main()
    if command == "watch":
        import watch_print
        sys.argv = ["watch_print.py", *passthrough]
        return watch_print.main()
    if command == "stats":
        import check_db
        sys.argv = ["check_db.py", *passthrough]
        return check_db.main()
    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
