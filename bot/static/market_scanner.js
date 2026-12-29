(() => {
  "use strict";

  const panel = document.getElementById("evaluation-view");
  const section = document.getElementById("market-scanner");
  const field = (name) => document.getElementById(`market-scanner-${name}`);
  const views = field("views");
  const trials = field("trials");
  const amount = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 4 });
  const ratio = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 2 });
  const price = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 8 });
  const signed = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 4, signDisplay: "exceptZero" });
  const time = new Intl.DateTimeFormat("id-ID", {
    timeZone: "Asia/Jakarta", dateStyle: "medium", timeStyle: "short",
  });
  const tradeTime = new Intl.DateTimeFormat("id-ID", {
    timeZone: "Asia/Jakarta", day: "numeric", month: "short",
    hour: "2-digit", minute: "2-digit", second: "2-digit",
  });
  const states = {
    waiting: "Menunggu awal uji", running: "Berjalan", partial: "Data sebagian",
    stale: "Kutipan terlambat", complete: "Selesai", incomplete: "Selesai dengan data parsial",
  };
  const marketStates = {
    no_quote: "Menunggu bid/ask", no_candles: "Menunggu candle", insufficient_samples: "Sampel belum cukup",
  };
  const names = {
    scanner: "Scanner", btc: "AI Adaptive Scalping", baseline: "Scanner awal", surge: "Scanner + lonjakan",
  };
  const regimes = { bullish: "Naik", bearish: "Turun", sideways: "Mendatar" };
  const columns = {
    signals: ["Koin", "Est. neto (USDT)", "Peluang untung", "Volatilitas", "Penilaian"],
    book: ["Koin", "Bid", "Ask", "Spread", "Kenaikan impas", "Volume bid", "Volume ask"],
    outcomes: ["Koin", "Sinyal BUY", "BUY", "SELL", "Realisasi (USDT)", "Sampel latih"],
    surge: ["Koin", "Volume", "Volatilitas", "Lonjakan", "Sinyal dini", "Penilaian"],
  };
  let view = "signals";
  let trial = "exits";
  let report;
  let request;
  let timer;

  function format(value, formatter = amount, unit = "") {
    if (value == null || value === "" || !Number.isFinite(Number(value))) return "—";
    return formatter.format(Number(value)) + unit;
  }

  function date(ms) {
    return ms == null ? "—" : time.format(ms);
  }

  function percent(bps) {
    return bps == null ? "—" : format(bps / 100, amount, "%");
  }

  function probability(value) {
    return value == null ? "—" : format(value * 100, amount, "%");
  }

  function pnl(node, value, unit = "") {
    node.classList.add("pnl-value");
    node.dataset.pnl = value > 0 ? "gain" : value < 0 ? "loss" : "flat";
    node.textContent = format(value, signed, unit);
  }

  function header(text, scope, numeric = false) {
    const node = document.createElement("th");
    node.scope = scope;
    if (numeric) node.className = "number";
    node.textContent = text;
    return node;
  }

  function cell(row, text, style = "number") {
    const node = row.insertCell();
    node.className = style;
    node.textContent = text;
    return node;
  }

  function note(node, text) {
    const detail = document.createElement("small");
    detail.className = "subtle";
    detail.textContent = text;
    node.append(detail);
  }

  function duration(seconds) {
    if (seconds == null) return "—";
    const total = Math.round(seconds);
    return total < 60 ? `${total} dtk` : `${Math.floor(total / 60)} mnt ${total % 60} dtk`;
  }

  function exitRow(trade) {
    const row = document.createElement("li");
    const heading = document.createElement("div");
    heading.className = "scanner-exit-heading";
    const buy = document.createElement("strong");
    buy.textContent = `${trade.market} · BUY ${tradeTime.format(trade.opened_ms)} WIB`;
    note(buy, `${format(trade.quantity, price)} ${trade.market.split("/")[0]} × ${format(trade.buy_price, price, " USDT")}`);
    const delta = document.createElement("span");
    if (trade.delta_net_usdt != null) {
      pnl(delta, trade.delta_net_usdt, " USDT");
      delta.prepend("Selisih ");
    } else {
      delta.className = "subtle";
      delta.textContent = trade.fast_ms != null && trade.current_ms != null ? "Jumlah terjual berbeda" : "Belum selesai";
    }
    heading.append(buy, delta);
    row.append(heading);
    for (const [key, name] of [["fast", "SELL cepat"], ["current", "SELL saat ini"]]) {
      const side = document.createElement("div");
      const ms = trade[key + "_ms"];
      const result = document.createElement("strong");
      side.append(name, result);
      if (ms == null) {
        note(side, "Belum terjual");
      } else {
        pnl(result, trade[key + "_net_usdt"], " USDT");
        note(side, `${tradeTime.format(ms)} WIB · ${format(trade[key + "_price"], price, " USDT")}`);
      }
      if (trade[key + "_reason"]) note(side, trade[key + "_reason"]);
      row.append(side);
    }
    return row;
  }

  function renderExits(data) {
    const done = data.completed > 0;
    field("variant").textContent = "SELL cepat";
    field("control").textContent = "SELL saat ini";
    for (const [prefix, arm] of [["", data.fast], ["control-", data.current]]) {
      pnl(field(prefix + "net"), done ? arm.net_usdt : null, " USDT");
      field(prefix + "orders").textContent = done
        ? `${format(arm.wins)} untung · rata-rata pegang ${duration(arm.avg_hold_seconds)}`
        : "Belum ada perbandingan";
    }
    pnl(field("delta"), done ? data.delta_net_usdt : null, " USDT");
    field("delta-note").textContent = "SELL cepat dikurangi SELL saat ini";
    field("exit-target").textContent = format(data.target_usdt, amount, " USDT");
    field("exit-counts").textContent = `${format(data.buy_signals)} sinyal BUY · ${format(data.buys)} BUY terisi · ${format(data.completed)} pasangan selesai`;
    let result = "Belum ada sinyal BUY sejak awal uji SELL.";
    if (done) {
      result = `SELL cepat keluar lebih awal ${format(data.early_exits)} kali. Hasil bersih lebih tinggi pada ${format(data.better)} posisi, sama pada ${format(data.tied)}, dan lebih rendah pada ${format(data.worse)}.`;
    } else if (data.buys) {
      result = "Perbandingan memerlukan dua SELL pada jumlah aset yang sama.";
    } else if (data.buy_signals) {
      result = "Belum ada sinyal yang menghasilkan BUY pada Scanner + lonjakan.";
    }
    if (data.unmatched > 0) result += ` ${format(data.unmatched)} posisi dikecualikan karena jumlah terjual berbeda.`;
    field("exit-result").textContent = result;
    const trades = data.trades ?? [];
    field("exit-list").hidden = !trades.length;
    field("exit-list").replaceChildren(...trades.map(exitRow));
    field("exit-basis").textContent = `Kedua strategi mengikuti BUY yang sama dari Scanner + lonjakan. SELL cepat tidak memicu BUY baru. Total hanya mencakup pasangan selesai, setelah biaya ${percent(report.fee_bps)} per sisi dan tanpa sisa aset yang belum terjual.`;
  }

  function comparison(data, surge) {
    const [variantName, controlName] = surge ? ["surge", "baseline"] : ["scanner", "btc"];
    const arms = data.last_observed_ms ? data.arms : null;
    const variant = arms?.[variantName];
    const control = arms?.[controlName];
    field("variant").textContent = surge ? names.surge : "Scanner · 8 koin";
    field("control").textContent = names[controlName];
    field("variant-heading").textContent = names[variantName];
    field("control-heading").textContent = names[controlName];
    for (const [prefix, arm] of [["", variant], ["control-", control]]) {
      pnl(field(prefix + "net"), arm?.net_usdt, " USDT");
      field(prefix + "orders").textContent = !arm ? "Menunggu data"
        : arm.buys ? `${format(arm.buys)} BUY · ${format(arm.sells)} SELL` : "Belum ada BUY";
    }
    pnl(field("delta"), variant && control ? data.delta_net_usdt : null, " USDT");
    field("delta-note").textContent = variant && control && !variant.buys && !control.buys
      ? "Kedua strategi belum bertransaksi"
      : `${names[variantName]} dikurangi ${names[controlName]}`;
    const metrics = [
      ["Realisasi (USDT)", "realized_usdt"], ["Biaya (USDT)", "fees_usdt"],
      ["Sinyal BUY", "buy_signals"], ["BUY dilewati", "skipped_buys"],
      ["Drawdown maks.", "drawdown_pct"], ["BUY hari ini", "daily_buys"], ["Posisi", "open_market"],
    ];
    if (variant?.daily_loss_halts || control?.daily_loss_halts) metrics.push(["Hari kena batas rugi", "daily_loss_halts"]);
    field("comparison").replaceChildren(...metrics.map(([label, key]) => {
      const row = document.createElement("tr");
      row.append(header(label, "row"));
      for (const arm of [control, variant]) {
        const column = cell(row, "—");
        if (!arm) continue;
        if (key === "realized_usdt") pnl(column, arm[key]);
        else if (key === "daily_buys") column.textContent = `${format(arm[key])} / ${format(report.max_daily_buys)}`;
        else if (key === "open_market") {
          column.textContent = arm.open_market ?? "Kosong";
          if (arm.pending_exit) note(column, "Menunggu SELL");
        } else column.textContent = format(arm[key], amount, key === "drawdown_pct" ? "%" : "");
      }
      return row;
    }));
  }

  function marketRow(item, mode) {
    const row = document.createElement("tr");
    const coin = header(item.market.split("/")[0], "row");
    row.append(coin);
    if (mode === "surge") {
      note(coin, item.spike ? "Lonjakan" : item.signal ?? "—");
      coin.dataset.spike = String(item.spike);
      for (const key of ["volume", "volatility"]) {
        const value = cell(row, format(item[key + "_ratio"], ratio, "×"));
        value.dataset.spike = String(item[key + "_spike"]);
      }
      cell(row, format(item.spike_count));
      cell(row, format(item.extra_signals));
      const reason = cell(row, item.reason || "Menunggu candle lengkap.", "reason-cell");
      if (item.signal === "BUY") {
        note(reason, (item.early ? "BUY dini" : "BUY SMA") + (item.admitted ? " · Lolos filter" : ""));
      }
    } else if (mode === "signals") {
      note(coin, item.signal ?? "—");
      coin.dataset.admitted = String(item.admitted);
      pnl(cell(row, ""), item.estimated_net_usdt);
      cell(row, probability(item.probability));
      const volatility = cell(row, percent(item.volatility_bps));
      note(volatility, regimes[item.regime] ?? "—");
      const explanation = item.reason || marketStates[item.status] || "—";
      const reason = cell(row, explanation, "reason-cell");
      if (item.admitted) note(reason, "Lolos filter BUY");
    } else if (mode === "book") {
      cell(row, format(item.bid, price));
      cell(row, format(item.ask, price));
      cell(row, percent(item.spread_bps));
      cell(row, percent(item.required_rise_bps));
      cell(row, format(item.bid_volume_usdt));
      cell(row, format(item.ask_volume_usdt));
    } else {
      cell(row, format(item.buy_signals));
      cell(row, format(item.buys));
      cell(row, format(item.sells));
      pnl(cell(row, ""), item.realized_usdt);
      cell(row, format(item.samples));
    }
    return row;
  }

  function renderMarkets(data, surge) {
    const markets = data.markets ?? [];
    const mode = surge ? "surge" : view;
    views.hidden = surge;
    field("activity").hidden = !surge || !markets.length;
    field("markets-title").textContent = surge ? "Volume dan volatilitas · 5 menit" : "Pasar USDT";
    const notes = {
      signals: "Urutan berdasarkan kelayakan BUY dan estimasi neto 15 menit dari 25 periode serupa saat tren naik. Estimasi di luar sinyal BUY hanya sebagai acuan.",
      book: "Harga dan nilai volume pada bid dan ask terbaik dalam USDT. Kenaikan impas mencakup spread, biaya, dan estimasi slippage.",
      outcomes: `Hasil scanner per koin. Model memakai data sebelum ${date(report.cutoff_ms)} WIB.`,
    };
    if (surge) {
      const thresholds = data.thresholds ?? {};
      const spikes = markets.reduce((sum, item) => sum + (item.spike_count ?? 0), 0);
      const extra = markets.reduce((sum, item) => sum + (item.extra_signals ?? 0), 0);
      field("activity").textContent = `Sejak awal uji · ${format(spikes)} lonjakan · ${format(extra)} sinyal dini`;
      notes.surge = `Candle terakhir harus mencapai kedua ambang terhadap median ${format(thresholds.lookback)} candle sebelumnya. Volume USDT minimal ${format(thresholds.volume_ratio, ratio, "×")} dan volatilitas minimal ${format(thresholds.volatility_ratio, ratio, "×")}. Jika harga ditutup di atas harga tertinggi candle sebelumnya, scanner bisa menilai BUY lebih awal.`;
    }
    field("note").textContent = notes[mode];
    field("markets").hidden = !markets.length;
    field("columns").replaceChildren(...columns[mode].map((text, index) =>
      header(text, "col", index > 0 && text !== "Penilaian")));
    field("rows").replaceChildren(...markets.map(item => marketRow(item, mode)));
  }

  function decisionRow(item) {
    const row = document.createElement("tr");
    cell(row, date(item.observed_ms), "");
    cell(row, names[item.arm], "");
    cell(row, item.market, "");
    const action = cell(row, item.action, "");
    if (item.price != null) note(action, format(item.price, price, " USDT"));
    if (item.assessment?.early) note(action, "Sinyal dini");
    const reason = item.reason === "Filter AI Adaptive BTC lolos." ? `Filter ${names.btc} lolos.` : item.reason;
    cell(row, reason, "reason-cell");
    cell(row, probability(item.probability));
    pnl(cell(row, ""), item.estimated_net_usdt);
    pnl(cell(row, ""), item.realized_usdt);
    return row;
  }

  function render() {
    const exits = report?.surge?.exits;
    const selected = trial === "exits" && !exits ? "surge" : trial;
    const surge = selected === "surge" && Boolean(report?.surge);
    const selling = selected === "exits";
    const data = selling ? exits : surge ? report.surge : report;
    const status = field("status");
    trials.hidden = !report?.surge;
    for (const button of trials.querySelectorAll("button")) {
      button.hidden = button.dataset.trial === "exits" && !exits;
      button.setAttribute("aria-pressed", String(button.dataset.trial === selected));
    }
    field("report").hidden = !data;
    field("exits").hidden = !selling;
    field("entries").hidden = selling;
    field("period").textContent = data ? `${date(data.started_ms)} – ${date(data.ends_ms)} WIB` : "";
    status.dataset.state = ["running", "complete"].includes(data?.status) ? "ready" : "waiting";
    status.textContent = states[data?.status] ?? "Laporan scanner belum tersedia.";
    if (!data) return;
    if (data.last_observed_ms) {
      if (!selling) status.textContent += ` · ${format(data.complete_samples)}/${format(data.quote_samples)} pemindaian lengkap`;
      status.textContent += ` · Terakhir ${date(data.last_observed_ms)} WIB`;
      if (!selling && data.delta_net_usdt == null) status.textContent += " · Nilai terakhir ditampilkan. Selisih menunggu harga lengkap.";
    }
    field("risk").textContent = `Tiap portofolio memakai ${format(report.order_limit_usdt)} USDT per BUY, maksimal ${format(report.max_daily_buys)} BUY dan ambang rugi ${format(report.max_daily_loss_usdt)} USDT per hari WIB. Satu posisi sekaligus, maksimal 15 menit jika bid mencukupi.`;
    if (selling) return renderExits(data);
    field("fee").textContent = `Biaya ${percent(report.fee_bps)} per sisi`;
    field("equity").textContent = `Neto mencakup biaya dan nilai sisa aset pada bid. Drawdown dihitung dari puncak ekuitas dengan saldo awal ${format(report.initial_cash_usdt)} USDT. Kedua strategi diuji pada periode yang sama.`;
    field("policy").textContent = surge
      ? "Scanner awal menunggu sinyal SMA 9/21. Varian lonjakan juga menilai sinyal dini dengan filter AI, biaya, dan risiko yang sama. Volatilitas diukur dari selisih harga tertinggi dan terendah dibagi harga penutupan sebelumnya."
      : `Scanner menyaring sinyal SMA 9/21 pada candle 5 menit dengan tren 15 menit. Urutan kandidat mempertimbangkan estimasi laba bersih, peluang untung, likuiditas, dan spread. ${names.btc} diuji pada pasangan BTC/USDT.`;
    comparison(data, surge);
    renderMarkets(data, surge);
    const decisions = data.decisions ?? [];
    const latest = decisions[0];
    field("latest").textContent = latest
      ? `${names[latest.arm]} · ${latest.action} ${latest.market} · ${date(latest.observed_ms)} WIB`
      : "Belum ada keputusan";
    field("history").hidden = !latest;
    field("decisions").replaceChildren(...decisions.map(decisionRow));
  }

  function active() {
    return !panel.hidden && document.visibilityState !== "hidden";
  }

  async function load() {
    window.clearTimeout(timer);
    if (!active() || request) return;
    const controller = new AbortController();
    request = controller;
    section.setAttribute("aria-busy", "true");
    field("refresh").disabled = true;
    let finished = false;
    try {
      const response = await fetch("/api/research/market-scanner", {
        cache: "no-store", signal: AbortSignal.any([controller.signal, AbortSignal.timeout(12000)]),
      });
      if (response.status === 401) {
        window.location.replace("/login");
        return;
      }
      if (!response.ok) throw new Error(`Market scanner ${response.status}`);
      const payload = await response.json();
      if (controller.signal.aborted) return;
      report = payload.report;
      render();
      finished = Boolean(report) && [report, report?.surge, report?.surge?.exits].every(data =>
        !data || ["complete", "incomplete"].includes(data.status));
    } catch {
      if (controller.signal.aborted) return;
      field("status").dataset.state = "offline";
      field("status").textContent = report ? "Pembaruan gagal. Hasil terakhir masih tampil." : "Laporan scanner gagal dimuat. Coba segarkan.";
    } finally {
      request = null;
      section.setAttribute("aria-busy", "false");
      field("refresh").disabled = false;
      if (active() && !finished) timer = window.setTimeout(load, controller.signal.aborted ? 0 : 30_000);
    }
  }

  function updateVisibility() {
    if (active()) load();
    else {
      window.clearTimeout(timer);
      request?.abort();
    }
  }

  trials.addEventListener("click", (event) => {
    const selected = event.target.closest("button[data-trial]");
    if (!selected || !report?.surge) return;
    trial = selected.dataset.trial;
    field("exit-list").scrollTop = 0;
    field("markets").scrollLeft = 0;
    field("history").scrollTop = 0;
    render();
  });
  views.addEventListener("click", (event) => {
    const selected = event.target.closest("button[data-view]");
    if (!selected || !report) return;
    view = selected.dataset.view;
    for (const button of views.querySelectorAll("button")) button.setAttribute("aria-pressed", String(button === selected));
    field("markets").scrollLeft = 0;
    renderMarkets(report, false);
  });
  field("refresh").addEventListener("click", load);
  panel.addEventListener("dashboard:tab-activated", updateVisibility);
  panel.addEventListener("dashboard:tab-deactivated", updateVisibility);
  document.addEventListener("visibilitychange", updateVisibility);
  updateVisibility();
})();
