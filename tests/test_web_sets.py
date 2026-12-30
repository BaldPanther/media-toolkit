"""Раздел «Коллекции» через API: список, картинки, сохранение."""
import base64
from pathlib import Path

import pytest

import kodisync
import metaconf
import moviesets
import nfo
import paths
import qbit
import tmdb
from test_moviesets import film
from web import server
from web.state import AppState

OLD, NEW = "Peculiarities Collection", "Особенности (Коллекция)"
JPEG = b"\xff\xd8\xff" + b"0" * 20


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "config_dir", lambda: tmp_path / "cfg")
    monkeypatch.setattr(paths, "_LEGACY_DIR", tmp_path / "legacy")
    monkeypatch.setattr(tmdb, "movie_brief", lambda i, key: {
        "belongs_to_collection": {"id": 100} if i < 3 else None, "original_language": "ru" if i < 3 else "en"})
    monkeypatch.setattr(tmdb, "collection", lambda i, key, language="en-US": {
        "name": NEW if language == "ru-RU" else OLD})
    monkeypatch.setattr(tmdb, "images", lambda *a, **kw: {"posters": [{"file_path": "/x.jpg", "iso_639_1": "ru"}]})
    monkeypatch.setattr(tmdb, "collection_images", lambda *a, **kw: {"posters": [{"file_path": "/set.jpg"}]})
    movies, art = tmp_path / "movies", tmp_path / "movie_set_artwork"
    art.mkdir()
    film(movies / OLD / "Рыбалка (1998)", 1, OLD, title="Рыбалка", year="1998", extra=["poster.jpg"])
    film(movies / OLD / "Охота (2000)", 2, OLD, title="Охота", year="2000")
    film(movies / "Sara (1997)", 3, title="Sara", year="1997")
    (movies / "New.Movie.2026").mkdir()
    (movies / "New.Movie.2026" / "a.mkv").write_bytes(b"x")
    metaconf.save_settings(metaconf.Settings(tmdb_key="k", movies_roots=[str(movies)], sets_folder=str(art)))
    st = AppState("desktop")
    app = server.create_app(st)
    app.testing = True
    return st, app.test_client(), movies, art


def _tab(c):
    return c.get("/api/state").get_json()["tabs"]["sets"]


def _scan(st, c):
    c.post("/api/sets/scan", json={})
    assert st.jobs.wait() and st.jobs.last.status == "done", st.jobs.last.error
    return _tab(c)


def _save(st, c, **body):
    res = c.post("/api/sets/save", json={"answers": {"save": True}, **body}).get_json()
    if "job" in res:
        assert st.jobs.wait() and st.jobs.last.status == "done", st.jobs.last.error
    return res


def test_scan_lists_sets_and_films(env):
    st, c, movies, _ = env
    assert not _tab(c)["loaded"] and _tab(c)["roots"]
    t = _scan(st, c)
    assert st.jobs.last.to_dict()["tabs"] == ["sets"]
    s, = t["sets"]
    assert (s["name"], s["better"], s["count"], s["apart"], s["own"]) == (OLD, NEW, 2, 0, False)
    assert s["names"] == [NEW, OLD] and s["titles"] == ["Рыбалка (1998)", "Охота (2000)"]
    assert [f["label"] for f in t["films"]] == ["Sara (1997)", "Охота (2000)", "Рыбалка (1998)"]
    assert t["unready"] == 1 and t["offers"] == []


def test_rename_through_page(env, monkeypatch):
    st, c, movies, art = env
    asked = []
    monkeypatch.setattr(kodisync.KodiSync, "request", lambda self, folder, op="scan": asked.append((op, Path(folder))))
    films = _scan(st, c)["sets"][0]["films"]
    c.post("/api/path", json={"path": str(movies / OLD / "Охота (2000)")})
    ask = c.post("/api/sets/save", json={"old": OLD, "name": NEW, "overview": "о ней", "films": films}).get_json()["ask"]
    assert OLD in ask["title"] and NEW in ask["text"] and "2 фильма" in ask["text"]
    assert (movies / OLD).is_dir()                         # пока не ответили — ничего
    _save(st, c, old=OLD, name=NEW, overview="о ней", films=films)
    assert not (movies / OLD).exists()
    assert nfo.read_set_name(movies / NEW / "Охота (2000)" / "movie.nfo") == NEW
    t = _tab(c)
    assert t["sets"][0]["name"] == NEW and t["sets"][0]["better"] == ""
    assert asked == [("clean", movies / OLD), ("scan", movies / NEW)]
    # Рабочая папка других вкладок переехала вместе с фильмом.
    assert st.path == str(movies / NEW / "Охота (2000)")


