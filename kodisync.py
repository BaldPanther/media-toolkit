"""Kodi и медиатека — без столкновений с самим Kodi.

Kodi выполняет «просканировать папку» (`VideoLibrary.Scan`) встроенной командой
`UpdateLibrary`, а она — выключатель: если Kodi уже сканирует, он это сканирование
останавливает, а новое не начинает (Kodi 22, `LibraryBuiltins.cpp`). Так скан из
программы обрывал собственное обновление Kodi при запуске, и сериал добавлялся
наполовину. Поэтому всё, что программа просит у Kodi, идёт через очередь (`KodiSync`):

- скан или очистка папки тайтла ставятся в очередь (`request`) и уходят по одной, только
  когда Kodi ничего не сканирует и не чистит (`Library.IsScanningVideo`). Очистку Kodi
  во время скана просто не начинает, а скан — обрывает, так что ждём обоих;
- Kodi выключен — очередь ждёт (она на диске и переживает перезапуск программы).
  Включился — сначала `GRACE` секунд на его собственное «Обновлять медиатеку при запуске»;
- раз в `CHECK` секунд медиатека на диске сверяется с прошлым разом (`check`) — то, что
  делал аддон Library Watchdog: пропали видео тайтла (удалили в Kodi или с компьютера,
  раскладка переименовала) — очистка его папки в Kodi; появились новые и за проверку не
  изменились — скан. Kodi, удаляя фильм, стирает только видеофайл — папка с .nfo,
  картинками и .edl остаётся. С галкой «убирать и папку» (`kodi.Settings.remove_folders`)
  такая папка — была с видео, видео не осталось — убирается целиком: в корзину
  накопителя (`.trash` у ZimaOS/CasaOS), иначе в Корзину системы или насовсем. Папки, где
  лежит раздача qBittorrent, не трогаются: её видео может быть ещё не создано. Перед уборкой
  папка просматривается на диске заново (`has_video`): лежит видео в любой подпапке (фильмы
  коллекции) или что-то не прочиталось — остаётся.
"""
from __future__ import annotations

import os
import re
import shutil
import sys
import threading
import time
from pathlib import Path

import busy
import kodi
import library
import nfo
import paths

_QUEUE_NAME = "kodi_queue.json"
_SNAPSHOT_NAME = "library_snapshot.json"
CHECK = 300          # секунд между сверками медиатеки
GRACE = 120          # секунд после включения Kodi — на его собственное обновление
SCAN, CLEAN = "scan", "clean"
SET = "set"          # коллекция фильма, оставшегося на месте: из movie.nfo — в базу Kodi
ART = "art"          # картинки коллекции: из подпапки в папке картинок коллекций — туда же
OPS = (SCAN, CLEAN, SET, ART)
# Папки внутри тайтла, где видео — не сам фильм: удалённый фильм их не держит.
EXTRAS = {"extras", "featurettes", "behind the scenes", "deleted scenes", "trailers",
          "sample", "samples", "other", "interviews", "scenes", "shorts"}


def _skip_dir(name: str) -> bool:
    """Служебные папки накопителя и систем: корзины, превью Synology."""
    return name.startswith((".", "@", "#", "$"))


def snapshot(tv_roots, movies_roots, extras_name: str = "Extras",
             unread: list | None = None) -> dict[str, dict[str, int]]:
    """Видео медиатеки по тайтлам: {папка тайтла: {путь видео в ней: размер}}.

    Тайтл сериала — папка прямо в корне сериалов; фильма — папка с видео (папки
    дополнительных материалов — Extras и т. п. — относятся к фильму над ними). Видео
    прямо в корне — не тайтл. Корня нет (накопитель не подключён) — его тайтлов нет в
    ответе, и `check` их не трогает. В `unread` — что прочитать не удалось: «видео пропали»
    об этих местах сказать нельзя."""
    unread = [] if unread is None else unread

    def failed(e: OSError) -> None:
        unread.append(Path(e.filename or root))

    extras = EXTRAS | {extras_name.casefold()}
    out: dict[str, dict[str, int]] = {}
    for roots, tv in ((tv_roots, True), (movies_roots, False)):
        for root in map(Path, roots):
            if not root.is_dir():
                continue
            for folder, dirs, files in os.walk(root, onerror=failed):
                dirs[:] = [d for d in dirs if not _skip_dir(d)]
                here = Path(folder)
                for name in files:
                    video = here / name
                    if not library.is_video(video):
                        continue
                    title = _title_of(video, root, tv, extras)
                    if title is None:
                        continue
                    try:
                        size = video.stat().st_size
                    except OSError:
                        unread.append(video)
                        continue
                    out.setdefault(str(title), {})[video.relative_to(title).as_posix()] = size
    return out


