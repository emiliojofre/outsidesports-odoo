/** @odoo-module **/

import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { _t } from "@web/core/l10n/translation";
import { Component, onWillStart, useState } from "@odoo/owl";

export class UccDashboard extends Component {
    setup() {
        this.orm = useService("orm");
        this.action = useService("action");
        this.state = useState({ loading: true, data: null });
        onWillStart(async () => {
            this.state.data = await this.orm.call("ucc.connection", "get_dashboard_data", []);
            this.state.loading = false;
        });
    }

    // Bar-chart geometry for the orders trend, computed to scale for an inline SVG.
    get chart() {
        const data = this.state.data.orders_series;
        const W = 580, H = 200, L = 28, R = 10, T = 10, B = 26;
        const plotW = W - L - R, plotH = H - T - B;
        const peak = Math.max(1, ...data.map((d) => d.value));
        const maxV = peak % 2 === 0 ? peak : peak + 1; // even headroom for clean ticks
        const slot = plotW / data.length;
        const bw = Math.min(26, slot - 8);
        const bars = data.map((d, i) => {
            const cx = L + slot * i + slot / 2;
            const h = (d.value / maxV) * plotH;
            return {
                key: i, label: d.label.split(" ").pop(), value: d.value,
                x: cx - bw / 2, y: T + plotH - h, w: bw, h: h, cx,
                showLabel: i % 2 === 0,
            };
        });
        const ticks = [0, 0.5, 1].map((f) => ({
            y: T + plotH - f * plotH, v: Math.round(f * maxV),
        }));
        return { W, H, B, bars, ticks, baseY: T + plotH };
    }

    fmt(n) {
        return (n || 0).toLocaleString(undefined, { maximumFractionDigits: 0 });
    }

    flag(on) {
        return on ? _t("On") : _t("Off");
    }

    openJobs() {
        this.action.doAction("ucc_base.ucc_job_action");
    }

    openConnections() {
        this.action.doAction("ucc_base.ucc_connection_action");
    }
}

UccDashboard.template = "ucc_base.Dashboard";

registry.category("actions").add("ucc_dashboard", UccDashboard);
