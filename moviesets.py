"""Коллекции фильмов медиатеки: что собрано, что можно собрать и как это поменять.

Коллекция в Kodi — это одинаковое имя в `<set>` у movie.nfo её фильмов; картинки к ней
Kodi берёт из отдельной папки (`arrange.set_art_dir`), а общая папка на диске — для
порядка. Базы программа не ведёт: всё читается из самих movie.nfo (`read_films`), поэтому
коллекции от tinyMediaManager и свои видны так же, как из TMDb.

Любая перемена — «собрать», «создать свою», «переименовать», «добавить или убрать фильм» —
это одно и то же: имя, описание и список фильмов, какими они должны стать. `plan_change`
сравнивает их с тем, что лежит, `apply_change` приводит диск в порядок: папки фильмов, их
movie.nfo и папку картинок. Файлы раздач переносит qBittorrent.
"""
from __future__ import annotations

import os
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import arrange
import kodi
import library
import metaconf
import metadata
import net
import nfo
import qbit
import tmdb

POSTER, FANART = "poster", "fanart"
PICTURES = (POSTER, FANART)
_EXTS = (".jpg", ".png")


# --------------------------------------------------------------------------- #
# Что есть в медиатеке
# --------------------------------------------------------------------------- #

@dataclass
class Film:
    folder: Path
    root: Path                     # корень фильмов, где он лежит
    group: Path | None = None      # папка-подборка над ним; папка раздачи — не она
    shell: Path | None = None      # папка раздачи, внутри которой он лежит
    tmdb_id: int = 0
    title: str = ""
    year: str = ""
    set_name: str = ""
    set_overview: str = ""
    set_id: int = 0                # номер коллекции TMDb, как записан в movie.nfo

    @property
    def label(self) -> str:
        title = self.title or self.folder.name
        return f"{title} ({self.year})" if self.year else title


@dataclass
class MovieSet:
    name: str
    films: list[Film] = field(default_factory=list)
    folder: Path | None = None     # общая папка: где лежит больше всего её фильмов
    overview: str = ""

    @property
    def key(self) -> str:
        return self.name.casefold()

    @property
    def apart(self) -> list[Film]:
        """Фильмы, которые лежат не в общей папке."""
        return [f for f in self.films if f.group is None or f.group != self.folder]


def read_films(roots) -> list[Film]:
    """Все разложенные фильмы медиатеки, по названию."""
    films = []
    for folder, root, group in library.movie_folders(roots):
        data = nfo.read_movie(folder / "movie.nfo")
        if data is None:
            continue
        shell = group if group is not None and library.release_shell(group, [root]) else None
        films.append(Film(folder, root, None if shell else group, shell, data["tmdb_id"],
                          data["title"], data["year"], data["set_name"], data["set_overview"],
                          data["set_id"]))
    return sorted(films, key=lambda f: (f.title or f.folder.name).casefold())


def read_sets(films) -> list[MovieSet]:
    """Коллекции — по именам в movie.nfo, как их видит Kodi."""
    groups: dict[str, list[Film]] = {}
    for f in films:
        if f.set_name:
            groups.setdefault(f.set_name.casefold(), []).append(f)
    out = []
    for members in groups.values():
        name = Counter(f.set_name for f in members).most_common(1)[0][0]
        folders = Counter(f.group for f in members if f.group is not None)
        members.sort(key=lambda f: (f.year, f.title.casefold()))
        out.append(MovieSet(name, members, folders.most_common(1)[0][0] if folders else None,
                            next((f.set_overview for f in members if f.set_overview), "")))
    return sorted(out, key=lambda s: s.key)


# --------------------------------------------------------------------------- #
# Коллекции TMDb
# --------------------------------------------------------------------------- #

@dataclass
class TmdbSet:
    id: int
    names: dict[str, str] = field(default_factory=dict)     # как `metadata.set_names`
    overview: str = ""
    poster: str = ""
    fanart: str = ""


