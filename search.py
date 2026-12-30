"""Поиск раздач: все названия тайтла из TMDb → источники → склейка → рекомендация.

- Названия — все, под которыми трекеры могут знать тайтл: русское, английское,
  оригинальное, альтернативные (дорама «Самый богатый бедняк» на трекерах —
  «Без труда не вытащишь рыбку из пруда»).
- Источники — список в `search_sources.json` (каталог настроек): `jacred`
  (jac.red или свой JacRed) и `torznab` (Jackett, Prowlarr). Не код: репозиторий
  публичный, а добавить источник — дописать строку, без пересборки. Плюс Torrentio
  (`_torrentio`: раздачи rutracker и rutor по номеру IMDb) — и без строки в файле; Knaben
  (The Pirate Bay, 1337x, Nyaa) — английские раздачи, под галкой в поиске.
- Одна и та же раздача с разных трекеров склеивается по infohash: трекеры
  перечисляются, сиды берутся наибольшие (рой у неё общий), трекеры из всех
  magnet-ссылок — в одну. Те же файлы под другим хешем (двойник: тот же размер и то же
  содержание — сезоны, серии, качество, озвучка) —
  в ту же карточку: ссылки на сайты списком, «Скачать» одна (`group`).
- Живы ли ссылки — у самих трекеров (`swarm.py`): мёртвая (трекер хеша не знает,
  сидов нет) уходит вниз, а в карточке с двойниками главной становится живая.
- Год: у сериала годится и год начала, и год выбранного сезона (±1) — трекеры
  пишут «(2026) Сезон 2» у сериала 2024-го.
- Рекомендация: русские дорожки → все серии → качество → больше серий (у неполных) →
  любимая озвучка → источник (Remux → BDRip → WEB-DL → WEBRip) → HEVC/AV1 → сиды.
  Мало сидов — не повод убирать из списка: «для коллекции подожду неделю».
- Сезоны — как у трекеров (`numbering.py`): у аниме, которое TMDb держит одним
  сезоном со сквозной нумерацией, это деление из episode groups.

Только stdlib.
"""
from __future__ import annotations

import base64
import html
import re
import threading
import time
import unicodedata
import urllib.parse
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import core
import library
import metadata
import net
import nfo
import numbering
import paths
import swarm
import tmdb

_SOURCES_NAME = "search_sources.json"
_PREFS_NAME = "search_settings.json"
DEFAULT_SOURCES = [{"type": "jacred", "url": "https://jac.red"}]
# jacred.su с 09.10.2026 ищет только с личным ключом (бесплатно, лимит поисков в день) —
# своим API, не как jac.red. Источник с этим адресом говорит на нём.
JACRED_API = "https://api.jacred.su"
JACRED_API_HOSTS = ("jacred.su", "api.jacred.su")
JACRED_KEY_URL = "https://jacred.su/account"
# Torrentio (дополнение Stremio) знает раздачи rutracker и rutor по номеру IMDb, а не по
# названию: находит то, что на трекере названо иначе, чем в TMDb. Встроенный источник: в
# файле его строки может не быть, выключенный — записывается туда с "off".
TORRENTIO = {"type": "torrentio", "url": "https://torrentio.strem.fun"}
KNABEN = {"type": "knaben", "url": "https://api.knaben.org/v1"}
QUALITIES = (2160, 1080, 720, 480)
QUALITY_NAMES = {2160: "4K", 1080: "1080p", 720: "720p", 480: "SD"}
HEVC, AVC, AV1 = "HEVC", "AVC", "AV1"
CODECS = (HEVC, AVC, AV1)
# Битрейт при том же качестве относительно AVC: HEVC — примерно 65% (на практике
# экономия 30–40%, «вдвое» — рекламная цифра), AV1 — примерно половина. Для сравнения
# размеров раздач с разными кодеками и для рекомендации: при равном источнике
# экономный кодек — первым (старые приставки AV1 не тянут, новые — умеют).
CODEC_FACTOR = {HEVC: 0.65, AV1: 0.5}

# Источник раздачи — по качеству он важнее кодека: пережатие не добавляет деталей.
# Порядок проверки (не качества!) важен: «BDRemux» — Remux, «WEB-DLRip» — пережатый
# WEB-DL, то есть WEBRip. Ранг от лучшего к худшему — `SOURCE_RANK`.
REMUX, BDRIP, WEBDL, WEBRIP, HDTV, DVDRIP, CAMRIP = (
    "Remux", "BDRip", "WEB-DL", "WEBRip", "HDTV", "DVDRip", "CAMRip")
_SOURCES = [
    (REMUX, re.compile(r"remux", re.I)),
    (BDRIP, re.compile(r"\b(?:bd|br)-?rip|\bblu-?ray\b", re.I)),
    (WEBRIP, re.compile(r"\bweb-?(?:dl-?)?rip|\bhdrip\b", re.I)),
    (WEBDL, re.compile(r"\bweb-?dl\b", re.I)),
    (HDTV, re.compile(r"\bhdtv(?:rip)?\b|\bsat-?rip\b|\btvrip\b|\biptv", re.I)),
    (DVDRIP, re.compile(r"\bdvd(?:rip|5|9)?\b", re.I)),
    (CAMRIP, re.compile(r"\b(?:hd-?)?cam(?:-?rip)?\b|\btele-?syn(?:c|ch|k)\b|\b(?:hd-?)?ts(?:-?rip)?\b"
                        r"|\btelecine\b|[/|\[(,]\s*(?:hd)?tc(?:-?rip)?(?=\s*(?:$|[/|\[\](),]))", re.I)),
]
SOURCE_RANK = {name: i for i, name in enumerate((REMUX, BDRIP, WEBDL, WEBRIP, HDTV, DVDRIP, CAMRIP))}
_UNKNOWN_SOURCE_RANK = SOURCE_RANK[WEBRIP]     # не указан — не лучше пережатого
# Теги <source> tinyMediaManager в .nfo.
_TMM_SOURCES = {"BLURAY": BDRIP, "UHD_BLURAY": BDRIP, "WEB_DL": WEBDL, "WEBDL": WEBDL,
                "WEBRIP": WEBRIP, "HDTV": HDTV, "TV": HDTV, "DVD": DVDRIP}


def source_of(text: str) -> str:
    """Источник по названию раздачи или имени файла: Remux, BDRip, WEB-DL… «» — не указан."""
    return next((name for name, rx in _SOURCES if rx.search(text or "")), "")


# Звук, записанный в кинотеатре, у картинки получше: «Дубляж [звук с TS]», «| D | TS»,
# «ДБ (TS), СТ», «[Line]» (с линейного выхода зала). «С» и «Т» бывают и русские, и латинские.
# Просто «(Cam)» — не пометка: так зовётся фильм («Веб-камера (Cam)»).
_CINEMA_SOUND = re.compile(r"звук\w*\s+(?:[сc]\s+)?(?:hd-?)?(?:[тt][sсc]|cam|tele|line|экран)", re.I)
_CINEMA_TAG = re.compile(r"[\[(|,@]\s*(?:(?:hd)?[тt][sсc]|(?:hd)?camrip|line)(?=\s*(?:$|[\]()|,\[]))", re.I)


def from_cinema(text: str) -> bool:
    """По названию раздачи: снято в кинотеатре (CAMRip, TS, Telecine) или звук оттуда. У
    Telecine картинка с плёнки, а звук — тот же с TS: одни трекеры это пишут, другие нет.
    Отдельное «TS» у HDTV и Blu-ray — формат файла, а не запись из кинотеатра."""
    text = text or ""
    source = source_of(text)
    return (source == CAMRIP or bool(_CINEMA_SOUND.search(text))
            or source in (WEBDL, WEBRIP, "") and bool(_CINEMA_TAG.search(text)))


def avc_equivalent(size: float, codec: str) -> float:
    """Размер, пересчитанный на AVC: так сравниваются раздачи с разными кодеками.
    Кодек не указан — считаем AVC: русские трекеры не пишут его, когда он обычный."""
    return size / CODEC_FACTOR.get(codec, 1.0)


def codec_of(text: str) -> str:
    """Кодек видео по названию раздачи или по ответу mkvmerge: HEVC, AVC, AV1; «» — не указан."""
    c = _CODEC.search(text or "")
    if not c:
        return ""
    return HEVC if c.group(1) else AVC if c.group(2) else AV1


# Видео — 10-битный H.264 («Hi10P»): приставки и телевизоры его аппаратно не декодируют,
# на них рывки (`core.avc_hi10`). Название говорит об этом редко — rutracker кодек не
# пишет, тогда раздачу проверит автоматика по первой серии. «10bit» без кодека — обычно
# HEVC, это не он.
_HI10 = re.compile(r"\bhi-?10p?\b", re.I)
_TEN_BIT = re.compile(r"\b10[\s.-]?(?:bit|бит)", re.I)


def hi10_of(text: str) -> bool:
    """По названию видно, что видео — 10-битный H.264 (`_HI10`)."""
    text = text or ""
    return bool(_HI10.search(text)) or (codec_of(text) == AVC and bool(_TEN_BIT.search(text)))
LOW_SEEDS = 5
# Большие трекеры: при равном качестве их раздача — раньше раздачи с малоизвестного сайта
# (megapeer, ultradox…), пока её раздают. AniLiberty — сами авторы озвучки. Названия — как у
# jac.red и у Jackett («RuTracker.org», «NoNaMe Club»), сверяются по началу (`popular`).
POPULAR = ("rutracker", "rutor", "nnmclub", "nonameclub", "kinozal", "aniliberty", "anilibria")
# Раздача сериала во столько раз и больше тяжелее того, что в медиатеке, на серию (с
# поправкой на кодек), — в рекомендации ниже раздач размером как ваша, хоть у неё и Remux:
# к 12 сериям BDRip по 0.9 ГБ не нужен второй сезон Remux на 115 ГБ (решено 08.12.2026).
HEAVY = 3.0

# «dorama» у jacred.su — в обоих: сериал это или фильм, по ней не понять.
TV_TYPES = {"serial", "multserial", "docuserial", "anime", "tvshow", "dorama"}
MOVIE_TYPES = {"movie", "multfilm", "documovie", "anime", "dorama"}


# --------------------------------------------------------------------------- #
# Настройки поиска и источники
# --------------------------------------------------------------------------- #

@dataclass
class Prefs:
    quality: int = 2160                 # поиск показывает только его; слежение спускается ниже
    hdr: bool = False                   # экран показывает HDR; нет — HDR-раздачи скрыты
    dv: bool = False                    # экран показывает Dolby Vision; нет — DV-раздачи скрыты
    voices: list[str] = field(default_factory=lambda: ["Кубик в Кубе", "TVShows"])
    english: bool = False               # искать и показывать английские раздачи (Knaben)
    minis: bool = False                 # качать мини-спецвыпуски сборников (`packs.minis`)


def load_prefs() -> Prefs:
    d = paths.read_json(paths.settings_path(_PREFS_NAME))
    if isinstance(d, dict):
        try:
            base = Prefs()
            q = int(d.get("quality", base.quality))
            return Prefs(quality=q if q in QUALITIES else base.quality,
                         hdr=bool(d.get("hdr", base.hdr)), dv=bool(d.get("dv", base.dv)),
                         voices=[str(v) for v in d.get("voices", base.voices) if str(v).strip()],
                         english=bool(d.get("english", base.english)),
                         minis=bool(d.get("minis", base.minis)))
        except Exception:  # noqa: BLE001 — поле неожиданного типа: значения по умолчанию
            pass
    return Prefs()


def save_prefs(p: Prefs) -> None:
    paths.write_json(paths.settings_path(_PREFS_NAME), asdict(p))


def jacred_api(source: dict) -> bool:
    """Источник — jacred.su: свой API с ключом, а не /api/v1.0/torrents jac.red."""
    return (urllib.parse.urlsplit(str(source.get("url") or "")).hostname or "") in JACRED_API_HOSTS


def jacred_key() -> str:
    """Личный ключ jacred.su из источников (пусто — не задан)."""
    for s in load_sources(with_off=True):
        if s.get("type") == "jacred" and jacred_api(s):
            return str(s.get("apikey") or "")
    return ""


def set_jacred_key(key: str) -> None:
    """Ключ jacred.su — в файл источников: есть ключ — источник jacred.su первым (с ключом
    он ищет, без — нет), нет ключа — источник убирается. Остальные строки не трогаются."""
    path = paths.settings_path(_SOURCES_NAME)
    d = paths.read_json(path)
    sources = d if isinstance(d, list) and all(isinstance(s, dict) for s in d) else list(DEFAULT_SOURCES)
    ours = [s for s in sources if s.get("type") == "jacred" and jacred_api(s)]
    rest = [s for s in sources if s not in ours]
    key = key.strip()
    if key:
        src = dict(ours[0]) if ours else {"type": "jacred", "url": "https://jacred.su"}
        src["apikey"] = key
        rest.insert(0, src)
    paths.write_json(path, rest)


def set_sources_on(on: dict[str, bool]) -> None:
    """Включить или выключить источники по адресу (галки в «Настройках» → «Поиск»).
    Выключенный остаётся в файле — про запас, со своим ключом."""
    path = paths.settings_path(_SOURCES_NAME)
    d = paths.read_json(path)
    if not (isinstance(d, list) and all(isinstance(s, dict) for s in d)):
        return
    changed = False
    if on.get(TORRENTIO["url"]) is False and not any(s.get("type") == "torrentio" for s in d):
        d.append(dict(TORRENTIO))
    for s in d:
        url = str(s.get("url") or "")
        if url in on and bool(s.get("off")) == bool(on[url]):
            if on[url]:
                s.pop("off", None)
            else:
                s["off"] = True
            changed = True
    if changed:
        paths.write_json(path, d)


def load_sources(with_off: bool = False) -> list[dict]:
    """Источники из файла; нет файла — он создаётся с jac.red, чтобы было что править.
    Выключенные (`"off": true` — галкой в «Настройках» → «Поиск») поиск не спрашивает,
    `with_off` — список целиком, для настроек."""
    path = paths.settings_path(_SOURCES_NAME)
    d = paths.read_json(path)
    if isinstance(d, list) and all(isinstance(s, dict) for s in d):
        return [s for s in d if s.get("type") in ("jacred", "torznab", "torrentio") and s.get("url")
                and (with_off or not s.get("off"))]
    try:
        paths.write_json(path, DEFAULT_SOURCES)
    except OSError:
        pass
    return list(DEFAULT_SOURCES)


def all_sources(with_off: bool = False) -> list[dict]:
    """Источники поиска: из файла и встроенный Torrentio, если его строки там нет."""
    if any(s["type"] == "torrentio" for s in load_sources(with_off=True)):
        return load_sources(with_off)
    return load_sources(with_off) + [dict(TORRENTIO)]


# --------------------------------------------------------------------------- #
# Тайтл
# --------------------------------------------------------------------------- #

@dataclass
class Season:
    number: int
    episodes: int
    year: int | None
    # Сезон вышел частями с перерывом (`_season_parts`): [(серий, год), …]; одна часть — [].
    parts: list = field(default_factory=list)
    # Названия сезона в TMDb, русское и английское: «R2», «Stone Wars», «Каменные войны»
    # (`named_season`). Безликие «Season 2», «Сезон 2» — тоже здесь, их отсеет сравнение.
    names: list = field(default_factory=list)


@dataclass
class Special:
    """Спецвыпуск сериала (сезон 0 TMDb): OVA, фильм, мини-серия, «за кадром»."""
    number: int
    name: str
    year: int | None
    runtime: int = 0                    # минут; 0 — TMDb не знает


@dataclass
class Title:
    kind: str
    tmdb_id: int
    title: str                          # русское (язык описаний)
    year: int | None
    names: list[str] = field(default_factory=list)   # все названия для поиска
    romaji: list[str] = field(default_factory=list)  # из них — запись японского латиницей
    original: str = ""
    original_language: str = ""         # язык оригинала, код TMDb: «ja», «fr»
    seasons: list[Season] = field(default_factory=list)
    status: str = ""                    # у сериала: «Returning Series», «Ended»
    last_aired: tuple[int, int] = (0, 0)     # (сезон, серия) последней вышедшей
    next_air: tuple[int, int, str] = (0, 0, "")  # следующая: (сезон, серия, дата)
    # Сезоны выше, last_aired и next_air — в нумерации трекеров; это — её связь с TMDb.
    numbering: numbering.Numbering = field(default_factory=numbering.Numbering)
    runtime: int = 0                    # минут: фильм или серия — для битрейта раздач
    specials: list[Special] = field(default_factory=list)
    collection: str = ""                # у фильма: коллекция TMDb («Дэдпул (Коллекция)»)
    collection_id: int = 0
    imdb: str = ""                      # номер IMDb («tt1160419») — для Torrentio

    def season(self, number: int) -> Season | None:
        return next((s for s in self.seasons if s.number == number), None)

    def aired(self, number: int) -> int:
        """Сколько серий сезона уже вышло (по последней вышедшей серии)."""
        season, episode = self.last_aired
        s = self.season(number)
        if s is None or season < number:
            return 0
        return s.episodes if season > number else min(episode, s.episodes)

    def season_complete(self, number: int) -> bool:
        """Сезон вышел целиком: все серии позади и следующей в нём не ждут."""
        s = self.season(number)
        if s is None or not s.episodes:
            return False
        if self.next_air[0] == number:
            return False
        return self.aired(number) >= s.episodes


