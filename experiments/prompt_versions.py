"""Порівняння версій промптів для EDA, гіпотез, аномалій і executive summary.

Для кожної версії зберігаємо повну відповідь моделі (Markdown) і метрики якості:
скільки чисел у тексті, скільки з них підтверджено даними, скільки посилань на
неіснуючі факти/проблеми/сегменти, час відповіді.

Запуск:  python experiments/prompt_versions.py
Результати: experiments/results/prompt_versions.csv і experiments/results/<функція>_<версія>.md
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from assistant import (LAB3_DIMS, LAB3_METRICS, auto_eda, build_user_mart, compute_kpis,  # noqa: E402
                       executive_summary, explain_anomaly, lab3_daily, load_dataset, segment_facts,
                       suggest_hypotheses, time_facts)

OUT = ROOT / "experiments" / "results"
CONTEXT = ("Мобільний застосунок знайомств. Когорта нових користувачів, зареєстрованих 20.04–03.05.2024; "
           "метрики за перші 7 днів після реєстрації. Щоденні метрики — за 20.04–10.05.2024. "
           "Триває A/B-тест 2432 (групи A і B).")


def save(name: str, version: str, md: str, row: dict, rows: list) -> None:
    (OUT / f"{name}_{version}.md").write_text(md, encoding="utf-8")
    rows.append({"function": name, "version": version, **row})
    pd.DataFrame(rows).to_csv(OUT / "prompt_versions.csv", index=False, encoding="utf-8")
    print(rows[-1], flush=True)


def fc_stats(fc) -> dict:
    return {"numbers": len(fc.checked), "verified": len(fc.verified), "unverified": len(fc.unverified),
            "unverified_list": "; ".join(m.raw.strip() for m in fc.unverified)}


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    ds = load_dataset(ROOT / "data")
    rows: list[dict] = []

    for table in ["payments", "registrations"]:
        for v in ["v1", "v2", "v3"]:
            t = time.perf_counter()
            r = auto_eda(ds[table], table, description=ds.notes[table][0], version=v)
            save(f"eda_{table}", v, r.to_markdown(),
                 {**fc_stats(r.factcheck), "bad_refs": len(r.unknown_ids),
                  "seconds": round(time.perf_counter() - t, 1)}, rows)

    mart = build_user_mart(ds)
    facts = segment_facts(mart, LAB3_DIMS, LAB3_METRICS) + time_facts(lab3_daily(ds))
    for v in ["v1", "v2", "v3"]:
        t = time.perf_counter()
        h = suggest_hypotheses([dict(f) for f in facts], CONTEXT, LAB3_METRICS, n=7, version=v,
                               sample=mart.sort_values("user_id"))
        save("hypotheses", v, h.to_markdown(),
             {"numbers": sum(len(c.checked) for c in h.checks), "verified": sum(len(c.verified) for c in h.checks),
              "unverified": sum(len(c.unverified) for c in h.checks),
              "unverified_list": "; ".join(m.raw.strip() for c in h.checks for m in c.unverified),
              "bad_refs": sum(len(b) for b in h.bad_refs),
              "no_refs": sum(1 for x in h.hypotheses if not x.fact_ids),
              "seconds": round(time.perf_counter() - t, 1)}, rows)

    for v in ["v1", "v2", "v3"]:
        t = time.perf_counter()
        a = explain_anomaly(ds, "dau", ("2024-04-22", "2024-04-28"), ("2024-05-04", "2024-05-10"), version=v)
        save("anomaly_dau", v, a.to_markdown(),
             {**fc_stats(a.factcheck), "bad_refs": len(a.unknown_drivers),
              "data_issue": a.explanation.is_data_issue_likely, "confidence": a.explanation.confidence,
              "seconds": round(time.perf_counter() - t, 1)}, rows)

    kpis = compute_kpis(ds, ("2024-05-04", "2024-05-10"), ("2024-04-27", "2024-05-03"))
    for v in ["v1", "v2", "v3"]:
        t = time.perf_counter()
        s = executive_summary(kpis, "04.05–10.05.2024", "27.04–03.05.2024", version=v)
        save("summary", v, s.to_markdown(), {**fc_stats(s.factcheck),
                                              "seconds": round(time.perf_counter() - t, 1)}, rows)


if __name__ == "__main__":
    main()
