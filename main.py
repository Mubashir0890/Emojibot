import asyncio
import html
import logging
import os
import uuid
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import asyncpg
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InputSticker,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from aiohttp import web

from emoji_maker import STYLES, make_png, make_webm_from_image, make_webms

logging.basicConfig(level=logging.INFO)

TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
FREE_LIMIT = int(os.getenv("FREE_LIMIT", "2"))      # bepul emoji soni
PRICE_STARS = int(os.getenv("PRICE_STARS", "5"))    # keyingi har bir emoji narxi
BASE_URL = os.getenv("WEBHOOK_URL") or os.getenv("RENDER_EXTERNAL_URL")
SECRET = os.getenv("WEBHOOK_SECRET", "emojichi-secret-123")  # faqat A-Z a-z 0-9 _ -
PORT = int(os.getenv("PORT", "10000"))
DATABASE_URL = os.environ["DATABASE_URL"]  # Neon connection string
WEBHOOK_PATH = "/webhook"
MAX_LEN = 30

router = Router()


# ---------- Neon (PostgreSQL) ----------
pool: asyncpg.Pool = None


def _clean_dsn(url: str) -> str:
    """Neon havolasidagi asyncpg tushunmaydigan parametrlarni olib tashlaydi."""
    p = urlparse(url)
    q = [(k, v) for k, v in parse_qsl(p.query) if k not in ("channel_binding",)]
    return urlunparse(p._replace(query=urlencode(q)))


async def init_db():
    global pool
    # statement_cache_size=0 — Neon pooler (pgbouncer) bilan ishlashi uchun
    pool = await asyncpg.create_pool(_clean_dsn(DATABASE_URL), min_size=1, max_size=5,
                                     statement_cache_size=0)
    async with pool.acquire() as c:
        await c.execute(
            "CREATE TABLE IF NOT EXISTS users (user_id BIGINT PRIMARY KEY, used INTEGER NOT NULL DEFAULT 0)"
        )
        await c.execute("CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, val INTEGER NOT NULL)")
        await c.execute("CREATE TABLE IF NOT EXISTS pending (id BIGSERIAL PRIMARY KEY, file_id TEXT NOT NULL)")


async def get_used(user_id):
    async with pool.acquire() as c:
        row = await c.fetchrow("SELECT used FROM users WHERE user_id=$1", user_id)
    return row["used"] if row else 0


async def add_used(user_id):
    async with pool.acquire() as c:
        await c.execute(
            "INSERT INTO users (user_id, used) VALUES ($1, 1) "
            "ON CONFLICT (user_id) DO UPDATE SET used = users.used + 1",
            user_id,
        )


async def get_pack_idx():
    async with pool.acquire() as c:
        row = await c.fetchrow("SELECT val FROM kv WHERE key='pack_idx'")
    return row["val"] if row else 1


async def set_pack_idx(idx):
    async with pool.acquire() as c:
        await c.execute(
            "INSERT INTO kv (key, val) VALUES ('pack_idx', $1) "
            "ON CONFLICT (key) DO UPDATE SET val = $1", idx,
        )


async def save_pending(file_id):
    async with pool.acquire() as c:
        return await c.fetchval("INSERT INTO pending (file_id) VALUES ($1) RETURNING id", file_id)


async def get_pending(pid):
    async with pool.acquire() as c:
        return await c.fetchval("SELECT file_id FROM pending WHERE id=$1", pid)


async def stats():
    async with pool.acquire() as c:
        row = await c.fetchrow("SELECT COUNT(*) AS u, COALESCE(SUM(used),0) AS t FROM users")
    return row["u"], row["t"]


# ---------- emoji yasash ----------
pack_lock = asyncio.Lock()
PACK_MAX = 200


def _rm(*paths):
    for p in paths:
        if p and os.path.exists(p):
            os.remove(p)


