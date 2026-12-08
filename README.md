# 给 Odoo 接上 AGV 搬运

> [English](README.en.md)

> 不换 ERP，不改库存流程。  
> 仓库人员仍然在 Odoo 里确认单据；单据就绪后，AGV 自动来取、送到，库存自动入账。

客户日常只面对 Odoo。  
`odoo-agv` 把 Odoo 接到 AGV 调度层（[RCS-Web](https://github.com/alohaaaaaaaaaaaaaa/RCS-Web)），调度层再指挥车辆。业务系统不需要知道 VDA5050，也不需要自己算路径。

## 整套业务闭环方案

```mermaid
flowchart LR
    O[Odoo<br/>单据 / 库存 / 权限] --> A[odoo-agv<br/>Odoo 插件]
    A <-->|HTTPS API| R[RCS-Web<br/>AGV 调度层]
    R <-->|VDA5050 / MQTT| V[AGV<br/>车辆执行]
```

---

### 1. 接入前后

| 环节   | 原来               | 接入后                        |
| ------ | ------------------ | ----------------------------- |
| 开单   | Odoo 里开单        | 不变                          |
| 派车   | 去调度系统再下一单 | 单据就绪后自动派车            |
| 看进度 | 切到调度系统       | 在 Odoo 单据上看              |
| 入库   | 回 Odoo 手动验证   | 送达后自动过账                |
| 异常   | 两边对单           | 在 Odoo「需要处理」里集中处理 |

库存仍然只在 Odoo 里，而且每张单只过账一次。

### 2. 安装后多了什么

- 顶部多一个「搬运」应用
- 库存单据上多一个「搬运」按钮，显示这一单的搬运进度

其他页面不变。库存用户自动能看到和处理搬运单，设置只有搬运管理员能改。

## 

### 3.1 首页

正在搬什么、今天完成多少、有没有卡住的单。

![搬运首页](assets/odoo-dashboard.png)

### 3.2 搬运单

每一单的车辆、路线、货物和五段进度：等待派车 → 已派车 → 搬运中 → 已送达 → 库存已更新。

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

调度系统地址和账号、自动派车、调度系统通知。改了就保存，并自动检查连接。

![设置](assets/odoo-settings.png)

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

- **派车**：单据一变成「就绪」就派车，不等定时任务。
- **回传**：配了调度系统通知，车一送到，库存一两秒内更新；没配，每分钟检查一次。
- **人工介入**：在库存里取消单据，车会停下；改了路线，会提示重新派车；手动完成单据，搬运单跟着收尾。

## 5. 关键设计

| 设计                         | 原因                       | 效果               |
| ---------------------------- | -------------------------- | ------------------ |
| 车辆和路径交给 RCS-Web       | 实时调度不适合放进 ERP     | Odoo 只管业务事实  |
| 每张单一个幂等键 + 唯一约束  | 重试和重复通知不能重复入账 | 每张单只过账一次   |
| 每张单单独加锁、单独回滚     | 一张出错不能拖垮其他单     | 失败互不影响       |
| 通知只作提醒，状态以查询为准 | 通知可能丢、重复或乱序     | 通知丢了也不会出错 |
| 不起额外进程                 | 客户不想多维护一套服务     | 状态全在 Odoo 里   |

## 6. 安装与配置

前置条件：

```text
Odoo 20（自部署或 Odoo.sh；Odoo Online 不能装第三方模块）
已启用库存模块
已部署 RCS-Web，并有一个能下单的账号
```

安装：

1. 把 `odoo/addons/odoo_agv` 文件夹放进 Odoo 的 `addons_path`
2. 重启 Odoo → 应用 → 更新应用列表 → 搜索「搬运」→ 安装

配置（在「搬运 → 设置」里）：

1. **连接调度系统**：填地址、账号、密码。顶部显示「已连接 · N 辆车」就通了。
2. **库位对照**：给用到的每个库位选一个站点。没对照的单不会派车，会提示「库位还没对照」。
3. **调度系统通知（推荐）**：填调度系统能访问到的 Odoo 地址，复制生成的配置，填到 RCS-Web 的 `ORDER_WEBHOOKS`。

## 7. 出问题时

| 情况           | 页面上显示     | 怎么办                             |
| -------------- | -------------- | ---------------------------------- |
| 库位没对照     | 库位还没对照   | 补上对照，自动重新派车             |
| 连不上调度系统 | 连不上调度系统 | 检查地址、账号、网络，恢复后点重试 |
| 没有可用车辆   | 没有可用的车   | 不用管，有车后自动派车             |
| 太久没进展     | 太久没有进展   | 重试，继续跟踪原订单               |
| 库存更新失败   | 库存没更新成功 | 重试，只补过账，不再派车           |
| 单据被改       | 写明改了什么   | 按提示处理                         |

## 8. 本地开发

前置条件：Docker + Docker Compose v2。

```bash
make up        # 启动 Odoo 20 + PostgreSQL 16，http://localhost:8069
make test      # 插件测试
make smoke     # 页面冒烟测试
make upgrade   # 改了模型或 XML 后升级模块
```

<details>
<summary>演示数据</summary>

```bash
# 新建演示库（不影响开发库）
docker compose -f docker/compose.yaml run --rm -T odoo \
  odoo -d agv_demo -i odoo_agv --without-demo=all --stop-after-init

# 写入演示数据
docker compose -f docker/compose.yaml run --rm -T odoo \
  odoo shell -d agv_demo --stop-after-init < scripts/seed_demo.py
```

种子会生成 4 张搬运单：搬运中、已完成、已取消、需要处理，另有 3 张草稿单据。「需要处理」那一张是真实流程产生的：种子故意留了一个库位没对照，补上后它会自动重新派车。

</details>

## 9. 已知限制

- **单站点**：一个插件只连一个 RCS-Web 站点
- **只支持 Odoo 20**：升级大版本需要回归测试
- **需要库位对照**：Odoo 库位和车队站点不会自动对应
- **正式环境请用 HTTPS**：并给 Odoo 单独建一个只能下单的调度系统账号

## 10. 目录

```text
odoo/addons/odoo_agv/   插件本体（交给客户的就是这个文件夹）
  models/               搬运单、库位对照、设置、过账
  services/             调度循环、RCS-Web 客户端
  controllers/          调度系统通知入口
  views/ static/        界面
  tests/                测试
docker/                 本地开发环境
scripts/                演示种子、冒烟测试
docs/                   RCS-Web 订单通知接口说明
```

LGPL-3.0 许可证（Copyright (C) 2026 Elton Pang）。全文见 [LICENSE](LICENSE)，所依据的 GPL-3.0 见 [COPYING](COPYING)。
