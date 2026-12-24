import os
import json
import logging
import threading
import uuid
from http.server import HTTPServer, BaseHTTPRequestHandler
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from math import radians, sin, cos, sqrt, atan2

from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup,
    KeyboardButton, ReplyKeyboardMarkup, ReplyKeyboardRemove,
)
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler,
    MessageHandler, filters, ContextTypes,
)

import gspread
from google.oauth2.service_account import Credentials

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(name)s %(levelname)s %(message)s",
)
logger = logging.getLogger(__name__)

# ============== ENV ==============
BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.environ["ADMIN_ID"])
OFFICE_LAT = float(os.environ["OFFICE_LAT"])
OFFICE_LON = float(os.environ["OFFICE_LON"])
SHEET_ID = os.environ["SHEET_ID"]
GOOGLE_CREDENTIALS_JSON = os.environ["GOOGLE_CREDENTIALS_JSON"]

TZ = ZoneInfo("Asia/Jakarta")
RADIUS_M = 200
LOCATION_MAX_AGE_SEC = 300

# ============== SHIFT CONFIG ==============
# window: (start_minute, end_minute) inclusive, dalam menit sejak midnight WIB
# ontime_end: batas akhir TEPAT WAKTU (inklusif)
SHIFTS = {
    "SHIFT 1": {"window": (5 * 60, 9 * 60 + 29), "ontime_end": 7 * 60 + 15, "start_str": "05.00", "end_str": "09.29"},
    "MIDDLE":  {"window": (9 * 60 + 30, 12 * 60 + 59), "ontime_end": 10 * 60 + 15, "start_str": "09.30", "end_str": "12.59"},
    "SHIFT 2": {"window": (13 * 60, 19 * 60), "ontime_end": 14 * 60 + 45, "start_str": "13.00", "end_str": "19.00"},
}
SHIFT_CODE = {"S1": "SHIFT 1", "M": "MIDDLE", "S2": "SHIFT 2"}

BOT_START_TIME = None
_pending_bantuan = {}
_job_locks = {}

# ============== HELPERS ==============
def now_wib():
    return datetime.now(TZ)

def today_str():
    return now_wib().strftime("%Y-%m-%d")

def tomorrow_str():
    return (now_wib() + timedelta(days=1)).strftime("%Y-%m-%d")

def haversine(lat1, lon1, lat2, lon2):
    R = 6371000
    p1, p2 = radians(lat1), radians(lat2)
    dp = radians(lat2 - lat1)
    dl = radians(lon2 - lon1)
    a = sin(dp / 2) ** 2 + cos(p1) * cos(p2) * sin(dl / 2) ** 2
    return R * 2 * atan2(sqrt(a), sqrt(1 - a))

def minutes_of_day(t):
    return t.hour * 60 + t.minute

def check_shift_window(shift, now):
    start, end = SHIFTS[shift]["window"]
    return start <= minutes_of_day(now) <= end

def is_late(shift, now):
    return minutes_of_day(now) > SHIFTS[shift]["ontime_end"]

