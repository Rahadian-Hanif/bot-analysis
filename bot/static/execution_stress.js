(() => {
  "use strict";

  const panel = document.getElementById("evaluation-view");
  const section = document.getElementById("execution-stress");
  const field = (name) => document.getElementById(`execution-stress-${name}`);
  const refresh = field("refresh");
  const count = new Intl.NumberFormat("id-ID");
  const amount = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 4 });
  const signed = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 4, signDisplay: "exceptZero" });
  const dateFormat = new Intl.DateTimeFormat("id-ID", {
    timeZone: "Asia/Jakarta", day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit",
  });
  let request;

  function format(value, formatter, suffix = "") {
    if (value === undefined || value === null || value === "") return "—";
    const number = Number(value);
    return Number.isFinite(number) ? `${formatter.format(number)}${suffix}` : "—";
  }

  function date(timestamp) {
    return Number.isFinite(timestamp) ? dateFormat.format(timestamp) : "—";
  }

  function status(message, state = "") {
    const node = field("status");
    node.textContent = message;
    node.dataset.state = state;
    node.hidden = !message;
  }

  function detail(cell, label) {
    const note = document.createElement("small");
    note.className = "execution";
    note.textContent = label;
    cell.append(note);
  }

  function strategy(row, result) {
    const cell = row.insertCell();
    cell.className = "number";
    cell.textContent = format(result?.net_usdt, signed, " USDT");
    detail(cell, `Drawdown ${format(result?.drawdown_pct, amount, "%")}`);
    detail(cell, `${format(result?.orders_filled, count)} order terisi · ${format(result?.partial_fills, count)} parsial`);
    detail(cell, `${format(result?.completed_trades, count)} transaksi selesai`);
  }

  function scenarioRow(scenario) {
    const row = document.createElement("tr");
    const label = document.createElement("th");
    label.scope = "row";
    label.textContent = scenario.label || scenario.key;
    row.append(label);

    const assumptions = row.insertCell();
    assumptions.textContent = `Spread ${format(scenario.spread_bps, amount, " bps")}`;
    detail(assumptions, `Biaya ${format(scenario.fee_bps, amount, " bps")} per sisi`);
    const delay = scenario.delay_bars == null ? null : Number(scenario.delay_bars) * 5;
    detail(assumptions, `Jeda ${format(delay, count, " menit")}`);
    if (scenario.partial_every === 2) {
      detail(assumptions, `Terisi ${format(scenario.fill_pct, amount, "%")} pada slot 5 menit berselang`);
    }
    strategy(row, scenario.arms?.baseline);
    strategy(row, scenario.arms?.candidate);
    return row;
  }

  function render(report) {
    const hasScenarios = Boolean(report?.scenarios?.length);
    field("report").hidden = !hasScenarios;
    if (!hasScenarios) {
      status("Laporan uji ketahanan belum tersedia.");
      return;
    }

    field("market").textContent = [report.market, report.interval].filter(Boolean).join(" · ") || "—";
    field("period").textContent = `${date(report.start_ms)} – ${date(report.end_ms)}`;
    field("generated").textContent = date(report.generated_ms);
    field("costs").textContent = `${format(report.order_limit_usdt, amount, " USDT/BUY")} · Slippage ${format(report.slippage_bps, amount, " bps/sisi")}`;
    field("scenarios").replaceChildren(...report.scenarios.map(scenarioRow));
    status("");
  }

  function active() {
    return !panel.hidden && document.visibilityState !== "hidden";
  }

  async function load() {
    if (!active() || request) return;
    const controller = new AbortController();
    request = controller;
    refresh.disabled = true;
    section.setAttribute("aria-busy", "true");
    if (field("report").hidden) status("Memuat uji ketahanan eksekusi…");
    try {
      const response = await fetch("/api/research/buy-filter/stress", {
        cache: "no-store", signal: AbortSignal.any([controller.signal, AbortSignal.timeout(12000)]),
      });
      if (controller.signal.aborted) return;
      if (response.status === 401) {
        window.location.replace("/login");
        return;
      }
      if (!response.ok) throw new Error(`Execution stress report ${response.status}`);
      const payload = await response.json();
      if (!controller.signal.aborted) render(payload.report);
    } catch {
      if (!controller.signal.aborted) {
        const message = field("report").hidden ? "Laporan sementara tidak tersedia. Coba segarkan."
          : "Pembaruan gagal. Hasil terakhir masih tampil.";
        status(message, "error");
      }
    } finally {
      request = null;
      refresh.disabled = false;
      section.setAttribute("aria-busy", "false");
      if (controller.signal.aborted && active()) load();
    }
  }

  function updateVisibility() {
    if (active()) load();
    else request?.abort();
  }

  refresh.addEventListener("click", load);
  panel.addEventListener("dashboard:tab-activated", updateVisibility);
  panel.addEventListener("dashboard:tab-deactivated", updateVisibility);
  document.addEventListener("visibilitychange", updateVisibility);
  updateVisibility();
})();