def _year(date: str | None) -> int | None:
    m = re.match(r"(\d{4})", date or "")
    return int(m.group(1)) if m else None


def title_info(kind: str, tmdb_id: int, api_key: str) -> Title:
    d = tmdb.titles(kind, tmdb_id, api_key)
    name = d.get("title") or d.get("name") or ""
    original = d.get("original_title") or d.get("original_name") or ""
    t = Title(kind=kind, tmdb_id=tmdb_id, title=name, original=original,
              original_language=str(d.get("original_language") or ""),
              year=_year(d.get("release_date") or d.get("first_air_date")),
              status=d.get("status") or "",
              imdb=str(d.get("imdb_id") or (d.get("external_ids") or {}).get("imdb_id") or ""))
    names = [name, original]
    for tr in ((d.get("translations") or {}).get("translations") or []):
        if tr.get("iso_639_1") in ("en", "ru"):
            data = tr.get("data") or {}
            names.append(data.get("title") or data.get("name") or "")
    # Альтернативные — российские и запись оригинала латиницей («Kusuriya no
    # Hitorigoto» — так аниме пишут почти все трекеры, а Nyaa — только так).
    # Американские бывают рабочими названиями («Durango 60623»), по которым
    # трекеры тайтл не знают. Ромадзи — вперёд: запросов по названиям немного.
    alt = d.get("alternative_titles") or {}
    alts = alt.get("titles") or alt.get("results") or []
    t.romaji = [str(a.get("title") or "").strip() for a in alts
                if str(a.get("type") or "").casefold() == "romaji" and a.get("title")]
    names += t.romaji
    names += [a.get("title") or "" for a in alts if a.get("iso_3166_1") == "RU"]
    seen = set()
    for n in names:
        key = n.strip().casefold()
        if key and key not in seen:
            seen.add(key)
            t.names.append(n.strip())
    if kind != library.TV:
        t.runtime = int(d.get("runtime") or 0)
        found = d.get("belongs_to_collection") or {}
        t.collection, t.collection_id = str(found.get("name") or ""), int(found.get("id") or 0)
        return t
    t.runtime = int(next(iter(d.get("episode_run_time") or []), 0)
                    or (d.get("last_episode_to_air") or {}).get("runtime") or 0)
    t.specials = _specials(d.get("season/0") or {}, tmdb_id, api_key)
    nb = t.numbering = numbering.load(d, tmdb_id, api_key)
    t.seasons = [Season(s.season, s.count, s.year) for s in nb.spans]
    if not nb.grouped:
        _season_names(t, d, api_key)
    _season_parts(t, api_key)
    last, nxt = d.get("last_episode_to_air") or {}, d.get("next_episode_to_air") or {}
    if last.get("season_number"):
        t.last_aired = nb.from_tmdb(int(last["season_number"]), int(last.get("episode_number") or 0))
    if nxt.get("season_number"):
        t.next_air = (*nb.from_tmdb(int(nxt["season_number"]), int(nxt.get("episode_number") or 0)),
                      str(nxt.get("air_date") or ""))
    # Сезоны из TVmaze — и расписание его: TMDb новые серии заводит позже.
    if nb.source == numbering.TVMAZE:
        t.last_aired = max(t.last_aired, nb.last)
        if nb.next[0]:
            t.next_air = nb.next
    return t


def _season_names(t: Title, details: dict, api_key: str) -> None:
    """Названия сезонов (`Season.names`): русские — из карточки `tmdb.titles`, английские —
    отдельным запросом: у Code Geass по-русски «Сезон 2», а «R2» есть только
    по-английски. Только у нумерации без группы — там сезон трекеров и есть сезон TMDb.
    TMDb не ответил — одни русские."""
    lists = [details.get("seasons") or []]
    try:
        lists.append(tmdb.tv_seasons(t.tmdb_id, api_key))
    except net.NetError:
        pass
    for raw in (s for lst in lists for s in lst):
        number, name = raw.get("season_number"), str(raw.get("name") or "").strip()
        season = t.season(number) if isinstance(number, int) else None
        if season is not None and name and name not in season.names:
            season.names.append(name)


PART_GAP = 28          # дней без новых серий: дольше — следующая часть сезона
PART_MIN_SEASON = 16    # серий: сезон короче на части не делится


def _day(text) -> datetime | None:
    try:
        return datetime.strptime(str(text or ""), "%Y-%m-%d")
    except ValueError:
        return None


def _season_parts(t: Title, api_key: str) -> None:
    """Части сезонов, которые выходили с перерывом. «Доктор Стоун: Научное будущее» в
    TMDb — один 4-й сезон из 37 серий, а вышел тремя частями (12 + 12 + 13, январь 2025 -
    июнь 2026), и трекеры нумеруют каждую с первой серии: «4 сезон: 3 часть: 1-13 серии
    из 13» — это серии 25-37 (`_part_episodes`). Части — по датам выхода серий: перерыв
    дольше `PART_GAP` дней. Сезоны — одним запросом; TMDb не ответил — частей нет."""
    spans = [sp for sp in t.numbering.spans if sp.count >= PART_MIN_SEASON]
    if not spans:
        return
    try:
        data = tmdb.seasons(t.tmdb_id, [sp.tmdb_season for sp in spans], api_key)
    except net.NetError:
        return
    for sp in spans:
        dates = {int(e.get("episode_number") or 0): e.get("air_date")
                 for e in (data.get(sp.tmdb_season) or {}).get("episodes") or []}
        parts, prev = [], None
        for n in range(sp.first, sp.first + sp.count):
            day = _day(dates.get(n))
            if not parts or (day and prev and (day - prev).days > PART_GAP):
                parts.append([0, None])
            parts[-1][0] += 1
            if day:
                parts[-1][1] = parts[-1][1] or day.year
                prev = day
        season = t.season(sp.season)
        if season is not None and len(parts) > 1:
            season.parts = [tuple(p) for p in parts]


def _specials(season0: dict, tmdb_id: int, api_key: str) -> list[Special]:
    """Спецвыпуски из сезона 0 (он приходит вместе с карточкой). Русских названий у TMDb
    почти нет — вместо них заглушки «Эпизод 1»: тогда английское (ещё один запрос)."""
    episodes = season0.get("episodes") or []
    if not episodes:
        return []
    english = {}
    if any(not metadata.real_title(str(e.get("name") or "")) for e in episodes):
        try:
            english = {e.get("episode_number"): str(e.get("name") or "")
                       for e in tmdb.season(tmdb_id, 0, api_key).get("episodes") or []}
        except net.NetError:
            pass
    return [Special(int(e.get("episode_number") or 0),
                    metadata.real_title(str(e.get("name") or ""),
                                        english.get(e.get("episode_number"), "")),
                    _year(e.get("air_date")), int(e.get("runtime") or 0))
            for e in episodes]


# --------------------------------------------------------------------------- #
# Раздачи
# --------------------------------------------------------------------------- #

@dataclass
class Release:
    hash: str
    title: str
    magnet: str
    size: int = 0
    approx: bool = False                # размер примерный: источник знает только размер файла
    seeds: int = 0
    peers: int = 0
    updated: str = ""
    seeds_at: str = ""                  # когда источник видел столько сидов (у склеенной — свой)
    quality: int = 0
    hdr: bool = False
    dv: bool = False
    dv_only: bool = False
    codec: str = ""                     # HEVC / AVC — из названия; "" — не указан
    source: str = ""                    # Remux / BDRip / WEB-DL / WEBRip… — из названия
    reencoded: bool = False             # «WEB-DL» в HEVC/AV1, а на деле пережат (mark_reencodes)
    hi10: bool = False                  # 10-битный H.264 по названию — приставки не тянут
    cinema: bool = False                # снято в кинотеатре или звук оттуда (from_cinema)
    voices: list[str] = field(default_factory=list)
    seasons: list[int] = field(default_factory=list)
    year: int | None = None
    types: list[str] = field(default_factory=list)
    trackers: list[list[str]] = field(default_factory=list)   # [[трекер, страница], …]
    episodes: list[int] = field(default_factory=list)          # [первая, последняя, всего]
    part: int = 0                       # часть сезона из названия: «3 часть», «Part 2» (`_PART`)
    # Часть сезона со своей нумерацией (`_part_episodes`): к сериям 1…shift_upto в её
    # файлах прибавить shift — «3 часть: 1-13» у сезона 12 + 12 + 13 — это 25-37.
    shift: int = 0
    shift_upto: int = 0
    pack: bool = False                  # «S01» без серий — весь сезон (английская запись)
    stale: bool = False                 # magnet от прежней версии раздачи (см. group)
    dead: bool = False                  # трекер хеша не знает, сидов нет (см. check_alive)
    lost: bool = False                  # хеша не знает ни один её трекер: ждать сидов незачем
    alive: bool = False                 # жива наверняка: сиды сейчас или rutracker её знает
    seeds_live: bool = False            # сиды — у трекеров прямо сейчас, а не из памяти источника
    rutracker_peers: int | None = None  # участников у rutracker сейчас (30 — «30+»); None — не знаем
    site_seeds: dict = field(default_factory=dict)   # трекер → [сиды, когда, сейчас ли]: у каждого свои
    alts: list[dict] = field(default_factory=list)   # те же файлы по другим хешам: [{hash, magnet, dead}]
    # Заполняет rank():
    score: tuple = ()
    recommended: bool = False
    why: str = ""
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        d = asdict(self)
        d.pop("score")
        return d


_HASH = re.compile(r"[0-9a-f]{40}")
_BTIH = re.compile(r"urn:btih:([0-9a-fA-F]{40}|[A-Za-z2-7]{32})")
# «1-5 из 12», «1 серия из 8», «[12 из 12]»; «[12+6 из 12+6]» у rutracker — 12 серий и 6
# спецвыпусков: в счёт идут серии.
_EPISODES = re.compile(
    r"(?<![\d+])(?:(\d{1,4})\s*[-–]\s*)?(\d{1,4})(?:\+\d{1,3})?\s*(?:сери[яий]\s*)?из\s*(\d{1,4})",
    re.I)
# AniLiberty: серии в скобках без «из» — «… / 2026 / [WEB-DL 1080p][HEVC][1-10]», «[1]».
_BRACKET_EPISODES = re.compile(r"\[(\d{1,3})(?:\s*[-–]\s*(\d{1,3}))?\]")
_DV = re.compile(r"dolby\s*vision|\bdovi\b|\bdv\b", re.I)
_HDR = re.compile(r"\bhdr(?:10\+?)?\b", re.I)
# Кодек видео: HEVC (x265), AVC (x264), AV1 — см. CODEC_FACTOR.
_CODEC = re.compile(r"\b(hevc|h\.?265|x\.?265)\b|\b(avc|h\.?264|x\.?264)\b|\b(av1)\b", re.I)
_QUALITY = re.compile(r"\b(2160|1080|720|480)[pi]\b|\b(4k|uhd)\b", re.I)
# «Сезоны: 1-3», «S01-S03», «1-4 сезоны». Не «4 сезон: 1-12 серии из 12» — это серии.
_SEASON_RANGE = re.compile(r"(?:сезон[ыа]?|seasons?)\s*[:.]?\s*(\d{1,2})\s*[-–]\s*(\d{1,2})"
                           r"(?!\d|\s*(?:сери|из\b|of\b))"
                           r"|\[?s(\d{1,2})\s*[-–]\s*s?(\d{1,2})\]?"
                           r"|\b(\d{1,2})\s*[-–]\s*(\d{1,2})\s*сезон", re.I)
# Серии без «из»: «(1-4 сезоны: 1-70 серии)», «Серии: 1-24» — сколько всего, не сказано.
_EPISODE_RANGE = re.compile(r"\b(\d{1,4})\s*[-–]\s*(\d{1,4})\s*(?:сери[ийя]|эпизод)"
                            r"|сери[ия]\s*:\s*(\d{1,4})\s*[-–]\s*(\d{1,4})", re.I)
# Часть сезона, вышедшего с перерывом: «4 сезон: 3 часть», «(ТВ-3, Часть 1)», «Научное
# будущее. Часть 2», «Science Future Part 2», «2nd Cour».
_PART = re.compile(r"\b(?:часть|part|cour)\s*[:.]?\s*(\d{1,2}|ii|iii|iv)\b"
                   r"|\b(\d{1,2})(?:-?я|st|nd|rd|th)?\s+(?:часть|part|cour)\b", re.I)
# Английская запись: «S01», «S01E07», «S01E01-E08», «Season 1».
_SCENE = re.compile(r"\bs(\d{1,2})(?:[ .]?e(\d{1,3})(?:-?e?(\d{1,3}))?)?\b", re.I)
_SEASON_WORD = re.compile(r"\bseason[ .]?(\d{1,2})\b", re.I)
# Аниме: «Записки аптекаря [ТВ-2]», «(TV-3, часть 1)», «Kusuriya no Hitorigoto 2nd Season».
# Только вплотную или через дефис: «TV 24 эп.» — число серий, а не сезон.
_TV_PART = re.compile(r"\b(?:тв|tv)-?(\d{1,2})\b|\b(\d{1,2})(?:st|nd|rd|th)[\s.]+season\b", re.I)
_YEAR = re.compile(r"\b((?:19|20)\d{2})\b")
_CYRILLIC = re.compile(r"[а-яё]", re.I)
_UKRAINIAN = re.compile(r"[іїєґ]", re.I)
_LATIN = re.compile(r"[a-z]", re.I)
_RUS_TAG = re.compile(r"\brus\b", re.I)


_TOPIC = re.compile(r"[?&](?:t|id)=(\d+)|/torrent/(\d+)")


# У AniLiberty каждая версия раздачи — своя ссылка: «…/release/cyberpunk-edgerunners-2?hash=…».
_VERSION_HASH = re.compile(r"[?&]hash=[0-9A-Za-z]+")


def page_key(url: str) -> str:
    """Страница раздачи на трекере → «трекер:номер темы». У rutor в адресе ещё и
    название («/torrent/959050/…-01x01-22-iz-24»), оно меняется с каждой новой
    серией, а rutracker отдаётся то с .org, то с .net — тема при этом та же."""
    host = (urllib.parse.urlparse(url).hostname or "").removeprefix("www.")
    m = _TOPIC.search(url)
    if not host or not m:
        return _VERSION_HASH.sub("", url)
    return f"{host.split('.')[0]}:{m.group(1) or m.group(2)}"


def stable_page(url: str, title: str) -> str:
    """Адрес страницы раздачи, который не меняется с её новой версией. У AniLiberty в нём
    хеш торрента, новый с каждой серией, а страница — одна на все качества и кодеки:
    вместо хеша — они, из названия раздачи (`title`)."""
    if not _ALIAS.search(url) or not _VERSION_HASH.search(url):
        return url
    p = parse_title(title)
    return (_VERSION_HASH.sub("", url)
            + f"#{p.get('quality', 0)}-{p['codec']}-{p['source']}".lower())


def pages_of(rel: Release) -> list[str]:
    """Страницы раздачи на трекерах — по ним узнаётся её следующая версия."""
    return [stable_page(url, rel.title) for _, url in rel.trackers if url]


def infohash(magnet: str) -> str:
    """Хеш из magnet — всегда 40 hex-знаков, как у qBittorrent (бывает и base32)."""
    m = _BTIH.search(magnet or "")
    if not m:
        return ""
    h = m.group(1)
    return base64.b32decode(h.upper()).hex() if len(h) == 32 else h.lower()


