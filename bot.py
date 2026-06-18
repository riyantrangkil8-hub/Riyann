"""
Bot Telegram ZuraStore — Versi Tombol
Semua navigasi pakai inline keyboard, admin punya panel khusus.
"""

import os
import re
import json
import logging
from datetime import datetime, timezone

import requests
from bs4 import BeautifulSoup
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler,
    ConversationHandler, MessageHandler, ContextTypes, filters
)

# ---------------------------------------------------------------------------
# Konfigurasi
# ---------------------------------------------------------------------------
BOT_TOKEN        = os.environ.get("TELEGRAM_BOT_TOKEN", "")
ZURA_EMAIL       = os.environ.get("ZURA_EMAIL", "")
ZURA_PASSWORD    = os.environ.get("ZURA_PASSWORD", "")
BASE_URL         = os.environ.get("BASE_URL", "https://x.zurastore.my.id")
ADMIN_CHAT_ID    = os.environ.get("ADMIN_CHAT_ID", "")
PRICE_PER_NUMBER = float(os.environ.get("PRICE_PER_NUMBER", "0"))  # harga per nomor (Rp/USD)
CURRENCY         = os.environ.get("CURRENCY", "Rp")

LOGIN_URL  = f"{BASE_URL}/"
GETNUM_URL = f"{BASE_URL}/dashboardz/getnum/"
PAY_URL    = f"{BASE_URL}/dashboardz/payment/"

USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36"
)

USERS_FILE = "users.json"

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("zura-bot")

# ConversationHandler state
WAITING_RANGE = 1


# ---------------------------------------------------------------------------
# User tracking (lokal JSON)
# ---------------------------------------------------------------------------
def load_users() -> dict:
    if os.path.exists(USERS_FILE):
        try:
            with open(USERS_FILE) as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def save_users(data: dict):
    with open(USERS_FILE, "w") as f:
        json.dump(data, f, indent=2)


def track_user(user) -> dict:
    """Simpan/update data user, return data user."""
    data = load_users()
    uid  = str(user.id)
    now  = datetime.now(timezone.utc).timestamp()
    if uid not in data:
        data[uid] = {
            "name": user.full_name,
            "username": user.username or "",
            "first_seen": now,
            "last_active": now,
            "numbers_claimed": 0,
            "numbers_success": 0,
        }
    else:
        data[uid]["last_active"] = now
        data[uid]["name"] = user.full_name
    save_users(data)
    return data[uid]


def record_number_claimed(user_id: str, success: bool):
    data = load_users()
    if user_id in data:
        data[user_id]["numbers_claimed"] += 1
        if success:
            data[user_id]["numbers_success"] += 1
        save_users(data)


