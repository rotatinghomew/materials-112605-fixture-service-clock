"""命令行查询：工位、批次、可领件、派工和交付返工。"""
from __future__ import annotations

import argparse
import json
from typing import Any

from service import Backend


def _print_json(payload: Any) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


def _print_text_board(board: dict[str, Any]) -> None:
    print(f"看板时刻：{board['at']}")
    if board["filters"]["station"] or board["filters"]["batch"]:
        print(f"过滤：工位={board['filters']['station'] or '-'} "
              f"批次={board['filters']['batch'] or '-'}")

    print("\n[工位 / 派工]")
    for station in board["stations"]:
        serial = station.get("assigned_serial") or "-"
        print(f"  {station['order']} {station['station']} ({station['team']}) "
              f"组={station['group']} 状态={station['group_status']} "
              f"件={serial} 可发={station['issuable']}")

    print("\n[外勤/在途实物]")
    if not board["field_held"]:
        print("  无")
    for row in board["field_held"]:
        c = row["custody"]
        print(f"  {row['serial']} {row['batch']} {row['revision']} "
              f"{c['status']}/{c['disposition']} 保管={c.get('custodian') or '-'} "
              f"回执={c.get('receipt') or '-'}")

    print("\n[仓库/已交还]")
    for row in board["stock"]:
        life = row["life"]
        rng = (life.get("remaining_low"), life.get("remaining_high"))
        print(f"  {row['serial']} {row['batch']} {row['revision']} "
              f"责任={row['custody']['status']} 剩余区间={rng}")

    print("\n[客户验收范围]")
    if not board["signed_scope"]:
        print("  无")
    for delivery in board["signed_scope"]:
        flag = "待返工" if delivery["rework_required"] else (
            "待确认" if delivery["review_required"] else "合格")
        print(f"  {delivery['order']} {delivery['station']} "
              f"件={delivery['serial']} 结论={flag}")
        for issue in delivery["issues"]:
            print(f"    - {issue}")


def main() -> None:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--at", help="带时区的观察时刻")
    common.add_argument("--station", help="工位名或工单号，如 W1/东线右")
    common.add_argument("--batch", help="批次，如 P501")
    common.add_argument("--format", choices=["json", "text"], default="text")

    # 子命令上的同名参数不能用 None 覆盖主解析器中已经出现在子命令前的值。
    sub_common = argparse.ArgumentParser(add_help=False)
    sub_common.add_argument("--at", default=argparse.SUPPRESS, help="带时区的观察时刻")
    sub_common.add_argument("--station", default=argparse.SUPPRESS,
                            help="工位名或工单号，如 W1/东线右")
    sub_common.add_argument("--batch", default=argparse.SUPPRESS, help="批次，如 P501")
    sub_common.add_argument("--data", default=argparse.SUPPRESS, help="交换资料 JSON")
    sub_common.add_argument("--format", choices=["json", "text"],
                            default=argparse.SUPPRESS)

    parser = argparse.ArgumentParser(description="夹具台账查询", parents=[common])
    parser.add_argument("--data", help="交换资料 JSON；默认 fixtures/exchange.json")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("board", parents=[sub_common], help="夜班总看板（默认）")
    plan_p = sub.add_parser("plan", parents=[sub_common], help="派工计划")
    plan_p.add_argument("--target")
    avail_p = sub.add_parser("availability", parents=[sub_common], help="某工单可领件")
    avail_p.add_argument("order")
    avail_p.add_argument("--target")
    avail_p.add_argument("--seen-at")
    sub.add_parser("deliveries", parents=[sub_common], help="交付与返工记录")

    args = parser.parse_args()
    backend = Backend(args.data)

    if args.command == "plan":
        payload = backend.plan_dispatch(args.at, batch=args.batch, target=args.target)
    elif args.command == "availability":
        payload = backend.availability(args.order, args.at, batch=args.batch,
                                       target=args.target, seen_at=args.seen_at)
    elif args.command == "deliveries":
        payload = backend.deliveries(args.at, station=args.station)
    elif args.command == "board" or args.command is None:
        payload = backend.board(args.at, station=args.station, batch=args.batch)
    else:  # pragma: no cover
        parser.error("未知命令")
        return

    if args.format == "json":
        _print_json(payload)
    elif args.command == "board" or args.command is None:
        _print_text_board(payload)
    else:
        _print_json(payload)


if __name__ == "__main__":
    main()
