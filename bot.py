import asyncio
import csv
import hashlib
import io
import logging
import os
import time
from html import escape
from typing import Dict, List, Optional, Tuple

import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import CommandStart
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application

logging.basicConfig(level=logging.INFO)

# ───────────────────────── Конфигурация ─────────────────────────

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
SHEET_CSV_URL = os.getenv("SHEET_CSV_URL", "")
USERS_CSV_URL = os.getenv("USERS_CSV_URL", "")
APPS_SCRIPT_URL = os.getenv("APPS_SCRIPT_URL", "")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))

# Необязательная общая ссылка на драйвера (используется, если в таблице нет строки «Драйвера»)
DRIVERS_URL = os.getenv("DRIVERS_URL", "").strip()

WEBHOOK_HOST = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")
WEBHOOK_PATH = f"/webhook/{BOT_TOKEN}"
WEBHOOK_SECRET = os.getenv(
    "WEBHOOK_SECRET",
    hashlib.sha256(BOT_TOKEN.encode("utf-8")).hexdigest(),  # только [0-9a-f], подходит для Telegram
)
PORT = int(os.getenv("PORT", 8080))

ROWS_CACHE_TTL = 60        # кэш таблицы с материалами, сек
USERS_CACHE_TTL = 15       # кэш таблицы пользователей, сек
OVERRIDE_TTL = 15 * 60     # сколько локальный статус важнее CSV (CSV обновляется с задержкой), сек
HTTP_TIMEOUT = 15
APPS_SCRIPT_RETRIES = 3

# Разделы, в которых помимо устройств есть пункт «Драйвера»
DRIVERS_SECTIONS = ("корпусовка", "прошивка")
# Названия строк в таблице, которые считаются «Драйверами»
DRIVERS_DEVICE_NAMES = {"драйвера", "драйвер", "drivers", "driver"}


# ───────────────────────── Состояния и callback-данные ─────────────────────────

class RegState(StatesGroup):
    waiting_full_name = State()


class NavCallback(CallbackData, prefix="nav"):
    level: str            # "loc", "sec", "dev", "item", "drv"
    loc: str = ""         # короткий хэш названия, а не индекс
    sec: str = ""
    dev: str = ""


class AdminCallback(CallbackData, prefix="adm"):
    decision: str         # "approve" или "reject"
    user_id: int


# ───────────────────────── HTTP / Google ─────────────────────────

_session: Optional[aiohttp.ClientSession] = None


async def get_session() -> aiohttp.ClientSession:
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=HTTP_TIMEOUT))
    return _session


async def close_session() -> None:
    global _session
    if _session is not None and not _session.closed:
        await _session.close()
    _session = None


def with_cache_buster(url: str) -> str:
    separator = "&" if "?" in url else "?"
    return f"{url}{separator}_t={int(time.time())}"


async def fetch_csv(url: str) -> List[Dict[str, str]]:
    session = await get_session()
    async with session.get(url) as resp:
        resp.raise_for_status()
        text = await resp.text(encoding="utf-8-sig")

    reader = csv.DictReader(io.StringIO(text))
    rows: List[Dict[str, str]] = []
    for row in reader:
        rows.append({
            (k or "").strip().lower(): (v or "").strip()
            for k, v in row.items()
        })
    return rows


async def send_to_apps_script(payload: dict) -> bool:
    """Отправка в Apps Script с повторными попытками. Возвращает True при успехе."""
    if not APPS_SCRIPT_URL:
        logging.error("Не задан APPS_SCRIPT_URL")
        return False

    for attempt in range(1, APPS_SCRIPT_RETRIES + 1):
        try:
            session = await get_session()
            async with session.post(APPS_SCRIPT_URL, json=payload) as resp:
                if resp.status == 200:
                    return True
                logging.warning(f"Apps Script вернул {resp.status} (попытка {attempt})")
        except Exception as e:
            logging.warning(f"Ошибка отправки в Apps Script (попытка {attempt}): {e}")
        await asyncio.sleep(attempt)  # 1с, 2с, 3с
    return False


