"""Сведение TMDb + Fanart.tv + OMDb в одну модель для .nfo и картинок.

Здесь живёт всё, что знает, «откуда какое поле берётся»; клиенты API
(`tmdb.py`, `fanart.py`, `omdb.py`) остаются тонкими, а `nfo.py`, `artwork.py`
и UI работают уже с готовыми `MediaInfo`/`ArtCandidate` и про источники не знают.

Два языка. Локализованный ответ даёт `<title>`, `<plot>`, `<tagline>` — то, что
человек читает в Kodi. Английский даёт `title_en` для имён папок и файлов и,
отдельным решением, жанры со студиями: в существующей медиатеке они английские
даже там, где описание русское (сверено с `Solo Leveling (2024)/tvshow.nfo`).

Какое из трёх названий уходит в имена на диске, решает настройка — см.
`resolve_name_language` и `MediaInfo.folder_title`.

Сеть дёргается только в `search()` и `fetch()`; остальное — чистые функции.
"""
from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace

import fanart
import metaconf
import net
import omdb
import tmdb
import tvmaze

MOVIE = "movie"
TV = "tv"

# Виды арта, которые скачиваем. Превью серий и banner/discart намеренно не нужны.
ART_POSTER = "poster"
ART_FANART = "fanart"
ART_LOGO = "clearlogo"
ART_SEASON = "seasonposter"

_TMDB = "TMDb"
_FANART = "Fanart.tv"
_TVMAZE = "TVmaze"

# При равном языке предпочитаем TMDb: именно оттуда пришли картинки, которые уже
# лежат в медиатеке, и менять их вид без спроса незачем. Fanart.tv нужен как
# источник дополнительных вариантов в сетке выбора и как запасной, когда у TMDb
# логотипа нет вовсе. TVmaze — только постеры сезонов, которых нет у обоих.
_SOURCE_ORDER = (_TMDB, _FANART, _TVMAZE)

# Виды арта, где язык — это суть картинки: на постере и логотипе написано
# название. У фона надписей обычно нет, и выбирать его по языку бессмысленно —
# там решает разрешение, а надпись поверх Kodi рисует свою.
_LANG_MATTERS = (ART_POSTER, ART_SEASON, ART_LOGO)

# Ниже этой ширины картинка считается непригодной и уходит в конец списка, даже
# если язык подходящий. Иначе единственный русский логотип на 425 пикселей
# обходит английский на 2241 и в медиатеке оказывается мыло.
_MIN_WIDTH = {ART_POSTER: 500, ART_SEASON: 500, ART_LOGO: 500, ART_FANART: 1280}


# --------------------------------------------------------------------------- #
# Модели
# --------------------------------------------------------------------------- #

@dataclass
class Rating:
    value: float | None = None
    votes: int | None = None

    def __bool__(self) -> bool:
        return self.value is not None


@dataclass
class Person:
    name: str
    role: str = ""
    order: int = 0
    thumb: str = ""


@dataclass
class ArtCandidate:
    kind: str                 # poster | fanart | clearlogo | seasonposter
    url: str                  # полноразмерная картинка
    thumb_url: str            # уменьшенная — для сетки выбора
    lang: str = ""            # "ru" / "en" / "" — вариант без текста
    width: int | None = None
    height: int | None = None
    vote: float = 0.0
    source: str = _TMDB
    season: int | None = None

    @property
    def is_png(self) -> bool:
        return self.url.lower().endswith(".png")

    def label(self) -> str:
        """Подпись под миниатюрой: язык, размер, источник."""
        lang = self.lang or "без текста"
        size = f"{self.width}×{self.height}" if self.width and self.height else "?"
        return f"{lang} · {size} · {self.source}"


@dataclass
class SearchHit:
    kind: str
    tmdb_id: int
    title: str
    year: int | None
    overview: str = ""
    poster_url: str = ""

    def label(self) -> str:
        return f"{self.title} ({self.year})" if self.year else self.title


# Заглушки TMDb вместо названия серии: «Episode 3», «Эпизод 3», «第3集». Так TMDb
# подписывает серию без названия или без перевода на запрошенный язык.
_PLACEHOLDER_EPISODE = re.compile(
    r"^(?:episode|эпизод|серия|епізод|серія|folge|[ée]pisode|episodio|episódio|odcinek|bölüm"
    r"|aflevering|avsnitt|jakso|epizoda|díl|에피소드)\s*#?\d+(?:\.\d+)?$"
    r"|^第\s*\d+\s*[集話话回]$|^제?\s*\d+\s*화$", re.I)


def real_title(*titles: str) -> str:
    """Первое настоящее название серии — не пустое и не заглушка TMDb."""
    return next((t for t in titles if t and not _PLACEHOLDER_EPISODE.match(t.strip())), "")


