# RCS-Web 功能建议：订单状态变化通知

## 要加什么

两样东西，配合使用：

1. **订单变化查询接口** `GET /api/orders/changes`：外部系统按游标查"从上次以后，哪些订单的状态变了"。
2. **订单状态 webhook**：订单状态一变，RCS-Web 主动向外部系统配置的地址发一条通知。

webhook 负责"快"，变化接口负责"不漏"。

## 为什么要加

RCS-Web 对接外部业务系统（ERP、WMS、MES、看板等）时，外部系统最常问的问题是"我下的单完成了没有"。现在只有两种办法：

- **逐单轮询 `GET /api/orders/{name}/detail`。** 每张未完成的订单都要一直查。查得慢，结果就晚；查得快，请求量跟着在途订单数一起涨，压力全落在 RCS-Web 上。
- **订阅 `/api/events`。** 这是给网页界面用的：要先申请 30 秒有效的票据，再保持长连接，推的是内核原始事件，里面混着自动停车、充电订单，断线还要自己重连、自己补。一般业务系统接不了。

RCS-Web 本身已经实时知道每张订单的状态变化（内核 SSE → `sync_state`），每次变化也都写进了 `order_event` 表。把这些变化开放出来，外部系统就不用再猜。

## 怎么加

### 1. 订单变化查询接口

```
GET /api/orders/changes?after=<event_id>&limit=200
```

```json
{
  "changes": [
    {
      "event_id": 1532,
      "order": "TOrder-1765180800000",
      "state": "FINISHED",
      "previous_state": "DISPATCHED",
      "kernel_state": "FINISHED",
      "at": "2026-12-08T07:12:54Z"
    }
  ],
  "next": 1532
}
```

- 数据直接来自现有的 `order_event` 表，**不用加新表**：
  `WHERE id > :after AND event_type IN ('state_changed', 'adopted_from_kernel') ORDER BY id LIMIT :limit`
- `event_id` 就是 `order_event.id`，自增，天然是游标。外部系统记住处理到的最后一个 `event_id`，下次从它之后查。
- `after` 不传时，从当前最新位置开始，返回空列表和当前的 `next`，避免第一次调用就把全部历史拉回去。
- `limit` 默认 200，上限 1000。
- 权限和 `GET /api/orders` 一样。

`previous_state` 现在没有地方存。`sync_state` 写 `state_changed` 事件时，在 payload 里多记一个 `from`（变化前的账本状态）就行。注意要在 `ledger.state = new_state` 之前先存下旧值：

```python
if new_state != ledger.state:
    old_state = ledger.state
    ledger.state = new_state
    ...
    await self._append_event(
        ledger, "state_changed", {"kernel_state": kernel_state, "from": old_state}
    )
```

旧事件没有 `from`，接口里返回 `null`。

### 2. 订单状态 webhook

**在哪里发：** `OrderLedgerService.sync_state`（`app/application/orders/service.py`）。订单状态的所有变化都经过这里：内核 SSE 事件、下单失败、撤单、对账修正。在 `if new_state != ledger.state:` 分支提交之后发，只有状态真的变了才发。`_append_adopted` 同样处理。

**配置（`app/core/config.py`）：**

```python
# 订单状态变化通知；为空则不发。每项 "url|secret"，多个用逗号分隔
order_webhooks: str = ""
```

为空时什么都不做，对现有部署没有任何影响。支持多个地址，以后每接一个系统只改配置。

**请求：**

```
POST <url>
Content-Type: application/json
X-RCS-Event-Id: 1532
X-RCS-Timestamp: 1765180800
X-RCS-Signature: sha256=<hex>

<和变化查询接口里单条 change 完全相同的 JSON>
```

- **签名：** `hex(hmac_sha256(secret, f"{timestamp}.{body}"))`，`body` 是实际发出的原始字节。接收方核对签名，并拒绝时间差超过 5 分钟的请求。GitHub、Stripe 的 webhook 都是这个做法。
- **内容只放状态，不放订单详情。** 需要车辆、目的地等信息时，接收方按订单名查 `GET /api/orders/{name}/detail`。这样通知格式不会跟着订单模型一起变。

**发送方式：**

- 用 `asyncio.create_task` 在后台发，**不要 `await`**，不能拖慢 `sync_state`。
- 超时 5 秒。失败或返回非 2xx 时，按 5 秒、30 秒、2 分钟重试，最多 3 次，然后写一条 `logger.warning` 放弃。
- 重试只放在内存里，不落库。RCS-Web 重启时没发出去的通知会丢，由变化查询接口补上。
- 可以参考 `app/adapters/kernel_client/pool.py` 复用 `httpx` 连接池。

### 3. 写进接口文档的约定

给对接方的说明要写清楚，否则有人会把 webhook 当成可靠消息：

- webhook **尽量送达，不保证送达**，可能重复，也可能乱序。用 `event_id` 去重、判断先后。
- 要保证不漏，就在启动时和每隔一段时间（比如每分钟）调一次 `GET /api/orders/changes`，从自己记住的 `event_id` 往后补。
- 收到通知后，以订单详情接口返回的状态为准。

## 工作量

- 变化查询接口：约 60 行，加 `sync_state` 里多记一个 `from`。
- webhook：约 120 行（配置解析、签名、后台发送和重试）。
- 测试：
  - 变化接口按 `event_id` 递增返回，`after`、`limit` 生效，不传 `after` 时返回空列表和当前位置。
  - 状态变化时，每个配置的地址各发一次，签名正确；状态没变时不发；`order_webhooks` 为空时不发。
  - 发送失败会重试，重试用完后放弃；任何发送失败都不影响 `sync_state` 的结果。

## 部署前提

webhook 要求 RCS-Web 能访问到外部系统的接收地址。外部系统不在同一网络、或者不方便开放入口时，可以只用变化查询接口，每隔几秒调一次；这比逐单轮询轻得多，因为一次请求就覆盖了所有订单。
