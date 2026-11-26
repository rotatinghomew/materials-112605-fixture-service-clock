# 夹具履历交换

时长以整分钟计，激活后第一个生命周期起点取激活台回执的有效起点。连续计时按现场时钟累计，温区计时使用同一激活序号中有效温区内的时段并集。无法区分中间缺测与低温时保留未知。端点左闭右开。每次时段更正指明被替代的记录，装机回执和交接回执写各自实际发生时间。

资料使用 UTF-8 JSON。每个集合各自维护记录 id，跨集合引用使用相应记录 id。事件中的 happened 是业务发生时间，arrived 是对接方可提供该回执的时间。到达时间不能代替业务时间。这些记录来自不同流程阶段，读到一个回执并不代表本地已做过相应操作。

## `models`

夹具修订、最大用时和计时约定。字段为 `id`, `mode`, `lifetime`, `low_temp`, `high_temp`。

## `pieces`

仓库按序列号识别件和所属批。字段为 `id`, `revision`, `batch`, `station`。

## `orders`

合同工位组、安装队和剩余时长下限。字段为 `id`, `station`, `team`, `allowed`, `min_remaining`, `group`。

## `activation`

台架每件、每次激活的实际结果。字段为 `id`, `serial`, `started`, `state`, `entered`。

## `segments`

温度履历更正可并行到达；null temperature 表示缺测。字段为 `id`, `activation`, `low`, `high`, `temperature`, `replaces`, `arrived`。

## `receipts`

安装队接手、退回与安装事件，order 关联同一次安装工位。字段为 `id`, `serial`, `order`, `actor`, `state`, `happened`, `arrived`。

## 回执查询

本机回放只提供对接方的既有回执。`GET /v1/receipts?at=...` 的 `at` 是 URL 编码后的带偏移时间，返回对象中 `receipts` 是在该时间之前及当时可取得的回执。同一条数据可以在连续查询中出现，列表先后不代表业务先后。`503` 表示当前无法查询回执。

指定 `--journal` 时，`POST /v1/dispatches` 接收本地联调请求并登记原文。接收只代表到达对手方，不会生成履约回执。指定 `--drop-reply` 可在接收后断开。请求正文由业务客户端提供，回执仍由交换资料独立给出。