def join_episodes(episodes) -> "EpisodeInfo":
    """Серии одного файла («S01E02+E03») — одной серией, как её покажет Kodi: номер и
    дата — первой, названия через « / », описания подряд, длительность — сумма,
    оценка — средняя, люди — всех серий без повторов."""
    first = episodes[0]

    def names(*fields):
        return " / ".join(t for t in (real_title(*(getattr(e, f) for f in fields))
                                      for e in episodes) if t)

    def people(attr):
        seen, out = set(), []
        for e in episodes:
            for p in getattr(e, attr):
                if p.name not in seen:
                    seen.add(p.name)
                    out.append(p)
        return out

    rated = [e.rating for e in episodes if e.rating]
    rating = Rating(round(sum(r.value for r in rated) / len(rated), 2),
                    sum(r.votes or 0 for r in rated)) if rated else Rating()
    runtimes = [e.runtime for e in episodes]
    return replace(first, title=names("title", "title_en"), title_en=names("title_en"),
                   original_title=names("original_title"),
                   plot="\n\n".join(e.plot for e in episodes if e.plot),
                   runtime=sum(runtimes) if all(runtimes) else first.runtime, rating=rating,
                   directors=people("directors"), writers=people("writers"),
                   guests=people("guests"))


@dataclass
class EpisodeInfo:
    season: int
    episode: int
    title: str = ""           # локализованное — в .nfo
    title_en: str = ""        # английское — в имя файла
    original_title: str = ""
    plot: str = ""
    aired: str = ""
    runtime: int | None = None
    rating: Rating = field(default_factory=Rating)
    tmdb_id: int | None = None
    thumb: str = ""           # картинка серии в .nfo; у обычных серий кадр берёт сам Kodi
    # Съёмочная группа и приглашённые актёры конкретной серии — приходят внутри
    # ответа по сезону, отдельных запросов не требуют.
    directors: list[Person] = field(default_factory=list)
    writers: list[Person] = field(default_factory=list)
    guests: list[Person] = field(default_factory=list)


@dataclass
class MediaInfo:
    kind: str
    tmdb_id: int
    imdb_id: str = ""
    tvdb_id: str = ""

    title: str = ""           # локализованное
    title_en: str = ""        # английское
    original_title: str = ""
    original_language: str = ""   # ISO-639-1 языка оригинала: "ru", "ja", "fr"
    # Какое из трёх названий идёт в имена на диске. Здесь уже разрешённый режим:
    # «авто» превращается в конкретный ещё в `resolve_name_language`.
    name_language: str = metaconf.NAME_EN
    year: int | None = None

    plot: str = ""
    outline: str = ""
    tagline: str = ""
    runtime: int | None = None
    premiered: str = ""
    mpaa: str = ""
    status: str = ""

    genres: list[str] = field(default_factory=list)
    studios: list[str] = field(default_factory=list)
    countries: list[str] = field(default_factory=list)

    directors: list[Person] = field(default_factory=list)
    writers: list[Person] = field(default_factory=list)
    actors: list[Person] = field(default_factory=list)

    rating_tmdb: Rating = field(default_factory=Rating)
    rating_imdb: Rating = field(default_factory=Rating)

    # Коллекция фильма. `set_name` — под каким именем она в медиатеке: лежащая уже —
    # под своим (`arrange.resolve_set`), новая — на языке имён (`pick_set_name`).
    set_name: str = ""
    set_overview: str = ""
    set_id: int = 0
    set_names: dict[str, str] = field(default_factory=dict)   # имена в TMDb: en, local, original
    # Постер и фон коллекции — для папки коллекций Kodi (`arrange.write_set_art`).
    set_poster: str = ""
    set_fanart: str = ""
    # Фильм держится отдельно от коллекции (`metaconf.no_sets`): ни общей папки, ни
    # коллекции в .nfo, ни её картинок. Сама коллекция остаётся известной — для выбора.
    set_off: bool = False

    episodes: dict[tuple[int, int], EpisodeInfo] = field(default_factory=dict)
    art: list[ArtCandidate] = field(default_factory=list)

    @property
    def in_set(self) -> bool:
        """Фильм из коллекции, и в ней он и остаётся."""
        return bool(self.set_name) and not self.set_off

    @property
    def folder_title(self) -> str:
        """Название для имён на диске — по режиму `name_language`.

        Откат всегда есть: у TMDb нет-нет да и не окажется перевода, и остаться
        без имени папки из-за этого нельзя.
        """
        if self.name_language == metaconf.NAME_LOCAL:
            return self.title or self.title_en or self.original_title
        if self.name_language == metaconf.NAME_ORIGINAL:
            return self.original_title or self.title_en or self.title
        return self.title_en or self.title or self.original_title

    def episode_name(self, episode: "EpisodeInfo") -> str:
        """Название серии для имени файла — в паре с названием тайтла.

        Переключать их порознь нельзя: получится «Что было дальше - S06E01 -
        Episode 1». Оригинального названия у серий нет — в ответе по сезону TMDb
        отдаёт только запрошенный язык, — поэтому в режиме «оригинал» серии
        подписываются локализованно. Для аниме это и лучше: японское название
        серии в имени файла не читается.

        Заглушка «Эпизод 1» названием не считается: нет перевода — берётся
        английское, нет и его — имя без названия («Show - S01E01.mkv»).
        """
        if self.name_language == metaconf.NAME_EN:
            return real_title(episode.title_en, episode.title)
        return real_title(episode.title, episode.title_en)


