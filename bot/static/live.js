(() => {
  "use strict";

  const endpoint = "/api/trading/live";
  const panel = document.getElementById("live-trading-view");
  const field = (name) => document.getElementById(`trading-${name}`);
  const form = field("settings");
  const cap = field("cap");
  const lossCap = field("loss-cap");
  const buyCap = field("buy-cap");
  const inputs = [cap, lossCap, buyCap];
  const save = field("save");
  const reset = field("reset");
  const activate = field("activate");
  const pause = field("pause");
  const buyToggle = field("buy-toggle");
  const confirm = field("confirm");
  const btcReports = field("btc-reports");
  const btcBuyNote = field("buy-toggle-note").textContent;
  const btcGeneralNote = field("general-note").textContent;
  const orderLabels = {
    pending: "Menunggu hasil",
    processing: "Diproses",
    new: "Diterima",
    partial: "Terisi sebagian",
    filled: "Terisi",
    rejected: "Ditolak",
    expired: "Kedaluwarsa",
    canceled: "Dibatalkan",
    closed_without_record: "Ditutup di bot",
  };
  const stopLabels = {
    waiting: "Menunggu posisi",
    paused: "Dijeda",
    watching: "Memantau harga",
    dust: "Di bawah minimum jual",
    blocked: "Pemeriksaan tertahan",
    triggered: "Harga pemicu tercapai",
    pending: "Menunggu konfirmasi order",
    cooldown: "Menunggu pemeriksaan ulang",
  };
  const wib = new Intl.DateTimeFormat("id-ID", {
    timeZone: "Asia/Jakarta",
    day: "numeric",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
  const countFormat = new Intl.NumberFormat("id-ID");
  const netFormat = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 8, signDisplay: "exceptZero" });
  const percent = new Intl.NumberFormat("id-ID", { style: "percent", maximumFractionDigits: 2 });
  const plainDecimal = new Intl.NumberFormat("en-US", { useGrouping: false, maximumFractionDigits: 18 });
  let snapshot;
  let draftRevision = null;
  let saving = false;
  let confirmation;
  let refreshRequest;
  let timer;
  const orderKeys = new Map();
  let holdingsKey;
  let strategyKey;
  let decisionKey;
  let selectionKey;
  let turboPairKey;
  let homeKey;

  function text(name, value) {
    const node = field(name);
    if (node.textContent !== value) node.textContent = value;
  }

  function date(value) {
    return Number.isFinite(value) ? wib.format(value) : "—";
  }

  function amount(value, unit, precision) {
    if (value === null || value === undefined) return "—";
    const raw = String(value);
    const [whole, fraction] = (/[eE]/.test(raw) ? plainDecimal.format(value) : raw).split(".");
    const grouped = whole.replace(/\B(?=(\d{3})+(?!\d))/g, ".");
    const decimals = fraction?.slice(0, precision).replace(/0+$/, "");
    const number = decimals ? `${grouped},${decimals}` : grouped;
    return unit === "%" ? `${number}%` : `${number} ${unit}`;
  }

  function pnl(name, value) {
    const valid = value != null && value !== "" && Number.isFinite(Number(value));
    text(name, valid ? `${netFormat.format(value)} USDT` : "—");
    field(name).dataset.pnl = valid && value > 0 ? "gain" : valid && value < 0 ? "loss" : "flat";
  }

  function comparison(score) {
    const wins = score?.wins;
    const median = score?.median_net_usdt;
    if (!Number.isInteger(wins) || wins < 0 || wins > 25 || !Number.isFinite(median)) return null;
    return { wins: `${wins}/${score.neighbors === 15 ? 15 : 25} pembanding untung`, median: `Median ${netFormat.format(median)} USDT` };
  }

  function detail(cell, value) {
    const note = document.createElement("small");
    note.className = "execution";
    note.textContent = value;
    cell.append(note);
  }

  function showMessage(message, kind) {
    const flash = field("flash");
    flash.dataset.state = kind;
    text("flash", message);
    flash.hidden = !message;
  }

  function renderControls() {
    for (const input of inputs) input.disabled = !snapshot || saving;
    save.disabled = !snapshot || saving || draftRevision === null;
    reset.hidden = draftRevision === null;
    reset.disabled = saving;
    activate.hidden = snapshot?.enabled === true;
    activate.disabled = !snapshot || saving;
    pause.hidden = snapshot?.enabled !== true;
    pause.disabled = saving;
    buyToggle.hidden = snapshot?.enabled !== true;
    buyToggle.disabled = !snapshot || saving;
    text("buy-toggle", snapshot?.buy_paused ? "Lanjutkan BUY" : "Jeda BUY");
  }

  function addCell(row, value, alignRight = false) {
    const cell = row.insertCell();
    if (alignRight) cell.className = "number";
    cell.textContent = value;
    return cell;
  }

  function renderOrders(orders, multi = false) {
    const key = JSON.stringify(orders);
    if (orderKeys.get(multi) === key) return;

    const body = field(multi ? "multi-orders" : "orders");
    const rows = document.createDocumentFragment();
    if (multi) {
      const fills = orders.filter(order => Number(order.executed_qty) > 0);
      const count = side => fills.filter(order => order.side === side).length;
      text("fill-summary", orders.length
        ? `Dari ${orders.length} order terakhir, ${count("BUY")} BUY dan ${count("SELL")} SELL terisi sebagian atau penuh. Laba/rugi per SELL tercantum di nilai terisi.`
        : "Order yang dikirim ke Tokocrypto akan muncul di sini.");
    }
    if (orders.length === 0) {
      const row = document.createElement("tr");
      const empty = addCell(row, "Belum ada order riil.");
      empty.className = "table-empty";
      empty.colSpan = 7;
      rows.append(row);
    }

    for (const order of orders) {
      const row = document.createElement("tr");
      const base = multi ? order.market.split("/")[0] : "BTC";
      addCell(row, date(order.created_ms));
      const side = row.insertCell();
      if (multi) side.textContent = order.market;
      const action = side.appendChild(document.createElement("span"));
      action.className = "action";
      action.dataset.action = order.side;
      action.textContent = order.side === "BUY" ? "Beli" : "Jual";
      const status = addCell(row, orderLabels[order.status] || "Status belum tersedia");
      if (multi && order.reason) detail(status, order.reason.replace("AI kelanjutan HOME", "AI Momentum Lanjutan"));
      const prediction = multi && order.side === "BUY" ? order.prediction : null;
      const score = comparison(prediction);
      if (score && Number.isFinite(prediction.observed_ms) && Number.isInteger(prediction.horizon_minutes)
          && Number.isFinite(prediction.estimated_net_usdt)) {
        detail(status, `Verifikasi BUY · ${date(prediction.observed_ms)} WIB`);
        detail(status, `${prediction.turbo ? "Konfirmasi AI" : "Estimasi neto"} ${prediction.horizon_minutes} menit · ${netFormat.format(prediction.estimated_net_usdt)} USDT`);
        detail(status, `${score.wins} · ${score.median}`);
      }
      if (order.order_id || order.status === "closed_without_record") {
        const reference = document.createElement("small");
        reference.className = "execution";
        reference.textContent = order.order_id
          ? `Order ${order.order_id}`
          : "Dua pemeriksaan Tokocrypto tidak menemukan order atau transaksi terkait.";
        status.append(reference);
      }
      if (order.stop_trigger_price != null) {
        const trigger = document.createElement("small");
        trigger.className = "execution";
        trigger.textContent = `Stop-loss intrakandle · pemicu ${amount(order.stop_trigger_price, "USDT", 2)}`;
        status.append(trigger);
      }
      const submission = [
        [order.submission_http_status, "HTTP"],
        [order.submission_exchange_code, "Kode Tokocrypto"],
      ].filter(([code]) => Number.isInteger(code)).map(([code, label]) => `${label} ${code}`);
      if (submission.length) {
        const diagnostic = document.createElement("small");
        diagnostic.className = "execution";
        if (order.submission_http_status === 200 && order.submission_exchange_code === 3703) {
          submission.unshift("Format ID order ditolak Tokocrypto");
        }
        diagnostic.textContent = submission.join(" · ");
        status.append(diagnostic);
      }
      const fees = [
        [order.commission_base, base],
        [order.commission_quote, "USDT"],
      ].filter(([value]) => Number(value) > 0).map(([value, unit]) => amount(value, unit));
      addCell(row, amount(order.price, "USDT"), true);
      const quantity = addCell(row, amount(order.executed_qty, base), true);
      const quote = addCell(row, amount(order.executed_quote, "USDT"), true);
      if (multi && order.quantity != null) detail(quantity, "Diminta " + amount(order.quantity, base));
      if (multi && order.side === "SELL" && Number(order.executed_qty) > 0 && order.realized_usdt != null) {
        detail(quote, "P&L neto " + amount(order.realized_usdt, "USDT", 8));
      }
      addCell(row, order.fee_accounting_pending ? "Rekonsiliasi" : fees.join(" + ") || "—", true);
      if (multi) {
        const labels = ["Waktu (WIB)", "Pasangan", "Status", "Harga limit", "Jumlah terisi", "Nilai terisi", "Biaya"];
        for (const cell of row.cells) cell.dataset.label = labels[cell.cellIndex];
      }
      rows.append(row);
    }
    body.replaceChildren(rows);
    orderKeys.set(multi, key);
  }

  function renderStop(stop) {
    const mode = stop?.mode;
    field("intrabar-mode").dataset.state = mode === "active" ? "ready" : "waiting";
    text("intrabar-mode", mode === "active" ? "Mode eksekusi" : mode === "shadow" ? "Mode pantau" : "Menunggu worker");
    text("intrabar-status", stopLabels[stop?.status] || "Menunggu pemeriksaan");
    text("intrabar-message", stop?.message || "");
    text("intrabar-bid", amount(stop?.bid, "USDT", 2));
    text("intrabar-trigger", amount(stop?.trigger_price, "USDT", 2));
    text("intrabar-checked", date(stop?.checked_ms));
  }

  function setPilot(multi) {
    const pilot = multi ? "multi" : "btc";
    if (panel.dataset.pilot === pilot) return;
    panel.dataset.pilot = pilot;
    for (const name of ["multi-nav", "scanner", "portfolio", "multi-risk", "day", "btc-notice", "btc-label"]) {
      field(name).hidden = !multi;
    }
    field("btc-nav").hidden = multi;
    btcReports.open = !multi;
    text("overview", multi
      ? "Multi-koin · Order otomatis memakai saldo spot USDT Tokocrypto. Maksimal satu posisi terbuka."
      : "Order otomatis BTC/USDT memakai saldo spot Tokocrypto.");
    text("settings-title", multi ? "Posisi dan risiko multi-koin" : "Pengaturan order riil");
    text("orders-title", multi ? "Order riil pilot BTC sebelumnya" : "Order riil terakhir");
    text("general-note", multi
      ? "Angka di atas menunjukkan batas efektif. Jika batas umum lebih tinggi, bot tetap mengikuti batas strategi."
      : btcGeneralNote);
    text("buy-toggle-note", multi
      ? "Jeda BUY tetap mengizinkan SELL. Jeda semua menghentikan BUY dan SELL baru, termasuk stop-loss. Bot tetap memeriksa order yang sudah dikirim."
      : btcBuyNote);
  }

  function renderHome(home, n) {
    const section = field("home");
    if (!section) return;
    section.hidden = !home?.enabled;
    if (section.hidden) return;
    const key = JSON.stringify(home);
    if (key === homeKey) return;
    const state = {running: "Bukti fase terakhir cukup", warming: "Mengumpulkan bukti", unavailable: "Data belum tersedia"};
    const phase = {early: "Fase awal", continuation: "Lanjutan", exhaustion: "Mulai melemah", neutral: "Netral"};
    const rate = value => Number.isFinite(value) && value >= 0 && value <= 1 ? percent.format(value) : "—";
    const status = field("home-status");
    status.dataset.state = home.status;
    text("home-status", [state[home.status] || "Menunggu data", home.day && `${home.day} WIB`,
      `${n(home.recorded)} sinyal`].filter(Boolean).join(" · "));
    const additional = home.mode === "additional";
    text("home-policy", additional
      ? `Setelah veto AI Turbo, ${n(home.extra)} sinyal lolos jalur tambahan dan ${n(home.filled)} BUY terisi. BUY perlu bukti cukup dan tetap melalui pemeriksaan risiko.`
      : "Model membantu mengurutkan kandidat. Semua syarat BUY tetap berlaku.");
    const last = home.latest;
    for (const id of Object.keys(phase)) {
      text("home-" + id, n(home.phases?.[id]));
      field("home-" + id).dataset.current = String(last?.phase === id);
    }
    field("home-forecast").hidden = !last;
    text("home-latest", last
      ? `${last.market} · ${phase[last.phase] || "Fase belum diketahui"} · ${date(last.observed_ms)} WIB`
      : "Menunggu kandidat pertama.");
    if (last) {
      const motion = [];
      if (Number.isFinite(last.change)) motion.push(`Harga 1 menit ${n(last.change)}%`);
      if (Number.isFinite(last.volume)) motion.push(`volume ${n(last.volume)}×`);
      if (Number.isFinite(last.latency_ms)) motion.push(`jeda sejak candle tutup ${n(last.latency_ms / 1000)} detik`);
      text("home-motion", motion.join(" · "));
      pnl("home-net3", last.net3);
      pnl("home-net5", last.net5);
      text("home-probability", rate(last.probability));
      const freshness = !last.latest ? "Belum ada waktu hasil terverifikasi"
        : last.fresh ? "Hasil terbaru dalam 12 menit" : "Hasil terbaru sudah kedaluwarsa";
      const verdict = last.extra ? "Lolos model tambahan saat dinilai. Order memerlukan verifikasi."
        : !last.ready ? "Bukti belum cukup." : additional ? "Tidak melalui jalur tambahan." : "Untuk prioritas BUY.";
      text("home-neighbors", `${n(last.n)} pembanding · ${n(last.local)} dari pair ini. `
        + `Bukti fase ini dengan harga saat keputusan · ${n(last.aligned)}/30 pembanding · ${n(last.markets)}/8 pair · `
        + `${n(last.hours)}/6 jam berbeda. ${freshness}. ${verdict}`);
    }
    const recovery = rate(last?.recovery);
    const forecast = recovery === "—" ? "Menunggu data pemulihan" : `Peluang pulih ${recovery}`;
    text("home-recovery", [forecast, last && `${n(last.recovery_n)} pembanding`,
      last?.adverse && "Peluang pemulihan rendah"].filter(Boolean).join(" · "));
    text("home-exit", home.exit_mode === "tighten"
      ? `AI dapat memperpendek penantian jika peluang pulih rendah dan bukti cukup. Hari ini ${n(home.shortened)} kali dipersingkat.`
      : "Prediksi hanya untuk pemantauan. Aturan SELL tetap berlaku.");
    text("home-learning", `Latihan 7 hari · ${n(home.trained)} contoh dari ${n(home.markets)} pair, termasuk ${n(home.aligned)} dengan harga saat keputusan.`);
    const results = (home.results || []).filter(row => row.minutes === 3 || row.minutes === 5);
    const hasData = results.some(row => row.count || row.pending || row.missing);
    field("home-waiting").hidden = hasData;
    field("home-results").hidden = !hasData;
    text("home-waiting", home.status === "unavailable" ? "Data simulasi belum tersedia." : "Menunggu hasil 3 dan 5 menit.");
    field("home-rows").replaceChildren(...results.map(row => {
      const tr = document.createElement("tr");
      const cell = (value, tag = "td") => {
        const el = document.createElement(tag);
        el.textContent = value;
        tr.append(el);
        return el;
      };
      const net = (value, count) => {
        const available = count > 0 && Number.isFinite(value);
        const el = cell(available ? netFormat.format(value) : "—");
        if (available) el.dataset.pnl = value > 0 ? "gain" : value < 0 ? "loss" : "flat";
      };
      cell(`${row.minutes} menit`, "th").scope = "row";
      cell(row.count ? `${n(row.wins)} / ${n(row.count)}` : "—");
      net(row.net, row.count);
      cell(n(row.pending));
      cell(n(row.missing));
      cell(n(row.scanner_count));
      net(row.matched_net, row.scanner_count);
      net(row.scanner_net, row.scanner_count);
      return tr;
    }));
    homeKey = key;
  }

  function renderTurboExit(exit, n) {
    field("turbo-exit").hidden = !exit;
    if (!exit) return;
    field("turbo-exit-rule").hidden = !exit.enabled;
    const active = exit.enabled && exit.active;
    const status = !exit.enabled ? "Nonaktif" : active ? "Menunggu pemulihan" : "Aktif";
    text("turbo-exit-status", `${status} · ${n(exit.started_today)} kali menunggu hari ini`);
    const time = active && exit.deadline_ms ? `Batas SELL ${date(exit.deadline_ms)} WIB`
      : exit.latest_ms ? `Terakhir ${date(exit.latest_ms)} WIB` : "";
    text("turbo-exit-detail", [exit.market, time, exit.note].filter(Boolean).join(" · "));
  }

  function renderTurboVeto(veto, n) {
    field("turbo-veto").hidden = !veto;
    if (!veto) return;
    const unavailable = veto.status === "unavailable";
    const summary = veto.total
      ? `${n(veto.total)} sinyal · ${n(veto.blocked_after_pass)} lolos AI Turbo tetapi diveto model tambahan · ${n(veto.unknown)} penilaian tidak lengkap`
      : unavailable ? "" : "Menunggu penilaian Turbo.";
    text("turbo-veto-summary", [veto.day && `${veto.day} WIB`, summary,
      unavailable && "Hasil simulasi belum tersedia."].filter(Boolean).join(" · "));
    field("turbo-veto-results").hidden = !veto.total;
    if (!veto.total) return;
    const labels = {paired: "AI Turbo saja", additional: "Model tambahan saja", both: "Keduanya",
      neither: "Tanpa veto", unknown: "Data tidak lengkap"};
    const ratio = (wins, count) => !unavailable && count ? `${n(wins)}/${n(count)}` : "—";
    field("turbo-veto-rows").replaceChildren(...veto.groups.map(group => {
      const row = document.createElement("tr");
      const heading = document.createElement("th");
      heading.scope = "row";
      heading.textContent = labels[group.id] || labels.unknown;
      row.append(heading);
      const cell = value => {
        const td = document.createElement("td");
        td.textContent = value;
        row.append(td);
        return td;
      };
      cell(n(group.count));
      cell(ratio(group.wins3, group.count3));
      cell(ratio(group.wins5, group.count5));
      const base = cell(ratio(group.wins, group.complete));
      if (!unavailable && group.complete) detail(base, `${n(group.losses)} rugi · ${n(group.flat)} impas`);
      const net = !unavailable && group.complete ? group.net : null;
      cell(Number.isFinite(net) ? netFormat.format(net) : "—").dataset.pnl = net > 0 ? "gain" : net < 0 ? "loss" : "flat";
      return row;
    }));
  }

  function renderTurboPair(model, n, exit, veto) {
    const section = field("turbo-pair");
    if (!section) return;
    section.hidden = !model?.enabled;
    if (section.hidden) return;
    const key = JSON.stringify([model, exit, veto]);
    if (key === turboPairKey) return;
    const state = {running: "Aktif", stale: "Data terlambat", waiting: "Menunggu data"}[model.status] || "Belum siap";
    const status = field("turbo-pair-status");
    status.dataset.state = model.status;
    text("turbo-pair-status", state + (model.cutoff ? ` · Data hingga ${date(model.cutoff)} WIB` : ""));
    text("turbo-pair-counts", `Hari ini · ${n(model.evaluated)} dinilai · ${n(model.qualified)} lolos model · ${n(model.blocked)} tertahan`);
    const last = model.latest;
    text("turbo-pair-latest", last ? `${last.market} · ${date(last.signal)} WIB` : "Menunggu kandidat Turbo.");
    field("turbo-pair-forecast").hidden = !last;
    if (last) {
      const motion = [];
      if (Number.isFinite(last.change_pct)) motion.push(`Harga 1 menit ${n(last.change_pct)}%`);
      if (Number.isFinite(last.volume_ratio)) motion.push(`volume ${n(last.volume_ratio)}×`);
      if (last.n && Number.isInteger(last.rich)) motion.push(`${n(last.rich)}/${n(last.n)} pembanding dengan data rinci`);
      field("turbo-pair-motion").hidden = !motion.length;
      text("turbo-pair-motion", motion.join(" · "));
      for (const h of [3, 5]) {
        pnl("turbo-pair-net" + h, last["net" + h]);
        text("turbo-pair-wins" + h, last.n ? `${n(last["wins" + h])}/${n(last.n)} pembanding untung` : "Belum ada pembanding");
      }
      const budget = Number.isFinite(last.budget) ? ` · Nominal ${n(last.budget)} USDT` : "";
      text("turbo-pair-exit", Number.isFinite(last.path_net)
        ? `Estimasi bersih setelah biaya · ${netFormat.format(last.path_net)} USDT${budget}` : "Estimasi bersih belum tersedia.");
      text("turbo-pair-neighbors", last.missed
        ? `Di antara pembanding ada ${n(last.missed)} BUY yang pernah dilewati. ${n(last.continued)} tetap untung di kedua durasi dan ${n(last.faded)} kehilangan laba di menit ke-5.` : "");
      const decision = last.passed ? "Lolos model" : "Tertahan";
      text("turbo-pair-reason", last.reason ? `${decision} · ${last.reason}` : decision);
    }
    text("turbo-pair-training", `${n(model.trained)} sinyal latih dari ${n(model.markets)} pair dengan hasil pada kedua durasi.`);
    const pattern = model.pattern;
    field("turbo-pair-pattern").hidden = !pattern;
    if (pattern) {
      text("turbo-pair-pattern", `Pola lonjakan · ${n(pattern.rich)} contoh latih dengan data rinci, ${n(pattern.legacy)} dengan data dasar. Hari ini ${n(pattern.captured)} sinyal direkam rinci, termasuk yang tertahan sebelum penilaian.`);
    }
    text("turbo-pair-missed", model.missed
      ? `${n(model.missed_wins)} dari ${n(model.missed)} BUY yang dilewati sempat untung di menit ke-3 atau ke-5 dalam simulasi.`
      : "Belum ada BUY yang dilewati dengan hasil lengkap.");
    text("turbo-pair-continuation", model.missed
      ? `${n(model.continued)} untung di kedua durasi · ${n(model.faded)} untung di menit ke-3 lalu impas atau rugi di menit ke-5.` : "");
    const examples = field("turbo-pair-examples");
    examples.hidden = !model.examples?.length;
    examples.replaceChildren(...(model.examples || []).slice(0, 3).map(row => {
      const item = document.createElement("li");
      const label = document.createElement("strong");
      label.textContent = row.market;
      detail(label, date(row.signal) + " WIB");
      item.append(label);
      for (const h of [3, 5]) {
        const result = document.createElement("span");
        const net = row["net" + h];
        result.textContent = Number.isFinite(net) ? `${netFormat.format(net)} USDT` : "—";
        result.dataset.pnl = net > 0 ? "gain" : net < 0 ? "loss" : "flat";
        detail(result, h + " menit");
        item.append(result);
      }
      return item;
    }));
    renderTurboExit(exit, n);
    renderTurboVeto(veto, n);
    turboPairKey = key;
  }

  function renderSelection(data, dahono) {
    field("selection").hidden = field("selection-link").hidden = !data;
    if (!data) return;
    const n = value => Number.isFinite(value) ? countFormat.format(value) : "—";
    const opinion = (result, latency) => {
      const label = {approved: "Setuju", veto: "Tolak", pending: "Menunggu", timeout: "Waktu habis", unconfirmed: "Belum terkonfirmasi",
        quota: "Kuota habis", no_key: "Kunci belum dimuat"}[result] || "Gagal";
      return label + (Number.isFinite(latency) ? ` · ${n(latency)} ms` : "");
    };
    text("selection-day", `${data.day} · WIB`);
    text("selection-policy", `Turbo memeriksa hingga ${n(data.limit)} kandidat per menit. Semua batas risiko tetap berlaku dan hanya satu posisi boleh terbuka.`);
    for (const key of ["checked", "extra", "rejected", "passed", "orders"]) {
      text("selection-" + key, n(data[key]));
    }
    text("selection-minutes", `${n(data.minutes)} menit dengan pemeriksaan`);
    renderHome(data.home, n);
    renderTurboPair(data.turbo_pair, n, data.adaptive_exit, data.veto);
    const near = dahono?.near;
    field("selection-near").hidden = !near;
    if (near) {
      text("selection-counts", `${n(near.approved)} setuju · ${n(near.veto)} tolak · ${n(near.pending)} menunggu · ${n(near.failed)} gagal`);
      const last = near.latest;
      text("selection-last", last ? `${last.market} · ${opinion(last.result, last.latency)} · ${date(last.requested)} WIB`
        : "Belum ada pendapat kedua hari ini.");
      const usage = near.limit ? `${n(near.calls)}/${n(near.limit)} pendapat kedua` : "Pendapat kedua nonaktif";
      const offered = Number.isFinite(data.offered) ? `${n(data.offered)} kandidat sebelum kuota dan jadwal · ` : "";
      const pacing = near.limit ? ` · Maks. 1 per slot ${(1440 / near.limit).toLocaleString("id-ID", {maximumFractionDigits: 1})} menit` : "";
      text("selection-budget", `${offered}${usage} · ${n(dahono.calls)}/${n(dahono.limit)} panggilan hari ini${pacing}`);
    }
    const reasons = data.reasons || [], recent = data.recent || [];
    const key = JSON.stringify([reasons, recent, data.turbo_pair?.enabled]);
    if (key === selectionKey) return;
    const node = (tag, value) => {
      const el = document.createElement(tag);
      el.textContent = value;
      return el;
    };
    field("selection-none").hidden = reasons.length > 0;
    field("selection-reasons").replaceChildren(...reasons.slice(0, 3).map(item => {
      const li = document.createElement("li");
      li.append(node("strong", n(item.count)), node("span", item.reason));
      return li;
    }));
    field("selection-empty").hidden = recent.length > 0;
    field("selection-recent").hidden = field("selection-legend").hidden = !recent.length;
    text("selection-legend", data.turbo_pair?.enabled
      ? "Nomor menunjukkan urutan pemeriksaan dalam satu menit. AI Turbo menampilkan estimasi bersih dalam USDT dan jumlah pembanding untung. Persentase berasal dari model tambahan. Tanda — berarti prediksi belum tersedia."
      : "Nomor menunjukkan urutan pemeriksaan dalam satu menit. Prediksi menampilkan estimasi imbal hasil bersih dan peluang untung setelah biaya. Tanda — berarti prediksi belum tersedia.");
    const states = {checking: "Diperiksa", rejected: "Ditolak", passed: "Lolos verifikasi",
      submitted: "Order dikirim", blocked: "Tertahan"};
    const prediction = (minutes, score, paired) => {
      const cell = document.createElement("div");
      const hasScore = Number.isFinite(score?.p) && Number.isFinite(score?.net);
      cell.append(node("small", `${minutes} menit`));
      if (paired) {
        const net = paired["net" + minutes];
        const result = node("b", Number.isFinite(net) ? `${netFormat.format(net)} USDT` : "—");
        result.dataset.pnl = net > 0 ? "gain" : net < 0 ? "loss" : "flat";
        cell.append(result);
        if (paired.n) cell.append(node("small", `${n(paired["wins" + minutes])}/${n(paired.n)} untung`));
        if (score?.veto) cell.append(node("small", "Veto model tambahan"));
        return cell;
      }
      if (!hasScore) {
        cell.append(node("span", "—"));
        return cell;
      }
      const value = node("b", (score.net > 0 ? "+" : "") + percent.format(score.net));
      value.dataset.pnl = score.net > 0 ? "gain" : score.net < 0 ? "loss" : "flat";
      cell.append(value, node("small", `Peluang ${percent.format(score.p)}`));
      if (score.veto) cell.append(node("small", "Veto model"));
      return cell;
    };
    field("selection-recent").replaceChildren(...recent.map(item => {
      const li = document.createElement("li");
      const market = document.createElement("div");
      market.append(node("strong", `#${n(item.rank)} · ${item.market}`),
        node("small", item.trigger || "Sinyal BUY"), node("small", date(item.observed) + " WIB"));
      const decision = document.createElement("div");
      const status = node("b", states[item.status] || "Belum selesai");
      status.dataset.status = item.status;
      decision.append(status);
      if (item.stage) decision.append(node("span", " · " + item.stage));
      const reason = item.status === "submitted" && orderLabels[item.order_status]
        ? orderLabels[item.order_status] : item.reason;
      if (reason) decision.append(node("small", reason));
      if (item.opinion) decision.append(node("small", "Pendapat kedua · " + opinion(item.opinion, item.latency)));
      li.append(market, decision, prediction(3, item.m3, item.paired), prediction(5, item.m5, item.paired));
      return li;
    }));
    selectionKey = key;
  }

  function renderProfit(data) {
    field("profit").hidden = field("profit-link").hidden = !data;
    if (!data) return;
    const waiting = data.status === "waiting";
    field("profit-body").hidden = waiting;
    text("profit-time", waiting ? "Menunggu pengukuran pertama" :
      (data.status === "running" ? "Diperbarui " : "Data terlambat · ") + date(data.observed) + " WIB");
    if (waiting) return;
    const num = (v, n = 4) => Number.isFinite(v) ? v.toLocaleString("id-ID", {maximumFractionDigits: n}) : "—";
    const bp = v => num(v, 2) + " bp";
    const live = data.live;
    pnl("profit-net", live.count ? live.net : null);
    text("profit-start", "Sejak " + date(data.start) + " WIB · hanya order riil");
    text("profit-stats", live.count ? `${live.wins}/${live.count} untung · Profit factor ${num(live.factor, 2)} · Drawdown maks. ${num(live.drawdown)} USDT` : "Belum ada posisi baru yang selesai.");
    const g = data.gates || {};
    text("profit-gates", `${g.pass || 0} lolos · ${g.cost || 0} veto biaya · ${g.model || 0} veto model`);
    const r = data.review;
    text("profit-review", r ? `${r.market} · impas ${bp(r.cost)} · ${date(r.observed)} WIB` : "Menunggu kandidat final.");
    const exit = data.turbo_exit;
    field("profit-turbo-exit").hidden = !exit;
    if (exit) {
      text("profit-turbo-result", exit.count
        ? `Rata-rata neto per sinyal · kandidat pertama ${num(exit.original.net)} USDT · pilihan AI ${num(exit.chosen.net)} USDT`
        : "Menunggu hasil lengkap menit ke-3 dan ke-5 untuk kedua pilihan.");
      text("profit-turbo-coverage", `24 jam · ${num(exit.count)}/${num(exit.total)} kelompok dibandingkan · ${num(exit.different)} pilihan berbeda · ${num(exit.overlap)} bertumpuk · ${num(exit.unmatched)} belum lengkap`);
    }
    const models = {"3m": "Turbo 1 menit · hasil 3 menit", "1m": "Turbo 1 menit · hasil 5 menit",
      "5m": "Sinyal 5 menit · model 15 menit"};
    field("profit-models").replaceChildren(...Object.keys(models).filter(key => data[key]).map(key => {
      const card = document.createElement("article");
      const line = (tag, value, muted = false) => {
        const node = document.createElement(tag);
        node.textContent = value;
        if (muted) node.className = "subtle";
        card.append(node);
      };
      const m = data[key], v = m.validation, p = m.paired, x = m.example;
      line("h3", models[key]);
      line("strong", !m.ready ? "Mengumpulkan data" : v.validated ? "Veto bersyarat" : "Prioritas tanpa veto model");
      line("p", `${num(m.training)} contoh latih · ${num(m.positives)} untung · ${v.count} hasil uji baru`);
      if (Number.isInteger(m.exit_training)) line("p", `${num(m.exit_training)} contoh untuk simulasi keluar pada menit ke-3 atau ke-5.`, true);
      line("p", v.count ? `Brier ${num(v.error, 6)} · acuan ${num(v.base, 6)}` : "Belum ada skor yang bisa dibandingkan.", true);
      if (x) line("p", `Contoh simulasi · ${x.market} · peluang untung ${percent.format(x.p)} · estimasi ${num(8*x.expected)} USDT · ${date(x.observed)} WIB`);
      line("p", `24 jam · ${m.over}/${m.total} di atas 120 bp, termasuk ${m.rounded} akibat pembulatan · ${m.missing} hasil tidak terukur`, true);
      if (key === "5m") {
        if (!Number.isInteger(p.legacy)) return card;
        line("p", `Simulasi BUY yang lolos scanner mengikuti durasi tiap pilihan, 15 hingga 240 menit. ${num(p.legacy)} kelompok lama dikecualikan.`, true);
      }
      line("p", p.count ? `Simulasi kandidat pertama yang layak → pilihan AI · ${p.count} kelompok terukur, ${p.different} berubah` : "Menunggu dua pilihan yang layak dan terukur.");
      if (Number.isInteger(m.legacy_excluded)) {
        line("p", `Dikecualikan · ${num(m.legacy_excluded)} sampel lama tanpa bukti ukuran BUY · ${num(p.overlap)} kelompok bertumpuk · ${num(p.unmatched)} kelompok tanpa dua hasil lengkap`, true);
      }
      if (p.count) {
        line("p", `Rata-rata impas ${bp(p.original.cost)} → ${bp(p.chosen.cost)} · neto ${num(p.original.net)} → ${num(p.chosen.net)} USDT per sinyal`);
      }
      return card;
    }));
    const c = data.comparison;
    text("profit-ai", c.local.count ? `Dampak veto pada ${c.local.count} kandidat terukur · ${netFormat.format(-c.veto.net)} USDT`
      : "Belum ada hasil terukur. Kandidat yang tidak masuk pasar hanya dinilai melalui simulasi.");
    const labels = {local:"Semua kandidat lokal", approved:"Disetujui DeepSeek", veto:"Diveto DeepSeek",
      fallback:"Cadangan lokal", filtered:"Sesudah veto", cost:"Veto biaya sebelum API", model:"Veto model sebelum API"};
    field("profit-decisions").replaceChildren(...Object.entries(labels).map(([key, label]) => {
      const tr = document.createElement("tr"), item = c[key];
      tr.insertCell().textContent = label;
      tr.insertCell().textContent = `${item.count} / ${item.total}`;
      tr.insertCell().textContent = item.count ? item.wins : "—";
      const cell = tr.insertCell();
      cell.textContent = item.count || (key === "filtered" && c.local.count) ? num(item.net, 6) : "—";
      cell.dataset.pnl = item.net > 0 ? "gain" : item.net < 0 ? "loss" : "flat";
      return tr;
    }));
  }

  function renderStrategies(multi) {
    renderSelection(multi?.selection, multi?.dahono);
    renderProfit(multi?.profit);
    const combined = multi?.combined === true;
    const rules = Array.isArray(multi?.strategies) ? multi.strategies : [];
    const assessments = Array.isArray(multi?.last_decisions) ? multi.last_decisions : [];
    field("strategy").hidden = field("strategy-link").hidden = !combined;
    field("assessments").hidden = field("assessments-link").hidden = !combined;
    const cooldowns = Object.entries(multi?.cooldowns ?? {})
      .filter(([, until]) => Number.isFinite(until) && until > Date.now())
      .sort(([, a], [, b]) => a - b)
      .map(([market, until]) => `${market} hingga ${date(until)} WIB`);
    field("cooldowns").hidden = !combined || !cooldowns.length;
    text("cooldowns", cooldowns.length ? `Jeda BUY setelah rugi · ${cooldowns.join(" · ")}` : "");
    if (!combined) return;

    text("strategy-scope", rules.length ? `${rules.length} aturan terkonfigurasi` : "Menunggu daftar aturan");
    const d = multi.dahono;
    field("dahono").hidden = !d;
    if (d) {
      const mode = !d.configured ? "Kunci belum dimuat · AI lokal" : d.calls >= d.limit
        ? "Kuota habis · AI lokal" : "Veto BUY aktif · AI lokal saat API gagal";
      text("dahono-status", `${mode} · ${d.calls}/${d.limit} panggilan total hari ini`);
      text("dahono-counts", `AI lokal meloloskan ${d.local} · DeepSeek setuju ${d.approved.total} · veto ${d.veto} · cadangan ${d.fallback.total} · menunggu ${d.pending}`);
      const summary = s => s.closed ? `${s.wins}/${s.closed} posisi untung · neto ${netFormat.format(s.net)} USDT` : "Belum ada posisi selesai";
      text("dahono-approved", "Disetujui keduanya · " + summary(d.approved));
      text("dahono-local", "Cadangan AI lokal · " + summary(d.fallback));
      const last = d.latest;
      const labels = {approved:"Setuju", veto:"Veto", timeout:"Waktu habis", pending:"Menunggu",
        quota:"Kuota habis", no_key:"Kunci belum dimuat", invalid:"Respons tidak valid atau koneksi gagal"};
      text("dahono-last", last ? `${date(last.requested)} WIB · ${last.market} · ${labels[last.result] || last.result}${last.latency == null ? "" : " · " + last.latency + " ms"}` : "Menunggu kandidat BUY pertama.");
    }
    const t = multi.turbo;
    field("turbo").hidden = !t;
    if (t) {
      const markets = t.top.length ? " · " + t.top.join(", ") : "";
      text("turbo-radar", t.status === "running"
        ? `${date(t.observed_ms)} WIB · ${t.ready}/${t.total} pair dengan data volume · ${t.hints} kandidat sebelum verifikasi${markets}`
        : "Menunggu radar baru. BUY Turbo diblokir.");
      const summary = s => `${s.wins}/${s.count} posisi untung · neto ${netFormat.format(s.net)} USDT`;
      text("turbo-result", t.turbo.count ? "Turbo · " + summary(t.turbo) : "Belum ada posisi Turbo selesai.");
      text("turbo-history", t.overall.count ? `Seluruh strategi live · ${summary(t.overall)} · ${t.overall.predicted} dengan prediksi tersimpan` : "Belum ada SELL selesai.");
    }
    const nextStrategy = JSON.stringify(rules);
    if (strategyKey !== nextStrategy) {
      field("rules").replaceChildren(...rules.map(rule => {
        const item = document.createElement("div");
        const label = document.createElement("dt");
        const role = document.createElement("dd");
        label.textContent = rule.label;
        role.textContent = rule.role;
        item.append(label, role);
        return item;
      }));
      strategyKey = nextStrategy;
    }

    const nextDecisions = JSON.stringify(assessments);
    if (decisionKey === nextDecisions) return;
    field("assessments-empty").hidden = assessments.length > 0;
    field("decisions").hidden = !assessments.length;
    const entries = [...assessments].sort((a, b) => b.observed_ms - a.observed_ms).map(item => {
      const row = document.createElement("li");
      const market = document.createElement("strong");
      market.textContent = item.market;
      const observed = document.createElement("small");
      observed.textContent = date(item.observed_ms);
      market.append(observed);
      const analysis = document.createElement("div");
      const trigger = document.createElement("span");
      trigger.textContent = (item.trigger || "Sinyal") + (item.dynamic_trend ? " · Tren dinamis" : "");
      const verdict = document.createElement("b");
      verdict.dataset.passed = String(item.admitted === true);
      verdict.textContent = item.admitted === true ? "Lolos filter" : "Dilewati";
      const reason = document.createElement("small");
      reason.textContent = item.reason || "—";
      analysis.append(trigger, verdict, reason);
      const score = item.exit_trained === true ? comparison(item) : null;
      if (score) detail(analysis, `Simulasi aturan SELL · ${score.wins} · ${score.median}`);
      const estimate = document.createElement("div");
      estimate.className = "pnl-value";
      const net = item.estimated_net_usdt;
      estimate.textContent = net != null && net !== "" && Number.isFinite(Number(net))
        ? `${netFormat.format(net)} USDT` : "—";
      estimate.dataset.pnl = net > 0 ? "gain" : net < 0 ? "loss" : "flat";
      const duration = document.createElement("small");
      duration.textContent = item.horizon_minutes ? `Estimasi ${item.horizon_minutes} menit` : "Estimasi neto";
      estimate.append(duration);
      row.append(market, analysis, estimate);
      return row;
    });
    field("decisions").replaceChildren(...entries);
    decisionKey = nextDecisions;
  }

  function renderCrossover(scan, observed) {
    const counts = [scan?.total, scan?.scanned, scan?.detected, scan?.qualified, scan?.added];
    const current = Number.isSafeInteger(scan?.active_ms) && scan.active_ms > 0
      && observed >= scan.active_ms && observed - scan.active_ms < 300_000
      && counts.every((n, i) => Number.isInteger(n) && n >= 0 && (!i || n <= counts[i - 1]));
    field("crossover").hidden = !current;
    if (!current) return;
    text("cross-scanned", `${scan.scanned} / ${scan.total}`);
    text("cross-time", `Penutupan ${date(scan.active_ms)} WIB`);
    for (const key of ["detected", "qualified", "added"]) {
      text("cross-" + key, countFormat.format(scan[key]));
    }
  }

  function renderScanner(multi) {
    const { candidate, last_observed_ms: observed, coverage } = multi;
    const now = Date.now();
    const age = now - observed;
    const end = multi.scanner_ends_ms;
    const finished = multi.scanner_status === "finished" || (Number.isFinite(end) && end <= now);
    const closing = Number.isFinite(end) && end - now <= 15 * 60_000;
    const status = finished ? "finished" : multi.scanner_status;
    // Match the maximum scanner age accepted by multi_signals.pick().
    const fresh = !finished && status !== "stale" && Number.isFinite(observed) && age >= -5000 && age <= 25_000;
    const row = fresh && !closing ? candidate : null;
    const combined = multi.combined === true;
    const horizons = combined || multi.opportunities_enabled === true;
    renderCrossover(combined && fresh && !coverage?.reason ? coverage?.crossover : null, observed);
    field("readiness").update?.(horizons ? coverage : null, observed, status);
    field("pilot").hidden = !Number.isFinite(end) && !finished;
    field("pilot").dataset.warning = String(finished || (Number.isFinite(end) && end - now <= 86_400_000));
    let period = `Periode scanner berakhir ${date(end)} WIB. Setiap BUY memerlukan sisa waktu yang cukup sesuai durasinya.`;
    if (finished) period = "Periode scanner berakhir. BUY baru menunggu periode berikutnya.";
    else if (closing) period = `Waktu tersisa terlalu singkat untuk BUY baru. Scanner berakhir ${date(end)} WIB.`;
    else if (coverage?.continuous_scan === true) {
      const renew = coverage.renew_at_ms;
      period = !fresh ? "Menunggu pembaruan status scanner 24/7."
        : Number.isFinite(renew) && renew > now ? `Scanner 24/7 · Perpanjangan otomatis dijadwalkan ${date(renew)} WIB.`
          : `Menunggu perpanjangan scanner. Periode saat ini sampai ${date(end)} WIB.`;
    }
    text("pilot", period);
    text("expected-label", row?.horizon_minutes ? `Estimasi neto ${row.horizon_minutes} menit`
      : horizons ? "Estimasi neto" : "Estimasi neto 15 menit");
    field("long-models").hidden = !combined;
    if (combined) {
      const total = coverage?.shortlisted;
      const ratio = n => fresh && total > 0 && Number.isInteger(n) ? `${n} / ${total}` : "—";
      text("model-180", ratio(coverage?.model180_ready));
      text("model-240", ratio(coverage?.model240_ready));
      text("model-exit", ratio(coverage?.exit_ready));
      text("model-complete", `Enam horizon lengkap · ${ratio(coverage?.long_ready)}`);
    }
    text("forecast-policy", combined
      ? "AI Multi-Horizon · 15, 30, 60, 120, 180 dan 240 menit. Minimal 15 dari 25 pembanding untung (60%). Median dan estimasi laba setelah biaya harus positif."
      : horizons
      ? `AI Multi-Horizon · 15, 30, 60 dan 120 menit. Ukuran BUY menyesuaikan volume. Model lengkap untuk ${coverage?.horizon_ready ?? 0} kandidat.`
      : "Estimasi bersih berdasarkan 15 menit.");
    const scannerState = finished ? "Periode selesai" : !fresh ? "Data terlambat"
      : status === "partial" ? "Cakupan sebagian" : "Diperbarui";
    text("scan-time", observed ? `${scannerState} · ${date(observed)} WIB` : "Menunggu pemindaian");
    text("candidate", row?.market ?? "—");
    text("signal", row?.signal
      ? row.signal + (row.signal_ms ? ` · ${date(row.signal_ms)} WIB` : "") : "");
    text("ready", fresh && coverage?.ready != null && coverage.shortlisted != null
      ? `${coverage.ready} / ${coverage.shortlisted} kandidat` : "—");
    text("universe", coverage?.total == null ? "" : `${coverage.total} pasangan USDT`);
    const probability = row?.probability;
    text("probability", probability != null && probability >= 0 && probability <= 1 ? percent.format(probability) : "—");
    const score = combined && row?.exit_trained === true ? comparison(row) : null;
    field("wins").hidden = field("median").hidden = !score;
    text("wins", score?.wins ?? "");
    text("median", score?.median ?? "");
    pnl("expected", row?.estimated_net_usdt);
    text("reason", finished || closing ? "Jendela BUY sudah ditutup untuk periode ini."
      : !fresh ? "Menunggu data scanner terkini."
        : row?.reason || coverage?.reason || "Belum ada kandidat BUY yang lolos.");
  }

  function renderHold(multi) {
    const adaptive = multi.adaptive_hold === true;
    const opened = multi.opened_ms;
    const minutes = adaptive ? multi.hold_minutes ?? 15 : 15;
    const maximum = multi.max_hold_minutes ?? 120;
    const defer = Number.isFinite(multi.sell_defer_until_ms) ? multi.sell_defer_until_ms : null;
    const review = adaptive && !defer && minutes < maximum;
    field("fixed-hold").hidden = adaptive;
    field("hold-estimate").hidden = !adaptive;
    field("hold-policy").hidden = !adaptive;
    if (adaptive) {
      const recovery = multi.recovery_enabled
        ? "Adaptive Recovery dapat memperpanjang sekali dari menit 15 ke 30 jika estimasi rugi paling banyak 0,5% dan tren naik. "
        : "";
      const turboPolicy = multi.selection?.adaptive_exit?.enabled
        ? "Turbo · Dynamic Trailing Stop dan Adaptive Exit aktif. Batas SELL tetap 5 menit."
        : "Turbo · Dynamic Trailing Stop aktif. Tanpa perpanjangan.";
      text("hold-policy", maximum === 5 ? turboPolicy
        : recovery + `Adaptive Hold · Perpanjangan lain memerlukan tren naik dan estimasi laba bersih positif. Batas akhir ${maximum} menit. SELL bisa terjadi lebih awal.`);
    }
    field("hold-note").hidden = !adaptive || !opened || !multi.hold_note;
    text("hold-note", adaptive && opened ? multi.hold_note || "" : "");
    field("hold-window").hidden = !opened;
    if (!opened) return;
    const policy = { fast: "Fast Profit Exit", adaptive: "Adaptive SELL" }[multi.exit_policy];
    field("exit-policy").hidden = !policy;
    text("exit-policy", [multi.trigger, policy].filter(Boolean).join(" · "));
    const entryPolicy = [];
    if (Number.isInteger(multi.entry_horizon_minutes)) {
      entryPolicy.push(`Prediksi saat BUY ${multi.entry_horizon_minutes} menit`);
    }
    if (multi.profit_lock === true) entryPolicy.push("Profit Lock aktif");
    field("entry-policy").hidden = !entryPolicy.length;
    text("entry-policy", entryPolicy.join(" · "));
    const deadline = defer ?? (adaptive ? multi.hold_deadline_ms : opened + 15 * 60_000);
    const label = defer ? "Batas penundaan Adaptive SELL" : multi.recovery_active ? "Adaptive Recovery · menit 30"
      : review ? `Evaluasi menit ke-${minutes}` : `Batas SELL · ${maximum} menit`;
    text("hold-label", adaptive ? `${label} (WIB)` : "Target keluar (WIB)");
    text("target", date(deadline));
    text("opened", "Masuk " + date(opened));
    field("hold-max").hidden = !review;
    if (review) text("hold-max", `Batas SELL ${maximum} menit · ${date(opened + maximum * 60_000)} WIB`);
  }

  function renderPortfolio(multi) {
    const lots = multi.holdings ?? [];
    const activeLot = lots.find(lot => lot.market === multi.market);
    text("position", multi.market ?? "Tidak ada posisi");
    text("position-qty", multi.market ? amount(multi.quantity, multi.market.split("/")[0]) : "");
    field("position-qty").hidden = !multi.market;
    text("entry-cost", amount(activeLot?.cost_usdt, "USDT", 8));
    renderHold(multi);
    text("exit", multi.exit_reason ? "Alasan SELL · " + multi.exit_reason : "");
    field("exit").hidden = !multi.exit_reason;
    pnl("daily-pnl", multi.daily_pnl_usdt);
    pnl("realized", multi.realized_usdt);
    renderOrders(multi.orders ?? [], true);
    const key = JSON.stringify(lots);
    if (key === holdingsKey) return;
    field("assets").hidden = !lots.length;
    text("assets-note", lots.length ? `${lots.length} aset tercatat` : "Belum ada aset tercatat");
    field("holdings").replaceChildren(...lots.map(lot => {
      const card = document.createElement("div");
      const title = document.createElement("dt");
      title.textContent = lot.market + (lot.market === multi.market ? " · Posisi aktif" : " · Sisa");
      const value = document.createElement("dd");
      value.textContent = amount(lot.quantity, lot.market.split("/")[0]);
      detail(value, "Modal " + amount(lot.cost_usdt, "USDT", 8));
      card.append(title, value);
      return card;
    }));
    holdingsKey = key;
  }

  function render(data) {
    snapshot = data;
    const multi = data.multi;
    setPilot(Boolean(multi));
    renderStrategies(multi);
    if (!multi) field("pilot").hidden = true;
    if (draftRevision === null) {
      cap.value = data.order_limit_usdt.replace(".", ",");
      lossCap.value = data.max_daily_loss_usdt.replace(".", ",");
      buyCap.value = data.max_daily_buy_orders ?? "";
    }
    // Editing uses the stored general values. Readouts reflect the worker's tighter pilot ceilings.
    const limits = data.effective_limits ?? data;
    text("effective-cap", amount(limits.order_limit_usdt, "USDT"));
    field("general-note").hidden = !limits.pilot && !multi;
    text("buy-note", multi
      ? "Kosongkan untuk BUY tanpa kuota harian. Isi angka untuk membatasi jumlah BUY, atau 0 untuk menjeda BUY."
      : (limits.pilot ? "Kosongkan untuk mengikuti batas pilot BTC." : "Kosong berarti tanpa batas jumlah.") + " Isi 0 untuk menjeda pembelian.");
    text("cap-note", limits.pilot
      ? `Batas efektif pilot ${amount(limits.order_limit_usdt, "USDT")}, termasuk biaya.`
      : `Batas tersimpan ${amount(data.order_limit_usdt, "USDT")}, termasuk biaya.`);
    const offline = multi && ["offline", "error"].includes(data.activity_state);
    const buyPaused = data.buy_paused || (multi && (multi.halted || limits.max_daily_buy_orders === 0));
    field("mode").dataset.state = offline ? "offline" : data.enabled && !buyPaused ? "ready" : "waiting";
    text("mode", offline ? "Periksa koneksi bot" : !data.enabled ? "Pengiriman order dijeda"
      : buyPaused ? "BUY dijeda" : "Live diaktifkan");
    field("buy-toggle-note").hidden = !data.enabled;
    field("buy-paused").hidden = !data.enabled || !data.buy_paused;
    text("worker-message", data.activity_message || "Menunggu status worker.");
    field("pending").hidden = !(data.pending || multi?.pending);
    field("fee-pending").hidden = !multi?.fee_pending;
    field("daily-halt").hidden = !(multi ? multi.halted : data.daily_halted);
    field("heartbeat").hidden = !data.heartbeat_ms;
    text("heartbeat", data.heartbeat_ms ? `Worker terakhir aktif ${date(data.heartbeat_ms)} WIB` : "");
    if (multi) {
      renderScanner(multi);
      renderPortfolio(multi);
    } else {
      for (const name of ["position-qty", "hold-window", "hold-policy", "hold-note", "exit"]) field(name).hidden = true;
      text("position", amount(data.position_btc, "BTC"));
      text("entry-cost", amount(data.entry_cost_usdt, "USDT"));
      text("realized", amount(data.realized_pnl_usdt, "USDT"));
      const realized = Number(data.realized_pnl_usdt);
      field("realized").dataset.pnl = realized > 0 ? "gain" : realized < 0 ? "loss" : "flat";
    }
    text("daily-loss", amount(limits.max_daily_loss_usdt, "USDT"));
    const buys = multi ? multi.daily_buys : data.daily_buy_orders;
    const used = buys == null ? "—" : countFormat.format(buys);
    const quota = limits.max_daily_buy_orders;
    const limit = quota == null ? "" : ` / ${countFormat.format(quota)}`;
    text("daily-buys", `${used}${limit}`);
    let quotaNote = "";
    if (multi && quota === null) quotaNote = "Tanpa kuota";
    else if (multi && quota === 0) quotaNote = "BUY dijeda";
    else if (multi && buys != null && quota > 0 && buys >= quota) quotaNote = "Kuota tercapai";
    field("quota-note").hidden = !quotaNote;
    text("quota-note", quotaNote);
    text("stop-loss", amount(data.stop_loss_pct, "%"));
    renderStop(data.intrabar_stop);
    renderOrders(data.orders ?? []);
    renderControls();
  }

  function active() {
    return !panel.hidden && document.visibilityState !== "hidden";
  }

  function scheduleRefresh() {
    window.clearTimeout(timer);
    if (active() && !saving) timer = window.setTimeout(refresh, 8000);
  }

  async function refresh() {
    if (!active() || saving || refreshRequest) return;
    const controller = new AbortController();
    refreshRequest = controller;
    try {
      const response = await fetch(endpoint, {
        cache: "no-store",
        signal: AbortSignal.any([controller.signal, AbortSignal.timeout(10000)]),
      });
      if (controller.signal.aborted) return;
      if (response.status === 401) {
        window.location.replace("/login");
        return;
      }
      if (!response.ok) throw new Error(`Live API ${response.status}`);
      const data = await response.json();
      if (!controller.signal.aborted) render(data);
      if (field("flash").dataset.state === "connection") showMessage("", "");
    } catch {
      if (!controller.signal.aborted) {
        if (snapshot?.multi) {
          renderScanner({});
          renderStrategies(null);
          field("entry-policy").hidden = true;
          field("mode").dataset.state = "offline";
          text("mode", "Status tertunda");
        }
        showMessage("Status trading live sementara tidak tersedia.", "connection");
      }
    } finally {
      refreshRequest = null;
      scheduleRefresh();
    }
  }

  function decimalText(input) {
    return input.value.trim().replace(",", ".");
  }

  function comparableAmount(value) {
    const [whole, fraction] = value.split(".");
    const digits = whole.replace(/^0+(?=\d)/, "");
    const decimals = fraction?.replace(/0+$/, "");
    return decimals ? `${digits}.${decimals}` : digits;
  }

  function readPositiveAmount(input) {
    const value = decimalText(input);
    if (/^\d{1,8}(?:\.\d{1,8})?$/.test(value) && /[1-9]/.test(value)) return value;
    input.setCustomValidity("Masukkan nominal positif yang valid, misalnya 8 atau 8,50.");
    input.reportValidity();
    return null;
  }

  function settingsFromForm(enabled) {
    const orderLimit = readPositiveAmount(cap);
    if (orderLimit === null) return null;
    const lossLimit = readPositiveAmount(lossCap);
    if (lossLimit === null) return null;
    const countLimit = buyCap.value.trim();
    if (countLimit && !/^\d{1,8}$/.test(countLimit)) {
      buyCap.setCustomValidity("Masukkan jumlah pembelian bulat mulai dari 0, atau kosongkan.");
      buyCap.reportValidity();
      return null;
    }
    if (draftRevision !== null && draftRevision !== snapshot.revision) {
      showMessage("Pengaturan berubah di sesi lain. Batalkan perubahan untuk memuat nilai terbaru.", "error");
      return null;
    }
    const payload = { enabled, revision: snapshot.revision, order_limit_usdt: orderLimit };
    if (comparableAmount(lossLimit) !== comparableAmount(snapshot.max_daily_loss_usdt)) {
      payload.max_daily_loss_usdt = lossLimit;
    }
    const maxBuys = countLimit ? Number(countLimit) : null;
    if (maxBuys !== snapshot.max_daily_buy_orders) payload.max_daily_buy_orders = maxBuys;
    return payload;
  }

  async function submitSettings(payload, success, keepDraft = false) {
    if (saving) return;
    saving = true;
    window.clearTimeout(timer);
    refreshRequest?.abort();
    renderControls();
    showMessage("Menyimpan pengaturan…", "saved");
    try {
      const response = await fetch(endpoint, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
        cache: "no-store",
        signal: AbortSignal.timeout(12000),
      });
      if (response.status === 401) {
        window.location.replace("/login");
        return;
      }
      const data = await response.json().catch(() => null);
      if (response.status === 409) {
        showMessage("Pengaturan berubah di sesi lain. Periksa status terbaru sebelum menyimpan ulang.", "error");
        return;
      }
      if (!response.ok || !data) {
        showMessage(typeof data?.detail === "string" ? data.detail : "Pengaturan belum dapat disimpan.", "error");
        return;
      }
      if (!keepDraft) draftRevision = null;
      else if (draftRevision === payload.revision) draftRevision = data.revision;
      render(data);
      showMessage(success, "saved");
      panel.dispatchEvent(new Event("live:settings-saved"));
    } catch {
      showMessage("Status penyimpanan belum terkonfirmasi. Sedang memuat pengaturan terbaru.", "error");
    } finally {
      saving = false;
      renderControls();
      if (active()) {
        if (refreshRequest) scheduleRefresh();
        else refresh();
      }
    }
  }

  function updateVisibility() {
    if (active()) refresh();
    else {
      window.clearTimeout(timer);
      refreshRequest?.abort();
    }
  }

  for (const input of inputs) input.addEventListener("input", () => {
    input.setCustomValidity("");
    if (!snapshot) return;
    const changed = comparableAmount(decimalText(cap)) !== comparableAmount(snapshot.order_limit_usdt)
      || comparableAmount(decimalText(lossCap)) !== comparableAmount(snapshot.max_daily_loss_usdt)
      || buyCap.value.trim() !== String(snapshot.max_daily_buy_orders ?? "");
    draftRevision = changed ? (draftRevision ?? snapshot.revision) : null;
    renderControls();
  });
  reset.addEventListener("click", () => {
    if (!snapshot || saving) return;
    draftRevision = null;
    for (const input of inputs) input.setCustomValidity("");
    render(snapshot);
    showMessage("", "");
  });
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    if (!snapshot || saving) return;
    const settings = settingsFromForm(snapshot.enabled);
    if (settings) submitSettings(settings, "Pengaturan live disimpan.");
  });
  activate.addEventListener("click", () => {
    if (!snapshot || snapshot.enabled || saving) return;
    confirmation = settingsFromForm(true);
    if (!confirmation) return;
    const purchase = amount(confirmation.order_limit_usdt, "USDT");
    const loss = amount(confirmation.max_daily_loss_usdt ?? snapshot.max_daily_loss_usdt, "USDT");
    const number = Object.hasOwn(confirmation, "max_daily_buy_orders") ? confirmation.max_daily_buy_orders : snapshot.max_daily_buy_orders;
    let count;
    if (number === 0) count = "Kuota 0 menjeda BUY baru";
    else if (number != null) count = `Maksimal ${countFormat.format(number)} BUY per hari (WIB)`;
    else if (snapshot.multi) count = "Tanpa kuota BUY harian. Bot dapat membeli lagi setelah posisi ditutup jika syarat BUY terpenuhi";
    else count = snapshot.effective_limits?.pilot ? "Jumlah BUY mengikuti batas pilot BTC" : "Jumlah pembelian tidak dibatasi";
    const buyNote = snapshot.buy_paused ? " BUY masih dijeda." : "";
    const pilotNote = snapshot.multi
      ? " Kuota ini khusus pilot multi-koin. Batas nominal dan rugi pilot yang lebih rendah tetap berlaku."
      : snapshot.effective_limits?.pilot ? " Batas pilot yang lebih rendah tetap berlaku." : "";
    const scope = snapshot.multi ? "multi-koin dari Full Market Scanner" : "BTC/USDT";
    text("confirm-detail", `Batas umum order riil ${scope} sebesar ${purchase} per pembelian termasuk biaya dan batas rugi ${loss} per hari. ${count}.${pilotNote}${buyNote}`);
    confirm.returnValue = "";
    confirm.showModal();
  });
  confirm.addEventListener("close", () => {
    if (confirm.returnValue === "activate" && confirmation) submitSettings(confirmation, "Trading live diaktifkan.");
    confirmation = null;
  });
  pause.addEventListener("click", () => {
    if (snapshot?.enabled && !saving) {
      submitSettings({ enabled: false, order_limit_usdt: snapshot.order_limit_usdt, revision: snapshot.revision }, "Semua order baru dijeda.", true);
    }
  });
  buyToggle.addEventListener("click", () => {
    if (!snapshot?.enabled || saving) return;
    const buyPaused = !snapshot.buy_paused;
    submitSettings({
      enabled: true, order_limit_usdt: snapshot.order_limit_usdt, revision: snapshot.revision, buy_paused: buyPaused,
    }, buyPaused ? "BUY dijeda. Proteksi SELL tetap berjalan." : "Jeda BUY dilepas. Pembelian mengikuti pengaturan risiko.", true);
  });
  panel.addEventListener("dashboard:tab-activated", updateVisibility);
  panel.addEventListener("dashboard:tab-deactivated", updateVisibility);
  document.addEventListener("visibilitychange", updateVisibility);
  updateVisibility();
})();
