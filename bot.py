"""
Установка: pip install "aiogram>=3,<4"
Токен: переменная BOT_TOKEN. Запуск: python bot.py
"""
import asyncio
import difflib
import html
import io
import os
import re
import shutil
import sqlite3
from datetime import datetime, timedelta, timezone

from aiogram import Bot, Dispatcher, Router, F
from aiogram.filters import Command, CommandStart, CommandObject
from aiogram.types import (Message, CallbackQuery, FSInputFile, BotCommand, BotCommandScopeChat,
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
MANAGER_RATE = 100   # ₽ менеджеру за одну одобренную заявку
CRYPTO_BONUS = 100   # ₽ награда «в CryptoBot» (платите вручную)
WITHDRAW_MIN = 500   # минимальная сумма вывода на карту
REF_BONUS = 50       # ₽ пригласившему за одного одобренного друга
REF_FORCE_RING = True  # приглашённый по ссылке получает только ракету (False — выбор награды)
REWARDS = {"ring": "🚀 Ракета", "crypto": f"💰 {CRYPTO_BONUS}₽ CryptoBot"}
LIMITS = [20, 20]    # одобренных заявок в сутки на 1-й и 2-й промокод (общий лимит на всех)
TZ = timezone(timedelta(hours=3))  # лимиты сбрасываются в 00:00 по Москве
REVIEWS = "https://t.me/YPluspartnerr"   # канал с отзывами; пустая строка скрывает строку
PAYOUTS = "https://t.me/Epluspartner"    # канал с выплатами; пустая строка скрывает строку
BASE = ("https://plus.yandex.ru/action/gift/45_perf?utm_source=DI&utm_medium=paid_performance"
        "&utm_content=goal-PL&utm_campaign=MSCAMP-1259")
LINKS = [
    BASE + "&promocode=2E483E7LMA&erid=MvGzQC9JbZnS6fV7CYXYQCzv&clid=15448513",
    BASE + "&promocode=D49ZWMYB4P&erid=MvGzQC9JbZnS6fV7CY5HqbAb&clid=15559667",
]


# ===== БАЗА =====
SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY, username TEXT, ref INTEGER, step TEXT,
  link INTEGER, country TEXT, card TEXT, fio TEXT);
CREATE TABLE IF NOT EXISTS apps(
  id INTEGER PRIMARY KEY, user_id INTEGER, link INTEGER, country TEXT, card TEXT,
  fio TEXT, photo TEXT, status TEXT DEFAULT 'wait', paid INTEGER DEFAULT 0,
  manager INTEGER, reward TEXT, day TEXT);