# ───────────────────────── Кэш материалов ─────────────────────────

_rows_cache: List[Dict[str, str]] = []
_rows_cache_time: float = 0.0
_rows_lock = asyncio.Lock()


async def get_rows(force: bool = False) -> List[Dict[str, str]]:
    """Возвращает строки таблицы. При сбое Google отдаёт устаревший кэш (если он есть)."""
    global _rows_cache, _rows_cache_time

    def fresh() -> bool:
        return bool(_rows_cache) and time.time() - _rows_cache_time < ROWS_CACHE_TTL

    if not force and fresh():
        return _rows_cache

    async with _rows_lock:
        if not force and fresh():
            return _rows_cache
        try:
            raw_rows = await fetch_csv(with_cache_buster(SHEET_CSV_URL))
        except Exception as e:
            logging.error(f"Не удалось прочитать таблицу материалов: {e}")
            return _rows_cache  # устаревший кэш лучше, чем ошибка

        _rows_cache = [
            r for r in raw_rows
            if r.get("location") and r.get("section") and r.get("device")
        ]
        _rows_cache_time = time.time()
        return _rows_cache


# ───────────────────────── Статусы пользователей ─────────────────────────

_users_cache: Dict[str, str] = {}
_users_cache_time: float = 0.0
_users_lock = asyncio.Lock()

# Локальные статусы: user_id -> (status, момент установки)
_local_status: Dict[int, Tuple[str, float]] = {}


def set_local_status(user_id: int, status: str) -> None:
    _local_status[user_id] = (status, time.time())


async def get_users_map(force: bool = False) -> Dict[str, str]:
    global _users_cache, _users_cache_time

    def fresh() -> bool:
        return time.time() - _users_cache_time < USERS_CACHE_TTL

    if not force and fresh():
        return _users_cache

    async with _users_lock:
        if not force and fresh():
            return _users_cache
        try:
            users = await fetch_csv(with_cache_buster(USERS_CSV_URL))
            _users_cache = {
                u["user_id"]: u.get("status", "").lower()
                for u in users
                if u.get("user_id")
            }
            _users_cache_time = time.time()
        except Exception as e:
            logging.error(f"Ошибка чтения листа Users: {e}")
            # отдаём прошлую версию, но не помечаем её свежей — попробуем снова при следующем запросе
        return _users_cache


async def get_user_status(user_id: int) -> Optional[str]:
    """
    Приоритет: локальный статус (если он свежий) > CSV.
    CSV из Google Sheets публикуется с задержкой, поэтому только что установленный
    ботом статус нельзя сразу перезаписывать данными из CSV.
    """
    if user_id == ADMIN_ID:
        return "approved"

    local = _local_status.get(user_id)

    if not USERS_CSV_URL:
        return local[0] if local else None

    csv_status = (await get_users_map()).get(str(user_id)) or None

    if local:
        status, ts = local
        if csv_status == status:
            # CSV «догнал» — локальный статус больше не нужен
            _local_status.pop(user_id, None)
            return status
        if time.time() - ts < OVERRIDE_TTL:
            return status
        _local_status.pop(user_id, None)

    return csv_status


# ───────────────────────── Хелперы навигации ─────────────────────────

def short_hash(name: str) -> str:
    return hashlib.md5(name.encode("utf-8")).hexdigest()[:6]


def unique_ordered(items: List[str]) -> List[str]:
    seen = set()
    result = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            result.append(item)
    return result


def find_by_hash(options: List[str], h: str) -> Optional[str]:
    for option in options:
        if short_hash(option) == h:
            return option
    return None


def is_drivers_row(row: Dict[str, str]) -> bool:
    return row["device"].casefold() in DRIVERS_DEVICE_NAMES


def section_has_drivers(section: str) -> bool:
    name = section.casefold()
    return any(key in name for key in DRIVERS_SECTIONS)