def parse_title(text: str) -> dict:
    """Что можно вытащить из названия раздачи, когда источник не разобрал сам."""
    out: dict = {}
    m = _EPISODES.search(text or "")
    if m:
        last, total = int(m.group(2)), int(m.group(3))
        # Без диапазона число — сколько серий вышло: «[TV] [12 из 12]» у rutracker и
        # AniDub — с первой по двенадцатую. Одна серия — «1 серия из 8» (kinozal) и
        # «[01x05 из 08]» (rutor).
        single = re.search(r"сери[яю]\b", m.group(0), re.I) or re.search(r"\dx$", text[:m.start(2)])
        first = int(m.group(1)) if m.group(1) else last if single else 1
        if 0 < last <= total < 2000:
            out["episodes"] = [first, last, total]
    elif e := _EPISODE_RANGE.search(text or ""):
        first, last = (int(n) for n in e.groups() if n)
        if 0 < first <= last < 2000:
            out["episodes"] = [first, last, 0]          # всего — из TMDb, см. complete()
    elif b := _BRACKET_EPISODES.search(text or ""):
        first = int(b.group(1))
        last = int(b.group(2) or first)
        if 0 < first <= last:
            out["episodes"] = [first, last, 0]          # всего — из TMDb, см. complete()
    q = _QUALITY.search(text or "")
    if q:
        out["quality"] = int(q.group(1)) if q.group(1) else 2160
    out["codec"] = codec_of(text)
    out["source"] = source_of(text)
    dv = bool(_DV.search(text or ""))
    hdr = bool(_HDR.search(text or ""))
    out["dv"] = dv
    out["hdr"] = hdr or dv
    out["dv_only"] = dv and not hdr
    r = _SEASON_RANGE.search(text or "")
    if r:
        a, b = (int(n) for n in r.groups() if n)
        if 0 < a <= b < 100:
            out["seasons"] = list(range(a, b + 1))
    elif m := _SCENE.search(text or ""):
        out["seasons"] = [int(m.group(1))]
        if m.group(2):
            first = int(m.group(2))
            last = int(m.group(3) or first)
            if "episodes" not in out and 0 < first <= last:
                out["episodes"] = [first, last, 0]      # всего — из TMDb, см. complete()
        else:
            out["pack"] = True
    elif m := _SEASON_WORD.search(text or ""):
        out["seasons"] = [int(m.group(1))]
        out["pack"] = True
    elif m := _TV_PART.search(text or ""):
        out["seasons"] = [int(m.group(1) or m.group(2))]
    if m := _PART.search(text or ""):
        n = m.group(1) or m.group(2)
        out["part"] = int(n) if n.isdigit() else _ROMAN.get(n.casefold(), 0)
    return out


_ROMAN = {"ii": 2, "iii": 3, "iv": 4, "v": 5, "vi": 6, "vii": 7, "viii": 8, "ix": 9, "x": 10}


def sequel_season(text: str, names, seasons) -> int | None:
    """Сезон числом сразу за названием тайтла — так пишет AniLiberty: «Киберпанк: Бегущие
    по краю 2 / Cyberpunk: Edgerunners 2 / 2026 / [1-10]», «Overlord III»; так же в
    имени папки и файла раздачи — «Cyberpunk_Edgerunners_2_[01].mkv».

    `names` — названия тайтла, `seasons` — номера его сезонов. Сезон — только второй
    и дальше, который у тайтла есть: «Loaded Weapon 1» — не сезон. Число серий за
    названием («Show 2-8», «Show 2 - 8 из 12») — тоже. Разные числа — None."""
    have = {int(n) for n in seasons}
    found = set()
    text = (text or "").casefold().replace("ё", "е")
    for name in names:
        words = re.findall(r"[^\W_]+", name.casefold().replace("ё", "е"))
        if not words:
            continue
        pattern = (r"(?<![^\W_])" + r"[\W_]+".join(map(re.escape, words))
                   + r"[\s._]+(\d{1,2}|[ivx]{1,4})(?![^\W_])"
                   + r"(?!-\d)(?!\s*[-–]\s*\d{1,4}\s*(?:сери\w*\s*)?(?:из|of)\b)")
        for m in re.finditer(pattern, text):
            n = int(m.group(1)) if m.group(1).isdigit() else _ROMAN.get(m.group(1), 0)
            if n >= 2 and n in have:
                found.add(n)
    return found.pop() if len(found) == 1 else None


# Слова безликого названия сезона: «Season 2», «2nd Season», «Сезон 2», «Part 2».
_PLAIN_SEASON = {"season", "сезон", "part", "часть", "cour", "specials", "special",
                 "спецматериалы", "спецвыпуски"}


def _name_words(text: str) -> list[str]:
    return re.findall(r"[^\W_]+", (text or "").casefold().replace("ё", "е"))


def _plain_season_name(words) -> bool:
    """Название сезона ничего не говорит: только «Season 2», «2nd Season», «II». Число за
    названием тайтла разбирает `sequel_season` — со своими оговорками про серии и год."""
    return all(w in _PLAIN_SEASON or w.isdigit() or w in _ROMAN or w == "i"
               or re.fullmatch(r"\d+(?:st|nd|rd|th)", w) for w in words)


def _season_tails(names, seasons) -> list[tuple[int, list[str]]]:
    """Чем сезон назван сверх названия тайтла: [(номер, слова)] — «R2», «Stone Wars».
    Безликие названия («Season 2», «Сезон 2», «Overlord II») — не в счёт."""
    titles = sorted((w for w in map(_name_words, names) if w), key=len, reverse=True)
    out = []
    for season in seasons:
        for name in season.names:
            words = _name_words(name)
            words = words[len(next((t for t in titles if words[:len(t)] == t), [])):]
            if len("".join(words)) >= 2 and not _plain_season_name(words):
                out.append((season.number, words))
    return out


def named_season(text: str, names, seasons) -> int | None:
    """Сезон по его названию в TMDb сразу за названием тайтла. Так пишут и AniLiberty, и
    трекеры: «Code Geass: Hangyaku no Lelouch R2» — 2-й сезон Code Geass в TMDb так и
    называется, «R2»; «Dr. Stone: Stone Wars», «Durarara!! x2», «Доктор Стоун: Каменные
    войны».

    `names` — названия тайтла, `seasons` — его сезоны с названиями (`Season.names`).
    Название тайтла в начале названия сезона («Sword Art Online Alicization») не в счёт,
    безликое название («Season 2», «Сезон 2», «Overlord II») — тоже. Подходят несколько
    сезонов — побеждает самое длинное название («Alicization: War of Underworld», а не
    «Alicization»); поровну — None («R1 + R2» — раздача двух сезонов)."""
    text = (text or "").casefold().replace("ё", "е")
    heads = [r"[\W_]+".join(map(re.escape, w)) for w in map(_name_words, names) if w]
    best: dict[int, int] = {}
    for number, words in _season_tails(names, seasons):
        tail = r"[\W_]+".join(map(re.escape, words))
        for head in heads:
            if re.search(rf"(?<![^\W_]){head}[\W_]+{tail}(?![^\W_])", text):
                best[number] = max(best.get(number, 0), len(words))
    top = max(best.values(), default=0)
    hits = [n for n, size in best.items() if size == top]
    return hits[0] if len(hits) == 1 else None


def release_season(text: str, title: Title) -> int | None:
    """Сезон раздачи, у которой нет пометки сезона, — по её названию: числом за названием
    тайтла (`sequel_season`) или названием сезона в TMDb (`named_season`)."""
    return (sequel_season(text, title.names, [s.number for s in title.seasons])
            or named_season(text, title.names, title.seasons))


# Украинские трекеры: дорожки там украинские, хоть название часто пишется, как по-русски
# («Балерина / Ballerina (2025) WEB-DL 1080p Ukr/Eng»), а студия указана («Колодій»).
_UKRAINIAN_SITES = ("toloka", "mazepa")


def ukrainian(rel: Release) -> bool:
    """Раздача на украинском: лежит только на украинских трекерах или в названии есть
    украинские буквы, а озвучки неизвестны («Монолог травниці … Ukr/Jap» — такие раздачи
    приходят по ромадзи и английскому названию). «Rus» в названии — есть и русская."""
    if _RUS_TAG.search(rel.title):
        return False
    if rel.trackers and all(name.casefold().startswith(_UKRAINIAN_SITES) for name, _ in rel.trackers):
        return True
    return not rel.voices and bool(_UKRAINIAN.search(rel.title))


def russian(rel: Release) -> bool:
    """Есть ли русские дорожки — насколько видно по озвучкам, названию раздачи и трекеру."""
    return not ukrainian(rel) and bool(rel.voices or _RUS_TAG.search(rel.title)
                                       or _CYRILLIC.search(rel.title))


def _int(value) -> int:
    """Число из ответа источника; не число («HD», None) — 0: из-за одной кривой записи
    остальные раздачи пропадать не должны."""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _list(value) -> list:
    return value if isinstance(value, list) else []


def _from_jacred(item: dict) -> Release | None:
    if not isinstance(item, dict):
        return None
    magnet = str(item.get("magnet") or "")
    h = infohash(magnet)
    if not h:
        return None
    title = html.unescape(str(item.get("title") or ""))     # jac.red отдаёт «&amp;»
    parsed = parse_title(title)
    quality = _int(item.get("quality")) or parsed.get("quality", 0)
    rel = Release(
        hash=h, title=title, magnet=magnet, size=_int(item.get("size")),
        seeds=_int(item.get("sid")), peers=_int(item.get("pir")),
        updated=str(item.get("updateTime") or item.get("createTime") or ""),
        quality=quality,
        hdr=str(item.get("videotype") or "").lower() == "hdr" or parsed["hdr"],
        dv=parsed["dv"], dv_only=parsed["dv_only"], codec=parsed["codec"],
        source=parsed["source"], voices=[str(v) for v in _list(item.get("voices"))],
        seasons=[int(s) for s in _list(item.get("seasons")) if str(s).isdigit()]
        or parsed.get("seasons", []),
        # Год источник знает не всегда («relased»: 0 у выпусков телепередачи) — тогда из
        # названия: «… (Паутина любви) / 2025 / РУ», «(24.05.2026)».
        year=(int(item["relased"]) if str(item.get("relased") or "").isdigit()
              else int(m.group(1)) if (m := _YEAR.search(title)) else None),
        types=[str(t) for t in _list(item.get("types"))],
        trackers=[[str(item.get("tracker") or "?"), str(item.get("url") or "")]],
        episodes=parsed.get("episodes", []),
        part=parsed.get("part", 0),
    )
    return rel


JACRED_QUERIES = 4
JACRED_API_QUERIES = 3
JACRED_PARALLEL = 4             # запросов к одному источнику разом
JACRED_TIMEOUT = 20
JACRED_LOOSE_TIMEOUT = 12       # неточный запрос — только добор, долго его не ждём
JACRED_FEW = 10                 # русских раздач меньше — спросить ещё и неточно по латинскому названию
LOOSE_KEY = 6                   # букв: у названия короче («Война») неточный поиск находит всё подряд
JACRED_API_LIMIT = 120          # больше раздач за запрос jacred.su не отдаёт, страниц у него нет


def _api_item(r: dict) -> dict:
    """Раздача из ответа api.jacred.su — в полях jac.red, чтобы читать её `_from_jacred`.
    Тип раздачи у него — `categories` («serial», «movie»), те же слова, что `types` jac.red."""
    return {"tracker": r.get("tracker"), "url": r.get("source_url"), "title": r.get("title"),
            "name": r.get("name"), "originalname": r.get("original_name"),
            "size": r.get("size"), "createTime": r.get("created_at"), "sid": r.get("seeders"),
            "pir": r.get("peers"), "magnet": r.get("magnet"), "relased": r.get("year"),
            "videotype": r.get("video_type"), "quality": r.get("quality"),
            "voices": r.get("voices"), "seasons": r.get("seasons"),
            "types": r.get("categories") or r.get("types")}


def _jacred_key(name: str) -> str:
    """Название так, как его сравнивает jac.red: латиница, кириллица и цифры, «ё» — «е»,
    остальное он выбрасывает (от «Shōgun» остаётся «shgun»)."""
    return re.sub(r"[^0-9a-zа-я]", "", name.casefold().replace("ё", "е"))


def _foreign_script(name: str) -> bool:
    """Есть буквы не латиницей и не кириллицей (японские, корейские). jac.red их
    выбросит: от «Re:ゼロから始める異世界生活» останется «re», а такой запрос перебирает
    всю его базу и падает (504). Диакритика — не в счёт: «ō» — это «o» со знаком."""
    return bool(re.search(r"[^\W\d_a-zа-яё]", _no_accents(name), re.I))


def _no_accents(name: str) -> str:
    """Латиница без диакритики: «Pokémon» → «Pokemon». Кириллицу не трогает: «й» — не «и»."""
    out = []
    for c in name:
        plain = "".join(x for x in unicodedata.normalize("NFKD", c) if not unicodedata.combining(x))
        out.append(plain if plain.isascii() else c)
    return "".join(out)


def _pairs(names: list[str]) -> list[dict]:
    """Точный поиск — по два названия за запрос: `search` и `altname`, найдёт по любому."""
    return [{"search": a, "altname": b, "exact": "true"}
            for a, b in zip(names[::2], names[1::2] + [""])]


def _jacred_names(title: Title) -> tuple[list[str], list[str]]:
    """Названия тайтла для запросов к jac.red и jacred.su и среди них ромадзи (`wide`).

    По очереди: русское, английское, ромадзи, российские альтернативные — качаем с русской
    озвучкой, а русские трекеры пишут тайтл так; оригинал на другом языке (французский,
    испанский) — последним: раздачи обычно пишут «Русское / Оригинал», но русское
    название TMDb бывает не тем, что у трекеров («Бюро» — а раздачи «Бюро легенд / Le
    Bureau des légendes»). Японскими и корейскими буквами jac.red не ищет вовсе
    (`_foreign_script`). Название с диакритикой — ещё и без неё: «Pokémon» jac.red
    превращает в «pokmon» и находит не то, что по «Pokemon».
    """
    native = title.original.strip() if title.original_language not in ("", "ru", "en") else ""
    if _jacred_key(native) == _jacred_key(title.title):
        native = ""         # русского названия у TMDb нет — оригинал и есть главное
    ordered = [n for n in [title.title, title.original, *title.names]
               if (n or "").strip() and n.strip() != native] + [native]
    names, seen = [], set()
    for n in ordered:
        for v in dict.fromkeys((n.strip(), _no_accents(n.strip()))):
            key = _jacred_key(v)
            if key and key not in seen and not _foreign_script(v):
                seen.add(key)
                names.append(v)
    romaji = {_jacred_key(n) for n in title.romaji}
    wide = [n for n in names if _jacred_key(n) in romaji][:1]
    return names, wide


def _sequel_name(title: Title, names: list[str], wide: list[str]) -> str:
    """Английское название аниме с несколькими сезонами — его, как и ромадзи, трекеры пишут
    с сезоном на конце: «Code Geass: Lelouch of the Rebellion R2». Точный поиск такую
    раздачу не находит, а ромадзи в её названии нет. Не аниме или сезон один — пусто."""
    if title.kind != library.TV or len(title.seasons) < 2 or not _foreign_script(title.original):
        return ""
    return next((n for n in names if n not in wide and _LATIN.search(n)
                 and not _CYRILLIC.search(n)), "")


def _jacred_queries(title: Title) -> list[dict]:
    """Запросы к jac.red по названиям тайтла (`_jacred_names`).

    Точный поиск берёт два названия за запрос (`_pairs`), так что разных названий
    помещается вдвое больше: у аниме их бывает десяток, и каждое находит свою часть раздач
    (kinozal пишет «Re: Жизнь в альтернативном мире с нуля», rutracker — «Re:Zero — жизнь
    с нуля в другом мире»). Ромадзи — неточным поиском: трекеры дописывают к нему сезон
    («… Isekai Seikatsu 4», «… 2nd Season»), и точный такие раздачи не находит. jac.red
    отвечает по одному запросу за раз (два разом — 429), каждый — около секунды: запросов
    не больше `JACRED_QUERIES`. Сверх них — неточный поиск по английскому названию
    (`_sequel_name`).
    """
    names, wide = _jacred_names(title)
    queries = _pairs([n for n in names if n not in wide])
    # Ромадзи — вторым: первый запрос (русское и английское) важнее всего.
    queries[1:1] = [{"search": n} for n in wide]
    queries = queries[:JACRED_QUERIES]
    english = _sequel_name(title, names, wide)
    return queries + ([{"search": english}] if english else [])


def _loose_query(names: list[str], cyrillic: bool) -> dict | None:
    """Неточный запрос по первому русскому (или латинскому) названию: точный не находит
    раздачи, где к нему что-то дописано, — «Голый пистолет: Трилогия», «Шерлок:
    Безобразная невеста»."""
    name = next((n for n in names if bool(_CYRILLIC.search(n)) == cyrillic), "")
    return {"search": name} if len(_jacred_key(name)) >= LOOSE_KEY else None


def _jacred_api_queries(title: Title) -> list[str]:
    """Названия для jacred.su: по одному за запрос (пары `altname` его API не знает), в том
    же порядке, что у jac.red, и не больше `JACRED_API_QUERIES` — поиски в день считаны."""
    names, wide = _jacred_names(title)
    ordered = dict.fromkeys(names[:1] + wide + names[1:])
    return list(ordered)[:JACRED_API_QUERIES]


# Отказы jacred.su: на следующие запросы будет тот же ответ — дальше не спрашиваем.
_API_REFUSED = {
    401: "ключ не подходит - проверьте его в «Настройках» → «Поиск»",
    403: "jacred.su заблокировал этот ключ",
    429: "поиски на сегодня кончились, новые - в 00:00 по Москве",
}


