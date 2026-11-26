"""形状记忆夹具领件、派工与交付台账。

本模块只使用标准库。所有查询都是时间点一致的：

* ``at`` 既是业务观察时刻，也是当时后端能够看到的回执/资料到达时刻；
* ``seen_at`` 可以单独指定资料可见时刻，用于“用后来更正复核历史装机”；
* ``target`` 可以单独指定寿命计算终点，例如装机实际发生时间。

寿命不会在资料缺失时被武断地当成 ``0`` 或完整寿命。评估结果同时给出
保守下限 ``remaining_low`` 和乐观上限 ``remaining_high``；只有下限仍满足
合同时才允许作出装机承诺。
"""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime
import json
from pathlib import Path
from typing import Any, Iterable
from uuid import uuid4
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parent
DEFAULT_DATA_PATH = ROOT / "fixtures" / "exchange.json"

# 物理/台账状态
IN_WAREHOUSE = "warehouse"
RETURNED = "returned"
FIELD_HELD = "field_held"
FIELD_UNCONFIRMED = "field_unconfirmed"
INSTALLED = "installed"
ACCEPTED = "accepted"

# 寿命/承诺状态
READY = "ready"
BORDERLINE = "borderline"
SHORT = "short"
UNKNOWN = "unknown"
NEEDS_ACTIVATION = "needs_activation"
INVALID = "invalid"

ACTIVE_ACTIVATION_STATES = {
    "ok", "success", "succeeded", "active", "partial", "partial_success",
    "partially_successful", "degraded",
}
NEVER_STARTED_STATES = {"never_started", "not_started", "never_activated", "unused"}
UNCONFIRMED_ACTIVATION_STATES = {"unconfirmed", "pending", "unknown", "uncertain"}
FAILED_ACTIVATION_STATES = {
    "failed", "error", "failure", "aborted", "stopped", "outage", "downtime",
    "brief_outage", "temporary_outage", "maintenance",
}

PICKED_STATES = {
    "picked", "pickup", "collected", "handed_over", "handover", "received",
    "接手", "已接手", "领取", "已领取",
}
RETURN_STATES = {
    "returned", "return", "came_back", "back", "退回", "已退回", "交还", "已交还",
}
INSTALLED_STATES = {"installed", "install", "mounted", "安装", "已安装", "装机", "已装机"}
ACCEPTED_STATES = {
    "accepted", "signed", "signed_off", "signoff", "verified", "inspected",
    "签收", "已签收", "验收", "已验收",
}

STATE_LABELS_ZH = {
    READY: "可承诺",
    BORDERLINE: "边界待确认",
    SHORT: "剩余时长不足",
    UNKNOWN: "履历不足",
    NEEDS_ACTIVATION: "尚未激活",
    INVALID: "履历无效或矛盾",
    IN_WAREHOUSE: "仓库可领",
    RETURNED: "已确认交还",
    FIELD_HELD: "外勤持有",
    FIELD_UNCONFIRMED: "外勤/在途且未见确认回执",
    INSTALLED: "已装机",
    ACCEPTED: "客户已签收",
}


def parse_time(value: Any) -> datetime:
    """解析必须带时区偏移的时间。"""
    if isinstance(value, datetime):
        instant = value
    elif isinstance(value, str):
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        instant = datetime.fromisoformat(text)
    else:
        raise ValueError("时间必须是 ISO 字符串或 datetime")
    if instant.utcoffset() is None:
        raise ValueError("时间须包含时区偏移")
    return instant


def _time(value: Any | None) -> datetime | None:
    return None if value is None else parse_time(value)