def get_locations(rows: List[Dict[str, str]]) -> List[str]:
    return unique_ordered([r["location"] for r in rows])


def get_sections(rows: List[Dict[str, str]], loc: str) -> List[str]:
    return unique_ordered([r["section"] for r in rows if r["location"] == loc])


def get_devices(rows: List[Dict[str, str]], loc: str, sec: str) -> List[str]:
    """Устройства раздела. Строка «Драйвера» не входит в список — для неё отдельная кнопка."""
    return unique_ordered([
        r["device"] for r in rows
        if r["location"] == loc and r["section"] == sec and not is_drivers_row(r)
    ])


def find_item(rows: List[Dict[str, str]], loc: str, sec: str, dev: str) -> Optional[Dict[str, str]]:
    return next(
        (r for r in rows if r["location"] == loc and r["section"] == sec and r["device"] == dev),
        None,
    )


def find_drivers_item(rows: List[Dict[str, str]], loc: str, sec: str) -> Optional[Dict[str, str]]:
    return next(
        (r for r in rows if r["location"] == loc and r["section"] == sec and is_drivers_row(r)),
        None,
    )


# ───────────────────────── Клавиатуры ─────────────────────────

def build_locations_kb(rows: List[Dict[str, str]]) -> InlineKeyboardMarkup:
    buttons = [
        [InlineKeyboardButton(
            text=f"🌍 {loc}",
            callback_data=NavCallback(level="sec", loc=short_hash(loc)).pack(),
        )]
        for loc in get_locations(rows)
    ]
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def build_sections_kb(rows: List[Dict[str, str]], loc: str) -> InlineKeyboardMarkup:
    buttons = [
        [InlineKeyboardButton(
            text=f"📂 {sec}",
            callback_data=NavCallback(level="dev", loc=short_hash(loc), sec=short_hash(sec)).pack(),
        )]
        for sec in get_sections(rows, loc)
    ]
    buttons.append([
        InlineKeyboardButton(text="⬅️ Выбрать другую страну", callback_data=NavCallback(level="loc").pack())
    ])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def build_devices_kb(rows: List[Dict[str, str]], loc: str, sec: str) -> InlineKeyboardMarkup:
    buttons: List[List[InlineKeyboardButton]] = []

    # Пункт «Драйвера» — только в разделах «Корпусовка» и «Прошивка»
    if section_has_drivers(sec):
        buttons.append([InlineKeyboardButton(
            text="🧩 Драйвера",
            callback_data=NavCallback(level="drv", loc=short_hash(loc), sec=short_hash(sec)).pack(),
        )])

    for dev in get_devices(rows, loc, sec):
        buttons.append([InlineKeyboardButton(
            text=f"📱 {dev}",
            callback_data=NavCallback(
                level="item", loc=short_hash(loc), sec=short_hash(sec), dev=short_hash(dev)
            ).pack(),
        )])

    buttons.append([
        InlineKeyboardButton(text="⬅️ Назад к разделам", callback_data=NavCallback(level="sec", loc=short_hash(loc)).pack())
    ])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def build_material_kb(loc: str, sec: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="⬅️ Назад к устройствам",
            callback_data=NavCallback(level="dev", loc=short_hash(loc), sec=short_hash(sec)).pack(),
        )],
        [InlineKeyboardButton(
            text="🏠 В самое начало",
            callback_data=NavCallback(level="loc").pack(),
        )],
    ])


# ───────────────────────── Диспетчер и общие функции ─────────────────────────

dp = Dispatcher(storage=MemoryStorage())

_admin_lock = asyncio.Lock()
_decided_messages: set = set()


async def ensure_approved(user_id: int, target: Message | CallbackQuery) -> bool:
    status = await get_user_status(user_id)
    if status == "approved":
        return True

    text = (
        "⏳ Твоя заявка ещё на рассмотрении у администратора."
        if status == "pending"
        else "🔒 У тебя нет доступа. Нажми /start для регистрации."
    )
    if isinstance(target, CallbackQuery):
        await target.answer(text, show_alert=True)
    else:
        await target.answer(text)
    return False


