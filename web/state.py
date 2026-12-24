"""Состояние программы на сервере: рабочая папка, журнал, фоновая операция.

Всё это хранит сервер, а страница в браузере только показывает его — поэтому
её можно закрыть и открыть снова, хоть с другого компьютера, и увидеть то же,
что было: просканированные серии, найденные тайминги, ход операции.

Пользователь один, поэтому и состояние одно на всех, без сессий. Изменилось
что-то — растёт `version`; страница видит это в ответе `/api/status` и
перечитывает то, что показывает.
"""
from __future__ import annotations

import threading
import time
from pathlib import Path

import paths
from web.jobs import JobManager, Log

# Локальные настройки приложения: последний путь, настройки EDL, онлайн-правила.
_SETTINGS_NAME = "settings.json"

# Режимы запуска: своя машина (сервер слушает только её, страница открывается сама)
# и сервер (Docker, NAS — слушает сеть, браузер открывают снаружи).
DESKTOP = "desktop"
SERVER = "server"


def load_app_settings() -> dict:
    d = paths.read_json(paths.settings_path(_SETTINGS_NAME))
    return d if isinstance(d, dict) else {}  # нет файла/битый JSON: просто пустые настройки


def save_app_settings(data: dict) -> None:
    try:
        paths.write_json(paths.settings_path(_SETTINGS_NAME), data)
    except Exception:  # noqa: BLE001 — не критично, просто не сохранили
        pass


def update_app_settings(**changes) -> None:
    save_app_settings({**load_app_settings(), **changes})


class AppState:
    def __init__(self, mode: str = DESKTOP, start_path: str = ""):
        self.mode = mode
        self.log = Log()
        self.lock = threading.RLock()
        self.choosing = threading.Lock()      # папку меняет один запрос за раз (`api.scan`)
        self.version = 0
        self.jobs = JobManager(self.log, on_change=self.touch)

        self.path = start_path
        self.recursive = True
        # Программа открылась с прежней папкой — она выбрана, но ещё не сканировалась.
        self.summary = "Дорожки и серии ещё не прочитаны." if start_path else "Папка не выбрана."
        # Сводка, на которую надо обратить внимание (страница красит её оранжевым):
        # MKV нет, потому что видео другого формата. Действует, пока `summary` — она.
        self.summary_alert = ""
        # Результат последнего сканирования (core.MkvFile) — общий для вкладок
        # «Дорожки» и «EDL».
        self.files: list = []
        # Какую папку сканировали: страница по нему решает, не пора ли сканировать
        # (на «Дорожках» и «EDL» она запускает сканирование сама).
        self.scanned_path = ""
        # Чьи файлы в `files`: папку сменили, а новую просканировать не вышло (отмена,
        # ошибка) — они ещё от прежней, и трогать их нельзя (`stale`).
        self.files_path = start_path
        # Вкладки: у каждой своё состояние и свои реакции на смену папки и скан.
        self.tabs: dict[str, object] = {}
        # Когда страница последний раз спрашивала статус. На своей машине сервер
        # по нему понимает, что вкладку закрыли, и выключается сам.
        self.last_seen = time.monotonic()

    def heartbeat(self) -> None:
        self.last_seen = time.monotonic()

    def touch(self) -> None:
        with self.lock:
            self.version += 1

    def add_tab(self, name: str, tab) -> None:
        self.tabs[name] = tab

    def set_path(self, path: str, recursive: bool | None = None) -> None:
        """Сменить рабочую папку (или файл). Вкладки узнают об этом сами."""
        path = path.strip()
        changed = path != self.path
        self.path = path
        if recursive is not None:
            self.recursive = bool(recursive)
        if changed:
            # Прежняя сводка сканирования к новой папке не относится.
            self.summary = ("Дорожки и серии ещё не прочитаны." if path
                            else "Папка не выбрана.")
            for tab in self.tabs.values():
                hook = getattr(tab, "on_path_changed", None)
                if hook is not None:
                    hook(path)
        self.touch()

    def stale(self) -> bool:
        """Результат сканирования — от другой папки, а не от выбранной сейчас."""
        return bool(self.files) and self.files_path != self.path

    def target(self) -> Path | None:
        """Текущая папка или файл, если они существуют."""
        if not self.path:
            return None
        p = Path(self.path)
        return p if p.exists() else None

    def apply_scan(self, files, rescan: bool = False, path: str | None = None) -> None:
        """Новый результат сканирования — вкладкам. rescan: после «Применить»,
        выбор в вкладках сохраняется. `path` — какую папку сканировали: пока шёл скан,
        выбрать могли уже другую (`stale`).

        Что вкладке нужно досчитать с диска (`prepare_scan`: отдельные дорожки рядом с
        видео), считается до блокировки — страница тем временем продолжает обновляться."""
        for tab in list(self.tabs.values()):
            hook = getattr(tab, "prepare_scan", None)
            if hook is not None:
                hook(files)
        with self.lock:
            self.files, self.files_path = files, self.path if path is None else path
            for tab in self.tabs.values():
                hook = getattr(tab, "on_scan", None)
                if hook is not None:
                    hook(files, rescan)
        self.touch()

    def replace_file(self, fresh) -> None:
        """Один файл пересканирован (после обрезки хвоста) — подменить его в списке."""
        with self.lock:
            self.files = [fresh if str(f.path) == str(fresh.path) else f for f in self.files]

    def to_dict(self) -> dict:
        return {"path": self.path, "recursive": self.recursive, "summary": self.summary,
                "summary_warn": bool(self.summary) and self.summary == self.summary_alert,
                "scanned": len(self.files), "scanned_path": self.scanned_path,
                "stale": self.stale()}
