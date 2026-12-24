"""Кто сейчас меняет файлы тайтла — чтобы двое не взялись за одну папку разом.

Операции страницы (перепаковка, раскладка, запись .edl) идут по одной, но автоматика
раскладывает раздачи своим потоком. Пока фильм перепаковывается, она могла бы отложить его
в Extras и поставить на то же место новую версию — а закончившаяся перепаковка записала бы
поверх неё старую. Поэтому каждый занимает свою папку: страница ждёт автоматику (та
держит папку секунды), автоматика папку, занятую страницей, оставляет до следующей проверки.
"""
from __future__ import annotations

import os
import threading
from contextlib import contextmanager
from pathlib import Path

_changed = threading.Condition()
_held: list[Path] = []


def _path(folder) -> Path:
    return Path(os.path.normcase(os.path.normpath(str(folder))))


def _taken(folder: Path) -> bool:
    return any(folder == h or h in folder.parents or folder in h.parents for h in _held)


@contextmanager
def hold(folder, wait: float | None = None, cancel=None):
    """Занять папку на время работы. → True — занята нами; False — её держит другой и за
    `wait` секунд (None — сколько понадобится, пока не отменят) не отпустил."""
    folder = _path(folder)
    with _changed:
        left = wait
        while _taken(folder):
            if (left is not None and left <= 0) or (cancel is not None and cancel()):
                break
            _changed.wait(0.2 if left is None else min(0.2, left))
            left = None if left is None else left - 0.2
        mine = not _taken(folder)
        if mine:
            _held.append(folder)
    try:
        yield mine
    finally:
        if mine:
            with _changed:
                _held.remove(folder)
                _changed.notify_all()
