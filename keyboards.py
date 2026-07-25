"""
Инлайн-клавиатуры и мелкие UI-хелперы (kb, btn, mention).
Зависит от config и db (для списка участников чата).
"""

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from config import WEEKDAY_NAMES
from db import chat_members


def kb(rows):
    return InlineKeyboardMarkup(rows)


def btn(text, data):
    return InlineKeyboardButton(text, callback_data=data)


def mention(user_id, name):
    safe = (name or "user").replace("<", "&lt;").replace(">", "&gt;")
    return f'<a href="tg://user?id={user_id}">{safe}</a>'


# --- Статичные клавиатуры ---------------------------------------------
KB_KIND = kb([
    [btn("📌 Разовое", "kind:once"), btn("🔁 Периодическое", "kind:repeat")],
    [btn("✖️ Отмена", "cancel")],
])

KB_DATE = kb([
    [btn("Сегодня", "date:0"), btn("Завтра", "date:1")],
    [btn("+2 дня", "date:2"), btn("+3 дня", "date:3"), btn("+7 дней", "date:7")],
    [btn("📅 Своя дата", "date:manual")],
    [btn("✖️ Отмена", "cancel")],
])

KB_TIME = kb([
    [btn("09:00", "time:09:00"), btn("12:00", "time:12:00"), btn("15:00", "time:15:00")],
    [btn("18:00", "time:18:00"), btn("21:00", "time:21:00")],
    [btn("🕒 Своё время", "time:manual")],
    [btn("✖️ Отмена", "cancel")],
])

KB_PERIOD = kb([
    [btn("Каждый день", "period:daily")],
    [btn("По дням недели", "period:weekly")],
    [btn("Каждые N дней", "period:ndays")],
    [btn("Каждое число месяца", "period:monthly")],
    [btn("Каждый год (памятная дата)", "period:yearly")],
    [btn("✖️ Отмена", "cancel")],
])

KB_MONTHDAY = kb([
    [btn("1", "md:1"), btn("5", "md:5"), btn("10", "md:10")],
    [btn("15", "md:15"), btn("20", "md:20"), btn("25", "md:25")],
    [btn("Последний день месяца", "md:-1")],
    [btn("🔢 Своё число", "md:manual")],
    [btn("✖️ Отмена", "cancel")],
])

KB_STARTDATE = kb([
    [btn("Сегодня", "sd:0"), btn("Завтра", "sd:1")],
    [btn("+2 дня", "sd:2"), btn("+3 дня", "sd:3"), btn("+7 дней", "sd:7")],
    [btn("📅 Своя дата", "sd:manual")],
    [btn("✖️ Отмена", "cancel")],
])


# --- Динамические клавиатуры ------------------------------------------
def kb_target(chat_id, selected: set, creator_id):
    """Мультивыбор адресатов: «всех» + список участников чата (включая создателя)."""
    rows = [[
        btn(("✅ " if "all" in selected else "") + "👥 Всех", "tg:all"),
    ]]
    # все известные участники, включая самого создателя — он такой же адресат
    row = []
    for m in chat_members(chat_id):
        mark = "✅ " if m["user_id"] in selected else ""
        name = (m["first_name"] or str(m["user_id"]))[:20]
        if m["user_id"] == creator_id:
            name += " (вы)"
        row.append(btn(f"{mark}{name}", f"tg:{m['user_id']}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([btn("Готово ▶️", "tg:done")])
    rows.append([btn("✖️ Отмена", "cancel")])
    return kb(rows)


def kb_weekdays(selected: set):
    rows, row = [], []
    for i, name in enumerate(WEEKDAY_NAMES):
        mark = "✅" if i in selected else "▫️"
        row.append(btn(f"{mark} {name}", f"wd:{i}"))
        if len(row) == 4:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([btn("Готово ▶️", "wd:done")])
    rows.append([btn("✖️ Отмена", "cancel")])
    return kb(rows)


def kb_item(rem_id):
    return kb([
        [btn("✏️ Изменить", f"edit:{rem_id}"), btn("🗑 Удалить", f"rm:{rem_id}")],
        [btn("↩️ К списку", "list:back")],
    ])


PAGE_SIZE = 10


def kb_list(page_ids, page, total_pages, start_pos):
    """Кнопки для одной страницы списка.
    page_ids   — id напоминаний текущей страницы;
    page       — номер текущей страницы (с 1);
    total_pages— всего страниц;
    start_pos  — номер первого пункта страницы в сквозной нумерации.
    Рисует кнопки-номера (#start_pos..) по 5 в ряд + ряд навигации, если >1 стр."""
    rows, row = [], []
    for offset, rem_id in enumerate(page_ids):
        pos = start_pos + offset
        row.append(btn(f"#{pos}", f"open:{rem_id}"))
        if len(row) == 5:
            rows.append(row)
            row = []
    if row:
        rows.append(row)

    if total_pages > 1:
        nav = []
        # ◀ активна, если не первая страница
        nav.append(btn("◀", f"page:{page-1}") if page > 1 else btn("·", "noop"))
        nav.append(btn(f"стр {page}/{total_pages}", "noop"))
        nav.append(btn("▶", f"page:{page+1}") if page < total_pages else btn("·", "noop"))
        rows.append(nav)

    return kb(rows) if rows else None


def kb_edit_menu(rem_id, with_target=False, with_shift=False):
    rows = [
        [btn("🕒 Время", f"ed:time:{rem_id}"), btn("📝 Текст", f"ed:text:{rem_id}")],
    ]
    if with_shift:
        rows.append([btn("⏩ Сдвинуть дату", f"ed:shift:{rem_id}")])
    if with_target:
        rows.append([btn("👤 Кому", f"ed:target:{rem_id}")])
    rows.append([btn("↩️ Назад", f"ed:back:{rem_id}")])
    return kb(rows)


KB_SHIFT = kb([
    [btn("+1 день", "shift:1"), btn("+2 дня", "shift:2"), btn("+3 дня", "shift:3")],
    [btn("+7 дней", "shift:7"), btn("−1 день", "shift:-1")],
    [btn("🔢 Свой сдвиг", "shift:manual")],
    [btn("✖️ Отмена", "cancel")],
])
