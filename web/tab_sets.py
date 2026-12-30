"""Раздел «Коллекции»: собрать фильмы в коллекцию, создать свою, переименовать, выбрать
картинки. Что лежит на диске и как это меняется — `moviesets.py`; здесь — страница.

Рабочая папка наверху к разделу не относится: он про всю медиатеку. Список читается с диска
при каждом открытии, и перед каждой переменой — ещё раз: фильмы раскладывают и автоматика,
и «Медиатека».
"""
from __future__ import annotations

import base64
import binascii
from pathlib import Path

from flask import Blueprint, abort, current_app, jsonify, request, send_file

import arrange
import busy
import kodisync
import library
import metaconf
import moviesets
import qbit
import tmdb
from web import replies
from web.replies import Info, UserError

bp = Blueprint("sets", __name__)
# Вкладка, на которой страница показывает итог здешних операций (Job.tabs).
TABS = ("sets",)
PICTURE_LIMIT = 25 * 1024 * 1024
_TITLES = {moviesets.POSTER: "Постер", moviesets.FANART: "Фон"}


def _plural(n: int, one: str, few: str, many: str) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return f"{n} {one}"
    if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14):
        return f"{n} {few}"
    return f"{n} {many}"


def _films(n: int) -> str:
    return _plural(n, "фильм", "фильма", "фильмов")


class SetsTab:
    def __init__(self, state):
        self.st = state
        self.lookup = moviesets.Lookup()
        self.loaded = False
        self.films: list[moviesets.Film] = []
        self.sets: list[moviesets.MovieSet] = []
        self.offers: list[moviesets.Suggestion] = []
        self.art_dir: Path | None = None
        self.unready = 0                # фильмов без movie.nfo: в коллекцию их не добавить
        self.tmdb_error = ""

    def read(self, settings) -> None:
        """Перечитать медиатеку с диска; коллекции TMDb — те, что уже известны."""
        films = moviesets.read_films(settings.movies_roots)
        sets = moviesets.read_sets(films)
        offers = moviesets.suggestions(films, sets, self.lookup, settings)
        with self.st.lock:
            self.films, self.sets, self.offers = films, sets, offers

    def by_name(self, name: str) -> moviesets.MovieSet | None:
        return next((s for s in self.sets if s.key == name.strip().casefold()), None)

    def film(self, path: str) -> moviesets.Film | None:
        return next((f for f in self.films if str(f.folder) == path), None)

    # ------------------------------------------------------- для страницы --
    def _picture(self, movie_set, kind: str) -> str:
        path = self.picture(movie_set.name, kind)
        if path is None:
            return ""
        try:
            stamp = int(path.stat().st_mtime)
        except OSError:
            stamp = 0
        return f"/api/sets/picture/{kind}?{_query(name=movie_set.name, v=stamp)}"

    def picture(self, name: str, kind: str) -> Path | None:
        if self.art_dir is None:
            return None
        return moviesets.picture_file(moviesets.set_dir(self.art_dir, name), kind)

    def defaults(self, films, names) -> dict:
        """Картинки из TMDb — коллекции оттуда, у которой своих ещё нет: {вид: адрес}."""
        found = self.lookup.of(films) if films else None
        if found is None or self.art_dir is None:
            return {}
        return {kind: url for kind, url in ((moviesets.POSTER, found.poster), (moviesets.FANART, found.fanart))
                if url and not any(self.picture(n, kind) for n in names)}

    def _set_dict(self, s: moviesets.MovieSet, settings) -> dict:
        found = self.lookup.of(s.films)
        shells = [f for f in s.films if f.shell is not None]
        apart = s.apart if len(s.films) > 1 else shells
        return {
            "name": s.name, "overview": s.overview, "count": len(s.films),
            "films": [str(f.folder) for f in s.films],
            "titles": [f.label for f in s.films],
            # Своё имя папки («Naked Gun»); обычное, по названию, показывать незачем.
            "folder": s.folder.name if s.folder and s.folder.name != library.sanitize_name(s.name) else "",
            "apart": len(apart), "shell": bool(shells),
            "poster": self._picture(s, moviesets.POSTER),
            "fanart": self._picture(s, moviesets.FANART),
            "own": found is None and bool(self.lookup.films),
            "better": moviesets.better_name(s, self.lookup, settings),
        }

    def to_dict(self) -> dict:
        settings = metaconf.load_settings()
        return {
            "loaded": self.loaded,
            "roots": bool(settings.movies_roots),
            "art_dir": str(self.art_dir) if self.art_dir else "",
            "unready": self.unready,
            "tmdb_error": self.tmdb_error,
            "sets": [self._set_dict(s, settings) for s in self.sets],
            "offers": [{"name": o.name, "into": o.into, "films": [str(f.folder) for f in o.films],
                        "titles": [f.label for f in o.films]} for o in self.offers],
            # `tmdb` — коллекция TMDb фильма, собран он в неё или нет: по ней в окне видно,
            # чьи это части, и подставляются имя и картинки.
            "films": [{"path": str(f.folder), "label": f.label, "set": f.set_name,
                       "folder": f.folder.name, "tmdb": self.lookup.set_id(f)} for f in self.films],
            "tmdb": {i: {"names": _names(s), "overview": s.overview, "poster": s.poster, "fanart": s.fanart}
                     for i, s in self.lookup.sets.items()},
        }