class Lookup:
    """В какой коллекции TMDb состоит каждый фильм. Ответы помнятся: список открывают
    часто, а коллекция у фильма меняется раз в годы."""

    def __init__(self):
        self.films: dict[int, tuple[int, str]] = {}     # фильм → (коллекция или 0, язык оригинала)
        self.sets: dict[int, TmdbSet] = {}

    def load(self, films, settings, stop=None, progress=None) -> str:
        """Дочитать, чего ещё не знаем. → ошибка сети текстом или ""."""
        if not settings.has_tmdb():
            return "нет ключа TMDb"
        key, lang = settings.tmdb_key, settings.meta_language
        ids = list(dict.fromkeys(f.tmdb_id for f in films
                                 if f.tmdb_id and f.tmdb_id not in self.films))
        try:
            for at in range(0, len(ids), metadata.PARALLEL):
                if stop and stop():
                    return ""
                if progress:
                    progress(at, len(ids), "коллекции TMDb…")
                part = ids[at:at + metadata.PARALLEL]
                for i, d in zip(part, metadata.together(
                        [lambda i=i: self._film(i, key) for i in part])):
                    self.films[i] = d
            wanted = list({s for s, _ in self.films.values() if s and s not in self.sets})
            for at in range(0, len(wanted), metadata.PARALLEL):
                part = wanted[at:at + metadata.PARALLEL]
                for i, d in zip(part, metadata.together(
                        [lambda i=i: self._set(i, settings, lang) for i in part])):
                    self.sets[i] = d
        except net.NetError as e:
            return str(e)
        return ""

    @staticmethod
    def _film(tmdb_id: int, key: str) -> tuple[int, str]:
        try:
            d = tmdb.movie_brief(tmdb_id, key)
        except net.NetError as e:
            if "HTTP 404" in str(e):            # фильм из TMDb удалили
                return 0, ""
            raise
        return (int((d.get("belongs_to_collection") or {}).get("id") or 0),
                str(d.get("original_language") or ""))

    @staticmethod
    def _set(set_id: int, settings, lang: str) -> TmdbSet:
        en, local = (tmdb.collection(set_id, settings.tmdb_key, language=code)
                     for code in ("en-US", lang))
        return TmdbSet(
            set_id, metadata.set_names(en, local), str(local.get("overview") or ""),
            tmdb.image_url(local.get("poster_path") or en.get("poster_path"),
                           settings.poster_size) or "",
            tmdb.image_url(local.get("backdrop_path") or en.get("backdrop_path"),
                           settings.fanart_size) or "")

    def set_id(self, film: Film) -> int:
        return self.films.get(film.tmdb_id, (0, ""))[0] or film.set_id

    def of(self, films) -> TmdbSet | None:
        """Коллекция TMDb, если все эти фильмы — из неё одной; иначе None (своя)."""
        ids = {self.set_id(f) for f in films}
        return self.sets.get(ids.pop()) if len(ids) == 1 else None

    def name(self, films, settings) -> str:
        """Имя их коллекции TMDb, какое дала бы программа: на языке имён фильмов."""
        found = self.of(films)
        if found is None:
            return ""
        names = Counter()
        for f in films:
            original = self.films.get(f.tmdb_id, (0, ""))[1]
            mode = metadata.resolve_name_language(
                metaconf.name_language_for(settings, library.MOVIE, f.tmdb_id),
                original, settings.meta_language)
            names[metadata.pick_set_name(found.names, mode, original, settings.meta_language)] += 1
        return names.most_common(1)[0][0] if names else ""


@dataclass
class Suggestion:
    """Фильмы одной коллекции TMDb, которые ещё не вместе."""
    name: str
    films: list[Film]
    into: str = ""                 # имя коллекции медиатеки, куда их добавить; "" — новая


def suggestions(films, sets, lookup: Lookup, settings) -> list[Suggestion]:
    """Что можно собрать из фильмов, у которых коллекции нет. Отмеченные «отдельно» и
    коллекции, которые убрали, — не предлагаются: так решил человек."""
    loose: dict[int, list[Film]] = {}
    for f in films:
        if (not f.set_name and lookup.films.get(f.tmdb_id, (0, ""))[0]
                and metaconf.in_collection(settings, library.MOVIE, f.tmdb_id)):
            loose.setdefault(lookup.films[f.tmdb_id][0], []).append(f)
    out = []
    for set_id, members in loose.items():
        homes = Counter(s.name for s in sets for f in s.films if lookup.set_id(f) == set_id)
        if homes:
            name = homes.most_common(1)[0][0]
            out.append(Suggestion(name, members, into=name))
        elif len(members) > 1 and set_id not in settings.skip_sets:
            out.append(Suggestion(lookup.name(members, settings), members))
    return sorted((s for s in out if s.name), key=lambda s: s.name.casefold())


def better_name(movie_set: MovieSet, lookup: Lookup, settings) -> str:
    """Имя коллекции TMDb на языке имён, если сейчас она названа на другом («Peculiarities
    of the National…» у русских фильмов). Своё имя, которого в TMDb нет, — не трогаем."""
    found = lookup.of(movie_set.films)
    if found is None or movie_set.key not in {n.casefold() for n in found.names.values() if n}:
        return ""
    name = lookup.name(movie_set.films, settings)
    return name if name and name.casefold() != movie_set.key else ""


