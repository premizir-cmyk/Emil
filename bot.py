"""
Установка: pip install "aiogram>=3,<4"
Токен: переменная BOT_TOKEN. Запуск: python bot.py
"""
import asyncio
import os
import re
import shutil
import sqlite3

from aiogram import Bot, Dispatcher, Router, F
from aiogram.filters import Command, CommandStart, CommandObject
from aiogram.types import (Message, CallbackQuery, FSInputFile, BotCommand,
                           InlineKeyboardMarkup, InlineKeyboardButton)


# ===== НАСТРОЙКИ =====
TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_IDS = {5785756965, 7605961809}  # владельцы; второй добавлен для теста
# Где лежит база: 1) переменная DB_PATH; 2) папка data рядом с bot.py (постоянное
# хранилище на хостинге); 3) рядом с bot.py.
_dir = os.path.dirname(os.path.abspath(__file__))
if os.getenv("DB_PATH"):
    DB_PATH = os.getenv("DB_PATH")
elif os.path.isdir(os.path.join(_dir, "data")):
    DB_PATH = os.path.join(_dir, "data", "data.db")
    if os.path.exists(os.path.join(_dir, "data.db")) and not os.path.exists(DB_PATH):
        shutil.copy2(os.path.join(_dir, "data.db"), DB_PATH)  # переносим старую базу
else:
    DB_PATH = os.path.join(_dir, "data.db")
os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)
REF_BONUS = 100      # ₽ за одного одобренного друга
LIMITS = [20, 20, 7]  # одобренных заявок на 1-й, 2-й и 3-й промокод (меняйте здесь)
REVIEWS = ""         # ссылка на отзывы; пустая строка скрывает её
BASE = ("https://plus.yandex.ru/action/gift/45_perf?utm_source=DI&utm_medium=paid_performance"
        "&utm_content=goal-PL&utm_campaign=MSCAMP-1259")
LINKS = [
    BASE + "&promocode=2E483E7LMA&erid=MvGzQC9JbZnS6fV7CYXYQCzv&clid=15448513",
    BASE + "&promocode=D49ZWMYB4P&erid=MvGzQC9JbZnS6fV7CY5HqbAb&clid=15559667",
    BASE + "&promocode=EMOSM&erid=MvGzQC9JbZnS6fV7CXjqd1wM&clid=15585778",
]


# ===== БАЗА =====
SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY, username TEXT, ref INTEGER, step TEXT,
  link INTEGER, country TEXT, card TEXT, fio TEXT);