def test_own_collection_with_uploaded_picture(env):
    st, c, movies, art = env
    _scan(st, c)
    metaconf.set_in_collection("movie", 3, False)
    films = [str(movies / "Sara (1997)"), str(movies / OLD / "Охота (2000)")]
    res = _save(st, c, name="Моя", overview="", films=films,
                poster={"data": "data:image/jpeg;base64," + base64.b64encode(JPEG).decode()})
    assert "job" in res
    t = {s["name"]: s for s in _tab(c)["sets"]}
    assert t["Моя"]["own"] and t["Моя"]["count"] == 2 and t[OLD]["count"] == 1
    assert (art / "Моя" / "poster.jpg").read_bytes() == JPEG
    assert c.get(t["Моя"]["poster"]).data == JPEG
    assert metaconf.load_settings().no_sets == []          # добавлен — больше не «отдельно»
    # Убрали фильм — он снова отдельно, и автоматика его в коллекцию не вернёт.
    _save(st, c, old="Моя", name="Моя", overview="", films=films[:0] + [str(movies / "Моя" / "Sara (1997)")])
    assert (movies / "Охота (2000)" / "movie.nfo").is_file()
    assert metaconf.load_settings().no_sets == ["movie:2"]
    res = _save(st, c, old="Моя", name="Моя", overview="", films=[str(movies / "Моя" / "Sara (1997)")])
    assert res["message"]["title"] == "Менять нечего"


def test_picture_options_and_sources(env):
    st, c, movies, art = env
    films = _scan(st, c)["sets"][0]["films"]
    got = c.post("/api/sets/pictures", json={"kind": "poster", "films": films}).get_json()
    first, local, *rest = got["items"]
    assert first["url"].endswith("/set.jpg") and local["film"] == films[0] and len(rest) == 2
    assert c.get(local["thumb"]).data == b"img"
    _save(st, c, old=OLD, name=OLD, overview="о ней", films=films, poster={"film": films[0]})
    assert (art / OLD / "poster.jpg").read_bytes() == b"img"
    # Чужой адрес, не картинка, путь не из списка — нет.
    for bad in ({"url": "http://192.168.1.1/x.jpg"}, {"data": base64.b64encode(b"<html>").decode()},
                {"film": str(movies)}):
        assert "error" in _save(st, c, old=OLD, name=OLD, overview="", films=films, poster=bad)
    assert c.get("/api/sets/film-picture/poster", query_string={"path": str(movies)}).status_code == 404
    assert c.get("/api/sets/picture/poster", query_string={"name": "../x"}).status_code == 404


def test_save_refuses(env, monkeypatch):
    st, c, movies, art = env
    films = _scan(st, c)["sets"][0]["films"]
    sara = [str(movies / "Sara (1997)")]
    assert "уже есть" in _save(st, c, name=OLD, films=sara)["error"]["text"]
    assert "устарел" in _save(st, c, name="Новая", films=[str(movies / "нет")])["error"]["title"]
    assert "Нет такой" in _save(st, c, old="Другая", name="Другая", films=sara)["error"]["title"]
    # qBittorrent настроен, но молчит: без него файлы раздач не трогаем.
    monkeypatch.setattr(qbit, "load_settings", lambda: qbit.Settings(url="http://x"))

    def down(s):
        raise qbit.QbitError("qBittorrent не ответил")
    monkeypatch.setattr(qbit, "connect", down)
    c.post("/api/sets/save", json={"name": "Новая", "films": sara, "answers": {"save": True}})
    assert st.jobs.wait() and st.jobs.last.status == "failed"
    assert (movies / "Sara (1997)").is_dir()


def test_picture_needs_sets_folder(env):
    st, c, movies, art = env
    films = _scan(st, c)["sets"][0]["films"]
    st.tabs["sets"].art_dir = None
    res = _save(st, c, old=OLD, name=OLD, overview="о ней", films=films, poster={"film": films[0]})
    assert res["error"]["title"] == "Некуда положить картинку"
    assert moviesets.PICTURES == ("poster", "fanart")
