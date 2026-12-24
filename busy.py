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


def _taken(folders: list[Path]) -> bool:
    return any(f == h or h in f.parents or f in h.parents for f in folders for h in _held)


@contextmanager
def hold(*folders, wait: float | None = None, cancel=None):
    """Занять папки на время работы — все сразу: откуда файлы едут и куда. → True — заняты
    нами; False — какую-то держит другой и за `wait` секунд (None — сколько понадобится,
    пока не отменят) не отпустил. None среди папок — пропускается."""
    mine_folders = [_path(f) for f in folders if f is not None]
    with _changed:
        left = wait
        while _taken(mine_folders):
            if (left is not None and left <= 0) or (cancel is not None and cancel()):
                break
            _changed.wait(0.2 if left is None else min(0.2, left))
            left = None if left is None else left - 0.2
        mine = not _taken(mine_folders)
        if mine:
            _held.extend(mine_folders)
    try:
        yield mine
    finally:
        if mine:
            with _changed:
                for f in mine_folders:
                    _held.remove(f)
                _changed.notify_all()
