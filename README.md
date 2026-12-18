# Connect Odoo to AGV Transport

> [中文](README.zh.md)

> Keep your ERP. Keep your inventory flow.  
> Warehouse staff still confirm pickings in Odoo; once a picking is ready, AGVs pick up and deliver, and stock is posted automatically.

Customers only work in Odoo.  
`odoo-agv` connects Odoo to the AGV dispatch layer ([RCS-Web](https://github.com/alohaaaaaaaaaaaaaa/RCS-Web)), which commands the vehicles. The business system does not need to understand VDA5050 or calculate routes.

## Live demo

```text
Odoo: http://43.143.117.176:8070
RCS-Web: http://43.143.117.176

Odoo login: admin / admin
RCS-Web login: admin / admin123
```

Odoo demo data resets daily at 04:05; RCS-Web resets at 04:00.  
This is a public demo; do not enter real information.

## The complete workflow

```mermaid
flowchart LR
    O[Odoo<br/>Orders / Inventory / Permissions] --> A[odoo-agv<br/>Odoo addon]
    A <-->|HTTPS API| R[RCS-Web<br/>AGV dispatch]
    R <-->|VDA5050 / MQTT| V[AGV<br/>Vehicle execution]
```

---

### 1. Before and after

| Step | Before | After |
| --- | --- | --- |
| Create order | Create it in Odoo | Unchanged |
| Dispatch | Create another order in the dispatch system | Automatic when the picking is ready |
| Track progress | Switch to the dispatch system | See it on the Odoo picking |
| Post inventory | Return to Odoo and validate manually | Automatic after delivery |
| Exceptions | Reconcile both systems | Handled in Odoo under “Needs attention” |
| Inventory source | Odoo | Still Odoo |

Inventory stays in Odoo, and each picking is posted exactly once.

### 2. What is added after installation

- One new “Transport” app at the top
- One “Transport” button on stock pickings, showing that picking’s progress

Nothing else changes. Inventory users can see and process transport tasks automatically; only transport managers can change settings.

### 3.1 Dashboard

What is moving, what was completed today, and what is stuck.

![Transport dashboard](assets/odoo-dashboard-en.png)

### 3.2 Transport tasks

Vehicle, route, goods and the five-stage progress for each line: Queued → Assigned → In transit → Delivered → Stock updated.
When one transfer has several lines, each line gets its own transport task; the transfer posts only after every line has arrived.

![Transport tasks](assets/odoo-tasks-en.png)

![Transport task detail](assets/odoo-task-detail-en.png)

### 3.3 Needs attention

Stuck tasks are collected here. Each one states the reason and the next action instead of showing logs. Most issues recover automatically after they are fixed; the rest can be retried with one click without dispatching a vehicle twice.

![Needs attention](assets/odoo-exceptions-en.png)

![Exception detail](assets/odoo-exception-detail-en.png)

### 3.4 Location mapping

Map Odoo locations to stations on the fleet map. Stations and load/unload operations are read live from the dispatch system and selected from dropdowns.

![Location mapping](assets/odoo-mapping-en.png)

### 3.5 Settings

Dispatch URL and credentials, automatic dispatch, dispatch notifications, and maximum load per trip (kg, 0 = no limit). Changes save automatically and the connection is checked immediately.

![Settings](assets/odoo-settings-en.png)

### 3.6 RCS-Web dispatch layer

Warehouse staff usually do not need to open it; implementation and operations teams manage vehicles, maps and execution state here.

![RCS-Web](assets/rcs-web-monitor.png)

## 4. How it works

```mermaid
sequenceDiagram
    participant U as Warehouse staff
    participant O as Odoo + odoo-agv
    participant R as RCS-Web
    participant V as AGV

    U->>O: Confirm picking, prepare goods
    O->>R: Create transport order
    R->>V: Dispatch vehicle
    V->>R: Delivered
    R-->>O: Status notification
    O->>O: Post inventory
```

- **Dispatch**: the order is sent as soon as the picking becomes Ready; no waiting for a scheduled task. Starred (urgent) transfers go first, and transfers marked “Not handled by AGV” are skipped.
- **Callback**: with dispatch notifications configured, stock is updated within one or two seconds of delivery; without them, it is checked every minute.
- **Manual intervention**: cancelling the picking in Odoo stops the vehicle; changing the route prompts a re-dispatch; manually completing the picking closes the transport task; a task cancelled by hand is not created again.

## 5. Key design decisions

**Why AGV cannot be put directly into Odoo.** AGV integration is not just “call an API”:

```text
VDA5050 / MQTT messages
Live position and battery
Maps, stations and route planning
Vehicle assignment, blocking, charging and emergency stops
High-frequency state updates
```

These belong to real-time dispatch, not an ERP ORM and scheduled tasks. The responsibilities are separated:

```text
Odoo            business facts
odoo-agv        translation between business and dispatch
RCS-Web         real-time dispatch and vehicle management
AGV             execution
```

This is not adding another system for its own sake; it puts the real-time part where it belongs. In one sentence:

```text
Odoo manages the business
odoo-agv connects it
RCS-Web dispatches
AGV executes
```

## 6. Installation and configuration

Prerequisites:

```text
Odoo 20
Inventory module enabled
RCS-Web deployed with an account that can create orders
```

Install:

1. Put the `odoo_agv` folder into Odoo’s `addons_path`
2. Restart Odoo → Apps → Update Apps List → search for “Transport” → install

Configure under “Transport → Settings”:

1. **Dispatch connection**: enter URL, username and password. “Connected · N vehicles” at the top means it works.
2. **Location mapping**: choose a station for every location you use. Tasks without a mapping are not dispatched; the UI shows “Location not mapped yet”.
3. **Dispatch notifications (optional, recommended)**: enter the Odoo URL reachable by the dispatch system, copy the generated configuration, and add it to RCS-Web’s `ORDER_WEBHOOKS`.

## 7. When something goes wrong

| Situation | UI message | What to do |
| --- | --- | --- |
| Location not mapped | Location not mapped | Add the mapping; dispatch resumes automatically |
| Dispatch system unreachable | Can't reach the dispatch system | Check URL, credentials and network, then retry |
| No vehicle available | No vehicle available | Do nothing; a vehicle will be dispatched when one is available |
| Load too heavy | Load is too heavy | Lower the quantity, split the transfer, or raise the limit in Settings |
| No progress for too long | No progress for too long | Retry; the original order keeps being tracked |
| Inventory update failed | Stock wasn't updated | Retry; only the posting is retried, no second dispatch |
| Picking changed | The change is shown | Follow the prompt |

## 8. One-command server deployment

Prerequisites:

```text
Docker + Docker Compose v2
RCS-Web already deployed
Port 8070 open in the cloud firewall
```

The installer starts Odoo, PostgreSQL and this addon only; it does not start or modify RCS-Web.

```bash
./deploy/install.sh                         # clean install
./deploy/install.sh --demo                  # English demo
DEMO_LANG=zh_CN ./deploy/install.sh --demo  # Chinese demo
```

Default URL:

```text
http://<server-ip>:8070
```

Demo login:

```text
admin / admin
```

Odoo connects to your existing RCS-Web; enter its URL and credentials under “Transport → Settings”. The installer creates `deploy/.env` and persistent volumes.

## 9. Repository layout

```text
odoo_agv/               the addon (the folder delivered to customers)
  models/               transport tasks, location mappings, settings, posting
  services/             dispatch loop, RCS-Web client
  controllers/          dispatch notification endpoint
  views/ static/        UI
  i18n/                 translations (zh_CN.po) and template (odoo_agv.pot)
  tests/                tests
deploy/                 server deployment (Odoo + PostgreSQL + addon)
scripts/                demo seed, screenshots, smoke test
```

LGPL-3.0 License (Copyright (C) 2026 Elton Pang). See [LICENSE](LICENSE); the underlying GPL-3.0 text is in [COPYING](COPYING).
