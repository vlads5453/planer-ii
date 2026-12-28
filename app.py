from flask import Flask, render_template, request, jsonify, session, redirect, url_for
from datetime import datetime, timedelta
from werkzeug.security import generate_password_hash, check_password_hash
from urllib.parse import urlparse
import pg8000.dbapi
import re
import os
import json
import random
import requests
import time
from dotenv import load_dotenv

load_dotenv()

# --- Часовой пояс (Render/UTC → МСК) ---
os.environ["TZ"] = "Europe/Moscow"
try:
    time.tzset()
except AttributeError:
    pass

app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY", "change-me-in-prod-please")

AVAILABLE_WINDOW = {"start": "07:00", "end": "23:00"}

_gigachat_token = {"value": None, "expires": None}


# ============================================================
# База данных (Postgres через pg8000)
# ============================================================

def get_db():
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        raise RuntimeError("DATABASE_URL не задан")
    parsed = urlparse(database_url)
    conn = pg8000.dbapi.connect(
        user=parsed.username,
        password=parsed.password,
        host=parsed.hostname,
        port=parsed.port or 5432,
        database=parsed.path.lstrip("/"),
    )
    return conn


def init_db():
    conn = get_db()
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id SERIAL PRIMARY KEY,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT NOW()
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS tasks (
            id SERIAL PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            title TEXT NOT NULL,
            deadline TEXT,
            duration_hours REAL NOT NULL,
            importance INTEGER NOT NULL,
            continuous INTEGER NOT NULL DEFAULT 0,
            parsed_by TEXT DEFAULT 'rules',
            done INTEGER NOT NULL DEFAULT 0
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS busy_slots (
            id SERIAL PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            days TEXT NOT NULL,
            start_time TEXT NOT NULL,
            end_time TEXT NOT NULL,
            title TEXT NOT NULL
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS schedule (
            id SERIAL PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            date TEXT NOT NULL,
            start_time TEXT NOT NULL,
            end_time TEXT NOT NULL,
            task_id INTEGER,
            title TEXT NOT NULL,
            importance INTEGER,
            importance_label TEXT
        )
    """)
    conn.commit()
    cur.close()
    conn.close()


init_db()


def current_user_id():
    return session.get("user_id")


# ============================================================
# Промпты
# ============================================================

TASK_PROMPT = """Ты — помощник, который извлекает параметры задачи из текста пользователя.
Верни СТРОГО JSON без пояснений и без markdown:
{{
  "title": "краткое название задачи",
  "deadline": "YYYY-MM-DD или null",
  "duration_hours": число,
  "importance": целое 1..5,
  "continuous": true/false
}}
Сегодня {today} ({weekday}).
ВАЖНО: вот даты ближайших дней недели:
- ближайший понедельник: {next_mon}
- ближайший вторник: {next_tue}
- ближайшая среда: {next_wed}
- ближайший четверг: {next_thu}
- ближайшая пятница: {next_fri}
- ближайшая суббота: {next_sat}
- ближайшее воскресенье: {next_sun}
deadline должен быть строго в формате YYYY-MM-DD без времени (например "2026-12-28").
Если пользователь пишет "до четверга" — это ближайший четверг ({next_thu}).
Если пользователь пишет "в четверг" — это ближайший четверг ({next_thu}).
Если пользователь пишет "до выходных" — это ближайшая суббота ({next_sat}).
Если пользователь пишет "в следующий понедельник" — это понедельник следующей недели.
importance: 1 — необязательно, 2 — низкий, 3 — средний, 4 — выше среднего, 5 — высокий.
continuous = true, если задачу нельзя делить на части.
Текст задачи: {text}
"""

BUSY_PROMPT = """Ты — помощник, который извлекает из текста регулярные занятые слоты пользователя.
Верни СТРОГО JSON-массив без пояснений и markdown. Каждый элемент:
{{
  "days": [0,1,2,3,4],
  "start": "HH:MM",
  "end": "HH:MM",
  "title": "короткое название"
}}
0=Пн ... 6=Вс.
Если пользователь пишет "5/2" — это пн-пт. "дорога 1.5 часа" — добавь слоты до и после работы.
Сегодня {today}.
Текст: {text}
"""


# ============================================================
# GigaChat
# ============================================================

import uuid  # в начале файла

def _get_gigachat_token():
    global _gigachat_token
    now = datetime.now()
    if _gigachat_token["value"] and _gigachat_token["expires"] and now < _gigachat_token["expires"]:
        return _gigachat_token["value"]

    auth_key = os.getenv("GIGACHAT_CLIENT_SECRET", "")
    scope = os.getenv("GIGACHAT_SCOPE", "GIGACHAT_API_PERS")

    if not auth_key:
        raise RuntimeError("GIGACHAT_CLIENT_SECRET не задан")

    resp = requests.post(
        "https://ngw.devices.sberbank.ru:9443/api/v2/oauth",   # ← OAuth
        headers={
            "Authorization": f"Basic {auth_key}",
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
            "RqUID": str(uuid.uuid4()),                        # ← уникальный
        },
        data={"scope": scope},
        timeout=30,
        verify=False,
    )
    resp.raise_for_status()
    data = resp.json()
    token = data["access_token"]
    expires_at = datetime.fromtimestamp(data["expires_at"] / 1000) - timedelta(minutes=2)
    _gigachat_token = {"value": token, "expires": expires_at}
    return token


def _call_gigachat(prompt: str) -> str:
    token = _get_gigachat_token()
    resp = requests.post(
        "https://api.giga.chat/v1/chat/completions",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        json={
            "model": os.getenv("GIGACHAT_MODEL", "GigaChat"),
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.1,
            "max_tokens": 1000,
        },
        timeout=30,
        verify=False,
    )
    resp.raise_for_status()
    return resp.json()["choices"][0]["message"]["content"]


def _llm_json(prompt: str):
    provider = os.getenv("LLM_PROVIDER", "").lower()
    if provider != "gigachat":
        return None
    try:
        raw = _call_gigachat(prompt)
        raw = raw.strip()
        raw = re.sub(r"^```(?:json)?|```$", "", raw, flags=re.MULTILINE).strip()
        return json.loads(raw)
    except Exception as e:
        app.logger.warning(f"GigaChat failed: {e}")
        return None


# ============================================================
# Парсер задачи
# ============================================================

def parse_task_llm(text: str):
    today = datetime.now().date()

    def next_weekday(target):
        days_ahead = (target - today.weekday()) % 7
        if days_ahead == 0:
            days_ahead = 7
        return (today + timedelta(days=days_ahead)).isoformat()

    weekday_names = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье"]

    prompt = TASK_PROMPT.format(
        today=today.isoformat(),
        weekday=weekday_names[today.weekday()],
        next_mon=next_weekday(0),
        next_tue=next_weekday(1),
        next_wed=next_weekday(2),
        next_thu=next_weekday(3),
        next_fri=next_weekday(4),
        next_sat=next_weekday(5),
        next_sun=next_weekday(6),
        text=text,
    )
    data = _llm_json(prompt)
    if not isinstance(data, dict):
        return None
    try:
        deadline = data.get("deadline")
        if deadline:
            deadline = str(deadline)[:10]
            datetime.fromisoformat(deadline)
        else:
            deadline = None
        importance = max(1, min(5, int(data.get("importance") or 3)))
        return {
            "title": str(data.get("title") or text).strip(),
            "deadline": deadline or None,
            "duration_hours": float(data.get("duration_hours") or 1),
            "importance": importance,
            "continuous": bool(data.get("continuous", False)),
            "source": "llm",
        }
    except Exception:
        return None


def parse_task_rules(text: str) -> dict:
    text_lower = text.lower()
    result = {
        "title": text.strip(),
        "deadline": None,
        "duration_hours": 1.0,
        "importance": 3,
        "continuous": False,
        "source": "rules",
    }

    hours_match = re.search(r"(\d+(?:[.,]\d+)?)\s*(час|ч\b)", text_lower)
    minutes_match = re.search(r"(\d+)\s*(минут|мин\b)", text_lower)
    if hours_match:
        result["duration_hours"] = float(hours_match.group(1).replace(",", "."))
    elif minutes_match:
        result["duration_hours"] = int(minutes_match.group(1)) / 60.0

    if any(w in text_lower for w in ["срочно", "критично", "высокий приоритет", "очень важно"]):
        result["importance"] = 5
    elif any(w in text_lower for w in ["важно", "выше среднего"]):
        result["importance"] = 4
    elif any(w in text_lower for w in ["не срочно", "низкий приоритет", "потом"]):
        result["importance"] = 2

    if any(w in text_lower for w in ["не делить", "целиком", "непрерывн"]):
        result["continuous"] = True

    weekdays = {
        "понедельник": 0, "вторник": 1, "среда": 2, "среду": 2,
        "четверг": 3, "пятница": 4, "пятницу": 4,
        "суббота": 5, "субботу": 5, "воскресенье": 6,
    }
    today = datetime.now().date()
    if "сегодня" in text_lower:
        result["deadline"] = today.isoformat()
    elif "завтра" in text_lower:
        result["deadline"] = (today + timedelta(days=1)).isoformat()
    elif "выходн" in text_lower:
        days_ahead = (5 - today.weekday()) % 7
        if days_ahead == 0:
            days_ahead = 7
        result["deadline"] = (today + timedelta(days=days_ahead)).isoformat()
    else:
        for name, wd in weekdays.items():
            if name in text_lower:
                days_ahead = (wd - today.weekday()) % 7 or 7
                result["deadline"] = (today + timedelta(days=days_ahead)).isoformat()
                break

    months = {
        "января": 1, "февраля": 2, "марта": 3, "апреля": 4, "мая": 5, "июня": 6,
        "июля": 7, "августа": 8, "сентября": 9, "октября": 10, "ноября": 11, "декабря": 12,
    }
    dm = re.search(r"(\d{1,2})\s+(" + "|".join(months) + ")", text_lower)
    if dm and not result["deadline"]:
        day, month = int(dm.group(1)), months[dm.group(2)]
        try:
            d = datetime(today.year, month, day).date()
            if d < today:
                d = datetime(today.year + 1, month, day).date()
            result["deadline"] = d.isoformat()
        except ValueError:
            pass

    deadline_markers = (
        "понедельник", "вторник", "среду", "четверг", "пятниц[уа]",
        "субботу", "воскресенье", "января", "февраля", "марта", "апреля",
        "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря",
        r"\d{1,2}\.\d{1,2}", r"\d{1,2}",
    )
    markers_re = "|".join(deadline_markers)
    title = re.sub(
        r"(к\s+(?:" + markers_re + r")|"
        r"до выходн\w*|завтра|сегодня|\d+(?:[.,]\d+)?\s*(час|ч|минут|мин)\w*|"
        r"срочно|очень важно|важно|критично|высокий приоритет|выше среднего|"
        r"низкий приоритет|не срочно|потом|не делить|целиком|непрерывн\w*)",
        "", text, flags=re.IGNORECASE,
    )
    result["title"] = re.sub(r"\s+", " ", title).strip(" ,.") or text.strip()
    return result


def parse_task(text: str) -> dict:
    return parse_task_llm(text) or parse_task_rules(text)


# ============================================================
# Парсер занятости
# ============================================================

def parse_busy_llm(text: str):
    prompt = BUSY_PROMPT.format(today=datetime.now().date().isoformat(), text=text)
    data = _llm_json(prompt)
    if not isinstance(data, list):
        if isinstance(data, dict) and isinstance(data.get("slots"), list):
            data = data["slots"]
        else:
            return None
    out = []
    for item in data:
        if not isinstance(item, dict):
            continue
        days = item.get("days") or []
        start = item.get("start") or "09:00"
        end = item.get("end") or "18:00"
        title = item.get("title") or "Занято"
        if all(isinstance(x, int) and 0 <= x <= 6 for x in days):
            out.append({"days": days, "start": start, "end": end, "title": title})
    return out or None


def parse_busy_rules(text: str) -> list:
    text_lower = text.lower()
    m = re.search(r"с\s*(\d{1,2})[:.]?(\d{0,2})\s*до\s*(\d{1,2})[:.]?(\d{0,2})", text_lower)
    if not m:
        return []
    h1, m1, h2, m2 = m.group(1), m.group(2) or "00", m.group(3), m.group(4) or "00"
    start = f"{int(h1):02d}:{int(m1):02d}"
    end = f"{int(h2):02d}:{int(m2):02d}"
    days = list(range(5))
    if "выходн" in text_lower:
        days = [5, 6]
    return [{"days": days, "start": start, "end": end, "title": "Занято"}]


# ============================================================
# Приоритеты и дедлайны
# ============================================================

def importance_label(imp: int) -> str:
    return {1: "Необязательно", 2: "Низкий", 3: "Средний", 4: "Выше среднего", 5: "Высокий"}.get(imp, "Средний")


def deadline_status(task: dict) -> str:
    if not task.get("deadline"):
        return ""
    today = datetime.now().date()
    d = datetime.fromisoformat(task["deadline"]).date()
    days = (d - today).days
    if days < 0:
        return "Просрочено"
    if days == 0:
        return "Сегодня"
    if days == 1:
        return "Завтра"
    if days <= 3:
        return f"Через {days} дн."
    return ""


def compute_priority(task: dict) -> float:
    now = datetime.now().date()
    deadline = datetime.fromisoformat(task["deadline"]).date() if task["deadline"] else now + timedelta(days=30)
    days_left = max((deadline - now).days, 0)
    return round(task["importance"] * 2 + 10 / (days_left + 1) + 1 / (task["duration_hours"] + 1), 2)


# ============================================================
# Свободные окна и расписание
# ============================================================

def hhmm_to_min(s: str) -> int:
    h, m = s.split(":")
    return int(h) * 60 + int(m)


def min_to_hhmm(x: int) -> str:
    return f"{x // 60:02d}:{x % 60:02d}"


def free_windows_for_date(date_obj, busy_list: list, window=AVAILABLE_WINDOW):
    w_start = hhmm_to_min(window["start"])
    w_end = hhmm_to_min(window["end"])
    weekday = date_obj.weekday()
    busy_intervals = []
    for s in busy_list:
        if weekday in s["days"]:
            busy_intervals.append((hhmm_to_min(s["start"]), hhmm_to_min(s["end"])))
    busy_intervals.sort()

    free = []
    cur = w_start
    for b_start, b_end in busy_intervals:
        if b_end <= cur:
            continue
        if b_start > cur:
            free.append((cur, min(b_start, w_end)))
        cur = max(cur, b_end)
        if cur >= w_end:
            break
    if cur < w_end:
        free.append((cur, w_end))
    return [(a, b) for a, b in free if b - a > 0]


def build_schedule_random(tasks_list: list, busy_list: list, horizon_days: int = 14,
                          existing_schedule: list = None):
    if existing_schedule is None:
        existing_schedule = []

    now = datetime.now()
    today = now.date()
    now_minutes = now.hour * 60 + now.minute + 10

    occupied = {}
    for slot in existing_schedule:
        d = datetime.fromisoformat(slot["date"]).date()
        occupied.setdefault(d, []).append((hhmm_to_min(slot["start"]), hhmm_to_min(slot["end"])))

    sorted_tasks = sorted(tasks_list, key=compute_priority, reverse=True)

    windows_by_date = {}
    for offset in range(horizon_days):
        d = today + timedelta(days=offset)
        wins = free_windows_for_date(d, busy_list)
        if d in occupied:
            occ = sorted(occupied[d])
            new_wins = []
            for a, b in wins:
                cur = a
                for o_start, o_end in occ:
                    if o_end <= cur:
                        continue
                    if o_start >= b:
                        break
                    if o_start > cur:
                        new_wins.append((cur, min(o_start, b)))
                    cur = max(cur, o_end)
                if cur < b:
                    new_wins.append((cur, b))
            wins = new_wins
        if d == today:
            new_wins = []
            for a, b in wins:
                if b <= now_minutes:
                    continue
                new_wins.append((max(a, now_minutes), b))
            wins = new_wins
        windows_by_date[d] = wins

    schedule_days = {d: {"tasks": []} for d in windows_by_date}
    remaining_by_date = {d: [list(w) for w in windows_by_date[d]] for d in windows_by_date}

    warnings = []

    for task in sorted_tasks:
        remaining_min = int(round(task["duration_hours"] * 60))
        deadline = (
            datetime.fromisoformat(task["deadline"]).date()
            if task.get("deadline")
            else today + timedelta(days=horizon_days - 1)
        )
        if deadline < today:
            deadline = today

        candidate_windows = []
        for d in range(horizon_days):
            date = today + timedelta(days=d)
            if date > deadline:
                break
            for idx, w in enumerate(remaining_by_date.get(date, [])):
                free_len = w[1] - w[0]
                if free_len <= 0:
                    continue
                if task.get("continuous"):
                    if free_len >= remaining_min:
                        candidate_windows.append((date, idx))
                else:
                    candidate_windows.append((date, idx))

        if not candidate_windows:
            warnings.append({
                "title": task["title"],
                "left_minutes": remaining_min,
                "deadline": task.get("deadline"),
                "continuous": task.get("continuous", False),
                "message": (
                    f"«{task['title']}» не помещается до дедлайна"
                    + (" (задача непрерывная — нельзя разбивать)" if task.get("continuous") else "")
                ),
            })
            continue

        if task.get("continuous"):
            random.shuffle(candidate_windows)
            placed = False
            for date, idx in candidate_windows:
                w = remaining_by_date[date][idx]
                free_len = w[1] - w[0]
                if free_len >= remaining_min:
                    max_offset = free_len - remaining_min
                    offset = random.randint(0, max_offset) if max_offset > 0 else 0
                    start = w[0] + offset
                    end = start + remaining_min
                    schedule_days[date]["tasks"].append({
                        "task_id": task["id"], "title": task["title"],
                        "start": min_to_hhmm(start), "end": min_to_hhmm(end),
                        "importance": task["importance"],
                        "importance_label": importance_label(task["importance"]),
                    })
                    new_w = []
                    if start > w[0]:
                        new_w.append((w[0], start))
                    if end < w[1]:
                        new_w.append((end, w[1]))
                    remaining_by_date[date].pop(idx)
                    for nw in reversed(new_w):
                        remaining_by_date[date].insert(idx, list(nw))
                    placed = True
                    break
            if not placed:
                warnings.append({
                    "title": task["title"], "left_minutes": remaining_min,
                    "deadline": task.get("deadline"), "continuous": True,
                    "message": f"«{task['title']}» не помещается до дедлайна (непрерывная)",
                })
        else:
            random.shuffle(candidate_windows)
            for date, idx in candidate_windows:
                if remaining_min <= 0:
                    break
                if idx >= len(remaining_by_date[date]):
                    continue
                w = remaining_by_date[date][idx]
                free_len = w[1] - w[0]
                if free_len <= 0:
                    continue
                take = min(free_len, remaining_min)
                max_offset = free_len - take
                offset = random.randint(0, max_offset) if max_offset > 0 else 0
                start = w[0] + offset
                end = start + take
                schedule_days[date]["tasks"].append({
                    "task_id": task["id"], "title": task["title"],
                    "start": min_to_hhmm(start), "end": min_to_hhmm(end),
                    "importance": task["importance"],
                    "importance_label": importance_label(task["importance"]),
                })
                remaining_min -= take
                new_w = []
                if start > w[0]:
                    new_w.append((w[0], start))
                if end < w[1]:
                    new_w.append((end, w[1]))
                remaining_by_date[date].pop(idx)
                for nw in reversed(new_w):
                    remaining_by_date[date].insert(idx, list(nw))
            if remaining_min > 0:
                warnings.append({
                    "title": task["title"], "left_minutes": remaining_min,
                    "deadline": task.get("deadline"), "continuous": False,
                    "message": f"«{task['title']}» не помещается до дедлайна",
                })

    schedule = []
    for d in sorted(schedule_days):
        if schedule_days[d]["tasks"]:
            schedule.append({
                "date": d.isoformat(),
                "tasks": sorted(schedule_days[d]["tasks"], key=lambda x: x["start"]),
            })
    return {"schedule": schedule, "warnings": warnings}


# ============================================================
# Авторизация
# ============================================================

def login_required(f):
    from functools import wraps

    @wraps(f)
    def wrapper(*args, **kwargs):
        if not current_user_id():
            return redirect(url_for("login"))
        return f(*args, **kwargs)

    return wrapper


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "GET":
        if current_user_id():
            return redirect(url_for("index"))
        mode = request.args.get("mode", "login")
        return render_template("login.html", mode=mode, error=None)

    mode = request.form.get("mode", "login")
    username = request.form.get("username", "").strip()
    password = request.form.get("password", "")

    if not username or not password:
        return render_template("login.html", mode=mode, error="Введите логин и пароль")

    conn = get_db()
    cur = conn.cursor()

    if mode == "register":
        cur.execute("SELECT id FROM users WHERE username = %s", (username,))
        if cur.fetchone():
            cur.close()
            conn.close()
            return render_template("login.html", mode="register", error="Такой логин уже занят")
        pw_hash = generate_password_hash(password)
        cur.execute("INSERT INTO users (username, password_hash) VALUES (%s, %s) RETURNING id",
                    (username, pw_hash))
        user_id = cur.fetchone()[0]
        conn.commit()
        cur.close()
        conn.close()
        session["user_id"] = user_id
        session["username"] = username
        return redirect(url_for("index"))

    cur.execute("SELECT id, password_hash FROM users WHERE username = %s", (username,))
    row = cur.fetchone()
    cur.close()
    conn.close()
    if not row or not check_password_hash(row[1], password):
        return render_template("login.html", mode="login", error="Неверный логин или пароль")
    session["user_id"] = row[0]
    session["username"] = username
    return redirect(url_for("index"))


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# ============================================================
# Маршруты (основные)
# ============================================================

@app.route("/")
@login_required
def index():
    return render_template("index.html", username=session.get("username"))


@app.route("/api/tasks", methods=["GET"])
@login_required
def get_tasks():
    user_id = current_user_id()
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        "SELECT id, title, deadline, duration_hours, importance, continuous, parsed_by, done "
        "FROM tasks WHERE user_id = %s ORDER BY done ASC, deadline IS NULL, deadline, importance DESC",
        (user_id,)
    )
    rows = cur.fetchall()
    cur.close()
    conn.close()
    result = []
    for r in rows:
        item = {
            "id": r[0],
            "title": r[1],
            "deadline": r[2],
            "duration_hours": r[3],
            "importance": r[4],
            "continuous": bool(r[5]),
            "parsed_by": r[6],
            "done": bool(r[7]),
        }
        item["importance_label"] = importance_label(item["importance"])
        item["deadline_status"] = deadline_status(item)
        result.append(item)
    return jsonify(result)


@app.route("/api/tasks", methods=["POST"])
@login_required
def add_task():
    user_id = current_user_id()
    data = request.get_json()
    text = data.get("text", "").strip()
    if not text:
        return jsonify({"error": "Пустой текст"}), 400

    parsed = parse_task(text)

    importance_raw = data.get("importance")
    if importance_raw in (None, "", 0):
        importance = parsed["importance"]
    else:
        importance = int(importance_raw)

    duration_raw = data.get("duration_hours")
    if duration_raw in (None, "", 0):
        duration = parsed["duration_hours"]
    else:
        duration = float(duration_raw)

    deadline = data.get("deadline") or parsed["deadline"]
    continuous = bool(data.get("continuous", parsed.get("continuous", False)))

    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO tasks (user_id, title, deadline, duration_hours, importance, continuous, parsed_by) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (user_id, parsed["title"], deadline, duration, importance, int(continuous), parsed.get("source", "rules"))
    )
    task_id = cur.fetchone()[0]
    conn.commit()
    cur.close()
    conn.close()

    task = {
        "id": task_id,
        "title": parsed["title"],
        "deadline": deadline,
        "duration_hours": duration,
        "importance": importance,
        "continuous": continuous,
        "done": False,
        "parsed_by": parsed.get("source", "rules"),
        "importance_label": importance_label(importance),
        "deadline_status": deadline_status({"deadline": deadline}),
    }
    return jsonify(task), 201


@app.route("/api/tasks/<int:task_id>", methods=["DELETE"])
@login_required
def delete_task(task_id):
    user_id = current_user_id()
    conn = get_db()
    cur = conn.cursor()
    cur.execute("DELETE FROM tasks WHERE id = %s AND user_id = %s", (task_id, user_id))
    cur.execute("DELETE FROM schedule WHERE task_id = %s AND user_id = %s", (task_id, user_id))
    conn.commit()
    cur.close()
    conn.close()
    return jsonify({"ok": True})


@app.route("/api/tasks/<int:task_id>/done", methods=["POST"])
@login_required
def toggle_done(task_id):
    user_id = current_user_id()
    data = request.get_json() or {}
    done = 1 if data.get("done") else 0
    conn = get_db()
    cur = conn.cursor()
    cur.execute("UPDATE tasks SET done = %s WHERE id = %s AND user_id = %s", (done, task_id, user_id))
    if done:
        cur.execute("DELETE FROM schedule WHERE task_id = %s AND user_id = %s", (task_id, user_id))
    conn.commit()
    cur.close()
    conn.close()
    return jsonify({"ok": True})


@app.route("/api/busy", methods=["GET"])
@login_required
def get_busy():
    user_id = current_user_id()
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT id, days, start_time, end_time, title FROM busy_slots WHERE user_id = %s", (user_id,))
    rows = cur.fetchall()
    cur.close()
    conn.close()
    result = []
    for r in rows:
        days_val = r[1]
        try:
            days_val = json.loads(days_val)
        except Exception:
            days_val = []
        result.append({
            "id": r[0],
            "days": days_val,
            "start": r[2],
            "end": r[3],
            "title": r[4],
        })
    return jsonify(result)


@app.route("/api/busy", methods=["POST"])
@login_required
def add_busy():
    user_id = current_user_id()
    data = request.get_json()
    days = data.get("days") or []
    if not days or not data.get("start") or not data.get("end"):
        return jsonify({"error": "Заполните дни, начало и конец"}), 400
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO busy_slots (user_id, days, start_time, end_time, title) VALUES (%s, %s, %s, %s, %s) RETURNING id",
        (user_id, json.dumps([int(d) for d in days]), data["start"], data["end"], data.get("title") or "Занято")
    )
    slot_id = cur.fetchone()[0]
    conn.commit()
    cur.close()
    conn.close()
    slot = {
        "id": slot_id,
        "days": [int(d) for d in days],
        "start": data["start"],
        "end": data["end"],
        "title": data.get("title") or "Занято",
    }
    return jsonify(slot), 201


@app.route("/api/busy/<int:slot_id>", methods=["DELETE"])
@login_required
def delete_busy(slot_id):
    user_id = current_user_id()
    conn = get_db()
    cur = conn.cursor()
    cur.execute("DELETE FROM busy_slots WHERE id = %s AND user_id = %s", (slot_id, user_id))
    conn.commit()
    cur.close()
    conn.close()
    return jsonify({"ok": True})


@app.route("/api/busy/parse", methods=["POST"])
@login_required
def parse_busy():
    text = (request.get_json() or {}).get("text", "").strip()
    if not text:
        return jsonify({"error": "Пустой текст"}), 400
    slots = parse_busy_llm(text) or parse_busy_rules(text)
    for s in slots:
        s.setdefault("title", "Занято")
    return jsonify(slots)


@app.route("/api/busy/parse_add", methods=["POST"])
@login_required
def parse_busy_and_add():
    user_id = current_user_id()
    text = (request.get_json() or {}).get("text", "").strip()
    if not text:
        return jsonify({"error": "Пустой текст"}), 400
    parsed = parse_busy_llm(text) or parse_busy_rules(text)
    added = []
    conn = get_db()
    cur = conn.cursor()
    for s in parsed:
        title = s.get("title") or "Занято"
        cur.execute(
            "INSERT INTO busy_slots (user_id, days, start_time, end_time, title) VALUES (%s, %s, %s, %s, %s) RETURNING id",
            (user_id, json.dumps(s["days"]), s["start"], s["end"], title)
        )
        added.append({
            "id": cur.fetchone()[0],
            "days": s["days"],
            "start": s["start"],
            "end": s["end"],
            "title": title,
        })
    conn.commit()
    cur.close()
    conn.close()
    return jsonify(added), 201


# ============================================================
# Расписание
# ============================================================

@app.route("/api/schedule", methods=["GET"])
@login_required
def get_schedule():
    user_id = current_user_id()
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        "SELECT date, start_time, end_time, task_id, title, importance, importance_label "
        "FROM schedule WHERE user_id = %s ORDER BY date, start_time",
        (user_id,)
    )
    rows = cur.fetchall()
    cur.close()
    conn.close()

    grouped = {}
    for r in rows:
        date, start_time, end_time, task_id, title, imp, imp_label = r
        grouped.setdefault(date, []).append({
            "task_id": task_id,
            "title": title,
            "start": start_time,
            "end": end_time,
            "importance": imp,
            "importance_label": imp_label,
        })

    schedule = [{"date": d, "tasks": grouped[d]} for d in sorted(grouped)]
    return jsonify({"schedule": schedule, "warnings": []})


@app.route("/api/schedule/build", methods=["POST"])
@login_required
def build_and_save_schedule():
    user_id = current_user_id()
    data = request.get_json() or {}
    horizon = int(data.get("horizon") or 14)

    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT id, title, deadline, duration_hours, importance, continuous, parsed_by "
                "FROM tasks WHERE user_id = %s AND done = 0", (user_id,))
    task_rows = cur.fetchall()
    cur.execute("SELECT days, start_time, end_time, title FROM busy_slots WHERE user_id = %s", (user_id,))
    busy_rows = cur.fetchall()

    tasks_list = []
    for r in task_rows:
        tasks_list.append({
            "id": r[0], "title": r[1], "deadline": r[2],
            "duration_hours": r[3], "importance": r[4],
            "continuous": bool(r[5]), "parsed_by": r[6],
        })
    busy_list = []
    for r in busy_rows:
        try:
            days_val = json.loads(r[0])
        except Exception:
            days_val = []
        busy_list.append({"days": days_val, "start": r[1], "end": r[2], "title": r[3]})

    result = build_schedule_random(tasks_list, busy_list, horizon_days=horizon)

    cur2 = conn.cursor()
    cur2.execute("DELETE FROM schedule WHERE user_id = %s", (user_id,))
    for day in result["schedule"]:
        for t in day["tasks"]:
            cur2.execute(
                "INSERT INTO schedule (user_id, date, start_time, end_time, task_id, title, importance, importance_label) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                (user_id, day["date"], t["start"], t["end"], t["task_id"], t["title"],
                 t["importance"], t["importance_label"])
            )
    conn.commit()
    cur.close()
    cur2.close()
    conn.close()
    return jsonify(result)


@app.route("/api/schedule/add", methods=["POST"])
@login_required
def add_to_schedule():
    user_id = current_user_id()
    data = request.get_json() or {}
    horizon = int(data.get("horizon") or 14)

    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT id, title, deadline, duration_hours, importance, continuous, parsed_by "
                "FROM tasks WHERE user_id = %s AND done = 0", (user_id,))
    all_tasks = cur.fetchall()
    cur.execute("SELECT DISTINCT task_id FROM schedule WHERE user_id = %s", (user_id,))
    scheduled_ids = {r[0] for r in cur.fetchall()}

    new_tasks = []
    for r in all_tasks:
        item = {
            "id": r[0], "title": r[1], "deadline": r[2],
            "duration_hours": r[3], "importance": r[4],
            "continuous": bool(r[5]), "parsed_by": r[6],
        }
        if item["id"] not in scheduled_ids:
            new_tasks.append(item)

    if not new_tasks:
        cur.close()
        conn.close()
        return jsonify({"schedule": [], "warnings": [], "added": 0})

    cur.execute("SELECT days, start_time, end_time, title FROM busy_slots WHERE user_id = %s", (user_id,))
    busy_rows = cur.fetchall()
    busy_list = []
    for r in busy_rows:
        try:
            days_val = json.loads(r[0])
        except Exception:
            days_val = []
        busy_list.append({"days": days_val, "start": r[1], "end": r[2], "title": r[3]})

    cur.execute("SELECT date, start_time, end_time FROM schedule WHERE user_id = %s", (user_id,))
    existing = [{"date": r[0], "start": r[1], "end": r[2]} for r in cur.fetchall()]

    result = build_schedule_random(new_tasks, busy_list, horizon_days=horizon, existing_schedule=existing)

    cur2 = conn.cursor()
    for day in result["schedule"]:
        for t in day["tasks"]:
            cur2.execute(
                "INSERT INTO schedule (user_id, date, start_time, end_time, task_id, title, importance, importance_label) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                (user_id, day["date"], t["start"], t["end"], t["task_id"], t["title"],
                 t["importance"], t["importance_label"])
            )
    conn.commit()
    cur.close()
    cur2.close()
    conn.close()
    return jsonify({"schedule": result["schedule"], "warnings": result["warnings"], "added": len(new_tasks)})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True)
