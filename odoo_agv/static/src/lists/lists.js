import { Component, onWillStart, proxy, xml } from "@odoo/owl";
import { _t } from "@web/core/l10n/translation";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";

export class AgvMapPage extends Component {
    static template = xml`
        <div class="agv-settings"><div class="agv-set-inner">
            <header class="agv-page-head">
                <h1 t-out="this.text.title"/>
            </header>

            <t t-if="this.state.ready">
                <t t-if="this.state.waiting.length">
                    <h2 class="agv-set-label" t-out="this.text.waiting"/>
                    <section class="agv-set-group">
                        <button type="button" class="agv-set-row is-link is-two" t-foreach="this.state.waiting" t-as="w" t-key="w.location_id || w.location"
                                t-on-click="() => this.create(w)">
                            <span class="agv-row-dot is-bad"/>
                            <span class="agv-two">
                                <b t-out="w.location"/>
                                <small t-out="this.waitingLabel(w.tasks)"/>
                            </span>
                            <span class="agv-row-act" t-out="this.text.map"/>
                            <i class="oi" data-icon="chevron_right"/>
                        </button>
                    </section>
                    <p class="agv-set-foot" t-out="this.state.autoDispatch ? this.text.waitingHint : this.text.manualHint"/>
                </t>

                <t t-if="this.state.rows.length">
                    <h2 t-if="this.state.waiting.length" class="agv-set-label" t-out="this.text.mapped"/>
                    <section class="agv-set-group">
                        <button type="button" class="agv-set-row is-link is-two agv-map-row" t-foreach="this.state.rows" t-as="r" t-key="r.id"
                                t-on-click="() => this.edit(r.id)">
                            <span class="agv-two">
                                <b t-out="r.name"/>
                                <small>
                                    <t t-out="r.parent or this.text.topLevel"/>
                                    <t t-if="r.note"><span class="agv-sep">·</span><span class="agv-map-note" t-out="r.note"/></t>
                                </small>
                            </span>
                            <span class="agv-map-station" t-out="r.station"/>
                            <i class="oi" data-icon="chevron_right"/>
                        </button>
                        <button type="button" class="agv-set-row is-link agv-add-row" t-on-click="() => this.edit()">
                            <span t-out="this.text.add"/>
                        </button>
                    </section>
                    <p class="agv-set-foot" t-out="this.text.mappedHint"/>
                </t>

                <div t-if="!this.state.rows.length and !this.state.waiting.length" class="agv-page-empty">
                    <b t-out="this.text.empty"/>
                    <span t-out="this.text.emptyHint"/>
                    <button type="button" class="btn btn-primary" t-on-click="() => this.edit()" t-out="this.text.add"/>
                </div>
            </t>
        </div></div>`;

    text = {
        title: _t("Location mapping"),
        waiting: _t("Waiting for a mapping"),
        map: _t("Map"),
        waitingHint: _t("Once mapped, these transport tasks are dispatched again on their own."),
        manualHint: _t("Auto-dispatch is off. Retry the tasks yourself after mapping."),
        mapped: _t("Mapped"),
        topLevel: _t("Top-level location"),
        add: _t("Add location"),
        mappedHint: _t("Each location shows its fleet station. Actions other than loading and unloading appear below the location."),
        empty: _t("No location mappings yet"),
        emptyHint: _t("Tell the vehicles which fleet station each warehouse location is."),
    };

    waitingLabel(count) {
        return count === 1 ? _t("1 transport task waiting") : _t("%s transport tasks waiting", count);
    }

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
        this.state.autoDispatch = data.auto_dispatch;
        this.state.ready = true;
    }

    open(resId, context = {}) {
        this.action.doAction(
            {
                type: "ir.actions.act_window",
                name: _t("Location mapping"),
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

export class AgvHistoryPage extends Component {
    static template = xml`
        <div class="agv-settings"><div class="agv-set-inner">
            <header class="agv-page-head">
                <h1 t-out="this.text.title"/>
                <div class="agv-seg" role="tablist">
                    <button type="button" role="tab" t-att-class="{ 'is-on': !this.state.onlyOpen }"
                            t-att-aria-selected="!this.state.onlyOpen" t-on-click="() => this.show(false)" t-out="this.text.all"/>
                    <button type="button" role="tab" t-att-class="{ 'is-on': this.state.onlyOpen }"
                            t-att-aria-selected="this.state.onlyOpen" t-on-click="() => this.show(true)">
                        <t t-out="this.text.open"/><t t-if="this.state.openCount"> <t t-out="this.state.openCount"/></t>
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
                        t-on-click="() => this.loadMore()" t-out="this.text.more"/>

                <div t-if="!this.state.rows.length" class="agv-page-empty">
                    <b t-out="this.state.onlyOpen ? this.text.allResolved : this.text.empty"/>
                    <span t-out="this.text.emptyHint"/>
                </div>
            </t>
        </div></div>`;

    text = {
        title: _t("Issue history"),
        all: _t("All"),
        open: _t("Not resolved"),
        more: _t("Show earlier"),
        allResolved: _t("Everything is resolved"),
        empty: _t("No issue history yet"),
        emptyHint: _t("Every time a transport task gets stuck and is handled, it's recorded here."),
    };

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