async def safe_edit(callback: CallbackQuery, text: str, reply_markup: Optional[InlineKeyboardMarkup] = None) -> None:
    if callback.message is None:
        return
    try:
        await callback.message.edit_text(text, reply_markup=reply_markup)
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e):
            raise


async def stale_alert(callback: CallbackQuery) -> None:
    await callback.answer("Данные обновились, нажми /start", show_alert=True)


def render_material(title: str, item: Optional[Dict[str, str]], empty_text: str) -> str:
    lines = [title, ""]
    video = item.get("video_url") if item else ""
    doc = item.get("doc_url") if item else ""

    if video:
        lines.append(f"🎬 <b>Видеоинструкция:</b>\n{escape(video, quote=False)}")
        lines.append("")
    if doc:
        lines.append(f"📄 <b>Текстовая инструкция:</b>\n{escape(doc, quote=False)}")
    if not video and not doc:
        lines.append(empty_text)
    return "\n".join(lines).rstrip()


# ───────────────────────── Регистрация ─────────────────────────

@dp.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    user_id = message.from_user.id
    status = await get_user_status(user_id)

    if status == "approved":
        rows = await get_rows(force=True)
        if not rows:
            await message.answer("⚠️ Таблица пока пуста или недоступна. Попробуй чуть позже.")
            return
        await message.answer(
            "Привет! 👋\nВыбери локацию, в которой ты работаешь:",
            reply_markup=build_locations_kb(rows),
        )
        return

    if status == "pending":
        await message.answer("⏳ Твоя заявка уже отправлена администратору. Как только её одобрят, я пришлю уведомление.")
        return

    if status == "rejected":
        await message.answer("❌ Твоя заявка была отклонена. Если это ошибка, свяжись с руководителем.")
        return

    await state.set_state(RegState.waiting_full_name)
    await message.answer(
        "Привет! 👋 Для доступа к учебным материалам нужно пройти короткую регистрацию.\n\n"
        "Напиши, пожалуйста, свои <b>Имя и Фамилию</b>:"
    )


@dp.message(RegState.waiting_full_name)
async def process_full_name(message: Message, state: FSMContext, bot: Bot):
    full_name = (message.text or "").strip()
    if len(full_name) < 3 or len(full_name) > 100:
        await message.answer("Пожалуйста, введи корректные Имя и Фамилию (от 3 до 100 символов):")
        return

    user = message.from_user
    username = f"@{user.username}" if user.username else "без username"

    ok = await send_to_apps_script({
        "action": "register",
        "user_id": user.id,
        "username": username,
        "full_name": full_name,
    })
    if not ok:
        # Состояние не сбрасываем: пользователь может просто отправить имя ещё раз
        await message.answer(
            "⚠️ Не удалось сохранить заявку из-за технической ошибки. "
            "Попробуй отправить Имя и Фамилию ещё раз через минуту."
        )
        return

    set_local_status(user.id, "pending")
    await state.clear()

    await message.answer(
        "✅ Заявка отправлена администратору! Как только доступ откроют, я сразу напишу тебе сюда."
    )

    if not ADMIN_ID:
        logging.warning("ADMIN_ID не задан — заявка некому одобрять")
        return

    admin_kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text="✅ Одобрить",
            callback_data=AdminCallback(decision="approve", user_id=user.id).pack(),
        ),
        InlineKeyboardButton(
            text="❌ Отклонить",
            callback_data=AdminCallback(decision="reject", user_id=user.id).pack(),
        ),
    ]])
    try:
        await bot.send_message(
            ADMIN_ID,
            f"🆕 <b>Новая заявка на доступ к боту</b>\n\n"
            f"👤 <b>ФИО:</b> {escape(full_name)}\n"
            f"🔗 <b>Telegram:</b> {escape(username)}\n"
            f"🆔 <b>ID:</b> <code>{user.id}</code>",
            reply_markup=admin_kb,
        )
    except Exception as e:
        logging.error(f"Не удалось отправить заявку администратору: {e}")


