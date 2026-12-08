/**
 * Pick stations and operations from the live fleet map instead of typing them.
 *
 *  agv_rcs_location  – a station name (char), grouped by station type
 *  agv_rcs_operation – an operation (char), limited to what the chosen station allows,
 *                      shown in plain words (装货 / 卸货 / 只到达 …)
 *
 * Both fall back to free text when the scheduler cannot be reached, so the
 * form is never blocked by the network.
 */
import { Component, onWillStart, proxy, t, useProps, xml } from "@odoo/owl";
import { registry } from "@web/core/registry";
import { SelectMenu } from "@web/core/select_menu/select_menu";
import { useService } from "@web/core/utils/hooks";
import { standardFieldProps } from "@web/views/fields/standard_field_props";

// one fetch per page load, shared by every field on the form
let mapPromise = null;
function loadMap(orm) {
    if (!mapPromise) {
        mapPromise = orm.call("agv.location.map", "rcs_locations", []).catch((error) => {
            mapPromise = null;
            return { ok: false, error: String(error), locations: [] };
        });
    }
    return mapPromise;
}

const fieldTemplate = xml`
    <t t-if="this.props.readonly">
        <span t-out="this.label"/>
    </t>
    <t t-elif="this.state.ok">
        <SelectMenu value="this.value" groups="this.groups" choices="this.flatChoices"
                    onSelect.bind="this.onSelect" placeholder="this.props.placeholder"
                    searchable="this.searchable" autoSort="false" required="true"
                    class="'agv-select'" togglerClass="'agv-select-toggle'"/>
        <div t-if="this.warning" class="agv-field-warn" t-out="this.warning"/>
    </t>
    <t t-else="">
        <input class="o_input" t-att-value="this.value or ''" t-att-placeholder="this.props.placeholder"
               t-on-change="(ev) => this.onSelect(ev.target.value)"/>
        <div t-if="this.state.loaded" class="agv-field-warn">读不到车队地图，可以先手动填写</div>
    </t>`;

class RcsBase extends Component {
    static components = { SelectMenu };
    static template = fieldTemplate;
    props = useProps({
        ...standardFieldProps,
        placeholder: t.string().optional(""),
        stationField: t.string().optional(""),
        prefer: t.string().optional(""),
    });

    setup() {
        this.orm = useService("orm");
        this.state = proxy({ ok: false, loaded: false, locations: [] });
        onWillStart(async () => {
            const data = await loadMap(this.orm);
            this.state.ok = data.ok;
            this.state.locations = data.locations || [];
            this.state.loaded = true;
        });
    }

    get value() {
        return this.props.record.data[this.props.name] || false;
    }
    get searchable() {
        return true;
    }
    get flatChoices() {
        return [];
    }
    get warning() {
        return "";
    }
    onSelect(value) {
        this.props.record.update({ [this.props.name]: value || false });
    }
}

const TYPE_LABELS = {
    "Transfer station": "中转站",
    "Recharge station": "充电站",
    "Working station": "工位",
    "Fire door": "防火门",
};

export class RcsLocationField extends RcsBase {
    get label() {
        return this.value || "";
    }
    get groups() {
        const byType = new Map();
        for (const loc of this.state.locations) {
            const key = TYPE_LABELS[loc.type] || loc.type || "其他";
            if (!byType.has(key)) {
                byType.set(key, []);
            }
            byType.get(key).push({ value: loc.name, label: loc.name });
        }
        return [...byType.entries()].map(([label, choices]) => ({ label, choices }));
    }
    get warning() {
        const value = this.value;
        if (value && !this.state.locations.some((l) => l.name === value)) {
            return `车队地图上没有「${value}」`;
        }
        return "";
    }
}

export class RcsOperationField extends RcsBase {
    get station() {
        const name = this.props.stationField ? this.props.record.data[this.props.stationField] : "";
        return this.state.locations.find((l) => l.name === name);
    }
    get operations() {
        return this.station ? this.station.operations : [{ value: "NOP", label: "只到达" }];
    }
    get label() {
        const op = this.operations.find((o) => o.value === this.value);
        return op ? op.label : this.value || "只到达";
    }
    get searchable() {
        return false;
    }
    get groups() {
        return [];
    }
    get flatChoices() {
        return this.operations.map((op) => ({ value: op.value, label: op.label }));
    }
    get warning() {
        if (this.station && this.value && !this.operations.some((o) => o.value === this.value)) {
            return `这个站点不支持「${this.value}」`;
        }
        return "";
    }
}

const extract = ({ placeholder, options }) => ({
    placeholder: placeholder || "",
    stationField: options.station_field || "",
    prefer: options.prefer || "",
});

registry.category("fields").add("agv_rcs_location", {
    component: RcsLocationField,
    supportedTypes: ["char"],
    extractProps: extract,
});
registry.category("fields").add("agv_rcs_operation", {
    component: RcsOperationField,
    supportedTypes: ["char"],
    extractProps: extract,
});
