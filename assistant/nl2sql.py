"""Функція 3. Natural Language → SQL (DuckDB) з видимим кодом, захистом і автовиправленням."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal

import duckdb
import matplotlib.pyplot as plt
import pandas as pd
from pydantic import BaseModel, Field

from . import llm, prompts
from .data import Dataset
from .factcheck import FactCheckReport, escape_dollars, fact_check, highlight

FORBIDDEN_FUNCS = re.compile(
    r"\b(read_\w+|glob|parquet_scan|csv_scan|sniff_csv|getenv|query_table|query)\s*\(", re.I)


class UnsafeSQLError(ValueError):
    pass


def validate_sql(sql: str) -> str:
    """Пропускає лише ОДИН запит типу SELECT без функцій читання файлів.

    Тип запиту визначає парсер DuckDB (extract_statements), а не регулярний вираз,
    тому «SELECT 1; DROP TABLE x» чи «DELETE FROM ...» не пройдуть.
    Друга лінія захисту — з'єднання з enable_external_access = false (див. Dataset).
    """
    sql = (sql or "").strip().rstrip(";").strip()
    if not sql:
        raise UnsafeSQLError("Порожній SQL")
    statements = duckdb.extract_statements(sql)  # синтаксична помилка → duckdb.ParserException
    if len(statements) != 1:
        raise UnsafeSQLError(f"Дозволено лише один запит, отримано {len(statements)}")
    if statements[0].type != duckdb.StatementType.SELECT:
        raise UnsafeSQLError(f"Дозволено лише SELECT, отримано {statements[0].type.name}")
    if FORBIDDEN_FUNCS.search(sql):
        raise UnsafeSQLError("Функції читання файлів заборонені")
    return sql


class SQLAnswer(BaseModel):
    # УСІ поля обов'язкові (без значень за замовчуванням): поле зі значенням за замовчуванням
    # не потрапляє в "required" JSON Schema, і модель його пропускала — див. prompts.md.
    can_answer: bool = Field(description="чи можна відповісти на питання за цими даними")
    reason: str = Field(description="якщо can_answer = false — чому не можна відповісти; інакше порожній рядок")
    sql: str = Field(description="один SQL-запит SELECT (DuckDB); порожній рядок, якщо can_answer = false")
    explanation: str = Field(description="як рахується відповідь, 1–3 речення")
    assumptions: list[str] = Field(description="як трактовано неоднозначності")
    chart: Literal["none", "bar", "line"] = Field(description="який графік підходить до результату")


UA_MONTHS = {1: "січень", 2: "лютий", 3: "березень", 4: "квітень", 5: "травень", 6: "червень", 7: "липень",
             8: "серпень", 9: "вересень", 10: "жовтень", 11: "листопад", 12: "грудень"}


def calendar(ds: Dataset) -> str:
    """Готові межі періодів відносно «сьогодні» (останньої дати в даних) — щоб LLM не рахувала дати."""
    now = ds.max_date()
    today = now.normalize()
    mins = sorted(df[c].min() for df in ds.tables.values() for c in df.columns
                  if pd.api.types.is_datetime64_any_dtype(df[c]))
    start = mins[len(mins) // 2].normalize() if mins else today  # медіана мінімумів — без «давніх» хвостів
    week = today - pd.Timedelta(days=today.weekday())
    d = lambda x: f"{x:%Y-%m-%d}"  # noqa: E731
    month = today.replace(day=1)
    prev_month = (month - pd.Timedelta(days=1)).replace(day=1)
    rows = [
        f"- «сьогодні» (остання дата в даних): {d(today)}; дані за цей день неповні (до {now:%H:%M})",
        f"- основний період даних: {d(start)} … {d(today)}",
        f"- поточний тиждень (неповний): >= {d(week)}",
        f"- минулий тиждень (останній повний, пн–нд): >= {d(week - pd.Timedelta(days=7))} AND < {d(week)}",
        f"- позаминулий тиждень: >= {d(week - pd.Timedelta(days=14))} AND < {d(week - pd.Timedelta(days=7))}",
        f"- останні 7 повних днів: >= {d(today - pd.Timedelta(days=7))} AND < {d(today)}",
        f"- поточний місяць: >= {d(month)}; минулий місяць: >= {d(prev_month)} AND < {d(month)}",
    ]
    for m in pd.date_range(start.replace(day=1), today, freq="MS"):
        nxt = (m + pd.offsets.MonthBegin(1))
        rows.append(f"- {UA_MONTHS[m.month]} {m.year}: >= {d(m)} AND < {d(nxt)}")
    return "\n".join(rows)


class ShortAnswer(BaseModel):
    answer: str


@dataclass
class AskResult:
    question: str
    can_answer: bool
    reason: str = ""
    sql: str = ""
    explanation: str = ""
    assumptions: list[str] = field(default_factory=list)
    chart: str = "none"
    df: pd.DataFrame | None = None
    attempts: list[dict] = field(default_factory=list)
    blocked: str = ""
    answer: str = ""
    factcheck: FactCheckReport | None = None

    @property
    def ok(self) -> bool:
        return self.can_answer and self.df is not None and not self.blocked

    def to_markdown(self, max_rows: int = 12) -> str:
        md = [f"### ❓ {self.question}"]
        if self.blocked:
            md.append(f"🛑 **Запит заблоковано захистом:** {self.blocked}\n\n```sql\n{self.sql}\n```")
            return "\n".join(md)
        if not self.can_answer:
            md.append(f"🙅 **Асистент не може відповісти:** {self.reason}")
            return "\n".join(md)
        md.append(f"```sql\n{self.sql}\n```")
        md.append(f"**Логіка:** {self.explanation}")
        if self.assumptions:
            md.append("**Припущення:** " + "; ".join(self.assumptions))
        for i, a in enumerate(self.attempts, 1):
            md.append(f"🔧 Автовиправлення {i}: {a['problem'][:160]}")
        if self.df is not None:
            md.append(f"\n**Результат** ({len(self.df)} рядків):\n\n" +
                      self.df.head(max_rows).to_markdown(index=False, floatfmt=".2f"))
        else:
            md.append("❌ Не вдалося отримати коректний результат.")
        if self.answer:
            md.append(f"\n**Відповідь:** {highlight(self.answer, self.factcheck)}  \n{self.factcheck.badge()}")
        return "\n".join(md)

    def _repr_markdown_(self) -> str:
        return escape_dollars(self.to_markdown())

    def plot(self):
        if self.df is None or self.df.empty or self.chart == "none" or self.df.shape[1] < 2:
            return None
        num = self.df.select_dtypes("number").columns
        x = self.df.columns[0]
        ys = [c for c in num if c != x][:1]
        if not ys:
            return None
        fig, ax = plt.subplots(figsize=(8, 3.4))
        d = self.df.head(30)
        if self.chart == "line":
            ax.plot(d[x], d[ys[0]], color="#257DE0", lw=2, marker="o", ms=3)
            ax.tick_params(axis="x", labelrotation=45)
        else:
            ax.barh(d[x].astype(str)[::-1], d[ys[0]][::-1], color="#257DE0")
        ax.set_title(f"{ys[0]} by {x}", fontsize=11)
        ax.grid(alpha=0.25)
        ax.spines[["top", "right"]].set_visible(False)
        fig.tight_layout()
        return fig


def ask(question: str, ds: Dataset, *, max_fixes: int = 2, summarize: bool = True, max_rows: int = 1000,
        version: str | None = None, think: bool = False) -> AskResult:
    """Питання природною мовою → SQL → виконання → (коротка відповідь з перевіркою чисел).

    1. LLM отримує схему (таблиці, типи, опис колонок, приклади значень, зв'язки) і «сьогодні».
    2. SQL проходить validate_sql (лише SELECT) і виконується в DuckDB без доступу до файлів.
    3. Якщо помилка або порожній результат — LLM отримує текст помилки і виправляє запит.
    4. Результат (до 30 рядків) LLM переказує 1–3 реченнями; числа звіряються з таблицею.
    """
    today = f"{ds.max_date():%Y-%m-%d}"
    dates = [df[c] for df in ds.tables.values() for c in df.columns
             if pd.api.types.is_datetime64_any_dtype(df[c])]
    date_range = f"{min(d.min() for d in dates):%Y-%m-%d} … {today}" if dates else "невідомо"
    p = prompts.get("sql", version)
    system = p["system"].replace("{today}", today).replace("{calendar}", calendar(ds))
    user = p["user"].format(schema=ds.schema_text(), question=question)
    history: list[dict] = []
    ans = llm.ask_json("sql", system, user, SQLAnswer, temperature=0.0, think=think)
    res = AskResult(question, ans.can_answer, ans.reason, ans.sql, ans.explanation, ans.assumptions, ans.chart)
    if not ans.can_answer:
        return res

    empty_retry_used = False
    for _ in range(max_fixes + 1):
        res.sql, res.explanation, res.assumptions, res.chart = ans.sql, ans.explanation, ans.assumptions, ans.chart
        problem = None
        if not ans.sql.strip():  # модель сказала «можу відповісти», але не дала SQL
            problem = "Поле sql порожнє, хоча can_answer = true.\nПоверни повний SQL-запит у полі sql."
        else:
            try:
                sql = validate_sql(ans.sql)
                df = ds.con.sql(sql).limit(max_rows).df()
                if df.empty and not empty_retry_used:
                    empty_retry_used = True
                    problem = prompts.get("sql_fix", "empty")["user"].format(date_range=date_range, today=today)
                else:
                    res.df = df
                    break
            except UnsafeSQLError as exc:
                res.blocked = str(exc)
                return res
            except duckdb.Error as exc:
                problem = prompts.get("sql_fix", "v1")["user"].format(error=str(exc)[:800])
        res.attempts.append({"sql": ans.sql, "problem": problem.splitlines()[0] + " " +
                             (problem.splitlines()[1] if len(problem.splitlines()) > 1 else "")})
        history += [{"role": "user", "content": user}, {"role": "assistant", "content": ans.model_dump_json()}]
        user = problem
        ans = llm.ask_json("sql_fix", system, user, SQLAnswer, temperature=0.0, history=history, think=think)
        if not ans.can_answer:
            res.can_answer, res.reason = False, ans.reason
            return res

    if summarize and res.df is not None and not res.df.empty:
        pa = prompts.get("sql_answer", "v1")
        table = res.df.head(30).to_markdown(index=False, floatfmt=".2f")
        short = llm.ask_json("sql_answer", pa["system"],
                             pa["user"].format(question=question, n_rows=len(res.df), table=table), ShortAnswer)
        res.answer = short.answer
        res.factcheck = fact_check(short, res.df.head(30), table)
    return res
