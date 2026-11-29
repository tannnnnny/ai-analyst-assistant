"""Функція 1. Автоматичний EDA: числа рахує pandas, LLM лише інтерпретує."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from pydantic import BaseModel, Field

from . import llm, prompts
from .data import Dataset, read_csv
from .factcheck import FactCheckReport, escape_dollars, check_ids, fact_check, highlight

PLACEHOLDERS = {"unknown", "none", "null", "nan", "n/a", "na", "-", "", "undefined", "other"}


# ===================================================================== профіль (pandas)

def _r(x, nd=3):
    """Компактне округлення для промпту."""
    if x is None or (isinstance(x, float) and np.isnan(x)):
        return None
    if isinstance(x, (int, np.integer)):
        return int(x)
    x = float(x)
    if abs(x) >= 100:
        return round(x, 1)
    return round(x, nd)


def _kind(name: str, s: pd.Series) -> str:
    n_unique = s.nunique(dropna=True)
    if n_unique <= 1:
        return "constant"
    if pd.api.types.is_datetime64_any_dtype(s):
        return "datetime"
    if pd.api.types.is_bool_dtype(s):
        return "boolean"
    lname = name.lower()
    if pd.api.types.is_numeric_dtype(s):
        if n_unique <= 12 and (pd.api.types.is_integer_dtype(s) or (s.dropna() % 1 == 0).all()):
            return "categorical"
        if lname == "id" or lname.endswith("_id"):
            return "id"
        return "numeric"
    if n_unique <= max(50, int(0.01 * len(s))):
        return "categorical"
    return "id" if lname.endswith("id") else "text"


def profile_column(name: str, s: pd.Series) -> dict:
    n = len(s)
    p: dict = {"column": name, "dtype": str(s.dtype), "kind": _kind(name, s),
               "missing": int(s.isna().sum()), "missing_pct": _r(100 * s.isna().mean(), 2),
               "unique": int(s.nunique(dropna=True))}
    x = s.dropna()
    if x.empty:
        return p
    kind = p["kind"]
    if kind == "numeric":
        q = x.quantile([0.01, 0.25, 0.5, 0.75, 0.99])
        iqr = q[0.75] - q[0.25]
        lo, hi = q[0.25] - 1.5 * iqr, q[0.75] + 1.5 * iqr
        out = int(((x < lo) | (x > hi)).sum())
        p.update(min=_r(x.min()), p01=_r(q[0.01]), p25=_r(q[0.25]), median=_r(q[0.5]), p75=_r(q[0.75]),
                 p99=_r(q[0.99]), max=_r(x.max()), mean=_r(x.mean()), std=_r(x.std()),
                 zeros=int((x == 0).sum()), negatives=int((x < 0).sum()),
                 outliers_iqr=out, outliers_pct=_r(100 * out / len(x), 2),
                 outlier_bounds=[_r(lo), _r(hi)], skew=_r(x.skew(), 2))
    elif kind in ("categorical", "boolean", "constant"):
        vc = x.astype(str).value_counts()
        p["top_values"] = {k: _r(100 * v / len(x), 2) for k, v in vc.head(6).items()}
        p["placeholder_values"] = int(x.astype(str).str.strip().str.lower().isin(PLACEHOLDERS).sum())
    elif kind == "datetime":
        days = x.dt.floor("D").value_counts().sort_index()
        full = days.reindex(pd.date_range(days.index.min(), days.index.max(), freq="D"), fill_value=0)
        dense_days = full[full >= 0.1 * full.max()]
        d0, d1 = dense_days.index.min(), dense_days.index.max()
        dense = full.loc[d0:d1]
        med = float(dense.median())
        # «нормальний» рівень для перевірки останнього дня — медіана 14 попередніх днів
        recent = float(dense.iloc[:-1].tail(14).median()) if len(dense) > 1 else med
        far_cut = d0 - pd.Timedelta(days=30)
        # різкі зміни рівня між сусідніми днями (стрибки вибірки, збої логування);
        # дивимося і на «розгін» до основного періоду, останній (можливо неповний) день пропускаємо
        window = full.loc[max(full.index.min(), far_cut):d1]
        prev = window.shift(1)
        ratio = (window / prev).replace([np.inf, -np.inf], np.nan)
        steps = [{"day": f"{d:%Y-%m-%d}", "rows": int(window[d]), "prev_day_rows": int(prev[d]),
                 "ratio": _r(ratio[d], 2)}
                 for d in window.index[1:-1]
                 if pd.notna(ratio[d]) and min(window[d], prev[d]) >= 20 and (ratio[d] >= 2.5 or ratio[d] <= 0.4)]
        p.update(min=f"{x.min():%Y-%m-%d %H:%M}", max=f"{x.max():%Y-%m-%d %H:%M}",
                 dense_period=[f"{d0:%Y-%m-%d}", f"{d1:%Y-%m-%d}"],
                 rows_before_dense=int((x < far_cut).sum()),
                 rows_before_dense_pct=_r(100 * (x < far_cut).mean(), 2),
                 days_in_dense=int(len(dense)), empty_days_in_dense=int((dense == 0).sum()),
                 rows_per_day_median=_r(med), rows_per_day_min=int(dense.min()), rows_per_day_max=int(dense.max()),
                 first_day_rows=int(dense.iloc[0]), last_day_rows=int(dense.iloc[-1]),
                 rows_per_day_recent_median=_r(recent),
                 last_day_share_of_median=_r(dense.iloc[-1] / recent, 2) if recent else None,
                 last_timestamp=f"{x.max():%H:%M}",
                 level_shifts=steps[:5])
    else:  # id / text
        p["top_values"] = {str(k): int(v) for k, v in x.astype(str).value_counts().head(3).items()}
        p["avg_rows_per_value"] = _r(n / max(p["unique"], 1), 2)
    return p


def profile_dataframe(df: pd.DataFrame, name: str = "table") -> dict:
    return {
        "table": name,
        "rows": int(len(df)),
        "columns": int(df.shape[1]),
        "duplicate_rows": int(df.duplicated().sum()) if len(df) else 0,
        "memory_mb": _r(df.memory_usage(deep=True).sum() / 2 ** 20, 1),
        "columns_profile": [profile_column(c, df[c]) for c in df.columns],
    }


# ===================================================================== правила → проблеми

def detect_issues(profile: dict) -> list[dict]:
    """Детерміновані правила якості даних. Кожна проблема має id (I1, I2...) і числа-докази."""
    issues: list[dict] = []

    def add(severity, column, text, **evidence):
        issues.append({"id": f"I{len(issues) + 1}", "severity": severity, "column": column,
                       "text": text, "evidence": evidence})

    rows = profile["rows"]
    if rows == 0:
        add("high", None, "Таблиця порожня — аналіз неможливий")
        return issues
    if profile["duplicate_rows"]:
        add("medium", None, f"Повних дублікатів рядків: {profile['duplicate_rows']}",
            duplicate_rows=profile["duplicate_rows"], pct=_r(100 * profile["duplicate_rows"] / rows, 2))
    for c in profile["columns_profile"]:
        col, kind = c["column"], c["kind"]
        if c["missing"]:
            sev = "high" if c["missing_pct"] > 20 else "medium" if c["missing_pct"] > 1 else "low"
            add(sev, col, f"Пропуски в {col}: {c['missing']} ({c['missing_pct']}%)",
                missing=c["missing"], missing_pct=c["missing_pct"])
        if kind == "constant":
            add("low", col, f"Колонка {col} має одне значення — не несе інформації")
        if kind == "id" and c["unique"] == rows:
            pass  # унікальний ключ — це добре, не проблема
        if kind == "numeric":
            if c.get("negatives"):
                add("high", col, f"Від'ємні значення в {col}: {c['negatives']}", negatives=c["negatives"])
            if c.get("zeros") and c["zeros"] / rows < 0.5:
                add("low", col, f"Нульові значення в {col}: {c['zeros']}", zeros=c["zeros"])
            if c.get("outliers_pct", 0) >= 0.5:
                add("medium" if c["outliers_pct"] > 5 else "low", col,
                    f"Викиди в {col} за правилом IQR: {c['outliers_iqr']} ({c['outliers_pct']}%), "
                    f"межі {c['outlier_bounds'][0]}…{c['outlier_bounds'][1]}, максимум {c['max']}",
                    outliers=c["outliers_iqr"], outliers_pct=c["outliers_pct"], max=c["max"], p99=c["p99"],
                    median=c["median"])
        if kind in ("categorical", "boolean") and c.get("top_values"):
            top_val, top_pct = next(iter(c["top_values"].items()))
            if top_pct >= 90:
                add("medium", col, f"Дисбаланс у {col}: значення {top_val!r} займає {top_pct}%",
                    top_value=top_val, top_pct=top_pct)
            if c.get("placeholder_values"):
                add("low", col, f"Значення-заглушки (unknown/null/порожні) в {col}: {c['placeholder_values']}",
                    placeholders=c["placeholder_values"])
        if kind == "datetime":
            if c["rows_before_dense_pct"] and c["rows_before_dense_pct"] >= 0.1:
                add("medium", col, f"{c['rows_before_dense']} рядків ({c['rows_before_dense_pct']}%) з датами "
                    f"більш ніж за 30 днів до основного періоду {c['dense_period'][0]}…{c['dense_period'][1]}; "
                    f"найраніша дата {c['min']}", rows=c["rows_before_dense"], pct=c["rows_before_dense_pct"])
            share = c.get("last_day_share_of_median")
            if share is not None and share < 0.7:
                add("medium", col, f"Останній день {c['dense_period'][1]} неповний: {c['last_day_rows']} рядків "
                    f"проти медіани {c['rows_per_day_recent_median']} за попередні 14 днів "
                    f"(дані до {c['last_timestamp']})",
                    last_day_rows=c["last_day_rows"], median=c["rows_per_day_recent_median"], share=share)
            if c["empty_days_in_dense"]:
                add("medium", col, f"Дні без жодного запису в основному періоді: {c['empty_days_in_dense']}",
                    empty_days=c["empty_days_in_dense"])
            for s in c["level_shifts"]:
                add("high", col, f"Різка зміна обсягу даних {s['day']}: {s['rows']} рядків проти "
                    f"{s['prev_day_rows']} напередодні (×{s['ratio']})", **s)
    return issues


# ===================================================================== LLM-інтерпретація

class EDAFinding(BaseModel):
    issue_ids: list[str] = Field(description="ідентифікатори проблем зі списку, наприклад ['I3']")
    title: str = Field(description="коротка назва висновку")
    interpretation: str = Field(description="що це означає для аналізу; чи це проблема, чи очікувана особливість")
    impact: Literal["високий", "середній", "низький", "очікувано"]
    recommendation: str = Field(description="що зробити аналітику")


class EDAInsights(BaseModel):
    summary: str
    findings: list[EDAFinding]
    questions_for_data_owner: list[str]


@dataclass
class EDAReport:
    name: str
    df: pd.DataFrame = field(repr=False)
    profile: dict
    issues: list[dict]
    insights: EDAInsights | None = None
    factcheck: FactCheckReport | None = None
    unknown_ids: list[str] = field(default_factory=list)

    def columns_table(self) -> pd.DataFrame:
        rows = []
        for c in self.profile["columns_profile"]:
            stats = ""
            if c["kind"] == "numeric":
                stats = f"min {c['min']} · median {c['median']} · max {c['max']}"
            elif c["kind"] == "datetime":
                stats = f"{c['min']} … {c['max']}"
            elif c.get("top_values"):
                stats = ", ".join(f"{k}: {v}%" for k, v in list(c["top_values"].items())[:3])
            rows.append({"колонка": c["column"], "тип": c["dtype"], "роль": c["kind"],
                         "пропуски, %": c["missing_pct"], "унікальних": c["unique"], "статистики": stats})
        return pd.DataFrame(rows)

    def issues_table(self) -> pd.DataFrame:
        return pd.DataFrame([{k: i[k] for k in ("id", "severity", "column", "text")} for i in self.issues])

    def to_markdown(self) -> str:
        p = self.profile
        md = [f"### 🔍 Auto-EDA: `{self.name}`",
              f"**{p['rows']:,}** рядків × **{p['columns']}** колонок · дублікатів рядків: "
              f"{p['duplicate_rows']} · пам'ять: {p['memory_mb']} МБ".replace(",", " ")]
        if self.insights:
            ins = self.insights
            md.append(f"\n**Висновок LLM:** {highlight(ins.summary, self.factcheck)}")
            md.append("\n| # | Висновок | Вплив | Інтерпретація | Що робити |\n|---|---|---|---|---|")
            for f in ins.findings:
                md.append(f"| {', '.join(f.issue_ids)} | {f.title} | {f.impact} | "
                          f"{highlight(f.interpretation, self.factcheck)} | {f.recommendation} |")
            if ins.questions_for_data_owner:
                md.append("\n**Питання до власника даних:**\n" +
                          "\n".join(f"- {q}" for q in ins.questions_for_data_owner))
            md.append(f"\n{self.factcheck.badge()}")
            if self.unknown_ids:
                md.append(f"⚠️ LLM послалася на неіснуючі проблеми: {', '.join(self.unknown_ids)}")
        return "\n".join(md)

    def _repr_markdown_(self) -> str:
        return escape_dollars(self.to_markdown())

    def plot(self, max_cols: int = 6):
        """Розподіли ключових колонок: гістограми, денна динаміка, топ-категорії."""
        cols = [c for c in self.profile["columns_profile"]
                if c["kind"] in ("numeric", "datetime", "categorical") and c["unique"] > 1][:max_cols]
        if not cols:
            return None
        n = len(cols)
        ncols = min(3, n)
        nrows = int(np.ceil(n / ncols))
        fig, axes = plt.subplots(nrows, ncols, figsize=(4.6 * ncols, 3.1 * nrows), squeeze=False)
        for ax, c in zip(axes.ravel(), cols):
            s = self.df[c["column"]].dropna()
            if c["kind"] == "numeric":
                hi = s.quantile(0.99)
                ax.hist(s[s <= hi], bins=40, color="#257DE0")
                ax.set_title(f"{c['column']} (до p99 = {_r(hi)})", fontsize=10)
            elif c["kind"] == "datetime":
                d0 = pd.Timestamp(c["dense_period"][0])
                daily = s[s >= d0].dt.floor("D").value_counts().sort_index()
                ax.plot(daily.index, daily.values, color="#257DE0", lw=1.8)
                ax.set_title(f"{c['column']}: рядків за день", fontsize=10)
                ax.tick_params(axis="x", labelrotation=45, labelsize=8)
            else:
                vc = s.astype(str).value_counts().head(8)[::-1]
                ax.barh(vc.index, vc.values, color="#257DE0")
                ax.set_title(f"{c['column']}: топ значень", fontsize=10)
            ax.grid(alpha=0.25)
            ax.spines[["top", "right"]].set_visible(False)
        for ax in axes.ravel()[n:]:
            ax.axis("off")
        fig.suptitle(f"Розподіли: {self.name}", fontsize=12, y=1.0)
        fig.tight_layout()
        return fig


def auto_eda(data: pd.DataFrame | str | Path, name: str | None = None, description: str = "",
             use_llm: bool = True, version: str | None = None) -> EDAReport:
    """Автоматичний EDA таблиці.

    data — DataFrame або шлях до CSV. Числа (профіль і проблеми) рахує pandas;
    LLM отримує їх у JSON і повертає лише інтерпретацію, яку потім перевіряє fact_check.
    """
    if not isinstance(data, pd.DataFrame):
        name = name or Path(data).stem
        data = read_csv(data)
    name = name or "table"
    profile = profile_dataframe(data, name)
    issues = detect_issues(profile)
    report = EDAReport(name, data, profile, issues)
    if not use_llm or profile["rows"] == 0:
        return report

    p = prompts.get("eda", version)
    if (version or prompts.CURRENT["eda"]) == "v1":
        user = p["user"].format(name=name, describe=data.describe(include="all").to_string())
    else:
        issues_txt = "\n".join(f"{i['id']} [{i['severity']}] {i['text']}" for i in issues) or "не знайдено"
        user = p["user"].format(name=name, description=description or "немає",
                                profile=json.dumps(profile, ensure_ascii=False, default=str),
                                issues=issues_txt)
    report.insights = llm.ask_json("eda", p["system"], user, EDAInsights)
    # еталон = усе, що модель отримала на вхід (профіль, проблеми, текст промпту)
    report.factcheck = fact_check(report.insights, profile, [i["evidence"] for i in issues],
                                  [i["text"] for i in issues], user)
    all_ids = [i for f in report.insights.findings for i in f.issue_ids]
    _, report.unknown_ids = check_ids(all_ids, [i["id"] for i in issues])
    return report


def check_relations(ds: Dataset) -> pd.DataFrame:
    """Перевірка зв'язків між таблицями: яка частка ключів знаходить пару в довіднику."""
    rows = []
    for left, right in ds.relations:
        lt, lc = left.split(".")
        rt, rc = right.split(".")
        if lt not in ds.tables or rt not in ds.tables:
            continue
        res = ds.sql(f"""
            SELECT count(*) AS n_rows,
                   count(*) FILTER (WHERE r.{rc} IS NULL) AS orphans
            FROM "{lt}" l LEFT JOIN (SELECT DISTINCT {rc} FROM "{rt}") r ON l.{lc} = r.{rc}
        """).iloc[0]
        rows.append({"зв'язок": f"{left} → {right}", "рядків": int(res.n_rows),
                     "без пари": int(res.orphans),
                     "покриття, %": round(100 * (1 - res.orphans / res.n_rows), 3) if res.n_rows else None})
    return pd.DataFrame(rows)
