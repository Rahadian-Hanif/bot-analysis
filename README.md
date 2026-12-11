# Bot Analisis Tokocrypto

Bot **paper trading spot** untuk satu pair Tokocrypto. Worker Python `asyncio` memantau candle publik, menyimulasikan transaksi, dan menyimpan saldo serta keputusan di SQLite. FastAPI menyediakan status dan riwayat melalui Nginx. Simulasi berjalan tanpa API key atau order sungguhan.

## Jalankan dengan Docker Compose

Perlu Docker dan Compose v2.24 atau lebih baru. Salin `.env.example` ke `.env` jika ingin mengganti konfigurasi. Contoh PowerShell:

```powershell
Copy-Item .env.example .env
docker compose up -d --build
docker compose logs -f bot
```

Di Linux gunakan `cp .env.example .env`. Nginx mendengarkan di `127.0.0.1:8080` secara default. [Dashboard](http://127.0.0.1:8080/) menampilkan grafik, alasan keputusan, status portofolio, dan batas risiko. [Swagger UI](http://127.0.0.1:8080/docs) memuat kontrak API.

| Endpoint | Kegunaan |
| --- | --- |
| `GET /healthz` | Liveness API |
| `GET /readyz` | `200` jika keputusan terakhir masih baru, `503` saat menunggu data atau worker tertinggal |
| `GET /api/status` | Pair, saldo, posisi, dan keputusan terakhir |
| `GET /api/decisions?limit=50` | Riwayat keputusan, terbaru dulu. Batas 1–500 |

SQLite tersimpan di volume `bot-data`. Pertahankan direktori proyek Compose yang sama saat memperbarui layanan. `PAPER_INITIAL_QUOTE` berlaku saat database baru dibuat. Untuk pair atau interval berbeda, gunakan proyek Compose dan volume terpisah.

Dashboard membaca SQLite lewat API. Data MA cepat dan lambat tersedia untuk keputusan yang dicatat setelah fitur analisis ini dipasang. Riwayat keputusan sebelumnya tetap dapat dibaca.

## Keputusan dan kendali risiko

- Default **BTC/USDT, 15 menit**, dengan crossover moving average 9 dan 21 candle sebagai sinyal. Hanya candle yang sudah tutup dan masih baru yang dipakai. Setelah downtime, worker mengevaluasi candle tertutup terbaru, dengan harga historis untuk pemanasan indikator.
- Satu posisi spot aktif. `TRADE_QUOTE` dan `MAX_POSITION_QUOTE` membatasi anggaran masuk termasuk biaya. Stop loss dan batas rugi harian dievaluasi pada penutupan candle, dan dapat menutup posisi simulasi. Batas harian memakai penilaian ekuitas pertama yang tercatat di hari UTC itu.
- Isi `.env` untuk mengatur pair spot *main market*, interval (`1m`, `5m`, `15m`, `30m`, `1h`, `4h`, `1d`), biaya dan slippage. Saldo, biaya, dan batas rugi menggunakan mata uang kuotasi pair. Simulasi memakai harga penutupan candle yang disesuaikan dengan slippage. Lihat [dokumen candle Tokocrypto](https://www.tokocrypto.com/apidocs/#klinecandlestick-data).

## Evaluasi strategi

Setelah terkumpul cukup keputusan dari candle berurutan, jalankan laporan evaluasi:

```sh
docker compose exec bot python -m bot.evaluate
```

Laporan memilih kandidat parameter MA dari bagian awal riwayat dan membandingkannya dengan strategi saat ini pada bagian waktu yang lebih baru. Metrik mencakup imbal hasil setelah biaya, drawdown maksimum, dan jumlah transaksi. Jalankan berkala untuk menilai perubahan. Untuk menerapkan parameter pilihan, perbarui `.env` dan buat ulang worker. Pada instalasi lokal, jalankan `docker compose up -d bot`.

## CI/CD GitHub Actions

Workflow **CI** memeriksa logika bot dan konfigurasi Compose pada push dan pull request. Workflow **Deploy to VPS** dijalankan manual dari branch default dan menjalankan CI lagi sebelum menerbitkan image ke GHCR. Deploy memakai digest image yang sama untuk worker dan API, lalu memeriksa kesehatan API melalui Nginx.

1. Siapkan direktori deploy yang tetap dan bisa ditulis oleh pengguna SSH pada VPS Linux **x86-64**. Pengguna tersebut perlu akses Docker, Compose v2.24+, Bash, dan tar. Letakkan `.env` di direktori itu jika perlu pengaturan khusus. Untuk paket GHCR privat, autentikasikan Docker pada VPS dengan akses baca paket. [Dokumentasi GHCR](https://docs.github.com/en/packages/working-with-a-github-packages-registry/working-with-the-container-registry)
2. Di environment GitHub Actions `production`, isi variabel `DEPLOY_HOST`, `DEPLOY_USER`, `DEPLOY_DIR` (path absolut), dan `DEPLOY_PORT` jika bukan 22. Isi secret `DEPLOY_SSH_KEY` dan `DEPLOY_KNOWN_HOSTS` dengan host key VPS yang sudah diverifikasi. Runner GitHub harus bisa menjangkau SSH VPS. [Dokumentasi environment GitHub](https://docs.github.com/en/actions/how-tos/deploy/configure-and-manage-deployments/manage-environments)
3. Jalankan **Actions → Deploy to VPS → Run workflow**. Untuk menerapkan perubahan `.env` secara manual sesudah deploy, gunakan image yang telah terpasang:

   ```sh
   BOT_IMAGE="$(cat .deployed-image)" docker compose up -d --no-build
   ```