# ---------------------------------------------------------------------------
# ZuraClient
# ---------------------------------------------------------------------------
class ZuraClient:
    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
        })
        self.logged_in = False

    def login(self) -> bool:
        if not ZURA_EMAIL or not ZURA_PASSWORD:
            return False
        csrf = None
        try:
            r0   = self.session.get(LOGIN_URL, timeout=15)
            soup = BeautifulSoup(r0.text, "html.parser")
            for name in ("csrfmiddlewaretoken", "_token", "csrf_token", "_csrf"):
                tag = soup.find("input", {"name": name})
                if tag and tag.get("value"):
                    csrf = tag["value"]
                    break
        except Exception:
            pass
        payload = {"email": ZURA_EMAIL, "password": ZURA_PASSWORD}
        if csrf:
            payload["_token"] = csrf
        try:
            r = self.session.post(LOGIN_URL, data=payload, allow_redirects=True, timeout=15)
        except requests.RequestException as e:
            log.error(f"Login error: {e}")
            return False
        ok = "dashboardz" in r.url or "logout" in r.text.lower()
        self.logged_in = ok
        if ok:
            log.info("Login berhasil")
        else:
            log.warning(f"Login gagal, url={r.url}")
        return ok

    def ensure_login(self) -> bool:
        return self.logged_in or self.login()

    def _relogin_if_needed(self, resp: requests.Response) -> bool:
        if "login" in resp.url.lower() or resp.status_code in (401, 403):
            self.logged_in = False
            return self.login()
        return False

    # ─────────────────────────────── get_number
    def get_number(self, prefix: str) -> tuple[str | None, str | None]:
        if not self.ensure_login():
            return None, "Gagal login ke website."
        clean     = prefix.rstrip("Xx")
        range_str = clean + "XXX"
        url     = GETNUM_URL + "?ajax=get_number"
        headers = {
            "Content-Type": "application/json",
            "X-Requested-With": "XMLHttpRequest",
            "Referer": GETNUM_URL,
        }
        try:
            r = self.session.post(url, json={"range": range_str}, headers=headers, timeout=20)
        except requests.RequestException as e:
            return None, f"Koneksi error: {e}"
        if self._relogin_if_needed(r):
            try:
                r = self.session.post(url, json={"range": range_str}, headers=headers, timeout=20)
            except requests.RequestException as e:
                return None, f"Error setelah login ulang: {e}"
        try:
            d = r.json()
        except Exception:
            return None, f"Response bukan JSON (HTTP {r.status_code})."
        if d.get("status") == "success":
            num = d.get("data", {}).get("full_number") or d.get("data", {}).get("number")
            return (str(num), None) if num else (None, "Nomor tidak ada di response.")
        return None, d.get("message") or d.get("error") or "Gagal mendapat nomor."

    # ─────────────────────────────── sync_data
    def sync_data(self) -> dict | None:
        if not self.ensure_login():
            return None
        url     = GETNUM_URL + "?ajax=sync_data"
        headers = {"X-Requested-With": "XMLHttpRequest", "Referer": GETNUM_URL}
        try:
            r = self.session.get(url, headers=headers, timeout=20)
        except requests.RequestException:
            return None
        if self._relogin_if_needed(r):
            try:
                r = self.session.get(url, headers=headers, timeout=20)
            except requests.RequestException:
                return None
        try:
            return r.json()
        except Exception:
            return None

    # ─────────────────────────────── balance (scrape)
    def get_balance(self) -> dict:
        """Return { ready: str, locked: str } dari halaman payment."""
        if not self.ensure_login():
            return {}
        try:
            r    = self.session.get(PAY_URL, timeout=15)
            soup = BeautifulSoup(r.text, "html.parser")
            texts = [t.strip() for t in soup.find_all(string=True) if t.strip()]
            ready, locked = "", ""
            for i, t in enumerate(texts):
                if "Saldo Ready" in t:
                    # nilai ada di teks berikutnya
                    for j in range(i+1, min(i+5, len(texts))):
                        if re.match(r"^\$[\d.]+$", texts[j]):
                            ready = texts[j]
                            break
                if "Saldo Locked" in t:
                    for j in range(i+1, min(i+5, len(texts))):
                        if re.match(r"^\$[\d.]+$", texts[j]):
                            locked = texts[j]
                            break
            return {"ready": ready, "locked": locked}
        except Exception:
            return {}

    # ─────────────────────────────── today history
    def get_today_history(self) -> list[dict]:
        data = self.sync_data()
        if not data:
            return []
        numbers  = data.get("numbers") or []
        sms_list = data.get("sms") or []
        now_ts   = datetime.now(timezone.utc).timestamp()
        today_start = datetime.now(timezone.utc).replace(
            hour=0, minute=0, second=0, microsecond=0
        ).timestamp()

        def time_ago(ts):
            if not ts:
                return "?"
            d = int(now_ts - float(ts))
            if d < 60:   return "Baru saja"
            if d < 3600: return f"{d//60} mnt lalu"
            if d < 86400: return f"{d//3600} jam lalu"
            return f"{d//86400} hari lalu"

        result, used_sms = [], set()
        for num in numbers:
            ts      = float(num.get("last_update") or num.get("time") or 0)
            if ts < today_start:
                continue
            full    = str(num.get("full_number") or num.get("number") or "")
            status  = num.get("status", "pending")
            matched = []
            for sms in sms_list:
                sn  = str(sms.get("number", ""))
                key = f"{sn}_{sms.get('time')}_{sms.get('otp')}"
                if (sn == full or sn in full or full in sn) and key not in used_sms:
                    used_sms.add(key)
                    matched.append(sms)
            if matched:
                for sms in matched:
                    result.append({
                        "full_number": full,
                        "status": "success",
                        "country": num.get("country", ""),
                        "operator": num.get("operator", ""),
                        "time_ago": time_ago(sms.get("time") or ts),
                        "otp": sms.get("otp", ""),
                        "is_wa": sms.get("is_wa", False),
                    })
            else:
                disp = "failed" if status == "success" else status
                result.append({
                    "full_number": full,
                    "status": disp,
                    "country": num.get("country", ""),
                    "operator": num.get("operator", ""),
                    "time_ago": time_ago(ts),
                    "otp": "",
                    "is_wa": False,
                })
        result.sort(key=lambda x: x["status"] == "success", reverse=True)
        return result

    # ─────────────────────────────── latest SMS
    def get_latest_sms(self, limit=10) -> list[dict]:
        data = self.sync_data()
        if not data:
            return []
        sms = data.get("sms") or []
        sms.sort(key=lambda x: float(x.get("time") or 0), reverse=True)
        return sms[:limit]

    # ─────────────────────────────── recent ranges
    def get_recent_ranges(self, n=8) -> list[str]:
        data = self.sync_data()
        if not data:
            return []
        nums  = data.get("numbers") or []
        seen, out = set(), []
        for num in sorted(nums, key=lambda x: float(x.get("last_update") or x.get("time") or 0), reverse=True):
            r = str(num.get("range") or "")
            if r and r not in seen:
                seen.add(r)
                out.append(r)
            if len(out) >= n:
                break
        return out


