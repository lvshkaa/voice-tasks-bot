import os
import re
import shutil
import subprocess
import json
import asyncio
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from dotenv import load_dotenv
from openai import AsyncOpenAI
import gspread

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
ALLOWED_ID = int(os.getenv("ALLOWED_USER_ID"))
SHEET_ID = os.getenv("SHEET_ID")
MODEL = os.getenv("MODEL", "gpt-4o-mini")

# названия должны 1 в 1 совпадать с названиями листов в таблице
COMPANIES = ["Компания 1", "Компания 2", "Компания 3", "Компания 4"]

# можно заранее вписать сотрудников, остальных бот сам берёт из таблицы
EMPLOYEES = []

DAYS = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
FIELDS = {
    "employee": "кому поручено",
    "task": "что нужно сделать",
    "start": "дата начала",
    "deadline": "дедлайн",
}
TZ = ZoneInfo("Asia/Almaty")

bot = Bot(BOT_TOKEN)
dp = Dispatcher()
ai = AsyncOpenAI(api_key=os.getenv("OPENAI_API_KEY"))
gc = gspread.service_account(filename="creds.json")

# бот отвечает только клиенту, остальных игнорирует
dp.message.filter(F.from_user.id == ALLOWED_ID)
dp.callback_query.filter(F.from_user.id == ALLOWED_ID)

# текущие поручения, которые ещё не сохранены
state = {}
# имена, которые уже есть в таблице
known_names = []

PROMPT = """Ты помощник руководителя. Из сообщения руководителя достань все поручения сотрудникам.
Сегодня {today} ({weekday}). Календарь на ближайшие дни:
{cal}
Дни недели ("с понедельника", "в пятницу") - это ближайший такой день в будущем, дату бери из календаря.
Если год не назван, бери ближайшую такую дату в будущем.
Имя сотрудника пиши в именительном падеже (например "поручи Ерлану" -> "Ерлан").
Сотрудники: {names}. Если имя в тексте похоже на кого-то из них (ошибка распознавания), пиши как в списке.
"Я", "мне", "себе" - это не сотрудник, в таком случае employee = null.
Задание пиши коротко и понятно.
Верни только JSON:
{{"tasks": [{{"employee": "...", "task": "...", "start": "ДД.ММ.ГГГГ", "deadline": "ДД.ММ.ГГГГ"}}]}}
Если чего-то нет в тексте, ставь null. Ничего не придумывай.
Если дата начала не названа, start = null. Не подставляй сегодняшнюю дату сам."""


def today_str():
    now = datetime.now(TZ)
    return now.strftime("%d.%m.%Y"), DAYS[now.weekday()]


def calendar():
    # список дат на 2 недели вперёд, чтобы модель не путала дни недели
    now = datetime.now(TZ).date()
    lines = []
    for i in range(15):
        d = now + timedelta(days=i)
        lines.append(f"{d.strftime('%d.%m.%Y')} - {DAYS[d.weekday()]}")
    return "\n".join(lines)


WEEKDAY_WORDS = [
    r"понедельник\w*", r"вторник\w*", r"сред[аеуы]", r"четверг\w*",
    r"пятниц\w*", r"суббот\w*", r"воскресень\w*",
]


def add_dates(text):
    # подписываем к "завтра", "в пятницу" и т.д. точную дату, модель сама их путает
    today = datetime.now(TZ).date()

    def put(m, d):
        return f"{m.group(0)} ({d.strftime('%d.%m.%Y')})"

    text = re.sub(r"\bпослезавтра\b", lambda m: put(m, today + timedelta(days=2)), text, flags=re.I)
    text = re.sub(r"\b(?<!после)завтра\b", lambda m: put(m, today + timedelta(days=1)), text, flags=re.I)
    text = re.sub(r"\bсегодня\b", lambda m: put(m, today), text, flags=re.I)
    for wd, word in enumerate(WEEKDAY_WORDS):
        ahead = (wd - today.weekday()) % 7 or 7
        d = today + timedelta(days=ahead)
        text = re.sub(r"\b" + word + r"\b", lambda m, d=d: put(m, d), text, flags=re.I)
    return text


def fix_date(s):
    # модель иногда ставит старый год, поправляем
    try:
        d = datetime.strptime(s, "%d.%m.%Y").date()
    except (ValueError, TypeError):
        return s
    today = datetime.now(TZ).date()
    try:
        if d.year < today.year:
            d = d.replace(year=today.year)
        if d < today - timedelta(days=30):
            d = d.replace(year=d.year + 1)
    except ValueError:
        return s
    return d.strftime("%d.%m.%Y")


def fix_order(t):
    # дедлайн не может быть раньше начала
    try:
        a = datetime.strptime(t["start"], "%d.%m.%Y")
        b = datetime.strptime(t["deadline"], "%d.%m.%Y")
    except (ValueError, TypeError, KeyError):
        return
    if b >= a:
        return
    if (a - b).days < 7:
        # "со вторника до четверга" - значит четверг на следующей неделе
        t["deadline"] = (b + timedelta(days=7)).strftime("%d.%m.%Y")
    else:
        t["deadline"] = None  # непонятно, пусть бот переспросит


