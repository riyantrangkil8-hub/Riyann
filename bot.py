"""
Bot Telegram - Free Number Giveaway untuk pelanggan ZuraStore
================================================================
Jalankan: python bot.py
Secrets diperlukan: TELEGRAM_BOT_TOKEN, ZURA_EMAIL, ZURA_PASSWORD
"""

import os
import re
import json
import logging
from datetime import datetime

import requests
from bs4 import BeautifulSoup
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

# ---------------------------------------------------------------------------
# Konfigurasi (dari environment variables / Replit Secrets)
# ---------------------------------------------------------------------------
BOT_TOKEN    = os.environ.get("TELEGRAM_BOT_TOKEN", "")
ZURA_EMAIL   = os.environ.get("ZURA_EMAIL", "")
ZURA_PASSWORD = os.environ.get("ZURA_PASSWORD", "")
BASE_URL     = os.environ.get("BASE_URL", "https://x.zurastore.my.id")
LOGIN_URL    = os.environ.get("LOGIN_URL", f"{BASE_URL}/login")
GETNUM_URL   = os.environ.get("GETNUM_URL", f"{BASE_URL}/dashboardz/getnum/")
ADMIN_CHAT_ID = os.environ.get("ADMIN_CHAT_ID", "")
COOLDOWN_HOURS = float(os.environ.get("COOLDOWN_HOURS", "24"))

USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36"
)

COOLDOWN_FILE       = "cooldowns.json"
DEBUG_RESPONSE_FILE = "last_response.html"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("zura-bot")