CREATE TABLE IF NOT EXISTS rewards(
  id INTEGER PRIMARY KEY, referrer INTEGER, referred INTEGER UNIQUE,
  amount INTEGER, paid INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS known(
  id INTEGER PRIMARY KEY, card TEXT, fio TEXT);
CREATE INDEX IF NOT EXISTS known_card ON known(card);
CREATE TABLE IF NOT EXISTS managers(
  id INTEGER PRIMARY KEY, link INTEGER, requested INTEGER DEFAULT 0, own INTEGER DEFAULT 0);
"""


def connect():
    global con
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    # старая база: добавляем колонки manager (менеджеры) и reward (выбор награды)
    cols = [r["name"] for r in con.execute("PRAGMA table_info(apps)")]
    for col, kind in (("manager", "INTEGER"), ("reward", "TEXT"), ("day", "TEXT")):
        if col not in cols:
            con.execute(f"ALTER TABLE apps ADD COLUMN {col} {kind}")
    if "own" not in [r["name"] for r in con.execute("PRAGMA table_info(managers)")]:
        con.execute("ALTER TABLE managers ADD COLUMN own INTEGER DEFAULT 0")
        con.execute("UPDATE managers SET own=1")  # прежние менеджеры уже пользовались кабинетом
    con.commit()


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
    """Реферер закрепляется только при первом входе и только если он есть среди менеджеров."""
    if user(uid):
        run("UPDATE users SET username=?, step=NULL WHERE id=?", username, uid)
        return
    if ref == uid or not (ref and manager(ref)):
        ref = None
    run("INSERT INTO users(id, username, ref) VALUES(?,?,?)", uid, username, ref)


def manager(uid):
    return one("SELECT * FROM managers WHERE id=?", uid)


def has_app(uid):
    """Участвовал ли человек сам (заявки, загруженные как менеджер, не считаются)."""
    return bool(one("SELECT 1 FROM apps WHERE user_id=? AND manager IS NULL "
                    "AND status!='no'", uid))


def today():
    return datetime.now(TZ).strftime("%Y-%m-%d")


def approved(i):
    """Одобрено по промокоду сегодня (в 00:00 счётчик начинается заново)."""
    return one("SELECT COUNT(*) FROM apps WHERE link=? AND status='ok' AND day=?",
               i, today())[0]


def exhausted(i):
    return i >= len(LINKS) or approved(i) >= LIMITS[i]


def places_left(i):
    return max(LIMITS[i] - approved(i), 0)


def active_link():
    for i in range(len(LINKS)):
        if not exhausted(i):
            return i
    return None


def norm_fio(fio):
    """Фамилия и имя (первые два слова), без регистра; ё = е."""
    return " ".join((fio or "").upper().replace("Ё", "Е").split()[:2])


def same_person(a, b):
    """Одно и то же ФИО: без отчества, с опечатками (порог 0.88), с перестановкой слов."""
    a, b = norm_fio(a), norm_fio(b)
    if not a or not b or 2 * min(len(a), len(b)) / (len(a) + len(b)) < 0.88:
        return False
    a_rev = " ".join(reversed(a.split()))
    return max(difflib.SequenceMatcher(None, a, b).ratio(),
               difflib.SequenceMatcher(None, a_rev, b).ratio()) >= 0.88


def duplicate(card, fio, uid=None):
    """Есть ли уже такая карта или похожее ФИО: в загруженной базе или среди заявок."""
    if one("SELECT 1 FROM known WHERE card=?", card):
        return True
    for r in q("SELECT fio FROM known WHERE fio IS NOT NULL"):
        if same_person(r["fio"], fio):
            return True
    for r in q("SELECT card, fio, user_id, manager FROM apps WHERE status!='no'"):
        if r["card"] == card or same_person(r["fio"], fio):
            return True
        if uid and r["manager"] is None and r["user_id"] == uid:
            return True
    return False


def submit(uid, card, fio, photo, reward="ring"):
    """Личная заявка пользователя (ракета или 100₽ в CryptoBot)."""
    u = user(uid)
    if duplicate(card, fio, uid):
        return None
    app_id = run("INSERT INTO apps(user_id, link, country, card, fio, photo, reward) "
                 "VALUES(?,?,?,?,?,?,?)", uid, u["link"], u["country"], card, fio, photo,
                 reward).lastrowid
    run("UPDATE users SET card=?, fio=?, step=NULL WHERE id=?", card, fio, uid)
    return app_id


def submit_manager(mid, link, card, fio, photo):
    """Заявка, которую менеджер загрузил за другого человека."""
    if duplicate(card, fio):
        return None
    return run("INSERT INTO apps(user_id, link, card, fio, photo, manager) "
               "VALUES(?,?,?,?,?,?)", mid, link, card, fio, photo, mid).lastrowid


def scope(mid):
    """mid=0 — личные заявки пользователей, иначе заявки конкретного менеджера."""
    return ("a.manager IS NULL", ()) if not mid else ("a.manager=?", (mid,))


def next_pending(mid=0):
    cond, args = scope(mid)
    return one("SELECT a.*, u.username, u.ref FROM apps a JOIN users u ON u.id=a.user_id "
               "WHERE a.status='wait' AND " + cond + " ORDER BY a.id LIMIT 1", *args)


def decide(app_id, ok):
    """(заявка, реферер с начислением или None); None, если заявка уже обработана."""
    with con:
        app = one("SELECT * FROM apps WHERE id=? AND status='wait'", app_id)
        if not app:
            return None
        con.execute("UPDATE apps SET status=?, day=? WHERE id=?",
                    ("ok" if ok else "no", today(), app_id))
        rewarded = None
        ref = None if app["manager"] else user(app["user_id"])["ref"]
        if ok and ref and manager(ref):
            # не платим, если «друг» указал карту самого пригласившего
            own = (one("SELECT 1 FROM users WHERE id=? AND card=?", ref, app["card"])
                   or one("SELECT 1 FROM apps WHERE user_id=? AND card=?", ref, app["card"]))
            if not own:
                cur = con.execute("INSERT OR IGNORE INTO rewards(referrer, referred, amount) "
                                  "VALUES(?,?,?)", (ref, app["user_id"], REF_BONUS))
                rewarded = ref if cur.rowcount else None
    return app, rewarded


def mstats(uid):
    """(одобрено, на проверке, отклонено, не выплачено) по заявкам менеджера."""
    r = one("SELECT COALESCE(SUM(status='ok'),0) n_ok, COALESCE(SUM(status='wait'),0) n_wait, "
            "COALESCE(SUM(status='no'),0) n_no, "
            "COALESCE(SUM(status='ok' AND paid=0),0) n_due FROM apps WHERE manager=?", uid)
    return r["n_ok"], r["n_wait"], r["n_no"], r["n_due"]


def ref_stats(uid):
    """(одобрено друзей, начислено всего, к выплате ₽, друзей к выплате)."""
    r = one("SELECT COUNT(*) n, COALESCE(SUM(amount),0) total, "
            "COALESCE(SUM(amount*(1-paid)),0) due, COALESCE(SUM(1-paid),0) due_n "
            "FROM rewards WHERE referrer=?", uid)
    return r["n"], r["total"], r["due"], r["due_n"]


def friends_wait(uid):
    """Заявки приглашённых друзей, ещё не проверенные."""
    return one("SELECT COUNT(*) FROM apps a JOIN users u ON u.id=a.user_id "
               "WHERE u.ref=? AND a.manager IS NULL AND a.status='wait'", uid)[0]


def manager_rows():
    return q("SELECT m.id, m.link, m.requested, u.username, "
             "COALESCE(SUM(a.status='ok'),0) n_ok, COALESCE(SUM(a.status='wait'),0) n_wait, "
             "COALESCE(SUM(a.status='ok' AND a.paid=0),0) n_due, "
             "(SELECT COUNT(*) FROM rewards r WHERE r.referrer=m.id) ref_n, "
             "(SELECT COALESCE(SUM(r.amount*(1-r.paid)),0) FROM rewards r "
             "WHERE r.referrer=m.id) ref_due "
             "FROM managers m JOIN users u ON u.id=m.id "
             "LEFT JOIN apps a ON a.manager=m.id GROUP BY m.id ORDER BY m.id")


def pay_manager(mid, expected):
    """Закрывает выплату (заявки + друзья), только если сумма совпадает с увиденной админом."""
    with con:
        n_due = con.execute("SELECT COUNT(*) FROM apps WHERE manager=? AND status='ok' "
                            "AND paid=0", (mid,)).fetchone()[0]
        ref_due = con.execute("SELECT COALESCE(SUM(amount),0) FROM rewards "
                              "WHERE referrer=? AND paid=0", (mid,)).fetchone()[0]
        total = n_due * MANAGER_RATE + ref_due
        if total == 0 or total != expected:
            return None
        con.execute("UPDATE apps SET paid=1 WHERE manager=? AND status='ok' AND paid=0", (mid,))
        con.execute("UPDATE rewards SET paid=1 WHERE referrer=? AND paid=0", (mid,))
        con.execute("UPDATE managers SET requested=0 WHERE id=?", (mid,))
    return total


def due_users(kind="ring"):
    """Кому нужно выплатить награду (личные заявки): kind = ring или crypto."""
    return q("SELECT * FROM users WHERE id IN ("
             "SELECT user_id FROM apps WHERE manager IS NULL AND status='ok' AND paid=0 "
             "AND COALESCE(reward,'ring')=?) ORDER BY id LIMIT 50", kind)


def due_info(uid):
    """(номер заявки, награда) невыплаченной личной заявки или None."""
    r = one("SELECT id, reward FROM apps WHERE user_id=? AND manager IS NULL "
            "AND status='ok' AND paid=0", uid)
    return (r["id"], r["reward"] or "ring") if r else None


def pay(uid, app_id):
    return run("UPDATE apps SET paid=1 WHERE id=? AND user_id=? AND manager IS NULL "
               "AND paid=0", app_id, uid).rowcount > 0


# ===== ОБЩЕЕ =====
def kb(*rows):
    """Кнопки по одной в ряд; если вторым значением ссылка (http...), кнопка открывает её."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, url=d) if d.startswith("http")
         else InlineKeyboardButton(text=t, callback_data=d)] for t, d in rows])