# --------------------------------------------------------------------------- #
# План перемены
# --------------------------------------------------------------------------- #

class CannotChange(ValueError):
    """Так сделать нельзя — текст для человека."""


@dataclass
class Change:
    name: str
    overview: str
    old: MovieSet | None
    target: Path | None                                       # общая папка; None — фильмов нет
    members: list[tuple[Film, Path]] = field(default_factory=list)   # фильм и где он окажется
    removed: list[tuple[Film, Path]] = field(default_factory=list)
    moves: list[tuple[Path, Path]] = field(default_factory=list)     # папки, по порядку
    leaves: list[Path] = field(default_factory=list)          # опустеют — убрать
    notes: list[str] = field(default_factory=list)

    @property
    def renamed(self) -> bool:
        return self.old is not None and self.old.name != self.name

    def folders(self) -> list[Path]:
        """Всё, что меняется, — занять на время работы (`busy.hold`)."""
        found = [p for move in self.moves for p in move]
        found += [f.folder for f, _ in self.members + self.removed]
        return list(dict.fromkeys(found + ([self.target] if self.target else [])))

    def moved_films(self) -> int:
        return sum(1 for f, to in self.members + self.removed if f.folder != to)


def _free(target: Path, src: Path) -> None:
    if library._taken(src, target):
        raise CannotChange(f"Папка «{target.name}» уже есть в «{target.parent.name}» - "
                           "переименуйте или уберите её.")


def plan_change(name: str, overview: str, members, old: MovieSet | None, films) -> Change:
    """Как привести коллекцию к виду «такое имя, такие фильмы». `films` — вся медиатека
    (`read_films`), `members` — кто в коллекции будет; пусто — коллекция расформируется."""
    name, overview = " ".join(name.split()), overview.strip()
    members = list(members)
    if not name:
        raise CannotChange("Впишите название коллекции.")
    if not members and old is None:
        raise CannotChange("Отметьте фильмы, которые войдут в коллекцию.")
    if any(s.key == name.casefold() and (old is None or s.key != old.key) for s in read_sets(films)):
        raise CannotChange(f"Коллекция «{name}» уже есть - добавьте фильмы в неё.")

    inside = {f.folder for f in members}
    gone = [f for f in (old.films if old else []) if f.folder not in inside]
    root = Counter(f.root for f in members or gone).most_common(1)[0][0]
    home = old.folder if old else None
    if home is not None and home.parent != root:
        home = None
    change = Change(name, overview, old, None)

    for f in gone:
        to = f.root / f.folder.name if f.group is not None and f.group == old.folder else f.folder
        if to != f.folder:
            _free(to, f.folder)
            change.moves.append((f.folder, to))
            change.leaves.append(f.group)
        change.removed.append((f, to))
    if not members:
        return change

    # Имя не меняется — папка остаётся как есть, под каким бы именем ни была («Naked Gun»).
    target = home if home is not None and old.name == name else root / library.sanitize_name(name)
    change.target = target
    if (target / "movie.nfo").is_file() or library._videos_in(target):
        raise CannotChange(f"«{target.name}» - это папка фильма, а не коллекции. Назовите "
                           "коллекцию иначе.")
    staying = {f.folder for f in films if f.group == home} - {f.folder for f in gone}
    whole = (home is not None and home != target and staying <= inside
             and not library._taken(home, target))
    if whole:
        # Переименование: папка целиком, вместе со всем, что в ней лежит кроме фильмов.
        change.moves.append((home, target))
    for f in members:
        if f.root != root:
            change.members.append((f, f.folder))
            change.notes.append(f"«{f.label}» лежит в другой папке фильмов - останется там")
            continue
        to = target / f.folder.name
        if f.group == target or (whole and f.group == home):
            change.members.append((f, to))
            continue
        _free(to, f.folder)
        if any(to == other for _, other in change.members):
            raise CannotChange(f"Два фильма в папках с одним именем: «{f.folder.name}».")
        change.moves.append((f.folder, to))
        change.leaves += [p for p in (f.group, f.shell) if p is not None]
        change.members.append((f, to))
    change.leaves = [p for p in dict.fromkeys(change.leaves) if p != target]
    return change


# --------------------------------------------------------------------------- #
# Применение
# --------------------------------------------------------------------------- #