def _jacred_api(source: dict, title: Title, log=None, on_found=None) -> list[Release]:
    """Раздачи из jacred.su: его API с личным ключом в заголовке (в журнал ключ не
    попадает). Отказ по ключу или лимиту — ошибка источника, без лишних запросов.

    Название спрашивается неточным поиском: он находит и раздачи, где трекер дописал к
    названию сезон или подзаголовок («Доктор Стоун: Новый мир (ТВ-3)»), и где знаки не
    те, что в TMDb, — но и чужое со словом названия (его отсекает `_named`). Отдаёт он не
    больше `JACRED_API_LIMIT` самых сидируемых раздач, а у частого слова их сотни:
    «Война» — 598 («Война миров», «Война и мир», «Двойная жизнь»), и раздач сериала
    «Война» (2026) среди первых 120 нет ни одной. Ответ обрезан — то же название ещё и
    точным поиском: в нём только раздачи, которые так и называются (у «Войны» — 260,
    сериал среди первых)."""
    key = str(source.get("apikey") or "").strip()
    if not key:
        raise net.NetError("jacred.su: нужен личный ключ - «Настройки» → «Поиск»", code=401)
    found: dict[tuple, Release] = {}
    failed, left, answered = [], None, 0
    for name in _jacred_api_queries(title):
        for exact in (False, True):
            params = {"query": name, "limit": JACRED_API_LIMIT} | ({"exact": "true"} if exact else {})
            url = f"{JACRED_API}/api/search?" + urllib.parse.urlencode(params)
            try:
                data, headers = net.get_json_headers(url, {"Authorization": f"Bearer {key}"},
                                                     timeout=30)
            except net.NetError as e:
                if e.code in _API_REFUSED:
                    raise net.NetError(f"jacred.su: {_API_REFUSED[e.code]}", code=e.code) from e
                if e.code is None and not answered:
                    raise               # не отвечает вовсе — следующие названия ждать незачем
                failed.append((name, e))
                break
            answered += 1
            left = headers.get("X-RateLimit-Remaining") or left
            new = []
            results = data.get("results") if isinstance(data, dict) else None
            results = results if isinstance(results, list) else []
            for raw in results:
                item = _api_item(raw) if isinstance(raw, dict) else {}
                rel = _from_jacred(item)
                if (rel is not None and not _other_title(item, title)
                        and (exact or _named(item, title))):
                    k = (rel.trackers[0][0], rel.trackers[0][1], rel.hash)
                    if k not in found:
                        found[k] = rel
                        new.append(rel)
            if on_found and new:
                on_found(new)
            total = data.get("total") if isinstance(data, dict) else None
            if not (isinstance(total, int) and total > len(results)):
                break
    if failed and not answered:
        raise failed[0][1]
    if log:
        for name, e in failed:
            log(f"⚠ Поиск: jacred.su: не ответил по «{name}»: {e}")
        if left is not None:
            log(f"jacred.su: поисков на сегодня осталось {left}")
    return list(found.values())


def _jacred(source: dict, title: Title, log=None, on_found=None) -> list[Release]:
    """Раздачи из jac.red. Запрос, на который он не ответил (504 бывает и на отдельные
    названия), — в журнал, остальные всё равно в деле; не ответил ни на один — ошибка
    источника. `on_found` получает новые раздачи после каждого запроса — их можно
    проверять, пока идут следующие. jacred.su — своим API (`_jacred_api`).

    Запросы идут по `JACRED_PARALLEL` разом; источнику, который так не умеет (jac.red
    отвечает 429), отказанные повторяются по одному. Не отвечает вовсе — остальных не ждём.

    Кроме точных запросов — неточный по русскому названию (`_loose_query`), а если раздач
    нашлось мало (`JACRED_FEW`) — и по латинскому. Они только добавляют: не вышли — не
    беда. Чужое отсекает `_named`."""
    if jacred_api(source):
        return _jacred_api(source, title, log, on_found)
    base = str(source["url"]).rstrip("/")
    found: dict[tuple, Release] = {}
    queries = _jacred_queries(title)
    if not queries:
        return []                       # одни иероглифы: jac.red ими не ищет
    names, romaji = _jacred_names(title)
    asked = {q["search"] for q in queries if "exact" not in q}
    extra = [q for q in [_loose_query(names, cyrillic=True)] if q and q["search"] not in asked]
    mute: list[dict] = []               # вопросы, на которые — тишина

    def ask(q: dict):
        if not answered and len(mute) >= JACRED_PARALLEL:
            return net.NetError("не отвечает")      # первые остались без ответа — сервера нет
        params = {k: v for k, v in q.items() if v}
        if source.get("apikey"):
            params["apikey"] = source["apikey"]
        try:
            data = net.get_json(f"{base}/api/v1.0/torrents?{urllib.parse.urlencode(params)}",
                                timeout=JACRED_LOOSE_TIMEOUT if q in extra else JACRED_TIMEOUT)
            answered.append(id(q))
            return data if isinstance(data, list) else []
        except net.NetError as e:
            if e.code is None:
                mute.append(q)
            return e

    def take(q: dict, data: list) -> None:
        # Английское название неточный поиск находит и внутри чужих, ромадзи — нет.
        loose = "exact" not in q and q["search"] not in romaji
        new = []
        for item in data:
            rel = _from_jacred(item)
            if (rel is not None and not _other_title(item, title)
                    and (not loose or _named(item, title))):
                key = (rel.trackers[0][0], rel.trackers[0][1], rel.hash)
                if key not in found:
                    found[key] = rel
                    new.append(rel)
        if on_found and new:
            on_found(new)

    answered: list[int] = []
    failed: dict[int, net.NetError] = {}

    def run(batch: list[dict]) -> None:
        with ThreadPoolExecutor(max_workers=JACRED_PARALLEL) as pool:
            for q, got in zip(batch, pool.map(ask, batch)):
                if isinstance(got, net.NetError) and got.code == 429:
                    got = ask(q)        # разом не принимает — по одному
                if isinstance(got, net.NetError):
                    failed[id(q)] = got
                else:
                    take(q, got)

    run(queries + extra)
    if not any(id(q) in answered for q in queries):
        raise failed[id(queries[0])]
    if sum(russian(r) and fits(r, title) for r in found.values()) < JACRED_FEW:
        more = _loose_query(names, cyrillic=False)
        if more and more["search"] not in asked:
            extra.append(more)
            run([more])
    for q in queries:
        if log and id(q) in failed:
            log(f"⚠ Поиск: {base}: не ответил по «{q['search']}»: {failed[id(q)]}")
    return list(found.values())


def _plain(text: str) -> str:
    """Для сравнения названий: без регистра, диакритики («Shōgun» — «Shogun») и знаков."""
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c)).casefold().replace("ё", "е")
    return " " + " ".join(re.findall(r"\w+", text)) + " "


def _other_title(item: dict, title: Title) -> bool:
    """jac.red ищет по русскому названию, а под ним бывают и чужие тайтлы: «Настоящий
    детектив» — ещё и русская телепередача (выпуски без года и сезона — фильтры её не
    отсеют), «Бумажный дом» — и турецкий сериал. Раздача зарубежного тайтла называет и
    оригинал — в названии или в `originalname` jac.red; не называет ни одного его
    латинского названия — чужая. Тайтлы с оригиналом не латиницей (русские, аниме) так
    не проверяются: их раздачи латинского названия могут и не писать. В том числе
    японский оригинал с латинскими буквами: «Re:ゼロから始める異世界生活»."""
    if (not _LATIN.search(title.original) or _CYRILLIC.search(title.original)
            or _foreign_script(title.original)):
        return False
    names = {_plain(n) for n in [title.original] + title.names
             if _LATIN.search(n) and not _CYRILLIC.search(n)}
    text = _plain(f"{item.get('title') or ''} {item.get('originalname') or ''}")
    return not any(n in text for n in names if n.strip())


# Что может идти за названием тайтла, кроме знака: номер или слово сезона («Kusuriya no
# Hitorigoto 2nd Season», «Монолог фармацевта ТВ-3», «Overlord II», «S01E05», «EP03»), год
# у англоязычных («War 2026 S01E05»).
_AFTER_NAME = re.compile(
    r"\d|[se]p?\d|(?:seasons?|сезоны?|сезона|tv|тв|part|часть|ova|ona|oad|specials?|complete"
    r"|ii|iii|iv|v|vi|vii|viii|ix|x)\b", re.I)
# Начало одного из названий раздачи: начало строки или после «/» и «|», без тегов группы
# («[SubsPlease] …», «[French English] War S01E01»).
_NAME_START = r"(?:^|[/|])\s*(?:\[[^\]]*\]\s*)*"


def _fold(text: str) -> str:
    return _no_accents(text or "").casefold().replace("ё", "е")


def _named(item: dict, title: Title) -> bool:
    """Раздача неточного поиска называется тайтлом, а не только содержит его слово.

    Неточный поиск jacred.su ищет и внутри слов, и среди чужих названий: по «Война» —
    «Двойная жизнь Ми» и «Война миров», по «Lupin» — «Politica Lupin», по «The Penguin»
    — «The Penguin Lessons». Одно из названий раздачи (сначала или после «/», «|»)
    должно начинаться с названия тайтла, а дальше — конец, знак («Доктор Стоун: Новый
    мир», «Война (2002)», «Kusuriya no Hitorigoto - 05»), номер сезона («Re:Zero kara
    Hajimeru Isekai Seikatsu 4», «Монолог фармацевта ТВ-3») или его название в TMDb («Code
    Geass: Lelouch of the Rebellion R2»), но не другое слово («Война
    миров», «Люпен III» — уже другой сериал). Знаки внутри названия — любые («Голый
    пистолет 2 1/2: Запах страха» — это «Голый пистолет 2 1/2. Запах страха» TMDb),
    точки сценового имени — пробелы («War.of.the.Worlds» — не «War»)."""
    patterns = []
    for n in dict.fromkeys([title.title, title.original, *title.names, *title.romaji]):
        words = re.findall(r"\w+", _fold(n))
        if words:
            patterns.append(re.compile(_NAME_START + r"\W*".join(map(re.escape, words))))
    if not patterns:
        return True
    tails = [words for _, words in _season_tails(title.names, title.seasons)]
    texts = [_fold(str(item.get(k) or "")) for k in ("title", "name", "originalname")]
    for text in texts:
        for p in patterns:
            for m in p.finditer(text):
                rest = re.sub(r"^[._](?=\w)", " ", text[m.end():]).lstrip()
                if not rest or not rest[0].isalnum() or _AFTER_NAME.match(rest):
                    return True
                after = _name_words(rest)
                if any(after[:len(words)] == words for words in tails):
                    return True
    return False


_TZ = "{http://torznab.com/schemas/2015/feed}"


def _torznab(source: dict, title: Title, log=None) -> list[Release]:
    base = str(source["url"]).rstrip("/")
    out, failed = [], []
    names = title.names[:4]
    for name in names:
        params = {"t": "search", "q": name}
        if source.get("apikey"):
            params["apikey"] = source["apikey"]
        try:
            raw = net.get_bytes(f"{base}?{urllib.parse.urlencode(params)}", timeout=40)
            root = ET.fromstring(raw)
        except (net.NetError, ET.ParseError) as e:
            failed.append(e)
            if log:
                log(f"⚠ Поиск: {base}: не ответил по «{name}»: {e}")
            continue
        for it in root.iter("item"):
            attrs = {a.get("name"): a.get("value") for a in it.iter(f"{_TZ}attr")}
            magnet = attrs.get("magneturl") or ""
            h = (attrs.get("infohash") or infohash(magnet)).lower()
            if not h:
                continue
            text = it.findtext("title") or ""
            parsed = parse_title(text)
            year = _YEAR.search(text)
            out.append(Release(
                hash=h, title=text, magnet=magnet or f"magnet:?xt=urn:btih:{h}",
                size=_int(it.findtext("size") or attrs.get("size")),
                seeds=_int(attrs.get("seeders")), peers=_int(attrs.get("peers")),
                updated=it.findtext("pubDate") or "", quality=parsed.get("quality", 0),
                hdr=parsed["hdr"], dv=parsed["dv"], dv_only=parsed["dv_only"],
                codec=parsed["codec"], source=parsed["source"], seasons=parsed.get("seasons", []), year=int(year.group(1)) if year else None,
                trackers=[[it.findtext("jackettindexer") or source.get("name") or "torznab",
                           it.findtext("comments") or ""]],
                episodes=parsed.get("episodes", []), pack=parsed.get("pack", False)))
    if failed and len(failed) == len(names):
        raise net.NetError(f"не ответил: {failed[0]}")
    return out


TORRENTIO_SITES = "rutracker,rutor"
TORRENTIO_SEASONS = 8               # сезонов за поиск: запрос на каждый
_TIO_SEEDS = re.compile(r"👤\s*(\d+)")
_TIO_SIZE = re.compile(r"💾\s*([\d.]+)\s*([KMGT]B)")
_TIO_SITE = re.compile(r"⚙️?\s*(\w+)")
_UNITS = {"KB": 1024, "MB": 1024 ** 2, "GB": 1024 ** 3, "TB": 1024 ** 4}


def _torrentio(source: dict, title: Title, log=None, seasons=()) -> list[Release]:
    """Раздачи rutracker и rutor из Torrentio: он отвечает по номеру IMDb — фильм или первая
    серия сезона, — а раздача в ответе целиком (хеш, название, сиды, трекеры).

    Что внутри и сколько весит раздача, он не говорит, только размер нужного файла:
    размер — по нему и числу серий, примерный (`approx`). Страницы раздачи тоже нет.
    К номеру бывают привязаны чужие тайтлы («Золотая дюна» к «Дюне») — отсеиваются по
    названию. Сезоны: выбранные (`seasons`) — первыми, всего не больше
    `TORRENTIO_SEASONS`."""
    if not title.imdb:
        return []
    base = f"{str(source['url']).rstrip('/')}/providers={TORRENTIO_SITES}/stream"
    if title.kind == library.MOVIE:
        pages = [(None, f"{base}/movie/{title.imdb}.json")]
    else:
        numbers = sorted((s.number for s in title.seasons),
                         key=lambda n: (n not in seasons, -n))[:TORRENTIO_SEASONS]
        pages = [(n, f"{base}/series/{title.imdb}:{n}:1.json") for n in numbers]

    def ask(page):
        try:
            return net.get_json(page[1], timeout=15) or {}
        except net.NetError as e:
            return e

    out: dict[str, Release] = {}
    if not pages:
        return []
    with ThreadPoolExecutor(max_workers=4) as pool:
        answers = list(pool.map(ask, pages))
    failed = [a for a in answers if isinstance(a, net.NetError)]
    if len(failed) == len(pages):
        raise failed[0]
    for (number, _), data in zip(pages, answers):
        for it in _list(data.get("streams")) if isinstance(data, dict) else []:
            about = str(it.get("title") or "") if isinstance(it, dict) else ""
            text, h = about.split("\n")[0].strip(), str(it.get("infoHash") or "").lower() if about else ""
            if not _HASH.fullmatch(h) or h in out or not _mentions(text, title):
                continue
            parsed, year = parse_title(text), _YEAR.search(text)
            seeds, site, size = (rx.search(about) for rx in (_TIO_SEEDS, _TIO_SITE, _TIO_SIZE))
            trackers = [str(x)[8:] for x in _list(it.get("sources")) if str(x).startswith("tracker:")]
            rel = Release(
                hash=h, title=text, magnet=swarm.with_trackers(f"magnet:?xt=urn:btih:{h}", trackers[:5]),
                seeds=int(seeds.group(1)) if seeds else 0, quality=parsed.get("quality", 0),
                hdr=parsed["hdr"], dv=parsed["dv"], dv_only=parsed["dv_only"], codec=parsed["codec"],
                source=parsed["source"], year=int(year.group(1)) if year else None, approx=True,
                seasons=(parsed.get("seasons", []) or ([number] if number and not release_season(
                    text, title) and len(title.seasons) > 1 else [])),
                trackers=[[site.group(1).lower() if site else "torrentio", ""]],
                episodes=parsed.get("episodes", []), part=parsed.get("part", 0),
                pack=parsed.get("pack", False))
            if size:
                files = episode_count(rel, title) if title.kind == library.TV else 1
                rel.size = int(float(size.group(1)) * _UNITS[size.group(2)]) * max(files, 1)
            out[h] = rel
    return list(out.values())


def _mentions(text: str, title: Title) -> bool:
    """В названии раздачи есть название тайтла — целиком, словами, где угодно («Трилогия
    "Голый пистолет" / Trilogy "The Naked Gun"»); у зарубежного — и латинское. Или раздача
    так и начинается («Черная Гадюка / The Black Adder», а в TMDb — «Blackadder»)."""
    plain = _plain(text)
    return _named({"title": text}, title) or (
        not _other_title({"title": text}, title)
        and any(n.strip() and n in plain for n in map(_plain, [title.title, *title.names])))


_KNABEN_CATEGORY = {library.TV: 2_000_000, library.MOVIE: 3_000_000}