def name(u, uid):
    return f"@{u['username']}" if u and u["username"] else f"ID {uid}"


def mention(u, uid):
    """@username или кликабельная ссылка на аккаунт (по одному ID человека не найти)."""
    if u and u["username"]:
        return f"@{u['username']}"
    return f'<a href="tg://user?id={uid}">ID {uid} (открыть профиль)</a>'


def label(reward):
    return REWARDS.get(reward or "ring", REWARDS["ring"])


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


async def rotate_promos(bot):
    """Выдаёт менеджерам следующий промокод, если текущий выработан,
    и возвращает первый свободный после сброса лимитов в 00:00."""
    target = active_link()
    for m in q("SELECT * FROM managers WHERE own=1"):
        cur = m["link"]
        if (cur is not None and not exhausted(cur)
                and not (target is not None and target < cur)):
            continue
        if target == cur:
            continue
        run("UPDATE managers SET link=? WHERE id=?", target, m["id"])
        if cur is None:
            text = ""
        elif cur >= len(LINKS):
            text = f"ℹ️ Промокод №{cur + 1} больше не действует.\n\n"
        elif exhausted(cur):
            text = f"⚠️ Промокод №{cur + 1} полностью использован.\n\n"
        else:
            text = "🔄 Новый день: лимиты промокодов обновлены.\n\n"
        if target is None:
            text += "Свободных промокодов больше нет."
        else:
            text += f"Ваш промокод №{target + 1}:\n{LINKS[target]}"
        await safe_send(bot, m["id"], text)


async def midnight_loop(bot):
    """Каждую ночь в 00:00 лимиты обнуляются сами; здесь рассылаем менеджерам промокоды."""
    while True:
        now = datetime.now(TZ)
        nxt = (now + timedelta(days=1)).replace(hour=0, minute=0, second=5, microsecond=0)
        await asyncio.sleep((nxt - now).total_seconds())
        try:
            await rotate_promos(bot)
        except Exception as e:
            print("Ошибка ночного сброса", e)


# ===== ПОЛЬЗОВАТЕЛЬ =====
user_router = Router()
user_router.message.filter(F.chat.type == "private")
MAIN = kb(("🚀 Ракета (50₽) или 100₽", "ring"), ("💰 Заработок за друзей", "earn"))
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


def commands(admin=False):
    cmds = [BotCommand(command="start", description="Запустить бота")]
    if admin:
        cmds.append(BotCommand(command="admin", description="Админ-панель"))
        cmds.append(BotCommand(command="import", description="Загрузить базу участников"))
    return cmds


@user_router.message(CommandStart())
async def start(m: Message, command: CommandObject, bot: Bot):
    arg = command.args or ""
    touch(m.from_user.id, m.from_user.username, int(arg) if arg.isdecimal() else None)
    if m.from_user.id in ADMIN_IDS:  # админу в меню добавляется /admin
        try:
            await bot.set_my_commands(commands(True),
                                      scope=BotCommandScopeChat(chat_id=m.chat.id))
        except Exception as e:
            print("Команды админа не заданы", e)
    text = "👋 Добро пожаловать в бот для заработка и получения подарков!\n\n"
    if PAYOUTS:
        text += f"💸 Выплаты: {PAYOUTS}\n"
    if REVIEWS:
        text += f"⭐ Отзывы: {REVIEWS}\n"
    if PAYOUTS or REVIEWS:
        text += "\n"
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
                         "Повторно пройти акцию нельзя.\n\nНо можно зарабатывать на друзьях: "
                         f"{REF_BONUS}₽ за приглашённого или {MANAGER_RATE}₽ за внесённую заявку.",
                         kb(("💰 Заработок за друзей", "earn"), ("⬅️ Назад", "menu")))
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
    if not u or u["link"] is None or u["link"] >= len(LINKS):
        return await say(c, "Сначала выберите страну.", MAIN)
    if u["ref"] and REF_FORCE_RING:  # пришёл по приглашению: награда — ракета
        return await ask_proof(c, "ring", "ring", "🎁 Вы пришли по приглашению: вам полагается ракета.\n\n")
    enter(c)
    await say(c, "🎁 Выберите награду:\n\n"
              "🚀 Ракета (50₽) — подарок на ваш аккаунт в Telegram\n"
              f"💰 {CRYPTO_BONUS}₽ в CryptoBot\n\n"
              "Прямой вывод на карту сейчас недоступен из-за ограничений банка. "
              f"Вывод на карту возможен от {WITHDRAW_MIN}₽. Копить можно на друзьях: "
              f"{REF_BONUS}₽ за приглашённого или {MANAGER_RATE}₽ за внесённую заявку.",
              kb(("🚀 Ракета в подарок", "rw:ring"),
                 (f"💰 {CRYPTO_BONUS}₽ в CryptoBot", "rw:crypto"), ("⬅️ Назад", "ring")))


async def ask_proof(c: CallbackQuery, kind, back="done", note=""):
    enter(c, f"proof:{kind}")
    text = (note + "📸 <b>Отправьте одним сообщением:</b>\n"
            "• Скриншот страницы подписки\nhttps://plus.yandex.ru/my?from=\n"
            "• В подписи к скриншоту — номер вашей карты и ФИО её владельца\n\n"
            "❗ ФИО пишите именно владельца карты. Участвовать можно один раз: "
            "каждый участник — отдельный человек со своей картой и своим телефоном.\n\n"
            f"<i>Пример подписи:</i>\n<code>{EXAMPLE}</code>\n\n"
            "<blockquote>Эти данные нужны, чтобы проверить, участвовали ли вы раньше "
            "(1 человек — только один раз), и для выплат. "
            f"{SAFE}</blockquote>")
    if kind == "crypto":
        text += f"\n\n💰 {CRYPTO_BONUS}₽ придут в CryptoBot на ваш Telegram-аккаунт."
        if not c.from_user.username:
            text += "\n⚠️ У вас не указан username: мы найдём вас по ссылке на аккаунт."
    markup = kb(("⬅️ Назад", back))
    if os.path.exists("skrin2.jpg") and len(text) <= 1024:  # картинка и текст одним сообщением
        await c.message.answer_photo(FSInputFile("skrin2.jpg"), caption=text,
                                     parse_mode="HTML", reply_markup=markup)
    else:
        if os.path.exists("skrin2.jpg"):
            await c.message.answer_photo(FSInputFile("skrin2.jpg"))
        await c.message.answer(text, parse_mode="HTML", reply_markup=markup)
    await c.answer()