@dataclass
class Result:
    moved: list[tuple[Path, Path]] = field(default_factory=list)
    nfo: int = 0
    pictures: int = 0
    errors: list[str] = field(default_factory=list)
    changed: list[Path] = field(default_factory=list)   # папки фильмов, где поменялся .nfo


def _move_folder(src: Path, dst: Path, torrents) -> list[str]:
    """Папка со всем содержимым — на новое место. Есть в ней файлы раздачи — по файлу:
    свои переносит qBittorrent, чтобы раздача не потеряла их. → ошибки."""
    owned = torrents.files_in(src) if torrents is not None else []
    if not owned:
        try:
            qbit.make_dirs(dst.parent)
            library._move(src, dst)
        except OSError as e:
            return [f"{src}: {e}"]
        return []
    files = {library.norm(p): p for p in owned}
    files.update({library.norm(p): p for p in src.rglob("*") if p.is_file()})
    plan = library.Plan(kind=library.MOVIE, root=dst, leaves=[src] + [p for p in src.rglob("*") if p.is_dir()])
    for path in sorted(files.values()):
        plan.rows.append(library.Row(path, dst / os.path.relpath(path, src),
                                     library.A_RENAME, library.S_MOVE))
    errors = arrange.open_torrent_dirs(plan, torrents)
    return errors + [f"{r.row.src}: {r.error}" for r in library.apply_plan(plan, files=torrents)
                     if not r.ok]


def _where(path: Path, moved) -> Path:
    """Где папка теперь — после тех переездов, что удались."""
    for src, dst in moved:
        if path == src or src in path.parents:
            path = dst / path.relative_to(src)
    return path


def apply_change(change: Change, art_dir: Path | None, pictures: dict | None = None,
                 torrents=None, set_id=lambda film: 0, progress=None) -> Result:
    """Перенести папки, поправить `<set>` в movie.nfo и папку картинок. Папка не переехала —
    об этом ошибка, а коллекция в .nfo всё равно пишется: Kodi собирает её по имени, а не
    по папке. `pictures` — {POSTER|FANART: источник} (`write_picture`), `set_id(фильм)` —
    его коллекция TMDb."""
    out = Result()
    for i, (src, dst) in enumerate(change.moves):
        if progress:
            progress(i, len(change.moves), src.name)
        src = _where(src, out.moved)
        errors = _move_folder(src, dst, torrents)
        out.errors += errors
        if not errors:
            out.moved.append((src, dst))
    for film, _ in change.members:
        path = _where(film.folder, out.moved) / "movie.nfo"
        want = (change.name, change.overview)
        if (film.set_name, film.set_overview) == want and (film.set_id or not set_id(film)):
            continue
        _write_set(out, path, *want, set_id(film))
    for film, _ in change.removed:
        _write_set(out, _where(film.folder, out.moved) / "movie.nfo", "", "", 0)
    for folder in change.leaves:
        library.remove_if_empty(folder)
    if art_dir is not None:
        _pictures(change, art_dir, pictures or {}, out)
    return out


def _write_set(out: Result, path: Path, name: str, overview: str, set_id: int) -> None:
    try:
        nfo.set_movie_set(path, name, overview, set_id)
    except OSError as e:
        out.errors.append(f"{path}: {e}")
        return
    if nfo.read_set_name(path) != name:
        out.errors.append(f"{path}: коллекция не записалась - файл не в UTF-8 или повреждён")
        return
    out.nfo += 1
    out.changed.append(path.parent)


# --------------------------------------------------------------------------- #
# Картинки коллекции
# --------------------------------------------------------------------------- #

def picture_file(folder: Path, kind: str) -> Path | None:
    """Лежащая картинка: `poster.jpg` или `poster.png` в папке фильма или коллекции."""
    return next((folder / f"{kind}{ext}" for ext in _EXTS if (folder / f"{kind}{ext}").is_file()), None)


def set_dir(art_dir: Path, name: str) -> Path:
    return art_dir / kodi.legal_name(name)


def write_picture(folder: Path, kind: str, source) -> None:
    """Картинка коллекции из источника: адрес (str), файл (Path) или байты JPEG/PNG.
    Прежняя остаётся рядом — `poster_old.jpg` (одна: следующая замена её перезапишет)."""
    if isinstance(source, bytes):
        ext = ".png" if source.startswith(b"\x89PNG") else ".jpg"
    else:
        ext = ".png" if str(source).lower().endswith(".png") else ".jpg"
    qbit.make_dirs(folder)
    fresh = folder / f".new-{kind}{ext}"
    try:
        if isinstance(source, bytes):
            fresh.write_bytes(source)
        elif isinstance(source, Path):
            fresh.write_bytes(source.read_bytes())
        else:
            net.download_file(source, fresh)
        now = picture_file(folder, kind)
        while now is not None:
            now.replace(folder / f"{kind}_old{now.suffix}")
            now = picture_file(folder, kind)
        fresh.replace(folder / f"{kind}{ext}")
    finally:
        fresh.unlink(missing_ok=True)


