(() => {
  "use strict";

  const tab = document.getElementById("evaluation-view");
  const section = document.getElementById("loss-exit");
  const field = name => document.getElementById("loss-exit-" + name);
  const status = field("status");
  const refresh = field("refresh");
  const number = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 4 });
  const signed = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 4, signDisplay: "exceptZero" });
  const date = new Intl.DateTimeFormat("id-ID", {
    day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", timeZone: "Asia/Jakarta",
  });
  const labels = {
    waiting: "Menunggu kutipan pertama", running: "Berjalan", stale: "Kutipan terlambat",
    complete: "Selesai", incomplete: "Selesai dengan data parsial",
  };
  let request;
  let timer;

  function format(value, formatter = number, unit = "") {
    if (value == null || value === "" || !Number.isFinite(Number(value))) return "—";
    return formatter.format(Number(value)) + unit;
  }

  function color(node, value) {
    node.classList.add("pnl-value");
    node.dataset.pnl = value > 0 ? "gain" : value < 0 ? "loss" : "flat";
  }

  function metric(cell, arm, drawdown, current) {
    const value = drawdown ? arm.drawdown_pct : arm.net_usdt;
    if (!arm.buys || value == null) {
      cell.textContent = "—";
      return;
    }
    cell.textContent = drawdown ? format(value, number, "%") : format(value, signed);
    if (!drawdown) color(cell, value);
    const delta = drawdown ? arm.delta_drawdown_pp : arm.delta_net_usdt;
    if (current || delta == null) return;
    const detail = document.createElement("small");
    detail.textContent = "Δ " + format(delta, signed, drawdown ? " pp" : "");
    // A lower maximum drawdown is an improvement.
    color(detail, drawdown ? -delta : delta);
    cell.append(detail);
  }

  function tableFor(group, arms) {
    const table = field("table").content.firstElementChild.cloneNode(true);
    table.setAttribute("aria-labelledby", "loss-exit-" + group + "-title");
    function row(label, show) {
      const tr = table.tBodies[0].insertRow();
      const th = document.createElement("th");
      th.scope = "row";
      th.textContent = label;
      tr.append(th);
      for (const name of ["current", "time_30", "time_45"]) {
        const cell = tr.insertCell();
        cell.className = "number";
        show(cell, arms[name], name === "current");
      }
    }
    row("Neto (USDT)", (cell, arm, current) => metric(cell, arm, false, current));
    row("Drawdown maks.", (cell, arm, current) => metric(cell, arm, true, current));
    row("BUY / selesai", (cell, arm) => {
      cell.textContent = format(arm.buys) + " / " + format(arm.completed_trades);
      if (arm.open_position_ms) {
        const open = document.createElement("small");
        open.textContent = "Terbuka";
        open.className = "loss-exit-open";
        cell.append(open);
      }
    });
    row("Exit saat cek", (cell, arm, current) => {
      cell.textContent = current ? "—" : format(arm.time_exits);
    });
    if (arms.time_30.time_checks_missed || arms.time_45.time_checks_missed) {
      row("Cek terlewat", (cell, arm, current) => {
        cell.textContent = current ? "—" : format(arm.time_checks_missed);
      });
    }
    return table;
  }

  function render(report) {
    field("report").hidden = !report;
    field("period").textContent = report
      ? format(report.started_ms, date) + " – " + format(report.ends_ms, date, " WIB") : "";
    const messages = [labels[report?.status] ?? "Menunggu laporan pertama."];
    if (report?.last_observed_ms) {
      messages.push(format(report.quote_samples) + " kutipan", "Terakhir " + format(report.last_observed_ms, date, " WIB"));
    }
    if (report?.quote_gaps) messages.push(format(report.quote_gaps) + " jeda kutipan");
    status.dataset.state = ["running", "complete"].includes(report?.status) ? "ready" : "waiting";
    status.textContent = messages.join(" · ");
    if (!report) return;
    for (const group of ["sma", "pilot"]) {
      const arms = report.groups[group];
      field(group + "-signals").textContent = format(arms.current.buy_signals) + " sinyal BUY";
      field(group).replaceChildren(tableFor(group, arms));
    }
    field("limits").textContent = format(report.order_limit_usdt) + " USDT per BUY · Maks. "
      + format(report.max_daily_buys) + " BUY/hari WIB";
    field("risk").textContent = "Saldo awal " + format(report.initial_cash_usdt) + " USDT per strategi · Biaya "
      + format(report.fee_bps / 100, number, "%") + " per sisi · Stop-loss " + format(report.stop_loss_pct, number, "%")
      + " · Ambang rugi harian " + format(report.max_daily_loss_usdt) + " USDT.";
    field("timing").textContent = "SELL SMA, stop-loss dan batas rugi harian tetap bisa menutup posisi lebih awal. "
      + "Jika volume bid belum cukup, bot menunggu hingga " + format(report.time_check_grace_seconds)
      + " detik setelah waktu cek. Setelah itu, pemeriksaan dicatat sebagai terlewat.";
  }

  function active() {
    return !tab.hidden && document.visibilityState !== "hidden";
  }

  async function load() {
    if (!active() || request) return;
    window.clearTimeout(timer);
    const controller = new AbortController();
    request = controller;
    refresh.disabled = true;
    section.setAttribute("aria-busy", "true");
    let done = false;
    try {
      const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]);
      const response = await fetch("/api/research/loss-exit", { cache: "no-store", signal });
      if (controller.signal.aborted) return;
      if (response.status === 401) {
        window.location.replace("/login");
        return;
      }
      if (!response.ok) throw new Error("HTTP " + response.status);
      const { report } = await response.json();
      if (controller.signal.aborted) return;
      render(report);
      done = ["complete", "incomplete"].includes(report?.status);
    } catch {
      if (controller.signal.aborted) return;
      status.dataset.state = "offline";
      status.textContent = "Laporan gagal dimuat. Coba segarkan.";
      field("report").hidden = true;
    } finally {
      if (request === controller) {
        request = null;
        refresh.disabled = false;
        section.setAttribute("aria-busy", "false");
        if (active() && !done) timer = window.setTimeout(load, 30000);
      }
    }
  }

  function updateVisibility() {
    if (active()) return load();
    window.clearTimeout(timer);
    request?.abort();
    request = null;
    refresh.disabled = false;
    section.setAttribute("aria-busy", "false");
  }

  refresh.addEventListener("click", load);
  tab.addEventListener("dashboard:tab-activated", updateVisibility);
  tab.addEventListener("dashboard:tab-deactivated", updateVisibility);
  document.addEventListener("visibilitychange", updateVisibility);
  updateVisibility();
})();