@user_router.callback_query(F.data.startswith("rw:"))
async def choose_reward(c: CallbackQuery):
    kind = c.data[3:]
    u = user(c.from_user.id)
    if kind not in REWARDS or not u or u["link"] is None or u["link"] >= len(LINKS):
        return await say(c, "Сначала выберите страну.", MAIN)
    await ask_proof(c, kind)


@user_router.message(F.photo)
async def proof(m: Message, bot: Bot):
    u = user(m.from_user.id)
    step = (u["step"] if u else None) or ""
    if not (step.startswith("proof") or step == "mapp"):
        return
    data = parse_requisites(m.caption)
    if not data:
        return await m.answer("Проверьте подпись (номер карты, затем ФИО) и отправьте ещё раз.")
    if step == "mapp":  # менеджер загружает заявку за другого человека
        mg = manager(u["id"])
        if not mg or mg["link"] is None:
            return await m.answer("Свободных промокодов сейчас нет.")
        app_id = submit_manager(u["id"], mg["link"], *data, m.photo[-1].file_id)
        if not app_id:
            return await m.answer("⚠️ Отказ: данные уже есть в базе!")
        await m.answer(f"✅ Заявка #{app_id} отправлена на проверку. "
                       "Отправьте следующую или вернитесь в кабинет.",
                       reply_markup=kb(("⬅️ Кабинет", "mself")))
        text = f"🔔 Новая заявка #{app_id} от менеджера {mention(u, u['id'])}"
        button = kb(("📥 Открыть заявки менеджера", f"adm:mq:{u['id']}"))
    else:
        reward = step.partition(":")[2] or "ring"
        app_id = submit(u["id"], *data, m.photo[-1].file_id, reward)
        if not app_id:
            return await m.answer("⚠️ Отказ: данные уже есть в базе!")
        await m.answer("✅ Отправлено на проверку админу.")
        text = f"🔔 Новая заявка #{app_id} ({label(reward)})"
        button = kb(("📥 Открыть очередь", "adm:queue"))
    for admin_id in ADMIN_IDS:
        await safe_send(bot, admin_id, text, parse_mode="HTML", reply_markup=button)


# --- менеджер ---
def balance(uid):
    """Баланс к выводу: свои заявки + приглашённые друзья."""
    return mstats(uid)[3] * MANAGER_RATE + ref_stats(uid)[2]


def cabinet(uid):
    m = manager(uid)
    n_ok, n_wait, n_no, n_due = mstats(uid)
    if m["link"] is None:
        promo = "Свободных промокодов сейчас нет."
    else:
        i = m["link"]
        promo = (f"Ваш промокод №{i + 1}:\n{LINKS[i]}\n"
                 f"Осталось мест на сегодня: {places_left(i)} из {LIMITS[i]}")
    return (f"📤 Вносить данные самому\n\n{promo}\n\n"
            "Люди активируют промокод по ссылке, а вы загружаете их заявки: "
            "скриншот и в подписи номер карты и ФИО.\n\n"
            f"Заявок: одобрено {n_ok}, на проверке {n_wait}, отклонено {n_no}\n"
            f"Оплата: {MANAGER_RATE}₽ за каждую одобренную\n"
            f"Баланс к выводу: {balance(uid)}₽ (вывод на карту от {WITHDRAW_MIN}₽)")


@user_router.callback_query(F.data == "earn")
async def earn(c: CallbackQuery):
    enter(c)
    if not manager(c.from_user.id):
        run("INSERT INTO managers(id, link) VALUES(?, NULL)", c.from_user.id)
    await say(c, "💰 Заработок за друзей\n\nВыберите способ:\n\n"
              f"📤 Вносить данные самому: вы загружаете заявки людей (скриншот, карта, ФИО) "
              f"и получаете {MANAGER_RATE}₽ за каждую одобренную.\n\n"
              f"🔗 Приглашать по ссылке: друг сам проходит акцию в боте и получает ракету, "
              f"а вам {REF_BONUS}₽ за каждого одобренного.\n\n"
              f"Вывод на карту от {WITHDRAW_MIN}₽.",
              kb(("📤 Вносить данные самому", "mself"), ("🔗 Приглашать по ссылке", "mref"),
                 ("💰 Баланс", "mbal"), ("⬅️ Назад", "menu")))


@user_router.callback_query(F.data == "mself")
async def self_cabinet(c: CallbackQuery, bot: Bot):
    enter(c)
    uid = c.from_user.id
    if not manager(uid):
        run("INSERT INTO managers(id, link) VALUES(?, NULL)", uid)
    run("UPDATE managers SET own=1 WHERE id=?", uid)
    if manager(uid)["link"] is None:
        run("UPDATE managers SET link=? WHERE id=?", active_link(), uid)
    await rotate_promos(bot)
    await say(c, cabinet(uid), kb(("📤 Загрузить заявки", "mup"), ("💰 Баланс", "mbal"),
                                  ("⬅️ Назад", "earn")))


@user_router.callback_query(F.data == "mref")
async def ref_screen(c: CallbackQuery, bot: Bot):
    enter(c)
    uid = c.from_user.id
    if not manager(uid):
        run("INSERT INTO managers(id, link) VALUES(?, NULL)", uid)
    me = await bot.get_me()
    n, total, due, due_n = ref_stats(uid)
    joined = one("SELECT COUNT(*) FROM users WHERE ref=?", uid)[0]
    await say(c, "🔗 Приглашайте друзей\n\n"
              f"Ваша ссылка:\nhttps://t.me/{me.username}?start={uid}\n\n"
              "Друг переходит по ссылке, проходит акцию в боте и получает ракету. "
              f"Вам {REF_BONUS}₽ за каждого одобренного друга.\n\n"
              f"Перешло по ссылке: {joined}\nОдобрено: {n} ({total}₽)\n"
              f"На проверке: {friends_wait(uid)}\n\n"
              f"Вывод на карту от {WITHDRAW_MIN}₽.",
              kb(("💰 Баланс", "mbal"), ("⬅️ Назад", "earn")))


