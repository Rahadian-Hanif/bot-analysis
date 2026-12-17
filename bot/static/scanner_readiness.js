(() => {
  "use strict";

  const wib = new Intl.DateTimeFormat("id-ID", {
    timeZone: "Asia/Jakarta", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", second: "2-digit",
  });
  const ratio = (value, total) => total > 0 && Number.isInteger(value) ? `${value} / ${total}` : "—";

  // Both tabs display the same scanner observation, without a second API request.
  customElements.define("scanner-readiness", class extends HTMLElement {
    connectedCallback() {
      if (!this.childElementCount) {
        this.append(document.getElementById("scanner-readiness-template").content.cloneNode(true));
      }
    }

    update(coverage, observed, status) {
      const data = coverage?.readiness;
      this.hidden = !data;
      if (!data) return;
      const field = name => this.querySelector(`[data-field="${name}"]`);
      const age = Date.now() - observed;
      const finished = status === "finished";
      const stale = !finished && (status === "stale" || !observed || age < -5000 || age > 25_000);
      this.dataset.stale = String(stale || finished);
      const prefix = finished ? "Uji selesai · " : stale ? "Data terlambat · " : "";
      field("time").textContent = prefix + (data.total ? `${ratio(coverage.ready, data.total)} kandidat siap dinilai` : "Menunggu kandidat")
        + (observed ? ` · ${wib.format(observed)} WIB` : "");
      for (const key of ["candles", "quotes", "models", "complete"]) {
        const metric = field(key);
        const bar = metric.querySelector("progress");
        metric.querySelector("dd").textContent = ratio(data[key], data.total);
        bar.hidden = !data.total || !Number.isInteger(data[key]);
        if (!bar.hidden) {
          bar.max = data.total;
          bar.value = data[key];
        }
      }
      const windowNote = field("window");
      if (data.window_ms && data.window_samples) {
        const best = data.window_total
          ? `${ratio(data.window_ready, data.window_total)} siap dinilai · ${ratio(data.window_complete, data.window_total)} siap di 4 durasi`
          : "Belum ada kandidat";
        windowNote.textContent = `Terbaik dalam 60 detik sejak ${wib.format(data.window_ms)} WIB · ${best} · ${data.window_samples} pengamatan`;
      } else {
        windowNote.textContent = "Belum ada pengamatan dalam 60 detik pertama setelah penutupan candle.";
      }
      const cache = field("cache");
      cache.dataset.state = data.cache_ok ? "ready" : "error";
      cache.textContent = (data.cache_ok ? `Cache candle · ${data.cached} pasangan tersimpan` : "Cache candle tidak tersedia")
        + ` · ${data.preparing} kandidat tambahan disiapkan`;
      const gaps = [
        ["Candle", data.missing_candles], ["bid dan ask", data.missing_quotes],
        ["model dasar", data.missing_models], ["model 30–120 menit", data.missing_horizons],
      ].filter(([, count]) => count > 0);
      const pending = field("pending");
      pending.hidden = !gaps.length && !coverage.reason;
      pending.textContent = coverage.reason || "Kandidat dengan data kurang · "
        + gaps.map(([name, count]) => `${name} (${count})`).join(" · ");
    }
  });
})();