def _query(**params) -> str:
    from urllib.parse import urlencode
    return urlencode(params)


def _names(found: moviesets.TmdbSet) -> list[str]:
    """Имена коллекции в TMDb — подсказками под полем названия; первым — на языке описаний."""
    return list(dict.fromkeys(n for n in (found.names.get("local"), found.names.get("en")) if n))


def tab() -> SetsTab:
    return current_app.config["STATE"].tabs["sets"]


def setup(state) -> None:
    state.add_tab("sets", SetsTab(state))


@bp.post("/api/sets/scan")
def scan():
    """Прочитать коллекции медиатеки. Страница зовёт сама, когда раздел открывают."""
    t = tab()
    settings = metaconf.load_settings()
    if not settings.movies_roots:
        raise Info("Не заданы корни", "Укажите папку с фильмами в «Настройках» → «Корни библиотеки».")

    def work(job):
        job.progress(0, 0, "фильмы медиатеки…")
        t.read(settings)
        t.unready = sum(1 for p in library.find_unprocessed(
            metaconf.Settings(movies_roots=settings.movies_roots, extras_folder=settings.extras_folder),
            stop=job.cancelled) if "нет movie.nfo" in p.reasons or not p.path.is_dir())
        t.loaded = True
        t.st.touch()                    # список виден сразу, TMDb и Kodi — следом
        t.tmdb_error = t.lookup.load(t.films, settings, stop=job.cancelled, progress=job.progress)
        job.progress(0, 0, "папка картинок…")
        t.art_dir = arrange.set_art_dir(settings)
        t.read(settings)
        job.summary = f"Коллекций: {len(t.sets)}, фильмов: {len(t.films)}"

    job = t.st.jobs.start("Коллекции", work, tabs=TABS)
    return jsonify({"job": job.to_dict()})


# -------------------------------------------------------------- картинки --
@bp.get("/api/sets/picture/<kind>")
def picture(kind: str):
    """Картинка коллекции, как она лежит в папке картинок."""
    t = tab()
    found = t.by_name(request.args.get("name", "")) if kind in moviesets.PICTURES else None
    path = t.picture(found.name, kind) if found else None
    if path is None:
        abort(404)
    return send_file(path, max_age=0, conditional=True)


@bp.get("/api/sets/film-picture/<kind>")
def film_picture(kind: str):
    """Картинка из папки фильма — только фильма из списка."""
    film = tab().film(request.args.get("path", ""))
    path = moviesets.picture_file(film.folder, kind) if film and kind in moviesets.PICTURES else None
    if path is None:
        abort(404)
    return send_file(path, max_age=0, conditional=True)


def _chosen_films(t: SetsTab, paths) -> list[moviesets.Film]:
    films = [t.film(str(p)) for p in paths if isinstance(p, str)] if isinstance(paths, list) else []
    if any(f is None for f in films):
        raise UserError("Список устарел", "Фильм переехал или удалён. Обновите список коллекций.")
    return films


@bp.post("/api/sets/pictures")
def pictures():
    """Варианты картинки для выбранных фильмов: из папок фильмов и из TMDb."""
    t = tab()
    data = replies.body()
    kind = str(data.get("kind", ""))
    if kind not in moviesets.PICTURES:
        raise UserError("Неизвестный вид картинки", kind)
    films = _chosen_films(t, data.get("films"))
    items = moviesets.picture_options(kind, films, t.lookup, metaconf.load_settings())
    for item in items:
        if "film" in item:
            item["thumb"] = f"/api/sets/film-picture/{kind}?{_query(path=item['film'])}"
    return jsonify({"title": _TITLES[kind], "kind": kind, "items": items})


