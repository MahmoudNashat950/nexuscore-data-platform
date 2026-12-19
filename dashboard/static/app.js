(() => {
  "use strict";

  const state = {
    buildingId: "",
    deviceType: "",
    threshold: "30",
    freshness: "",
    roomId: "",
    roomName: "",
    search: "",
    trendMetric: "power",
    autoRefresh: true,
    timerId: null,
    lastTrends: null,
  };

  const els = {
    buildingFilter: document.getElementById("buildingFilter"),
    deviceTypeFilter: document.getElementById("deviceTypeFilter"),
    thresholdFilter: document.getElementById("thresholdFilter"),
    toggleAutoBtn: document.getElementById("toggleAutoBtn"),
    refreshBtn: document.getElementById("refreshBtn"),
    livePill: document.getElementById("livePill"),
    liveText: document.getElementById("liveText"),
    lastUpdated: document.getElementById("lastUpdated"),
    errorBanner: document.getElementById("errorBanner"),
    kpiReportingPct: document.getElementById("kpiReportingPct"),
    kpiFleetCounts: document.getElementById("kpiFleetCounts"),
    kpiAttention: document.getElementById("kpiAttention"),
    kpiAttentionSub: document.getElementById("kpiAttentionSub"),
    kpiFeederKw: document.getElementById("kpiFeederKw"),
    kpiEndUseSub: document.getElementById("kpiEndUseSub"),
    kpiOccupancyPct: document.getElementById("kpiOccupancyPct"),
    kpiOccupancySub: document.getElementById("kpiOccupancySub"),
    kpiAvgTemp: document.getElementById("kpiAvgTemp"),
    kpiClimateSub: document.getElementById("kpiClimateSub"),
    kpiQuarantineCount: document.getElementById("kpiQuarantineCount"),
    kpiAcceptanceSub: document.getElementById("kpiAcceptanceSub"),
    trendChart: document.getElementById("trendChart"),
    trendLegend: document.getElementById("trendLegend"),
    insightsList: document.getElementById("insightsList"),
    buildingTotals: document.getElementById("buildingTotals"),
    roomsGrid: document.getElementById("roomsGrid"),
    quarantineRateBadge: document.getElementById("quarantineRateBadge"),
    quarantineBars: document.getElementById("quarantineBars"),
    quarantineTableBody: document.getElementById("quarantineTableBody"),
    activeRoomChip: document.getElementById("activeRoomChip"),
    activeRoomLabel: document.getElementById("activeRoomLabel"),
    clearRoomBtn: document.getElementById("clearRoomBtn"),
    searchInput: document.getElementById("searchInput"),
    devicesTableBody: document.getElementById("devicesTableBody"),
  };

  function esc(value) {
    return String(value ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#39;");
  }

  function formatTimeUtc(iso) {
    if (!iso) return "—";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return "—";
    return d.toISOString().slice(11, 19) + "Z";
  }

  function formatLabel(raw) {
    return String(raw ?? "").replaceAll("_", " ");
  }

  function setError(message) {
    if (!message) {
      els.errorBanner.classList.add("hidden");
      els.errorBanner.textContent = "";
      return;
    }
    els.errorBanner.textContent = message;
    els.errorBanner.classList.remove("hidden");
  }

  async function fetchJson(url) {
    const res = await fetch(url, { cache: "no-store" });
    if (!res.ok) {
      let detail = `HTTP ${res.status}`;
      try {
        const err = await res.json();
        if (err && err.error) detail = err.error;
      } catch (_ignore) {}
      throw new Error(detail);
    }
    return res.json();
  }

  function populateFilters(filters) {
    if (!filters) return;
    const currentBuilding = state.buildingId;
    const bOpts = ['<option value="">All Buildings</option>'].concat(
      (filters.buildings || []).map(
        (b) => `<option value="${esc(b.building_id)}">${esc(b.name)}</option>`
      )
    );
    els.buildingFilter.innerHTML = bOpts.join("");
    els.buildingFilter.value = currentBuilding;

    const currentType = state.deviceType;
    const tOpts = ['<option value="">All Device Types</option>'].concat(
      (filters.device_types || []).map(
        (t) => `<option value="${esc(t)}">${esc(formatLabel(t))}</option>`
      )
    );
    els.deviceTypeFilter.innerHTML = tOpts.join("");
    els.deviceTypeFilter.value = currentType;
  }

  function renderOverview(data) {
    populateFilters(data.filters);
    els.lastUpdated.textContent = formatTimeUtc(data.generated_at);

    const fleet = data.fleet || {};
    els.kpiReportingPct.textContent = `${(fleet.reporting_pct ?? 0).toFixed(1)}%`;
    els.kpiFleetCounts.textContent = `${fleet.fresh ?? 0} of ${fleet.total ?? 0} devices fresh`;

    const attention = (fleet.stale ?? 0) + (fleet.never_seen ?? 0) + (fleet.clock_anomaly ?? 0);
    els.kpiAttention.textContent = String(attention);
    els.kpiAttention.className = `kpi-value ${attention > 0 ? "kpi-warn" : "kpi-ok"}`;
    els.kpiAttentionSub.textContent = `${fleet.stale ?? 0} stale · ${fleet.never_seen ?? 0} unseen · ${fleet.clock_anomaly ?? 0} anomaly`;

    const energy = data.energy || {};
    const feederKw = ((energy.feeder_power_w ?? 0) / 1000).toFixed(2);
    const hvacKw = ((energy.hvac_power_w ?? 0) / 1000).toFixed(2);
    const lightW = Math.round(energy.lighting_power_w ?? 0);
    els.kpiFeederKw.textContent = `${feederKw} kW`;
    els.kpiEndUseSub.textContent = `HVAC ${hvacKw} kW · Light ${lightW} W (separate)`;

    const occ = data.occupancy || {};
    els.kpiOccupancyPct.textContent = occ.occupancy_rate_pct != null ? `${occ.occupancy_rate_pct.toFixed(1)}%` : "—";
    els.kpiOccupancySub.textContent = `${occ.occupied_rooms ?? 0} of ${occ.monitored_rooms ?? 0} monitored rooms`;

    const env = data.environment || {};
    els.kpiAvgTemp.textContent = env.avg_temperature_c != null ? `${env.avg_temperature_c.toFixed(1)} °C` : "—";
    const srv = env.server_room_max_temp_c != null ? `${env.server_room_max_temp_c.toFixed(1)}°C` : "—";
    const hum = env.avg_humidity_pct != null ? `${env.avg_humidity_pct.toFixed(1)}%RH` : "—";
    const aq = env.avg_air_quality_index != null ? Math.round(env.avg_air_quality_index) : "—";
    els.kpiClimateSub.textContent = `Server max ${srv} · ${hum} · AQ ${aq} (unratified)`;

    const q = data.quarantine || {};
    els.kpiQuarantineCount.textContent = String(q.total_quarantined ?? 0);
    els.kpiQuarantineCount.className = `kpi-value ${(q.total_quarantined ?? 0) > 0 ? "kpi-bad" : "kpi-ok"}`;
    const rate = q.acceptance_rate_pct != null ? `${q.acceptance_rate_pct.toFixed(1)}% accepted` : "No events yet";
    els.kpiAcceptanceSub.textContent = `${rate} (${q.total_accepted ?? 0} accepted)`;

    renderInsights(data.insights || []);
    renderBuildingsAndRooms(data.buildings || [], data.rooms || []);
    renderQuarantine(q);
  }

  function renderInsights(insights) {
    if (!insights.length) {
      els.insightsList.innerHTML = '<div class="empty-state">No active rule-based alerts.</div>';
      return;
    }
    els.insightsList.innerHTML = insights.map((item) => {
      const sevClass = item.severity === "high" ? "sev-high" : item.severity === "medium" ? "sev-medium" : "";
      const badgeClass = item.severity === "high" ? "badge-rose" : item.severity === "medium" ? "badge-amber" : "badge-slate";
      const examples = (item.examples || []).length
        ? `<div class="insight-examples">${esc(item.examples.join(" · "))}</div>`
        : "";
      return `
        <div class="insight-card ${sevClass}">
          <div class="insight-top">
            <span class="insight-title">${esc(item.title)}</span>
            <span class="badge ${badgeClass}">${esc(item.severity)}</span>
          </div>
          <div class="insight-body">${esc(item.summary)}</div>
          <div class="insight-action">Action: ${esc(item.recommended_action)}</div>
          ${examples}
        </div>
      `;
    }).join("");
  }

  function renderBuildingsAndRooms(buildings, rooms) {
    els.buildingTotals.innerHTML = buildings.map((b) =>
      `<span class="badge badge-slate">${esc(b.building_name)}: ${((b.feeder_power_w ?? 0) / 1000).toFixed(1)} kW · ${b.fresh_count}/${b.device_count}</span>`
    ).join("");

    if (!rooms.length) {
      els.roomsGrid.innerHTML = '<div class="empty-state">No rooms match current filter.</div>';
      return;
    }

    const grouped = new Map();
    for (const r of rooms) {
      const key = `${r.building_name} · Floor ${r.floor_number ?? "?"}`;
      if (!grouped.has(key)) grouped.set(key, []);
      grouped.get(key).push(r);
    }

    const sections = [];
    for (const [label, list] of grouped.entries()) {
      const tiles = list.map((r) => {
        const selected = state.roomId === r.room_id ? "selected" : "";
        const statusColor = r.stale_count > 0 || r.never_seen_count > 0 ? "var(--amber)" : "var(--emerald)";
        const temp = r.temperature_c != null ? `${r.temperature_c.toFixed(1)}°C` : "—";
        const occ = r.occupied === true ? "Occupied" : r.occupied === false ? "Empty" : (r.power_w != null ? `${(r.power_w / 1000).toFixed(1)} kW` : formatLabel(r.room_type));
        return `
          <button type="button" class="room-tile ${selected}" data-room-id="${esc(r.room_id)}" data-room-name="${esc(r.room_name)}">
            <div class="room-tile-name" title="${esc(r.room_name)}">${esc(r.room_name)}</div>
            <div class="room-tile-meta">
              <span>${esc(temp)} · ${esc(occ)}</span>
              <span style="color:${statusColor}">${r.fresh_count}/${r.device_count}</span>
            </div>
          </button>
        `;
      }).join("");
      sections.push(`<div><div class="building-group-title">${esc(label)}</div><div class="rooms-grid">${tiles}</div></div>`);
    }
    els.roomsGrid.innerHTML = sections.join("");

    els.roomsGrid.querySelectorAll(".room-tile").forEach((btn) => {
      btn.addEventListener("click", () => {
        const rid = btn.getAttribute("data-room-id") || "";
        const rname = btn.getAttribute("data-room-name") || "";
        if (state.roomId === rid) {
          state.roomId = "";
          state.roomName = "";
        } else {
          state.roomId = rid;
          state.roomName = rname;
        }
        updateRoomChip();
        refreshDevices();
        els.roomsGrid.querySelectorAll(".room-tile").forEach((t) => {
          t.classList.toggle("selected", t.getAttribute("data-room-id") === state.roomId);
        });
      });
    });
  }

  function updateRoomChip() {
    if (state.roomId) {
      els.activeRoomLabel.textContent = `Room: ${state.roomName}`;
      els.activeRoomChip.classList.remove("hidden");
    } else {
      els.activeRoomChip.classList.add("hidden");
    }
  }

  function renderQuarantine(q) {
    const rate = q.acceptance_rate_pct != null ? `${q.acceptance_rate_pct.toFixed(1)}% accepted` : "—";
    els.quarantineRateBadge.textContent = rate;
    const reasons = q.by_reason || [];
    const maxCnt = Math.max(1, ...reasons.map((r) => r.count));
    if (!reasons.length) {
      els.quarantineBars.innerHTML = '<div class="empty-state">Zero quarantined rejections in window.</div>';
    } else {
      els.quarantineBars.innerHTML = reasons.map((r) => {
        const pct = Math.max(4, Math.round((100 * r.count) / maxCnt));
        return `
          <div class="bar-row">
            <div class="bar-label-row">
              <span>${esc(r.rejection_reason)}</span>
              <span>${r.count}</span>
            </div>
            <div class="bar-track"><div class="bar-fill" style="width:${pct}%"></div></div>
          </div>
        `;
      }).join("");
    }

    const recent = q.recent || [];
    if (!recent.length) {
      els.quarantineTableBody.innerHTML = '<tr><td colspan="3" class="empty-cell">No quarantined events in window.</td></tr>';
      return;
    }
    els.quarantineTableBody.innerHTML = recent.map((row) => {
      const ref = row.device_id ? row.device_id.slice(0, 8) + "…" : (row.event_id ? row.event_id.slice(0, 8) + "…" : "NULL (raw)");
      return `
        <tr>
          <td class="mono">${esc(formatTimeUtc(row.ingested_at))}</td>
          <td class="mono">${esc(row.rejection_reason)}</td>
          <td class="mono muted">${esc(ref)}</td>
        </tr>
      `;
    }).join("");
  }

  function renderTrends(data) {
    state.lastTrends = data;
    const series = (data && data.series) || [];
    if (series.length < 2) {
      els.trendChart.innerHTML = '<div class="empty-state">Collecting trend points…</div>';
      els.trendLegend.innerHTML = "";
      return;
    }

    const metricConfig = {
      power: [
        { key: "feeder_power_w", label: "Feeder Meters (W)", color: "#38bdf8" },
        { key: "hvac_power_w", label: "HVAC Load (W)", color: "#a78bfa" },
      ],
      temperature: [
        { key: "avg_temp_c", label: "Campus Avg (°C)", color: "#10b981" },
        { key: "server_temp_c", label: "Server Rooms (°C)", color: "#f59e0b" },
      ],
      occupancy: [
        { key: "occupancy_pct", label: "Occupied Rooms (%)", color: "#a78bfa" },
      ],
    };

    const lines = metricConfig[state.trendMetric] || metricConfig.power;
    const allVals = [];
    for (const pt of series) {
      for (const ln of lines) {
        if (typeof pt[ln.key] === "number" && Number.isFinite(pt[ln.key])) {
          allVals.push(pt[ln.key]);
        }
      }
    }
    if (!allVals.length) {
      els.trendChart.innerHTML = '<div class="empty-state">No data for this metric under current filter.</div>';
      els.trendLegend.innerHTML = "";
      return;
    }

    let minY = Math.min(...allVals);
    let maxY = Math.max(...allVals);
    if (state.trendMetric === "occupancy") {
      minY = 0;
      maxY = 100;
    } else if (minY === maxY) {
      minY = minY - 1;
      maxY = maxY + 1;
    } else {
      const pad = (maxY - minY) * 0.12;
      minY = state.trendMetric === "power" ? Math.max(0, minY - pad) : minY - pad;
      maxY = maxY + pad;
    }

    const W = 720;
    const H = 220;
    const P = { l: 54, r: 16, t: 16, b: 30 };
    const plotW = W - P.l - P.r;
    const plotH = H - P.t - P.b;
    const xAt = (i) => P.l + (plotW * i) / Math.max(1, series.length - 1);
    const yAt = (v) => P.t + plotH - ((v - minY) / (maxY - minY)) * plotH;

    const grid = [];
    for (let g = 0; g <= 4; g++) {
      const val = minY + ((maxY - minY) * g) / 4;
      const y = yAt(val).toFixed(1);
      const label = state.trendMetric === "power" ? `${Math.round(val)}` : val.toFixed(1);
      grid.push(`<line x1="${P.l}" y1="${y}" x2="${W - P.r}" y2="${y}" stroke="#243044" stroke-dasharray="3,4" />`);
      grid.push(`<text x="${P.l - 8}" y="${Number(y) + 4}" fill="#93a4bc" font-size="11" text-anchor="end">${esc(label)}</text>`);
    }

    const step = Math.max(1, Math.floor(series.length / 5));
    const xTicks = [];
    for (let i = 0; i < series.length; i += step) {
      const x = xAt(i).toFixed(1);
      xTicks.push(`<text x="${x}" y="${H - 8}" fill="#93a4bc" font-size="10" text-anchor="middle">${esc(formatTimeUtc(series[i].timestamp).slice(0, 5))}</text>`);
    }

    const paths = lines.map((ln) => {
      const pts = [];
      series.forEach((pt, idx) => {
        if (typeof pt[ln.key] === "number" && Number.isFinite(pt[ln.key])) {
          pts.push([xAt(idx), yAt(pt[ln.key]), pt[ln.key], pt.timestamp]);
        }
      });
      if (!pts.length) return "";
      const d = pts.map((p, i) => `${i === 0 ? "M" : "L"}${p[0].toFixed(1)},${p[1].toFixed(1)}`).join(" ");
      const dots = pts.map((p) =>
        `<circle cx="${p[0].toFixed(1)}" cy="${p[1].toFixed(1)}" r="2.6" fill="${ln.color}"><title>${esc(ln.label)}: ${p[2]} @ ${esc(formatTimeUtc(p[3]))}</title></circle>`
      ).join("");
      return `<path d="${d}" fill="none" stroke="${ln.color}" stroke-width="2.4" stroke-linejoin="round" stroke-linecap="round" />${dots}`;
    }).join("");

    els.trendChart.innerHTML = `<svg class="chart-svg" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none">${grid.join("")}${xTicks.join("")}${paths}</svg>`;
    els.trendLegend.innerHTML = lines.map((ln) =>
      `<span class="legend-item"><span class="legend-swatch" style="background:${ln.color}"></span>${esc(ln.label)}</span>`
    ).join("") + `<span class="muted">(${data.sampled_events ?? 0} sampled events)</span>`;
  }

  function formatMeasurements(m, units) {
    if (!m) return '<span class="muted">—</span>';
    return Object.entries(m).map(([k, v]) => {
      const u = (units && units[k]) ? units[k] : "";
      if (typeof v === "boolean") {
        return `<span class="mono">${esc(k)}=${v ? "true" : "false"}</span>`;
      }
      const suffix = u === "unknown (unratified)" ? " (unratified)" : (u && u !== "enum" && u !== "boolean" ? ` ${u}` : "");
      return `<span class="mono">${esc(k)}=${esc(v)}${esc(suffix)}</span>`;
    }).join(" · ");
  }

  function renderDevices(data) {
    const devices = data.devices || [];
    if (!devices.length) {
      els.devicesTableBody.innerHTML = '<tr><td colspan="7" class="empty-cell">No devices match your filters.</td></tr>';
      return;
    }
    els.devicesTableBody.innerHTML = devices.map((d) => {
      const badgeMap = {
        fresh: "badge-emerald",
        stale: "badge-amber",
        never_seen: "badge-rose",
        clock_anomaly: "badge-rose",
      };
      const badgeClass = badgeMap[d.freshness_status] || "badge-slate";
      const ageText = d.age_seconds != null ? `${d.age_seconds.toFixed(1)}s` : "—";
      return `
        <tr>
          <td class="mono"><strong>${esc(d.device_code)}</strong></td>
          <td>${esc(d.building_name)} · ${esc(d.room_name)}</td>
          <td>${esc(formatLabel(d.device_type))}</td>
          <td><span class="badge ${badgeClass}">${esc(formatLabel(d.freshness_status))}</span></td>
          <td class="mono">${esc(ageText)}</td>
          <td>${formatMeasurements(d.latest_measurements, d.units)}</td>
          <td class="mono muted">${esc(formatTimeUtc(d.last_event_timestamp))}</td>
        </tr>
      `;
    }).join("");
  }

  async function refreshOverviewAndTrends() {
    const base = new URLSearchParams();
    if (state.buildingId) base.set("building_id", state.buildingId);
    if (state.deviceType) base.set("device_type", state.deviceType);

    const ovParams = new URLSearchParams(base);
    ovParams.set("freshness_threshold", state.threshold);

    const trParams = new URLSearchParams(base);
    trParams.set("hours", "2");
    trParams.set("bucket_minutes", "5");

    const [overview, trends] = await Promise.all([
      fetchJson(`/api/demo/overview?${ovParams.toString()}`),
      fetchJson(`/api/demo/trends?${trParams.toString()}`),
    ]);
    renderOverview(overview);
    renderTrends(trends);
  }

  async function refreshDevices() {
    const params = new URLSearchParams();
    if (state.buildingId) params.set("building_id", state.buildingId);
    if (state.roomId) params.set("room_id", state.roomId);
    if (state.deviceType) params.set("device_type", state.deviceType);
    if (state.freshness) params.set("freshness", state.freshness);
    if (state.search) params.set("search", state.search);
    params.set("freshness_threshold", state.threshold);
    const devices = await fetchJson(`/api/demo/devices?${params.toString()}`);
    renderDevices(devices);
  }

  async function refreshAll() {
    try {
      await Promise.all([refreshOverviewAndTrends(), refreshDevices()]);
      setError("");
    } catch (err) {
      setError(`Unable to refresh demo dashboard data: ${err.message}`);
    }
  }

  function scheduleTimer() {
    if (state.timerId !== null) {
      clearInterval(state.timerId);
      state.timerId = null;
    }
    if (state.autoRefresh) {
      state.timerId = setInterval(refreshAll, 5000);
    }
    els.livePill.classList.toggle("paused", !state.autoRefresh);
    els.liveText.textContent = state.autoRefresh ? "Live 5s" : "Paused";
    els.toggleAutoBtn.textContent = state.autoRefresh ? "Pause Auto-Refresh" : "Resume Auto-Refresh";
  }

  els.buildingFilter.addEventListener("change", () => {
    state.buildingId = els.buildingFilter.value;
    state.roomId = "";
    state.roomName = "";
    updateRoomChip();
    refreshAll();
  });

  els.deviceTypeFilter.addEventListener("change", () => {
    state.deviceType = els.deviceTypeFilter.value;
    refreshAll();
  });

  els.thresholdFilter.addEventListener("change", () => {
    state.threshold = els.thresholdFilter.value;
    refreshAll();
  });

  els.toggleAutoBtn.addEventListener("click", () => {
    state.autoRefresh = !state.autoRefresh;
    scheduleTimer();
  });

  els.refreshBtn.addEventListener("click", refreshAll);

  els.clearRoomBtn.addEventListener("click", () => {
    state.roomId = "";
    state.roomName = "";
    updateRoomChip();
    refreshDevices();
    els.roomsGrid.querySelectorAll(".room-tile").forEach((t) => t.classList.remove("selected"));
  });

  document.querySelectorAll(".tab").forEach((tab) => {
    tab.addEventListener("click", () => {
      document.querySelectorAll(".tab").forEach((t) => t.classList.remove("active"));
      tab.classList.add("active");
      state.trendMetric = tab.getAttribute("data-metric") || "power";
      if (state.lastTrends) renderTrends(state.lastTrends);
    });
  });

  document.querySelectorAll("#freshnessPills .pill").forEach((pill) => {
    pill.addEventListener("click", () => {
      document.querySelectorAll("#freshnessPills .pill").forEach((p) => p.classList.remove("active"));
      pill.classList.add("active");
      state.freshness = pill.getAttribute("data-freshness") || "";
      refreshDevices();
    });
  });

  let searchDebounce = null;
  els.searchInput.addEventListener("input", () => {
    clearTimeout(searchDebounce);
    searchDebounce = setTimeout(() => {
      state.search = els.searchInput.value.trim();
      refreshDevices();
    }, 180);
  });

  scheduleTimer();
  refreshAll();
})();
