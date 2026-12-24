"""Ответы API, которые страница показывает человеку: ошибка, сообщение, вопрос.

Обработчик кнопки не может посреди дела спросить «Продолжить?» и ждать ответа:
запрос должен вернуться сразу. Поэтому вопрос — это ответ сервера `{"ask": …}`:
страница показывает диалог и повторяет тот же запрос, добавив выбранное в
`answers`. Обработчик идёт по своему коду заново и на этот раз проходит вопрос,
забрав ответ из `answers`. Так логика и все тексты остаются на сервере, рядом с
проверками.

Состояние программы одно на все открытые страницы: пока на одной висит вопрос, на другой
могли сменить папку или план. Поэтому ответ действует только на то, о чём спрашивали: с
вопросом уходит метка (`about` — папка и список того, что изменится), страница возвращает
её вместе с ответом, и если дело уже другое — вопрос задаётся заново.
"""
from __future__ import annotations

import hashlib

from flask import current_app, request


class Reply(Exception):
    """Досрочный ответ обработчика — не ошибка программы, а часть диалога."""

    status = 200

    def payload(self) -> dict:
        raise NotImplementedError


class UserError(Reply):
    """Сделать нельзя: нет папки, нет ключа, нет MKVToolNix."""

    status = 400

    def __init__(self, title: str, text: str = ""):
        super().__init__(text or title)
        self.title, self.text = title, text

    def payload(self) -> dict:
        return {"error": {"title": self.title, "text": self.text}}


class Info(Reply):
    """Сообщение без ошибки: «нечего применять», «всё готово»."""

    def __init__(self, title: str, text: str = ""):
        super().__init__(text or title)
        self.title, self.text = title, text

    def payload(self) -> dict:
        return {"message": {"title": self.title, "text": self.text}}


class Ask(Reply):
    """Вопрос человеку. Кнопки — (подпись, значение, вид); значение None — отмена."""

    def __init__(self, key: str, title: str, text: str, buttons, about: str = ""):
        super().__init__(title)
        self.key, self.title, self.text, self.buttons = key, title, text, buttons
        self.about = about

    def payload(self) -> dict:
        return {"ask": {
            "id": self.key, "about": self.about, "title": self.title, "text": self.text,
            "buttons": [{"label": label, "value": value, "kind": kind}
                        for label, value, kind in self.buttons],
        }}


def body() -> dict:
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def answers() -> dict:
    """Ответы страницы: {вопрос: {"value": выбранное, "about": метка вопроса}}."""
    got = body().get("answers")
    return got if isinstance(got, dict) else {}


def _mark(key: str, title: str, text: str, about) -> str:
    """Метка вопроса: папка и то, что изменится (`about`); не сказано — по тексту."""
    state = current_app.config.get("STATE")
    parts = [key, str(getattr(state, "path", "")),
             *([title, text] if about is None else map(str, about))]
    return hashlib.sha1("\n".join(parts).encode("utf-8", "replace")).hexdigest()[:16]


def choose(key: str, title: str, text: str, buttons, about=None):
    """Ответ на вопрос `key`, если он уже есть и дан об этом же; иначе спросить
    (исключение Ask). `about` — что именно изменится: файлы, дорожки, строки плана."""
    mark = _mark(key, title, text, about)
    got = answers().get(key)
    if isinstance(got, dict) and got.get("about") == mark:
        return got.get("value")
    raise Ask(key, title, text, buttons, mark)


def confirm(key: str, title: str, text: str, yes: str = "Да", no: str = "Отмена",
            danger: bool = False, about=None) -> None:
    """«Продолжить?» — проходит дальше, только если уже ответили «да»."""
    choose(key, title, text, [(no, None, "secondary"),
                              (yes, True, "danger" if danger else "primary")], about)
