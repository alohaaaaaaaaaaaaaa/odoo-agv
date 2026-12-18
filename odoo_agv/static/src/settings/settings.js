import { Component, onWillStart, onWillUnmount, proxy, xml } from "@odoo/owl";
import { _t } from "@web/core/l10n/translation";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";

const SAVE_DELAY_MS = 700;

export class AgvSettings extends Component {
    static template = xml`
        <div class="agv-settings"><div class="agv-set-inner">
            <header class="agv-set-head">
                <h1 t-out="this.text.title"/>
            </header>

            <t t-if="this.state.ready">
                <section class="agv-set-status" t-att-data-tone="this.state.status.tone">
                    <span class="agv-set-dot"/>
                    <span class="agv-set-status-text">
                        <b t-out="this.state.checking ? this.text.checking : this.state.status.text"/>
                        <span t-if="this.state.status.detail and !this.state.checking" t-out="this.state.status.detail"/>
                    </span>
                    <button type="button" class="agv-link" t-att-disabled="this.state.checking or !this.state.values.rcs_url"
                            t-on-click="() => this.check()" t-out="this.text.recheck"/>
                </section>

                <h2 class="agv-set-label" t-out="this.text.dispatchSystem"/>
                <section class="agv-set-group">
                    <label class="agv-set-row">
                        <span t-out="this.text.address"/>
                        <input type="url" autocomplete="off" spellcheck="false" placeholder="https://rcs.example.com"
                               t-att-value="this.state.values.rcs_url"
                               t-on-input="(ev) => this.edit('rcs_url', ev.target.value)"
                               t-on-change="() => this.flush()"/>
                    </label>
                    <label class="agv-set-row">
                        <span t-out="this.text.account"/>
                        <input type="text" autocomplete="off" spellcheck="false" placeholder="odoo"
                               t-att-value="this.state.values.rcs_user"
                               t-on-input="(ev) => this.edit('rcs_user', ev.target.value)"
                               t-on-change="() => this.flush()"/>
                    </label>
                    <label class="agv-set-row">
                        <span t-out="this.text.password"/>
                        <input type="password" autocomplete="new-password"
                               t-att-placeholder="this.state.values.has_password ? this.text.saved : this.text.required"
                               t-att-value="this.state.password"
                               t-on-input="(ev) => this.editPassword(ev.target.value)"
                               t-on-change="() => this.flush()"/>
                    </label>
                    <label class="agv-set-row">
                        <span t-out="this.text.siteCode"/>
                        <input type="text" autocomplete="off" spellcheck="false" t-att-placeholder="this.text.optional"
                               t-att-value="this.state.values.site_code"
                               t-on-input="(ev) => this.edit('site_code', ev.target.value)"
                               t-on-change="() => this.flush()"/>
                    </label>
                </section>
                <p class="agv-set-foot" t-out="this.text.accountHint"/>

                <h2 class="agv-set-label" t-out="this.text.automation"/>
                <section class="agv-set-group">
                    <label class="agv-set-row">
                        <span t-out="this.text.autoDispatch"/>
                        <input type="checkbox" role="switch" class="agv-switch"
                               t-att-checked="this.state.values.auto_dispatch"
                               t-on-change="(ev) => this.toggle('auto_dispatch', ev.target.checked)"/>
                    </label>
                    <label class="agv-set-row">
                        <span t-out="this.text.posting"/>
                        <input type="checkbox" role="switch" class="agv-switch"
                               t-att-checked="this.state.values.posting_enabled"
                               t-on-change="(ev) => this.toggle('posting_enabled', ev.target.checked)"/>
                    </label>
                    <label class="agv-set-row">
                        <span t-out="this.text.maxLoad"/>
                        <input type="number" inputmode="decimal" min="0" step="0.1" placeholder="0"
                               t-att-value="this.state.values.max_load_kg"
                               t-on-input="(ev) => this.edit('max_load_kg', ev.target.value)"
                               t-on-change="() => this.flush()"/>
                    </label>
                </section>
                <p class="agv-set-foot" t-out="this.automationHint"/>

                <h2 class="agv-set-label" t-out="this.text.notifications"/>
                <section class="agv-set-group">
                    <label class="agv-set-row">
                        <span t-out="this.text.odooAddress"/>
                        <input type="url" autocomplete="off" spellcheck="false"
                               t-att-placeholder="this.state.values.webhook.url.replace('/odoo_agv/rcs/webhook', '')"
                               t-att-value="this.state.values.odoo_url"
                               t-on-input="(ev) => this.edit('odoo_url', ev.target.value)"
                               t-on-change="() => this.flush()"/>
                    </label>
                    <div class="agv-set-row">
                        <span t-out="this.text.secret"/>
                        <code class="agv-set-code" t-out="this.state.showSecret ? this.state.values.webhook.secret : '••••••••••••'"/>
                        <button type="button" class="agv-link" t-on-click="() => this.state.showSecret = !this.state.showSecret"
                                t-out="this.state.showSecret ? this.text.hide : this.text.show"/>
                    </div>
                    <button type="button" class="agv-set-row is-link agv-add-row" t-on-click="() => this.copyWebhook()">
                        <span t-out="this.state.copied ? this.text.copied : this.text.copy"/>
                    </button>
                </section>
                <p class="agv-set-foot">
                    <t t-out="this.text.webhookHint1"/> <code>ORDER_WEBHOOKS</code><t t-out="this.text.webhookHint2"/>
                    <button type="button" class="agv-link agv-inline" t-on-click="() => this.newSecret()" t-out="this.text.newSecret"/>
                </p>

                <h2 class="agv-set-label" t-out="this.text.more"/>
                <section class="agv-set-group">
                    <button type="button" class="agv-set-row is-link" t-on-click="() => this.open('odoo_agv.action_agv_location_map_page')">
                        <span t-out="this.text.mapping"/>
                        <i class="oi" data-icon="chevron_right"/>
                    </button>
                    <button type="button" class="agv-set-row is-link" t-on-click="() => this.open('odoo_agv.action_agv_exception_history_page')">
                        <span t-out="this.text.history"/>
                        <i class="oi" data-icon="chevron_right"/>
                    </button>
                </section>

                <p class="agv-set-saved" t-att-class="{ 'is-on': this.state.saved }" t-out="this.text.savedToast"/>
            </t>
        </div></div>`;

