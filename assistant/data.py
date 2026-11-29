"""Завантаження даних, словник даних (semantic layer) і DuckDB-з'єднання для SQL.

Будь-яку папку з CSV можна завантажити через ``load_dataset(path)``; для датасету
лабораторних (мобільний застосунок знайомств) додатково є опис таблиць і колонок
``LAB3_NOTES`` — він потрапляє в промпти, щоб LLM розуміла сенс колонок.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import duckdb
import pandas as pd

# --------------------------------------------------------------------- словник даних
LAB3_NOTES: dict[str, tuple[str, dict[str, str]]] = {
    "registrations": ("Користувачі та їхні реєстрації (1 рядок = 1 користувач)", {
        "user_id": "ідентифікатор користувача; ключ для з'єднання з усіма таблицями",
        "reg_dt": "дата й час реєстрації",
        "gender": "стать: m / f",
        "age": "вік, років",
        "app": "платформа: mobile (мобільний веб), ios, android, desktop, unknown",
        "country_code": "код країни ISO-2, назва — у country_info_dict",
    }),
    "sessions": ("Сесії користувачів у застосунку", {
        "user_id": "користувач",
        "session_start_dt": "дата й час початку сесії",
        "duration": "тривалість сесії, секунди",
        "session_number": "порядковий номер сесії користувача",
    }),
    "payments": ("Оплати (покупки) користувачів", {
        "user_id": "користувач",
        "pay_dt": "дата й час оплати",
        "amount_usd": "сума оплати, долари США",
        "feature_type_id": "що купили: 1 = premium, 2 = vip (feature_type_dict)",
    }),
    "activities": ("Сирий лог дій лише за 05.04–18.04.2024 і лише лайки, дизлайки та візити (повідомлень тут "
                   "немає); для повідомлень і будь-яких дій після 18.04 використовуй activities_aggregated", {
        "user_id": "користувач, який виконав дію",
        "contact_id": "користувач, щодо якого виконано дію",
        "activity_type": "тип дії: 1 like, 2 dislike, 3 visit, 4 message (activity_type_dict)",
        "dt": "дата й час дії",
    }),
    "activities_aggregated": ("Усі дії користувачів (зокрема повідомлення), агреговані за день, з 19.04.2024", {
        "user_id": "користувач",
        "dt": "день (час завжди 00:00)",
        "activity_type": "тип дії: 1 like, 2 dislike, 3 visit, 4 message (activity_type_dict)",
        "activity_cnt": "кількість дій цього типу за день",
        "contacts_cnt": "кількість унікальних контактів за день",
    }),
    "user_split_groups": ("Учасники A/B-тесту 2432 (база для будь-якого аналізу тесту)", {
        "user_id": "користувач",
        "split_id": "ідентифікатор тесту",
        "group_id": "група: 0 = A (контроль), 1 = B (тестовий варіант)",
        "dt": "момент потрапляння користувача в тест",
    }),
    "country_info_dict": ("Довідник країн", {"country_code": "код ISO-2", "country_name": "назва англійською"}),
    "activity_type_dict": ("Довідник типів дій", {"activity_type": "код", "activity_name": "назва"}),
    "feature_type_dict": ("Довідник типів покупок", {"feature_type_id": "код", "feature_type_name": "назва"}),
}

LAB3_RELATIONS = [
    ("sessions.user_id", "registrations.user_id"),
    ("payments.user_id", "registrations.user_id"),
    ("activities.user_id", "registrations.user_id"),
    ("activities_aggregated.user_id", "registrations.user_id"),
    ("user_split_groups.user_id", "registrations.user_id"),
    ("registrations.country_code", "country_info_dict.country_code"),
    ("payments.feature_type_id", "feature_type_dict.feature_type_id"),
    ("activities_aggregated.activity_type", "activity_type_dict.activity_type"),
]

_DATE_NAME = re.compile(r"(^|_)(dt|date|time|timestamp|day)($|_)", re.I)


def read_csv(path: str | Path) -> pd.DataFrame:
    """Читає CSV і автоматично перетворює колонки з датами на datetime."""
    path = Path(path)
    try:  # DuckDB читає великі CSV швидше й економніше за пам'яттю, ніж pandas
        df = duckdb.sql(f"SELECT * FROM read_csv_auto('{path.resolve().as_posix()}')").df()
    except duckdb.Error:
        try:
            df = pd.read_csv(path)
        except pd.errors.EmptyDataError:
            return pd.DataFrame()
    for col in df.columns:
        is_text = df[col].dtype == object or pd.api.types.is_string_dtype(df[col])
        if is_text and (_DATE_NAME.search(str(col)) or df[col].astype(str).str.match(
                r"^\d{4}-\d{2}-\d{2}").mean() > 0.95):
            parsed = pd.to_datetime(df[col], errors="coerce")
            if parsed.notna().mean() > 0.95:
                df[col] = parsed
    return df


@dataclass
class Dataset:
    """Набір таблиць + DuckDB-з'єднання (SQL виконується над тими самими DataFrame)."""
    tables: dict[str, pd.DataFrame]
    notes: dict[str, tuple[str, dict[str, str]]] = field(default_factory=dict)
    relations: list[tuple[str, str]] = field(default_factory=list)
    con: duckdb.DuckDBPyConnection = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self.con = duckdb.connect()
        for name, df in self.tables.items():
            self.con.register(name, df)
        # Захист: SQL від LLM не може читати чи писати файли на диску.
        self.con.execute("SET enable_external_access = false")

    def __getitem__(self, name: str) -> pd.DataFrame:
        return self.tables[name]

    def sql(self, query: str) -> pd.DataFrame:
        return self.con.execute(query).fetchdf()

    def register(self, name: str, df: pd.DataFrame) -> None:
        self.tables[name] = df
        self.con.register(name, df)

    # ---------------------------------------------------------------- огляд
    def overview(self) -> pd.DataFrame:
        rows = []
        for name, df in self.tables.items():
            dates = [c for c in df.columns if pd.api.types.is_datetime64_any_dtype(df[c])]
            rng = ""
            if dates:
                c = dates[0]
                rng = f"{df[c].min():%Y-%m-%d} … {df[c].max():%Y-%m-%d}"
            rows.append({"таблиця": name, "рядків": len(df), "колонок": df.shape[1],
                         "діапазон дат": rng, "опис": self.notes.get(name, ("",))[0]})
        return pd.DataFrame(rows)

    def max_date(self) -> pd.Timestamp:
        """«Сьогодні» в даних — найпізніша дата в усіх таблицях."""
        mx = [df[c].max() for df in self.tables.values() for c in df.columns
              if pd.api.types.is_datetime64_any_dtype(df[c])]
        return max(mx) if mx else pd.Timestamp.today()

    def schema_text(self, tables: list[str] | None = None, max_values: int = 8) -> str:
        """Опис схеми для промпту: таблиці, типи, опис колонок, приклади значень."""
        types = {name: {r[0]: r[1] for r in self.con.execute(f'DESCRIBE "{name}"').fetchall()}
                 for name in (tables or self.tables)}
        lines = []
        for name in tables or self.tables:
            df = self.tables[name]
            desc, cols = self.notes.get(name, ("", {}))
            lines.append(f"Таблиця {name} — {desc or 'без опису'}; рядків: {len(df)}")
            for col in df.columns:
                s = df[col]
                extra = ""
                if pd.api.types.is_datetime64_any_dtype(s):
                    extra = f"діапазон {s.min():%Y-%m-%d %H:%M} … {s.max():%Y-%m-%d %H:%M}"
                elif s.nunique() <= max_values:
                    extra = "значення: " + ", ".join(map(str, sorted(s.dropna().unique().tolist())))
                elif pd.api.types.is_numeric_dtype(s) and not col.endswith("id"):
                    extra = f"від {s.min():g} до {s.max():g}"
                else:
                    extra = "приклади: " + ", ".join(map(str, s.dropna().head(3).tolist()))
                note = cols.get(col, "")
                lines.append(f"  - {col} {types[name].get(col, s.dtype)}"
                             f"{' — ' + note if note else ''} [{extra}]")
        if self.relations:
            lines.append("Зв'язки (JOIN): " + "; ".join(f"{a} = {b}" for a, b in self.relations))
        return "\n".join(lines)