@user_router.callback_query(F.data == "mup")
async def manager_upload(c: CallbackQuery, bot: Bot):
    mg = manager(c.from_user.id)
    if not mg or not mg["own"]:
        return await say(c, "Сначала откройте раздел «Вносить данные самому».", MAIN)
    await rotate_promos(bot)
    mg = manager(c.from_user.id)
    if mg["link"] is None:
        return await say(c, "Свободных промокодов сейчас нет.", kb(("⬅️ Кабинет", "mself")))
    enter(c, "mapp")
    await say(c, f"📤 Загрузка заявок (промокод №{mg['link'] + 1})\n\n"
              "Отправьте одним сообщением скриншот подписки человека, а в подписи — "
              "номер его карты и ФИО владельца.\n\n"
              f"Пример подписи:\n{EXAMPLE}\n\n{SAFE}\n\n"
              "Заявки можно отправлять одну за другой.",
              kb(("⬅️ Кабинет", "mself")))


@user_router.callback_query(F.data == "mbal")
async def manager_balance(c: CallbackQuery):
    enter(c)
    uid = c.from_user.id
    if not manager(uid):
        return await say(c, "Сначала откройте раздел заработка.", MAIN)
    n_ok, n_wait, n_no, n_due = mstats(uid)
    nref, ref_total, ref_due, ref_due_n = ref_stats(uid)
    earned = n_ok * MANAGER_RATE + ref_total
    due_sum = n_due * MANAGER_RATE + ref_due
    u = user(uid)
    details = f"{u['card']}, {u['fio']}" if u["card"] else "не указаны"
    text = (f"💰 Баланс\n\n"
            f"Свои заявки: одобрено {n_ok} ({n_ok * MANAGER_RATE}₽)\n"
            f"Приглашённые друзья: одобрено {nref} ({ref_total}₽)\n"
            f"Начислено всего: {earned}₽\n"
            f"Уже выплачено: {earned - due_sum}₽\n"
            f"К выводу: {due_sum}₽\n"
            f"На проверке: своих заявок {n_wait}, заявок друзей {friends_wait(uid)}\n\n"
            f"Реквизиты: {details}\n\nВывод на карту доступен от {WITHDRAW_MIN}₽.")
    rows = []
    if due_sum >= WITHDRAW_MIN:
        rows.append(("💸 Запросить вывод", "mwd"))
    else:
        text += (f" До вывода не хватает {WITHDRAW_MIN - due_sum}₽: приглашайте друзей "
                 f"({REF_BONUS}₽) или вносите заявки ({MANAGER_RATE}₽).")
    await say(c, text, kb(*rows, ("💳 Реквизиты для выплаты", "req"), ("⬅️ Назад", "earn")))


@user_router.callback_query(F.data == "mwd")
async def withdraw(c: CallbackQuery, bot: Bot):
    uid = c.from_user.id
    mg = manager(uid)
    if not mg:
        return await c.answer()
    n_ok, n_wait, n_no, n_due = mstats(uid)
    nref, ref_total, ref_due, ref_due_n = ref_stats(uid)
    due_sum = n_due * MANAGER_RATE + ref_due
    u = user(uid)
    if due_sum < WITHDRAW_MIN:
        return await c.answer(f"Вывод на карту доступен от {WITHDRAW_MIN}₽. "
                              f"Сейчас у вас {due_sum}₽.", show_alert=True)
    if not u["card"]:
        return await c.answer("Сначала укажите реквизиты для выплаты.", show_alert=True)
    if mg["requested"]:
        return await c.answer("Запрос уже отправлен. Ждите выплаты.", show_alert=True)
    run("UPDATE managers SET requested=1 WHERE id=?", uid)
    text = (f"💸 Запрос на вывод\n\nМенеджер: {mention(u, uid)}\n"
            f"К выводу: {due_sum}₽ (своих заявок: {n_due}, друзей: {ref_due_n})\n"
            f"Реквизиты: {u['card']}, {html.escape(u['fio'])}")
    rows = []
    fw = friends_wait(uid)
    if n_wait:
        text += (f"\n\n⏳ У менеджера ещё {n_wait} непроверенных заявок. "
                 "Можно сначала проверить их, чтобы выплатить всё сразу.")
        rows.append((f"🔍 Проверить заявки ({n_wait})", f"adm:mq:{uid}"))
    if fw:
        text += f"\n\n⏳ Заявок приглашённых друзей на проверке: {fw} (общая очередь)."
    rows.append(("💳 Карточка и выплата", f"adm:muser:{uid}"))
    for admin_id in ADMIN_IDS:
        await safe_send(bot, admin_id, text, parse_mode="HTML", reply_markup=kb(*rows))
    await say(c, "✅ Запрос на вывод отправлен владельцу.", kb(("⬅️ Назад", "earn")))


@user_router.callback_query(F.data == "req")
async def req(c: CallbackQuery):
    enter(c, "req")
    await say(c, f"Отправьте номер своей карты и ФИО её владельца:\n{EXAMPLE}\n\n{SAFE}",
              kb(("⬅️ Назад", "menu")))


@user_router.message(F.text)
async def requisites(m: Message):
    u = user(m.from_user.id)
    if u and u["step"] in ("proof", "mapp"):
        return await m.answer("Нужен скриншот с подписью: номер карты и ФИО владельца.")
    if not u or u["step"] != "req":
        return await m.answer("Выберите действие:", reply_markup=MAIN)
    data = parse_requisites(m.text)
    if not data:
        return await m.answer("Не получилось прочитать. Сначала номер карты, затем ФИО.")
    run("UPDATE users SET card=?, fio=?, step=NULL WHERE id=?", *data, u["id"])
    markup = kb(("💰 Баланс", "mbal"), ("⬅️ В меню", "menu")) if manager(u["id"]) else MAIN
    await m.answer("✅ Реквизиты сохранены.", reply_markup=markup)


# ===== АДМИН =====
admin_router = Router()
admin_router.message.filter(F.from_user.id.in_(ADMIN_IDS), F.chat.type == "private")
admin_router.callback_query.filter(F.from_user.id.in_(ADMIN_IDS))
MENU = kb(("📥 Заявки пользователей", "adm:queue"), ("👥 Заявки менеджеров", "adm:mlist"),
          ("🚀 К выплате: ракеты", "adm:due:ring"), ("💰 К выплате: CryptoBot", "adm:due:crypto"),
          ("💼 Менеджеры: одобренные", "adm:mdue"), ("📊 Статистика", "adm:stats"))
rejecting = {}  # id админа -> (номер заявки, очередь), по которой он пишет причину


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


NOISE_WORDS = {"КАРТА", "КАРТЫ", "НОМЕР", "НОМЕРА", "ОЗОН", "БАНК"}


