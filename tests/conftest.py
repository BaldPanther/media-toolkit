# Модули проекта лежат в папке выше (не пакет) — добавляем её в sys.path,
# чтобы тесты импортировали core/edl откуда бы pytest ни запускался.
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import flask  # noqa: E402
import pytest  # noqa: E402
from flask.testing import FlaskClient  # noqa: E402

import search  # noqa: E402
import swarm  # noqa: E402
import tmdb  # noqa: E402
import tvmaze  # noqa: E402


class PageClient(FlaskClient):
    """Клиент, который отвечает на вопросы, как страница: `answers={"go": True}` уходит
    вместе с меткой вопроса — её сервер присылает в самом вопросе (web/replies.py)."""

    def post(self, *args, **kw):
        wanted = (kw.get("json") or {}).get("answers") if isinstance(kw.get("json"), dict) else None
        if not wanted or any(isinstance(v, dict) for v in wanted.values()):
            return super().post(*args, **kw)
        given = {}
        for _ in range(len(wanted) + 1):
            res = super().post(*args, **{**kw, "json": {**kw["json"], "answers": given}})
            ask = (res.get_json(silent=True) or {}).get("ask")
            if not ask or ask["id"] not in wanted or ask["id"] in given:
                return res
            given = {**given, ask["id"]: {"value": wanted[ask["id"]], "about": ask["about"]}}
        return res


flask.Flask.test_client_class = PageClient


@pytest.fixture(autouse=True)
def _no_swarm(monkeypatch):
    """Живость раздач (swarm) в тестах — без сети: трекеры будто не ответили."""
    monkeypatch.setattr(swarm, "scrape", lambda hashes: {})
    monkeypatch.setattr(swarm, "rutracker", lambda hashes: {})
    monkeypatch.setattr(swarm, "nnm", lambda hashes: {})
    search._down.clear()                # «источник недавно молчал» — не из прошлого теста


@pytest.fixture(autouse=True)
def _no_tvmaze(monkeypatch):
    """TVmaze в тестах — без сети: сериал будто не нашёлся."""
    monkeypatch.setattr(tvmaze, "show", lambda tvdb_id=None, imdb_id=None: {})
    monkeypatch.setattr(tvmaze, "specials", lambda tvdb_id=None, imdb_id=None: [])


@pytest.fixture(autouse=True)
def _no_aniliberty(monkeypatch):
    """API AniLiberty, сезоны TMDb со списками серий и английские названия сезонов — без
    сети: будто не ответили."""
    monkeypatch.setattr(search, "_aniliberty_torrents", lambda alias: [])
    monkeypatch.setattr(tmdb, "seasons", lambda tv_id, numbers, api_key: {})
    monkeypatch.setattr(tmdb, "tv_seasons", lambda tv_id, api_key: [])