def load_dataset(data_dir: str | Path, notes: dict | None = None,
                 relations: list | None = None) -> Dataset:
    """Завантажує всі CSV з папки. Для даних лабораторних підставляє словник даних."""
    data_dir = Path(data_dir)
    files = sorted(data_dir.glob("*.csv"))
    if not files:
        raise FileNotFoundError(f"У папці {data_dir.resolve()} немає CSV-файлів")
    tables = {f.stem: read_csv(f) for f in files}
    is_lab3 = {"registrations", "sessions", "payments"} <= set(tables)
    return Dataset(tables, notes if notes is not None else (LAB3_NOTES if is_lab3 else {}),
                   relations if relations is not None else (LAB3_RELATIONS if is_lab3 else []))


# ------------------------------------------------------------------ атрибути користувача
def lab3_user_dims(ds: Dataset, top_countries: int = 8) -> pd.DataFrame:
    """Таблиця атрибутів користувача для розрізів: країна, платформа, стать, вік, група A/B."""
    return ds.sql(f"""
        WITH top AS (
            SELECT country_code FROM registrations GROUP BY 1 ORDER BY count(*) DESC LIMIT {top_countries}
        )
        SELECT r.user_id, r.reg_dt,
               CASE WHEN r.country_code IN (SELECT country_code FROM top)
                    THEN coalesce(c.country_name, r.country_code) ELSE 'Other' END AS country,
               r.app AS platform,
               r.gender,
               CASE WHEN r.age < 25 THEN '18-24' WHEN r.age < 35 THEN '25-34'
                    WHEN r.age < 45 THEN '35-44' ELSE '45+' END AS age_group,
               CASE g.group_id WHEN 0 THEN 'A' WHEN 1 THEN 'B' ELSE 'not in test' END AS ab_group,
               g.dt AS ab_dt
        FROM registrations r
        LEFT JOIN country_info_dict c USING (country_code)
        LEFT JOIN user_split_groups g USING (user_id)
    """)
