(() => {
  "use strict";

  const field = (name) => document.getElementById(`preview-${name}`);
  const button = field("refresh");
  const status = field("status");
  const message = field("message");
  const market = field("market");
  const estimate = field("estimate");
  const dateTime = new Intl.DateTimeFormat("id-ID", {
    timeZone: "Asia/Jakarta",
    day: "numeric",
    month: "short",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
  const labels = new Map([
    ["eligible", ["ready", "Lolos simulasi"]],
    ["blocked", ["waiting", "Ditolak"]],
    ["no_candidate", ["waiting", "Belum ada calon order"]],
    ["unavailable", ["offline", "Simulasi belum tersedia"]],
  ]);

  function setStatus(state, label, detail = "") {
    status.dataset.state = state;
    status.textContent = label;
    message.textContent = detail;
  }

  function amount(value, asset) {
    const [whole, fraction] = value.split(".");
    const grouped = whole.replace(/\B(?=(\d{3})+(?!\d))/g, ".");
    const decimals = fraction?.replace(/0+$/, "");
    return `${grouped}${decimals ? `,${decimals}` : ""} ${asset}`;
  }

  function renderEstimate(data) {
    const { quantity, price, notional, fee, total, available, available_asset: asset } = data.estimate;
    const [base, quote] = data.symbol.split("/");
    field("quantity").textContent = amount(quantity, base);
    field("price").textContent = amount(price, quote);
    field("notional").textContent = amount(notional, quote);
    field("fee").textContent = amount(fee, quote);
    field("total-label").textContent = data.action === "SELL" ? "Penerimaan bersih" : "Total pembayaran";
    field("total").textContent = amount(total, quote);
    field("available").textContent = amount(available, asset);
    estimate.hidden = false;
  }

  function renderPreview(data) {
    const label = labels.get(data.status);
    if (!label) throw new Error("Unexpected order preview status");
    const checkedCandle = Number.isFinite(data.candle_close) ? `${dateTime.format(data.candle_close)} WIB` : "";
    const context = [data.symbol, data.action, checkedCandle].filter(Boolean).join(" · ");
    if (data.estimate) renderEstimate(data);
    market.textContent = context;
    market.hidden = !context;
    setStatus(...label, data.message);
  }

  async function checkPreview() {
    if (button.disabled) return;
    button.disabled = true;
    market.hidden = true;
    estimate.hidden = true;
    field("feedback").hidden = false;
    setStatus("loading", "Memeriksa simulasi…");

    try {
      const response = await fetch("/api/tokocrypto/order-preview", {
        method: "GET",
        cache: "no-store",
        signal: AbortSignal.timeout(20000),
      });
      if (response.status === 401) {
        window.location.replace("/login");
        return;
      }
      if (!response.ok) {
        const body = response.status === 424 ? await response.json().catch(() => null) : null;
        const detail = typeof body?.detail === "string" ? body.detail : "Gagal memuat simulasi. Coba lagi.";
        setStatus("offline", "Simulasi belum tersedia", detail);
        return;
      }
      renderPreview(await response.json());
    } catch {
      setStatus("offline", "Simulasi belum tersedia", "Gagal memuat simulasi. Coba lagi.");
    } finally {
      button.disabled = false;
    }
  }

  button.addEventListener("click", checkPreview);
})();
