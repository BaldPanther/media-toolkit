"""Коллекции фильмов: список по movie.nfo, подсказки, перемены на диске."""
from pathlib import Path

import pytest

import kodi
import metaconf
import moviesets
import net
import nfo
import qbit
import tmdb


def film(folder: Path, tmdb_id: int, set_name="", title="", year="", set_id=0, extra=()):
    folder.mkdir(parents=True)
    block = f"<set><name>{set_name}</name><overview>о ней</overview></set>" if set_name else ""
    sid = f'<uniqueid type="tmdbSet">{set_id}</uniqueid>' if set_id else ""
    (folder / "movie.nfo").write_text(
        f'<movie><title>{title or folder.name}</title><year>{year}</year>{block}'
        f'<uniqueid type="tmdb">{tmdb_id}</uniqueid>{sid}</movie>', "utf-8")
    (folder / f"{folder.name}.mkv").write_bytes(b"video")
    for name in extra:
        (folder / name).write_bytes(b"img")
    return folder


@pytest.fixture
def movies(tmp_path):
    root = tmp_path / "movies"
    root.mkdir()
    return root


def _read(root):
    films = moviesets.read_films([root])
    return films, moviesets.read_sets(films)


def _plan(root, name, wanted, old=None, overview="о ней"):
    films, sets = _read(root)
    old = next((s for s in sets if s.name == old), None)
    members = [f for f in films if f.folder.name in wanted]
    assert len(members) == len(wanted)
    return moviesets.plan_change(name, overview, members, old, films)


def _sets(root):
    return {s.name: sorted(f.folder.relative_to(root).as_posix() for f in s.films) for s in _read(root)[1]}


def test_sets_are_read_from_nfo(movies):
    film(movies / "Naked Gun" / "NG 1 (1988)", 1, "Naked Gun Collection", year="1988")
    film(movies / "Naked Gun" / "NG 2 (1991)", 2, "Naked Gun Collection", year="1991")
    film(movies / "NG 3 (1994)", 3, "naked gun collection", year="1994")
    film(movies / "Code Geass [BDRip 1080p]" / "CG (2019)", 4, "Code Geass Collection")
    film(movies / "Sara (1997)", 5)
    films, sets = _read(movies)
    assert len(films) == 5
    geass, gun = sets
    assert gun.name == "Naked Gun Collection" and gun.folder == movies / "Naked Gun"
    assert [f.folder.name for f in gun.films] == ["NG 1 (1988)", "NG 2 (1991)", "NG 3 (1994)"]
    assert [f.folder.name for f in gun.apart] == ["NG 3 (1994)"] and gun.overview == "о ней"
    # Папка раздачи — не папка коллекции.
    assert geass.folder is None and geass.films[0].shell == movies / "Code Geass [BDRip 1080p]"


def test_new_own_collection_gathers_films(movies, tmp_path):
    for i, name in enumerate(("A (2001)", "B (2002)", "C (2003)"), 1):
        film(movies / name, i, extra=["poster.jpg"])
    art = tmp_path / "sets"
    art.mkdir()
    change = _plan(movies, "Super: Collection", ["A (2001)", "B (2002)"], overview="Моя")
    assert change.moved_films() == 2 and change.target == movies / "Super - Collection"
    # Постер — от фильма, который в этой же операции переезжает.
    out = moviesets.apply_change(change, art, {"poster": movies / "A (2001)" / "poster.jpg",
                                               "fanart": b"\x89PNG..."}, set_id=lambda f: 77)
    assert out.errors == [] and out.nfo == 2 and out.pictures == 2
    assert _sets(movies) == {"Super: Collection": ["Super - Collection/A (2001)", "Super - Collection/B (2002)"]}
    data = nfo.read_movie(movies / "Super - Collection" / "A (2001)" / "movie.nfo")
    assert (data["set_overview"], data["set_id"], data["tmdb_id"]) == ("Моя", 77, 1)
    # Папка картинок — под именем, по которому её ищет Kodi.
    assert sorted(p.name for p in (art / "Super_ Collection").iterdir()) == ["fanart.png", "poster.jpg"]