def resolve_name_language(mode: str, original_language: str, meta_language: str) -> str:
    """Режим имён из настроек → конкретный язык названия.

    Разрешается только «авто»: оригинал, если он на языке описаний (у TMDb для
    этого есть готовое `original_language`), иначе английское. Остальные режимы
    возвращаются как есть.
    """
    if mode != metaconf.NAME_AUTO:
        return mode
    local = (meta_language or "")[:2].lower()
    return metaconf.NAME_ORIGINAL if local and original_language == local else metaconf.NAME_EN


def pick_set_name(names: dict, name_language: str, original_language: str,
                  meta_language: str) -> str:
    """Имя коллекции TMDb на том же языке, что имена папок и файлов: у русского фильма —
    «Особенности национальной... (Коллекция)», а не «Peculiarities of the National…».

    Записи оригинала у коллекций TMDb ненадёжны (у японской — китайская, у французской —
    немецкая), поэтому, когда оригинал фильма на языке описаний, берётся имя на нём."""
    en, local, original = (names.get(k) or "" for k in ("en", "local", "original"))
    same = bool(original_language) and original_language == (meta_language or "")[:2].lower()
    if name_language == metaconf.NAME_LOCAL or (name_language == metaconf.NAME_ORIGINAL and same):
        return local or en or original
    if name_language == metaconf.NAME_ORIGINAL:
        return original or en or local
    return en or local or original


def set_names(en: dict, local: dict) -> dict[str, str]:
    """Имена коллекции из двух ответов `tmdb.collection`: английского и на языке описаний."""
    return {"en": str(en.get("name") or ""), "local": str(local.get("name") or ""),
            "original": str(en.get("original_name") or local.get("original_name") or "")}


# --------------------------------------------------------------------------- #
# Выбор арта
# --------------------------------------------------------------------------- #

def art_of(candidates, kind: str, season: int | None = None) -> list[ArtCandidate]:
    """Кандидаты нужного вида (для постера сезона — нужного сезона)."""
    out = [c for c in candidates if c.kind == kind]
    if kind == ART_SEASON:
        out = [c for c in out if c.season == season]
    return out


def _too_small(c: ArtCandidate) -> int:
    """1 — картинка заведомо мелкая для своего вида. Неизвестный размер (так
    отдаёт Fanart.tv) мелким не считаем: там разрешение стабильно приличное."""
    limit = _MIN_WIDTH.get(c.kind)
    return int(limit is not None and c.width is not None and c.width < limit)


def rank_art(candidates, lang_priority) -> list[ArtCandidate]:
    """Сортировка кандидатов. Правило зависит от вида арта.

    Постеры и логотипы — сначала язык (на них написано название, и выбор между
    русским и английским осмыслен), потом источник, оценка, разрешение.

    Фон (fanart) — сначала «без текста», потом разрешение: надписей там обычно
    нет, язык ни о чём не говорит, а Kodi поверх фона рисует собственный
    логотип, так что чужая надпись только мешает.

    Слишком мелкие для своего вида картинки уходят в конец в любом случае.
    Оценки TMDb (0–10) и лайки Fanart.tv (штуки) между собой не сравниваются:
    источник стоит в ключе выше, и разные шкалы не встречаются.
    """
    prio = list(lang_priority or [])

    def key(c: ArtCandidate):
        src_rank = _SOURCE_ORDER.index(c.source) if c.source in _SOURCE_ORDER else 9
        if c.kind in _LANG_MATTERS:
            lang_rank = prio.index(c.lang) if c.lang in prio else len(prio)
            return (_too_small(c), lang_rank, src_rank, -c.vote, -(c.width or 0))
        return (_too_small(c), 0 if not c.lang else 1, -(c.width or 0), src_rank, -c.vote)

    return sorted(candidates, key=key)


def best_art(candidates, kind: str, lang_priority,
             season: int | None = None) -> ArtCandidate | None:
    """Лучший кандидат вида `kind` — то, что подставляется без ручного выбора."""
    ranked = rank_art(art_of(candidates, kind, season), lang_priority)
    return ranked[0] if ranked else None


def seasons_with_art(candidates) -> list[int]:
    return sorted({c.season for c in candidates
                   if c.kind == ART_SEASON and c.season is not None})


