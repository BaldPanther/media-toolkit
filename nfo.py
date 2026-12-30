"""Генерация Kodi-метаданных: movie.nfo, tvshow.nfo и .nfo для каждой серии.

Состав тегов повторяет файлы, которые в этой медиатеке уже написал
tinyMediaManager, — чтобы после перехода на свой скрапер карточки в Kodi
выглядели ровно так же. Часть тегов tmm (`<streamdetails>`, `<dateadded>`) описывает
сам медиафайл, а не тайтл; Kodi добывает это сам при сканировании, поэтому мы их не
пишем. Исключение — `<original_filename>`: имя файла в раздаче до переименования. По
нему потом видно, какой это источник (WEB-DL, BDRip), — Kodi его не знает.

Отметки просмотра — `<watched>`, `<playcount>`, `<userrating>` — при перезаписи
переносятся из старого файла (`read_watch_state`). Без этого повторный прогон
сбрасывал бы историю просмотра.

Модуль чистый: на входе модели из `metadata.py`, на выходе строка XML.
"""
from __future__ import annotations

import datetime as _dt
import html
import re
import xml.etree.ElementTree as ET
from pathlib import Path

import metadata

GENERATOR = "media-toolkit"


def _text(parent: ET.Element, tag: str, value=None, **attrs) -> ET.Element:
    el = ET.SubElement(parent, tag, {k: str(v) for k, v in attrs.items()})
    el.text = "" if value is None else str(value)
    return el


def _serialize(root: ET.Element) -> str:
    """Дерево → строка с декларацией и отступами.

    Экранирование `&`, `<`, кавычек делает ElementTree — руками ничего не клеим.
    """
    ET.indent(root, space="  ")
    body = ET.tostring(root, encoding="unicode")
    today = _dt.date.today().isoformat()
    return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            f"<!--created on {today} by {GENERATOR}-->\n" + body + "\n")


# --------------------------------------------------------------------------- #
# Отметки просмотра из существующего файла
# --------------------------------------------------------------------------- #

_WATCH_TAGS = ("watched", "playcount", "userrating", "lastplayed", "dateadded")


def read_tmdb_id(path) -> int | None:
    """Номер TMDb из .nfo тайтла (`<uniqueid type="tmdb">`), если он там есть.

    Читается регуляркой, а не разбором XML: .nfo от tinyMediaManager бывает с
    мусором после корня, а номер нужен и из такого.
    """
    p = Path(path)
    try:
        text = p.read_text("utf-8", errors="replace") if p.is_file() else ""
    except OSError:
        return None
    m = re.search(r'<uniqueid[^>]*\btype="tmdb"[^>]*>\s*(\d+)\s*</uniqueid>', text, re.I)
    return int(m.group(1)) if m else None


def read_set_name(path) -> str:
    """Коллекция фильма из movie.nfo: `<set><name>…</name></set>` (так пишут Kodi и
    программа) или старое `<set>…</set>`. Нет — пустая строка. Регуляркой, как
    `read_tmdb_id`."""
    p = Path(path)
    try:
        text = p.read_text("utf-8", errors="replace") if p.is_file() else ""
    except OSError:
        return ""
    m = re.search(r"<set>\s*(?:<name>(.*?)</name>|([^<]+?)\s*</set>)", text, re.I | re.S)
    if not m:
        return ""
    return html.unescape((m.group(1) or m.group(2) or "").strip())


def read_movie(path) -> dict | None:
    """Коротко о фильме из movie.nfo — одним чтением файла: номер TMDb, название, год,
    коллекция (имя, описание, её номер TMDb — `tmdbSet`, как пишет и tinyMediaManager).
    None — файла нет или не читается. Регулярками, как `read_tmdb_id`."""
    try:
        text = Path(path).read_text("utf-8", errors="replace")
    except OSError:
        return None

    def tag(name: str, body: str = text) -> str:
        m = re.search(rf"<{name}>(.*?)</{name}>", body, re.I | re.S)
        return html.unescape(m.group(1).strip()) if m else ""

    def number(kind: str) -> int:
        m = re.search(rf'<uniqueid[^>]*\btype="{kind}"[^>]*>\s*(\d+)\s*</uniqueid>', text, re.I)
        return int(m.group(1)) if m else 0

    block = re.search(r"<set>(.*?)</set>", text, re.I | re.S)
    inner = block.group(1) if block else ""
    name = tag("name", inner) if "<" in inner else html.unescape(inner.strip())
    return {"tmdb_id": number("tmdb"), "title": tag("title"), "original": tag("originaltitle"),
            "year": tag("year"), "set_name": name, "set_overview": tag("overview", inner),
            "set_id": number("tmdbSet")}