def _knaben_names(title: Title) -> list[str]:
    """Два названия для Knaben: не русские, латиница — вперёд (английское и ромадзи
    находят больше, чем иероглифы)."""
    return sorted((n for n in title.names if not _CYRILLIC.search(n)),
                  key=lambda n: (_foreign_script(n), not _LATIN.search(n)))[:2]


def asked_names(title: Title, english: bool = False) -> list[str]:
    """Названия, по которым поиск спрашивает источники: jac.red (`_jacred_queries`) и, с
    галкой «и английские», Knaben. Остальные названия тайтла — только в подсказке."""
    names = [n for q in _jacred_queries(title) for n in (q["search"], q.get("altname")) if n]
    return list(dict.fromkeys(names + (_knaben_names(title) if english else [])))


def _knaben(source: dict, title: Title, log=None) -> list[Release]:
    """Knaben — поиск по The Pirate Bay, 1337x, Nyaa и др.: в основном английские
    раздачи. Русские названия не спрашиваем: русские трекеры — у jac.red."""
    url = str(source.get("url") or KNABEN["url"])
    cat = _KNABEN_CATEGORY[title.kind]
    out = []
    names = _knaben_names(title)
    failed = []
    for name in names:
        try:
            data = net.post_json(url, {"search_type": "100%", "search_field": "title",
                                       "query": name, "order_by": "seeders",
                                       "order_direction": "desc", "size": 300,
                                       "hide_unsafe": True, "hide_xxx": True}, timeout=30)
        except net.NetError as e:
            failed.append((name, e))
            continue
        for it in data.get("hits", []) if isinstance(data, dict) else []:
            # Категории: 2xxxxxx — сериалы, 3xxxxxx — фильмы, остальное (музыка…) мимо.
            cats = [int(c) for c in it.get("categoryId") or [] if str(c).isdigit()]
            if cats and not any(cat <= c < cat + 1_000_000 for c in cats):
                continue
            magnet = str(it.get("magnetUrl") or "")
            h = str(it.get("hash") or "").lower() or infohash(magnet)
            if not h:
                continue
            text = str(it.get("title") or "")
            parsed = parse_title(text)
            year = _YEAR.search(text)
            out.append(Release(
                hash=h, title=text, magnet=magnet or f"magnet:?xt=urn:btih:{h}",
                size=_int(it.get("bytes")), seeds=_int(it.get("seeders")),
                peers=_int(it.get("peers")), updated=str(it.get("date") or ""),
                quality=parsed.get("quality", 0),
                hdr=parsed["hdr"], dv=parsed["dv"], dv_only=parsed["dv_only"],
                codec=parsed["codec"], source=parsed["source"], seasons=parsed.get("seasons", []), year=int(year.group(1)) if year else None,
                trackers=[[str(it.get("tracker") or "Knaben"), str(it.get("details") or "")]],
                episodes=parsed.get("episodes", []), pack=parsed.get("pack", False)))
    if failed and len(failed) == len(names):
        raise failed[0][1]
    for name, e in failed:
        if log:
            log(f"⚠ Поиск: Knaben: не ответил по «{name}»: {e}")
    return out


def _fix_1337x(rel: Release) -> None:
    """Размер с 1337x (его раздачи отдаёт Knaben — сам и через зеркала jac.red) — «9.5 GB» со
    страницы, прочитанные как 9.5 миллиарда байт: до десятых и на 7% меньше настоящего. Без
    поправки такая запись расходится размером с тем же хешем на rutor и rutracker, и
    `group` принимает их раздачу за обновлённую со старым magnet."""
    if not rel.size or not any("1337x" in f"{name} {url}".lower() for name, url in rel.trackers):
        return
    gb = rel.size > 990 * 10 ** 6
    rel.size = int(rel.size * (1024 ** 3 / 10 ** 9 if gb else 1024 ** 2 / 10 ** 6))
    rel.approx = True


TWIN_MIN_SIZE = 100 * 1024 ** 2


def _same_size(a: Release, b: Release) -> bool:
    """Трекеры пишут размер по-разному: одна и та же раздача — 32.01 ГБ на rutracker и
    31.67 на bitru. До 3% — тот же размер; прежняя версия обновлённой — заметно другой."""
    return (not a.size or not b.size or a.approx or b.approx
            or abs(a.size - b.size) <= max(a.size, b.size) * 0.03)


def group(items: list[Release], live=None) -> list[Release]:
    """Одна раздача — одна карточка: трекеры списком, сиды — наибольшие.

    Один хеш — один и тот же набор файлов, а значит, и размер. Разные размеры при
    одном хеше — трекер обновил раздачу (название и размер новые), а источник знает
    magnet прежней версии: так jac.red держит раздачи kinozal. Такую запись (более
    свежую) не склеиваем — она отдельной строкой, с пометкой: скачается старая версия.

    Потом — двойники (`_merge_twins`); `live(cards)` перед этим отмечает живые и
    мёртвые ссылки (`check_alive`), чтобы главной в карточке стала живая.
    """
    by_hash: dict[str, Release] = {}
    stale: list[Release] = []
    for r in items:
        if not r.site_seeds and r.trackers:
            r.site_seeds = {r.trackers[0][0]: [r.seeds, r.seeds_at, False]}
        g = by_hash.get(r.hash)
        if g is None:
            by_hash[r.hash] = r
            continue
        if not _same_size(g, r):
            old, new = (g, r) if g.updated <= r.updated else (r, g)
            new.stale = True
            by_hash[r.hash] = old
            stale.append(new)
            continue
        if r.seeds > g.seeds:
            # Дата — от той же записи, что и число: «57» с nnm-club из февраля не станет
            # августовским оттого, что bitru обходили в августе.
            g.seeds, g.peers, g.seeds_at = r.seeds, max(g.peers, r.peers), r.seeds_at
        for site, value in r.site_seeds.items():
            if value[0] > g.site_seeds.get(site, [-1])[0]:
                g.site_seeds[site] = list(value)
        # Хеш тот же — толпа одна: трекеры всех сайтов в одну ссылку, больше участников.
        g.magnet = swarm.with_trackers(g.magnet, swarm.trackers_of(r.magnet))
        _absorb(g, r)
    cards = list(by_hash.values()) + stale
    if live is not None:
        live(cards)
    return _merge_twins(cards)


def _absorb(g: Release, r: Release) -> None:
    """Описание раздачи из второй записи о ней — в первую."""
    # Трекер — один раз, даже если раздача лежит у него в двух темах.
    for tr in r.trackers:
        have = next((x for x in g.trackers if x[0] == tr[0]), None)
        if have is None:
            g.trackers.append(tr)
        elif not have[1]:
            have[1] = tr[1]             # Torrentio страницы раздачи не знает
    g.updated = max(g.updated, r.updated)
    if r.size and (not g.size or g.approx and not r.approx):
        g.size, g.approx = r.size, r.approx
    g.quality = g.quality or r.quality
    if r.quality > g.quality and r.quality in QUALITIES:
        g.quality = r.quality
    # «Только Dolby Vision» — пока ни один трекер не назвал рядом HDR10.
    if r.dv:
        g.dv_only = r.dv_only and (g.dv_only or not g.dv)
    g.hdr, g.dv = g.hdr or r.hdr, g.dv or r.dv
    g.codec = g.codec or r.codec
    g.source = g.source or r.source
    g.cinema = g.cinema or r.cinema     # «звук с TS» пишут не все трекеры
    g.voices += [v for v in r.voices if v not in g.voices]
    g.seasons = sorted(set(g.seasons) | set(r.seasons))
    g.types += [t for t in r.types if t not in g.types]
    g.year = g.year or r.year
    g.episodes = g.episodes or r.episodes
    g.pack = g.pack or r.pack
    # Название — самое подробное: у rutracker в нём и сезон, и озвучки.
    if len(r.title) > len(g.title):
        g.title = r.title


def _same_content(a: Release, b: Release) -> bool:
    """Размер у jac.red — из надписи на странице трекера («3.90 GB»), до сотых гигабайта:
    так он совпадает и у разных раздач (1-й сезон HDRip и одна серия 4-го — обе по 3.90).
    Поэтому двойник — ещё и то же содержание: у сериала — те же сезоны (и серии, если
    они названы), у раздачи без сезона — фильм того же года. Серии без сезона в
    названии («Настоящий детектив (Паутина любви)» — русский сериал, по 0.50 ГБ каждая)
    не склеиваются: что внутри, не понять. Качество — то же, озвучка — хоть одна общая,
    если они известны у обеих."""
    if a.quality and b.quality and a.quality != b.quality:
        return False
    va, vb = {v.casefold() for v in a.voices}, {v.casefold() for v in b.voices}
    if va and vb and not va & vb:
        return False
    if a.seasons or b.seasons:
        if set(a.seasons) != set(b.seasons):
            return False
        return not (a.episodes or b.episodes) or a.episodes[:2] == b.episodes[:2]
    return (bool(a.year) and a.year == b.year
            and not set(a.types + b.types) & (TV_TYPES - MOVIE_TYPES))


def _merge_twins(cards: list[Release]) -> list[Release]:
    """Двойники — те же файлы под другим хешем: тот же размер и то же содержание
    (`_same_content`). Так бывает, когда раздачу перезалили, а у источника остался
    прежний magnet, или трекер завёл свой торрент на те же файлы.

    Это разные толпы — сложить их сиды BitTorrent не умеет, — но раздача для вас одна:
    одна карточка, ссылки на все сайты, одна кнопка. Главная — живая и с сидами
    побольше, остальные хеши — в `alts`: «Скачать» пускает их наперегонки
    (autopilot). Запись со старым magnet (`stale`) даёт карточке только ссылку на сайт."""
    buckets: dict[int, list[Release]] = {}
    order: list[Release] = []
    for c in cards:
        if c.size < TWIN_MIN_SIZE or c.approx:
            order.append(c)
            continue
        bucket = buckets.setdefault(c.size, [])
        if not bucket:
            order.append(c)
        bucket.append(c)
    out = []
    for c in order:
        members = buckets.get(c.size) if c.size >= TWIN_MIN_SIZE and not c.approx else None
        if not members or len(members) == 1:
            out.append(c)
            continue
        # Один размер — ещё не одна раздача: делим по содержанию.
        sets: list[list[Release]] = []
        for m in members:
            twins = next((t for t in sets if all(_same_content(m, x) for x in t)), None)
            if twins is None:
                sets.append([m])
            else:
                twins.append(m)
        for twins in sets:
            twins.sort(key=lambda m: m.updated, reverse=True)
            twins.sort(key=lambda m: (m.stale, m.dead, not m.alive, -m.seeds))
            head = twins[0]
            known = {head.hash} | {a["hash"] for a in head.alts}
            for m in twins[1:]:
                _absorb(head, m)
                if m.stale:
                    continue
                for alt in [{"hash": m.hash, "magnet": m.magnet, "dead": m.dead}] + m.alts:
                    if alt["hash"] not in known:
                        known.add(alt["hash"])
                        head.alts.append(alt)
            out.append(head)
    return out


# Закрытые трекеры: открытые их раздачи почти не видят, зато многие из них — те же
# торренты, что на rutracker (kinozal и nnm-club перезаливают его раздачи).
_CLOSED = {"rutracker", "kinozal", "nnmclub"}


def _check_order(cards: list[Release], seasons=()) -> list[Release]:
    """Кого спрашивать первыми: раздачи выбранных сезонов, потом — по сидам."""
    wanted = set(seasons)
    return sorted(cards, key=lambda c: (bool(wanted and c.seasons and not wanted & set(c.seasons)),
                                        -c.seeds))


def _closed(order: list[Release]) -> list[str]:
    """Хеши раздач rutracker (и закрытых сайтов, что делят с ним торренты)."""
    return [c.hash for c in order if {tr[0] for tr in c.trackers} & _CLOSED or "t-ru.org" in c.magnet]


def _warm(rels: list[Release], seasons=()) -> None:
    """Заранее, пока jac.red отвечает на остальные запросы: rutracker и nnm-club — самые
    долгие проверки (2–3,5 с), `check_alive` потом возьмёт их ответы из кэша `swarm`.
    Открытые трекеры — нет: opentor после пары пакетов замолкает, его спрашивают один
    раз, в `check_alive`, раздачами rutor вперёд."""
    order = _check_order(rels, seasons)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            asking_nnm = pool.submit(swarm.nnm, [r.hash for r in order])
            swarm.rutracker(_closed(order))
            asking_nnm.result()
    except Exception:  # noqa: BLE001 — проверка заранее не обязательна: check_alive спросит сам
        pass


def check_alive(cards: list[Release], seasons=()) -> None:
    """Живы ли ссылки — у самих трекеров (`swarm`), а не по памяти источника.

    Сиды считаются по каждому сайту карточки (`site_seeds`), потом берётся наибольшее:
    - rutor — у его трекера opentor, nnm-club — у его трекера: их сегодняшнее число
      заменяет число источника, и большее, и меньшее;
    - rutracker числа сидов не говорит, но участников (до 30) — да, а сидов не бывает
      больше, чем участников: его число в источнике, большее их, — устаревшее;
    - kinozal и прочие — как в источнике;
    - открытые трекеры видят сидов всех сайтов сразу: их число, если оно больше.

    Мёртвая — когда каждый сайт карточки проверен и сказал «нет»: rutracker хеша не
    знает или участников ноль, nnm-club не знает или сидов ноль, у opentor ноль, — и
    открытые трекеры сидов не видят. Сайт, который не проверить (kinozal), мёртвой
    карточку не делает: там могут и раздавать.

    `seasons` — выбранные сезоны: их раздачи спрашиваются первыми (участников rutracker
    программа узнаёт не у всех, см. `swarm.RUTRACKER_COUNT`)."""
    order = _check_order(cards, seasons)
    everything = [c.hash for c in order]
    rutor = [c.hash for c in order if any(tr[0] == "rutor" for tr in c.trackers)]
    closed = _closed(order)
    # Все вопросы разом. Раздачи rutor — первыми: opentor спрашивается об одной пачке.
    with ThreadPoolExecutor(max_workers=3) as pool:
        scraping = pool.submit(swarm.scrape, rutor + everything)
        asking_nnm = pool.submit(swarm.nnm, everything)
        known = swarm.rutracker(closed)
        answers, on_nnm = scraping.result(), asking_nnm.result()
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for c in cards:
        got, rt = answers.get(c.hash, {}), known.get(c.hash)
        n = max(got.values(), default=None)
        nn = on_nnm.get(c.hash) if c.hash in on_nnm else -1      # -1 — nnm-club не ответил
        sites = ({k: list(v) for k, v in c.site_seeds.items()}
                 or {(c.trackers[0][0] if c.trackers else ""): [c.seeds, c.seeds_at, False]})
        if swarm.RUTOR in got and any(tr[0] == "rutor" for tr in c.trackers):
            sites["rutor"] = [got[swarm.RUTOR], now, True]
        if nn is not None and nn >= 0:
            sites["nnmclub"] = [nn, now, True]
        c.rutracker_peers = peers = rt.peers if rt is not None and rt.known else None
        if "rutracker" in sites and peers is not None                 and peers < min(sites["rutracker"][0], swarm.RUTRACKER_PEERS):
            sites["rutracker"] = [peers, now, False]
        gone = {"rutracker": rt is not None and (not rt.known or peers == 0),
                "nnmclub": nn is None or nn == 0,
                "rutor": got.get(swarm.RUTOR) == 0}
        for site in sites:
            if gone.get(site):
                sites[site] = [0, now, True]          # трекер раздачи не знает — сидов там нет
        c.site_seeds = sites
        c.seeds, c.seeds_at, c.seeds_live = max(sites.values(), key=lambda v: (v[0], v[2]))
        if n is not None and n > c.seeds:
            c.seeds, c.seeds_at, c.seeds_live = n, now, True
        c.alive = bool(n) or bool(nn and nn > 0) or (rt is not None and rt.known and peers != 0)
        mine = {tr[0] for tr in c.trackers}
        c.dead = not c.alive and bool(mine) and all(gone.get(site, False) for site in mine)
        # «Мёртвая» — и та, что трекер знает, просто раздающих сейчас нет: они ещё могут
        # вернуться. А забытый хеш (тему перезалили) не вернётся.
        unknown = {"rutracker": rt is not None and not rt.known, "nnmclub": nn is None}
        c.lost = c.dead and all(unknown.get(site, False) for site in mine)


ANILIBERTY_API = "https://aniliberty.top/api/v1/anime/releases/"
_ALIAS = re.compile(r"/anime/releases/release/([\w-]+)")
_ANILIBERTY_CACHE: dict[str, tuple[float, list]] = {}
_ANILIBERTY_LOCK = threading.Lock()