# ============== SHEETS DB ==============
class SheetsDB:
    def __init__(self, sheet_id, creds_json):
        creds = Credentials.from_service_account_info(
            json.loads(creds_json),
            scopes=["https://www.googleapis.com/auth/spreadsheets"],
        )
        self.client = gspread.authorize(creds)
        self.sh = self.client.open_by_key(sheet_id)
        self._ensure_sheets()

    def _ensure_sheets(self):
        defs = [
            ("Staff",     ["kode_staff", "nama", "telegram_id", "shift_tetap"], 4),
            ("Absen",     ["tanggal", "kode_staff", "nama", "shift", "jam_absen",
                           "status", "latitude", "longitude", "alasan", "bukti_foto_id"], 10),
            ("JadwalOFF", ["tanggal", "kode_staff"], 2),
            ("LogJob",    ["tanggal", "nama_job", "sudah_jalan"], 3),
        ]
        for name, headers, cols in defs:
            try:
                ws = self.sh.worksheet(name)
                row1 = ws.row_values(1)
                if not row1 or row1[0] != headers[0]:
                    ws.insert_row(headers, 1)
            except gspread.WorksheetNotFound:
                ws = self.sh.add_worksheet(title=name, rows=1000, cols=cols)
                ws.append_row(headers)
        self.staff = self.sh.worksheet("Staff")
        self.absen = self.sh.worksheet("Absen")
        self.off = self.sh.worksheet("JadwalOFF")
        self.logjob = self.sh.worksheet("LogJob")

    def get_staff_all(self):
        return self.staff.get_all_records()

    def get_staff_by_tid(self, tid):
        for r in self.get_staff_all():
            if str(r.get("telegram_id", "")).strip() == str(tid):
                return r
        return None

    def get_staff_by_kode(self, kode):
        k = str(kode).upper().strip()
        for r in self.get_staff_all():
            if str(r.get("kode_staff", "")).upper().strip() == k:
                return r
        return None

    def get_absen_by_date(self, tanggal):
        return [r for r in self.absen.get_all_records()
                if str(r.get("tanggal", ""))[:10] == tanggal]

    def get_absen_by_kode(self, kode, tanggal):
        k = str(kode).upper().strip()
        for r in self.get_absen_by_date(tanggal):
            if str(r.get("kode_staff", "")).upper().strip() == k:
                return r
        return None

    def save_absen(self, row):
        self.absen.append_row(row)

    def is_off_scheduled(self, kode, tanggal):
        k = str(kode).upper().strip()
        for r in self.off.get_all_records():
            if str(r.get("tanggal", ""))[:10] == tanggal and \
               str(r.get("kode_staff", "")).upper().strip() == k:
                return True
        return False

    def add_off_schedule(self, tanggal, kode):
        self.off.append_row([tanggal, kode])

    def job_ran_today(self, nama_job, tanggal):
        for r in self.logjob.get_all_records():
            if str(r.get("tanggal", ""))[:10] == tanggal and r.get("nama_job") == nama_job:
                return True
        return False

    def mark_job_ran(self, nama_job, tanggal):
        self.logjob.append_row([tanggal, nama_job, "YES"])

db = SheetsDB(SHEET_ID, GOOGLE_CREDENTIALS_JSON)

# ============== KEYBOARDS ==============
def menu_kb():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("SHIFT 1 (05.00-09.29)", callback_data="shift:S1")],
        [InlineKeyboardButton("MIDDLE (09.30-12.59)",  callback_data="shift:M")],
        [InlineKeyboardButton("SHIFT 2 (13.00-19.00)", callback_data="shift:S2")],
        [InlineKeyboardButton("IZIN / SAKIT", callback_data="izin_sakit")],
        [InlineKeyboardButton("BANTUAN", callback_data="bantuan")],
    ])

def location_kb():
    return ReplyKeyboardMarkup(
        [[KeyboardButton("📍 Kirim Lokasi", request_location=True)]],
        resize_keyboard=True, one_time_keyboard=True,
    )

# ============== COMMAND HANDLERS ==============
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("pending_shift", None)
    user = update.effective_user
    staff = db.get_staff_by_tid(user.id)

    prefix = ""
    if BOT_START_TIME and (now_wib() - BOT_START_TIME).total_seconds() < 30:
        prefix = "⏳ Bot baru bangun, tunggu 30 detik ya...\n\n"

    if not staff:
        await update.message.reply_text(
            prefix + "👋 Selamat datang!\n\nKamu belum terdaftar.\n"
            "Ketik: /daftar KODE_STAFF\nContoh: /daftar BUDI01",
            reply_markup=ReplyKeyboardRemove(),
        )
        return

    await update.message.reply_text(
        prefix + f"👋 Halo *{staff['nama']}*!\nPilih menu:",
        parse_mode="Markdown",
        reply_markup=menu_kb(),
    )

async def cmd_daftar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not context.args:
        await update.message.reply_text("Format: /daftar KODE_STAFF\nContoh: /daftar BUDI01")
        return

    kode = context.args[0].upper().strip()
    cell = db.staff.find(kode, in_column=1)
    # FIX #6: eksplisit None check (Cell object selalu truthy)
    if cell is None:
        await update.message.reply_text(f"❌ Kode {kode} tidak ditemukan. Hubungi admin.")
        return

    db.staff.update_cell(cell.row, 3, str(user.id))
    nama = db.staff.cell(cell.row, 2).value
    await update.message.reply_text(
        f"✅ Terdaftar sebagai *{nama}* ({kode})\nKetik /start untuk mulai absen.",
        parse_mode="Markdown",
    )