def load_names():
    # собираем имена из первой колонки всех листов
    sh = gc.open_by_key(SHEET_ID)
    names = []
    for c in COMPANIES:
        for n in sh.worksheet(c).col_values(1)[1:]:
            n = n.strip()
            if n and n != "-" and n.lower() not in ("я", "мне", "себе", "none") and n not in names:
                names.append(n)
    return names


async def refresh_names():
    try:
        names = await asyncio.to_thread(load_names)
        known_names.clear()
        known_names.extend(names)
    except Exception as e:
        print("names error:", e)


def all_names():
    res = []
    for n in EMPLOYEES + known_names:
        if n not in res:
            res.append(n)
    return res[:50]


def company_kb():
    rows = [[InlineKeyboardButton(text=c, callback_data=f"comp:{i}")] for i, c in enumerate(COMPANIES)]
    rows.append([InlineKeyboardButton(text="❌ Отмена", callback_data="cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def confirm_kb():
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Сохранить", callback_data="save"),
        InlineKeyboardButton(text="❌ Отмена", callback_data="cancel"),
    ]])


def skip_kb():
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Пропустить", callback_data="skip"),
    ]])


async def transcribe_file(path):
    # отдельная функция, чтобы можно было повторить с другим файлом
    with open(path, "rb") as f:
        data = f.read()
    return await ai.audio.transcriptions.create(
        model="whisper-1",
        file=(os.path.basename(path), data),
        language="ru",
        prompt="Поручения сотрудникам: " + ", ".join(all_names()) + ". Дедлайн, с понедельника, до пятницы.",
    )


