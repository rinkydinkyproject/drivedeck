(() => {
  "use strict";

  const state = {
    snap: null,
    activeTab: "dashboard",
    dashFilter: "all",
    dashView: "grid",
    dashSearch: "",
    mgmtSearch: "",
    showUsb: false,
    drawerDev: null,
    ws: null,
    confirmAction: null,
    fwOp: "inspect",
    fwDriveSearch: "",
    fwJobs: [],
    activeJobId: null,
    activeJobLines: [],
    activeJobMeta: null,
    consoleTimerHandle: null,
    fwPopulated: false,
  };

  const $ = (sel) => document.querySelector(sel);
  const $$ = (sel) => Array.from(document.querySelectorAll(sel));

  function esc(s) {
    return String(s ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function fmtBytes(b) {
    if (b === null || b === undefined || isNaN(b)) return "—";
    const units = ["B", "KiB", "MiB", "GiB", "TiB", "PiB"];
    let v = Number(b), i = 0;
    while (v >= 1024 && i < units.length - 1) { v /= 1024; i++; }
    return `${v >= 100 ? v.toFixed(0) : v >= 10 ? v.toFixed(1) : v.toFixed(2)} ${units[i]}`;
  }

  function fmtUptime(sec) {
    const d = Math.floor(sec / 86400);
    const h = Math.floor((sec % 86400) / 3600);
    const m = Math.floor((sec % 3600) / 60);
    return d > 0 ? `${d}d ${h}h ${m}m` : `${h}h ${m}m`;
  }

  function statusPill(status) {
    const map = {
      ok: ["pill-ok", "OK"],
      warning: ["pill-warn", "WARNING"],
      critical: ["pill-crit", "CRITICAL"],
      unknown: ["pill-muted", "UNKNOWN"],
    };
    const [cls, txt] = map[status] || ["pill-muted", status || "?"];
    return `<span class="pill ${cls}">${txt}</span>`;
  }

  function heliumHtml(d) {
    if (d.helium === null || d.helium === undefined) return `<span class="muted">N/A</span>`;
    const cls = d.helium <= (state.snap?.config?.helium_crit ?? 50)
      ? "pill-crit"
      : d.helium <= (state.snap?.config?.helium_warn ?? 95)
        ? "pill-warn"
        : "pill-ok";
    return `<span class="pill ${cls}">${d.helium}%</span>`;
  }

  function tempHtml(d) {
    if (d.temp === null || d.temp === undefined) return `<span class="muted">—</span>`;
    const warn = state.snap?.config?.temp_warn_c ?? 52;
    const crit = state.snap?.config?.temp_crit_c ?? 60;
    const color = d.temp >= crit ? "#f87171" : d.temp >= warn ? "#fbbf24" : "#34d399";
    return `<span style="color:${color};font-weight:700">${d.temp}°C</span>`;
  }

  function smartSummary(s) {
    if (!s) return `<span class="muted">No SMART</span>`;
    const r = s.reallocated || 0;
    const p = s.pending || 0;
    const u = s.uncorrectable || 0;
    const c = s.crc || 0;
    const g = s.sas_grown || 0;
    const warnStyle = (v) => v > 0 ? 'style="color:#fbbf24;font-weight:700"' : "";
    const parts = [
      `<span ${warnStyle(r)}>R:${r}</span>`,
      `<span ${warnStyle(p)}>P:${p}</span>`,
      `<span ${warnStyle(u)}>U:${u}</span>`,
    ];
    if (g > 0) parts.push(`<span ${warnStyle(g)}>G:${g}</span>`);
    parts.push(`<span class="muted">CRC:${c}</span>`);
    return `<span class="mono">${parts.join(" ")}</span>`;
  }

  // --- Tabs & Kiosk ---
  function switchTab(tab) {
    state.activeTab = tab;
    $$("#main-tabs .tab").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
    $$(".view").forEach((v) => v.classList.toggle("active", v.id === `view-${tab}`));
    if (tab === "logs") loadLogs();
    if (tab === "topology") renderTopology();
    if (tab === "firmware") {
      renderFirmwareTab();
      refreshConsoleJobs();
    }
  }

  function setKiosk(on) {
    document.body.classList.toggle("kiosk", on);
    $("#btn-exit-kiosk").classList.toggle("hidden", !on);
    if (on) switchTab("dashboard");
  }

  // --- Render Snapshot ---
  function renderAll() {
    const snap = state.snap;
    if (!snap) return;

    const isMfs = snap.mode_effective === "moosefs";
    $("#host-badge").textContent = `${snap.hostname} • up ${fmtUptime(snap.host.uptime_sec)}`;
    $("#mode-sub").textContent = isMfs
      ? `MooseFS + System Mode (${snap.moosefs?.master_host || ""}) • ${snap.is_root ? "Root" : "User + pkexec"}`
      : `Standalone Linux Drive Manager • ${snap.is_root ? "Root" : "User + pkexec"}`;

    $("#chip-moosefs").classList.toggle("hidden", !isMfs);
    $("#card-log-mfs").classList.toggle("hidden", !isMfs);
    $("#tab-btn-topology").classList.toggle("hidden", !snap.sas?.available);

    const nonClusterCount = (snap.available_drives || []).filter((d) => state.showUsb || !d.is_usb).length;
    const availBadge = $("#avail-badge");
    availBadge.textContent = nonClusterCount;
    availBadge.classList.toggle("hidden", nonClusterCount === 0);

    renderKpis(snap, isMfs);
    renderMoosefsCard(snap, isMfs);
    renderMountAlerts(snap);
    renderDashboardDrives(snap);
    renderManagementTab(snap, isMfs);
    if (state.activeTab === "topology") renderTopology();
    if (state.activeTab === "firmware") renderFirmwareTab();
    if (state.drawerDev) {
      const drv = snap.drives.find((x) => x.dev === state.drawerDev);
      if (drv) renderDrawer(drv, false);
    }
    syncSettingsForm(snap.config);
  }

  function renderKpis(snap, isMfs) {
    const c = snap.counts;
    const kpis = [
      { label: "Total Drives", val: c.total, sub: isMfs ? `${c.moosefs} MooseFS • ${c.standalone} System • ${c.unassigned} Free` : `${c.standalone} Mounted • ${c.unassigned} Unassigned`, cls: "accent" },
      { label: "Healthy", val: c.ok, sub: `${c.unknown} pending SMART`, cls: "ok" },
      { label: "Warnings", val: c.warning, sub: c.evacuating > 0 ? `${c.evacuating} evacuating` : "Review soon", cls: c.warning > 0 ? "warn" : "" },
      { label: "Critical", val: c.critical, sub: c.critical > 0 ? "Action required!" : "All clear", cls: c.critical > 0 ? "crit" : "ok" },
      { label: "Helium Drives", val: c.helium_drives > 0 ? (c.helium_alerts > 0 ? `${c.helium_alerts} Leak` : `${c.helium_drives} OK`) : "None", sub: c.helium_drives > 0 ? `${c.helium_drives} helium-filled monitored` : "No helium drives", cls: c.helium_alerts > 0 ? "crit" : "ok" },
      { label: "Peak Temp", val: snap.max_temp !== null ? `${snap.max_temp}°C` : "—", sub: `Warn ${snap.config.temp_warn_c}° / Crit ${snap.config.temp_crit_c}°`, cls: snap.max_temp >= snap.config.temp_crit_c ? "crit" : snap.max_temp >= snap.config.temp_warn_c ? "warn" : "ok" },
      { label: "Live Disk I/O", val: `${snap.total_io.read_mbs} / ${snap.total_io.write_mbs}`, sub: `MB/s Read / Write • CPU ${snap.host.cpu_pct.toFixed(0)}%`, cls: "accent" },
    ];
    $("#kpi-grid").innerHTML = kpis.map((k) => `
      <div class="kpi ${k.cls}">
        <div class="kpi-label">${esc(k.label)}</div>
        <div class="kpi-val">${esc(k.val)}</div>
        <div class="kpi-sub">${esc(k.sub)}</div>
      </div>
    `).join("");
  }

  function renderMoosefsCard(snap, isMfs) {
    const card = $("#mfs-cluster-card");
    if (!isMfs || !snap.moosefs?.available) {
      card.classList.add("hidden");
      return;
    }
    card.classList.remove("hidden");
    const mfs = snap.moosefs;
    if (!mfs.connected) {
      $("#mfs-meta-sub").textContent = `Master ${mfs.master_host}: OFFLINE — ${mfs.error || ""}`;
      $("#mfs-chunk-pills").innerHTML = `<span class="pill pill-crit">MASTER UNREACHABLE</span>`;
      return;
    }
    const s = mfs.summary;
    const cm = mfs.chunk_matrix;
    const used = Math.max(0, s.total_space_bytes - s.avail_space_bytes);
    const pct = s.total_space_bytes > 0 ? ((used / s.total_space_bytes) * 100).toFixed(1) : "0";

    $("#mfs-meta-sub").textContent = `Master v${s.master_version} (${mfs.master_host}) • ${mfs.chunkserver_count} Chunkservers • ${s.files.toLocaleString()} Files • ${s.chunks.toLocaleString()} Chunks • Redundancy ${s.redundancy_ratio.toFixed(2)}x`;
    $("#mfs-space-used").textContent = `Used: ${fmtBytes(used)} / ${fmtBytes(s.total_space_bytes)} (${pct}%)`;
    $("#mfs-space-free").textContent = `Available: ${fmtBytes(s.avail_space_bytes)} • Trash: ${fmtBytes(s.trash_space_bytes)}`;
    const fill = $("#mfs-space-fill");
    fill.style.width = `${Math.min(100, Number(pct))}%`;
    fill.className = `progress-fill ${Number(pct) > 90 ? "crit" : Number(pct) > 82 ? "warn" : ""}`;

    $("#mfs-chunk-pills").innerHTML = [
      `<span class="pill ${cm.missing > 0 ? "pill-crit" : "pill-ok"}">Missing: ${cm.missing}</span>`,
      `<span class="pill ${cm.endangered > 0 ? "pill-crit" : "pill-ok"}">Endangered: ${cm.endangered}</span>`,
      `<span class="pill ${cm.undergoal > 0 ? "pill-warn" : "pill-ok"}">Undergoal: ${cm.undergoal}</span>`,
      `<span class="pill pill-accent">Stable: ${cm.stable.toLocaleString()}</span>`,
      cm.overgoal > 0 ? `<span class="pill pill-purple">Overgoal: ${cm.overgoal.toLocaleString()}</span>` : "",
      mfs.disconnected?.length ? `<span class="pill pill-warn">Disconnected CS: ${mfs.disconnected.length}</span>` : "",
    ].join("");

    // Active Evacuations
    const evacBox = $("#mfs-evac-container");
    if (mfs.evacuations && mfs.evacuations.length > 0) {
      evacBox.classList.remove("hidden");
      evacBox.innerHTML = mfs.evacuations.map((ev) => {
        const isReady = ev.status === "READY";
        const etaTxt = isReady
          ? "READY TO RETIRE!"
          : ev.eta_hours !== null && ev.eta_hours !== undefined
            ? `ETA ~${ev.eta_hours}h`
            : "Calculating ETA...";
        return `
          <div class="evac-item ${isReady ? "ready" : ""}">
            <div class="evac-top">
              <div>
                <strong>${isReady ? "Evacuation Complete" : "Active Evacuation"}:</strong>
                <span class="mono">${esc(ev.drive_id)}</span> (Port ${ev.port})
                <span class="pill ${isReady ? "pill-ok" : "pill-warn"}">${esc(ev.status)}</span>
              </div>
              <div class="row-gap">
                <span class="mono">${ev.progress_pct?.toFixed(1) ?? "0.0"}% • ${(ev.overgoal_chunks ?? 0).toLocaleString()} / ${ev.rem_chunks.toLocaleString()} chunks • ${ev.read_mbs} MiB/s • ${etaTxt}</span>
                ${isReady ? `<button class="btn btn-sm btn-ok" onclick="window.__ddRetire('${esc(ev.drive_id)}','${esc(ev.cs_id || '')}','${esc(ev.mount_path || '')}')">Retire Now</button>` : ""}
              </div>
            </div>
            <div class="progress-track"><div class="progress-fill ${isReady ? "ok" : "warn"}" style="width:${Math.min(100, ev.progress_pct || 0)}%"></div></div>
          </div>
        `;
      }).join("");
    } else {
      evacBox.classList.add("hidden");
    }

    // Missing files warning
    const missBox = $("#mfs-missing-banner");
    if (mfs.missing_files && mfs.missing_files.length > 0) {
      missBox.classList.remove("hidden");
      missBox.innerHTML = `<strong>${mfs.missing_files.length} Missing / Invalid Chunk Entry:</strong> ` +
        mfs.missing_files.slice(0, 3).map((mf) => `<span class="mono">${esc(mf.path)}</span> (${esc(mf.reason)})`).join(" • ");
    } else {
      missBox.classList.add("hidden");
    }
  }

  function renderMountAlerts(snap) {
    const el = $("#mounts-alert-banner");
    const ghosts = snap.mounts_health?.ghosts || [];
    const stacked = snap.mounts_health?.stacked || [];
    if (!ghosts.length && !stacked.length) {
      el.classList.add("hidden");
      return;
    }
    el.classList.remove("hidden");
    const parts = [];
    if (ghosts.length) parts.push(`${ghosts.length} ghost mount(s) detected: ${ghosts.map((g) => g.target).join(", ")}`);
    if (stacked.length) parts.push(`${stacked.length} stacked mount(s) detected: ${stacked.map((s) => `${s.target} (${s.layers}x)`).join(", ")}`);
    el.innerHTML = `<strong>Mount Health Alert:</strong> ${esc(parts.join(" | "))}`;
  }

  function filterDrives(drives) {
    const q = state.dashSearch.trim().toLowerCase();
    return drives.filter((d) => {
      if (state.dashFilter === "issues" && !(d.health_status === "warning" || d.health_status === "critical")) return false;
      if (state.dashFilter === "evacuating" && !d.is_evacuating) return false;
      if (state.dashFilter === "helium" && d.helium === null) return false;
      if (state.dashFilter === "moosefs" && !d.is_mfs) return false;
      if (state.dashFilter === "nonmfs" && d.is_mfs) return false;
      if (q) {
        const hay = [
          d.dev, d.model, d.serial, d.by_id, d.mfs_id,
          d.mfs?.port, d.sas?.expander, d.sas?.phy, d.primary_mount,
        ].join(" ").toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  }

  function mediaPill(d) {
    if (d.media_type === "nvme") return `<span class="pill pill-purple">NVMe</span>`;
    if (d.media_type === "ssd") return `<span class="pill pill-ok">SSD</span>`;
    return "";
  }

  function mfsRolePills(d) {
    if (!d.is_mfs) {
      if (d.is_system) return `<span class="pill pill-purple">SYSTEM</span>`;
      if (d.is_blank) return `<span class="pill pill-ok">UNFORMATTED</span>`;
      return `<span class="pill pill-muted">${esc(d.fstype || d.role || "DISK")}</span>`;
    }
    const poolTag = d.mfs?.is_pooled
      ? `<span class="pill pill-accent" title="Pooled chunkserver '${esc(d.mfs.cs_id)}' (${d.mfs.pool_disk_count} drives)">POOL :${d.mfs.port ?? "?"} (${d.mfs.pool_disk_count}d)</span>`
      : `<span class="pill pill-accent">MFS :${d.mfs?.port ?? "?"}</span>`;
    const lblTag = d.mfs?.labels ? ` <span class="pill pill-purple" title="MooseFS Chunkserver Labels">${esc(d.mfs.labels)}</span>` : "";
    return `${poolTag}${lblTag}`;
  }

  function renderDashboardDrives(snap) {
    const list = filterDrives(snap.drives || []);
    const grid = $("#drives-grid");
    const tblWrap = $("#drives-table-wrap");

    if (state.dashView === "grid") {
      grid.classList.remove("hidden");
      tblWrap.classList.add("hidden");
      if (!list.length) {
        grid.innerHTML = `<div class="muted" style="padding:18px;">No drives match the current filter.</div>`;
        return;
      }
      grid.innerHTML = list.map((d) => {
        const usedPct = d.used_pct !== null && d.used_pct !== undefined ? d.used_pct : 0;
        const roleTag = `${mfsRolePills(d)} ${mediaPill(d)}`;
        const evacTag = d.is_evacuating ? `<span class="pill pill-warn">EVAC</span>` : "";
        return `
          <div class="drive-card ${d.health_status} ${d.is_evacuating ? "evacuating" : ""}" data-dev="${esc(d.dev)}">
            <div class="dc-top">
              <div>
                <div class="dc-dev">/dev/${esc(d.dev)} <span class="muted">${fmtBytes(d.size_bytes)}</span></div>
                <div class="dc-model" title="${esc(d.model)}">${esc(d.model)}</div>
              </div>
              <div class="row-gap" style="gap:4px;">${evacTag}${statusPill(d.health_status)}</div>
            </div>
            <div class="dc-serial">${esc(d.serial || d.by_id || "No Serial")}</div>
            <div class="dc-metrics">
              <div><div class="dc-m-lbl">Temp</div><div class="dc-m-val">${tempHtml(d)}</div></div>
              <div><div class="dc-m-lbl">Helium</div><div class="dc-m-val">${heliumHtml(d)}</div></div>
              <div><div class="dc-m-lbl">R / W MB/s</div><div class="dc-m-val">${d.io_display.read_mbs}/${d.io_display.write_mbs}</div></div>
            </div>
            <div class="progress-track"><div class="progress-fill ${usedPct > 90 ? "crit" : usedPct > 82 ? "warn" : ""}" style="width:${Math.min(100, usedPct)}%"></div></div>
            <div class="dc-foot">
              <span>${roleTag}</span>
              <span class="mono">${d.used_pct !== null ? `${d.used_pct}%` : (d.is_blank ? "blank" : "unmounted")} ${d.sas ? `• ${d.sas.phy}` : ""}</span>
            </div>
            ${d.health_reasons?.length && d.health_status !== "ok" ? `<div class="dc-reasons">${esc(d.health_reasons[0])}</div>` : ""}
          </div>
        `;
      }).join("");
      $$("#drives-grid .drive-card").forEach((el) => {
        el.addEventListener("click", () => openDrawer(el.dataset.dev));
      });
    } else {
      grid.classList.add("hidden");
      tblWrap.classList.remove("hidden");
      $("#drives-table-body").innerHTML = list.map((d) => `
        <tr class="clickable" data-dev="${esc(d.dev)}">
          <td>${statusPill(d.health_status)} ${d.is_evacuating ? '<span class="pill pill-warn">EVAC</span>' : ""}</td>
          <td class="mono"><b>/dev/${esc(d.dev)}</b> ${mediaPill(d)}<br/><span class="muted">${fmtBytes(d.size_bytes)} • ${esc(d.tran.toUpperCase())}</span></td>
          <td>${esc(d.model)}<br/><span class="mono muted">${esc(d.serial || "—")}</span></td>
          <td>${mfsRolePills(d)}</td>
          <td>${tempHtml(d)}</td>
          <td>${heliumHtml(d)}</td>
          <td>${smartSummary(d.smart)}</td>
          <td class="mono">${d.io_display.read_mbs} / ${d.io_display.write_mbs} MB/s</td>
          <td class="mono">${d.used_pct !== null ? `${d.used_pct}%` : "—"}</td>
          <td class="mono muted">${d.sas ? `${esc(d.sas.expander)}<br/>${esc(d.sas.phy)}` : "Direct / Local"}</td>
        </tr>
      `).join("");
      $$("#drives-table-body tr").forEach((tr) => {
        tr.addEventListener("click", () => openDrawer(tr.dataset.dev));
      });
    }
  }

  // --- Tab 2: Drive Management ---
  function renderManagementTab(snap, isMfs) {
    const avail = (snap.available_drives || []).filter((d) => state.showUsb || !d.is_usb);
    const availEl = $("#available-drives-body");

    if (!avail.length) {
      availEl.innerHTML = `<div class="muted" style="padding:10px 0;">No unassigned non-cluster drives detected right now. Plug in a new SAS/SATA/NVMe drive (or toggle "Show USB Drives") to provision it.</div>`;
    } else {
      availEl.innerHTML = avail.map((d) => {
        const badge = d.sector_unsupported
          ? `<span class="pill pill-crit">${d.log_sec}B Sector (Needs sg_format)</span>`
          : d.is_blank
            ? `<span class="pill pill-ok">Blank / Unformatted</span>`
            : d.mountpoints.length
              ? `<span class="pill pill-accent">Mounted (${esc(d.fstype || "fs")})</span>`
              : `<span class="pill pill-warn">Formatted / Unmounted (${esc(d.fstype || "fs")})</span>`;
        const usbBadge = d.is_usb ? `<span class="pill pill-purple">USB</span>` : "";
        return `
          <div class="avail-card">
            <div>
              <div class="row-gap">
                <strong class="mono">/dev/${esc(d.dev)}</strong>
                <span>${fmtBytes(d.size_bytes)}</span>
                <span>${esc(d.model)}</span>
                ${mediaPill(d)} ${badge} ${usbBadge} ${statusPill(d.health_status)}
              </div>
              <div class="muted mono" style="margin-top:3px;">
                Serial: ${esc(d.serial || "N/A")} • Suggested ID: ${esc(d.suggested_name)}
                ${d.primary_mount ? ` • Mounted: ${esc(d.primary_mount)}` : ""}
                ${d.sas ? ` • ${esc(d.sas.expander)} / ${esc(d.sas.phy)}` : ""}
              </div>
            </div>
            <div class="row-gap">
              <button class="btn btn-sm" onclick="window.__ddOpenDrawer('${esc(d.dev)}')">Inspect SMART</button>
              ${d.sector_unsupported
                ? `<button class="btn btn-sm btn-warn" onclick="window.__ddOpenSgFormat('${esc(d.path)}')">Reformat 520B→512B...</button>`
                : `<button class="btn btn-sm btn-accent" onclick="window.__ddOpenAddModal('${esc(d.dev)}')">${isMfs ? "Add to MooseFS / Mount..." : "Format / Mount Drive..."}</button>`}
            </div>
          </div>
        `;
      }).join("");
    }

    // MooseFS Storage Classes & Pools Card
    const scCard = $("#mfs-sclass-card");
    if (isMfs && snap.moosefs?.available) {
      scCard.classList.remove("hidden");
      const sclasses = snap.moosefs.storage_classes || [];
      const scWrap = $("#mfs-sclass-table-wrap");
      if (!sclasses.length) {
        scWrap.innerHTML = `<div class="muted">No storage classes reported (connect to MooseFS master or click '+ Create Storage Class').</div>`;
      } else {
        scWrap.innerHTML = `
          <div class="table-wrap">
            <table class="data-table">
              <thead><tr><th>ID</th><th>Class</th><th>Mode</th><th>Keep Rule</th><th>Files / Dirs</th></tr></thead>
              <tbody>
                ${sclasses.map((sc) => `
                  <tr>
                    <td class="mono muted">${sc.id}</td>
                    <td class="mono"><b>${esc(sc.name)}</b></td>
                    <td><span class="pill pill-muted">${esc(sc.mode)}</span></td>
                    <td class="mono"><span class="pill pill-accent">${esc(sc.keep_expr || "—")}</span> <span class="muted">${esc(sc.keep_desc || "")}</span></td>
                    <td class="mono muted">${(sc.files || 0).toLocaleString()} / ${(sc.dirs || 0).toLocaleString()}</td>
                  </tr>
                `).join("")}
              </tbody>
            </table>
          </div>
        `;
      }

      const localCfgs = Object.values(snap.moosefs.local_configs || {});
      const pooled = localCfgs.filter((c) => c.is_pooled || c.disk_count > 1);
      const labeled = localCfgs.filter((c) => c.live_labels && c.live_labels !== "-");
      $("#mfs-pools-summary").innerHTML = `
        <div class="row-gap">
          <span class="pill pill-accent">${localCfgs.length} Local Chunkserver(s)</span>
          <span class="pill ${pooled.length ? "pill-ok" : "pill-muted"}">${pooled.length} Multi-Drive Pool(s)</span>
          <span class="pill ${labeled.length ? "pill-purple" : "pill-muted"}">${labeled.length} Labeled (SSD/NVMe/Tier)</span>
        </div>
        ${pooled.length ? `<div class="muted mono" style="margin-top:5px;">Pools: ${pooled.map((p) => `${esc(p.id)} (:${p.port}, ${p.disk_count} drives${p.live_labels && p.live_labels !== "-" ? `, LABELS=${esc(p.live_labels)}` : ""})`).join(" • ")}</div>` : ""}
      `;

      const csSel = $("#cs-labels-select");
      const sortedCfgs = [...localCfgs].sort((a, b) => ((b.is_pooled ? 1 : 0) - (a.is_pooled ? 1 : 0)) || ((a.port || 0) - (b.port || 0)));
      setSelectOptionsPreserving(
        csSel,
        sortedCfgs.map((c) => ({
          value: c.id,
          label: `${c.id} (:${c.port ?? "?"} • ${c.disk_count}d${c.is_pooled ? " POOL" : ""} • Labels: ${c.live_labels || "-"})`,
        })),
        "No local chunkserver configs found"
      );
    } else {
      scCard.classList.add("hidden");
    }

    const q = state.mgmtSearch.trim().toLowerCase();
    const managed = (snap.drives || []).filter((d) => {
      if (!q) return true;
      return [d.dev, d.model, d.serial, d.mfs_id, d.mfs?.cs_id, d.mfs?.labels, d.mfs?.port, d.primary_mount, d.sas?.phy].join(" ").toLowerCase().includes(q);
    });

    $("#mgmt-table-body").innerHTML = managed.map((d) => {
      const csId = d.mfs?.cs_id || d.mfs?.id || "";
      const mp = d.mfs?.mount_path || d.primary_mount || "";
      const mfsBtns = d.is_mfs ? `
        ${!d.is_evacuating ? `<button class="btn btn-sm btn-warn" onclick="window.__ddEvacuate('${esc(d.mfs.id)}','${esc(d.dev)}','${esc(csId)}','${esc(mp)}')">Evacuate</button>` : ""}
        ${d.is_evacuating ? `<button class="btn btn-sm ${d.mfs.rem_status === "READY" ? "btn-ok" : ""}" onclick="window.__ddRetire('${esc(d.mfs.id)}','${esc(csId)}','${esc(mp)}')">Retire${d.mfs.rem_status === "READY" ? " (READY)" : ""}</button>` : ""}
        <button class="btn btn-sm" onclick="window.__ddCsCtl('${esc(csId)}','reload')">Reload CS</button>
      ` : (!d.is_system && d.primary_mount ? `<button class="btn btn-sm btn-warn" onclick="window.__ddUnmount('${esc(d.primary_mount)}','${esc(d.dev)}')">Unmount</button>` : "");

      return `
        <tr>
          <td>${statusPill(d.health_status)}</td>
          <td>
            <b class="mono">/dev/${esc(d.dev)}</b> ${mediaPill(d)} <span class="muted">${fmtBytes(d.size_bytes)}</span><br/>
            <span class="muted">${esc(d.model)} • ${esc(d.serial || "—")}</span>
          </td>
          <td class="mono">
            ${mfsRolePills(d)}<br/>
            <span class="muted">${esc(mp || "unmounted")}</span>
          </td>
          <td>${tempHtml(d)} / ${heliumHtml(d)}</td>
          <td class="mono">${d.is_mfs ? `${esc(d.mfs.status || "ok")}${d.is_evacuating ? `<br/><span class="muted">${esc(d.mfs.rem_status)} (${d.mfs.rem_chunks.toLocaleString()} ch)</span>` : ""}` : '<span class="muted">—</span>'}</td>
          <td class="mono muted">${d.sas ? `${esc(d.sas.expander)}<br/>${esc(d.sas.phy)}` : "Direct"}</td>
          <td class="right"><div class="row-gap" style="justify-content:flex-end;">
            <button class="btn btn-sm" onclick="window.__ddOpenDrawer('${esc(d.dev)}')">Details</button>
            ${mfsBtns}
          </div></td>
        </tr>
      `;
    }).join("");
  }

  // --- Tab 3: SAS Topology ---
  function renderTopology() {
    const snap = state.snap;
    const box = $("#sas-expanders-container");
    if (!snap?.sas?.available) {
      box.innerHTML = `<div class="card muted">No SAS HBA / expanders detected on this host.</div>`;
      return;
    }
    const devMap = new Map(snap.drives.map((d) => [d.dev, d]));
    box.innerHTML = snap.sas.expanders.map((exp) => {
      const items = exp.phys.filter((p) => p.devs.length || p.uplinks.length || p.invalid_dword > 0 || p.sync_loss > 0);
      return `
        <div class="card">
          <div class="card-header">
            <div>
              <h2>${esc(exp.name)}</h2>
              <span class="muted">${exp.drive_count} attached drives • ${exp.phys_active} / ${exp.phys_total} active PHYs</span>
            </div>
          </div>
          ${items.map((p) => {
            const attached = p.uplinks.length
              ? `<span class="pill pill-purple">Uplink → ${esc(p.uplinks.join(", "))}</span>`
              : p.devs.map((dv) => {
                  const full = devMap.get(dv.dev);
                  return `<span class="mono clickable" onclick="window.__ddOpenDrawer('${esc(dv.dev)}')"><b>/dev/${esc(dv.dev)}</b> ${full ? esc(full.serial || full.model) : ""} ${full ? statusPill(full.health_status) : ""}</span>`;
                }).join(" ");
            return `
              <div class="phy-chip ${p.sync_loss > 5 || p.invalid_dword > 10000 ? "err" : ""}">
                <div>
                  <span class="mono"><b>${esc(p.phy)}</b></span>
                  <span class="muted">(${esc(p.lane_group)} • ${esc(p.linkrate)})</span><br/>
                  ${attached || '<span class="muted">Unattached</span>'}
                </div>
                <div class="mono right muted">
                  dw: ${p.invalid_dword.toLocaleString()}<br/>
                  sync: ${p.sync_loss}
                </div>
              </div>
            `;
          }).join("")}
        </div>
      `;
    }).join("");
  }

  // --- Drawer ---
  function openDrawer(dev) {
    state.drawerDev = dev;
    const drv = state.snap?.drives?.find((x) => x.dev === dev);
    if (!drv) return;
    $("#drawer-backdrop").classList.remove("hidden");
    $("#drive-drawer").classList.remove("hidden");
    renderDrawer(drv, true);
  }

  function closeDrawer() {
    state.drawerDev = null;
    $("#drawer-backdrop").classList.add("hidden");
    $("#drive-drawer").classList.add("hidden");
  }

  function renderDrawer(d, resetSmartRaw) {
    $("#drawer-title").textContent = `/dev/${d.dev} — ${d.model}`;
    $("#drawer-sub").textContent = `Serial: ${d.serial || "N/A"} • ${fmtBytes(d.size_bytes)} • ${d.tran.toUpperCase()} (${d.log_sec}B sectors)`;

    const body = $("#drawer-body");
    const existingRaw = !resetSmartRaw ? ($("#drawer-smart-raw")?.textContent || "") : "";
    const reasonsHtml = d.health_reasons?.length
      ? `<div class="alert-banner ${d.health_status === "critical" ? "alert-crit" : "alert-warn"}">${d.health_reasons.map(esc).join("<br/>")}</div>`
      : "";

    body.innerHTML = `
      <div class="row-gap" style="margin-bottom:10px;">
        ${statusPill(d.health_status)}
        ${mediaPill(d)}
        ${mfsRolePills(d)}
        ${d.is_evacuating ? `<span class="pill pill-warn">Evacuating (${esc(d.mfs.rem_status)})</span>` : ""}
        ${heliumHtml(d)}
        ${tempHtml(d)}
      </div>
      ${reasonsHtml}
      <div class="detail-kv">
        <div class="k">By-ID Symlink</div><div class="mono">${esc(d.by_id || "—")}</div>
        <div class="k">Firmware / SG Node</div><div class="mono">${esc(d.firmware_rev || "—")}${d.sg_dev ? ` • ${esc(d.sg_dev)}` : ""}</div>
        <div class="k">Mount Path</div><div class="mono">${esc(d.mfs?.mount_path || d.primary_mount || "Unmounted")}</div>
        <div class="k">Filesystem</div><div class="mono">${esc(d.fstype || "None")} ${d.label ? `(${esc(d.label)})` : ""}</div>
        <div class="k">Physical Bay</div><div class="mono">${d.sas ? `${esc(d.sas.expander)} • ${esc(d.sas.phy)} (${esc(d.sas.linkrate)})${d.sas.bay ? ` • bay ${esc(d.sas.bay)}` : ""}` : "Direct SATA / NVMe"}</div>
        <div class="k">Live Throughput</div><div class="mono">Read ${d.io_display.read_mbs} MB/s • Write ${d.io_display.write_mbs} MB/s</div>
        <div class="k">SMART Summary</div><div>${smartSummary(d.smart)}</div>
        ${d.is_mfs ? `<div class="k">MooseFS Chunks</div><div class="mono">${(d.mfs.chunks || 0).toLocaleString()} chunks • Last err: ${esc(d.mfs.last_error || "none")} • Fsync: ${d.mfs.fsync ? "ON" : "OFF"}</div>` : ""}
      </div>
      <div class="row-gap" style="margin-bottom:12px;">
        <button class="btn btn-sm btn-accent" id="btn-drawer-smart">Poll Live smartctl -a</button>
        <button class="btn btn-sm" id="btn-drawer-selftest">Run Short SMART Test</button>
        ${d.is_mfs && !d.is_evacuating ? `<button class="btn btn-sm btn-warn" onclick="window.__ddEvacuate('${esc(d.mfs.id)}','${esc(d.dev)}','${esc(d.mfs.cs_id || d.mfs.id)}','${esc(d.mfs.mount_path || '')}')">Evacuate Drive</button>` : ""}
        ${d.is_mfs && d.is_evacuating ? `<button class="btn btn-sm btn-ok" onclick="window.__ddRetire('${esc(d.mfs.id)}','${esc(d.mfs.cs_id || d.mfs.id)}','${esc(d.mfs.mount_path || '')}')">Retire Drive</button>` : ""}
        ${!d.is_mfs && !d.is_system ? `<button class="btn btn-sm btn-accent" onclick="window.__ddOpenAddModal('${esc(d.dev)}')">Add / Mount Drive...</button>` : ""}
      </div>
      <h3 style="margin:6px 0 4px;font-size:13px;">Full SMART Report</h3>
      <pre id="drawer-smart-raw" class="log-box tall">${esc(existingRaw || "Click 'Poll Live smartctl -a' to fetch complete attribute table & error log.")}</pre>
    `;

    $("#btn-drawer-smart").onclick = async () => {
      $("#drawer-smart-raw").textContent = "Polling smartctl -a (authenticate via pkexec if prompted)...";
      const res = await fetch(`/api/smart/detail?device=${encodeURIComponent(d.path)}&live=1`).then((r) => r.json());
      $("#drawer-smart-raw").textContent = res.ok ? (res.raw || "(empty)") : `ERROR: ${res.message}`;
    };
    $("#btn-drawer-selftest").onclick = async () => {
      const res = await postJson("/api/smart/selftest", { device: d.path, test_type: "short" });
      $("#drawer-smart-raw").textContent = `${res.message}\n\n${res.output || ""}`;
    };
  }

  // --- Add Drive Wizard Modal ---
  let _addModalDrive = null;

  function openAddModal(dev) {
    const snap = state.snap;
    const d = snap?.drives?.find((x) => x.dev === dev);
    if (!d) return;
    _addModalDrive = d;
    const isMfs = snap.mode_effective === "moosefs";
    const isNvme = d.media_type === "nvme";
    const isSsd = d.media_type === "ssd";
    const isSolidState = isNvme || isSsd;
    const form = $("#add-drive-form");

    $("#add-modal-title").textContent = `Add Drive — /dev/${d.dev}`;
    $("#add-modal-sub").textContent = `${d.model} • ${fmtBytes(d.size_bytes)} • ${d.tran.toUpperCase()} (${(d.media_type || "hdd").toUpperCase()}) • Serial: ${d.serial || "N/A"}`;
    form.device.value = d.path;
    form.target.value = isMfs ? "moosefs" : "standalone";
    form.target.querySelector('option[value="moosefs"]').disabled = !isMfs;
    form.action.value = d.is_blank ? "format" : "adopt";
    form.cs_mode.value = "dedicated";
    form.pool_name.value = isNvme ? "nvme-pool" : (isSsd ? "ssd-pool" : "hdd-pool");
    form.drive_id.value = d.suggested_name;
    form.port.value = snap.moosefs?.next_free_port || 9584;
    const sfx = (d.serial || d.dev).replace(/[^A-Za-z0-9]/g, "").slice(-8);
    form.label.value = (isMfs ? `MFS_${sfx}` : `DRV_${sfx}`).slice(0, 12);
    form.mount_path.value = d.primary_mount || (isMfs ? `${snap.config.mfs_mount_base}/${d.suggested_name}` : `/mnt/${d.suggested_name}`);
    form.mfs_client_mount.value = snap.config?.mfs_client_mount || "/mnt/mfs";

    // Populate existing chunkservers dropdown (pooled & labeled first!)
    const localCfgs = Object.values(snap.moosefs?.local_configs || {});
    localCfgs.sort((a, b) => {
      const aMatch = (isNvme && (a.live_labels || "").includes("N")) || (isSsd && (a.live_labels || "").includes("S"));
      const bMatch = (isNvme && (b.live_labels || "").includes("N")) || (isSsd && (b.live_labels || "").includes("S"));
      return (bMatch - aMatch) || ((b.is_pooled ? 1 : 0) - (a.is_pooled ? 1 : 0)) || ((a.port || 0) - (b.port || 0));
    });
    setSelectOptionsPreserving(
      $("#add-pool-cs-select"),
      localCfgs.map((c) => ({
        value: c.id,
        label: `${c.id} (:${c.port ?? "?"} • ${c.disk_count} drive${c.disk_count === 1 ? "" : "s"}${c.is_pooled ? " POOL" : ""} • Labels: ${c.live_labels || "-"})`,
      })),
      "No existing chunkservers found"
    );

    // Media badge & smart SSD/NVMe storage class defaults
    const mBadge = $("#add-media-badge");
    if (isNvme) {
      mBadge.className = "pill pill-purple";
      mBadge.textContent = "NVMe SSD Detected";
      form.labels.value = "N";
      form.sclass_create.checked = true;
      form.sclass_name.value = "nvme";
      form.sclass_keep.value = "N";
    } else if (isSsd) {
      mBadge.className = "pill pill-ok";
      mBadge.textContent = "SATA/SAS SSD Detected";
      form.labels.value = "S";
      form.sclass_create.checked = true;
      form.sclass_name.value = "ssd";
      form.sclass_keep.value = "S";
    } else {
      mBadge.className = "pill pill-muted";
      mBadge.textContent = "Spinning HDD";
      form.labels.value = "";
      form.sclass_create.checked = false;
      form.sclass_name.value = "";
      form.sclass_keep.value = "";
    }
    form.sclass_mode.value = "strict";

    $("#add-confirm-input").value = "";
    $("#add-output").classList.add("hidden");
    $("#add-output").textContent = "";

    updateAddModalVisibility();
    $("#add-modal").classList.remove("hidden");
    $("#drawer-backdrop").classList.remove("hidden");
  }

  function updateAddModalVisibility() {
    const form = $("#add-drive-form");
    const isMfs = form.target.value === "moosefs";
    const isFormat = form.action.value === "format";
    const csMode = form.cs_mode.value;
    const isPoolExisting = isMfs && csMode === "pool-existing";
    const isPoolNew = isMfs && csMode === "pool-new";
    const sclassOn = isMfs && form.sclass_create.checked;

    $$(".mfs-only-field").forEach((el) => el.classList.toggle("hidden", !isMfs));
    $$(".mfs-new-cs-field").forEach((el) => el.classList.toggle("hidden", !isMfs || isPoolExisting));
    $("#wrap-pool-existing").classList.toggle("hidden", !isPoolExisting);
    $("#wrap-pool-new").classList.toggle("hidden", !isPoolNew);
    $$(".sclass-sub-field").forEach((el) => el.classList.toggle("hidden", !sclassOn));

    $("#wrap-fstype").classList.toggle("hidden", !isFormat);
    $("#wrap-label").classList.toggle("hidden", !isFormat);
    $("#wrap-confirm-format").classList.toggle("hidden", !isFormat);

    // Helpful pool mixing guidance for SSD/NVMe drives
    const hintEl = $("#add-pool-hint");
    if (isPoolExisting && _addModalDrive) {
      const selId = form.pool_cs_id.value;
      const targetCs = state.snap?.moosefs?.local_configs?.[selId];
      const lbls = targetCs?.live_labels && targetCs.live_labels !== "-" ? targetCs.live_labels : "";
      if ((_addModalDrive.media_type === "ssd" || _addModalDrive.media_type === "nvme") && !lbls) {
        hintEl.innerHTML = `<span style="color:#fbbf24">Note: '${esc(selId)}' currently has no LABELS (likely HDD). MooseFS labels apply per-chunkserver — to isolate this SSD/NVMe into its own storage class, use <b>Dedicated</b>, <b>New Pool (ssd-pool/nvme-pool)</b>, or an SSD/NVMe-labeled chunkserver.</span>`;
      } else if (targetCs) {
        hintEl.textContent = `Appends mount path to ${targetCs.hdd_cfg} and reloads chunkserver :${targetCs.port} with zero downtime for existing drives.`;
      } else {
        hintEl.textContent = "";
      }
    } else {
      hintEl.textContent = "";
    }
  }

  function closeAddModal() {
    $("#add-modal").classList.add("hidden");
    if (!state.drawerDev) $("#drawer-backdrop").classList.add("hidden");
  }

  async function submitAddDrive(dryRun) {
    const form = $("#add-drive-form");
    const devShort = form.device.value.split("/").pop();
    if (!dryRun && form.action.value === "format") {
      if ($("#add-confirm-input").value.trim() !== devShort) {
        alert(`Safety check: type "${devShort}" in the confirmation box before formatting.`);
        return;
      }
    }
    const payload = {
      device: form.device.value,
      target: form.target.value,
      action: form.action.value,
      cs_mode: form.cs_mode.value,
      pool_cs_id: form.pool_cs_id.value,
      pool_name: form.pool_name.value.trim(),
      labels: form.labels.value.trim(),
      sclass_create: form.sclass_create.checked,
      sclass_name: form.sclass_name.value.trim(),
      sclass_keep: form.sclass_keep.value.trim(),
      sclass_mode: form.sclass_mode.value,
      mfs_client_mount: form.mfs_client_mount.value.trim(),
      fstype: form.fstype.value,
      label: form.label.value,
      drive_id: form.drive_id.value,
      mount_path: form.mount_path.value,
      port: form.port.value,
      leave_space: form.leave_space.value,
      fsync: form.fsync.checked,
      add_fstab: form.add_fstab.checked,
      dry_run: dryRun,
    };
    const outEl = $("#add-output");
    outEl.classList.remove("hidden");
    outEl.textContent = dryRun ? "Generating dry-run preview..." : "Executing (authenticate via pkexec if prompted)...";
    const res = await postJson("/api/actions/add-drive", payload);
    outEl.textContent = formatActionResult(res);
  }

  // --- Create Storage Class Modal ---
  function openSclassModal() {
    $("#sc-mount").value = state.snap?.config?.mfs_client_mount || "/mnt/mfs";
    $("#sclass-output").classList.add("hidden");
    $("#sclass-output").textContent = "";
    $("#sclass-modal").classList.remove("hidden");
    $("#drawer-backdrop").classList.remove("hidden");
  }
  function closeSclassModal() {
    $("#sclass-modal").classList.add("hidden");
    if (!state.drawerDev) $("#drawer-backdrop").classList.add("hidden");
  }
  async function submitSclass(dryRun) {
    const f = $("#sclass-form");
    const out = $("#sclass-output");
    out.classList.remove("hidden");
    out.textContent = dryRun ? "Generating dry-run preview..." : "Creating storage class (authenticate via pkexec if prompted)...";
    const res = await postJson("/api/actions/sclass", {
      action: "create",
      name: f.name.value.trim(),
      keep_expr: f.keep_expr.value.trim(),
      labels_mode: f.labels_mode.value,
      mfs_client_mount: f.mfs_client_mount.value.trim(),
      desc: f.desc.value.trim(),
      dry_run: dryRun,
    });
    out.textContent = formatActionResult(res);
  }

  // --- Confirmation Modal (Evacuate / Retire / Unmount) ---
  async function openConfirmModal({ title, desc, token, endpoint, payload }) {
    state.confirmAction = { token, endpoint, payload };
    $("#confirm-title").textContent = title;
    $("#confirm-desc").textContent = desc;
    $("#confirm-prompt-label").innerHTML = `Type <b>${esc(token)}</b> to confirm:`;
    $("#confirm-token-input").value = "";
    $("#confirm-output").classList.add("hidden");
    $("#confirm-plan").textContent = "Computing dry-run plan...";
    $("#confirm-modal").classList.remove("hidden");
    $("#drawer-backdrop").classList.remove("hidden");

    const preview = await postJson(endpoint, { ...payload, dry_run: true });
    $("#confirm-plan").textContent = formatActionResult(preview);
  }

  function closeConfirmModal() {
    $("#confirm-modal").classList.add("hidden");
    if (!state.drawerDev) $("#drawer-backdrop").classList.add("hidden");
  }

  function formatActionResult(res) {
    const lines = [res.ok ? `[OK] ${res.message}` : `[ERROR] ${res.message}`];
    if (Array.isArray(res.plan)) {
      lines.push("\nPlanned Steps:");
      res.plan.forEach((s, i) => lines.push(`  ${i + 1}. ${s}`));
    }
    if (res.preflight) {
      lines.push(`\nSMART Pre-flight: health=${res.preflight.health}, bad_sectors=${res.preflight.bad_sectors}, helium=${res.preflight.helium ?? "N/A"}`);
    }
    if (Array.isArray(res.logs) && res.logs.length) {
      lines.push("\nExecution Log:\n" + res.logs.join("\n"));
    }
    if (res.output) lines.push("\n" + res.output);
    if (res.stderr) lines.push("\nSTDERR: " + res.stderr);
    return lines.join("\n");
  }

  async function postJson(url, body) {
    const r = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    return r.json();
  }

  // --- Tab 4: Firmware & SAS Tools + Live Streaming Console ---
  function switchFwOp(op) {
    state.fwOp = op;
    $$("#fw-op-tabs .chip").forEach((b) => b.classList.toggle("active", b.dataset.fwop === op));
    $$(".fw-panel").forEach((p) => p.classList.toggle("active", p.id === `fw-panel-${op}`));
  }

  function updateFwTokens() {
    const hbaCtrl = $("#fw-hba-select")?.value || "0";
    $("#fw-hba-token-lbl").textContent = `FLASH-HBA-${hbaCtrl}`;
    $("#fw-hba-confirm").placeholder = `FLASH-HBA-${hbaCtrl}`;

    const sg = ($("#fw-exp-select")?.value || "/dev/sg").split("/").pop();
    $("#fw-exp-token-lbl").textContent = `FLASH-${sg}`;
    $("#fw-exp-confirm").placeholder = `FLASH-${sg}`;

    const drv = ($("#fw-drv-select")?.value || "/dev/sda").split("/").pop();
    $("#fw-drv-token-lbl").textContent = `FLASH-${drv}`;
    $("#fw-drv-confirm").placeholder = `FLASH-${drv}`;

    const sgf = ($("#fw-sgf-select")?.value || "/dev/sda").split("/").pop();
    $("#fw-sgf-token-lbl").textContent = `FORMAT-${sgf}`;
    $("#fw-sgf-confirm").placeholder = `FORMAT-${sgf}`;
  }

  function setSelectOptionsPreserving(sel, items, emptyLabel) {
    if (!sel) return;
    const prev = sel.value;
    if (!items.length) {
      sel.innerHTML = `<option value="">${esc(emptyLabel)}</option>`;
      return;
    }
    sel.innerHTML = items.map((it) => `<option value="${esc(it.value)}">${esc(it.label)}</option>`).join("");
    if (items.some((it) => it.value === prev)) sel.value = prev;
  }

  function renderFirmwareTab() {
    const snap = state.snap;
    const fw = snap?.firmware;
    if (!fw) return;

    // Evacuation safety banner
    const evacWarn = $("#fw-evac-warning");
    if (snap.counts?.evacuating > 0) {
      evacWarn.classList.remove("hidden");
      evacWarn.innerHTML = `<strong>Active MooseFS Evacuation Detected (${snap.counts.evacuating} drive):</strong> Flashing a SAS HBA or SAS Expander will reset SAS links and interrupt chunk replication! Read-only inspections are safe; defer HBA/Expander firmware writes until evacuation completes.`;
    } else {
      evacWarn.classList.add("hidden");
    }

    // HBAs
    const hbaBox = $("#fw-hba-list");
    if (!fw.hbas?.length) {
      hbaBox.innerHTML = `<div class="muted">No SAS / RAID HBA controllers detected via /sys/class/scsi_host. (SATA/NVMe firmware tools below still work!)</div>`;
    } else {
      hbaBox.innerHTML = fw.hbas.map((h) => `
        <div class="fw-hw-item">
          <div class="fw-hw-top">
            <div>
              <strong class="mono">${esc(h.host)} — ${esc(h.board_name || h.product || "SAS HBA")}</strong>
              <span class="pill pill-accent">${esc(h.driver)}</span>
              ${h.active_mode ? `<span class="pill pill-ok">${esc(h.active_mode)}</span>` : ""}
              <div class="muted">${esc(h.pci_desc || h.pci_bdf || "")}</div>
            </div>
            <div class="row-gap">
              <span class="pill pill-purple">FW ${esc(h.version_fw || "—")}</span>
              <span class="pill pill-muted">BIOS ${esc(h.version_bios || "—")}</span>
            </div>
          </div>
          <div class="fw-hw-grid mono">
            <div><div class="k">Chip / Product</div>${esc(h.product || "—")}</div>
            <div><div class="k">Assembly / Tracer</div>${esc(h.board_assembly || "—")} ${h.board_tracer ? `/ ${esc(h.board_tracer)}` : ""}</div>
            <div><div class="k">SAS Address</div>${esc(h.sas_address || "—")}</div>
            <div><div class="k">MPI / NVData</div>${esc(h.version_mpi || "—")} / ${esc(h.version_nvdata || "—")}</div>
            <div><div class="k">PCI BDF / Disks</div>${esc(h.pci_bdf || "—")} • ${h.attached_disks} disks</div>
            <div><div class="k">Recommended Tool</div><span style="color:#93c5fd">${esc(h.recommended_tool)}</span></div>
          </div>
        </div>
      `).join("");
    }

    // Expanders
    const expBox = $("#fw-expander-list");
    if (!fw.expanders?.length) {
      expBox.innerHTML = `<div class="muted">No SAS Expanders or SES Enclosures detected.</div>`;
    } else {
      expBox.innerHTML = fw.expanders.map((e) => `
        <div class="fw-hw-item">
          <div class="fw-hw-top">
            <div>
              <strong class="mono">${esc(e.name)}</strong>
              <span class="pill pill-ok">FW ${esc(e.firmware_rev || "—")}</span>
              ${e.sg_dev ? `<span class="pill pill-accent mono">${esc(e.sg_dev)}</span>` : ""}
              <div class="muted">${esc(e.vendor)} ${esc(e.product)}${e.component_vendor ? ` (${esc(e.component_vendor)} ${esc(e.component_id)} r${esc(e.component_rev)})` : ""}</div>
            </div>
            <div class="row-gap">
              ${e.sg_dev ? `<button class="btn btn-sm" onclick="window.__ddInspectSes('${esc(e.sg_dev)}')">Inspect SES</button>` : ""}
              ${e.sg_dev ? `<button class="btn btn-sm btn-warn" onclick="window.__ddLoadExpFlash('${esc(e.sg_dev)}')">Flash...</button>` : ""}
            </div>
          </div>
          <div class="fw-hw-grid mono">
            <div><div class="k">SAS Address</div>${esc(e.sas_address || "—")}</div>
            <div><div class="k">SCSI Enclosure</div>${esc(e.enclosure_id || "—")}</div>
            <div><div class="k">Attached Disks</div>${e.attached_disks} drives</div>
            <div><div class="k">Update Method</div>${esc(e.flash_method)}</div>
          </div>
        </div>
      `).join("");
    }

    // Tools matrix
    const tools = fw.tools || [];
    $("#fw-tools-chips").innerHTML = tools.map((t) => `
      <div class="tool-chip ${t.installed ? "installed" : ""}" title="${esc(t.path || t.role)}">
        <div>
          <div class="t-name">${esc(t.resolved_bin || t.bin)}</div>
          <div class="t-role">${esc(t.role)}</div>
        </div>
        <span class="pill ${t.installed ? "pill-ok" : "pill-muted"}">${t.installed ? "READY" : "MISSING"}</span>
      </div>
    `).join("");

    $("#fw-tools-hints").innerHTML = `
      <div class="table-wrap">
        <table class="data-table">
          <thead><tr><th>Tool</th><th>Status</th><th>Arch / CachyOS</th><th>Debian / Ubuntu</th><th>Fedora / RHEL</th></tr></thead>
          <tbody>
            ${tools.map((t) => `
              <tr>
                <td class="mono"><b>${esc(t.bin)}</b></td>
                <td>${t.installed ? `<span class="pill pill-ok">Installed</span>` : `<span class="pill pill-warn">Missing</span>`}</td>
                <td class="mono muted">${esc(t.pkg_arch)}</td>
                <td class="mono muted">${esc(t.pkg_deb)}</td>
                <td class="mono muted">${esc(t.pkg_rpm)}</td>
              </tr>
            `).join("")}
          </tbody>
        </table>
      </div>
    `;

    // Populate dropdowns preserving current user selection
    const hbaItems = (fw.hbas || []).map((h) => ({
      value: String(h.controller_index),
      label: `#${h.controller_index} (${h.host}) — ${h.board_name || h.product} [FW ${h.version_fw || "?"}]`,
    }));
    setSelectOptionsPreserving($("#fw-hba-select"), hbaItems.length ? hbaItems : [{ value: "0", label: "#0 — Default Controller 0" }], "No HBAs");

    const expItems = (fw.expanders || []).filter((e) => e.sg_dev).map((e) => ({
      value: e.sg_dev,
      label: `${e.sg_dev} — ${e.name} (${e.vendor} ${e.product}, FW ${e.firmware_rev || "?"})`,
    }));
    setSelectOptionsPreserving($("#fw-ses-select"), expItems, "No SES enclosures (/dev/sg*) detected");
    setSelectOptionsPreserving($("#fw-exp-select"), expItems, "No flashable SES enclosures (/dev/sg*) detected");

    const drives = snap.drives || [];
    const drvItems = drives.map((d) => ({
      value: d.path,
      label: `/dev/${d.dev} — ${d.model} [FW ${d.firmware_rev || "?"}] (${d.tran.toUpperCase()}${d.primary_mount ? ", MOUNTED" : ", unmounted"})`,
    }));
    setSelectOptionsPreserving($("#fw-drv-select"), drvItems, "No drives found");

    const sgfDrives = [...drives]
      .filter((d) => !d.is_system && !d.mountpoints.length)
      .sort((a, b) => (b.sector_unsupported ? 1 : 0) - (a.sector_unsupported ? 1 : 0));
    const sgfItems = sgfDrives.map((d) => ({
      value: d.path,
      label: `/dev/${d.dev} — ${d.model} (${d.log_sec}B sectors${d.sector_unsupported ? " — NEEDS 512B REFORMAT" : ""})`,
    }));
    setSelectOptionsPreserving($("#fw-sgf-select"), sgfItems, "No unmounted non-OS drives available");

    updateFwTokens();
    renderFwDrivesTable(drives);
  }

  function renderFwDrivesTable(drives) {
    const q = state.fwDriveSearch.trim().toLowerCase();
    const filtered = drives.filter((d) => {
      if (!q) return true;
      return [d.dev, d.model, d.serial, d.firmware_rev, d.sg_dev, d.tran, `${d.log_sec}b`].join(" ").toLowerCase().includes(q);
    });
    $("#fw-drives-table-body").innerHTML = filtered.map((d) => `
      <tr>
        <td class="mono"><b>/dev/${esc(d.dev)}</b><br/><span class="muted">${fmtBytes(d.size_bytes)}</span></td>
        <td>${esc(d.model)}<br/><span class="mono muted">${esc(d.serial || "—")}</span></td>
        <td><span class="pill pill-muted">${esc(d.tran.toUpperCase())}</span></td>
        <td class="mono"><span class="pill pill-accent">${esc(d.firmware_rev || "—")}</span></td>
        <td class="mono muted">${esc(d.sg_dev || "—")}</td>
        <td class="mono">${d.sector_unsupported ? `<span class="pill pill-crit">${d.log_sec}B / ${d.phy_sec}B</span>` : `${d.log_sec}B / ${d.phy_sec}B`}</td>
        <td>${d.is_system ? '<span class="pill pill-purple">SYSTEM</span>' : d.primary_mount ? '<span class="pill pill-muted">Mounted</span>' : '<span class="pill pill-ok">Unmounted</span>'}</td>
        <td class="right"><div class="row-gap" style="justify-content:flex-end;">
          <button class="btn btn-sm" onclick="window.__ddLoadDriveFlash('${esc(d.path)}')">Flash FW...</button>
          ${!d.is_system && !d.mountpoints.length ? `<button class="btn btn-sm ${d.sector_unsupported ? "btn-warn" : ""}" onclick="window.__ddOpenSgFormat('${esc(d.path)}')">sg_format</button>` : ""}
        </div></td>
      </tr>
    `).join("");
  }

  function classifyConsoleLine(text) {
    const t = text.trim();
    if (t.startsWith("$ ")) return "con-cmd";
    if (t.startsWith("=== ") || t.startsWith("--- ")) return "con-head";
    if (t.includes("[ERROR]") || t.includes("[REFUSED]") || t.includes("[TIMEOUT]") || t.includes("[AUTH]")) return "con-err";
    if (t.includes("[WARNING]")) return "con-warn";
    if (t.includes("[DRY-RUN]")) return "con-dry";
    if (t.includes("Completed") || t.includes("Complete") || t.includes("[OK]") || t.includes("[INFO]")) return "con-ok";
    return "";
  }

  function appendConsoleDomLine(ts, text) {
    const box = $("#console-output");
    const row = document.createElement("div");
    row.className = "con-line";
    const cls = classifyConsoleLine(text);
    row.innerHTML = `<span class="con-ts">${esc(ts)}</span><span class="con-txt ${cls}">${esc(text)}</span>`;
    box.appendChild(row);
    if ($("#console-autoscroll").checked) {
      box.scrollTop = box.scrollHeight;
    }
  }

  function renderConsoleHeader() {
    const meta = state.activeJobMeta;
    const pill = $("#console-status-pill");
    const stopBtn = $("#btn-console-stop");
    const navBadge = $("#fw-running-badge");
    const anyRunning = state.fwJobs.some((j) => j.status === "running") || meta?.status === "running";
    navBadge.classList.toggle("hidden", !anyRunning);

    if (!meta) {
      $("#console-job-title").textContent = "Live SAS & Firmware Console";
      $("#console-cmd-bar").textContent = "Ready — run any inspection, dry-run preview, or firmware command to stream live stdout/stderr here.";
      pill.className = "pill pill-muted";
      pill.textContent = "IDLE";
      $("#console-timer").textContent = "";
      stopBtn.classList.add("hidden");
      return;
    }

    $("#console-job-title").textContent = meta.title || meta.id;
    $("#console-cmd-bar").textContent = `Job ${meta.id} • helper ${meta.cmd_display || ""}`;
    if (meta.status === "running") {
      pill.className = "pill pill-running";
      pill.textContent = "RUNNING";
      stopBtn.classList.toggle("hidden", !meta.allow_cancel);
    } else if (meta.status === "done") {
      pill.className = "pill pill-ok";
      pill.textContent = `DONE (rc=${meta.rc ?? 0})`;
      stopBtn.classList.add("hidden");
    } else if (meta.status === "cancelled") {
      pill.className = "pill pill-warn";
      pill.textContent = "CANCELLED";
      stopBtn.classList.add("hidden");
    } else {
      pill.className = "pill pill-crit";
      pill.textContent = `FAILED (rc=${meta.rc ?? 1})`;
      stopBtn.classList.add("hidden");
    }

    if (state.consoleTimerHandle) clearInterval(state.consoleTimerHandle);
    if (meta.status === "running" && meta.started_at) {
      const tick = () => {
        const elapsed = Math.max(0, Math.floor(Date.now() / 1000 - meta.started_at));
        $("#console-timer").textContent = `${elapsed}s`;
      };
      tick();
      state.consoleTimerHandle = setInterval(tick, 1000);
    } else if (meta.finished_at && meta.started_at) {
      $("#console-timer").textContent = `${(meta.finished_at - meta.started_at).toFixed(1)}s`;
    } else {
      $("#console-timer").textContent = "";
    }
  }

  async function refreshConsoleJobs() {
    try {
      const res = await fetch("/api/firmware/jobs").then((r) => r.json());
      if (!res.ok) return;
      state.fwJobs = res.jobs || [];
      const sel = $("#console-job-history");
      if (!state.fwJobs.length) {
        sel.innerHTML = `<option value="">Recent jobs (none)</option>`;
      } else {
        sel.innerHTML = state.fwJobs.map((j) =>
          `<option value="${esc(j.id)}">[${esc(j.status.toUpperCase())}] ${esc(j.title)} (${j.line_count} ln)</option>`
        ).join("");
        if (state.activeJobId && state.fwJobs.some((j) => j.id === state.activeJobId)) {
          sel.value = state.activeJobId;
        }
      }
      renderConsoleHeader();
    } catch (e) { console.error(e); }
  }

  async function loadConsoleJob(jobId) {
    if (!jobId) return;
    const res = await fetch(`/api/firmware/jobs/${encodeURIComponent(jobId)}`).then((r) => r.json());
    if (!res.ok || !res.job) return;
    state.activeJobId = res.job.id;
    state.activeJobMeta = res.job;
    state.activeJobLines = res.job.lines || [];
    const box = $("#console-output");
    box.innerHTML = "";
    state.activeJobLines.forEach((ln) => appendConsoleDomLine(ln.ts, ln.text));
    renderConsoleHeader();
    $("#console-job-history").value = res.job.id;
  }

  async function launchFirmwareJob(payload) {
    const res = await postJson("/api/firmware/run", payload);
    if (!res.ok) {
      alert(res.message || "Failed to start firmware job");
      return;
    }
    state.activeJobId = res.job_id;
    state.activeJobMeta = res.job;
    state.activeJobLines = [];
    $("#console-output").innerHTML = "";
    renderConsoleHeader();
    refreshConsoleJobs();
  }

  async function validateFwFileInput(inputId, metaId) {
    const path = $(`#${inputId}`).value.trim();
    const metaEl = $(`#${metaId}`);
    metaEl.textContent = "Verifying file & computing SHA-256...";
    const res = await postJson("/api/firmware/validate-file", { path });
    if (res.ok) {
      $(`#${inputId}`).value = res.path;
      metaEl.innerHTML = `<span style="color:#34d399">OK:</span> ${esc(res.name)} (${res.size_bytes.toLocaleString()} bytes) • SHA-256: ${esc(res.sha256.slice(0, 24))}…`;
    } else {
      metaEl.innerHTML = `<span style="color:#f87171">${esc(res.message)}</span>`;
    }
  }

  // --- Logs & Settings ---
  async function loadLogs() {
    const data = await fetch("/api/logs").then((r) => r.json());
    $("#log-alerts").textContent = data.alerts?.length ? data.alerts.join("\n") : "(No recent health-monitor alerts)";
    $("#log-kernel").textContent = data.kernel?.length ? data.kernel.join("\n") : "(No kernel disk/HBA errors)";
    $("#log-moosefs").textContent = data.moosefs?.length ? data.moosefs.join("\n") : "(No recent MooseFS warnings)";

    const mfs = state.snap?.moosefs;
    const mbox = $("#missing-files-box");
    if (mfs?.missing_files?.length) {
      mbox.innerHTML = `<div class="alert-banner alert-warn"><strong>Missing / Invalid Chunks (${mfs.missing_files.length}):</strong><br/>` +
        mfs.missing_files.map((f) => `<span class="mono">${esc(f.path)}</span> [chunk ${esc(f.chunk_id)} — ${esc(f.reason)}]`).join("<br/>") + `</div>`;
    } else {
      mbox.innerHTML = "";
    }
  }

  let _settingsLoaded = false;
  function syncSettingsForm(cfg) {
    if (_settingsLoaded || !cfg) return;
    const form = $("#settings-form");
    for (const k of ["mode", "master_host", "mfs_client_mount", "poll_interval_sec", "listen_host", "temp_warn_c", "temp_crit_c", "helium_warn", "helium_crit"]) {
      if (form[k] !== undefined && cfg[k] !== undefined) form[k].value = cfg[k];
    }
    _settingsLoaded = true;
  }

  // --- Global action hooks for inline buttons ---
  window.__ddOpenDrawer = openDrawer;
  window.__ddOpenAddModal = openAddModal;
  window.__ddEvacuate = (driveId, dev, csId = "", mountPath = "") => openConfirmModal({
    title: `Evacuate MooseFS Drive — ${driveId}`,
    desc: `Marks ONLY ${driveId} (/dev/${dev}) with '*' in its chunkserver (${csId || driveId}) and reloads so MooseFS replicates its chunks onto remaining drives.`,
    token: dev,
    endpoint: "/api/actions/evacuate",
    payload: { drive_id: driveId, cs_id: csId, mount_path: mountPath },
  });
  window.__ddRetire = (driveId, csId = "", mountPath = "") => openConfirmModal({
    title: `Retire MooseFS Drive — ${driveId}`,
    desc: `Verifies READY status, removes/reloads if pooled (or stops & archives if dedicated), unmounts, and backs up & comments /etc/fstab.`,
    token: driveId.slice(-8),
    endpoint: "/api/actions/retire",
    payload: { drive_id: driveId, cs_id: csId, mount_path: mountPath },
  });
  window.__ddUnmount = (mountPath, dev) => openConfirmModal({
    title: `Unmount Standalone Drive — /dev/${dev}`,
    desc: `Cleanly unmounts ${mountPath} and comments its /etc/fstab line (with backup).`,
    token: dev,
    endpoint: "/api/actions/unmount",
    payload: { mount_path: mountPath, comment_fstab: true },
  });
  window.__ddCsCtl = async (driveId, action) => {
    const res = await postJson("/api/actions/chunkserver", { drive_id: driveId, action });
    alert(formatActionResult(res));
  };
  window.__ddInspectSes = (sgDev) => {
    switchTab("firmware");
    switchFwOp("inspect");
    if ($("#fw-ses-select")) $("#fw-ses-select").value = sgDev;
    launchFirmwareJob({ action: "expander-ses", sg_dev: sgDev });
  };
  window.__ddLoadExpFlash = (sgDev) => {
    switchTab("firmware");
    switchFwOp("expander");
    if ($("#fw-exp-select")) $("#fw-exp-select").value = sgDev;
    updateFwTokens();
  };
  window.__ddLoadDriveFlash = (devPath) => {
    switchTab("firmware");
    switchFwOp("drive");
    if ($("#fw-drv-select")) $("#fw-drv-select").value = devPath;
    updateFwTokens();
  };
  window.__ddOpenSgFormat = (devPath) => {
    switchTab("firmware");
    switchFwOp("sgformat");
    if ($("#fw-sgf-select")) $("#fw-sgf-select").value = devPath;
    updateFwTokens();
  };

  // --- WebSocket Live Stream ---
  function connectWs() {
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    const ws = new WebSocket(`${proto}//${location.host}/ws`);
    state.ws = ws;
    ws.onopen = () => {
      $("#ws-pill").className = "pill pill-ok";
      $("#ws-pill").textContent = "LIVE";
    };
    ws.onmessage = (ev) => {
      try {
        const msg = JSON.parse(ev.data);
        if (msg.type === "snapshot") {
          state.snap = msg.data;
          renderAll();
        } else if (msg.type === "console_start") {
          if (!state.activeJobId || state.activeJobId === msg.job.id) {
            state.activeJobId = msg.job.id;
            state.activeJobMeta = msg.job;
            state.activeJobLines = [];
            $("#console-output").innerHTML = "";
            renderConsoleHeader();
          }
          refreshConsoleJobs();
        } else if (msg.type === "console_line") {
          if (state.activeJobId === msg.job_id) {
            state.activeJobLines.push({ ts: msg.ts, text: msg.text });
            appendConsoleDomLine(msg.ts, msg.text);
          }
        } else if (msg.type === "console_done") {
          if (state.activeJobId === msg.job_id && state.activeJobMeta) {
            state.activeJobMeta.status = msg.status;
            state.activeJobMeta.rc = msg.rc;
            state.activeJobMeta.ok = msg.ok;
            state.activeJobMeta.finished_at = Date.now() / 1000;
            renderConsoleHeader();
          }
          refreshConsoleJobs();
        }
      } catch (e) { console.error(e); }
    };
    ws.onclose = () => {
      $("#ws-pill").className = "pill pill-warn";
      $("#ws-pill").textContent = "Reconnecting";
      setTimeout(connectWs, 2500);
    };
  }

  // --- Event Wiring ---
  $$("#main-tabs .tab").forEach((btn) => btn.addEventListener("click", () => switchTab(btn.dataset.tab)));
  $$("#dash-filters .chip").forEach((btn) => btn.addEventListener("click", () => {
    state.dashFilter = btn.dataset.filter;
    $$("#dash-filters .chip").forEach((b) => b.classList.toggle("active", b === btn));
    if (state.snap) renderDashboardDrives(state.snap);
  }));
  $("#btn-view-grid").onclick = () => {
    state.dashView = "grid";
    $("#btn-view-grid").classList.add("active");
    $("#btn-view-table").classList.remove("active");
    if (state.snap) renderDashboardDrives(state.snap);
  };
  $("#btn-view-table").onclick = () => {
    state.dashView = "table";
    $("#btn-view-table").classList.add("active");
    $("#btn-view-grid").classList.remove("active");
    if (state.snap) renderDashboardDrives(state.snap);
  };
  $("#dash-search").addEventListener("input", (e) => {
    state.dashSearch = e.target.value;
    if (state.snap) renderDashboardDrives(state.snap);
  });
  $("#mgmt-search").addEventListener("input", (e) => {
    state.mgmtSearch = e.target.value;
    if (state.snap) renderManagementTab(state.snap, state.snap.mode_effective === "moosefs");
  });
  $("#chk-show-usb").addEventListener("change", (e) => {
    state.showUsb = e.target.checked;
    if (state.snap) renderAll();
  });

  $("#btn-kiosk").onclick = () => setKiosk(true);
  $("#btn-exit-kiosk").onclick = () => setKiosk(false);
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      if (!$("#add-modal").classList.contains("hidden")) closeAddModal();
      else if (!$("#sclass-modal").classList.contains("hidden")) closeSclassModal();
      else if (!$("#confirm-modal").classList.contains("hidden")) closeConfirmModal();
      else if (state.drawerDev) closeDrawer();
      else if (document.body.classList.contains("kiosk")) setKiosk(false);
    }
  });

  $("#btn-refresh").onclick = async () => {
    const snap = await fetch("/api/state?refresh=1").then((r) => r.json());
    state.snap = snap;
    renderAll();
  };
  $("#btn-smart-all").onclick = async () => {
    const btn = $("#btn-smart-all");
    btn.disabled = true;
    btn.textContent = "Polling SMART...";
    try {
      const res = await postJson("/api/smart/scan-all", {});
      if (!res.ok) alert(res.message);
    } finally {
      btn.disabled = false;
      btn.textContent = "Poll SMART";
    }
  };
  $("#btn-reload-logs").onclick = loadLogs;

  $("#btn-sas-catch").onclick = async () => {
    const btn = $("#btn-sas-catch");
    const out = $("#sas-catch-results");
    btn.disabled = true;
    btn.textContent = "Sampling 5s...";
    out.textContent = "Sampling all SAS PHYs for 5 seconds...";
    try {
      const res = await fetch("/api/sas/catch?seconds=5").then((r) => r.json());
      if (!res.hits?.length) {
        out.innerHTML = `<span class="pill pill-ok">CLEAN</span> Zero SAS PHY error increments detected during 5-second window.`;
      } else {
        out.innerHTML = res.hits.map((h) => `
          <div class="phy-chip err">
            <div>
              <span class="mono"><b>${esc(h.phy)}</b></span> (${esc(h.parent)} • ${esc(h.linkrate)})
              ${h.uplinks?.length ? `<span class="pill pill-purple">Uplink → ${esc(h.uplinks.join(","))}</span>` : ""}
              ${h.devs?.map((dv) => `<span class="mono">/dev/${esc(dv.dev)}</span>`).join(" ") || ""}
            </div>
            <div class="mono" style="color:#fbbf24">+${h.delta_dword} dword • +${h.delta_sync} sync</div>
          </div>
        `).join("");
      }
    } finally {
      btn.disabled = false;
      btn.textContent = "Run 5-Second Live PHY Catch";
    }
  };

  $("#drawer-close").onclick = closeDrawer;
  $("#drawer-backdrop").onclick = () => { closeAddModal(); closeSclassModal(); closeConfirmModal(); closeDrawer(); };
  $("#add-modal-close").onclick = closeAddModal;
  $("#add-target").onchange = () => {
    updateAddModalVisibility();
    const form = $("#add-drive-form");
    const id = form.drive_id.value;
    form.mount_path.value = form.target.value === "moosefs"
      ? `${state.snap?.config?.mfs_mount_base || "/mnt/mfsdrvs"}/${id}`
      : `/mnt/${id}`;
  };
  $("#add-action").onchange = updateAddModalVisibility;
  $("#add-cs-mode").onchange = updateAddModalVisibility;
  $("#add-pool-cs-select").onchange = updateAddModalVisibility;
  $("#add-sclass-create").onchange = updateAddModalVisibility;
  $$("[data-addlbl]").forEach((btn) => btn.addEventListener("click", () => {
    const val = btn.dataset.addlbl;
    const form = $("#add-drive-form");
    form.labels.value = val;
    if (val === "S") {
      form.sclass_create.checked = true;
      form.sclass_name.value = "ssd";
      form.sclass_keep.value = "S";
    } else if (val === "N") {
      form.sclass_create.checked = true;
      form.sclass_name.value = "nvme";
      form.sclass_keep.value = "N";
    } else if (val === "S,N") {
      form.sclass_create.checked = true;
      form.sclass_name.value = "nvme_ssd";
      form.sclass_keep.value = "N,S";
    } else if (!val) {
      form.sclass_create.checked = false;
    }
    updateAddModalVisibility();
  }));
  $("#btn-add-preview").onclick = () => submitAddDrive(true);
  $("#add-drive-form").addEventListener("submit", (e) => { e.preventDefault(); submitAddDrive(false); });

  // Storage Class modal & Chunkserver Labels form wiring
  $("#btn-open-sclass-modal").onclick = openSclassModal;
  $("#sclass-modal-close").onclick = closeSclassModal;
  $$("[data-scpreset]").forEach((btn) => btn.addEventListener("click", () => {
    const map = {
      "ssd-1": ["ssd", "S", "strict", "SSD storage class (1 copy on label S)"],
      "ssd-2": ["ssd_2cp", "2S", "strict", "SSD redundant storage class (2 copies on label S)"],
      "nvme-1": ["nvme", "N", "strict", "NVMe storage class (1 copy on label N)"],
      "nvme-2": ["nvme_2cp", "2N", "strict", "NVMe redundant storage class (2 copies on label N)"],
    };
    const p = map[btn.dataset.scpreset];
    if (!p) return;
    $("#sc-name").value = p[0];
    $("#sc-keep").value = p[1];
    $("#sc-mode").value = p[2];
    $("#sc-desc").value = p[3];
  }));
  $("#btn-sc-dry").onclick = () => submitSclass(true);
  $("#sclass-form").addEventListener("submit", (e) => { e.preventDefault(); submitSclass(false); });

  $$("[data-cslbl]").forEach((btn) => btn.addEventListener("click", () => {
    $("#cs-labels-input").value = btn.dataset.cslbl;
  }));
  async function submitCsLabels(dryRun) {
    const csId = $("#cs-labels-select").value;
    if (!csId) return;
    const out = $("#cs-labels-out");
    out.classList.remove("hidden");
    out.textContent = dryRun ? "Generating preview..." : "Updating LABELS & reloading chunkserver...";
    const res = await postJson("/api/actions/chunkserver-labels", {
      cs_id: csId,
      labels: $("#cs-labels-input").value.trim(),
      dry_run: dryRun,
    });
    out.textContent = formatActionResult(res);
  }
  $("#btn-cslbl-dry").onclick = () => submitCsLabels(true);
  $("#cs-labels-form").addEventListener("submit", (e) => { e.preventDefault(); submitCsLabels(false); });

  $("#confirm-close").onclick = closeConfirmModal;
  $("#confirm-cancel").onclick = closeConfirmModal;
  $("#confirm-exec").onclick = async () => {
    const act = state.confirmAction;
    if (!act) return;
    if ($("#confirm-token-input").value.trim() !== act.token) {
      alert(`Please type "${act.token}" exactly to confirm.`);
      return;
    }
    const out = $("#confirm-output");
    out.classList.remove("hidden");
    out.textContent = "Executing (authenticate via pkexec if prompted)...";
    const res = await postJson(act.endpoint, { ...act.payload, dry_run: false });
    out.textContent = formatActionResult(res);
  };

  $("#settings-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const f = e.target;
    const body = {
      mode: f.mode.value,
      master_host: f.master_host.value.trim(),
      mfs_client_mount: f.mfs_client_mount.value.trim(),
      poll_interval_sec: Number(f.poll_interval_sec.value),
      listen_host: f.listen_host.value,
      temp_warn_c: Number(f.temp_warn_c.value),
      temp_crit_c: Number(f.temp_crit_c.value),
      helium_warn: Number(f.helium_warn.value),
      helium_crit: Number(f.helium_crit.value),
    };
    const res = await postJson("/api/config", body);
    if (res.ok) {
      state.snap = res.snapshot;
      renderAll();
      $("#settings-msg").textContent = "Saved!";
      setTimeout(() => ($("#settings-msg").textContent = ""), 3000);
    }
  });

  // --- Firmware & SAS Tools Event Wiring ---
  $$("#fw-op-tabs .chip").forEach((btn) => btn.addEventListener("click", () => switchFwOp(btn.dataset.fwop)));
  $("#btn-fw-rescan").onclick = async () => {
    const snap = await fetch("/api/state?refresh=1").then((r) => r.json());
    state.snap = snap;
    renderAll();
  };
  $("#btn-fw-toggle-hints").onclick = () => {
    const el = $("#fw-tools-hints");
    const hidden = el.classList.toggle("hidden");
    $("#btn-fw-toggle-hints").textContent = hidden ? "Show Distro Install Hints" : "Hide Distro Install Hints";
  };
  $("#fw-drive-search").addEventListener("input", (e) => {
    state.fwDriveSearch = e.target.value;
    if (state.snap?.drives) renderFwDrivesTable(state.snap.drives);
  });
  ["#fw-hba-select", "#fw-exp-select", "#fw-drv-select", "#fw-sgf-select"].forEach((sel) => {
    $(sel).addEventListener("change", updateFwTokens);
  });
  $$("[data-validate-for]").forEach((btn) => {
    btn.addEventListener("click", () => validateFwFileInput(btn.dataset.validateFor, btn.dataset.metaFor));
  });

  // Diagnostics buttons
  $("#btn-fw-inspect-quick").onclick = () => launchFirmwareJob({ action: "inspect-all", elevate: false });
  $("#btn-fw-inspect-full").onclick = () => launchFirmwareJob({ action: "inspect-all", elevate: true });
  $("#btn-fw-fwupd-check").onclick = () => launchFirmwareJob({ action: "fwupd-check", refresh: false });
  $("#btn-fw-fwupd-refresh").onclick = () => launchFirmwareJob({ action: "fwupd-check", refresh: true });
  $("#btn-fw-ses-run").onclick = () => {
    const sg = $("#fw-ses-select").value;
    if (!sg) { alert("No SES enclosure (/dev/sg*) detected."); return; }
    launchFirmwareJob({ action: "expander-ses", sg_dev: sg });
  };

  // Flash HBA form
  function submitFwHba(dryRun) {
    const f = $("#fw-panel-hba");
    const expected = $("#fw-hba-token-lbl").textContent;
    if (!dryRun && $("#fw-hba-confirm").value.trim() !== expected) {
      alert(`Safety check: type "${expected}" exactly before flashing HBA firmware.`);
      return;
    }
    launchFirmwareJob({
      action: "flash-hba",
      controller: f.controller.value,
      tool: f.tool.value,
      fw_file: f.fw_file.value.trim(),
      bios_file: f.bios_file.value.trim(),
      advanced: f.advanced.checked,
      dry_run: dryRun,
    });
  }
  $("#btn-fw-hba-dry").onclick = () => submitFwHba(true);
  $("#fw-panel-hba").addEventListener("submit", (e) => { e.preventDefault(); submitFwHba(false); });

  // Flash Expander form
  function submitFwExp(dryRun) {
    const f = $("#fw-panel-expander");
    const expected = $("#fw-exp-token-lbl").textContent;
    if (!f.sg_dev.value) { alert("No SES enclosure (/dev/sg*) selected."); return; }
    if (!dryRun && $("#fw-exp-confirm").value.trim() !== expected) {
      alert(`Safety check: type "${expected}" exactly before flashing SAS expander firmware.`);
      return;
    }
    launchFirmwareJob({
      action: "flash-expander",
      sg_dev: f.sg_dev.value,
      fw_file: f.fw_file.value.trim(),
      mode: f.mode.value,
      bpw: Number(f.bpw.value),
      activate: f.activate.checked,
      dry_run: dryRun,
    });
  }
  $("#btn-fw-exp-dry").onclick = () => submitFwExp(true);
  $("#fw-panel-expander").addEventListener("submit", (e) => { e.preventDefault(); submitFwExp(false); });

  // Flash Drive form
  function submitFwDrive(dryRun) {
    const f = $("#fw-panel-drive");
    const expected = $("#fw-drv-token-lbl").textContent;
    if (!dryRun && $("#fw-drv-confirm").value.trim() !== expected) {
      alert(`Safety check: type "${expected}" exactly before flashing drive firmware.`);
      return;
    }
    launchFirmwareJob({
      action: "flash-drive",
      device: f.device.value,
      fw_file: f.fw_file.value.trim(),
      method: f.method.value,
      nvme_slot: Number(f.nvme_slot.value),
      allow_online: f.allow_online.checked,
      dry_run: dryRun,
    });
  }
  $("#btn-fw-drv-dry").onclick = () => submitFwDrive(true);
  $("#fw-panel-drive").addEventListener("submit", (e) => { e.preventDefault(); submitFwDrive(false); });

  // 520B -> 512B sg_format form
  function submitSgFormat(dryRun) {
    const f = $("#fw-panel-sgformat");
    const expected = $("#fw-sgf-token-lbl").textContent;
    if (!f.device.value) { alert("No unmounted non-OS drive selected."); return; }
    if (!dryRun && $("#fw-sgf-confirm").value.trim() !== expected) {
      alert(`Safety check: type "${expected}" exactly before starting destructive sg_format.`);
      return;
    }
    launchFirmwareJob({
      action: "sg-format",
      device: f.device.value,
      sector_size: Number(f.sector_size.value),
      fmtpinfo_zero: f.fmtpinfo_zero.checked,
      dry_run: dryRun,
    });
  }
  $("#btn-fw-sgf-dry").onclick = () => submitSgFormat(true);
  $("#fw-panel-sgformat").addEventListener("submit", (e) => { e.preventDefault(); submitSgFormat(false); });

  // Console controls
  $("#console-job-history").addEventListener("change", (e) => loadConsoleJob(e.target.value));
  $("#btn-console-stop").onclick = async () => {
    if (!state.activeJobId) return;
    const res = await postJson(`/api/firmware/jobs/${encodeURIComponent(state.activeJobId)}/cancel`, {});
    if (!res.ok) alert(res.message);
  };
  $("#btn-console-copy").onclick = async () => {
    const txt = state.activeJobLines.map((l) => `[${l.ts}] ${l.text}`).join("\n");
    try {
      await navigator.clipboard.writeText(txt);
      $("#btn-console-copy").textContent = "Copied!";
      setTimeout(() => ($("#btn-console-copy").textContent = "Copy"), 1500);
    } catch { alert("Clipboard copy failed in this browser context."); }
  };
  $("#btn-console-download").onclick = () => {
    const txt = state.activeJobLines.map((l) => `[${l.ts}] ${l.text}`).join("\n");
    const blob = new Blob([txt], { type: "text/plain;charset=utf-8" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = `drivedeck-${state.activeJobId || "console"}.log`;
    a.click();
    URL.revokeObjectURL(a.href);
  };
  $("#btn-console-clear").onclick = () => {
    state.activeJobId = null;
    state.activeJobMeta = null;
    state.activeJobLines = [];
    $("#console-output").innerHTML = "";
    renderConsoleHeader();
  };

  // Boot
  if (new URLSearchParams(location.search).get("kiosk") === "1") setKiosk(true);
  fetch("/api/state").then((r) => r.json()).then((snap) => { state.snap = snap; renderAll(); }).catch(console.error);
  connectWs();
})();