async def cmd_batal(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text("Dibatalkan.", reply_markup=ReplyKeyboardRemove())

async def cmd_bantuan(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "*📖 BANTUAN ABSEN*\n\n"
        "1. /start — buka menu\n"
        "2. Pilih shift\n"
        "3. Kirim lokasi via tombol 📍\n"
        "4. Absen 1x per hari\n\n"
        "*Jendela Absen (WIB):*\n"
        "• SHIFT 1: 05.00–09.29\n"
        "• MIDDLE : 09.30–12.59\n"
        "• SHIFT 2: 13.00–19.00\n\n"
        "*Batas Telat:*\n"
        "• SHIFT 1: > 07.15\n"
        "• MIDDLE : > 10.15\n"
        "• SHIFT 2: > 14.45\n\n"
        "*Radius:* 200 m dari titik kerja",
        parse_mode="Markdown",
    )

async def cmd_admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    await update.message.reply_text(
        "*🛠 MENU ADMIN*\n\n"
        "/addstaff KODE Nama [SHIFT] — Tambah staff\n"
        "/today — Absensi hari ini\n"
        "/rekap — Rekap hari ini\n"
        "/offbesok Nama1, Nama2 — Set OFF besok\n"
        "/reset — Hapus data hari ini\n"
        "/admin — Menu ini\n\n"
        "Atau balas `OFF Budi, Ani` untuk set OFF besok.",
        parse_mode="Markdown",
    )

async def cmd_addstaff(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    if len(context.args) < 2:
        await update.message.reply_text("Format: /addstaff KODE Nama [SHIFT]\nContoh: /addstaff BUDI01 Budi SHIFT 1")
        return
    kode = context.args[0].upper()
    nama = context.args[1]
    shift = " ".join(context.args[2:]) if len(context.args) > 2 else ""
    if db.get_staff_by_kode(kode):
        await update.message.reply_text(f"❌ Kode {kode} sudah ada.")
        return
    db.staff.append_row([kode, nama, "", shift])
    await update.message.reply_text(f"✅ Ditambahkan: {kode} | {nama} | {shift or '-'}")

async def cmd_today(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    today = today_str()
    records = db.get_absen_by_date(today)
    if not records:
        await update.message.reply_text(f"Belum ada absen hari ini ({today}).")
        return
    lines = [f"📊 *ABSENSI {today}*\n"]
    for r in records:
        lines.append(f"• {r['nama']} | {r['shift']} | {r['jam_absen']} | *{r['status']}*")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")

async def cmd_rekap(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    await send_recap(update.message.reply_text, context)

async def cmd_reset(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    today = today_str()

    # Hapus Absen hari ini
    rows = db.absen.get_all_values()
    to_delete = [i for i, row in enumerate(rows[1:], start=2)
                 if row and str(row[0])[:10] == today]
    for i in reversed(to_delete):
        db.absen.delete_rows(i)

    # FIX #7: Hapus LogJob hari ini juga (supaya job bisa re-run setelah reset untuk testing)
    log_rows = db.logjob.get_all_values()
    log_delete = [i for i, row in enumerate(log_rows[1:], start=2)
                  if row and str(row[0])[:10] == today]
    for i in reversed(log_delete):
        db.logjob.delete_rows(i)

    await update.message.reply_text(
        f"🗑 Dihapus {len(to_delete)} record Absen + {len(log_delete)} log job untuk {today}."
    )

async def cmd_offbesok(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    if not context.args:
        await update.message.reply_text("Format: /offbesok Nama1, Nama2")
        return
    names_arg = " ".join(context.args)
    await process_off_command(update.message, names_arg, tomorrow_str())

async def process_off_command(message, names_arg, target_date):
    names = [n.strip() for n in names_arg.split(",") if n.strip()]
    created, not_found = [], []
    for name in names:
        staff = db.get_staff_by_kode(name)
        if not staff:
            for r in db.get_staff_all():
                if str(r.get("nama", "")).upper().strip() == name.upper():
                    staff = r
                    break
        if staff:
            if not db.is_off_scheduled(staff["kode_staff"], target_date):
                db.add_off_schedule(target_date, staff["kode_staff"])
                if not db.get_absen_by_kode(staff["kode_staff"], target_date):
                    db.save_absen([target_date, staff["kode_staff"], staff["nama"],
                                   "-", "-", "OFF", "", "", "", ""])
            created.append(staff["nama"])
        else:
            not_found.append(name)
    msg = f"✅ OFF {target_date}:\n"
    msg += "\n".join(f"• {n}" for n in created) if created else "(kosong)"
    if not_found:
        msg += f"\n\n⚠️ Tidak ditemukan: {', '.join(not_found)}"
    await message.reply_text(msg)

# ============== CALLBACK HANDLER ==============
async def cb_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    data = q.data

    if data == "cancel":
        await q.answer()
        context.user_data.clear()
        await q.edit_message_text("Dibatalkan.")
        return

    if data.startswith("shift:"):
        await q.answer()
        await handle_shift_select(q, context)
        return

    if data == "izin_sakit":
        await q.answer()
        await handle_izin_sakit(q, context)
        return

    if data.startswith("izintype:"):
        await q.answer()
        await handle_izintype(q, context, data.split(":", 1)[1])
        return

    if data == "izin_skip_photo":
        await handle_skip_photo(q, context)
        return

    if data == "bantuan":
        await q.answer()
        context.user_data["bantuan_step"] = "text"
        await q.edit_message_text("🆘 Tulis masalah kamu (GPS error / HP lemot / dll):")
        return

    if data.startswith("bantuan_acc:"):
        await q.answer()
        await handle_bantuan_acc(q, context, data.split(":", 1)[1])
        return

    if data.startswith("bantuan_tolak:"):
        await q.answer()
        await handle_bantuan_tolak(q, context, data.split(":", 1)[1])
        return

    if data == "rekap_detail":
        await q.answer()
        await handle_rekap_detail(q)
        return

    await q.answer("Unknown")

async def handle_shift_select(q, context):
    user = q.from_user
    staff = db.get_staff_by_tid(user.id)
    if not staff:
        await q.edit_message_text("❌ Kamu belum terdaftar. /daftar KODE_STAFF")
        return

    today = today_str()
    existing = db.get_absen_by_kode(staff["kode_staff"], today)
    if existing:
        await q.edit_message_text(
            f"❌ Kamu udah absen hari ini.\nStatus: *{existing['status']}*",
            parse_mode="Markdown",
        )
        return

    if db.is_off_scheduled(staff["kode_staff"], today):
        await q.edit_message_text("❌ Hari ini kamu OFF. Tidak perlu absen.")
        return

    shift = SHIFT_CODE.get(q.data.split(":", 1)[1])
    if not shift:
        await q.edit_message_text("❌ Shift tidak dikenal.")
        return

    now = now_wib()
    if not check_shift_window(shift, now):
        s = SHIFTS[shift]
        await q.edit_message_text(
            f"❌ Bukan jendela {shift}.\n"
            f"Jendela {shift}: {s['start_str']}–{s['end_str']}\n"
            f"Sekarang: {now.strftime('%H.%M')}"
        )
        return

    context.user_data["pending_shift"] = shift
    await q.edit_message_text(f"✅ {shift} dipilih. Sekarang kirim lokasi kamu.")
    await context.bot.send_message(
        user.id,
        "👇 Tekan tombol di bawah untuk kirim lokasi:",
        reply_markup=location_kb(),
    )

async def handle_izin_sakit(q, context):
    staff = db.get_staff_by_tid(q.from_user.id)
    if not staff:
        await q.edit_message_text("❌ Kamu belum terdaftar.")
        return

    # FIX #2: clear pending_shift
    context.user_data.pop("pending_shift", None)

    existing = db.get_absen_by_kode(staff["kode_staff"], today_str())
    if existing:
        await q.edit_message_text(f"❌ Kamu udah absen hari ini ({existing['status']}).")
        return

    # FIX #3: cek jadwal OFF juga
    if db.is_off_scheduled(staff["kode_staff"], today_str()):
        await q.edit_message_text("❌ Hari ini kamu OFF. Tidak perlu lapor IZIN/SAKIT.")
        return

    await q.edit_message_text(
        "Pilih jenis:",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("IZIN", callback_data="izintype:IZIN")],
            [InlineKeyboardButton("SAKIT", callback_data="izintype:SAKIT")],
            [InlineKeyboardButton("⬅ Batal", callback_data="cancel")],
        ]),
    )

async def handle_izintype(q, context, izin_type):
    context.user_data["izin_type"] = izin_type
    context.user_data["izin_step"] = "reason"
    await q.edit_message_text(
        f"Kamu pilih *{izin_type}*.\n\nKetik ALASAN:",
        parse_mode="Markdown",
    )

async def handle_skip_photo(q, context):
    if context.user_data.get("izin_type") != "IZIN":
        await q.answer("Foto wajib untuk SAKIT!", show_alert=True)
        return
    await q.answer()
    context.user_data["bukti_foto_id"] = ""
    await finalize_izin(q, context, is_callback=True)

async def finalize_izin(target, context, is_callback=False):
    user = target.from_user
    staff = db.get_staff_by_tid(user.id)
    if not staff:
        return
    today = today_str()
    now = now_wib()
    izin_type = context.user_data.get("izin_type")
    reason = context.user_data.get("izin_reason", "")
    photo_id = context.user_data.get("bukti_foto_id", "")

    db.save_absen([today, staff["kode_staff"], staff["nama"], "-",
                   now.strftime("%H:%M"), izin_type, "", "", reason, photo_id])

    for k in ["izin_type", "izin_reason", "izin_step", "bukti_foto_id"]:
        context.user_data.pop(k, None)

    text = (
        f"✅ *{izin_type}* tercatat\n"
        f"Nama: {staff['nama']}\n"
        f"Alasan: {reason}\n"
        f"Jam: {now.strftime('%H.%M')}"
    )
    if is_callback:
        await target.edit_message_text(text, parse_mode="Markdown")
    else:
        await target.reply_text(text, parse_mode="Markdown")

    try:
        await context.bot.send_message(
            ADMIN_ID,
            f"📝 *{izin_type}*\n{staff['nama']} ({staff['kode_staff']})\n"
            f"Alasan: {reason}\nJam: {now.strftime('%H.%M')}",
            parse_mode="Markdown",
        )
    except Exception:
        logger.exception("notify admin izin failed")

# ============== LOCATION HANDLER ==============
async def handle_location(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    user = update.effective_user
    loc = msg.location
    if not loc:
        return

    staff = db.get_staff_by_tid(user.id)
    if not staff:
        await msg.reply_text("❌ Kamu belum terdaftar. /daftar KODE_STAFF")
        return

    pending_shift = context.user_data.get("pending_shift")
    if not pending_shift:
        await msg.reply_text("❌ Pilih shift dulu. /start")
        return

    # Anti-forward
    if getattr(msg, "forward_origin", None) or getattr(msg, "forward_date", None):
        await msg.reply_text("❌ Lokasi forward ditolak. Gunakan Share Location.")
        return

    # Anti-pin manual dari Maps (venue attached)
    if getattr(msg, "venue", None):
        await msg.reply_text("❌ Lokasi pin manual dari Maps ditolak. Gunakan Share Location.")
        return

    # Anti-basi (umur > 5 menit)
    if msg.date:
        age = (datetime.now(timezone.utc) - msg.date).total_seconds()
        if age > LOCATION_MAX_AGE_SEC:
            await msg.reply_text(
                f"❌ Lokasi sudah {int(age)} detik lalu. Kirim lokasi terbaru (< 5 menit)."
            )
            return

    # Radius
    dist = haversine(loc.latitude, loc.longitude, OFFICE_LAT, OFFICE_LON)
    if dist > RADIUS_M:
        await msg.reply_text(
            f"❌ Kamu di luar area kerja ({int(dist)} m dari kantor, maks {RADIUS_M} m)."
        )
        return

    # Anti-dobel
    today = today_str()
    existing = db.get_absen_by_kode(staff["kode_staff"], today)
    if existing:
        context.user_data.pop("pending_shift", None)
        await msg.reply_text(
            f"❌ Kamu udah absen hari ini ({existing['status']}).",
            reply_markup=ReplyKeyboardRemove(),
        )
        return

    now = now_wib()

    # FIX #1 (CRITICAL): Re-check jendela shift sebelum save
    if not check_shift_window(pending_shift, now):
        context.user_data.pop("pending_shift", None)
        s = SHIFTS[pending_shift]
        await msg.reply_text(
            f"❌ Jendela {pending_shift} sudah tutup ({s['start_str']}–{s['end_str']}).\n"
            f"Sekarang: {now.strftime('%H.%M')} WIB.\n"
            f"Absen dibatalkan. Pilih shift lain di /start.",
            reply_markup=ReplyKeyboardRemove(),
        )
        return

    late = is_late(pending_shift, now)
    status = "HADIR - TELAT" if late else "HADIR - TEPAT WAKTU"

    db.save_absen([
        today, staff["kode_staff"], staff["nama"], pending_shift,
        now.strftime("%H:%M"), status, loc.latitude, loc.longitude, "", "",
    ])
    context.user_data.pop("pending_shift", None)

    await msg.reply_text(
        f"✅ *Absen Berhasil!*\n"
        f"{pending_shift} - {status} - Jam {now.strftime('%H.%M')}",
        parse_mode="Markdown",
        reply_markup=ReplyKeyboardRemove(),
    )

    try:
        await context.bot.send_message(
            ADMIN_ID,
            f"📥 *ABSEN MASUK*\n{staff['nama']} ({staff['kode_staff']})\n"
            f"{pending_shift} | {now.strftime('%H.%M')} | *{status}*",
            parse_mode="Markdown",
        )
    except Exception:
        pass

# ============== TEXT HANDLER ==============
async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    text = update.message.text.strip()

    # Admin OFF lewat teks
    if user.id == ADMIN_ID and text.upper().startswith("OFF "):
        await process_off_command(update.message, text[4:], tomorrow_str())
        return

    # IZIN reason
    if context.user_data.get("izin_step") == "reason":
        context.user_data["izin_reason"] = text
        context.user_data["izin_step"] = "photo"
        izin_type = context.user_data.get("izin_type")
        if izin_type == "SAKIT":
            await update.message.reply_text(
                "📸 Kirim FOTO BUKTI (wajib untuk SAKIT).\nContoh: surat dokter / foto kondisi."
            )
        else:
            await update.message.reply_text(
                "📸 Kirim FOTO BUKTI (opsional untuk IZIN), atau tekan Skip.",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("⏭ Skip Foto", callback_data="izin_skip_photo")]
                ]),
            )
        return

    # BANTUAN text
    if context.user_data.get("bantuan_step") == "text":
        staff = db.get_staff_by_tid(user.id)
        if not staff:
            await update.message.reply_text("Kamu belum terdaftar.")
            context.user_data.pop("bantuan_step", None)
            return

        bid = uuid.uuid4().hex[:12]
        _pending_bantuan[bid] = {
            "user_id": user.id,
            "kode_staff": staff["kode_staff"],
            "nama": staff["nama"],
            "message": text,
            "time": now_wib().strftime("%H.%M"),
            "shift": context.user_data.get("pending_shift", ""),
        }
        context.user_data.pop("bantuan_step", None)

        try:
            await context.bot.send_message(
                ADMIN_ID,
                f"🆘 *{staff['nama']}* minta BANTUAN\n"
                f"Kode: {staff['kode_staff']}\n"
                f"Masalah: {text}\n"
                f"Jam: {now_wib().strftime('%H.%M')}",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("✅ ACC HADIR", callback_data=f"bantuan_acc:{bid}")],
                    [InlineKeyboardButton("❌ TOLAK", callback_data=f"bantuan_tolak:{bid}")],
                ]),
            )
            await update.message.reply_text("✅ Pesan bantuan terkirim ke admin. Tunggu konfirmasi.")
        except Exception:
            logger.exception("forward bantuan failed")
            await update.message.reply_text("⚠️ Gagal kirim ke admin.")
        return

    await update.message.reply_text("Ketik /start untuk mulai.")

