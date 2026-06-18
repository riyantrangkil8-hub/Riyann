"""
Bot Telegram ZuraStore — Semua fitur website ada di sini.
Perintah:
  /start        — sambutan
  /freenumber   — tampilkan prefix terbaru & cara pakai
  /getnumber <prefix> — ambil nomor dengan prefix tertentu (contoh: /getnumber 2246537)
  /history      — riwayat nomor hari ini + SMS/OTP
  /sms          — OTP/SMS terbaru (SUCCESS saja)
  /status       — status koneksi (admin)
"""

import os
import json
import logging
from datetime import datetime, timezone

import requests
from bs4 import BeautifulSoup
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

# ---------------------------------------------------------------------------
# Konfigurasi
# ---------------------------------------------------------------------------
BOT_TOKEN     = os.environ.get("TELEGRAM_BOT_TOKEN", "")
ZURA_EMAIL    = os.environ.get("ZURA_EMAIL", "")
ZURA_PASSWORD = os.environ.get("ZURA_PASSWORD", "")
BASE_URL      = os.environ.get("BASE_URL", "https://x.zurastore.my.id")
ADMIN_CHAT_ID = os.environ.get("ADMIN_CHAT_ID", "")

LOGIN_URL  = f"{BASE_URL}/"
GETNUM_URL = f"{BASE_URL}/dashboardz/getnum/"

USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36"
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("zura-bot")


