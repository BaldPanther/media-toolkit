"""Слежение: раз в день — что вышло и появилось ли на трекерах.

У каждого сериала в списке свой режим:

- «весь сезон» (по умолчанию) — ждём, пока сезон выйдет целиком (по TMDb) и на
  трекерах появится раздача со всеми сериями; тогда — оповещение с лучшими
  вариантами и кнопками «Скачать». Сезоны, которые уже есть в медиатеке, не
  предлагаются;
- «каждая серия» — для сериалов, которые смотрят по мере выхода: в раздаче
  появилась серия, которой в медиатеке ещё нет;
- «новые сезоны» — как «весь сезон», но только для сезонов новее тех, что были
  на момент добавления; заодно сообщает об анонсе нового сезона.

Фильм ждёт раздачу не хуже 1080p (пока он в кино, на трекерах экранки).

Условия у каждого тайтла: качество («только 4K» — фильм в Full HD уже есть, жду
4K) и озвучка. Или своя раздача (`pin`): слежение смотрит только её страницу на
трекере и сообщает, когда в ней прибавились серии, — остальные не предлагает. Серии
сезона в медиатеке уже все (часть — из другой раздачи) — сообщает о новой версии
своей раздачи, что качается в qBittorrent.

Об одном и том же событии бот пишет один раз (`notified`). Качает программа
только по кнопке — сама ничего не добавляет.

Отдельно — раздачи, у которых сейчас нет сидов (`Wait`): раз в час программа спрашивает о
них трекеры и пишет, когда раздающий появился. И закачка, что встала (`idle_found`): бот
предлагает найти другую раздачу того же тайтла.
"""
from __future__ import annotations

import threading
import time
import uuid
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

import autopilot
import library
import metaconf
import net
import paths
import qbit
import search
import telegram

_NAME = "watchlist.json"
CHECK_EVERY = 24 * 3600        # как часто проверять каждый тайтл
TICK = 3600                    # как часто поток смотрит, кого пора проверить
OFFER = 3                      # сколько вариантов предлагать
_WAITS_NAME = "seed_waits.json"
WAIT_EVERY = 3600              # раздачи без сидов: как часто спрашивать трекеры
WAIT_SURE = 900                # сид увиден — через столько посмотреть ещё раз: он мог и мелькнуть

SEASON, EPISODE, NEW_SEASONS, MOVIE = "season", "episode", "new_seasons", "movie"
MODE_LABELS = {SEASON: "весь сезон", EPISODE: "каждая серия", NEW_SEASONS: "новые сезоны",
               MOVIE: "появится раздача"}
# Условие на качество: 0 — лучшее, что есть (4K → 1080p → 720p).
QUALITY_LABELS = {0: "лучшее, что есть", 1080: "не хуже 1080p", 2160: "только 4K"}
# «Заметно крупнее моей»: во столько раз больше (у сериала — на серию). 7,0 и 7,3 ГБ —
# одна и та же раздача с разных трекеров, а 15 вместо 7 — уже другое качество.
BIGGER = 1.5


@dataclass
class Watch:
    id: str
    kind: str
    tmdb_id: int
    title: str                          # «Тёмная материя (2024)»
    mode: str = SEASON
    poster: str = ""
    since_season: int = 0               # «новые сезоны»: новее этого
    seasons_known: int = 0              # сколько сезонов было в TMDb в прошлый раз
    last_check: float = 0.0
    status: str = ""                    # что сейчас: «ждёт сезон 2: вышло 6 из 10»
    error: str = ""
    offer: list = field(default_factory=list)       # [{hash, title, magnet, why, seasons}]
    offer_season: int = 0
    notified: list = field(default_factory=list)    # ключи событий, о которых уже писали
    quality: int = 0                    # условие: QUALITY_LABELS
    voice: str = ""                     # условие: только раздачи с этой озвучкой
    bigger: bool = False                # условие: заметно крупнее того, что в медиатеке
    pin: list = field(default_factory=list)         # своя раздача: ключи страниц (search.page_key)
    pin_title: str = ""
    voices: list = field(default_factory=list)      # озвучки в раздачах тайтла — для выбора


