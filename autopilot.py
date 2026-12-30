"""Автоматика: новые раздачи qBittorrent в категориях «tv»/«movies» раскладываются сами.

Раз в полминуты (пока раздача из программы ждёт список файлов — раз в 5 секунд)
программа смотрит раздачи этих категорий (остальные не трогает никогда) и с каждой
новой раздачей с видео:

1. ставит галки «последовательная загрузка» и «сначала первые и последние
   части» — один раз; снимете вручную — обратно не поставит;
2. опознаёт тайтл в TMDb по имени раздачи. Не уверена — спрашивает на вкладке
   «Торренты» → «Автоматика», вариантами с кнопками;
3. раскладывает через qBittorrent, как вкладка «Медиатека» (`arrange.apply`):
   загрузка продолжается под новыми именами, сразу пишутся .nfo и картинки.
   Серии, которые в медиатеке уже есть (по номеру серии), — «не загружать»:
   поверх файла медиатеки раздача не пишет никогда;
4. как только скачано начало первой серии, смотрит её видео: 10-битный H.264
   приставки не тянут — раздачу останавливает (`Autopilot._codec_check`);
5. просит Kodi просканировать папку; докачалась — ещё раз.

Раздача, добавленная программой (поиск, слежение), встаёт в qBittorrent на паузу,
как только получен список файлов, и запускается после раскладки — до неё ничего
не скачано, лишнего на диске нет. Разложить не вышло — остаётся на паузе, и
программа предупреждает: в журнале, на вкладке и в Telegram. Так же — об
остановленной из-за видео. Больше автоматика в Telegram не пишет: туда — слежение
(`watchlist.py`).

Торренты программа не удаляет. Исключения:

- обновляемая раздача: на трекере добавили серии, у раздачи новый хеш. Новая версия
  получает имена уже скачанных файлов, qBittorrent их перепроверяет и докачивает
  только новое, а старая версия убирается из qBittorrent — файлы остаются на месте
  (`Autopilot._update`);
- гонка ссылок: у раздачи из поиска есть двойники (те же файлы под другим хешем) —
  они добавляются разом, качается та, что первой получила список файлов, остальные
  убираются. Скачать они ничего не успели (`Autopilot._race`).

Что уже сделано — в `autopilot_state.json`, чтобы перезапуск не начинал всё заново.
"""
from __future__ import annotations

import collections
import re
import shutil
import threading
import time
import unicodedata
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

import arrange
import busy
import core
import kodisync
import library
import metaconf
import metadata
import net
import nfo
import numbering
import packs
import paths
import qbit
import search
import swarm
import tmdb

_STATE_NAME = "autopilot_state.json"
INTERVAL = 30            # секунд между проверками
# Пока раздача из программы ждёт список файлов — чаще: он приходит за секунды, и
# закачка начнётся сразу, а не через полминуты.
FAST = 5
# Сколько помнить раздачу, которой в qBittorrent уже нет: в списке её не видно
# сразу, а сутки — на случай, если qBittorrent при запуске отдал список не целиком.
KEEP_GONE = 86400
# Сколько ждать список файлов у раздачи, добавленной программой: дольше — живых сидов
# почти нет (бывает у устаревшего magnet), предупредить.
STUCK = 300
# Сколько ссылок на одну раздачу пускать наперегонки (главная и двойники, см. add).
RACE = 4
# Видео на диске — то самое, если перепроверка не нашла в нём разве что кусков у краёв, по
# столько с каждой стороны: заголовок и хвост файла правят дорожки по умолчанию и главы.
EDGE = 2
# Перепроверка начинается не сразу: первые секунды qBittorrent отдаёт прежнее состояние с
# уже обнулёнными кусками (5.3.1). Сколько ждать до первого взгляда — и прежде чем верить нулю.
CHECK_FIRST = 10
CHECK_WAIT = 120


def _checking(info: dict, progress: float, since: float, now: float) -> bool:
    """Перепроверка, о которой попросили в `since`, ещё идёт или не начиналась."""
    state = str(info.get("state", ""))
    return (state.startswith("checking") or state in ("queuedForChecking", "moving")
            or now - since < CHECK_FIRST or progress <= 0 and now - since < CHECK_WAIT)
# Папку тайтла держит операция страницы — снова пробовать через столько секунд.
BUSY_RETRY = 30
# Закачка стоит (ни сидов, ни движения) дольше — предупредить; проверок не было дольше
# `IDLE_GAP` (программу выключали) — отсчёт сначала.
IDLE = 3 * 3600
IDLE_GAP = 600

NEW, ASK, DONE, ERROR, SKIP = "new", "ask", "done", "error", "skip"
STATUS_LABELS = {NEW: "в очереди", ASK: "ждёт выбора", DONE: "разложено",
                 ERROR: "ошибка", SKIP: "не видео - пропущено"}
IDLE_TEXT = (f"«{{name}}» {IDLE // 3600} ч стоит без движения: раздающих нет. Подождите или "
             f"возьмите другую раздачу")
S_OWNED = "уже в медиатеке"    # строка плана: серия уже есть — файл раздачи не загружать


@dataclass
class Item:
    """Раздача, которую видела автоматика."""
    hash: str
    name: str
    kind: str
    status: str = NEW
    title: str = ""                # «Dark Matter (2024)» — опознанный тайтл
    root: str = ""                 # папка тайтла после раскладки
    error: str = ""
    candidates: list = field(default_factory=list)   # [[tmdb_id, «Название (год)»], …]
    tmdb_id: int = 0
    wanted: list = field(default_factory=list)   # сезоны, нужные из сборника (из поиска)
    seasons: list = field(default_factory=list)  # сезоны раздачи, как их пишет трекер
    hold: bool = False             # добавлена программой на паузе — запустить после раскладки
    warned: bool = False           # о паузе из-за ошибки уже предупредили
    rivals: list = field(default_factory=list)   # гонка: хеши двойников, ждущих в qBittorrent
    waiting_since: float = 0.0     # когда добавлена программой — ждём список файлов
    stuck: bool = False            # о долгом ожидании списка файлов уже предупредили
    progress: float = 0.0
    seq_set: bool = False          # галки последовательной загрузки уже ставили
    done_notified: bool = False    # докачку уже отметили (журнал, скан Kodi)
    seen: float = 0.0              # когда последний раз была в qBittorrent
    added_on: int = 0              # когда добавлена в qBittorrent (его added_on)
    pages: list = field(default_factory=list)    # страницы раздачи на трекерах (из поиска)
    replaces: str = ""             # хеш старой версии, которую эта обновляет
    update_step: str = ""          # шаг обновления: "" → «rename» → «check»
    update_since: float = 0.0      # когда запущена перепроверка
    checked_at: float = 0.0        # когда попросили перепроверку перед запуском (`_confirmed`)
    unsafe: bool = False           # запускать как есть нельзя: пойдёт поверх чужих файлов
    partial: list = field(default_factory=list)  # закачка встала: недокачанные файлы на диске (`_idle_check`)
    update_names: list = field(default_factory=list)  # обновление: какими должны стать имена всех файлов
    fresh: list = field(default_factory=list)    # обновление: новые файлы раздачи, ещё под своими именами (`_part_shift`)
    redo: bool = False             # «Заново»: снять прежние «не загружать» перед раскладкой
    shift: int = 0                 # часть сезона со своей нумерацией (из поиска): к сериям
    shift_upto: int = 0            #   1…shift_upto в файлах прибавить shift (`_part_shift`)
    note: str = ""                 # разложено, но стоит проверить (`library.zero_based`)
    later: bool = False            # спецвыпуски раздачи («SP - 01») ждут загрузки (`_later`)
    codec_checked: bool = False    # видео первой серии проверено (`_codec_check`)
    moved: float = 0.0             # до какой доли скачано, когда закачка последний раз двигалась
    moved_at: float = 0.0          # и когда это было (`_idle_check`)
    idle: bool = False             # о том, что закачка встала, уже предупредили
    hi10: bool = False             # видео — H.264, который приставки не тянут (`core.avc_hi10`)


# --------------------------------------------------------------------------- #
# Опознание
# --------------------------------------------------------------------------- #

def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "").casefold().replace("ё", "е")
    return re.sub(r"[\W_]+", " ", text).strip()


# Год где угодно в имени: «Polden.S01.2026.WEB-DL» — после сезона, где разбор
# названия уже остановился. «1080p»/«2160p» годом не считаются.
_ANY_YEAR = re.compile(r"(?<![\d])((?:19|20)\d{2})(?![\dpPiI])")


def queries(name: str) -> list[tuple[str, int | None]]:
    """Имя раздачи → варианты (название, год) для поиска.

    Русские трекеры пишут несколько названий через « / »: «Тёмная материя / Dark
    Matter (2024) WEB-DL» — ищем по каждому. Год, найденный в любом куске, общий.
    """
    parts = [p for p in re.split(r"\s+/\s+|\s*\|\s*", name or "") if p.strip()] or [name]
    guessed = [library.guess_title_year(p) for p in parts]
    year = next((y for _, y in guessed if y), None)
    if year is None:
        m = _ANY_YEAR.search(name or "")
        year = int(m.group(1)) if m else None
    out: list[tuple[str, int | None]] = []
    for title, y in guessed:
        if title and (title, y or year) not in out:
            out.append((title, y or year))
    return out