def split_line(line):
    """Строка -> (номер карты или None, слова ФИО заглавными)."""
    m = re.search(r"\d[\d \-]*\d", line)
    card = re.sub(r"\D", "", m[0]) if m else None
    rest = line[:m.start()] + " " + line[m.end():] if m else line
    if card is not None and len(card) < 12:
        card = None  # короткое число — не карта
    rest = re.sub(r"[^A-Za-zА-Яа-яЁё\s-]", " ", rest)
    words = [w.strip("-") for w in rest.split()]
    return card, [w.upper() for w in words if len(w) > 1 and w.upper() not in NOISE_WORDS]


def parse_list(text):
    """Разбирает свободный список. Карта и ФИО могут быть в одной строке или в соседних
    (в любом порядке, с пустыми строками между), ФИО может переноситься на вторую строку.
    Возвращает (уникальные записи [(карта, ФИО)], проблемы, всего найдено)."""
    records, problems = [], []
    pending_card, pending_fio = None, []
    last = None  # (индекс последней записи, номер её строки)
    prev = -1    # номер предыдущей непустой строки

    def emit(card, words, i):
        nonlocal last
        if 16 <= len(card) <= 19:
            records.append([card, list(words)])
            last = (len(records) - 1, i)
        else:
            problems.append(f"карта {card}: неверная длина ({len(card)} цифр)")

    def drop_pending():
        nonlocal pending_card, pending_fio
        if pending_fio:
            problems.append("нет карты: " + " ".join(pending_fio))
        if pending_card:
            problems.append(f"карта {pending_card}: нет ФИО")
        pending_card, pending_fio = None, []

    for i, line in enumerate(text.splitlines()):
        line = line.strip()
        if not line or re.fullmatch(r"\S+:", line):  # пустая строка или подпись «Имя:»
            continue
        card, words = split_line(line)
        if card and words:
            drop_pending()
            emit(card, words, i)
        elif card:
            if pending_fio:
                emit(card, pending_fio, i)
                pending_fio = []
            else:
                if pending_card:
                    problems.append(f"карта {pending_card}: нет ФИО")
                pending_card = card
        elif words:
            if pending_card:
                emit(pending_card, words, i)
                pending_card = None
            elif len(words) == 1 and pending_fio and len(pending_fio) < 3:
                pending_fio += words  # продолжение ФИО (отчество на второй строке)
            elif len(words) == 1 and last and last[1] == prev and len(records[last[0]][1]) < 3:
                records[last[0]][1].extend(words)
                last = (last[0], i)
            else:
                if pending_fio:
                    problems.append("нет карты: " + " ".join(pending_fio))
                pending_fio = words
        prev = i
    drop_pending()
    unique, seen = [], set()
    for card, words in records:
        key = (card, " ".join(words))
        if key not in seen:
            seen.add(key)
            unique.append(key)
    return unique, problems, len(records)


def import_known(text):
    """Добавляет в базу старых участников. Возвращает словарь с итогами."""
    records, problems, total = parse_list(text)
    added = dup = 0
    with con:
        for card, fio in records:
            if one("SELECT 1 FROM known WHERE card=? AND COALESCE(fio,'')=?", card, fio):
                dup += 1
                continue
            con.execute("INSERT INTO known(card, fio) VALUES(?,?)", (card, fio))
            added += 1
    return {"added": added, "dup": dup, "found": total, "same": total - len(records),
            "problems": problems}


importing = set()  # админы, от которых ждём список текстом


async def do_import(m: Message, text):
    r = import_known(text)
    total = one("SELECT COUNT(*) FROM known")[0]
    reply = (f"✅ База загружена.\nНайдено записей: {r['found']} (повторов в файле: {r['same']})\n"
             f"Добавлено: {r['added']}\nУже были в базе: {r['dup']}\n"
             f"Пропущено: {len(r['problems'])}\nВсего в базе: {total}")
    if r["problems"]:
        reply += "\n\nПримеры пропущенного:\n" + "\n".join(p[:60] for p in r["problems"][:5])
    await m.answer(reply)


@admin_router.message(Command("import"))
async def import_cmd(m: Message):
    importing.add(m.from_user.id)
    rejecting.pop(m.from_user.id, None)
    total = one("SELECT COUNT(*) FROM known")[0]
    await m.answer("📥 Загрузка базы тех, кто уже делал.\n\n"
                   "Отправьте файл .txt или .csv (или сообщение). Карта и ФИО могут быть в одной "
                   "строке или в соседних, в любом порядке, с пустыми строками между, например:\n"
                   "2200 1234 5678 4788 Иванов Иван Иванович\n\n"
                   "Номер карты обязателен. Этим людям бот будет отказывать как дублям.\n"
                   f"Сейчас в базе: {total}")


@admin_router.message(F.document.file_name.lower().endswith((".txt", ".csv", ".tsv")))
async def import_file(m: Message, bot: Bot):
    importing.discard(m.from_user.id)
    try:
        buf = io.BytesIO()
        await bot.download(m.document, destination=buf)
    except Exception as e:
        return await m.answer(f"❌ Не удалось скачать файл: {e}")
    raw = buf.getvalue()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1251", "ignore")
    await do_import(m, text)


@admin_router.message(F.text, ~F.text.startswith("/"),
                      F.from_user.id.func(lambda uid: uid in importing))
async def import_text(m: Message):
    importing.discard(m.from_user.id)
    await do_import(m, m.text)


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
    """Только для тестов: владелец стирает СВОИ заявки и роль менеджера."""
    uid = m.from_user.id
    run("DELETE FROM apps WHERE user_id=?", uid)
    run("DELETE FROM managers WHERE id=?", uid)
    run("UPDATE users SET step=NULL, link=NULL, card=NULL, fio=NULL WHERE id=?", uid)
    await m.answer("Ваши тестовые данные удалены. Нажмите /start.")


@admin_router.message(Command("admin"))
async def panel(m: Message):
    await m.answer("Админ-панель", reply_markup=MENU)


@admin_router.callback_query(F.data == "adm:menu")
async def menu_back(c: CallbackQuery):
    await c.message.answer("Админ-панель", reply_markup=MENU)
    await c.answer()


