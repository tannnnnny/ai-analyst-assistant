"""Тонкий шар роботи з LLM через локальний Ollama API.

Ключові рішення:
* модель працює локально (Ollama, http://localhost:11434), тому не потрібні API-ключі,
  а дані не покидають комп'ютер;
* кожен виклик повертає СТРУКТУРОВАНИЙ JSON: схема Pydantic передається в параметр
  ``format`` (structured outputs), а відповідь валідується ``model_validate_json``;
* якщо JSON не пройшов валідацію, модель отримує текст помилки і пробує ще раз;
* відповіді кешуються на диску (ключ = модель + промпти + схема), тож повторний запуск
  ноутбука відтворює ті самі результати і не витрачає час;
* кожен виклик журналюється (час, токени, спроби) — див. ``stats()``.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import TypeVar

import ollama
from pydantic import BaseModel, ValidationError

MODEL = os.environ.get("ASSISTANT_MODEL", "qwen3.5:9b")
HOST = os.environ.get("OLLAMA_HOST", "http://localhost:11434")
CACHE_DIR = Path(os.environ.get("ASSISTANT_CACHE", Path(__file__).resolve().parent.parent / ".llm_cache"))
NUM_CTX = int(os.environ.get("ASSISTANT_NUM_CTX", "16384"))

T = TypeVar("T", bound=BaseModel)


class LLMError(RuntimeError):
    """Помилка, яку можна показати користувачу людською мовою."""


@dataclass
class CallRecord:
    task: str
    model: str
    seconds: float
    prompt_tokens: int
    output_tokens: int
    attempts: int
    cached: bool
    ok: bool


CALLS: list[CallRecord] = []


def set_model(name: str) -> None:
    """Змінити модель на льоту (наприклад, для порівняння моделей)."""
    global MODEL
    MODEL = name


def _client() -> ollama.Client:
    return ollama.Client(host=HOST)


def check_connection(model: str | None = None) -> dict:
    """Перевіряє, що Ollama запущено і потрібну модель завантажено."""
    model = model or MODEL
    try:
        models = [m.model for m in _client().list().models]
    except Exception as exc:  # з'єднання відхилено, сервер не запущено тощо
        raise LLMError(
            f"Не вдалося під'єднатися до Ollama за адресою {HOST}. "
            "Встановіть Ollama (https://ollama.com/download) і переконайтеся, що вона запущена."
        ) from exc
    if model not in models:
        raise LLMError(
            f"Модель {model!r} не знайдена в Ollama. Завантажте її командою: ollama pull {model}. "
            f"Доступні моделі: {', '.join(models) or 'немає'}"
        )
    return {"host": HOST, "model": model, "available_models": models}


def _cache_key(model: str, messages: list[dict], schema: dict, options: dict, think: bool) -> str:
    raw = json.dumps([model, messages, schema, options, think], ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def ask_json(
    task: str,
    system: str,
    user: str,
    schema: type[T],
    *,
    temperature: float = 0.2,
    think: bool = False,
    retries: int = 2,
    use_cache: bool = True,
    history: list[dict] | None = None,
) -> T:
    """Надсилає промпт і повертає валідований об'єкт ``schema``.

    task    — коротка назва задачі для журналу (eda, sql, ...);
    system  — системний промпт (роль, правила);
    user    — дані та конкретне завдання;
    history — попередні повідомлення (для діалогу «виправ SQL»).
    """
    messages = [{"role": "system", "content": system}, *(history or []), {"role": "user", "content": user}]
    json_schema = schema.model_json_schema()
    # num_predict обмежує довжину відповіді: інколи модель «зациклюється» і генерує нескінченний JSON
    options = {"temperature": temperature, "num_ctx": NUM_CTX, "num_predict": 8192 if think else 3072}
    key = _cache_key(MODEL, messages, json_schema, options, think)
    cache_file = CACHE_DIR / f"{key}.json"

    if use_cache and cache_file.exists():
        payload = json.loads(cache_file.read_text(encoding="utf-8"))
        # у журнал пишемо час, який генерація зайняла під час першого (некешованого) виклику
        CALLS.append(CallRecord(task, MODEL, payload.get("seconds", 0.0), payload.get("prompt_tokens", 0),
                                payload.get("output_tokens", 0), payload.get("attempts", 1), True, True))
        return schema.model_validate_json(payload["content"])

    client = _client()
    started = time.perf_counter()
    prompt_tokens = output_tokens = 0
    last_error = ""
    for attempt in range(1, retries + 2):
        try:
            resp = client.chat(model=MODEL, messages=messages, format=json_schema,
                               think=think, options=options)
        except Exception as exc:
            raise LLMError(f"Ollama повернула помилку: {exc}") from exc
        prompt_tokens += resp.prompt_eval_count or 0
        output_tokens += resp.eval_count or 0
        content = resp.message.content or ""
        if getattr(resp, "done_reason", "") == "length":
            # модель «зациклилась» і вперлася в num_predict — пробуємо ще раз з нуля
            last_error = f"відповідь обрізано на {resp.eval_count} токенах (num_predict)"
            options = {**options, "temperature": min(1.0, options["temperature"] + 0.3)}  # інакше повториться
            continue
        try:
            obj = schema.model_validate_json(content)
        except ValidationError as exc:
            last_error = str(exc)
            # Даємо моделі побачити власну відповідь і помилку валідації.
            messages = messages + [
                {"role": "assistant", "content": content},
                {"role": "user", "content": "Відповідь не відповідає JSON-схемі. Помилка валідації:\n"
                                            f"{last_error[:1500]}\nПоверни виправлений JSON повністю."},
            ]
            continue
        seconds = time.perf_counter() - started
        CALLS.append(CallRecord(task, MODEL, round(seconds, 2), prompt_tokens, output_tokens,
                                attempt, False, True))
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(json.dumps({"content": content, "prompt_tokens": prompt_tokens,
                                          "output_tokens": output_tokens, "seconds": round(seconds, 2),
                                          "attempts": attempt, "model": MODEL}, ensure_ascii=False),
                              encoding="utf-8")
        return obj

    CALLS.append(CallRecord(task, MODEL, round(time.perf_counter() - started, 2), prompt_tokens,
                            output_tokens, retries + 1, False, False))
    raise LLMError(f"Модель {retries + 1} рази повернула невалідний JSON. Остання помилка: {last_error[:300]}")


def stats():
    """Журнал викликів LLM як DataFrame + підсумок."""
    import pandas as pd

    df = pd.DataFrame([asdict(c) for c in CALLS])
    if df.empty:
        return df
    return df


def reset_stats() -> None:
    CALLS.clear()