async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # FIX #8: beri feedback jika foto tidak dibutuhkan
    if context.user_data.get("izin_step") != "photo":
        await update.message.reply_text(
            "ℹ️ Foto tidak sedang dibutuhkan.\nKetik /start untuk membuka menu."
        )
        return
    if not update.message.photo:
        return
    photo = update.message.photo[-1]
    context.user_data["bukti_foto_id"] = photo.file_id
    await finalize_izin(update.message, context, is_callback=False)

# ============== BANTUAN CALLBACKS ==============
async def handle_bantuan_acc(q, context, bid):
    if q.from_user.id != ADMIN_ID:
        return
    info = _pending_bantuan.pop(bid, None)
    if not info:
        await q.edit_message_text("Request tidak ditemukan / sudah diproses.")
        return
    today = today_str()
    if db.get_absen_by_kode(info["kode_staff"], today):
        await q.edit_message_text(f"{info['nama']} sudah punya record hari ini.")
        return
    now = now_wib()
    shift = info.get("shift") or "-"
    status = "HADIR - TEPAT WAKTU"
    if info.get("shift") and is_late(info["shift"], now):
        status = "HADIR - TELAT"
    db.save_absen([
        today, info["kode_staff"], info["nama"], shift,
        now.strftime("%H:%M"), status, "", "", "ACC ADMIN via BANTUAN", "",
    ])
    await q.edit_message_text(f"✅ ACC {info['nama']} → {status}")
    try:
        await context.bot.send_message(
            info["user_id"],
            f"✅ Bantuan kamu di-ACC admin.\nStatus: *{status}*",
            parse_mode="Markdown",
        )
    except Exception:
        pass

