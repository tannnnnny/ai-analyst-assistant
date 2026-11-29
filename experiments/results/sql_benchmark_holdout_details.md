# NL→SQL benchmark

| variant   |   correct |   total |   avg_seconds |   fixes |
|:----------|----------:|--------:|--------------:|--------:|
| v4        |         5 |       5 |          8.3  |       0 |
| v5        |         4 |       5 |          9.68 |       1 |

## [v4] Q1: Скільки платників було у квітні 2024? — ok

```sql
SELECT COUNT(DISTINCT p.user_id) AS unique_payers_count
FROM payments p
WHERE p.pay_dt >= DATE '2024-04-01' AND p.pay_dt < DATE '2024-05-01'
```

## [v4] Q2: Яка середня тривалість сесії в хвилинах для користувачів iOS і Android? — ok

```sql
WITH ios_sessions AS (
    SELECT 
        ROUND(AVG(duration) / 60.0, 2) AS avg_duration_minutes
    FROM sessions
    JOIN registrations ON sessions.user_id = registrations.user_id
    WHERE registrations.app = 'ios'
),
android_sessions AS (
    SELECT 
        ROUND(AVG(duration) / 60.0, 2) AS avg_duration_minutes
    FROM sessions
    JOIN registrations ON sessions.user_id = registrations.user_id
    WHERE registrations.app = 'android'
)
SELECT 
    'iOS' AS platform,
    avg_duration_minutes AS avg_session_minutes
FROM ios_sessions
UNION ALL
SELECT 
    'Android' AS platform,
    avg_duration_minutes AS avg_session_minutes
FROM android_sessions;
```

## [v4] Q3: Яка частка жінок серед зареєстрованих користувачів? — ok

```sql
SELECT ROUND(100.0 * COUNT(CASE WHEN gender = 'f' THEN 1 END) / COUNT(*), 2) AS female_share_pct
FROM registrations;
```

## [v4] Q4: Яка виручка від користувачів групи B за останні 7 днів? — ok

```sql
WITH period_filter AS (
    SELECT * FROM registrations
    WHERE reg_dt >= DATE '2024-05-04' AND reg_dt < DATE '2024-05-11'
),
b_users AS (
    SELECT DISTINCT r.user_id
    FROM registrations r
    JOIN user_split_groups u ON r.user_id = u.user_id
    WHERE u.split_id = 2432 AND u.group_id = 1
),
revenue_calc AS (
    SELECT 
        SUM(p.amount_usd) AS total_revenue
    FROM payments p
    INNER JOIN b_users bu ON p.user_id = bu.user_id
    WHERE p.pay_dt >= DATE '2024-05-04' AND p.pay_dt < DATE '2024-05-11'
)
SELECT 
    ROUND(total_revenue, 2) AS revenue_usd
FROM revenue_calc;
```

## [v4] Q5: Які 5 днів мали найбільшу виручку? — ok

```sql
WITH daily_revenue AS (
    SELECT 
        DATE_TRUNC('day', pay_dt) AS day,
        SUM(amount_usd) AS revenue
    FROM payments
    WHERE pay_dt >= DATE '2024-04-05' AND pay_dt < DATE '2024-05-11'
    GROUP BY 1
)
SELECT 
    day,
    ROUND(revenue, 2) AS revenue_usd
FROM daily_revenue
ORDER BY revenue_usd DESC
LIMIT 5;
```

## [v5] Q1: Скільки платників було у квітні 2024? — ok

```sql
SELECT COUNT(DISTINCT p.user_id) AS unique_payers_count FROM payments p WHERE p.pay_dt >= DATE '2024-04-01' AND p.pay_dt < DATE '2024-05-01'
```

## [v5] Q2: Яка середня тривалість сесії в хвилинах для користувачів iOS і Android? — ok

```sql
SELECT app AS platform, ROUND(AVG(duration) / 60.0, 2) AS avg_session_minutes FROM sessions s JOIN registrations r ON s.user_id = r.user_id WHERE r.app IN ('ios', 'android') GROUP BY 1 ORDER BY 1
```

## [v5] Q3: Яка частка жінок серед зареєстрованих користувачів? — ok

```sql
SELECT ROUND(100.0 * SUM(CASE WHEN gender = 'f' THEN 1 ELSE 0 END) / COUNT(*), 2) AS female_share_pct FROM registrations
```

## [v5] Q4: Яка виручка від користувачів групи B за останні 7 днів? — wrong

```sql
WITH period_start AS (SELECT DATE '2024-05-04' AS start_date) SELECT ROUND(SUM(p.amount_usd), 2) AS revenue_usd FROM user_split_groups ug JOIN registrations r ON ug.user_id = r.user_id LEFT JOIN payments p ON r.user_id = p.user_id AND p.pay_dt >= (SELECT start_date FROM period_start) WHERE ug.group_id = 1
```

## [v5] Q5: Які 5 днів мали найбільшу виручку? — ok

```sql
WITH daily_revenue AS (
  SELECT 
    DATE_TRUNC('day', pay_dt) AS day,
    SUM(amount_usd) AS revenue
  FROM payments
  WHERE pay_dt >= DATE '2024-04-05' AND pay_dt < DATE '2024-05-11'
  GROUP BY 1
)
SELECT 
  day,
  ROUND(revenue, 2) AS revenue_usd
FROM daily_revenue
ORDER BY revenue_usd DESC
LIMIT 5;
```