def read_watch_state(path) -> dict:
    """Забирает из существующего .nfo то, что принадлежит пользователю, а не TMDb."""
    p = Path(path)
    if not p.is_file():
        return {}
    try:
        text = p.read_text("utf-8", errors="replace")
    except OSError:
        return {}
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        # У многосерийного файла в .nfo несколько корней подряд — для XML это
        # ошибка, но именно так Kodi хранит такие серии. Оборачиваем и берём
        # отметки первого блока. Декларацию перед этим снимаем: внутри
        # элемента она недопустима.
        body = re.sub(r"^\s*<\?xml[^>]*\?>", "", text, count=1)
        try:
            root = ET.fromstring(f"<nfo>{body}</nfo>")
        except ET.ParseError:
            return {}
        first = next(iter(root), None)
        if first is None:
            return {}
        root = first
    state = {}
    for tag in _WATCH_TAGS + ("original_filename",):
        el = root.find(tag)
        if el is not None and (el.text or "").strip():
            state[tag] = el.text.strip()
    return state


def _watch(parent: ET.Element, preserve: dict | None) -> None:
    preserve = preserve or {}
    _text(parent, "watched", preserve.get("watched", "false"))
    _text(parent, "playcount", preserve.get("playcount", "0"))
    for tag in ("lastplayed", "dateadded", "original_filename"):
        if preserve.get(tag):
            _text(parent, tag, preserve[tag])


def read_source_hint(path) -> tuple[str, str]:
    """(исходное имя файла, тег <source>) из .nfo фильма или серии — откуда файл.
    Пишут и tinyMediaManager («BLURAY»), и эта программа (только имя)."""
    try:
        text = Path(path).read_text("utf-8", errors="replace")
    except OSError:
        return "", ""
    name = re.search(r"<original_filename>([^<]*)</original_filename>", text)
    source = re.search(r"<source>([^<]*)</source>", text)
    return (name.group(1).strip() if name else "", source.group(1).strip() if source else "")


def set_original_filename(path, name: str) -> None:
    """Новый файл встал на место прежнего (новая версия фильма), а .nfo оставлен:
    исходное имя в нём — уже от нового. Остальное в файле не трогаем."""
    p = Path(path)
    try:
        text = p.read_text("utf-8")
    except (OSError, UnicodeDecodeError):     # не UTF-8 — переписав, испортили бы
        return
    tag = f"<original_filename>{_escape(name)}</original_filename>"
    if "<original_filename>" in text:
        text = re.sub(r"<original_filename>[^<]*</original_filename>", lambda m: tag, text, count=1)
    else:
        text = re.sub(r"(\s*)</movie>", lambda m: f"{m.group(1)}  {tag}{m.group(1)}</movie>", text, count=1)
    write(p, text)


def set_movie_set(path, name: str, overview: str = "", set_id: int = 0) -> None:
    """Коллекция в лежащем movie.nfo: выбрали «отдельно» или снова «в коллекцию», а
    .nfo по политике не переписывается; фильм добавили в коллекцию на «Коллекциях».
    Меняется только `<set>` (и дописывается номер коллекции TMDb `set_id`, если его в
    файле нет), остальное — как было. Пустое `name` — коллекцию убрать."""
    p = Path(path)
    try:
        text = p.read_text("utf-8")
    except (OSError, UnicodeDecodeError):     # не UTF-8 — переписав, испортили бы
        return
    text = re.sub(r"\s*<set>.*?</set>", "", text, flags=re.S | re.I)
    if name:
        block = f"<set><name>{_escape(name)}</name><overview>{_escape(overview)}</overview></set>"
        if set_id and not re.search(r'<uniqueid[^>]*\btype="tmdbSet"', text, re.I):
            block += f'<uniqueid type="tmdbSet" default="false">{int(set_id)}</uniqueid>'
        text = re.sub(r"(\s*)</movie>", lambda m: f"{m.group(1)}  {block}{m.group(1)}</movie>",
                      text, count=1)
    write(p, text)


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