# --------------------------------------------------------------------------- #
# Разбор ответов в кандидатов
# --------------------------------------------------------------------------- #

def _tmdb_art(items, kind: str, size: str, thumb_size: str,
              season: int | None = None) -> list[ArtCandidate]:
    out = []
    for it in items or []:
        path = it.get("file_path")
        if not path:
            continue
        if path.lower().endswith(".svg"):
            continue                    # Kodi векторные логотипы не показывает
        out.append(ArtCandidate(
            kind=kind,
            url=tmdb.image_url(path, size),
            thumb_url=tmdb.image_url(path, thumb_size),
            lang=it.get("iso_639_1") or "",
            width=it.get("width"),
            height=it.get("height"),
            vote=float(it.get("vote_average") or 0.0),
            source=_TMDB,
            season=season,
        ))
    return out


def _fanart_preview(url: str) -> str:
    """Уменьшенная копия картинки Fanart.tv: тот же путь через /preview/."""
    return url.replace("/fanart/", "/preview/", 1) if "/fanart/" in url else url


def _fanart_art(block, kind: str, season: int | None = None) -> list[ArtCandidate]:
    out = []
    for it in block or []:
        url = it.get("url")
        if not url:
            continue
        try:
            item_season = int(it["season"]) if it.get("season") not in (None, "", "all") else None
        except (TypeError, ValueError):
            item_season = None
        if kind == ART_SEASON:
            if season is not None and item_season != season:
                continue
            item_season = season
        out.append(ArtCandidate(
            kind=kind,
            url=url,
            thumb_url=_fanart_preview(url),
            lang="" if (it.get("lang") or "") in ("", "00") else it["lang"],
            vote=float(it.get("likes") or 0),
            source=_FANART,
            season=item_season,
        ))
    return out


def art_languages_param(original_language: str) -> str:
    """Какие языки картинок просить у TMDb.

    К «ru,en,null» добавляется язык оригинала — иначе постера на нём и не
    придёт, а в приоритете языков его выбрать можно.
    """
    code = (original_language or "").strip()
    if code and code not in tmdb.ART_LANGS.split(","):
        return f"{tmdb.ART_LANGS},{code}"
    return tmdb.ART_LANGS


# Запросов к TMDb, Fanart.tv и OMDb разом: каждый — треть секунды, а у сериала из пяти
# сезонов их под двадцать.
PARALLEL = 6


def together(calls: list) -> list:
    """Вызовы — разом, ответы — по порядку. Ошибка любого — как при вызове по очереди."""
    if len(calls) < 2:
        return [call() for call in calls]
    with ThreadPoolExecutor(max_workers=min(PARALLEL, len(calls))) as pool:
        return [f.result() for f in [pool.submit(call) for call in calls]]


def _collect_tmdb_art(kind: str, tmdb_id: int, key: str, seasons, settings,
                      original_language: str = "") -> list[ArtCandidate]:
    langs = art_languages_param(original_language)
    seasons = list(seasons) if kind == TV else []
    data, *by_season = together(
        [lambda: tmdb.images(kind, tmdb_id, key, languages=langs)]
        + [lambda n=n: tmdb.season_images(tmdb_id, n, key, languages=langs) for n in seasons])
    art = []
    art += _tmdb_art(data.get("posters"), ART_POSTER, settings.poster_size, "w185")
    art += _tmdb_art(data.get("backdrops"), ART_FANART, settings.fanart_size, "w300")
    art += _tmdb_art(data.get("logos"), ART_LOGO, settings.logo_size, "w300")
    if kind == TV:
        for n, season_data in zip(seasons, by_season):
            art += _tmdb_art(season_data.get("posters"), ART_SEASON,
                             settings.poster_size, "w185", season=n)
    return art


def movie_art(tmdb_id: int, key: str, settings) -> list[ArtCandidate]:
    """Картинки фильма из TMDb — для выбора картинки его коллекции."""
    return _collect_tmdb_art(MOVIE, tmdb_id, key, (), settings)


def collection_art(set_id: int, settings) -> list[ArtCandidate]:
    """Постеры и фоны самой коллекции TMDb."""
    data = tmdb.collection_images(set_id, settings.tmdb_key)
    return (_tmdb_art(data.get("posters"), ART_POSTER, settings.poster_size, "w185")
            + _tmdb_art(data.get("backdrops"), ART_FANART, settings.fanart_size, "w300"))


