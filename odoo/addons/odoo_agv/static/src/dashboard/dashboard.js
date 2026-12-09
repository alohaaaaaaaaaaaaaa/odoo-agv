import { Component, onMounted, onWillStart, onWillUnmount, proxy, xml } from "@odoo/owl";
import { _t } from "@web/core/l10n/translation";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";

const REFRESH_MS = 15000;

export class AgvDashboard extends Component {
    static template = xml`
        <div class="agv-dashboard">
            <header class="agv-head">
                <div>
                    <h1 t-out="this.text.today"/>
                    <p t-out="this.state.todayLabel"/>
                </div>
                <div class="agv-head-side">
                    <span class="agv-live" t-att-class="{ 'is-off': !this.state.connection.ok }">
                        <span class="agv-live-dot"/>
                        <t t-out="this.liveText"/>
                    </span>
                    <button class="btn btn-secondary agv-icon-btn" t-att-disabled="this.state.loading"
                            t-on-click="() => this.load()" t-att-title="this.text.refresh" t-att-aria-label="this.text.refresh">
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
                        <h2 t-out="this.text.attention"/>
                        <span class="agv-panel-actions">
                            <button t-if="this.state.retryable > 1" type="button" class="agv-link"
                                    t-att-disabled="this.state.retrying" t-on-click="() => this.retryAll()">
                                <t t-if="this.state.retrying" t-out="this.text.retrying"/>
                                <t t-else="" t-out="this.retryAllLabel"/>
                            </button>
                            <button type="button" class="agv-link" t-on-click="() => this.openAttention()" t-out="this.allAttentionLabel"/>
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

                <div class="agv-stats">
                    <button type="button" class="agv-stat" t-on-click="() => this.openState('active')">
                        <span class="agv-stat-label" t-out="this.text.active"/>
                        <strong t-att-class="{ 'is-zero': !this.state.counts.active }" t-out="this.state.counts.active"/>
                    </button>
                    <button type="button" class="agv-stat" t-on-click="() => this.openState('posted')">
                        <span class="agv-stat-label" t-out="this.text.doneToday"/>
                        <strong t-att-class="{ 'is-zero': !this.state.counts.posted }" t-out="this.state.counts.posted"/>
                    </button>
                    <button type="button" class="agv-stat" t-att-class="{ 'is-bad': this.state.counts.exception }"
                            t-on-click="() => this.openAttention()">
                        <span class="agv-stat-label" t-out="this.text.attention"/>
                        <strong t-att-class="{ 'is-zero': !this.state.counts.exception }" t-out="this.state.counts.exception"/>
                    </button>
                </div>

                <section class="agv-panel">
                    <div class="agv-panel-head">
                        <h2 t-out="this.text.recent"/>
                        <button type="button" class="agv-link" t-on-click="() => this.openAll()" t-out="this.text.allTasks"/>
                    </div>
                    <div t-if="!this.state.recent.length" class="agv-empty">
                        <i class="oi" data-icon="inventory_2"/>
                        <b t-out="this.text.noTasks"/>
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

    text = {
        today: _t("Today"),
        refresh: _t("Refresh"),
        attention: _t("Needs attention"),
        retrying: _t("Retrying…"),
        active: _t("Moving now"),
        doneToday: _t("Done today"),
        recent: _t("Recent transport tasks"),
        allTasks: _t("All transport tasks"),
        noTasks: _t("No transport tasks yet"),
    };

    get retryAllLabel() {
        return _t("Retry all %s", this.state.retryable);
    }

    get allAttentionLabel() {
        return _t("All %s", this.state.counts.exception);
    }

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
            return _t("Dispatch system not connected");
        }
        if (!c.ok) {
            return _t("Can't reach the dispatch system");
        }
        return c.auto_dispatch ? _t("Auto-dispatch on") : _t("Auto-dispatch paused");
    }

    get banner() {
        const c = this.state.connection;
        const n = this.state.counts.exception;
        if (!c.configured) {
            return {
                tone: "is-info", icon: "link", title: _t("The dispatch system isn't connected yet"),
                sub: _t("Add the dispatch system address and account, and ready transfers go to vehicles on their own."),
                action: _t("Connect"), go: () => this.openSettings(),
            };
        }
        if (!c.ok) {
            return {
                tone: "is-bad", icon: "link_off", title: _t("Can't reach the dispatch system"),
                sub: c.error || _t("New transport tasks wait in line and are dispatched once it's back."),
                action: _t("Check connection"), go: () => this.openSettings(),
            };
        }
        if (n > 0) {
            return {
                tone: "is-warn", icon: "warning", title: n === 1 ? _t("1 transport task is stuck") : _t("%s transport tasks are stuck", n),
                sub: _t("Open them to see why and what to do."),
                action: _t("Review"), go: () => this.openAttention(),
            };
        }
        if (!c.auto_dispatch) {
            const w = this.state.waiting;
            return {
                tone: "is-info", icon: "pause_circle", title: _t("Auto-dispatch is paused"),
                sub: w
                    ? w === 1
                        ? _t("1 transport task is waiting for you. Open it to dispatch it.")
                        : _t("%s transport tasks are waiting for you. Open one to dispatch it.", w)
                    : _t("New transport tasks won't go to vehicles on their own. You can dispatch them from the task."),
                action: w ? _t("Dispatch") : _t("Settings"),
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
                ? _t("When a receipt, delivery or internal transfer is ready in Inventory, it shows up here.")
                : _t("Once the dispatch system is connected, stock transfers show up here.");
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
