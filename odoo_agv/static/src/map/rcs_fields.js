import { Component, onWillStart, proxy, t, useProps, xml } from "@odoo/owl";
import { _t } from "@web/core/l10n/translation";
import { registry } from "@web/core/registry";
import { SelectMenu } from "@web/core/select_menu/select_menu";
import { useService } from "@web/core/utils/hooks";
import { standardFieldProps } from "@web/views/fields/standard_field_props";

// Share a pending read across the fields on one form only. A new form
// must see a freshly published map and the current company's connector.
const pendingMaps = new WeakMap();
function loadMap(orm, record) {
    if (!pendingMaps.has(record)) {
        pendingMaps.set(record, orm.call("agv.location.map", "rcs_locations", [])
            .catch((error) => ({ ok: false, error: String(error), locations: [] }))
            .finally(() => pendingMaps.delete(record)));
    }
    return pendingMaps.get(record);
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
        <div t-if="this.state.loaded" class="agv-field-warn" t-out="this.noMapText"/>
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
            const data = await loadMap(this.orm, this.props.record);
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
    get noMapText() {
        return _t("Can't read the fleet map. You can type the value for now.");
    }
    onSelect(value) {
        this.props.record.update({ [this.props.name]: value || false });
    }
}

const TYPE_LABELS = {
    "Transfer station": () => _t("Transfer stations"),
    "Recharge station": () => _t("Charging stations"),
    "Working station": () => _t("Work stations"),
    "Fire door": () => _t("Fire doors"),
};

export class RcsLocationField extends RcsBase {
    get label() {
        return this.value || "";
    }
    get groups() {
        const byType = new Map();
        for (const loc of this.state.locations) {
            const key = TYPE_LABELS[loc.type]?.() || loc.type || _t("Other");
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
            return _t("The fleet map has no station “%s”", value);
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
        return this.station ? this.station.operations : [{ value: "NOP", label: _t("Arrive only") }];
    }
    get label() {
        const op = this.operations.find((o) => o.value === this.value);
        return op ? op.label : this.value || _t("Arrive only");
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
            return _t("This station doesn't support “%s”", this.value);
        }
        if (this.station && this.value === "NOP" && this.props.prefer
                && this.operations.some((op) => op.value === this.props.prefer)) {
            return _t("Arrive only does not confirm cargo handling. Check this choice before enabling automatic stock updates.");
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
