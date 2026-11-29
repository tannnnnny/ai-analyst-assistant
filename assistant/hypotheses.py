"""Функція 2. Генерація гіпотез, обґрунтованих цифрами з датасету.

Пайплайн:
1. Код будує «факти» — статистично значущі відмінності між сегментами (z-тест для
   часток, t-тест Велча для середніх) і часові патерни (аномальні дні, тренди, день тижня).
2. LLM отримує лише ці факти з ідентифікаторами F01, F02, ... і формулює гіпотези,
   посилаючись на факти.
3. Код перевіряє, що посилання існують, а числа в тексті збігаються з фактами.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field
from scipy import stats

from . import llm, prompts
from .data import Dataset, lab3_user_dims
from .factcheck import FactCheckReport, escape_dollars, check_ids, fact_check, highlight

# ===================================================================== вітрина користувачів (Lab 3)

LAB3_METRICS = {
    "paid_7d": "частка користувачів, які оплатили хоча б раз за 7 днів після реєстрації",
    "revenue_7d": "виручка на користувача за 7 днів після реєстрації, $",
    "sessions_7d": "кількість сесій за 7 днів",
    "minutes_7d": "сумарний час у застосунку за 7 днів, хв",
    "retained_d1": "частка користувачів із сесією на наступний день після реєстрації (retention D1)",
    "retained_d7": "частка користувачів із сесією на 7-й день після реєстрації (retention D7)",
    "messaged_7d": "частка користувачів, які написали хоча б одне повідомлення за 7 днів",
    "likes_7d": "кількість лайків за 7 днів",
}
LAB3_DIMS = ["country", "platform", "gender", "age_group", "ab_group", "reg_weekday"]


def build_user_mart(ds: Dataset, start: str = "2024-04-20", end: str = "2024-05-03") -> pd.DataFrame:
    """Когорта нових користувачів і їхні метрики за перші 7 днів (однакове вікно для всіх)."""
    ds.register("user_dims", lab3_user_dims(ds))
    return ds.sql(f"""
        WITH cohort AS (
            SELECT d.*, CAST(reg_dt AS DATE) AS reg_date
            FROM user_dims d
            WHERE reg_dt >= DATE '{start}' AND reg_dt < DATE '{end}' + INTERVAL 1 DAY
        ),
        s AS (
            SELECT c.user_id,
                   count(*) AS sessions_7d,
                   sum(s.duration) / 60.0 AS minutes_7d,
                   max(CASE WHEN CAST(s.session_start_dt AS DATE) = c.reg_date + 1 THEN 1 ELSE 0 END) AS retained_d1,
                   max(CASE WHEN CAST(s.session_start_dt AS DATE) = c.reg_date + 7 THEN 1 ELSE 0 END) AS retained_d7
            FROM cohort c JOIN sessions s USING (user_id)
            WHERE s.session_start_dt >= c.reg_dt AND s.session_start_dt < c.reg_date + 8
            GROUP BY 1
        ),
        p AS (
            SELECT c.user_id, count(*) AS payments_7d, sum(amount_usd) AS revenue_7d
            FROM cohort c JOIN payments p USING (user_id)
            WHERE p.pay_dt >= c.reg_dt AND p.pay_dt < c.reg_dt + INTERVAL 7 DAY
            GROUP BY 1
        ),
        a AS (
            SELECT c.user_id,
                   sum(activity_cnt) FILTER (WHERE activity_type = 4) AS messages_7d,
                   sum(activity_cnt) FILTER (WHERE activity_type = 1) AS likes_7d
            FROM cohort c JOIN activities_aggregated a USING (user_id)
            WHERE CAST(a.dt AS DATE) BETWEEN c.reg_date AND c.reg_date + 6
            GROUP BY 1
        )
        SELECT c.user_id, c.reg_date, c.country, c.platform, c.gender, c.age_group, c.ab_group,
               dayname(c.reg_date) AS reg_weekday,
               coalesce(s.sessions_7d, 0) AS sessions_7d,
               round(coalesce(s.minutes_7d, 0), 1) AS minutes_7d,
               coalesce(s.retained_d1, 0) AS retained_d1,
               coalesce(s.retained_d7, 0) AS retained_d7,
               CASE WHEN p.payments_7d > 0 THEN 1 ELSE 0 END AS paid_7d,
               coalesce(p.revenue_7d, 0) AS revenue_7d,
               CASE WHEN coalesce(a.messages_7d, 0) > 0 THEN 1 ELSE 0 END AS messaged_7d,
               coalesce(a.likes_7d, 0) AS likes_7d
        FROM cohort c LEFT JOIN s USING (user_id) LEFT JOIN p USING (user_id) LEFT JOIN a USING (user_id)
    """)


def lab3_daily(ds: Dataset, start: str = "2024-04-20", end: str = "2024-05-10") -> pd.DataFrame:
    """Щоденні продуктові метрики (повні дні після зміни вибірки 19.04)."""
    return ds.sql(f"""
        WITH days AS (SELECT CAST(range AS DATE) AS day FROM range(DATE '{start}', DATE '{end}' + 1, INTERVAL 1 DAY)),
        reg AS (SELECT CAST(reg_dt AS DATE) AS day, count(*) AS new_users FROM registrations GROUP BY 1),
        ses AS (SELECT CAST(session_start_dt AS DATE) AS day, count(DISTINCT user_id) AS dau,
                       round(avg(duration) / 60, 2) AS avg_session_min FROM sessions GROUP BY 1),
        pay AS (SELECT CAST(pay_dt AS DATE) AS day, round(sum(amount_usd), 2) AS revenue,
                       count(DISTINCT user_id) AS payers FROM payments GROUP BY 1),
        act AS (SELECT CAST(dt AS DATE) AS day, count(DISTINCT user_id) AS active_in_activities,
                       sum(activity_cnt) FILTER (WHERE activity_type = 4) AS messages
                FROM activities_aggregated GROUP BY 1)
        SELECT day, new_users, dau, avg_session_min, revenue, payers, active_in_activities, messages
        FROM days LEFT JOIN reg USING (day) LEFT JOIN ses USING (day) LEFT JOIN pay USING (day)
                  LEFT JOIN act USING (day)
        ORDER BY day
    """).set_index("day")


# ===================================================================== факти (код)

def _fmt(v: float, binary: bool) -> str:
    return f"{100 * v:.2f}%" if binary else (f"{v:.2f}" if abs(v) < 100 else f"{v:.0f}")


def _p_fmt(p: float) -> str:
    return "< 0.001" if p < 0.001 else f"= {p:.3f}"


def segment_facts(df: pd.DataFrame, dims: list[str], metrics: dict[str, str], min_n: int = 300,
                  alpha: float = 0.01, min_rel: float = 0.10, per_dim: int = 4, top_k: int = 18) -> list[dict]:
    """Порівнює кожен сегмент з рештою користувачів за кожною метрикою.

    Бінарні метрики (0/1) — z-тест для двох часток, інші — t-тест Велча.
    Залишає значущі (p < alpha) і помітні (|відносна різниця| ≥ min_rel) відмінності.
    """
    found = []
    for dim in dims:
        for seg, part in df.groupby(dim, observed=True):
            rest = df[df[dim] != seg]
            if len(part) < min_n or len(rest) < min_n:
                continue
            for m in metrics:
                a, b = part[m].astype(float), rest[m].astype(float)
                binary = set(df[m].dropna().unique()) <= {0, 1}
                v1, v2 = a.mean(), b.mean()
                if v2 == 0 or np.isnan(v1) or np.isnan(v2):
                    continue
                if binary:
                    p_pool = (a.sum() + b.sum()) / (len(a) + len(b))
                    se = np.sqrt(p_pool * (1 - p_pool) * (1 / len(a) + 1 / len(b)))
                    z = (v1 - v2) / se if se else 0.0
                    p = 2 * stats.norm.sf(abs(z))
                else:
                    z, p = stats.ttest_ind(a, b, equal_var=False)
                rel = v1 / v2 - 1
                if p < alpha and abs(rel) >= min_rel:
                    found.append({"kind": "segment", "dimension": dim, "segment": str(seg), "metric": m,
                                  "n": len(a), "value": v1, "rest_value": v2, "rel_diff_pct": 100 * rel,
                                  "ratio": v1 / v2, "p_value": p, "z": abs(float(z)), "binary": binary})
    found.sort(key=lambda f: -f["z"])
    out, per_dim_count, seen = [], {}, set()
    for f in found:  # різноманітність: не більше per_dim фактів на розріз, без дублю сегмент+метрика
        key = (f["dimension"], f["segment"], f["metric"])
        if per_dim_count.get(f["dimension"], 0) >= per_dim or key in seen:
            continue
        seen.add(key)
        per_dim_count[f["dimension"]] = per_dim_count.get(f["dimension"], 0) + 1
        times = (f"у {f['ratio']:.2f} раза більше" if f["ratio"] >= 1 else f"у {1 / f['ratio']:.2f} раза менше")
        f["text"] = (f"{f['dimension']} = {f['segment']} (n = {f['n']}): {f['metric']} = "
                     f"{_fmt(f['value'], f['binary'])} проти {_fmt(f['rest_value'], f['binary'])} у решти "
                     f"({f['rel_diff_pct']:+.1f}%, {times}, p {_p_fmt(f['p_value'])})")
        out.append(f)
        if len(out) >= top_k:
            break
    return out


def time_facts(daily: pd.DataFrame, z_thr: float = 4.0, trend_thr: float = 0.2) -> list[dict]:
    """Часові патерни у щоденних метриках: аномальні дні, тренд, ефект дня тижня."""
    out = []
    for m in daily.columns:
        s = daily[m].astype(float).dropna()
        if len(s) < 14:
            continue
        med = s.median()
        mad = 1.4826 * (s - med).abs().median() or s.std()
        anomalies = []
        for day, v in s.items():
            z = (v - med) / mad if mad else 0
            if abs(z) >= z_thr:
                anomalies.append(day)
                out.append({"kind": "anomaly_day", "metric": m, "day": f"{pd.Timestamp(day):%Y-%m-%d}",
                            "value": float(v), "median": float(med), "ratio": float(v / med) if med else None,
                            "text": f"Аномальний день {pd.Timestamp(day):%Y-%m-%d}: {m} = {v:.0f} при медіані "
                                    f"{med:.0f} за період (у {v / med:.2f} раза, робастний z = {z:.1f})"})
        clean = s.drop(anomalies)  # тренд і день тижня рахуємо без аномальних днів
        first, last = clean.iloc[:7].mean(), clean.iloc[-7:].mean()
        change = last / first - 1
        if abs(change) >= trend_thr:
            out.append({"kind": "trend", "metric": m, "first_week_mean": float(first),
                        "last_week_mean": float(last), "change_pct": 100 * change,
                        "text": f"Тренд {m}: середнє за перші 7 днів періоду {first:.1f}, за останні 7 днів "
                                f"{last:.1f} ({100 * change:+.1f}%)"
                                f"{'; аномальні дні виключено' if anomalies else ''}"})
        # ефект дня тижня — відносно ковзного 7-денного середнього, щоб тренд не заважав
        rel = (clean / clean.rolling(7, center=True, min_periods=5).mean()).dropna()
        if len(rel) >= 14:
            wd = rel.groupby(pd.to_datetime(rel.index).day_name()).mean()
            top_day, top_v = wd.idxmax(), wd.max()
            if top_v - 1 >= 0.08:
                out.append({"kind": "weekday", "metric": m, "weekday": top_day, "uplift_pct": 100 * (top_v - 1),
                            "text": f"День тижня: у {top_day} {m} в середньому на {100 * (top_v - 1):.1f}% вище "
                                    f"за ковзне 7-денне середнє"})
    return out


# ===================================================================== LLM

class Hypothesis(BaseModel):
    title: str = Field(description="гіпотеза одним реченням")
    fact_ids: list[str] = Field(description="ідентифікатори фактів, на які спирається гіпотеза (F01...)")
    reasoning: str = Field(description="обґрунтування з цифрами з фактів")
    possible_cause: str
    how_to_check: str
    priority: Literal["high", "medium", "low"]


class HypothesesOut(BaseModel):
    hypotheses: list[Hypothesis]


@dataclass
class HypothesesResult:
    facts: list[dict]
    hypotheses: list[Hypothesis]
    checks: list[FactCheckReport] = field(default_factory=list)
    bad_refs: list[list[str]] = field(default_factory=list)

    def facts_table(self) -> pd.DataFrame:
        return pd.DataFrame([{"id": f["id"], "тип": f["kind"], "факт": f["text"]} for f in self.facts])

    def to_markdown(self) -> str:
        md = [f"### 💡 Гіпотези ({len(self.hypotheses)}) на основі {len(self.facts)} фактів"]
        for i, (h, fc, bad) in enumerate(zip(self.hypotheses, self.checks, self.bad_refs), 1):
            md.append(f"**{i}. {h.title}**  \n`{h.priority}` · факти: {', '.join(h.fact_ids) or '—'}"
                      f"{' · ⚠️ неіснуючі посилання: ' + ', '.join(bad) if bad else ''}  \n"
                      f"*Обґрунтування:* {highlight(h.reasoning, fc)}  \n"
                      f"*Можлива причина:* {h.possible_cause}  \n"
                      f"*Як перевірити:* {h.how_to_check}  \n{fc.badge()}\n")
        return "\n".join(md)

    def _repr_markdown_(self) -> str:
        return escape_dollars(self.to_markdown())


def suggest_hypotheses(facts: list[dict], context: str, metrics: dict[str, str], n: int = 7,
                       version: str | None = None, sample: pd.DataFrame | None = None) -> HypothesesResult:
    """Генерує n гіпотез. facts — результат segment_facts/time_facts (їм присвоюються id F01...)."""
    for i, f in enumerate(facts, 1):
        f["id"] = f"F{i:02d}"
    p = prompts.get("hypotheses", version)
    if (version or prompts.CURRENT["hypotheses"]) == "v1":
        user = p["user"].format(sample=(sample.head(30).to_string() if sample is not None else ""), n=n)
    else:
        user = p["user"].format(context=context, n=n,
                                metrics="\n".join(f"- {k}: {v}" for k, v in metrics.items()),
                                facts="\n".join(f"{f['id']}: {f['text']}" for f in facts))
    out = llm.ask_json("hypotheses", p["system"], user, HypothesesOut, temperature=0.4)
    by_id = {f["id"]: f for f in facts}
    res = HypothesesResult(facts, out.hypotheses)
    for h in out.hypotheses:
        ok, bad = check_ids(h.fact_ids, by_id)
        res.bad_refs.append(bad)
        # числа в гіпотезі звіряємо з фактами, на які вона посилається (а якщо їх немає — з усіма)
        refs = [by_id[i] for i in ok] or facts
        extra = [user] if (version or prompts.CURRENT["hypotheses"]) == "v1" else []  # v1 бачила лише вибірку рядків
        res.checks.append(fact_check(h, refs, [f["text"] for f in refs], context, *extra))
    return res
