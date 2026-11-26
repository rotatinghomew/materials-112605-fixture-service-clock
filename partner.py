"""在本机提供对接方已经留存的回执，并承载统一后端接口。"""
import argparse
from datetime import datetime
from http.server import ThreadingHTTPServer
import json
import socket
import sqlite3
from pathlib import Path
import sys
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))

from server import create_handler
from service import (
    Backend,
    assess_life,
    availability,
    board,
    can_install,
    deliveries,
    load_data,
    plan_dispatch,
    remaining_minutes,
    solve,
)


DATA_PATH = Path(__file__).with_name("fixtures") / "exchange.json"


def parse_time(text):
    instant = datetime.fromisoformat(text)
    if instant.utcoffset() is None:
        raise ValueError("时间须包含时区偏移")
    return instant


def handler_for(receipts, unavailable, journal, drop_reply, backend=None, state_path=None):
    if journal is not None:
        with sqlite3.connect(journal) as db:
            db.execute("CREATE TABLE IF NOT EXISTS ingress (id INTEGER PRIMARY KEY, requested TEXT NOT NULL)")

    core = backend or Backend(DATA_PATH)
    BaseBackendHandler = create_handler(core, state_path)

    class ReceiptHandler(BaseBackendHandler):
        def do_GET(self):
            target = urlsplit(self.path)
            if target.path == "/health":
                self.reply(200, {"status": "ok"})
                return
            if target.path == "/v1/receipts":
                times = parse_qs(target.query).get("at", [])
                try:
                    until = parse_time(times[0]) if len(times) == 1 else None
                    if until is None:
                        raise ValueError
                except ValueError:
                    self.reply(400, {"message": "请提供一个带时区的 at 参数"})
                    return
                if unavailable:
                    self.reply(503, {"message": "对接方暂时无法查阅回执"})
                    return
                visible = [row for row in receipts if parse_time(row["arrived"]) <= until]
                self.reply(200, {"receipts": visible})
                return
            super().do_GET()

        def do_POST(self):
            if self.path == "/v1/dispatches":
                if journal is None:
                    self.reply(404, {"message": "路径不存在"})
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 < length <= 65536:
                        raise ValueError
                    payload = json.loads(self.rfile.read(length))
                    if not isinstance(payload, dict):
                        raise ValueError
                except (ValueError, UnicodeError):
                    self.reply(400, {"message": "请求须为 JSON 对象"})
                    return
                with sqlite3.connect(journal) as db:
                    db.execute("INSERT INTO ingress (requested) VALUES (?)",
                               (json.dumps(payload, ensure_ascii=False),))
                if drop_reply:
                    self.close_connection = True
                    self.connection.shutdown(socket.SHUT_RDWR)
                    return
                self.reply(202, {"received": True})
                return
            super().do_POST()

        def log_message(self, format, *args):
            pass

    return ReceiptHandler


def main():
    parser = argparse.ArgumentParser(description="本机对接方回执回放与夹具后端")
    parser.add_argument("--port", type=int, default=8087, help="回环地址端口，0 表示自动分配")
    parser.add_argument("--unavailable", action="store_true", help="模拟回执查询暂时不能使用")
    parser.add_argument("--data", type=Path, default=DATA_PATH, help="只读取的交换资料")
    parser.add_argument("--journal", type=Path, help="启用请求接收并记录原文")
    parser.add_argument("--drop-reply", action="store_true", help="保存请求后断开连接")
    parser.add_argument("--state", type=Path, default=None, help="后端写入后保存到该 JSON")
    args = parser.parse_args()
    if args.drop_reply and args.journal is None:
        parser.error("--drop-reply 需要 --journal")

    data_path = args.state if args.state and args.state.exists() else args.data
    backend = Backend(data_path)
    receipts = json.loads(args.data.read_text(encoding="utf-8"))["receipts"]
    handler = handler_for(receipts, args.unavailable, args.journal, args.drop_reply,
                          backend, args.state)
    with ThreadingHTTPServer(("127.0.0.1", args.port), handler) as server:
        print(f"http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            if args.state is not None:
                backend.save(args.state)


if __name__ == "__main__":
    main()
