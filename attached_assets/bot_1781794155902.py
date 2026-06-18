"""
Bot Telegram - Free Number Giveaway untuk pelanggan ZuraStore
================================================================

PENTING - BACA INI DULU:
Ada 2 bagian di bawah yang ditandai "TEBAKAN / PERLU DICEK" karena saya
(asisten yang nulis script ini) belum punya capture request ASLI untuk:
  1. Proses LOGIN (POST email + password)
  2. Bentuk response dari /dashboardz/getnum/ saat berhasil dapat nomor

Bot ini akan TETAP JALAN dan akan kasih pesan error yang jelas + menyimpan
file debug (last_response.html) kalau tebakan di atas ternyata salah,
supaya kamu tinggal kirim isi file itu untuk saya perbaiki presisinya.

Setup:
  1. pip install -r requirements.txt
  2. Isi file .env (token bot, email, password, dll)
  3. python bot.py
"""

import os
import re
import json
import logging
from datetime import datetime

import requests
from dotenv import load_dotenv
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

load_dotenv()

# ---------------------------------------------------------------------------
# Konfigurasi (semua dari .env, JANGAN hardcode kredensial di sini)
# ---------------------------------------------------------------------------
BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
ZURA_EMAIL = os.getenv("ZURA_EMAIL")
ZURA_PASSWORD = os.getenv("ZURA_PASSWORD")
BASE_URL = os.getenv("BASE_URL", "https://x.zurastore.my.id")
LOGIN_URL = os.getenv("LOGIN_URL", f"{BASE_URL}/login")
GETNUM_URL = os.getenv("GETNUM_URL", f"{BASE_URL}/dashboardz/getnum/")
ADMIN_CHAT_ID = os.getenv("ADMIN_CHAT_ID", "")  # opsional, ID telegram kamu
COOLDOWN_HOURS = float(os.getenv("COOLDOWN_HOURS", "24"))  # 0 = tanpa batas

USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36"
)

COOLDOWN_FILE = "cooldowns.json"
DEBUG_RESPONSE_FILE = "last_response.html"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("zura-bot")


# ---------------------------------------------------------------------------
# Cooldown sederhana per user Telegram (disimpan di file JSON lokal)
# Tujuannya: cegah 1 orang spam klaim nomor berkali-kali tiap menit.
# Set COOLDOWN_HOURS=0 di .env kalau memang mau benar-benar tanpa batas.
# ---------------------------------------------------------------------------
def _load_cooldowns() -> dict:
    if os.path.exists(COOLDOWN_FILE):
        try:
            with open(COOLDOWN_FILE, "r") as f:
                return json.load(f)
        except json.JSONDecodeError:
            return {}
    return {}


def _save_cooldowns(data: dict) -> None:
    with open(COOLDOWN_FILE, "w") as f:
        json.dump(data, f)


def check_and_set_cooldown(user_id: str):
    """Return None kalau boleh klaim, atau sisa jam (float) kalau masih cooldown."""
    if COOLDOWN_HOURS <= 0:
        return None

    data = _load_cooldowns()
    now = datetime.utcnow().timestamp()
    last = data.get(user_id)

    if last is not None:
        elapsed_hours = (now - last) / 3600
        if elapsed_hours < COOLDOWN_HOURS:
            return COOLDOWN_HOURS - elapsed_hours

    data[user_id] = now
    _save_cooldowns(data)
    return None