zura = ZuraClient()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def is_admin(uid: int | str) -> bool:
    if not ADMIN_CHAT_ID:
        return False
    return str(uid) == str(ADMIN_CHAT_ID)


def fmt_time_ago(ts):
    if not ts:
        return "?"
    d = int(datetime.now(timezone.utc).timestamp() - float(ts))
    if d < 60:    return "Baru saja"
    if d < 3600:  return f"{d//60} mnt lalu"
    if d < 86400: return f"{d//3600} jam lalu"
    return f"{d//86400} hari lalu"


STATUS_EMOJI = {"success": "✅", "failed": "❌", "pending": "⏳"}


# ---------------------------------------------------------------------------
# Keyboard builders
# ---------------------------------------------------------------------------
def main_menu_keyboard(uid: int) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton("📱 Get Number",  callback_data="menu_getnumber"),
            InlineKeyboardButton("📋 Riwayat",     callback_data="menu_history"),
        ],
        [
            InlineKeyboardButton("💬 SMS / OTP",   callback_data="menu_sms"),
            InlineKeyboardButton("👤 Profil Saya", callback_data="menu_profile"),
        ],
    ]
    if is_admin(uid):
        rows.append([InlineKeyboardButton("🔧 Admin Panel", callback_data="menu_admin")])
    return InlineKeyboardMarkup(rows)


def back_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Menu Utama", callback_data="menu_main")]])


def admin_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("💰 Saldo & Revenue",  callback_data="admin_balance"),
            InlineKeyboardButton("📊 Statistik Hari Ini", callback_data="admin_today"),
        ],
        [
            InlineKeyboardButton("👥 Daftar User",     callback_data="admin_users"),
            InlineKeyboardButton("📢 Broadcast",       callback_data="admin_broadcast"),
        ],
        [InlineKeyboardButton("🔙 Menu Utama", callback_data="menu_main")],
    ])


def cancel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("❌ Batal", callback_data="menu_main")]])


# ---------------------------------------------------------------------------
# /start
# ---------------------------------------------------------------------------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    track_user(user)
    txt = (
        f"Halo, *{user.first_name}!* 👋\n\n"
        "Selamat datang di *Bot ZuraStore* 🔥\n"
        "Pilih menu di bawah:"
    )
    kb = main_menu_keyboard(user.id)
    if update.message:
        await update.message.reply_text(txt, parse_mode="Markdown", reply_markup=kb)
    else:
        await update.callback_query.edit_message_text(txt, parse_mode="Markdown", reply_markup=kb)


