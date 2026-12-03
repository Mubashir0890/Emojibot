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

from emoji_maker import STYLES, cells_for, make_png, make_webms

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
MAX_LEN = 24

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


async def stats():
    async with pool.acquire() as c:
        row = await c.fetchrow("SELECT COUNT(*) AS u, COALESCE(SUM(used),0) AS t FROM users")
    return row["u"], row["t"]


# ---------- emoji yasash ----------
async def build_and_add(bot: Bot, user_id: int, text: str, style: str):
    """Emojini yasab, to'plamga qo'shadi. (havola, katak soni, png yo'li) qaytaradi."""
    me = await bot.me()
    set_name = f"e{user_id}_by_{me.username}"
    prefix = f"/tmp/{uuid.uuid4().hex}"
    paths = []
    png = f"{prefix}.png"
    try:
        paths = await asyncio.to_thread(make_webms, text, style, prefix)
        await asyncio.to_thread(make_png, text, style, png)
        stickers = [InputSticker(sticker=FSInputFile(p), format="video", emoji_list=["⭐"]) for p in paths]
        try:
            await bot.get_sticker_set(set_name)
            exists = True
        except TelegramBadRequest:
            exists = False
        if not exists:
            await bot.create_new_sticker_set(
                user_id=user_id,
                name=set_name,
                title=f"Emojilarim @{me.username}"[:64],
                stickers=[stickers[0]],
                sticker_type="custom_emoji",
            )
            stickers = stickers[1:]
        for st in stickers:
            await bot.add_sticker_to_set(user_id=user_id, name=set_name, sticker=st)
    except Exception:
        if os.path.exists(png):
            os.remove(png)
        raise
    finally:
        for p in paths:
            if os.path.exists(p):
                os.remove(p)
    return f"https://t.me/addemoji/{set_name}", len(paths), png


async def deliver(bot: Bot, user_id: int, text: str, style: str, charge_id: str = None):
    wait = await bot.send_message(user_id, "⏳ Emoji tayyorlanmoqda...")
    try:
        link, cells, png = await build_and_add(bot, user_id, text, style)
    except Exception:
        logging.exception("emoji yaratishda xato")
        msg = "❌ Xatolik yuz berdi. Keyinroq qayta urinib ko'ring."
        if charge_id:
            try:
                await bot.refund_star_payment(user_id=user_id, telegram_payment_charge_id=charge_id)
                msg += "\n⭐ Stars qaytarildi."
            except Exception:
                logging.exception("refund xatosi")
        await wait.edit_text(msg)
        return
    if user_id != ADMIN_ID:
        await add_used(user_id)
    extra = ""
    if cells > 1:
        extra = f"\n\n🧩 So'z {cells} ta emojiga bo'lindi. Ularni to'plamda chapdan o'ngga ketma-ket yozing."
    await wait.edit_text(
        f"✅ <b>{html.escape(text)}</b> emojisi tayyor!\n\n"
        f"Qo'shish uchun: {link}{extra}\n\n"
        "ℹ️ Custom emoji faqat Telegram Premium egalarida animatsiya bilan ko'rinadi."
    )
    try:
        await bot.send_document(
            user_id, FSInputFile(png, filename=f"{text}.png"),
            caption="🖼 Yuqori sifatli (1080p) shaffof PNG — post va rasmlar uchun.",
        )
    finally:
        if os.path.exists(png):
            os.remove(png)


# ---------- handlerlar ----------
@router.message(CommandStart())
async def start(m: Message):
    left = max(FREE_LIMIT - await get_used(m.from_user.id), 0)
    await m.answer(
        "👋 Salom! Men yozuvli, yaltirab turadigan emoji yasayman.\n\n"
        f"Menga so'z yuboring (eng ko'pi bilan {MAX_LEN} belgi), masalan: <b>UYDA</b>, <b>SOQQA</b>, <b>ADMIN</b>.\n"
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


@router.message(Command("myemoji"))
async def myemoji(m: Message, bot: Bot):
    me = await bot.me()
    set_name = f"e{m.from_user.id}_by_{me.username}"
    try:
        await bot.get_sticker_set(set_name)
        await m.answer(f"Sizning emojilaringiz: https://t.me/addemoji/{set_name}")
    except TelegramBadRequest:
        await m.answer("Hali emoji yasamadingiz. Menga so'z yuboring!")


@router.message(F.text & ~F.text.startswith("/"))
async def got_text(m: Message):
    text = m.text.strip().upper()
    for ch in "ʻʼ’‘`´":
        text = text.replace(ch, "'")  # shrift uchun bir xil apostrof
    if not text or "\n" in text:
        await m.answer("Bitta qisqa so'z yuboring.")
        return
    if len(text) > MAX_LEN:
        await m.answer(f"Juda uzun. Eng ko'pi bilan {MAX_LEN} belgi bo'lsin (6 tadan ko'pi bir nechta emojiga bo'linadi).")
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
    style, text = pay.invoice_payload.split("|", 1)
    await deliver(bot, m.from_user.id, text, style, charge_id=pay.telegram_payment_charge_id)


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
