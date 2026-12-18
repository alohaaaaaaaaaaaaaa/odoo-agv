# 给 Odoo 接上 AGV 搬运

> [English](README.md)

> 不换 ERP，不改库存流程。  
> 仓库人员仍然在 Odoo 里确认单据；单据就绪后，AGV 自动来取、送到，库存自动入账。

客户日常只面对 Odoo。  
`odoo-agv` 把 Odoo 接到 AGV 调度层（[RCS-Web](https://github.com/alohaaaaaaaaaaaaaa/RCS-Web)），调度层再指挥车辆。业务系统不需要知道 VDA5050，也不需要自己算路径。

## 在线演示

```text
Odoo：http://43.143.117.176:8070
RCS-Web：http://43.143.117.176

Odoo 账号：admin / admin
RCS-Web 账号：admin / admin123
```

Odoo 每天 04:05 恢复演示数据，RCS-Web 每天 04:00 恢复。  
这是公开演示环境，请勿填写真实信息。

## 整套业务闭环方案

```mermaid
flowchart LR
    O[Odoo<br/>单据 / 库存 / 权限] --> A[odoo-agv<br/>Odoo 插件]
    A <-->|HTTPS API| R[RCS-Web<br/>AGV 调度层]
    R <-->|VDA5050 / MQTT| V[AGV<br/>车辆执行]
```

---

### 1. 接入前后

| 环节 | 原来 | 接入后 |
|---|---|---|
| 开单 | Odoo 里开调拨 / 收货 / 发货单 | 不变 |
| 派车 | 去调度系统再下一单 | 单据就绪后自动派车 |
| 看进度 | 切到另一个系统 | 在 Odoo 单据上看 |
| 入库 | 回 Odoo 手动点验证 | 车送达后自动过账 |
| 异常 | 两边对单 | Odoo「需要处理」集中处理 |
| 库存真源 | Odoo | 仍然是 Odoo |

### 2. 安装后多了什么

- 顶部多一个「搬运」应用
- 库存单据上多一个「搬运」按钮，显示这一单的搬运进度

简单说：
- Odoo 仍然是唯一的业务系统
- RCS-Web 只是背后的执行层
- 仓库人员不需要学习第二套系统

### 3.1 首页

正在搬什么、今天完成多少、有没有卡住的单。

![搬运首页](assets/odoo-dashboard.png)

### 3.2 搬运单

每一行的车辆、路线、货物和五段进度：等待派车 → 已派车 → 搬运中 → 已送达 → 库存已更新。
同一张单据有多行时，每行一个搬运单；所有行都送达后才整单过账。

![搬运单](assets/odoo-tasks.png)

![搬运单详情](assets/odoo-task-detail.png)

### 3.3 需要处理

卡住的单集中在这里。每一张都写明原因和下一步，不显示日志。大部分问题修好后会自动恢复，其余的点一下「重试」，不会重复派车。

![需要处理](assets/odoo-exceptions.png)

![异常详情](assets/odoo-exception-detail.png)

### 3.4 库位对照

把 Odoo 库位对应到车队地图上的站点。站点和装卸动作都从调度系统实时读取，下拉选择即可。

![库位对照](assets/odoo-mapping.png)

### 3.5 设置

调度系统地址和账号、自动派车、调度系统通知、单趟最大载重（kg，0 = 不限制）。改了就保存，并自动检查连接。

![设置](assets/odoo-settings.png)

### 3.6 RCS-Web 调度层

仓库人员通常不需要打开它；实施和运维在这里管理车辆、地图和执行状态。

![RCS-Web](assets/rcs-web-monitor.png)

## 4. 工作方式

```mermaid
sequenceDiagram
    participant U as 仓库人员
    participant O as Odoo + odoo-agv
    participant R as RCS-Web
    participant V as AGV

    U->>O: 确认单据，备好货
    O->>R: 创建搬运订单
    R->>V: 派车
    V->>R: 送达
    R-->>O: 状态通知
    O->>O: 库存过账
```

- **派车**：单据一变成「就绪」就派车，不等定时任务；带星标的紧急单据优先，勾选「不走 AGV」的单据不派车。
- **回传**：配了调度系统通知，车一送到，库存一两秒内更新；没配，每分钟检查一次。
- **人工介入**：在库存里取消单据，车会停下；改了路线，会提示重新派车；手动完成单据，搬运单跟着收尾；手动取消的搬运单不会再自动重建。

## 5. 关键设计

**为什么不能把 AGV 直接塞进 Odoo**，AGV 接入不是简单的“调用一个接口”：

```text
VDA5050 / MQTT 消息
实时位置和电量
地图、站点、路径规划
车辆分配、阻塞、充电、急停
高频状态更新
```

这些属于实时调度，不属于 ERP 的 ORM 和定时任务。所以职责要分开：

```text
Odoo            业务事实
odoo-agv        业务与调度的翻译层
RCS-Web         实时调度与车辆管理
AGV             执行
```

这不是多上一套系统，而是把本来就不该由 ERP 承担的部分放到合适的位置。一句话：

```text
Odoo 管业务
odoo-agv 管对接
RCS-Web 管调度
AGV 管搬运
```

## 6. 安装与配置

前置条件：

```text
Odoo 20
已启用库存模块
部署 RCS-Web，并有一个能下单的账号
```

安装：

1. 把 `odoo_agv` 文件夹放进 Odoo 的 `addons_path`
2. 重启 Odoo → 应用 → 更新应用列表 → 搜索「搬运」→ 安装

配置（在「搬运 → 设置」里）：

1. **连接调度系统**：填地址、账号、密码。顶部显示「已连接 · N 辆车」就通了。
2. **库位对照**：给用到的每个库位选一个站点。没对照的单不会派车，会提示「库位还没对照」。
3. **调度系统通知（可选推荐）**：填调度系统能访问到的 Odoo 地址，复制生成的配置，填到 RCS-Web 的 `ORDER_WEBHOOKS`。

## 7. 出问题时

| 情况           | 页面上显示     | 怎么办                             |
| -------------- | -------------- | ---------------------------------- |
| 库位没对照     | 库位还没对照   | 补上对照，自动重新派车             |
| 连不上调度系统 | 连不上调度系统 | 检查地址、账号、网络，恢复后点重试 |
| 没有可用车辆   | 没有可用的车   | 不用管，有车后自动派车             |
| 超过载重       | 载重超限       | 减小数量、拆单，或在设置里调高上限 |
| 太久没进展     | 太久没有进展   | 重试，继续跟踪原订单               |
| 库存更新失败   | 库存没更新成功 | 重试，只补过账，不再派车           |
| 单据被改       | 写明改了什么   | 按提示处理                         |

## 8. 服务器一键部署

前置条件：

```text
Docker + Docker Compose v2
已部署 RCS-Web
云服务器放行 8070 端口
```

部署脚本只启动 Odoo、PostgreSQL 和本插件，不会启动或修改 RCS-Web。

```bash
./deploy/install.sh                         # 干净安装
./deploy/install.sh --demo                  # 英文演示（默认）
DEMO_LANG=zh_CN ./deploy/install.sh --demo  # 中文演示
```

默认访问：

```text
http://<服务器IP>:8070
```

演示账号：

```text
admin / admin
```

Odoo 连接已有的 RCS-Web；在「搬运 → 设置」里填写地址和账号。脚本会生成 `deploy/.env` 和持久化数据卷。

## 9. 目录

```text
odoo_agv/               插件本体
  models/               搬运单、库位对照、设置、过账
  services/             调度循环、RCS-Web 客户端
  controllers/          调度系统通知入口
  views/ static/        界面
  i18n/                 翻译（zh_CN.po）和模板（odoo_agv.pot）
  tests/                测试
deploy/                 服务器一键部署（Odoo + PostgreSQL + 插件）
scripts/                演示种子、截图、冒烟测试
```

LGPL-3.0 许可证（Copyright (C) 2026 Elton Pang）。全文见 [LICENSE](LICENSE)，所依据的 GPL-3.0 见 [COPYING](COPYING)。
