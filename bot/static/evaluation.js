(() => {
  "use strict";

  const byId = (id) => document.getElementById(id);
  const tabs = Array.from(document.querySelectorAll('.dashboard-tabs [role="tab"]'));
  const panels = tabs.map(tab => byId(tab.getAttribute("aria-controls")));
  const hashes = ["#live", "#akun", "#paper", "#evaluasi"];
  const evaluation = byId("evaluation-view");
  const tabList = tabs[0].closest('[role="tablist"]');
  const compactNavigation = window.matchMedia("(max-width: 900px)");
  const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
  const refreshButton = byId("evaluation-refresh");
  const status = byId("evaluation-status");
  const progressBar = byId("evaluation-progress");
  const gapDetail = byId("evaluation-gap-detail");
  const results = byId("evaluation-results");
  const formatCount = new Intl.NumberFormat("id-ID");
  const formatSigned = new Intl.NumberFormat("id-ID", {
    maximumFractionDigits: 2,
    signDisplay: "exceptZero",
  });
  const formatPercent = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 2 });
  const formatDateTime = new Intl.DateTimeFormat("id-ID", {
    timeZone: "Asia/Jakarta",
    day: "numeric",
    month: "short",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
  let loaded = false;
  let loading = false;

  function setStatus(message, state = "") {
    status.textContent = message;
    status.dataset.state = state;
    status.hidden = !message;
  }

  function periodDescription(period) {
    const start = formatDateTime.format(new Date(period.first_candle_open_utc));
    const end = formatDateTime.format(Date.parse(period.last_candle_close_utc) + 1);
    return `${start} – ${end} WIB · ${formatCount.format(period.scored_candles)} candle`;
  }

  function renderMetrics(id, strategy, quote) {
    const metrics = strategy.held_out;
    byId(`${id}-window`).textContent = `MA ${strategy.fast_ma}/${strategy.slow_ma}`;
    byId(`${id}-net-quote`).textContent = `${formatSigned.format(metrics.net_quote)} ${quote}`;
    byId(`${id}-return-pct`).textContent = `${formatSigned.format(metrics.return_pct)}%`;
    byId(`${id}-max-drawdown-pct`).textContent = `${formatPercent.format(metrics.max_drawdown_pct)}%`;
    byId(`${id}-completed-trades`).textContent = formatCount.format(metrics.completed_trades);
    byId(`${id}-fills`).textContent = formatCount.format(metrics.fills);
  }

  function renderEvaluation(data) {
    const { contiguous_candles: count, required_candles: required, older_rows_before_gap: older } = data.progress;
    progressBar.max = required;
    progressBar.value = Math.min(count, required);
    byId("evaluation-progress-detail").textContent = count < required
      ? `${formatCount.format(count)} dari ${formatCount.format(required)} candle berurutan yang diperlukan.`
      : `${formatCount.format(count)} candle berurutan tersedia. Minimum ${formatCount.format(required)}.`;
    gapDetail.hidden = older === 0;
    gapDetail.textContent = older ? `${formatCount.format(older)} catatan lebih lama berada sebelum jeda data.` : "";

    const report = data.report;
    results.hidden = report === null;
    if (!report) {
      setStatus("Laporan tersedia setelah jumlah candle berurutan mencapai batas minimum.", "waiting");
      return;
    }

    const [, quote] = data.symbol.split("/");
    byId("evaluation-training").textContent = periodDescription(report.training_period);
    byId("evaluation-held-out").textContent = periodDescription(report.held_out_period);
    renderMetrics("baseline", report.baseline, quote);
    renderMetrics("candidate", report.candidate, quote);

    const sameParameters = report.candidate.fast_ma === report.baseline.fast_ma &&
      report.candidate.slow_ma === report.baseline.slow_ma;
    let summary = "Kandidat belum memenuhi kriteria kelayakan pada periode uji.";
    if (sameParameters) {
      summary = "Pemilihan pada periode awal menghasilkan parameter MA yang sama dengan strategi saat ini.";
    } else if (report.candidate_worth_reviewing) {
      summary = "Kandidat layak ditinjau. Imbal hasilnya lebih tinggi dan drawdown lebih rendah pada periode uji.";
    }
    byId("evaluation-summary").textContent = summary;
    setStatus("");
  }

  async function loadEvaluation() {
    if (loading) return;
    loading = true;
    refreshButton.disabled = true;
    evaluation.setAttribute("aria-busy", "true");
    setStatus("Memuat evaluasi…", "loading");
    try {
      const response = await fetch("/api/evaluation", {
        cache: "no-store",
        signal: AbortSignal.timeout(30000),
      });
      if (response.status === 401) {
        window.location.replace("/login");
        return;
      }
      if (!response.ok) throw new Error(`API ${response.status}`);
      renderEvaluation(await response.json());
      loaded = true;
    } catch {
      const detail = loaded ? " Data dari pembaruan terakhir masih tampil." : "";
      setStatus(`Evaluasi belum bisa dimuat. Coba segarkan.${detail}`, "error");
    } finally {
      loading = false;
      refreshButton.disabled = false;
      evaluation.setAttribute("aria-busy", "false");
    }
  }

  function showTab(index, updateHistory = false) {
    const activated = panels[index].hidden;
    for (const [position, tab] of tabs.entries()) {
      const selected = position === index;
      const deactivated = !selected && !panels[position].hidden;
      tab.setAttribute("aria-selected", String(selected));
      tab.tabIndex = selected ? 0 : -1;
      panels[position].hidden = !selected;
      if (deactivated) panels[position].dispatchEvent(new Event("dashboard:tab-deactivated"));
    }

    const hash = hashes[index];
    const currentHash = window.location.hash;
    if (updateHistory && hash !== currentHash && (hash || hashes.includes(currentHash))) {
      window.history.pushState(null, "", hash || window.location.pathname + window.location.search);
    }
    if (updateHistory && activated) window.scrollTo({ top: 0, behavior: "instant" });

    if (panels[index] === evaluation && !loaded) loadEvaluation();
    if (activated) panels[index].dispatchEvent(new Event("dashboard:tab-activated"));
  }

  function setTabOrientation() {
    tabList.setAttribute("aria-orientation", compactNavigation.matches ? "horizontal" : "vertical");
  }

  function jumpToSection(event) {
    const button = event.target.closest?.("button[data-dashboard-jump]");
    if (!button) return;
    const panel = button.closest('[role="tabpanel"]');
    const section = byId(button.dataset.dashboardJump);
    if (!panel || panel.hidden || !section || !panel.contains(section) || section.closest("[hidden]")) return;

    const heading = section.matches("h1, h2, h3") ? section : section.querySelector("h1, h2, h3");
    const focusTarget = heading ?? section;
    if (!focusTarget.hasAttribute("tabindex")) focusTarget.tabIndex = -1;
    focusTarget.focus({ preventScroll: true });
    section.scrollIntoView({ block: "start", behavior: reducedMotion.matches ? "instant" : "smooth" });
  }

  for (const [index, tab] of tabs.entries()) {
    tab.addEventListener("click", () => showTab(index, true));
    tab.addEventListener("keydown", (event) => {
      const target = {
        ArrowLeft: (index + tabs.length - 1) % tabs.length,
        ArrowRight: (index + 1) % tabs.length,
        ArrowUp: (index + tabs.length - 1) % tabs.length,
        ArrowDown: (index + 1) % tabs.length,
        Home: 0,
        End: tabs.length - 1,
      }[event.key];
      if (target === undefined) return;
      event.preventDefault();
      showTab(target, true);
      tabs[target].focus();
    });
  }

  function showCurrentTab() {
    const index = hashes.indexOf(window.location.hash || "#live");
    if (index !== -1) showTab(index);
  }

  refreshButton.addEventListener("click", loadEvaluation);
  compactNavigation.addEventListener("change", setTabOrientation);
  document.addEventListener("click", jumpToSection);
  window.addEventListener("popstate", showCurrentTab);
  window.addEventListener("hashchange", showCurrentTab);
  setTabOrientation();
  showCurrentTab();
})();