def _aniliberty_torrents(alias: str) -> list[dict]:
    """Торренты страницы AniLiberty сейчас — их API, без ключа. Не ответил — []."""
    with _ANILIBERTY_LOCK:
        cached = _ANILIBERTY_CACHE.get(alias)
    if cached and time.monotonic() - cached[0] < swarm.CACHE:
        return cached[1]
    try:
        data = net.get_json(ANILIBERTY_API + urllib.parse.quote(alias), timeout=10)
    except net.NetError:
        return []
    torrents = data.get("torrents") if isinstance(data, dict) else None
    torrents = [t for t in torrents or [] if isinstance(t, dict) and t.get("hash")]
    with _ANILIBERTY_LOCK:
        _ANILIBERTY_CACHE[alias] = (time.monotonic(), torrents)
    return torrents


def _aniliberty_range(torrent: dict) -> tuple[int, int] | None:
    m = re.match(r"\s*(\d{1,4})(?:\s*[-–]\s*(\d{1,4}))?", str(torrent.get("description") or ""))
    return (int(m.group(1)), int(m.group(2) or m.group(1))) if m else None


def _aniliberty_match(rel: Release, torrents: list[dict]) -> dict | None:
    """Текущий торрент той же раздачи. Её хеш среди нынешних — она и есть (сиды
    обновятся). Иначе — новая версия: качество, кодек и источник те же, серии — с той же
    первой и не меньше, из таких — где серий больше, потом где сидов больше. На странице
    бывают и другие торренты: у «high-school-dxd» — ТВ «1-12» и OVA «1-2 (OVA)». Поэтому
    без разобранных серий раздачи и для торрента не с простым диапазоном серий («1-13»)
    версия не ищется — иначе OVA подменилась бы ТВ-сезоном."""
    same = next((t for t in torrents if str(t["hash"]).lower() == rel.hash), None)
    if same is not None or not rel.episodes:
        return same
    best, key = None, None
    for t in torrents:
        if not re.fullmatch(r"\s*\d{1,4}(?:\s*[-–]\s*\d{1,4})?\s*", str(t.get("description") or "")):
            continue
        span = _aniliberty_range(t)
        quality = re.match(r"\d+", str((t.get("quality") or {}).get("value") or ""))
        codec = str((t.get("codec") or {}).get("label") or "").upper()
        source = source_of(str((t.get("type") or {}).get("value") or ""))
        if (span is None or not quality or int(quality.group(0)) != rel.quality
                or (rel.codec and codec != rel.codec) or (rel.source and source and source != rel.source)):
            continue
        if span[0] != rel.episodes[0] or span[1] < rel.episodes[1]:
            continue
        k = (span[1], int(t.get("seeders") or 0))
        if key is None or k > key:
            best, key = t, k
    return best


def aniliberty_current(rels: list[Release]) -> None:
    """Раздачи AniLiberty — в их нынешней версии. AniLiberty заменяет торрент с каждой
    новой серией, а источник помнит тот, что застал: «Доктор Стоун: Научное будущее.
    Часть 3 / … / [1-12]» от апреля с его сидами, хотя на странице давно «1-13» и
    49 сидов. Страница раздачи — у AniLiberty в API: оттуда хеш, серии, размер и сиды
    торрента с тем же качеством, кодеком и источником. Трекеры в magnet — от прежнего
    (у magnet из API их нет). Не ответил — раздача как была."""
    by_alias: dict[str, list[Release]] = {}
    for r in rels:
        for site, url in r.trackers:
            m = _ALIAS.search(url or "") if site == "aniliberty" else None
            if m:
                by_alias.setdefault(m.group(1), []).append(r)
                break
    if not by_alias:
        return
    with ThreadPoolExecutor(max_workers=4) as pool:
        answers = dict(zip(by_alias, pool.map(_aniliberty_torrents, by_alias)))
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for alias, cards in by_alias.items():
        for r in cards:
            t = _aniliberty_match(r, answers[alias])
            if t is None:
                continue
            new = str(t["hash"]).lower()
            if new != r.hash:
                span = _aniliberty_range(t)
                trs = urllib.parse.parse_qs(urllib.parse.urlsplit(r.magnet).query).get("tr", [])
                r.hash = new
                r.magnet = (f"magnet:?xt=urn:btih:{new}&dn=" + urllib.parse.quote(str(t.get("label") or ""))
                            + "".join("&tr=" + urllib.parse.quote(tr, safe="") for tr in trs))
                b = None
                for b in _BRACKET_EPISODES.finditer(r.title):
                    pass
                if b is not None:
                    r.title = r.title[:b.start()] + f"[{span[0]}-{span[1]}]" + r.title[b.end():]
                r.episodes = [span[0], span[1], 0]
                r.size = int(t.get("size") or r.size)
                r.updated = str(t.get("updated_at") or r.updated)
                r.trackers = [[site, re.sub(r"hash=[0-9A-Za-z]+", f"hash={new}", url)
                               if site == "aniliberty" else url] for site, url in r.trackers]
            r.seeds, r.peers = int(t.get("seeders") or 0), int(t.get("leechers") or 0)
            r.seeds_at, r.seeds_live = now, True
            r.site_seeds = {"aniliberty": [r.seeds, now, True]}


def hashes(rel: Release) -> set[str]:
    """Все хеши карточки: главный и двойники."""
    return {rel.hash} | {a["hash"] for a in rel.alts}


def alternatives(rel: Release) -> list[dict]:
    """Двойники для гонки (autopilot): живые; если мертва вся карточка — все."""
    alive = [a for a in rel.alts if not a.get("dead")]
    return [{"hash": a["hash"], "magnet": a["magnet"]}
            for a in (rel.alts if rel.dead else alive)]


def source_name(source: dict) -> str:
    """Источник для надписи: сайт без «www.» («jacred.su»), Knaben — по имени."""
    if source.get("type") in ("knaben", "torrentio"):
        return str(source["type"]).capitalize()
    url = str(source.get("url") or "")
    host = urllib.parse.urlsplit(url).hostname or url
    return str(source.get("name") or host.removeprefix("www."))


def unanswered_text(names: list[str]) -> str:
    """«jacred.su не ответил», «jacred.su, Knaben не ответили»; никого — пусто."""
    names = list(dict.fromkeys(names))
    if not names:
        return ""
    return ", ".join(names) + (" не ответили" if len(names) > 1 else " не ответил")


# Источник, который не ответил вовсе, → до какого времени его не спрашивать.
DOWN_FOR = 300
_down: dict[str, float] = {}


def find(title: Title, sources=None, log=None, seasons=(), failed=None) -> list[Release]:
    """Все раздачи со всех источников, склеенные. Источник, который не ответил, — в журнал
    и, если передан список `failed`, туда его имя (`source_name`): страница скажет, чьих
    раздач в выдаче нет, а не «ничего не подходит».

    Без явного списка — источники из файла и, если стоит галка «и английские»,
    Knaben. Источники опрашиваются разом — общее ожидание по самому медленному.
    `seasons` — выбранные сезоны: живость их раздач проверяется первой.
    """
    log = log or (lambda text: None)
    if sources is None:
        sources = all_sources() + ([KNABEN] if load_prefs().english else [])
    readers = {"jacred": _jacred, "torznab": _torznab, "knaben": _knaben, "torrentio": _torrentio}
    # jac.red отвечает по запросу за раз — пока идут следующие, уже найденное проверяется
    # у rutracker и nnm-club (`_warm`) одним потоком. Найденное, пока он занят, копится и
    # идёт одной порцией: rutracker отвечает около секунды и на одну раздачу, и на сорок.
    # jac.red закончил — новых порций нет: остаток спросит check_alive, разом со всеми.
    warming = ThreadPoolExecutor(max_workers=1)
    asked: set[str] = set()
    pending: list[Release] = []
    state = {"busy": False, "done": False}
    lock = threading.Lock()

    def drain() -> None:
        while True:
            with lock:
                if state["done"] or not pending:
                    state["busy"] = False
                    return
                batch = pending[:]
                pending.clear()
            _warm(batch, seasons)

    def warm(found: list[Release]) -> None:
        with lock:
            fresh = [r for r in found if r.hash not in asked and fits(r, title)]
            asked.update(r.hash for r in fresh)
            pending.extend(fresh)
            if state["busy"] or state["done"] or not fresh:
                return
            state["busy"] = True
        warming.submit(drain)

    def read(source: dict) -> list[Release] | None:
        """Раздачи источника; не ответил — None. Тот, что только что молчал, ещё `DOWN_FOR`
        секунд не спрашивается: каждый поиск ждал бы его таймаут."""
        url = str(source.get("url"))
        if time.monotonic() < _down.get(url, 0):
            log(f"⚠ Поиск: {url}: недавно не отвечал - пока пропускаю")
            return None
        try:
            if source["type"] == "jacred":
                return _jacred(source, title, log, on_found=warm)
            if source["type"] == "torrentio":
                return _torrentio(source, title, log, seasons)
            return readers[source["type"]](source, title, log)
        except (net.NetError, OSError) as e:
            if getattr(e, "code", None) is None:
                _down[url] = time.monotonic() + DOWN_FOR
            log(f"⚠ Поиск: {url}: {e}")
            return None
        except Exception as e:  # noqa: BLE001 — кривой ответ одного источника не роняет остальных
            log(f"⚠ Поиск: {url}: ответ не разобран: {type(e).__name__}: {e}")
            return None

    queried = [s for s in sources if s.get("type") in readers]
    with ThreadPoolExecutor(max_workers=max(1, len(sources))) as pool:
        parts = list(pool.map(read, queried))
    with lock:
        state["done"] = True
    warming.shutdown(wait=True)     # начатую порцию — дождаться: иначе check_alive спросил бы
                                    # о тех же хешах ещё раз
    if failed is not None:
        failed.extend(source_name(s) for s, part in zip(queried, parts) if part is None)
    # Хеш не из сорока hex-знаков (кривая запись источника) трекерам не послать и не скачать.
    items = [r for part in parts if part for r in part if _HASH.fullmatch(r.hash)]
    aniliberty_current(items)
    for r in items:
        _fix_1337x(r)
        r.cinema = from_cinema(r.title)
        r.seeds_at = r.seeds_at or r.updated
        if title.kind == library.TV and not r.seasons:
            n = release_season(r.title, title)
            r.seasons = [n] if n else _part_season(r, title)
    # Живость — только у подходящих тайтлу (тип, год): остальные jac.red нашёл по
    # созвучию, их не покажут.
    out = drop_old_versions(
        group(items, live=lambda cards: check_alive([c for c in cards if fits(c, title)], seasons)))
    for r in out:
        count_in_season(r, title)
        r.hi10 = hi10_of(r.title)
    mark_reencodes(out, title)
    return out


# Настоящий WEB-DL в HEVC/AV1 с поправкой на кодек (`CODEC_FACTOR`) весит примерно как
# WEB-DL в AVC; легче этой доли от него — пережат.
REENCODE_SHARE = 0.5


def mark_reencodes(rels: list[Release], title: Title) -> None:
    """«WEB-DL» в HEVC или AV1, который с поправкой на кодек вдвое легче WEB-DL в AVC
    того же качества и сезонов (на серию), — пережатый: источник — WEBRip, и при равных
    прочих AVC выше. Так AniLiberty подписывает WEB-DL и свой HEVC: поток сервиса в AVC —
    11.7 ГБ на сезон, их HEVC — 2.5 ГБ (с поправкой — около 4).

    Мерка — самый лёгкий AVC: серии в названии бывают разобраны неточно («10 из 10» —
    одна серия), и ошибка тогда только снимает пометку, а не ставит лишнюю — настоящему
    WEB-DL в HEVC (Netflix с HDR) она ни к чему."""
    def per_episode(r: Release) -> float:
        n = episode_count(r, title)
        return r.size / n if n and r.size else 0.0

    def key(r: Release) -> tuple:
        return r.quality, tuple(sorted(r.seasons))

    avc: dict[tuple, float] = {}
    for r in rels:
        if r.source == WEBDL and r.codec == AVC and (size := per_episode(r)):
            avc[key(r)] = min(avc.get(key(r), size), size)
    for r in rels:
        factor, ref = CODEC_FACTOR.get(r.codec), avc.get(key(r))
        if (r.source == WEBDL and factor and ref and (size := per_episode(r))
                and size / factor < ref * REENCODE_SHARE):
            r.source, r.reencoded = WEBRIP, True


def _version_page(url: str) -> str:
    """Страница раздачи, у которой каждая версия — своя ссылка: у AniLiberty
    «…/release/cyberpunk-edgerunners-2?hash=…», страница одна."""
    return page_key(url)


def drop_old_versions(rels: list[Release]) -> list[Release]:
    """Без прежних версий раздачи, которая обновляется новым торрентом: AniLiberty
    выкладывает новый с каждой серией ([1], [1-2] … [1-10]), а jac.red помнит все — у
    старых остаются сиды тех, кто их скачал. Прежняя — с той же страницы, в том же
    качестве, кодеке и источнике, у неё серий меньше, чем у другой."""
    pages: dict[tuple, list[Release]] = {}
    for r in rels:
        if len(r.episodes) == 3:
            for url in {_version_page(u) for _, u in r.trackers if u}:
                key = (url, r.quality, r.codec, r.source, tuple(sorted(r.seasons)))
                pages.setdefault(key, []).append(r)
    old = {id(a) for same in pages.values() for a in same
           if any(b.episodes[0] <= a.episodes[0] and b.episodes[1] > a.episodes[1] for b in same)}
    return [r for r in rels if id(r) not in old]


def _part_episodes(rel: Release, season: Season | None) -> bool:
    """Серии части сезона — в нумерации всего сезона (`Season.parts`): «4 сезон: 3 часть:
    1-13 серии из 13» у сезона из частей 12 + 12 + 13 — серии 25-37 из 37. Часть — из
    названия («3 часть», «Part 2»), а без неё — по «из N»: «1-12 серии из 12» у сезона
    из 37 серий — первая часть такой длины, а не весь сезон. Номера дальше длины части —
    уже сквозные («13-24 из 37»), их не трогаем."""
    if season is None or len(season.parts) < 2:
        return False
    first, last, total = rel.episodes
    if total and total >= season.episodes:
        return False
    sizes = [n for n, _ in season.parts]
    if rel.part:
        part = rel.part
    elif total in sizes:
        part = sizes.index(total) + 1
    else:
        return False
    if not 0 < part <= len(sizes) or last > sizes[part - 1]:
        return False
    shift = sum(sizes[:part - 1])
    rel.episodes = [first + shift, last + shift, season.episodes]
    rel.shift, rel.shift_upto = shift, sizes[part - 1]
    return True


def _part_season(rel: Release, title: Title) -> list[int]:
    """Сезон раздачи части, где номера сезона нет, — по году части: «Доктор Стоун: Научное
    будущее. Часть 3 / 2026 / [1-12]» у AniLiberty — третья часть 4-го сезона, она и
    вышла в 2026. Подходит не один сезон — сезона нет."""
    if not rel.part or not rel.year:
        return []
    hits = [s.number for s in title.seasons
            if len(s.parts) >= rel.part and s.parts[rel.part - 1][1] == rel.year]
    return hits if len(hits) == 1 else []


def count_in_season(rel: Release, title: Title) -> None:
    """Серии раздачи — в счёт одного сезона, чтобы сравнивать с медиатекой.

    Сборник «1-3 сезоны: 1-49 из 72» у сериала 24 + 24 + 12 — это первая серия
    третьего сезона: [1, 1, 12]. Сквозной номер в раздаче одного сезона аниме
    («3 сезон: 49-53») — тоже в счёт этого сезона: [1, 5, 12]. «Из 10» в сборнике,
    где последний сезон — 10 серий, уже про него и не трогается.
    """
    if title.kind != library.TV or len(rel.episodes) != 3 or not rel.seasons:
        return
    first, last, total = rel.episodes
    seasons = sorted(rel.seasons)
    tail = title.season(seasons[-1])
    if len(seasons) == 1 and _part_episodes(rel, tail):
        return
    if tail is None or not tail.episodes or (total and total <= tail.episodes):
        return
    nb = title.numbering if title.numbering.spans else numbering.regular(
        [(s.number, s.episodes, s.year) for s in title.seasons])
    if len(seasons) > 1:
        pos = nb.from_absolute(last, start=seasons[0])
        if pos is None:
            return
        start = nb.from_absolute(first, start=seasons[0])
        first = start[1] if start and start[0] == seasons[-1] else 1
        # Последнего сезона в сборнике ещё нет: «0 из 12».
        rel.episodes = [first, pos[1] if pos[0] == seasons[-1] else 0, tail.episodes]
        return
    if not nb.grouped:
        return
    before = sum(s.episodes for s in title.seasons if 0 < s.number < seasons[0])
    if before < first and last - before <= tail.episodes:
        rel.episodes = [first - before, last - before, tail.episodes]
        return
    if last <= tail.episodes:
        return              # «[03x01-04 из 24]» — серии внутри сезона, «из 24» — весь ТВ-3
    # Нумерация как в TMDb — один сезон подряд: «1 сезон: 1-52 из 60», «S01E50».
    # Номера больше самого сезона — сквозные: раздача уходит в те сезоны трекеров,
    # где эти серии.
    start, end = nb.from_absolute(first), nb.from_absolute(last)
    if start is None or end is None:
        return
    rel.seasons = list(range(start[0], end[0] + 1))
    rel.episodes = [start[1] if start[0] == end[0] else 1, end[1], title.season(end[0]).episodes]