    text = {
        title: _t("Settings"),
        checking: _t("Checking…"),
        recheck: _t("Check again"),
        dispatchSystem: _t("Dispatch system"),
        address: _t("Address"),
        account: _t("Account"),
        password: _t("Password"),
        saved: _t("Saved"),
        required: _t("Required"),
        siteCode: _t("Site code"),
        optional: _t("Optional"),
        accountHint: _t("Create an account in the dispatch system just for Odoo, with permission to create orders. Leave the site code empty if there is only one site."),
        automation: _t("Automation"),
        autoDispatch: _t("Auto-dispatch"),
        posting: _t("Update stock on delivery"),
        maxLoad: _t("Max load per trip (kg)"),
        notifications: _t("Dispatch system notifications"),
        odooAddress: _t("Odoo address"),
        secret: _t("Secret"),
        hide: _t("Hide"),
        show: _t("Show"),
        copied: _t("Copied"),
        copy: _t("Copy dispatch system setting"),
        webhookHint1: _t("Enter an Odoo address the dispatch system can reach, then paste the copied line into the dispatch system's"),
        webhookHint2: _t(". With it, stock updates as soon as a vehicle delivers. Without it, things still work and are checked every minute."),
        newSecret: _t("New secret"),
        more: _t("More"),
        mapping: _t("Location mapping"),
        history: _t("Issue history"),
        savedToast: _t("Saved"),
    };

    get automationHint() {
        const v = this.state.values;
        const parts = [
            v.auto_dispatch
                ? _t("Ready stock transfers go to vehicles on their own, as soon as they are ready.")
                : _t("New transport tasks aren't dispatched on their own; dispatch them from the task. Tasks already on their way finish."),
        ];
        if (!v.posting_enabled) {
            parts.push(_t("After delivery, validate the transfer in Inventory yourself."));
        }
        parts.push(_t("Maximum load per trip (kg). 0 means no limit; it is a guard per trip, not a per-vehicle capacity."));
        return parts.join(" ");
    }

    setup() {
        this.orm = useService("orm");
        this.action = useService("action");
        this.state = proxy({
            ready: false,
            checking: false,
            saved: false,
            values: {},
            password: "",
            copied: false,
            showSecret: false,
            status: { tone: "off", text: "", detail: "" },
        });
        this.pending = {};
        onWillStart(async () => this.apply(await this.orm.call("agv.settings", "load", [])));
        onWillUnmount(() => this.flush());
    }

    apply(data) {
        const { status, ...values } = data;
        this.state.values = values;
        this.state.status = status;
        this.state.ready = true;
    }

    edit(key, value) {
        this.state.values[key] = value;
        this.pending[key] = value;
        this.schedule();
    }

    editPassword(value) {
        this.state.password = value;
        this.pending.password = value;
        this.schedule();
    }

    toggle(key, value) {
        this.state.values[key] = value;
        this.pending[key] = value;
        this.flush();
    }

    schedule() {
        clearTimeout(this.timer);
        this.timer = setTimeout(() => this.flush(), SAVE_DELAY_MS);
    }

    async flush() {
        clearTimeout(this.timer);
        if (!Object.keys(this.pending).length) {
            return;
        }
        const changes = this.pending;
        this.pending = {};
        const connection = ["rcs_url", "rcs_user", "password", "site_code"].some((k) => k in changes);
        const data = await this.orm.call("agv.settings", "save", [changes]);
        if ("password" in changes) {
            this.state.password = "";
        }

        const typing = Object.keys(this.pending);
        const { status, ...values } = data;
        for (const key of typing) {
            values[key] = this.state.values[key];
        }
        this.state.values = values;
        this.state.status = status;
        this.state.saved = true;
        clearTimeout(this.savedTimer);
        this.savedTimer = setTimeout(() => (this.state.saved = false), 1500);
        if (connection && values.rcs_url && values.rcs_user && values.has_password) {
            await this.check();
        }
    }

    async check() {
        this.state.checking = true;
        try {
            this.apply(await this.orm.call("agv.settings", "test", []));
        } finally {
            this.state.checking = false;
        }
    }

    async copyWebhook() {
        const line = this.state.values.webhook.line;
        try {
            await navigator.clipboard.writeText(line);
        } catch {
            window.prompt(_t("Copy this line"), line);
        }
        this.state.copied = true;
        setTimeout(() => (this.state.copied = false), 1500);
    }

    async newSecret() {
        this.apply(await this.orm.call("agv.settings", "new_webhook_secret", []));
    }

    open(xmlid) {
        this.action.doAction(xmlid);
    }
}

registry.category("actions").add("odoo_agv.settings", AgvSettings);