def test_rename_moves_folder_and_pictures(movies, tmp_path):
    old = "Peculiarities of the National… Collection"
    new = "Особенности национальной... (Коллекция)"
    for i, name in enumerate(("Рыбалка (1998)", "Охота (2000)"), 1):
        film(movies / old / name, i, old)
    (movies / old / "poster.jpg").write_bytes(b"x")
    art = tmp_path / "sets"
    (art / old).mkdir(parents=True)
    (art / old / "poster.jpg").write_bytes(b"old")
    (art / old / "set.nfo").write_text(f"<collection><title>{old}</title><overview/></collection>", "utf-8")
    change = _plan(movies, new, ["Рыбалка (1998)", "Охота (2000)"], old)
    assert change.moves == [(movies / old, movies / new)]        # папка целиком
    out = moviesets.apply_change(change, art, {"poster": b"\xff\xd8\xffnew"})
    assert out.errors == [] and not (movies / old).exists() and not (art / old).exists()
    assert _sets(movies) == {new: [f"{new}/Охота (2000)", f"{new}/Рыбалка (1998)"]}
    assert (movies / new / "poster.jpg").is_file()
    folder = art / kodi.legal_name(new)
    assert (folder / "poster.jpg").read_bytes() == b"\xff\xd8\xffnew"
    assert (folder / "poster_old.jpg").read_bytes() == b"old"
    text = (folder / "set.nfo").read_text("utf-8")
    assert f"<title>{new}</title>" in text and "<overview>о ней</overview>" in text


def test_film_leaves_release_folder_and_joins(movies):
    release = movies / "Code Geass - AniLibria.TV [BDRip 1080p HEVC]"
    name = "Code Geass Collection"
    film(release / "CG (2019)", 4, name)
    (release / "Thumbs.db").write_bytes(b"x")
    change = _plan(movies, name, ["CG (2019)"], name)
    out = moviesets.apply_change(change, None)
    assert out.errors == [] and not release.exists()
    assert _sets(movies) == {name: [f"{name}/CG (2019)"]}


def test_same_name_keeps_folder_name_and_adds_film(movies):
    film(movies / "Naked Gun" / "NG 1 (1988)", 1, "Naked Gun Collection")
    film(movies / "NG 2 (1991)", 2)
    change = _plan(movies, "Naked Gun Collection", ["NG 1 (1988)", "NG 2 (1991)"], "Naked Gun Collection")
    assert change.moves == [(movies / "NG 2 (1991)", movies / "Naked Gun" / "NG 2 (1991)")]
    out = moviesets.apply_change(change, None)
    assert out.nfo == 1                          # у первого всё уже так
    assert _sets(movies) == {"Naked Gun Collection": ["Naked Gun/NG 1 (1988)", "Naked Gun/NG 2 (1991)"]}


def test_removed_film_goes_to_root_and_rest_is_renamed(movies):
    for i, name in enumerate(("A (2001)", "B (2002)"), 1):
        film(movies / "Old" / name, i, "Old")
    change = _plan(movies, "New", ["A (2001)"], "Old")
    assert change.moves == [(movies / "Old" / "B (2002)", movies / "B (2002)"), (movies / "Old", movies / "New")]
    out = moviesets.apply_change(change, None)
    assert out.errors == [] and _sets(movies) == {"New": ["New/A (2001)"]}
    assert nfo.read_set_name(movies / "B (2002)" / "movie.nfo") == ""


def test_dissolve(movies):
    for i, name in enumerate(("A (2001)", "B (2002)"), 1):
        film(movies / "Old" / name, i, "Old")
    out = moviesets.apply_change(_plan(movies, "Old", [], "Old"), None)
    assert out.errors == [] and _sets(movies) == {} and not (movies / "Old").exists()
    assert (movies / "A (2001)" / "A (2001).mkv").is_file()


def test_refuses_what_would_clash(movies):
    film(movies / "Old" / "A (2001)", 1, "Old")
    film(movies / "A (2001)", 2)
    film(movies / "B (2002)", 3)
    for name, wanted, old, text in (
            ("", ["B (2002)"], None, "название"),
            ("Новая", [], None, "Отметьте"),
            ("old", ["B (2002)"], None, "уже есть"),
            ("B (2002)", ["B (2002)"], None, "папка фильма"),
            ("Old", [], "Old", "уже есть")):       # на месте в корне — другой фильм
        with pytest.raises(moviesets.CannotChange, match=text):
            _plan(movies, name, wanted, old)


def test_failed_move_still_writes_collection(movies, monkeypatch):
    # Папку держит другая программа: Kodi собирает коллекцию по имени — .nfo всё равно пишем.
    film(movies / "A (2001)", 1)
    change = _plan(movies, "Set", ["A (2001)"])

    def refuse(src, dst):
        raise PermissionError("занято")

    monkeypatch.setattr(moviesets.library, "_move", refuse)
    out = moviesets.apply_change(change, None)
    assert "занято" in out.errors[0] and out.moved == []
    assert _sets(movies) == {"Set": ["A (2001)"]}


