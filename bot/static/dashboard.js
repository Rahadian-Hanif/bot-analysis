"use strict";

const byId = (id) => document.getElementById(id);
const paperPanel = byId("overview-view");
function paperVisible() {
  return !paperPanel.hidden && document.visibilityState !== "hidden";
}
const reasons = new Map(Object.entries({
  bullish_crossover: "MA cepat menembus ke atas MA lambat.",
  bearish_crossover: "MA cepat menembus ke bawah MA lambat.",
  no_crossover: "Belum ada persilangan moving average.",
  no_open_position: "Sinyal jual muncul saat posisi kosong.",
  position_already_open: "Posisi simulasi masih terbuka.",
  insufficient_cash: "Saldo tersedia terlalu kecil untuk membuka posisi.",
  daily_loss_limit: "Batas rugi harian tercapai.",
  stop_loss: "Harga mencapai batas stop loss.",
  entry_would_breach_daily_loss_limit: "Proyeksi ekuitas setelah beli melewati batas rugi harian.",
  entry_would_breach_stop_loss: "Perkiraan nilai posisi langsung mencapai stop loss.",
}));
const supportedActions = new Set(["BUY", "SELL", "HOLD"]);
const intervalMilliseconds = { "1m": 6e4, "5m": 3e5, "15m": 9e5, "30m": 18e5, "1h": 36e5, "4h": 144e5, "1d": 864e5 };
const timezone = "Asia/Jakarta";
const dateTime = new Intl.DateTimeFormat("id-ID", {
  timeZone: timezone, day: "numeric", month: "short", hour: "2-digit", minute: "2-digit",
});
const clockTime = new Intl.DateTimeFormat("id-ID", {
  timeZone: timezone, hour: "2-digit", minute: "2-digit", second: "2-digit",
});
const graphTime = new Intl.DateTimeFormat("id-ID", {
  timeZone: timezone, hour: "2-digit", minute: "2-digit",
});
const graphDate = new Intl.DateTimeFormat("id-ID", {
  timeZone: timezone, day: "numeric", month: "short",
});
const amountFormat = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 2 });
const smallAmountFormat = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 8 });
const deltaFormat = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 2, signDisplay: "exceptZero" });
const state = { status: null, decisions: [], chart: "price", limit: 12, loading: false, chartWidth: 0 };
const ticker = {
  market: "", symbol: "", socket: null, eventTime: 0, retryDelay: 1000,
  retryTimer: null, staleTimer: null, connectionTimer: null,
};
const tickerLabels = {
  connecting: "Menghubungkan", live: "Live", stale: "Data tertahan", offline: "Terputus",
};
class SessionExpired extends Error {}

function setText(id, value) {
  const element = byId(id);
  if (element.textContent !== value) element.textContent = value;
}

function number(value) {
  if (value === null || value === undefined || value === "") return null;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : null;
}

function amount(value, unit = "", detail = false) {
  const parsed = number(value);
  if (parsed === null) return "—";
  const formatter = detail || (parsed !== 0 && Math.abs(parsed) < 1) ? smallAmountFormat : amountFormat;
  return `${formatter.format(parsed)}${unit ? ` ${unit}` : ""}`;
}

function setTickerState(kind) {
  byId("live-state").dataset.state = kind;
  setText("live-state", tickerLabels[kind]);
}

function stopTicker() {
  clearTimeout(ticker.retryTimer);
  clearTimeout(ticker.staleTimer);
  clearTimeout(ticker.connectionTimer);
  const socket = ticker.socket;
  ticker.socket = null;
  if (socket && socket.readyState < WebSocket.CLOSING) socket.close();
}

function retryTicker() {
  stopTicker();
  setTickerState(ticker.eventTime ? "stale" : "offline");
  if (!ticker.symbol || !navigator.onLine) return;
  const delay = ticker.retryDelay;
  ticker.retryDelay = Math.min(delay * 2, 30000);
  ticker.retryTimer = setTimeout(connectTicker, delay + Math.random() * 450);
}

function watchTicker(socket) {
  clearTimeout(ticker.staleTimer);
  clearTimeout(ticker.connectionTimer);
  ticker.staleTimer = setTimeout(() => {
    if (ticker.socket === socket) setTickerState("stale");
  }, 15000);
  ticker.connectionTimer = setTimeout(() => {
    if (ticker.socket === socket) retryTicker();
  }, 90000);
}