def _collect_fanart_art(kind: str, ids: dict, seasons, settings) -> list[ArtCandidate]:
    """Арт из Fanart.tv. Отсутствие ключа или записи — не ошибка, просто меньше вариантов."""
    if not settings.has_fanart():
        return []
    try:
        if kind == MOVIE:
            data = fanart.movie_art(ids.get("imdb") or ids.get("tmdb"), settings.fanart_key)
            keys = fanart.MOVIE_KEYS
        else:
            if not ids.get("tvdb"):
                return []           # TV-эндпоинт Fanart.tv адресуется только TVDb-ID
            data = fanart.tv_art(ids["tvdb"], settings.fanart_key)
            keys = fanart.TV_KEYS
    except net.NetError:
        return []
    art = []
    for art_kind, block_names in keys.items():
        for name in block_names:
            block = data.get(name)
            if not block:
                continue
            if art_kind == ART_SEASON:
                for n in seasons:
                    art += _fanart_art(block, ART_SEASON, season=n)
            else:
                art += _fanart_art(block, art_kind)
    return art


def _collect_tvmaze_art(ids: dict, seasons) -> list[ArtCandidate]:
    """Постеры сезонов из TVmaze — запасной источник: свежий сезон аниме («Монолог
    фармацевта», 3-й) у TMDb одним сезоном без постеров, а на Fanart.tv его постер
    появляется не сразу. Сезоны TVmaze — как у TheTVDB и трекеров. Нет ответа — []."""
    if not seasons or not (ids.get("tvdb") or ids.get("imdb")):
        return []
    try:
        data = tvmaze.show(ids.get("tvdb"), ids.get("imdb"))
    except net.NetError:
        return []
    art = []
    for s in (data.get("_embedded") or {}).get("seasons") or []:
        image = s.get("image") or {}
        n = s.get("number")
        if n in seasons and image.get("original"):
            art.append(ArtCandidate(kind=ART_SEASON, url=image["original"],
                                    thumb_url=image.get("medium") or image["original"],
                                    source=_TVMAZE, season=n))
    return art


# --------------------------------------------------------------------------- #
# Разбор карточки тайтла
# --------------------------------------------------------------------------- #

def _year(date_str: str | None) -> int | None:
    try:
        return int(str(date_str or "")[:4])
    except ValueError:
        return None


def _people(cast, limit: int = 25) -> list[Person]:
    out = []
    for i, c in enumerate(cast or []):
        if i >= limit:
            break
        roles = c.get("roles")           # aggregate_credits у сериалов
        role = (roles[0].get("character", "") if roles else c.get("character", "")) or ""
        out.append(Person(name=c.get("name", ""), role=role,
                          order=c.get("order", i),
                          thumb=tmdb.image_url(c.get("profile_path"), "original") or ""))
    return out


def _crew(crew, jobs=(), department="") -> list[Person]:
    seen, out = set(), []
    for c in crew or []:
        if (jobs and c.get("job") in jobs) or (department and c.get("department") == department):
            name = c.get("name", "")
            if name and name not in seen:
                seen.add(name)
                out.append(Person(name=name, role=c.get("job", "")))
    return out


# --------------------------------------------------------------------------- #
# Альтернативная нумерация сезонов (episode groups)
# --------------------------------------------------------------------------- #

def _group_season_number(subgroup: dict, index: int) -> int:
    """Номер сезона у подгруппы: из названия «Season 2», иначе по порядку."""
    m = re.search(r"(\d{1,2})", subgroup.get("name") or "")
    if m:
        return int(m.group(1))
    return int(subgroup.get("order", index)) + 1


def _score_group(detail: dict, season_sizes: dict) -> int:
    """Насколько разбивка совпала с диском: +1 за каждый сезон точного размера.

    Совпадение по числу серий — единственная защита от кривого сопоставления.
    Промахнёмся — в .nfo уедут описания чужих серий, поэтому ниже берутся
    только те сезоны, что совпали точно.
    """
    score = 0
    for i, sub in enumerate(detail.get("groups", [])):
        number = _group_season_number(sub, i)
        if season_sizes.get(number) == len(sub.get("episodes", [])):
            score += 1
    return score


def renumbering_map(detail: dict, season_sizes: dict) -> dict:
    """Подгруппы → {(сезон на диске, серия): (сезон TMDb, серия TMDb)}.

    Берём только сезоны, у которых число серий совпало с диском.
    """
    mapping = {}
    for i, sub in enumerate(detail.get("groups", [])):
        number = _group_season_number(sub, i)
        episodes = sub.get("episodes", [])
        if season_sizes.get(number) != len(episodes):
            continue
        for position, ep in enumerate(episodes, start=1):
            src, dst = ep.get("season_number"), ep.get("episode_number")
            if src is not None and dst is not None:
                mapping[(number, position)] = (src, dst)
    return mapping