# ---------------------------------------------------------------------------
# Cooldown per user Telegram (disimpan di file JSON lokal)
# ---------------------------------------------------------------------------
def _load_cooldowns() -> dict:
    if os.path.exists(COOLDOWN_FILE):
        try:
            with open(COOLDOWN_FILE, "r") as f:
                return json.load(f)
        except (json.JSONDecodeError, IOError):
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
    now  = datetime.utcnow().timestamp()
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
        self.session.headers.update({
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "id-ID,id;q=0.9,en;q=0.8",
        })
        self.logged_in = False

    def _get_csrf_token(self, url: str) -> str | None:
        """Ambil CSRF token dari halaman login (jika ada)."""
        try:
            resp = self.session.get(url, timeout=15)
            soup = BeautifulSoup(resp.text, "html.parser")
            # Coba berbagai nama field CSRF yang umum dipakai
            for name in ("csrfmiddlewaretoken", "_token", "csrf_token", "_csrf"):
                tag = soup.find("input", {"name": name})
                if tag and tag.get("value"):
                    return tag["value"]
        except Exception:
            pass
        return None

    def login(self) -> bool:
        """Login ke ZuraStore dan simpan session cookie."""
        if not ZURA_EMAIL or not ZURA_PASSWORD:
            log.error("ZURA_EMAIL / ZURA_PASSWORD belum diisi di Secrets")
            return False

        # Coba dapatkan CSRF token terlebih dulu
        csrf = self._get_csrf_token(LOGIN_URL)

        payload: dict = {
            "email":    ZURA_EMAIL,
            "password": ZURA_PASSWORD,
        }
        if csrf:
            payload["_token"] = csrf
            log.info("CSRF token ditemukan, disertakan di login payload.")

        try:
            resp = self.session.post(
                LOGIN_URL,
                data=payload,
                allow_redirects=True,
                timeout=15,
            )
        except requests.RequestException as e:
            log.error(f"Gagal menghubungi LOGIN_URL: {e}")
            return False

        # Deteksi login sukses: URL berubah ke dashboard, atau ada tanda logout
        success = (
            "dashboardz" in resp.url
            or "dashboard" in resp.url
            or "logout" in resp.text.lower()
            or "log out" in resp.text.lower()
            or "sign out" in resp.text.lower()
        )

        if success:
            self.logged_in = True
            log.info(f"Login berhasil. URL sekarang: {resp.url}")
            return True

        log.warning(
            f"Login GAGAL. URL sekarang: {resp.url} | "
            "Respons disimpan ke last_response.html untuk debug."
        )
        with open(DEBUG_RESPONSE_FILE, "w", encoding="utf-8") as f:
            f.write(f"<!-- URL: {resp.url} -->\n{resp.text}")
        self.logged_in = False
        return False

    def ensure_login(self) -> bool:
        if not self.logged_in:
            return self.login()
        return True

    def _parse_number(self, html: str) -> str | None:
        """
        Coba beberapa strategi parsing untuk mendapatkan nomor dari halaman.
        1. Regex nomor HP internasional (non-Indonesia terlebih dulu karena dari
           screenshot terlihat nomor seperti 224653751987 / 23672920975)
        2. Regex nomor HP Indonesia (08xx / +628xx)
        3. Ambil teks nomor dari elemen HTML yang umum (td, span, p, dll)
        """
        # Strategi 1: Nomor internasional panjang (10-15 digit, dimulai angka)
        match = re.search(r"\b([0-9]{10,15})\b", html)
        if match:
            return match.group(1)

        # Strategi 2: Nomor Indonesia
        match = re.search(r"(\+?62|0)8[0-9]{8,11}", html)
        if match:
            return match.group(0)

        # Strategi 3: Parsing HTML untuk elemen tabel / badge
        try:
            soup = BeautifulSoup(html, "html.parser")
            for tag in soup.find_all(["td", "span", "p", "div", "h2", "h3"]):
                text = tag.get_text(strip=True)
                m = re.search(r"\b([0-9]{10,15})\b", text)
                if m:
                    return m.group(1)
        except Exception:
            pass

        return None

    def get_free_number(self):
        """
        Ambil nomor dari /dashboardz/getnum/.
        Return: (nomor_str | None, pesan_error | None)
        """
        if not self.ensure_login():
            return None, "Gagal login ke website. Periksa email/password di Secrets."

        try:
            resp = self.session.get(GETNUM_URL, timeout=20)
        except requests.RequestException as e:
            return None, f"Gagal menghubungi website: {e}"

        # Sesi habis → login ulang sekali
        if "login" in resp.url.lower() or resp.status_code in (401, 403):
            log.info("Sesi habis, mencoba login ulang...")
            self.logged_in = False
            if not self.login():
                return None, "Sesi habis dan gagal login ulang."
            try:
                resp = self.session.get(GETNUM_URL, timeout=20)
            except requests.RequestException as e:
                return None, f"Gagal menghubungi website setelah login ulang: {e}"

        if resp.status_code != 200:
            return None, f"Website membalas status HTTP {resp.status_code}"

        number = self._parse_number(resp.text)
        if number:
            return number, None

        # Simpan HTML mentah untuk debugging
        with open(DEBUG_RESPONSE_FILE, "w", encoding="utf-8") as f:
            f.write(f"<!-- URL: {resp.url} -->\n{resp.text}")

        return (
            None,
            "Nomor tidak ditemukan di halaman. Kemungkinan stok habis, "
            f"atau format berbeda. Debug info tersimpan di {DEBUG_RESPONSE_FILE}.",
        )

    def get_number_history(self) -> list[dict]:
        """
        Ambil riwayat nomor dari halaman dashboard (bukan getnum).
        Cocok untuk menampilkan nomor SUCCESS terakhir.
        """
        if not self.ensure_login():
            return []

        dashboard_url = f"{BASE_URL}/dashboardz/"
        try:
            resp = self.session.get(dashboard_url, timeout=15)
        except requests.RequestException:
            return []

        if resp.status_code != 200:
            return []

        results = []
        try:
            soup = BeautifulSoup(resp.text, "html.parser")
            # Cari baris tabel yang berisi nomor dan status
            rows = soup.find_all("tr")
            for row in rows:
                cells = row.find_all(["td", "th"])
                if len(cells) >= 2:
                    number_text = cells[0].get_text(strip=True)
                    if re.match(r"^[0-9]{10,15}$", number_text):
                        status_text = row.get_text(strip=True)
                        is_success  = "success" in status_text.lower()
                        results.append({
                            "number": number_text,
                            "success": is_success,
                        })
        except Exception:
            pass

        return results