def _pictures(change: Change, art_dir: Path, pictures: dict, out: Result) -> None:
    """Папка картинок следует за именем коллекции (Kodi ищет её по имени), выбранные
    картинки — в неё. Коллекция расформирована — папка остаётся: вдруг соберут снова."""
    if not change.members:
        return
    folder = set_dir(art_dir, change.name)
    try:
        if change.renamed:
            _follow_name(set_dir(art_dir, change.old.name), folder, change)
        elif change.old is not None and change.overview != change.old.overview:
            _fix_notes(folder, change)
    except OSError as e:
        out.errors.append(f"{folder}: {e}")
    for kind, source in pictures.items():
        if isinstance(source, Path):
            source = _where(source, out.moved)      # картинка фильма, который только что переехал
        try:
            write_picture(folder, kind, source)
            out.pictures += 1
        except (OSError, net.NetError) as e:
            out.errors.append(f"{folder / kind}: {e}")


def _follow_name(old: Path, new: Path, change: Change) -> None:
    if old.is_dir() and old != new:
        if library._taken(old, new):
            for p in list(old.iterdir()):           # папка с новым именем уже есть — дополнить
                if not (new / p.name).exists():
                    p.rename(new / p.name)
            library.remove_if_empty(old)
        else:
            library._move(old, new)
    for p in list(new.glob("*.nfo")) if new.is_dir() else []:
        if p.stem == old.name:                      # «Имя коллекции.nfo» от tinyMediaManager
            p.rename(p.with_name(f"{new.name}.nfo"))
    _fix_notes(new, change)


def _fix_notes(folder: Path, change: Change) -> None:
    """Имя и описание в .nfo коллекции (`set.nfo`), если он там есть: пишет его
    tinyMediaManager, а читает и Kodi — с прежним именем он спорил бы с фильмами."""
    for p in folder.glob("*.nfo") if folder.is_dir() else []:
        try:
            text = p.read_text("utf-8")
        except UnicodeDecodeError:
            continue
        fresh = text
        for tag, value in (("title", change.name), ("overview", change.overview)):
            fresh = re.sub(rf"<{tag}>.*?</{tag}>|<{tag}\s*/>",
                           lambda m: f"<{tag}>{nfo._escape(value)}</{tag}>", fresh, count=1, flags=re.S)
        if fresh != text:
            nfo.write(p, fresh)


def picture_options(kind: str, films, lookup: Lookup, settings, limit: int = 60) -> list[dict]:
    """Варианты картинки: у коллекции TMDb — её собственные, потом — картинки фильмов: что
    лежит в их папках и что есть в TMDb. → [{thumb, url или film, label}]."""
    out = []
    for f in films:
        if picture_file(f.folder, kind) is not None:
            out.append({"film": str(f.folder), "label": f.label})
    if not settings.has_tmdb():
        return out
    key, art_kind = settings.tmdb_key, metadata.ART_POSTER if kind == POSTER else metadata.ART_FANART
    langs = arrange.art_languages(settings.art_languages, "")
    found = lookup.of(films)
    calls = [lambda: metadata.collection_art(found.id, settings)] if found else []
    ids = [f.tmdb_id for f in films if f.tmdb_id][:12]
    calls += [lambda i=i: metadata.movie_art(i, key, settings) for i in ids]
    answers = metadata.together([lambda c=c: _quiet(c) for c in calls])
    ranked = [metadata.rank_art(metadata.art_of(a, art_kind), langs) for a in answers]
    # У своей коллекции фильмов много — по нескольку лучших от каждого, а не всё от первого.
    own = ranked.pop(0) if found else []
    each = max(4, (limit - len(own)) // max(len(ranked), 1))
    first = [_option(c, "коллекция") for c in own[:limit]]
    names = {f.tmdb_id: f.label for f in films}
    rest = [_option(c, names[i]) for i, r in zip(ids, ranked) for c in r[:each]]
    return first + out + rest


def _quiet(call):
    try:
        return call()
    except net.NetError:
        return []


def _option(c, whose: str) -> dict:
    return {"url": c.url, "thumb": c.thumb_url, "label": f"{whose} · {c.lang or 'без текста'}"}