def to_mp3(path):
    # некоторые диктофоны пишут m4a, который OpenAI не принимает, перегоняем в mp3
    new_path = os.path.splitext(path)[0] + "_conv.mp3"
    subprocess.run(["ffmpeg", "-y", "-i", path, "-ac", "1", "-ar", "16000", new_path],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
    return new_path


async def get_text(message: Message):
    if message.voice:
        file_id = message.voice.file_id
        name = "voice.ogg"
    elif message.audio:
        file_id = message.audio.file_id
        name = message.audio.file_name or ""
    else:
        file_id = message.document.file_id
        name = message.document.file_name or ""

    file = await bot.get_file(file_id)
    # расширение берём из названия файла, если нет - из пути телеграма
    ext = os.path.splitext(name)[1] or os.path.splitext(file.file_path)[1] or ".ogg"
    path = f"tmp_{message.message_id}{ext.lower()}"
    await bot.download_file(file.file_path, path)
    conv = None
    try:
        try:
            res = await transcribe_file(path)
        except Exception as e:
            if not shutil.which("ffmpeg"):
                raise
            print("retry with ffmpeg:", e)
            conv = await asyncio.to_thread(to_mp3, path)
            res = await transcribe_file(conv)
    finally:
        # аудио сразу удаляем
        os.remove(path)
        if conv and os.path.exists(conv):
            os.remove(conv)
    return res.text


async def extract_tasks(text):
    today, weekday = today_str()
    res = await ai.chat.completions.create(
        model=MODEL,
        response_format={"type": "json_object"},
        messages=[
            {"role": "system", "content": PROMPT.format(today=today, weekday=weekday, cal=calendar(), names=", ".join(all_names()) or "пока нет")},
            {"role": "user", "content": add_dates(text)},
        ],
    )
    data = json.loads(res.choices[0].message.content)
    tasks = data.get("tasks", [])
    today_date = datetime.now(TZ).strftime("%d.%m.%Y")
    said_today = re.search(r"сегодня|сейчас|срочно|немедленно|прямо", text, flags=re.I)
    for t in tasks:
        if str(t.get("employee", "")).strip().lower() in ("я", "мне", "себе", "меня"):
            t["employee"] = None
        # модель любит сама ставить сегодня как начало, если начало не сказали
        if t.get("start") == today_date and not said_today:
            t["start"] = None
        t["start"] = fix_date(t.get("start"))
        t["deadline"] = fix_date(t.get("deadline"))
        fix_order(t)
    return tasks


async def parse_date(text):
    today, weekday = today_str()
    res = await ai.chat.completions.create(
        model=MODEL,
        messages=[
            {"role": "system", "content": f"Сегодня {today} ({weekday}). Календарь на ближайшие дни:\n{calendar()}\n"
                                          f"Переведи фразу в дату формата ДД.ММ.ГГГГ. "
                                          f"Дни недели - это ближайший такой день в будущем, бери из календаря. "
                                          f"Если год не назван, бери ближайшую такую дату в будущем. "
                                          f"Ответь только датой. Если даты нет, ответь null."},
            {"role": "user", "content": add_dates(text)},
        ],
    )
    ans = res.choices[0].message.content
    found = re.search(r"\d{1,2}\.\d{1,2}\.\d{4}", ans)
    if not found:
        return None
    try:
        d = datetime.strptime(found.group(0), "%d.%m.%Y")
    except ValueError:
        return None
    return fix_date(d.strftime("%d.%m.%Y"))


def duration(t):
    try:
        a = datetime.strptime(t["start"], "%d.%m.%Y")
        b = datetime.strptime(t["deadline"], "%d.%m.%Y")
        return f"{(b - a).days + 1} дн."
    except (ValueError, TypeError):
        return "-"


def find_missing():
    for i, t in enumerate(state["tasks"]):
        for key in FIELDS:
            if not t.get(key):
                return i, key
    return None


def preview():
    text = f"Компания: {state['company']}\n\n"
    for n, t in enumerate(state["tasks"], 1):
        text += f"{n}. {t['employee']} — {t['task']}\n"
        text += f"    {t['start']} → {t['deadline']} ({duration(t)})\n"
    return text


async def ask_next(message: Message):
    miss = find_missing()
    if miss:
        i, key = miss
        state["question"] = (i, key)
        t = state["tasks"][i]
        name = t.get("task") or t.get("employee") or f"№{i + 1}"
        await message.answer(f"В поручении «{name}» не указано: {FIELDS[key]}.\nНапишите или скажите голосом.",
                             reply_markup=skip_kb())
    else:
        state["question"] = None
        await message.answer(preview(), reply_markup=confirm_kb())


async def got_answer(message: Message, text):
    i, key = state["question"]
    if key in ("start", "deadline"):
        value = await parse_date(text)
        if not value:
            await message.answer("Не понял дату, скажите по-другому (например: 5 октября).")
            return
    else:
        value = text.strip()
        if key == "employee":
            value = value[:1].upper() + value[1:]
    t = state["tasks"][i]
    t[key] = value
    if key in ("start", "deadline"):
        before = t.get("deadline")
        fix_order(t)
        if before and not t.get("deadline"):
            await message.answer("Дедлайн получился раньше даты начала, укажите его ещё раз.")
    await ask_next(message)


def write_rows(company, rows):
    ws = gc.open_by_key(SHEET_ID).worksheet(company)
    ws.append_rows(rows, value_input_option="USER_ENTERED")


@dp.message(CommandStart())
async def start(message: Message):
    await message.answer("Отправьте голосовое, аудио или текст с поручениями.")


@dp.message(F.voice | F.audio | F.document.mime_type.startswith("audio"))
async def got_audio(message: Message):
    wait = await message.answer("Слушаю...")
    try:
        text = await get_text(message)
    except Exception as e:
        print("transcribe error:", e)
        await wait.edit_text("Не получилось распознать аудио, попробуйте ещё раз.")
        return

    if state.get("question"):
        await wait.edit_text(f"Услышал: {text}")
        await got_answer(message, text)
        return

    await new_tasks(wait, text, f"Распознал:\n{text}\n\n")


@dp.message(F.text)
async def got_text(message: Message):
    if message.text.startswith("/"):
        return
    if state.get("question"):
        await got_answer(message, message.text)
        return
    wait = await message.answer("Разбираю...")
    await new_tasks(wait, message.text, "")


async def new_tasks(wait: Message, text, head):
    try:
        tasks = await extract_tasks(text)
    except Exception as e:
        print("extract error:", e)
        await wait.edit_text("Ошибка при разборе поручений, попробуйте ещё раз.")
        return

    if not tasks:
        await wait.edit_text(head + "Поручений не нашёл.")
        return

    state.clear()
    state["tasks"] = tasks
    await wait.edit_text(head + "Выберите компанию:", reply_markup=company_kb())


@dp.callback_query(F.data.startswith("comp:"))
async def pick_company(call: CallbackQuery):
    if not state.get("tasks"):
        await call.answer("Нет активных поручений")
        return
    state["company"] = COMPANIES[int(call.data.split(":")[1])]
    await call.message.edit_text(call.message.text.replace("Выберите компанию:", f"Компания: {state['company']}"))
    await call.answer()
    await ask_next(call.message)


@dp.callback_query(F.data == "skip")
async def skip(call: CallbackQuery):
    if not state.get("question"):
        await call.answer()
        return
    i, key = state["question"]
    state["tasks"][i][key] = "-"
    await call.message.edit_reply_markup()
    await call.answer()
    await ask_next(call.message)


@dp.callback_query(F.data == "save")
async def save(call: CallbackQuery):
    if not state.get("tasks"):
        await call.answer("Нечего сохранять")
        return
    rows = [[t["employee"], t["task"], t["start"], t["deadline"], duration(t)] for t in state["tasks"]]
    try:
        await asyncio.to_thread(write_rows, state["company"], rows)
    except Exception as e:
        print("sheets error:", e)
        await call.answer("Ошибка записи в таблицу", show_alert=True)
        return
    await call.message.edit_text(preview() + "\n✅ Сохранено")
    state.clear()
    await call.answer()
    await refresh_names()  # новые сотрудники сразу запоминаются


@dp.callback_query(F.data == "cancel")
async def cancel(call: CallbackQuery):
    state.clear()
    await call.message.edit_text("Отменено.")
    await call.answer()


async def main():
    await refresh_names()
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())