# ---------------------------------------------------------------------------
# ZuraClient
# ---------------------------------------------------------------------------
class ZuraClient:
    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
            "Accept-Language": "id-ID,id;q=0.9,en;q=0.8",
        })
        self.logged_in = False

    # ------------------------------------------------------------------ login
    def login(self) -> bool:
        if not ZURA_EMAIL or not ZURA_PASSWORD:
            log.error("ZURA_EMAIL / ZURA_PASSWORD belum diisi di Secrets")
            return False

        # Ambil CSRF token (jika ada)
        csrf = None
        try:
            r0 = self.session.get(LOGIN_URL, timeout=15)
            soup = BeautifulSoup(r0.text, "html.parser")
            for name in ("csrfmiddlewaretoken", "_token", "csrf_token", "_csrf"):
                tag = soup.find("input", {"name": name})
                if tag and tag.get("value"):
                    csrf = tag["value"]
                    break
        except Exception:
            pass

        payload: dict = {"email": ZURA_EMAIL, "password": ZURA_PASSWORD}
        if csrf:
            payload["_token"] = csrf

        try:
            resp = self.session.post(LOGIN_URL, data=payload, allow_redirects=True, timeout=15)
        except requests.RequestException as e:
            log.error(f"Gagal login: {e}")
            return False

        success = (
            "dashboardz" in resp.url
            or "dashboard" in resp.url
            or "logout" in resp.text.lower()
        )
        if success:
            self.logged_in = True
            log.info(f"Login berhasil → {resp.url}")
            return True

        log.warning(f"Login GAGAL, URL: {resp.url}")
        self.logged_in = False
        return False

    def ensure_login(self) -> bool:
        if not self.logged_in:
            return self.login()
        return True

    def _relogin_if_needed(self, resp: requests.Response) -> bool:
        """True jika sesi habis dan berhasil login ulang."""
        if "login" in resp.url.lower() or resp.status_code in (401, 403):
            self.logged_in = False
            return self.login()
        return False

    # ----------------------------------------------------------- get_number
    def get_number(self, prefix: str) -> tuple[str | None, str | None]:
        """
        POST ke ?ajax=get_number dengan { range: prefix }.
        Format range: harus diakhiri minimal 3 X, contoh: 22465375XXX
        Return (full_number, None) atau (None, pesan_error).
        """
        if not self.ensure_login():
            return None, "Gagal login. Periksa email/password di Secrets."

        # Pastikan range diakhiri XXX (hapus X yang sudah ada, lalu tambah XXX)
        clean = prefix.rstrip("Xx")
        range_str = clean + "XXX"

        url = GETNUM_URL + "?ajax=get_number"
        headers = {
            "Content-Type": "application/json",
            "X-Requested-With": "XMLHttpRequest",
            "Referer": GETNUM_URL,
        }
        try:
            resp = self.session.post(
                url, json={"range": range_str}, headers=headers, timeout=20
            )
        except requests.RequestException as e:
            return None, f"Koneksi error: {e}"

        if self._relogin_if_needed(resp):
            try:
                resp = self.session.post(
                    url, json={"range": prefix}, headers=headers, timeout=20
                )
            except requests.RequestException as e:
                return None, f"Koneksi error setelah login ulang: {e}"

        try:
            data = resp.json()
        except Exception:
            return None, f"Response bukan JSON (status {resp.status_code}). Mungkin sesi habis."

        if data.get("status") == "success":
            number = data.get("data", {}).get("full_number") or data.get("data", {}).get("number")
            if number:
                return str(number), None
            return None, "Nomor tidak ada di response JSON."

        msg = data.get("message") or data.get("error") or "Gagal mendapatkan nomor."
        return None, msg

    # ----------------------------------------------------------- sync_data
    def sync_data(self) -> dict | None:
        """
        GET ?ajax=sync_data → { numbers: [...], sms: [...] }
        Setiap number: { full_number, number, status, country, operator, time, last_update }
        Setiap sms:    { number, time, otp, is_wa }
        """
        if not self.ensure_login():
            return None

        url = GETNUM_URL + "?ajax=sync_data"
        headers = {"X-Requested-With": "XMLHttpRequest", "Referer": GETNUM_URL}
        try:
            resp = self.session.get(url, headers=headers, timeout=20)
        except requests.RequestException:
            return None

        if self._relogin_if_needed(resp):
            try:
                resp = self.session.get(url, headers=headers, timeout=20)
            except requests.RequestException:
                return None

        try:
            return resp.json()
        except Exception:
            return None

    # ------------------------------------------- history (nomor + SMS hari ini)
    def get_today_history(self) -> list[dict]:
        """
        Ambil riwayat hari ini dari sync_data, gabungkan nomor + SMS/OTP.
        Return list of dict: { full_number, status, country, operator, time_ago, otp, is_wa }
        """
        data = self.sync_data()
        if not data:
            return []

        numbers = data.get("numbers") or []
        sms_list = data.get("sms") or []

        now = datetime.now(timezone.utc).timestamp()

        def time_ago(ts):
            if not ts:
                return "?"
            diff = int(now - ts)
            if diff < 60:
                return "Baru saja"
            elif diff < 3600:
                return f"{diff // 60} menit lalu"
            elif diff < 86400:
                return f"{diff // 3600} jam lalu"
            else:
                return f"{diff // 86400} hari lalu"

        # Filter hari ini
        start_of_today = datetime.now(timezone.utc).replace(
            hour=0, minute=0, second=0, microsecond=0
        ).timestamp()

        result = []
        used_sms: set[str] = set()

        for num in numbers:
            ts = num.get("last_update") or num.get("time") or 0
            if ts < start_of_today:
                continue

            full_num = str(num.get("full_number") or num.get("number") or "")
            status   = num.get("status", "pending")
            country  = num.get("country", "")
            operator = num.get("operator", "")

            # Cari SMS yang cocok
            matched_sms = []
            for sms in sms_list:
                sms_num = str(sms.get("number", ""))
                if sms_num == full_num or sms_num in full_num or full_num in sms_num:
                    key = f"{sms_num}_{sms.get('time')}_{sms.get('otp')}"
                    if key not in used_sms:
                        used_sms.add(key)
                        matched_sms.append(sms)

            if matched_sms:
                for sms in matched_sms:
                    result.append({
                        "full_number": full_num,
                        "status": "success",
                        "country": country,
                        "operator": operator,
                        "time_ago": time_ago(sms.get("time") or ts),
                        "otp": sms.get("otp", ""),
                        "is_wa": sms.get("is_wa", False),
                    })
            else:
                disp_status = "failed" if status == "success" else status
                result.append({
                    "full_number": full_num,
                    "status": disp_status,
                    "country": country,
                    "operator": operator,
                    "time_ago": time_ago(ts),
                    "otp": "",
                    "is_wa": False,
                })

        result.sort(key=lambda x: x["status"] == "success", reverse=True)
        return result

    # ----------------------------------------------- latest OTP / SMS only
    def get_latest_sms(self, limit: int = 10) -> list[dict]:
        """Ambil SMS/OTP terbaru dari sync_data."""
        data = self.sync_data()
        if not data:
            return []
        sms_list = data.get("sms") or []
        sms_list.sort(key=lambda x: x.get("time") or 0, reverse=True)
        return sms_list[:limit]

    # ----------------------------------------------- recent prefixes
    def get_recent_prefixes(self, n: int = 8) -> list[str]:
        """
        Ambil range dari nomor terbaru (untuk saran ke user).
        Pakai field 'range' dari API (sudah dalam format 22465375XXX).
        """
        data = self.sync_data()
        if not data:
            return []
        numbers = data.get("numbers") or []
        seen: set[str] = set()
        ranges: list[str] = []
        for num in sorted(numbers, key=lambda x: int(x.get("last_update") or x.get("time") or 0), reverse=True):
            r = str(num.get("range") or "")
            if r and r not in seen:
                seen.add(r)
                ranges.append(r)
            if len(ranges) >= n:
                break
        return ranges