CREATE TABLE IF NOT EXISTS apps(
  id INTEGER PRIMARY KEY, user_id INTEGER, link INTEGER, country TEXT, card TEXT,
  fio TEXT, photo TEXT, status TEXT DEFAULT 'wait', paid INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS rewards(
  id INTEGER PRIMARY KEY, referrer INTEGER, referred INTEGER UNIQUE,
  amount INTEGER, paid INTEGER DEFAULT 0);
"""


def connect():
    global con
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)


connect()


def q(sql, *args):
    return con.execute(sql, args).fetchall()


def one(sql, *args):
    return con.execute(sql, args).fetchone()


def run(sql, *args):
    with con:
        return con.execute(sql, args)


def user(uid):
    return one("SELECT * FROM users WHERE id=?", uid)


def touch(uid, username, ref=None):
    """Реферер закрепляется только при первом входе и только если он есть в боте."""
    if user(uid):
        run("UPDATE users SET username=?, step=NULL WHERE id=?", username, uid)
        return
    if ref == uid or not (ref and user(ref)):
        ref = None
    run("INSERT INTO users(id, username, ref) VALUES(?,?,?)", uid, username, ref)


def has_app(uid):
    return bool(one("SELECT 1 FROM apps WHERE user_id=? AND status!='no'", uid))


def active_link():
    for i in range(len(LINKS)):
        if one("SELECT COUNT(*) FROM apps WHERE link=? AND status='ok'", i)[0] < LIMITS[i]:
            return i
    return None


def submit(uid, card, fio, photo):
    u = user(uid)
    if one("SELECT 1 FROM apps WHERE status!='no' AND (user_id=? OR card=? OR fio=?)",
           uid, card, fio):
        return None
    app_id = run("INSERT INTO apps(user_id, link, country, card, fio, photo) "
                 "VALUES(?,?,?,?,?,?)", uid, u["link"], u["country"], card, fio, photo).lastrowid
    run("UPDATE users SET card=?, fio=?, step=NULL WHERE id=?", card, fio, uid)
    return app_id


def next_pending():
    return one("SELECT a.*, u.username, u.ref FROM apps a JOIN users u ON u.id=a.user_id "
               "WHERE status='wait' ORDER BY a.id LIMIT 1")


def decide(app_id, ok):
    """Возвращает (user_id, реферер с начислением или None); None, если уже обработана."""
    with con:
        app = one("SELECT * FROM apps WHERE id=? AND status='wait'", app_id)
        if not app:
            return None
        con.execute("UPDATE apps SET status=? WHERE id=?", ("ok" if ok else "no", app_id))
        ref = user(app["user_id"])["ref"]
        rewarded = None
        # не платим, если «друг» указал карту самого пригласившего
        if ok and ref and user(ref)["card"] != app["card"]:
            cur = con.execute("INSERT OR IGNORE INTO rewards(referrer, referred, amount) "
                              "VALUES(?,?,?)", (ref, app["user_id"], REF_BONUS))
            rewarded = ref if cur.rowcount else None
    return app["user_id"], rewarded


def stats(uid):
    r = one("SELECT COUNT(*) n, COALESCE(SUM(amount),0) total, "
            "COALESCE(SUM(amount*(1-paid)),0) due FROM rewards WHERE referrer=?", uid)
    return r["n"], r["total"], r["due"]


def due_users():
    """Кому что-то должны: ракету или реферальные деньги."""
    return q("SELECT * FROM users WHERE id IN ("
             "SELECT user_id FROM apps WHERE status='ok' AND paid=0 "
             "UNION SELECT referrer FROM rewards WHERE paid=0) ORDER BY id LIMIT 50")


def due_info(uid):
    ring = one("SELECT id FROM apps WHERE user_id=? AND status='ok' AND paid=0", uid)
    r = one("SELECT COALESCE(MAX(id),0) last, COALESCE(SUM(amount),0) money "
            "FROM rewards WHERE referrer=? AND paid=0", uid)
    return (ring["id"] if ring else 0), r["last"], r["money"]


def pay(uid, app_id, last_reward):
    """Закрывает только то, что админ видел в карточке."""
    with con:
        a = con.execute("UPDATE apps SET paid=1 WHERE id=? AND user_id=? AND paid=0",
                        (app_id, uid)).rowcount
        b = con.execute("UPDATE rewards SET paid=1 WHERE referrer=? AND id<=? AND paid=0",
                        (uid, last_reward)).rowcount
    return a + b > 0


# ===== ОБЩЕЕ =====
def kb(*rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data=d)] for t, d in rows])


def parse_requisites(text):
    """'номер карты + ФИО' -> (card, fio) или None."""
    m = re.match(r"\s*((?:\d[ -]?){16,19})\s+(\D{5,100})$", text or "")
    if not m:
        return None
    card = re.sub(r"\D", "", m[1])
    total = sum(int(d) if i % 2 == 0 else sum(divmod(int(d) * 2, 10))
                for i, d in enumerate(card[::-1]))  # проверка Луна
    return (card, " ".join(m[2].split()).upper()) if total % 10 == 0 else None


async def safe_send(bot, chat_id, text, **kw):
    try:
        await bot.send_message(chat_id, text, **kw)
    except Exception as e:  # пользователь мог заблокировать бота
        print("Не доставлено", chat_id, e)


# ===== ПОЛЬЗОВАТЕЛЬ =====
user_router = Router()
user_router.message.filter(F.chat.type == "private")
MAIN = kb(("🚀 Ракета в подарок", "ring"), ("💰 Заработок за друзей", "earn"))
EXAMPLE = "2200 1234 5678 4788\nИванов Иван Иванович"
SAFE = "Срок действия, CVV и коды из СМС мы НЕ спрашиваем."


def enter(c: CallbackQuery, step=None):
    touch(c.from_user.id, c.from_user.username)
    run("UPDATE users SET step=? WHERE id=?", step, c.from_user.id)


async def say(c: CallbackQuery, text, markup=None, photo=None):
    if photo and os.path.exists(photo):
        await c.message.answer_photo(FSInputFile(photo))
    await c.message.answer(text, reply_markup=markup)
    await c.answer()


@user_router.message(CommandStart())
async def start(m: Message, command: CommandObject):
    arg = command.args or ""
    touch(m.from_user.id, m.from_user.username, int(arg) if arg.isdecimal() else None)
    text = "👋 Добро пожаловать в бот для заработка и получения подарков!\n\n"
    if REVIEWS:
        text += f"Наши отзывы: {REVIEWS}\n\n"
    await m.answer(text + "Что хотите получить?", reply_markup=MAIN)


@user_router.callback_query(F.data == "menu")
async def menu(c: CallbackQuery):
    enter(c)
    await say(c, "Что хотите получить?", MAIN)


@user_router.callback_query(F.data == "ring")
async def ring(c: CallbackQuery):
    enter(c)
    await say(c, "Выберите свою страну:", kb(
        ("🇷🇺 Россия", "c:Россия"), ("🇧🇾 Беларусь", "c:Беларусь"), ("⬅️ Назад", "menu")))


@user_router.callback_query(F.data.startswith("c:"))
async def country(c: CallbackQuery):
    enter(c)
    if has_app(c.from_user.id):
        return await say(c, "⚠️ Вы уже участвовали или ваша заявка на проверке. "
                         "Повторно пройти акцию нельзя.\n\nНо можно пригласить друзей: "
                         f"за каждого одобренного друга {REF_BONUS}₽. Друг проходит акцию сам, "
                         "со своего телефона и своей картой.",
                         kb(("🔗 Получить мою ссылку", "agree"), ("⬅️ Назад", "menu")))
    link = active_link()
    if link is None:
        return await say(c, "Места по акции закончились.", MAIN)
    run("UPDATE users SET link=?, country=? WHERE id=?", link, c.data[2:], c.from_user.id)
    await say(c, "🚀 Получите 45 дней Яндекс Плюса и подарок в профиль Telegram.\n\n"
              f"1. Перейдите по ссылке:\n{LINKS[link]}\n\n"
              "2. Активируйте промокод\n3. Заберите 45 дней Яндекс Плюса\n"
              "4. Переходите к следующему шагу для получения ракеты.\n\n"
              "❗ После бесплатного периода подписка может стать платной. "
              "Отключите продление, если оно не нужно.",
              kb(("✅ Я активировал(а)", "done"), ("⬅️ Назад", "ring")), "skrin1.jpg")


@user_router.callback_query(F.data == "done")
async def done(c: CallbackQuery):
    u = user(c.from_user.id)
    if not u or u["link"] is None:
        return await say(c, "Сначала выберите страну.", MAIN)
    enter(c, "proof")
    text = ("📸 <b>Отправьте одним сообщением:</b>\n"
            "• Скриншот страницы подписки\nhttps://plus.yandex.ru/my?from=\n"
            "• В подписи к скриншоту — номер вашей карты и ФИО её владельца\n\n"
            "❗ ФИО пишите именно владельца карты. Участвовать можно один раз: "
            "каждый участник — отдельный человек со своей картой и своим телефоном.\n\n"
            f"<i>Пример подписи:</i>\n<code>{EXAMPLE}</code>\n\n"
            "<blockquote>Эти данные нужны, чтобы проверить, участвовали ли вы раньше "
            "(1 человек — только один раз), и для выплат. "
            f"{SAFE}</blockquote>")
    back = kb(("⬅️ Назад", "ring"))
    if os.path.exists("skrin2.jpg"):  # картинка и текст одним сообщением
        await c.message.answer_photo(FSInputFile("skrin2.jpg"), caption=text,
                                     parse_mode="HTML", reply_markup=back)
    else:
        await c.message.answer(text, parse_mode="HTML", reply_markup=back)
    await c.answer()


@user_router.message(F.photo)
async def proof(m: Message, bot: Bot):
    u = user(m.from_user.id)
    if not u or u["step"] != "proof":
        return
    data = parse_requisites(m.caption)
    if not data:
        return await m.answer("Проверьте подпись (номер карты, затем ФИО) и отправьте ещё раз.")
    app_id = submit(u["id"], *data, m.photo[-1].file_id)
    if not app_id:
        return await m.answer("⚠️ Отказ: данные уже есть в базе!")
    await m.answer("✅ Отправлено на проверку админу.")
    for admin_id in ADMIN_IDS:
        await safe_send(bot, admin_id, f"🔔 Новая заявка #{app_id}",
                        reply_markup=kb(("📥 Открыть очередь", "adm:queue")))


@user_router.callback_query(F.data == "earn")
async def earn(c: CallbackQuery):
    enter(c)
    await say(c, f"❄️ Новогодняя акция!\n\nПолучайте {REF_BONUS}₽ за каждого друга, "
              "чья заявка одобрена.\n\n1. Возьмите свою ссылку.\n2. Пригласите друзей.\n"
              "3. Укажите реквизиты для выплаты.",
              kb(("✅ Согласен с условиями", "agree"), ("⬅️ Назад", "menu")))


@user_router.callback_query(F.data == "agree")
async def agree(c: CallbackQuery, bot: Bot):
    enter(c)
    me = await bot.get_me()
    n, total, due = stats(c.from_user.id)
    await say(c, f"Ваша ссылка:\nhttps://t.me/{me.username}?start={c.from_user.id}\n\n"
              f"Одобрено друзей: {n}\nНачислено всего: {total}₽\nК выплате: {due}₽",
              kb(("💳 Реквизиты для выплаты", "req"), ("⬅️ Назад", "menu")))


@user_router.callback_query(F.data == "req")
async def req(c: CallbackQuery):
    enter(c, "req")
    await say(c, f"Отправьте номер своей карты и ФИО её владельца:\n{EXAMPLE}\n\n{SAFE}",
              kb(("⬅️ Назад", "menu")))


@user_router.message(F.text)
async def requisites(m: Message):
    u = user(m.from_user.id)
    if not u or u["step"] != "req":
        return await m.answer("Выберите действие:", reply_markup=MAIN)
    data = parse_requisites(m.text)
    if not data:
        return await m.answer("Не получилось прочитать. Сначала номер карты, затем ФИО.")
    run("UPDATE users SET card=?, fio=?, step=NULL WHERE id=?", *data, u["id"])
    await m.answer("✅ Реквизиты сохранены.", reply_markup=MAIN)


# ===== АДМИН =====
admin_router = Router()
admin_router.message.filter(F.from_user.id.in_(ADMIN_IDS), F.chat.type == "private")
admin_router.callback_query.filter(F.from_user.id.in_(ADMIN_IDS))
MENU = kb(("📥 Заявки на проверку", "adm:queue"), ("✅ Одобренные", "adm:due"),
          ("📊 Статистика", "adm:stats"))


def name(u, uid):
    return f"@{u['username']}" if u["username"] else f"ID {uid}"


@admin_router.message(Command("backup"))
async def backup(m: Message):
    """Присылает копию базы файлом. Храните её: хостинг может стереть data.db."""
    path = "backup.db"
    dst = sqlite3.connect(path)
    con.backup(dst)
    dst.close()
    await m.answer_document(FSInputFile(path, filename="data.db"),
                            caption="Копия базы. Чтобы восстановить, отправьте этот файл боту.")
    os.remove(path)


def valid_db(path):
    try:
        c = sqlite3.connect(path)
        c.execute("SELECT COUNT(*) FROM users").fetchone()
        c.execute("SELECT COUNT(*) FROM apps").fetchone()
        c.execute("SELECT COUNT(*) FROM rewards").fetchone()
        c.close()
        return True
    except Exception:
        return False


@admin_router.message(F.document.file_name.endswith(".db"))
async def restore(m: Message, bot: Bot):
    """Владелец присылает файл копии: база заменяется ею."""
    tmp = DB_PATH + ".restore"
    await bot.download(m.document, destination=tmp)
    if not valid_db(tmp):
        os.remove(tmp)
        return await m.answer("❌ Это не файл базы этого бота, не восстановил.")
    con.close()
    os.replace(tmp, DB_PATH)
    connect()
    await m.answer(f"✅ База восстановлена. Зашли в бота: {one('SELECT COUNT(*) FROM users')[0]}.")


@admin_router.message(Command("reset"))
async def reset_test(m: Message):
    """Только для тестов: владелец стирает СВОИ заявки и проходит путь заново."""
    uid = m.from_user.id
    run("DELETE FROM rewards WHERE referred=?", uid)
    run("DELETE FROM apps WHERE user_id=?", uid)
    run("UPDATE users SET step=NULL, link=NULL, card=NULL, fio=NULL WHERE id=?", uid)
    await m.answer("Ваши тестовые данные удалены. Нажмите /start.")


@admin_router.message(Command("admin"))
async def panel(m: Message):
    await m.answer("Админ-панель", reply_markup=MENU)


async def show_next(bot: Bot, admin_id: int):
    a = next_pending()
    if not a:
        return await bot.send_message(admin_id, "Очередь пуста.", reply_markup=MENU)
    await bot.send_photo(
        admin_id, a["photo"],
        caption=f"Заявка #{a['id']}\n{name(a, a['user_id'])}\n"
                f"Промокод №{a['link'] + 1}\n"
                f"Карта: {a['card']}\nФИО: {a['fio']}\nПригласил: {a['ref'] or '—'}",
        reply_markup=kb(("✅ Принять", f"adm:ok:{a['id']}"),
                        ("❌ Отклонить", f"adm:no:{a['id']}")))


@admin_router.callback_query(F.data == "adm:queue")
async def queue(c: CallbackQuery, bot: Bot):
    rejecting.pop(c.from_user.id, None)
    await c.answer()
    await show_next(bot, c.from_user.id)


rejecting = {}  # id админа -> номер заявки, по которой он пишет причину


async def finish(bot: Bot, admin_id: int, app_id: int, ok: bool, reason: str = ""):
    result = decide(app_id, ok)
    if not result:
        await bot.send_message(admin_id, "Эта заявка уже обработана.")
    else:
        uid, ref = result
        if ok:
            text = "🎉 Заявка одобрена! Админ отправит вам ракету."
        else:
            text = "❌ Заявка отклонена."
            if reason:
                text += f"\nПричина: {reason}"
            text += "\n\nИсправьте и попробуйте снова: /start"
        await safe_send(bot, uid, text)
        if ref:
            await safe_send(bot, ref, f"💰 Друг выполнил задание: +{REF_BONUS}₽")
    await show_next(bot, admin_id)


@admin_router.callback_query(F.data.startswith(("adm:ok:", "adm:no:")))
async def moderate(c: CallbackQuery, bot: Bot):
    _, action, app_id = c.data.split(":")
    await c.answer()
    if action == "no":
        rejecting[c.from_user.id] = int(app_id)
        return await c.message.answer(
            f"Напишите причину отказа по заявке #{app_id}:",
            reply_markup=kb(("Без причины", f"adm:skip:{app_id}"), ("Отмена", "adm:queue")))
    rejecting.pop(c.from_user.id, None)
    await c.message.edit_reply_markup(reply_markup=None)
    await finish(bot, c.from_user.id, int(app_id), True)


@admin_router.callback_query(F.data.startswith("adm:skip:"))
async def skip_reason(c: CallbackQuery, bot: Bot):
    rejecting.pop(c.from_user.id, None)
    await c.answer()
    await c.message.edit_reply_markup(reply_markup=None)
    await finish(bot, c.from_user.id, int(c.data.split(":")[2]), False)


@admin_router.message(F.text, ~F.text.startswith("/"),
                      F.from_user.id.func(lambda uid: uid in rejecting))
async def reason_text(m: Message, bot: Bot):
    app_id = rejecting.pop(m.from_user.id)
    await finish(bot, m.from_user.id, app_id, False, m.text[:1000])


def stats_text():
    n_users = one("SELECT COUNT(*) FROM users")[0]
    st = {r["status"]: r["n"] for r in q("SELECT status, COUNT(*) n FROM apps GROUP BY status")}
    rw = one("SELECT COUNT(*) n, COALESCE(SUM(amount),0) total, "
             "COALESCE(SUM(amount*(1-paid)),0) due FROM rewards")
    lines = [f"📊 Статистика\n\nЗашли в бота: {n_users}",
             f"Заявок: на проверке {st.get('wait', 0)}, принято {st.get('ok', 0)}, "
             f"отклонено {st.get('no', 0)}", "", "Промокоды (принято / лимит):"]
    for i in range(len(LINKS)):
        done = one("SELECT COUNT(*) FROM apps WHERE link=? AND status='ok'", i)[0]
        lines.append(f"№{i + 1}: {done} / {LIMITS[i]}")
    lines += ["", f"Приглашённых и принятых: {rw['n']}",
              f"Начислено рефералам: {rw['total']}₽, к выплате: {rw['due']}₽"]
    return "\n".join(lines)


@admin_router.callback_query(F.data == "adm:stats")
async def stats_view(c: CallbackQuery):
    await c.message.answer(stats_text(), reply_markup=MENU)
    await c.answer()


@admin_router.callback_query(F.data == "adm:due")
async def due(c: CallbackQuery):
    users = due_users()
    rows = [(name(u, u["id"]), f"adm:user:{u['id']}") for u in users]
    await c.message.answer("Одобренные:" if rows else "Список пуст.",
                           reply_markup=kb(*rows) if rows else MENU)
    await c.answer()


@admin_router.callback_query(F.data.startswith("adm:user:"))
async def card(c: CallbackQuery):
    uid = int(c.data.split(":")[2])
    u = user(uid)
    ring, last, money = due_info(uid)
    n, total, _ = stats(uid)
    await c.message.answer(
        f"{name(u, uid)}\nСвязь: tg://user?id={uid}\n"
        f"Карта: {u['card'] or 'не указана'}\nФИО: {u['fio'] or '—'}\n\n"
        f"Ракета: {'нужно отправить' if ring else '—'}\nК выплате: {money}₽\n"
        f"Друзей одобрено: {n}, начислено всего: {total}₽",
        reply_markup=kb(("💸 Выплачено", f"adm:pay:{uid}:{ring}:{last}"),
                        ("⬅️ К списку", "adm:due")))
    await c.answer()


@admin_router.callback_query(F.data.startswith("adm:pay:"))
async def paid(c: CallbackQuery, bot: Bot):
    uid, ring, last = map(int, c.data.split(":")[2:])
    ok = pay(uid, ring, last)
    await c.answer("Перенесено в архив" if ok else "Уже отмечено")
    await c.message.edit_reply_markup(reply_markup=kb(("⬅️ К списку", "adm:due")))
    if ok:
        await safe_send(bot, uid, "✅ Админ отметил вашу выплату.")


# ===== ЗАПУСК =====
async def main():
    print("База данных:", DB_PATH)
    bot = Bot(TOKEN)
    dp = Dispatcher()
    dp.include_routers(admin_router, user_router)
    await bot.set_my_commands([BotCommand(command="start", description="Запустить бота")])
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