@dp.callback_query(AdminCallback.filter())
async def handle_admin_decision(callback: CallbackQuery, callback_data: AdminCallback, bot: Bot):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Недостаточно прав", show_alert=True)
        return
    if callback.message is None:
        await callback.answer("Сообщение недоступно", show_alert=True)
        return

    target_user_id = callback_data.user_id
    new_status = "approved" if callback_data.decision == "approve" else "rejected"
    msg_id = callback.message.message_id

    async with _admin_lock:
        # Защита от двойного нажатия
        if msg_id in _decided_messages or "Решение:" in (callback.message.text or ""):
            await callback.answer("Решение по этой заявке уже принято", show_alert=True)
            return

        ok = await send_to_apps_script({
            "action": "set_status",
            "user_id": target_user_id,
            "status": new_status,
        })
        if not ok:
            await callback.answer("⚠️ Не удалось записать статус в таблицу. Нажми ещё раз.", show_alert=True)
            return

        set_local_status(target_user_id, new_status)
        _decided_messages.add(msg_id)

    status_label = "✅ ОДОБРЕНО" if new_status == "approved" else "❌ ОТКЛОНЕНО"
    try:
        await callback.message.edit_text(
            f"{callback.message.html_text}\n\n<b>Решение:</b> {status_label}"
        )
    except TelegramBadRequest as e:
        logging.warning(f"Не удалось обновить сообщение админа: {e}")
    await callback.answer(f"Статус обновлён: {status_label}")

    try:
        if new_status == "approved":
            start_kb = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="🚀 Начать обучение", callback_data=NavCallback(level="loc").pack())
            ]])
            await bot.send_message(
                target_user_id,
                "🎉 Твой доступ одобрен! Нажми кнопку ниже или отправь /start, чтобы открыть материалы.",
                reply_markup=start_kb,
            )
        else:
            await bot.send_message(
                target_user_id,
                "❌ Заявка на доступ к обучающему боту отклонена.",
            )
    except Exception as e:
        logging.warning(f"Не удалось уведомить пользователя {target_user_id}: {e}")


# ───────────────────────── Навигация по материалам ─────────────────────────

@dp.callback_query(NavCallback.filter(F.level == "loc"))
async def handle_locations(callback: CallbackQuery):
    if not await ensure_approved(callback.from_user.id, callback):
        return
    rows = await get_rows()
    if not rows:
        await callback.answer("⚠️ Таблица недоступна, попробуй позже", show_alert=True)
        return
    await safe_edit(callback, "Выбери локацию, в которой ты работаешь:", build_locations_kb(rows))
    await callback.answer()


@dp.callback_query(NavCallback.filter(F.level == "sec"))
async def handle_sections(callback: CallbackQuery, callback_data: NavCallback):
    if not await ensure_approved(callback.from_user.id, callback):
        return
    rows = await get_rows()
    loc = find_by_hash(get_locations(rows), callback_data.loc)
    if loc is None:
        await stale_alert(callback)
        return

    await safe_edit(
        callback,
        f"Локация: <b>{escape(loc)}</b>\nЧто ты хочешь сегодня узнать?",
        build_sections_kb(rows, loc),
    )
    await callback.answer()


@dp.callback_query(NavCallback.filter(F.level == "dev"))
async def handle_devices(callback: CallbackQuery, callback_data: NavCallback):
    if not await ensure_approved(callback.from_user.id, callback):
        return
    rows = await get_rows()
    loc = find_by_hash(get_locations(rows), callback_data.loc)
    sec = find_by_hash(get_sections(rows, loc), callback_data.sec) if loc else None
    if loc is None or sec is None:
        await stale_alert(callback)
        return

    await safe_edit(
        callback,
        f"Локация: <b>{escape(loc)}</b> → Раздел: <b>{escape(sec)}</b>\nС каким устройством хочешь ознакомиться?",
        build_devices_kb(rows, loc, sec),
    )
    await callback.answer()


