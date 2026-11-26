# 形状记忆夹具激活与现场交付

激活台、安装队和值班员共用的标准库后端。它按《夹具履历交换》的时间口径计算
剩余可用时长，处理到达时间与业务时间不一致、温度履历更正、缺测/矛盾、实物
保管责任、不可拆组派工以及装机后的返工复核。

## 运行检查

```bash
python3 -m unittest discover -s tests -v
```

只依赖 Python 3.11 标准库。

## 启动同一个后端

原有对接方回放服务已经包含全部业务后端接口，默认端口 `8087`：

```bash
python3 partner.py
# http://127.0.0.1:8087
```

也可以单独启动不包含对接方回放路由的业务后端（默认 `8088`）：

```bash
python3 server.py --port 8088
```

常用查询：

```bash
# 夜班总看板（文本）
python3 cli.py board --at '2027-01-18T12:00:00+08:00'

# 按批次/工位过滤，输出 JSON
python3 cli.py board --batch P501 --format json
python3 cli.py board --station 东线右 --format json
python3 cli.py availability W3 --at '2027-01-18T11:30:00+08:00' \
  --target '2027-01-18T10:22:00+08:00' --format json
```

HTTP 接口包括：

- `GET /health`
- `GET /v1/board?at=...&station=...&batch=...`
- `GET /v1/pieces?batch=...`
- `GET /v1/custody?serial=...&at=...`
- `GET /v1/availability?order=W1&at=...&target=...&seen_at=...`
- `GET /v1/plan?at=...&batch=...`
- `GET /v1/deliveries?station=...`
- `GET /v1/reworks`
- `POST /v1/activations`
- `POST /v1/segments`
- `POST /v1/receipts`（以及 `/v1/pickups`、`/v1/installations`、`/v1/returns`、`/v1/acceptances`）
- `POST /v1/reports`：批量上报，部分记录不合法时返回 `207`
- `POST /v1/dispatch`：只登记本地派工请求，不生成 picked 回执
- `POST /v1/send-dispatch`：向对接方 `/v1/dispatches` 发请求；遇到 `--drop-reply` 断连会明确报告“响应丢失但请求可能已保存”
- `POST /v1/sync-partner`：拉取并按 id 合并对接方回执

原有对接方回放接口保持不变：

- `GET /v1/receipts?at=...`
- `POST /v1/dispatches`
- `--unavailable`、`--journal`、`--drop-reply`

## 核心规则

代码入口是 `service.py` 的 `Backend`；`backend.py`、`app.py`、`core.py`、
`exchange.py`、`dispatch.py`、`inventory.py`、`ledger.py`、`desk.py` 等只是
常见命名的兼容入口。

1. **业务时间和到达时间分开。** 查询 `at` 时，只使用 `entered/arrived <= at`
   的资料；责任状态按回执的 `happened` 排序。晚到回执可以追溯改变历史事实，
   但不会提前出现在当时的看板上。
2. **寿命是区间，不是武断的 0 或全满。**
   - `elapsed`：从有效激活起点按连续时钟计算精确值。
   - `in_band`：合并有效温区时段；已证明温区时间计入消耗，已证明低温/温区外
     时间不计入，缺测、未覆盖或互相矛盾的时间保留为未知。
   - 返回 `remaining_low/remaining_high` 和带符号的
     `raw_remaining_low/raw_remaining_high`。只有保守下限仍达到合同
     `min_remaining` 才允许承诺；区间跨越下限时状态为 `borderline`，只能作为
     候补/待确认。
   - `never_started` 是未激活的正面证据：寿命虽未消耗，但当前不能领件装机。
   - `unconfirmed` 或缺少激活起点时不猜测剩余时长。
3. **只认属于该件和该次激活的时段。** 更正记录到达后按 `replaces` 形成当前
   有效版本；跨激活序号或跨序列号的资料不进入承诺。
4. **实物责任独立于寿命结论。** `picked` 后即使晚到更正使寿命不合格，也仍是
   `field_held`；系统不会把该序列号放回可领库存。仓库换候补前可得到
   `site_hold`、`returned`、`installed`/`accepted` 等处置状态。
5. **不可拆组整组确认。** 同一 `group` 下有多个工位时，未交接工位必须能同时
   配齐并满足各自合同；任一件处于 `borderline`/缺件/争用，整组不可发出。
   已完成或独立的其他组不会被连带拦住。
6. **交付复核回到实际装机时间。** `deliveries` 用后来到达的更正，把寿命终点
   裁剪到装机 `happened`。若最终证明低于合同下限，原工位交付记录会出现
   `rework_required` 和待返工事项；该件状态仍是 `installed`，不会多出库存。
7. **已交还未装机件可重评。** 对 `returned` 件可按当前时刻重算，也可用
   `target=交还 happened`、`seen_at=实际上传/查询时刻` 复核交还当时的条件。

《夹具履历交换》字段约定见 [交换约定](docs/exchange.md)。
`fixtures/exchange.json` 是本机联调使用的合成记录。
