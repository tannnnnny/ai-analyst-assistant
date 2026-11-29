"""AI-асистент продуктового аналітика (локальна LLM через Ollama + pandas + DuckDB).

Функції:
    auto_eda            — 1. автоматичний EDA таблиці / CSV
    suggest_hypotheses  — 2. гіпотези, обґрунтовані фактами з даних
    ask                 — 3. питання природною мовою → SQL → результат
    explain_anomaly     — 4. пояснення зміни метрики за розрізами
    executive_summary   — 5. короткий звіт для стейкхолдера
    fact_check          — 6. (власна) перевірка чисел у відповідях LLM
"""
from .data import Dataset, load_dataset, read_csv
from .eda import auto_eda, check_relations
from .hypotheses import (LAB3_DIMS, LAB3_METRICS, build_user_mart, lab3_daily, segment_facts,
                         suggest_hypotheses, time_facts)
from .nl2sql import ask, validate_sql
from .anomaly import decompose, explain_anomaly
from .summary import compute_kpis, executive_summary
from .factcheck import fact_check, extract_numbers
from .llm import check_connection, stats, LLMError

__all__ = ["Dataset", "load_dataset", "read_csv", "auto_eda", "check_relations", "build_user_mart",
           "lab3_daily", "segment_facts", "time_facts", "suggest_hypotheses", "LAB3_DIMS", "LAB3_METRICS",
           "ask", "validate_sql", "decompose", "explain_anomaly", "compute_kpis", "executive_summary",
           "fact_check", "extract_numbers", "check_connection", "stats", "LLMError"]
