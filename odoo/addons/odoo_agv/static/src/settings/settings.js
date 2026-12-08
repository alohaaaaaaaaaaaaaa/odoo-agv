import { Component, onWillStart, onWillUnmount, proxy, xml } from "@odoo/owl";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";

const SAVE_DELAY_MS = 700;

/**
 * 设置: a short grouped list, like a phone's settings.
 *   - one status line at the top, nothing else shouts
 *   - every change saves itself; the connection is checked again after it
 *   - explanations live in one quiet line under each group
 */
export class AgvSettings extends Component {
    static template = xml`
        <div class="agv-settings"><div class="agv-set-inner">
            <header class="agv-set-head">
                <h1>设置</h1>
            </header>

            <t t-if="this.state.ready">
                <section class="agv-set-status" t-att-data-tone="this.state.status.tone">
                    <span class="agv-set-dot"/>
                    <span class="agv-set-status-text">
                        <b t-out="this.state.checking ? '正在检查…' : this.state.status.text"/>
                        <span t-if="this.state.status.detail and !this.state.checking" t-out="this.state.status.detail"/>
                    </span>
                    <button type="button" class="agv-link" t-att-disabled="this.state.checking or !this.state.values.rcs_url"
                            t-on-click="() => this.check()">重新检查</button>
                </section>

                <h2 class="agv-set-label">调度系统</h2>
                <section class="agv-set-group">
                    <label class="agv-set-row">
                        <span>地址</span>
                        <input type="url" autocomplete="off" spellcheck="false" placeholder="https://rcs.example.com"
                               t-att-value="this.state.values.rcs_url"
                               t-on-input="(ev) => this.edit('rcs_url', ev.target.value)"
                               t-on-change="() => this.flush()"/>
                    </label>
                    <label class="agv-set-row">
                        <span>账号</span>
                        <input type="text" autocomplete="off" spellcheck="false" placeholder="odoo"
                               t-att-value="this.state.values.rcs_user"
                               t-on-input="(ev) => this.edit('rcs_user', ev.target.value)"
                               t-on-change="() => this.flush()"/>
                    </label>
                    <label class="agv-set-row">
                        <span>密码</span>
                        <input type="password" autocomplete="new-password"
                               t-att-placeholder="this.state.values.has_password ? '已保存' : '必填'"
                               t-att-value="this.state.password"
                               t-on-input="(ev) => this.editPassword(ev.target.value)"
                               t-on-change="() => this.flush()"/>
                    </label>
                    <label class="agv-set-row">
                        <span>现场编码</span>
                        <input type="text" autocomplete="off" spellcheck="false" placeholder="可选"
                               t-att-value="this.state.values.site_code"
                               t-on-input="(ev) => this.edit('site_code', ev.target.value)"
                               t-on-change="() => this.flush()"/>
                    </label>
                </section>
                <p class="agv-set-foot">建议在调度系统里为 Odoo 单独建一个能下单的账号。只有一个现场时，现场编码留空。</p>

                <h2 class="agv-set-label">自动化</h2>
                <section class="agv-set-group">
                    <label class="agv-set-row">
                        <span>自动派车</span>
                        <input type="checkbox" role="switch" class="agv-switch"
                               t-att-checked="this.state.values.auto_dispatch"
                               t-on-change="(ev) => this.toggle('auto_dispatch', ev.target.checked)"/>
                    </label>
                    <label class="agv-set-row">
                        <span>送达后更新库存</span>
                        <input type="checkbox" role="switch" class="agv-switch"
                               t-att-checked="this.state.values.posting_enabled"
                               t-on-change="(ev) => this.toggle('posting_enabled', ev.target.checked)"/>
                    </label>
                </section>
                <p class="agv-set-foot">
                    <t t-if="this.state.values.auto_dispatch">库存单据备好货后，自动交给车辆搬运。</t>
                    <t t-else="">新的搬运单不会自动派车，可以在搬运单上手动派车。已派出的会继续完成。</t>
                    <t t-if="!this.state.values.posting_enabled"> 送达后需要在库存里手动完成单据。</t>
                    单据一就绪马上派车。
                </p>

                <h2 class="agv-set-label">调度系统通知</h2>
                <section class="agv-set-group">
                    <label class="agv-set-row">
                        <span>Odoo 地址</span>
                        <input type="url" autocomplete="off" spellcheck="false"
                               t-att-placeholder="this.state.values.webhook.url.replace('/odoo_agv/rcs/webhook', '')"
                               t-att-value="this.state.values.odoo_url"
                               t-on-input="(ev) => this.edit('odoo_url', ev.target.value)"
                               t-on-change="() => this.flush()"/>
                    </label>
                    <div class="agv-set-row">
                        <span>密钥</span>
                        <code class="agv-set-code" t-out="this.state.showSecret ? this.state.values.webhook.secret : '••••••••••••'"/>
                        <button type="button" class="agv-link" t-on-click="() => this.state.showSecret = !this.state.showSecret"
                                t-out="this.state.showSecret ? '隐藏' : '显示'"/>
                    </div>
                    <button type="button" class="agv-set-row is-link agv-add-row" t-on-click="() => this.copyWebhook()">
                        <span t-out="this.state.copied ? '已复制' : '复制调度系统配置'"/>
                    </button>
                </section>
                <p class="agv-set-foot">
                    Odoo 地址填调度系统能访问到的地址，然后把复制的内容填到调度系统的 <code>ORDER_WEBHOOKS</code>。
                    配好后，车一送到库存马上更新；没配也能用，每分钟会自动查一次。
                    <button type="button" class="agv-link agv-inline" t-on-click="() => this.newSecret()">换一个密钥</button>
                </p>

                <h2 class="agv-set-label">更多</h2>
                <section class="agv-set-group">
                    <button type="button" class="agv-set-row is-link" t-on-click="() => this.open('odoo_agv.action_agv_location_map_page')">
                        <span>库位对照</span>
                        <i class="oi" data-icon="chevron_right"/>
                    </button>
                    <button type="button" class="agv-set-row is-link" t-on-click="() => this.open('odoo_agv.action_agv_exception_history_page')">
                        <span>处理记录</span>
                        <i class="oi" data-icon="chevron_right"/>
                    </button>
                </section>

                <p class="agv-set-saved" t-att-class="{ 'is-on': this.state.saved }">已保存</p>
            </t>
        </div></div>`;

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
        // keep what the user is typing; take the rest from the server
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
            window.prompt("复制下面这行", line);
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