# ---------------------------------------------------------------------------
# Callback router
# ---------------------------------------------------------------------------
async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q    = update.callback_query
    data = q.data
    uid  = q.from_user.id
    await q.answer()

    # ── Main menu
    if data == "menu_main":
        await start(update, context)

    # ── Get Number → mulai conversation
    elif data == "menu_getnumber":
        ranges = zura.get_recent_ranges(8)
        if ranges:
            hint = "\n".join(f"  `{r}`" for r in ranges)
            txt  = (
                "📡 *Range yang baru dipakai:*\n\n"
                f"{hint}\n\n"
                "Ketik range nomor yang ingin kamu pakai:\n"
                "_(Contoh: `22465375XXX`)_"
            )
        else:
            txt = (
                "📱 *Get Number*\n\n"
                "Ketik range nomor yang ingin kamu pakai:\n"
                "_(Contoh: `22465375XXX`)_"
            )
        await q.edit_message_text(txt, parse_mode="Markdown", reply_markup=cancel_keyboard())
        return WAITING_RANGE

    # ── History
    elif data == "menu_history":
        await q.edit_message_text("🔄 Mengambil riwayat hari ini...")
        records = zura.get_today_history()
        if not records:
            await q.edit_message_text(
                "📭 Belum ada aktivitas hari ini.",
                reply_markup=back_keyboard()
            )
            return

        s_r = [r for r in records if r["status"] == "success"]
        f_r = [r for r in records if r["status"] == "failed"]
        p_r = [r for r in records if r["status"] == "pending"]

        lines = [f"📋 *Riwayat Hari Ini* — {len(records)} nomor\n",
                 f"✅ {len(s_r)} Sukses  ❌ {len(f_r)} Gagal  ⏳ {len(p_r)} Pending\n"]

        for r in records[:12]:
            em   = STATUS_EMOJI.get(r["status"], "❓")
            line = f"{em} `{r['full_number']}`"
            if r["country"]:
                line += f" — {r['country']}"
            if r["otp"]:
                otp_clean = r["otp"].replace("`", "'")[:80]
                line += f"\n   💬 _{otp_clean}_"
            lines.append(line)

        if len(records) > 12:
            lines.append(f"\n_...dan {len(records)-12} lainnya_")

        await q.edit_message_text("\n".join(lines), parse_mode="Markdown", reply_markup=back_keyboard())

    # ── SMS / OTP
    elif data == "menu_sms":
        await q.edit_message_text("🔄 Mengambil SMS/OTP terbaru...")
        sms_list = zura.get_latest_sms(10)
        if not sms_list:
            await q.edit_message_text(
                "📭 Belum ada SMS/OTP yang masuk.",
                reply_markup=back_keyboard()
            )
            return
        lines = ["💬 *SMS / OTP Terbaru:*\n"]
        for s in sms_list:
            num = s.get("number", "?")
            otp = (s.get("otp") or "").strip().replace("`", "'")
            wa  = " ⚠️ WA" if s.get("is_wa") else ""
            lines.append(f"📱 `{num}`{wa} — _{fmt_time_ago(s.get('time'))}_")
            if otp:
                lines.append(f"   `{otp[:120]}`")
        await q.edit_message_text("\n".join(lines), parse_mode="Markdown", reply_markup=back_keyboard())

    # ── Profil user
    elif data == "menu_profile":
        track_user(q.from_user)
        users = load_users()
        u     = users.get(str(uid), {})
        n_claimed = u.get("numbers_claimed", 0)
        n_success = u.get("numbers_success", 0)
        n_failed  = n_claimed - n_success
        rate = f"{(n_success/n_claimed*100):.1f}%" if n_claimed else "N/A"
        first = datetime.fromtimestamp(u.get("first_seen", 0), tz=timezone.utc).strftime("%d %b %Y") if u.get("first_seen") else "?"
        txt = (
            f"👤 *Profil Kamu*\n\n"
            f"Nama: {q.from_user.full_name}\n"
            f"ID: `{uid}`\n"
            f"Bergabung: {first}\n\n"
            f"📱 Nomor diklaim: *{n_claimed}*\n"
            f"✅ Berhasil: *{n_success}*\n"
            f"❌ Gagal: *{n_failed}*\n"
            f"📈 Success rate: *{rate}*"
        )
        await q.edit_message_text(txt, parse_mode="Markdown", reply_markup=back_keyboard())

    # ── Admin Panel
    elif data == "menu_admin":
        if not is_admin(uid):
            await q.answer("⛔ Akses ditolak.", show_alert=True)
            return
        await q.edit_message_text("🔧 *Admin Panel*\nPilih menu:", parse_mode="Markdown", reply_markup=admin_keyboard())

    # ── Admin: Saldo & Revenue
    elif data == "admin_balance":
        if not is_admin(uid):
            return
        await q.edit_message_text("🔄 Mengambil data saldo & revenue...")
        bal   = zura.get_balance()
        users = load_users()

        total_claimed = sum(u.get("numbers_claimed", 0) for u in users.values())
        total_success = sum(u.get("numbers_success", 0) for u in users.values())
        revenue       = PRICE_PER_NUMBER * total_success

        ready  = bal.get("ready", "N/A")
        locked = bal.get("locked", "N/A")

        lines = [
            "💰 *Saldo & Revenue*\n",
            "🏦 *Saldo ZuraStore:*",
            f"  Ready : `{ready}`",
            f"  Locked: `{locked}`\n",
            "📊 *Statistik Nomor:*",
            f"  Total klaim  : *{total_claimed}*",
            f"  Berhasil     : *{total_success}*",
            f"  Gagal        : *{total_claimed - total_success}*\n",
        ]
        if PRICE_PER_NUMBER > 0:
            lines += [
                "💵 *Revenue Bot:*",
                f"  Harga/nomor  : *{CURRENCY} {PRICE_PER_NUMBER:,.0f}*",
                f"  Total revenue: *{CURRENCY} {revenue:,.0f}*",
            ]
        else:
            lines.append("_(Set `PRICE_PER_NUMBER` di Secrets untuk track revenue)_")

        await q.edit_message_text("\n".join(lines), parse_mode="Markdown", reply_markup=admin_keyboard())

    # ── Admin: Statistik hari ini
    elif data == "admin_today":
        if not is_admin(uid):
            return
        await q.edit_message_text("🔄 Mengambil data hari ini...")
        records = zura.get_today_history()
        data2   = zura.sync_data() or {}
        sms_all = data2.get("sms") or []

        s_r = [r for r in records if r["status"] == "success"]
        f_r = [r for r in records if r["status"] == "failed"]
        p_r = [r for r in records if r["status"] == "pending"]

        rate = f"{len(s_r)/(len(records))*100:.1f}%" if records else "N/A"

        lines = [
            "📊 *Statistik Hari Ini*\n",
            f"📱 Total nomor : *{len(records)}*",
            f"✅ Berhasil    : *{len(s_r)}*",
            f"❌ Gagal       : *{len(f_r)}*",
            f"⏳ Pending     : *{len(p_r)}*",
            f"📈 Success rate: *{rate}*",
            f"💬 SMS masuk   : *{len(sms_all)}*",
        ]

        if s_r:
            lines.append("\n✅ *Nomor Sukses Hari Ini:*")
            for r in s_r[:5]:
                otp = r.get("otp", "")[:60].replace("`", "'")
                lines.append(f"  `{r['full_number']}` — {r.get('country','')}")
                if otp:
                    lines.append(f"    💬 _{otp}_")

        await q.edit_message_text("\n".join(lines), parse_mode="Markdown", reply_markup=admin_keyboard())

    # ── Admin: Daftar User
    elif data == "admin_users":
        if not is_admin(uid):
            return
        users = load_users()
        if not users:
            await q.edit_message_text("Belum ada user yang terdaftar.", reply_markup=admin_keyboard())
            return

        sorted_users = sorted(users.items(), key=lambda x: x[1].get("last_active", 0), reverse=True)
        lines = [f"👥 *Daftar User* ({len(users)} orang)\n"]

        for i, (user_id, u) in enumerate(sorted_users[:20], 1):
            name     = u.get("name", "?")
            claimed  = u.get("numbers_claimed", 0)
            success  = u.get("numbers_success", 0)
            last_act = fmt_time_ago(u.get("last_active"))
            lines.append(
                f"{i}. *{name}* (`{user_id}`)\n"
                f"   📱 {claimed} klaim | ✅ {success} sukses | 🕐 {last_act}"
            )

        if len(users) > 20:
            lines.append(f"\n_...dan {len(users)-20} user lainnya_")

        total_rev = PRICE_PER_NUMBER * sum(u.get("numbers_success", 0) for u in users.values())
        if PRICE_PER_NUMBER > 0:
            lines.append(f"\n💰 Total revenue: *{CURRENCY} {total_rev:,.0f}*")

        await q.edit_message_text("\n".join(lines), parse_mode="Markdown", reply_markup=admin_keyboard())

    # ── Admin: Broadcast
    elif data == "admin_broadcast":
        if not is_admin(uid):
            return
        users = load_users()
        await q.edit_message_text(
            f"📢 *Broadcast*\n\n"
            f"Ketik pesan yang ingin dikirim ke semua *{len(users)} user*.\n\n"
            f"_Ketik /batal untuk membatalkan._",
            parse_mode="Markdown",
            reply_markup=cancel_keyboard()
        )
        context.user_data["broadcast_mode"] = True


