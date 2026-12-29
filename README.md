# Bot Analisis Tokocrypto

Bot **paper trading spot** untuk satu pair Tokocrypto. Worker Python `asyncio` memantau candle publik, menyimulasikan transaksi, dan menyimpan saldo serta keputusan di SQLite. FastAPI menyediakan status dan riwayat melalui Nginx. Simulasi berjalan tanpa API key atau order sungguhan.

## Jalankan dengan Docker Compose

Perlu Docker, Compose v2, serta koneksi PostgreSQL untuk login dashboard. Salin `.env.example` ke `.env`, isi `DB_PASSWORD` dan kata sandi akun awal di `AUTH_ADMIN_PASSWORD`, lalu jalankan Compose. Contoh PowerShell:

```powershell
Copy-Item .env.example .env
docker compose up -d --build
docker compose logs -f bot
```

Di Linux gunakan `cp .env.example .env`. Nginx mendengarkan di `127.0.0.1:8080` secara default. Untuk mencoba login lewat HTTP di komputer sendiri, atur `AUTH_COOKIE_SECURE=false` di `.env` lokal. Dashboard menampilkan grafik, alasan keputusan, status portofolio, dan batas risiko setelah login. [Dashboard lokal](http://127.0.0.1:8080/) · [Swagger UI](http://127.0.0.1:8080/docs)

| Endpoint | Kegunaan |
| --- | --- |
| `GET /healthz` | Liveness API |
| `GET /readyz` | `200` jika keputusan terakhir masih baru, `503` saat menunggu data atau worker tertinggal |
| `GET /api/status` | Pair, saldo, posisi, dan keputusan terakhir |
| `GET /api/decisions?limit=50` | Riwayat keputusan, terbaru dulu. Batas 1–500 |
| `GET /api/evaluation` | Progres data candle dan laporan perbandingan strategi. Memerlukan sesi login |
| `GET /api/tokocrypto/account` | Status koneksi dan saldo spot Tokocrypto. Memerlukan sesi login |

SQLite tersimpan di volume `bot-data`. Pertahankan direktori proyek Compose yang sama saat memperbarui layanan. `PAPER_INITIAL_QUOTE` berlaku saat database baru dibuat. Untuk pair atau interval berbeda, gunakan proyek Compose dan volume terpisah.

Dashboard membaca SQLite lewat API. Data MA cepat dan lambat tersedia untuk keputusan yang dicatat setelah fitur analisis ini dipasang. Riwayat keputusan sebelumnya tetap dapat dibaca.

Panel harga live mengikuti mini ticker Tokocrypto melalui WebSocket publik dari browser, dengan pembaruan sekitar satu detik saat data tersedia. Dashboard menyimpan harga terakhir di layar saat sambungan tertunda, menandainya, lalu mencoba terhubung kembali. Keputusan bot tetap menggunakan candle yang sudah ditutup. [Dokumentasi mini ticker Tokocrypto](https://www.tokocrypto.com/apidocs/#individual-symbol-mini-ticker-stream)

## Login dashboard

- Akun, sesi, dan batas percobaan disimpan di PostgreSQL pada schema `bot_analysis_auth`. Aplikasi membuat schema dan tabel yang diperlukan saat API pertama kali aktif. Worker dan riwayat trading tetap memakai SQLite.
- Setelah skema dan akun awal tersedia, gunakan role PostgreSQL khusus aplikasi dengan `CONNECT`, `USAGE` pada `bot_analysis_auth`, serta akses tabel untuk membaca pengguna dan mengelola sesi serta batas login. Jalankan inisialisasi awal atau perbaikan skema dengan role pemilik.
- Akun awal bernama `admin`. Isi `AUTH_ADMIN_PASSWORD` dengan kata sandi unik minimal 15 karakter untuk pembuatan akun pertama. Aplikasi menyimpannya sebagai hash Argon2id. Setelah akun pernah dibuat, nilai bootstrap dapat dikosongkan. Mengubah nilai env ini tidak mengganti kata sandi yang sudah tercatat.
- Lima percobaan salah dari satu sumber dalam satu menit memblokir login sumber tersebut selama 60 detik. Sesi berakhir setelah delapan jam atau saat logout.
- Untuk PostgreSQL di host Docker, gunakan `DB_HOST=host.docker.internal`. Saat API dijalankan langsung di host database, gunakan `DB_HOST=localhost`. Untuk kata sandi yang memuat `$` atau `#`, pakai tanda kutip tunggal pada nilai di `.env`.
- Pada VPS Linux ini, tambahkan `COMPOSE_FILE=compose.yaml:compose.vps.yaml` di `.env`. API dan Nginx internal memakai jaringan host dengan listener loopback `18080` dan `18081`. API mencapai PostgreSQL melalui `127.0.0.1`, dan Nginx publik tetap meneruskan permintaan ke `127.0.0.1:18081`.
- Pada VPS, gunakan `AUTH_PUBLIC_ORIGIN=https://aris-analysis.solvexa.my.id` dan `AUTH_COOKIE_SECURE=true`. `AUTH_TRUST_PROXY=true` hanya cocok ketika port Compose terikat ke loopback dan reverse proxy tepercaya selalu menimpa `X-Real-IP`, seperti konfigurasi Nginx VPS ini. Cookie sesi bersifat HttpOnly dan halaman serta API privat memakai `Cache-Control: no-store`.

## Keputusan dan kendali risiko

- Default **BTC/USDT, 15 menit**, dengan crossover moving average 9 dan 21 candle sebagai sinyal. Hanya candle yang sudah tutup dan masih baru yang dipakai. Setelah downtime, worker mengevaluasi candle tertutup terbaru, dengan harga historis untuk pemanasan indikator.
- Satu posisi spot aktif. `TRADE_QUOTE` dan `MAX_POSITION_QUOTE` membatasi anggaran masuk termasuk biaya. Stop loss dan batas rugi harian dievaluasi pada penutupan candle, dan dapat menutup posisi simulasi. Batas harian memakai penilaian ekuitas pertama yang tercatat di hari UTC itu.
- Isi `.env` untuk mengatur pair spot *main market*, interval (`1m`, `5m`, `15m`, `30m`, `1h`, `4h`, `1d`), biaya dan slippage. Saldo, biaya, dan batas rugi menggunakan mata uang kuotasi pair. Simulasi memakai harga penutupan candle yang disesuaikan dengan slippage. Lihat [dokumen candle Tokocrypto](https://www.tokocrypto.com/apidocs/#klinecandlestick-data).

## Evaluasi strategi

**AI Market Scanner → Uji SELL cepat** membandingkan dua cara keluar dari setiap BUY paper yang benar-benar terisi pada Scanner + lonjakan sejak uji SELL dimulai. Sinyal yang ditolak dan posisi yang sudah terbuka sebelumnya tidak ikut. Kedua cara menggunakan harga, jumlah, dan waktu BUY yang sama. Keluar lebih awal tidak membuka kesempatan BUY tambahan.

Scanner memeriksa bid dan volumenya sekitar setiap 15 detik. SELL cepat mengambil bid pertama yang cukup untuk seluruh lot yang bisa dijual dengan laba bersih minimal 0,002 USDT. Perhitungannya mengikuti ukuran lot bursa, harga pokok setelah biaya BUY dan hasil jual setelah biaya SELL. Jika SELL biasa terjadi lebih dulu atau bersamaan, kedua hasil sama. Aturan stop-loss dan batas waktu tetap berlaku. Bid dan volume yang diamati selama posisi terbuka disimpan untuk audit.

Selisih adalah realisasi SELL cepat dikurangi realisasi SELL saat ini. Total hanya membandingkan pasangan yang sudah selesai dengan jumlah terjual sama. Sisa aset yang belum bisa dijual tidak masuk realisasi. Selama belum ada pasangan lengkap, dashboard menampilkan tanda pisah.

Di **AI Market Scanner → Uji lonjakan**, dua portofolio paper mulai kosong pada pemindaian pertama setelah fitur aktif. Keduanya memakai model, harga bid/ask, kedalaman pasar, dan tanggal akhir uji yang sama. Riwayat sebelumnya tetap tersedia di **Scanner vs BTC**.

Untuk setiap koin, scanner membandingkan candle 5 menit yang sudah ditutup dengan median 20 candle sebelumnya. Volume transaksi dalam USDT harus mencapai 2× median dan rentang harga tertinggi–terendah dibagi penutupan sebelumnya harus mencapai 1,5× median. Keduanya harus terjadi bersamaan. Jika harga ditutup di atas harga tertinggi candle sebelumnya saat SMA memberi HOLD, varian lonjakan menilai satu kandidat BUY tambahan. Sinyal SELL tetap didahulukan. Data tidak lengkap atau median nol menonaktifkan pemicu tambahan.

Kedua strategi memakai filter tren, estimasi laba bersih, biaya dan likuiditas yang sama. Batas per portofolio adalah 8 USDT per BUY, satu posisi, dua BUY per hari WIB, ambang rugi 1 USDT per hari dan waktu pegang 15 menit jika bid mencukupi. Selisih dihitung dari neto varian lonjakan dikurangi neto scanner awal, termasuk biaya dan nilai sisa aset pada bid. Saldo dan riwayat uji berlanjut setelah worker `market-scanner` dimulai ulang.

Di tab **Evaluasi Strategi**, pantau progres candle berurutan. Konfigurasi MA 9/21 membutuhkan 126 candle untuk laporan pertama. Laporan membandingkan strategi saat ini dan kandidat pada periode uji yang tersendiri, dengan metrik laba/rugi bersih simulasi, drawdown, dan jumlah transaksi. Rekomendasi evaluasi dapat ditinjau sebelum mengubah parameter di `.env`.

Laporan juga tersedia dari terminal. Setelah terkumpul cukup keputusan dari candle berurutan, jalankan perintah berikut.

```sh
docker compose exec bot python -m bot.evaluate
```

Setiap simulasi memulai periode uji dengan saldo awal yang sama. Untuk menerapkan parameter pilihan pada paper trading, perbarui `.env` dan buat ulang worker. Pada instalasi lokal, jalankan `docker compose up -d bot`.

## Monitoring dan Telegram

Layanan `monitor` memeriksa keterlambatan candle, kegagalan data berulang, restart worker, pemicu stop loss dan batas rugi harian, serta kesiapan laporan evaluasi. Status pemantauan dan antrean kirim tersimpan di SQLite terpisah pada volume `bot-data`, sehingga restart container mempertahankan progres dan notifikasi yang menunggu pengiriman.

Buat bot melalui `@BotFather`, buka bot tersebut di Telegram, lalu kirim `/start`. Isi `TELEGRAM_BOT_TOKEN` dan `TELEGRAM_CHAT_ID` di `.env` privat pada VPS. Jalankan `docker compose up -d --no-build monitor` agar container membaca konfigurasi baru. [Panduan bot Telegram](https://core.telegram.org/bots/tutorial)

Monitor tetap mencatat kejadian saat konfigurasi Telegram kosong. Periksa aktivitasnya dengan `docker compose logs --tail=50 monitor`.

### Notifikasi live multi-koin

Dengan `LIVE_MULTI_PILOT=on`, layanan `monitor` membaca volume live secara baca saja setiap 30 detik. Monitor memakai tujuan Telegram yang sama dan tidak memerlukan kunci Tokocrypto. Setelah memperbarui image dan konfigurasi, jalankan `docker compose up -d --no-build --no-deps monitor` untuk memperbarui layanan ini saja.

- BUY dan SELL menampilkan pasangan, jumlah terisi, harga rata-rata dan biaya. SELL memuat alasan, estimasi durasi dari waktu pembuatan order dan laba/rugi bersih bagian yang terjual. Jika biaya BUY masih sementara, monitor mengirim konfirmasi lanjutan setelah rekonsiliasi.
- Stop-loss dilaporkan saat pemicunya tercatat, termasuk saat belum ada SELL yang bisa dikirim. Konfirmasi SELL dikirim terpisah. Order tanpa eksekusi dan order yang belum terkonfirmasi selama satu menit diberi status tersendiri.
- Adaptive Hold melaporkan setiap perpanjangan ke menit 30, 60 atau 120 beserta estimasi bersih saat evaluasi dan batas waktu baru sejak BUY.
- Mulai pukul 00.05 WIB, rekap hari sebelumnya menghitung BUY dan SELL terisi, laba, rugi dan hasil bersih setelah biaya. Laba dan rugi dikelompokkan per posisi untuk penjualan pada tanggal itu. Win rate menghitung posisi untung dibagi seluruh posisi yang sudah selesai, termasuk impas. Penjualan bertahap dihitung sebagai satu posisi pada hari SELL terakhir. Selama order atau biaya terkait belum final, rekap menunggu. Hari tanpa transaksi tetap dilaporkan.

Saat pertama dipasang, monitor membaca kejadian hari ini dan order lama yang masih menunggu konfirmasi. Progres dan antrean tersimpan bersama di `monitor.db` agar restart tidak mengulang kejadian yang sudah masuk antrean. Jika monitor berhenti sementara, rekap yang terlewat diproses berurutan saat aktif kembali.

## Koneksi akun Tokocrypto

Isi `TOKOCRYPTO_READ_API_KEY` dan `TOKOCRYPTO_READ_API_SECRET` di `.env` privat VPS dengan key Tokocrypto khusus baca. Setelah API memuat konfigurasi baru, buka **Koneksi Akun** di dashboard dan pilih **Segarkan** untuk memeriksa koneksi serta melihat saldo spot tersedia dan terkunci. [API akun spot Tokocrypto](https://www.tokocrypto.com/apidocs/#account-information-signed)

Saldo tersebut dibaca langsung dari Tokocrypto saat tab dibuka atau disegarkan. Riwayat dan saldo simulasi paper trading tetap memakai database SQLite.

Di tab yang sama, pilih **Simulasikan order** untuk memeriksa keputusan paper terbaru. Untuk BTC/USDT, calon beli memakai USDT tersedia dan calon jual memakai BTC tersedia, hingga kuantitas yang diusulkan strategi paper. Pemeriksaan memakai batas strategi paper, aturan ukuran Tokocrypto, serta estimasi harga dari candle terakhir dan biaya dari `FEE_BPS`. Hasil simulasi tampil di panel melalui akses baca akun. [Aturan pasar Tokocrypto](https://www.tokocrypto.com/apidocs/#filters)

## Pilot live multi-koin

`LIVE_MULTI_PILOT=on` pada layanan live dan API mengganti pilot BTC dengan satu portofolio spot USDT, termasuk BTC. Nilai awalnya `off`. Mode ini memerlukan `LIVE_SCALPING_PILOT=collect`, stop-loss 3%, dan Full Market Scanner yang aktif. Sebelum beralih, pastikan posisi lama selesai, seluruh order dan biaya sudah terkonfirmasi, serta hanya ada satu worker live. Status dan pembatasan tersimpan di volume live yang sama, terpisah dari tabel posisi BTC lama.

Worker membaca kandidat yang lolos dari 20 pasangan teratas. Setiap BUY memerlukan sinyal 5 menit baru setelah aktivasi, perhitungan ulang skor dengan model yang dibekukan, pemeriksaan saldo, aturan pasar, bid/ask, volume dan minimum jual. BUY limit FOK menggunakan maksimal 8 USDT termasuk cadangan biaya. Batas gabungan satu posisi dan ambang rugi 1 USDT per hari WIB tetap berlaku. Pengaturan yang lebih rendah tetap berlaku. Ketika periode scanner menyisakan kurang dari 15 menit atau data terhenti, BUY baru diblokir.

Kuota BUY harian pilot multi-koin diatur tersendiri di **Trading Live**. Nilai awal mengikuti batas sebelumnya hingga dua BUY terisi. Kosongkan kuota lalu simpan untuk menghapus batas jumlah BUY, isi angka positif untuk membatasinya, atau isi 0 untuk menghentikan BUY. Jumlah BUY dan rugi harian tetap dihitung dalam WIB. Perubahan ini tidak memengaruhi kuota pilot BTC atau portofolio paper.

Worker memantau bid untuk SELL limit IOC saat tren melemah, bid turun dari puncak yang menguntungkan, stop-loss terpicu, ambang rugi tercapai atau batas waktu pegang tercapai. Stop-loss berjalan di VPS. Harga dan waktu eksekusi bergantung pada jaringan, saldo, minimum transaksi dan likuiditas. Hasil bersih menggunakan biaya terkonfirmasi. Selama penyesuaian biaya BUY, sebagian aset dicadangkan dan BUY baru diblokir. Order yang belum pasti diperiksa kembali tanpa pengiriman ulang.

`LIVE_MULTI_HOLD=fixed` menetapkan batas 15 menit. Pilih `adaptive` pada worker live dan API untuk mengevaluasi posisi baru pada menit ke-15, 30 dan 60 sejak BUY, dengan target keluar paling lambat menit ke-120. Setiap perpanjangan memerlukan biaya BUY terkonfirmasi, bid baru dengan volume cukup, estimasi laba setelah biaya dan slippage jual yang positif, SMA 9 di atas SMA 21 pada 5 dan 15 menit serta harga penutupan lebih tinggi dari satu jam sebelumnya. Jika syarat tidak terpenuhi saat evaluasi, bot mencoba SELL. Setelah perpanjangan, hilangnya estimasi laba atau volume yang cukup juga memicu upaya SELL. Semua sinyal keluar protektif tetap aktif. Tahap tersimpan per BUY dan tidak diperpanjang melewati akhir periode scanner. Model dan penyaring BUY tetap memakai estimasi 15 menit.

### Strategi gabungan live

Dashboard membuka **Trading Live**. Lihat order terisi dan biaya di portofolio multi-koin. Keputusan scanner, prediksi setelah biaya, serta data simulasi di **Evaluasi Paper** dan **Simulasi SMA** ditampilkan terpisah. Skor AI dari SELL BTC masih bersifat observasi.

Mode gabungan memerlukan `LIVE_MULTI_COMBINED=on` pada scanner, worker dan API, bersama `PAPER_MULTI_OPPORTUNITIES=on`, `LIVE_MULTI_OPPORTUNITIES=on`, `LIVE_MULTI_HOLD=adaptive`, `LIVE_MULTI_PILOT=on` dan `LIVE_SCALPING_PILOT=collect`. Hanya satu worker memegang kredensial trading. Semua pemicu berbagi satu posisi, maksimal 8 USDT per BUY, ambang rugi 1 USDT per hari WIB dan stop-loss 3% di VPS. Batas yang lebih rendah tetap berlaku. Nilai kerugian aktual dapat melampaui ambang bila harga berubah, koneksi terputus atau volume tidak cukup.

- Full Market Crossover Scanner memeriksa semua pair spot USDT dengan aturan pasar valid dan 100 candle 5 menit berurutan. Pemicu SMA 9/21 dan 5/13 diperiksa tiap penutupan 5 menit. Universal SMA 9/21 15m hanya diperiksa saat candle 15 menit ditutup. Sinyal SELL pada 5 menit memblokir BUY yang berlawanan.
- Dengan `LIVE_MARKET_RADAR=on`, **Trading Live → Radar pasar USDT** memantau seluruh pair spot USDT yang valid sebelum pemotongan peringkat dan filter pembelian. WebSocket terpisah menyediakan candle 1 menit. Pasar tipe 3 menggunakan riwayat publik per menit. Panel menunjukkan kesiapan data per interval serta 10 kenaikan 24 jam tertinggi di antara harga yang tersedia. Pair dengan riwayat pendek tetap bisa terpantau.
- Momentum awal adalah kenaikan antardua penutupan minimal 1% dalam 1 atau 5 menit. Volume USDT harus meningkat dari candle sebelumnya dan mencapai sedikitnya dua kali median positif dari 5 candle sebelumnya untuk interval 1 menit atau 20 candle untuk interval 5 menit agar terhitung berakselerasi.
- **Breakout 5m** dapat menjadi pemicu BUY baru saat harga ditutup di atas seluruh high 20 candle sebelumnya dan volume 5 menit berakselerasi. Pemicu lama dan veto SELL tetap didahulukan. Pemeriksaan 100 candle, model AI, biaya, kedalaman, lonjakan harga, jeda rugi, tingkat risiko dan konfirmasi worker tetap berlaku. Peringkat 24 jam dan pergerakan 1 menit hanya untuk observasi.
- Scanner menerbitkan `market-radar.json` secara atomik setelah keputusan trading. API terautentikasi `/api/trading/live/radar` dan layanan `monitor` membaca data ini. Data dianggap kedaluwarsa setelah 25 detik. Riwayat menampilkan hingga 120 sinyal dalam satu jam. Telegram merangkum hingga 5 pair per pesan, paling sering sekali per 5 menit. Peringkat 10 besar memerlukan kenaikan minimal 5% sehari untuk notifikasi. Sinyal volume tunggal memerlukan kenaikan minimal 0,5%. Kombinasi pair dan sinyal yang sama harus absen selama 15 menit sebelum bisa diberitakan lagi. Ringkasan yang tertunda lebih dari 90 detik dilewati. Notifikasi order dan alarm operasional selalu didahulukan.
- Crossover yang lolos pemeriksaan awal biaya, volume, ukuran order dan lonjakan harga dapat masuk ke penilaian AI walaupun berada di luar 20 peringkat teratas dan 8 koin pantauan. Daftar digabung tanpa duplikasi. Pemicu Volume Spike tetap dinilai dalam daftar gabungan. Pembanding paper memakai daftar lama.
- Panel live memisahkan jumlah pair yang dipindai, crossover naik, hasil filter pasar sebelum AI dan kandidat tambahan. Saat data belum lengkap, scanner melanjutkan pengumpulan candle melalui WebSocket dan antrean REST terbatas di luar menit masuk. Hanya kandidat dengan data dan model siap yang dapat lolos verifikasi worker.
- Prediksi 15 menit diprioritaskan. Prediksi 30, 60, 120, 180 atau 240 menit bersaing berdasarkan estimasi neto positif setelah biaya. Pemulihan tren 15 menit hanya berlaku untuk crossover 9/21 lima menit dan model berdurasi lebih dari 15 menit. Model panjang di `combined-models.db` dibekukan sebelum periode uji dengan hingga 2.000 candle, terpisah dari saldo simulasi.
- Worker memverifikasi ulang pemicu, durasi dan kelayakan order memakai data Tokocrypto. Hanya kandidat terbaru di `combined-signals.db` dalam menit pertama setelah penutupan candle yang dapat dipertimbangkan. Jika scanner tidak mutakhir atau periode berakhir, BUY baru berhenti. Pemantauan posisi terbuka tetap berjalan.
- AI menilai kembali setiap kandidat yang lolos dengan 25 contoh terdekat dari riwayat 5 menit sebelum periode pilot. File `exit-paths-v1.db` menyimpan hingga 1.000 candle per pair. Simulasi mengikuti aturan SELL pada penutupan candle, memeriksa harga terendah untuk stop lebih dahulu, serta memakai spread, biaya dan slippage saat penilaian. Kedalaman historis dan urutan perubahan harga intrakandle tidak tersedia. Hasil ini adalah perkiraan. Minimal 15 dari 25 contoh harus untung dengan median positif dan rata-rata positif setelah contoh terbaik dikeluarkan. Pair tanpa data memadai dilewati.
- Setelah SELL rugi, BUY pada pair yang sama dijeda 30 menit sejak konfirmasi. Jeda melintasi pergantian hari WIB dan tidak menghalangi SELL atau kandidat lain. Dashboard memisahkan estimasi scanner dari prediksi yang dicatat saat worker memverifikasi BUY.
- Posisi baru dievaluasi pada menit 15, 30, 60, 120, 180 dan 240. Sebelum evaluasi pertama, penurunan satu candle bisa menunggu konfirmasi selama tren satu jam tetap naik. Untuk prediksi 30–60 menit penurunan harus di bawah 0,5% dengan rugi neto maksimal 1,25%. Untuk 120–240 menit batasnya di bawah 1,2% dengan rugi neto maksimal 1,5%. Penurunan beruntun atau batas yang terlewati membatalkan penundaan. Profit Lock menargetkan estimasi neto 0,002 USDT dengan verifikasi ulang bid dan volume. Stop-loss, trailing, batas rugi harian dan tenggat tetap diutamakan. Posisi lama tetap mengikuti kebijakan saat BUY.

### Risiko dari SELL aktual dan stop-limit multi-koin

Pada worker dan API, `LIVE_MULTI_AI_RISK=tiered` memperketat BUY yang sudah dipilih scanner. Dashboard **Trading Live → Risiko AI & stop-limit** mengambil laporan privat dari `GET /api/trading/live/risk`. Model menghitung ulang hasil per pair dari posisi selesai setelah semua komisi dibukukan. Beberapa SELL dari satu posisi memberi satu contoh. Posisi terbuka, biaya sementara dan simulasi dikecualikan.

- Risiko tinggi melewati BUY bila setidaknya tiga dari empat posisi terakhir di pair itu rugi dalam 24 jam.
- Risiko sedang membatasi BUY hingga 6 USDT, termasuk saat riwayat minim.
- Risiko rendah mengizinkan hingga 8 USDT bila setidaknya tiga dari empat posisi terakhir untung dalam tujuh hari dan rata-rata tertimbang positif. Diperlukan pula minimal 18 dari 25 pembanding scanner untung, spread maksimal 20 bps dan volatilitas positif antara lima kali spread dan 300 bps.

Model memakai maksimal delapan posisi dalam tujuh hari. Bobot turun separuh setiap dua hari dan berlipat dua untuk setiap kecocokan pemicu dan horizon. Angka ini merupakan aturan awal dengan sedikit contoh. Batas manual yang lebih kecil, cadangan biaya dan pemeriksaan independen worker tetap berlaku.

`LIVE_MULTI_NATIVE_STOP=on` mengaktifkan [STOP_LOSS_LIMIT Tokocrypto](https://www.tokocrypto.com/apidocs/#new-order-signed) setelah BUY terkonfirmasi jika pair, saldo bebas dan ukuran order memenuhi syarat. Harga pemicu mengikuti ambang rugi 3% atas biaya posisi dengan cadangan biaya jual worker 1%, dibulatkan naik ke tick. Harga limit 0,5% di bawah pemicu dibulatkan turun. Jumlah jual mengikuti langkah volume dan cadangan biaya. Sebagian kecil aset dapat tersisa. Bursa bisa menolak order atau melewatkan harga limit ketika harga meloncat.

VPS tetap memeriksa bid. Sebelum SELL lain, worker membatalkan order GTC berdasarkan ID bursa, memeriksa status akhir dan menghitung ulang sisa dan saldo. Bila API tidak dapat memastikan statusnya, pengiriman berikutnya diblokir dan perlu memeriksa order di Tokocrypto. Jeda trading atau mematikan worker tidak membatalkan stop-limit yang sudah dikirim. Jangan mengganti worker dengan versi lama saat order masih terbuka. Kedua variabel bernilai `off` secara bawaan.

### Pemantauan keputusan BUY

Di **Trading Live → Skor AI & BUY ditolak**, pilih kandidat saat ini atau salah satu dari 60 penolakan terbaru. Ringkasan memakai semua penolakan yang tercatat di periode aktif.

- **AI Parallel Scoring** menilai kandidat dengan data yang cukup termasuk saat tren menahan BUY. Perhitungan memakai 25 pembanding dan kebijakan SELL sesuai pemicu. Untuk pengamatan tanpa pemicu, simulasi memakai kebijakan adaptif. Skor ini hanya untuk pemantauan.
- **Multi-Horizon Diagnostics** menampilkan keputusan scanner pada 15, 30, 60, 120, 180 dan 240 menit. Ketiadaan data ditandai tersendiri. Lolos scanner belum berarti order terisi.
- **Rejected BUY Tracker** mencatat ask pertama yang teramati dan menunggu jendela BUY 60 detik selesai. Sinyal yang kemudian lolos dikeluarkan. Per horizon, tracker memakai bid baru pertama dalam 60 detik setelah jatuh tempo. Estimasi menghitung biaya serta slippage kedua sisi atas jumlah yang bisa dijual dengan memperhitungkan lot dan volume. Ini simulasi tahan tetap tanpa aturan keluar dini. Data hilang tidak masuk median atau hitungan impas. Sinyal yang bertumpang tindih tidak dijumlahkan sebagai laba portofolio.
- **AI Peluang Terlewat** membandingkan STRK/USDT dengan 34 sinyal rugi dari 35 simulasi 15 menit pertama yang terukur. Tabel awal tetap sama saat sampel bertambah. Model kNN mengurutkan kemiripan berdasarkan pemicu, momentum, jarak SMA, volatilitas, volume, spread, porsi bid dan skor AI awal. Data candle hanya sampai penutupan saat sinyal. Tiap fitur numerik dibandingkan menurut peringkatnya pada sampel terdahulu. Kekurangan fitur mengurangi kemiripan.

Model belajar dari hasil bersih 15 menit yang sudah terukur sebelum candle sinyal baru ditutup dalam periode yang sama. Minimal 15 hasil dan 7 tetangga dengan sedikitnya 4 fitur numerik yang bervariasi diperlukan untuk membuat estimasi. Setelah penolakan terkonfirmasi, layanan menyimpan rata-rata 7 hasil terdekat dan rata-rata seluruh data latih sebagai acuan, maksimal 2 menit sejak pengamatan pertama. Riwayat lama hanya menjadi data latih. Dashboard membandingkan rata-rata galat absolut kedua metode pada prediksi yang sama setelah hasilnya terukur. Satu contoh untung belum membuktikan pola yang berulang.

Jalankan layanan `buy-diagnostics` bersama profil `research` dan `full-scanner`. Layanan ini hanya membaca volume riset, berlangganan harga publik dan menulis ke volume `diagnostic-data`. API membaca volume itu melalui `GET /api/trading/live/diagnostics` setelah login. Riwayat baru dimulai saat pengamatan aktif.

### AI Momentum & Volume

Model pembanding memakai maksimal 1.500 hasil simulasi bersih 15 menit terakhir yang diketahui sebelum candle sinyal ditutup. Dibutuhkan minimal 15 hasil lengkap. Model memberi bobot dua kali pada perubahan harga 5 menit, percepatan harga, rasio volume terhadap candle sebelumnya dan percepatan volume. Percepatan volume adalah selisih dua perubahan volume berturut-turut dibagi median 20 candle sebelumnya. Model juga memakai pemicu, momentum 15 dan 60 menit, jarak SMA, volatilitas, spread dan perbandingan volume 3 candle terakhir dengan 3 sebelumnya. Prediksi merata-ratakan 7 hasil dengan bobot yang lebih besar untuk sinyal terdekat. Penanda FLOKI hanya menunjukkan keanggotaan dalam 7 pembanding.

Panel membandingkan prediksi baru dengan prediksi kNN lama yang tersimpan untuk sinyal yang sama. Hasil historis direkonstruksi berdasarkan urutan waktu dan dipisahkan dari prediksi baru yang dibekukan sebelum simulasi berakhir. Galat absolut dihitung hanya untuk pasangan dengan hasil terukur. Simulasi atas BUY yang ditolak tidak mengukur laba transaksi live.

Untuk pilot gabungan, `LIVE_MOMENTUM_PRIORITY=on` pada `full-scanner` mengurutkan ulang hanya kandidat BUY yang sudah lolos berdasarkan estimasi bersih 15 menit tertinggi, termasuk bila semua estimasi baru negatif. Nilai yang sama mempertahankan urutan lama. Scanner membaca volume diagnostik secara baca saja. Jika data terlambat, periode atau biaya berbeda, atau ada kandidat lolos tanpa skor, urutan awal tetap dipakai. Worker memverifikasi ulang keputusan asli beserta batas risiko dan cooldown. Pengaturan ini tidak menambah izin BUY atau mengubah SELL. Nilai bawaan `off` mempertahankan urutan semula.

### Deteksi lonjakan momentum

`LIVE_SURGE_PRIORITY=on` hanya berlaku di `full-scanner` dengan strategi gabungan. Di tab **Trading Live → Lonjakan momentum**, contoh ZIL/USDT tanggal 20 Desember 2026 pukul 18.40 WIB ditampilkan terpisah dari hasil sejak aktivasi. Contoh historis ini dipakai untuk merancang ciri lonjakan. Hasilnya bukan validasi independen.

Detektor memakai 21 candle 5 menit yang berurutan dan sudah ditutup. Ambang awal adalah kenaikan 5 menit minimal 0,7%, kenaikan 15 menit minimal 1%, serta percepatan minimal 0,5 poin persentase. Volume terakhir minimal tiga kali median 20 candle sebelumnya. Volume tiga candle terakhir juga harus mencapai tiga kali volume tiga candle sebelumnya. Dengan begitu lonjakan masih terdeteksi ketika volume memuncak satu candle lebih awal.

Model mencocokkan perubahan harga, percepatan, volume, spread dan pemicu dengan 25 pola terdekat dari simulasi BUY yang ditolak. Model hanya memakai hasil bersih 15 menit yang sudah tersedia sebelum candle sinyal. Estimasi disesuaikan dengan batas kandidat hingga 8 USDT. Pengaruh 10% laba terbesar dibatasi, seluruh kerugian tetap dihitung. Prioritas memerlukan minimal 15 hasil positif, median dan estimasi bersih positif, serta spread maksimal 0,20%.

Sesudah pengurutan Momentum & Volume, hanya kandidat yang sudah disetujui scanner dapat bertukar urutan. Bila data pelatihan belum siap atau terlambat, urutan semula berlaku. Worker memverifikasi kembali kondisi pasar, kuota risiko dan harga sebelum mengirim order. Tidak ada akses kunci trading di detektor.

### Seleksi BUY di Trading Live

`LIVE_MULTI_CANDIDATES=on` mengaktifkan pemeriksaan berurutan hingga lima pair berbeda per menit di jalur gabungan. Tiap siklus memeriksa satu kandidat dari daftar terbaru. Sesudah penolakan, worker bisa mencoba pair berikutnya selama jendela 60 detik masih terbuka. Verifikasi ulang DeepSeek harus tetap memilih pair yang sama. Pemeriksaan yang belum selesai, reservasi order atau posisi aktif menghentikan pergantian kandidat. Kegagalan API pada penilaian final mengikuti aturan cadangan lokal yang sudah ada.

Panel **Seleksi BUY** menghitung kandidat yang benar-benar diperiksa worker sejak awal hari WIB, menampilkan 25 pemeriksaan terakhir dan memisahkan reservasi dari pengiriman order. Log ini terpisah dari ribuan sinyal scanner yang tidak masuk seleksi. Pemeriksaan harga, kelayakan pasar, posisi tunggal, risiko bertingkat, stop-loss, batas harian serta veto SELL tetap wajib.

Turbo merekam satu harga masuk simulasi untuk dua pengukuran bid baru pada menit ke-3 dan ke-5. Label 3 menit dimulai sejak pembaruan. Profil keluar gabungan memakai hasil 3 menit bila neto tidak positif dan hasil 5 menit bila positif. Profil ini membantu pengurutan setelah tersedia cukup pasangan data. Mekanisme tersebut tidak meniru trailing stop di antara dua pengamatan. Selama pengumpulan data, pemeringkatan memakai skor yang tersedia atau biaya. Model hanya bisa memveto pola setelah validasi terpisah. Aturan konfirmasi lama tetap berlaku.

`DAHONO_NEAR_LIMIT` membatasi pendapat kedua dalam kuota gabungan harian. Nilai bawaan 0 mematikan pendapat kedua. Kuota maksimum setengah batas gabungan, terbagi ke slot waktu merata dalam hari WIB. Dengan kuota 20, setiap slot 72 menit sejak tengah malam WIB dapat memakai satu panggilan. Slot kosong tidak diakumulasikan. Kandidat momentum yang ditolak karena rasio laba terhadap risiko dapat dinilai bila ada 15 pembanding lengkap, estimasi valid, harga segar dan biaya impas maksimal 1,20% atau batas konfigurasi yang lebih rendah. Jumlah pembanding untung dan nilai estimasi dicatat secara lokal tanpa ambang tambahan untuk pendapat kedua. Panel menghitung kandidat sebelum jadwal dan kuota sejak pembaruan, terpisah dari jumlah panggilan yang digunakan. Penilaian ulang setelah keputusan final tidak diikutkan. Model eksternal hanya menerima indikator pasar untuk pendapat kedua, tanpa data akun atau prediksi lokal. Panggilan berjalan terpisah dan hasilnya tidak dapat memberi izin BUY.

Pendapat kedua berjalan di latar belakang dengan waktu tunggu maksimum 20 detik. Penilaian final BUY tetap dibatasi 5 detik. Percobaan yang kehabisan waktu tetap memakan kuota dan tidak dikirim ulang.

### Prediksi & biaya di Trading Live

Aktifkan layanan `profit-learning` pada profil `research` bersama `full-scanner` dan `buy-diagnostics`. Layanan ini membaca snapshot, diagnostik dan hasil live secara read-only, tanpa kredensial bursa atau Dahono. Hanya volume `profit-data` yang dapat ditulis. `LIVE_PROFIT_LEARNING=on` pada worker dan API mengaktifkan pemeringkatan tambahan dan panel. Kandidat tetap harus lolos semua pemeriksaan lama, termasuk pemeriksaan ulang sesudah panggilan Dahono. Saat data terlambat, prioritas lama berlaku dan worker tetap memeriksa biaya setelah pembulatan tick. Mematikan fitur tidak menghapus data atau mengubah pengelolaan posisi.

Model 5 menit belajar dari maksimal 12.000 penolakan terkini dengan hasil bid terukur setelah 15 menit. Turbo belajar dari sinyal 1 menit dan hasil setelah 5 menit. Keduanya memakai hingga tujuh hari data, mengabaikan contoh bertumpuk per pair serta hanya memakai hasil yang diketahui sebelum batas pelatihan. Peluang dan estimasi neto per USDT dihitung per kelompok momentum, volume relatif dan spread dengan 30 contoh ekuivalen dari rata-rata pasar. Kontribusi laba dibatasi 10% saat pelatihan. Minimal 300 contoh, 10 untung dan 15 pembanding pada kelompok bersangkutan diperlukan untuk prediksi. Bila skor tidak lengkap, pembanding biaya memakai kenaikan bid minimum sampai impas. Urutan hanya berubah dalam jalur yang sama.

Veto statistik hanya untuk Turbo dan kandidat horizon 15 menit. Minimal 200 hasil baru, 10 untung, serta skor Brier di bawah acuan frekuensi untung diperlukan. Pola lemah harus memiliki ≥60 contoh latih, ≥10 pair, ≥30 waktu berbeda, <10% hasil positif dan rerata ditambah dua galat baku di bawah −0,1%. Pola itu juga harus rugi pada ≥30 evaluasi baru yang mencakup ≥5 pair dan ≥10 waktu. Ambang ini merupakan aturan operasional dan tidak menjamin laba.

Evaluasi 24 jam membekukan pilihan pertama dan pilihan hasil pemeringkatan dari kelompok kandidat simulasi yang sama, dengan 8 USDT per sinyal. Hasil hanya dibandingkan jika keduanya terukur. Evaluasi Dahono membandingkan kandidat final lokal dengan hasil setelah veto, memakai ukuran terverifikasi saat keputusan awal. Harga bid dan volume harus tersedia dalam 30 detik sesudah tenggat. Perhitungan memasukkan biaya, slippage, lot, dan hanya bagian yang dapat dijual. Sinyal simulasi dapat bertumpuk dan tidak mengikuti SELL dini. Profit factor dan drawdown live hanya dari posisi riil selesai sejak periode baru. Tidak ada panggilan tambahan ke Dahono.

### Adaptive Aggressive di Evaluasi Paper

**DeepSeek V4 Flash melalui Dahono.** Untuk pilot multi-koin gabungan, isi `DAHONO_API_KEY` di `.env` VPS dan gunakan `LIVE_DAHONO_MODE=veto` dengan `DAHONO_DAILY_LIMIT=100`. Hanya worker live menerima kunci. Setelah mengubah environment, muat ulang worker ketika tidak ada posisi dan order tertunda. Periksa panel Trading Live → Strategi. Mode lokal bawaan adalah `off`.

Untuk kandidat BUY final, worker mengirim pair, pemicu, perubahan harga serta rasio volume 5 menit, spread dan ringkasan skor lokal ke `https://gateway.dahono.com/v1/chat/completions`. Tidak ada data akun. VETO membatalkan BUY. APPROVE tetap memerlukan pemeriksaan ulang. Bila kunci kosong, kuota habis, API gagal, respons tidak valid atau batas 5 detik terlampaui, keputusan kembali ke AI lokal. Pembatas panggilan bertahan setelah restart, maksimum 100 per hari WIB termasuk pendapat kedua dan percobaan gagal. SELL dan stop-loss tidak memakai Dahono.

Pilot `LIVE_TURBO=on` membutuhkan radar USDT aktif, Adaptive Aggressive, risiko bertingkat dan stop-limit. Worker mendahulukan strategi lama. Tanpa `LIVE_MULTI_CANDIDATES=on`, worker memverifikasi maksimal satu kandidat Turbo per menit. Candle 1 menit tertutup harus naik ≥0,20% dengan volume USDT meningkat dan ≥2× median lima candle sebelumnya. Penutupan di atas lima high sebelumnya ditandai Early Breakout. Re-entry memerlukan satu candle penuh baru setelah SELL untung terkonfirmasi, maksimal sekali dalam lima menit pada pair tersebut.

Worker memeriksa ulang data 1 menit dari bursa, veto SELL dan tren dari 100 candle 5 menit, estimasi AI dengan 15 pembanding, biaya impas ≤1,20%, ukuran lot, saldo dan kedalaman. Jika mode berpasangan dimatikan, konfirmasi arah Turbo masih menggunakan horizon 15–120 menit. SELL pelindung dan Profit Lock tetap berlaku. Trailing dari puncak positif diperketat menjadi 0,10% dan menjadi 0,05% saat puncak naik ≥2% dari biaya per unit. Mulai menit ke-3 bot meminta SELL jika hasil neto tidak positif atau tidak terukur. Menit ke-5 wajib keluar tanpa perpanjangan, terlepas dari horizon AI. Eksekusi tetap bergantung pada koneksi, likuiditas dan konfirmasi stop bursa. Lihat **Trading Live → Strategi**.

Aktifkan **AI Turbo 3 dan 5 menit** melalui `LIVE_TURBO_PAIRED=on` pada worker dan API bersama `LIVE_TURBO=on`, `LIVE_PROFIT_LEARNING=on` dan `LIVE_MULTI_CANDIDATES=on`. Khusus Turbo Momentum, Early Breakout dan Re-entry, keputusan memakai prediksi 3 dan 5 menit. Jika bukti kurang atau kedaluwarsa, bot melewatkan BUY. Pemeriksaan tren 15 menit, veto SELL, model biaya tambahan, risiko akun dan pemeriksaan akhir DeepSeek tetap berlaku.

#### Model kelanjutan HOME untuk semua pair USDT

`LIVE_HOME_CONTINUATION=additional` mengaktifkan pembelajaran fase pasar, prioritas dan jalur BUY tambahan melalui worker Turbo yang sama. HOME adalah contoh pola. Fase ditentukan dari candle tertutup, momentum, perubahan volume, volatilitas, jarak ke puncak sebelumnya dan jumlah candle naik. Estimasi per koin menggabungkan hasil koin itu dengan 18 observasi ekuivalen dari koin pembanding. Riwayat awal dari scanner hanya membantu estimasi awal dan pengurutan.

Panel **Trading Live → Seleksi BUY** menampilkan hasil setelah biaya dan slippage untuk 8 USDT per simulasi. Worker mencatat ask saat pemeriksaan terakhir. Layanan `profit-learning` mengukur bid dan volume setelah 3 dan 5 menit dengan toleransi 30 detik. Data yang hilang dipisahkan. Perbandingan dengan ask sebelumnya dari scanner terbatas pada sinyal yang sama dan kedua hasilnya tersedia. Simulasi bisa bertumpang tindih dan berbeda dari transaksi riil.

Jika AI Turbo menolak, hanya fase lanjutan dengan volume minimal 3× dan percepatan positif yang dapat dipertimbangkan. Syaratnya mencakup 30 contoh sebanding dengan harga saat keputusan dari minimal 8 pair dan 6 kelompok jam berbeda dalam 7 hari terakhir. Hasil lengkap terakhir dari seluruh pasar harus tersedia dalam 12 menit. Prediksi kedua horizon harus positif dan 15 contoh terdekat harus lolos aturan laba, risiko dan ukuran order Turbo. Model tambahan wajib tervalidasi tanpa veto pada kedua horizon. Pemeriksaan tren, biaya, stop bursa, DeepSeek beserta kebijakan cadangannya dan batas akun tetap berlaku.

`LIVE_HOME_EXIT=tighten` hanya dapat membatalkan penantian saat evaluasi Adaptive Exit menit ke-3. Prediksi saat BUY perlu minimal 30 contoh sebanding dengan kerugian maksimal 0,5% pada menit ke-3. Batas atas Wilson untuk peluang pulih harus di bawah 20%, hasil bersih rata-rata memburuk dan tidak ada contoh koin itu yang pulih. Jika bukti kurang, aturan Adaptive Exit semula tetap berlaku. Kedua opsi HOME nonaktif secara bawaan.

Setiap menit yang memiliki kandidat, worker mencocokkan riwayat sinyal dengan dua hasil simulasi bersih untuk ask masuk yang sama. Bid keluar harus terukur pada waktunya sebelum sinyal baru. Riwayat mencakup maksimal tujuh hari. Model belajar dari sinyal untung dan rugi yang memiliki catatan bid, tanpa mengganti data yang hilang dengan harga penutupan candle. Hasil yang berdekatan pada pair yang sama hanya diambil sekali. Model memilih 15 pembanding dengan pemicu dan kelompok momentum serta volume satu menit yang sama, maksimal tiga per pair. Jarak mempertimbangkan spread, biaya, lalu rincian momentum, percepatan, perubahan volume dan volatilitas saat sudah tersedia.

Estimasi dihitung terpisah untuk menit ke-3, menit ke-5 dan simulasi keluar di menit ke-3 bila belum untung. Ketiganya harus memiliki laba melebihi 1,2 kali rugi setelah membatasi pengaruh satu lonjakan terbesar. Dua horizon masing-masing perlu tiga pembanding untung. Rata-rata tiga kerugian terburuk maksimal 3% dari nominal. Ukuran 8 USDT perlu minimal delapan pembanding untung di setiap durasi dan rata-rata tiga rugi terburuk maksimal 1,5%. Risiko akun dapat menurunkan ukuran menjadi 6 USDT atau menolak BUY. Panel **Trading Live → Seleksi BUY** memisahkan kelulusan model dari order. Contoh BUY terlewat memakai simulasi 8 USDT setelah biaya. Hasil pada dua titik waktu tidak mereproduksi trailing stop, stop-limit atau fill riil.

Untuk mempelajari lonjakan seperti FRAX, worker menyimpan perubahan harga dan volume satu menit serta momentum, percepatan, pertumbuhan volume dan volatilitas lima menit sebelum memeriksa tren, biaya dan veto SELL. Pembanding dengan rincian yang mirip mendapat prioritas. Riwayat lama dengan informasi terbatas tetap dapat menjadi pembanding cadangan. Panel **Trading Live → Seleksi BUY** merangkum jumlah pola terperinci dan tumpang tindih veto AI Turbo dengan model tambahan per hari WIB. Simulasi veto memakai aturan dasar keluar di menit ke-3 jika belum untung dan menit ke-5 selebihnya. Kolom hasil hanya menghitung pengamatan yang tersedia. Kedua veto tetap berlaku.

`LIVE_TURBO_ADAPTIVE_EXIT=on` di worker dan API memberi pengecualian terbatas pada evaluasi menit ke-3 khusus BUY Turbo baru yang lolos kedua horizon. Estimasi bersih saat evaluasi harus berada di antara −0,5% dan impas. Setiap pemeriksaan membutuhkan bid baru yang terus naik dengan volume cukup, stop-limit bursa aktif, biaya dan ekuitas terverifikasi, serta prediksi lima menit positif yang tercatat saat BUY. Jarak antar pemeriksaan maksimal 12 detik. Worker meminta SELL ketika estimasi kembali positif, syarat gagal atau mencapai menit ke-5. Restart membatalkan penantian bila bukti harga terputus. Stop-loss, trailing, batas rugi harian dan sinyal SELL tetap didahulukan. Ambang 0,5% mengatur izin menunggu. Harga eksekusi dan waktu terisi bergantung pada pasar.

Opsi live `LIVE_ADAPTIVE_AGGRESSIVE=on` hanya berlaku bersama pilot gabungan, Adaptive Hold, risiko bertingkat dan stop-limit. Worker membaca kandidat terbaru dari volume simulasi secara read-only jika strategi utama tidak memilih pair. Worker menghitung ulang model, candle, harga, batas impas 1,20% dan risiko akun sebelum reservasi bersama. Median dapat negatif pada jalur ini. Sinyal terlambat, veto SELL, akhir periode penerimaan sinyal simulasi atau data hilang menutup jalur tambahan. Posisi tetap dikelola worker live. Lihat aturan di panel strategi live dan hasil transaksi pada riwayat order.

Layanan `adaptive-aggressive` (profil `research`) membandingkan dua portofolio simulasi selama 10 hari sejak dijalankan pertama kali. Panel ada di **Evaluasi Paper → Adaptive Aggressive**. Sumber harga adalah bid dan ask publik, dengan pemeriksaan lot dan volume. Layanan tidak menerima kunci akun atau volume live. Volume riset dan diagnostik hanya dibaca. Hasil, posisi dan waktu mulai tersimpan di volume `adaptive-paper-data` dan dilanjutkan setelah restart. API hanya membaca hasil.

Pembanding memakai kandidat yang disetujui scanner gabungan. Varian baru memprioritaskan jalur tambahan di seluruh pair spot USDT. Syarat awalnya kenaikan 5 menit minimal 0,30%, percepatan 0,20 poin persentase, volume yang meningkat hingga minimal 3 kali median 20 candle, momentum 15 menit tidak negatif dan tanpa sinyal SELL SMA. Selisih SMA 9/21 pada tren 15 menit boleh sampai −0,10% jika tidak makin melebar. Batas impas jalur tambahan 1,20%.

Untuk setiap durasi 15, 30, 60 dan 120 menit, model memakai 15 contoh mirip dengan hasil terukur sebelum penutupan candle. Sinyal bertumpuk pada pair yang sama disaring. Setelah membatasi pengaruh laba terbesar, total laba harus melampaui 1,2 kali total rugi dengan minimal tiga contoh untung. Rata-rata kerugian tiga contoh terburuk dibatasi 3%. Durasi terpilih membatasi perpanjangan SELL, sementara proteksi dapat menjual lebih awal.

Kedua sisi hanya menerima sinyal saat data pembanding dan model tersedia pada candle yang sama. Setiap sisi memakai riwayat simulasi sendiri untuk menilai risiko, satu posisi, batas 8 USDT (6 untuk risiko sedang), lewati risiko tinggi, ambang rugi harian 1 USDT WIB dan stop-loss 3%. Biaya 0,4044% dan slippage 0,10% per sisi. Empat jam terakhir khusus untuk keluar. Jika bid belum layak, SELL menunggu harga dan volume terverifikasi. Hasil simulasi tidak menjamin hasil eksekusi bursa.

### AI Momentum Lanjutan

**AI Momentum Lanjutan** di tab **Trading Live** memakai `LIVE_CONTINUATION=on` bersama `LIVE_MARKET_RADAR=on` dan strategi gabungan. Opsi ini membuka jalur BUY uang riil. Nilai bawaan `off`. Terapkan konfigurasi yang sama pada `full-scanner`, `api` dan `live`. Worker dan scanner hanya membaca volume diagnostik. Panel menampilkan estimasi simulasi setelah biaya untuk 30, 60 dan 120 menit, jumlah pembanding yang untung dan riwayat satu jam terakhir.

Radar memeriksa seluruh pair spot USDT. Untuk breakout 5 menit dengan estimasi awal 15 menit negatif, model membandingkan momentum, percepatan volume, volatilitas dan spread dengan breakout terdahulu yang ditolak. Hanya hasil terukur sebelum candle sinyal yang masuk data latih. Setiap durasi memerlukan 25 pembanding dan minimal 15 yang untung. Median serta estimasi bersih setelah membatasi pengaruh lonjakan ekstrem harus positif. Simulasi SELL per pair juga wajib lolos. Worker menghitung ulang dengan 100 candle tertutup, harga dan anggaran terkini. Data terlambat atau biaya yang berbeda menutup jalur tambahan. Veto SELL dan batas risiko tetap berlaku. Durasi prediksi tidak memaksa posisi ditahan sampai waktu tersebut.

Prediksi pertama disimpan per pair dan candle di `surge-priority.db` setelah snapshot scanner diterbitkan. Simulasi pembanding hanya dihitung untuk penolakan final dengan waktu kutipan yang sama. Bid yang tidak tersedia dipisahkan dari hasil terukur. Status naik prioritas tidak berarti BUY terisi.

### Deteksi awal lonjakan dan evaluasi SELL

Aktifkan `LIVE_EARLY_MOMENTUM=on` bersama AI Momentum Lanjutan pada scanner, API dan worker. Panel Trading Live memantau candle 5 menit yang sudah tutup dengan kenaikan minimal 0,30%, percepatan minimal 0,20 poin persentase, momentum 15 menit positif dan volume yang tumbuh hingga minimal 3 kali median sebelumnya. Sinyal awal saja tidak membuka BUY.

Biaya impas normal tetap maksimal 1,20%. Dengan `LIVE_SURGE_MAX_RISE_BPS=135`, hanya breakout terkonfirmasi yang lolos model lonjakan dan simulasi SELL per pair boleh mendapat tambahan hingga 0,15 poin persentase. Tambahan dibatasi separuh nilai yang lebih kecil antara median dan estimasi laba bersih relatif terhadap nominal BUY. Worker memeriksa ulang sebelum order. Untuk menonaktifkan pengecualian, kembalikan nilai ke `120`.

Panel evaluasi membandingkan prediksi SELL dengan simulasi tahan sampai 15, 30, 60 dan 120 menit untuk breakout yang ditolak. Hasil posisi riil dengan prediksi yang dapat dipasangkan ditampilkan terpisah. Evaluasi tidak mengubah waktu SELL.

Dengan `LIVE_CONTINUOUS_SCAN=on` di `full-scanner`, jendela pengamatan diperpanjang 10 hari saat tersisa 24 jam. Riwayat, awal periode, batas waktu posisi dan periode latih dasar per pair tetap. Model breakout diperbarui setiap candle dari simulasi yang sudah terukur sebelum sinyal. Menonaktifkan opsi menghentikan perpanjangan berikutnya.

### AI Multi-Horizon dan Adaptive Recovery

Dengan `PAPER_MULTI_OPPORTUNITIES=on`, layanan `full-scanner` memulai perbandingan terpisah dalam `horizon-paper.db`. Acuan meniru pilot Adaptive Hold dengan BUY 15 menit. Kandidat memakai tiga perubahan di bawah. Kedua simulasi memakai ask dan bid aktual, biaya per sisi, satu posisi, batas BUY 8 USDT dan ambang rugi 1 USDT per hari WIB. Periode dimulai saat pengamatan pertama dan berakhir bersama Full Market Scanner. Hasil lama tetap tersedia.

Untuk posisi baru, `LIVE_MULTI_OPPORTUNITIES=on` pada worker dan API menggunakan pemeringkatan baru dengan `LIVE_MULTI_HOLD=adaptive` dan `LIVE_MULTI_PILOT=on`. Worker tetap memeriksa ulang candle, model, saldo, biaya, volume, batas pengguna, dan minimum pasar. Jika laporan baru tidak tersedia atau kedaluwarsa, BUY menunggu. Status portofolio paper tidak menentukan saldo atau posisi live.

- Sinyal 5 menit dengan tren 15 menit dan kondisi satu jam yang mendukung dapat lolos berdasarkan perkiraan 15, 30, 60, atau 120 menit. Estimasi 15 menit mendapat prioritas. Untuk durasi tambahan, setiap model memakai hingga 1.000 candle sebelum batas pelatihan yang sama, dengan interval hasil yang tidak tumpang tindih. Minimal 3 dari 25 pembanding harus untung. Rata-rata setelah mengeluarkan contoh terbaik harus positif setelah spread, biaya dan slippage. Durasi perkiraan mengasumsikan hold tetap, sehingga hasil SELL aktual bisa berbeda.
- Ukuran BUY dapat turun mengikuti volume tersedia pada kedua sisi. Lot harus tetap dapat dijual pada estimasi harga stop-loss, termasuk cadangan biaya dan pemeriksaan sisa pembulatan. Tidak ada penambahan posisi untuk mengejar kerugian.
- Pada evaluasi menit ke-15, Adaptive Recovery boleh memperpanjang posisi sekali sampai menit ke-30 jika tren naik terkonfirmasi dan estimasi rugi paling banyak 0,5% dari biaya porsi yang bisa dijual. Setelah itu perpanjangan kembali memerlukan estimasi laba positif. Hilangnya data selama pemulihan atau perkiraan rugi melebihi ambang memicu upaya SELL. Ambang ini tidak menjamin harga eksekusi. Aturan keluar protektif, termasuk stop-loss 3%, tetap berlaku.

Gunakan **Jeda BUY** di **Trading Live** untuk mempertahankan pemantauan SELL. **Jeda semua** juga menghentikan pengiriman SELL. Tunggu seluruh posisi, biaya dan order selesai sebelum mengganti mode.

### Kesiapan scanner dan uji 180 menit

Layanan `full-scanner` menyimpan 100 candle 5 menit tertutup per pasangan dan jenis pasar di `scanner-candles.db` pada volume riset. Setelah restart, scanner memeriksa kesinambungan waktu dan harga penutupan yang tumpang tindih. Celah dilengkapi lewat WebSocket atau permintaan riwayat dengan pembatasan laju yang sama. Bid dan ask harus tetap baru. Hingga delapan kandidat tambahan disiapkan dari ticker berjalan tanpa ikut pemeringkatan BUY pada siklus itu.

**Trading Live** dan **Evaluasi Strategi → Full Market Scanner** menampilkan kelengkapan candle, harga, model, status cache, dan pengamatan terbaik dalam 60 detik pertama setelah penutupan candle. Angka kesiapan menghitung pasangan yang bisa dinilai. Satu pasangan bisa kekurangan beberapa jenis data sekaligus.

Dengan `PAPER_MULTI_OPPORTUNITIES=on`, uji di `paper-180.db` membandingkan dua dompet simulasi sejak pengamatan yang sama. Acuan memakai AI Multi-Horizon sampai 120 menit. Kandidat juga dapat memilih prediksi 180 menit. Hanya BUY simulasi yang memilih prediksi itu dapat diperpanjang dari 120 ke 180 menit jika syarat tren, likuiditas, risiko dan laba bersih tetap terpenuhi. Model eksperimen di `paper-180-models.db` memilih 25 pembanding dari hingga 2.000 candle sebelum batas pelatihan semula. Jika mode gabungan dimatikan, worker multi-horizon memakai `horizon-paper.db` dengan batas 120 menit.

## Trading live BTC/USDT

Tab **Trading Live** menyimpan batas per pembelian dengan nilai awal **8 USDT**. Dana berasal dari saldo USDT spot yang tersedia. Worker menyisihkan cadangan biaya 1% di dalam batas tersebut dan memakai order limit IOC untuk membatasi harga. Bot menjual posisi BTC yang tercatat dari transaksi worker, memakai `STOP_LOSS_PCT` dan `MAX_DAILY_LOSS_QUOTE`, dan menghitung batas harian pada hari kalender WIB. [Biaya Tokocrypto](https://support.tokocrypto.com/hc/id/articles/360004044591-Informasi-Biaya-Transaksi-di-Tokocrypto) [Aturan order](https://www.tokocrypto.com/apidocs/#new-order-signed)

Isi `TOKOCRYPTO_TRADE_API_KEY` dan `TOKOCRYPTO_TRADE_API_SECRET` berizin Spot Trading di `.env` privat VPS. Saat upgrade dari konfigurasi lama, pindahkan key trading lama ke variabel khusus ini sebelum menjalankan worker. Layanan `live` membaca sinyal candle dari worker paper dan menyimpan riwayat transaksi riil secara terpisah di volume `live-data`.

Pilih **Aktifkan Live** untuk mulai menerima sinyal dari candle baru. **Jeda BUY** menahan pembelian baru sambil menjalankan proteksi SELL. Saat BUY dilanjutkan, bot menunggu candle baru. **Jeda semua** menghentikan pengiriman order baru. Order yang sudah dikirim tetap direkonsiliasi. Worker mencadangkan satu order per candle di SQLite dengan ID desimal dan memeriksa ulang pengaturan sebelum POST. Jika respons belum pasti, worker memeriksa status dan biaya order tanpa mengirimkannya ulang. Posisi dan hasil bersih memperhitungkan komisi, pajak, serta ICEx dari order yang terkonfirmasi. [Status order dan transaksi](https://www.tokocrypto.com/apidocs/#query-order-signed) [Biaya transaksi Tokocrypto](https://support.tokocrypto.com/hc/id/articles/360004044591-Informasi-Biaya-Transaksi-di-Tokocrypto)

Untuk percobaan berumur minimal 10 menit yang belum memiliki ID order Tokocrypto, worker memeriksa order terbuka, riwayat order, dan riwayat fill. Dua hasil pemeriksaan lengkap tanpa aktivitas terkait, terpisah minimal 30 detik, dapat menutup catatan lokal dan membuka pemrosesan sinyal berikutnya. Hasil pemeriksaan yang gagal atau meragukan mempertahankan status tertunda. Percobaan lama dan kode respons yang tersedia tetap tercatat untuk audit. [Riwayat order Tokocrypto](https://www.tokocrypto.com/apidocs/#all-orders-signed)

Tab **Trading Live** juga memuat catatan keputusan per candle dan evaluasi live vs. paper yang memasangkan arah order serta candle yang sama. Evaluasi memakai harga isi aktual dan biaya yang tercatat. P&L perbandingan tampil saat ada posisi yang sudah ditutup dan bisa dibandingkan. Monitor Telegram membaca ledger live untuk mengabarkan hasil order atau status yang belum pasti.

**Kualitas eksekusi** menampilkan waktu dari sinyal ke percobaan kirim, waktu ke fill terakhir yang terkonfirmasi, selisih harga isi terhadap limit, estimasi dan biaya aktual untuk volume terisi, serta alasan kegagalan jika tersedia. Order lama menampilkan angka yang sudah tercatat. **Riwayat perubahan pengaturan** menyimpan akun, waktu, dan nilai sebelum serta sesudah setiap perubahan kontrol live.

Ubah **Batas rugi harian** dan **Maksimum pembelian harian** dari tab yang sama. Jumlah beli menghitung order dengan eksekusi penuh atau sebagian sejak 00.00 WIB. Kosongkan batas jumlah untuk menggunakan perilaku awal, atau isi nol untuk menjeda pembelian sambil tetap mengizinkan penjualan posisi yang dikelola bot. Monitor juga mengabarkan gangguan worker live yang berlanjut dan pemulihannya.

Stop-loss intrakandle mengecek harga bid pada setiap siklus worker live selama ada posisi BTC. `LIVE_INTRABAR_STOP_MODE=shadow` mencatat pemicu di dashboard dan Telegram. `active` mengizinkan SELL limit IOC dari pemicu itu. Bot memeriksa umur respons harga, saldo spot, ukuran minimum, dan order tertunda sebelum mengirim. Setelah percobaan SELL intrakandle, bot menunggu minimal 60 detik dan merekonsiliasi hasilnya sebelum menghitung ulang kuantitas. [Aturan order Tokocrypto](https://www.tokocrypto.com/apidocs/#new-order-signed)

Jika detail order resmi sudah mengonfirmasi fill akhir BUY dan biaya belum tersedia, bot menahan BUY baru. Stop-loss dapat memakai posisi konservatif dengan cadangan biaya serta saldo spot terkini. Dashboard menandai biaya yang masih direkonsiliasi. Setelah biaya terkonfirmasi, posisi dan P&L dihitung dari BUY lalu SELL terkait dalam satu transaksi SQLite. [Detail order Tokocrypto](https://www.tokocrypto.com/apidocs/#query-order-signed)

`LIVE_SCALPING_PILOT=collect` mengalihkan BUY baru ke pilot BTC setelah posisi SMA yang masih dapat dijual selesai. Worker memakai sinyal SMA 9/21 pada 5 menit, tren SMA 9/21 pada 15 menit, maksimal dua BUY terisi per hari WIB, hingga 8 USDT per BUY, dan ambang rugi harian 1 USDT. Exit mengikuti aturan risiko dan mencoba jual setelah posisi mencapai 15 menit. `off` menghentikan BUY scalping baru. Worker tetap mengelola exit posisi scalping yang masih terbuka.

Panel AI Scalping BTC memakai pasangan BUY–SELL pilot yang sudah terkonfirmasi, dengan hasil bersih setelah fee aktual. Model memakai data sebelum awal hari WIB dan mulai memberi skor observasi setelah minimal 20 posisi valid, termasuk 5 untung dan 5 impas atau rugi. Skor dan estimasi rugi dipakai untuk evaluasi. Aturan pilot mengendalikan order.

Sebelum BUY otomatis, bot menghitung bid yang diperlukan untuk impas dari bid dan ask terbaru, komisi, pajak, ICEx, serta cadangan `SLIPPAGE_BPS` di setiap sisi. Default `LIVE_FEE_BPS=40.44` per sisi mengikuti tarif BTC/USDT dan `LIVE_MAX_ENTRY_RISE_BPS=120` membatasi jarak dari bid saat ini ke titik impas menjadi 1,20%. BUY dilewati saat jaraknya lebih besar. Riwayat keputusan live menampilkan alasan, angka perkiraan, dan batas yang berlaku pada candle tersebut. [Biaya transaksi Tokocrypto](https://support.tokocrypto.com/hc/id/articles/360004044591-Informasi-Biaya-Transaksi-di-Tokocrypto)

Tab **Evaluasi Strategi** mengukur perubahan harga sesuai arah sinyal BUY atau SELL setelah 1, 3, dan 6 candle berturut-turut, termasuk sinyal yang dilewati bot. Angka tersebut menunjukkan pergerakan harga sebelum biaya. Unduh hingga 50 baris sinyal terbaru melalui **Unduh CSV** untuk ditinjau terpisah.

### Backtest historis

Jalankan `docker compose run --rm --no-deps backtest python -m bot.research --days 180 --order-limit 8` untuk menarik candle publik. Cache dan laporan disimpan di volume `research-data`. Report memilih satu kandidat MA dari periode awal dan membandingkannya dengan strategi saat ini dalam empat periode berikutnya dengan saldo awal yang sama per periode. Ringkasan menjumlahkan laba/rugi empat periode dan mengambil drawdown terbesar dari empat periode. Simulasi memakai harga penutupan candle, estimasi biaya 0,4044% per transaksi, dan `SLIPPAGE_BPS`. [API candle Tokocrypto](https://www.tokocrypto.com/apidocs/#kline-candlestick-data) [Acuan biaya](https://support.tokocrypto.com/hc/id/articles/360004044591-Informasi-Biaya-Transaksi-di-Tokocrypto)

`docker compose up -d --no-deps paper-candidate` menjalankan kandidat yang memenuhi kriteria laporan dalam SQLite tersendiri. Jika laporan berikutnya tidak meloloskan kandidat, jeda worker tersebut dengan `docker compose stop paper-candidate`. Tab **Evaluasi Strategi** menampilkan cakupan data, hasil per periode, dan status paper kandidat.

### Training penyaring BUY

Jalankan `docker compose run --rm --no-deps buy-filter-training` untuk membangun dataset BTC/USDT SMA 9/21 dan menguji regresi logistik secara paper. Opsi `python -m bot.training --latest` memakai 180 hari hingga jam terakhir yang sudah selesai. Sinyal masuk pada pembukaan candle berikutnya dengan estimasi fee dan slippage. Dataset menyimpan hasil bersih setelah 1, 3, dan 6 candle serta hasil sampai exit strategi. Model dilatih pada 90 hari awal, ambang skor dipilih pada 45 hari berikutnya dan diukur di 45 hari terakhir. Label yang keluar dari periode asal dikecualikan dari fitting.

`docker compose up -d --no-deps training-observer` mencatat bid, ask, spread, dan estimasi impas dari sinyal BUY paper yang baru. Pencatat membuka database sumber dengan koneksi baca-saja. SQLite tetap memakai direktori volume untuk berkas pendukung WAL. Quote yang waktunya cocok ikut disimpan di CSV. Model historis memakai fitur candle karena data bid/ask historis tidak tersedia di cache. Laporan menampilkan biaya fill riil sebagai pembanding estimasi, beserta jumlah sampelnya. Tab **Evaluasi Strategi** menampilkan hasil baseline dan kandidat serta unduhan dataset.

`docker compose run --rm --no-deps buy-filter-stress` menguji ketahanan kedua strategi pada periode uji dari laporan training, memakai cache candle 5 menit dan skor dari model yang sama. Spread, jeda dan fill parsial memakai asumsi yang tercantum di **Evaluasi Strategi**. Skenario fill parsial memakai slot waktu yang sama untuk kedua strategi. Hasil diterbitkan ke `execution-stress-report.json`.

`docker compose run --rm --no-deps break-even-filter` menguji penyaring BUY yang mengambil median perubahan harga setelah 45 menit dari 25 sinyal historis serupa. Estimator memakai sampel yang hasilnya lengkap di periode latih. Kandidat dan baseline berbagi aturan keluar, biaya, dan modal simulasi. **Evaluasi Strategi** juga menampilkan jumlah sinyal BUY SMA 9/21 yang mencapai impas serta median hasil bersih pada 45 menit, 2 jam, dan 4 jam. Audit memakai harga pembukaan candle 5 menit di tiap horizon dan menghitung sinyal dengan hasil yang tersedia dalam periode uji.

`docker compose up -d --no-deps two-hour-paper` memulai uji paper 30 hari yang dihitung dari akhir periode audit BUY. Penyaring memperkirakan pergerakan harga selama dua jam untuk menentukan BUY yang memenuhi titik impas. Baseline dan kandidat berbagi aturan keluar dan biaya simulasi. Model dan pengaturan disimpan saat uji dimulai. Panel **Evaluasi Strategi** memperbarui hasil setiap jam dari candle publik yang sudah tutup.

Setelah laporan training tersedia, `docker compose up -d --no-deps forward-paper` memulai uji paper 30 hari. Baseline BTC/USDT SMA 9/21 15m dan kandidat dengan penyaring BUY masing-masing mendapat saldo virtual 1.000 USDT dengan batas 8 USDT per BUY serta aturan keluar dan risiko yang sama. Keduanya memakai bid/ask publik yang sama, mensimulasikan fill jika volume di harga terbaik mencukupi, dan memakai estimasi biaya dari laporan training. Model dan pengaturan dibekukan saat uji dimulai dan dilanjutkan dari `forward-paper.db` bila layanan dimulai ulang. Tab **Evaluasi Strategi** menampilkan P&L bersih, drawdown, dan hasil rata-rata per penutupan posisi.

Tab **Evaluasi Strategi** juga menampilkan heartbeat, candle tertutup terakhir, usia bid/ask, dan jumlah BUY tanpa skor. Jalankan `docker compose up -d --no-deps forward-alerts` untuk mengaktifkan notifikasi gangguan dan pemulihan dengan `TELEGRAM_BOT_TOKEN` dan `TELEGRAM_CHAT_ID` yang sama seperti layanan `monitor`. Insiden dan antrean tersimpan di `forward-alerts.db`.

## CI/CD GitHub Actions

Workflow **CI** memeriksa logika bot dan konfigurasi Compose pada push dan pull request. Workflow **Deploy to VPS** dijalankan manual dari branch default dan menjalankan CI lagi sebelum menerbitkan image ke GHCR. Deploy memeriksa koneksi PostgreSQL dan akun awal sebelum mengganti layanan yang berjalan, lalu memeriksa kesehatan API melalui Nginx.

1. Siapkan direktori deploy yang tetap dan bisa ditulis oleh pengguna SSH pada VPS Linux **x86-64**. Pengguna tersebut perlu akses Docker, Compose v2.24+, Bash, dan tar. Letakkan `.env` di direktori itu jika perlu pengaturan khusus. Untuk paket GHCR privat, autentikasikan Docker pada VPS dengan akses baca paket. [Dokumentasi GHCR](https://docs.github.com/en/packages/working-with-a-github-packages-registry/working-with-the-container-registry)
2. Di environment GitHub Actions `production`, isi variabel `DEPLOY_HOST`, `DEPLOY_USER`, `DEPLOY_DIR` (path absolut), dan `DEPLOY_PORT` jika bukan 22. Isi secret `DEPLOY_SSH_KEY` dan `DEPLOY_KNOWN_HOSTS` dengan host key VPS yang sudah diverifikasi. Runner GitHub harus bisa menjangkau SSH VPS. [Dokumentasi environment GitHub](https://docs.github.com/en/actions/how-tos/deploy/configure-and-manage-deployments/manage-environments)
3. Jalankan **Actions → Deploy to VPS → Run workflow**. Untuk menerapkan perubahan `.env` secara manual sesudah deploy, gunakan image yang telah terpasang:

   ```sh
   BOT_IMAGE="$(cat .deployed-image)" docker compose up -d --no-build
   ```