# --------------------------------------------------------------------------- #
# Общие блоки
# --------------------------------------------------------------------------- #

def _ratings(parent: ET.Element, info, preserve: dict | None) -> None:
    """<ratings>: IMDb первым и по умолчанию, если он есть — как у tinyMediaManager."""
    block = ET.SubElement(parent, "ratings")
    entries = []
    if info.rating_imdb:
        entries.append(("imdb", info.rating_imdb))
    if info.rating_tmdb:
        entries.append(("themoviedb", info.rating_tmdb))
    for i, (name, rating) in enumerate(entries):
        el = ET.SubElement(block, "rating",
                           {"default": "true" if i == 0 else "false",
                            "max": "10", "name": name})
        _text(el, "value", round(rating.value, 1))
        _text(el, "votes", rating.votes or 0)
    _text(parent, "userrating", (preserve or {}).get("userrating", "0"))


def _unique_ids(parent: ET.Element, info, default_type: str) -> None:
    ids = [("tmdb", str(info.tmdb_id or "")), ("imdb", info.imdb_id),
           ("tvdb", info.tvdb_id)]
    if getattr(info, "in_set", False) and info.set_id:
        # Номер коллекции: по нему она узнаётся под любым именем (`library.known_set`).
        ids.append(("tmdbSet", str(info.set_id)))
    present = [(t, v) for t, v in ids if v]
    if not any(t == default_type for t, _ in present) and present:
        default_type = present[0][0]
    for id_type, value in present:
        _text(parent, "uniqueid", value, type=id_type,
              default="true" if id_type == default_type else "false")


def _art_thumbs(parent: ET.Element, art: dict | None, season_art: dict | None = None) -> None:
    """<thumb aspect="…"> и <fanart> — теми же URL, что скачаны на диск.

    Kodi берёт картинки с диска по именам файлов; эти теги нужны, чтобы при
    обновлении из .nfo он знал исходники, и чтобы файл совпадал по составу
    с тем, что писал tinyMediaManager.
    """
    art = art or {}
    if art.get(metadata.ART_POSTER):
        _text(parent, "thumb", art[metadata.ART_POSTER], aspect="poster")
    if art.get(metadata.ART_LOGO):
        _text(parent, "thumb", art[metadata.ART_LOGO], aspect="clearlogo")
    for season, url in sorted((season_art or {}).items()):
        _text(parent, "thumb", url, aspect="poster", season=season, type="season")
    if art.get(metadata.ART_FANART):
        block = ET.SubElement(parent, "fanart")
        _text(block, "thumb", art[metadata.ART_FANART])


def _people(parent: ET.Element, info) -> None:
    for genre in info.genres:
        _text(parent, "genre", genre)
    for studio in info.studios:
        _text(parent, "studio", studio)
    for person in info.writers:
        _text(parent, "credits", person.name)
    for person in info.directors:
        _text(parent, "director", person.name)
    for person in info.actors:
        actor = ET.SubElement(parent, "actor")
        _text(actor, "name", person.name)
        _text(actor, "role", person.role)
        _text(actor, "order", person.order)
        if person.thumb:
            _text(actor, "thumb", person.thumb)


# --------------------------------------------------------------------------- #
# Фильм
# --------------------------------------------------------------------------- #

def make_movie_nfo(info, art: dict | None = None, preserve: dict | None = None) -> str:
    root = ET.Element("movie")
    _text(root, "title", info.title or info.title_en)
    _text(root, "originaltitle", info.original_title or info.title_en)
    _text(root, "sorttitle")
    _text(root, "year", info.year or "")
    _ratings(root, info, preserve)
    if info.in_set:
        block = ET.SubElement(root, "set")
        _text(block, "name", info.set_name)
        _text(block, "overview", info.set_overview)
    _text(root, "plot", info.plot)
    _text(root, "outline", info.outline)
    _text(root, "tagline", info.tagline)
    _text(root, "runtime", info.runtime or "")
    _art_thumbs(root, art)
    _text(root, "mpaa", info.mpaa)
    _text(root, "certification", info.mpaa)
    if info.imdb_id:
        _text(root, "id", info.imdb_id)
    if info.tmdb_id:
        _text(root, "tmdbid", info.tmdb_id)
    _unique_ids(root, info, "imdb")
    for country in info.countries:
        _text(root, "country", country)
    _text(root, "premiered", info.premiered)
    _watch(root, preserve)
    _people(root, info)
    return _serialize(root)