function connectTicker() {
  if (!paperVisible() || ticker.socket) return;
  if (!ticker.symbol || !navigator.onLine || typeof WebSocket === "undefined") {
    setTickerState("offline");
    return;
  }
  setTickerState(ticker.eventTime ? "stale" : "connecting");
  let socket;
  try {
    socket = new WebSocket(`wss://stream-cloud.tokocrypto.site/ws/${ticker.symbol.toLowerCase()}@miniTicker`);
  } catch {
    retryTicker();
    return;
  }
  ticker.socket = socket;
  ticker.connectionTimer = setTimeout(() => {
    if (ticker.socket === socket) retryTicker();
  }, 15000);
  socket.addEventListener("open", () => {
    if (ticker.socket === socket) watchTicker(socket);
  });
  socket.addEventListener("message", (message) => {
    if (ticker.socket !== socket) return;
    let update;
    try {
      update = JSON.parse(message.data);
    } catch {
      return;
    }
    if (update?.e !== "24hrMiniTicker" || update.s !== ticker.symbol) return;
    const price = number(update.c);
    const timestamp = update.E;
    if (price === null || price <= 0 || !Number.isSafeInteger(timestamp) ||
        timestamp <= ticker.eventTime || !Number.isFinite(new Date(timestamp).getTime())) return;

    ticker.eventTime = timestamp;
    ticker.retryDelay = 1000;
    setText("live-price", amount(price));
    setText("live-updated", `${clockTime.format(timestamp)} WIB`);
    setTickerState("live");
    watchTicker(socket);
  });
  for (const event of ["close", "error"]) {
    socket.addEventListener(event, () => {
      if (ticker.socket === socket) retryTicker();
    });
  }
}

function setTickerMarket(market) {
  if (market === ticker.market) {
    if (!ticker.socket && !ticker.retryTimer) connectTicker();
    return;
  }
  stopTicker();
  const pair = /^([A-Z0-9]+)\/([A-Z0-9]+)$/.exec(market);
  ticker.market = market;
  ticker.symbol = pair ? pair[1] + pair[2] : "";
  ticker.eventTime = 0;
  ticker.retryDelay = 1000;
  setText("live-price", "—");
  setText("live-unit", pair?.[2] ?? "");
  setText("live-updated", "Menunggu harga");
  connectTicker();
}

function action(value) {
  return supportedActions.has(value) ? value : "—";
}

function renderAction(element, value) {
  element.dataset.action = action(value);
  element.textContent = action(value);
}

function candleTime(epoch) {
  const timestamp = number(epoch);
  return timestamp === null ? "—" : dateTime.format(timestamp + 1);
}

function intervalLabel(interval) {
  const match = /^(\d+)([mhd])$/.exec(interval);
  if (!match) return interval;
  const unit = { m: "menit", h: "jam", d: "hari" }[match[2]];
  return `${match[1]} ${unit}`;
}

function describeReason(reason) {
  return reasons.get(reason) ?? "Alasan tersimpan belum dikenali.";
}

function renderStatus() {
  const status = state.status;
  const [base, quote] = status.symbol.split("/");
  const latest = status.latest_decision;
  const risk = status.risk ?? {};
  setText("symbol", status.symbol);
  setText("interval", `Spot · ${intervalLabel(status.interval)}`);
  setText("metric-price", amount(latest?.price));
  setText("price-unit", quote ?? "");
  setText("metric-equity", amount(latest?.equity));
  setText("metric-cash", amount(status.cash));
  setText("cash-unit", quote ?? "");
  setText("metric-position", amount(status.quantity, base, true));
  setText("position-detail", number(status.quantity) > 0 ? `Modal ${amount(status.entry_cost, quote)}` : "Posisi kosong");
  const baseline = number(status.day_start_equity);
  const equity = number(latest?.equity);
  const change = baseline === null || equity === null ? null : equity - baseline;
  const delta = byId("equity-delta");
  setText("equity-delta", change === null ? quote ?? "" : `${deltaFormat.format(change)} ${quote ?? ""} hari ini (UTC)`);
  delta.classList.toggle("positive", change > 0);
  delta.classList.toggle("negative", change < 0);

  const chip = byId("latest-action");
  chip.hidden = latest === null;
  renderAction(chip, latest?.action);
  setText("latest-reason", latest ? describeReason(latest.reason) : "Menunggu candle tertutup pertama.");
  setText("latest-signal", action(latest?.signal));
  setText("latest-time", latest ? `${candleTime(latest.candle_close)} WIB` : "—");
  for (const [id, field, period] of [
    ["fast-ma", "fast_ma_value", risk.fast_ma], ["slow-ma", "slow_ma_value", risk.slow_ma],
  ]) {
    const value = number(latest?.[field]);
    setText(id, value === null && period ? `${period} candle` : amount(value));
  }
  setText("daily-limit", amount(risk.max_daily_loss_quote, quote));
  const stopLoss = number(risk.stop_loss_pct);
  setText("stop-loss", stopLoss === null ? "—" : `${amount(stopLoss)}%`);
  setText("position-limit", amount(risk.max_position_quote, quote));
}