async def handle_bantuan_tolak(q, context, bid):
    if q.from_user.id != ADMIN_ID:
        return
    info = _pending_bantuan.pop(bid, None)
    if not info:
        await q.edit_message_text("Request tidak ditemukan / sudah diproses.")
        return
    await q.edit_message_text(f"❌ TOLAK {info['nama']}")
    try:
        await context.bot.send_message(
            info["user_id"],
            "❌ Bantuan kamu ditolak admin. Hubungi admin langsung atau coba absen ulang.",
        )
    except Exception:
        pass

# ============== REKAP ==============
async def send_recap(reply_fn, context):
    today = today_str()
    records = db.get_absen_by_date(today)
    counts = {
        "HADIR - TEPAT WAKTU": 0, "HADIR - TELAT": 0,
        "IZIN": 0, "SAKIT": 0, "OFF": 0, "ALPA": 0,
    }
    for r in records:
        s = r.get("status", "")
        if s in counts:
            counts[s] += 1
    text = (
        f"📊 *Rekap {today}*\n"
        f"Hadir Tepat Waktu: {counts['HADIR - TEPAT WAKTU']}\n"
        f"Hadir Telat: {counts['HADIR - TELAT']}\n"
        f"Izin: {counts['IZIN']}\n"
        f"Sakit: {counts['SAKIT']}\n"
        f"Off: {counts['OFF']}\n"
        f"Alpa: {counts['ALPA']}"
    )
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("📋 LIHAT DETAIL", callback_data="rekap_detail")]
    ])
    await reply_fn(text, parse_mode="Markdown", reply_markup=kb)

