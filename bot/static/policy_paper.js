(() => {
  "use strict";

  const panel = document.getElementById("evaluation-view");
  const section = document.getElementById("policy-paper");
  const field = (name) => document.getElementById("policy-paper-" + name);
  const refresh = field("refresh");
  const count = new Intl.NumberFormat("id-ID");
  const amount = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 4 });
  const signed = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 4, signDisplay: "exceptZero" });
  const dateFormat = new Intl.DateTimeFormat("id-ID", {
    timeZone: "Asia/Jakarta", day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit",
  });
  const states = {
    waiting: "Hasil pertama tersedia setelah satu jam data uji selesai diproses.",
    running: "Uji paper berjalan. Hasil masih sementara.",
    complete: "Periode uji selesai.",
  };
  const exitReasons = {
    bearish_crossover: "Sinyal SELL",
    stop_loss: "Stop-loss",
    daily_loss_limit: "Batas rugi harian",
  };
  const scoreReasons = {
    accepted: "Lolos",
    missing_features: "Data sinyal belum lengkap",
    low_break_even_probability: "Peluang di bawah ambang",
    nonpositive_expected_net: "Estimasi laba bersih ≤ 0",
  };
  const entryBlocks = {
    daily_loss_limit: "Batas rugi harian",
    entry_would_breach_daily_loss_limit: "Proyeksi melewati batas rugi harian",
    entry_would_breach_stop_loss: "Proyeksi mencapai stop-loss",
    insufficient_cash: "Saldo simulasi kurang",
  };
  let request;
  let timer;
  let complete = false;

  function format(value, formatter, suffix = "") {
    if (value == null || value === "") return "—";
    const number = Number(value);
    return Number.isFinite(number) ? formatter.format(number) + suffix : "—";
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

  function results(side, metrics) {
    field(side + "-net").textContent = format(metrics?.net_usdt, signed, " USDT");
    field(side + "-drawdown").textContent = format(metrics?.drawdown_pct, amount, "%");
    field(side + "-trades").textContent = format(metrics?.completed_trades, count);
    field(side + "-buys").textContent = format(metrics?.buy_entries, count);
  }

  function signalRow(signal) {
    const row = document.createElement("tr");
    const entry = document.createElement("th");
    entry.scope = "row";
    entry.textContent = date(signal.entry_ms ?? signal.signal_ms + 1);
    row.append(entry);

    const comparisons = signal.neighbors ? format(signal.break_even_count, count) + " / " + format(signal.neighbors, count) : "—";
    for (const [value, numeric] of [
      [comparisons, true],
      [format(signal.break_even_probability_pct, amount, "%"), true],
      [format(signal.expected_net_usdt, signed, " USDT"), true],
      [scoreReasons[signal.reason] ?? "—", false],
      [format(signal.observed_net_usdt, signed, " USDT"), true],
    ]) {
      const cell = row.insertCell();
      if (numeric) cell.className = "number";
      cell.textContent = value;
    }

    const exit = row.insertCell();
    let detailText;
    if (signal.observed_exit_ms != null) {
      exit.textContent = date(signal.observed_exit_ms);
      detailText = exitReasons[signal.observed_exit_reason];
    } else if (signal.observed_entry_blocked_reason) {
      exit.textContent = "BUY simulasi tertahan";
      detailText = entryBlocks[signal.observed_entry_blocked_reason];
    } else {
      exit.textContent = complete ? "Belum keluar saat uji selesai" : "Posisi masih terbuka";
    }
    if (detailText) {
      const detail = document.createElement("small");
      detail.className = "subtle";
      detail.textContent = detailText;
      exit.append(detail);
    }
    return row;
  }

  function render(report) {
    complete = report?.status === "complete";
    field("report").hidden = !report;
    if (!report) {
      status("Laporan uji paper BUY dengan aturan keluar belum tersedia.");
      return;
    }

    const waiting = report.status === "waiting";
    const message = states[report.status] ?? "Status uji paper belum tersedia.";
    const candidateNote = report.candidate?.buy_entries === 0 ? " Kandidat belum membuka posisi."
      : report.candidate?.completed_trades === 0 ? " Kandidat belum menyelesaikan transaksi." : "";
    status(message + candidateNote);
    field("market").textContent = [report.market, report.interval].filter(Boolean).join(" · ") || "—";
    field("period").textContent = date(report.start_ms) + " – " + date(report.end_ms);
    field("observed").textContent = waiting ? "—" : date(report.observed_until_ms);
    field("budget").textContent = format(report.order_limit_usdt, amount, " USDT");
    field("stop").textContent = format(report.stop_loss_pct, amount, "%");
    field("stop-check").textContent = report.stop_check_minutes != null
      ? "Dicek pada harga pembukaan tiap candle " + format(report.stop_check_minutes, count, " menit yang sudah tutup") : "";
    field("costs").textContent = [
      "Fee " + format(report.fee_bps, amount, " bps/sisi"),
      "Spread " + format(report.spread_bps, amount, " bps"),
      "Slippage " + format(report.slippage_bps, amount, " bps/sisi"),
    ].join(" · ");
    field("rule").textContent = "BUY lolos jika estimasi laba bersih positif dan peluang impas minimal "
      + format(report.min_breakeven_pct, amount, "%") + ".";

    const samples = [
      format(report.train_samples, count) + " sampel latih",
      format(report.neighbors, count) + " pembanding per sinyal",
    ];
    if (report.training_break_even_count != null) {
      samples[0] += " (" + format(report.training_break_even_count, count) + " impas atau untung)";
    }
    if (!waiting) {
      samples.push(format(report.accepted_signals, count) + " dari " + format(report.test_buy_signals, count) + " sinyal BUY lolos");
    }
    field("samples").textContent = samples.join(" · ");
    field("results").hidden = !report.baseline || !report.candidate;
    results("baseline", report.baseline);
    results("candidate", report.candidate);

    const signals = [...(report.buy_signals ?? [])].sort((first, second) => second.signal_ms - first.signal_ms);
    field("signals").hidden = field("signals-note").hidden = !signals.length;
    field("signals-title").hidden = waiting;
    field("empty").hidden = waiting || Boolean(signals.length);
    field("rows").replaceChildren(...signals.map(signalRow));
  }

  function active() {
    return !panel.hidden && document.visibilityState !== "hidden";
  }

  async function load() {
    window.clearTimeout(timer);
    if (!active() || request) return;
    const controller = new AbortController();
    request = controller;
    refresh.disabled = true;
    section.setAttribute("aria-busy", "true");
    if (field("report").hidden) status("Memuat hasil uji paper BUY dengan aturan keluar…");
    try {
      const response = await fetch("/api/research/policy-paper", {
        cache: "no-store", signal: AbortSignal.any([controller.signal, AbortSignal.timeout(12000)]),
      });
      if (controller.signal.aborted) return;
      if (response.status === 401) {
        window.location.replace("/login");
        return;
      }
      if (!response.ok) throw new Error("Policy paper report " + response.status);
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
      if (active() && !complete) timer = window.setTimeout(load, controller.signal.aborted ? 0 : 60000);
    }
  }

  function updateVisibility() {
    if (active()) load();
    else {
      window.clearTimeout(timer);
      request?.abort();
    }
  }

  refresh.addEventListener("click", load);
  panel.addEventListener("dashboard:tab-activated", updateVisibility);
  panel.addEventListener("dashboard:tab-deactivated", updateVisibility);
  document.addEventListener("visibilitychange", updateVisibility);
  updateVisibility();
})();