async def add_to_pack(bot: Bot, user_id: int, paths):
    """.webm fayllarni umumiy (yashirin) to'plamga qo'shadi, emoji id'larini qaytaradi."""
    me = await bot.me()
    owner = ADMIN_ID or user_id          # to'plam egasi
    n = len(paths)
    stickers = [InputSticker(sticker=FSInputFile(p), format="video", emoji_list=["⭐"]) for p in paths]
    async with pack_lock:
        idx = await get_pack_idx()
        set_name = f"pack{idx}_by_{me.username}"
        try:
            count = len((await bot.get_sticker_set(set_name)).stickers)
            exists = True
        except TelegramBadRequest:
            count, exists = 0, False
        if exists and count + n > PACK_MAX:   # to'plam to'ldi — yangisini ochamiz
            idx += 1
            await set_pack_idx(idx)
            set_name = f"pack{idx}_by_{me.username}"
            exists = False
        if not exists:
            await bot.create_new_sticker_set(
                user_id=owner,
                name=set_name,
                title=f"Emojilar #{idx} @{me.username}"[:64],
                stickers=[stickers[0]],
                sticker_type="custom_emoji",
            )
            stickers = stickers[1:]
        for st in stickers:
            await bot.add_sticker_to_set(user_id=owner, name=set_name, sticker=st)
        got = await bot.get_sticker_set(set_name)
        return [st.custom_emoji_id for st in got.stickers[-n:]]


async def build_and_add(bot: Bot, user_id: int, text: str, style: str):
    """Matndan emoji yasaydi. (emoji id'lar, png yo'li) qaytaradi."""
    prefix = f"/tmp/{uuid.uuid4().hex}"
    png = f"{prefix}.png"
    paths = []
    try:
        paths = await asyncio.to_thread(make_webms, text, style, prefix)
        await asyncio.to_thread(make_png, text, style, png)
        ids = await add_to_pack(bot, user_id, paths)
    except Exception:
        _rm(png)
        raise
    finally:
        _rm(*paths)
    return ids, png


async def fail(bot: Bot, wait: Message, user_id: int, charge_id):
    msg = "❌ Xatolik yuz berdi. Keyinroq qayta urinib ko'ring."
    if charge_id:
        try:
            await bot.refund_star_payment(user_id=user_id, telegram_payment_charge_id=charge_id)
            msg += "\n⭐ Stars qaytarildi."
        except Exception:
            logging.exception("refund xatosi")
    await wait.edit_text(msg)


async def finish_emoji(bot: Bot, wait: Message, user_id: int, title: str, ids):
    if user_id != ADMIN_ID:
        await add_used(user_id)
    hint = f"✅ <b>{html.escape(title)}</b> tayyor! Premium emoji pastdagi xabarda."
    hint += "\n\n📋 Xabarni nusxalab (Copy) istalgan chatga qo'ying yoki forward qiling."
    await wait.edit_text(hint)
    emoji_html = "".join(f'<tg-emoji emoji-id="{i}">⭐</tg-emoji>' for i in ids)
    await bot.send_message(user_id, emoji_html)


async def deliver(bot: Bot, user_id: int, text: str, style: str, charge_id: str = None):
    wait = await bot.send_message(user_id, "⏳ Emoji tayyorlanmoqda...")
    png = None
    try:
        ids, png = await build_and_add(bot, user_id, text, style)
    except Exception:
        logging.exception("emoji yaratishda xato")
        await fail(bot, wait, user_id, charge_id)
        return
    await finish_emoji(bot, wait, user_id, text, ids)
    try:
        await bot.send_document(
            user_id, FSInputFile(png, filename=f"{text}.png"),
            caption="🖼 Yuqori sifatli (1080p) shaffof PNG — post va rasmlar uchun.",
        )
    finally:
        _rm(png)