# ---------------------------------------------------------------------------
# ConversationHandler: Get Number
# ---------------------------------------------------------------------------
async def receive_range(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Terima input range dari user, ambil nomor."""
    # Cek broadcast mode dulu (admin)
    if context.user_data.get("broadcast_mode"):
        return await handle_broadcast_message(update, context)

    user   = update.effective_user
    prefix = update.message.text.strip()

    if prefix.startswith("/"):
        await update.message.reply_text(
            "Dibatalkan. Ketik /start untuk kembali ke menu.",
            reply_markup=main_menu_keyboard(user.id)
        )
        context.user_data.clear()
        return ConversationHandler.END

    track_user(user)
    msg = await update.message.reply_text(
        f"🔄 Mencari nomor dengan range `{prefix.rstrip('Xx')}XXX`...",
        parse_mode="Markdown"
    )

    number, error = zura.get_number(prefix)

    success = number is not None
    record_number_claimed(str(user.id), success)

    if error:
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🔄 Coba Range Lain", callback_data="menu_getnumber")],
            [InlineKeyboardButton("🔙 Menu Utama",      callback_data="menu_main")],
        ])
        await msg.edit_text(f"❌ *Gagal:*\n{error}", parse_mode="Markdown", reply_markup=kb)
    else:
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("📱 Ambil Lagi",   callback_data="menu_getnumber")],
            [InlineKeyboardButton("💬 Cek SMS/OTP",  callback_data="menu_sms")],
            [InlineKeyboardButton("🔙 Menu Utama",   callback_data="menu_main")],
        ])
        await msg.edit_text(
            f"✅ *Nomor berhasil!*\n\n"
            f"📱 `{number}`\n\n"
            f"Gunakan secepatnya. Cek `/sms` atau tombol di bawah setelah SMS masuk.",
            parse_mode="Markdown",
            reply_markup=kb,
        )
        log.info(f"User {user.id} ({user.full_name}) dapat {number}")

    return ConversationHandler.END


async def handle_broadcast_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Kirim broadcast ke semua user."""
    uid  = update.effective_user.id
    if not is_admin(uid):
        return ConversationHandler.END

    text  = update.message.text
    users = load_users()
    context.user_data.pop("broadcast_mode", None)

    sent, failed = 0, 0
    status_msg = await update.message.reply_text(f"📢 Mengirim ke {len(users)} user...")

    for user_id in users:
        try:
            await context.bot.send_message(
                chat_id=int(user_id),
                text=f"📢 *Pesan dari Admin:*\n\n{text}",
                parse_mode="Markdown"
            )
            sent += 1
        except Exception:
            failed += 1

    await status_msg.edit_text(
        f"📢 *Broadcast selesai!*\n\n"
        f"✅ Terkirim: *{sent}*\n"
        f"❌ Gagal   : *{failed}*",
        parse_mode="Markdown",
        reply_markup=admin_keyboard()
    )
    return ConversationHandler.END


async def cancel_conv(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text("Dibatalkan.", reply_markup=main_menu_keyboard(update.effective_user.id))
    return ConversationHandler.END


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    if not BOT_TOKEN:
        raise SystemExit("❌ TELEGRAM_BOT_TOKEN belum di-set di Secrets")
    if not ZURA_EMAIL or not ZURA_PASSWORD:
        raise SystemExit("❌ ZURA_EMAIL / ZURA_PASSWORD belum di-set di Secrets")

    app = Application.builder().token(BOT_TOKEN).build()

    # ConversationHandler untuk input range & broadcast
    conv = ConversationHandler(
        entry_points=[
            CallbackQueryHandler(button_handler, pattern="^menu_getnumber$"),
            CallbackQueryHandler(button_handler, pattern="^admin_broadcast$"),
        ],
        states={
            WAITING_RANGE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_range),
            ],
        },
        fallbacks=[
            CommandHandler("batal", cancel_conv),
            CommandHandler("start", start),
        ],
        per_message=False,
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(conv)
    app.add_handler(CallbackQueryHandler(button_handler))

    log.info("✅ Bot ZuraStore (versi tombol) berjalan...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
