"""Скачивание картинок медиатеки.

Имена файлов — те же, что уже лежат в медиатеке после tinyMediaManager, иначе
Kodi не подхватит: `poster.jpg`, `fanart.jpg`, `clearlogo.png`,
`seasonNN-poster.jpg`, `season-specials-poster.jpg`.

Расширение задаётся видом арта, а не источником: постеры и фоны на обоих
источниках — JPEG, логотипы — PNG с прозрачностью. Kodi ориентируется на имя
файла, поэтому смешивать нельзя.
"""
from __future__ import annotations

import filecmp
import os
import shutil
from dataclasses import dataclass
from pathlib import Path

import library
import metadata
import net
from metaconf import POLICY_ASK, POLICY_MISSING, POLICY_OVERWRITE

# Вид арта → расширение файла на диске.
_EXT = {
    metadata.ART_POSTER: ".jpg",
    metadata.ART_FANART: ".jpg",
    metadata.ART_LOGO: ".png",
    metadata.ART_SEASON: ".jpg",
}

# Порядок задач в логе и прогрессе: как человек смотрит на карточку тайтла,
# а не по алфавиту.
_ORDER = {metadata.ART_POSTER: 0, metadata.ART_FANART: 1,
          metadata.ART_LOGO: 2, metadata.ART_SEASON: 3}

DO_DOWNLOAD = "download"
DO_REPLACE = "replace"
DO_SKIP = "skip"
DO_ASK = "ask"


def previous_name(name: str) -> str:
    """Имя, под которым заменённая вручную картинка остаётся в Extras:
    `poster.jpg` → `poster — прежний.jpg`."""
    p = Path(name)
    return f"{p.stem} — прежний{p.suffix}"


def target_name(kind: str, season: int | None = None) -> str:
    """Имя файла картинки в папке тайтла."""
    if kind == metadata.ART_SEASON:
        if season is None:
            raise ValueError("для постера сезона нужен номер сезона")
        return library.season_poster_name(season)
    return f"{kind}{_EXT[kind]}"


@dataclass
class ArtTask:
    kind: str
    candidate: metadata.ArtCandidate
    dest: Path
    action: str
    season: int | None = None
    # Куда убрать лежащую картинку перед заменой (выбранной вручную) — или None.
    backup: Path | None = None

    @property
    def exists(self) -> bool:
        return self.action in (DO_REPLACE, DO_SKIP, DO_ASK)


@dataclass
class ArtResult:
    task: ArtTask
    ok: bool
    error: str = ""
    skipped: bool = False
    kept: Path | None = None      # где осталась прежняя картинка


def plan_art(root, chosen: dict, policy: str = POLICY_MISSING,
             exists=None, force=(), backup_dir=None) -> list[ArtTask]:
    """Выбранные кандидаты → список задач на скачивание.

    `chosen` — {(вид, сезон): ArtCandidate}; сезон у постера тайтла None.
    Политика решает судьбу уже лежащего файла: пропустить, перезаписать или
    спросить (тогда решение проставит UI, заменив DO_ASK).

    `force` — ключи (вид, сезон), которые человек выбрал сам: такая картинка
    заменяет лежащую при любой политике — иначе выбор молча пропал бы. Прежняя
    при этом не пропадает: с `backup_dir` (папка Extras тайтла) она переезжает
    туда под именем `previous_name`. Замена по политике «перезаписывать всё»
    копий не оставляет — там просят именно перезаписать.

    `exists` подменяет проверку «файл уже на месте». Нужно предпросмотру: там
    картинки ещё лежат в папке под старым именем и переедут только при
    применении плана, так что `dest.exists()` соврал бы.
    """
    root = Path(root)
    present = exists or (lambda p: p.exists())
    tasks = []
    def order(item):
        (kind, season), _ = item
        return _ORDER.get(kind, 9), -1 if season is None else season

    for (kind, season), candidate in sorted(chosen.items(), key=order):
        if candidate is None:
            continue
        dest = root / target_name(kind, season)
        if not present(dest):
            action = DO_DOWNLOAD
        elif policy == POLICY_OVERWRITE or (kind, season) in force:
            action = DO_REPLACE
        elif policy == POLICY_ASK:
            action = DO_ASK
        else:
            action = DO_SKIP
        backup = None
        if action == DO_REPLACE and (kind, season) in force and backup_dir is not None:
            backup = Path(backup_dir) / previous_name(dest.name)
        tasks.append(ArtTask(kind=kind, candidate=candidate, dest=dest,
                             action=action, season=season, backup=backup))
    return tasks


def _replace_keeping_old(task: ArtTask) -> Path | None:
    """Скачать картинку поверх лежащей, а лежащую оставить в `task.backup`.

    Сначала копия прежней — рядом с её будущим местом, под временным именем:
    не скачалось — в папке тайтла всё как было. Скачалась та же самая картинка —
    копия не нужна, и прежняя «прежняя» остаётся нетронутой. → где лежит прежняя.
    """
    backup = task.backup
    made_dir = not backup.parent.exists()
    backup.parent.mkdir(parents=True, exist_ok=True)
    tmp = backup.with_name(backup.name + ".tmp")
    shutil.copy2(task.dest, tmp)
    kept = None
    try:
        net.download_file(task.candidate.url, task.dest)
        if not filecmp.cmp(tmp, task.dest, shallow=False):
            os.replace(tmp, backup)
            kept = backup
    finally:
        if kept is None:
            tmp.unlink(missing_ok=True)
            if made_dir:
                try:
                    backup.parent.rmdir()       # создали зря — не оставляем пустую папку
                except OSError:
                    pass
    return kept


def download(tasks, stop=None, progress=None) -> list[ArtResult]:
    """Качает то, что помечено к скачиванию. DO_SKIP и DO_ASK пропускаются.

    Незакрытый DO_ASK — это не «скачать молча», а «UI не спросил»: такую задачу
    считаем пропущенной, чтобы случайно не затереть выбранную вручную картинку.
    """
    results = []
    todo = list(tasks)
    total = len(todo)
    for i, task in enumerate(todo, 1):
        if stop and stop():
            break
        if progress:
            progress(i, total, task.dest.name)
        if task.action in (DO_SKIP, DO_ASK):
            results.append(ArtResult(task, True, skipped=True))
            continue
        try:
            if task.backup is not None and task.dest.is_file():
                results.append(ArtResult(task, True, kept=_replace_keeping_old(task)))
            else:
                net.download_file(task.candidate.url, task.dest)
                results.append(ArtResult(task, True))
        except net.NetError as e:
            results.append(ArtResult(task, False, str(e)))
        except OSError as e:
            # Не удалось отложить прежнюю картинку — без копии её не заменяем.
            results.append(ArtResult(task, False, f"прежняя картинка не сохранена, замена отменена: {e}"))
    return results


def chosen_urls(tasks) -> tuple[dict, dict]:
    """Задачи → (арт тайтла, постеры сезонов) для записи ссылок в .nfo."""
    art, seasons = {}, {}
    for task in tasks:
        if task.kind == metadata.ART_SEASON:
            if task.season is not None:
                seasons[task.season] = task.candidate.url
        else:
            art[task.kind] = task.candidate.url
    return art, seasons