async def deliver_image(bot: Bot, user_id: int, file_id: str, mode: str, charge_id: str = None):
    """Foydalanuvchining PNG'sini animatsiyalaydi. mode: 'e' = premium emoji, 's' = 512 stiker."""
    wait = await bot.send_message(user_id, "⏳ Tayyorlanmoqda...")
    base = f"/tmp/{uuid.uuid4().hex}"
    src, out = f"{base}_src", f"{base}.webm"
    try:
        await bot.download(file_id, destination=src)
        if mode == "s":
            await asyncio.to_thread(make_webm_from_image, src, out, 512)
            await bot.send_sticker(user_id, FSInputFile(out))
            await wait.edit_text("✅ Katta animatsion stiker tayyor.")
            return
        await asyncio.to_thread(make_webm_from_image, src, out, 100)
        ids = await add_to_pack(bot, user_id, [out])
        await finish_emoji(bot, wait, user_id, "Rasm", ids)
    except Exception:
        logging.exception("rasmdan emoji yasashda xato")
        await fail(bot, wait, user_id, charge_id)
    finally:
        _rm(src, out)


# ---------- handlerlar ----------
@router.message(CommandStart())
async def start(m: Message):
    left = max(FREE_LIMIT - await get_used(m.from_user.id), 0)
    await m.answer(
        "👋 Salom! Men yozuvli, yaltirab turadigan emoji yasayman.\n\n"
        f"Menga so'z yuboring (eng ko'pi bilan {MAX_LEN} belgi), masalan: <b>UYDA</b>, <b>SOQQA</b>, <b>ADMIN</b>.\n"
        f"10 belgigacha matn ramkada turadi, uzunroq matn ramka ichida aylanib, yaltirab turadi.\n"
        f"🖼 Yoki o'zingizning shaffof <b>PNG</b> rasmingizni <b>fayl (document)</b> sifatida yuboring — men uni animatsiyali emoji qilaman.\n"
        f"🎁 Bepul emojilar qoldi: <b>{left}</b>. Keyingisi {PRICE_STARS} ⭐."
    )


@router.message(Command("id"))
async def my_id(m: Message):
    await m.answer(f"Sizning Telegram ID'ingiz: <code>{m.from_user.id}</code>")


@router.message(Command("stat"))
async def stat(m: Message):
    if m.from_user.id != ADMIN_ID:
        return
    users, total = await stats()
    await m.answer(f"👥 Foydalanuvchilar: {users}\n🎨 Yasalgan emojilar: {total}")


@router.message(F.photo)
async def got_photo(m: Message):
    await m.answer("Rasmni <b>fayl (document)</b> sifatida yuboring, aks holda Telegram shaffof fonni o'chirib yuboradi.\n"
                   "📎 → Fayl → PNG tanlang.")


@router.message(F.document)
async def got_document(m: Message):
    d = m.document
    if d.mime_type not in ("image/png", "image/webp"):
        await m.answer("Faqat shaffof fonli <b>PNG</b> (yoki WEBP) fayl yuboring.")
        return
    if d.file_size and d.file_size > 8 * 1024 * 1024:
        await m.answer("Fayl juda katta. 8 MB dan kichik bo'lsin.")
        return
    kb = InlineKeyboardBuilder()
    kb.button(text="✨ Premium emoji", callback_data="p:e")
    kb.button(text="🖼 Katta stiker (512)", callback_data="p:s")
    kb.adjust(1)
    await m.reply("Qaysi turda tayyorlay?", reply_markup=kb.as_markup())


@router.callback_query(F.data.in_({"p:e", "p:s"}))
async def image_mode(c: CallbackQuery, bot: Bot):
    await c.answer()
    src = c.message.reply_to_message
    if not src or not src.document:
        await c.message.edit_text("Faylni qaytadan yuboring.")
        return
    file_id = src.document.file_id
    uid = c.from_user.id
    if c.data == "p:s":
        await c.message.edit_text("Tanlandi: katta stiker")
        await deliver_image(bot, uid, file_id, "s")
        return
    if uid == ADMIN_ID or await get_used(uid) < FREE_LIMIT:
        await c.message.edit_text("Tanlandi: premium emoji")
        await deliver_image(bot, uid, file_id, "e")
        return
    pid = await save_pending(file_id)
    await c.message.edit_text(f"Bepul limit tugadi. Rasmdan emoji uchun {PRICE_STARS} ⭐ to'lang:")
    await bot.send_invoice(
        chat_id=uid,
        title="Rasmdan emoji",
        description="Sizning rasmingizdan yaltiroq animatsion emoji",
        payload=f"i|{pid}",
        currency="XTR",
        prices=[LabeledPrice(label="Emoji", amount=PRICE_STARS)],
        provider_token="",
    )


