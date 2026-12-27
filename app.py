from flask import Flask, render_template, request, jsonify
from datetime import datetime, timedelta
import re
import os
import json
import requests
from dotenv import load_dotenv

load_dotenv()

app = Flask(__name__)

tasks = []
busy_slots = []
next_id = 1
next_slot_id = 1

AVAILABLE_WINDOW = {"start": "07:00", "end": "23:00"}

_gigachat_token = {"value": None, "expires": None}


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
Сегодня {today}.
deadline должен быть строго в формате YYYY-MM-DD без времени (например "2026-12-28").
Если пользователь пишет "в понедельник", вычисли БЛИЖАЙШИЙ будущий понедельник относительно сегодня.
Если пользователь пишет "в следующий понедельник" — это понедельник следующей недели (не сегодня, если сегодня понедельник).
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

def _get_gigachat_token():
    global _gigachat_token
    now = datetime.now()
    if _gigachat_token["value"] and _gigachat_token["expires"] and now < _gigachat_token["expires"]:
        return _gigachat_token["value"]

    auth_key = os.getenv("GIGACHAT_CLIENT_SECRET", "")
    scope = os.getenv("GIGACHAT_SCOPE", "GIGACHAT_API_PERS")

    if not auth_key:
        raise RuntimeError("GIGACHAT_CLIENT_SECRET не задан в .env")

    resp = requests.post(
        "https://ngw.devices.sberbank.ru:9443/api/v2/oauth",
        headers={
            "Authorization": f"Basic {auth_key}",
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
            "RqUID": "6f0b1291-6f5b-4b6c-9d8f-1b2c3d4e5f6a",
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
        "https://gigachat.devices.sberbank.ru/api/v1/chat/completions",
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
# Парсер задачи (LLM → правила)
# ============================================================

def parse_task_llm(text: str):
    prompt = TASK_PROMPT.format(today=datetime.now().date().isoformat(), text=text)
    data = _llm_json(prompt)
    if not isinstance(data, dict):
        return None
    try:
        deadline = data.get("deadline")
        if deadline:
            # LLM может вернуть "2026-01-28T23:00:00" — берём только дату
            deadline = str(deadline)[:10]
            datetime.fromisoformat(deadline)  # проверка формата YYYY-MM-DD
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
        r"завтра|сегодня|\d+(?:[.,]\d+)?\s*(час|ч|минут|мин)\w*|"
        r"срочно|очень важно|важно|критично|высокий приоритет|выше среднего|"
        r"низкий приоритет|не срочно|потом|не делить|целиком|непрерывн\w*)",
        "", text, flags=re.IGNORECASE,
    )
    result["title"] = re.sub(r"\s+", " ", title).strip(" ,.") or text.strip()
    return result


def parse_task(text: str) -> dict:
    return parse_task_llm(text) or parse_task_rules(text)


# ============================================================
# Парсер занятости (LLM → правила)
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


def build_schedule(tasks_list: list, busy_list: list, horizon_days: int = 14):
    sorted_tasks = sorted(tasks_list, key=compute_priority, reverse=True)
    now = datetime.now()
    today = now.date()
    now_minutes = now.hour * 60 + now.minute + 10

    windows_by_date = {}
    for offset in range(horizon_days):
        d = today + timedelta(days=offset)
        wins = free_windows_for_date(d, busy_list)
        if d == today:
            new_wins = []
            for a, b in wins:
                if b <= now_minutes:
                    continue
                new_wins.append((max(a, now_minutes), b))
            wins = new_wins
        windows_by_date[d] = wins

    schedule_days = {d: {"tasks": [], "remaining": [list(w) for w in windows_by_date[d]]} for d in windows_by_date}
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

        date = today
        while remaining_min > 0 and date <= deadline and date in schedule_days:
            day_info = schedule_days[date]
            for win in day_info["remaining"]:
                if remaining_min <= 0:
                    break
                free_len = win[1] - win[0]
                if free_len <= 0:
                    continue
                if task.get("continuous"):
                    if free_len >= remaining_min:
                        start = win[0]
                        end = start + remaining_min
                        day_info["tasks"].append({
                            "id": task["id"], "title": task["title"],
                            "start": min_to_hhmm(start), "end": min_to_hhmm(end),
                            "importance": task["importance"],
                            "importance_label": importance_label(task["importance"]),
                        })
                        win[0] = end
                        remaining_min = 0
                else:
                    take = min(free_len, remaining_min)
                    start = win[0]
                    end = start + take
                    day_info["tasks"].append({
                        "id": task["id"], "title": task["title"],
                        "start": min_to_hhmm(start), "end": min_to_hhmm(end),
                        "importance": task["importance"],
                        "importance_label": importance_label(task["importance"]),
                    })
                    win[0] = end
                    remaining_min -= take
            date += timedelta(days=1)

        if remaining_min > 0:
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

    schedule = []
    for d in sorted(schedule_days):
        if schedule_days[d]["tasks"]:
            schedule.append({
                "date": d.isoformat(),
                "tasks": sorted(schedule_days[d]["tasks"], key=lambda x: x["start"]),
            })
    return {"schedule": schedule, "warnings": warnings}


# ============================================================
# Маршруты
# ============================================================

@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/tasks", methods=["GET"])
def get_tasks():
    result = []
    for t in tasks:
        item = dict(t)
        item["importance_label"] = importance_label(t["importance"])
        item["deadline_status"] = deadline_status(t)
        result.append(item)
    result.sort(key=lambda t: (t.get("deadline") or "9999-12-31", -t["importance"]))
    return jsonify(result)


@app.route("/api/tasks", methods=["POST"])
def add_task():
    global next_id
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

    task = {
        "id": next_id,
        "title": parsed["title"],
        "deadline": deadline,
        "duration_hours": duration,
        "importance": importance,
        "continuous": bool(data.get("continuous", parsed.get("continuous", False))),
        "parsed_by": parsed.get("source", "rules"),
    }
    next_id += 1
    tasks.append(task)
    task["importance_label"] = importance_label(task["importance"])
    task["deadline_status"] = deadline_status(task)
    return jsonify(task), 201


@app.route("/api/tasks/<int:task_id>", methods=["DELETE"])
def delete_task(task_id):
    global tasks
    tasks = [t for t in tasks if t["id"] != task_id]
    return jsonify({"ok": True})


@app.route("/api/busy", methods=["GET"])
def get_busy():
    return jsonify(busy_slots)


@app.route("/api/busy", methods=["POST"])
def add_busy():
    global next_slot_id
    data = request.get_json()
    days = data.get("days") or []
    if not days or not data.get("start") or not data.get("end"):
        return jsonify({"error": "Заполните дни, начало и конец"}), 400
    slot = {
        "id": next_slot_id,
        "days": [int(d) for d in days],
        "start": data["start"],
        "end": data["end"],
        "title": data.get("title") or "Занято",
    }
    next_slot_id += 1
    busy_slots.append(slot)
    return jsonify(slot), 201


@app.route("/api/busy/<int:slot_id>", methods=["DELETE"])
def delete_busy(slot_id):
    global busy_slots
    busy_slots = [s for s in busy_slots if s["id"] != slot_id]
    return jsonify({"ok": True})


@app.route("/api/busy/parse", methods=["POST"])
def parse_busy():
    text = (request.get_json() or {}).get("text", "").strip()
    if not text:
        return jsonify({"error": "Пустой текст"}), 400
    slots = parse_busy_llm(text) or parse_busy_rules(text)
    for s in slots:
        s.setdefault("title", "Занято")
    return jsonify(slots)


@app.route("/api/busy/parse_add", methods=["POST"])
def parse_busy_and_add():
    global next_slot_id
    text = (request.get_json() or {}).get("text", "").strip()
    if not text:
        return jsonify({"error": "Пустой текст"}), 400
    parsed = parse_busy_llm(text) or parse_busy_rules(text)
    added = []
    for s in parsed:
        slot = {
            "id": next_slot_id,
            "days": s["days"],
            "start": s["start"],
            "end": s["end"],
            "title": s.get("title") or "Занято",
        }
        next_slot_id += 1
        busy_slots.append(slot)
        added.append(slot)
    return jsonify(added), 201


@app.route("/api/schedule", methods=["GET"])
def get_schedule():
    horizon = int(request.args.get("horizon", 14))
    return jsonify(build_schedule(tasks, busy_slots, horizon_days=horizon))


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True)
