import { Component, onWillStart, proxy, xml } from "@odoo/owl";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";

/**
 * 库位对照: one row per warehouse location, "where the vehicle goes" as the
 * second line. Locations that stuck tasks are waiting on come first, with
 * the number of tasks they would unblock.
 */
export class AgvMapPage extends Component {
    static template = xml`
        <div class="agv-settings"><div class="agv-set-inner">
            <header class="agv-page-head">
                <h1>库位对照</h1>
            </header>

            <t t-if="this.state.ready">
                <t t-if="this.state.waiting.length">
                    <h2 class="agv-set-label">等你对照</h2>
                    <section class="agv-set-group">
                        <button type="button" class="agv-set-row is-link is-two" t-foreach="this.state.waiting" t-as="w" t-key="w.location"
                                t-on-click="() => this.create(w)">
                            <span class="agv-row-dot is-bad"/>
                            <span class="agv-two">
                                <b t-out="w.location"/>
                                <small><t t-out="w.tasks"/> 张搬运单在等</small>
                            </span>
                            <span class="agv-row-act">对照</span>
                            <i class="oi" data-icon="chevron_right"/>
                        </button>
                    </section>
                    <p class="agv-set-foot">对照好之后，这些搬运单会自动重新派车。</p>
                </t>

                <t t-if="this.state.rows.length">
                    <h2 t-if="this.state.waiting.length" class="agv-set-label">已对照</h2>
                    <section class="agv-set-group">
                        <button type="button" class="agv-set-row is-link is-two agv-map-row" t-foreach="this.state.rows" t-as="r" t-key="r.id"
                                t-on-click="() => this.edit(r.id)">
                            <span class="agv-two">
                                <b t-out="r.name"/>
                                <small>
                                    <t t-out="r.parent or '顶层库位'"/>
                                    <t t-if="r.note"><span class="agv-sep">·</span><span class="agv-map-note" t-out="r.note"/></t>
                                </small>
                            </span>
                            <span class="agv-map-station" t-out="r.station"/>
                            <i class="oi" data-icon="chevron_right"/>
                        </button>
                        <button type="button" class="agv-set-row is-link agv-add-row" t-on-click="() => this.edit()">
                            <span>添加库位</span>
                        </button>
                    </section>
                    <p class="agv-set-foot">右边是车辆去的站点。车辆默认在这里装货、卸货；做别的动作时会单独写出来。</p>
                </t>

                <div t-if="!this.state.rows.length and !this.state.waiting.length" class="agv-page-empty">
                    <b>还没有库位对照</b>
                    <span>告诉车辆：仓库里的每个库位，在车队地图上是哪个站点。</span>
                    <button type="button" class="btn btn-primary" t-on-click="() => this.edit()">添加库位</button>
                </div>
            </t>
        </div></div>`;

    setup() {
        this.orm = useService("orm");
        this.action = useService("action");
        this.state = proxy({ ready: false, rows: [], waiting: [] });
        onWillStart(() => this.load());
    }

    async load() {
        const data = await this.orm.call("agv.location.map", "page_data", []);
        this.state.rows = data.rows;
        this.state.waiting = data.waiting;
        this.state.ready = true;
    }

    open(resId, context = {}) {
        this.action.doAction(
            {
                type: "ir.actions.act_window",
                name: "库位对照",
                res_model: "agv.location.map",
                res_id: resId || false,
                views: [[false, "form"]],
                target: "new",
                context,
            },
            { onClose: () => this.load() }
        );
    }

    edit(id) {
        this.open(id);
    }

    create(w) {
        this.open(false, { default_location_id: w.location_id || false, default_odoo_location: w.location });
    }
}

/**
 * 处理记录: what got stuck and how it ended, newest first, grouped by day.
 * Reads like a phone's activity log: reference + reason, then the outcome.
 */
export class AgvHistoryPage extends Component {
    static template = xml`
        <div class="agv-settings"><div class="agv-set-inner">
            <header class="agv-page-head">
                <h1>处理记录</h1>
                <div class="agv-seg" role="tablist">
                    <button type="button" role="tab" t-att-class="{ 'is-on': !this.state.onlyOpen }"
                            t-att-aria-selected="!this.state.onlyOpen" t-on-click="() => this.show(false)">全部</button>
                    <button type="button" role="tab" t-att-class="{ 'is-on': this.state.onlyOpen }"
                            t-att-aria-selected="this.state.onlyOpen" t-on-click="() => this.show(true)">
                        还没解决<t t-if="this.state.openCount"> <t t-out="this.state.openCount"/></t>
                    </button>
                </div>
            </header>

            <t t-if="this.state.ready">
                <t t-foreach="this.days" t-as="group" t-key="group.day">
                    <h2 class="agv-set-label" t-out="group.day"/>
                    <section class="agv-set-group">
                        <button type="button" class="agv-set-row is-link is-two" t-foreach="group.rows" t-as="r" t-key="r.id"
                                t-on-click="() => this.openTask(r.task_id)">
                            <span class="agv-row-dot" t-att-class="r.open ? 'is-bad' : 'is-ok'"/>
                            <span class="agv-two">
                                <b><t t-out="r.ref"/><span class="agv-sep">·</span><t t-out="r.reason"/></b>
                                <small t-att-class="{ 'is-open': r.open }" t-out="r.outcome"/>
                            </span>
                            <span class="agv-row-side" t-out="r.time"/>
                            <i class="oi" data-icon="chevron_right"/>
                        </button>
                    </section>
                </t>
                <button t-if="this.state.more" type="button" class="agv-link agv-page-more"
                        t-on-click="() => this.loadMore()">显示更早的记录</button>

                <div t-if="!this.state.rows.length" class="agv-page-empty">
                    <b t-out="this.state.onlyOpen ? '全部都解决了' : '还没有处理记录'"/>
                    <span>每次搬运单卡住和被处理的经过会记在这里。</span>
                </div>
            </t>
        </div></div>`;

    setup() {
        this.orm = useService("orm");
        this.action = useService("action");
        this.state = proxy({ ready: false, rows: [], more: false, onlyOpen: false, openCount: 0 });
        onWillStart(() => this.load());
    }

    get days() {
        const groups = [];
        for (const row of this.state.rows) {
            const last = groups[groups.length - 1];
            if (last && last.day === row.day) {
                last.rows.push(row);
            } else {
                groups.push({ day: row.day, rows: [row] });
            }
        }
        return groups;
    }

    async load(append = false) {
        const offset = append ? this.state.rows.length : 0;
        const data = await this.orm.call("agv.exception", "history_page", [this.state.onlyOpen, 60, offset]);
        this.state.rows = append ? [...this.state.rows, ...data.rows] : data.rows;
        this.state.more = data.more;
        this.state.openCount = data.open_count;
        this.state.ready = true;
    }

    loadMore() {
        return this.load(true);
    }

    show(onlyOpen) {
        this.state.onlyOpen = onlyOpen;
        return this.load();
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
}

registry.category("actions").add("odoo_agv.map_page", AgvMapPage);
registry.category("actions").add("odoo_agv.history_page", AgvHistoryPage);
