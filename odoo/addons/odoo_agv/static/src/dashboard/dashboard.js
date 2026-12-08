import { Component, onMounted, onWillStart, onWillUnmount, proxy, xml } from "@odoo/owl";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";

const REFRESH_MS = 15000;

/**
 * 搬运 home: the first screen. Answers, in this order,
 *   1. is anything wrong (and what do I do about it)
 *   2. how much is moving / done today
 *   3. what just happened
 */
export class AgvDashboard extends Component {
    static template = xml`
        <div class="agv-dashboard">
            <header class="agv-head">
                <div>
                    <h1>今天</h1>
                    <p t-out="this.state.todayLabel"/>
                </div>
                <div class="agv-head-side">
                    <span class="agv-live" t-att-class="{ 'is-off': !this.state.connection.ok }">
                        <span class="agv-live-dot"/>
                        <t t-out="this.liveText"/>
                    </span>
                    <button class="btn btn-secondary agv-icon-btn" t-att-disabled="this.state.loading"
                            t-on-click="() => this.load()" title="刷新" aria-label="刷新">
                        <i class="oi" data-icon="refresh" t-att-class="{ 'agv-spin': this.state.loading }"/>
                    </button>
                </div>
            </header>

            <t t-if="!this.state.ready">
                <div class="agv-banner skeleton"><span class="skel skel-line"/></div>
                <div class="agv-stats">
                    <div class="agv-stat" t-foreach="[1,2,3]" t-as="i" t-key="i"><span class="skel skel-num"/></div>
                </div>
            </t>
            <t t-else="">
                <!-- 1. 有没有问题：只说一句，只给一个动作 -->
                <button t-if="this.banner" type="button" class="agv-banner" t-att-class="this.banner.tone"
                        t-on-click="() => this.banner.go()">
                    <span class="agv-banner-icon"><i class="oi" t-att-data-icon="this.banner.icon"/></span>
                    <span class="agv-banner-text">
                        <b t-out="this.banner.title"/>
                        <span t-if="this.banner.sub" t-out="this.banner.sub"/>
                    </span>
                    <span class="agv-banner-go"><t t-out="this.banner.action"/> <i class="oi" data-icon="chevron_right"/></span>
                </button>

                <section t-if="this.state.attention.length" class="agv-panel agv-attention">
                    <div class="agv-panel-head">
                        <h2>需要处理</h2>
                        <span class="agv-panel-actions">
                            <button t-if="this.state.retryable > 1" type="button" class="agv-link"
                                    t-att-disabled="this.state.retrying" t-on-click="() => this.retryAll()">
                                <t t-if="this.state.retrying">正在重试…</t>
                                <t t-else="">全部重试 <t t-out="this.state.retryable"/></t>
                            </button>
                            <button type="button" class="agv-link" t-on-click="() => this.openAttention()">全部 <t t-out="this.state.counts.exception"/></button>
                        </span>
                    </div>
                    <button type="button" class="agv-row" t-foreach="this.state.attention" t-as="item" t-key="item.id"
                            t-on-click="() => this.openTask(item.id)">
                        <span class="agv-row-dot is-bad"/>
                        <span class="agv-row-main">
                            <b t-out="item.ref"/>
                            <span t-out="item.reason"/>
                        </span>
                        <span class="agv-row-side" t-out="item.since"/>
                        <i class="oi agv-row-chev" data-icon="chevron_right"/>
                    </button>
                </section>

                <!-- 2. 今天的量 -->
                <div class="agv-stats">
                    <button type="button" class="agv-stat" t-on-click="() => this.openState('active')">
                        <span class="agv-stat-label">正在搬</span>
                        <strong t-att-class="{ 'is-zero': !this.state.counts.active }" t-out="this.state.counts.active"/>
                    </button>
                    <button type="button" class="agv-stat" t-on-click="() => this.openState('posted')">
                        <span class="agv-stat-label">今天完成</span>
                        <strong t-att-class="{ 'is-zero': !this.state.counts.posted }" t-out="this.state.counts.posted"/>
                    </button>
                    <button type="button" class="agv-stat" t-att-class="{ 'is-bad': this.state.counts.exception }"
                            t-on-click="() => this.openAttention()">
                        <span class="agv-stat-label">需要处理</span>
                        <strong t-att-class="{ 'is-zero': !this.state.counts.exception }" t-out="this.state.counts.exception"/>
                    </button>
                </div>

                <!-- 3. 刚刚发生的 -->
                <section class="agv-panel">
                    <div class="agv-panel-head">
                        <h2>最近的搬运单</h2>
                        <button type="button" class="agv-link" t-on-click="() => this.openAll()">全部搬运单</button>
                    </div>
                    <div t-if="!this.state.recent.length" class="agv-empty">
                        <i class="oi" data-icon="inventory_2"/>
                        <b>还没有搬运单</b>
                        <span t-out="this.state.emptyText"/>
                    </div>
                    <button t-else="" type="button" class="agv-row" t-foreach="this.state.recent" t-as="task" t-key="task.id"
                            t-on-click="() => this.openTask(task.id)">
                        <span class="agv-row-dot" t-att-class="'s-' + task.state"/>
                        <span class="agv-row-main">
                            <b t-out="task.odoo_ref"/>
                            <span class="agv-row-route"><t t-out="task.from"/> → <t t-out="task.to"/></span>
                        </span>
                        <span class="agv-row-goods" t-out="task.goods"/>
                        <span class="agv-row-state" t-att-class="'s-' + task.state" t-out="task.state_label"/>
                        <span class="agv-row-side" t-out="task.when"/>
                    </button>
                </section>

            </t>
        </div>`;