# --------------------------------------------------------------------------- #
# Сериал
# --------------------------------------------------------------------------- #

def make_tvshow_nfo(info, art: dict | None = None, season_art: dict | None = None,
                    preserve: dict | None = None) -> str:
    root = ET.Element("tvshow")
    title = info.title or info.title_en
    _text(root, "title", title)
    _text(root, "originaltitle", info.original_title or info.title_en)
    _text(root, "showtitle", title)
    _text(root, "sorttitle")
    _text(root, "year", info.year or "")
    _ratings(root, info, preserve)
    _text(root, "outline")
    _text(root, "plot", info.plot)
    _text(root, "tagline", info.tagline)
    _text(root, "runtime", info.runtime or "")
    _art_thumbs(root, art, season_art)
    _text(root, "mpaa", info.mpaa)
    _text(root, "certification", info.mpaa)
    if info.tvdb_id:
        _text(root, "id", info.tvdb_id)
    if info.imdb_id:
        _text(root, "imdbid", info.imdb_id)
    if info.tmdb_id:
        _text(root, "tmdbid", info.tmdb_id)
    _unique_ids(root, info, "tvdb")
    for country in info.countries:
        _text(root, "country", country)
    _text(root, "premiered", info.premiered)
    _text(root, "status", info.status)
    _watch(root, preserve)
    _people(root, info)
    return _serialize(root)


# --------------------------------------------------------------------------- #
# Серия
# --------------------------------------------------------------------------- #

def episode_blocks(path) -> int:
    """Сколько `<episodedetails>` в .nfo серии. Больше одного — старый .nfo файла из
    нескольких серий («S01E02-E03»: по блоку на серию, как ждал Kodi 21)."""
    try:
        return Path(path).read_text("utf-8", errors="replace").count("<episodedetails")
    except OSError:
        return 0


def make_episode_nfo(info, episode, preserve: dict | None = None) -> str:
    """`.nfo` серии. У файла из нескольких серий — тоже один блок: серии склеены
    заранее (`metadata.join_episodes`), Kodi покажет файл одной карточкой."""
    root = ET.Element("episodedetails")
    _text(root, "title", metadata.real_title(episode.title, episode.title_en)
          or episode.title or episode.title_en)
    _text(root, "originaltitle", episode.title_en)
    _text(root, "showtitle", info.title or info.title_en)
    _text(root, "season", episode.season)
    _text(root, "episode", episode.episode)
    if episode.tmdb_id:
        _text(root, "uniqueid", episode.tmdb_id, type="tmdb", default="true")
    block = ET.SubElement(root, "ratings")
    if episode.rating:
        el = ET.SubElement(block, "rating",
                           {"default": "true", "max": "10", "name": "themoviedb"})
        _text(el, "value", round(episode.rating.value, 1))
        _text(el, "votes", episode.rating.votes or 0)
    _text(root, "userrating", (preserve or {}).get("userrating", "0"))
    _text(root, "plot", episode.plot)
    _text(root, "runtime", episode.runtime or info.runtime or "")
    _text(root, "mpaa", info.mpaa)
    _text(root, "premiered", episode.aired)
    _text(root, "aired", episode.aired)
    if episode.thumb:
        _text(root, "thumb", episode.thumb)
    _watch(root, preserve)
    for studio in info.studios:
        _text(root, "studio", studio)
    # Съёмочная группа и гости — у каждой серии свои; общий состав сериала
    # лежит в tvshow.nfo и здесь не дублируется.
    for person in episode.writers:
        _text(root, "credits", person.name)
    for person in episode.directors:
        _text(root, "director", person.name)
    for person in episode.guests:
        actor = ET.SubElement(root, "actor")
        _text(actor, "name", person.name)
        _text(actor, "role", person.role)
        _text(actor, "order", person.order)
        if person.thumb:
            _text(actor, "thumb", person.thumb)
    return _serialize(root)


# --------------------------------------------------------------------------- #
# Запись
# --------------------------------------------------------------------------- #

def write(path, content: str) -> None:
    """Записывает готовый .nfo.

    Отметки просмотра переносит не эта функция, а `read_watch_state` на входе
    в `make_*_nfo` — вызывающий обязан прочитать старый файл до записи нового.
    """
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