def _source(t: SetsTab, kind: str, value):
    """Выбранная на странице картинка → источник для `moviesets.write_picture`."""
    if not isinstance(value, dict):
        return None
    if value.get("data"):
        try:
            data = base64.b64decode(str(value["data"]).split(",", 1)[-1], validate=True)
        except (binascii.Error, ValueError):
            data = b""
        if len(data) > PICTURE_LIMIT or not data.startswith((b"\xff\xd8\xff", b"\x89PNG")):
            raise UserError("Не подходит картинка", "Нужен файл JPEG или PNG до 25 МБ.")
        return data
    if value.get("film"):
        film = _chosen_films(t, [value["film"]])[0]
        return moviesets.picture_file(film.folder, kind)
    url = str(value.get("url") or "")
    if url and not url.startswith(tmdb.IMAGE_BASE + "/"):
        raise UserError("Не подходит картинка", "Выберите её из списка или загрузите файлом.")
    return url or None


# ------------------------------------------------------------- сохранить --
@bp.post("/api/sets/save")
def save():
    """Коллекция — такой, как на странице: имя, описание, фильмы, картинки. `old` — имя
    той, что меняется; пусто — новая."""
    t = tab()
    t.st.jobs.ensure_idle()
    data = replies.body()
    settings = metaconf.load_settings()
    t.read(settings)
    old = None
    if data.get("old"):
        old = t.by_name(str(data["old"]))
        if old is None:
            raise UserError("Нет такой коллекции", "Её переименовали или убрали. Обновите список.")
    members = _chosen_films(t, data.get("films"))
    try:
        change = moviesets.plan_change(str(data.get("name", "")), str(data.get("overview", "")),
                                       members, old, t.films)
    except moviesets.CannotChange as e:
        raise UserError("Не получится", str(e)) from e
    art = {k: s for k in moviesets.PICTURES if (s := _source(t, k, data.get(k)))}
    if art and t.art_dir is None:
        raise UserError("Некуда положить картинку",
                        "Kodi берёт картинки коллекций из отдельной папки, а она не задана.\n"
                        "Укажите её в «Настройках» → «Корни библиотеки» → «Картинки коллекций».")
    art = {**t.defaults([f for f, _ in change.members],
                        [change.name] + ([old.name] if old else [])), **art}
    if old is not None and not change.moves and not art and (old.name, old.overview) == (
            change.name, change.overview) and not change.removed and all(
            f.set_name == change.name for f in members):
        raise Info("Менять нечего", "Коллекция уже такая.")

    replies.confirm("save", _question(change), _about(change, art), about=[
        change.name, change.overview, *(f"{a}|{b}" for a, b in change.moves),
        *(str(f.folder) for f, _ in change.members + change.removed)],
        yes=("Убрать" if not members else "Переименовать" if change.renamed
             else "Собрать" if change.moved_films() else "Сохранить"),
        danger=not members)
    lookup, art_dir = t.lookup, t.art_dir

    def work(job):
        with busy.hold(*change.folders(), cancel=job.cancelled) as mine:
            if not mine:                    # отменили, пока папку держала автоматика
                job.summary = "Отменено"
                return
            job.progress(0, 0, "раздачи qBittorrent…")
            torrents = _torrents(change, settings)
            result = moviesets.apply_change(
                change, art_dir, art, torrents, set_id=lookup.set_id,
                progress=lambda i, n, name: job.progress(i, n, name))
        _remember(lookup, change)
        for e in result.errors:
            t.st.log.add(f"✗ {e}")
        for note in change.notes:
            t.st.log.add(f"⚠ {note}")
        _follow_path(t.st, result.moved)
        _kodi_after(t.st, result, moviesets.set_dir(art_dir, change.name)
                    if art_dir is not None and members and (result.pictures or change.renamed) else None)
        t.read(metaconf.load_settings())        # вместе с тем, что только что решили
        parts = [f"перенесено папок {len(result.moved)}"] if result.moved else []
        parts += [f"movie.nfo {result.nfo}"] if result.nfo else []
        parts += [f"картинок {result.pictures}"] if result.pictures else []
        parts += [f"ошибок {len(result.errors)} - см. журнал"] if result.errors else []
        what = f"Коллекция «{change.name}»" + ("" if members else " убрана")
        job.summary = f"{what}: {', '.join(parts) or 'без изменений'}"
        t.st.log.add(job.summary)

    job = t.st.jobs.start("Коллекция", work, tabs=TABS)
    return jsonify({"job": job.to_dict()})