@dataclass
class Wait:
    """Раздача без сидов, которую ждут: всё, что нужно, чтобы скачать её без поиска."""
    hash: str
    name: str                           # название раздачи
    title: str                          # «Тёмная материя (2024)»
    kind: str
    tmdb_id: int
    magnet: str
    trackers: list = field(default_factory=list)    # [[трекер, страница], …]
    pages: list = field(default_factory=list)       # `search.pages_of`
    seasons: list = field(default_factory=list)
    wanted: list = field(default_factory=list)      # сезоны, нужные из сборника
    alts: list = field(default_factory=list)        # живые двойники: [{hash, magnet}]
    shift: list = field(default_factory=lambda: [0, 0])
    size: int = 0
    added: float = 0.0
    last_check: float = 0.0
    seen_at: float = 0.0                # когда впервые увидели сидов
    seeds: int = 0                      # сколько их было при последней проверке
    told: bool = False                  # в Telegram уже написали


def _per_episode(rel: search.Release, title) -> int:
    """Размер раздачи на серию (у фильма — весь); серий не узнать — 0."""
    n = search.episode_count(rel, title)
    return rel.size // n if n else 0


class Watcher:
    def __init__(self, log=None, bot: telegram.Service | None = None, autopilot=None,
                 on_change=None):
        self.log = log or (lambda text: None)
        self.bot = bot
        self.autopilot = autopilot
        self.on_change = on_change or (lambda: None)
        self.only_in_qbit = False       # последний _offer: все подходящие уже в qBittorrent
        self.items: dict[str, Watch] = {}
        self.waits: dict[str, Wait] = {}
        # Варианты вместо вставшей закачки, что предложил бот: хеш вставшей → её раздача и
        # предложения. Только в памяти — после перезапуска их ищут заново.
        self.others: dict[str, dict] = {}
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._saving = threading.Lock()
        self._recheck: set[str] = set()     # условия сменили — проверить заново, даже если проверка идёт
        self.load()
        if bot is not None:
            bot.on("wl", self._on_button)
            bot.on("sw", self._on_wait_button)
            bot.on("fo", self._on_find_other)
            bot.on("ot", self._on_other_button)

    # ------------------------------------------------------------ список --
    def load(self) -> None:
        d = paths.read_json(paths.settings_path(_NAME))
        for raw in d.get("items", []) if isinstance(d, dict) else []:
            try:
                w = Watch(**{k: v for k, v in raw.items() if k in Watch.__dataclass_fields__})
            except TypeError:
                continue
            # Раздача AniLiberty закреплялась по адресу с хешем — он менялся с каждой серией.
            w.pin = sorted({search.page_key(search.stable_page(p, w.pin_title)) for p in w.pin})
            self.items[w.id] = w

        d = paths.read_json(paths.settings_path(_WAITS_NAME))
        for raw in d.get("items", []) if isinstance(d, dict) else []:
            try:
                x = Wait(**{k: v for k, v in raw.items() if k in Wait.__dataclass_fields__})
            except TypeError:
                continue
            self.waits[x.hash] = x

    def save_waits(self) -> None:
        with self._saving:
            with self._lock:
                data = {"items": [asdict(x) for x in self.waits.values()]}
            try:
                paths.write_json(paths.settings_path(_WAITS_NAME), data)
            except OSError as e:
                self.log(f"⚠ Слежение: не сохранился список раздач без сидов: {e}")

    def save(self) -> None:
        with self._saving:              # снимок и запись — вместе: старый не ляжет поверх нового
            with self._lock:
                data = {"items": [asdict(w) for w in self.items.values()]}
            try:
                paths.write_json(paths.settings_path(_NAME), data)
            except OSError as e:
                self.log(f"⚠ Слежение: не сохранился список: {e}")

    def _again(self, w: Watch) -> None:
        """Проверить тайтл заново. Его проверка может идти прямо сейчас, ещё с прежними
        условиями: её конец не должен отложить новую на сутки (`tick`)."""
        w.last_check = 0.0
        self._recheck.add(w.id)

    def find(self, kind: str, tmdb_id: int) -> Watch | None:
        return next((w for w in self.items.values()
                     if w.kind == kind and w.tmdb_id == tmdb_id), None)

    def add(self, kind: str, tmdb_id: int, title: str, poster: str = "",
            have_seasons: int = 0) -> Watch:
        with self._lock:
            w = self.find(kind, tmdb_id)
            if w is None:
                mode = SEASON if kind == library.TV else MOVIE
                w = Watch(uuid.uuid4().hex[:8], kind, tmdb_id, title, mode, poster,
                          since_season=have_seasons)
                self.items[w.id] = w
        self.save()
        self._wake.set()
        return w

    def remove(self, watch_id: str) -> None:
        with self._lock:
            self.items.pop(watch_id, None)
        self.save()

    def set_mode(self, watch_id: str, mode: str) -> None:
        with self._lock:
            w = self.items.get(watch_id)
            if w is not None and mode in MODE_LABELS and (mode == MOVIE) == (w.kind == library.MOVIE):
                w.mode = mode
                self._again(w)
        self.save()
        self._wake.set()

    def set_filter(self, watch_id: str, quality: int | None = None, voice: str | None = None,
                   bigger: bool | None = None) -> None:
        """Условия: качество (QUALITY_LABELS), озвучка («» — любая), крупнее медиатеки."""
        with self._lock:
            w = self.items.get(watch_id)
            if w is None:
                return
            if quality in QUALITY_LABELS:
                w.quality = quality
            if voice is not None:
                w.voice = voice.strip()
            if bigger is not None:
                w.bigger = bigger
            self._again(w)
        self.save()
        self._wake.set()

    def pin_release(self, kind: str, tmdb_id: int, title: str, poster: str, have_seasons: int,
                    pages, release_title: str) -> Watch:
        """Следить за своей раздачей: сериал — в слежение (если ещё нет) в режиме «каждая
        серия», и предлагается только эта раздача, когда в ней прибавятся серии."""
        w = self.add(kind, tmdb_id, title, poster, have_seasons)
        with self._lock:
            w.pin = sorted({search.page_key(p) for p in pages if p})
            w.pin_title = release_title
            if kind == library.TV:
                w.mode = EPISODE
            self._again(w)
        self.save()
        self._wake.set()
        return w

    def unpin(self, watch_id: str) -> None:
        with self._lock:
            w = self.items.get(watch_id)
            if w is not None:
                w.pin, w.pin_title = [], ""
                self._again(w)
        self.save()
        self._wake.set()

    def check_now(self, watch_id: str = "") -> None:
        with self._lock:
            for w in self.items.values():
                if not watch_id or w.id == watch_id:
                    self._again(w)
        self._wake.set()

    # ------------------------------------------------------------ поток --
    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="watchlist", daemon=True)
            self._thread.start()

    def _run(self) -> None:
        while True:
            for work in (self.tick, self.check_waits):
                try:
                    work()
                except Exception as e:  # noqa: BLE001 — фоновый поток не должен умирать
                    self.log(f"⚠ Слежение: {e}")
            with self._lock:
                sure = any(x.seen_at and not x.told for x in self.waits.values())
            self._wake.wait(WAIT_SURE if sure else TICK)
            self._wake.clear()

    def tick(self, now: float | None = None) -> None:
        now = now or time.time()
        meta = metaconf.load_settings()
        if not meta.has_tmdb():
            return
        with self._lock:
            due = [w for w in self.items.values() if now - w.last_check >= CHECK_EVERY]
        for w in due:
            with self._lock:
                self._recheck.discard(w.id)
            try:
                self.check(w, meta)
                w.error = ""
            except Exception as e:  # noqa: BLE001 — сеть, TMDb, трекеры: в отчёт и дальше
                w.error = str(e)
                self.log(f"⚠ Слежение, {w.title}: {e}")
            with self._lock:
                w.last_check = 0.0 if w.id in self._recheck else now
        if due:
            self.save()
            self.on_change()

    # ------------------------------------------------------------ проверка --
    def check(self, w: Watch, meta) -> None:
        title = search.title_info(w.kind, w.tmdb_id, meta.tmdb_key)
        w.title = library.title_with_year(title.title, title.year)
        roots = meta.tv_roots if w.kind == library.TV else meta.movies_roots
        folder, have = search.in_library(title, roots)
        # «Заметно крупнее моей»: порог — размер того, что лежит (у сериала — на серию).
        # Кодек тоже читается: HEVC той же сути мельче, порог — в пересчёте на AVC.
        owned = search.library_version(w.kind, folder, meta.extras_folder) if w.bigger else None
        min_size = int(search.avc_equivalent(owned.per_episode, owned.codec) * BIGGER) if owned else 0
        if w.kind == library.MOVIE:
            self._check_movie(w, title, bool(folder), min_size)
            return
        if w.mode == NEW_SEASONS and w.seasons_known and len(title.seasons) > w.seasons_known:
            new = title.seasons[-1]
            self._event(w, f"announce:{new.number}",
                        f"📣 <b>{telegram.esc(w.title)}</b>: анонсирован сезон {new.number}")
        w.seasons_known = len(title.seasons)
        if w.mode == EPISODE:
            self._check_episode(w, title, have, min_size)
        else:
            self._check_season(w, title, have, min_size)

    def _target_season(self, w: Watch, title, have) -> int:
        """Первый сезон, которого нет в медиатеке целиком (для «новых» — новее известных)."""
        for s in title.seasons:
            if w.mode == NEW_SEASONS and s.number <= w.since_season:
                continue
            if s.episodes and not search.has_season(have, s.number, s.episodes):
                return s.number
        return 0

    def _check_season(self, w: Watch, title, have, min_size: int = 0) -> None:
        number = self._target_season(w, title, have)
        if not number:
            w.status, w.offer = "все сезоны уже в медиатеке - жду новых", []
            return
        s = title.season(number)
        if not title.season_complete(number):
            aired = title.aired(number)
            when = (f", следующая серия {title.next_air[2]}"
                    if title.next_air[0] == number and title.next_air[2] else "")
            w.status = (f"жду сезон {number}: вышло {aired} из {s.episodes}{when}" if aired
                        else f"жду сезон {number}: ещё не начался")
            w.offer = []
            return
        found = self._offer(w, title, [number], full=True, min_size=min_size)
        if not found:
            w.status = f"сезон {number} вышел целиком - полной раздачи пока нет{self._wanted(w)}"
            return
        w.status = f"сезон {number}: есть полные раздачи - можно качать"
        # Число серий — в ключе: сезон аниме выходит частями («ТВ-3, часть 2» через
        # полгода), и о дополненном сезоне надо сказать заново.
        key, voice = self._voice_event(w)
        self._event(w, f"season:{number}:{s.episodes}{key}",
                    f"🎬 <b>{telegram.esc(w.title)}</b>: сезон {number} вышел целиком, "
                    f"раздачи со всеми сериями есть{voice}", self._buttons(w))

    def _check_episode(self, w: Watch, title, have, min_size: int = 0) -> None:
        number, episode = title.last_aired
        if not number:
            w.status, w.offer = "ещё не начался", []
            return
        mine = search.have_numbers(have, number)
        if not set(range(1, title.aired(number) + 1)) - mine:
            if w.pin:
                self._pinned_update(w, title, number, min_size)
            else:
                w.status, w.offer = f"сезон {number}: все вышедшие серии ({episode}) уже есть", []
            return
        found = self._offer(w, title, [number], full=False, mine=mine,
                            min_size=min_size)
        where = "в вашей раздаче" if w.pin else "в раздаче"
        if not found:
            w.status = (f"сезон {number}: раздача уже в qBittorrent - сообщу, когда на трекере "
                        f"будет её новая версия" if self.only_in_qbit else
                        f"вышла серия {episode} сезона {number} - {where} её пока нет"
                        f"{self._wanted(w)}")
            return
        top = w.offer[0]
        # Пробел в середине (E01 и E03 есть, E02 нет): раздача не длиннее вашего сезона.
        got = (f"уже {top['episodes']} сер." if top["episodes"] > have.get(number, 0)
               else "есть серии, которых у вас нет")
        w.status = f"сезон {number}: {where} {got}, у вас {have.get(number, 0)}"
        key, voice = self._voice_event(w)
        self._event(w, f"episode:{number}:{top['episodes']}{key}",
                    f"🆕 <b>{telegram.esc(w.title)}</b>: сезон {number}, {where} {got} "
                    f"(у вас {have.get(number, 0)}){voice}", self._buttons(w))

    def _pinned_update(self, w: Watch, title, number: int, min_size: int = 0) -> None:
        """Своя раздача, а серии сезона в медиатеке уже все: новая озвучка вышла не
        вся, остальные серии взяты из другой раздачи. Ждём новую версию своей раздачи
        (с той же страницы, что качается в qBittorrent) — сообщить и предложить
        «Обновить». Её серии, которые уже лежат в медиатеке, автоматика не тронет:
        заменить их — удалить из медиатеки и «Обновить»."""
        episode = title.last_aired[1]
        self._offer(w, title, [number], full=False, min_size=min_size)
        waiting = self.only_in_qbit
        w.offer = [o for o in w.offer if self.is_update(o)]
        if not w.offer:
            w.status = (f"сезон {number}: все вышедшие серии ({episode}) уже есть"
                        + (" - сообщу, когда в вашей раздаче прибавятся серии" if waiting else ""))
            return
        top = w.offer[0]
        w.status = f"сезон {number}: новая версия вашей раздачи - {top['episodes']} сер."
        self._event(w, f"episode:{number}:{top['episodes']}",
                    f"🆕 <b>{telegram.esc(w.title)}</b>: сезон {number}, новая версия вашей "
                    f"раздачи - {top['episodes']} сер.", self._buttons(w))

    def _check_movie(self, w: Watch, title, owned: bool, min_size: int = 0) -> None:
        if owned and not (w.quality or w.voice or w.pin or w.bigger):
            # Уже скачан, и ждать нечего: о любой раздаче сообщать незачем.
            w.status, w.offer = ("уже в медиатеке - выберите, чего ждать: качество или "
                                 "озвучку"), []
            return
        if not self._offer(w, title, [], full=False, min_quality=1080, min_size=min_size):
            wanted = self._wanted(w, bare=True)
            w.status = f"жду: {wanted} - пока нет" if wanted else "раздач в хорошем качестве пока нет"
            return
        w.status = "есть раздачи - можно качать" + self._wanted(w)
        key, voice = self._voice_event(w)
        # «Любая русская» — два сообщения: русская озвучка появилась, потом дубляж; иначе —
        # о каждой новой лучшей раздаче.
        event = (f"movie:{'dub' if key else 'rus'}" if w.voice == search.RUS_VOICE
                 else f"movie:{w.offer[0]['hash']}")
        self._event(w, event,
                    f"🎬 <b>{telegram.esc(w.title)}</b>: появились раздачи"
                    f"{voice or telegram.esc(self._wanted(w))}", self._buttons(w))

    def _voice_event(self, w: Watch) -> tuple[str, str]:
        """«Любая русская»: (хвост ключа события, хвост сообщения). Сначала сообщаем о
        любой русской озвучке, а когда выйдет дубляж — ещё раз: ключ у него свой."""
        if w.voice != search.RUS_VOICE or not w.offer:
            return "", ""
        if w.offer[0].get("dub"):
            return ":dub", " - с дубляжом"
        return "", " - с русской озвучкой (дубляжа пока нет)"

    def _wanted(self, w: Watch, bare: bool = False) -> str:
        """Условия словами: «4K · Дубляж», «ваша раздача». bare=False — « (…)» для хвоста."""
        parts = (["ваша раздача"] if w.pin else
                 [p for p in ({1080: "от 1080p", 2160: "4K"}.get(w.quality, ""), w.voice,
                              "крупнее вашей" if w.bigger else "") if p])
        text = " · ".join(parts)
        return text if bare or not text else f" ({text})"

    def _offer(self, w: Watch, title, seasons, full: bool, mine: set[int] | None = None,
               min_quality: int = 0, min_size: int = 0) -> bool:
        """Лучшие раздачи для сезонов → `w.offer`. → нашлось ли что-нибудь.
        Кнопка качества поиска сюда не относится: лучшее из 4K → 1080p → 720p.
        Только раздачи с русскими дорожками: иначе о сезоне сообщили бы по английской
        раздаче, а о русской (событие то же) — уже нет. Раздача без сезона в названии
        у сериала из нескольких сезонов — неизвестно какого, не предлагается.
        `mine` — серии сезона из медиатеки: в раздаче есть и другие; `min_size` — не
        меньше этого на серию (у фильма — весь файл), в пересчёте на AVC.

        Условия тайтла: качество и озвучка. Своя раздача (`pin`) — только она, без
        прочих условий: её выбрали руками, даже если сейчас у неё нет сидов."""
        prefs = search.load_prefs()
        # Устаревший magnet (search.group) не предлагаем: скачалась бы прежняя версия;
        # мёртвую ссылку (search.check_alive) — тоже: не скачалось бы ничего.
        found = search.find(title, log=self.log, seasons=seasons)
        fit = [r for r in found
               if search.fits(r, title, seasons) and not r.stale and not r.lost
               and (title.kind != library.TV or r.seasons or len(title.seasons) == 1)
               and (not full or search.complete(r, title, seasons))
               and (mine is None or (r.episodes and set(
                   range(r.episodes[0], r.episodes[1] + 1)) - mine))]
        w.voices = sorted({v for r in fit if search.russian(r) for v in r.voices})
        if w.pin:
            fit = [r for r in fit if {search.page_key(p) for p in search.pages_of(r)} & set(w.pin)]
        else:
            # 10-битный H.264 (по названию) приставки не тянут — его не предлагаем.
            fit = [r for r in fit
                   if r.seeds >= 1 and search.picture_ok(r, prefs) and search.russian(r)
                   and not r.hi10 and r.quality >= max(min_quality, w.quality)
                   and (not w.voice or search.has_voice(r, w.voice))
                   and (not min_size
                        or search.avc_equivalent(_per_episode(r, title), r.codec) >= min_size)]
        # Раздача уже в qBittorrent — качать её снова незачем. Если название при этом
        # обещает новые серии, у источника ещё прежний magnet (бывает у kinozal на
        # jac.red): «Обновить» скачало бы то же самое. Ждём настоящую новую версию.
        present = self.autopilot.present() if self.autopilot is not None else set()
        self.only_in_qbit = bool(fit) and all(search.hashes(r) & present for r in fit)
        fit = [r for r in fit if not search.hashes(r) & present]
        if w.voice == search.RUS_VOICE:
            # «Любая русская»: годится любая озвучка, но дубляж — первым.
            prefs = replace(prefs, voices=[search.DUB] + prefs.voices)
        ranked = search.rank(fit, title, prefs, seasons)
        w.offer = [{"hash": r.hash, "title": r.title, "magnet": r.magnet, "why": r.why,
                    "seasons": r.seasons, "episodes": r.episodes[1] if r.episodes else 0,
                    "page": r.trackers[0][1] if r.trackers else "", "size": r.size,
                    "pages": search.pages_of(r), "dub": search.has_voice(r, search.DUB),
                    # Те же файлы под другими хешами — их пустят наперегонки с главной.
                    "alts": search.alternatives(r), "shift": [r.shift, r.shift_upto]}
                   for r in ranked[:OFFER]]
        w.offer_season = seasons[0] if seasons else 0
        return bool(w.offer)

    def is_update(self, offer: dict) -> bool:
        """Предложена новая версия раздачи, что уже качается: «Обновить», а не «Скачать»."""
        return (self.autopilot is not None
                and self.autopilot.replaced_by(offer.get("pages") or [], offer["hash"]) is not None)

    def _buttons(self, w: Watch) -> list:
        rows = [[(("Обновить: " if self.is_update(o) else "⭐ " if i == 0 else f"{i + 1}. ")
                  + o["why"], f"wl:{w.id}:{o['hash'][:12]}")]
                for i, o in enumerate(w.offer)]
        if w.offer and w.offer[0].get("page"):
            rows.append([("Страница лучшей раздачи", w.offer[0]["page"])])
        return rows

    def _event(self, w: Watch, key: str, text: str, buttons=None) -> None:
        """Сообщить о событии один раз. Не дошло (бот не настроен или чат не
        привязан) — не помечаем: скажем при следующей проверке."""
        if key in w.notified or self.bot is None:
            return
        if self.bot.notify(text, buttons):
            w.notified.append(key)
            self.log(f"Слежение: {w.title} - сообщено в Telegram ({key})")

    # ------------------------------------------------------------ качать --
    def download(self, watch_id: str, hash_prefix: str) -> tuple[bool, str]:
        """Скачать предложенную раздачу: в qBittorrent, дальше её ведёт автоматика.
        → (добавлена ли, что сказать)."""
        with self._lock:
            w = self.items.get(watch_id)
            offer = next((o for o in (w.offer if w else []) if o["hash"].startswith(hash_prefix)), None)
        if w is None or offer is None:
            return False, "Предложение устарело - проверьте заново."
        wanted = ([w.offer_season] if w.offer_season and offer["seasons"]
                  and set(offer["seasons"]) - {w.offer_season} else [])
        pages = offer.get("pages") or [offer.get("page", "")]
        return self._add(w.kind, w.tmdb_id, offer["title"], offer["hash"], offer["magnet"],
                         int(offer.get("size") or 0), wanted, pages, offer["seasons"],
                         offer.get("alts"), offer.get("shift"), w.title)

    def _on_button(self, args: str) -> str:
        watch_id, _, prefix = args.partition(":")
        return self.download(watch_id, prefix)[1]

    # ------------------------------------------------------ ждать сидов --
    def wait_for(self, x: Wait) -> None:
        with self._lock:
            x.added = time.time()
            self.waits[x.hash] = x
        self.save_waits()
        self._wake.set()

    def stop_waiting(self, h: str) -> None:
        with self._lock:
            self.waits.pop(h, None)
        self.save_waits()

    def check_waits(self, now: float | None = None) -> None:
        """Раздачи без сидов: не появился ли раздающий. Спрашиваются сами трекеры, без
        поиска. Сид увиден — через `WAIT_SURE` ещё раз, и если он на месте — сообщение."""
        now = now or time.time()
        # Скачали мимо этого списка (руками, другой кнопкой) — ждать больше незачем.
        for h in set(self.waits) & (self.autopilot.present() if self.autopilot is not None else set()):
            self.stop_waiting(h)
        with self._lock:
            due = [x for x in self.waits.values()
                   if now - x.last_check >= (WAIT_SURE if x.seen_at and not x.told else WAIT_EVERY)]
        if not due:
            return
        rels = [search.Release(hash=h, title=x.name, magnet=magnet, trackers=[list(t) for t in x.trackers])
                for x in due for h, magnet in [(x.hash, x.magnet)]
                + [(a["hash"], a["magnet"]) for a in x.alts]]
        search.check_alive(rels)
        live = {r.hash: seeds_now(r) for r in rels}
        for x in due:
            with self._lock:
                if self.waits.get(x.hash) is not x:
                    continue            # пока спрашивали, её убрали из списка или скачали
            x.last_check = now
            x.seeds = max(live.get(h, 0) for h in [x.hash] + [a["hash"] for a in x.alts])
            if not x.seeds:
                x.seen_at = 0.0 if not x.told else x.seen_at
                continue
            if not x.seen_at:
                x.seen_at = now
                continue
            if x.told or self.bot is None:
                continue
            page = next((p for _, p in x.trackers if p), "")
            if self.bot.notify(f"🌱 <b>{telegram.esc(x.title)}</b>: у раздачи появились раздающие\n\n"
                               f"{telegram.esc(x.name)}",
                               [[("Скачать", f"sw:{x.hash[:20]}")]] + ([[("Страница раздачи", page)]]
                                                                       if page else [])):
                x.told = True
                self.log(f"Слежение: {x.title} - появились сиды, сообщено в Telegram: {x.name}")
        self.save_waits()
        self.on_change()

    def download_waited(self, prefix: str) -> tuple[bool, str]:
        with self._lock:
            x = next((x for x in self.waits.values() if x.hash.startswith(prefix)), None) if prefix else None
        if x is None:
            return False, "Этой раздачи в списке уже нет."
        ok, said = self._add(x.kind, x.tmdb_id, x.name, x.hash, x.magnet, x.size, x.wanted, x.pages,
                             x.seasons, x.alts, x.shift, x.title)
        if ok:
            self.stop_waiting(x.hash)
        return ok, said

    def _on_wait_button(self, args: str) -> str:
        return self.download_waited(args)[1]

    # --------------------------------------------------- закачка встала --
    def idle_found(self, item) -> None:
        """Закачка стоит без сидов (`autopilot.Item`) — сообщить с кнопкой «Найти другую»."""
        if self.bot is not None:
            self.bot.notify(f"⏳ {telegram.esc(autopilot.IDLE_TEXT.format(name=item.name))}.",
                            [[("Найти другую", f"fo:{item.hash[:20]}")]] if item.tmdb_id else None)

    def _on_find_other(self, args: str) -> str:
        """Поиск идёт секунды, а ответ на кнопку Telegram ждёт недолго — варианты придут
        отдельным сообщением."""
        item = self._idle_item(args)
        if item is None:
            return "Этой раздачи уже нет в qBittorrent."
        threading.Thread(target=self._find_other, args=(item,), name="find-other", daemon=True).start()
        return "Ищу - пришлю варианты."

    def _idle_item(self, prefix: str):
        with self.autopilot._lock:
            return next((i for i in self.autopilot.items.values()
                         if prefix and i.hash.startswith(prefix)), None)

    def _find_other(self, item) -> None:
        try:
            offers = self.find_other(item)
        except (net.NetError, OSError, ValueError) as e:
            self.log(f"⚠ Слежение: другая раздача вместо «{item.name}»: {e}")
            self.bot.notify(f"Не получилось поискать: {telegram.esc(str(e))}")
            return
        name = telegram.esc(item.title or item.name)
        if not offers:
            self.bot.notify(f"<b>{name}</b>: других живых раздач с русской озвучкой сейчас нет.")
            return
        self.others[item.hash] = {"item": item, "offers": offers}
        left = [Path(p).name for p in item.partial]
        rows = [[(("⭐ " if n == 0 else f"{n + 1}. ") + f"{r.why} · сидов {r.seeds}",
                  f"ot:{item.hash[:20]}:{r.hash[:12]}")] for n, r in enumerate(offers)]
        self.bot.notify(f"<b>{name}</b>: другие раздачи.\n\nСначала уберите из qBittorrent ту, что "
                        f"встала, а файлы оставьте." + (
                            f" Недокачанное удалите из папки - иначе эти серии считаются уже "
                            f"имеющимися:\n{telegram.esc(chr(10).join(left))}" if left else ""), rows)

    def find_other(self, item) -> list[search.Release]:
        """Лучшие живые раздачи того же тайтла и сезонов, кроме самой `item` и тех, что уже
        в qBittorrent."""
        meta = metaconf.load_settings()
        title = search.title_info(item.kind, item.tmdb_id, meta.tmdb_key)
        seasons = item.wanted or item.seasons
        present = self.autopilot.present() | {item.hash}
        prefs = search.load_prefs()
        roots = meta.tv_roots if item.kind == library.TV else meta.movies_roots
        have = self._have_without(title, roots, item)
        fit = [r for r in search.find(title, log=self.log, seasons=seasons)
               if search.fits(r, title, seasons) and search.russian(r) and r.seeds >= 1
               and not r.dead and not r.stale and not r.hi10 and search.picture_ok(r, prefs)
               and not search.hashes(r) & present
               # Все её серии уже есть — ничего не докачала бы.
               and not (r.episodes and have and not search.new_episodes(r, title, have, seasons))]
        return search.rank(fit, title, prefs, seasons, have)[:OFFER]

    @staticmethod
    def _have_without(title, roots, item) -> dict:
        """Что из сериала уже в медиатеке, кроме недокачанного вставшей раздачей."""
        folder, have = search.in_library(title, roots)
        if title.kind != library.TV or not folder:
            return {}
        partial = {library.norm(p) for p in item.partial}
        found = search.library_episodes(Path(folder), title.numbering, skip=partial)
        return search.Have(found, {s.number: s.episodes for s in title.seasons}) if partial else have

    def _on_other_button(self, args: str) -> str:
        old, _, prefix = args.partition(":")
        found = next((v for h, v in self.others.items() if old and h.startswith(old)), None)
        r = next((r for r in found["offers"] if r.hash.startswith(prefix)), None) if found else None
        if r is None:
            return "Предложение устарело - нажмите «Найти другую» ещё раз."
        item = found["item"]
        if item.hash in self._in_qbit():
            return "Сначала уберите вставшую раздачу из qBittorrent, файлы оставьте."
        left = [Path(p).name for p in item.partial if Path(p).is_file()]
        if left:
            return f"Сначала удалите недокачанное: {', '.join(left)}"
        # Те же сезоны, что искали: в сборнике бывают и лишние.
        seasons = item.wanted or item.seasons
        wanted = list(seasons) if seasons and set(r.seasons) - set(seasons) else []
        return self._add(item.kind, item.tmdb_id, r.title, r.hash, r.magnet, r.size, wanted,
                         search.pages_of(r), r.seasons, search.alternatives(r),
                         (r.shift, r.shift_upto), item.title)[1]

    def _in_qbit(self) -> set[str]:
        try:
            return {str(i.get("hash", "")) for i in qbit.connect(qbit.load_settings()).torrents()}
        except qbit.QbitError:
            return self.autopilot.present()

    def _add(self, kind, tmdb_id, name, h, magnet, size, wanted, pages, seasons, alts, shift,
             label) -> tuple[bool, str]:
        """Раздачу — в qBittorrent. → (добавлена ли, что сказать)."""
        if not qbit.load_settings().configured() or self.autopilot is None:
            return False, "qBittorrent не подключён."
        free = autopilot.free_space(kind)
        if free and size > free and self.autopilot.replaced_by(pages, h) is None:
            return False, (f"Не хватит места: раздача {autopilot.gb(size)}, свободно "
                           f"{autopilot.gb(free)}. Освободите место и нажмите ещё раз.")
        try:
            said = self.autopilot.add(magnet, h, kind, tmdb_id, name, wanted, pages, seasons,
                                      alts or (), tuple(shift or (0, 0)))
        except qbit.QbitError as e:
            return False, f"qBittorrent не взял раздачу: {e}"
        self.log(f"Слежение: в qBittorrent добавлено - {label}: {name}")
        return True, said + "."


def seeds_now(rel: search.Release) -> int:
    """Раздающих сейчас — только то, что сказали сами трекеры. rutracker числа сидов не
    говорит, лишь участников: у раздачи без сидов это тоже повод посмотреть."""
    if rel.seeds_live and rel.seeds:
        return rel.seeds
    return rel.rutracker_peers or 0
