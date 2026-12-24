# 🤖 Bot Absensi Telegram V1

Absensi staff toko via Telegram. **WIB (Asia/Jakarta)**, **radius 200 m**, **anti-dobel**, **anti-lokasi palsu**, **job otomatis ALPA**.

## 🗂 Struktur Sheet

Buat 1 Google Spreadsheet dengan 4 sheet (bot akan buat otomatis jika belum ada):

| Sheet | Kolom |
|---|---|
| `Staff` | kode_staff, nama, telegram_id, shift_tetap |
| `Absen` | tanggal, kode_staff, nama, shift, jam_absen, status, latitude, longitude, alasan, bukti_foto_id |
| `JadwalOFF` | tanggal, kode_staff |
| `LogJob` | tanggal, nama_job, sudah_jalan |

---

## 🔑 1. Setup Google Sheets

1. Buka https://console.cloud.google.com → **New Project**.
2. **APIs & Services → Library** → enable:
   - Google Sheets API
   - Google Drive API
3. **APIs & Services → Credentials → Create Credentials → Service Account**.
4. Buat nama SA → tab **Keys → Add Key → Create new key → JSON** → download.
5. Buka file JSON → salin email di field `client_email`.
6. Buat Google Sheet baru → **Share** ke email SA → akses **Editor**.
7. Salin ID Sheet dari URL: `https://docs.google.com/spreadsheets/d/⟨SHEET_ID⟩/edit`.

---

## 🤖 2. Setup Bot Telegram

1. Chat `@BotFather` → `/newbot` → simpan **BOT_TOKEN**.
2. Chat bot kamu sekali (biar bisa kirim pesan).
3. Chat `@userinfobot` → salin **ID** → simpan sebagai **ADMIN_ID**.

---

## 💻 3. Upload ke GitHub

```bash
mkdir absen-bot && cd absen-bot
# copy bot.py, requirements.txt, README.md ke sini
git init
git add .
git commit -m "v1"
git branch -M main
git remote add origin https://github.com/USERNAME/absen-bot.git
git push -u origin main