def find_renumbering(tmdb_id: int, api_key: str, season_sizes: dict,
                     language: str = "en-US", limit: int = 4) -> dict:
    """Ищет в episode groups разбивку, совпадающую с раскладкой на диске.

    Возвращает таблицу перенумерации или пустой словарь, если подходящей нет.
    Запрашивается только при промахе по обычным сезонам, так что лишних
    обращений к API в обычной жизни не возникает.
    """
    try:
        groups = tmdb.episode_groups(tmdb_id, api_key)
    except net.NetError:
        return {}
    best, best_score = {}, 0
    for meta in groups[:limit]:
        if not meta.get("id"):
            continue
        try:
            detail = tmdb.episode_group(meta["id"], api_key, language=language)
        except net.NetError:
            continue
        score = _score_group(detail, season_sizes)
        if score > best_score:
            best, best_score = renumbering_map(detail, season_sizes), score
    return best


def _movie_mpaa(release_dates) -> str:
    for block in (release_dates or {}).get("results", []):
        if block.get("iso_3166_1") != "US":
            continue
        for rel in block.get("release_dates", []):
            cert = (rel.get("certification") or "").strip()
            if cert:
                return f"US:{cert}"
    return ""


def _tv_mpaa(content_ratings) -> str:
    for block in (content_ratings or {}).get("results", []):
        if block.get("iso_3166_1") == "US" and (block.get("rating") or "").strip():
            return f"US:{block['rating'].strip()}"
    return ""


# --------------------------------------------------------------------------- #
# Публичное API
# --------------------------------------------------------------------------- #

def search(kind: str, query: str, settings, year: int | None = None) -> list[SearchHit]:
    """Поиск тайтла по названию. Возвращает то, что показывается в диалоге выбора."""
    hits = []
    for r in tmdb.search(kind, query, settings.tmdb_key, year=year):
        title = r.get("title") or r.get("name") or ""
        date = r.get("release_date") or r.get("first_air_date")
        hits.append(SearchHit(
            kind=kind, tmdb_id=r.get("id"), title=title, year=_year(date),
            overview=r.get("overview") or "",
            poster_url=tmdb.image_url(r.get("poster_path"), "w185") or "",
        ))
    return hits


def _hit(kind: str, r: dict) -> SearchHit:
    date = r.get("release_date") or r.get("first_air_date")
    return SearchHit(kind=kind, tmdb_id=r.get("id"), title=r.get("title") or r.get("name") or "",
                     year=_year(date), overview=r.get("overview") or "",
                     poster_url=tmdb.image_url(r.get("poster_path"), "w185") or "")


_QUERY_YEAR = re.compile(r"^(.*\S)\s*\((\d{4})\)\s*$")


def search_any(query: str, settings) -> list[SearchHit]:
    """Фильмы и сериалы сразу — когда вид заранее не выбран (поиск раздач).

    Год в скобках в конце («City Hunter (2019)» — так подставляется название папки) —
    подсказка: тайтлы этого года ищутся ещё отдельно, с годом, и идут первыми. Без
    него TMDb по «City Hunter» ставит фильм 2019 года лишь на 23-е место — за первой
    страницей выдачи."""
    m = _QUERY_YEAR.match(query or "")
    title, year = (m.group(1), int(m.group(2))) if m else (query, None)
    key, lang = settings.tmdb_key, settings.meta_language
    hits = [_hit(MOVIE if r["media_type"] == "movie" else TV, r)
            for r in tmdb.search_multi(title, key, language=lang)]
    if year:
        for kind in (MOVIE, TV):
            hits += [_hit(kind, r) for r in tmdb.search(kind, title, key, year=year, language=lang)]
        seen, unique = set(), []
        for h in hits:
            if (h.kind, h.tmdb_id) not in seen:
                seen.add((h.kind, h.tmdb_id))
                unique.append(h)
        # Тот же год — первыми, соседний (премьера в конце года) — следом.
        hits = sorted(unique, key=lambda h: 0 if h.year == year
                      else 1 if h.year and abs(h.year - year) == 1 else 2)
    return hits


def hit_by_id(kind: str, tmdb_id: int, settings) -> SearchHit | None:
    """Карточка тайтла по номеру TMDb — когда он уже известен (из .nfo папки)."""
    fetch = tmdb.movie if kind == MOVIE else tmdb.tv
    data = fetch(tmdb_id, settings.tmdb_key, language=settings.meta_language)
    return _hit(kind, data) if data.get("id") else None


def search_by_imdb(imdb_id: str, settings) -> list[SearchHit]:
    """Поиск по вставленному IMDb-ID — запасной путь, когда название не находится."""
    data = tmdb.find_by_imdb(imdb_id, settings.tmdb_key)
    hits = []
    for kind, key in ((MOVIE, "movie_results"), (TV, "tv_results")):
        for r in data.get(key, []) or []:
            date = r.get("release_date") or r.get("first_air_date")
            hits.append(SearchHit(
                kind=kind, tmdb_id=r.get("id"),
                title=r.get("title") or r.get("name") or "", year=_year(date),
                overview=r.get("overview") or "",
                poster_url=tmdb.image_url(r.get("poster_path"), "w185") or "",
            ))
    return hits