# --------------------------------------------------------------------------- #
# Фильтр и рекомендация
# --------------------------------------------------------------------------- #

def fits(rel: Release, title: Title, seasons=(), any_year: bool = False) -> bool:
    """Подходит ли раздача тайтлу: тип, год, выбранные сезоны."""
    wanted_types = TV_TYPES if title.kind == library.TV else MOVIE_TYPES
    if rel.types and not set(rel.types) & wanted_types:
        return False
    if not any_year and rel.year and title.year:
        years = {title.year}
        if title.kind == library.TV:
            # Год выбранных сезонов и сезонов внутри раздачи: сборник «S01-02»
            # трекеры подписывают годом последнего.
            inside = set(seasons) | set(rel.seasons)
            # Сезон из частей — и годы частей: третью часть 4-го сезона (2025) трекеры
            # подписывают 2026.
            inner = {y for s in title.seasons if not inside or s.number in inside
                     for y in [s.year, *(year for _, year in s.parts)] if y}
            # Сезон в названии не указан, а сезонов несколько — какой это, подскажет
            # только год: «[1-24] 2023» у аниме — первый сезон, а не третий (2026).
            years = inner if not rel.seasons and seasons and len(title.seasons) > 1 and inner \
                else years | inner
        if all(abs(rel.year - y) > 1 for y in years):
            return False
    if title.kind == library.TV and seasons and rel.seasons and not set(rel.seasons) & set(seasons):
        return False
    return True


DUB = "Дубляж"
# Дубляж любой студии — как его пишут трекеры: «ДБ (DEEP)» у kinozal, «| D, L |» у rutor,
# «Дублированный», «Dub». jac.red обычно и сам кладёт «Дубляж» в озвучки.
_DUB = re.compile(r"дубляж|дублир|\bдб\b|\bdub\b|\|\s*(?:[a-z]\s*,\s*)*d(?:\s*,\s*[a-z])*\s*\|", re.I)


RUS_VOICE = "Любая русская"
# Русский звук, а не только субтитры — для редких фильмов, где дубляжа может и не быть:
# озвучки из jac.red, сокращения трекеров (ДБ, ПМ, ЛМ, АП, MVO, «RUS(int)»), коды rutor
# «| D, P2, L1, A |». «Sub», «СТ» и «субтитры» — не озвучка.
_RUS_VOICE = re.compile(
    r"дубляж|дублир|многоголос|двухголос|одноголос|закадров|любительск|профессиональн|авторск"
    r"|\b(?:дб|пм|пд|мво|дво|лм|лд|лп|ло|ао|ап|mvo|dvo|avo|vo|dub)\b|rus\s*\(int\)", re.I)
_RUTOR_VOICES = re.compile(r"\|\s*(?:[DPLA]\d?\s*,\s*)*[DPLA]\d?\s*\|")


def has_voice(rel: Release, voice: str) -> bool:
    have = " ".join(rel.voices + [rel.title]).casefold().replace("ё", "е")
    if voice == DUB:
        # Полноценный: дубляж, записанный в кинотеатре, — ещё не он, чистый выйдет позже.
        return bool(_DUB.search(have)) and not rel.cinema
    if voice == RUS_VOICE:
        return bool(rel.voices or _RUS_VOICE.search(have) or _RUTOR_VOICES.search(rel.title))
    return voice.casefold().replace("ё", "е") in have


def _voice_rank(rel: Release, voices: list[str]) -> int:
    """Номер любимой озвучки в раздаче (меньше — лучше); нет ни одной — их число."""
    return next((i for i, v in enumerate(voices) if has_voice(rel, v)), len(voices))


def quality_of(rel: Release) -> int:
    """Кнопка качества, под которой раздача: в SD — и всё без пометки качества."""
    return rel.quality if rel.quality in QUALITIES[:-1] else QUALITIES[-1]


def picture_ok(rel: Release, prefs: Prefs) -> bool:
    """HDR и Dolby Vision — только с галками. Гибрид HDR10 + DV годится под любую
    из двух; «только Dolby Vision» (без слоя HDR) — только под DV."""
    if not rel.hdr:
        return True
    if rel.dv and prefs.dv:
        return True
    return prefs.hdr and not rel.dv_only


def _picture_rank(rel: Release, prefs: Prefs) -> int:
    if rel.dv and prefs.dv:
        return 0
    return 1 if rel.hdr and prefs.hdr else 2


# Раздача одних спецвыпусков: «[OVA] [4 из 4]», «Show OVA (2 серии из 2)», «(OBA)» у
# rutracker (латиницей), «[Special]», «[Movie]» — и ни ТВ, ни сезона в названии:
# «[TV+Special]», «[ТВ-2] [TV + OVA, 12 + 1]», «1-2 сезоны + OVA» — сезоны со спецвыпусками.
_SPECIALS = re.compile(
    r"(?i)(?<![^\W_])(?:ovas?|ова|oad|оад)(?![^\W_])|\((?:oba|ова)\)"
    r"|\[\s*(?:special|sp|movie)s?\s*\]")
_TV_OR_SEASON = re.compile(r"(?i)(?<![^\W_])(?:tv|тв)(?![^\W_])|сезон|season")


def specials_only(rel: Release) -> bool:
    """В раздаче только спецвыпуски (OVA, фильмы) — серий ни одного сезона в ней нет."""
    return bool(_SPECIALS.search(rel.title)) and not _TV_OR_SEASON.search(rel.title)


def off_season(rel: Release, title: Title, seasons=()) -> bool:
    """Раздача спецвыпусков без сезона под выбранным сезоном: видна по году, но «4 из
    4» у OVA — не серии этого сезона, и рекомендовать её вместо сезона нельзя."""
    return (title.kind == library.TV and bool(seasons) and not rel.seasons
            and specials_only(rel))


def complete(rel: Release, title: Title, seasons=()) -> bool:
    """Все серии выбранных сезонов: «1-9 из 9», сезон уже весь вышел в сборнике или
    английский «S01» без серий у вышедшего целиком сезона."""
    if title.kind != library.TV:
        return True
    if rel.episodes and not rel.episodes[2] and len(rel.seasons) == 1:
        # «S01E01-E08»: сколько всего серий, знает только TMDb — дописываем.
        s = title.season(rel.seasons[0])
        if s is not None and s.episodes:
            rel.episodes = [rel.episodes[0], rel.episodes[1], s.episodes]
    if rel.episodes:
        first, last, total = rel.episodes
        # Без сезона в названии («… / 2022 / [1-10]» у AniLiberty) раздача показана под
        # выбранным сезоном (по году, `fits`) — серии сверяются с ним, в раздачу не пишутся.
        # Кроме раздачи одних спецвыпусков: её «4 из 4» — свои, не серии сезона.
        own = rel.seasons or (list(seasons) if len(seasons) == 1 and not specials_only(rel)
                              else [])
        s = title.season(own[0]) if len(own) == 1 else None
        if first <= 1 and s is not None and s.episodes and last >= s.episodes:
            # Сезон аниме выходит частями: трекер пишет «1-12 из 24», а TMDb пока
            # знает 12 — все вышедшие серии сезона в раздаче есть.
            return True
        return bool(total) and last >= total and first <= 1
    if rel.pack and rel.seasons:
        return (set(seasons or rel.seasons) <= set(rel.seasons)
                and all(title.season_complete(n) for n in rel.seasons))
    return bool(rel.seasons) and len(rel.seasons) > 1 and bool(seasons) and set(seasons) <= set(rel.seasons)


def _episodes_text(rel: Release) -> str:
    """«5 из 9» — с первой по пятую; «серия 9 из 9», «серии 6–9», «серия 7» — с середины."""
    first, last, total = rel.episodes
    if first <= 1 and total:
        return f"{last} из {total}"
    text = f"серия {last}" if first >= last else f"серии {first}-{last}"
    return text + (f" из {total}" if total else "")


def size_ratio(rel: Release, title: Title, mine, raw: bool = False) -> float:
    """Во сколько раз раздача тяжелее того, что в медиатеке (`Owned`): у сериала — на
    серию, у фильма — файл. С поправкой на кодек (HEVC ×0.6 к вашему AVC — по качеству
    примерно как ваша), `raw` — без неё. 0 — не сравнить."""
    n = episode_count(rel, title)
    per = rel.size // n if n else 0
    if not per or mine is None or not mine.per_episode:
        return 0.0
    if raw:
        return per / mine.per_episode
    return avc_equivalent(per, rel.codec) / avc_equivalent(mine.per_episode, mine.codec)


def popular(rel: Release) -> bool:
    """Раздача есть хотя бы на одном большом трекере (`POPULAR`)."""
    return any(re.sub(r"\W", "", name.casefold()).startswith(POPULAR) for name, _ in rel.trackers)


def rank(releases: list[Release], title: Title, prefs: Prefs, seasons=(), have=None,
         mine=None) -> list[Release]:
    """Лучшие сверху: с русскими дорожками, не из кинотеатра, все серии, качество повыше, картинка
    под галки, любимая озвучка, источник, большой трекер, сиды. Фильтры (`picture_ok`, качество) — до вызова.

    `have` — какие серии каждого сезона уже в медиатеке (`in_library`): среди неполных
    раздач выше та, где больше серий, которых там нет. У вас 24 из 37 — третья часть
    сезона (серии 25-37) выше первой (1-12), хоть в ней и столько же серий.

    `mine` — что из сериала уже в медиатеке (`library_version`): раздача в `HEAVY` раз
    тяжелее на серию — после раздач размером как ваша, до источника (Remux, BDRip)."""
    had = set()                         # id раздач, все серии которых уже есть
    for r in releases:
        full = complete(r, title, seasons)
        # После любимой озвучки — источник (Remux → BDRip → WEB-DL → WEBRip → HDTV),
        # при равном — большой трекер (`popular`), если раздающих там хватает, и только потом
        # HEVC/AV1: они мельче, но качества не добавляют.
        # Устаревший magnet и мёртвая ссылка — в самый низ: скачалась бы не та версия,
        # что в названии, или не скачалось бы ничего. Сразу над ними — 10-битный H.264:
        # скачается, но на приставке не посмотреть, любимая озвучка тут не довод.
        # Среди неполных — где больше серий (у сборника — в его последнем сезоне):
        # пять серий третьего сезона лучше сборника на 48 ГБ с одной.
        count = r.episodes[1] - r.episodes[0] + 1 if r.episodes and not full else 0
        own = r.seasons or (list(seasons) if len(seasons) == 1 else [])
        # Сборник — по выбранным сезонам: «добавит сезон 1: E02» и «эти серии уже есть»
        # об одной раздаче быть не должно.
        about = [n for n in own if not seasons or n in seasons] or own
        if count and any((have or {}).get(n, 0) for n in about):
            new = new_episodes(r, title, have, seasons)
            count = sum(len(new.get(n, ())) for n in about)
            if not count:
                had.add(id(r))
        # OVA под выбранным сезоном — ниже всех раздач сезона, даже неполных.
        off = off_season(r, title, seasons)
        heavy = title.kind == library.TV and size_ratio(r, title, mine) >= HEAVY
        r.score = (1 if r.stale or r.dead else 0, 1 if r.hi10 else 0,
                   0 if russian(r) else 1, 1 if r.cinema else 0, 1 if off else 0,
                   0 if full else 1,
                   -quality_of(r), -count, _picture_rank(r, prefs), _voice_rank(r, prefs.voices),
                   1 if heavy else 0, SOURCE_RANK.get(r.source, _UNKNOWN_SOURCE_RANK),
                   0 if popular(r) and r.seeds >= LOW_SEEDS else 1,
                   0 if r.codec in CODEC_FACTOR else 1, 0 if r.seeds >= 1 else 1, -r.seeds)
        r.notes = []
        if r.stale:
            r.notes.append("старый magnet: скачается прежняя версия - качайте со страницы")
        elif r.lost:
            r.notes.append("мёртвая ссылка: трекер её больше не знает, сидов нет - "
                           "качайте со страницы")
        if not russian(r):
            r.notes.append("украинская" if ukrainian(r) else "английская")
        if r.seeds < LOW_SEEDS:
            r.notes.append("мало сидов" if r.seeds else "нет сидов")
        if r.cinema:
            r.notes.append("запись из кинотеатра" if r.source == CAMRIP
                           else "звук записан в кинотеатре")
        if r.dv_only:
            r.notes.append("только Dolby Vision")
        if r.reencoded:
            r.notes.append("пережатый WEB-DL: даже с поправкой на кодек больше чем вдвое "
                           "легче AVC")
        if r.hi10:
            r.notes.append("10-битный H.264: приставки и телевизоры не тянут - будут рывки")
        if title.kind == library.TV and seasons and r.seasons and not set(r.seasons) <= set(seasons):
            r.notes.append("сборник: сезоны " + _ranges(r.seasons))
        if off:
            r.notes.append("спецвыпуски - не серии сезона")
        if title.kind == library.TV and r.episodes and not full:
            r.notes.append("не все серии: " + (f"сезон {max(r.seasons)} - " if len(r.seasons) > 1 else "")
                           + _episodes_text(r))
            if id(r) in had:
                r.notes.append("эти серии уже есть")
        r.recommended = False
        r.why = _why(r, prefs)
    releases.sort(key=lambda r: r.score)
    # Раздача, где нет ни одной серии, которой нет в медиатеке, - не рекомендация, как и
    # OVA вместо выбранного сезона и 10-битный H.264.
    best = next((r for r in releases if r.seeds >= 1 and not r.stale and not r.dead
                 and not r.hi10 and id(r) not in had and not off_season(r, title, seasons)),
                None)
    if best is not None:
        best.recommended = True
    return releases


def _ranges(nums) -> str:
    nums = sorted(set(nums))
    return f"{nums[0]}-{nums[-1]}" if len(nums) > 1 else str(nums[0])


def _why(r: Release, prefs: Prefs) -> str:
    parts = [f"{r.quality}p" if r.quality > 480 else ("SD" if r.quality else "качество ?")]
    if r.source:
        parts[0] += f" {r.source}"
    if r.codec in (HEVC, AV1):
        parts[0] += f" {r.codec}"
    if r.dv:
        parts.append("Dolby Vision")
    elif r.hdr:
        parts.append("HDR")
    fav = [v for v in prefs.voices if has_voice(r, v)]
    if fav:
        parts.append(fav[0])
    elif r.voices:
        parts.append(r.voices[0] + (f" +{len(r.voices) - 1}" if len(r.voices) > 1 else ""))
    elif not russian(r):
        parts.append("англ.")
    if r.episodes:
        first, last, total = r.episodes
        # Как в колонке «Серии»: «12/37», с середины сезона — «25-37/37».
        text = ((f"{last}/{total}" if first <= 1 else f"{first}-{last}/{total}") if total
                else _episodes_text(r))
        # У сборника серии посчитаны в его последнем сезоне (`count_in_season`).
        parts.append(f"сезон {max(r.seasons)}: {text}" if len(r.seasons) > 1 else text)
    parts.append(f"{r.seeds} сид.")
    return " · ".join(parts)


class Have(dict):
    """Сезон → сколько его серий в медиатеке. `numbers` — какие именно: E01 и E03 — это две
    серии, но не первые две, и раздача «1-2» добавит E02."""

    def __init__(self, episodes=(), counts=None):
        """`episodes` — [(сезон, серия)], `counts` — сезон → сколько в нём серий: по нему
        узнаётся сезон, что лежит со счётом с нуля (00-12 вместо 1-13), — его номера
        сдвигаются. Иначе E00 — пролог, не серия сезона."""
        self.numbers: dict[int, set[int]] = {}
        for season, episode in episodes:
            self.numbers.setdefault(season, set()).add(episode)
        for season, numbers in self.numbers.items():
            if season and 0 in numbers:
                count = (counts or {}).get(season, 0)
                self.numbers[season] = (set(range(1, count + 1)) if numbers == set(range(count))
                                        else numbers - {0})
        super().__init__({s: len(n) for s, n in self.numbers.items()})


def have_numbers(have, season: int) -> set[int]:
    """Номера серий сезона, что уже есть; известно только число — считаем, что первые."""
    numbers = getattr(have, "numbers", None)
    if numbers is not None:
        return numbers.get(season, set())
    return set(range(1, (have or {}).get(season, 0) + 1))


def has_season(have, season: int, count: int) -> bool:
    """Все `count` серий сезона уже есть — по номерам: E01, E03 и E04 — это не три первые."""
    return count > 0 and set(range(1, count + 1)) <= have_numbers(have, season)