# --- проверка заявок ---
async def show_next(bot: Bot, admin_id: int, mid: int = 0):
    a = next_pending(mid)
    if not a:
        return await bot.send_message(admin_id, "Очередь пуста.", reply_markup=MENU)
    who = "Менеджер" if a["manager"] else "Пользователь"
    reward = "" if a["manager"] else f"\nНаграда: {label(a['reward'])}"
    if a["ref"] and not a["manager"]:
        reward += f"\nПригласил: {mention(user(a['ref']), a['ref'])}"
    await bot.send_photo(
        admin_id, a["photo"], parse_mode="HTML",
        caption=f"Заявка #{a['id']}\n{who}: {mention(a, a['user_id'])}{reward}\n"
                f"Промокод №{a['link'] + 1}\n"
                f"Карта: {a['card']}\nФИО: {html.escape(a['fio'])}",
        reply_markup=kb(("✅ Принять", f"adm:ok:{a['id']}:{mid}"),
                        ("❌ Отклонить", f"adm:no:{a['id']}:{mid}")))


@admin_router.callback_query(F.data == "adm:queue")
async def queue(c: CallbackQuery, bot: Bot):
    rejecting.pop(c.from_user.id, None)
    await c.answer()
    await show_next(bot, c.from_user.id, 0)


@admin_router.callback_query(F.data.startswith("adm:mq:"))
async def manager_queue(c: CallbackQuery, bot: Bot):
    rejecting.pop(c.from_user.id, None)
    await c.answer()
    await show_next(bot, c.from_user.id, int(c.data.split(":")[2]))


async def finish(bot: Bot, admin_id: int, app_id: int, ok: bool, reason: str = "",
                 mid: int = 0):
    res = decide(app_id, ok)
    if not res:
        await bot.send_message(admin_id, "Эта заявка уже обработана.")
    else:
        app, rewarded = res
        markup = None
        if app["manager"]:
            if ok:
                text = f"✅ Заявка #{app_id} одобрена: +{MANAGER_RATE}₽ на баланс."
            else:
                text = f"❌ Заявка #{app_id} отклонена."
                if reason:
                    text += f"\nПричина: {reason}"
        elif ok:
            if app["reward"] == "crypto":
                text = f"🎉 Заявка одобрена! {CRYPTO_BONUS}₽ в CryptoBot отправим на ваш аккаунт."
            else:
                text = "🎉 Заявка одобрена! Админ отправит вам ракету."
            text += (f"\n\nХотите больше? Зарабатывайте на друзьях: {REF_BONUS}₽ за приглашённого "
                     f"или {MANAGER_RATE}₽ за внесённую заявку, вывод на карту от {WITHDRAW_MIN}₽.")
            markup = kb(("💰 Заработок за друзей", "earn"))
        else:
            text = "❌ Заявка отклонена."
            if reason:
                text += f"\nПричина: {reason}"
            text += "\n\nИсправьте и попробуйте снова: /start"
        await safe_send(bot, app["user_id"], text, reply_markup=markup)
        if rewarded:
            await safe_send(bot, rewarded, f"💰 Ваш друг прошёл акцию: +{REF_BONUS}₽ на баланс.")
        if ok:
            await rotate_promos(bot)  # если промокод закончился, менеджерам выдаётся следующий
    await show_next(bot, admin_id, mid)


@admin_router.callback_query(F.data.startswith(("adm:ok:", "adm:no:")))
async def moderate(c: CallbackQuery, bot: Bot):
    _, action, app_id, mid = c.data.split(":")
    await c.answer()
    if action == "no":
        rejecting[c.from_user.id] = (int(app_id), int(mid))
        cancel = f"adm:mq:{mid}" if int(mid) else "adm:queue"
        return await c.message.answer(
            f"Напишите причину отказа по заявке #{app_id}:",
            reply_markup=kb(("Без причины", f"adm:skip:{app_id}:{mid}"), ("Отмена", cancel)))
    rejecting.pop(c.from_user.id, None)
    await c.message.edit_reply_markup(reply_markup=None)
    await finish(bot, c.from_user.id, int(app_id), True, mid=int(mid))


@admin_router.callback_query(F.data.startswith("adm:skip:"))
async def skip_reason(c: CallbackQuery, bot: Bot):
    rejecting.pop(c.from_user.id, None)
    await c.answer()
    await c.message.edit_reply_markup(reply_markup=None)
    _, _, app_id, mid = c.data.split(":")
    await finish(bot, c.from_user.id, int(app_id), False, mid=int(mid))


@admin_router.message(F.text, ~F.text.startswith("/"),
                      F.from_user.id.func(lambda uid: uid in rejecting))
async def reason_text(m: Message, bot: Bot):
    app_id, mid = rejecting.pop(m.from_user.id)
    await finish(bot, m.from_user.id, app_id, False, m.text[:1000], mid)


# --- менеджеры ---
@admin_router.callback_query(F.data == "adm:mlist")
async def manager_list(c: CallbackQuery):
    rows = [(f"{name(m, m['id'])} — на проверке: {m['n_wait']}", f"adm:mq:{m['id']}")
            for m in manager_rows() if m["n_wait"]]
    await c.message.answer("Заявки менеджеров на проверку:" if rows else "Заявок от менеджеров нет.",
                           reply_markup=kb(*rows, ("⬅️ Меню", "adm:menu")))
    await c.answer()


@admin_router.callback_query(F.data == "adm:mdue")
async def manager_approved(c: CallbackQuery):
    rows = [(f"{name(m, m['id'])} — одобрено {m['n_ok'] + m['ref_n']}, "
             f"к выплате {m['n_due'] * MANAGER_RATE + m['ref_due']}₽", f"adm:muser:{m['id']}")
            for m in manager_rows() if m["n_ok"] or m["ref_n"]]
    await c.message.answer("Менеджеры (одобренные заявки):" if rows else "Список пуст.",
                           reply_markup=kb(*rows, ("⬅️ Меню", "adm:menu")))
    await c.answer()


