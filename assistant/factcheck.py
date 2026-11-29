"""Власна функція: «антигалюцинатор» — програмна перевірка чисел у тексті LLM.

Ідея: LLM ніколи не рахує числа сама — вона отримує їх у вхідних даних. Тому кожне
число, яке з'явилося у відповіді моделі, має знайтися серед вхідних (еталонних)
чисел з урахуванням округлення, відсотків і скорочень «тис.» / «млн».
Число, якого немає в еталоні, позначається як ⚠️ «не підтверджено» — це або
галюцинація, або нове обчислення моделі, яке аналітик має перевірити вручну.

Дати («5 квітня», 19.04, 2024-05-10) теж перевіряються: дата з тексту має бути
серед дат у вхідних даних (вигадана дата — така сама галюцинація, як вигадане число).
Свідомо ігноруються: роки, час (11:04), ідентифікатори на кшталт F03 / I2, а також
малі цілі числа ≤ 10 без одиниць виміру («5 гіпотез», «7 днів», «топ-3»).
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any, Iterable

import numpy as np
import pandas as pd
from pydantic import BaseModel

# Пробіли, які трапляються як роздільники тисяч.
_SP = "[    ]"
NUMBER_RE = re.compile(
    r"(?<![\w.,])"                                   # перед числом немає літери/цифри (F03, A1 тощо)
    r"(?P<sign>[−\-+])?"
    r"(?P<cur>\$|USD\s?)?"
    r"(?P<num>\d{1,3}(?:" + _SP + r"\d{3})+(?:[.,]\d+)?"  # 137 226 або 92 240,5
    r"|\d{1,3}(?:,\d{3})+(?:\.\d+)?"                 # 92,240 або 1,234.5
    r"|\d+(?:[.,]\d+)?)"                             # 3,38 / 3.38 / 15042
    r"(?P<unit>\s?%|\s?п\.\s?п\.|\s?pp|\s?тис\.?|\s?млн|\s?k\b|\s?K\b|\s?\$|\s?USD|\s?дол\.?)?"
    r"(?![\w])",
    re.UNICODE,
)
UA_MONTHS_GEN = {"січня": 1, "лютого": 2, "березня": 3, "квітня": 4, "травня": 5, "червня": 6, "липня": 7,
                 "серпня": 8, "вересня": 9, "жовтня": 10, "листопада": 11, "грудня": 12}
# шаблони дат → (місяць, день); рік не порівнюємо (дані охоплюють один рік)
DATE_PATTERNS = [
    (re.compile(r"\b(\d{4})-(\d{2})-(\d{2})(?:[ T]\d{2}:\d{2}(?::\d{2})?)?"), lambda m: (int(m[2]), int(m[3]))),
    (re.compile(r"\b(\d{1,2})\.(\d{2})\.(\d{4}|\d{2})\b"), lambda m: (int(m[2]), int(m[1]))),
    (re.compile(r"\b(\d{1,2})\s+(" + "|".join(UA_MONTHS_GEN) + r")(?:\s+\d{4}(?:\s+року|\s?р\.)?)?", re.I),
     lambda m: (UA_MONTHS_GEN[m[2].lower()], int(m[1]))),
]
TIME_RE = re.compile(r"\b\d{1,2}:\d{2}\b")
SHORT_DATE_RE = re.compile(r"^(\d{1,2})\.(\d{2})$")  # 19.04 без одиниць: або дата, або число
SKIP_KEYS = {"sql", "fact_ids", "issue_ids", "chart", "priority", "severity", "confidence"}


@dataclass
class NumberMention:
    raw: str
    value: float
    unit: str
    decimals: int
    field: str
    status: str = "unverified"  # verified | unverified | ignored
    matched: float | None = None
    alt_date: int | None = None  # для «19.04»: можлива дата (місяць*100 + день)


@dataclass
class FactCheckReport:
    mentions: list[NumberMention] = field(default_factory=list)

    @property
    def checked(self) -> list[NumberMention]:
        return [m for m in self.mentions if m.status != "ignored"]

    @property
    def verified(self) -> list[NumberMention]:
        return [m for m in self.mentions if m.status == "verified"]

    @property
    def unverified(self) -> list[NumberMention]:
        return [m for m in self.mentions if m.status == "unverified"]

    @property
    def share_verified(self) -> float:
        return len(self.verified) / len(self.checked) if self.checked else 1.0

    @property
    def ok(self) -> bool:
        return not self.unverified

    def badge(self) -> str:
        n, v = len(self.checked), len(self.verified)
        if n == 0:
            return "🔎 Чисел і дат для перевірки немає"
        if self.ok:
            return f"✅ Перевірка чисел і дат: {v}/{n} підтверджено даними"
        bad = ", ".join(sorted({m.raw.strip() for m in self.unverified}))
        return f"⚠️ Перевірка чисел і дат: {v}/{n} підтверджено; не знайдено в даних: {bad}"

    def table(self) -> pd.DataFrame:
        return pd.DataFrame([
            {"поле": m.field, "у тексті": m.raw.strip(), "значення": m.value,
             "статус": m.status, "еталон": m.matched}
            for m in self.mentions
        ])

    def _repr_markdown_(self) -> str:
        return self.badge()


# ----------------------------------------------------------------------------- парсинг

def _to_float(num: str) -> tuple[float, int]:
    s = re.sub(_SP, "", num)
    if re.fullmatch(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?", s):  # англійські тисячі
        s = s.replace(",", "")
    else:
        s = s.replace(",", ".")
    decimals = len(s.split(".")[1]) if "." in s else 0
    return float(s), decimals


def _blank(m: re.Match) -> str:
    return " " * len(m.group(0))


def extract_numbers(text: str, field_name: str = "") -> list[NumberMention]:
    """Знаходить у тексті всі числа (з одиницями виміру) і дати; повертає їх значення."""
    out: list[NumberMention] = []
    masked = text
    for rx, md in DATE_PATTERNS:  # спершу дати — і «вирізаємо» їх, щоб не плутати з числами
        for m in rx.finditer(masked):
            month, day = md(m)
            if 1 <= month <= 12 and 1 <= day <= 31:
                out.append(NumberMention(raw=m.group(0), value=month * 100 + day, unit="date", decimals=0,
                                         field=field_name))
        masked = rx.sub(_blank, masked)
    masked = TIME_RE.sub(_blank, masked)  # час (11:04) не перевіряємо
    for m in NUMBER_RE.finditer(masked):
        num, unit = m.group("num"), (m.group("unit") or "").strip()
        value, decimals = _to_float(num)
        cur = bool(m.group("cur")) or unit in {"$", "USD", "дол", "дол."}
        mult = 1.0
        if unit.startswith("тис") or unit in {"k", "K"}:
            mult = 1_000.0
        elif unit == "млн":
            mult = 1_000_000.0
        mention = NumberMention(raw=m.group(0), value=value * mult, unit=unit if not cur else "$",
                                decimals=decimals - int(round(math.log10(mult))),  # 15 тис. → до тисяч
                                field=field_name)
        is_pct = unit.startswith("%") or unit.startswith("п") or unit == "pp"
        if not unit and not cur:
            sd = SHORT_DATE_RE.match(num)
            if sd and 1 <= int(sd.group(1)) <= 31 and 1 <= int(sd.group(2)) <= 12:
                mention.alt_date = int(sd.group(2)) * 100 + int(sd.group(1))   # «19.04» — можливо дата
            elif decimals == 0 and 1990 <= value <= 2100:
                mention.status = "ignored"      # рік
            elif decimals == 0 and value <= 10:
                mention.status = "ignored"      # «5 гіпотез», «7 днів»
        if is_pct:
            mention.unit = "%"
        out.append(mention)
    return out


# ----------------------------------------------------------------------------- еталон

def _flatten(obj: Any, nums: list[float], dates: set[int]) -> None:
    """Збирає з еталонних даних усі числа і дати (місяць*100 + день)."""
    if obj is None or isinstance(obj, bool):
        return
    if isinstance(obj, (pd.Timestamp, np.datetime64)) or hasattr(obj, "month") and hasattr(obj, "day"):
        ts = pd.Timestamp(obj)
        if not pd.isna(ts):
            dates.add(ts.month * 100 + ts.day)
    elif isinstance(obj, (int, float, np.integer, np.floating)):
        if not (isinstance(obj, float) and math.isnan(obj)):
            nums.append(float(obj))
    elif isinstance(obj, str):
        for m in extract_numbers(obj):
            if m.unit == "date":
                dates.add(int(m.value))
            elif m.status != "ignored":
                nums.append(m.value)
                if m.alt_date:
                    dates.add(m.alt_date)
    elif isinstance(obj, BaseModel):
        _flatten(obj.model_dump(), nums, dates)
    elif isinstance(obj, dict):
        for v in obj.values():
            _flatten(v, nums, dates)
    elif isinstance(obj, pd.DataFrame):
        num = obj.select_dtypes("number")
        nums.extend(float(x) for x in num.to_numpy().ravel() if pd.notna(x))
        for col in obj.columns.difference(num.columns):
            if pd.api.types.is_datetime64_any_dtype(obj[col]):
                dates.update(int(d.month * 100 + d.day) for d in obj[col].dropna())
            else:
                for v in obj[col].dropna().head(200):
                    _flatten(v, nums, dates)
        if not isinstance(obj.index, pd.RangeIndex):
            _flatten(list(obj.index), nums, dates)
    elif isinstance(obj, pd.Series):
        _flatten(obj.to_dict(), nums, dates)
    elif isinstance(obj, (list, tuple, set, np.ndarray, pd.Index)):
        for v in obj:
            _flatten(v, nums, dates)


def collect_reference(*objs: Any) -> tuple[np.ndarray, set[int]]:
    nums: list[float] = []
    dates: set[int] = set()
    for o in objs:
        _flatten(o, nums, dates)
    arr = np.unique(np.abs(np.array(nums, dtype=float))) if nums else np.array([])
    return arr, dates


def reference_numbers(*objs: Any) -> np.ndarray:
    return collect_reference(*objs)[0]


def _matches(m: NumberMention, refs: np.ndarray, rel_tol: float) -> float | None:
    if refs.size == 0:
        return None
    x = abs(m.value)
    round_tol = 0.5 * 10 ** (-m.decimals) if m.decimals > -9 else 0
    candidates = [refs]
    if m.unit == "%":
        candidates.append(refs[refs <= 1.5] * 100)   # частки 0.0338 → 3.38%
    for cand in candidates:
        if cand.size == 0:
            continue
        diff = np.abs(cand - x)
        tol = np.maximum(round_tol + 1e-9, rel_tol * cand)
        hit = np.where(diff <= tol)[0]
        if hit.size:
            return float(cand[hit[np.argmin(diff[hit])]])
    return None


# ----------------------------------------------------------------------------- API

def collect_texts(obj: Any, prefix: str = "") -> list[tuple[str, str]]:
    """Усі текстові поля відповіді LLM (крім SQL та ідентифікаторів)."""
    if isinstance(obj, BaseModel):
        obj = obj.model_dump()
    if isinstance(obj, str):
        return [(prefix or "text", obj)]
    out: list[tuple[str, str]] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in SKIP_KEYS:
                continue
            out += collect_texts(v, f"{prefix}.{k}" if prefix else k)
    elif isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            out += collect_texts(v, f"{prefix}[{i}]")
    return out


def fact_check(llm_output: Any, *reference: Any, rel_tol: float = 0.01) -> FactCheckReport:
    """Перевіряє, що кожне число у відповіді LLM є у вхідних даних.

    llm_output — текст або Pydantic-об'єкт / dict з відповіддю моделі;
    reference  — будь-які еталонні дані: dict, DataFrame, список, текст фактів тощо
                 (з них беруться всі числа і всі дати).
    rel_tol    — допустима відносна похибка (1 % за замовчуванням) — понад похибку округлення.
    """
    refs, ref_dates = collect_reference(*reference)
    report = FactCheckReport()
    for field_name, text in collect_texts(llm_output):
        for m in extract_numbers(text, field_name):
            if m.status == "ignored":
                pass
            elif m.unit == "date":
                if int(m.value) in ref_dates:
                    m.status, m.matched = "verified", m.value
            else:
                hit = _matches(m, refs, rel_tol)
                if hit is None and m.alt_date in ref_dates:
                    hit = m.alt_date
                if hit is not None:
                    m.status, m.matched = "verified", hit
            report.mentions.append(m)
    return report


def highlight(text: str, report: FactCheckReport) -> str:
    """Позначає в тексті непідтверджені числа символом ⚠️ (для Markdown-виводу)."""
    bad = sorted({m.raw.strip() for m in report.unverified}, key=len, reverse=True)
    for raw in bad:
        text = re.sub(r"(?<![\w.,])" + re.escape(raw) + r"(?![\w])", f"**{raw}**⚠️", text)
    return text


def escape_dollars(md: str) -> str:
    """Екранує $ поза блоками коду: інакше Jupyter/GitHub рендерять «$1.55 проти $0.46» як формулу."""
    parts = md.split("```")
    for i in range(0, len(parts), 2):  # парні частини — поза ```код```
        parts[i] = re.sub(r"(?<!\\)\$", r"\\$", parts[i])
    return "```".join(parts)


def check_ids(ids: Iterable[str], known: Iterable[str]) -> tuple[list[str], list[str]]:
    """Розділяє посилання LLM на відомі й вигадані ідентифікатори (F03, I2 тощо)."""
    known = set(known)
    ok, bad = [], []
    for i in ids:
        (ok if i in known else bad).append(i)
    return ok, bad