def new_episodes(rel: Release, title: Title, have, seasons=()) -> dict[int, list[int]]:
    """Сезон → серии раздачи, которых в медиатеке нет. Серии в названии посчитаны в
    последнем сезоне раздачи; у сборника целых сезонов — все вышедшие."""
    if title.kind != library.TV or specials_only(rel):
        return {}
    own = rel.seasons or (list(seasons) if len(seasons) == 1 else [])
    out = {}
    for n in own:
        if rel.episodes and n == max(own):
            there = range(max(rel.episodes[0], 1), rel.episodes[1] + 1)
        elif rel.episodes or len(own) > 1 or rel.pack:
            there = range(1, title.aired(n) + 1)
        else:
            continue
        missing = sorted(set(there) - have_numbers(have, n))
        if missing:
            out[n] = missing
    return out


def adds_text(rel: Release, title: Title, have, seasons=()) -> str:
    """«добавит E02, E07-09» — если сезон в медиатеке есть, но с пробелами; сезона нет
    вовсе — и так ясно, что добавится всё. Из сборника — про выбранные сезоны."""
    parts = []
    for n, missing in sorted(new_episodes(rel, title, have, seasons).items()):
        if have_numbers(have, n) and (not seasons or n in seasons):
            runs: list[list[int]] = []
            for e in missing:
                if runs and e == runs[-1][1] + 1:
                    runs[-1][1] = e
                else:
                    runs.append([e, e])
            text = ", ".join(f"E{a:02d}" + (f"-{b:02d}" if b > a else "") for a, b in runs)
            parts.append((f"сезон {n}: " if len(rel.seasons) > 1 else "") + text)
    return "добавит " + "; ".join(parts) if parts else ""


def in_library(title: Title, roots) -> tuple[str, dict[int, int]]:
    """Тайтл в медиатеке: папка и сколько серий каждого сезона уже на диске.

    Папка ищется по номеру TMDb в .nfo тайтла — имя папки могло быть любым.
    У фильма словарь пустой: важен сам факт папки. Какие именно серии — `Have.numbers`.
    """
    folder = library_dir(title.kind, title.tmdb_id, roots)
    if not folder or title.kind != library.TV:
        return folder, {}
    return folder, Have(library_episodes(Path(folder), title.numbering),
                        {s.number: s.episodes for s in title.seasons})


def tmdb_range(title: Title, season: int, short: bool = False) -> str:
    """Сезон трекеров в нумерации TMDb: «S01E49–60»; `short` — без сезона: «E49–60»
    (когда сезон у TMDb один)."""
    span = title.numbering.span(season)
    if span is None or not title.numbering.grouped:
        return ""
    last = span.first + span.count - 1
    return ("" if short else f"S{span.tmdb_season:02d}") + f"E{span.first:02d}-{last:02d}"


def numbering_note(title: Title, folder: str = "") -> str:
    """Нумерация трекеров и TMDb разная — сказать прямо, чтобы не искать «сезон 3»
    в TMDb, где он часть первого, и знать, под какими номерами лягут серии. Номера —
    как в именах файлов: «S3 — E51–66»."""
    nb = title.numbering
    if title.kind != library.TV or not nb.grouped:
        return ""
    single = len(nb.tmdb_seasons()) == 1
    total = sum(s.count for s in nb.spans)
    where = (f"в TMDb один сезон из {total} серий" if single
             else f"в TMDb сезонов {len(nb.tmdb_seasons())}")
    parts = " · ".join(f"S{s.season} - {tmdb_range(title, s.season, short=single)}"
                       for s in nb.spans)
    source = f" ({nb.source})" if nb.source else ""
    text = f"Нумерация разная: {where}, а раздачи делят на сезоны{source}: {parts}."
    grouped_disk = numbering.library_grouped(nb, disk_episodes(folder) if folder else ())
    last = nb.spans[-1]
    tmdb_season, first = nb.to_tmdb(last.season, 1)
    text += (" В медиатеку - по сезонам: S02E01…" if grouped_disk else
             f" В медиатеке - как в TMDb: S{last.season} ложится как "
             f"S{tmdb_season:02d}E{first:02d} и дальше.")
    return text


# --------------------------------------------------------------------------- #
# Что вышло: статус сериала, ход сезонов, русская озвучка, спецвыпуски, версии
# --------------------------------------------------------------------------- #

AIRED, RUNNING, ANNOUNCE = "aired", "running", "announce"
# Сериал кончился — новых сезонов не будет (на вкладке — зелёным).
DONE_STATUS = {"Ended": "Завершён", "Canceled": "Закрыт"}


def season_state(title: Title, number: int) -> tuple[str, int]:
    """Сезон вышел целиком (AIRED), идёт (RUNNING) или ещё не начался (ANNOUNCE) —
    и сколько его серий уже вышло. Дат выхода TMDb не знает вовсе — «вышел», как раньше."""
    s = title.season(number)
    if s is None or not s.episodes:
        return ANNOUNCE, 0
    if title.last_aired == (0, 0) and not title.next_air[0]:
        return AIRED, s.episodes
    if title.season_complete(number):
        return AIRED, s.episodes
    aired = title.aired(number)
    return (RUNNING, aired) if aired else (ANNOUNCE, 0)


def short_date(date: str, today=None) -> str:
    """«2026-11-14» → «14.11» в этом году, «14.11.2027» — в другом."""
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", date or "")
    if not m:
        return ""
    year = (today or datetime.now().date()).year
    return f"{m.group(3)}.{m.group(2)}" + (f".{m.group(1)}" if int(m.group(1)) != year else "")


def announce_date(title: Title, number: int, today=None) -> str:
    """Когда начнётся сезон — если TMDb уже знает дату его первой серии."""
    season, episode, date = title.next_air
    return short_date(date, today) if season == number and episode == 1 else ""


def status_text(title: Title, today=None) -> str:
    """Строка под названием сериала: завершён ли, когда следующая серия, анонсы."""
    if title.kind != library.TV:
        return ""
    # Анонсированный сезон важнее «Ended» у TMDb. А если TMDb пишет «завершён», а TVmaze —
    # «идёт» (у «Re:Zero» TMDb «Ended», TVmaze «Running», нового сезона никто не объявлял),
    # — не «Завершён»: кончилось только то, что объявлено.
    announced = any(season_state(title, s.number)[0] == ANNOUNCE for s in title.seasons)
    if title.status in DONE_STATUS and not announced and not title.next_air[0]:
        if title.numbering.status in ("Running", "To Be Determined"):
            return "Продолжение пока не объявлено"
        return DONE_STATUS[title.status]
    season, episode, date = title.next_air
    when = short_date(date, today)
    if season and episode == 1:
        return f"Сезон {season} выходит {when}" if when else f"Сезон {season} анонсирован"
    if season:
        return (f"Идёт: следующая серия {when} (сезон {season}, серия {episode})" if when
                else f"Идёт: дальше сезон {season}, серия {episode}")
    later = next((s for s in title.seasons if season_state(title, s.number)[0] == ANNOUNCE), None)
    if later is not None:
        return f"Продлён: сезон {later.number}" + (f" ({later.year})" if later.year else "")             + " - дата пока неизвестна"
    if title.status in ("In Production", "Planned", "Pilot"):
        return "Готовится - дата выхода пока неизвестна"
    if title.status == "Returning Series":
        return "Не завершён - дат новых серий пока нет"
    return ""


def _reaches(rel: Release, title: Title, number: int) -> int:
    """До какой серии сезона дошла раздача; 0 — не понять. В сборнике сезоны до
    последнего — целиком (серии там посчитаны в последнем, `count_in_season`)."""
    seasons = sorted(rel.seasons)
    s = title.season(number)
    if number not in seasons or s is None:
        return 0
    if number != seasons[-1]:
        return s.episodes
    if rel.episodes:
        return rel.episodes[1]
    return (title.aired(number) or s.episodes) if complete(rel, title, [number]) else 0


def voice_lag(title: Title, releases, seasons) -> str:
    """Выбран идущий сезон (или вышедший, а русские раздачи не догнали) — сколько серий
    вышло в оригинале и докуда дошли русские раздачи, по студиям: ждать или качать."""
    if title.kind != library.TV or len(seasons) != 1:
        return ""
    number = seasons[0]
    state, aired = season_state(title, number)
    if state == ANNOUNCE:
        return ""
    total = title.season(number).episodes
    best: dict[str, int] = {}
    seen = False
    for r in releases:
        if r.dead or not russian(r) or number not in r.seasons or not fits(r, title, [number]):
            continue
        seen = True
        reach = _reaches(r, title, number)
        for v in r.voices or [""]:
            best[v] = max(best.get(v, 0), reach)
    top = max(best.values(), default=0)
    head = (f"Сезон {number} идёт: в оригинале вышло {aired} из {total}" if state == RUNNING
            else f"Сезон {number} вышел целиком ({total} сер.)")
    if not seen:
        return f"{head}, русских раздач с ним пока нет" if state == RUNNING else ""
    if not top or (state == AIRED and top >= total):
        return ""
    studios = sorted(((n, v) for v, n in best.items() if v and n), key=lambda x: -x[0])[:3]
    who = f" ({', '.join(f'{v} {n}' for n, v in studios)})" if studios else ""
    if top >= aired:
        return f"{head}, русские раздачи успевают: {top}{who}"
    return f"{head}, в русских раздачах - до {top}{who}"


SHORT_SPECIAL = 10      # минут: до стольких — мини-серии, гоняться за ними незачем


def specials_note(title: Title, have: int = 0) -> tuple[str, str]:
    """Спецвыпуски сериала → (строка, подсказка со списком). Строка — сколько их и какой
    длины: у аниме это часто мини-серии по 2–3 минуты (OVA-фильмы TMDb держит отдельными
    фильмами), у сериалов — «за кадром» и превью. Список с названиями — в подсказке."""
    if title.kind != library.TV or not title.specials:
        return "", ""
    text = f"Спецвыпуски в TMDb: {len(title.specials)}"
    times = sorted(s.runtime for s in title.specials if s.runtime)
    if times:
        span = f"{times[0]} мин" if times[0] == times[-1] else f"{times[0]}-{times[-1]} мин"
        text += f" ({'короткие, ' if times[-1] <= SHORT_SPECIAL else ''}{span})"
    if have:
        text += f", у вас: {have}"
    hint = "\n".join(f"{s.number}. {s.name or '-'}" + (f" ({s.year})" if s.year else "")
                     + (f", {s.runtime} мин" if s.runtime else "") for s in title.specials[:40])
    if len(title.specials) > 40:
        hint += f"\n… и ещё {len(title.specials) - 40}"
    return text, hint


# Версии фильма (или сериала: аниме «без цензуры») — по названию раздачи: TMDb знает их
# плохо (у «Царства небесного» режиссёрская там — строчка среди фестивалей).
VERSIONS = [
    ("режиссёрская", re.compile(r"режисс[её]рск|director[’'`]?s?[\s.]*cut", re.I)),
    ("театральная", re.compile(r"театральн|theatrical", re.I)),
    ("расширенная", re.compile(r"расширенн|удлин[её]нн|\bextended\b", re.I)),
    ("без цензуры", re.compile(r"без\s+цензур|uncensored|\bunrated\b|\buncut\b", re.I)),
    ("Final Cut", re.compile(r"final[\s.]*cut", re.I)),
    ("Redux", re.compile(r"\bredux\b", re.I)),
    ("IMAX", re.compile(r"\bimax\b", re.I)),
    ("Ultimate", re.compile(r"ultimate[\s.]*(?:cut|edition)", re.I)),
]


def versions_of(text: str) -> list[str]:
    """Версии, названные в раздаче: «режиссёрская», «театральная»… Ничего — обычная."""
    return [name for name, rx in VERSIONS if rx.search(text or "")]


@dataclass
class Owned:
    """Версия тайтла в медиатеке — с ней сравниваются раздачи."""
    size: int = 0                       # фильм — файл, сериал — все серии
    episodes: int = 1
    quality: int = 0                    # 2160 / 1080 / 720 / 480; 0 — не прочитать
    bitrate: float = 0.0                # Мбит/с, вместе со звуком
    codec: str = ""                     # HEVC / AVC / прочее, как у раздач
    source: str = ""                    # WEB-DL / BDRip… — по исходному имени в .nfo

    @property
    def per_episode(self) -> int:
        return self.size // max(self.episodes, 1)


def quality_of_width(width: int) -> int:
    """По ширине кадра, а не высоте: у широкоэкранных фильмов 1920×800 — это 1080p."""
    if not width:
        return 0
    return 2160 if width >= 3200 else 1080 if width >= 1800 else 720 if width >= 1200 else 480


def library_version(kind: str, folder: str, extras: str = "Extras", probe: bool = True) -> Owned | None:
    """Что лежит в медиатеке: фильм — самый большой видеофайл, сериал — все серии
    (спецвыпуски и Extras не в счёт). `probe` — читать качество и длительность
    (mkvmerge, у сериала — одна серия); без него — только размеры, это мгновенно."""
    if not folder:
        return None
    root = Path(folder)
    scan = library.scan_folder(root)
    videos = [v for v in scan.videos if extras not in v.relative_to(root).parts[:-1]]
    if kind == library.TV:
        videos = [v for v in videos if scan.season_of(v) != 0]
    if not videos:
        return None
    if kind == library.TV:
        owned = Owned(sum(scan.size_of(v) for v in videos),
                      sum(max(len(scan.episodes_of(v)[1]), 1) for v in videos))
    else:
        owned = Owned(max(scan.size_of(v) for v in videos))
    if probe:
        sample = max(videos, key=scan.size_of)
        width, duration, codec = core.video_info(sample)
        owned.quality = quality_of_width(width)
        owned.codec = codec_of(codec) or codec.split("/")[0]
        # Источник — по имени файла в раздаче, которое сохранено в .nfo (его пишут и
        # эта программа, и tinyMediaManager); у tmm есть ещё тег <source>.
        hint = next((p for p in (sample.with_suffix(".nfo"), root / "movie.nfo") if p.is_file()), None)
        if hint is not None:
            name, tag = nfo.read_source_hint(hint)
            owned.source = source_of(name) or _TMM_SOURCES.get(tag.upper(), "")
        if duration:
            owned.bitrate = round(scan.size_of(sample) * 8 / duration / 1e6, 1)
    return owned


def episode_count(rel: Release, title: Title) -> int:
    """Сколько серий в раздаче — чтобы сравнивать размер «на серию». 0 — неизвестно.
    У сборника серии посчитаны в последнем сезоне (`count_in_season`), прежние — целиком."""
    if title.kind != library.TV:
        return 1
    seasons = sorted(rel.seasons)
    counts = [title.season(s).episodes if title.season(s) else 0 for s in seasons]
    if rel.episodes:
        first, last, _ = rel.episodes
        return sum(counts[:-1]) + max(last - first + 1, 0)
    return sum(counts) if counts and all(counts) else 0


def bitrate(size: int, minutes: int) -> float:
    """Примерный битрейт раздачи, Мбит/с: размер на длительность из TMDb."""
    return round(size * 8 / (minutes * 60) / 1e6, 1) if size and minutes else 0.0


def library_dir(kind: str, tmdb_id: int, roots) -> str:
    """Папка тайтла в медиатеке — по номеру TMDb в его .nfo; нет — пустая строка.
    И на уровень глубже — в папках-подборках без своего .nfo («Super Collection»)."""
    name = "tvshow.nfo" if kind == library.TV else "movie.nfo"
    for root in roots:
        for d in _subdirs(Path(root)):
            if (d / name).is_file():
                if nfo.read_tmdb_id(d / name) == tmdb_id:
                    return str(d)
                continue
            for sub in _subdirs(d):
                if nfo.read_tmdb_id(sub / name) == tmdb_id:
                    return str(sub)
    return ""


def _subdirs(folder: Path) -> list[Path]:
    try:
        return [d for d in folder.iterdir() if d.is_dir()]
    except OSError:
        return []


def disk_episodes(folder, skip=()) -> set[tuple[int, int]]:
    """Серии тайтла на диске — (сезон, серия), как названы файлы. `skip` — пути (`library.norm`),
    которые не в счёт."""
    scan = library.scan_folder(folder)
    found = set()
    for v in scan.videos:
        season, numbers = scan.episodes_of(v)
        if season is not None and library.norm(v) not in skip:
            found.update((season, n) for n in numbers)
    return found


def library_episodes(folder: Path, nb: numbering.Numbering, skip=()) -> set[tuple[int, int]]:
    """Серии тайтла на диске — (сезон, серия) в нумерации трекеров. Сквозные номера
    медиатеки (S01E50) пересчитываются в сезоны трекеров (3, 2)."""
    found = disk_episodes(folder, skip)
    grouped_disk = numbering.library_grouped(nb, found)
    return {numbering.from_library(nb, s, n, grouped_disk) for s, n in found}


def tracker_search_links(names) -> list[list[str]]:
    """Ничего не нашлось — поиск на трекерах руками, с подставленным названием."""
    name = next((n for n in names if n), "")
    q = urllib.parse.quote(name)
    return [["rutor", f"http://rutor.info/search/0/0/000/0/{q}"],
            ["rutracker", f"https://rutracker.org/forum/tracker.php?nm={q}"]]
