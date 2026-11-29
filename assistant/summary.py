"""Функція 5. Executive summary: набір розрахованих метрик → короткий текст для стейкхолдера."""
from __future__ import annotations

from dataclasses import dataclass

import pandas as pd
from pydantic import BaseModel, Field

from . import llm, prompts
from .data import Dataset
from .factcheck import FactCheckReport, escape_dollars, fact_check, highlight

KPI_SQL = """
WITH p AS (SELECT DATE '{start}' AS d0, DATE '{end}' + 1 AS d1, DATE '{end}' - DATE '{start}' + 1 AS days)
SELECT
  (SELECT count(*) FROM registrations, p WHERE reg_dt >= d0 AND reg_dt < d1) AS new_users,
  (SELECT count(DISTINCT (user_id, CAST(session_start_dt AS DATE))) / max(days)
     FROM sessions, p WHERE session_start_dt >= d0 AND session_start_dt < d1) AS avg_dau,
  (SELECT avg(duration) / 60 FROM sessions, p WHERE session_start_dt >= d0 AND session_start_dt < d1)
     AS avg_session_min,
  (SELECT sum(amount_usd) FROM payments, p WHERE pay_dt >= d0 AND pay_dt < d1) AS revenue,
  (SELECT count(DISTINCT user_id) FROM payments, p WHERE pay_dt >= d0 AND pay_dt < d1) AS payers,
  (SELECT count(*) FROM payments, p WHERE pay_dt >= d0 AND pay_dt < d1) AS payments,
  (SELECT count(DISTINCT (user_id, CAST(dt AS DATE))) / max(days)
     FROM activities_aggregated, p WHERE dt >= d0 AND dt < d1) AS avg_active_users_activities,
  (SELECT sum(activity_cnt) FROM activities_aggregated, p WHERE dt >= d0 AND dt < d1 AND activity_type = 4)
     AS messages
"""

KPI_LABELS = {
    "new_users": "Нові користувачі",
    "avg_dau": "Середній DAU (за сесіями)",
    "avg_session_min": "Середня тривалість сесії, хв",
    "revenue": "Виручка, $",
    "payers": "Платники",
    "payments": "Кількість оплат",
    "arppu": "ARPPU, $",
    "avg_check": "Середній чек, $",
    "avg_active_users_activities": "Середня кількість активних користувачів (за діями)",
    "messages": "Надіслані повідомлення",
}


def compute_kpis(ds: Dataset, period: tuple[str, str], prev_period: tuple[str, str]) -> pd.DataFrame:
    """KPI за період і попередній період + зміна у %. Усі числа рахує DuckDB."""
    def one(p):
        row = ds.sql(KPI_SQL.format(start=p[0], end=p[1])).iloc[0].to_dict()
        row["arppu"] = row["revenue"] / row["payers"] if row["payers"] else None
        row["avg_check"] = row["revenue"] / row["payments"] if row["payments"] else None
        return row
    cur, prev = one(period), one(prev_period)
    rows = []
    for k, label in KPI_LABELS.items():
        c, p = cur.get(k), prev.get(k)
        change = round(100 * (c / p - 1), 1) if c is not None and p else None
        rows.append({"metric": k, "label": label, "current": round(float(c), 2) if c is not None else None,
                     "previous": round(float(p), 2) if p is not None else None, "change_pct": change})
    return pd.DataFrame(rows)


class ExecSummary(BaseModel):
    headline: str = Field(description="одне речення — головне за період")
    what_happened: list[str] = Field(description="2–4 пункти з цифрами")
    why_it_matters: str
    next_steps: list[str] = Field(description="2–4 конкретні дії")
    caveats: list[str] = Field(description="обмеження даних, які варто знати")


@dataclass
class SummaryResult:
    kpis: pd.DataFrame
    summary: ExecSummary
    factcheck: FactCheckReport
    period: str
    prev_period: str

    def to_markdown(self) -> str:
        s, fc = self.summary, self.factcheck
        h = lambda t: highlight(t, fc)  # noqa: E731
        return "\n".join([
            f"### 📝 Executive summary · {self.period} (vs {self.prev_period})",
            f"> **{h(s.headline)}**",
            "\n**Що сталося**\n" + "\n".join(f"- {h(x)}" for x in s.what_happened),
            f"\n**Чому це важливо.** {h(s.why_it_matters)}",
            "\n**Що робити далі**\n" + "\n".join(f"{i}. {h(x)}" for i, x in enumerate(s.next_steps, 1)),
            "\n**Застереження**\n" + "\n".join(f"- {h(x)}" for x in s.caveats),
            f"\n{fc.badge()}",
        ])

    def _repr_markdown_(self) -> str:
        return escape_dollars(self.to_markdown())


def executive_summary(kpis: pd.DataFrame | dict, period: str, prev_period: str, audience: str = "CEO",
                      context: str = "", version: str | None = None) -> SummaryResult:
    """kpis — таблиця з compute_kpis або будь-який dict метрик. context — додаткові факти від аналітика."""
    ver = version or prompts.CURRENT["summary"]
    shown = kpis
    if isinstance(kpis, pd.DataFrame):
        if ver >= "v3" and {"current", "previous", "change_pct"} <= set(kpis.columns):
            # напрямок і абсолютну зміну рахує код — модель не повинна вгадувати знак
            shown = kpis.assign(
                delta=(kpis["current"] - kpis["previous"]).round(2),
                direction=kpis["change_pct"].map(lambda c: "без змін" if c is None or abs(c) < 0.5
                                                 else ("зростання" if c > 0 else "падіння")))
        table = shown.to_markdown(index=False)
    else:
        table = "\n".join(f"- {k}: {v}" for k, v in kpis.items())
    p = prompts.get("summary", version)
    if ver == "v1":
        system, user = p["system"], p["user"].format(metrics=table)
    else:
        system = p["system"].format(audience=audience)
        user = p["user"].format(period=period, prev_period=prev_period, metrics=table, context=context or "немає")
    out = llm.ask_json("summary", system, user, ExecSummary, temperature=0.3)
    kpi_df = kpis if isinstance(kpis, pd.DataFrame) else pd.DataFrame([kpis])
    return SummaryResult(kpi_df, out, fact_check(out, shown, context, period, prev_period), period, prev_period)