function addCell(row, value, className) {
  const cell = row.insertCell();
  if (className) cell.className = className;
  cell.textContent = value;
  return cell;
}

function renderHistory() {
  const table = byId("history-body");
  const filter = byId("action-filter").value;
  const [, quote] = state.status.symbol.split("/");
  const filtered = filter ? state.decisions.filter((row) => row.action === filter) : state.decisions;
  const visible = filtered.slice(0, state.limit);
  setText("history-count", `${visible.length} dari ${filtered.length} keputusan terbaru`);
  byId("history-footer").hidden = visible.length === filtered.length;
  const rows = document.createDocumentFragment();
  if (!visible.length) {
    const row = document.createElement("tr");
    const cell = addCell(row, filter ? "Belum ada keputusan untuk aksi ini." : "Belum ada keputusan yang tercatat.", "table-empty");
    cell.colSpan = 6;
    rows.append(row);
  }
  for (const decision of visible) {
    const row = document.createElement("tr");
    addCell(row, candleTime(decision.candle_close));
    const chip = document.createElement("span");
    chip.className = "action";
    renderAction(chip, decision.action);
    addCell(row, "").append(chip);
    addCell(row, action(decision.signal));
    const reason = addCell(row, describeReason(decision.reason), "reason-cell");
    if (number(decision.fill_price) !== null) {
      const execution = document.createElement("small");
      execution.className = "execution";
      execution.textContent = `Eksekusi ${amount(decision.fill_price, quote)} · Biaya ${amount(decision.fee, quote)}`;
      reason.append(execution);
    }
    addCell(row, amount(decision.price, quote), "number");
    addCell(row, amount(decision.equity, quote), "number");
    rows.append(row);
  }
  table.replaceChildren(rows);
}

function svgNode(tag, attributes, text) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [name, value] of Object.entries(attributes)) node.setAttribute(name, value);
  if (text) node.textContent = text;
  return node;
}

function chartPaths(candles, field, x, y, interval, bottom) {
  const lines = [];
  const areas = [];
  let points = [];
  let previous = null;

  function finishSegment() {
    if (!points.length) return;
    const line = `M${points.map((point) => point.join(" ")).join(" L")}`;
    lines.push(line);
    if (points.length > 1) {
      areas.push(`${line} L${points.at(-1)[0]} ${bottom} L${points[0][0]} ${bottom} Z`);
    }
    points = [];
  }

  for (const candle of candles) {
    const value = number(candle[field]);
    if (value === null) {
      finishSegment();
      previous = null;
      continue;
    }
    if (previous !== null && candle.candle_close - previous > interval * 1.05) finishSegment();
    points.push([x(candle.candle_close).toFixed(2), y(value).toFixed(2)]);
    previous = candle.candle_close;
  }
  finishSegment();
  return { line: lines.join(" "), area: areas.join(" ") };
}