def _title_of(video: Path, root: Path, tv: bool, extras) -> Path | None:
    parts = video.relative_to(root).parts
    if len(parts) < 2:
        return None
    if tv:
        return root / parts[0]
    folder = video.parent
    while folder != root and folder.name.casefold() in extras:
        folder = folder.parent
    return None if folder == root else folder


def main_videos(videos: dict[str, int], extras_name: str = "Extras") -> list[str]:
    """Видео тайтла без дополнительных материалов."""
    extras = EXTRAS | {extras_name.casefold()}
    return [rel for rel in videos
            if not any(p.casefold() in extras for p in rel.split("/")[:-1])]


def has_video(folder: Path, extras_name: str = "Extras") -> bool:
    """Есть ли в папке на диске, на любой глубине, видео кроме дополнительных материалов.
    Не прочиталась хоть одна подпапка — «да»: про такую папку не сказать, что она пуста.
    Прежняя версия фильма в Extras (она носит имя папки, `autopilot._retire_old_movie`) —
    тоже видео: новая могла не докачаться, и тогда это единственная копия."""
    extras = EXTRAS | {extras_name.casefold()}
    old = re.compile(re.escape(library.norm(folder.name)) + r"(?: \(\d+\))?", re.I)
    unread: list[OSError] = []
    for here, dirs, files in os.walk(folder, onerror=unread.append):
        aside = any(d.casefold() in extras for d in Path(here).relative_to(folder).parts)
        # Скрытое (`.stage-…` прерванной раскладки) — тоже видео: терять его нельзя.
        if any(Path(n).suffix.lower() in library.VIDEO_EXTS and not library.is_system_junk(Path(n))
               and (not aside or old.fullmatch(library.norm(Path(n).stem))) for n in files):
            return True
    return bool(unread)


def remove_folder(folder: Path) -> str:
    """Папка тайтла целиком — в корзину накопителя (`.trash` выше по пути, на том же
    диске: переезд мгновенный, а корзину ZimaOS чистит сама), иначе в Корзину системы
    (Windows, macOS), иначе насовсем. → куда делась (для журнала)."""
    trash = library.drive_trash(folder)
    if trash is not None:
        dest = trash / folder.name
        if dest.exists():
            dest = trash / f"{folder.name} {time.strftime('%Y-%m-%d %H-%M-%S')}"
        shutil.move(str(folder), str(dest))
        return f"в корзину накопителя ({trash})"
    if sys.platform in ("win32", "darwin"):
        try:
            from send2trash import send2trash
            send2trash(str(folder))
            return "в Корзину"
        except (ImportError, OSError):
            pass
    shutil.rmtree(folder)
    return "насовсем"