def _season_episodes(tmdb_id: int, number: int, key: str, lang: str,
                     dual: bool) -> dict[int, EpisodeInfo]:
    """Серии одного сезона TMDb, ключ — номер серии в нумерации TMDb."""
    loc_season, *other = together(
        [lambda: tmdb.season(tmdb_id, number, key, language=lang)]
        + ([lambda: tmdb.season(tmdb_id, number, key, language="en-US")] if dual else []))
    eng_season = other[0] if other else loc_season
    eng_by_num = {e.get("episode_number"): e for e in eng_season.get("episodes", [])}
    out: dict[int, EpisodeInfo] = {}
    for e in loc_season.get("episodes", []):
        num = e.get("episode_number")
        if num is None:
            continue
        en = eng_by_num.get(num, {})
        out[num] = EpisodeInfo(
            season=number, episode=num,
            title=e.get("name") or en.get("name") or "",
            title_en=en.get("name") or e.get("name") or "",
            plot=e.get("overview") or en.get("overview") or "",
            aired=e.get("air_date") or "",
            runtime=e.get("runtime") or None,
            rating=Rating(e.get("vote_average") or None, e.get("vote_count") or None),
            tmdb_id=e.get("id"),
            directors=_crew(e.get("crew"), jobs=("Director",)),
            writers=_crew(e.get("crew"), department="Writing"),
            guests=_people(e.get("guest_stars"), limit=10),
        )
    return out