@dp.callback_query(NavCallback.filter(F.level == "item"))
async def handle_item(callback: CallbackQuery, callback_data: NavCallback):
    if not await ensure_approved(callback.from_user.id, callback):
        return
    rows = await get_rows()
    loc = find_by_hash(get_locations(rows), callback_data.loc)
    sec = find_by_hash(get_sections(rows, loc), callback_data.sec) if loc else None
    dev = find_by_hash(get_devices(rows, loc, sec), callback_data.dev) if sec else None
    if loc is None or sec is None or dev is None:
        await stale_alert(callback)
        return

    item = find_item(rows, loc, sec, dev)
    if not item:
        await callback.answer("Запись не найдена", show_alert=True)
        return

    title = f"📍 <b>{escape(loc)}</b> | 📂 <b>{escape(sec)}</b> | 📱 <b>{escape(dev)}</b>"
    text = render_material(title, item, "Материалы для этого устройства пока не добавлены.")
    await safe_edit(callback, text, build_material_kb(loc, sec))
    await callback.answer()


@dp.callback_query(NavCallback.filter(F.level == "drv"))
async def handle_drivers(callback: CallbackQuery, callback_data: NavCallback):
    if not await ensure_approved(callback.from_user.id, callback):
        return
    rows = await get_rows()
    loc = find_by_hash(get_locations(rows), callback_data.loc)
    sec = find_by_hash(get_sections(rows, loc), callback_data.sec) if loc else None
    if loc is None or sec is None:
        await stale_alert(callback)
        return

    item = find_drivers_item(rows, loc, sec)

    # Фолбэк: общая ссылка на драйвера из переменной окружения
    if not (item and (item.get("video_url") or item.get("doc_url"))) and DRIVERS_URL:
        item = {"doc_url": DRIVERS_URL}

    title = f"📍 <b>{escape(loc)}</b> | 📂 <b>{escape(sec)}</b> | 🧩 <b>Драйвера</b>"
    text = render_material(title, item, "Драйвера для этого раздела пока не добавлены.")
    await safe_edit(callback, text, build_material_kb(loc, sec))
    await callback.answer()


# ───────────────────────── Запуск ─────────────────────────

async def on_startup(bot: Bot):
    if WEBHOOK_HOST:
        await bot.set_webhook(f"{WEBHOOK_HOST}{WEBHOOK_PATH}", secret_token=WEBHOOK_SECRET)
        logging.info(f"Webhook установлен: {WEBHOOK_HOST}{WEBHOOK_PATH}")


async def on_shutdown(bot: Bot):
    await close_session()


async def healthcheck(request: web.Request):
    return web.Response(text="OK")


def main():
    if not BOT_TOKEN:
        raise SystemExit("Не задан BOT_TOKEN")
    if not SHEET_CSV_URL:
        raise SystemExit("Не задан SHEET_CSV_URL")
    if not ADMIN_ID:
        logging.warning("ADMIN_ID не задан — одобрять заявки будет некому")

    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))

    dp.startup.register(on_startup)
    dp.shutdown.register(on_shutdown)

    if WEBHOOK_HOST:
        app = web.Application()
        app.router.add_get("/", healthcheck)
        SimpleRequestHandler(dispatcher=dp, bot=bot, secret_token=WEBHOOK_SECRET).register(app, path=WEBHOOK_PATH)
        setup_application(app, dp, bot=bot)
        web.run_app(app, host="0.0.0.0", port=PORT)
    else:
        async def run_polling():
            try:
                await bot.delete_webhook(drop_pending_updates=True)
                await dp.start_polling(bot)
            finally:
                await bot.session.close()

        asyncio.run(run_polling())


if __name__ == "__main__":
    main()