function renderChart() {
  const view = byId("chart-view");
  const legend = byId("chart-legend");
  legend.replaceChildren();
  const equity = state.chart === "equity";
  byId("show-price").setAttribute("aria-pressed", String(!equity));
  byId("show-equity").setAttribute("aria-pressed", String(equity));
  setText("chart-caption", equity ? "Nilai portofolio per candle tertutup" : "Harga pada candle tertutup");
  const options = equity
    ? [["equity", "Ekuitas", "main"]]
    : [["price", "Harga penutupan", "main"], ["fast_ma_value", "MA cepat", "fast"], ["slow_ma_value", "MA lambat", "slow"]];
  const candles = [...state.decisions].reverse().filter((row) => number(row.candle_close) !== null);
  const series = options.filter(([field]) => candles.some((row) => number(row[field]) !== null));
  if (!series.length) {
    const empty = document.createElement("p");
    empty.className = "chart-empty";
    empty.textContent = state.status ? "Grafik muncul setelah candle pertama tercatat." : "Menunggu data candle…";
    view.replaceChildren(empty);
    return;
  }

  for (const [, label, kind] of series) {
    const item = document.createElement("span");
    item.className = `legend-item series-${kind}`;
    item.textContent = label;
    legend.append(item);
  }
  const values = series.flatMap(([field]) => candles.map((row) => number(row[field])).filter((value) => value !== null));
  const min = Math.min(...values);
  const max = Math.max(...values);
  const padding = (max - min) * 0.12 || Math.max(Math.abs(max) * 0.001, 0.00000001);
  const low = Math.max(0, min - padding);
  const high = max + padding;
  const width = Math.max(250, view.clientWidth);
  state.chartWidth = view.clientWidth;
  const height = 300;
  const left = 6;
  const top = 17;
  const bottom = height - 35;
  const right = width - Math.max(47, 14 + amount(high).length * 6.5);
  const start = Number(candles[0].candle_close);
  const end = Number(candles.at(-1).candle_close);
  const x = (time) => start === end ? (left + right) / 2 : left + (time - start) / (end - start) * (right - left);
  const y = (value) => bottom - (value - low) / (high - low) * (bottom - top);
  const graph = svgNode("svg", { viewBox: `0 0 ${width} ${height}`, role: "img", "aria-label": `${equity ? "Ekuitas" : "Harga"} ${state.status.symbol} dari ${candles.length} candle` });
  const interval = intervalMilliseconds[state.status.interval] ?? Infinity;
  const plotted = [...series].reverse().map(([field, , kind]) => ({
    field,
    kind,
    ...chartPaths(candles, field, x, y, interval, bottom),
  }));
  const primary = plotted.find(({ kind }) => kind === "main");
  if (primary?.area) {
    const defs = svgNode("defs", {});
    const gradient = svgNode("linearGradient", {
      id: "market-chart-fill", x1: 0, x2: 0, y1: top, y2: bottom, gradientUnits: "userSpaceOnUse",
    });
    gradient.append(
      svgNode("stop", { offset: "0%", "stop-color": "var(--accent)", "stop-opacity": 0.24 }),
      svgNode("stop", { offset: "100%", "stop-color": "var(--accent)", "stop-opacity": 0.02 }),
    );
    defs.append(gradient);
    graph.append(defs, svgNode("path", { d: primary.area, fill: "url(#market-chart-fill)", class: "chart-area" }));
  }

  for (let tick = 0; tick < 5; tick++) {
    const value = low + (high - low) * tick / 4;
    const position = y(value);
    graph.append(
      svgNode("line", { x1: left, x2: right, y1: position, y2: position, class: "chart-grid" }),
      svgNode("text", { x: right + 7, y: position + 4, class: "chart-label" }, amount(value)),
    );
  }
  const wideRange = end - start >= 24 * 60 * 60 * 1000;
  const dateFormatter = wideRange ? graphDate : graphTime;
  const ticks = start === end ? 1 : (width < 470 ? 3 : 5);
  let previousLabel;
  for (let tick = 0; tick < ticks; tick++) {
    const time = start + (end - start) * tick / Math.max(ticks - 1, 1);
    const label = dateFormatter.format(time + 1);
    if (label === previousLabel) continue;
    const align = ticks === 1 ? "middle" : (tick === 0 ? "start" : (tick === ticks - 1 ? "end" : "middle"));
    graph.append(svgNode("text", { x: x(time), y: bottom + 23, "text-anchor": align, class: "chart-label" }, label));
    previousLabel = label;
  }
  for (const { field, kind, line } of plotted) {
    graph.append(svgNode("path", { d: line, class: `chart-path series-${kind}` }));
    const latest = [...candles].reverse().find((row) => number(row[field]) !== null);
    graph.append(svgNode("circle", { cx: x(latest.candle_close), cy: y(number(latest[field])), r: kind === "main" ? 3.8 : 2.6, class: `chart-point series-${kind}` }));
  }
  view.replaceChildren(graph);
}