class KodiSync:
    def __init__(self, log=None):
        self.log = log or (lambda text: None)
        # Очередь трогают поток автоматики и вкладка «Медиатека».
        self._lock = threading.RLock()
        self.queue: list[list[str]] = []        # [[SCAN|CLEAN|SET, папка тайтла], [ART, папка картинок], …]
        self.last_check = 0.0
        self._offline = False                   # Kodi не отвечал — сказали и ждём
        self._online_since: float | None = None
        self._fresh: dict[str, int] = {}        # новое видео → размер при первой встрече
        d = paths.read_json(paths.settings_path(_QUEUE_NAME))
        if isinstance(d, dict):
            self.queue = [[str(op), str(p)] for op, p in d.get("queue", [])
                          if op in OPS]

    # ------------------------------------------------------------ очередь --
    def request(self, folder, op: str = SCAN) -> None:
        """Поставить папку тайтла в очередь на скан или очистку в Kodi."""
        item = [op, str(folder)]
        with self._lock:
            if item not in self.queue:
                self.queue.append(item)
                self._save()

    def _save(self) -> None:
        try:
            paths.write_json(paths.settings_path(_QUEUE_NAME), {"queue": self.queue})
        except OSError as e:
            self.log(f"⚠ Kodi: не сохранилась очередь: {e}")

    def _next(self) -> list[str]:
        """Очистка — раньше скана той же папки: сначала убрать старые имена, потом
        добавить новые."""
        return next((i for i in self.queue if i[0] == CLEAN), self.queue[0])

    def flush(self, roots, now: float | None = None) -> None:
        """Отправить в Kodi одно дело из очереди, если он включён и свободен."""
        with self._lock:
            self._flush(roots, time.time() if now is None else now)

    def _flush(self, roots, now: float) -> None:
        s = kodi.load_settings()
        if not s.configured():
            if self.queue:
                self.queue = []
                self._save()
            return
        if not self.queue:
            return
        client = kodi.Client(s.url, s.username, s.password)
        try:
            busy = client.busy()
            if self._offline:
                self._offline = False
                self._online_since = now
                self.log(f"Kodi снова на связи - очередь ({len(self.queue)}) отправлю, когда он "
                         f"закончит своё обновление")
            if busy or (self._online_since is not None and now - self._online_since < GRACE):
                return
            pmap = kodi.detect_map(client.sources(), roots)
            op, folder = item = self._next()
            target = (pmap.to_kodi(folder) if pmap else None) or ""
            if op != SCAN and not target:
                # Папка вне медиатеки Kodi (раздача до раскладки) — чистить нечего, а пустая
                # папка значила бы очистку всей медиатеки. Коллекции и картинки — так же.
                self.queue.remove(item)
                self._save()
                return
            removed = 0
            if op == CLEAN:
                # Сначала записи без файлов — сами: очистку папки, которой больше нет
                # (раздача после раскладки), Kodi 22 пропускает (`kodi.remove_missing`).
                removed = client.remove_missing(target, _exists(pmap, roots))
                client.clean(target)
            elif op == SET:
                # Папки фильма уже нет (переехал или удалён) — это сделают очистка и скан.
                path = Path(folder) / "movie.nfo"
                if path.is_file():
                    client.set_collection(target, nfo.read_set_name(path))
            elif op == ART:
                art = {kind: target + p.name for kind in ("poster", "fanart")
                       for p in sorted(Path(folder).glob(f"{kind}.*")) if p.suffix in (".jpg", ".png")}
                if art:
                    client.set_collection_art(Path(folder).name, art)
            else:
                client.scan(target)
        except kodi.KodiOffline:
            if not self._offline:
                self.log(f"Kodi не отвечает (приставка выключена?) - в очереди {len(self.queue)}, "
                         f"отправлю, когда появится")
            self._offline = True
            self._online_since = None
            return
        except kodi.KodiError as e:
            self.log(f"⚠ {e}")
            return
        self.queue.remove(item)
        self._save()
        what = {CLEAN: "очистка", SET: "коллекция фильма", ART: "картинки коллекции"}.get(op, "сканирование")
        self.log(f"Kodi: {what} - {target or 'вся медиатека'}"
                 + (f", убрано записей без файлов: {removed}" if removed else ""))

    # ------------------------------------------------------------ медиатека --
    def check(self, tv_roots, movies_roots, extras_name: str = "Extras", owned=None,
              now: float | None = None) -> None:
        """Сверка медиатеки с прошлым разом — не чаще раза в `CHECK` секунд.

        `owned(папка)` → True, если там лежит раздача qBittorrent (её не убирать);
        None — проверить нечем, папки не убираются вовсе."""
        now = time.time() if now is None else now
        if now - self.last_check < CHECK:
            return
        with self._lock:
            self.last_check = now
            self._check(tv_roots, movies_roots, extras_name, owned)

    def _check(self, tv_roots, movies_roots, extras_name: str, owned) -> None:
        s = kodi.load_settings()
        if not s.configured():
            return
        path = paths.settings_path(_SNAPSHOT_NAME)
        stored = paths.read_json(path)
        unread: list[Path] = []
        new = snapshot(tv_roots, movies_roots, extras_name, unread)
        if not isinstance(stored, dict) or not isinstance(stored.get("titles"), dict):
            self._write(path, {"titles": new, "suspect": []})
            return
        old = stored["titles"]
        # Тайтлы без видео с прошлой сверки — на диске: подтверждение переживает перезапуск.
        suspect = {str(t) for t in stored.get("suspect") or []}
        live = [Path(r) for r in list(tv_roots) + list(movies_roots) if Path(r).is_dir()]

        def reachable(title: str) -> bool:
            t = Path(title)
            return (any(t.is_relative_to(r) for r in live)
                    and not any(t.is_relative_to(u) or u.is_relative_to(t) for u in unread))

        old_files = {f"{t}/{rel}": size for t, v in old.items() for rel, size in v.items()}
        new_files = {f"{t}/{rel}": size for t, v in new.items() for rel, size in v.items()}
        # Пропали видео — в Kodi остались записи на них.
        for title, videos in old.items():
            if not reachable(title):
                new[title] = {**videos, **new.get(title, {})}   # не прочитать — как было
                continue
            if any(f"{title}/{rel}" not in new_files for rel in videos):
                self.request(title, CLEAN)
        # Новые видео — в Kodi, когда за сверку не изменились (докопировались).
        for f, size in new_files.items():
            if f in old_files and f not in self._fresh:
                continue
            if f not in self._fresh:
                self._fresh[f] = size
            elif self._fresh.pop(f) == size:
                self.request(_title_from(f, new), SCAN)
            else:
                self._fresh[f] = size
        self._fresh = {f: v for f, v in self._fresh.items() if f in new_files}
        suspect = (self._remove_empty(old, new, {t for t in suspect if reachable(t)},
                                      extras_name, owned)
                   if s.remove_folders else set())
        data = {"titles": new, "suspect": sorted(suspect)}
        if data != stored:
            self._write(path, data)

    def _remove_empty(self, old, new, suspect: set, extras_name: str, owned) -> set:
        """Тайтлы, у которых были видео, а теперь нет (кроме доп. материалов), — папку
        целиком: со второй сверки подряд (первая только отмечает, `suspect`) и если там
        нет раздачи. Снимок знает тайтлы, а не папки: у папки коллекции, где фильм лежал
        прямо в ней, а переехал в подпапку, своих видео нет — поэтому последнее слово за
        диском (`has_video`). → отмеченные для следующей сверки."""
        def empty(title: str) -> bool:
            return (Path(title).is_dir() and not main_videos(new.get(title, {}), extras_name)
                    and not has_video(Path(title), extras_name))

        confirmed = {t for t in suspect if empty(t)}
        later = confirmed | {t for t, v in old.items() if main_videos(v, extras_name) and empty(t)}
        if owned is None:
            return later
        for title in sorted(confirmed):
            folder = Path(title)
            if owned(folder):
                continue
            with busy.hold(folder, wait=0) as mine:
                # Пока отвечал qBittorrent, туда могли положить фильм — смотрим ещё раз.
                if not mine or has_video(folder, extras_name):
                    continue
                try:
                    where = remove_folder(folder)
                except OSError as e:
                    self.log(f"⚠ Медиатека: «{folder.name}» без видео, но папка не убралась: {e}")
                    continue
            later.discard(title)
            new.pop(title, None)
            self.log(f"Медиатека: видео «{folder.name}» удалено - папка убрана {where}")
            self.request(title, CLEAN)
        return later

    def _write(self, path: Path, data) -> None:
        try:
            paths.write_json(path, data)
        except OSError as e:
            self.log(f"⚠ Медиатека: не сохранился снимок: {e}")


def _exists(pmap, roots):
    """`exists(путь Kodi)` для `kodi.remove_missing`: есть ли файл на диске. Путь не из
    медиатеки программы или её корень сейчас не подключён — «есть»: такую запись не
    трогаем, иначе отключённый накопитель вычистил бы Kodi целиком."""
    live = [Path(r) for r in roots if Path(r).is_dir()]

    def exists(kodi_path: str) -> bool:
        local = pmap.to_local(kodi_path) if pmap else None
        if local is None or not any(local.is_relative_to(r) for r in live):
            return True
        return local.exists()
    return exists


def _title_from(file_key: str, titles: dict) -> str:
    """Папка тайтла по ключу «папка/путь видео» — самая длинная подходящая."""
    return max((t for t in titles if file_key.startswith(t + "/")), key=len)
