/* NexusCore Business Intelligence Dashboard — 9-View Product UI (Simulated Demo) */
(() => {
  "use strict";

  const VIEW_META = {
    home: {
      title: "Home",
      subtitle: "Building operating status, top priority issue, and recommended next actions",
    },
    actions: {
      title: "Actions",
      subtitle: "Prioritized operational issues with evidence and recommended next steps",
    },
    energy: {
      title: "Energy",
      subtitle: "Building power demand, reset-safe consumption, and unoccupied energy usage",
    },
    spaces: {
      title: "Spaces & Comfort",
      subtitle: "Building and room conditions, indoor climate, and space occupancy",
    },
    devices: {
      title: "Devices & Handover",
      subtitle: "Device reporting issues, troubleshooting, and project handover readiness",
    },
    ask: {
      title: "Ask NexusCore",
      subtitle: "Evidence-grounded operational answers from verified read-only building telemetry (Simulated Demo)",
    },
    "eng-trust": {
      title: "Pipeline & Data Trust",
      subtitle: "Engineering & Data — Ingestion health, lag percentiles, and quarantine ledger",
    },
    "eng-export": {
      title: "Data Export",
      subtitle: "Engineering & Data — Bounded read-only CSV and JSON telemetry export",
    },
    "eng-contracts": {
      title: "System & AI Contracts",
      subtitle: "Engineering & Data — Read-only agent tool contracts and AI governance boundaries",
    },
  };

  const state = {
    activeView: "home",
    spacesSubTab: "operations",
    devicesSubTab: "assets",
    buildingId: "",
    hours: 2,
    threshold: 30,
    autoRefresh: true,
    timer: null,
    overviewTrendMetric: "power",
    energyStream: "all",
    assetFreshness: "",
    assetDeviceType: "",
    assetSearch: "",
    assetPage: 1,
    commissioningFilter: "all",
    exportFormat: "csv",
    exportHours: 24,
    exportLimit: 500,
    exportDeviceType: "",
    exportPreviewMsg: "",
    impactCategory: "",
    selectedRoomId: "",
    roomSearch: "",
    roomTypeFilter: "",
    aiCategory: "",
    selectedQuestionId: "exec-readiness-posture",
    askQuestion: "",
    askLoading: false,
    askError: "",
    askResponse: null,
    refreshSeq: 0,
    refreshInFlight: false,
    refreshController: null,
    lastError: "",
    lastOperationalUpdatedAt: null,
    lastScopeKey: "",
    aiPreviewSeq: 0,
    aiPreview: null,
    aiLoading: false,
    drawerDeviceId: null,
    drawerData: null,
    drawerLoading: false,
    drawerError: "",
    data: {
      overview: null,
      impact: null,
      trends: null,
      devices: null,
      quarantine: null,
      commissioning: null,
      aiCatalog: null,
    },
  };

  function esc(val) {
    if (val === null || val === undefined) return "—";
    return String(val)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function fmtNum(val, suffix = "", digits = 1) {
    if (val === null || val === undefined || Number.isNaN(Number(val))) return "—";
    return `${Number(val).toFixed(digits)}${suffix}`;
  }

  function fmtKw(watts) {
    if (watts === null || watts === undefined) return "—";
    const w = Number(watts);
    return w >= 1000 ? `${(w / 1000).toFixed(2)} kW` : `${w.toFixed(0)} W`;
  }

  function fmtWatts(watts) {
    if (watts === null || watts === undefined || Number.isNaN(Number(watts))) return "—";
    const w = Number(watts);
    return `${w.toLocaleString("en-US", { maximumFractionDigits: w >= 100 ? 0 : 1 })} W`;
  }

  function fmtTimeShort(iso) {
    if (!iso) return "—";
    const d = new Date(iso);
    return Number.isNaN(d.getTime()) ? esc(iso) : d.toISOString().slice(11, 19) + "Z";
  }

  function fmtAge(sec) {
    if (sec === null || sec === undefined) return "Never";
    const n = Number(sec);
    if (n < 0) return `${n.toFixed(0)}s (future)`;
    if (n < 60) return `${n.toFixed(0)}s`;
    if (n < 3600) return `${(n / 60).toFixed(1)}m`;
    return `${(n / 3600).toFixed(1)}h`;
  }

  function sevBadge(sev) {
    const map = {
      critical: "badge-rose",
      high: "badge-amber",
      medium: "badge-cyan",
      info: "badge-emerald",
    };
    return `<span class="badge ${map[sev] || "badge-slate"}">${esc(sev).toUpperCase()}</span>`;
  }

  function humanizeDeviceType(deviceType) {
    const map = {
      energy_meter: "Energy Meter",
      environmental_sensor: "Environmental Sensor",
      hvac: "HVAC",
      occupancy_sensor: "Occupancy Sensor",
      smart_lighting: "Smart Lighting",
    };
    return map[deviceType] || String(deviceType || "Unknown");
  }

  function humanizeRoomType(roomType) {
    const map = {
      office: "Office",
      meeting_room: "Meeting Room",
      corridor: "Corridor",
      equipment_room: "Equipment Room",
      server_room: "Server Room",
    };
    return map[roomType] || String(roomType || "Unknown");
  }

  function freshnessLabel(status) {
    const map = {
      fresh: "Fresh",
      stale: "Stale",
      never_seen: "Never connected",
      clock_anomaly: "Clock sync issue",
    };
    return map[status] || String(status || "Unknown");
  }

  function freshnessBadge(status) {
    const clsMap = {
      fresh: "badge-emerald",
      stale: "badge-amber",
      never_seen: "badge-rose",
      clock_anomaly: "badge-violet",
    };
    const cls = clsMap[status] || "badge-slate";
    return `<span class="badge ${cls}">${esc(freshnessLabel(status))}</span>`;
  }

  function renderReadinessGauge(readiness) {
    const score = Number(readiness.score || 0);
    const radius = 46;
    const circ = 2 * Math.PI * radius;
    const offset = circ * (1 - Math.max(0, Math.min(100, score)) / 100);
    const stroke =
      score >= 85 ? "#10b981" : score >= 70 ? "#f59e0b" : "#f43f5e";
    return `
      <div class="gauge-box">
        <svg viewBox="0 0 116 116" width="116" height="116" aria-label="Operational Readiness Score ${score}">
          <circle cx="58" cy="58" r="${radius}" fill="none" stroke="#1e2d4a" stroke-width="10"></circle>
          <circle cx="58" cy="58" r="${radius}" fill="none" stroke="${stroke}" stroke-width="10"
            stroke-linecap="round" stroke-dasharray="${circ.toFixed(2)}"
            stroke-dashoffset="${offset.toFixed(2)}" transform="rotate(-90 58 58)"></circle>
        </svg>
        <div class="gauge-center">
          <span class="gauge-score num">${score.toFixed(0)}</span>
          <span class="gauge-caption">/ 100</span>
        </div>
      </div>
    `;
  }

  function renderSvgLineChart(series, lines, unitLabel, opts = {}) {
    if (!series || series.length < 2) {
      return `<div class="empty-state">Collecting enough time-bucketed samples for trend visualization…</div>`;
    }
    const W = 680;
    const H = 200;
    const padL = 52;
    const padR = 16;
    const padT = 14;
    const padB = 28;
    const innerW = W - padL - padR;
    const innerH = H - padT - padB;

    const allVals = [];
    for (const pt of series) {
      for (const ln of lines) {
        const v = pt[ln.key];
        if (v !== null && v !== undefined && Number.isFinite(Number(v))) {
          allVals.push(Number(v));
        }
      }
    }
    if (!allVals.length) {
      return `<div class="empty-state">No numeric readings in the selected window for this metric.</div>`;
    }

    const hasYMin = typeof opts.yMin === "number" && Number.isFinite(opts.yMin);
    const hasYMax = typeof opts.yMax === "number" && Number.isFinite(opts.yMax);

    let minV = Math.min(...allVals);
    let maxV = Math.max(...allVals);
    if (hasYMin || hasYMax) {
      if (hasYMin) minV = opts.yMin;
      if (hasYMax) maxV = opts.yMax;
      if (hasYMin && !hasYMax && maxV > minV) {
        maxV = maxV + (maxV - minV) * 0.1;
      }
      if (maxV <= minV) maxV = minV + 1;
    } else if (minV === maxV) {
      minV = Math.max(0, minV - 1);
      maxV = maxV + 1;
    } else {
      const span = maxV - minV;
      minV = Math.max(0, minV - span * 0.1);
      maxV = maxV + span * 0.1;
    }

    const xOf = (i) => padL + (i / (series.length - 1)) * innerW;
    const yOf = (v) => {
      const clamped = Math.max(minV, Math.min(maxV, v));
      return padT + innerH - ((clamped - minV) / (maxV - minV)) * innerH;
    };

    let gridSvg = "";
    for (let g = 0; g <= 3; g++) {
      const ratio = g / 3;
      const y = padT + innerH * ratio;
      const val = maxV - (maxV - minV) * ratio;
      gridSvg += `<line x1="${padL}" y1="${y.toFixed(1)}" x2="${W - padR}" y2="${y.toFixed(1)}" stroke="rgba(255,255,255,0.08)" stroke-dasharray="3 3" />`;
      gridSvg += `<text x="${padL - 8}" y="${(y + 4).toFixed(1)}" text-anchor="end" fill="#7d889e" font-size="10.5">${val.toFixed(maxV >= 100 ? 0 : 1)}</text>`;
    }

    const xTicks = [0, Math.floor((series.length - 1) / 2), series.length - 1];
    let xSvg = "";
    for (const idx of xTicks) {
      const x = xOf(idx);
      const label = fmtTimeShort(series[idx].timestamp).slice(0, 5);
      xSvg += `<text x="${x.toFixed(1)}" y="${H - 6}" text-anchor="middle" fill="#7d889e" font-size="10.5">${esc(label)}</text>`;
    }

    let pathsSvg = "";
    for (const ln of lines) {
      const pts = [];
      for (let i = 0; i < series.length; i++) {
        const v = series[i][ln.key];
        if (v !== null && v !== undefined && Number.isFinite(Number(v))) {
          pts.push(`${xOf(i).toFixed(1)},${yOf(Number(v)).toFixed(1)}`);
        }
      }
      if (pts.length >= 2) {
        pathsSvg += `<polyline fill="none" stroke="${ln.color}" stroke-width="2.2" stroke-linejoin="round" stroke-linecap="round" points="${pts.join(" ")}" />`;
      }
    }

    const legend = lines
      .map(
        (ln) =>
          `<span class="legend-item"><span class="legend-swatch" style="background:${ln.color}"></span>${esc(ln.label)}</span>`
      )
      .join("");

    return `
      <svg viewBox="0 0 ${W} ${H}" width="100%" height="205" role="img" aria-label="${esc(unitLabel)} trend chart">
        ${gridSvg}
        ${pathsSvg}
        ${xSvg}
        <text x="${padL}" y="11" fill="#7d889e" font-size="10">${esc(unitLabel)}</text>
      </svg>
      <div class="chart-legend">${legend}</div>
    `;
  }

  function _silentFilterValue() {
    const fleet = state.data.overview && state.data.overview.fleet;
    if (!fleet) return "stale";
    if (fleet.stale > 0) return "stale";
    if (fleet.never_seen > 0) return "never_seen";
    if (fleet.clock_anomaly > 0) return "clock_anomaly";
    return "";
  }

  function _normalizeActionsList() {
    const imp = state.data.impact;
    const ov = state.data.overview;
    const comm = state.data.commissioning;

    let rawItems = [];
    let usingFallback = false;

    if (imp && Array.isArray(imp.decisions)) {
      rawItems = imp.decisions;
    } else if (ov && Array.isArray(ov.insights)) {
      usingFallback = true;
      rawItems = ov.insights.map((ins) => {
        const idMap = {
          "server-room-thermal": ["impact-server-thermal", "thermal_risk"],
          "unoccupied-energy-waste": ["impact-unoccupied-energy", "energy_waste"],
          "stale-devices": ["impact-asset-visibility", "asset_reliability"],
          "never-seen-devices": ["impact-asset-visibility", "asset_reliability"],
          "clock-anomaly-devices": ["impact-asset-visibility", "asset_reliability"],
          "quarantine-incidents": ["impact-data-quality", "data_integrity"],
        };
        const [mappedId, mappedCat] = idMap[ins.id] || [ins.id, "operational"];
        return {
          id: mappedId,
          category: mappedCat,
          severity: ins.severity === "high" ? "high" : ins.severity === "medium" ? "medium" : "info",
          title: ins.title,
          business_impact: ins.summary,
          evidence: (ins.examples || []).join(", ") || "Derived from live overview telemetry.",
          recommended_action: ins.recommended_action,
          quantified_load_w: null,
          financial_savings_note:
            "Not estimated — utility tariff schedule and maintenance cost rates are not configured.",
          confidence_basis: "Deterministic overview rule fallback — non-AI",
        };
      });
    }

    const sevRank = { critical: 0, high: 1, medium: 2, info: 3 };
    const sorted = [...rawItems].sort(
      (a, b) => (sevRank[a.severity] ?? 9) - (sevRank[b.severity] ?? 9)
    );

    const enriched = sorted.map((d) => {
      const id = d.id || "";
      const fleet = ov ? ov.fleet : null;
      const thermal = imp ? imp.thermal_summary : null;
      const waste = imp ? imp.waste_summary : null;
      const envHvac = imp ? imp.environment_hvac : null;
      const occCov = imp ? imp.occupancy_coverage : null;
      const ingHealth = imp ? imp.ingestion_health : null;

      if (id === "impact-server-thermal") {
        const rooms = (thermal && thermal.server_exceedance_rooms) || [];
        const whereText = rooms.length
          ? rooms.map((r) => `${r.room_name} (${r.building_name} · ${r.avg_temp_c}°C)`).join(", ")
          : d.evidence || "Server room(s) in current building scope";
        const extra = [];
        if (envHvac && envHvac.hvac_cooling_duty_pct !== null && envHvac.hvac_cooling_duty_pct !== undefined) {
          extra.push(`HVAC cooling duty cycle: ${envHvac.hvac_cooling_duty_pct}%`);
        }
        return {
          ...d,
          classification: "Operational Anomaly",
          classificationBadge: "badge-rose",
          isNotice: false,
          filterGroup: "climate_energy",
          plainTitle: "Server room is running above its 22.0°C safe limit",
          whatHappened: rooms.length
            ? `${rooms.length} server room(s) measured at or above the 22.0°C operating limit.`
            : d.title,
          where: whereText,
          whyItMatters: d.business_impact,
          nextStep: d.recommended_action,
          unknown:
            "Whether cooling equipment has a mechanical fault is unknown — no hardware fault or maintenance records exist in simulated POC telemetry.",
          technicalDetails: [
            `Verified readings: ${d.evidence}`,
            ...extra,
            `Rule basis: ${d.confidence_basis}`,
            `Financial note: ${d.financial_savings_note}`,
          ],
          ctaLabel: "Inspect spaces →",
          goto: "spaces",
          subTab: "environment",
        };
      }

      if (id === "impact-unoccupied-energy") {
        const rooms = (waste && waste.rooms) || [];
        const whereText = rooms.length
          ? rooms.map((r) => `${r.room_name} (${r.building_name} · ${fmtKw(r.total_avoidable_load_w)})`).join(", ")
          : d.evidence || "Vacant room(s) in current scope";
        const devs = rooms.flatMap((r) => r.active_devices || []);
        return {
          ...d,
          classification: "Operational Anomaly",
          classificationBadge: "badge-amber",
          isNotice: false,
          filterGroup: "climate_energy",
          plainTitle: "Empty rooms are drawing active HVAC or lighting power",
          whatHappened: waste
            ? `${waste.affected_rooms_count} unoccupied room(s) are drawing ${fmtKw(waste.total_avoidable_load_w)} combined HVAC and lighting load.`
            : d.business_impact,
          where: whereText,
          whyItMatters:
            "Conditioning or lighting unoccupied rooms wastes electrical load (financial cost is not estimated).",
          nextStep: d.recommended_action,
          unknown:
            "Financial cost impact is unknown (utility tariffs are not configured), and occupancy sensors may not detect a stationary occupant.",
          technicalDetails: [
            `Verified readings: ${d.evidence}`,
            devs.length ? `Active devices flagged: ${devs.join(", ")}` : null,
            `Rule basis: ${d.confidence_basis}`,
            `Financial note: ${d.financial_savings_note}`,
          ].filter(Boolean),
          ctaLabel: "View energy →",
          goto: "energy",
        };
      }

      if (id === "impact-asset-visibility") {
        const stale = fleet ? fleet.stale : 0;
        const never = fleet ? fleet.never_seen : 0;
        const clock = fleet ? fleet.clock_anomaly : 0;
        const total = fleet ? fleet.total : 0;
        const combined = stale + never + clock;
        const parts = [];
        if (stale > 0) parts.push(`${stale} stopped reporting`);
        if (never > 0) parts.push(`${never} never connected`);
        if (clock > 0) parts.push(`${clock} clock synchronization issue(s)`);
        const whatText = fleet
          ? `${combined} of ${total} provisioned devices are not reporting normally: ${parts.join(", ")}.`
          : d.business_impact;
        const whereText =
          comm && comm.summary
            ? `${comm.summary.incomplete_rooms} of ${comm.summary.total_rooms} rooms across selected building scope`
            : "Provisioned rooms in current building scope";
        const extra = [];
        if (occCov) {
          extra.push(`Telemetry downtime gaps in last ${state.hours}h: ${occCov.total_downtime_gaps}`);
        }
        return {
          ...d,
          classification: "Unknown Condition",
          classificationBadge: "badge-violet",
          isNotice: false,
          filterGroup: "silent_devices",
          plainTitle: "Some devices have stopped sending readings",
          whatHappened: whatText,
          where: whereText,
          whyItMatters:
            "Silent or never-connected devices create monitoring blind spots — missing data is unknown, never healthy.",
          nextStep:
            "Open the filtered device list to inspect individual device history, power, gateway connectivity, and commissioning state.",
          unknown:
            "Actual physical room and equipment conditions are unknown while devices are silent. Telemetry gaps do not confirm hardware failure.",
          technicalDetails: [
            `Verified counts: ${d.evidence}`,
            ...extra,
            `Rule basis: ${d.confidence_basis}`,
            "Predictive failure status: Unavailable (no hardware fault ground truth)",
          ],
          ctaLabel: "View silent devices →",
          goto: "devices",
          subTab: "assets",
          freshness: _silentFilterValue(),
        };
      }

      if (id === "impact-comfort-drift") {
        const rooms = (thermal && thermal.comfort_drift_rooms) || [];
        const whereText = rooms.length
          ? rooms.slice(0, 6).map((r) => `${r.room_name} (${r.avg_temp_c}°C)`).join(", ") +
            (rooms.length > 6 ? ` (+${rooms.length - 6} more)` : "")
          : d.evidence || "Non-server rooms in current scope";
        return {
          ...d,
          classification: "Operational Anomaly",
          classificationBadge: "badge-cyan",
          isNotice: false,
          filterGroup: "climate_energy",
          plainTitle: "Some rooms are outside the target comfort temperature",
          whatHappened: rooms.length
            ? `${rooms.length} room(s) are outside the 20.0–24.5°C comfort band.`
            : d.business_impact,
          where: whereText,
          whyItMatters:
            "Temperature drift outside the comfort band can reduce occupant comfort or indicate unbalanced zone setpoints.",
          nextStep: d.recommended_action,
          unknown:
            "Whether room setpoints were intentionally adjusted by occupants or affected by unmeasured outdoor weather is unknown.",
          technicalDetails: [
            `Verified readings: ${d.evidence}`,
            `Rule basis: ${d.confidence_basis}`,
            `Financial note: ${d.financial_savings_note}`,
          ],
          ctaLabel: "Inspect spaces →",
          goto: "spaces",
          subTab: "environment",
        };
      }

      if (id === "impact-data-quality") {
        const q = ov ? ov.quarantine : null;
        const extra = [];
        if (ingHealth && ingHealth.p95_lag_seconds !== null && ingHealth.p95_lag_seconds !== undefined) {
          extra.push(`Ingestion lag p50 / p95: ${ingHealth.p50_lag_seconds}s / ${ingHealth.p95_lag_seconds}s`);
        }
        return {
          ...d,
          classification: "Data-Quality Issue",
          classificationBadge: "badge-slate",
          isNotice: true,
          filterGroup: "data_quality",
          plainTitle: "Some incoming device payloads were isolated for data quality",
          whatHappened: q
            ? `${q.total_quarantined} malformed, duplicate-key, or unregistered payload(s) were isolated over the last 24h (${q.acceptance_rate_pct}% accepted).`
            : d.business_impact,
          where: "Telemetry ingestion pipeline (tenant-wide · isolated before analytics)",
          whyItMatters:
            "Quarantining invalid messages protects building reports from corrupted readings, though upstream publishers may need correction.",
          nextStep: d.recommended_action,
          unknown:
            "Originating device identity is unknown for malformed or duplicate-key payloads stored with device_id = NULL.",
          technicalDetails: [
            `Audit summary: ${d.evidence}`,
            ...extra,
            `Rule basis: ${d.confidence_basis}`,
          ],
          ctaLabel: "Open Data Trust →",
          goto: "eng-trust",
        };
      }

      return {
        ...d,
        classification: "Operational Anomaly",
        classificationBadge: "badge-slate",
        isNotice: d.severity === "info",
        filterGroup: "climate_energy",
        plainTitle: d.title || "Operational item requires review",
        whatHappened: d.business_impact || d.title,
        where: "Selected building scope",
        whyItMatters: d.business_impact || "Requires operational review.",
        nextStep: d.recommended_action || "Inspect related building telemetry.",
        unknown: "Physical hardware fault state is unknown (no fault ground truth in POC data).",
        technicalDetails: [
          `Evidence: ${d.evidence || "—"}`,
          `Rule basis: ${d.confidence_basis || "Deterministic rule — non-AI"}`,
        ],
        ctaLabel: "Inspect spaces →",
        goto: "spaces",
      };
    });

    return { items: enriched, usingFallback };
  }

  function humanizeOperatorCopy(text) {
    if (!text) return "";
    return String(text)
      .replace(/Building Operations and Energy Intelligence/gi, "Spaces & Comfort and Energy")
      .replace(/Data Quality & Reliability/gi, "Pipeline & Data Trust")
      .replace(/Indoor Environment/gi, "Spaces & Comfort")
      .replace(/Asset Health/gi, "Devices & Handover")
      .replace(/\bnever_seen\b/g, "Never connected")
      .replace(/\bclock_anomaly\b/g, "Clock synchronization issue")
      .replace(/\bpublic\.telemetry\b/g, "building telemetry")
      .replace(/\bpublic\.devices\b/g, "registered devices")
      .replace(/\bPOC telemetry\b/gi, "simulated demo telemetry")
      .replace(/\bPOC data\b/gi, "simulated demo data")
      .replace(/\bPOC inventory\b/gi, "simulated demo inventory");
  }

  function renderActionDetailCard(item) {
    const attrs = [
      `data-goto="${esc(item.goto)}"`,
      item.subTab ? `data-subtab="${esc(item.subTab)}"` : "",
      item.freshness !== undefined && item.freshness !== ""
        ? `data-set-freshness="${esc(item.freshness)}"`
        : "",
    ]
      .filter(Boolean)
      .join(" ");

    const loadBadge =
      item.quantified_load_w !== null && item.quantified_load_w !== undefined
        ? `<span class="badge badge-amber num">${fmtKw(item.quantified_load_w)} measured load</span>`
        : "";

    const whatClean = humanizeOperatorCopy(item.whatHappened);
    const whyClean = humanizeOperatorCopy(item.whyItMatters);
    const showWhy = whyClean && whyClean.toLowerCase() !== whatClean.toLowerCase();
    const nextClean = humanizeOperatorCopy(item.nextStep);
    const whereClean = humanizeOperatorCopy(item.where);
    const unknownClean = humanizeOperatorCopy(item.unknown);

    return `
      <article class="action-detail-card sev-${esc(item.severity || "medium")} ${item.isNotice ? "notice-card" : ""}">
        <div class="action-card-header">
          <div class="action-header-copy">
            <div class="action-card-badges">
              ${sevBadge(item.severity || "medium")}
              <span class="badge ${esc(item.classificationBadge)}">${esc(item.classification)}</span>
              ${loadBadge}
            </div>
            <h3 class="action-card-title">${esc(humanizeOperatorCopy(item.plainTitle))}</h3>
            <div class="action-location-line"><span class="muted">Location:</span> ${esc(whereClean)}</div>
          </div>
          <button type="button" class="btn ${item.isNotice ? "btn-secondary" : "btn-primary"}" ${attrs}>${esc(item.ctaLabel)}</button>
        </div>

        <div class="action-body-clean">
          <p class="action-summary-line">
            ${esc(whatClean)}${showWhy ? ` <span class="muted">${esc(whyClean)}</span>` : ""}
          </p>
          <div class="action-next-bar">
            <span class="action-next-label">Next step</span>
            <span>${esc(nextClean)}</span>
          </div>
        </div>

        <details class="evidence-disclosure">
          <summary>Supporting evidence, unknowns &amp; technical details</summary>
          <div class="evidence-disclosure-body">
            <div class="disclosure-unknown"><strong>What remains unknown:</strong> ${esc(unknownClean)}</div>
            ${(item.technicalDetails || []).map((line) => `<div>• ${esc(line)}</div>`).join("")}
          </div>
        </details>
      </article>
    `;
  }

  function _plainDecisionMeta(d) {
    const id = d.id || "";
    if (id === "impact-server-thermal" || id === "server-room-thermal") {
      return {
        title: "Server room is running above its 22.0°C safe limit",
        ctaLabel: "Inspect room →",
        goto: "spaces",
        subTab: "environment",
      };
    }
    if (id === "impact-unoccupied-energy" || id === "unoccupied-energy-waste") {
      return {
        title: "Empty rooms are using active HVAC or lighting power",
        ctaLabel: "View energy →",
        goto: "energy",
      };
    }
    if (
      id === "impact-asset-visibility" ||
      id === "stale-devices" ||
      id === "never-seen-devices" ||
      id === "clock-anomaly-devices"
    ) {
      return {
        title: "Some devices have stopped sending readings",
        ctaLabel: "View silent devices →",
        goto: "devices",
        subTab: "assets",
        freshness: "stale",
      };
    }
    if (id === "impact-comfort-drift") {
      return {
        title: "Some rooms are outside the target comfort temperature",
        ctaLabel: "Inspect spaces →",
        goto: "spaces",
        subTab: "environment",
      };
    }
    if (id === "impact-data-quality" || id === "quarantine-incidents") {
      return {
        title: "Some incoming readings were quarantined for data quality",
        ctaLabel: "View data trust →",
        goto: "eng-trust",
      };
    }
    return {
      title: d.title || "Operational item requires review",
      ctaLabel: "View details →",
      goto: "actions",
    };
  }

  /* ---- 1. OPERATIONS CENTER / HOME (Phase 2 Redesign — BuildingPulseRibbon) ---- */
  function renderHome() {
    const el = document.getElementById("view-home");
    const ov = state.data.overview;
    const imp = state.data.impact;
    const tr = state.data.trends;

    if (!ov && !imp) {
      if (state.lastError) {
        el.innerHTML = `<div class="card empty-state"><strong>Simulated Demo Data Unavailable</strong><div class="muted" style="margin-top:6px;">${esc(state.lastError)} No building status or KPI values are shown while the backend is unreachable.</div></div>`;
      } else {
        el.innerHTML = `<div class="card empty-state">Loading simulated building status…</div>`;
      }
      return;
    }

    const fleet = ov ? ov.fleet : null;
    const totalDevs = fleet ? fleet.total : 0;
    const freshDevs = fleet ? fleet.fresh : 0;
    const staleDevs = fleet ? fleet.stale : 0;
    const neverDevs = fleet ? fleet.never_seen : 0;
    const clockDevs = fleet ? fleet.clock_anomaly : 0;
    const silentDevs = staleDevs + neverDevs + clockDevs;

    // Normalized prioritized items (shared with Actions Center for single source of truth)
    const { items: allNormalized } = _normalizeActionsList();
    const operationalNormalized = allNormalized.filter((i) => !i.isNotice);
    const prioritizedItems = operationalNormalized.length ? operationalNormalized : allNormalized;
    const topIssue = prioritizedItems.length ? prioritizedItems[0] : null;
    const nextDistinctActions = prioritizedItems.slice(1, 3);
    const hasAttention = prioritizedItems.length > 0 || silentDevs > 0;

    // Segmented fleet coverage percentages (only from verified overview.fleet counts)
    const pct = (n) => (totalDevs > 0 ? ((n / totalDevs) * 100).toFixed(2) : "0");
    const coverageBarHtml =
      totalDevs > 0
        ? `
        <div class="pulse-coverage-wrap">
          <div class="pulse-coverage-meta">
            <span class="pulse-coverage-label">Telemetry Coverage</span>
            <span class="pulse-coverage-counts num">
              <span class="cov-item"><i class="cov-dot cov-fresh"></i>${freshDevs} live</span>
              ${staleDevs ? `<span class="cov-item"><i class="cov-dot cov-stale"></i>${staleDevs} stale</span>` : ""}
              ${neverDevs ? `<span class="cov-item"><i class="cov-dot cov-never"></i>${neverDevs} never connected</span>` : ""}
              ${clockDevs ? `<span class="cov-item"><i class="cov-dot cov-clock"></i>${clockDevs} clock sync issue</span>` : ""}
            </span>
          </div>
          <div class="pulse-bar" role="img" aria-label="${freshDevs} live, ${staleDevs} stale, ${neverDevs} never connected, ${clockDevs} clock synchronization issues out of ${totalDevs} devices">
            ${freshDevs ? `<span class="pulse-seg seg-fresh" style="width:${pct(freshDevs)}%"></span>` : ""}
            ${staleDevs ? `<span class="pulse-seg seg-stale" style="width:${pct(staleDevs)}%"></span>` : ""}
            ${neverDevs ? `<span class="pulse-seg seg-never" style="width:${pct(neverDevs)}%"></span>` : ""}
            ${clockDevs ? `<span class="pulse-seg seg-clock" style="width:${pct(clockDevs)}%"></span>` : ""}
          </div>
        </div>
      `
        : `<div class="muted" style="font-size:12.5px;">Fleet coverage data is currently unavailable.</div>`;

    // Interactive Building A / B scope summaries (strictly from verified overview.buildings)
    const buildingsList = (ov && Array.isArray(ov.buildings) ? ov.buildings : []).slice(0, 4);
    const buildingsStripHtml = buildingsList.length
      ? `
        <div class="pulse-buildings" role="group" aria-label="Building Status Summaries">
          ${buildingsList
            .map((b) => {
              const isSelected = state.buildingId === b.building_id;
              const bSilent = (b.stale_count || 0) + (b.never_seen_count || 0);
              const powerStr =
                b.feeder_power_w !== null && b.feeder_power_w !== undefined
                  ? fmtKw(b.feeder_power_w)
                  : "Power unavailable";
              const tempStr =
                b.avg_temperature_c !== null && b.avg_temperature_c !== undefined
                  ? `${fmtNum(b.avg_temperature_c, "°C", 1)} avg`
                  : "Temp unavailable";
              return `
                <button type="button" class="building-chip ${isSelected ? "active" : ""}" data-select-building="${esc(b.building_id)}" aria-pressed="${isSelected ? "true" : "false"}">
                  <div class="building-chip-top">
                    <span class="building-chip-name">${esc(b.building_name)}</span>
                    <span class="badge ${bSilent > 0 ? "badge-amber" : "badge-emerald"} num">${b.fresh_count}/${b.device_count} live</span>
                  </div>
                  <div class="building-chip-metrics num">
                    <span>${esc(powerStr)}</span>
                    <span class="muted">·</span>
                    <span>${esc(tempStr)}</span>
                  </div>
                </button>
              `;
            })
            .join("")}
          ${
            state.buildingId
              ? `<button type="button" class="building-chip building-chip-reset" data-select-building="">Show all buildings</button>`
              : ""
          }
        </div>
      `
      : "";

    const summaryParts = [];
    if (fleet) {
      summaryParts.push(`<strong>${freshDevs} of ${totalDevs} devices</strong> reporting live.`);
    }
    if (imp && imp.thermal_summary && imp.thermal_summary.server_exceedance_count > 0) {
      summaryParts.push(
        `<strong>${imp.thermal_summary.server_exceedance_count} server room(s)</strong> above 22.0°C.`
      );
    }
    if (imp && imp.waste_summary && imp.waste_summary.affected_rooms_count > 0) {
      summaryParts.push(
        `<strong>${imp.waste_summary.affected_rooms_count} empty room(s)</strong> drawing active load.`
      );
    }
    if (silentDevs > 0) {
      summaryParts.push(`<strong>${silentDevs} device(s)</strong> not reporting (status unknown).`);
    }
    if (!hasAttention) {
      summaryParts.push("No urgent thermal, energy, or reporting issues are active right now.");
    }

    // 1. Signature BuildingPulseRibbon
    const pulseRibbonHtml = `
      <section class="card pulse-ribbon ${hasAttention ? "state-attention" : "state-normal"}" aria-label="Building Operating Posture">
        <div class="pulse-ribbon-top">
          <div>
            <div class="status-title-row">
              <span class="status-dot-ring" aria-hidden="true"></span>
              <h2 class="status-headline">${hasAttention ? "Operating With Attention Needed" : "Operating Normally"}</h2>
            </div>
            <p class="status-summary">${summaryParts.join(" ")}</p>
          </div>
          <button type="button" class="btn btn-secondary" data-goto="actions">
            ${allNormalized.length ? `All ${allNormalized.length} action(s) →` : "Open Actions →"}
          </button>
        </div>
        ${coverageBarHtml}
        ${buildingsStripHtml}
      </section>
    `;

    // 2. Balanced 3-KPI Strip
    const feederPowerText = ov ? fmtKw(ov.energy.feeder_power_w) : "Unavailable";
    const feederSub =
      imp && imp.energy
        ? `${fmtNum(imp.energy.total_feeder_energy_kwh, " kWh", 1)} over last ${state.hours}h (simulated)`
        : `Main building meter demand (last ${state.hours}h)`;

    const wastePowerText =
      imp && imp.waste_summary ? fmtKw(imp.waste_summary.total_avoidable_load_w) : "Unavailable";
    const wasteSub =
      imp && imp.waste_summary
        ? `${imp.waste_summary.affected_rooms_count} vacant room(s) drawing load · Cost not estimated`
        : "Detailed impact feed temporarily unavailable";

    const silentText = fleet ? `${silentDevs} of ${totalDevs}` : "Unavailable";
    const silentParts = [];
    if (staleDevs) silentParts.push(`${staleDevs} stale`);
    if (neverDevs) silentParts.push(`${neverDevs} never connected`);
    if (clockDevs) silentParts.push(`${clockDevs} clock sync issue`);
    const silentSub = fleet
      ? (silentParts.length ? `${silentParts.join(" · ")} (status unknown)` : "All registered devices reporting live")
      : "Fleet feed temporarily unavailable";

    const kpisHtml = `
      <section class="kpi-3" aria-label="Key Building Indicators">
        <article class="card kpi-card">
          <div class="kpi-label">Current Power Demand</div>
          <div class="kpi-value text-cyan num">${esc(feederPowerText)}</div>
          <div class="kpi-sub">${esc(feederSub)}</div>
        </article>
        <article class="card kpi-card">
          <div class="kpi-label">Energy Used in Empty Rooms</div>
          <div class="kpi-value num ${imp && imp.waste_summary && imp.waste_summary.total_avoidable_load_w > 0 ? "text-amber" : "text-emerald"}">${esc(wastePowerText)}</div>
          <div class="kpi-sub">${esc(wasteSub)}</div>
        </article>
        <article class="card kpi-card">
          <div class="kpi-label">Devices Not Reporting</div>
          <div class="kpi-value num ${silentDevs > 0 ? "text-rose" : "text-emerald"}">${esc(silentText)}</div>
          <div class="kpi-sub">${esc(silentSub)}</div>
        </article>
      </section>
    `;

    // 3 & 4. Top Priority Issue + Next 2 Distinct Recommended Actions (Explicitly Deduplicated)
    let spotlightHtml = "";
    if (topIssue) {
      const sev = topIssue.severity || "medium";
      const sevClass = sev === "critical" ? "" : sev === "high" ? "sev-high" : "sev-medium";
      const dataAttrs = [
        `data-goto="${esc(topIssue.goto)}"`,
        topIssue.subTab ? `data-subtab="${esc(topIssue.subTab)}"` : "",
        topIssue.freshness ? `data-set-freshness="${esc(topIssue.freshness)}"` : "",
      ]
        .filter(Boolean)
        .join(" ");
      spotlightHtml = `
        <article class="card priority-spotlight ${sevClass}">
          <div class="spotlight-body">
            <div class="spotlight-kicker">Top Priority Issue · ${esc(sev).toUpperCase()}</div>
            <h2 class="spotlight-title">${esc(humanizeOperatorCopy(topIssue.plainTitle))}</h2>
            <div class="spotlight-meta">
              <div><strong>Where:</strong> ${esc(humanizeOperatorCopy(topIssue.where))}</div>
              <div><strong>Observed:</strong> ${esc(humanizeOperatorCopy(topIssue.whatHappened))}</div>
              <div><strong>Next step:</strong> ${esc(humanizeOperatorCopy(topIssue.nextStep))}</div>
            </div>
          </div>
          <div class="spotlight-footer">
            <button type="button" class="btn btn-primary" ${dataAttrs}>${esc(topIssue.ctaLabel)}</button>
          </div>
        </article>
      `;
    } else {
      spotlightHtml = `
        <article class="card priority-clear">
          <div class="spotlight-kicker text-emerald">All Clear Right Now</div>
          <h2 class="spotlight-title">No urgent building issues detected</h2>
          <div class="spotlight-meta">All monitored simulated devices and rooms are within configured thresholds.</div>
        </article>
      `;
    }

    const nextActionsHtml = `
      <article class="card home-next-card">
        <div class="panel-header" style="margin-bottom:12px;">
          <div>
            <h2>Next Recommended Actions</h2>
            <p class="panel-sub">Additional distinct items beyond the top priority issue</p>
          </div>
          <button type="button" class="btn btn-secondary" data-goto="actions">View all →</button>
        </div>
        <div class="home-action-list">
          ${
            nextDistinctActions.length
              ? nextDistinctActions
                  .map((item) => {
                    const attrs = [
                      `data-goto="${esc(item.goto)}"`,
                      item.subTab ? `data-subtab="${esc(item.subTab)}"` : "",
                      item.freshness ? `data-set-freshness="${esc(item.freshness)}"` : "",
                    ]
                      .filter(Boolean)
                      .join(" ");
                    return `
                      <div class="home-action-row">
                        <div class="home-action-main">
                          <div class="home-action-title">${sevBadge(item.severity || "medium")} <span>${esc(humanizeOperatorCopy(item.plainTitle))}</span></div>
                          <div class="home-action-desc">${esc(humanizeOperatorCopy(item.nextStep))}</div>
                        </div>
                        <button type="button" class="btn btn-secondary" ${attrs}>${esc(item.ctaLabel)}</button>
                      </div>
                    `;
                  })
                  .join("")
              : `<div class="empty-state">${
                  topIssue
                    ? "No additional operational actions beyond the top priority issue."
                    : "No actions required right now — continue routine monitoring."
                }</div>`
          }
        </div>
      </article>
    `;

    const decisionSplitHtml = `
      <section class="home-decision-grid" aria-label="Top Priority and Next Actions">
        ${spotlightHtml}
        ${nextActionsHtml}
      </section>
    `;

    // 5. Power Usage Chart (Dynamic Building/Campus Heading + Clear Units & Teal Accent)
    let trendHtml = "";
    if (tr && Array.isArray(tr.series) && tr.series.length >= 2) {
      const latestPt = tr.series[tr.series.length - 1];
      const latestLabel =
        latestPt && latestPt.feeder_power_w != null ? fmtKw(latestPt.feeder_power_w) : "Unavailable";
      const selectedBldg =
        state.buildingId && ov && Array.isArray(ov.buildings)
          ? ov.buildings.find((b) => b.building_id === state.buildingId)
          : null;
      const bSelEl = document.getElementById("buildingFilter");
      const chartScopeName = state.buildingId
        ? (selectedBldg && selectedBldg.building_name) ||
          (bSelEl && bSelEl.selectedOptions && bSelEl.selectedOptions[0]
            ? bSelEl.selectedOptions[0].textContent
            : "Selected Building")
        : "Campus";
      trendHtml = `
        <section class="card">
          <div class="panel-header" style="margin-bottom:8px;">
            <div>
              <h2>${esc(chartScopeName)} Power Usage (Last ${state.hours}h)</h2>
              <p class="panel-sub">Main building meters across selected scope · Latest: ${esc(latestLabel)}</p>
            </div>
            <span class="badge badge-slate">Simulated Demo Trend</span>
          </div>
          <div class="chart-wrap">
            ${renderSvgLineChart(
              tr.series,
              [{ key: "feeder_power_w", label: "Building Power (W)", color: "#2dd4bf" }],
              "Power (W)"
            )}
          </div>
        </section>
      `;
    }

    el.innerHTML = `${pulseRibbonHtml}${kpisHtml}${decisionSplitHtml}${trendHtml}`;
  }

  /* ---- 2. ACTIONS CENTER (Phase 2 Redesign) ---- */
  function renderImpact(targetEl) {
    const el = targetEl || document.getElementById("view-actions");
    if (!state.data.impact && !state.data.overview) {
      el.innerHTML = `<div class="card empty-state">Loading operational actions…</div>`;
      return;
    }

    const { items, usingFallback } = _normalizeActionsList();

    const urgentCount = items.filter(
      (i) => !i.isNotice && (i.severity === "critical" || i.severity === "high")
    ).length;
    const attentionCount = items.filter(
      (i) => !i.isNotice && i.severity !== "critical" && i.severity !== "high"
    ).length;
    const noticeCount = items.filter((i) => i.isNotice).length;

    const climateEnergyCount = items.filter((i) => i.filterGroup === "climate_energy").length;
    const silentCount = items.filter((i) => i.filterGroup === "silent_devices").length;
    const dqCount = items.filter((i) => i.filterGroup === "data_quality").length;

    const filterPills = [
      ["", `All (${items.length})`],
      ["urgent", `Urgent (${urgentCount})`],
      ["climate_energy", `Climate & Energy (${climateEnergyCount})`],
      ["silent_devices", `Silent Devices (${silentCount})`],
      ["data_quality", `Data Quality (${dqCount})`],
    ];

    const filtered = items.filter((item) => {
      if (!state.impactCategory) return true;
      if (state.impactCategory === "urgent") {
        return !item.isNotice && (item.severity === "critical" || item.severity === "high");
      }
      return item.filterGroup === state.impactCategory;
    });

    const operationalItems = filtered.filter((i) => !i.isNotice);
    const noticeItems = filtered.filter((i) => i.isNotice);

    const fallbackNotice = usingFallback
      ? `<div class="callout warn"><strong>Limited Detail Mode:</strong> Detailed impact feed is temporarily unavailable; displaying live operational rules from overview data.</div>`
      : "";

    el.innerHTML = `
      <div class="actions-canvas">
        ${fallbackNotice}
        <div class="callout">
          <strong>Live Read-Only Guidance:</strong> Items reflect current simulated sensor rules and do not represent confirmed equipment faults, utility cost savings, or persisted incident tickets.
        </div>

        <section class="actions-summary-strip" aria-label="Actions Summary">
          <div class="summary-chip-card">
            <div>
              <div class="summary-chip-label">Urgent Operational Issues</div>
              <div class="summary-chip-sub">Critical &amp; high severity</div>
            </div>
            <div class="summary-chip-val ${urgentCount > 0 ? "text-rose" : "text-emerald"}">${urgentCount}</div>
          </div>
          <div class="summary-chip-card">
            <div>
              <div class="summary-chip-label">Other Operational Attention</div>
              <div class="summary-chip-sub">Medium severity conditions</div>
            </div>
            <div class="summary-chip-val ${attentionCount > 0 ? "text-cyan" : "text-emerald"}">${attentionCount}</div>
          </div>
          <div class="summary-chip-card">
            <div>
              <div class="summary-chip-label">Data-Quality Notices</div>
              <div class="summary-chip-sub">Isolated before analytics</div>
            </div>
            <div class="summary-chip-val ${noticeCount > 0 ? "text-amber" : "text-emerald"}">${noticeCount}</div>
          </div>
        </section>

        <div class="pill-row" id="impactCategoryPills" role="group" aria-label="Filter Actions">
          ${filterPills
            .map(
              ([val, lbl]) =>
                `<button type="button" class="pill ${state.impactCategory === val ? "active" : ""}" data-impact-cat="${esc(val)}">${esc(lbl)}</button>`
            )
            .join("")}
        </div>

        <section>
          <div class="panel-header" style="margin-bottom:10px;">
            <div>
              <h2>Operational Issues (${operationalItems.length})</h2>
              <p class="panel-sub">Sorted by severity · Click any action button to inspect the affected rooms or devices</p>
            </div>
          </div>
          <div class="decision-list">
            ${
              operationalItems.length
                ? operationalItems.map(renderActionDetailCard).join("")
                : `<div class="card empty-state">No operational issues match the selected filter.</div>`
            }
          </div>
        </section>

        ${
          noticeItems.length
            ? `
          <section>
            <div class="panel-header" style="margin-bottom:10px;">
              <div>
                <h2>Data-Quality &amp; Informational Notices (${noticeItems.length})</h2>
                <p class="panel-sub">Pipeline hygiene notices kept separate from building equipment conditions</p>
              </div>
            </div>
            <div class="decision-list">
              ${noticeItems.map(renderActionDetailCard).join("")}
            </div>
          </section>
        `
            : ""
        }
      </div>
    `;
  }

  /* ---- 3. ENERGY INTELLIGENCE ---- */
  function renderEnergy() {
    const el = document.getElementById("view-energy");
    const ov = state.data.overview;
    const imp = state.data.impact;
    const tr = state.data.trends;
    if (!ov || !imp) {
      el.innerHTML = `<div class="card empty-state">Loading energy intelligence…</div>`;
      return;
    }

    const en = imp.energy || { meters: [], end_use: {} };
    const endUse = en.end_use || {};
    const meters = en.meters || [];
    const totalResets = Number(en.total_counter_resets || 0);
    const ws = imp.waste_summary || { rooms: [], affected_rooms_count: 0, total_avoidable_load_w: 0 };

    const byType = (imp.asset_health && imp.asset_health.by_device_type) || [];
    const meterHealth = byType.find((t) => t.device_type === "energy_meter");
    const hvacHealth = byType.find((t) => t.device_type === "hvac");
    const lightHealth = byType.find((t) => t.device_type === "smart_lighting");

    const hasFreshMeters = !meterHealth || meterHealth.fresh > 0;
    const hasFreshEndUse =
      (!hvacHealth && !lightHealth) ||
      ((hvacHealth && hvacHealth.fresh > 0) || (lightHealth && lightHealth.fresh > 0));

    const liveFeederVal = hasFreshMeters ? fmtKw(ov.energy && ov.energy.feeder_power_w) : "—";
    const liveFeederSub = !meterHealth
      ? "Current fresh feeder meter sum"
      : meterHealth.fresh > 0
      ? `${meterHealth.fresh}/${meterHealth.total} fresh feeder meter(s)`
      : `Unavailable live (${meterHealth.stale} stale${meterHealth.never_seen ? `, ${meterHealth.never_seen} never connected` : ""})`;

    const wasteVal =
      !hasFreshEndUse && ws.affected_rooms_count === 0
        ? "—"
        : fmtKw(ws.total_avoidable_load_w);
    const wasteSub =
      !hasFreshEndUse && ws.affected_rooms_count === 0
        ? "Live check unavailable (no fresh HVAC/lighting telemetry)"
        : `${ws.affected_rooms_count} vacant room(s) with active HVAC/lighting`;

    const activeBuilding = (ov.buildings || []).find((b) => b.building_id === state.buildingId);
    const scopePrefix = activeBuilding ? activeBuilding.building_name : "Campus";

    const stream = state.energyStream || "all";
    const streamConfig = {
      all: {
        title: `${scopePrefix} Power Trajectory (${state.hours}h)`,
        sub: "Separate 5-minute averaged streams — feeder meters and end-use loads are never summed",
        unit: "Power Load (W)",
        lines: [
          { key: "feeder_power_w", label: "Feeder Meters (W)", color: "#38bdf8" },
          { key: "hvac_power_w", label: "HVAC End-Use (W)", color: "#f59e0b" },
          { key: "lighting_power_w", label: "Lighting End-Use (W)", color: "#10b981" },
        ],
      },
      feeder: {
        title: `${scopePrefix} Feeder Meter Trajectory (${state.hours}h)`,
        sub: "Isolated feeder meter demand (5-minute per-device averages)",
        unit: "Feeder Power (W)",
        lines: [{ key: "feeder_power_w", label: "Feeder Meters (W)", color: "#38bdf8" }],
      },
      hvac: {
        title: `${scopePrefix} HVAC End-Use Trajectory (${state.hours}h)`,
        sub: "Isolated HVAC end-use power demand (tracked separately from feeder meters)",
        unit: "HVAC End-Use (W)",
        lines: [{ key: "hvac_power_w", label: "HVAC End-Use (W)", color: "#f59e0b" }],
      },
      lighting: {
        title: `${scopePrefix} Lighting Focus — Watt-Unit View (${state.hours}h)`,
        sub: "Isolated lighting end-use demand in Watts (W) for clear low-magnitude visibility",
        unit: "Lighting End-Use (W)",
        lines: [{ key: "lighting_power_w", label: "Lighting End-Use (W)", color: "#10b981" }],
      },
    };
    const cfg = streamConfig[stream] || streamConfig.all;

    const meterRows = meters
      .map((m) => {
        const resets = Number(m.counter_resets || 0);
        const resetCell =
          resets > 0
            ? `<span class="badge badge-amber energy-reset-badge" title="Reset-safe energy delta accounted for ${resets} meter counter reset(s)">${resets} RESET${resets === 1 ? "" : "S"}</span>`
            : `<span class="muted">0</span>`;
        const meterCodeHtml = m.device_id
          ? `<button type="button" class="energy-meter-link" data-inspect-device="${esc(m.device_id)}">${esc(m.device_code)}</button>`
          : `<strong>${esc(m.device_code)}</strong>`;
        return `
        <tr>
          <td class="energy-meter-code">${meterCodeHtml}</td>
          <td>${esc(m.room_name)} <span class="muted">(${esc(humanizeRoomType(m.room_type))})</span></td>
          <td class="num">${fmtNum(m.delta_energy_kwh, " kWh", 3)}</td>
          <td class="num">${fmtKw(m.avg_power_w)}</td>
          <td class="num">${fmtKw(m.peak_power_w)}</td>
          <td class="num energy-reset-cell">${resetCell}</td>
        </tr>
      `;
      })
      .join("");

    const wasteRows = (ws.rooms || [])
      .map(
        (r) => `
        <tr>
          <td><strong>${esc(r.room_name)}</strong> <span class="muted">(${esc(r.building_name)})</span></td>
          <td class="num">${fmtKw(r.hvac_power_w)}</td>
          <td class="num">${fmtWatts(r.lighting_power_w)}</td>
          <td class="num text-amber"><strong>${fmtKw(r.total_avoidable_load_w)}</strong></td>
          <td class="muted">${esc((r.active_devices || []).join(", "))}</td>
        </tr>
      `
      )
      .join("");

    const wasteBadge =
      ws.affected_rooms_count > 0
        ? `<span class="badge badge-amber">${ws.affected_rooms_count} Room${ws.affected_rooms_count === 1 ? "" : "s"} Active</span>`
        : !hasFreshEndUse
        ? `<span class="badge badge-slate">Freshness Limited</span>`
        : `<span class="badge badge-emerald">Clear</span>`;

    const wasteEmptyMsg = !hasFreshEndUse
      ? "No fresh HVAC or lighting telemetry within the active freshness threshold — unoccupied load cannot be verified live."
      : "No unoccupied rooms currently exceed the active load threshold.";

    const meterResetSummaryBadge =
      totalResets > 0
        ? `<span class="badge badge-amber energy-reset-badge">${totalResets} Counter Reset${totalResets === 1 ? "" : "s"} Handled</span>`
        : `<span class="badge badge-slate">0 Counter Resets</span>`;

    const freshnessSummaryBadge = meterHealth
      ? meterHealth.fresh > 0
        ? `<span class="badge badge-emerald">${meterHealth.fresh}/${meterHealth.total} Meters Live</span>`
        : `<span class="badge badge-amber">0/${meterHealth.total} Meters Live (${meterHealth.stale} Stale)</span>`
      : "";

    el.innerHTML = `
      <div class="callout energy-discipline-bar">
        <div class="energy-discipline-copy">
          <strong>Accounting &amp; Tariff Discipline:</strong> Feeder meter demand is kept strictly separate from HVAC and lighting end-use loads to avoid double-counting. Cumulative kWh deltas are reset-safe. Financial cost and savings estimates remain disabled until utility tariffs are approved.
        </div>
        ${freshnessSummaryBadge ? `<div class="energy-discipline-badge">${freshnessSummaryBadge}</div>` : ""}
      </div>

      <div class="energy-kpi-grid">
        <article class="card kpi-card energy-kpi-feeder">
          <div class="energy-kpi-head">
            <div class="kpi-label">Reset-Safe Feeder Energy (${state.hours}h)</div>
            <span class="energy-kpi-tag">Feeder</span>
          </div>
          <div class="kpi-value text-cyan">${fmtNum(en.total_feeder_energy_kwh, " kWh", 2)}</div>
          <div class="kpi-sub">${meters.length} meter(s) in window · ${totalResets} reset(s) handled</div>
        </article>
        <article class="card kpi-card energy-kpi-feeder">
          <div class="energy-kpi-head">
            <div class="kpi-label">Live Feeder Demand</div>
            <span class="energy-kpi-tag">Feeder</span>
          </div>
          <div class="kpi-value ${hasFreshMeters ? "" : "muted"}">${liveFeederVal}</div>
          <div class="kpi-sub">${esc(liveFeederSub)}</div>
        </article>
        <article class="card kpi-card energy-kpi-enduse">
          <div class="energy-kpi-head">
            <div class="kpi-label">HVAC End-Use Avg / Peak</div>
            <span class="energy-kpi-tag">End-Use</span>
          </div>
          <div class="kpi-value text-amber">${fmtKw(endUse.hvac_avg_power_w)}</div>
          <div class="kpi-sub">Peak ${fmtKw(endUse.hvac_peak_power_w)} · tracked separately</div>
        </article>
        <article class="card kpi-card energy-kpi-enduse">
          <div class="energy-kpi-head">
            <div class="kpi-label">Lighting End-Use Avg / Peak</div>
            <span class="energy-kpi-tag">End-Use (W)</span>
          </div>
          <div class="kpi-value text-emerald">${fmtWatts(endUse.lighting_avg_power_w)}</div>
          <div class="kpi-sub">Peak ${fmtWatts(endUse.lighting_peak_power_w)} · tracked separately</div>
        </article>
        <article class="card kpi-card energy-kpi-waste">
          <div class="energy-kpi-head">
            <div class="kpi-label">Unoccupied Avoidable Load</div>
            <span class="energy-kpi-tag">Waste</span>
          </div>
          <div class="kpi-value ${!hasFreshEndUse && ws.affected_rooms_count === 0 ? "muted" : "text-rose"}">${wasteVal}</div>
          <div class="kpi-sub">${esc(wasteSub)}</div>
        </article>
      </div>

      <article class="card">
        <div class="panel-header energy-chart-header">
          <div>
            <h2>${esc(cfg.title)}</h2>
            <p class="panel-sub">${esc(cfg.sub)}</p>
          </div>
          <div class="tab-group energy-stream-tabs" role="tablist" aria-label="Power trajectory stream focus">
            <button type="button" role="tab" aria-selected="${stream === "all"}" class="tab-btn ${stream === "all" ? "active" : ""}" data-energy-stream="all">All Streams</button>
            <button type="button" role="tab" aria-selected="${stream === "feeder"}" class="tab-btn ${stream === "feeder" ? "active" : ""}" data-energy-stream="feeder">Feeder (W)</button>
            <button type="button" role="tab" aria-selected="${stream === "hvac"}" class="tab-btn ${stream === "hvac" ? "active" : ""}" data-energy-stream="hvac">HVAC (W)</button>
            <button type="button" role="tab" aria-selected="${stream === "lighting"}" class="tab-btn ${stream === "lighting" ? "active" : ""}" data-energy-stream="lighting">Lighting Focus (W)</button>
          </div>
        </div>
        ${
          stream === "lighting"
            ? `<div class="energy-lighting-focus-bar">
                <span class="badge badge-emerald">Watt-Unit Focus (W)</span>
                <span>Isolated Y-axis in Watts so low-magnitude lighting load is readable without feeder or HVAC scale compression. Window avg: <strong>${fmtWatts(endUse.lighting_avg_power_w)}</strong> · Peak: <strong>${fmtWatts(endUse.lighting_peak_power_w)}</strong>.</span>
              </div>`
            : ""
        }
        <div class="chart-wrap">
          ${renderSvgLineChart(tr ? tr.series : [], cfg.lines, cfg.unit, { yMin: 0 })}
        </div>
        ${
          stream === "all"
            ? `<p class="energy-chart-note">Feeder meters and end-use HVAC/lighting loads are plotted as independent streams and are never summed. Select <strong>Lighting Focus (W)</strong> to inspect low-magnitude lighting demand on its own Watt scale.</p>`
            : ""
        }
      </article>

      <div class="energy-tables-grid">
        <article class="card">
          <div class="panel-header">
            <div>
              <h2>Unoccupied Energy Waste Spotlight</h2>
              <p class="panel-sub">Vacant rooms currently drawing active HVAC or lighting power</p>
            </div>
            ${wasteBadge}
          </div>
          <div class="table-wrap">
            <table class="data-table">
              <thead><tr><th>Room</th><th class="num">HVAC</th><th class="num">Lighting (W)</th><th class="num">Total Load</th><th>Devices</th></tr></thead>
              <tbody>
                ${wasteRows || `<tr><td colspan="5" class="empty-state">${esc(wasteEmptyMsg)}</td></tr>`}
              </tbody>
            </table>
          </div>
        </article>

        <article class="card">
          <div class="panel-header">
            <div>
              <h2>Meter-Level Consumption (${state.hours}h)</h2>
              <p class="panel-sub">Reset-safe cumulative energy deltas per feeder meter</p>
            </div>
            ${meterResetSummaryBadge}
          </div>
          <div class="table-wrap">
            <table class="data-table energy-meter-table">
              <thead><tr><th>Meter</th><th>Room</th><th class="num">Delta kWh</th><th class="num">Avg Load</th><th class="num">Peak Load</th><th class="num">Resets</th></tr></thead>
              <tbody>
                ${meterRows || `<tr><td colspan="6" class="empty-state">No energy meter readings in window.</td></tr>`}
              </tbody>
            </table>
          </div>
        </article>
      </div>
    `;
  }

  /* ---- 4. ASSET HEALTH (Preserved under Devices & Handover) ---- */
  const ASSET_PAGE_SIZE = 15;

  function renderAssets(targetEl) {
    const el = targetEl || document.getElementById("devicesSubContent");
    const ov = state.data.overview;
    const imp = state.data.impact;
    const devs = state.data.devices;
    if (!ov || !imp || !devs) {
      el.innerHTML = `<div class="card empty-state">Loading asset health…</div>`;
      return;
    }

    const ah = imp.asset_health || {};
    const fleet = ov.fleet || { total: 0, fresh: 0, stale: 0, never_seen: 0, clock_anomaly: 0 };
    const allDevs = devs.devices || [];

    const byTypeBars = (ah.by_device_type || [])
      .map(
        (t) => `
        <div class="bar-row">
          <div class="bar-meta">
            <span><strong>${esc(humanizeDeviceType(t.device_type))}</strong> <span class="muted">(${t.fresh}/${t.total} fresh · ${t.stale} stale · ${t.never_seen} never connected)</span></span>
            <strong class="num">${t.availability_pct}%</strong>
          </div>
          <div class="bar-track">
            <div class="bar-fill" style="width:${t.availability_pct}%"></div>
          </div>
        </div>
      `
      )
      .join("");

    const totalGaps = Number(ah.total_downtime_gaps || 0);
    const gapBadge =
      totalGaps > 0
        ? `<span class="badge badge-amber num">${totalGaps} total gap${totalGaps === 1 ? "" : "s"}</span>`
        : `<span class="badge badge-slate num">0 gaps in window</span>`;

    const gapRows = ((imp.occupancy_coverage && imp.occupancy_coverage.top_gap_devices) || [])
      .map(
        (g) => `
        <tr>
          <td><strong>${esc(g.device_code)}</strong></td>
          <td class="num">${g.gap_count}</td>
          <td class="num">${(Number(g.coverage_ratio || 0) * 100).toFixed(1)}%</td>
          <td class="num">${g.observed_events} / ${g.expected_events}</td>
        </tr>
      `
      )
      .join("");

    const deviceTypes = Array.from(new Set(allDevs.map((d) => d.device_type).filter(Boolean))).sort();
    const needle = (state.assetSearch || "").trim().toLowerCase();
    const typeFilter = state.assetDeviceType || "";

    const filteredDevs = allDevs.filter((d) => {
      if (state.assetFreshness && d.freshness_status !== state.assetFreshness) return false;
      if (typeFilter && d.device_type !== typeFilter) return false;
      if (needle) {
        const hay = `${d.device_code} ${d.room_name} ${d.building_name} ${humanizeDeviceType(d.device_type)} ${d.device_type}`.toLowerCase();
        if (!hay.includes(needle)) return false;
      }
      return true;
    });

    const totalFiltered = filteredDevs.length;
    const totalPages = Math.max(1, Math.ceil(totalFiltered / ASSET_PAGE_SIZE));
    const currentPage = Math.min(Math.max(1, Number(state.assetPage) || 1), totalPages);
    state.assetPage = currentPage;
    const startIdx = (currentPage - 1) * ASSET_PAGE_SIZE;
    const pageDevs = filteredDevs.slice(startIdx, startIdx + ASSET_PAGE_SIZE);
    const showingStart = totalFiltered === 0 ? 0 : startIdx + 1;
    const showingEnd = startIdx + pageDevs.length;

    const devRows = pageDevs
      .map((d) => {
        const primaryReading = formatDevicePrimaryReading(d);
        return `
          <tr class="clickable-row" data-inspect-device="${esc(d.device_id)}">
            <td class="fleet-dev-code"><strong>${esc(d.device_code)}</strong></td>
            <td>${esc(d.building_name)} · ${esc(d.room_name)}</td>
            <td><span class="badge badge-slate">${esc(humanizeDeviceType(d.device_type))}</span></td>
            <td>${freshnessBadge(d.freshness_status)}</td>
            <td class="num">${esc(fmtAge(d.age_seconds))}</td>
            <td class="muted">${esc(primaryReading)}</td>
            <td class="num muted">${esc(fmtTimeShort(d.last_event_timestamp))}</td>
            <td><button type="button" class="btn btn-secondary spaces-inspect-btn" data-inspect-device="${esc(d.device_id)}">Troubleshoot</button></td>
          </tr>
        `;
      })
      .join("");

    const typeOptions = [
      `<option value="">All Device Types (${allDevs.length})</option>`,
      ...deviceTypes.map((dt) => {
        const cnt = allDevs.filter((d) => d.device_type === dt).length;
        return `<option value="${esc(dt)}" ${typeFilter === dt ? "selected" : ""}>${esc(humanizeDeviceType(dt))} (${cnt})</option>`;
      }),
    ].join("");

    el.innerHTML = `
      <div class="callout violet">
        <strong>Diagnostic &amp; Predictive Boundary:</strong> ${esc(ah.predictive_maintenance_note)} Telemetry silence (stale or never connected) indicates missing data, not a confirmed hardware failure.
      </div>

      <div class="fleet-status-grid">
        <article class="card kpi-card fleet-kpi-fresh">
          <div class="kpi-label">Fresh</div>
          <div class="kpi-value ${fleet.fresh > 0 ? "text-emerald" : "muted"}">${fleet.fresh}</div>
          <div class="kpi-sub">Reporting within ${state.threshold}s SLA</div>
        </article>
        <article class="card kpi-card fleet-kpi-stale">
          <div class="kpi-label">Stale</div>
          <div class="kpi-value ${fleet.stale > 0 ? "text-amber" : "muted"}">${fleet.stale}</div>
          <div class="kpi-sub">Previously reported · currently silent</div>
        </article>
        <article class="card kpi-card fleet-kpi-never">
          <div class="kpi-label">Never Connected</div>
          <div class="kpi-value ${fleet.never_seen > 0 ? "text-rose" : "muted"}">${fleet.never_seen}</div>
          <div class="kpi-sub">Provisioned · zero events received</div>
        </article>
        <article class="card kpi-card fleet-kpi-clock">
          <div class="kpi-label">Clock Sync Issue</div>
          <div class="kpi-value ${fleet.clock_anomaly > 0 ? "text-violet" : "muted"}">${fleet.clock_anomaly}</div>
          <div class="kpi-sub">Future or skewed device timestamps</div>
        </article>
      </div>

      <div class="grid-2">
        <article class="card">
          <div class="panel-header">
            <div>
              <h2>Reporting Ratio by Device Type</h2>
              <p class="panel-sub">Observed event-time freshness within ${state.threshold}s window (neutral scale)</p>
            </div>
          </div>
          <div class="component-bars">${byTypeBars}</div>
        </article>

        <article class="card">
          <div class="panel-header">
            <div>
              <h2>Telemetry Downtime Gaps (${state.hours}h)</h2>
              <p class="panel-sub">Consecutive event intervals &gt; 3× expected 10s cadence</p>
            </div>
            ${gapBadge}
          </div>
          <div class="table-wrap">
            <table class="data-table">
              <thead><tr><th>Device</th><th class="num">Gaps</th><th class="num">Coverage</th><th class="num">Observed / Expected</th></tr></thead>
              <tbody>
                ${gapRows || `<tr><td colspan="4" class="empty-state">No downtime gaps recorded in this window (zero gaps does not confirm live reporting when devices are silent).</td></tr>`}
              </tbody>
            </table>
          </div>
        </article>
      </div>

      <article class="card">
        <div class="panel-header fleet-table-header">
          <div>
            <h2>Device Fleet Inventory (${totalFiltered}${totalFiltered !== allDevs.length ? ` of ${allDevs.length}` : ""})</h2>
            <p class="panel-sub">Filter by connectivity state, device type, or search; select any device to inspect evidence</p>
          </div>
          <div class="fleet-controls">
            <select id="assetDeviceTypeFilter" class="clean-select" aria-label="Filter by device type">
              ${typeOptions}
            </select>
            <input type="search" id="assetSearchInput" class="search-input" value="${esc(state.assetSearch)}" placeholder="Search device, room, building…" aria-label="Search devices" />
          </div>
        </div>
        <div class="pill-row" id="assetFreshnessPills">
          ${[
            ["", `All (${fleet.total})`],
            ["fresh", `Fresh (${fleet.fresh})`],
            ["stale", `Stale (${fleet.stale})`],
            ["never_seen", `Never connected (${fleet.never_seen})`],
            ["clock_anomaly", `Clock sync issue (${fleet.clock_anomaly})`],
          ]
            .map(
              ([val, lbl]) =>
                `<button type="button" class="pill ${state.assetFreshness === val ? "active" : ""}" data-asset-fresh="${esc(val)}">${esc(lbl)}</button>`
            )
            .join("")}
        </div>
        <div class="table-wrap">
          <table class="data-table fleet-table">
            <thead>
              <tr><th>Device</th><th>Location</th><th>Type</th><th>Status</th><th class="num">Age</th><th>Latest Reading</th><th class="num">Event Time</th><th>Action</th></tr>
            </thead>
            <tbody>
              ${devRows || `<tr><td colspan="8" class="empty-state">No devices match the current filters.</td></tr>`}
            </tbody>
          </table>
        </div>
        <div class="fleet-pagination" aria-label="Device fleet pagination">
          <span class="muted">Showing <strong class="num">${showingStart}–${showingEnd}</strong> of <strong class="num">${totalFiltered}</strong> device${totalFiltered === 1 ? "" : "s"}</span>
          <div class="fleet-page-controls">
            <button type="button" class="btn btn-secondary fleet-page-btn" data-asset-page="${currentPage - 1}" ${currentPage <= 1 ? "disabled" : ""}>Previous</button>
            <span class="fleet-page-indicator num">Page ${currentPage} of ${totalPages}</span>
            <button type="button" class="btn btn-secondary fleet-page-btn" data-asset-page="${currentPage + 1}" ${currentPage >= totalPages ? "disabled" : ""}>Next</button>
          </div>
        </div>
      </article>
    `;
  }

  /* ---- 4b. COMMISSIONING READINESS (Preserved under Devices & Handover) ---- */
  function commissioningStatusBadge(status) {
    if (status === "complete") {
      return `<span class="badge badge-cyan">All Reporting</span>`;
    }
    if (status === "partial") {
      return `<span class="badge badge-slate">Partial Reporting</span>`;
    }
    return `<span class="badge badge-amber">Needs Verification</span>`;
  }

  function renderCommissioning(targetEl) {
    const el = targetEl || document.getElementById("devicesSubContent");
    const c = state.data.commissioning;
    if (!c) {
      el.innerHTML = `<div class="card empty-state">Loading commissioning readiness…</div>`;
      return;
    }

    const s = c.summary || {};
    const bBars = (c.buildings || [])
      .map(
        (b) => `
        <div class="bar-row">
          <div class="bar-meta">
            <span><strong>${esc(b.building_name)}</strong> <span class="muted">(${b.fresh}/${b.provisioned} fresh · ${b.stale} stale · ${b.never_seen} never connected)</span></span>
            <strong class="num">${b.live_reporting_pct}%</strong>
          </div>
          <div class="bar-track">
            <div class="bar-fill" style="width:${b.live_reporting_pct}%"></div>
          </div>
        </div>
      `
      )
      .join("");

    const floorRows = (c.floors || [])
      .map(
        (fl) => `
        <tr>
          <td><strong>${esc(fl.building_name)}</strong> · ${esc(fl.floor_name)}</td>
          <td class="num">${fl.provisioned}</td>
          <td class="num ${fl.fresh > 0 ? "text-emerald" : "muted"}">${fl.fresh}</td>
          <td class="num ${fl.stale > 0 ? "text-amber" : "muted"}">${fl.stale}</td>
          <td class="num ${fl.never_seen > 0 ? "text-rose" : "muted"}">${fl.never_seen}</td>
          <td class="num"><strong>${fl.live_reporting_pct}%</strong></td>
          <td>${commissioningStatusBadge(fl.status)}</td>
        </tr>
      `
      )
      .join("");

    const filteredRooms = (c.rooms || []).filter((rm) => {
      if (state.commissioningFilter === "incomplete") return rm.status !== "complete";
      if (state.commissioningFilter === "complete") return rm.status === "complete";
      return true;
    });

    const roomRows = filteredRooms
      .map((rm) => {
        const attnHtml = (rm.attention_devices || [])
          .map(
            (d) =>
              `<button type="button" class="pill comm-dev-chip" data-inspect-device="${esc(d.device_id)}">${esc(d.device_code)} · ${esc(freshnessLabel(d.freshness_status))}</button>`
          )
          .join(" ");
        return `
          <tr>
            <td><strong>${esc(rm.room_name)}</strong> <span class="muted">(${esc(humanizeRoomType(rm.room_type))})</span></td>
            <td class="muted">${esc(rm.building_name)} · ${esc(rm.floor_name)}</td>
            <td class="num">${rm.fresh} / ${rm.provisioned}</td>
            <td class="num"><strong>${rm.live_reporting_pct}%</strong></td>
            <td>${commissioningStatusBadge(rm.status)}</td>
            <td><div class="comm-chip-wrap">${attnHtml || `<span class="muted">All reporting</span>`}</div></td>
          </tr>
        `;
      })
      .join("");

    const silentTotal = Number(s.never_seen || 0) + Number(s.stale || 0);

    el.innerHTML = `
      <div class="callout warn">
        <strong>Inventory &amp; Handover Provenance:</strong> ${esc(c.inventory_disclaimer)} Handover sign-off documentation is not connected in this POC; missing telemetry or handover records are shown as needing verification, not confirmed commissioning failures. No pass/fail percentage threshold is assumed.
      </div>

      <div class="fleet-status-grid">
        <article class="card kpi-card">
          <div class="kpi-label">Provisioned Devices (POC)</div>
          <div class="kpi-value text-cyan">${s.provisioned}</div>
          <div class="kpi-sub">${s.ever_reported} ever reported (${s.commissioning_seen_pct}%)</div>
        </article>
        <article class="card kpi-card">
          <div class="kpi-label">Live Reporting Within SLA</div>
          <div class="kpi-value ${s.fresh > 0 ? "text-emerald" : "muted"}">${s.fresh} / ${s.provisioned}</div>
          <div class="kpi-sub">${s.live_reporting_pct}% fresh within ${state.threshold}s</div>
        </article>
        <article class="card kpi-card">
          <div class="kpi-label">Silent or Never Connected</div>
          <div class="kpi-value ${silentTotal > 0 ? "text-amber" : "muted"}">${silentTotal}</div>
          <div class="kpi-sub">${s.never_seen} never connected · ${s.stale} stale · ${s.clock_anomaly} clock sync issue</div>
        </article>
        <article class="card kpi-card">
          <div class="kpi-label">Rooms Fully Reporting</div>
          <div class="kpi-value ${s.ready_rooms > 0 ? "text-cyan" : "muted"}">${s.ready_rooms} / ${s.total_rooms}</div>
          <div class="kpi-sub">${s.incomplete_rooms} room(s) need telemetry verification</div>
        </article>
      </div>

      <div class="comm-summary-grid">
        <article class="card">
          <div class="panel-header">
            <div>
              <h2>Reporting Ratio by Building</h2>
              <p class="panel-sub">Observed live reporting ratio (no pass/fail threshold applied)</p>
            </div>
          </div>
          <div class="component-bars">${bBars}</div>
        </article>

        <article class="card">
          <div class="panel-header">
            <div>
              <h2>Reporting Breakdown by Floor (${(c.floors || []).length} Floors)</h2>
              <p class="panel-sub">Provisioned vs fresh, stale, and never-connected counts</p>
            </div>
          </div>
          <div class="table-wrap">
            <table class="data-table comm-floor-table">
              <thead><tr><th>Floor</th><th class="num">Prov</th><th class="num">Fresh</th><th class="num">Stale</th><th class="num">Never</th><th class="num">Live %</th><th>State</th></tr></thead>
              <tbody>${floorRows}</tbody>
            </table>
          </div>
        </article>
      </div>

      <article class="card">
        <div class="panel-header">
          <div>
            <h2>Room Telemetry Verification Checklist (${filteredRooms.length} Rooms)</h2>
            <p class="panel-sub">Select any device chip to inspect its troubleshooting evidence</p>
          </div>
        </div>
        <div class="pill-row">
          ${[
            ["all", `All Rooms (${(c.rooms || []).length})`],
            ["incomplete", `Needs Verification (${s.incomplete_rooms})`],
            ["complete", `All Reporting (${s.ready_rooms})`],
          ]
            .map(
              ([val, lbl]) =>
                `<button type="button" class="pill ${state.commissioningFilter === val ? "active" : ""}" data-comm-filter="${esc(val)}">${esc(lbl)}</button>`
            )
            .join("")}
        </div>
        <div class="table-wrap">
          <table class="data-table">
            <thead>
              <tr><th>Room</th><th>Building · Floor</th><th class="num">Fresh / Prov</th><th class="num">Live %</th><th>State</th><th>Devices Needing Verification</th></tr>
            </thead>
            <tbody>${roomRows || `<tr><td colspan="6" class="empty-state">No rooms match this filter.</td></tr>`}</tbody>
          </table>
        </div>
      </article>
    `;
  }

  /* ---- 5. BUILDING OPERATIONS (Preserved under Spaces & Comfort) ---- */
  function formatDevicePrimaryReading(d) {
    const m = d.latest_measurements || d.measurements || {};
    const keys = Object.keys(m);
    if (!keys.length) return "No telemetry";
    const parts = [];
    if (typeof m.temperature === "number") parts.push(`${Number(m.temperature).toFixed(1)}°C`);
    if (typeof m.humidity === "number") parts.push(`${Number(m.humidity).toFixed(1)}% RH`);
    if (typeof m.power === "number") {
      parts.push(d.device_type === "smart_lighting" ? fmtWatts(m.power) : fmtKw(m.power));
    }
    if (typeof m.energy === "number") parts.push(`${Number(m.energy).toFixed(2)} kWh`);
    if (typeof m.occupancy === "boolean") parts.push(m.occupancy ? "Occupied" : "Vacant");
    if (typeof m.mode === "string") parts.push(m.mode);
    if (typeof m.air_quality === "number") parts.push(`AQ ${Number(m.air_quality).toFixed(0)} (unratified)`);
    if (parts.length) return parts.join(" · ");
    return keys
      .slice(0, 3)
      .map((k) => `${k}: ${typeof m[k] === "number" ? Number(m[k]).toFixed(1) : m[k]}`)
      .join(" · ");
  }

  function renderOperations(targetEl) {
    const el = targetEl || document.getElementById("spacesSubContent");
    const ov = state.data.overview;
    const devs = state.data.devices;
    if (!ov || !devs) {
      el.innerHTML = `<div class="card empty-state">Loading building operations…</div>`;
      return;
    }

    const allRooms = ov.rooms || [];
    const roomTypes = Array.from(new Set(allRooms.map((r) => r.room_type).filter(Boolean))).sort();
    const searchQ = (state.roomSearch || "").trim().toLowerCase();
    const typeFilter = state.roomTypeFilter || "";

    const rooms = allRooms.filter((r) => {
      if (typeFilter && r.room_type !== typeFilter) return false;
      if (!searchQ) return true;
      const hay = `${r.room_name} ${r.building_name} ${humanizeRoomType(r.room_type)} ${r.room_type}`.toLowerCase();
      return hay.includes(searchQ);
    });

    if (rooms.length && !rooms.some((r) => r.room_id === state.selectedRoomId)) {
      state.selectedRoomId = rooms[0].room_id;
    }
    const selectedRoom = rooms.find((r) => r.room_id === state.selectedRoomId) || rooms[0] || null;
    const roomDevs = selectedRoom
      ? (devs.devices || []).filter((d) => d.room_id === selectedRoom.room_id)
      : [];

    const typePills = [
      `<button type="button" class="pill ${!typeFilter ? "active" : ""}" data-room-type="">All (${allRooms.length})</button>`,
      ...roomTypes.map((rt) => {
        const count = allRooms.filter((r) => r.room_type === rt).length;
        return `<button type="button" class="pill ${typeFilter === rt ? "active" : ""}" data-room-type="${esc(rt)}">${esc(humanizeRoomType(rt))} (${count})</button>`;
      }),
    ].join("");

    const tiles = rooms
      .map((r) => {
        const thermalAlert = r.room_type === "server_room" && r.temperature_c !== null && r.temperature_c >= 22.0;
        const occTag =
          r.occupied === true
            ? `<span class="badge badge-violet">Occupied</span>`
            : r.occupied === false
            ? `<span class="badge badge-slate">Vacant</span>`
            : `<span class="badge badge-slate">Occ. Unavailable</span>`;
        const freshClass = r.fresh_count > 0 ? "text-emerald" : "text-amber";
        return `
          <button type="button" class="room-tile ${selectedRoom && r.room_id === selectedRoom.room_id ? "selected" : ""} ${thermalAlert ? "alert-thermal" : ""}" data-room-id="${esc(r.room_id)}">
            <div class="room-tile-head">
              <span class="room-name">${esc(r.room_name)}</span>
              ${occTag}
            </div>
            <div class="room-tile-sub">${esc(r.building_name)} · ${esc(humanizeRoomType(r.room_type))}</div>
            <div class="room-metrics num">
              <span>${r.temperature_c !== null ? fmtNum(r.temperature_c, "°C", 1) : "Temp —"}</span>
              <span class="${freshClass}">${r.fresh_count}/${r.device_count} live</span>
            </div>
          </button>
        `;
      })
      .join("");

    const selectedDevsHtml = roomDevs
      .map((d) => {
        const primaryStr = formatDevicePrimaryReading(d);
        return `
          <tr class="clickable-row" data-inspect-device="${esc(d.device_id)}">
            <td class="spaces-dev-code"><strong>${esc(d.device_code)}</strong></td>
            <td>${esc(humanizeDeviceType(d.device_type))}</td>
            <td>${freshnessBadge(d.freshness_status)}</td>
            <td class="muted">${esc(primaryStr)}</td>
            <td><button type="button" class="btn btn-secondary spaces-inspect-btn" data-inspect-device="${esc(d.device_id)}">Inspect</button></td>
          </tr>
        `;
      })
      .join("");

    const techRows = roomDevs
      .map((d) => {
        const m = d.latest_measurements || d.measurements || {};
        const rawStr = Object.entries(m)
          .map(([k, v]) => `${k}=${typeof v === "number" ? Number(v).toFixed(2) : v}`)
          .join(", ");
        return `<li><strong>${esc(d.device_code)}</strong> (<code>${esc(d.device_type)}</code> · last seen ${esc(fmtTimeShort(d.last_event_timestamp))}): <code>${esc(rawStr || "none")}</code></li>`;
      })
      .join("");

    const occInspectorVal =
      !selectedRoom
        ? "—"
        : selectedRoom.occupied === true
        ? "Occupied"
        : selectedRoom.occupied === false
        ? "Vacant"
        : "Unavailable";

    const roomFreshBadge = selectedRoom
      ? selectedRoom.fresh_count > 0
        ? `<span class="badge badge-emerald num">${selectedRoom.fresh_count}/${selectedRoom.device_count} live</span>`
        : `<span class="badge badge-amber num">0/${selectedRoom.device_count} live</span>`
      : "";

    el.innerHTML = `
      <div class="spaces-ops-grid">
        <article class="card">
          <div class="panel-header">
            <div>
              <h2>Room Operational Matrix (${rooms.length}${rooms.length !== allRooms.length ? ` of ${allRooms.length}` : ""} Rooms)</h2>
              <p class="panel-sub">Select a room to inspect its devices, freshness, and latest readings</p>
            </div>
          </div>
          <div class="spaces-filter-bar">
            <input type="search" id="roomSearchInput" class="search-input" value="${esc(state.roomSearch)}" placeholder="Search room, building, or type…" aria-label="Search rooms" />
            <div class="pill-row spaces-room-pills">${typePills}</div>
          </div>
          <div class="rooms-grid" id="opsRoomsGrid">${tiles || `<div class="empty-state">No rooms match the current filter.</div>`}</div>
        </article>

        <article class="card">
          <div class="panel-header">
            <div>
              <h2>${selectedRoom ? esc(selectedRoom.room_name) : "Room Inspector"}</h2>
              <p class="panel-sub">${selectedRoom ? `${esc(selectedRoom.building_name)} · ${esc(humanizeRoomType(selectedRoom.room_type))}` : "Select a room"}</p>
            </div>
            ${roomFreshBadge}
          </div>
          ${
            selectedRoom
              ? `
            <div class="evidence-grid">
              <div class="evidence-tile">
                <div class="evidence-label">Temperature</div>
                <div class="evidence-value num">${selectedRoom.temperature_c !== null ? fmtNum(selectedRoom.temperature_c, "°C", 1) : "—"}</div>
              </div>
              <div class="evidence-tile">
                <div class="evidence-label">Occupancy</div>
                <div class="evidence-value ${selectedRoom.occupied === null ? "muted" : ""}">${occInspectorVal}</div>
              </div>
              <div class="evidence-tile">
                <div class="evidence-label">Assigned Devices</div>
                <div class="evidence-value num">${roomDevs.length}</div>
              </div>
            </div>
            <div class="table-wrap">
              <table class="data-table spaces-inspector-table">
                <thead><tr><th>Device</th><th>Type</th><th>Freshness</th><th>Latest Reading</th><th>Action</th></tr></thead>
                <tbody>${selectedDevsHtml || `<tr><td colspan="5" class="empty-state">No devices assigned.</td></tr>`}</tbody>
              </table>
            </div>
            <details class="spaces-meta-details">
              <summary>Technical metadata &amp; raw readings</summary>
              <div class="spaces-meta-body">
                <div><strong>Room ID:</strong> <code>${esc(selectedRoom.room_id)}</code> · <strong>Raw Type:</strong> <code>${esc(selectedRoom.room_type)}</code></div>
                <ul class="spaces-raw-list">${techRows || `<li class="muted">No device telemetry records.</li>`}</ul>
              </div>
            </details>
          `
              : `<div class="empty-state">Select a room to inspect live telemetry.</div>`
          }
        </article>
      </div>
    `;
  }

  /* ---- 6. INDOOR ENVIRONMENT (Preserved under Spaces & Comfort) ---- */
  function renderEnvironment(targetEl) {
    const el = targetEl || document.getElementById("spacesSubContent");
    const ov = state.data.overview;
    const imp = state.data.impact;
    const tr = state.data.trends;
    if (!imp) {
      el.innerHTML = `<div class="card empty-state">Loading indoor environment…</div>`;
      return;
    }

    const eh = imp.environment_hvac || {};
    const th = imp.thermal_summary || { server_exceedance_count: 0, server_rooms_total: 0 };
    const byType = (imp.asset_health && imp.asset_health.by_device_type) || [];
    const envHealth = byType.find((t) => t.device_type === "environmental_sensor");
    const hasFreshEnv = !envHealth || envHealth.fresh > 0;

    const activeBuilding = ((ov && ov.buildings) || []).find((b) => b.building_id === state.buildingId);
    const scopePrefix = activeBuilding ? activeBuilding.building_name : "Campus";

    const serverSlaValue =
      !hasFreshEnv && th.server_exceedance_count === 0
        ? "—"
        : `${th.server_exceedance_count} / ${th.server_rooms_total}`;
    const serverSlaClass =
      th.server_exceedance_count > 0
        ? "text-rose"
        : !hasFreshEnv
        ? "muted"
        : "text-emerald";
    const serverSlaSub =
      !hasFreshEnv && th.server_exceedance_count === 0
        ? `Live check unavailable (${envHealth ? `${envHealth.stale} stale env sensors` : "no fresh sensors"}) · ${eh.server_temp_exceedances || 0} window exceedance(s)`
        : `Server rooms ≥ 22.0°C (${eh.server_temp_exceedances || 0} samples in ${state.hours}h)`;

    const tempRangeSub =
      eh.min_temp_c !== null && eh.min_temp_c !== undefined && eh.max_temp_c !== null && eh.max_temp_c !== undefined
        ? `Range ${fmtNum(eh.min_temp_c, "°C", 1)} – ${fmtNum(eh.max_temp_c, "°C", 1)}`
        : "No temperature readings in window";

    const humSub =
      eh.avg_humidity_pct !== null && eh.avg_humidity_pct !== undefined
        ? "Window mean across reporting sensors"
        : "No humidity readings in window";

    const envFreshBadge = envHealth
      ? envHealth.fresh > 0
        ? `<span class="badge badge-emerald">${envHealth.fresh}/${envHealth.total} Env Sensors Live</span>`
        : `<span class="badge badge-amber">0/${envHealth.total} Env Sensors Live (${envHealth.stale} Stale)</span>`
      : "";

    const roomRows = (eh.rooms || [])
      .map((r) => {
        const rangeStr =
          r.min_temp_c !== null && r.min_temp_c !== undefined && r.max_temp_c !== null && r.max_temp_c !== undefined
            ? `${fmtNum(r.min_temp_c, "°C", 1)} – ${fmtNum(r.max_temp_c, "°C", 1)}`
            : "—";
        const aqCell =
          r.avg_air_quality !== null && r.avg_air_quality !== undefined
            ? `${fmtNum(r.avg_air_quality, "", 0)} <span class="badge badge-violet spaces-unratified-tag">Unratified</span>`
            : `<span class="muted">—</span>`;
        return `
        <tr>
          <td><strong>${esc(r.room_name)}</strong> <span class="muted">(${esc(humanizeRoomType(r.room_type))})</span></td>
          <td class="num">${fmtNum(r.avg_temp_c, "°C", 1)}</td>
          <td class="num muted">${rangeStr}</td>
          <td class="num">${fmtNum(r.avg_humidity_pct, "%", 1)}</td>
          <td class="num">${aqCell}</td>
          <td class="num">${fmtNum(r.hvac_cooling_duty_pct, "%", 1)}</td>
          <td class="num">${r.server_temp_exceedances > 0 ? `<span class="badge badge-rose">${r.server_temp_exceedances}</span>` : `<span class="muted">0</span>`}</td>
        </tr>
      `;
      })
      .join("");

    el.innerHTML = `
      <div class="callout warn spaces-governance-bar">
        <div class="spaces-governance-copy">
          <strong>Measurement &amp; Unit Governance:</strong> Temperature (°C) and Relative Humidity (% RH) are ratified POC units. Air quality is an <strong>unratified raw index</strong> (${esc(eh.air_quality_unit || "unratified")}) and must not be interpreted as calibrated CO₂ ppm or air-quality compliance. Missing or stale readings are shown as unavailable, never healthy.
        </div>
        ${envFreshBadge ? `<div class="spaces-governance-badge">${envFreshBadge}</div>` : ""}
      </div>

      <div class="spaces-kpi-grid">
        <article class="card kpi-card">
          <div class="kpi-label">${esc(scopePrefix)} Avg Temperature</div>
          <div class="kpi-value ${eh.avg_temp_c !== null && eh.avg_temp_c !== undefined ? "text-cyan" : "muted"}">${fmtNum(eh.avg_temp_c, "°C", 1)}</div>
          <div class="kpi-sub">${esc(tempRangeSub)}</div>
        </article>
        <article class="card kpi-card">
          <div class="kpi-label">Server Room Thermal Check</div>
          <div class="kpi-value ${serverSlaClass}">${serverSlaValue}</div>
          <div class="kpi-sub">${esc(serverSlaSub)}</div>
        </article>
        <article class="card kpi-card">
          <div class="kpi-label">HVAC Cooling Duty Cycle</div>
          <div class="kpi-value ${eh.hvac_cooling_duty_pct !== null && eh.hvac_cooling_duty_pct !== undefined ? "text-amber" : "muted"}">${fmtNum(eh.hvac_cooling_duty_pct, "%", 1)}</div>
          <div class="kpi-sub">Share of HVAC observations in active cool mode</div>
        </article>
        <article class="card kpi-card">
          <div class="kpi-label">Avg Relative Humidity</div>
          <div class="kpi-value ${eh.avg_humidity_pct !== null && eh.avg_humidity_pct !== undefined ? "" : "muted"}">${fmtNum(eh.avg_humidity_pct, "%", 1)}</div>
          <div class="kpi-sub">${esc(humSub)}</div>
        </article>
        <article class="card kpi-card">
          <div class="energy-kpi-head">
            <div class="kpi-label">Air Quality (Raw)</div>
            <span class="badge badge-violet spaces-unratified-tag">Unratified</span>
          </div>
          <div class="kpi-value ${eh.avg_air_quality !== null && eh.avg_air_quality !== undefined ? "text-violet" : "muted"}">${fmtNum(eh.avg_air_quality, "", 0)}</div>
          <div class="kpi-sub">Unit: ${esc(eh.air_quality_unit || "unratified")}</div>
        </article>
      </div>

      <article class="card">
        <div class="panel-header">
          <div>
            <h2>${esc(scopePrefix)} vs Server Room Temperature Trend (${state.hours}h)</h2>
            <p class="panel-sub">5-minute aggregated buckets · Documented POC server room threshold: 22.0°C</p>
          </div>
        </div>
        <div class="chart-wrap">
          ${renderSvgLineChart(
            tr ? tr.series : [],
            [
              { key: "avg_temp_c", label: `${scopePrefix} Avg (°C)`, color: "#38bdf8" },
              { key: "server_temp_c", label: "Server Rooms (°C)", color: "#f43f5e" },
            ],
            "Temperature (°C)"
          )}
        </div>
      </article>

      <article class="card">
        <div class="panel-header">
          <div>
            <h2>Room Climate &amp; HVAC Observations (${state.hours}h)</h2>
            <p class="panel-sub">Window-aggregated measurements per room (missing values shown as —)</p>
          </div>
        </div>
        <div class="table-wrap">
          <table class="data-table">
            <thead>
              <tr><th>Room</th><th class="num">Avg Temp</th><th class="num">Min – Max</th><th class="num">Humidity</th><th class="num">Air Quality</th><th class="num">HVAC Cool Duty</th><th class="num">Server ≥22°C</th></tr>
            </thead>
            <tbody>
              ${roomRows || `<tr><td colspan="7" class="empty-state">No room climate records in window.</td></tr>`}
            </tbody>
          </table>
        </div>
      </article>
    `;
  }

  /* ---- 7. OCCUPANCY INTELLIGENCE (Preserved under Spaces & Comfort) ---- */
  function renderOccupancy(targetEl) {
    const el = targetEl || document.getElementById("spacesSubContent");
    const ov = state.data.overview;
    const imp = state.data.impact;
    const tr = state.data.trends;
    if (!ov || !imp) {
      el.innerHTML = `<div class="card empty-state">Loading occupancy intelligence…</div>`;
      return;
    }

    const oc = imp.occupancy_coverage || {};
    const ws = imp.waste_summary || { affected_rooms_count: 0, total_avoidable_load_w: 0 };
    const byType = (imp.asset_health && imp.asset_health.by_device_type) || [];
    const occHealth = byType.find((t) => t.device_type === "occupancy_sensor");
    const hvacHealth = byType.find((t) => t.device_type === "hvac");
    const lightHealth = byType.find((t) => t.device_type === "smart_lighting");
    const hasFreshEndUse =
      (!hvacHealth && !lightHealth) ||
      ((hvacHealth && hvacHealth.fresh > 0) || (lightHealth && lightHealth.fresh > 0));

    const activeBuilding = (ov.buildings || []).find((b) => b.building_id === state.buildingId);
    const scopePrefix = activeBuilding ? activeBuilding.building_name : "Campus";

    const allRooms = ov.rooms || [];
    const occRooms = allRooms.filter((r) => r.occupied !== null);
    const unavailableRoomsCount = allRooms.length - occRooms.length;

    const liveMonitored = Number((ov.occupancy && ov.occupancy.monitored_rooms) || 0);
    const liveOccupied = Number((ov.occupancy && ov.occupancy.occupied_rooms) || 0);
    const liveOccVal = liveMonitored > 0 ? `${liveOccupied} / ${liveMonitored}` : "—";
    const liveOccSub =
      liveMonitored > 0
        ? `${fmtNum(ov.occupancy.occupancy_rate_pct, "%", 1)} live occupancy across fresh sensors`
        : `Unavailable live (${occHealth ? `${occHealth.stale} stale${occHealth.never_seen ? `, ${occHealth.never_seen} never connected` : ""}` : "no fresh sensors"}) — missing data is not 0%`;

    const hasWindowBuckets = Number(oc.room_buckets_observed || 0) > 0;
    const windowUtilVal = hasWindowBuckets ? fmtNum(oc.deduplicated_occupancy_rate_pct, "%", 1) : "—";
    const windowUtilSub = hasWindowBuckets
      ? `${oc.room_buckets_occupied} / ${oc.room_buckets_observed} room-buckets occupied (deduplicated)`
      : "No occupancy observations in selected window";

    const wasteUnavailable = !hasFreshEndUse && ws.affected_rooms_count === 0;
    const wasteCountVal = wasteUnavailable ? "—" : String(ws.affected_rooms_count);
    const wasteCountSub = wasteUnavailable
      ? "Live check unavailable (no fresh HVAC/lighting telemetry)"
      : `${fmtKw(ws.total_avoidable_load_w)} combined HVAC/lighting load`;

    const roomTiles = occRooms
      .map(
        (r) => `
        <div class="room-tile" style="cursor:default;">
          <div class="room-tile-head">
            <span class="room-name">${esc(r.room_name)}</span>
            <span class="badge ${r.occupied ? "badge-violet" : "badge-slate"}">${r.occupied ? "Occupied" : "Vacant"}</span>
          </div>
          <div class="room-tile-sub">${esc(r.building_name)} · ${esc(humanizeRoomType(r.room_type))}</div>
          <div class="room-metrics num">
            <span>Temp: ${fmtNum(r.temperature_c, "°C", 1)}</span>
            <span>Devices: ${r.fresh_count}/${r.device_count} live</span>
          </div>
        </div>
      `
      )
      .join("");

    const occStatusBadge =
      occRooms.length > 0
        ? `<span class="badge badge-violet">${occRooms.length} live · ${unavailableRoomsCount} unavailable</span>`
        : `<span class="badge badge-amber">0 live · ${unavailableRoomsCount} unavailable</span>`;

    const occEmptyMsg =
      allRooms.length > 0
        ? `No fresh occupancy sensors are currently reporting across ${allRooms.length} room(s). Missing or stale occupancy data is shown as unavailable and is never treated as vacant.`
        : "No rooms available in the selected scope.";

    el.innerHTML = `
      <div class="grid-3 spaces-occ-kpi-grid">
        <article class="card kpi-card">
          <div class="kpi-label">Live Occupied Rooms</div>
          <div class="kpi-value ${liveMonitored > 0 ? "text-violet" : "muted"}">${liveOccVal}</div>
          <div class="kpi-sub">${esc(liveOccSub)}</div>
        </article>
        <article class="card kpi-card">
          <div class="kpi-label">Window Deduplicated Utilization (${state.hours}h)</div>
          <div class="kpi-value ${hasWindowBuckets ? "text-cyan" : "muted"}">${windowUtilVal}</div>
          <div class="kpi-sub">${esc(windowUtilSub)}</div>
        </article>
        <article class="card kpi-card">
          <div class="kpi-label">Vacant Rooms Drawing Active Load</div>
          <div class="kpi-value ${wasteUnavailable ? "muted" : "text-amber"}">${wasteCountVal}</div>
          <div class="kpi-sub">${esc(wasteCountSub)}</div>
        </article>
      </div>

      <article class="card">
        <div class="panel-header">
          <div>
            <h2>${esc(scopePrefix)} Room Occupancy Trajectory (${state.hours}h)</h2>
            <p class="panel-sub">Room-deduplicated 5-minute occupancy percentage on fixed 0–100% scale</p>
          </div>
          <span class="badge badge-slate">0–100% Fixed Scale</span>
        </div>
        <div class="chart-wrap">
          ${renderSvgLineChart(
            tr ? tr.series : [],
            [{ key: "occupancy_pct", label: "Occupied Rooms (%)", color: "#a78bfa" }],
            "Occupancy (%)",
            { yMin: 0, yMax: 100 }
          )}
        </div>
      </article>

      <article class="card">
        <div class="panel-header">
          <div>
            <h2>Live Room Occupancy Status (${occRooms.length} of ${allRooms.length} Rooms Reporting)</h2>
            <p class="panel-sub">Multi-sensor rooms deduplicated via logical OR per room · Missing telemetry is not inferred as vacant</p>
          </div>
          ${occStatusBadge}
        </div>
        <div class="rooms-grid">${roomTiles || `<div class="empty-state">${esc(occEmptyMsg)}</div>`}</div>
      </article>
    `;
  }

  /* ---- 8. DATA QUALITY & RELIABILITY (Preserved under Engineering & Data) ---- */
  function renderQuality(targetEl) {
    const el =
      targetEl ||
      document.getElementById(
        state.activeView === "eng-export" ? "view-eng-export" : "view-eng-trust"
      );
    const imp = state.data.impact;
    const q = state.data.quarantine;
    if (!imp || !q) {
      el.innerHTML = `<div class="card empty-state">Loading data quality &amp; reliability…</div>`;
      return;
    }

    const ih = imp.ingestion_health;
    const maxReason = Math.max(1, ...(q.by_reason || []).map((r) => r.count));
    const reasonBars = (q.by_reason || [])
      .map(
        (r) => `
        <div class="bar-row">
          <div class="bar-meta">
            <span><strong>${esc(r.rejection_reason)}</strong></span>
            <strong class="num">${r.count}</strong>
          </div>
          <div class="bar-track">
            <div class="bar-fill amber" style="width:${((r.count / maxReason) * 100).toFixed(1)}%"></div>
          </div>
        </div>
      `
      )
      .join("");

    const recentRows = (q.recent || [])
      .map(
        (row) => `
        <tr>
          <td class="num">${esc(fmtTimeShort(row.quarantined_at))}</td>
          <td><span class="badge badge-amber">${esc(row.rejection_reason)}</span></td>
          <td class="contract-code">${esc(row.event_id || "NULL (raw/malformed)")}</td>
          <td class="contract-code">${esc(row.device_id || "NULL (unattributed)")}</td>
        </tr>
      `
      )
      .join("");

    el.innerHTML = `
      <div class="grid-kpi">
        <article class="card kpi-card">
          <div class="kpi-label">Acceptance Rate (${state.hours}h)</div>
          <div class="kpi-value text-emerald">${fmtNum(ih.acceptance_rate_pct, "%", 2)}</div>
          <div class="kpi-sub">${ih.persisted_telemetry_count} persisted · ${ih.dedup_processed_count} dedup tracked</div>
        </article>
        <article class="card kpi-card">
          <div class="kpi-label">Quarantined Payloads (24h)</div>
          <div class="kpi-value text-amber">${q.total_quarantined}</div>
          <div class="kpi-sub">Isolated durably before ACK (zero silent drops)</div>
        </article>
        <article class="card kpi-card">
          <div class="kpi-label">Ingestion Lag (p50 / p95)</div>
          <div class="kpi-value text-cyan">${fmtNum(ih.p50_lag_seconds, "s", 2)} / ${fmtNum(ih.p95_lag_seconds, "s", 2)}</div>
          <div class="kpi-sub">Max lag ${fmtNum(ih.max_lag_seconds, "s", 2)} (OPS-004)</div>
        </article>
        <article class="card kpi-card">
          <div class="kpi-label">Negative Lag / Clock Skew</div>
          <div class="kpi-value ${ih.negative_lag_count > 0 ? "text-rose" : "text-emerald"}">${ih.negative_lag_count}</div>
          <div class="kpi-sub">Events with event_time &gt; ingested_at</div>
        </article>
      </div>

      <div class="grid-2">
        <article class="card">
          <div class="panel-header">
            <div>
              <h2>Quarantine Breakdown by Rejection Reason (24h)</h2>
              <p class="panel-sub">Duplicate JSON keys, unknown devices, schema &amp; obsolete-topic isolation</p>
            </div>
          </div>
          <div class="component-bars">
            ${reasonBars || `<div class="empty-state">No quarantined payloads in the last 24h.</div>`}
          </div>
        </article>

        <article class="card">
          <div class="panel-header">
            <div>
              <h2>Recent Durable Quarantine Ledger</h2>
              <p class="panel-sub">Latest isolated payloads from public.telemetry_quarantine</p>
            </div>
          </div>
          <div class="table-wrap">
            <table class="data-table">
              <thead><tr><th>Time (UTC)</th><th>Rejection Reason</th><th>Event ID</th><th>Device ID</th></tr></thead>
              <tbody>
                ${recentRows || `<tr><td colspan="4" class="empty-state">No quarantined records.</td></tr>`}
              </tbody>
            </table>
          </div>
        </article>
      </div>

      <article class="card">
        <div class="panel-header">
          <div>
            <h2>Bounded Data Workspace Export (Read-Only)</h2>
            <p class="panel-sub">Safe historical telemetry export via query_historical_readings · Max 90-day window · Max 5,000 rows</p>
          </div>
          <span class="badge badge-cyan">CSV / JSON · Simulated Demo Data</span>
        </div>
        <div class="scope-fields" style="margin-bottom:12px;">
          <label class="filter-field">
            <span>Format</span>
            <select id="exportFormatSel">
              <option value="csv" ${state.exportFormat === "csv" ? "selected" : ""}>CSV (UTF-8)</option>
              <option value="json" ${state.exportFormat === "json" ? "selected" : ""}>JSON (Structured)</option>
            </select>
          </label>
          <label class="filter-field">
            <span>Export Window (Max 90d)</span>
            <select id="exportHoursSel">
              <option value="2" ${state.exportHours === 2 ? "selected" : ""}>Last 2 hours</option>
              <option value="24" ${state.exportHours === 24 ? "selected" : ""}>Last 24 hours</option>
              <option value="168" ${state.exportHours === 168 ? "selected" : ""}>Last 7 days</option>
              <option value="720" ${state.exportHours === 720 ? "selected" : ""}>Last 30 days</option>
              <option value="2160" ${state.exportHours === 2160 ? "selected" : ""}>Last 90 days (Max)</option>
            </select>
          </label>
          <label class="filter-field">
            <span>Row Limit (Max 5,000)</span>
            <select id="exportLimitSel">
              <option value="250" ${state.exportLimit === 250 ? "selected" : ""}>250 rows</option>
              <option value="500" ${state.exportLimit === 500 ? "selected" : ""}>500 rows</option>
              <option value="1000" ${state.exportLimit === 1000 ? "selected" : ""}>1,000 rows</option>
              <option value="5000" ${state.exportLimit === 5000 ? "selected" : ""}>5,000 rows (Max)</option>
            </select>
          </label>
          <label class="filter-field">
            <span>Device Type</span>
            <select id="exportDeviceTypeSel">
              <option value="" ${state.exportDeviceType === "" ? "selected" : ""}>All Device Types</option>
              <option value="energy_meter" ${state.exportDeviceType === "energy_meter" ? "selected" : ""}>energy_meter</option>
              <option value="environmental_sensor" ${state.exportDeviceType === "environmental_sensor" ? "selected" : ""}>environmental_sensor</option>
              <option value="hvac" ${state.exportDeviceType === "hvac" ? "selected" : ""}>hvac</option>
              <option value="occupancy_sensor" ${state.exportDeviceType === "occupancy_sensor" ? "selected" : ""}>occupancy_sensor</option>
              <option value="smart_lighting" ${state.exportDeviceType === "smart_lighting" ? "selected" : ""}>smart_lighting</option>
            </select>
          </label>
        </div>
        <div style="display:flex;gap:10px;flex-wrap:wrap;align-items:center;">
          <button type="button" class="btn btn-primary" data-export-action="download">Download Bounded Export</button>
          <button type="button" class="btn btn-secondary" data-export-action="preview">Verify Export Bounds (JSON)</button>
          <span class="muted" style="font-size:12px;">Respects global Building Scope · Excludes quarantine rows</span>
        </div>
        ${state.exportPreviewMsg ? `<div class="callout" style="margin-top:12px;">${esc(state.exportPreviewMsg)}</div>` : ""}
      </article>
    `;
  }

  /* ---- 9A. ASK NEXUSCORE — STRUCTURED OPERATIONAL DECISION ASSISTANT (Increment 3.3) ---- */
  const ASK_SUGGESTED_QUESTIONS = [
    {
      label: "Operating Status",
      question: "Is the building operating normally?",
    },
    {
      label: "Priority Attention",
      question: "What needs my attention?",
    },
    {
      label: "Top Issue",
      question: "What is the most important current issue?",
    },
    {
      label: "Alert Evidence",
      question: "Why did this alert appear?",
    },
    {
      label: "Next Action",
      question: "What should I do next?",
    },
    {
      label: "Data Limits",
      question: "What information is unavailable?",
    },
  ];

  function classifyAskStatusBadge(resp) {
    const status = resp && resp.answer_status;
    const abstentions = (resp && resp.abstentions) || [];
    if (status === "answered") {
      return { label: "Answered", cls: "badge-emerald" };
    }
    if (status === "partial_answer") {
      return { label: "Partial", cls: "badge-amber" };
    }
    if (
      status === "abstained_missing_data" &&
      abstentions.some((a) => a.category === "clarification_required")
    ) {
      return { label: "Clarification Required", cls: "badge-violet" };
    }
    return { label: "Insufficient Evidence", cls: "badge-rose" };
  }

  async function submitAskQuestion(rawQuestion) {
    const cleaned = String(rawQuestion || "").trim();
    if (!cleaned) {
      state.askError = "Please enter an operational question or select one of the suggested questions above.";
      if (state.activeView === "ask") renderActiveView();
      return;
    }
    state.askQuestion = cleaned;
    state.askLoading = true;
    state.askError = "";
    if (state.activeView === "ask") renderActiveView();

    const body = {
      question: cleaned,
      hours: Number(state.hours) || 2,
      freshness_threshold_seconds: Number(state.threshold) || 30,
    };
    if (state.buildingId) body.building_id = state.buildingId;

    try {
      const res = await fetch("/api/demo/agent/ask", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        cache: "no-store",
        body: JSON.stringify(body),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(data.error || `HTTP ${res.status}`);
      }
      state.askResponse = data;
      state.askError = "";
    } catch (err) {
      state.askError = `Could not retrieve an operational answer right now (${err.message}).`;
    } finally {
      state.askLoading = false;
      if (state.activeView === "ask") renderActiveView();
    }
  }

  function renderAskNexusCore(targetEl) {
    const el = targetEl || document.getElementById("view-ask");
    if (!el) return;

    const bSel = document.getElementById("buildingFilter");
    const scopeLabel =
      state.buildingId && bSel && bSel.selectedOptions && bSel.selectedOptions[0]
        ? bSel.selectedOptions[0].textContent
        : "All Demo Buildings (Main Campus)";

    const chipsHtml = ASK_SUGGESTED_QUESTIONS.map(
      (item) => `
      <button type="button" class="ask-chip ${
        state.askQuestion === item.question ? "active" : ""
      }" data-ask-question="${esc(item.question)}" ${state.askLoading ? "disabled" : ""}>
        <span class="ask-chip-tag">${esc(item.label)}</span>
        <span class="ask-chip-text">${esc(item.question)}</span>
      </button>
    `
    ).join("");

    let resultHtml = "";
    if (state.askLoading) {
      resultHtml = `
        <div class="card ask-state-card">
          <div class="ask-loading-row">
            <span class="badge badge-cyan">Checking telemetry</span>
            <span>Evaluating verified read-only simulated building data for "${esc(state.askQuestion)}"…</span>
          </div>
        </div>
      `;
    } else if (state.askError) {
      resultHtml = `
        <div class="card ask-state-card">
          <div class="callout warn" style="margin-bottom:12px;">
            <strong>Unable to complete request:</strong> ${esc(state.askError)}
          </div>
          <button type="button" class="btn btn-primary" id="askRetryBtn">Try again</button>
        </div>
      `;
    } else if (!state.askResponse) {
      resultHtml = `
        <div class="card ask-state-card">
          <div class="empty-state" style="padding:22px 12px;">
            <strong>Ask an operational question</strong><br/>
            Choose a common question above or type your own question about building status, active alerts, energy use, room comfort, occupancy, or device health.
          </div>
        </div>
      `;
    } else {
      const r = state.askResponse;
      const badge = classifyAskStatusBadge(r);
      const freshness = r.data_freshness;
      const freshnessText = freshness
        ? `${freshness.reporting_devices}/${freshness.total_devices} devices reporting (${freshness.silent_devices} silent · ${freshness.freshness_sla_seconds}s SLA)`
        : "Point-in-time / summary scope";
      const evidenceItems = r.evidence || [];
      const unknowns = r.unknowns || [];
      const limitations = r.limitations || [];
      const abstentions = r.abstentions || [];
      const sources = r.sources || [];

      const nextActionText = r.recommended_next_step || "";
      const jumpTarget =
        nextActionText.toLowerCase().includes("device") ||
        nextActionText.toLowerCase().includes("handover")
          ? { view: "devices", label: "Open Devices & Handover" }
          : nextActionText.toLowerCase().includes("energy")
          ? { view: "energy", label: "Open Energy" }
          : nextActionText.toLowerCase().includes("space") ||
            nextActionText.toLowerCase().includes("comfort")
          ? { view: "spaces", label: "Open Spaces & Comfort" }
          : { view: "actions", label: "Open Actions" };

      resultHtml = `
        <article class="card ask-result-card">
          <div class="ask-result-header">
            <div class="ask-status-group">
              <span class="badge ${badge.cls}">${esc(badge.label)}</span>
              <span class="badge badge-slate">Simulated Demo · Zero LLM</span>
            </div>
            <div class="ask-timestamp muted">
              Checked ${esc(fmtTimeShort(r.generated_at))} · ${esc(freshnessText)}
            </div>
          </div>

          <div class="ask-question-echo">Question: "${esc(state.askQuestion)}"</div>
          <div class="ask-direct-answer">${esc(r.direct_answer)}</div>

          ${
            nextActionText
              ? `
            <div class="ask-next-step">
              <div>
                <div class="ask-section-label">Recommended Next Step</div>
                <div>${esc(nextActionText)}</div>
              </div>
              <button type="button" class="btn btn-secondary ask-jump-btn" data-jump-view="${esc(
                jumpTarget.view
              )}">${esc(jumpTarget.label)}</button>
            </div>
          `
              : ""
          }

          ${
            evidenceItems.length
              ? `
            <div class="ask-section">
              <div class="ask-section-label">Supporting Evidence</div>
              <div class="evidence-grid">
                ${evidenceItems
                  .map(
                    (ev) => `
                  <div class="evidence-tile">
                    <div class="evidence-label">${esc(ev.label)}</div>
                    <div class="evidence-value">${esc(ev.value)}</div>
                  </div>
                `
                  )
                  .join("")}
              </div>
            </div>
          `
              : ""
          }

          <div class="ask-limits-grid">
            ${
              abstentions.length
                ? `
              <div class="callout warn">
                <strong>Unavailable or Unanswered Scope:</strong>
                <ul class="ask-bullet-list">
                  ${abstentions.map((a) => `<li>${esc(a.reason)}</li>`).join("")}
                </ul>
              </div>
            `
                : ""
            }
            <div class="callout slate">
              <strong>What Is Unknown &amp; Data Limitations:</strong>
              <ul class="ask-bullet-list">
                ${unknowns.map((u) => `<li>${esc(u)}</li>`).join("")}
                ${limitations.map((l) => `<li>${esc(l)}</li>`).join("")}
              </ul>
            </div>
          </div>

          <details class="ask-tech-details">
            <summary>Technical details (sources, time window &amp; execution mode)</summary>
            <div class="ask-tech-body">
              <div><strong>Execution mode:</strong> <code>${esc(r.execution_mode)}</code> · <strong>LLM used:</strong> <code>${esc(
                String(r.llm_used)
              )}</code></div>
              ${
                r.time_range
                  ? `<div><strong>Time window:</strong> ${esc(fmtTimeShort(r.time_range.start))} → ${esc(
                      fmtTimeShort(r.time_range.end)
                    )} (${esc(String(r.time_range.window_hours))}h)</div>`
                  : ""
              }
              <div><strong>Sources consulted (${sources.length}):</strong>
                ${
                  sources.length
                    ? `<ul class="ask-bullet-list">${sources
                        .map(
                          (s) =>
                            `<li><code>${esc(s.tool_id)}</code> — ${esc(s.status)} (source: <code>${esc(
                              s.data_source
                            )}</code>${s.row_count != null ? `, rows: ${esc(String(s.row_count))}` : ""})</li>`
                        )
                        .join("")}</ul>`
                    : "None (abstained or clarification required before querying)."
                }
              </div>
            </div>
          </details>
        </article>
      `;
    }

    el.innerHTML = `
      <div class="home-canvas ask-canvas">
        <div class="callout amber ask-demo-notice">
          <strong>Simulated Demo Data · Deterministic Assistant (No LLM):</strong>
          Answers are computed from verified read-only simulated telemetry for <strong>${esc(
            scopeLabel
          )}</strong> (last ${esc(String(state.hours))}h). Hardware failure prediction, utility tariffs, and external CRM/ERP data are not connected.
        </div>

        <article class="card ask-input-card">
          <form id="askForm" class="ask-form" novalidate>
            <label for="askQuestionInput" class="ask-section-label">Ask an operational question</label>
            <div class="ask-input-row">
              <input
                type="text"
                id="askQuestionInput"
                class="ask-input"
                maxlength="500"
                placeholder="e.g., Is the building operating normally? or What needs my attention?"
                value="${esc(state.askQuestion)}"
                ${state.askLoading ? "disabled" : ""}
              />
              <button type="submit" class="btn btn-primary" id="askSubmitBtn" ${
                state.askLoading ? "disabled" : ""
              }>${state.askLoading ? "Checking…" : "Ask"}</button>
              ${
                state.askResponse || state.askQuestion
                  ? `<button type="button" class="btn btn-secondary" id="askClearBtn" ${
                      state.askLoading ? "disabled" : ""
                    }>Clear</button>`
                  : ""
              }
            </div>
          </form>

          <div class="ask-section-label" style="margin-top:14px;">Common Operator Questions</div>
          <div class="ask-chips-grid">${chipsHtml}</div>
        </article>

        ${resultHtml}
      </div>
    `;

    const form = el.querySelector("#askForm");
    if (form) {
      form.addEventListener("submit", (ev) => {
        ev.preventDefault();
        const input = el.querySelector("#askQuestionInput");
        submitAskQuestion(input ? input.value : "");
      });
    }
    const clearBtn = el.querySelector("#askClearBtn");
    if (clearBtn) {
      clearBtn.addEventListener("click", () => {
        state.askQuestion = "";
        state.askResponse = null;
        state.askError = "";
        renderAskNexusCore(el);
      });
    }
    const retryBtn = el.querySelector("#askRetryBtn");
    if (retryBtn) {
      retryBtn.addEventListener("click", () => submitAskQuestion(state.askQuestion));
    }
    el.querySelectorAll("[data-ask-question]").forEach((btn) => {
      btn.addEventListener("click", () => submitAskQuestion(btn.getAttribute("data-ask-question")));
    });
    el.querySelectorAll("[data-jump-view]").forEach((btn) => {
      btn.addEventListener("click", () => setActiveView(btn.getAttribute("data-jump-view")));
    });
  }

  /* ---- 9B. AI ASSISTANT EXPERIENCE (Preserved under Engineering -> System & AI Contracts) ---- */
  function renderAi(targetEl) {
    const el =
      targetEl ||
      document.getElementById(
        state.activeView === "eng-contracts" ? "view-eng-contracts" : "view-ask"
      );
    const cat = state.data.aiCatalog;
    if (!cat) {
      el.innerHTML = `<div class="card empty-state">Loading AI readiness catalog and tool contracts…</div>`;
      return;
    }

    const categories = ["", ...(cat.categories || [])];
    const filteredQuestions = state.aiCategory
      ? cat.questions.filter((q) => q.category === state.aiCategory)
      : cat.questions;

    const qCards = filteredQuestions
      .map(
        (q) => `
        <button type="button" class="question-card ${q.id === state.selectedQuestionId ? "active" : ""}" data-question-id="${esc(q.id)}">
          <div style="display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap;">
            <span class="badge badge-violet">${esc(q.category)}</span>
            <span class="badge badge-slate">${esc(q.persona)}</span>
          </div>
          <div class="question-text">${esc(q.question)}</div>
          <div class="muted" style="font-size:11.5px;">Tool contract: <span class="contract-code">${esc(q.mapped_tool)}</span></div>
        </button>
      `
      )
      .join("");

    let previewHtml = `<div class="empty-state">Select a business question on the left to run its mapped read-only analytics tool against the live demo database.</div>`;
    if (state.aiLoading) {
      previewHtml = `<div class="empty-state">Executing deterministic read-only SQL tool…</div>`;
    } else if (state.aiPreview) {
      const p = state.aiPreview;
      previewHtml = `
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:10px;">
          <span class="badge badge-cyan">Tool: ${esc(p.tool_invoked)}</span>
          <span class="badge badge-emerald">Deterministic SQL · LLM: Off</span>
        </div>
        <div style="font-size:14.5px;font-weight:600;margin-bottom:10px;">${esc(p.answer_summary)}</div>
        <div class="evidence-grid">
          ${(p.evidence || [])
            .map(
              (ev) => `
            <div class="evidence-tile">
              <div class="evidence-label">${esc(ev.label)}</div>
              <div class="evidence-value">${esc(ev.value)}</div>
            </div>
          `
            )
            .join("")}
        </div>
        <div class="decision-box" style="margin-bottom:10px;">
          <div class="decision-box-label">Recommended Actions</div>
          <ul style="margin:4px 0 0 18px;padding:0;">
            ${(p.recommended_actions || []).map((a) => `<li>${esc(a)}</li>`).join("")}
          </ul>
        </div>
        <div class="callout warn">
          <strong>Explicit Limitations:</strong> ${(p.limitations || []).map(esc).join(" · ")}
        </div>
      `;
    }

    const boundaryRows = (cat.capability_boundaries || [])
      .map((b) => {
        const cls =
          b.status === "available_now"
            ? "badge-emerald"
            : b.status === "explicitly_excluded"
            ? "badge-rose"
            : "badge-violet";
        return `
          <tr>
            <td><strong>${esc(b.capability)}</strong></td>
            <td><span class="badge ${cls}">${esc(b.status.replace(/_/g, " "))}</span></td>
            <td class="muted">${esc(b.basis)}</td>
            <td class="muted">${esc(b.limitation)}</td>
          </tr>
        `;
      })
      .join("");

    const contractCards = (cat.tool_contracts || [])
      .map(
        (t) => `
        <div class="contract-item">
          <div style="display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap;margin-bottom:4px;">
            <span class="contract-code"><strong>${esc(t.tool_name)}</strong> (${esc(t.contract_version)})</span>
            <span class="badge badge-emerald">READ ONLY · TENANT SCOPED</span>
          </div>
          <div style="font-size:12.5px;margin-bottom:4px;">${esc(t.description)}</div>
          <div class="muted" style="font-size:11.5px;">Backing: <code>${esc(t.backing_module)}</code> · Preview: <code>${esc(t.http_preview_route)}</code></div>
        </div>
      `
      )
      .join("");

    el.innerHTML = `
      <div class="callout violet">
        <strong>Building Intelligence Agent Readiness (${esc(cat.contract_version)}):</strong> No external LLM or live inference model is active.
        Clicking any business question executes its mapped <strong>read-only SQL tool contract</strong> directly against the disposable TimescaleDB instance and returns strictly grounded evidence.
      </div>

      <div class="ai-layout">
        <article class="card">
          <div class="panel-header">
            <div>
              <h2>Categorized Business Question Catalog (${cat.questions.length})</h2>
              <p class="panel-sub">Click any question to run its read-only analytics tool</p>
            </div>
          </div>
          <div class="pill-row" id="aiCategoryPills">
            ${categories
              .map(
                (c) =>
                  `<button type="button" class="pill ${state.aiCategory === c ? "active" : ""}" data-ai-cat="${esc(c)}">${esc(c || "All Categories")}</button>`
              )
              .join("")}
          </div>
          <div id="aiQuestionList">${qCards}</div>
        </article>

        <article class="card">
          <div class="panel-header">
            <div>
              <h2>Grounded Tool Execution Preview</h2>
              <p class="panel-sub">Live deterministic response from read-only analytics contract</p>
            </div>
          </div>
          <div id="aiPreviewBody">${previewHtml}</div>
        </article>
      </div>

      <article class="card">
        <div class="panel-header">
          <div>
            <h2>AI Capability &amp; Governance Boundaries</h2>
            <p class="panel-sub">Anomaly detection (SIM-012) is kept strictly distinct from predictive hardware failure</p>
          </div>
        </div>
        <div class="table-wrap">
          <table class="data-table">
            <thead><tr><th>Capability</th><th>Status</th><th>Repository Basis</th><th>Explicit Limitation</th></tr></thead>
            <tbody>${boundaryRows}</tbody>
          </table>
        </div>
      </article>

      <article class="card">
        <div class="panel-header">
          <div>
            <h2>Read-Only Agent Tool Contracts (${cat.tool_contracts.length})</h2>
            <p class="panel-sub">Prepared contracts for the future Building Intelligence Agent (zero mutations permitted)</p>
          </div>
        </div>
        ${contractCards}
      </article>
    `;
  }

  function renderSpacesWrapper() {
    const root = document.getElementById("view-spaces");
    root.innerHTML = `
      <div class="subview-bar">
        <div class="tab-group" role="tablist" aria-label="Spaces & Comfort Sub-Views">
          <button type="button" class="tab-btn ${state.spacesSubTab === "operations" ? "active" : ""}" data-spaces-tab="operations">Room Matrix</button>
          <button type="button" class="tab-btn ${state.spacesSubTab === "environment" ? "active" : ""}" data-spaces-tab="environment">Indoor Environment</button>
          <button type="button" class="tab-btn ${state.spacesSubTab === "occupancy" ? "active" : ""}" data-spaces-tab="occupancy">Occupancy</button>
        </div>
      </div>
      <div id="spacesSubContent" style="display:flex;flex-direction:column;gap:18px;"></div>
    `;
    const slot = document.getElementById("spacesSubContent");
    if (state.spacesSubTab === "environment") renderEnvironment(slot);
    else if (state.spacesSubTab === "occupancy") renderOccupancy(slot);
    else renderOperations(slot);
  }

  function renderDevicesWrapper() {
    const root = document.getElementById("view-devices");
    root.innerHTML = `
      <div class="subview-bar">
        <div class="tab-group" role="tablist" aria-label="Devices & Handover Sub-Views">
          <button type="button" class="tab-btn ${state.devicesSubTab === "assets" ? "active" : ""}" data-devices-tab="assets">Maintenance &amp; Fleet</button>
          <button type="button" class="tab-btn ${state.devicesSubTab === "commissioning" ? "active" : ""}" data-devices-tab="commissioning">Commissioning Readiness</button>
        </div>
        <label class="filter-field" style="flex-direction:row;align-items:center;gap:8px;">
          <span>Reporting SLA</span>
          <select id="thresholdFilterInline" class="clean-select">
            <option value="30" ${state.threshold === 30 ? "selected" : ""}>30s (POC default)</option>
            <option value="60" ${state.threshold === 60 ? "selected" : ""}>60s</option>
            <option value="120" ${state.threshold === 120 ? "selected" : ""}>120s</option>
          </select>
        </label>
      </div>
      <div id="devicesSubContent" style="display:flex;flex-direction:column;gap:18px;"></div>
    `;
    const slot = document.getElementById("devicesSubContent");
    if (state.devicesSubTab === "commissioning") renderCommissioning(slot);
    else renderAssets(slot);
  }

  function renderActiveView() {
    const meta = VIEW_META[state.activeView] || VIEW_META.home;
    document.getElementById("viewTitle").textContent = meta.title;
    document.getElementById("viewSubtitle").textContent = meta.subtitle;

    document.querySelectorAll(".nav-item").forEach((btn) => {
      const isActive = btn.dataset.view === state.activeView;
      btn.classList.toggle("active", isActive);
      if (isActive) btn.setAttribute("aria-current", "page");
      else btn.removeAttribute("aria-current");
    });
    document.querySelectorAll(".view-panel").forEach((panel) => {
      panel.classList.toggle("active", panel.dataset.viewPanel === state.activeView);
    });

    const actionsBadge = document.getElementById("navActionsCount");
    if (actionsBadge && (state.data.impact || state.data.overview)) {
      const cnt = _normalizeActionsList().items.length;
      actionsBadge.textContent = String(cnt);
      actionsBadge.classList.toggle("hidden", cnt === 0);
    }
    const warnBadge = document.getElementById("navAssetWarnCount");
    if (warnBadge && state.data.overview) {
      const attn =
        state.data.overview.fleet.stale +
        state.data.overview.fleet.never_seen +
        state.data.overview.fleet.clock_anomaly;
      warnBadge.textContent = String(attn);
      warnBadge.classList.toggle("hidden", attn === 0);
    }

    const renderers = {
      home: renderHome,
      actions: () => renderImpact(document.getElementById("view-actions")),
      energy: renderEnergy,
      spaces: renderSpacesWrapper,
      devices: renderDevicesWrapper,
      ask: () => renderAskNexusCore(document.getElementById("view-ask")),
      "eng-trust": () => renderQuality(document.getElementById("view-eng-trust")),
      "eng-export": () => renderQuality(document.getElementById("view-eng-export")),
      "eng-contracts": () => renderAi(document.getElementById("view-eng-contracts")),
    };
    (renderers[state.activeView] || renderHome)();
  }

  function syncBuildingOptions(overview) {
    const sel = document.getElementById("buildingFilter");
    if (!overview || !overview.buildings) return;
    if (sel.options.length <= 1) {
      for (const b of overview.buildings) {
        const opt = document.createElement("option");
        opt.value = b.building_id;
        opt.textContent = b.building_name;
        sel.appendChild(opt);
      }
    }
  }

  async function fetchJson(url, signal) {
    const res = await fetch(url, { cache: "no-store", signal });
    if (!res.ok) {
      const text = await res.text();
      throw new Error(`HTTP ${res.status}: ${text.slice(0, 140)}`);
    }
    return res.json();
  }

  function currentScopeKey() {
    return `${state.buildingId}|${state.hours}|${state.threshold}`;
  }

  async function loadAiPreview(questionId) {
    const reqPreviewSeq = ++state.aiPreviewSeq;
    const reqScope = currentScopeKey();
    state.selectedQuestionId = questionId;
    state.aiLoading = true;
    if (state.activeView === "ask" || state.activeView === "eng-contracts") renderActiveView();
    try {
      const qs = new URLSearchParams({
        question_id: questionId,
        hours: String(state.hours),
        freshness_threshold: String(state.threshold),
      });
      if (state.buildingId) qs.set("building_id", state.buildingId);
      const previewData = await fetchJson(`/api/demo/ai-preview?${qs.toString()}`);
      if (reqPreviewSeq !== state.aiPreviewSeq || reqScope !== currentScopeKey()) return;
      state.aiPreview = previewData;
      showError("");
    } catch (err) {
      if (reqPreviewSeq !== state.aiPreviewSeq || reqScope !== currentScopeKey()) return;
      showError(`Question preview temporarily unavailable (${err.message}).`);
    } finally {
      if (reqPreviewSeq === state.aiPreviewSeq && reqScope === currentScopeKey()) {
        state.aiLoading = false;
        if (state.activeView === "ask" || state.activeView === "eng-contracts") renderActiveView();
      }
    }
  }

  function showError(msg) {
    const banner = document.getElementById("errorBanner");
    if (!msg) {
      banner.classList.add("hidden");
      banner.textContent = "";
      return;
    }
    banner.textContent = msg;
    banner.classList.remove("hidden");
  }

  function updateStatusChip(mode, label) {
    const chip = document.getElementById("updatedChip");
    const textEl = document.getElementById("lastUpdated");
    if (textEl) textEl.textContent = label;
    if (chip) {
      chip.classList.toggle("is-degraded", mode === "degraded");
      chip.classList.toggle("is-unavailable", mode === "unavailable");
    }
  }

  async function refreshAll(opts = {}) {
    if (opts.background && state.refreshInFlight) {
      return;
    }
    if (state.refreshController) {
      try {
        state.refreshController.abort();
      } catch (_e) {
        // ignore abort cleanup error
      }
    }
    const controller = typeof AbortController !== "undefined" ? new AbortController() : null;
    state.refreshController = controller;
    state.refreshInFlight = true;
    const timeoutId = controller ? setTimeout(() => controller.abort(), 8000) : null;

    const reqSeq = ++state.refreshSeq;
    const reqScope = currentScopeKey();
    if (state.lastScopeKey && state.lastScopeKey !== reqScope) {
      state.data.overview = null;
      state.data.impact = null;
      state.data.trends = null;
      state.data.devices = null;
      state.data.commissioning = null;
    }
    state.lastScopeKey = reqScope;

    const common = new URLSearchParams({
      hours: String(state.hours),
      freshness_threshold: String(state.threshold),
    });
    if (state.buildingId) common.set("building_id", state.buildingId);

    const devQs = new URLSearchParams({
      freshness_threshold: String(state.threshold),
    });
    if (state.buildingId) devQs.set("building_id", state.buildingId);

    const jobs = [
      ["overview", `/api/demo/overview?${common.toString()}`],
      ["impact", `/api/demo/business-impact?${common.toString()}`],
      ["trends", `/api/demo/trends?${common.toString()}&bucket_minutes=5`],
      ["devices", `/api/demo/devices?${devQs.toString()}`],
      ["quarantine", `/api/demo/quarantine?hours=24&limit=25`],
      ["commissioning", `/api/demo/commissioning?${devQs.toString()}`],
    ];
    if (!state.data.aiCatalog) {
      jobs.push(["aiCatalog", "/api/demo/ai-catalog"]);
    }

    let settled;
    try {
      settled = await Promise.allSettled(
        jobs.map(([, url]) => fetchJson(url, controller ? controller.signal : undefined))
      );
    } finally {
      if (timeoutId) clearTimeout(timeoutId);
      if (reqSeq === state.refreshSeq) {
        state.refreshInFlight = false;
        if (state.refreshController === controller) {
          state.refreshController = null;
        }
      }
    }

    // Discard obsolete responses if a newer refresh or scope change occurred while in flight.
    if (reqSeq !== state.refreshSeq || reqScope !== currentScopeKey()) {
      return;
    }
    const operationalKeys = new Set([
      "overview",
      "impact",
      "trends",
      "devices",
      "quarantine",
      "commissioning",
    ]);
    const operationalFailed = [];
    let operationalSucceeded = 0;

    settled.forEach((res, idx) => {
      const key = jobs[idx][0];
      if (res.status === "fulfilled") {
        state.data[key] = res.value;
        if (operationalKeys.has(key)) operationalSucceeded += 1;
      } else if (operationalKeys.has(key)) {
        operationalFailed.push(key);
      }
    });

    if (state.data.overview) {
      syncBuildingOptions(state.data.overview);
    }

    if (operationalSucceeded > 0) {
      const tsSource =
        (state.data.overview && state.data.overview.generated_at) ||
        (state.data.impact && state.data.impact.generated_at) ||
        new Date().toISOString();
      state.lastOperationalUpdatedAt = tsSource;
      if (operationalFailed.length === 0) {
        updateStatusChip("ok", `Updated ${fmtTimeShort(tsSource)}`);
      } else {
        updateStatusChip("degraded", `Partial · ${fmtTimeShort(tsSource)}`);
      }
    } else {
      const lastLabel = state.lastOperationalUpdatedAt
        ? `Unavailable · ${fmtTimeShort(state.lastOperationalUpdatedAt)}`
        : "API unavailable";
      updateStatusChip("unavailable", lastLabel);
    }

    if (operationalFailed.length === 0) {
      state.lastError = "";
      showError("");
    } else if (operationalSucceeded > 0) {
      state.lastError = `Some live feeds are temporarily unavailable (${operationalFailed.join(", ")}). Showing available data; retrying automatically.`;
      showError(state.lastError);
    } else {
      state.lastError = "Unable to reach simulated demo APIs. Retrying automatically.";
      showError(state.lastError);
    }

    renderActiveView();

    if (
      (state.activeView === "ask" || state.activeView === "eng-contracts") &&
      !state.aiPreview &&
      !state.aiLoading &&
      operationalSucceeded > 0
    ) {
      loadAiPreview(state.selectedQuestionId);
    }
  }

  function closeMobileNav() {
    document.getElementById("sidebar").classList.remove("open");
    document.getElementById("sidebarBackdrop").classList.add("hidden");
  }

  function setEngSectionExpanded(expanded) {
    const links = document.getElementById("engLinks");
    const arrow = document.getElementById("engArrow");
    const toggle = document.getElementById("engToggleBtn");
    if (!links || !arrow || !toggle) return;
    links.classList.toggle("hidden", !expanded);
    arrow.textContent = expanded ? "▾" : "▸";
    toggle.setAttribute("aria-expanded", String(expanded));
  }

  function setActiveView(viewId, opts = {}) {
    if (!VIEW_META[viewId]) return;
    if (viewId === "spaces" && opts.subTab) {
      state.spacesSubTab = opts.subTab;
    }
    if (viewId === "devices" && opts.subTab) {
      state.devicesSubTab = opts.subTab;
    }
    if (opts.freshness !== undefined) {
      state.assetFreshness = opts.freshness;
    }
    if (viewId.startsWith("eng-")) {
      setEngSectionExpanded(true);
    }
    state.activeView = viewId;
    closeMobileNav();
    renderActiveView();
    window.scrollTo({ top: 0, behavior: "instant" });
    const vc = document.getElementById("viewContainer");
    if (vc) vc.scrollTop = 0;
    if (
      (viewId === "ask" || viewId === "eng-contracts") &&
      !state.aiPreview &&
      !state.aiLoading
    ) {
      loadAiPreview(state.selectedQuestionId);
    }
  }

  function scheduleAutoRefresh() {
    if (state.timer) clearInterval(state.timer);
    if (state.autoRefresh) {
      state.timer = setInterval(() => refreshAll({ background: true }), 5000);
    }
  }

  function closeDeviceDrawer() {
    state.drawerDeviceId = null;
    document.getElementById("deviceDrawer").classList.add("hidden");
    document.getElementById("deviceDrawerBackdrop").classList.add("hidden");
  }

  function renderDeviceDrawer() {
    const drawer = document.getElementById("deviceDrawer");
    const backdrop = document.getElementById("deviceDrawerBackdrop");
    const body = document.getElementById("deviceDrawerBody");
    const titleEl = document.getElementById("drawerTitle");
    const subEl = document.getElementById("drawerSubtitle");
    const badgeEl = document.getElementById("drawerFreshnessBadge");

    if (!state.drawerDeviceId) {
      drawer.classList.add("hidden");
      backdrop.classList.add("hidden");
      return;
    }

    drawer.classList.remove("hidden");
    backdrop.classList.remove("hidden");

    if (state.drawerLoading) {
      titleEl.textContent = "Loading Device Evidence…";
      subEl.textContent = "Querying read-only 24h telemetry, gaps, and device-attributed quarantine";
      badgeEl.innerHTML = "";
      body.innerHTML = `<div class="empty-state">Loading bounded 24-hour troubleshooting bundle…</div>`;
      return;
    }

    if (state.drawerError || !state.drawerData) {
      titleEl.textContent = "Device Troubleshooting Unavailable";
      subEl.textContent = "Unable to load device detail";
      badgeEl.innerHTML = `<span class="badge badge-rose">Error</span>`;
      body.innerHTML = `<div class="callout warn">${esc(state.drawerError || "No data returned")}</div>`;
      return;
    }

    const d = state.drawerData;
    const dev = d.device;
    titleEl.textContent = `${dev.device_code} · ${humanizeDeviceType(dev.device_type)}`;
    subEl.textContent = `${dev.building_name} · ${dev.floor_name} · ${dev.room_name} (${humanizeRoomType(dev.room_type)})`;
    badgeEl.innerHTML = freshnessBadge(dev.freshness_status);

    const trend = d.history_trend;
    const chartHtml =
      trend.points && trend.points.length >= 2
        ? renderSvgLineChart(
            trend.points,
            [
              {
                key: "value",
                label: `${trend.primary_metric} (${trend.primary_unit || "raw"})`,
                color: "#38bdf8",
              },
            ],
            `24h ${trend.primary_metric} (${trend.primary_unit || "raw"})`
          )
        : `<div class="callout warn"><strong>No 24h Trend Available (UNKNOWN):</strong> Fewer than 2 readings exist for this device in the last ${d.window_hours}h. Missing telemetry is unknown, not healthy.</div>`;

    const anomHtml = (d.rule_based_anomalies || []).length
      ? `<ul>${d.rule_based_anomalies
          .map(
            (a) =>
              `<li>${sevBadge(a.severity)} <strong>${esc(a.summary)}</strong> <span class="muted">(${esc(a.basis)})</span></li>`
          )
          .join("")}</ul>`
      : `<div class="muted" style="margin-top:6px;">No rule-based anomalies detected in the last ${d.window_hours}h.</div>`;

    const stepsHtml = (d.recommended_steps || [])
      .map(
        (s) => `
        <div class="contract-item">
          <div style="display:flex;justify-content:space-between;gap:8px;margin-bottom:4px;">
            <strong>${esc(s.step)}</strong>
            ${sevBadge(s.priority)}
          </div>
          <div class="muted" style="font-size:12px;">Evidence: ${esc(s.evidence)}</div>
        </div>
      `
      )
      .join("");

    const gapRows = (d.downtime_gaps.gaps || [])
      .map(
        (g) => `
        <tr>
          <td class="num">${esc(fmtTimeShort(g.gap_start))}</td>
          <td class="num">${esc(fmtTimeShort(g.gap_end))}</td>
          <td class="num text-amber">${fmtNum(g.duration_seconds, "s", 1)}</td>
        </tr>
      `
      )
      .join("");

    const recentRows = (d.recent_readings || [])
      .map((r) => {
        const mStr = Object.entries(r.measurements || {})
          .map(([k, v]) => `${k}=${typeof v === "number" ? Number(v).toFixed(2) : v}`)
          .join(", ");
        return `
          <tr>
            <td class="num">${esc(fmtTimeShort(r.timestamp))}</td>
            <td class="num muted">${r.sequence_number}</td>
            <td class="muted">${esc(mStr || "—")}</td>
          </tr>
        `;
      })
      .join("");

    const qItems = d.quarantine_evidence.items || [];
    const qRows = qItems
      .map(
        (q) => `
        <tr>
          <td class="num">${esc(fmtTimeShort(q.quarantined_at))}</td>
          <td><span class="badge badge-amber">${esc(q.rejection_reason)}</span></td>
          <td class="contract-code">${esc(q.event_id || "NULL")}</td>
        </tr>
      `
      )
      .join("");

    const gapCount = Number(d.downtime_gaps.gap_count || 0);
    const obsEvents = Number(d.downtime_gaps.observed_events || 0);
    const gapValClass = gapCount > 0 ? "text-amber" : obsEvents === 0 ? "muted" : "";

    body.innerHTML = `
      <div class="drawer-kpi-grid">
        <div class="evidence-tile">
          <div class="evidence-label">Freshness / Age</div>
          <div class="evidence-value num">${esc(freshnessLabel(dev.freshness_status))} · ${esc(fmtAge(dev.age_seconds))}</div>
        </div>
        <div class="evidence-tile">
          <div class="evidence-label">Lifecycle / State</div>
          <div class="evidence-value">${esc(dev.lifecycle_status)} · ${esc(dev.connectivity_status)}</div>
        </div>
        <div class="evidence-tile">
          <div class="evidence-label">24h Coverage</div>
          <div class="evidence-value num">${(Number(d.downtime_gaps.coverage_ratio || 0) * 100).toFixed(1)}% (${obsEvents} ev)</div>
        </div>
        <div class="evidence-tile">
          <div class="evidence-label">Downtime Gaps (&gt;30s)</div>
          <div class="evidence-value num ${gapValClass}">${gapCount}</div>
        </div>
      </div>

      <details class="spaces-meta-details" style="margin-top:0;">
        <summary>Technical identifiers &amp; metadata</summary>
        <div class="spaces-meta-body">
          <div><strong>Device ID:</strong> <code>${esc(dev.device_id)}</code></div>
          <div><strong>Raw Type:</strong> <code>${esc(dev.device_type)}</code> · <strong>Raw Room Type:</strong> <code>${esc(dev.room_type)}</code> · <strong>Raw Status:</strong> <code>${esc(dev.freshness_status)}</code></div>
        </div>
      </details>

      <div class="triage-grid">
        <div class="triage-card">
          <div class="decision-box-label">Observed Facts (Verified SQL)</div>
          <ul>${(d.observed_facts || []).map((f) => `<li>${esc(f)}</li>`).join("")}</ul>
        </div>
        <div class="triage-card anomaly-card">
          <div class="decision-box-label">Rule-Based Anomalies (Non-AI)</div>
          ${anomHtml}
        </div>
        <div class="triage-card unknown-card">
          <div class="decision-box-label">Unknown Conditions (Not Healthy)</div>
          <ul>${(d.unknown_conditions || []).map((u) => `<li>${esc(u)}</li>`).join("")}</ul>
        </div>
      </div>

      <div class="card" style="padding:14px;">
        <div class="panel-header" style="margin-bottom:8px;">
          <div>
            <h2 style="font-size:14px;">Bounded 24-Hour Telemetry Trend</h2>
            <p class="panel-sub">${trend.total_points_in_window} point(s) in window${trend.truncated ? " (capped at 2000 latest rows)" : ""}</p>
          </div>
        </div>
        <div class="chart-wrap">${chartHtml}</div>
      </div>

      <div class="card" style="padding:14px;">
        <div class="panel-header" style="margin-bottom:8px;">
          <div>
            <h2 style="font-size:14px;">Recommended Troubleshooting Steps</h2>
            <p class="panel-sub">Evidence-backed field actions (no predictive failure claims)</p>
          </div>
        </div>
        ${stepsHtml}
      </div>

      <div class="card" style="padding:14px;">
        <div class="panel-header" style="margin-bottom:8px;">
          <div>
            <h2 style="font-size:14px;">Recent Telemetry Readings (${(d.recent_readings || []).length})</h2>
            <p class="panel-sub">Latest persisted readings from public.telemetry</p>
          </div>
        </div>
        <div class="table-wrap">
          <table class="data-table">
            <thead><tr><th>Event Time (UTC)</th><th>Seq</th><th>Measurements</th></tr></thead>
            <tbody>${recentRows || `<tr><td colspan="3" class="empty-state">No readings recorded in the last ${d.window_hours}h (UNKNOWN).</td></tr>`}</tbody>
          </table>
        </div>
      </div>

      <div class="card" style="padding:14px;">
        <div class="panel-header" style="margin-bottom:8px;">
          <div>
            <h2 style="font-size:14px;">Downtime &amp; Telemetry Gaps (${d.downtime_gaps.gap_count})</h2>
            <p class="panel-sub">Consecutive intervals &gt; 30s</p>
          </div>
        </div>
        <div class="table-wrap">
          <table class="data-table">
            <thead><tr><th>Gap Start (UTC)</th><th>Gap End (UTC)</th><th>Duration</th></tr></thead>
            <tbody>${gapRows || `<tr><td colspan="3" class="empty-state">No downtime gaps detected across recorded readings.</td></tr>`}</tbody>
          </table>
        </div>
      </div>

      <div class="card" style="padding:14px;">
        <div class="panel-header" style="margin-bottom:8px;">
          <div>
            <h2 style="font-size:14px;">Device-Attributed Quarantine Evidence (${d.quarantine_evidence.total_in_window})</h2>
            <p class="panel-sub">${esc(d.quarantine_evidence.note)}</p>
          </div>
        </div>
        <div class="table-wrap">
          <table class="data-table">
            <thead><tr><th>Quarantined (UTC)</th><th>Rejection Reason</th><th>Event ID</th></tr></thead>
            <tbody>${qRows || `<tr><td colspan="3" class="empty-state">No device-attributed quarantine rejections in window.</td></tr>`}</tbody>
          </table>
        </div>
      </div>
    `;
  }

  async function openDeviceDrawer(deviceId) {
    if (!deviceId) return;
    state.drawerDeviceId = deviceId;
    state.drawerLoading = true;
    state.drawerError = "";
    renderDeviceDrawer();
    try {
      const qs = new URLSearchParams({
        device_id: deviceId,
        hours: "24",
        freshness_threshold: String(state.threshold),
      });
      state.drawerData = await fetchJson(`/api/demo/device-detail?${qs.toString()}`);
    } catch (err) {
      state.drawerError = err.message;
      state.drawerData = null;
    } finally {
      state.drawerLoading = false;
      renderDeviceDrawer();
    }
  }

  function wireEvents() {
    document.querySelectorAll(".nav-item").forEach((btn) => {
      btn.addEventListener("click", () => setActiveView(btn.dataset.view));
    });

    document.getElementById("openNavBtn").addEventListener("click", () => {
      document.getElementById("sidebar").classList.add("open");
      document.getElementById("sidebarBackdrop").classList.remove("hidden");
    });
    document.getElementById("closeNavBtn").addEventListener("click", closeMobileNav);
    document.getElementById("sidebarBackdrop").addEventListener("click", closeMobileNav);
    document.getElementById("closeDrawerBtn").addEventListener("click", closeDeviceDrawer);
    document.getElementById("deviceDrawerBackdrop").addEventListener("click", closeDeviceDrawer);
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        if (state.drawerDeviceId) closeDeviceDrawer();
        closeMobileNav();
      }
    });

    const disclaimerBtn = document.getElementById("disclaimerToggleBtn");
    if (disclaimerBtn) {
      disclaimerBtn.addEventListener("click", () => {
        const detail = document.getElementById("disclaimerDetail");
        if (!detail) return;
        const hidden = detail.classList.toggle("hidden");
        disclaimerBtn.setAttribute("aria-expanded", String(!hidden));
        disclaimerBtn.textContent = hidden ? "Details" : "Hide";
      });
    }

    document.getElementById("engToggleBtn").addEventListener("click", () => {
      const links = document.getElementById("engLinks");
      setEngSectionExpanded(links.classList.contains("hidden"));
    });

    document.getElementById("buildingFilter").addEventListener("change", (e) => {
      state.buildingId = e.target.value;
      state.assetPage = 1;
      state.aiPreview = null;
      refreshAll();
    });
    document.getElementById("hoursFilter").addEventListener("change", (e) => {
      state.hours = Number(e.target.value) || 2;
      state.aiPreview = null;
      refreshAll();
    });

    document.getElementById("refreshBtn").addEventListener("click", () => {
      if (state.activeView === "ask" || state.activeView === "eng-contracts") state.aiPreview = null;
      refreshAll();
    });

    // Delegated click & input handlers inside view container
    const container = document.getElementById("viewContainer");
    container.addEventListener("click", (e) => {
      const selectBldg = e.target.closest("[data-select-building]");
      if (selectBldg) {
        const nextId = selectBldg.dataset.selectBuilding || "";
        state.buildingId = state.buildingId === nextId ? "" : nextId;
        state.assetPage = 1;
        const bFilter = document.getElementById("buildingFilter");
        if (bFilter) bFilter.value = state.buildingId;
        state.aiPreview = null;
        refreshAll();
        return;
      }
      const inspectEl = e.target.closest("[data-inspect-device]");
      if (inspectEl) {
        openDeviceDrawer(inspectEl.dataset.inspectDevice);
        return;
      }
      const gotoBtn = e.target.closest("[data-goto]");
      if (gotoBtn) {
        setActiveView(gotoBtn.dataset.goto, {
          subTab: gotoBtn.dataset.subtab,
          freshness: gotoBtn.dataset.setFreshness,
        });
        return;
      }
      const spacesTab = e.target.closest("[data-spaces-tab]");
      if (spacesTab) {
        state.spacesSubTab = spacesTab.dataset.spacesTab;
        renderSpacesWrapper();
        return;
      }
      const energyStreamBtn = e.target.closest("[data-energy-stream]");
      if (energyStreamBtn) {
        state.energyStream = energyStreamBtn.dataset.energyStream || "all";
        renderEnergy();
        return;
      }
      const devicesTab = e.target.closest("[data-devices-tab]");
      if (devicesTab) {
        state.devicesSubTab = devicesTab.dataset.devicesTab;
        renderDevicesWrapper();
        return;
      }
      const impactBtn = e.target.closest("[data-impact-cat]");
      if (impactBtn) {
        state.impactCategory = impactBtn.dataset.impactCat;
        renderImpact();
        return;
      }
      const freshBtn = e.target.closest("[data-asset-fresh]");
      if (freshBtn) {
        state.assetFreshness = freshBtn.dataset.assetFresh;
        state.assetPage = 1;
        renderAssets();
        return;
      }
      const assetPageBtn = e.target.closest("[data-asset-page]");
      if (assetPageBtn && !assetPageBtn.disabled) {
        const nextPage = Number(assetPageBtn.dataset.assetPage);
        if (Number.isFinite(nextPage) && nextPage >= 1) {
          state.assetPage = nextPage;
          renderAssets();
        }
        return;
      }
      const commBtn = e.target.closest("[data-comm-filter]");
      if (commBtn) {
        state.commissioningFilter = commBtn.dataset.commFilter;
        renderCommissioning();
        return;
      }
      const expBtn = e.target.closest("[data-export-action]");
      if (expBtn) {
        const qs = new URLSearchParams({
          format: expBtn.dataset.exportAction === "preview" ? "json" : state.exportFormat,
          hours: String(state.exportHours),
          limit: String(state.exportLimit),
        });
        if (state.buildingId) qs.set("building_id", state.buildingId);
        if (state.exportDeviceType) qs.set("device_type", state.exportDeviceType);
        const url = `/api/demo/export?${qs.toString()}`;
        if (expBtn.dataset.exportAction === "download") {
          window.location.assign(url);
          state.exportPreviewMsg = `Triggered bounded ${state.exportFormat.toUpperCase()} download (window=${state.exportHours}h, limit=${state.exportLimit}).`;
          renderQuality();
        } else {
          state.exportPreviewMsg = "Verifying bounded read-only export…";
          renderQuality();
          fetchJson(url)
            .then((data) => {
              const b = data.export_bounds || {};
              state.exportPreviewMsg = `Verified read-only export: returned ${b.returned_rows} row(s) (limit=${b.row_limit}, truncated=${b.truncated}, max_window=${b.max_window_days}d, mode=${(data.provenance || {}).mode}).`;
              renderQuality();
            })
            .catch((err) => {
              state.exportPreviewMsg = `Export verification failed: ${err.message}`;
              renderQuality();
            });
        }
        return;
      }
      const roomBtn = e.target.closest("[data-room-id]");
      if (roomBtn) {
        state.selectedRoomId = roomBtn.dataset.roomId;
        renderOperations();
        return;
      }
      const roomTypeBtn = e.target.closest("[data-room-type]");
      if (roomTypeBtn) {
        state.roomTypeFilter = roomTypeBtn.dataset.roomType || "";
        renderOperations();
        return;
      }
      const aiCatBtn = e.target.closest("[data-ai-cat]");
      if (aiCatBtn) {
        state.aiCategory = aiCatBtn.dataset.aiCat;
        renderAi();
        return;
      }
      const qBtn = e.target.closest("[data-question-id]");
      if (qBtn) {
        loadAiPreview(qBtn.dataset.questionId);
      }
    });

    container.addEventListener("change", (e) => {
      if (!e.target) return;
      if (e.target.id === "exportFormatSel") state.exportFormat = e.target.value;
      else if (e.target.id === "exportHoursSel") state.exportHours = Number(e.target.value) || 24;
      else if (e.target.id === "exportLimitSel") state.exportLimit = Number(e.target.value) || 500;
      else if (e.target.id === "exportDeviceTypeSel") state.exportDeviceType = e.target.value;
      else if (e.target.id === "assetDeviceTypeFilter") {
        state.assetDeviceType = e.target.value;
        state.assetPage = 1;
        renderAssets();
      }
      else if (e.target.id === "thresholdFilterInline") {
        state.threshold = Number(e.target.value) || 30;
        state.aiPreview = null;
        refreshAll();
      }
    });

    container.addEventListener("input", (e) => {
      if (e.target && e.target.id === "assetSearchInput") {
        state.assetSearch = e.target.value;
        state.assetPage = 1;
        renderAssets();
        const input = document.getElementById("assetSearchInput");
        if (input) {
          input.focus();
          input.setSelectionRange(input.value.length, input.value.length);
        }
      } else if (e.target && e.target.id === "roomSearchInput") {
        state.roomSearch = e.target.value;
        renderOperations();
        const input = document.getElementById("roomSearchInput");
        if (input) {
          input.focus();
          input.setSelectionRange(input.value.length, input.value.length);
        }
      }
    });
  }

  wireEvents();
  refreshAll();
  scheduleAutoRefresh();
})();
