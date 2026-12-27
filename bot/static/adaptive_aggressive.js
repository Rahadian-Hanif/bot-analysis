(() => {
  "use strict";

  const tab = document.getElementById("evaluation-view");
  const el = id => document.getElementById("aa-" + id);
  const names = ["Strategi saat ini", "Adaptive Aggressive"];
  const count = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 1 });
  const amount = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 5 });
  const signed = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 5, signDisplay: "exceptZero" });
  const clock = new Intl.DateTimeFormat("id-ID", {
    timeZone: "Asia/Jakarta", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", second: "2-digit"
  });
  const when = ms => Number.isSafeInteger(ms) && ms > 0 && ms < 8.64e15 ? clock.format(ms) : "";
  const join = (...parts) => parts.filter(Boolean).join(" · ");
  const number = value => (typeof value === "number" || typeof value === "string" && value.trim())
    && Number.isFinite(Number(value)) ? Number(value) : null;
  const fmt = (x, format = count) => number(x) === null ? "—" : format.format(number(x));

  function pnl(cell, value, unit = "") {
    const n = number(value);
    cell.classList.add("pnl-value");
    cell.dataset.pnl = n > 0 ? "gain" : n < 0 ? "loss" : "flat";
    cell.textContent = n === null ? "—" : signed.format(n) + unit;
  }

  function comparison(arms) {
    const rows = [];
    function metric(label, display, monetary = false) {
      const row = document.createElement("tr");
      const heading = document.createElement("th");
      heading.scope = "row";
      heading.textContent = label;
      row.append(heading);
      for (const arm of arms) {
        const cell = row.insertCell();
        cell.className = "number";
        if (monetary) pnl(cell, display(arm));
        else cell.textContent = display(arm);
      }
      rows.push(row);
    }
    metric("Neto terealisasi", a => a.net, true);
    metric("Neto hari ini (WIB)", a => a.today, true);
    metric("Drawdown maksimum", a => fmt(a.drawdown, amount));
    metric("BUY / SELL", a => fmt(a.buys) + " / " + fmt(a.sells));
    metric("SELL untung", a => a.sells > 0 ? fmt(a.wins) + " dari " + fmt(a.sells) : "—");
    metric("Posisi terbuka", a => a.position?.market || "Tidak ada");
    if (arms.some(a => a.position)) metric("Estimasi neto terbuka", a => a.position && a.open_net, true);
    el("rows").replaceChildren(...rows);
    const delta = arms.every(a => number(a.net) !== null) ? number(arms[1].net) - number(arms[0].net) : null;
    pnl(el("delta"), arms.some(a => a.sells > 0) ? delta : null, " USDT");
    el("context").textContent = arms.every(a => a.sells > 0)
      ? "Selisih hanya mencakup posisi yang sudah ditutup."
      : "Perbandingan belum lengkap sampai kedua strategi mencatat SELL.";

    const details = [];
    arms.forEach(({ position, last, blocked }, index) => {
      if (!position && !last && !blocked) return;
      const card = document.createElement("div");
      const title = document.createElement("h3");
      title.textContent = names[index];
      card.append(title);
      function line(text) {
        const p = document.createElement("p");
        p.textContent = text;
        card.append(p);
      }
      if (position) line(join("BUY " + position.market, when(position.opened_ms), "Batas saat ini " + fmt(position.minutes) + " menit"));
      if (last) line(join("SELL terakhir " + last.market, when(last.closed_ms), fmt(last.hold_minutes) + " menit",
        fmt(last.net, signed) + " USDT", last.reason));
      if (blocked) line(blocked);
      details.push(card);
    });
    el("activity").replaceChildren(...details);
  }

  function signal(latest) {
    el("market").textContent = latest
      ? join(latest.market, when(latest.signal_ms + 1), latest.admitted ? "Lolos seleksi" : "Dilewati")
      : "Menunggu pola lonjakan pertama";
    const risk = { low: "rendah", medium: "sedang", high: "tinggi" };
    el("forecast").textContent = latest && (latest.neighbors > 0 || number(latest.estimate) !== null) ? join(
      latest.minutes > 0 && fmt(latest.minutes) + " menit",
      number(latest.estimate) !== null && "Estimasi neto " + fmt(latest.estimate, signed) + " USDT",
      latest.neighbors > 0 && fmt(latest.wins) + "/" + fmt(latest.neighbors) + " pembanding untung",
      number(latest.estimate) !== null && risk[latest.risk] && "Risiko " + risk[latest.risk]) : "";
    el("reason").textContent = latest?.reason || "";
  }

  function render(data) {
    if (!["waiting", "running", "stale", "finished"].includes(data?.status)) data = null;
    const status = el("status");
    const age = Date.now() - data?.observed_ms;
    const stale = data?.status === "stale" || data?.status === "running" &&
      (!when(data.observed_ms) || age > 45000 || age < -5000);
    const finished = data?.status === "finished";
    const waiting = data?.status === "waiting";
    status.dataset.state = !data || stale ? "offline" : waiting ? "waiting" : finished ? "" : "ready";
    status.textContent = !data ? "Laporan tidak tersedia" : stale ? "Pembaruan terlambat"
      : waiting ? "Menunggu periode uji" : finished ? "Uji selesai" : "Simulasi aktif";
    el("period").textContent = data ? join(
      when(data.started_ms) && when(data.ends_ms) && when(data.started_ms) + " – " + when(data.ends_ms) + " WIB",
      when(data.observed_ms) && "Data " + when(data.observed_ms) + " WIB",
      !finished && age >= 0 && when(data.observed_ms) && fmt(Math.floor(age / 1000)) + " detik lalu") : "";
    el("note").textContent = data?.note || "";
    el("data").hidden = true;
    if (!data?.baseline || !data?.aggressive || waiting) return;
    el("ready").textContent = fmt(data.ready) + " / " + fmt(data.total);
    el("paired").textContent = data.paired
      ? join(fmt(data.paired) + " candle 5 menit dibandingkan", "Terakhir " + when(data.paired_ms) + " WIB")
      : "Menunggu candle 5 menit pertama dengan data kedua strategi.";
    for (const field of ["trained", "patterns", "qualified"]) el(field).textContent = fmt(data[field]);
    comparison([data.baseline, data.aggressive]);
    signal(data.latest);
    el("data").hidden = false;
  }

  const visible = () => !tab.hidden && !document.hidden;
  let timer, request;
  async function refresh() {
    if (!visible() || request) return;
    const controller = new AbortController();
    request = controller;
    try {
      const response = await fetch("/api/paper/adaptive-aggressive", {
        cache: "no-store", signal: AbortSignal.any([controller.signal, AbortSignal.timeout(10000)])
      });
      if (controller.signal.aborted) return;
      if (response.status === 401) return window.location.replace("/login");
      if (!response.ok) throw new Error("Paper report unavailable");
      const data = await response.json();
      if (!controller.signal.aborted && visible()) render(data);
    } catch {
      if (!controller.signal.aborted && visible()) render(null);
    } finally {
      request = null;
      if (visible()) timer = setTimeout(refresh, controller.signal.aborted ? 0 : 12000);
    }
  }

  function sync() {
    clearTimeout(timer);
    if (visible()) refresh();
    else request?.abort();
  }
  tab.addEventListener("dashboard:tab-activated", sync);
  tab.addEventListener("dashboard:tab-deactivated", sync);
  document.addEventListener("visibilitychange", sync);
  sync();
})();