# ---------------------------------------------------------------------------
# Client untuk komunikasi ke website ZuraStore
# ---------------------------------------------------------------------------
class ZuraClient:
    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT})
        self.logged_in = False

    def login(self) -> bool:
        """
        >>> TEBAKAN / PERLU DICEK <<<
        Field 'email' & 'password' di payload ini adalah asumsi umum.
        Kirim curl asli request login (lihat instruksi di README.md) supaya
        ini bisa dipastikan/diperbaiki.
        """
        if not ZURA_EMAIL or not ZURA_PASSWORD:
            log.error("ZURA_EMAIL / ZURA_PASSWORD belum diisi di .env")
            return False

        payload = {
            "email": ZURA_EMAIL,
            "password": ZURA_PASSWORD,
        }

        try:
            resp = self.session.post(
                LOGIN_URL, data=payload, allow_redirects=True, timeout=15
            )
        except requests.RequestException as e:
            log.error(f"Gagal menghubungi LOGIN_URL: {e}")
            return False

        # Heuristik deteksi sukses login: redirect ke area dashboard,
        # atau ada link/tombol "logout" di halaman hasil.
        success = ("dashboardz" in resp.url) or ("logout" in resp.text.lower())

        if success:
            self.logged_in = True
            log.info("Login ke website berhasil.")
            return True

        log.warning(
            "Login GAGAL atau format response tidak dikenali. "
            "Cek LOGIN_URL dan nama field di .env, atau kirim curl login "
            "yang asli ke developer untuk diperbaiki."
        )
        with open(DEBUG_RESPONSE_FILE, "w", encoding="utf-8") as f:
            f.write(resp.text)
        self.logged_in = False
        return False

    def ensure_login(self) -> bool:
        if not self.logged_in:
            return self.login()
        return True

    def get_free_number(self):
        """
        Ambil nomor dari /dashboardz/getnum/.
        >>> TEBAKAN / PERLU DICEK <<<
        Karena saya belum tahu bentuk asli response saat sukses (HTML
        seperti apa, atau perlu lewat endpoint ?ajax=sync_data dulu),
        parsing di bawah ini pakai regex umum untuk nomor HP Indonesia.
        Kalau tidak ketemu, raw HTML-nya disimpan ke last_response.html
        biar bisa dicek & diperbaiki.

        Return: (nomor_str_atau_None, pesan_error_atau_None)
        """
        if not self.ensure_login():
            return None, "Gagal login ke website. Cek kredensial di .env"

        try:
            resp = self.session.get(GETNUM_URL, timeout=15)
        except requests.RequestException as e:
            return None, f"Gagal menghubungi website: {e}"

        # Kalau sesi ternyata sudah expired, coba login ulang sekali
        if "login" in resp.url.lower() or resp.status_code in (401, 403):
            self.logged_in = False
            if not self.login():
                return None, "Sesi habis dan gagal login ulang."
            try:
                resp = self.session.get(GETNUM_URL, timeout=15)
            except requests.RequestException as e:
                return None, f"Gagal menghubungi website: {e}"

        if resp.status_code != 200:
            return None, f"Website membalas status HTTP {resp.status_code}"

        # Coba cari pola nomor HP Indonesia: 08xxxx, +628xxxx, 628xxxx
        match = re.search(r"(\+?62|0)8[0-9]{8,11}", resp.text)
        if match:
            return match.group(0), None

        # Simpan response mentah untuk debugging kalau parsing gagal
        with open(DEBUG_RESPONSE_FILE, "w", encoding="utf-8") as f:
            f.write(resp.text)

        return (
            None,
            "Nomor tidak ditemukan di halaman. Kemungkinan stok habis, "
            "atau format response berbeda dari yang diharapkan "
            f"(cek file {DEBUG_RESPONSE_FILE} untuk detail).",
        )


zura_client = ZuraClient()


# ---------------------------------------------------------------------------
# Handler Telegram
# ---------------------------------------------------------------------------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Halo! 👋\n\n"
        "Selamat datang di bot *Free Number* ZuraStore.\n"
        "Ketik /freenumber untuk klaim nomor gratis.\n",
        parse_mode="Markdown",
    )


async def freenumber(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = str(update.effective_user.id)

    remaining = check_and_set_cooldown(user_id)
    if remaining is not None:
        hours = int(remaining)
        minutes = int((remaining - hours) * 60)
        await update.message.reply_text(
            f"⏳ Kamu sudah klaim nomor gratis baru-baru ini.\n"
            f"Coba lagi dalam ±{hours} jam {minutes} menit."
        )
        return

    msg = await update.message.reply_text("🔄 Sedang mengambil nomor, tunggu sebentar...")

    number, error = zura_client.get_free_number()

    if error:
        await msg.edit_text(f"❌ Gagal mengambil nomor:\n{error}")
        log.error(f"getnum error untuk user {user_id}: {error}")
        return

    await msg.edit_text(
        f"✅ Nomor gratis kamu:\n`{number}`\n\nGunakan secepatnya sebelum expired.",
        parse_mode="Markdown",
    )
    log.info(f"User {user_id} berhasil klaim nomor {number}")


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Cek status koneksi ke website - khusus admin kalau ADMIN_CHAT_ID diisi."""
    if ADMIN_CHAT_ID and str(update.effective_user.id) != str(ADMIN_CHAT_ID):
        return
    state = "Login aktif ✅" if zura_client.logged_in else "Belum/Gagal login ❌"
    await update.message.reply_text(f"Status koneksi website: {state}")


def main():
    if not BOT_TOKEN:
        raise SystemExit("TELEGRAM_BOT_TOKEN belum di-set di .env")

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("freenumber", freenumber))
    app.add_handler(CommandHandler("status", status))

    log.info("Bot berjalan... tekan Ctrl+C untuk berhenti.")
    app.run_polling()


if __name__ == "__main__":
    main()