class FakeQbit:
    """qBittorrent, который переносит файлы на диске сразу."""

    def __init__(self, base, files):
        self.base, self.names, self.renamed = base, files, []

    def files(self, _hash):
        return [{"name": n} for n in self.names]

    def rename_file(self, _hash, old, new):
        (self.base / new).parent.mkdir(parents=True, exist_ok=True)
        (self.base / old).rename(self.base / new)
        self.names = [new if n == old else n for n in self.names]
        self.renamed.append((old, new))


def test_torrent_files_are_moved_by_qbittorrent(movies):
    film(movies / "A (2001)", 1, extra=["poster.jpg"])
    name = "A (2001)/A (2001).mkv"
    client = FakeQbit(movies, [name])
    torrent = qbit.Torrent("h", "a", "movies", 1.0, movies, movies / name, [qbit.TorrentFile(name, 5, 1.0)])
    out = moviesets.apply_change(_plan(movies, "Set", ["A (2001)"]), None,
                                 torrents=qbit.TorrentFiles(client, [torrent]))
    assert out.errors == [] and client.renamed == [(name, f"Set/{name}")]
    assert sorted(p.name for p in (movies / "Set" / "A (2001)").iterdir()) == [
        "A (2001).mkv", "movie.nfo", "poster.jpg"]
    assert not (movies / "A (2001)").exists()


# ---------------------------------------------------------------- TMDb --

SETS = {100: ("Peculiarities… Collection", "Особенности... (Коллекция)"),
        200: ("Hangover Collection", "Мальчишник (Коллекция)")}


@pytest.fixture
def lookup(monkeypatch):
    films = {1: (100, "ru"), 2: (100, "ru"), 3: (200, "en"), 4: (200, "en"), 5: (0, "en")}
    asked = []

    def brief(i, key):
        asked.append(i)
        if i == 9:
            raise net.NetError("HTTP 404 для …")
        s, lang = films[i]
        return {"belongs_to_collection": {"id": s} if s else None, "original_language": lang}

    monkeypatch.setattr(tmdb, "movie_brief", brief)
    monkeypatch.setattr(tmdb, "collection", lambda i, key, language="en-US": {
        "name": SETS[i][language == "ru-RU"], "original_name": SETS[i][0], "poster_path": "/p.jpg"})
    found = moviesets.Lookup()
    found.asked = asked
    return found


def test_better_name_and_suggestions(movies, lookup):
    settings = metaconf.Settings(tmdb_key="k", movies_roots=[str(movies)])
    film(movies / "P" / "Рыбалка", 1, SETS[100][0])
    film(movies / "Охота", 2)
    film(movies / "Hangover 2", 3)
    film(movies / "Hangover 3", 4)
    film(movies / "Sara", 5)
    film(movies / "Удалён из TMDb", 9)
    films, sets = _read(movies)
    assert lookup.load(films, settings) == ""
    # Русским фильмам — русское имя; зарубежным — английское, как и имена их папок.
    assert moviesets.better_name(sets[0], lookup, settings) == SETS[100][1]
    found = moviesets.suggestions(films, sets, lookup, settings)
    assert [(s.name, s.into, [f.folder.name for f in s.films]) for s in found] == [
        (SETS[200][0], "", ["Hangover 2", "Hangover 3"]), (SETS[100][0], SETS[100][0], ["Охота"])]
    # Отмеченный «отдельно» не предлагается.
    settings.no_sets = ["movie:2", "movie:3"]
    assert moviesets.suggestions(films, sets, lookup, settings) == []
    # Своё имя, которого в TMDb нет, — не трогаем; ответы TMDb помнятся.
    sets[0].name = "Моя рыбалка"
    assert moviesets.better_name(sets[0], lookup, settings) == ""
    lookup.asked.clear()
    assert lookup.load(films, settings) == "" and lookup.asked == []


def test_lookup_without_network_or_key(movies, monkeypatch):
    def down(i, key):
        raise net.NetError("Сеть: timed out")
    monkeypatch.setattr(tmdb, "movie_brief", down)
    film(movies / "A", 1)
    films, _ = _read(movies)
    assert "timed out" in moviesets.Lookup().load(films, metaconf.Settings(tmdb_key="k"))
    assert moviesets.Lookup().load(films, metaconf.Settings()) == "нет ключа TMDb"