async function getJson(url) {
  const response = await fetch(url, { cache: "no-store", signal: AbortSignal.timeout(8000) });
  if (response.status === 401) throw new SessionExpired();
  if (!response.ok) throw new Error(`API ${response.status}`);
  return response.json();
}

function setHealth(label, kind, notice = "") {
  const message = byId("notice");
  byId("health").dataset.state = kind;
  setText("health", label);
  if (notice) setText("notice", notice);
  message.hidden = !notice;
}

async function refresh() {
  if (!paperVisible() || state.loading) return;
  state.loading = true;
  byId("refresh").disabled = true;
  try {
    const [status, history] = await Promise.all([getJson("/api/status"), getJson("/api/decisions?limit=100")]);
    state.status = status;
    state.decisions = history.decisions;
    setTickerMarket(status.symbol);
    renderStatus();
    renderHistory();
    renderChart();
    setText("last-checked", `Dicek ${clockTime.format(new Date())} WIB`);
    if (status.ready) {
      setHealth("Bot siap", "ready");
    } else {
      const notice = status.latest_decision ? "Keputusan terakhir sudah melewati batas kesegaran." : "Menunggu candle tertutup pertama.";
      setHealth("Menunggu data terbaru", "waiting", notice);
    }
  } catch (error) {
    if (error instanceof SessionExpired) {
      window.location.replace("/login");
      return;
    }
    const notice = state.status ? "API tidak merespons. Menampilkan data terakhir yang berhasil dimuat." : "API belum dapat dijangkau. Gunakan tombol Segarkan untuk mencoba lagi.";
    setHealth("Koneksi terputus", "offline", notice);
    if (!state.status) {
      setTickerState("offline");
      setText("last-checked", "Belum ada respons API");
      setText("history-count", "Riwayat belum tersedia");
      byId("history-body").rows[0].cells[0].textContent = "Riwayat belum tersedia.";
    }
  } finally {
    byId("refresh").disabled = false;
    state.loading = false;
  }
}

byId("logout").addEventListener("click", async () => {
  const button = byId("logout");
  const error = byId("logout-error");
  button.disabled = true;
  error.hidden = true;
  try {
    const response = await fetch("/api/auth/logout", {
      method: "POST",
      cache: "no-store",
      signal: AbortSignal.timeout(8000),
    });
    if (response.ok || response.status === 401) {
      window.location.replace("/login");
      return;
    }
  } catch {
    // Keep the dashboard available if the logout request cannot be completed.
  }
  error.hidden = false;
  button.disabled = false;
});

byId("refresh").addEventListener("click", refresh);
byId("action-filter").addEventListener("change", () => {
  state.limit = 12;
  if (state.status) renderHistory();
});
byId("show-more").addEventListener("click", () => {
  state.limit += 12;
  renderHistory();
});
for (const mode of ["price", "equity"]) {
  byId(`show-${mode}`).addEventListener("click", () => { state.chart = mode; renderChart(); });
}
const chartView = byId("chart-view");
new ResizeObserver(() => {
  if (state.decisions.length && chartView.clientWidth !== state.chartWidth) renderChart();
}).observe(chartView);
window.addEventListener("offline", () => {
  stopTicker();
  setTickerState("offline");
});
window.addEventListener("online", () => {
  stopTicker();
  connectTicker();
});
window.addEventListener("pagehide", stopTicker);
window.addEventListener("pageshow", (event) => {
  if (event.persisted) connectTicker();
});
let paperTimer;
function displayPaper() {
  clearInterval(paperTimer);
  stopTicker();
  ticker.retryTimer = null;
  if (!paperVisible()) return;
  if (ticker.symbol) connectTicker();
  refresh();
  paperTimer = window.setInterval(refresh, 30000);
}
paperPanel.addEventListener("dashboard:tab-activated", displayPaper);
paperPanel.addEventListener("dashboard:tab-deactivated", displayPaper);
document.addEventListener("visibilitychange", displayPaper);
displayPaper();
