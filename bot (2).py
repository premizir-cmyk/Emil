"""
pip install aiogram aiosqlite
Запуск: задайте переменные BOT_TOKEN и ADMIN_ID, затем python bot.py
"""
import asyncio
import os
import re

import aiosqlite
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, CommandObject
from aiogram.types import (Message, CallbackQuery, FSInputFile, BotCommand,
                           InlineKeyboardMarkup, InlineKeyboardButton)

TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.environ.get("ADMIN_ID", "5765504991"))  # кто принимает заявки

CHANNEL = "https://t.me/ВАШ_КАНАЛ"
REVIEWS = "https://t.me/ВАШИ_ОТЗЫВЫ"
LIMIT = 10          # одобренных заявок на один промокод
REF_BONUS = 100     # рублей за друга
BASE = ("https://plus.yandex.ru/action/gift/45_perf?utm_source=DI&utm_medium=paid_performance"
        "&utm_content=goal-PL&utm_campaign=MSCAMP-1259")
LINKS = [
    BASE + "&promocode=2E483E7LMA&erid=MvGzQC9JbZnS6fV7CYXYQCzv&clid=15448513",
    BASE + "&promocode=D49ZWMYB4P&erid=MvGzQC9JbZnS6fV7CY5HqbAb&clid=15559667",
]

bot = Bot(TOKEN)
dp = Dispatcher()
db: aiosqlite.Connection


def kb(*rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data=d)] for t, d in rows])


MAIN = kb(("💍 Кольцо за 100 звёзд", "ring"), ("💰 Заработок за друзей", "earn"))


async def one(sql, *args):
    async with db.execute(sql, args) as cur:
        return await cur.fetchone()


async def run(sql, *args):
    cur = await db.execute(sql, args)
    await db.commit()
    return cur


async def current_link():
    """Первый промокод, по которому ещё нет LIMIT одобренных заявок."""
    for i in range(len(LINKS)):
        (done,) = await one("SELECT COUNT(*) FROM apps WHERE link=? AND status='ok'", i)
        if done < LIMIT:
            return i
    return None


async def send_step(msg: Message, photo: str, text: str, markup=None):
    if os.path.exists(photo):
        await msg.answer_photo(FSInputFile(photo))
    await msg.answer(text, reply_markup=markup)


@dp.message(CommandStart())
async def start(m: Message, command: CommandObject):
    ref = None
    if command.args and command.args.isdigit() and int(command.args) != m.from_user.id:
        ref = int(command.args)
    # пригласивший засчитывается только новому пользователю
    await run("INSERT OR IGNORE INTO users(id, ref) VALUES(?,?)", m.from_user.id, ref)
    await run("UPDATE users SET step=NULL WHERE id=?", m.from_user.id)
    await m.answer(
        "👋 Добро пожаловать в бот для заработка и получения подарков!\n\n"
        f"Наш канал с выплатами: {CHANNEL}\nНаши отзывы: {REVIEWS}\n\nЧто хотите получить?",
        reply_markup=MAIN)


@dp.callback_query(F.data == "menu")
async def menu(c: CallbackQuery):
    await run("UPDATE users SET step=NULL WHERE id=?", c.from_user.id)
    await c.message.answer("Что хотите получить?", reply_markup=MAIN)
    await c.answer()


@dp.callback_query(F.data == "ring")
async def ring(c: CallbackQuery):
    await run("UPDATE users SET step=NULL WHERE id=?", c.from_user.id)
    await c.message.answer("Выберите свою страну:", reply_markup=kb(
        ("🇷🇺 Россия", "c:Россия"), ("🇧🇾 Беларусь", "c:Беларусь"), ("⬅️ Назад", "menu")))
    await c.answer()


@dp.callback_query(F.data.startswith("c:"))
async def country(c: CallbackQuery):
    await c.answer()
    uid = c.from_user.id
    if await one("SELECT 1 FROM apps WHERE user_id=? AND status!='no'", uid):
        return await c.message.answer("⚠️ Вы уже участвовали или заявка на проверке.")
    link = await current_link()
    if link is None:
        return await c.message.answer("Места по акции закончились. Следите за каналом!")
    await run("UPDATE users SET link=?, country=?, step=NULL WHERE id=?", link, c.data[2:], uid)
    await send_step(c.message, "skrin1.jpg",
        "💍 Получите 45 дней Яндекс Плюса и подарок в профиль Telegram.\n\n"
        f"1. Перейдите по ссылке:\n{LINKS[link]}\n\n"
        "2. Активируйте промокод\n"
        "3. Заберите 45 дней бесплатного доступа к Яндекс Плюс\n"
        "4. Переходите к следующему шагу для получения кольца.\n\n"
        "❗ После бесплатного периода подписка может стать платной. "
        "Проверьте условия и отключите продление, если оно не нужно.",
        kb(("✅ Я активировал(а)", "done"), ("⬅️ Назад", "ring")))


@dp.callback_query(F.data == "done")
async def done(c: CallbackQuery):
    await run("UPDATE users SET step='proof' WHERE id=?", c.from_user.id)
    await send_step(c.message, "skrin2.jpg",
        "📸 Отправьте одним сообщением:\n"
        "• Скриншот страницы https://plus.yandex.ru/my\n"
        "• В подписи — номер карты и ФИО\n\n"
        "Пример подписи:\n2200 1234 5678 4788\nИванов Иван Иванович\n\n"
        "Данные нужны, чтобы проверить участие (1 человек — 1 раз) и переводить выплаты. "
        "Срок действия, CVV и коды из СМС мы НЕ спрашиваем — никому их не сообщайте.",
        kb(("⬅️ Назад", "ring")))
    await c.answer()