def fetch(kind: str, tmdb_id: int, settings, seasons=(), season_sizes=None,
          progress=None, art_seasons=None) -> MediaInfo:
    """Полная карточка тайтла: метаданные на двух языках, рейтинги, арт.

    `seasons` — номера сезонов, которые реально есть на диске: серии и постеры
    качаем только для них, а не для всего сериала. `season_sizes` — сколько в
    каждом из них серий; по этим числам подбирается альтернативная разбивка,
    если обычные сезоны TMDb с диском не сошлись. `art_seasons` — постеры не для
    сезонов TMDb, а для этих: аниме со сквозной нумерацией, разложенное по сезонам
    трекеров (у Fanart.tv сезоны — по TheTVDB, они делят так же).
    """
    key = settings.tmdb_key
    lang = settings.meta_language
    dual = lang != "en-US"

    def step(text):
        if progress:
            progress(text)

    step("Карточка тайтла…")
    card = tmdb.movie if kind == MOVIE else tmdb.tv
    loc, *other = together([lambda: card(tmdb_id, key, language=lang)]
                            + ([lambda: card(tmdb_id, key, language="en-US")] if dual else []))
    eng = other[0] if other else loc

    ext = loc.get("external_ids") or {}
    ids = {
        "tmdb": str(tmdb_id),
        "imdb": ext.get("imdb_id") or "",
        "tvdb": str(ext.get("tvdb_id") or ""),
    }

    info = MediaInfo(
        kind=kind, tmdb_id=tmdb_id, imdb_id=ids["imdb"], tvdb_id=ids["tvdb"],
        original_language=loc.get("original_language") or "",
        # Жанры и студии берём из английского ответа — так в текущей медиатеке.
        genres=[g.get("name", "") for g in eng.get("genres", [])],
        countries=[c.get("iso_3166_1", "") for c in eng.get("production_countries", [])],
        rating_tmdb=Rating(loc.get("vote_average") or None, loc.get("vote_count") or None),
        plot=loc.get("overview") or eng.get("overview") or "",
        tagline=loc.get("tagline") or eng.get("tagline") or "",
    )

    if kind == MOVIE:
        info.title = loc.get("title") or ""
        info.title_en = eng.get("title") or ""
        info.original_title = loc.get("original_title") or ""
        info.premiered = loc.get("release_date") or ""
        info.runtime = loc.get("runtime") or None
        info.mpaa = _movie_mpaa(loc.get("release_dates"))
        info.outline = info.plot
        info.studios = [c.get("name", "") for c in eng.get("production_companies", [])]
        credits = loc.get("credits") or {}
        info.actors = _people(credits.get("cast"))
        info.directors = _crew(credits.get("crew"), jobs=("Director",))
        info.writers = _crew(credits.get("crew"), department="Writing")
        coll = loc.get("belongs_to_collection") or {}
        if coll.get("id"):
            step("Коллекция…")
            eng_coll, *other = together(
                [lambda: tmdb.collection(coll["id"], key, language="en-US")]
                + ([lambda: tmdb.collection(coll["id"], key, language=lang)] if dual else []))
            loc_coll = other[0] if other else eng_coll
            info.set_id = int(coll["id"])
            info.set_names = set_names({"name": coll.get("name"), **eng_coll}, loc_coll)
            info.set_overview = loc_coll.get("overview") or ""
            # Картинки — на языке описаний: TMDb сам подставит другую, если такой нет.
            poster = loc_coll.get("poster_path") or eng_coll.get("poster_path") or coll.get("poster_path")
            fanart = (loc_coll.get("backdrop_path") or eng_coll.get("backdrop_path")
                      or coll.get("backdrop_path"))
            info.set_poster = tmdb.image_url(poster, settings.poster_size) or ""
            info.set_fanart = tmdb.image_url(fanart, settings.fanart_size) or ""
    else:
        info.title = loc.get("name") or ""
        info.title_en = eng.get("name") or ""
        info.original_title = loc.get("original_name") or ""
        info.premiered = loc.get("first_air_date") or ""
        runtimes = loc.get("episode_run_time") or []
        info.runtime = runtimes[0] if runtimes else None
        info.mpaa = _tv_mpaa(loc.get("content_ratings"))
        info.status = loc.get("status") or ""
        info.studios = [n.get("name", "") for n in eng.get("networks", [])]
        info.countries = list(eng.get("origin_country") or [])
        info.actors = _people((loc.get("aggregate_credits") or {}).get("cast"))
        info.directors = _crew((loc.get("aggregate_credits") or {}).get("crew"),
                               jobs=("Director",))

    info.year = _year(info.premiered)
    info.name_language = resolve_name_language(
        metaconf.name_language_for(settings, kind, tmdb_id),
        info.original_language, lang)
    if kind == MOVIE:
        info.set_name = pick_set_name(info.set_names, info.name_language,
                                      info.original_language, lang)
        info.set_off = not metaconf.in_collection(settings, kind, tmdb_id)

    season_numbers = sorted({int(s) for s in seasons}) if kind == TV else []
    art_numbers = (sorted({int(s) for s in seasons}) if art_seasons is None
                   else sorted({int(s) for s in art_seasons}))
    # Остальное друг от друга не зависит — всё разом.
    step("Серии, рейтинг и картинки…" if kind == TV else "Рейтинг и картинки…")
    (value, votes), tmdb_art, fanart_art, *parts = together([
        lambda: (omdb.rating(info.imdb_id, settings.omdb_key)
                 if info.imdb_id and settings.has_omdb() else (None, None)),
        lambda: _collect_tmdb_art(kind, tmdb_id, key, art_numbers, settings, info.original_language),
        lambda: _collect_fanart_art(kind, ids, art_numbers, settings),
        *(lambda n=n: _season_episodes(tmdb_id, n, key, lang, dual) for n in season_numbers)])
    if info.imdb_id and settings.has_omdb():
        info.rating_imdb = Rating(value, votes)

    # Запоминаем, был ли у сериала свой runtime: если нет, возьмём его из серий
    # ниже. У многих сериалов TMDb отдаёт episode_run_time пустым, а Kodi ждёт
    # число — в файлах tinyMediaManager оно проставлено.
    need_runtime = kind == TV and not info.runtime
    if kind == TV and season_numbers:
        cache: dict[int, dict[int, EpisodeInfo]] = dict(zip(season_numbers, parts))
        for n in season_numbers:
            for num, ep in cache[n].items():
                info.episodes[(n, num)] = ep

        # Сезоны, которых у TMDb в обычной структуре нет. Самый частый случай —
        # аниме: «Solo Leveling» там один сезон из 25 серий, а на диске два.
        # Официальная разбивка лежит в episode groups, ищем её там.
        missing = [n for n in season_numbers if not cache.get(n)]
        if missing and season_sizes:
            step("Альтернативная нумерация…")
            mapping = find_renumbering(tmdb_id, key, season_sizes, language=lang)
            for (disk_season, disk_ep), (src_season, src_ep) in sorted(mapping.items()):
                if disk_season not in missing:
                    continue
                if src_season not in cache:
                    step(f"Сезон {src_season} (по группе)…")
                    cache[src_season] = _season_episodes(tmdb_id, src_season, key, lang, dual)
                found = cache[src_season].get(src_ep)
                if found is None:
                    continue
                # Номера в .nfo должны совпасть с именем файла на диске, иначе
                # Kodi не свяжет их: так же это записано в файлах от tmm.
                info.episodes[(disk_season, disk_ep)] = replace(
                    found, season=disk_season, episode=disk_ep)

    if need_runtime:
        lengths = sorted(e.runtime for e in info.episodes.values() if e.runtime)
        if lengths:
            info.runtime = lengths[len(lengths) // 2]     # медиана, а не первая серия:
                                                          # пилот и финал часто длиннее
    info.art = tmdb_art + fanart_art
    if kind == TV:
        missing = [n for n in art_numbers if n > 0 and not art_of(info.art, ART_SEASON, n)]
        info.art += _collect_tvmaze_art(ids, missing)
    return info
