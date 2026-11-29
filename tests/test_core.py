"""Тести детермінованої частини (без LLM): перевірка чисел, захист SQL, EDA, декомпозиція."""
import sys
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from assistant import Dataset, decompose, extract_numbers, fact_check, segment_facts, validate_sql  # noqa: E402
from assistant.eda import auto_eda, detect_issues, profile_dataframe  # noqa: E402
from assistant.factcheck import highlight  # noqa: E402
from assistant.nl2sql import UnsafeSQLError, calendar  # noqa: E402


# ------------------------------------------------------------------ fact_check
def test_extract_numbers_formats():
    ms = extract_numbers("Виручка $92 240 (+13,7%), 15 тис. користувачів, 1,234.5 і 3.38%")
    vals = [(m.value, m.unit) for m in ms]
    assert (92240.0, "$") in vals
    assert (13.7, "%") in vals
    assert (15000.0, "тис.") in vals
    assert (1234.5, "") in vals
    assert (3.38, "%") in vals


def test_years_times_ids_and_small_ints_are_ignored():
    ms = extract_numbers("У 2024 році, 5 гіпотез, о 11:04, F03")
    assert all(m.status == "ignored" for m in ms)


def test_dates_are_checked():
    ref = {"day": "2024-04-05", "rows": 1433}
    report = fact_check("Стрибок 5 квітня (1433 рядки), але не 20 квітня і не 30.04.2024; період 05.04–11.05", ref,
                        "дані до 2024-05-11")
    assert sorted(m.raw for m in report.unverified) == ["20 квітня", "30.04.2024"]
    assert {m.raw for m in report.verified} >= {"5 квітня", "1433", "05.04", "11.05"}


def test_fact_check_detects_hallucination():
    ref = {"revenue": 92240.0, "conversion": 0.0338, "dau": 15042}
    report = fact_check("Виручка 92 240$, конверсія 3,38%, DAU 15 тис., а ARPU 7.77$", ref)
    assert [m.raw.strip() for m in report.unverified] == ["7.77$"]
    assert len(report.verified) == 3
    assert "**7.77$**⚠️" in highlight("ARPU 7.77$", report)


# ------------------------------------------------------------------ SQL guard
@pytest.mark.parametrize("sql", ["SELECT 1", "with a as (select 1 x) select * from a", "FROM t SELECT a;"])
def test_validate_sql_allows_select(sql):
    assert validate_sql(sql)


@pytest.mark.parametrize("sql", ["DROP TABLE payments", "DELETE FROM payments", "SELECT 1; DROP TABLE x",
                                 "COPY payments TO 'x.csv'", "SELECT * FROM read_csv_auto('C:/secret.csv')",
                                 "INSERT INTO t VALUES (1)", "PRAGMA version"])
def test_validate_sql_blocks_unsafe(sql):
    with pytest.raises(UnsafeSQLError):
        validate_sql(sql)


def test_validate_sql_syntax_error_goes_to_fix_loop():
    with pytest.raises(duckdb.Error):
        validate_sql("SELEC amount FROM payments")


def test_dataset_has_no_file_access():
    ds = Dataset({"t": pd.DataFrame({"a": [1, 2]})})
    assert ds.sql("SELECT sum(a) AS s FROM t").s[0] == 3
    with pytest.raises(duckdb.Error):
        ds.sql("SELECT * FROM read_csv_auto('C:/Windows/win.ini')")


def test_calendar_last_week():
    days = pd.date_range("2024-04-01", "2024-05-11 11:00", freq="h")
    ds = Dataset({"events": pd.DataFrame({"dt": days})})
    cal = calendar(ds)
    assert "минулий тиждень (останній повний, пн–нд): >= 2024-04-29 AND < 2024-05-06" in cal


# ------------------------------------------------------------------ EDA
def test_eda_empty_csv(tmp_path):
    f = tmp_path / "empty.csv"
    f.write_text("")
    rep = auto_eda(f, use_llm=False)
    assert rep.profile["rows"] == 0
    assert rep.issues[0]["text"].startswith("Таблиця порожня")


def test_eda_without_dates_and_with_problems():
    rng = np.random.default_rng(1)
    df = pd.DataFrame({"user_id": range(1000), "amount": np.r_[rng.normal(10, 1, 990), np.full(10, 500.0)],
                       "city": ["Kyiv"] * 950 + ["unknown"] * 50})
    df.loc[:4, "amount"] = np.nan
    df = pd.concat([df, df.head(3)])
    issues = [i["text"] for i in detect_issues(profile_dataframe(df))]
    assert any("дублікатів" in t for t in issues)
    assert any("Пропуски в amount" in t for t in issues)
    assert any("Викиди в amount" in t for t in issues)
    assert any("Дисбаланс у city" in t for t in issues)


def test_eda_incomplete_last_day_and_level_shift():
    ts = list(pd.date_range("2024-04-01", "2024-04-10 23:00", freq="10min"))          # ~144/день
    ts += list(pd.date_range("2024-04-11", "2024-04-20 23:00", freq="1min"))         # ×10 з 11.04
    ts += list(pd.date_range("2024-04-21", "2024-04-21 05:00", freq="1min"))         # неповний день
    issues = [i["text"] for i in detect_issues(profile_dataframe(pd.DataFrame({"dt": ts})))]
    assert any("неповний" in t for t in issues)
    assert any("Різка зміна обсягу даних 2024-04-11" in t for t in issues)


# ------------------------------------------------------------------ декомпозиція і факти
def _events(base_a, base_b, test_a, test_b):
    rows = []
    for day, a, b in [("2024-01-01", base_a, base_b), ("2024-01-02", test_a, test_b)]:
        rows += [{"day": day, "value": 1, "seg": "A"}] * a + [{"day": day, "value": 1, "seg": "B"}] * b
    return pd.DataFrame(rows)


def test_decompose_uniform_change_is_unexplained():
    totals, ranking, _ = decompose(_events(100, 100, 50, 50), ["seg"], ("2024-01-01",) * 2, ("2024-01-02",) * 2)
    assert totals["change_pct"] == -50.0
    assert ranking.explained_share[0] == 0


def test_decompose_concentrated_change():
    totals, ranking, seg = decompose(_events(100, 10, 100, 60), ["seg"], ("2024-01-01",) * 2,
                                     ("2024-01-02",) * 2)
    assert seg["seg"].index[0] in {"A", "B"}
    assert ranking.explained_share[0] > 0.8
    assert seg["seg"].loc["B", "share_of_delta_pct"] == 100.0


def test_decompose_new_segment():
    ev = _events(100, 0, 100, 100)
    _, _, seg = decompose(ev, ["seg"], ("2024-01-01",) * 2, ("2024-01-02",) * 2)
    assert seg["seg"].loc["B", "status"] == "новий сегмент"


def test_segment_facts_finds_real_difference():
    rng = np.random.default_rng(0)
    df = pd.DataFrame({"platform": ["ios"] * 2000 + ["web"] * 2000,
                       "paid": np.r_[rng.random(2000) < 0.10, rng.random(2000) < 0.03].astype(int)})
    facts = segment_facts(df, ["platform"], {"paid": "конверсія"})
    assert facts and facts[0]["segment"] in {"ios", "web"} and facts[0]["p_value"] < 0.001