async def handle_rekap_detail(q):
    today = today_str()
    records = db.get_absen_by_date(today)
    if not records:
        await q.edit_message_text(f"Belum ada data untuk {today}.")
        return
    lines = [f"📋 *DETAIL {today}*\n"]
    for r in records:
        lines.append(f"• {r['nama']} | {r['shift']} | {r['jam_absen']} | {r['status']}")
    await q.edit_message_text("\n".join(lines), parse_mode="Markdown")

# ============== JOBS ==============
def get_lock(name):
    if name not in _job_locks:
        import asyncio
        _job_locks[name] = asyncio.Lock()
    return _job_locks[name]

async def job_reminder(context, shift, deadline_str):
    async with get_lock(f"reminder_{shift}"):
        today = today_str()
        job_name = f"REMINDER_{shift}"
        if db.job_ran_today(job_name, today):
            return
        reminded = 0
        for staff in db.get_staff_all():
            if not staff.get("kode_staff") or not staff.get("telegram_id"):
                continue
            shift_tetap = str(staff.get("shift_tetap", "")).upper().strip()
            if shift_tetap and shift_tetap != shift:
                continue
            if db.get_absen_by_kode(staff["kode_staff"], today):
                continue
            if db.is_off_scheduled(staff["kode_staff"], today):
                continue
            try:
                await context.bot.send_message(
                    int(staff["telegram_id"]),
                    f"⏰ *{shift}* belum absen!\nJendela tutup {deadline_str}.\n\nKetik /start untuk absen.",
                    parse_mode="Markdown",
                )
                reminded += 1
            except Exception as e:
                logger.warning(f"reminder failed {staff.get('nama')}: {e}")
        db.mark_job_ran(job_name, today)
        logger.info(f"Reminder {shift} → {reminded} staff")