def _remember(lookup: moviesets.Lookup, change: moviesets.Change) -> None:
    """Что человек решил про коллекцию — чтобы раскладка и подсказки не спорили с ним.
    Убрал коллекцию TMDb — она не нужна целиком, вместе с частями, которые скачаются
    потом; свою или один фильм — отдельно эти фильмы."""
    members = [f for f, _ in change.members]
    removed = [f for f, _ in change.removed]
    wanted = lookup.of(members) if members else None
    unwanted = lookup.of(removed) if removed and not members else None
    metaconf.set_in_collections(
        library.MOVIE, [f.tmdb_id for f in members if f.tmdb_id],
        [f.tmdb_id for f in removed if f.tmdb_id] if unwanted is None else [],
        wanted=[wanted.id] if wanted else [], unwanted=[unwanted.id] if unwanted else [])


@bp.post("/api/sets/decline")
def decline():
    """«Не предлагать» у подсказки «Можно собрать»."""
    t = tab()
    t.st.jobs.ensure_idle()
    data = replies.body()
    films = _chosen_films(t, data.get("films"))
    found = t.lookup.of(films) if films else None
    if data.get("into") or found is None:           # коллекция есть — не нужны в ней эти фильмы
        metaconf.set_in_collections(library.MOVIE, [], [f.tmdb_id for f in films if f.tmdb_id])
    else:
        metaconf.set_in_collections(library.MOVIE, [], [], unwanted=[found.id])
    t.read(metaconf.load_settings())
    t.st.touch()
    return jsonify({"ok": True})


def _question(change: moviesets.Change) -> str:
    if not change.members:
        return f"Убрать коллекцию «{change.name}»?"
    return f"Собрать «{change.name}»?" if change.old is None else f"Изменить «{change.old.name}»?"


def _about(change: moviesets.Change, art: dict) -> str:
    if not change.members:
        moved = change.moved_films()
        return ("Фильмы останутся, но каждый сам по себе - и в Kodi, и на диске.\n"
                + (f"Выйдут из общей папки: {_films(moved)}\n" if moved else "")
                + "\nСама программа её больше не соберёт и не предложит. Передумаете - "
                  "«Создать коллекцию…».")
    lines = []
    if change.renamed:
        lines.append(f"Новое название: {change.name}")
    if change.members:
        lines.append(f"В коллекции: {_films(len(change.members))}")
    fresh = sum(1 for f, to in change.members if f.folder != to)
    if fresh:
        lines.append(f"Окажутся в папке «{change.target.name}»: {_films(fresh)}")
    if change.removed:
        lines.append("Выйдут из коллекции: " + ", ".join(f"«{f.label}»" for f, _ in change.removed))
    if art:
        lines.append("Запишутся картинки: " + ", ".join(_TITLES[k].lower() for k in art))
    lines += change.notes
    if change.moved_films():
        lines.append("\nФайлы раздач перенесёт qBittorrent. Kodi увидит переехавшие фильмы как "
                     "новые: отметка «просмотрено» у них может сброситься.")
    return "\n".join(lines)


def _torrents(change: moviesets.Change, settings):
    """Раздачи, чьи файлы переезжают. qBittorrent настроен, но не ответил — исключение:
    переносить без него — потерять раздачу."""
    qs = qbit.load_settings()
    if not change.moves or not qs.configured():
        return None
    client = qbit.connect(qs)
    pmap = qbit.resolve_map(client, qs, settings.tv_roots + settings.movies_roots)
    found = qbit.find_torrents([src for src, _ in change.moves], client, pmap)
    return qbit.TorrentFiles(client, found) if found else None


def _follow_path(st, moved) -> None:
    """Рабочая папка других вкладок переехала — открыта она же, под новым путём."""
    if not st.path:
        return
    now = moviesets._where(Path(st.path), moved)
    if now != Path(st.path):
        st.set_path(str(now))


def _kodi_after(st, result: moviesets.Result, pictures: Path | None) -> None:
    """Kodi: прежние места — очистить, новые — просканировать, а у фильмов, что остались на
    месте, коллекцию записать в его базу; картинки коллекции (`pictures`, их папка) —
    последними, когда она там уже есть. Очередью автоматики (`kodisync`)."""
    sync = getattr(getattr(st.tabs.get("torrents"), "autopilot", None), "kodi", None)
    if sync is None:
        return
    for src, _ in result.moved:
        sync.request(src, kodisync.CLEAN)
    for _, dst in result.moved:
        sync.request(moviesets._where(dst, result.moved), kodisync.SCAN)
    for folder in result.changed:
        if not any(dst == folder or dst in folder.parents for _, dst in result.moved):
            sync.request(folder, kodisync.SET)
    if pictures is not None:
        sync.request(pictures, kodisync.ART)
    meta = metaconf.load_settings()
    sync.flush(meta.tv_roots + meta.movies_roots)
