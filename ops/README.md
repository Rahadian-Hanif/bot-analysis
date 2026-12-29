# Memeriksa rilis dan cadangan

## Kesiapan layanan

Jalankan `docker compose exec -T live python -B -m bot.deploy_health` dari direktori rilis.
Pemeriksaan menunggu heartbeat baru. Pada mode multi-koin, scanner juga harus
menerbitkan data baru dengan setidaknya satu pasar siap.
Kode keluar nonnol menandakan rilis belum terverifikasi.
Pemeriksaan ini tidak mengirim order dan tidak mengubah kontrol BUY.

## Cadangan inti

Jalankan `powershell.exe -NoProfile -NonInteractive -File .\ops\backup.ps1`
dari Windows dengan profil SSH yang memiliki akses ke VPS. Nama host bawaan
adalah `vps-techcraft`. Klien memerlukan entri host yang sudah diverifikasi.

Skrip memakai SQLite Online Backup untuk buku transaksi live, bot paper,
antrean monitor, dan evaluasi profit. Setiap salinan merupakan snapshot mandiri.
Cadangan juga memuat skema autentikasi dan akun dashboard beserta hash sandinya.
Sesi aktif, pembatasan login, data aplikasi lain, `.env`, cache pasar, arsip
diagnostik dan database eksperimen lain tidak ikut disalin.

Operator VPS harus bisa menjalankan Docker dan alat PostgreSQL lokal.
Sebelum transfer, skrip membuka ulang salinan SQLite, menjalankan
`PRAGMA quick_check`, lalu memulihkan akun di klaster sementara yang hanya
mendengarkan socket privat. Skrip membandingkan hasil ekspor ulang dengan sumber.

Klien memeriksa ulang arsip setelah enkripsi. Hanya file akhiran `.zip.dpapi`
di `%LOCALAPPDATA%\BotAnalysis\Backups` yang selesai diverifikasi.
File `.part` menandakan salinan yang belum selesai. Tidak ada penghapusan otomatis.
DPAPI memerlukan profil Windows asal. Jaga akses ke profil ini.

Untuk instalasi lokal ini, buka Task Scheduler dan periksa `BotAnalysis-VerifiedBackup`.
Jadwal harian berjalan pukul 21.00 WIB ketika pengguna masuk dan jaringan tersedia.
Windows dapat mengejar jadwal yang terlewat. Periksa hasil tugas dan waktu arsip terbaru.
Tugas menggunakan salinan skrip di `%LOCALAPPDATA%\BotAnalysis\BackupClient`.

## Membaca arsip tanpa menimpa produksi

Gunakan profil Windows yang membuat arsip. Dekripsi hanya di lingkungan tepercaya.
Contoh berikut memeriksa daftar isi di memori tanpa mengekstrak data.

```powershell
Add-Type -AssemblyName System.Security
Add-Type -AssemblyName System.IO.Compression
$archive = Get-ChildItem "$env:LOCALAPPDATA\BotAnalysis\Backups\*.zip.dpapi" |
    Sort-Object Name -Descending | Select-Object -First 1
$bytes = [Security.Cryptography.ProtectedData]::Unprotect(
    [IO.File]::ReadAllBytes($archive.FullName), $null, 'CurrentUser')
$zip = [IO.Compression.ZipArchive]::new([IO.MemoryStream]::new($bytes), 'Read')
try { $zip.Entries | Select-Object FullName,Length } finally { $zip.Dispose() }
```

Untuk latihan pemulihan, gunakan volume baru tanpa kunci bursa dan tanpa worker.
Jalankan skema `auth.sql` di klaster kosong yang terisolasi. Impor `users.copy`
melalui `COPY bot_analysis_auth.users FROM STDIN`. Periksa integritas setiap
salinan SQLite. Setelah insiden, cocokkan posisi, order, biaya dan stop dengan
bursa sebelum mempertimbangkan aktivasi trading dari sebuah salinan lama.
