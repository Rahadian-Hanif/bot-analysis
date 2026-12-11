"use strict";

const form = document.getElementById("login-form");
const username = document.getElementById("username");
const password = document.getElementById("password");
const submit = document.getElementById("login-submit");
const message = document.getElementById("login-message");
const countdown = document.getElementById("login-countdown");
const retryStorageKey = "bot-analysis-login-retry";
let inProgress = false;
let blockedUntil = 0;
let timer;

function showMessage(text) {
  message.hidden = !text;
  message.textContent = text;
}

function saveRetryTime(deadline) {
  try {
    if (deadline) sessionStorage.setItem(retryStorageKey, String(deadline));
    else sessionStorage.removeItem(retryStorageKey);
  } catch {
    // The server still enforces the limit when browser storage is unavailable.
  }
}

function updateCountdown() {
  const seconds = Math.ceil((blockedUntil - Date.now()) / 1000);
  if (seconds > 0) {
    countdown.hidden = false;
    countdown.textContent = `Coba lagi dalam ${seconds} detik.`;
    submit.disabled = true;
    return;
  }

  window.clearInterval(timer);
  blockedUntil = 0;
  saveRetryTime(0);
  countdown.hidden = true;
  showMessage("");
  submit.disabled = inProgress;
}

function startCountdown(deadline) {
  window.clearInterval(timer);
  blockedUntil = deadline;
  saveRetryTime(deadline);
  showMessage("Terlalu banyak percobaan masuk. Tunggu sebelum mencoba lagi.");
  updateCountdown();
  if (blockedUntil) timer = window.setInterval(updateCountdown, 1000);
}

try {
  const savedTime = Number(sessionStorage.getItem(retryStorageKey));
  if (Number.isSafeInteger(savedTime) && savedTime > Date.now()) startCountdown(savedTime);
} catch {
  // Browser storage is optional.
}

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (inProgress || blockedUntil > Date.now()) return;

  inProgress = true;
  submit.disabled = true;
  submit.textContent = "Memeriksa…";
  showMessage("");
  try {
    const response = await fetch(form.action, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username: username.value.trim(), password: password.value }),
      cache: "no-store",
      signal: AbortSignal.timeout(10000),
    });
    if (response.status === 204) {
      password.value = "";
      saveRetryTime(0);
      window.location.replace("/");
      return;
    }
    if (response.status === 429) {
      password.value = "";
      const retry = Number(response.headers.get("Retry-After"));
      const seconds = Number.isSafeInteger(retry) && retry > 0 ? retry : 60;
      startCountdown(Date.now() + seconds * 1000);
      return;
    }
    if (response.status === 401) {
      showMessage("Nama pengguna atau kata sandi salah.");
      password.select();
      return;
    }
    showMessage("Layanan login sedang bermasalah. Coba lagi sebentar.");
  } catch {
    showMessage("Koneksi ke dashboard gagal. Coba lagi sebentar.");
  } finally {
    inProgress = false;
    submit.disabled = blockedUntil > Date.now();
    submit.textContent = "Masuk";
  }
});