@admin_router.callback_query(F.data.startswith("adm:muser:"))
async def manager_card(c: CallbackQuery):
    mid = int(c.data.split(":")[2])
    u, mg = user(mid), manager(mid)
    if not u or not mg:
        return await c.answer("Менеджер не найден", show_alert=True)
    n_ok, n_wait, n_no, n_due = mstats(mid)
    nref, ref_total, ref_due, ref_due_n = ref_stats(mid)
    due_sum = n_due * MANAGER_RATE + ref_due
    promo = f"№{mg['link'] + 1}" if mg["link"] is not None else "нет"
    text = (f"{mention(u, mid)}\n"
            f"Карта: {u['card'] or 'не указана'}\nФИО: {html.escape(u['fio'] or '—')}\n\n"
            f"Промокод: {promo}\n"
            f"Свои заявки: одобрено {n_ok}, на проверке {n_wait}, отклонено {n_no}\n"
            f"Друзей одобрено: {nref} ({ref_total}₽), заявок друзей на проверке: "
            f"{friends_wait(mid)}\n"
            f"Начислено всего: {n_ok * MANAGER_RATE + ref_total}₽\n"
            f"К выплате: {due_sum}₽ (своих заявок: {n_due}, друзей: {ref_due_n})")
    if mg["requested"]:
        text += "\n\n💸 Менеджер запросил вывод"
    rows = []
    if due_sum:
        rows.append((f"💸 Выплачено {due_sum}₽", f"adm:mpay:{mid}:{due_sum}"))
    if n_wait:
        rows.append((f"🔍 Проверить заявки ({n_wait})", f"adm:mq:{mid}"))
    rows.append(("⬅️ К списку", "adm:mdue"))
    await c.message.answer(text, parse_mode="HTML", reply_markup=kb(*rows))
    await c.answer()


@admin_router.callback_query(F.data.startswith("adm:mpay:"))
async def manager_paid(c: CallbackQuery, bot: Bot):
    mid, expected = map(int, c.data.split(":")[2:])
    amount = pay_manager(mid, expected)
    if amount is None:
        return await c.answer("Баланс изменился или уже выплачено. Откройте карточку заново.",
                              show_alert=True)
    await c.answer("Отмечено как выплаченное")
    await c.message.edit_reply_markup(reply_markup=kb(("⬅️ К списку", "adm:mdue")))
    await safe_send(bot, mid, f"✅ Владелец отметил выплату: {amount}₽.")


# --- ракеты, статистика ---
def stats_text():
    n_users = one("SELECT COUNT(*) FROM users")[0]
    st = {r["status"]: r["n"] for r in q("SELECT status, COUNT(*) n FROM apps GROUP BY status")}
    m_count = one("SELECT COUNT(*) FROM managers")[0]
    m_wait = one("SELECT COUNT(*) FROM apps WHERE manager IS NOT NULL AND status='wait'")[0]
    m_due = (one("SELECT COUNT(*) FROM apps WHERE manager IS NOT NULL AND status='ok' "
                 "AND paid=0")[0] * MANAGER_RATE
             + one("SELECT COALESCE(SUM(amount),0) FROM rewards WHERE paid=0")[0])
    n_ring, n_crypto = (len(due_users(k)) for k in ("ring", "crypto"))
    lines = [f"📊 Статистика\n\nЗашли в бота: {n_users}",
             f"Заявок: на проверке {st.get('wait', 0)}, принято {st.get('ok', 0)}, "
             f"отклонено {st.get('no', 0)}", "", "Промокоды (принято сегодня / лимит в сутки):"]
    for i in range(len(LINKS)):
        lines.append(f"№{i + 1}: {approved(i)} / {LIMITS[i]}")
    known_n = one("SELECT COUNT(*) FROM known")[0]
    lines += ["", f"К выплате: ракет {n_ring}, CryptoBot {n_crypto} × {CRYPTO_BONUS}₽",
              "", f"Менеджеров: {m_count}",
              f"Заявок менеджеров на проверке: {m_wait}",
              f"К выплате менеджерам и рефералам: {m_due}₽",
              "", f"Загружено старых участников: {known_n}"]
    return "\n".join(lines)


@admin_router.callback_query(F.data == "adm:stats")
async def stats_view(c: CallbackQuery):
    await c.message.answer(stats_text(), reply_markup=MENU)
    await c.answer()


@admin_router.callback_query(F.data.startswith("adm:due:"))
async def due(c: CallbackQuery):
    kind = c.data.split(":")[2]
    rows = [(name(u, u["id"]), f"adm:user:{u['id']}") for u in due_users(kind)]
    title = "К выплате: ракеты" if kind == "ring" else f"К выплате: {CRYPTO_BONUS}₽ в CryptoBot"
    await c.message.answer(title + ":" if rows else "Список пуст.",
                           reply_markup=kb(*rows, ("⬅️ Меню", "adm:menu")))
    await c.answer()


@admin_router.callback_query(F.data.startswith("adm:user:"))
async def card(c: CallbackQuery):
    uid = int(c.data.split(":")[2])
    u = user(uid)
    info = due_info(uid)
    text = (f"{mention(u, uid)}\nКарта: {u['card'] or 'не указана'}\n"
            f"ФИО: {html.escape(u['fio'] or '—')}\n\n")
    rows = []
    if info:
        app_id, reward = info
        if reward == "crypto":
            text += f"Нужно выплатить: {CRYPTO_BONUS}₽ в CryptoBot"
            rows.append((f"💸 {CRYPTO_BONUS}₽ выплачено", f"adm:pay:{uid}:{app_id}"))
        else:
            text += "Нужно отправить: ракета"
            rows.append(("🚀 Ракета отправлена", f"adm:pay:{uid}:{app_id}"))
        back = f"adm:due:{reward}"
    else:
        text += "Выплат нет."
        back = "adm:menu"
    await c.message.answer(text, parse_mode="HTML", reply_markup=kb(*rows, ("⬅️ К списку", back)))
    await c.answer()


@admin_router.callback_query(F.data.startswith("adm:pay:"))
async def paid(c: CallbackQuery, bot: Bot):
    uid, app_id = map(int, c.data.split(":")[2:])
    info = due_info(uid)
    reward = info[1] if info and info[0] == app_id else "ring"
    ok = pay(uid, app_id)
    await c.answer("Перенесено в архив" if ok else "Уже отмечено")
    await c.message.edit_reply_markup(
        reply_markup=kb(("⬅️ К списку", f"adm:due:{reward}")))
    if ok:
        await safe_send(bot, uid, f"✅ Админ отправил вам {CRYPTO_BONUS}₽ в CryptoBot."
                        if reward == "crypto" else "✅ Админ отметил: ракета отправлена.")


# ===== ЗАПУСК =====
async def main():
    print("База данных:", DB_PATH)
    bot = Bot(TOKEN)
    dp = Dispatcher()
    dp.include_routers(admin_router, user_router)
    await bot.set_my_commands(commands())
    for admin_id in ADMIN_IDS:  # админам в меню добавляется /admin
        try:
            await bot.set_my_commands(commands(True), scope=BotCommandScopeChat(chat_id=admin_id))
        except Exception as e:
            print("Команды админа не заданы (он ещё не писал боту):", admin_id, e)
    asyncio.create_task(midnight_loop(bot))
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