    setup() {
        this.orm = useService("orm");
        this.action = useService("action");
        this.state = proxy({
            loading: true,
            ready: false,
            todayLabel: "",
            connection: { configured: true, ok: true, error: "", auto_dispatch: true, last_ok: "" },
            counts: { active: 0, posted: 0, exception: 0 },
            countsToday: 0,
            recent: [],
            attention: [],
            retryable: 0,
            retrying: false,
            waiting: 0,
            emptyText: "",
        });
        onWillStart(() => this.load());
        onMounted(() => {
            this.timer = setInterval(() => !document.hidden && this.load(), REFRESH_MS);
        });
        onWillUnmount(() => clearInterval(this.timer));
    }

    get liveText() {
        const c = this.state.connection;
        if (!c.configured) {
            return "未连接调度系统";
        }
        if (!c.ok) {
            return "调度系统连不上";
        }
        return c.auto_dispatch ? "自动派车中" : "自动派车已暂停";
    }

    /** At most one thing to say, in order of importance. */
    get banner() {
        const c = this.state.connection;
        const n = this.state.counts.exception;
        if (!c.configured) {
            return {
                tone: "is-info", icon: "link", title: "还没有连接调度系统",
                sub: "填好调度系统的地址和账号，库存单据就会自动交给车辆搬运。",
                action: "去连接", go: () => this.openSettings(),
            };
        }
        if (!c.ok) {
            return {
                tone: "is-bad", icon: "link_off", title: "连不上调度系统",
                sub: c.error || "新的搬运单会先排队，连上后自动派车。",
                action: "检查连接", go: () => this.openSettings(),
            };
        }
        if (n > 0) {
            return {
                tone: "is-warn", icon: "warning", title: `${n} 张搬运单卡住了`,
                sub: "点开就能看到原因和处理办法。",
                action: "去处理", go: () => this.openAttention(),
            };
        }
        if (!c.auto_dispatch) {
            const w = this.state.waiting;
            return {
                tone: "is-info", icon: "pause_circle", title: "自动派车已暂停",
                sub: w
                    ? `${w} 张搬运单在等你派车，点开单子可以手动派车。`
                    : "新的搬运单不会自动交给车辆，可以在单子里手动派车。",
                action: w ? "去派车" : "去设置",
                go: () => (w ? this.openWaiting() : this.openSettings()),
            };
        }
        return null;
    }

    async load() {
        this.state.loading = true;
        try {
            const data = await this.orm.call("agv.task", "dashboard_data", []);
            this.state.counts = { active: data.active, posted: data.posted, exception: data.exception };
            this.state.countsToday = data.today;
            this.state.todayLabel = data.today_label;
            this.state.connection = data.connection;
            this.state.recent = data.recent;
            this.state.attention = data.attention || [];
            this.state.retryable = data.retryable || 0;
            this.state.waiting = data.waiting || 0;
            this.state.emptyText = data.connection.configured
                ? "库存里出现已备好货的收货、发货或调拨单时，会自动出现在这里。"
                : "连接调度系统后，库存单据会自动出现在这里。";
            this.state.ready = true;
        } finally {
            this.state.loading = false;
        }
    }

    openTask(id) {
        this.action.doAction({
            type: "ir.actions.act_window",
            res_model: "agv.task",
            res_id: id,
            views: [[false, "form"]],
            target: "current",
        });
    }
    openAll() {
        this.action.doAction("odoo_agv.action_agv_task_all");
    }
    openAttention() {
        this.action.doAction("odoo_agv.action_agv_task_attention");
    }
    openWaiting() {
        this.action.doAction("odoo_agv.action_agv_task_all", {
            additionalContext: { search_default_waiting: 1 },
        });
    }
    async retryAll() {
        this.state.retrying = true;
        try {
            const result = await this.orm.call("agv.task", "retry_all_stuck", []);
            if (result) {
                await this.action.doAction(result);
            }
            await this.load();
        } finally {
            this.state.retrying = false;
        }
    }
    openSettings() {
        this.action.doAction("odoo_agv.action_agv_settings_page");
    }
    openState(key) {
        this.action.doAction("odoo_agv.action_agv_task_all", {
            additionalContext: key === "posted" ? { search_default_done: 1, search_default_today: 1 } : { search_default_open: 1 },
        });
    }
}

registry.category("actions").add("odoo_agv.dashboard", AgvDashboard);