def identify(name: str, kind: str, settings):
    """→ (SearchHit или None, кандидаты). None с кандидатами — надо спросить."""
    candidates: list = []
    for title, year in queries(name):
        hits = []
        # С годом сезона («(2026) Сезон 2» у сериала 2024-го) поиск по году
        # первого эфира ничего не даёт — тогда ищем без года.
        for y in ([year, None] if year else [None]):
            hits = metadata.search(kind, title, settings, year=y)
            if hits:
                break
        if not hits:
            continue
        if len(hits) == 1:
            return hits[0], hits
        if year:
            near = [h for h in hits if h.year and abs(h.year - year) <= 1]
            if len(near) == 1:
                return near[0], hits
        exact = [h for h in hits if _norm(h.title) == _norm(title)]
        if len(exact) == 1:
            return exact[0], hits
        candidates = candidates or hits
    return None, candidates[:5]


def known_tmdb_id(torrent: qbit.Torrent, kind: str) -> int | None:
    """Раздача уже разложена (этой программой или tinyMediaManager) — номер TMDb
    берётся из .nfo тайтла, искать по имени незачем."""
    root = torrent.content_path
    if not root.is_dir():
        root = root.parent
    name = "tvshow.nfo" if kind == library.TV else "movie.nfo"
    return nfo.read_tmdb_id(root / name)


def raw_folder(torrent: qbit.Torrent) -> Path | None:
    """Папка раздачи, которую раскладывать. Обычно — её папка в qBittorrent. Часть файлов
    уже разложена в папку тайтла, а часть осталась под именами раздачи (спецвыпуски
    «SP - 01», которых ещё не скачали, — `_later`; «Заново» после галки «и
    мини-спецвыпуски») — у раздачи два корня, и qBittorrent отдаёт папкой всю папку
    категории; тогда — её исходная папка с её именем, если там ещё что-то лежит. Файлы
    раздачи прямо в папке категории — None: раскладывать всю медиатеку нельзя."""
    folder = torrent.save_path / torrent.name
    if (torrent.name and folder != torrent.content_path
            and any(qbit.within(torrent.local(f.rel), folder) and torrent.local(f.rel) != folder
                    for f in torrent.files)):
        return folder
    if torrent.content_path != torrent.save_path:
        return torrent.content_path
    return None


def is_video_torrent(torrent: qbit.Torrent) -> bool:
    """Самый большой файл — видео. Так игры, музыка и программы отсеиваются сами."""
    biggest = max(torrent.files, key=lambda f: f.size, default=None)
    return biggest is not None and library.is_video(torrent.local(biggest.rel))


def _has_metadata(info: dict) -> bool:
    """Список файлов у раздачи уже есть. `has_metadata` — в qBittorrent 5.x; раньше —
    по состоянию: без метаданных она «metaDL» и размер у неё нулевой."""
    if "has_metadata" in info:
        return bool(info["has_metadata"])
    return (not str(info.get("state", "")).endswith("metaDL")
            and int(info.get("total_size") or info.get("size") or 0) > 0)


def free_space(kind: str) -> int:
    """Свободно на диске медиатеки этого вида, байт; 0 — не узнать."""
    meta = metaconf.load_settings()
    for root in meta.tv_roots if kind == library.TV else meta.movies_roots:
        try:
            return shutil.disk_usage(root).free
        except OSError:
            continue
    return 0


def gb(n: int) -> str:
    return f"{n / 1024 ** 3:.1f} ГБ"


def _on_disk(torrent) -> list[tuple]:
    """Видео раздачи, которые она собирается качать, а файлы на их месте уже есть."""
    return [(f, p) for f in torrent.files if f.priority
            for p in [torrent.local(f.rel)] if library.is_video(p) and p.is_file()]


def _whole(f: qbit.TorrentFile, states: list[int]) -> bool:
    """Файл на диске — это он, целиком: сошлись все куски, кроме разве что крайних (`EDGE`),
    и сошедшихся больше половины — у короткого видео «края» — это всё оно."""
    if f.progress >= 1:
        return True
    if f.pieces is None or f.pieces[1] >= len(states):
        return f.progress >= 0.98           # qBittorrent кусков не назвал
    first, last = f.pieces
    missing = [i for i in range(first, last + 1) if states[i] != 2]
    return (all(i - first < EDGE or last - i < EDGE for i in missing)
            and len(missing) * 2 < last - first + 1)


def _strange(torrent, client) -> list[str]:
    """Имена видео на диске, которые раздача переписала бы, а они — не она: ни целиком, ни её
    же недокачанный файл (тогда почти всё, что в нём есть, сверено)."""
    here = [(f, p) for f, p in _on_disk(torrent) if f.progress < 1]
    states = client.pieces(torrent.hash) if here else []
    out = []
    for f, p in here:
        try:
            st = p.stat()
        except OSError:
            continue
        # Недокачанный файл бывает «дырявым»: размер полный, а места занято меньше.
        there = min(st.st_size, getattr(st, "st_blocks", st.st_size) * 512)
        known = f.progress * f.size
        slack = min(2 * EDGE * client.piece_size(torrent.hash), there / 2) if known else 0
        if there and not _whole(f, states) and there - known > slack:
            out.append(p.name)
    return out


def _disk_size(path: Path) -> int:
    try:
        return path.stat().st_size if path.is_file() else -1
    except OSError:
        return -1


def update_map(new: qbit.Torrent, old: qbit.Torrent) -> list[tuple[str, str]]:
    """Файлы новой версии обновляемой раздачи → пути тех же файлов у старой.

    Тот же файл — тот же размер и расширение; при одинаковых размерах решает номер
    серии. Старая версия уже разложена, так что её пути — имена в медиатеке.
    """
    by_key: dict[tuple, list[str]] = {}
    for f in old.files:
        by_key.setdefault((f.size, Path(f.rel).suffix.lower()), []).append(f.rel)
    out, used = [], set()
    for f in new.files:
        cands = [r for r in by_key.get((f.size, Path(f.rel).suffix.lower()), []) if r not in used]
        if len(cands) > 1:
            episode = library.parse_episodes(Path(f.rel))
            cands = [r for r in cands if library.parse_episodes(Path(r)) == episode]
        if len(cands) == 1 and f.size:
            used.add(cands[0])
            out.append((f.rel, cands[0]))
    return out


# --------------------------------------------------------------------------- #
# Автоматика
# --------------------------------------------------------------------------- #