async def job_off_reminder(context):
    async with get_lock("off_reminder"):
        today = today_str()
        if db.job_ran_today("OFF_REMINDER", today):
            return
        try:
            await context.bot.send_message(
                ADMIN_ID,
                "📅 *Besok siapa yang OFF?*\n\nBalas: `OFF Budi, Ani`\nAtau: /offbesok Budi, Ani",
                parse_mode="Markdown",
            )
            db.mark_job_ran("OFF_REMINDER", today)
        except Exception:
            logger.exception("off reminder failed")

async def job_alpa(context):
    async with get_lock("alpa"):
        today = today_str()
        if db.job_ran_today("ALPA", today):
            return
        alpa_count = off_count = 0
        for staff in db.get_staff_all():
            if not staff.get("kode_staff"):
                continue
            if db.get_absen_by_kode(staff["kode_staff"], today):
                continue
            if db.is_off_scheduled(staff["kode_staff"], today):
                db.save_absen([today, staff["kode_staff"], staff["nama"],
                               "-", "-", "OFF", "", "", "", ""])
                off_count += 1
                continue
            db.save_absen([today, staff["kode_staff"], staff["nama"],
                           "-", "-", "ALPA", "", "", "", ""])
            alpa_count += 1
        db.mark_job_ran("ALPA", today)
        logger.info(f"ALPA → alpa={alpa_count} off={off_count}")