zura_client = ZuraClient()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def is_admin(user_id: int) -> bool:
    if not ADMIN_CHAT_ID:
        return True  # kalau tidak diset, semua dianggap admin
    return str(user_id) == str(ADMIN_CHAT_ID)


STATUS_EMOJI = {"success": "✅", "failed": "❌", "pending": "⏳"}


# ---------------------------------------------------------------------------
# Handler /start
# ---------------------------------------------------------------------------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Halo! 👋 Selamat datang di *Bot ZuraStore*\n\n"
        "📋 *Perintah tersedia:*\n"
        "• `/freenumber` — lihat prefix aktif & cara ambil nomor\n"
        "• `/getnumber <prefix>` — ambil nomor (contoh: `/getnumber 2246537`)\n"
        "• `/history` — riwayat nomor + SMS/OTP hari ini\n"
        "• `/sms` — OTP terbaru yang masuk\n"
        "• `/status` — cek koneksi ke website\n",
        parse_mode="Markdown",
    )


# ---------------------------------------------------------------------------
# Handler /freenumber — tampilkan prefix aktif
# ---------------------------------------------------------------------------
async def freenumber(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = await update.message.reply_text("🔄 Mengambil prefix aktif...")

    prefixes = zura_client.get_recent_prefixes(8)

    if prefixes:
        prefix_list = "\n".join(f"  • `/getnumber {p}`" for p in prefixes)
        await msg.edit_text(
            "📡 *Range yang baru dipakai:*\n\n"
            f"{prefix_list}\n\n"
            "Ketik salah satu di atas, atau masukkan range sendiri:\n"
            "`/getnumber 22465375XXX`",
            parse_mode="Markdown",
        )
    else:
        await msg.edit_text(
            "Ketik `/getnumber <range>` untuk ambil nomor.\n"
            "Contoh: `/getnumber 22465375XXX`\n\n"
            "Range = awalan nomor diakhiri XXX.\n"
            "Cek `/history` untuk lihat range yang pernah dipakai.",
            parse_mode="Markdown",
        )


# ---------------------------------------------------------------------------
# Handler /getnumber <prefix>
# ---------------------------------------------------------------------------
async def getnumber(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id  = update.effective_user.id
    username = update.effective_user.first_name or "User"

    if not context.args:
        await update.message.reply_text(
            "⚠️ Masukkan prefix nomor.\n"
            "Contoh: `/getnumber 2246537`\n\n"
            "Gunakan `/freenumber` untuk melihat prefix yang tersedia.",
            parse_mode="Markdown",
        )
        return

    prefix = context.args[0].strip()
    msg    = await update.message.reply_text(f"🔄 Mencari nomor dengan prefix `{prefix}`...", parse_mode="Markdown")

    number, error = zura_client.get_number(prefix)

    if error:
        await msg.edit_text(f"❌ *Gagal:*\n{error}", parse_mode="Markdown")
        log.error(f"getnumber error user {user_id} prefix {prefix}: {error}")
        return

    await msg.edit_text(
        f"✅ *Nomor berhasil didapat!*\n\n"
        f"📱 `{number}`\n\n"
        f"Gunakan secepatnya sebelum expired.\n"
        f"Cek OTP dengan `/sms` setelah ada SMS masuk.",
        parse_mode="Markdown",
    )
    log.info(f"User {user_id} ({username}) dapat nomor {number} (prefix: {prefix})")


# ---------------------------------------------------------------------------
# Handler /history
# ---------------------------------------------------------------------------
async def history(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = await update.message.reply_text("🔄 Mengambil riwayat hari ini...")

    records = zura_client.get_today_history()

    if not records:
        await msg.edit_text(
            "📭 Belum ada aktivitas hari ini.\n"
            "Gunakan `/getnumber <prefix>` untuk ambil nomor pertama."
        )
        return

    success_r = [r for r in records if r["status"] == "success"]
    failed_r  = [r for r in records if r["status"] == "failed"]
    pending_r = [r for r in records if r["status"] == "pending"]

    lines = [f"📋 *Riwayat Hari Ini* ({len(records)} nomor)\n"]
    lines.append(f"✅ {len(success_r)} SUCCESS  ❌ {len(failed_r)} FAILED  ⏳ {len(pending_r)} PENDING\n")

    shown = 0
    for r in records[:15]:
        emoji = STATUS_EMOJI.get(r["status"], "❓")
        line  = f"{emoji} `{r['full_number']}`"
        if r["country"]:
            line += f" — {r['country']}"
        if r["otp"]:
            otp_clean = r["otp"].replace("`", "'")[:80]
            line += f"\n   💬 _{otp_clean}_"
        lines.append(line)
        shown += 1

    if len(records) > 15:
        lines.append(f"\n_... dan {len(records) - 15} nomor lainnya_")

    await msg.edit_text("\n".join(lines), parse_mode="Markdown")


# ---------------------------------------------------------------------------
# Handler /sms
# ---------------------------------------------------------------------------
async def sms(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = await update.message.reply_text("🔄 Mengambil SMS/OTP terbaru...")

    sms_list = zura_client.get_latest_sms(limit=10)

    if not sms_list:
        await msg.edit_text(
            "📭 Belum ada SMS/OTP yang masuk.\n"
            "Daftarkan nomor terlebih dahulu, lalu tunggu SMS masuk."
        )
        return

    lines = ["💬 *SMS / OTP Terbaru:*\n"]
    for s in sms_list:
        num  = s.get("number", "?")
        otp  = (s.get("otp") or "").strip().replace("`", "'")
        ts   = s.get("time", 0)
        wa   = " ⚠️ WA" if s.get("is_wa") else ""

        if ts:
            diff = int(datetime.now(timezone.utc).timestamp() - ts)
            if diff < 60:
                t_str = "Baru saja"
            elif diff < 3600:
                t_str = f"{diff // 60} mnt lalu"
            else:
                t_str = f"{diff // 3600} jam lalu"
        else:
            t_str = "?"

        lines.append(f"📱 `{num}`{wa} — _{t_str}_")
        if otp:
            lines.append(f"   `{otp[:120]}`")

    await msg.edit_text("\n".join(lines), parse_mode="Markdown")


# ---------------------------------------------------------------------------
# Handler /status
# ---------------------------------------------------------------------------
async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ Perintah ini hanya untuk admin.")
        return

    state = "Login aktif ✅" if zura_client.logged_in else "Belum/Gagal login ❌"
    data  = zura_client.sync_data()
    if data is not None:
        nums = len(data.get("numbers") or [])
        smss = len(data.get("sms") or [])
        detail = f"\n📊 Data: {nums} nomor, {smss} SMS"
    else:
        detail = "\n⚠️ Tidak bisa ambil data dari website."

    await update.message.reply_text(
        f"🔌 *Status ZuraStore:*\n{state}{detail}\n\n"
        f"🌐 `{BASE_URL}`",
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
    app.add_handler(CommandHandler("start",      start))
    app.add_handler(CommandHandler("freenumber", freenumber))
    app.add_handler(CommandHandler("getnumber",  getnumber))
    app.add_handler(CommandHandler("history",    history))
    app.add_handler(CommandHandler("sms",        sms))
    app.add_handler(CommandHandler("status",     status))

    log.info("✅ Bot ZuraStore berjalan...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