class Autopilot:
    def __init__(self, log=None, on_change=None, notify=None):
        self.log = log or (lambda text: None)
        self.on_change = on_change or (lambda: None)
        # Telegram — только чтобы предупредить: добавленная программой раздача
        # не разложилась и стоит на паузе. Остальное автоматика туда не пишет.
        self.notify = notify or (lambda text: False)
        # Закачка встала: кто пишет об этом с кнопкой «Найти другую» (`watchlist.idle_found`).
        self.on_idle = lambda item: self.notify(f"⏳ {IDLE_TEXT.format(name=item.name)}")
        self.items: dict[str, Item] = {}
        self.last_check = 0.0
        self.last_error = ""
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._answers: list[tuple[str, int]] = []     # (hash, номер кандидата | -1)
        # Добавление раздачи (сама, двойники, запись о ней) и список раздач из qBittorrent —
        # не вперемешку: иначе проверка застала бы раздачу, о которой ещё не записано, и
        # приняла за добавленную руками.
        self._adding = threading.Lock()
        self._saving = threading.Lock()
        self._busy: dict[str, float] = {}             # папка занята страницей — до какого времени не трогать
        self._thread: threading.Thread | None = None
        # Сканы и очистки Kodi — очередью, когда он свободен; сверка медиатеки.
        self.kodi = kodisync.KodiSync(self.log)
        self.load()

    # ------------------------------------------------------------ состояние --
    def load(self) -> None:
        d = paths.read_json(paths.settings_path(_STATE_NAME))
        items = d.get("items", {}) if isinstance(d, dict) else {}
        for h, raw in items.items():
            try:
                item = Item(**{k: v for k, v in raw.items() if k in Item.__dataclass_fields__})
                item.pages = [search.stable_page(p, item.name) for p in item.pages]
                if item.replaces and "update_names" not in raw:
                    # Обновление начала прежняя версия программы: что сверять, она не
                    # записывала — сверка сначала.
                    item.update_step = ""
                self.items[h] = item
            except TypeError:
                continue

    def save(self) -> None:
        with self._saving:              # снимок и запись — вместе: старый не ляжет поверх нового
            with self._lock:
                data = {"items": {h: asdict(i) for h, i in self.items.items()}}
            try:
                paths.write_json(paths.settings_path(_STATE_NAME), data)
            except OSError as e:
                self.log(f"⚠ Автоматика: не сохранилось состояние: {e}")

    def recent(self, limit: int = 50) -> list[Item]:
        """Раздачи, что есть в qBittorrent сейчас (на последней проверке), свежие сверху.
        Удалённые из qBittorrent не показываются — история остаётся в журнале."""
        with self._lock:
            present = [i for i in self.items.values() if i.seen >= self.last_check]
            return sorted(present, key=lambda i: i.added_on or i.seen, reverse=True)[:limit]

    # ------------------------------------------------------------ поток --
    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="autopilot", daemon=True)
            self._thread.start()

    def wake(self) -> None:
        """Проверить сейчас, не дожидаясь очередных полминуты."""
        self._wake.set()

    def _run(self) -> None:
        while True:
            try:
                self.tick()
                self.last_error = ""
            except qbit.QbitError as e:
                if str(e) != self.last_error:
                    self.log(f"⚠ Автоматика: {e}")
                self.last_error = str(e)
            except Exception as e:  # noqa: BLE001 — фоновый поток не должен умирать
                if str(e) != self.last_error:
                    self.log(f"⚠ Автоматика: {e}")
                self.last_error = str(e)
            try:
                self.library_tick()
            except Exception as e:  # noqa: BLE001
                self.log(f"⚠ Медиатека: {e}")
            self._wake.wait(FAST if self.waiting() else INTERVAL)
            self._wake.clear()

    def waiting(self) -> bool:
        """Есть ли раздача из программы, что ждёт список файлов (и ещё не застряла)."""
        with self._lock:
            return any(i.hold and i.status == NEW and not i.stuck
                       for i in self.items.values() if i.seen >= self.last_check)

    def answer(self, torrent_hash: str, index: int) -> None:
        """Выбор кандидата (со страницы или из Telegram); -1 — не раскладывать.
        Сама раскладка — в потоке автоматики, чтобы не пересечься с проверкой."""
        with self._lock:
            self._answers.append((torrent_hash, index))
        self._wake.set()

    def expect(self, torrent_hash: str, kind: str, tmdb_id: int, name: str,
               wanted=(), pages=(), replaces: str = "", seasons=(), hold: bool = False,
               rivals=(), shift=(0, 0)) -> None:
        """Раздача добавлена из поиска: тайтл уже известен, опознавать не надо.
        `wanted` — какие сезоны нужны из сборника; файлам остальных — «не загружать».
        `pages` — её страницы на трекерах: по ним узнаётся следующая версия.
        `seasons` — сезоны раздачи по трекеру, `hold` — она ждёт раскладки на паузе.
        `rivals` — хеши двойников, добавленных с ней наперегонки (см. `_race`).
        `shift` — (прибавить, до какой серии): раздача — часть сезона со своей нумерацией."""
        now = time.time()
        with self._lock:
            self.items[torrent_hash] = Item(torrent_hash, name, kind, tmdb_id=tmdb_id,
                                            wanted=sorted(set(wanted)),
                                            seasons=sorted(set(seasons)), hold=hold,
                                            pages=[p for p in pages if p], replaces=replaces,
                                            rivals=list(rivals), waiting_since=now, seen=now,
                                            shift=shift[0], shift_upto=shift[1])
        self.save()
        self._wake.set()

    def present(self) -> set[str]:
        """Хеши раздач сериалов и фильмов, что сейчас в qBittorrent (на последней проверке)."""
        with self._lock:
            return {h for h, i in self.items.items() if i.seen >= self.last_check - 1}

    def replaced_by(self, pages, new_hash: str) -> Item | None:
        """Раздача с той же страницы трекера, что ещё в qBittorrent, — старая версия."""
        pages = {search.page_key(p) for p in pages if p}
        if not pages:
            return None
        with self._lock:
            return next((i for i in self.items.values()
                         if i.hash != new_hash and {search.page_key(p) for p in i.pages} & pages
                         and not i.replaces
                         and i.status != SKIP and i.seen >= self.last_check - 1), None)

    def add(self, magnet: str, torrent_hash: str, kind: str, tmdb_id: int, name: str,
            wanted=(), pages=(), seasons=(), alts=(), shift=(0, 0), file: bytes = b"") -> str:
        """Раздачу — в qBittorrent с категорией сериалов или фильмов, дальше её ведёт
        автоматика. Новая версия уже скачиваемой раздачи — обновление. → что сказать.

        qBittorrent получает список файлов и встаёт на паузу: пока ничего не скачано,
        автоматика отмечает уже имеющиеся серии «не загружать», переименовывает
        остальные и запускает раздачу — лишнего на диске не появляется.

        В magnet дописываются трекеры (`swarm.with_trackers`): у ссылок kinozal и
        nnm-club их нет вовсе. `alts` — двойники ([{hash, magnet}]): те же файлы под
        другим хешем. Они добавляются разом с главной — наперегонки (`_race`). `file` —
        содержимое .torrent вместо ссылки."""
        qs = qbit.load_settings()
        if not qs.configured():
            raise qbit.QbitError("qBittorrent не подключён")
        category = qs.tv_category if kind == library.TV else qs.movies_category
        old = self.replaced_by(pages, torrent_hash) if qs.auto else None
        client = qbit.connect(qs)
        with self._adding:
            if file:
                client.add_file(file, category=category, stopped=qs.auto)
            else:
                client.add(swarm.with_trackers(magnet), category=category, stop_on_metadata=qs.auto)
            # С этого места раздача в qBittorrent есть — что бы ни случилось дальше, автоматика
            # должна о ней знать, иначе та так и стояла бы на паузе.
            rivals = self._add_rivals(client, torrent_hash, alts, category) if qs.auto else []
            self.expect(torrent_hash, kind, tmdb_id, name, wanted, pages,
                        replaces=old.hash if old is not None else "", seasons=seasons,
                        hold=qs.auto, rivals=rivals, shift=shift)
        if old is None:
            return "Скачиваю"
        self.log(f"Автоматика: «{name}» - новая версия «{old.name}», обновляю")
        return "Новая версия вашей раздачи - докачаю только новые серии"

    def _add_rivals(self, client, torrent_hash: str, alts, category: str) -> list[str]:
        """Двойники раздачи — в qBittorrent, наперегонки с ней. → их хеши. Двойник, что уже
        был там, — не соперник: проигравших программа убирает, а чужую раздачу трогать
        нельзя. qBittorrent не ответил — гонки нет, раздача качается одна."""
        rivals: list[str] = []
        try:
            have = {str(i.get("hash", "")) for i in client.torrents()} if alts else set()
            for alt in alts:
                if len(rivals) + 1 >= RACE:
                    break
                if alt["hash"] in have or alt["hash"] == torrent_hash:
                    continue
                try:
                    client.add(swarm.with_trackers(alt["magnet"]), category=category,
                               stop_on_metadata=True)
                except qbit.QbitError:
                    continue
                rivals.append(alt["hash"])
        except qbit.QbitError as e:
            self.log(f"⚠ Автоматика: другие ссылки на раздачу не добавлены: {e}")
        return rivals

    def retry(self, torrent_hash: str) -> None:
        with self._lock:
            item = self.items.get(torrent_hash)
            if item is not None and item.status in (ERROR, SKIP, DONE, ASK):
                item.status, item.error, item.warned = NEW, "", False
                item.note, item.redo, item.update_step = "", True, ""
                item.checked_at, item.unsafe = 0.0, False
        self._wake.set()

    # ------------------------------------------------------------ проверка --
    def tick(self) -> None:
        qs = qbit.load_settings()
        if not qs.configured() or not qs.auto:
            return
        meta = metaconf.load_settings()
        if not meta.has_tmdb():
            raise qbit.QbitError("нет ключа TMDb - опознавать раздачи нечем")
        roots = meta.tv_roots + meta.movies_roots
        client = qbit.connect(qs)
        pmap = qbit.resolve_map(client, qs, roots)
        now = time.time()
        with self._lock:
            answers = list(self._answers)
        with self._adding:
            infos = client.torrents()
            by_hash = {str(i.get("hash", "")): i for i in infos}
            # Соперники в гонке и убранные из неё — не новые раздачи: их не опознавать.
            gone = self._race(by_hash, client, qs)
            with self._lock:
                racing = {h for i in self.items.values() for h in i.rivals}
        failure = other = None
        cut = False                     # до остальных раздач проверка не дошла
        for item_info in infos:
            kind = qs.kind_of(str(item_info.get("category", "")))
            if kind is None:
                continue
            h = str(item_info.get("hash", ""))
            if h in gone or h in racing:
                continue
            added = int(item_info.get("added_on") or 0)
            with self._lock:
                item = self.items.get(h)
                if item is not None and item.added_on and added and added != item.added_on:
                    # Удалили из qBittorrent и добавили снова — файлы у неё опять с
                    # именами из раздачи, раскладывать заново. Тайтл и нужные сезоны
                    # от прошлого раза годятся: раздача та же.
                    item = Item(h, item.name, kind, tmdb_id=item.tmdb_id, wanted=item.wanted,
                                seasons=item.seasons, pages=item.pages, shift=item.shift,
                                shift_upto=item.shift_upto)
                item = item or Item(h, str(item_info.get("name", "")), kind)
                self.items[h] = item
            gap = now - item.seen > IDLE_GAP
            item.seen = now
            item.added_on = added or item.added_on
            item.progress = float(item_info.get("progress") or 0)
            # Сбой на одной раздаче — не повод бросить остальные. Второй подряд от
            # qBittorrent — он просто не отвечает, ждать таймаут на каждой незачем.
            try:
                torrent = None
                if item.status != SKIP:
                    torrent = self._check(item, item_info, client, pmap, by_hash, now, answers,
                                          meta, roots)
                self._settle(item, client)
                self._idle_check(item, item_info, torrent, client, now, gap)
            except qbit.QbitError as e:
                if failure is not None:
                    cut = True
                    break
                failure = e
            except (net.NetError, OSError, ValueError) as e:
                # TMDb не ответил на названии этой раздачи — попробуем в следующий раз.
                other = e
            else:
                failure = None
        with self._lock:
            # Ответ остаётся, пока раздача ждёт выбора: не вышло применить сейчас (сбой сети,
            # папка занята) — применится в следующий раз.
            self._answers = [a for a in self._answers if a not in answers
                             or (a[0] in self.items and self.items[a[0]].status == ASK)]
            if not cut:
                for h in [h for h, i in self.items.items() if now - i.seen > KEEP_GONE]:
                    del self.items[h]
        if not cut:
            self.last_check = now
        self.save()
        self.on_change()
        if failure is not None or other is not None:
            raise failure or other

    def _check(self, item: Item, info: dict, client, pmap, by_hash, now, answers, meta,
               roots):
        """Одна раздача за один проход. → она же с файлами (`qbit.Torrent`) или None."""
        torrent = qbit.torrent_of(info, client, pmap)
        if torrent is None:
            # Нет метаданных — ждём. Папка вне медиатеки — ждать нечего, а добавленная
            # программой раздача так и стояла бы на паузе молча.
            if (item.hold and item.status == NEW
                    and pmap.to_local(str(info.get("save_path") or "")) is None):
                self._fail(item, "папка раздачи вне медиатеки программы - проверьте категорию "
                                 "в qBittorrent")
            elif (item.hold and item.status == NEW and item.waiting_since
                  and now - item.waiting_since > STUCK):
                self._stuck(item)
            return None
        if item.stuck:
            item.stuck, item.error = False, ""      # дождались
        if not item.name or item.name.lower() == item.hash:
            # Добавлена хешем без названия — теперь оно известно: по нему и опознавать.
            item.name = torrent.name or item.name
        if not is_video_torrent(torrent):
            item.status = SKIP
            return torrent
        if not item.seq_set:
            self._sequential(client, info)
            item.seq_set = True
        if self._busy.get(item.hash, 0) > now:
            return torrent
        if item.replaces:
            if item.status == NEW:
                old = by_hash.get(item.replaces) or {}
                with busy.hold(torrent.content_path, pmap.to_local(str(old.get("content_path") or "")),
                               wait=0) as mine:
                    if not mine:
                        self._busy[item.hash] = now + BUSY_RETRY
                    elif self._update(item, info, torrent, client, pmap, by_hash, now):
                        return torrent      # имена файлов сменились — дальше по новым
            if item.replaces or item.status != NEW or self._busy.get(item.hash, 0) > now:
                return torrent
        if (item.hold and item.status in (NEW, ASK)
                and not self._confirmed(item, info, torrent, client, now)):
            return torrent
        for h_answer, index in answers:
            if h_answer == item.hash and item.status == ASK:
                self._apply_answer(item, index, torrent, client, meta, roots)
        if item.status == NEW:
            self._process(item, torrent, client, meta, roots)
        if item.status == DONE and item.later:
            self._later(item, torrent, client, meta, roots)
        if item.status == DONE and not item.codec_checked:
            self._codec_check(item, torrent, client)
        if item.status == DONE and item.progress >= 1 and not item.done_notified:
            item.done_notified = True
            self.log(f"Автоматика: скачано - {item.title}")
            self._kodi(item.root, roots)
        return torrent

    def _idle_check(self, item: Item, info: dict, torrent, client, now: float, gap: bool) -> None:
        """Закачка началась и встала: сидов нет, и `IDLE` секунд ничего не прибавилось.
        Сказать один раз — на вкладке и в Telegram; ничего не удаляется, сид может и
        вернуться. Пауза, очередь и проверка файлов — не простой, отсчёт сначала; но уже
        сказанное снимает только скачанное: сид, что мелькнул и ничего не дал, — не повод
        писать о той же раздаче ещё раз."""
        waiting = (item.status == DONE and item.progress < 1 and not item.hold
                   and str(info.get("state", "")) in ("stalledDL", "forcedDL", "downloading")
                   and not int(info.get("num_seeds") or 0))
        if item.idle:
            if item.progress > item.moved:
                item.idle, item.partial = False, []
                self.log(f"Автоматика: «{item.name}» - закачка снова идёт")
            elif torrent is not None:
                item.partial = self._partial(torrent, client)
        if not waiting or gap or not item.moved_at or item.progress > item.moved:
            item.moved, item.moved_at = item.progress, now
            return
        if item.idle or now - item.moved_at < IDLE:
            return
        item.idle = True
        item.partial = self._partial(torrent, client) if torrent is not None else []
        self.log(f"⚠ Автоматика: {IDLE_TEXT.format(name=item.name)}")
        try:
            client.reannounce(item.hash)        # вдруг у трекеров участники есть
        except qbit.QbitError:
            pass
        self.on_idle(item)

    @staticmethod
    def _partial(torrent, client) -> list[str]:
        """Недокачанные видео раздачи, что уже лежат на диске: взамен их возьмут из другой
        раздачи, а лежащая серия считается имеющейся. Целое видео, у которого не сошлись
        только края (`_whole`), сюда не попадает: его удалять нельзя."""
        here = _on_disk(torrent)
        states = client.pieces(torrent.hash) if here else []
        return [str(p) for f, p in here if not _whole(f, states)]

    def _confirmed(self, item: Item, info: dict, torrent, client, now: float) -> bool:
        """Раздачу, добавленную программой, можно раскладывать и запускать: на месте её видео
        ничего не лежит — или лежат они же. Другое видео под тем же именем закачка молча
        переписала бы. Лежит что-то неизвестное — сначала перепроверка в qBittorrent."""
        strange = _strange(torrent, client)
        if not strange:
            item.checked_at = 0.0
            return True
        if not item.checked_at:
            client.recheck(item.hash)
            item.checked_at = now
            return False
        if _checking(info, item.progress, item.checked_at, now):
            return False
        item.unsafe = True
        self._fail(item, f"на паузе - на месте её файлов уже лежат другие видео: "
                         f"{', '.join(strange[:3])}. Закачка пошла бы поверх. Нужна эта раздача - "
                         f"уберите те файлы и нажмите «Заново»")
        return False

    def _stuck(self, item: Item) -> None:
        """Раздача из программы STUCK секунд без списка файлов — ни по одной ссылке, если
        их было несколько: живых сидов почти нет. Так бывает с устаревшим magnet
        (раздачу перезалили, а источник знает прежний). Предупредить раз и ждать дальше:
        сид может и появиться."""
        if item.stuck:
            return
        item.stuck = True
        links = f" ни по одной из {len(item.rivals) + 1} ссылок" if item.rivals else ""
        text = (f"«{item.name}» уже {STUCK // 60} мин без списка файлов{links}: живых сидов "
                f"почти нет. Возьмите другую раздачу или скачайте .torrent со страницы трекера")
        item.error = text
        self.log(f"⚠ Автоматика: {text}")
        self.notify(f"⏳ {text}.")

    def _race(self, by_hash: dict, client, qs) -> set[str]:
        """Гонка ссылок одной раздачи (`add`): у какой первой пришёл список файлов, ту и
        качаем, остальные — из qBittorrent. Скачать они ничего не успели: до списка
        файлов качать нечего, а с ним раздача из программы сразу встаёт на паузу.
        Пришёл сразу у нескольких — где больше сидов. Ссылку, которую за это время перенесли
        в другую категорию, не трогаем. → убранные хеши."""
        gone: set[str] = set()
        with self._lock:
            racing = [i for i in self.items.values() if i.rivals]
        for item in racing:
            group = [item.hash] + item.rivals
            ready = [h for h in group if h in by_hash and _has_metadata(by_hash[h])]
            if not ready:
                continue
            win = max(ready, key=lambda h: (int(by_hash[h].get("num_seeds") or 0), h == item.hash))
            losers = [h for h in group if h != win and h in by_hash
                      and qs.kind_of(str(by_hash[h].get("category", ""))) is not None]
            for h in losers:
                try:
                    client.remove_keep_files(h)
                except qbit.QbitError as e:
                    self.log(f"⚠ Автоматика: «{item.name}» - лишняя ссылка не убралась: {e}")
            gone |= set(losers)
            with self._lock:
                self.items.pop(item.hash, None)
                # added_on — от новой раздачи: иначе проверка приняла бы её за добавленную заново.
                self.items[win] = replace(item, hash=win, rivals=[],
                                          added_on=item.added_on if win == item.hash else 0)
            self.log(f"Автоматика: «{item.name}» - список файлов пришёл "
                     + ("по основной ссылке" if win == item.hash
                        else "по другой ссылке на ту же раздачу")
                     + (f", остальные ({len(losers)}) убраны из qBittorrent" if losers else ""))
        return gone

    def _settle(self, item: Item, client) -> None:
        """Добавленная программой раздача стоит на паузе, пока её не разложат.
        Разложена (или это не видео) — запустить. Не вышло — оставить на паузе,
        чтобы не качать мимо медиатеки и не дублировать, и предупредить один раз."""
        if not item.hold or item.status == NEW:
            return
        if item.status in (DONE, SKIP) and not item.replaces:
            client.start(item.hash)
            item.hold = item.warned = False
            return
        if item.warned:
            return
        item.warned = True
        why = item.error if item.status == ERROR else "не уверена, что это за тайтл"
        self.log(f"⚠ Автоматика: «{item.name}» на паузе - {why}")
        # Обновление, что не сошлось со скачанным, запускать как есть нельзя: пойдёт поверх.
        then = ("" if item.replaces or item.unsafe else "\n\nРазберитесь на вкладке «Торренты» → «Автоматика» и "
                "нажмите «Заново» - или запустите её в qBittorrent как есть.")
        self.notify(f"⏸ Раздача на паузе: {item.name}\n\n{why}.{then}")

    def _update(self, item: Item, info: dict, torrent, client, pmap, by_hash, now) -> bool:
        """Обновление раздачи — по шагам, раз в проверку: qBittorrent делает всё не
        сразу. Список файлов есть → переименовать их в уже скачанные → перепроверить →
        старую версию убрать (файлы остаются). Дальше — обычная раскладка: старые серии уже
        на местах, новые переименуются, и только после неё раздача запускается (`_settle`).

        Перепроверка обязана узнать прежние видео. Не узнала (под тем же размером оказалась
        другая серия, файл переделан, раздача в ошибке) — новая версия начала бы писать
        поверх них, поэтому остаётся на паузе, а старая — в qBittorrent, как была. То же —
        если на месте нового файла уже лежит другой (серию перезалили под тем же именем):
        переименовать новый в сторону нельзя — qBittorrent сдвинул бы лежащий, а «не
        загружать» не спасает его края: куски на стыке с соседней серией пишутся и туда.

        → переименованы ли файлы: тогда дальше — в следующую проверку, по новым именам."""
        old_info = by_hash.get(item.replaces)
        item.hold = True                    # добавлена на паузе; запустит раскладка (`_settle`)
        if item.update_step == "":
            old = qbit.torrent_of(old_info, client, pmap) if old_info else None
            # Папка тайтла, где лежит старая версия, — «Show (2026)».
            # Файлы «не загружать» (мини-спецвыпуски, лишние сезоны) остались под своими
            # именами в исходной папке — они не в счёт.
            if old is not None:
                old.files = [f for f in old.files if f.priority]
            tops = {f.rel.split("/")[0] for f in old.files if "/" in f.rel} if old else set()
            top = next(iter(tops)) if len(tops) == 1 and all("/" in f.rel for f in old.files) else ""
            same_place = bool(top) and old.save_path == torrent.save_path
            pairs = update_map(torrent, old) if same_place else []
            if old is None:
                # Старую уже убрали из qBittorrent, а её файлы остались: то же место и тот же
                # размер — тот же файл, сверка это подтвердит.
                pairs = [(f.rel, f.rel) for f in torrent.files if _disk_size(torrent.local(f.rel)) == f.size > 0]
            if not pairs:
                self.log(f"Автоматика: «{item.name}» - со старой версией общих файлов нет, "
                         f"качаю целиком")
                if not self._blocked(item, torrent, [(f.rel, f.rel) for f in torrent.files], ()):
                    item.replaces = ""
                return False
            # Новые серии — тоже в папку тайтла: у раздачи одна общая папка, и
            # раскладка дальше смотрит только её.
            matched = {new_rel for new_rel, _ in pairs}
            # («Заново» после неудачной сверки — файлы уже там.)
            fresh = [(f.rel, f.rel if not top or f.rel.startswith(f"{top}/") else f"{top}/{f.rel}")
                     for f in torrent.files if f.rel not in matched]
            moves = pairs + fresh
            if self._blocked(item, torrent, moves, pairs):
                return False
            item.fresh = [target for _, target in fresh]
            item.update_names = [target for _, target in moves]
            for new_rel, target in moves:
                if new_rel != target:
                    client.rename_file(item.hash, new_rel, target)
            self.log(f"Автоматика: «{item.name}» - уже скачано файлов: {len(pairs)}, сверяю")
            item.update_step = "rename"
            return True
        elif item.update_step == "rename":
            client.recheck(item.hash)
            item.update_step, item.update_since = "check", now
        elif item.update_step == "check":
            broken = str(info.get("state", "")) in ("error", "missingFiles")
            if not broken and _checking(info, item.progress, item.update_since, now):
                return False
            # Все видео, что лежат на местах раздачи, а не только целые у старой: у той и
            # скачанная серия бывает «99%» — после правки заголовка.
            lost = _strange(torrent, client)
            # Переименование не прошло — или место нового файла заняли, пока шла сверка.
            lost += sorted(set(item.update_names) - {f.rel for f in torrent.files})
            lost += [f.rel for f in torrent.files
                     if f.rel in item.fresh and torrent.local(f.rel).is_file()]
            if broken or lost:
                what = ("qBittorrent сообщает об ошибке" if broken else
                        f"не совпало с уже скачанным: {', '.join(Path(r).name for r in lost[:3])}")
                self._fail(item, f"новая версия на паузе - {what}. Старая раздача и файлы на "
                                 f"месте. Уберите новую из qBittorrent, файлы оставьте")
                return False
            if old_info is not None:
                client.remove_keep_files(item.replaces)
            self.log(f"Автоматика: «{item.name}» - обновлено: уже было {item.progress:.0%}, "
                     f"старая версия убрана из qBittorrent (файлы на месте), докачиваю новое")
            item.replaces, item.update_step, item.update_names = "", "", []
        return False

    def _blocked(self, item: Item, torrent, moves, pairs) -> bool:
        """Место файла новой версии — нынешнее или то, куда он поедет, — занято чужим файлом
        на диске: тогда ничего не переименовывать и не качать. `pairs` — файлы, что и есть
        уже скачанные: им там и лежать."""
        own = {target for _, target in pairs}
        taken = {rel for rel, target in moves if rel != target and torrent.local(rel).is_file()}
        taken |= {target for _, target in moves
                  if target not in own and torrent.local(target).is_file()}
        if not taken:
            return False
        names = ", ".join(sorted(Path(t).name for t in taken)[:3])
        self._fail(item, f"новая версия на паузе - на месте её файлов уже лежат другие: {names}. "
                         f"Старая раздача работает. Нужна новая - уберите из qBittorrent старую "
                         f"(файлы оставьте), удалите эти файлы и нажмите «Заново»")
        return True

    def _codec_check(self, item: Item, torrent, client) -> None:
        """Видео раздачи — H.264, который приставки не тянут (`core.avc_hi10`): раздачу
        остановить, пока скачано немного, и предупредить — на вкладке и в Telegram.
        Название об этом молчит почти всегда (rutracker кодек не пишет), а заголовок
        файла говорит точно.

        Смотрится первая загружаемая серия: раздача качается последовательно, первые и
        последние части — первыми, и заголовок приходит в первые секунды. Его ещё нет —
        следующая проверка. Раздача уже докачана — только предупредить. Проверка одна:
        запустите раздачу снова — её не остановят."""
        videos = [f for f in torrent.files
                  if f.priority and library.is_video(torrent.local(f.rel))]
        if not videos:
            item.codec_checked = True
            return
        first = min(videos, key=lambda f: f.index)
        path = torrent.local(first.rel)
        hi10 = core.video_hi10(path) if path.is_file() else None
        if hi10 is None:
            # Файл докачан, а видео в нём не прочиталось — проверять больше нечего.
            item.codec_checked = first.progress >= 1
            return
        item.codec_checked = True
        if not hi10:
            return
        item.hi10 = True
        running = torrent.progress < 1
        if running:
            client.stop(item.hash)
            item.hold = False               # запустит её теперь только человек, не раскладка
        why = "Видео - 10-битный H.264: приставки и телевизоры его не тянут, будут рывки."
        then = ("Раздача остановлена - возьмите другую (лучше HEVC) или запустите эту в "
                "qBittorrent как есть." if running else "Раздача уже скачана.")
        item.note = " ".join(filter(None, [item.note, why, then]))
        self.log(f"⚠ Автоматика: «{item.name}» - {why} {then}")
        if running:
            self.notify(f"⏸ Раздача остановлена: {item.name}\n\n{why}\n\n{then}")

    def _sequential(self, client: qbit.Client, info: dict) -> None:
        if not info.get("seq_dl"):
            client.toggle_sequential(str(info["hash"]))
        if not info.get("f_l_piece_prio"):
            client.toggle_first_last(str(info["hash"]))

    def _process(self, item: Item, torrent, client, meta, roots) -> None:
        known = item.tmdb_id or known_tmdb_id(torrent, item.kind)
        if known:
            self._arrange(item, known, torrent, client, meta, roots)
            return
        hit, candidates = identify(item.name, item.kind, meta)
        if hit is None and not candidates:
            self._fail(item, "не нашлось в TMDb - разложите на вкладке «Медиатека»")
            return
        if hit is None:
            item.status = ASK
            item.candidates = [[c.tmdb_id, c.label()] for c in candidates]
            self.log(f"Автоматика: не уверена, что это - «{item.name}». Ждёт выбора.")
            return
        self._arrange(item, hit.tmdb_id, torrent, client, meta, roots)

    def _apply_answer(self, item: Item, index: int, torrent, client, meta, roots) -> None:
        if index < 0 or index >= len(item.candidates):
            item.status, item.error = SKIP, "не раскладывать - выбрано вручную"
            return
        tmdb_id, _ = item.candidates[index]
        # Запомнить сразу: не вышло разложить (сеть, папка) — «Заново» не спросит ещё раз.
        item.tmdb_id = int(tmdb_id)
        self._arrange(item, int(tmdb_id), torrent, client, meta, roots)

    def _arrange(self, item: Item, tmdb_id: int, torrent, client, meta, roots,
                 durations: bool = False) -> None:
        """Раскладка раздачи. `durations` — второй проход по скачанным спецвыпускам
        раздачи («SP - 01»): номер TMDb — по их длительности (`_later`)."""
        files = qbit.TorrentFiles(client, [torrent])
        folder = raw_folder(torrent)
        if folder is None:
            # Файлы раздачи лежат прямо в папке категории — «папка раздачи» тогда вся
            # медиатека, а раскладывать её целиком нельзя.
            self._fail(item, "у раздачи нет своей папки - разложите на вкладке «Медиатека»")
            return
        try:
            extra, overrides = files.extra(), {}
            if item.kind == library.TV:
                full = library.scan_folder(folder, extra, meta.extras_folder)
                nb = numbering.for_title(tmdb_id, meta.tmdb_key)
                # Сборник со своей нумерацией (VCB-Studio): сезоны из пометок папок,
                # режиссёрская версия — склеенными сериями (`packs`).
                maze = packs.tvmaze_specials(tmdb_id, meta.tmdb_key)
                pack = packs.layout(full, nb, packs.tmdb_runtimes(tmdb_id, meta.tmdb_key), maze)
                single = self._torrent_season(item, full, pack, tmdb_id, meta)
                tracker = (self._tracker_episodes(item, full, nb, pack, single) if nb.grouped
                           else self._season_episodes(full, pack, single))
                tracker = self._part_shift(item, full, tracker, single,
                                           {torrent.local(rel) for rel in item.fresh})
                minis = set() if search.load_prefs().minis else packs.minis(full)
                if item.redo:
                    # «Заново»: прежние «не загружать» — от прошлой раскладки, нужное
                    # отметится снова (`_skip_unwanted`, `_skip_owned`).
                    client.set_file_priority(torrent.hash, [f.index for f in torrent.files], 1)
                    item.redo = False
                skipped = self._skip_unwanted(item, torrent, client, tracker, minis, full)
                extra = {p: s for p, s in extra.items() if p not in skipped}
                scan = library.scan_folder(folder, extra, meta.extras_folder)
                if nb.grouped:
                    info, overrides = self._grouped_info(tmdb_id, meta, nb, scan, tracker)
                else:
                    videos = set(scan.videos)
                    overrides = {v: se for v, se in tracker.items() if v in videos}
                    sizes: dict[int, int] = {}
                    for v in scan.videos:
                        season, numbers = overrides.get(v) or scan.episodes_of(v)
                        if season is not None:
                            sizes[season] = sizes.get(season, 0) + max(len(numbers), 1)
                    info = metadata.fetch(item.kind, tmdb_id, meta,
                                          seasons=sorted(set(sizes) | set(scan.season_dirs.values())),
                                          season_sizes=sizes)
                lengths = window = None
                if durations:
                    lengths = {v: s for v in scan.videos
                               if library.release_special(v) is not None and v.is_file()
                               for s in [core.video_info(v)[1]] if s}
                    window = self._special_window(item, tmdb_id, meta, overrides)
                overrides.update(packs.specials(
                    scan, info, self._specials_taken(tmdb_id, meta, files),
                    packs.tmdb_movies(info, meta.tmdb_key, meta.meta_language), maze,
                    durations=lengths, window=window))
            else:
                info = metadata.fetch(item.kind, tmdb_id, meta)
            arrange.resolve_name_language(info, meta)
            chosen = arrange.choose_art(
                info, arrange.art_languages(meta.art_languages, info.original_language))
            plan = library.build_plan(folder, item.kind, info, meta, overrides=overrides,
                                      extra=extra)
            if any(r.status == library.S_COLLECTION for r in plan.rows):
                self._fail(item, "в раздаче несколько фильмов - разложите вручную")
                return
            with busy.hold(plan.root, folder, wait=0) as mine:
                if not mine:
                    # Страница перепаковывает или раскладывает этот тайтл — после неё.
                    self._busy[item.hash] = time.time() + BUSY_RETRY
                    item.later = item.later or durations
                    return
                owned = (self._skip_owned(item, plan, files, client, roots)
                         if item.kind == library.TV else 0)
                if item.kind == library.MOVIE:
                    self._retire_old_movie(item, plan, files, meta, roots)
                policy = (meta.existing_policy if meta.existing_policy != metaconf.POLICY_ASK
                          else metaconf.POLICY_MISSING)
                out = arrange.apply(plan, info, chosen, policy, torrents=files, settings=meta)
        except Exception as e:  # noqa: BLE001 — сеть, TMDb, qBittorrent: всё в отчёт
            self._fail(item, str(e))
            return
        self._busy.pop(item.hash, None)
        item.fresh = []
        item.tmdb_id = tmdb_id
        item.title = library.title_with_year(info.folder_title, info.year)
        item.root = str(plan.root)
        item.candidates = []
        for e in [f"{r.row.src}: {r.error}" for r in out.failed] + out.errors:
            self.log(f"✗ Автоматика: {e}")
        if out.failed:
            self._fail(item, f"не переименовано файлов: {len(out.failed)} - см. журнал")
            return
        # Видео, которое план оставил как есть (нет номера серии, два файла на одно
        # имя), — не «разложено»: раздача качалась бы под своими именами мимо медиатеки.
        rows = [r for r in plan.rows if r.what == "video"
                and r.action == library.A_SKIP and r.status != S_OWNED]
        # Спецвыпуски раздачи («SP - 01») без названия: номер TMDb у них — по длительности,
        # а её не узнать, пока файл не скачан. Раздачу из-за них не держим: остальное
        # разложено и качается, они — вторым проходом, когда скачаются (`_later`).
        later = [r for r in rows if library.release_special(r.src) is not None]
        if later and len(later) == len(rows) and not durations:
            rows = []
            item.later = True
        stuck = collections.Counter(r.status for r in rows)
        if stuck:
            why = ", ".join(f"{status}: {n}" for status, n in stuck.items())
            self._fail(item, f"не разложено видео - {why}; разложите на вкладке «Медиатека»")
            return
        item.status, item.error = DONE, ""
        # Все серии раздачи уже лежат в медиатеке — она «разложена», но не качает ничего:
        # сказать прямо, иначе выглядит как зависшая (или сезон опознан не тот).
        notes = list(plan.warnings)
        if owned and owned == sum(r.what == "video" for r in plan.rows):
            notes.append("все серии уже есть в медиатеке - ничего не качается")
        item.note = "; ".join(notes)
        if plan.zero_shifted:
            self.log(f"Автоматика: {item.title} - в раздаче счёт серий с 00, номера сдвинуты "
                     f"на 1 (сезон {', '.join(map(str, plan.zero_shifted))})")
        for warning in plan.warnings:
            self.log(f"⚠ Автоматика: {item.title} - {warning}")
        if out.set_note:
            self.log(f"⚠ Автоматика: {item.title} - {out.set_note}")
        self.log(f"Автоматика: разложено - {item.title} ({plan.root}), "
                 f"через qBittorrent {out.via_qbit}, .nfo {out.nfo}, картинок {out.art_done}"
                 + (f", картинок коллекции {out.set_art}" if out.set_art else "")
                 + (f", уже есть в медиатеке - не загружать: {owned}" if owned else "")
                 + (f"; спецвыпуски раздачи без названия ({len(later)}) - разложу по длине, "
                    f"когда скачаются" if item.later else ""))
        self._kodi(item.root, roots)
        if out.set_folder is not None:
            self.kodi.request(out.set_folder, kodisync.ART)      # после скана: коллекция уже есть

    @staticmethod
    def _explicit_season(scan, video) -> bool:
        """Сезон видео написан: «S02E05» в имени или папка «Season 2»."""
        return library.parse_episodes(video)[0] is not None or video.parent in scan.season_dirs

    def _torrent_season(self, item: Item, scan, pack, tmdb_id: int, meta) -> int | None:
        """Сезон раздачи одного сезона: из поиска, пометкой в названии («[S02]», «ТВ-2»),
        числом за названием тайтла («Cyberpunk: Edgerunners 2» у AniLiberty, у раздачи,
        добавленной мимо поиска) или названием сезона в TMDb («Code Geass: Hangyaku no
        Lelouch R2»). Нужен, только если у какой-то серии сезон не написан — иначе
        названия у TMDb не спрашиваются. Несколько сезонов — None."""
        seasons = item.seasons or search.parse_title(item.name).get("seasons", [])
        if not seasons and any(v not in pack and scan.episodes_of(v)[1]
                               and not self._explicit_season(scan, v) for v in scan.videos):
            title = search.title_info(library.TV, tmdb_id, meta.tmdb_key)
            n = search.release_season(item.name, title)
            seasons = [n] if n else []
        return seasons[0] if len(seasons) == 1 else None

    def _season_episodes(self, scan, pack, single: int | None) -> dict:
        """Обычный сериал: серии, у которых сезон не написан (раздача одного сезона
        плоской папкой: «Cyberpunk_Edgerunners_2_[01].mkv»), — в сезон раздачи
        `single`, а не в первый. → {видео: (сезон, [серии])} поверх сборника `pack`."""
        out = dict(pack or {})
        if single is None:
            return out
        for v in scan.videos:
            season, numbers = scan.episodes_of(v)
            if v not in out and numbers and season != 0 and not self._explicit_season(scan, v):
                out[v] = (single, numbers)
        return out

    @staticmethod
    def _part_shift(item: Item, scan, tracker: dict, single: int | None, fresh=()) -> dict:
        """Раздача — часть сезона со своей нумерацией: «Dr. Stone Science Future 3 -
        AniLiberty [1-13]» — серии 25-37 4-го сезона, а в файлах «[01]»-«[13]». Без сдвига
        они легли бы на S04E01-13 — серии первой части, что уже есть, и раздача не
        скачалась бы вовсе. Сдвиг знает поиск (`search._part_episodes`). Только если все
        номера в раздаче — в пределах части и одного её сезона: сквозные («S04E25») и
        сборники — как есть. `fresh` — у обновлённой раздачи только новые файлы: она уже в
        папке тайтла, и остальные серии там — разложенные, со своими номерами."""
        if not item.shift or single is None:
            return tracker
        local = {}
        fresh = {library.norm(p) for p in fresh}
        for v in scan.videos:
            if fresh and library.norm(v) not in fresh:
                continue
            season, numbers = tracker.get(v) or scan.episodes_of(v)
            if season == 0 or not numbers:
                continue                    # спецвыпуск, видео без номера — разберёт план
            if season not in (None, single):
                return tracker
            local[v] = numbers
        found = {n for numbers in local.values() for n in numbers}
        if not found or max(found) > item.shift_upto:
            return tracker
        # Часть, посчитанная с нуля («[00]»-«[12]»), — как у `library.zero_based`.
        zero = 1 if found == set(range(item.shift_upto)) else 0
        out = dict(tracker)
        for v, numbers in local.items():
            out[v] = (single, [n + item.shift + zero if n or zero else 0 for n in numbers])
        return out

    def _tracker_episodes(self, item: Item, scan, nb, pack=None, single=None) -> dict:
        """Серии аниме со сквозной нумерацией в TMDb → {видео: (сезон, [серии])} в
        нумерации трекеров: «[ТВ-3] - 02», «S03E02» и сквозное «50» — одна (3, [2]).
        `pack` — уже разобранные серии сборника (`packs.layout`), `single` — сезон
        раздачи (`_torrent_season`). Спецвыпуски и видео без номера — как есть, их
        разберёт план."""
        out = dict(pack or {})
        for v in scan.videos:
            season, numbers = scan.episodes_of(v)
            if v in out or not numbers or season == 0:
                continue
            explicit = self._explicit_season(scan, v)
            season, episode = nb.place(numbers[0], season if explicit else single)
            out[v] = (season, [episode])
        return library.zero_based(
            out, {s.season: set(range(1, s.count + 1)) for s in nb.spans})[0]

    def _grouped_info(self, tmdb_id: int, meta, nb, scan, tracker: dict):
        """Карточка и номера серий в медиатеке для аниме со сквозной нумерацией.

        В медиатеке серия ложится так, как там уже принято у тайтла: сквозным
        номером TMDb (S01E50) или по сезонам трекеров (S03E02); тайтла ещё нет — по
        сезонам трекеров. → (info, overrides)."""
        lib = search.library_dir(library.TV, tmdb_id, meta.tv_roots)
        grouped_disk = numbering.library_grouped(nb, search.disk_episodes(Path(lib)) if lib else ())
        videos = set(scan.videos)
        overrides = {}
        for v, (s, eps) in tracker.items():
            if v in videos:
                placed = [numbering.to_library(nb, s, e, grouped_disk) for e in eps]
                overrides[v] = (placed[0][0], [e for _, e in placed])
        seasons = {nb.to_tmdb(s, max(e, 1))[0] for s, eps in tracker.values() for e in eps}
        specials = {0} if any(scan.season_of(v) == 0 for v in scan.videos) else set()
        # По сезонам трекеров — и постеры их сезонов (Season 02…), а не одного сезона TMDb.
        art = sorted({s for s, _ in overrides.values()} | specials) if grouped_disk else None
        info = metadata.fetch(library.TV, tmdb_id, meta, seasons=sorted(seasons | specials),
                              art_seasons=art)
        if grouped_disk:
            # Описания серий — из TMDb, номера в .nfo — как в имени файла.
            for season, eps in overrides.values():
                for episode in eps:
                    ep = info.episodes.get(nb.to_tmdb(season, episode))
                    if ep is not None:
                        info.episodes[(season, episode)] = replace(ep, season=season,
                                                                   episode=episode)
        return info, overrides

    def _later(self, item: Item, torrent, client, meta, roots) -> None:
        """Спецвыпуски раздачи («SP - 01»), что ждали загрузки, скачались — разложить их
        вторым проходом: номер TMDb по длительности, как на «Медиатеке». Не сопоставились —
        ошибка с просьбой разложить на «Медиатеке» (раздача уже качается, не на паузе).
        Ждать нечего (разложили вручную, «не загружать») — больше не ждём."""
        folder = raw_folder(torrent)
        waiting = [f for f in torrent.files if folder is not None
                   for p in [torrent.local(f.rel)]
                   if qbit.within(p, folder) and library.is_video(p)
                   and library.release_special(p) is not None]
        if not waiting:
            item.later = False
            return
        if any(f.progress < 1 for f in waiting):
            return
        item.later = False
        self.log(f"Автоматика: «{item.name}» - спецвыпуски раздачи скачались ({len(waiting)}), "
                 f"подбираю номера по длине")
        self._arrange(item, item.tmdb_id, torrent, client, meta, roots, durations=True)

    def _special_window(self, item: Item, tmdb_id: int, meta, overrides: dict):
        """Окно дат для спецвыпусков раздачи (`packs.special_window`): от выхода её сезона
        (из поиска или по разложенным сериям) до следующего — иначе мини-спешлы третьего
        сезона спутались бы с такими же короткими первого."""
        seasons = set(item.seasons) | {s for s, _ in overrides.values() if s}
        if not seasons:
            return None
        try:
            dates = {int(s.get("season_number")): s.get("air_date") or ""
                     for s in tmdb.tv(tmdb_id, meta.tmdb_key).get("seasons") or []
                     if s.get("season_number") is not None}
        except net.NetError:
            return None
        return packs.special_window(dates, seasons)

    def _specials_taken(self, tmdb_id: int, meta, files) -> set[int]:
        """Номера спецвыпусков, что уже лежат в медиатеке тайтла не от этой раздачи:
        OVA без номера в TMDb ляжет после них, а не поверх (`packs.specials`)."""
        lib = search.library_dir(library.TV, tmdb_id, meta.tv_roots)
        if not lib:
            return set()
        scan = library.scan_folder(lib)
        return {n for v in scan.videos if not files.owns(v)
                for s, numbers in [scan.episodes_of(v)] if s == 0 for n in numbers}

    @staticmethod
    def _season_of(rel: str) -> int | None:
        """Сезон файла раздачи по его пути в ней: «S02E05» в имени, папка «Season 2» или
        пометка «[S02 …]» (папки выше раздачи — не в счёт: «/mnt/S1/…» — не сезон)."""
        parts = Path(rel).parts
        season = library.parse_episodes(Path(rel))[0]
        for name in reversed(parts[:-1]):
            if season is not None:
                break
            season = library.season_of_dir(name)
            if season is None:
                season = library.season_of_tag(name)
        return season

    def _skip_unwanted(self, item: Item, torrent, client, tracker=None, minis=(),
                       scan=None) -> set:
        """Файлам, которые не нужны, — «не загружать»: сезонам сборника, которые не
        выбраны в поиске, и мини-спецвыпускам (`packs.minis`), если их не просили.
        Остальные спецвыпуски не трогаем: их в поиске не выбрать, а качается по
        умолчанию всё, чего нет. Отдельные дорожки ненужных серий («RUS Sound/Серия
        05.mka») — тоже «не загружать». → их пути, чтобы не раскладывать то, чего не
        будет на диске."""
        if item.kind != library.TV:
            return set()
        tracker = tracker or {}
        skip, ids, mini = set(), [], 0
        for f in torrent.files:
            path = torrent.local(f.rel)
            if not library.is_video(path):
                continue
            if path in minis:
                mini += 1
            elif item.wanted:
                season = tracker[path][0] if path in tracker else self._season_of(f.rel)
                if not season or season in item.wanted:
                    continue
            else:
                continue
            skip.add(path)
            ids.append(f.index)
        videos = len(ids)
        # Чьи дорожки — уже разобрано сканом: по папкам, потому что в сборнике у каждого
        # сезона своя «01.mkv» со своей «RUS/01.mka». Чего он не связал — по имени: того
        # видео, чьё имя с точкой длиннее всех совпало с началом её имени.
        owners = {library.norm(p): v for v, sides in (scan.sidecars if scan else {}).items()
                  for p in sides}
        stems = sorted(((library.norm(p.stem) + ".", p) for f in torrent.files if skip
                        for p in [torrent.local(f.rel)] if library.is_video(p)),
                       key=lambda sp: -len(sp[0]))
        for f in torrent.files if skip else ():
            path = torrent.local(f.rel)
            if path.suffix.lower() not in library.TRACK_EXTS or library.is_video(path):
                continue
            name = library.norm(path.name)
            owner = owners.get(library.norm(path)) or next(
                (v for s, v in stems if name.startswith(s)), None)
            if owner in skip:
                skip.add(path)
                ids.append(f.index)
        if ids:
            client.set_file_priority(torrent.hash, ids, 0)
            why = [f"нужны сезоны {', '.join(map(str, item.wanted))}"] if videos > mini else []
            why += [f"мини-спецвыпусков: {mini}"] if mini else []
            why += [f"их дорожек: {len(ids) - videos}"] if len(ids) > videos else []
            self.log(f"Автоматика: «{item.name}» - не загружать файлов: {len(ids)} "
                     f"({'; '.join(why)})")
        return skip

    def _skip_owned(self, item: Item, plan, files, client, roots=()) -> int:
        """Серии, что уже есть в медиатеке, — «не загружать» и не переименовывать.

        Сверка по номеру серии (S01E05), а не по размеру или названию: в медиатеке
        может лежать другая раздача. Поверх файла медиатеки раздача не пишет никогда.
        Свои файлы раздачи (раскладка заново) — не в счёт. Серия, которую качает другая
        раздача, — тоже «есть», даже если её файла на диске ещё нет: вдвоём они писали бы в
        один файл. → сколько серий."""
        present = set()
        others = qbit.torrents_in(plan.root, qbit.load_settings(), roots) if roots else None
        for t in others.torrents if others is not None else ():
            for f in t.files if t.hash != item.hash else ():
                season, numbers = library.parse_episodes(Path(f.rel))
                if f.priority and season is not None and library.is_video(Path(f.rel)):
                    present.update((season, n) for n in numbers)
        if plan.root.is_dir():
            lib = library.scan_folder(plan.root)
            for v in lib.videos:
                if files.owns(v):
                    continue
                season, numbers = lib.episodes_of(v)
                if season is not None:
                    present.update((season, n) for n in numbers)
        ids, owned, video = [], 0, None
        for row in plan.rows:
            if row.what == "video":
                video = None
                if row.action != library.A_RENAME or row.dst is None or not files.owns(row.src):
                    continue
                season, numbers = library.parse_episodes(row.dst)
                if season is None or not numbers or not all((season, n) in present for n in numbers):
                    continue
                video = row
                owned += 1
            elif row.what != "sidecar" or video is None or not files.owns(row.src):
                if row.what != "sidecar":
                    video = None
                continue
            row.action, row.status, row.note = library.A_SKIP, S_OWNED, "не загружать"
            index = files.index_of(row.src)
            if index is not None:
                ids.append(index)
        if ids:
            client.set_file_priority(item.hash, ids, 0)
        return owned

    def _retire_old_movie(self, item: Item, plan, files, meta, roots) -> None:
        """Новая версия фильма (4K вместо Full HD): прежний видеофайл — в Extras фильма.
        Kodi его фильмом не покажет, удалите сами, когда убедитесь в новой: программа
        файлы не удаляет. Если его ещё раздаёт старая раздача — переносит qBittorrent,
        чтобы она не сломалась.

        Внешние субтитры: есть свои в новой раздаче — они и встают под имя фильма (по
        времени совпадают с новым видео), прежние едут в Extras вместе со старым видео;
        своих нет — прежние остаются, фильм тот же. .edl остаётся всегда: если чуть
        разойдётся, его проще подогнать, чем делать заново."""
        row = next((r for r in plan.rows if r.what == "video" and r.action == library.A_RENAME
                    and r.dst is not None and files.owns(r.src)), None)
        if row is None or not row.dst.exists() or files.owns(row.dst):
            return
        new_subs = any(r.what == "sidecar" and r.action == library.A_RENAME and files.owns(r.src)
                       and r.src.suffix.lower() in library.SUB_EXTS for r in plan.rows)
        old = [row.dst] + [p for p in library.find_sidecars(row.dst)
                           if new_subs and p.suffix.lower() in library.SUB_EXTS]
        extras = plan.root / meta.extras_folder
        owners = qbit.torrents_in(plan.root, qbit.load_settings(), roots)
        moved = []
        for path in old:
            target, n = extras / path.name, 2
            while target.exists():
                target, n = extras / f"{path.stem} ({n}){path.suffix}", n + 1
            if owners is not None and owners.owns(path):
                owners.rename(path, target)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                path.rename(target)
            moved.append(target.name)
        if owners is not None:
            owners.wait()
        # movie.nfo остаётся прежним (описание то же), а исходное имя — уже нового файла.
        if (plan.root / "movie.nfo").is_file():
            nfo.set_original_filename(plan.root / "movie.nfo", row.src.name)
        self.log(f"Автоматика: «{item.name}» - новая версия фильма, прежнее отложено в "
                 f"{meta.extras_folder}: {', '.join(moved)}")

    def _fail(self, item: Item, error: str) -> None:
        item.status, item.error = ERROR, error
        self.log(f"⚠ Автоматика: «{item.name}» - {error}")

    # ------------------------------------------------------------ наружу --

    def _kodi(self, root: str, roots) -> None:
        """Скан папки тайтла в Kodi — в очередь и сразу, если Kodi свободен (`kodisync`)."""
        if not root:
            return
        self.kodi.request(root)
        self.kodi.flush(roots)

    def library_tick(self, now: float | None = None) -> None:
        """Очередь Kodi и сверка медиатеки — каждый круг, и при выключенной автоматике."""
        meta = metaconf.load_settings()
        roots = meta.tv_roots + meta.movies_roots
        self.kodi.check(meta.tv_roots, meta.movies_roots, meta.extras_folder,
                        self._torrent_owned(roots), now)
        self.kodi.flush(roots, now)

    @staticmethod
    def _torrent_owned(roots):
        """→ owned(папка) для `kodisync`: лежит ли там раздача qBittorrent — её папку не
        убирать, даже если видео там ещё нет. qBittorrent спрашивается при первом вопросе;
        не ответил — «да» (не трогать)."""
        cache: list = []

        def places():
            qs = qbit.load_settings()
            if not qs.configured():
                return []
            try:
                client = qbit.connect(qs)
                pmap = qbit.resolve_map(client, qs, roots)
                return [p for i in client.torrents()
                        for p in [pmap.to_local(str(i.get("content_path") or ""))] if p]
            except qbit.QbitError:
                return None

        def owned(folder: Path) -> bool:
            if not cache:
                cache.append(places())
            if cache[0] is None:
                return True
            folder = Path(folder)
            return any(p == folder or folder in p.parents or p in folder.parents
                       for p in cache[0])

        return owned