async def job_recap(context):
    async with get_lock("recap"):
        today = today_str()
        if db.job_ran_today("RECAP", today):
            return
        try:
            async def reply_fn(text, **kw):
                await context.bot.send_message(ADMIN_ID, text, **kw)
            await send_recap(reply_fn, context)
            db.mark_job_ran("RECAP", today)
        except Exception:
            logger.exception("recap failed")

# FIX #4: try-catch per job supaya error di satu job tidak skip job lain
async def scheduled_checker(context):
    now = now_wib()
    h, m = now.hour, now.minute

    jobs = []
    if h == 8 and m == 45:
        jobs.append(("reminder_S1", lambda: job_reminder(context, "SHIFT 1", "09.29")))
    if h == 12 and m == 30:
        jobs.append(("reminder_M", lambda: job_reminder(context, "MIDDLE", "12.59")))
    if h == 18 and m == 0:
        jobs.append(("off_reminder", lambda: job_off_reminder(context)))
    if h == 18 and m == 30:
        jobs.append(("reminder_S2", lambda: job_reminder(context, "SHIFT 2", "19.00")))
    if h == 19 and m == 1:
        jobs.append(("alpa_1901", lambda: job_alpa(context)))
    if h == 19 and m == 5:
        jobs.append(("alpa_1905", lambda: job_alpa(context)))
        jobs.append(("recap", lambda: job_recap(context)))
    if h == 19 and m == 10:
        jobs.append(("alpa_1910", lambda: job_alpa(context)))

    for name, job_fn in jobs:
        try:
            await job_fn()
        except Exception:
            logger.exception(f"job {name} failed")

# ============== HEALTH SERVER ==============
class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"OK")
    def log_message(self, *args):
        pass

def start_health_server():
    port = int(os.environ.get("PORT", 10000))
    server = HTTPServer(("0.0.0.0", port), HealthHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    logger.info(f"Health server on :{port}")

# ============== MAIN ==============
async def post_init(app):
    global BOT_START_TIME
    BOT_START_TIME = now_wib()
    logger.info(f"Bot started {BOT_START_TIME}")
    try:
        await app.bot.send_message(ADMIN_ID, "🟢 Bot sudah online.")
    except Exception:
        pass

def main():
    start_health_server()
    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("daftar", cmd_daftar))
    app.add_handler(CommandHandler("batal", cmd_batal))
    app.add_handler(CommandHandler("bantuan", cmd_bantuan))
    app.add_handler(CommandHandler("admin", cmd_admin))
    app.add_handler(CommandHandler("addstaff", cmd_addstaff))
    app.add_handler(CommandHandler("today", cmd_today))
    app.add_handler(CommandHandler("rekap", cmd_rekap))
    app.add_handler(CommandHandler("reset", cmd_reset))
    app.add_handler(CommandHandler("offbesok", cmd_offbesok))

    app.add_handler(CallbackQueryHandler(cb_handler))
    app.add_handler(MessageHandler(filters.LOCATION, handle_location))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    app.job_queue.run_repeating(scheduled_checker, interval=30, first=10)

    logger.info("Polling...")
    app.run_polling(drop_pending_updates=False)

if __name__ == "__main__":
    main()