@router.message(F.text & ~F.text.startswith("/"))
async def got_text(m: Message):
    text = m.text.strip().upper()
    for ch in "ʻʼ’‘`´":
        text = text.replace(ch, "'")  # shrift uchun bir xil apostrof
    if not text or "\n" in text:
        await m.answer("Bitta qisqa so'z yuboring.")
        return
    if len(text) > MAX_LEN:
        await m.answer(f"Juda uzun. Eng ko'pi bilan {MAX_LEN} belgi bo'lsin (10 tadan uzun matn ramka ichida aylanib turadi).")
        return
    kb = InlineKeyboardBuilder()
    for key, st in STYLES.items():
        kb.button(text=st["title"], callback_data=f"s:{key}:{text}")
    kb.adjust(2)
    await m.answer(f"<b>{html.escape(text)}</b> uchun stilni tanlang:", reply_markup=kb.as_markup())


@router.callback_query(F.data.startswith("s:"))
async def choose_style(c: CallbackQuery, bot: Bot):
    _, style, text = c.data.split(":", 2)
    if style not in STYLES:
        await c.answer("Noto'g'ri stil", show_alert=True)
        return
    await c.answer()
    uid = c.from_user.id
    if uid == ADMIN_ID or await get_used(uid) < FREE_LIMIT:
        await c.message.edit_text(f"Tanlandi: {STYLES[style]['title']} — <b>{html.escape(text)}</b>")
        await deliver(bot, uid, text, style)
        return
    await c.message.edit_text(
        f"Bepul limit tugadi. <b>{html.escape(text)}</b> uchun {PRICE_STARS} ⭐ to'lang:"
    )
    await bot.send_invoice(
        chat_id=uid,
        title=f"Emoji: {text}",
        description=f"{STYLES[style]['title']} yaltiroq emoji",
        payload=f"{style}|{text}",
        currency="XTR",
        prices=[LabeledPrice(label="Emoji", amount=PRICE_STARS)],
        provider_token="",
    )


@router.pre_checkout_query()
async def pre_checkout(q: PreCheckoutQuery):
    await q.answer(ok=True)


@router.message(F.successful_payment)
async def paid(m: Message, bot: Bot):
    pay = m.successful_payment
    kind, rest = pay.invoice_payload.split("|", 1)
    uid = m.from_user.id
    if kind == "i":
        file_id = await get_pending(int(rest))
        if not file_id:
            await bot.refund_star_payment(user_id=uid, telegram_payment_charge_id=pay.telegram_payment_charge_id)
            await m.answer("❌ Fayl topilmadi, Stars qaytarildi. Rasmni qayta yuboring.")
            return
        await deliver_image(bot, uid, file_id, "e", charge_id=pay.telegram_payment_charge_id)
        return
    await deliver(bot, uid, rest, kind, charge_id=pay.telegram_payment_charge_id)


# ---------- ishga tushirish ----------
async def on_startup(bot: Bot):
    await init_db()
    if BASE_URL:
        await bot.set_webhook(f"{BASE_URL}{WEBHOOK_PATH}", secret_token=SECRET)
        logging.info("Webhook o'rnatildi")


async def run_polling(bot: Bot, dp: Dispatcher):
    await bot.delete_webhook()
    await dp.start_polling(bot)


def main():
    bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(router)

    dp.startup.register(on_startup)
    if BASE_URL:
        app = web.Application()
        app.router.add_get("/", lambda r: web.Response(text="ok"))
        SimpleRequestHandler(dispatcher=dp, bot=bot, secret_token=SECRET).register(app, path=WEBHOOK_PATH)
        setup_application(app, dp, bot=bot)
        web.run_app(app, host="0.0.0.0", port=PORT)
    else:
        asyncio.run(run_polling(bot, dp))


if __name__ == "__main__":
    main()
