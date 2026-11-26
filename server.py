"""统一后端 HTTP 服务：激活台、安装队和值班员共用。

仅依赖标准库。启动::

    python3 server.py --port 8088

主要只读接口：

* ``GET /health``
* ``GET /v1/board?at=...&station=...&batch=...``
* ``GET /v1/availability?order=W1&at=...``
* ``GET /v1/plan?at=...&batch=P501``
* ``GET /v1/deliveries?station=...``

写入接口提交激活、温区时段和现场回执。写入只改变本后端台账；向对接方
``POST /v1/dispatches`` 仍只代表请求到达对手方，不会生成履约回执。
"""

from __future__ import annotations

import argparse
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from service import Backend, ClaimBlocked, DispatchReplyLost, PartnerUnavailable, parse_time


def _first(query: dict[str, list[str]], *names: str, default: str | None = None) -> str | None:
    for name in names:
        if name in query and query[name]:
            return query[name][0]
    return default


def create_handler(backend: Backend | None = None, state_path: Path | str | None = None):
    core = backend or Backend()
    persist_path = Path(state_path) if state_path is not None else None

    class BackendHandler(BaseHTTPRequestHandler):
        server_version = "FixtureBackend/1.0"

        def reply(self, status: int, payload: Any) -> None:
            data = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            if persist_path is not None and status < 500:
                core.save(persist_path)

        def _persist(self) -> None:
            if persist_path is not None:
                core.save(persist_path)

        def _query(self) -> tuple[str, dict[str, list[str]]]:
            target = urlsplit(self.path)
            return target.path.rstrip("/") or "/", parse_qs(target.query)

        def _time_args(self, query: dict[str, list[str]]) -> dict[str, Any]:
            at = _first(query, "at", "when", "time", "observed_at")
            target = _first(query, "target", "install_at", "target_at")
            seen_at = _first(query, "seen_at", "knowledge_at", "visible_at")
            if at is not None:
                parse_time(at)
            if target is not None:
                parse_time(target)
            if seen_at is not None:
                parse_time(seen_at)
            return {"at": at, "target": target, "seen_at": seen_at}

        def do_GET(self) -> None:  # noqa: N802
            try:
                path, query = self._query()
                times = self._time_args(query)
            except ValueError as exc:
                self.reply(400, {"message": str(exc)})
                return

            try:
                if path == "/health":
                    self.reply(200, {"status": "ok", "service": "fixture-backend"})
                    return

                if path in {"/", "/v1", "/api"}:
                    self.reply(200, {
                        "service": "fixture-backend",
                        "endpoints": [
                            "/health", "/v1/board", "/v1/pieces", "/v1/orders",
                            "/v1/availability", "/v1/plan", "/v1/dispatch",
                            "/v1/deliveries", "/v1/reworks", "/v1/custody",
                            "POST /v1/activations", "POST /v1/segments",
                            "POST /v1/receipts", "POST /v1/dispatch",
                            "POST /v1/sync-partner",
                        ],
                    })
                    return

                at = times["at"]
                station = _first(query, "station", "workstation", "workstation_id",
                                 "station_id", "zh_gong_wei")
                batch = _first(query, "batch", "batch_id")
                serial = _first(query, "serial", "serial_id", "piece")
                order_id = _first(query, "order", "order_id", "orderId", "work_order",
                                  "work_order_id")

                if path in {"/v1/board", "/api/board", "/board", "/v1/state",
                            "/v1/night-board", "/v1/duty-board"}:
                    self.reply(200, core.board(at=at, station=station, batch=batch))
                elif path in {"/v1/inventory", "/api/inventory", "/inventory"}:
                    board = core.board(at=at, batch=batch)
                    self.reply(200, {"pieces": board["pieces"], "stock": board["stock"],
                                     "field_held": board["field_held"]})
                elif path in {"/v1/pieces", "/api/pieces", "/pieces"}:
                    board = core.board(at=at, batch=batch)
                    rows = board["pieces"]
                    if serial:
                        rows = [r for r in rows if r["serial"] == serial]
                    self.reply(200, {"pieces": rows})
                elif path in {"/v1/orders", "/api/orders", "/orders"}:
                    self.reply(200, {"orders": core.data["orders"]})
                elif path in {"/v1/custody", "/api/custody"}:
                    if not serial:
                        self.reply(400, {"message": "请提供 serial"})
                        return
                    self.reply(200, core.custody(serial, at=at))
                elif path in {"/v1/availability", "/api/availability", "/availability"}:
                    if not order_id:
                        self.reply(400, {"message": "请提供 order/order_id"})
                        return
                    rows = core.availability(order_id, at=at, batch=batch,
                                             target=times["target"], seen_at=times["seen_at"])
                    self.reply(200, {"order": order_id, "availability": rows})
                elif path in {"/v1/replacements", "/api/replacements"}:
                    serial = _first(query, "serial", "original", "original_serial")
                    if not serial or not order_id:
                        self.reply(400, {"message": "请提供 serial 与 order"})
                        return
                    same_batch = _first(query, "same_batch", default="true") != "false"
                    rows = core.replacements_for(serial, order_id, at=at,
                                                 same_batch=same_batch,
                                                 target=times["target"])
                    self.reply(200, {"serial": serial, "order": order_id,
                                     "replacements": rows})
                elif path in {"/v1/plan", "/v1/dispatch", "/api/plan", "/plan", "/dispatch"}:
                    self.reply(200, core.plan_dispatch(at=at, batch=batch, target=times["target"]))
                elif path in {"/v1/deliveries", "/api/deliveries", "/deliveries"}:
                    rows = core.deliveries(at=at, station=station, order_id=order_id)
                    self.reply(200, {"deliveries": rows})
                elif path in {"/v1/reworks", "/api/reworks"}:
                    rows = [d for d in core.deliveries(at=at, station=station)
                            if d["rework_required"] or d["review_required"]]
                    self.reply(200, {"reworks": rows})
                else:
                    self.reply(404, {"message": "路径不存在", "path": path})
            except KeyError as exc:
                self.reply(404, {"message": f"找不到记录: {exc}"})
            except ValueError as exc:
                self.reply(400, {"message": str(exc)})
            except Exception as exc:  # 避免单个坏请求打断服务
                self.reply(500, {"message": "后端处理失败", "detail": str(exc)})

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 1_048_576:
                raise ValueError("请求长度无效")
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("请求正文必须是 JSON 对象")
            return payload

        def do_POST(self) -> None:  # noqa: N802
            try:
                path, _query = self._query()
                payload = self._read_json()
            except (ValueError, UnicodeError, json.JSONDecodeError) as exc:
                self.reply(400, {"message": f"请求须为 JSON 对象: {exc}"})
                return

            try:
                if path in {"/v1/activations", "/activations", "/v1/activate", "/activate"}:
                    row = core.report_activation(payload)
                    self.reply(201, {"accepted": True, "record": row})
                elif path in {"/v1/segments", "/segments", "/v1/segment"}:
                    row = core.report_segment(payload)
                    self.reply(201, {"accepted": True, "record": row})
                elif path in {"/v1/receipts", "/receipts"}:
                    row = core.submit_receipt(payload)
                    self.reply(201, {"accepted": True, "receipt": row})
                elif path in {"/v1/claims", "/v1/claim", "/claims", "/claim",
                              "/v1/pickup-claims", "/pickup-claims"}:
                    row = core.claim_order(
                        payload["order"], payload.get("serial"), at=payload.get("at"),
                        actor=payload.get("actor"), happened=payload.get("happened"),
                        arrived=payload.get("arrived"), receipt_id=payload.get("id"),
                        force=bool(payload.get("force", False)))
                    self.reply(201, {"accepted": True, "receipt": row})
                elif path in {"/v1/pickups", "/pickups"}:
                    payload.setdefault("state", "picked")
                    row = core.submit_receipt(payload)
                    self.reply(201, {"accepted": True, "receipt": row})
                elif path in {"/v1/installations", "/installations"}:
                    payload.setdefault("state", "installed")
                    row = core.submit_receipt(payload)
                    self.reply(201, {"accepted": True, "receipt": row})
                elif path in {"/v1/returns", "/returns"}:
                    payload.setdefault("state", "returned")
                    row = core.submit_receipt(payload)
                    self.reply(201, {"accepted": True, "receipt": row})
                elif path in {"/v1/acceptances", "/acceptances"}:
                    payload.setdefault("state", "accepted")
                    row = core.submit_receipt(payload)
                    self.reply(201, {"accepted": True, "receipt": row})
                elif path in {"/v1/reports", "/v1/activation-reports", "/v1/ingest",
                              "/reports", "/ingest"}:
                    result = core.ingest_report(payload)
                    status = 207 if result["partial"] else 201
                    self.reply(status, result)
                elif path in {"/v1/dispatch", "/v1/dispatch-requests", "/dispatch"}:
                    row = core.request_dispatch(payload)
                    self.reply(202, {"received": True, "request": row,
                                     "note": "登记请求不等于已产生 picked 履约回执"})
                elif path in {"/v1/send-dispatch", "/v1/partner-dispatch"}:
                    result = core.send_dispatch(
                        payload.get("payload"), order=payload.get("order"),
                        serial=payload.get("serial"),
                        base_url=payload.get("base_url", "http://127.0.0.1:8087"))
                    self.reply(202, result)
                elif path in {"/v1/sync-partner", "/sync-partner"}:
                    url = payload.get("base_url", "http://127.0.0.1:8087")
                    at = payload.get("at")
                    rows = core.fetch_partner_receipts(url, at)
                    self.reply(200, {"synced": len(rows), "receipts": rows})
                else:
                    self.reply(404, {"message": "路径不存在", "path": path})
            except ClaimBlocked as exc:
                self.reply(409, {"message": str(exc)})
            except DispatchReplyLost as exc:
                self.reply(202, {"received": True, "reply_lost": True,
                                 "message": str(exc), "request": exc.request})
            except PartnerUnavailable as exc:
                self.reply(503, {"message": str(exc)})
            except (ValueError, KeyError) as exc:
                self.reply(400, {"message": str(exc)})

        def log_message(self, format: str, *args: Any) -> None:
            pass

    return BackendHandler


def serve(data_path: Path | None = None, port: int = 8088, state: Path | None = None) -> None:
    backend = Backend(state if state and state.exists() else data_path)
    with ThreadingHTTPServer(("127.0.0.1", port),
                             create_handler(backend, state)) as httpd:
        print(f"http://127.0.0.1:{httpd.server_address[1]}", flush=True)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:  # pragma: no cover
            pass
        finally:
            if state is not None:
                backend.save(state)


def main() -> None:
    parser = argparse.ArgumentParser(description="夹具激活/派工/交付统一后端")
    parser.add_argument("--port", type=int, default=8088, help="回环端口，0 表示自动分配")
    parser.add_argument("--data", type=Path, default=None, help="交换资料 JSON")
    parser.add_argument("--state", type=Path, default=None, help="写操作后保存到该 JSON")
    args = parser.parse_args()
    serve(args.data, args.port, args.state)


if __name__ == "__main__":
    main()
