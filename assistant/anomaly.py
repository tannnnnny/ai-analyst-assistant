"""Функція 4. Пояснення аномалій: декомпозиція зміни метрики за розрізами + гіпотеза причини.

Код (не LLM) рахує:
* внесок кожного сегмента у зміну метрики між двома періодами (метрики нормовані на день);
* «надлишок» (excess) — наскільки зміна сегмента відрізняється від пропорційної:
  якщо всі сегменти змінились однаково, excess ≈ 0 і розріз нічого не пояснює;
* explained_share розрізу = Σ|excess| / (2·|загальна зміна|) ∈ [0, 1] — наскільки зміна
  нерівномірна саме за цим розрізом (1 — зміна зосереджена в одному малому сегменті);
* технічні перевірки: неповні дні, нові/зниклі сегменти (зміна вибірки), концентрація
  в окремих днях і в окремих користувачах, поведінка пов'язаних метрик.
LLM отримує ці таблиці і формулює гіпотезу причини та спосіб перевірки.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from pydantic import BaseModel, Field

from . import llm, prompts
from .data import Dataset, lab3_user_dims
from .factcheck import FactCheckReport, escape_dollars, fact_check, highlight

# назва → (опис, SQL подій: day, user_id, value [, додаткові розрізи])
LAB3_EVENT_METRICS: dict[str, tuple[str, str]] = {
    "dau": ("середня кількість унікальних користувачів із сесією за день (з таблиці sessions)",
            "SELECT DISTINCT CAST(session_start_dt AS DATE) AS day, user_id, 1 AS value FROM sessions"),
    "sessions": ("кількість сесій за день",
                 "SELECT CAST(session_start_dt AS DATE) AS day, user_id, 1 AS value FROM sessions"),
    "revenue": ("виручка за день, $",
                "SELECT CAST(pay_dt AS DATE) AS day, user_id, amount_usd AS value, "
                "CASE feature_type_id WHEN 1 THEN 'premium' ELSE 'vip' END AS purchase_type FROM payments"),
    "payments": ("кількість оплат за день",
                 "SELECT CAST(pay_dt AS DATE) AS day, user_id, 1 AS value, "
                 "CASE feature_type_id WHEN 1 THEN 'premium' ELSE 'vip' END AS purchase_type FROM payments"),
    "new_users": ("кількість нових реєстрацій за день",
                  "SELECT CAST(reg_dt AS DATE) AS day, user_id, 1 AS value FROM registrations"),
    "messages": ("кількість надісланих повідомлень за день",
                 "SELECT CAST(dt AS DATE) AS day, user_id, activity_cnt AS value "
                 "FROM activities_aggregated WHERE activity_type = 4"),
    "active_users_activities": ("середня кількість унікальних користувачів з будь-якою дією (лайк, візит, "
                                "повідомлення) за день — з таблиці activities_aggregated",
                                "SELECT DISTINCT CAST(dt AS DATE) AS day, user_id, 1 AS value FROM activities_aggregated"),
}
# пов'язані метрики: якщо вони НЕ змінились разом з основною — підозра на проблему з даними
RELATED = {"dau": ["active_users_activities", "revenue"], "sessions": ["dau", "active_users_activities"],
           "messages": ["active_users_activities"], "revenue": ["payments", "dau"],
           "payments": ["revenue"], "new_users": ["dau"], "active_users_activities": ["dau"]}
DIMS = ["country", "platform", "gender", "age_group", "ab_group", "user_type"]


def _n(v: float, d: int = 1) -> str:
    """Число з пробілом як роздільником тисяч: 26 375.0"""
    return f"{v:,.{d}f}".replace(",", " ")


def _period_mask(day: pd.Series, period: tuple[str, str]) -> pd.Series:
    return (day >= pd.Timestamp(period[0])) & (day <= pd.Timestamp(period[1]))


def decompose(events: pd.DataFrame, dims: list[str], base: tuple[str, str], test: tuple[str, str],
              top: int = 5) -> tuple[dict, pd.DataFrame, dict]:
    """Загальна функція декомпозиції для будь-якої адитивної метрики.

    events — рядки (day, value, <розрізи>...). Повертає:
    totals (база/тест на день, зміна), ranking розрізів за explained_share і таблиці сегментів.
    """
    ev = events.copy()
    ev["day"] = pd.to_datetime(ev["day"])
    b, t = ev[_period_mask(ev["day"], base)], ev[_period_mask(ev["day"], test)]
    nb = (pd.Timestamp(base[1]) - pd.Timestamp(base[0])).days + 1
    nt = (pd.Timestamp(test[1]) - pd.Timestamp(test[0])).days + 1
    tb, tt = b["value"].sum() / nb, t["value"].sum() / nt
    delta = tt - tb
    totals = {"base_per_day": round(float(tb), 2), "test_per_day": round(float(tt), 2),
              "delta_per_day": round(float(delta), 2),
              "change_pct": round(float(100 * delta / tb), 1) if tb else None, "base_days": nb, "test_days": nt}
    growth = tt / tb if tb else np.nan
    tables, ranking = {}, []
    for dim in dims:
        g = pd.DataFrame({"base": b.groupby(dim)["value"].sum() / nb,
                          "test": t.groupby(dim)["value"].sum() / nt}).fillna(0)
        g["delta"] = g["test"] - g["base"]
        g["change_pct"] = np.where(g["base"] > 0, 100 * g["delta"] / g["base"].replace(0, np.nan), np.nan)
        g["share_of_delta_pct"] = 100 * g["delta"] / delta if delta else np.nan
        g["excess"] = g["test"] - g["base"] * growth
        g["status"] = np.where(g["base"] == 0, "новий сегмент", np.where(g["test"] == 0, "сегмент зник", ""))
        share = float(min(1.0, g["excess"].abs().sum() / (2 * abs(delta)))) if delta else 0.0
        g = g.reindex(g["excess"].abs().sort_values(ascending=False).index).round(2)
        tables[dim] = g
        ranking.append({"dimension": dim, "explained_share": round(share, 3),
                        "new_or_vanished_segments": int((g["status"] != "").sum())})
    ranking = pd.DataFrame(ranking).sort_values("explained_share", ascending=False).reset_index(drop=True)
    return totals, ranking, {d: tables[d].head(top) for d in ranking["dimension"]}


class Driver(BaseModel):
    dimension: str
    segment: str
    evidence: str = Field(description="цифри з декомпозиції, що показують внесок сегмента")


class AnomalyExplanation(BaseModel):
    headline: str = Field(description="одне речення: що сталося")
    is_data_issue_likely: bool = Field(description="чи схоже на проблему з даними, а не реальну зміну поведінки")
    main_drivers: list[Driver]
    likely_cause: str
    alternative_causes: list[str]
    how_to_verify: list[str]
    confidence: Literal["high", "medium", "low"]


@dataclass
class AnomalyResult:
    metric: str
    base: tuple[str, str]
    test: tuple[str, str]
    totals: dict
    ranking: pd.DataFrame
    segments: dict[str, pd.DataFrame]
    checks: list[str]
    daily: pd.Series
    explanation: AnomalyExplanation | None = None
    factcheck: FactCheckReport | None = None
    unknown_drivers: list[str] = field(default_factory=list)

    def to_markdown(self) -> str:
        t = self.totals
        md = [f"### 📉 Чому змінилась метрика `{self.metric}`",
              f"База {self.base[0]}…{self.base[1]}: **{_n(t['base_per_day'])}**/день → "
              f"аналіз {self.test[0]}…{self.test[1]}: **{_n(t['test_per_day'])}**/день "
              f"(**{t['change_pct']:+.1f}%**)",
              "\n**Які розрізи пояснюють зміну** (explained_share):\n\n" +
              self.ranking.to_markdown(index=False)]
        if self.checks:
            md.append("\n**Технічні перевірки:**\n" + "\n".join(f"- {c}" for c in self.checks))
        e = self.explanation
        if e:
            md.append(f"\n**Висновок LLM:** {highlight(e.headline, self.factcheck)}  \n"
                      f"Підозра на проблему з даними: **{'так' if e.is_data_issue_likely else 'ні'}** · "
                      f"впевненість: **{e.confidence}**")
            for d in e.main_drivers:
                md.append(f"- драйвер `{d.dimension} = {d.segment}`: {highlight(d.evidence, self.factcheck)}")
            md.append(f"\n**Найімовірніша причина:** {highlight(e.likely_cause, self.factcheck)}")
            if e.alternative_causes:
                md.append("**Альтернативи:** " + "; ".join(e.alternative_causes))
            md.append("**Як перевірити:**\n" + "\n".join(f"{i}. {s}" for i, s in enumerate(e.how_to_verify, 1)))
            md.append(f"\n{self.factcheck.badge()}")
            if self.unknown_drivers:
                md.append(f"⚠️ Драйвери, яких немає в декомпозиції: {', '.join(self.unknown_drivers)}")
        return "\n".join(md)

    def _repr_markdown_(self) -> str:
        return escape_dollars(self.to_markdown())

    def plot(self):
        best = self.ranking.iloc[0]["dimension"]
        seg = self.segments[best]
        fig, axes = plt.subplots(1, 2, figsize=(12, 3.6), gridspec_kw={"width_ratios": [1.6, 1]})
        ax = axes[0]
        s = self.daily
        ax.plot(s.index, s.values, color="#191919", lw=1.8)
        for (a, b), col, lab in [(self.base, "#C2C2C2", "база"), (self.test, "#257DE0", "аналіз")]:
            ax.axvspan(pd.Timestamp(a), pd.Timestamp(b) + pd.Timedelta(hours=23), color=col, alpha=0.25, label=lab)
        ax.set_title(f"{self.metric} за день", fontsize=11)
        ax.legend(frameon=False, fontsize=9)
        ax.tick_params(axis="x", labelrotation=45, labelsize=8)
        ax = axes[1]
        d = seg["delta"][::-1]
        ax.barh([str(i) for i in d.index], d.values, color=["#DC3C3D" if v < 0 else "#006C10" for v in d.values])
        ax.set_title(f"Внесок у зміну за розрізом «{best}»", fontsize=11)
        ax.axvline(0, color="#666666", lw=0.8)
        for a in axes:
            a.grid(alpha=0.25)
            a.spines[["top", "right"]].set_visible(False)
        fig.tight_layout()
        return fig


def _events(ds: Dataset, metric: str) -> pd.DataFrame:
    if "user_dims" not in ds.tables:
        ds.register("user_dims", lab3_user_dims(ds))
    sql = LAB3_EVENT_METRICS[metric][1]
    return ds.sql(f"""
        SELECT e.*, d.country, d.platform, d.gender, d.age_group, d.ab_group,
               CASE WHEN e.day - CAST(d.reg_dt AS DATE) < 7 THEN 'new (< 7 days)' ELSE 'existing' END AS user_type
        FROM ({sql}) e LEFT JOIN user_dims d USING (user_id)
    """)


def _checks(ds: Dataset, metric: str, ev: pd.DataFrame, base, test, totals, segments) -> list[str]:
    out = []
    daily = ev.groupby("day")["value"].sum()
    daily.index = pd.to_datetime(daily.index)
    for name, period in (("базовому", base), ("аналізованому", test)):
        part = daily[_period_mask(pd.Series(daily.index, index=daily.index), period)]
        if len(part) >= 3:
            med = part.median()
            low = part[part < 0.6 * med]
            high = part[part > 1.8 * med]
            for d, v in low.items():
                out.append(f"У {name} періоді день {d:%Y-%m-%d} аномально низький: {_n(v, 0)} при медіані "
                           f"{_n(med, 0)} (можливо неповний день)")
            for d, v in high.items():
                out.append(f"У {name} періоді день {d:%Y-%m-%d} аномально високий: {_n(v, 0)} при медіані "
                           f"{_n(med, 0)} (у {v / med:.1f} раза) — зміна сконцентрована в окремих днях")
    max_day = ds.max_date()
    if pd.Timestamp(test[1]).date() >= max_day.date() or pd.Timestamp(base[1]).date() >= max_day.date():
        out.append(f"Період включає останній день даних {max_day:%Y-%m-%d}, дані за який є лише до "
                   f"{max_day:%H:%M} — день неповний")
    for dim, seg in segments.items():
        big = seg[(seg["status"] != "") & (seg["delta"].abs() >= 0.01 * abs(totals["delta_per_day"]))]
        for s, row in big.iterrows():  # дрібні сегменти (< 1 % зміни) не показуємо — це шум
            out.append(f"Розріз {dim}: сегмент «{s}» — {row['status']} (база {_n(row['base'])}/день, "
                       f"аналіз {_n(row['test'])}/день) — ознака зміни вибірки/логування")
    # концентрація в окремих користувачах
    if totals["delta_per_day"]:
        b = ev[_period_mask(pd.to_datetime(ev["day"]), base)].groupby("user_id")["value"].sum() / totals["base_days"]
        t = ev[_period_mask(pd.to_datetime(ev["day"]), test)].groupby("user_id")["value"].sum() / totals["test_days"]
        du = t.sub(b, fill_value=0)
        sign = np.sign(totals["delta_per_day"])
        top10 = du[np.sign(du) == sign].abs().nlargest(10).sum() * sign
        share = 100 * top10 / totals["delta_per_day"]
        out.append(f"Топ-10 користувачів дають {share:.1f}% загальної зміни "
                   f"({'сильна концентрація — можливі боти/спам або збій' if share > 30 else 'зміна розподілена між багатьма користувачами'})")
    # пов'язані метрики
    for rel in RELATED.get(metric, []):
        rev = ds.sql(LAB3_EVENT_METRICS[rel][1])
        rev["day"] = pd.to_datetime(rev["day"])
        rb = rev[_period_mask(rev["day"], base)]["value"].sum() / totals["base_days"]
        rt = rev[_period_mask(rev["day"], test)]["value"].sum() / totals["test_days"]
        if rb:
            out.append(f"Пов'язана метрика {rel} ({LAB3_EVENT_METRICS[rel][0]}) за ті самі періоди: "
                       f"{_n(rb)} → {_n(rt)} на день ({100 * (rt / rb - 1):+.1f}%)")
    return out


def explain_anomaly(ds: Dataset, metric: str, base: tuple[str, str], test: tuple[str, str],
                    dims: list[str] | None = None, use_llm: bool = True, version: str | None = None) -> AnomalyResult:
    """Пояснює зміну metric між періодами base і test (дати включно, формат 'YYYY-MM-DD')."""
    if metric not in LAB3_EVENT_METRICS:
        raise ValueError(f"Невідома метрика {metric!r}. Доступні: {', '.join(LAB3_EVENT_METRICS)}")
    ev = _events(ds, metric)
    dims = list(dims or DIMS) + (["purchase_type"] if "purchase_type" in ev.columns else [])
    totals, ranking, segments = decompose(ev, dims, base, test)
    checks = _checks(ds, metric, ev, base, test, totals, segments)
    daily = ev.groupby("day")["value"].sum()
    daily.index = pd.to_datetime(daily.index)
    lo = min(pd.Timestamp(base[0]), pd.Timestamp(test[0])) - pd.Timedelta(days=7)
    res = AnomalyResult(metric, base, test, totals, ranking, segments, checks, daily[daily.index >= lo])
    if not use_llm:
        return res

    p = prompts.get("anomaly", version)
    desc = LAB3_EVENT_METRICS[metric][0]
    if (version or prompts.CURRENT["anomaly"]) == "v1":
        user = p["user"].format(metric=metric, base_value=totals["base_per_day"], test_value=totals["test_per_day"],
                                base_period=f"{base[0]}…{base[1]}", test_period=f"{test[0]}…{test[1]}")
    else:
        decomp = "\n\n".join(
            f"Розріз {r.dimension} (explained_share = {r.explained_share}):\n" +
            segments[r.dimension].reset_index(names="segment").to_markdown(index=False, floatfmt=".2f")
            for r in ranking.itertuples())
        user = p["user"].format(metric=metric, metric_desc=desc, base_period=f"{base[0]}…{base[1]}",
                                test_period=f"{test[0]}…{test[1]}",
                                totals=(f"база {totals['base_per_day']} на день, аналіз {totals['test_per_day']} "
                                        f"на день, зміна {totals['delta_per_day']} ({totals['change_pct']}%)"),
                                decomposition=decomp, checks="\n".join(f"- {c}" for c in checks) or "немає")
    res.explanation = llm.ask_json("anomaly", p["system"], user, AnomalyExplanation, temperature=0.2)
    res.factcheck = fact_check(res.explanation, totals, list(segments.values()), checks, ranking, [*base, *test])
    known = {(d, str(s)) for d, seg in segments.items() for s in seg.index}
    res.unknown_drivers = [f"{d.dimension}={d.segment}" for d in res.explanation.main_drivers
                           if (d.dimension, d.segment) not in known]
    return res