def luhn(num: str) -> bool:
    digits = [int(d) for d in num[::-1]]
    return sum(d if i % 2 == 0 else sum(divmod(d * 2, 10))
               for i, d in enumerate(digits)) % 10 == 0


@dp.message(F.photo)
async def proof(m: Message):
    uid = m.from_user.id
    user = await one("SELECT step, link, country FROM users WHERE id=?", uid)
    if not user or user[0] != "proof":
        return
    match = re.match(r"\s*((?:\d[ -]?){16,19})\s+(\D{5,100})$", m.caption or "")
    card = re.sub(r"\D", "", match[1]) if match else ""
    if not match or not luhn(card):
        return await m.answer("Проверьте подпись: номер карты, затем ФИО. Отправьте фото ещё раз.")
    fio = " ".join(match[2].split()).upper()

    # чужие данные пользователю не показываем
    if await one("SELECT 1 FROM apps WHERE status!='no' AND (user_id=? OR card=? OR fio=?)",
                 uid, card, fio):
        return await m.answer("⚠️ Отказ: данные уже есть в базе!")

    cur = await run("INSERT INTO apps(user_id, card, fio, link) VALUES(?,?,?,?)",
                    uid, card, fio, user[1])
    await run("UPDATE users SET step=NULL WHERE id=?", uid)
    await bot.send_photo(
        ADMIN_ID, m.photo[-1].file_id,
        caption=f"Заявка #{cur.lastrowid}\nID: {uid} @{m.from_user.username}\n"
                f"Страна: {user[2]}\nПромокод №{user[1] + 1}\nКарта: {card}\nФИО: {fio}",
        reply_markup=kb(("✅ Принять", f"a:ok:{cur.lastrowid}"),
                        ("❌ Отклонить", f"a:no:{cur.lastrowid}")))
    await m.answer("✅ Отправлено на проверку админу.")


@dp.callback_query(F.data.startswith("a:"))
async def moderate(c: CallbackQuery):
    if c.from_user.id != ADMIN_ID:
        return await c.answer()
    _, status, app_id = c.data.split(":")
    cur = await run("UPDATE apps SET status=? WHERE id=? AND status='wait'", status, int(app_id))
    if not cur.rowcount:
        return await c.answer("Уже обработано")
    (uid,) = await one("SELECT user_id FROM apps WHERE id=?", int(app_id))
    if status == "ok":
        await bot.send_message(uid, "🎉 Заявка одобрена! Админ отправит вам кольцо.")
        (ref,) = await one("SELECT ref FROM users WHERE id=?", uid)
        if ref and await one("SELECT 1 FROM users WHERE id=?", ref):
            await run("UPDATE users SET balance=balance+? WHERE id=?", REF_BONUS, ref)
            await bot.send_message(ref, f"💰 Друг выполнил задание: +{REF_BONUS}₽")
            (bal, ) = await one("SELECT balance FROM users WHERE id=?", ref)
            last = await one("SELECT card, fio FROM apps WHERE user_id=? AND status='ok'", ref)
            await bot.send_message(ADMIN_ID, f"К выплате {ref}: всего начислено {bal}₽\n"
                                   + (f"{last[0]} {last[1]}" if last else "реквизитов пока нет"))
    else:
        await bot.send_message(uid, "❌ Заявка отклонена. Попробуйте отправить заново: /start")
    await c.message.edit_reply_markup(reply_markup=None)
    await c.answer("Готово")


@dp.callback_query(F.data == "earn")
async def earn(c: CallbackQuery):
    await c.message.answer(
        "❄️ Новогодняя акция! ❄️\n\n"
        f"Приглашайте друзей и получайте по {REF_BONUS}₽ за каждого ☺️\n\n"
        "1. Можете сначала сами выполнить задание: 45 дней Яндекс Плюса и кольцо.\n"
        "2. Возьмите свою ссылку и пригласите друзей.\n"
        f"3. За каждую одобренную активацию — {REF_BONUS}₽. "
        "Для выплаты на карту нужно самому пройти задание.\n\n"
        f"Выплаты: {CHANNEL}\nОтзывы: {REVIEWS}\n\nВсем хорошего заработка! ❄️",
        reply_markup=kb(("✅ Согласен с условиями", "agree"), ("⬅️ Назад", "menu")))
    await c.answer()


@dp.callback_query(F.data == "agree")
async def agree(c: CallbackQuery):
    me = await bot.get_me()
    row = await one("SELECT balance FROM users WHERE id=?", c.from_user.id)
    await c.message.answer(
        f"Ваша ссылка:\nhttps://t.me/{me.username}?start={c.from_user.id}\n\n"
        f"Начислено: {row[0] if row else 0}₽",
        reply_markup=kb(("⬅️ Назад", "menu")))
    await c.answer()


async def main():
    global db
    db = await aiosqlite.connect("bot.db")
    await db.executescript("""
        CREATE TABLE IF NOT EXISTS users(
            id INTEGER PRIMARY KEY, ref INTEGER, step TEXT,
            link INTEGER, country TEXT, balance INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS apps(
            id INTEGER PRIMARY KEY, user_id INTEGER, card TEXT, fio TEXT,
            link INTEGER, status TEXT DEFAULT 'wait');
    """)
    await bot.set_my_commands([BotCommand(command="start", description="Запустить бота")])
    try:
        await dp.start_polling(bot)
    finally:
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