zura_client = ZuraClient()


# ---------------------------------------------------------------------------
# Handler Telegram
# ---------------------------------------------------------------------------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Halo! 👋\n\n"
        "Selamat datang di bot *Free Number* ZuraStore.\n\n"
        "Perintah yang tersedia:\n"
        "• /freenumber — klaim nomor gratis\n"
        "• /history — lihat riwayat nomor hari ini\n"
        "• /status — cek status koneksi (admin)\n",
        parse_mode="Markdown",
    )


async def freenumber(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id  = str(update.effective_user.id)
    username = update.effective_user.first_name or "User"

    remaining = check_and_set_cooldown(user_id)
    if remaining is not None:
        hours   = int(remaining)
        minutes = int((remaining - hours) * 60)
        await update.message.reply_text(
            f"⏳ *{username}*, kamu sudah klaim nomor gratis baru-baru ini.\n"
            f"Coba lagi dalam ±*{hours} jam {minutes} menit*.",
            parse_mode="Markdown",
        )
        return

    msg = await update.message.reply_text("🔄 Sedang mengambil nomor, tunggu sebentar...")

    number, error = zura_client.get_free_number()

    if error:
        await msg.edit_text(
            f"❌ *Gagal mengambil nomor:*\n{error}",
            parse_mode="Markdown",
        )
        log.error(f"getnum error untuk user {user_id}: {error}")
        return

    await msg.edit_text(
        f"✅ *Nomor gratis kamu:*\n`{number}`\n\n"
        f"Gunakan secepatnya sebelum expired!",
        parse_mode="Markdown",
    )
    log.info(f"User {user_id} ({username}) berhasil klaim nomor {number}")


async def history(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Tampilkan riwayat nomor SUCCESS dari dashboard."""
    msg = await update.message.reply_text("🔄 Mengambil riwayat nomor...")

    records = zura_client.get_number_history()
    if not records:
        await msg.edit_text(
            "📭 Tidak ada riwayat nomor yang bisa ditampilkan.\n"
            "Pastikan akun sudah login dan ada data di dashboard."
        )
        return

    success_nums = [r["number"] for r in records if r["success"]]
    all_nums     = [r["number"] for r in records]

    lines = ["📋 *Riwayat Nomor Hari Ini:*\n"]
    if success_nums:
        lines.append("✅ *SUCCESS:*")
        for n in success_nums[:5]:
            lines.append(f"  `{n}`")
    if all_nums:
        lines.append(f"\n📊 Total tercatat: {len(all_nums)} nomor")

    await msg.edit_text("\n".join(lines), parse_mode="Markdown")


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Cek status koneksi ke website — khusus admin kalau ADMIN_CHAT_ID diisi."""
    if ADMIN_CHAT_ID and str(update.effective_user.id) != str(ADMIN_CHAT_ID):
        await update.message.reply_text("⛔ Perintah ini hanya untuk admin.")
        return

    state = "Login aktif ✅" if zura_client.logged_in else "Belum/Gagal login ❌"
    await update.message.reply_text(
        f"🔌 *Status Koneksi ZuraStore:*\n{state}\n\n"
        f"BASE\\_URL: `{BASE_URL}`",
        parse_mode="Markdown",
    )


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    if not BOT_TOKEN:
        raise SystemExit("❌ TELEGRAM_BOT_TOKEN belum di-set di Replit Secrets")
    if not ZURA_EMAIL or not ZURA_PASSWORD:
        raise SystemExit("❌ ZURA_EMAIL / ZURA_PASSWORD belum di-set di Replit Secrets")

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start",       start))
    app.add_handler(CommandHandler("freenumber",  freenumber))
    app.add_handler(CommandHandler("history",     history))
    app.add_handler(CommandHandler("status",      status))

    log.info("✅ Bot ZuraStore berjalan... tekan Ctrl+C untuk berhenti.")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
