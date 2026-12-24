"""Общий HTTP-слой для всех онлайн-источников.

Им пользуются метаданные медиатеки (`tmdb.py`, `fanart.py`, `omdb.py`) и другие
источники — один клиент, а не несколько с разной обработкой 429 и 404.

Только stdlib — модуль пригоден для headless-тестов.
"""
from __future__ import annotations

import http.client
import json
import re
import shutil
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

UA = "media-toolkit/1.0"
TIMEOUT = 25


class NetError(Exception):
    """Сетевая ошибка, отказ сервера или битый ответ. `code` — HTTP-код отказа, если был."""

    def __init__(self, *args, code: int | None = None):
        super().__init__(*(hide_keys(a) if isinstance(a, str) else a for a in args))
        self.code = code


# Ключ в адресе запроса: текст ошибки уходит в журнал, а журнал — на страницу.
_KEYS = re.compile(r"([?&](?:api_?key|client_key|key|token)=)[^&\s'\"]+", re.I)


def hide_keys(text: str) -> str:
    return _KEYS.sub(r"\1…", text)


def _request(url: str, headers: dict | None) -> urllib.request.Request:
    h = {"User-Agent": UA, "Accept": "application/json"}
    if headers:
        h.update(headers)
    return urllib.request.Request(url, headers=h)


def get_json(url: str, headers: dict | None = None, retries: int = 2,
             timeout: int = TIMEOUT):
    """GET → распарсенный JSON. 404 → None (нет данных). 429 → пауза и повтор.

    404 отдаём как None намеренно: для всех наших источников «нет записи» —
    штатный результат, а не ошибка, и вызывающий код проверяет на None.
    """
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(_request(url, headers), timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if e.code in (429, 503) and attempt < retries:
                wait = e.headers.get("Retry-After", "1") if e.headers else "1"
                try:
                    time.sleep(min(float(wait or 1), 5))
                except ValueError:
                    time.sleep(1)
                continue
            raise NetError(f"HTTP {e.code} для {url}", code=e.code) from e
        except (OSError, http.client.HTTPException) as e:     # и таймаут посреди ответа
            raise NetError(f"Сеть: {getattr(e, 'reason', e)}") from e
        except (json.JSONDecodeError, ValueError) as e:
            raise NetError(f"Битый ответ {url}: {e}") from e
    return None


def get_json_headers(url: str, headers: dict | None = None, timeout: int = TIMEOUT):
    """GET → (JSON, заголовки ответа). Без повторов: отказ по ключу или лимиту (401,
    429 до полуночи) повтором не лечится — это ответ, его код — в `NetError.code`."""
    try:
        with urllib.request.urlopen(_request(url, headers), timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace")), r.headers
    except urllib.error.HTTPError as e:
        raise NetError(f"HTTP {e.code} для {url}", code=e.code) from e
    except (OSError, http.client.HTTPException) as e:     # и таймаут посреди ответа
        raise NetError(f"Сеть: {getattr(e, 'reason', e)}") from e
    except (json.JSONDecodeError, ValueError) as e:
        raise NetError(f"Битый ответ {url}: {e}") from e


def post_json(url: str, body, timeout: int = TIMEOUT):
    """POST с телом JSON → распарсенный JSON (поиск Knaben)."""
    req = _request(url, {"Content-Type": "application/json"})
    req.data = json.dumps(body).encode("utf-8")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        raise NetError(f"HTTP {e.code} для {url}") from e
    except (OSError, http.client.HTTPException) as e:     # и таймаут посреди ответа
        raise NetError(f"Сеть: {getattr(e, 'reason', e)}") from e
    except (json.JSONDecodeError, ValueError) as e:
        raise NetError(f"Битый ответ {url}: {e}") from e


def build_url(base: str, path: str = "", **params) -> str:
    """Склейка URL с query-строкой; пустые параметры отбрасываются."""
    query = {k: v for k, v in params.items() if v not in (None, "")}
    url = f"{base}{path}"
    return f"{url}?{urllib.parse.urlencode(query)}" if query else url


def download_file(url: str, dest, timeout: int = 60) -> int:
    """Скачивает URL в `dest` через временный файл рядом. → размер в байтах.

    Временный файл и `os.replace` обязательны: обрыв связи на середине не должен
    оставлять на месте существующего постера обрезанный мусор.
    """
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        with urllib.request.urlopen(_request(url, {"Accept": "*/*"}), timeout=timeout) as r:
            with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False,
                                             prefix=".dl-", suffix=dest.suffix) as f:
                tmp = Path(f.name)
                shutil.copyfileobj(r, f)
        size = tmp.stat().st_size
        if size == 0:
            raise NetError(f"Пустой ответ: {url}")
        tmp.replace(dest)
        tmp = None
        return size
    except urllib.error.HTTPError as e:
        raise NetError(f"HTTP {e.code} для {url}") from e
    except (urllib.error.URLError, http.client.HTTPException) as e:
        raise NetError(f"Сеть: {getattr(e, 'reason', e)}") from e
    except OSError as e:
        raise NetError(f"Запись {dest}: {e}") from e
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def get_bytes(url: str, timeout: int = TIMEOUT) -> bytes:
    """GET → сырые байты (миниатюры для сетки выбора арта)."""
    try:
        with urllib.request.urlopen(_request(url, {"Accept": "*/*"}), timeout=timeout) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        raise NetError(f"HTTP {e.code} для {url}") from e
    except (OSError, http.client.HTTPException) as e:     # и таймаут посреди ответа
        raise NetError(f"Сеть: {getattr(e, 'reason', e)}") from e