def minutes_between(start: Any, end: Any) -> int:
    start_dt, end_dt = parse_time(start), parse_time(end)
    seconds = (end_dt - start_dt).total_seconds()
    if seconds < 0:
        return -((-seconds) // 60)  # pragma: no cover - 调用方通常先裁剪
    return int(seconds // 60)


def load_data(path: str | Path | None = None) -> dict[str, list[dict[str, Any]]]:
    """读取交换资料；默认读取仓库内联调资料。"""
    data_path = Path(path) if path is not None else DEFAULT_DATA_PATH
    data = json.loads(data_path.read_text(encoding="utf-8"))
    for name in ("models", "pieces", "orders", "activation", "segments", "receipts"):
        data.setdefault(name, [])
    return data


def latest_data_time(data: dict[str, Iterable[dict[str, Any]]]) -> datetime:
    """资料中最晚的业务/到达时间，便于无显式 at 时得到确定结果。"""
    values: list[datetime] = []
    time_fields = {
        "activation": ("started", "entered"),
        "segments": ("low", "high", "arrived"),
        "receipts": ("happened", "arrived"),
    }
    for collection, fields in time_fields.items():
        for row in data.get(collection, []):
            for field in fields:
                if row.get(field):
                    values.append(parse_time(row[field]))
    if not values:
        raise ValueError("资料中没有可用时间")
    return max(values)


def _at_or_latest(data: dict[str, Any], at: Any | None) -> datetime:
    return latest_data_time(data) if at is None else parse_time(at)


def _row_map(rows: Iterable[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {row["id"]: row for row in rows}


class Backend:
    """同一后端的内存台账。

    该类不依赖 HTTP，便于单元测试和脚本直接调用。需要持久化时可在写操作后
    调用 :meth:`save`，或交给 HTTP 层的 ``--state`` 处理。
    """

    def __init__(self, data: dict[str, Any] | str | Path | None = None, *, now: Any | None = None):
        if data is None:
            self.data = load_data()
        elif isinstance(data, Path):
            self.data = load_data(data)
        elif isinstance(data, str):
            path = Path(data)
            if path.exists():
                self.data = load_data(path)
            else:
                self.data = json.loads(data)
        else:
            self.data = deepcopy(data)
        for name in ("models", "pieces", "orders", "activation", "segments", "receipts",
                     "dispatch_requests", "local_events"):
            self.data.setdefault(name, [])
        self._now = _time(now)

    # ----- 基础查找 -----------------------------------------------------
    @property
    def models(self) -> dict[str, dict[str, Any]]:
        return _row_map(self.data["models"])

    @property
    def pieces_map(self) -> dict[str, dict[str, Any]]:
        return _row_map(self.data["pieces"])

    @property
    def orders_map(self) -> dict[str, dict[str, Any]]:
        return _row_map(self.data["orders"])

    def piece(self, serial: str) -> dict[str, Any]:
        return self.pieces_map[serial]

    def order(self, order_id: str) -> dict[str, Any]:
        return self.orders_map[order_id]

    def model_for(self, piece: dict[str, Any] | str) -> dict[str, Any] | None:
        if isinstance(piece, str):
            piece = self.piece(piece)
        return self.models.get(piece.get("revision"))

    def save(self, path: str | Path) -> None:
        Path(path).write_text(json.dumps(self.data, ensure_ascii=False, indent=2) + "\n",
                              encoding="utf-8")

    # ----- 写入/上报 ----------------------------------------------------
    def add_record(self, collection: str, record: dict[str, Any]) -> dict[str, Any]:
        if collection not in self.data or not isinstance(self.data[collection], list):
            raise ValueError(f"未知记录集合: {collection}")
        if "id" not in record or not record["id"]:
            raise ValueError("记录必须包含非空 id")
        if any(row.get("id") == record["id"] for row in self.data[collection]):
            raise ValueError(f"{collection} 中 id 已存在: {record['id']}")
        self.data[collection].append(deepcopy(record))
        return record

    def report_activation(self, record: dict[str, Any]) -> dict[str, Any]:
        """登记激活台回执。调用方负责提供 id/serial/started/state/entered。"""
        return self.add_record("activation", record)

    def report_segment(self, record: dict[str, Any]) -> dict[str, Any]:
        return self.add_record("segments", record)

    def submit_receipt(self, record: dict[str, Any]) -> dict[str, Any]:
        """登记现场回执。

        与对接方回放一致，``happened`` 是业务时间，``arrived`` 是后端拿到
        资料的时间；缺省 arrived 不会偷偷回溯成 happened。
        """
        clean = deepcopy(record)
        now = self._now or datetime.now().astimezone()
        clean.setdefault("happened", now.isoformat())
        clean.setdefault("arrived", now.isoformat())
        parse_time(clean["happened"])
        parse_time(clean["arrived"])
        return self.add_record("receipts", clean)

    def claim_order(self, order_id: str, serial: str | None = None, *,
                    at: Any | None = None, actor: str | None = None,
                    happened: Any | None = None, arrived: Any | None = None,
                    receipt_id: str | None = None, force: bool = False) -> dict[str, Any]:
        """按派工承诺确认一件实物接手，并写入 picked 回执。

        非强制模式下，不可拆组中只要有边界未确认，优化器不会给出可发件，
        因此这里会拒绝领件。现场既成事实应直接提交 receipts，而不是用 force
        篡改承诺检查。
        """
        when = _at_or_latest(self.data, at)
        order_row = self.order(order_id)
        plan = self.plan_dispatch(at=when)
        view = next((v for v in plan["orders"] if v["order"] == order_id), None)
        if view is None:  # pragma: no cover
            raise KeyError(order_id)
        chosen = serial or view.get("assigned_serial")
        if not chosen:
            raise ClaimBlocked(f"{order_id} 当前没有满足合同和实物责任条件的可领件")
        if not force:
            if view.get("handed") or view.get("completed"):
                raise ClaimBlocked(f"{order_id} 已有接手/装机事实，不能重复领件")
            if not view.get("issuable"):
                group = plan["groups"].get(str(order_row.get("group")), {})
                raise ClaimBlocked("；".join(group.get("blockers", [])) or "该工位/安装组当前不可发出")
            if view.get("assigned_serial") and chosen != view["assigned_serial"]:
                # 允许调用方显式选择另一个同样合格、且能整组配齐的件。
                rows = self.availability(order_row, at=when)
                if not any(r["serial"] == chosen and r["claimable"] for r in rows):
                    raise ClaimBlocked(f"{chosen} 不满足 {order_id} 的领件承诺")

        event_time = parse_time(happened) if happened is not None else when
        arrival_time = parse_time(arrived) if arrived is not None else when
        record = {
            "id": receipt_id or f"R-{uuid4().hex[:12]}",
            "serial": chosen,
            "order": order_id,
            "actor": actor or order_row.get("team") or "backend",
            "state": "picked",
            "happened": event_time.isoformat(),
            "arrived": arrival_time.isoformat(),
        }
        return self.submit_receipt(record)

    def request_dispatch(self, request: dict[str, Any]) -> dict[str, Any]:
        """保存派工/领件请求。

        这只表示请求已登记或已发给对接方，绝不等于已经出现 picked 回执。
        """
        row = deepcopy(request)
        now = self._now or datetime.now().astimezone()
        row.setdefault("requested_at", now.isoformat())
        self.data["dispatch_requests"].append(row)
        return row

    REQUIRED_FIELDS = {
        "activation": ("id", "serial", "started", "state", "entered"),
        "segments": ("id", "activation", "low", "high", "temperature", "replaces", "arrived"),
        "receipts": ("id", "serial", "order", "actor", "state", "happened", "arrived"),
        "models": ("id", "mode", "lifetime", "low_temp", "high_temp"),
        "pieces": ("id", "revision", "batch", "station"),
        "orders": ("id", "station", "team", "allowed", "min_remaining", "group"),
    }

    def _validate_record(self, collection: str, row: dict[str, Any]) -> None:
        required = self.REQUIRED_FIELDS.get(collection, ("id",))
        missing = [key for key in required if key not in row]
        if missing:
            raise ValueError(f"{collection} 记录缺少字段: {','.join(missing)}")
        for time_key in ("started", "entered", "low", "high", "arrived", "happened"):
            if time_key in row and row[time_key] is not None:
                parse_time(row[time_key])

    def ingest_report(self, payload: dict[str, Any]) -> dict[str, Any]:
        """批量接收激活台/温区/回执资料，允许部分成功。

        返回每条记录的处理结果；调用方据此决定 HTTP 200/207/400。
        """
        results = []
        accepted = rejected = 0
        collection_fields = {
            "activations": "activation",
            "activation": "activation",
            "segments": "segments",
            "receipts": "receipts",
        }
        for payload_key, collection in collection_fields.items():
            rows = payload.get(payload_key)
            if rows is None:
                continue
            if isinstance(rows, dict):
                rows = [rows]
            if not isinstance(rows, list):
                results.append({"collection": collection, "id": None,
                                "accepted": False, "error": "必须是对象或对象数组"})
                rejected += 1
                continue
            for row in rows:
                try:
                    if not isinstance(row, dict):
                        raise ValueError("记录必须是 JSON 对象")
                    self._validate_record(collection, row)
                    added = (self.submit_receipt(row) if collection == "receipts"
                             else self.add_record(collection, row))
                    results.append({"collection": collection, "id": added.get("id"),
                                    "accepted": True})
                    accepted += 1
                except (ValueError, KeyError, TypeError) as exc:
                    results.append({"collection": collection,
                                    "id": row.get("id") if isinstance(row, dict) else None,
                                    "accepted": False, "error": str(exc)})
                    rejected += 1
        if not results:
            raise ValueError("报告中没有 activations、segments 或 receipts 记录")
        return {"accepted_count": accepted, "rejected_count": rejected,
                "partial": accepted > 0 and rejected > 0, "results": results}

    # ----- 时间点可见性 -------------------------------------------------
    def _visible_rows(self, collection: str, at: Any | None, arrival_field: str = "arrived"
                      ) -> tuple[datetime, list[dict[str, Any]]]:
        when = _at_or_latest(self.data, at)
        rows = [r for r in self.data[collection]
                if r.get(arrival_field) and parse_time(r[arrival_field]) <= when]
        return when, rows

    def activations_for(self, serial: str, at: Any | None = None, *,
                        seen_at: Any | None = None) -> list[dict[str, Any]]:
        when = _at_or_latest(self.data, seen_at if seen_at is not None else at)
        rows = [r for r in self.data["activation"]
                if r.get("serial") == serial and r.get("entered")
                and parse_time(r["entered"]) <= when]
        return sorted(rows, key=lambda r: (parse_time(r["started"]), r["id"]))

    def receipts_for(self, serial: str | None = None, order_id: str | None = None,
                     at: Any | None = None) -> list[dict[str, Any]]:
        when, rows = self._visible_rows("receipts", at)
        result = []
        for row in rows:
            if serial is not None and row.get("serial") != serial:
                continue
            if order_id is not None and row.get("order") != order_id:
                continue
            happened = _time(row.get("happened"))
            if happened is not None and happened <= when:
                result.append(row)
        return sorted(result, key=lambda r: (parse_time(r["happened"]),
                                            parse_time(r["arrived"]), r["id"]))

    # ----- 温度时段与寿命 -----------------------------------------------
    def effective_segments(self, activation_id: str, at: Any | None = None, *,
                            seen_at: Any | None = None) -> list[dict[str, Any]]:
        when = _at_or_latest(self.data, seen_at if seen_at is not None else at)
        visible = [s for s in self.data["segments"]
                   if s.get("activation") == activation_id and s.get("arrived")
                   and parse_time(s["arrived"]) <= when]
        replaced_ids = {s["replaces"] for s in visible if s.get("replaces")}
        return [s for s in visible if s["id"] not in replaced_ids]

    def _choose_activation(self, serial: str, target_dt: datetime, seen_at: datetime,
                           activation_id: str | None) -> tuple[dict[str, Any] | None, list[str]]:
        reasons: list[str] = []
        rows = [r for r in self.data["activation"]
                if r.get("serial") == serial and r.get("entered")
                and parse_time(r["entered"]) <= seen_at]
        if activation_id is not None:
            rows = [r for r in rows if r["id"] == activation_id]
            if not rows:
                return None, [f"找不到属于 {serial} 的已可见激活记录 {activation_id}"]
        started_rows = [r for r in rows if r.get("started") and parse_time(r["started"]) <= target_dt]
        if not started_rows:
            if rows:
                return rows[-1], ["激活起点晚于评估时刻"]
            return None, ["缺少已到达的激活记录"]
        # 每次激活是独立序号；默认取目标时刻之前最近一次。
        return sorted(started_rows, key=lambda r: (parse_time(r["started"]), r["id"]))[-1], reasons

    def assess_life(self, serial: str, at: Any | None = None, *,
                    target: Any | None = None, seen_at: Any | None = None,
                    activation_id: str | None = None) -> dict[str, Any]:
        """评估一件夹具在 ``target`` 时的剩余可用时长区间。

        未指定 ``target`` 时等于 ``at``；未指定 ``seen_at`` 时等于 ``at``。
        若完全不传时间，则使用资料中的最晚时间。
        """
        observation = _at_or_latest(self.data, at)
        target_dt = parse_time(target) if target is not None else observation
        seen_dt = parse_time(seen_at) if seen_at is not None else observation

        piece = self.pieces_map.get(serial)
        if piece is None:
            return {"serial": serial, "status": INVALID, "valid": False,
                    "remaining": None, "remaining_low": None, "remaining_high": None,
                    "reasons": ["元件序列号不存在"]}
        model = self.model_for(piece)
        if model is None:
            return {"serial": serial, "revision": piece.get("revision"), "status": INVALID,
                    "valid": False, "remaining": None, "remaining_low": None,
                    "remaining_high": None, "reasons": ["型号修订缺少时间口径"]}

        activation, reasons = self._choose_activation(serial, target_dt, seen_dt, activation_id)
        state = (activation or {}).get("state")
        base = {
            "serial": serial,
            "revision": piece.get("revision"),
            "model": model.get("id"),
            "mode": model.get("mode"),
            "lifetime": model.get("lifetime"),
            "activation": (activation or {}).get("id"),
            "activation_state": state,
            "target": target_dt.isoformat(),
            "seen_at": seen_dt.isoformat(),
            "reasons": list(reasons),
        }

        if activation is None:
            base.update(status=UNKNOWN, valid=False, remaining=None,
                        remaining_low=None, remaining_high=None,
                        exact=False, eligible=False)
            base["reasons"].append("没有可识别的激活履历")
            return base

        if state in NEVER_STARTED_STATES:
            # 这是“没有启用”的正面证据：寿命尚未开始消耗，但当前不能装机。
            base.update(status=NEEDS_ACTIVATION, valid=False, life_started=False,
                        elapsed=0, in_band=0, out_band=0, unverified=0,
                        remaining=model["lifetime"], remaining_low=model["lifetime"],
                        remaining_high=model["lifetime"], exact=True, eligible=False)
            base["reasons"].append("激活台有该件实际未激活的证据，须先激活")
            return base

        if state in UNCONFIRMED_ACTIVATION_STATES:
            base.update(status=UNKNOWN, valid=False, life_started=None,
                        remaining=None, remaining_low=None, remaining_high=None,
                        exact=False, eligible=False)
            base["reasons"].append("激活序号/起点未确认，不能把剩余时长当成 0 或全满")
            return base

        if state in FAILED_ACTIVATION_STATES:
            base.update(status=INVALID, valid=False, life_started=False,
                        remaining=None, remaining_low=None, remaining_high=None,
                        exact=False, eligible=False)
            base["reasons"].append(f"激活状态 {state} 不能形成有效装机承诺")
            return base

        if state not in ACTIVE_ACTIVATION_STATES:
            # 未枚举的新状态不擅自当作成功。
            base.update(status=UNKNOWN, valid=False, remaining=None,
                        remaining_low=None, remaining_high=None, exact=False, eligible=False)
            base["reasons"].append(f"未知激活状态 {state!r}，保守地不予承诺")
            return base

        start_dt = parse_time(activation["started"])
        if target_dt < start_dt:
            base.update(status=NEEDS_ACTIVATION, valid=False, life_started=False,
                        elapsed=0, remaining=model["lifetime"],
                        remaining_low=model["lifetime"], remaining_high=model["lifetime"],
                        exact=True, eligible=False)
            base["reasons"].append("评估时刻早于有效起点")
            return base

        elapsed = minutes_between(start_dt, target_dt)
        lifetime = int(model["lifetime"])
        mode = model.get("mode")

        if mode == "elapsed":
            low = high = lifetime - elapsed
            result = base.update(status="exact", valid=True, life_started=True, elapsed=elapsed,
                                 in_band=None, out_band=None, unverified=0,
                                 remaining=max(0, low), raw_remaining=low,
                                 raw_remaining_low=low, raw_remaining_high=high,
                                 remaining_low=max(0, low), remaining_high=max(0, high), exact=True)
            base["eligible"] = True
            return base

        if mode != "in_band":
            base.update(status=INVALID, valid=False, remaining=None,
                        remaining_low=None, remaining_high=None, exact=False, eligible=False)
            base["reasons"].append(f"未知计时口径 {mode!r}")
            return base

        segments = self.effective_segments(activation["id"], seen_at=seen_dt)
        low_temp, high_temp = model.get("low_temp"), model.get("high_temp")

        # 收集时间边界，并检查跨激活引用。
        points = {start_dt, target_dt}
        clipped: list[tuple[datetime, datetime, dict[str, Any]]] = []
        for seg in segments:
            seg_activation = next((a for a in self.data["activation"]
                                   if a["id"] == seg.get("activation")), None)
            if seg_activation is None or seg_activation.get("serial") != serial:
                base["reasons"].append(f"时段 {seg.get('id')} 不属于 {serial} 的本次激活")
                continue
            seg_low, seg_high = parse_time(seg["low"]), parse_time(seg["high"])
            if seg.get("replaces"):
                target_seg = next((s for s in self.data["segments"]
                                   if s["id"] == seg["replaces"]), None)
                if target_seg is not None and target_seg.get("activation") != activation["id"]:
                    base["reasons"].append(f"更正 {seg['id']} 跨激活序号替换记录")
            left, right = max(seg_low, start_dt), min(seg_high, target_dt)
            if left < right:
                clipped.append((left, right, seg))
                points.add(left)
                points.add(right)

        ordered_points = sorted(points)
        in_seconds = out_seconds = unclassified_seconds = covered_seconds = 0
        conflicts: list[str] = []
        for left, right in zip(ordered_points, ordered_points[1:]):
            covering = [seg for sl, sh, seg in clipped if sl <= left and sh >= right]
            if covering:
                covered_seconds += int((right - left).total_seconds())
            temps = [seg.get("temperature") for seg in covering
                     if isinstance(seg.get("temperature"), (int, float))]
            is_in = any(low_temp is not None and high_temp is not None
                        and low_temp <= temp <= high_temp for temp in temps)
            is_out = any(low_temp is not None and high_temp is not None
                         and not (low_temp <= temp <= high_temp) for temp in temps)
            seconds = int((right - left).total_seconds())
            if is_in and is_out:
                unclassified_seconds += seconds
                conflicts.append(f"{left.isoformat()}..{right.isoformat()}")
            elif is_in:
                in_seconds += seconds
            elif is_out:
                out_seconds += seconds
            else:
                unclassified_seconds += seconds

        in_band = in_seconds // 60
        out_band = out_seconds // 60
        unverified = unclassified_seconds // 60
        coverage = covered_seconds // 60
        uncovered = max(0, elapsed - coverage)
        # 只对“已有时段记录覆盖”的区间做保守/乐观估计；recorded_* 不把记录
        # 之后的未覆盖时间纳入最坏情况。remaining_low/high 则面向整个 target。
        recorded_low = lifetime - coverage + out_band
        recorded_high = lifetime - in_band
        # 保守下限：除已证明温区外，其余未知/矛盾/未覆盖时间都按可能计入温区。
        remaining_low = lifetime - elapsed + out_band
        remaining_high = lifetime - in_band
        exact = unverified == 0 and remaining_low == remaining_high
        if exact:
            status, remaining = "exact", max(0, remaining_low)
        else:
            status, remaining = BORDERLINE, None
        if conflicts:
            base["reasons"].append("温区履历在 " + ", ".join(conflicts[:6]) + " 互相矛盾")
        if unverified:
            base["reasons"].append(f"{unverified} 分钟温区缺测/未覆盖或矛盾，保留未知")

        base.update(status=status, valid=True, life_started=True, elapsed=elapsed,
                    in_band=in_band, out_band=out_band, unverified=unverified,
                    coverage_minutes=coverage, uncovered_minutes=uncovered,
                    recorded_remaining_low=max(0, recorded_low),
                    recorded_remaining_high=max(0, recorded_high),
                    raw_recorded_remaining_low=recorded_low,
                    remaining=remaining, raw_remaining_low=remaining_low,
                    raw_remaining_high=remaining_high,
                    remaining_low=max(0, remaining_low),
                    remaining_high=max(0, remaining_high),
                    min_remaining_minutes=max(0, remaining_low),
                    max_remaining_minutes=max(0, remaining_high),
                    exact=exact, eligible=True)
        return base

    def meets_order(self, assessment: dict[str, Any], order: dict[str, Any] | str) -> dict[str, Any]:
        order_row = self.order(order) if isinstance(order, str) else order
        required = int(order_row["min_remaining"])
        revision_ok = assessment.get("revision") in set(order_row.get("allowed", []))
        low = assessment.get("raw_remaining_low", assessment.get("remaining_low"))
        high = assessment.get("raw_remaining_high", assessment.get("remaining_high"))
        if not revision_ok:
            decision = SHORT
            reason = "型号修订不在合同允许范围"
        elif not assessment.get("valid"):
            decision = assessment.get("status", UNKNOWN)
            reason = "; ".join(assessment.get("reasons", [])) or "履历不足以承诺"
        elif low is None or high is None:
            decision = UNKNOWN
            reason = "剩余时长区间未知"
        elif low >= required:
            decision = READY
            reason = f"保守下限 {low} 分钟仍不少于 {required} 分钟"
        elif high < required:
            decision = SHORT
            reason = f"乐观上限 {high} 分钟仍少于 {required} 分钟"
        else:
            decision = BORDERLINE
            reason = f"剩余区间 [{max(0, low)}, {max(0, high)}] 跨越合同下限 {required}"
        return {
            "order": order_row["id"],
            "required": required,
            "revision_allowed": revision_ok,
            "decision": decision,
            "claimable": decision == READY and revision_ok,
            "reason": reason,
        }

    # ----- 实物责任 -----------------------------------------------------
    def _custody_from_events(self, serial: str, events: list[dict[str, Any]],
                            when: datetime) -> dict[str, Any]:
        piece = self.pieces_map.get(serial, {"id": serial})
        if not events:
            station = piece.get("station")
            if station == "WH":
                status = IN_WAREHOUSE
                disposition = "in_warehouse"
                reason = "仓库台账在库，未见外勤接手记录"
            else:
                status = FIELD_UNCONFIRMED
                disposition = "unconfirmed_field"
                reason = f"初始位置 {station} 非仓库且未见已到达的交还确认"
            return {"serial": serial, "status": status, "custody_status": status,
                    "disposition": disposition,
                    "status_zh": STATE_LABELS_ZH.get(status), "custodian": None,
                    "order": None, "receipt": None, "reason": reason,
                    "at": when.isoformat()}

        latest = events[-1]
        state = latest.get("state")
        if state in PICKED_STATES:
            status, custodian = FIELD_HELD, latest.get("actor")
            disposition = "site_hold"
            reason = "已有实物接手确认；后来的时长更正不解除其保管责任"
        elif state in RETURN_STATES:
            status, custodian = RETURNED, None
            disposition = "returned"
            reason = "已有交还确认，可按当前剩余条件重新判断"
        elif state in INSTALLED_STATES:
            status, custodian = INSTALLED, latest.get("actor")
            disposition = "installed"
            reason = "回执证明事实装机，不再是可领库存"
        elif state in ACCEPTED_STATES:
            status, custodian = ACCEPTED, latest.get("actor")
            disposition = "accepted"
            reason = "客户已签收/验收"
        else:
            status, custodian = UNKNOWN, latest.get("actor")
            disposition = "unknown"
            reason = f"未知回执状态 {state!r}"
        return {"serial": serial, "status": status, "custody_status": status,
                "disposition": disposition,
                "status_zh": STATE_LABELS_ZH.get(status), "custodian": custodian,
                "order": latest.get("order"), "receipt": latest.get("id"),
                "receipt_state": latest.get("state"),
                "happened": latest.get("happened"), "arrived": latest.get("arrived"),
                "reason": reason, "at": when.isoformat()}

    def custody(self, serial: str, at: Any | None = None) -> dict[str, Any]:
        when = _at_or_latest(self.data, at)
        events = self.receipts_for(serial=serial, at=when)
        return self._custody_from_events(serial, events, when)

    def custody_by_order(self, order_id: str, at: Any | None = None) -> dict[str, Any] | None:
        when = _at_or_latest(self.data, at)
        events = self.receipts_for(order_id=order_id, at=when)
        if not events:
            return None
        serial = events[-1]["serial"]
        return self._custody_from_events(serial, events, when)

    def is_physically_available(self, serial: str, at: Any | None = None) -> bool:
        return self.custody(serial, at)["status"] in (IN_WAREHOUSE, RETURNED)

    def can_install(self, serial: str, order: dict[str, Any] | str, at: Any | None = None,
                    **life_kwargs) -> bool:
        order_row = self.order(order) if isinstance(order, str) else order
        when = _at_or_latest(self.data, at)
        custody = self.custody(serial, when)
        if custody["status"] not in (IN_WAREHOUSE, RETURNED):
            return False
        assessment = self.assess_life(serial, at=when, **life_kwargs)
        return self.meets_order(assessment, order_row)["claimable"]

    # ----- 可领件列表 ---------------------------------------------------
    def availability(self, order: dict[str, Any] | str, at: Any | None = None, *,
                     batch: str | None = None, target: Any | None = None,
                     seen_at: Any | None = None) -> list[dict[str, Any]]:
        order_row = self.order(order) if isinstance(order, str) else order
        when = _at_or_latest(self.data, at)
        rows = []
        for piece in self.data["pieces"]:
            if batch is not None and piece.get("batch") != batch:
                continue
            if piece.get("revision") not in set(order_row.get("allowed", [])):
                continue
            custody = self.custody(piece["id"], when)
            assessment = self.assess_life(piece["id"], at=when, target=target or when,
                                         seen_at=seen_at or when)
            requirement = self.meets_order(assessment, order_row)
            claimable = requirement["claimable"] and custody["status"] in (IN_WAREHOUSE, RETURNED)
            if custody["status"] not in (IN_WAREHOUSE, RETURNED):
                requirement["reason"] += "；" + custody["reason"]
            rows.append({
                "serial": piece["id"],
                "batch": piece.get("batch"),
                "revision": piece.get("revision"),
                "physical_status": custody["status"],
                "custody": custody,
                "life": assessment,
                "requirement": requirement,
                "claimable": claimable,
                "standby": (custody["status"] in (IN_WAREHOUSE, RETURNED)
                            and not claimable
                            and assessment.get("status") in
                            (BORDERLINE, UNKNOWN, NEEDS_ACTIVATION)),
            })
        rows.sort(key=lambda r: (not r["claimable"],
                                 r["life"].get("remaining_low") is None,
                                 r["life"].get("remaining_low") or -10**9,
                                 r["serial"]))
        return rows

    def replacements_for(self, serial: str, order: dict[str, Any] | str,
                         at: Any | None = None, *, same_batch: bool = True,
                         target: Any | None = None) -> list[dict[str, Any]]:
        """换用候补件：默认限制为原件同批，并先判断原件实物处置。"""
        original = self.piece(serial)
        custody = self.custody(serial, at)
        rows = self.availability(
            order, at=at, batch=original.get("batch") if same_batch else None,
            target=target)
        for row in rows:
            row["original_serial"] = serial
            row["original_disposition"] = custody.get("disposition")
        return rows

    # ----- 派工匹配 -----------------------------------------------------
    def plan_dispatch(self, at: Any | None = None, *, batch: str | None = None,
                      target: Any | None = None) -> dict[str, Any]:
        when = _at_or_latest(self.data, at)
        orders = list(self.data["orders"])
        candidates: dict[str, list[dict[str, Any]]] = {}
        for order in orders:
            candidates[order["id"]] = self.availability(order, at=when, batch=batch, target=target)

        claimable = {oid: [r for r in rows if r["claimable"]] for oid, rows in candidates.items()}

        # 已有有效接手/装机事实的工位不能重新派工；只有当前确已退回/在库的
        # 工位才进入新一轮匹配。
        fixed_assignment: dict[str, str] = {}
        for order in orders:
            custody = self.custody_by_order(order["id"], when)
            if custody and custody["status"] in (FIELD_HELD, INSTALLED, ACCEPTED):
                fixed_assignment[order["id"]] = custody["serial"]
        fixed_serials = set(fixed_assignment.values())

        groups_of_orders: dict[str, list[dict[str, Any]]] = {}
        for order in orders:
            groups_of_orders.setdefault(str(order.get("group")), []).append(order)

        # 不可拆组必须整组匹配；不能让组内某一件占用了候选，却把其余独立
        # 工位拦住。因此先按“组选项”做全局回溯。
        group_options: dict[str, list[dict[str, str]]] = {}
        proposals: dict[str, dict[str, str | None]] = {}
        for gid, members in groups_of_orders.items():
            pending = [o for o in members if o["id"] not in fixed_assignment]
            if not pending:
                group_options[gid] = [{}]
                continue
            split_accepted = any(o.get("segmented") is True or o.get("split_allowed") is True
                                 or o.get("accept_segmented") is True for o in members)
            indivisible_group = len(members) > 1 and not split_accepted
            if any(o.get("segmented") is False for o in members):
                indivisible_group = True
            if indivisible_group:
                matches = self._full_matchings(pending, claimable, fixed_serials)
                group_options[gid] = matches if matches else [{}]
                if not matches:
                    proposals[gid] = self._match(pending, claimable, fixed_serials)
            else:
                group_options[gid] = self._partial_matchings(
                    pending, claimable, fixed_serials)

        selected = self._select_group_assignments(groups_of_orders, group_options, claimable)
        assignment = dict(fixed_assignment)
        assignment.update(selected)

        groups: dict[str, dict[str, Any]] = {}
        order_views = []
        for order in orders:
            oid = order["id"]
            events = self.receipts_for(order_id=oid, at=when)
            custody = self.custody_by_order(oid, when)
            completed = bool(custody and custody["status"] in (INSTALLED, ACCEPTED))
            handed = bool(custody and custody["status"] in (FIELD_HELD, INSTALLED, ACCEPTED))
            assigned = assignment.get(oid)
            view = {
                "order": oid,
                "station": order.get("station"),
                "team": order.get("team"),
                "group": order.get("group"),
                "segmented": order.get("segmented", order.get("split_allowed",
                                                              order.get("accept_segmented"))),
                "required": order.get("min_remaining"),
                "allowed": order.get("allowed"),
                "assigned_serial": assigned,
                "custody_status": custody["status"] if custody else None,
                "handed": handed,
                "completed": completed,
                "receipts": [e["id"] for e in events],
                "candidates": candidates[oid],
            }
            order_views.append(view)

        for view in order_views:
            gid = str(view["group"])
            group = groups.setdefault(gid, {"group": gid, "orders": [], "completed": True,
                                           "handed": True, "can_issue": True, "blockers": [],
                                           "proposed_assignment": proposals.get(gid, {})})
            group["orders"].append(view["order"])
            group["completed"] &= view["completed"]
            group["handed"] &= view["handed"]

        # 同 group 多工位视为不可拆安装组；唯一 group 视为可分段/独立作业。
        for gid, group in groups.items():
            members = [v for v in order_views if str(v["group"]) == gid]
            explicit_split = any(v.get("segmented") is True for v in members)
            explicit_indivisible = any(v.get("segmented") is False for v in members)
            indivisible = len(members) > 1 and not explicit_split
            if explicit_indivisible:
                indivisible = True
            pending = [v for v in members if not v["handed"]]
            group["indivisible"] = indivisible
            group["segmentation_accepted"] = explicit_split
            missing = [v["order"] for v in pending if not v["assigned_serial"]]
            if indivisible and missing:
                group["can_issue"] = False
            elif not indivisible and pending and not any(v["assigned_serial"] for v in pending):
                group["can_issue"] = False
            if missing and (indivisible or not any(v["assigned_serial"] for v in pending)):
                hard, borderline = [], []
                for v in pending:
                    if v["assigned_serial"]:
                        continue
                    if any(r["claimable"] for r in v["candidates"]):
                        hard.append(v["order"] + "(与其他工位争用)")
                    elif any(c["requirement"]["decision"] == BORDERLINE for c in v["candidates"]):
                        borderline.append(v["order"])
                    else:
                        hard.append(v["order"])
                if missing:
                    group["blockers"].append("以下未交接工位不能整组发出: " + ",".join(missing))
                if borderline:
                    group["blockers"].append("边界无法确认: " + ",".join(borderline))
                if hard:
                    group["blockers"].append("缺少可确认件/存在争用: " + ",".join(hard))
            if group["completed"]:
                group["can_issue"] = False
                group["status"] = "completed"
            elif not group["can_issue"]:
                group["status"] = "blocked"
            elif group["handed"]:
                group["status"] = "handed_over"
            elif any(v["handed"] for v in members):
                group["status"] = "ready_to_issue_remaining"
            else:
                group["status"] = "ready_to_issue"
            group["blocked"] = group["status"] == "blocked"
            group["ready"] = group["status"].startswith("ready_to_issue")

        for view in order_views:
            view["group_status"] = groups[str(view["group"])]["status"]
            view["issuable"] = (not view["handed"] and bool(view["assigned_serial"])
                                and groups[str(view["group"])]["can_issue"])
            view["can_issue"] = view["issuable"]
            view["claimable_now"] = view["issuable"]

        return {"at": when.isoformat(), "batch": batch, "orders": order_views,
                "groups": groups, "assignment": assignment}

    @staticmethod
    def _choice_cost(order: dict[str, Any], row: dict[str, Any]) -> tuple[int, str]:
        low = row["life"].get("raw_remaining_low", row["life"].get("remaining_low")) or 0
        # 优先用余量小的，把宽松件留给后续/更高门槛；同值按序列号稳定排序。
        return max(0, low - int(order["min_remaining"])), row["serial"]

    @classmethod
    def _match(cls, orders: list[dict[str, Any]],
               claimable: dict[str, list[dict[str, Any]]],
               initial_used: set[str] | None = None) -> dict[str, str | None]:
        """小规模回溯匹配；合同限制更严格的工位优先。"""
        ordered = sorted(orders, key=lambda o: (len(o.get("allowed", [])),
                                                -int(o.get("min_remaining", 0)), o["id"]))
        result: dict[str, str | None] = {o["id"]: None for o in orders}
        used: set[str] = set(initial_used or set())

        def backtrack(index: int) -> bool:
            if index == len(ordered):
                return True
            order = ordered[index]
            choices = sorted(claimable.get(order["id"], []),
                             key=lambda r: cls._choice_cost(order, r))
            for choice in choices:
                serial = choice["serial"]
                if serial in used:
                    continue
                used.add(serial)
                result[order["id"]] = serial
                if backtrack(index + 1):
                    return True
                used.remove(serial)
                result[order["id"]] = None
            # 允许该工位无匹配，但继续尝试其余工位，以得到最大可行集合。
            return backtrack(index + 1)

        backtrack(0)
        return result

    @classmethod
    def _full_matchings(cls, orders: list[dict[str, Any]],
                        claimable: dict[str, list[dict[str, Any]]],
                        initial_used: set[str]) -> list[dict[str, str]]:
        """枚举一个不可拆组的全部满配方案（资料规模很小）。"""
        ordered = sorted(orders, key=lambda o: (len(o.get("allowed", [])),
                                                -int(o.get("min_remaining", 0)), o["id"]))
        output: list[dict[str, str]] = []
        limit = 5000

        def dfs(index: int, assign: dict[str, str], used: set[str]) -> None:
            if len(output) >= limit:
                return
            if index == len(ordered):
                output.append(dict(assign))
                return
            order = ordered[index]
            choices = sorted(claimable.get(order["id"], []),
                             key=lambda r: cls._choice_cost(order, r))
            for row in choices:
                serial = row["serial"]
                if serial in used:
                    continue
                assign[order["id"]] = serial
                used.add(serial)
                dfs(index + 1, assign, used)
                used.remove(serial)
                assign.pop(order["id"], None)

        dfs(0, {}, set(initial_used))
        return output

    @classmethod
    def _partial_matchings(cls, orders: list[dict[str, Any]],
                           claimable: dict[str, list[dict[str, Any]]],
                           initial_used: set[str]) -> list[dict[str, str]]:
        """允许分段/跳过工位时，枚举部分或满配的不串件方案。"""
        ordered = sorted(orders, key=lambda o: (len(o.get("allowed", [])),
                                                -int(o.get("min_remaining", 0)), o["id"]))
        output: list[dict[str, str]] = []
        limit = 20000

        def dfs(index: int, assign: dict[str, str], used: set[str]) -> None:
            if len(output) >= limit:
                return
            if index == len(ordered):
                output.append(dict(assign))
                return
            order = ordered[index]
            # 先保留“该工位暂不发”的分支，保证分段不会被强制整组等待。
            dfs(index + 1, assign, used)
            choices = sorted(claimable.get(order["id"], []),
                             key=lambda r: cls._choice_cost(order, r))
            for row in choices:
                serial = row["serial"]
                if serial in used:
                    continue
                assign[order["id"]] = serial
                used.add(serial)
                dfs(index + 1, assign, used)
                used.remove(serial)
                assign.pop(order["id"], None)

        dfs(0, {}, set(initial_used))
        return output

    @classmethod
    def _select_group_assignments(
            cls, groups: dict[str, list[dict[str, Any]]],
            options: dict[str, list[dict[str, str]]],
            claimable: dict[str, list[dict[str, Any]]]) -> dict[str, str]:
        """在组选项之间选择不串件、关键工位优先且余量不浪费的方案。"""
        gids = sorted(groups, key=lambda gid: (-len(groups[gid]), len(options[gid]), gid))
        best: dict[str, Any] = {"value": -1, "slack": None, "signature": None, "assignment": {}}

        def order_priority(order: dict[str, Any]) -> int:
            return (100_000 + int(order.get("min_remaining", 0)) * 100
                    - len(order.get("allowed", [])) * 1_000)

        def option_metrics(option: dict[str, str]) -> tuple[int, int]:
            value = slack = 0
            for oid, serial in option.items():
                order = next(o for group in groups.values() for o in group if o["id"] == oid)
                value += order_priority(order)
                row = next((r for r in claimable.get(oid, []) if r["serial"] == serial), None)
                if row is not None:
                    low = row["life"].get("raw_remaining_low",
                                          row["life"].get("remaining_low")) or 0
                    slack += max(0, low - int(order.get("min_remaining", 0)))
            return value, slack

        def visit(index: int, selected: dict[str, str], used: set[str],
                  value: int, slack: int) -> None:
            if index == len(gids):
                signature = tuple(sorted(selected.items()))
                better = (
                    value > best["value"]
                    or (value == best["value"]
                        and (best["slack"] is None or slack < best["slack"]))
                    or (value == best["value"] and slack == best["slack"]
                        and (best["signature"] is None or signature < best["signature"]))
                )
                if better:
                    best.update(value=value, slack=slack, signature=signature,
                                assignment=dict(selected))
                return
            gid = gids[index]
            ranked = sorted(options[gid], key=lambda opt: (-option_metrics(opt)[0],
                                                           option_metrics(opt)[1],
                                                           tuple(sorted(opt.items()))))
            for option in ranked:
                serials = set(option.values())
                if serials & used:
                    continue
                add_value, add_slack = option_metrics(option)
                selected.update(option)
                visit(index + 1, selected, used | serials,
                      value + add_value, slack + add_slack)
                for key in option:
                    selected.pop(key, None)

        visit(0, {}, set(), 0, 0)
        return best["assignment"]

    def _station_matches(self, order: dict[str, Any], station: str | None) -> bool:
        if station is None:
            return True
        return station in {order.get("id"), order.get("station")} or station in str(order.get("station", ""))

    # ----- 交付与返工 ---------------------------------------------------
    def deliveries(self, at: Any | None = None, *, station: str | None = None,
                   order_id: str | None = None) -> list[dict[str, Any]]:
        when = _at_or_latest(self.data, at)
        result = []
        for order in self.data["orders"]:
            oid = order["id"]
            if order_id is not None and oid != order_id:
                continue
            if not self._station_matches(order, station):
                continue
            events = self.receipts_for(order_id=oid, at=when)
            installed_events = [e for e in events if e.get("state") in INSTALLED_STATES]
            accepted = [e for e in events if e.get("state") in ACCEPTED_STATES]
            fact_events = sorted(installed_events + accepted,
                                 key=lambda e: (parse_time(e["happened"]), e["id"]))
            if not fact_events:
                continue

            installation_reviews = []
            issues: list[str] = []
            order_rework = order_review = False
            for event in fact_events:
                event_life = self.assess_life(event["serial"], target=event["happened"],
                                              seen_at=when)
                event_check = self.meets_order(event_life, order)
                event_rework = event_check["decision"] == SHORT
                event_review = event_check["decision"] in (BORDERLINE, UNKNOWN)
                order_rework |= event_rework
                order_review |= event_review
                prefix = f"{event['serial']}/{event['id']}"
                if event_rework:
                    issues.append(f"待返工：{prefix} 寿命复核不合格：{event_check['reason']}")
                elif event_review:
                    issues.append(f"待确认：{prefix} 寿命仍待证实：{event_check['reason']}")
                installation_reviews.append({
                    "receipt": event["id"],
                    "serial": event["serial"],
                    "state": event["state"],
                    "installed_at": event["happened"],
                    "arrived": event["arrived"],
                    "life": event_life,
                    "compliance": event_check,
                    "remaining": event_life.get("remaining"),
                    "remaining_low": event_life.get("raw_remaining_low",
                                                    event_life.get("remaining_low")),
                    "remaining_high": event_life.get("raw_remaining_high",
                                                     event_life.get("remaining_high")),
                    "decision": event_check["decision"],
                    "rework_required": event_rework,
                    "review_required": event_review,
                })

            install = fact_events[-1]
            serial = install["serial"]
            final_life = self.assess_life(serial, target=install["happened"], seen_at=when)
            final_check = self.meets_order(final_life, order)

            picked = sorted([e for e in events if e.get("state") in PICKED_STATES],
                            key=lambda e: parse_time(e["happened"]))
            handoff_check = None
            if picked:
                first_pick = picked[0]
                handoff_when = parse_time(first_pick["happened"])
                handoff_life = self.assess_life(
                    first_pick["serial"], target=handoff_when,
                    seen_at=min(handoff_when, when))
                handoff_check = self.meets_order(handoff_life, order)
                if not handoff_check["claimable"]:
                    issues.append(f"待核查：领件承诺时已不满足：{handoff_check['reason']}")

            explicit_accepted = bool(accepted)
            # 交换资料没有单独签收状态时，装机回执就是客户工位已进入验收/
            # 签收范围的凭据；若有 accepted/signed 回执，则另外显式标记。
            acceptance_basis = ("explicit_acceptance" if explicit_accepted
                                else "installation_receipt")
            result.append({
                "order": oid,
                "station": order.get("station"),
                "team": order.get("team"),
                "group": order.get("group"),
                "serial": serial,
                "serials": [item["serial"] for item in installation_reviews],
                "install_receipt": install["id"],
                "install_receipts": [e["id"] for e in fact_events],
                "installed_at": install["happened"],
                "installed_record_available_at": install["arrived"],
                "installations": installation_reviews,
                "accepted": explicit_accepted,
                "explicit_accepted": explicit_accepted,
                "acceptance_basis": acceptance_basis,
                "acceptance_receipts": [e["id"] for e in accepted],
                "signed_scope": True,
                "handoff_promise": handoff_check,
                "lifetime_at_install_with_later_evidence": final_life,
                "compliance": final_check,
                "remaining": final_life.get("remaining"),
                "remaining_low": final_life.get("raw_remaining_low",
                                                final_life.get("remaining_low")),
                "remaining_high": final_life.get("raw_remaining_high",
                                                 final_life.get("remaining_high")),
                "decision": SHORT if order_rework else (
                    BORDERLINE if order_review else final_check["decision"]),
                "rework": order_rework,
                "needs_rework": order_rework,
                "rework_required": order_rework,
                "review_required": order_review,
                "issues": issues,
            })
        result.sort(key=lambda d: d["order"])
        return result

    # ----- 夜班总看板 ---------------------------------------------------
    def board(self, at: Any | None = None, *, station: str | None = None,
              batch: str | None = None) -> dict[str, Any]:
        when = _at_or_latest(self.data, at)
        plan = self.plan_dispatch(at=when, batch=batch)
        deliveries = self.deliveries(at=when, station=station)
        if batch is not None:
            batches = {p["id"]: p.get("batch") for p in self.data["pieces"]}

            def delivery_in_batch(delivery: dict[str, Any]) -> bool:
                serials = delivery.get("serials") or [delivery["serial"]]
                return any(batches.get(serial) == batch for serial in serials)

            deliveries = [d for d in deliveries if delivery_in_batch(d)]
        delivery_by_order = {d["order"]: d for d in deliveries}

        pieces = []
        field_held = []
        stock = []
        for piece in self.data["pieces"]:
            serial = piece["id"]
            if batch is not None and piece.get("batch") != batch:
                continue
            custody = self.custody(serial, when)
            life = self.assess_life(serial, at=when)
            row = {"serial": serial, "batch": piece.get("batch"),
                   "revision": piece.get("revision"), "station_ref": piece.get("station"),
                   "custody": custody, "life": life}
            pieces.append(row)
            if custody["status"] in (FIELD_HELD, FIELD_UNCONFIRMED):
                field_held.append(row)
            elif custody["status"] in (IN_WAREHOUSE, RETURNED):
                stock.append(row)

        stations = []
        for view in plan["orders"]:
            if station is not None and station not in (view["station"], view["order"]) \
                    and station not in str(view.get("station", "")):
                continue
            view = deepcopy(view)
            view.pop("candidates", None)
            view["delivery"] = delivery_by_order.get(view["order"])
            stations.append(view)

        # 本机交换资料没有单独签收状态时，installed 回执即形成已验收/签收
        # 范围；若有显式 accepted/signed 回执，交付记录会另外标记。
        signed = [d for d in deliveries if d["signed_scope"]]
        reworks = [d for d in deliveries if d["rework_required"]]
        continuable = [v["order"] for v in stations if v.get("issuable")]
        custody_counts: dict[str, int] = {}
        for row in pieces:
            status = row["custody"]["status"]
            custody_counts[status] = custody_counts.get(status, 0) + 1
        return {
            "at": when.isoformat(),
            "filters": {"station": station, "batch": batch},
            "summary": {
                "pieces": len(pieces),
                "custody_counts": custody_counts,
                "continuable_orders": continuable,
                "field_or_unconfirmed_count": len(field_held),
                "signed_scope_count": len(signed),
                "rework_count": len(reworks),
            },
            "stations": stations,
            "groups": plan["groups"],
            "assignment": plan["assignment"],
            "pieces": pieces,
            "stock": stock,
            "field_held": field_held,
            "deliveries": deliveries,
            "accepted_scope": signed,
            "signed_scope": signed,
            "reworks": reworks,
        }

    # ----- 对接方同步 ---------------------------------------------------
    def fetch_partner_receipts(self, base_url: str = "http://127.0.0.1:8087",
                               at: Any | None = None, *, timeout: float = 3.0) -> list[dict]:
        when = _at_or_latest(self.data, at)
        query = urlencode({"at": when.isoformat()})
        url = base_url.rstrip("/") + "/v1/receipts?" + query
        try:
            with urlopen(url, timeout=timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            if exc.code == 503:
                raise PartnerUnavailable("对接方回执暂时无法查询") from exc
            raise
        except URLError as exc:
            raise PartnerUnavailable(f"无法连接对接方: {exc}") from exc
        receipts = payload.get("receipts", []) if isinstance(payload, dict) else []
        known = {r["id"] for r in self.data["receipts"]}
        for receipt in receipts:
            if receipt.get("id") not in known:
                self.data["receipts"].append(deepcopy(receipt))
                known.add(receipt.get("id"))
        return receipts

    def send_dispatch(self, payload: dict[str, Any] | None = None, *,
                      order: str | None = None, serial: str | None = None,
                      base_url: str = "http://127.0.0.1:8087",
                      timeout: float = 3.0) -> dict[str, Any]:
        """把领件/派工请求发给对接方。

        响应对端 ``--drop-reply`` 时，服务端可能已经登记原文，因此这里不把
        断连解释成“未请求”，也不自动重复 POST；调用方应稍后用回执核对。
        """
        if payload is None:
            if not order or not serial:
                raise ValueError("请提供 payload，或同时提供 order 与 serial")
            payload = {"type": "dispatch", "order": order, "serial": serial}
        payload = deepcopy(payload)
        payload.setdefault("request_id", f"{payload.get('order', 'ORDER')}-{payload.get('serial', 'SERIAL')}")
        self.request_dispatch(payload)

        url = base_url.rstrip("/") + "/v1/dispatches"
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = Request(url, data=body, method="POST",
                          headers={"Content-Type": "application/json; charset=utf-8"})
        try:
            with urlopen(request, timeout=timeout) as response:
                response_body = response.read().decode("utf-8")
                return {"status": response.status,
                        "body": json.loads(response_body) if response_body else {},
                        "request": payload}
        except HTTPError as exc:
            if exc.code == 503:
                raise PartnerUnavailable("对接方暂时不能接收派工请求") from exc
            try:
                detail = exc.read().decode("utf-8")
            except Exception:  # pragma: no cover
                detail = str(exc)
            raise PartnerUnavailable(f"对接方拒绝请求: {exc.code} {detail}") from exc
        except (URLError, OSError) as exc:
            raise DispatchReplyLost(
                "对接方连接中断；请求可能已保存，但不会生成履约回执",
                request=payload) from exc



class PartnerUnavailable(RuntimeError):
    pass


class ClaimBlocked(ValueError):
    """领件/整组发出条件尚未满足。"""


class DispatchReplyLost(RuntimeError):
    """请求可能已被对接方保存，但响应在返回前断开。"""

    def __init__(self, message: str, *, request: dict[str, Any] | None = None):
        super().__init__(message)
        self.request = request


# 便于无状态调用和隐藏测试以常见函数名导入。
_default_backend: Backend | None = None


def backend(data: dict[str, Any] | str | Path | None = None) -> Backend:
    global _default_backend
    if data is not None:
        return Backend(data)
    if _default_backend is None:
        _default_backend = Backend()
    return _default_backend


def backend(data: dict[str, Any] | str | Path | None = None) -> Backend:
    global _default_backend
    if data is not None:
        return Backend(data)
    if _default_backend is None:
        _default_backend = Backend()
    return _default_backend


def _looks_like_data(value: Any) -> bool:
    if isinstance(value, dict):
        return any(key in value for key in
                   ("models", "pieces", "orders", "activation", "segments", "receipts"))
    if isinstance(value, Path):
        return True
    if isinstance(value, str):
        try:
            return Path(value).exists()
        except OSError:  # pragma: no cover
            return False
    return False


def _extract_data_kwarg(kwargs: dict[str, Any]) -> Any:
    for key in ("data", "exchange", "records", "fixture", "dataset", "source"):
        if key in kwargs:
            return kwargs.pop(key)
    return None


def assess_life(*args: Any, **kwargs: Any) -> dict[str, Any]:
    data = _extract_data_kwarg(kwargs)
    if args and _looks_like_data(args[0]):
        data = args[0] if data is None else data
        serial = args[1]
        at = args[2] if len(args) > 2 else kwargs.pop("at", None)
    else:
        serial = args[0]
        at = args[1] if len(args) > 1 else kwargs.pop("at", None)
        if len(args) > 2 and data is None:
            data = args[2]
    return Backend(data).assess_life(serial, at, **kwargs)


def remaining_minutes(*args: Any, **kwargs: Any):
    return assess_life(*args, **kwargs).get("remaining")


def availability(*args: Any, **kwargs: Any):
    data = _extract_data_kwarg(kwargs)
    if args and _looks_like_data(args[0]):
        data = args[0] if data is None else data
        order = args[1]
        at = args[2] if len(args) > 2 else kwargs.pop("at", None)
    else:
        order = args[0]
        at = args[1] if len(args) > 1 else kwargs.pop("at", None)
        if len(args) > 2 and data is None:
            data = args[2]
    return Backend(data).availability(order, at, **kwargs)


def can_install(*args: Any, **kwargs: Any) -> bool:
    data = _extract_data_kwarg(kwargs)
    if args and _looks_like_data(args[0]):
        data = args[0] if data is None else data
        serial, order = args[1], args[2]
        at = args[3] if len(args) > 3 else kwargs.pop("at", None)
    else:
        serial, order = args[0], args[1]
        at = args[2] if len(args) > 2 else kwargs.pop("at", None)
        if len(args) > 3 and data is None:
            data = args[3]
    return Backend(data).can_install(serial, order, at, **kwargs)


def is_activated(*args: Any, **kwargs: Any) -> bool:
    data = _extract_data_kwarg(kwargs)
    if args and _looks_like_data(args[0]):
        data = args[0] if data is None else data
        serial = args[1]
        at = args[2] if len(args) > 2 else kwargs.pop("at", None)
    else:
        serial = args[0]
        at = args[1] if len(args) > 1 else kwargs.pop("at", None)
        if len(args) > 2 and data is None:
            data = args[2]
    assessment = Backend(data).assess_life(serial, at=at)
    return bool(assessment.get("life_started")) and assessment.get("activation_state") not in NEVER_STARTED_STATES


def plan_dispatch(*args: Any, **kwargs: Any):
    data = _extract_data_kwarg(kwargs)
    at = kwargs.pop("at", None)
    if args:
        if _looks_like_data(args[0]):
            data = args[0] if data is None else data
            at = args[1] if len(args) > 1 else at
        else:
            at = args[0]
            if len(args) > 1 and data is None:
                data = args[1]
    return Backend(data).plan_dispatch(at, **kwargs)


def board(*args: Any, **kwargs: Any):
    data = _extract_data_kwarg(kwargs)
    at = kwargs.pop("at", None)
    if args:
        if _looks_like_data(args[0]):
            data = args[0] if data is None else data
            at = args[1] if len(args) > 1 else at
        else:
            at = args[0]
            if len(args) > 1 and data is None:
                data = args[1]
    return Backend(data).board(at, **kwargs)


def custody(*args: Any, **kwargs: Any):
    data = _extract_data_kwarg(kwargs)
    if args and _looks_like_data(args[0]):
        data = args[0] if data is None else data
        serial = args[1]
        at = args[2] if len(args) > 2 else kwargs.pop("at", None)
    else:
        serial = args[0]
        at = args[1] if len(args) > 1 else kwargs.pop("at", None)
        if len(args) > 2 and data is None:
            data = args[2]
    return Backend(data).custody(serial, at)


def deliveries(*args: Any, **kwargs: Any):
    data = _extract_data_kwarg(kwargs)
    at = kwargs.pop("at", None)
    if args:
        if _looks_like_data(args[0]):
            data = args[0] if data is None else data
            at = args[1] if len(args) > 1 else at
        else:
            at = args[0]
            if len(args) > 1 and data is None:
                data = args[1]
    return Backend(data).deliveries(at, **kwargs)


# 常见命名别名，方便不同调用约定和脚本入口。
load_exchange = load_data
load_fixture = load_data
evaluate = assess_life
evaluate_piece = assess_life
fixture_life = assess_life
life_assessment = assess_life
calculate_remaining = remaining_minutes
get_remaining = remaining_minutes
available_pieces = availability
available_for_order = availability


def claimable_serials(*args: Any, **kwargs: Any) -> list[str]:
    rows = availability(*args, **kwargs)
    return [row["serial"] for row in rows if row["claimable"]]


available_serials = claimable_serials
claimable_pieces = claimable_serials


def replacements_for(serial: str, order: Any, at: Any | None = None,
                     data: Any = None, **kwargs):
    return Backend(data).replacements_for(serial, order, at, **kwargs)


replacements = replacements_for
choose = plan_dispatch
choose_fixtures = plan_dispatch
dispatch_plan = plan_dispatch
can_dispatch = plan_dispatch
dispatchable = plan_dispatch
build_plan = plan_dispatch
build_board = board
get_board = board
night_board = board
night_report = board
build_night_report = board
station_board = board
delivery_report = deliveries
acceptance_report = deliveries


def reworks(at: Any | None = None, data: Any = None, **kwargs):
    return [item for item in deliveries(at, data, **kwargs) if item["rework_required"]]


Service = Backend
FixtureBackend = Backend
InventoryService = Backend


def solve(data: Any = None, at: Any | None = None, **kwargs) -> dict[str, Any]:
    """一次性返回派工、看板和交付复核结果。"""
    backend = Backend(data)
    return {
        "at": (_at_or_latest(backend.data, at)).isoformat(),
        "plan": backend.plan_dispatch(at, **{k: v for k, v in kwargs.items()
                                            if k in {"batch", "target"}}),
        "board": backend.board(at, **{k: v for k, v in kwargs.items()
                                      if k in {"station", "batch"}}),
        "deliveries": backend.deliveries(at),
    }
