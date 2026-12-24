import os
import socket
from pathlib import Path

import pytest

import core
import metaconf
import paths
import subs
from web import server
from web.state import AppState


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    """Настройки — во временной папке, настоящие не трогаем."""
    d = tmp_path / "cfg"
    monkeypatch.setattr(paths, "config_dir", lambda: d)
    monkeypatch.setattr(paths, "_LEGACY_DIR", tmp_path / "legacy")
    monkeypatch.delenv("MEDIA_ROOT", raising=False)
    return d


@pytest.fixture
def state(cfg):
    return AppState("desktop")


@pytest.fixture
def client(state):
    app = server.create_app(state)
    app.testing = True
    return app.test_client()


def test_index_and_info(client):
    assert client.get("/").status_code == 200
    info = client.get("/api/info").get_json()
    assert info["app"] == "media-toolkit"
    assert info["mode"] == "desktop"
    assert info["auth"] is False


def test_status_returns_new_log_lines_only(client, state):
    state.log.add("первая")
    state.log.add("вторая")
    data = client.get("/api/status?log=0").get_json()
    assert [x["text"] for x in data["log"]] == ["первая", "вторая"]
    assert data["busy"] is False
    last = data["log"][-1]["seq"]
    assert client.get(f"/api/status?log={last}").get_json()["log"] == []


def test_settings_roundtrip_keeps_unsent_fields(client, cfg):
    s = metaconf.Settings(tmdb_key="old", omdb_key="omdb", movies_roots=["/m"])
    metaconf.save_settings(s)
    res = client.post("/api/settings", json={"meta": {
        "tmdb_key": "  new-key ", "art_languages": ["en", "orig", "", "en"],
        "tv_roots": ["/tv", "", "/tv"], "name_language": "нет такого"}})
    assert res.status_code == 200
    saved = metaconf.load_settings()
    assert saved.tmdb_key == "new-key"
    assert saved.omdb_key == "omdb"                 # не присылали — осталось
    assert saved.movies_roots == ["/m"]
    assert saved.tv_roots == ["/tv"]                 # пустые и повторы выкинуты
    assert saved.art_languages == ["en", "orig", ""]
    assert saved.name_language == metaconf.NAME_AUTO  # неизвестный режим не принят
    got = client.get("/api/settings").get_json()
    assert got["meta"]["tmdb_key"] == "••••••••"        # сам ключ страница не получает
    assert "name_modes" in got["choices"]
    assert got["meta"]["sets_folder"] == ""
    client.post("/api/settings", json={"meta": {"sets_folder": " /media/movie_set_artwork "}})
    assert metaconf.load_settings().sets_folder == "/media/movie_set_artwork"
    assert metaconf.load_settings().movies_roots == ["/m"]


def test_settings_subs_section(client, cfg):
    subs.save_settings(subs.Settings("user", "secret", "key", True))
    client.post("/api/settings", json={"subs": {"username": " u2 ", "use_fallback": False}})
    s = subs.load_settings()
    assert (s.username, s.password, s.apikey, s.use_fallback) == ("u2", "secret", "key", False)
    # Файл настроек скрапера при этом не создан и не тронут.
    assert not (cfg / "meta_settings.json").exists()


def test_torrents_query_from_folder_at_start(cfg, tmp_path):
    # Программа открылась с прежней папкой — название уже в поиске «Торрентов», без «Сканировать».
    folder = tmp_path / "Altered Carbon (2018)"
    folder.mkdir()
    app = server.create_app(AppState("desktop", str(folder)))
    app.testing = True
    s = app.test_client().get("/api/state").get_json()["tabs"]["torrents"]["search"]
    assert s["query"] == s["folder_query"] == "Altered Carbon (2018)"


def test_settings_jacred_key(client, cfg):
    import search
    got = client.get("/api/settings").get_json()
    assert got["search"]["jacred_key"] == "" and got["key_urls"]["jacred"] == search.JACRED_KEY_URL
    client.post("/api/settings", json={"search": {"voices": [], "jacred_key": " abc "}})
    assert search.jacred_key() == "abc"
    got = client.get("/api/settings").get_json()
    assert got["search"]["jacred_key"] == "••••••••"
    client.post("/api/settings", json={"search": got["search"]})      # сохранили, не меняя
    assert search.jacred_key() == "abc"
    assert all("abc" not in s["label"] for s in got["search"]["sources"])   # ключ в списке не светится


def test_settings_qbit_section_and_check(client, cfg, monkeypatch):
    import qbit
    qbit.save_settings(qbit.Settings(url="http://old", password="secret"))
    # Адрес другой — сохранённый пароль туда не уходит, пока не впишут заново.
    body = {"url": " http://nas:8181 ", "username": "cat"}
    assert client.post("/api/settings", json={"qbit": body}).get_json()["error"]["title"] == \
        "Впишите пароль ещё раз"
    assert qbit.load_settings().url == "http://old"
    res = client.post("/api/qbit/check", json={"qbit": {**body, "password": "••••••••"}})
    assert res.get_json()["error"]["title"] == "Впишите пароль ещё раз"
    client.post("/api/settings", json={"qbit": {**body, "password": "secret"}})
    s = qbit.load_settings()
    assert (s.url, s.username, s.password) == ("http://nas:8181", "cat", "secret")
    assert client.get("/api/settings").get_json()["qbit"]["url"] == "http://nas:8181"

    seen = {}

    def fake_check(settings, roots):
        seen.update(url=settings.url, roots=roots)
        return "qBittorrent v5.3.0"

    monkeypatch.setattr(qbit, "check", fake_check)
    res = client.post("/api/qbit/check", json={"qbit": {"url": "http://form", "password": ""},
                                               "roots": ["/tv", ""]}).get_json()
    assert res == {"ok": True, "text": "qBittorrent v5.3.0"}
    assert seen == {"url": "http://form", "roots": ["/tv"]}     # из формы, не сохранённое

    def failing(settings, roots):
        raise qbit.QbitError("неверный логин или пароль")

    monkeypatch.setattr(qbit, "check", failing)
    res = client.post("/api/qbit/check", json={"qbit": {}}).get_json()
    assert res == {"ok": False, "text": "неверный логин или пароль"}


def test_settings_telegram_kodi_and_auto(client, cfg):
    import kodi
    import qbit
    import telegram
    telegram.save_settings(telegram.Settings(token="old", chat_id=42))
    client.post("/api/settings", json={"telegram": {"token": "old"},
                                       "qbit": {"auto": True, "tv_category": " TV "},
                                       "kodi": {"url": " http://tv:8080 "}})
    assert telegram.load_settings().chat_id == 42          # тот же бот — чат остаётся
    q = qbit.load_settings()
    assert q.auto and q.tv_category == "TV" and q.movies_category == "movies"
    assert kodi.load_settings().url == "http://tv:8080"
    got = client.get("/api/settings").get_json()
    assert got["telegram"] == {"token": "••••••••", "bound": True}
    # Другой токен — другой бот: привязку чата начинаем заново.
    client.post("/api/settings", json={"telegram": {"token": "new"}})
    assert telegram.load_settings().chat_id == 0
    res = client.post("/api/telegram/test", json={}).get_json()
    assert res["ok"] is False and "/start" in res["text"]


def test_torrents_tab_state_and_actions(client, cfg):
    t = client.get("/api/state").get_json()["tabs"]["torrents"]
    assert t["qbit"] is False and t["auto"] is False and t["items"] == []
    res = client.post("/api/torrents/answer", json={"hash": "нет", "index": 0})
    assert res.status_code == 400 and res.get_json()["error"]["title"] == "Нет такой раздачи"
    assert client.post("/api/torrents/check", json={}).get_json()["ok"] is True


def test_fs_lists_dirs_and_videos(client, tmp_path):
    root = tmp_path / "lib"
    (root / "Show (2020)").mkdir(parents=True)
    (root / ".hidden").mkdir()
    (root / "movie.mkv").write_bytes(b"")
    (root / "notes.txt").write_text("x")
    dirs = client.get(f"/api/fs?path={root}").get_json()
    assert [e["name"] for e in dirs["entries"]] == ["Show (2020)"]
    assert dirs["parent"] == str(tmp_path)
    files = client.get(f"/api/fs?path={root}&files=1").get_json()
    assert [e["name"] for e in files["entries"]] == ["Show (2020)", "movie.mkv"]
    missing = client.get(f"/api/fs?path={root / 'нет'}")
    assert missing.status_code == 400
    assert missing.get_json()["error"]["title"] == "Нет такой папки"


def test_fs_around_opens_the_list_the_title_lies_in(client, tmp_path, monkeypatch):
    """«Выбрать папку…» открывается на списке тайтлов, текущий — в `focus`."""
    media = tmp_path / "media"
    season = media / "tv" / "Show (2020)" / "Season 01"
    season.mkdir(parents=True)
    (media / "movies").mkdir()
    (media / "movies" / "Film (2021).mkv").write_bytes(b"")
    monkeypatch.setenv("MEDIA_ROOT", str(media))

    def around(path):
        data = client.get("/api/fs", query_string={"path": str(path), "around": "1"}).get_json()
        return data["path"], data["focus"]

    show = season.parent
    assert around(show) == (str(media / "tv"), str(show))
    assert around(season) == (str(media / "tv"), str(show))      # папка сезона — тайтл выше
    assert around(media / "tv") == (str(media), str(media / "tv"))
    assert around(media) == (str(media), "")                     # выше медиатеки не подняться
    # Фильм одним файлом: открывается папка, где он лежит.
    assert around(media / "movies" / "Film (2021).mkv") == (str(media / "movies"), "")
    # Без `around` — сама папка, как раньше.
    plain = client.get("/api/fs", query_string={"path": str(show)}).get_json()
    assert plain["path"] == str(show) and plain["focus"] == ""


def test_fs_around_stops_at_library_root(client, cfg, tmp_path):
    root = tmp_path / "lib" / "tv"
    (root / "Show (2020)").mkdir(parents=True)
    metaconf.save_settings(metaconf.Settings(tv_roots=[str(root) + os.sep]))
    data = client.get("/api/fs", query_string={"path": str(root), "around": "1"}).get_json()
    assert (data["path"], data["focus"]) == (str(root), "")


def test_fs_roots_in_container_are_only_media(client, tmp_path, monkeypatch):
    media = tmp_path / "media"
    (media / "tv").mkdir(parents=True)
    monkeypatch.setenv("MEDIA_ROOT", str(media))
    roots = client.get("/api/fs").get_json()["roots"]
    assert [r["path"] for r in roots] == [str(media)]
    # Выше медиатеки не подняться: у неё самой нет «родителя», соседи недоступны.
    assert client.get(f"/api/fs?path={media}").get_json()["parent"] == ""
    assert client.get(f"/api/fs?path={media / 'tv'}").get_json()["parent"] == str(media)
    outside = client.get(f"/api/fs?path={tmp_path}")
    assert outside.status_code == 400
    assert outside.get_json()["error"]["title"] == "Вне медиатеки"


def test_path_change_and_busy_refusal(client, state, tmp_path):
    data = client.post("/api/path", json={"path": str(tmp_path), "recursive": False}).get_json()
    assert data["workspace"]["path"] == str(tmp_path)
    assert data["workspace"]["recursive"] is False
    import threading
    gate = threading.Event()
    state.jobs.start("Долгая", lambda job: gate.wait(5))
    res = client.post("/api/path", json={"path": "/"})
    assert res.status_code == 409
    assert "Долгая" in res.get_json()["error"]["text"]
    gate.set()
    state.jobs.wait()


def test_password_guards_api(state, cfg):
    app = server.create_app(state, password="пароль")
    app.testing = True
    c = app.test_client()
    assert c.get("/api/state").status_code == 401
    assert c.get("/").status_code == 302
    assert c.get("/api/info").status_code == 200      # открыт: странице входа нужен
    assert c.post("/api/login", json={"password": "не тот"}).status_code == 403
    assert c.post("/api/login", json={"password": "пароль"}).status_code == 200
    assert c.get("/api/state").status_code == 200
    # Ключ подписи входа сохранён — вход переживёт перезапуск.
    assert (cfg / "web-secret.key").exists()


def test_ask_reply_roundtrip(state):
    """Вопрос → повтор запроса с ответом → проход дальше."""
    from web import replies
    app = server.create_app(state)

    @app.post("/api/test-ask")
    def ask():
        replies.confirm("go", "Продолжить?", "Точно?", yes="Да")
        return {"ok": True}

    c = app.test_client()
    first = c.post("/api/test-ask", json={}).get_json()
    assert first["ask"]["id"] == "go"
    assert [b["value"] for b in first["ask"]["buttons"]] == [None, True]
    second = c.post("/api/test-ask", json={"answers": {"go": True}}).get_json()
    assert second == {"ok": True}


@pytest.mark.skipif(os.name == "nt", reason="SIGTERM — сигнал POSIX")
def test_server_mode_exits_on_sigterm(tmp_path):
    # В Docker программа — процесс 1: без своего обработчика SIGTERM ядро его
    # игнорирует, и docker stop (и автообновление) ждёт таймаута, а потом убивает.
    import signal
    import subprocess
    import sys
    import time
    import urllib.request
    from pathlib import Path

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {**os.environ, "HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path / "xdg")}
    root = Path(__file__).resolve().parent.parent
    proc = subprocess.Popen([sys.executable, "app.py", "--server", "--host", "127.0.0.1",
                             "--port", str(port)], cwd=root, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(100):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/api/info", timeout=1)
                break
            except OSError:
                time.sleep(0.1)
        else:
            pytest.fail("сервер не поднялся")
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=5) == 0
    finally:
        if proc.poll() is None:
            proc.kill()


def test_settings_search_voices(client, cfg):
    import search
    got = client.get("/api/settings").get_json()["search"]
    assert got["voices"] == ["Кубик в Кубе", "TVShows"]
    tio = {"url": "https://torrentio.strem.fun", "on": True,
           "label": "https://torrentio.strem.fun (torrentio)"}         # встроенный, в файле его нет
    assert got["sources"] == [{"url": "https://jac.red", "on": True, "label": "https://jac.red"}, tio]
    assert got["sources_file"].endswith("search_sources.json")
    client.post("/api/settings", json={"search": {"voices": [" LostFilm ", "", "TVShows"]}})
    assert search.load_prefs().voices == ["LostFilm", "TVShows"]
    # Галка снята — источник выключен, но остаётся в списке про запас.
    client.post("/api/settings", json={"search": {"voices": [], "sources_on": {"https://jac.red": False}}})
    assert search.load_sources() == []
    got = client.get("/api/settings").get_json()["search"]
    assert got["sources"] == [{"url": "https://jac.red", "on": False, "label": "https://jac.red"}, tio]
    client.post("/api/settings", json={"search": {"sources_on": {tio["url"]: False}}})
    assert client.get("/api/settings").get_json()["search"]["sources"][1] == {**tio, "on": False}
    assert search.all_sources() == []
    client.post("/api/settings", json={"search": {"sources_on": {tio["url"]: True}}})
    assert search.all_sources() == [search.TORRENTIO]
    client.post("/api/settings", json={"search": {"voices": [], "sources_on": {"https://jac.red": True}}})
    assert search.load_sources() == [{"type": "jacred", "url": "https://jac.red"}, search.TORRENTIO]


def test_scan_summary_names_videos_that_are_not_mkv(tmp_path):
    # Фильм лежит файлом .mp4: «Найдено MKV: 0» выглядело бы поломкой — говорим прямо.
    from web import api
    movie = tmp_path / "The Nice Guys (2016)"
    movie.mkdir()
    (movie / "The Nice Guys (2016).mp4").write_bytes(b"x")
    text, warn = api.scan_report([], movie, recursive=True)
    assert "MKV в папке нет" in text and "«The Nice Guys (2016).mp4»" in text
    # Это причина, а не «пусто» — страница показывает её предупреждением.
    assert warn and api.scan_summary([], movie) == text
    empty = tmp_path / "empty"
    empty.mkdir()
    assert api.scan_report([], empty) == ("MKV в папке нет.", False)
    # Видео в Extras - не причина: о нём не говорим.
    (empty / "Extras").mkdir()
    (empty / "Extras" / "trailer.mp4").write_bytes(b"x")
    assert api.scan_report([], empty, skip="Extras") == ("MKV в папке нет.", False)
    # Признак живёт, пока на экране эта сводка: сменилась папка — его нет.
    st = AppState("desktop")
    st.summary = st.summary_alert = text
    assert st.to_dict()["summary_warn"] is True
    st.set_path(str(empty))
    assert st.to_dict()["summary_warn"] is False


def test_new_password_ends_old_logins(state, cfg):
    c = server.create_app(state, password="один").test_client()
    assert c.post("/api/login", json={"password": "один"}).status_code == 200
    cookie = c.get_cookie("session").value
    other = server.create_app(state, password="два").test_client()
    other.set_cookie("session", cookie)
    assert other.get("/api/state").status_code == 401


def test_answer_is_for_the_question_that_was_asked(state):
    """Пока висел вопрос, на другой странице сменили папку: ответ к ней не относится."""
    from web import replies
    app = server.create_app(state)
    done = []

    @app.post("/api/test-about")
    def ask():
        replies.confirm("go", "Удалить?", "Файлов: 1", about=[state.path + "/S01E01.mkv"])
        done.append(state.path)
        return {"ok": True}

    c = app.test_client()
    state.path = "/lib/A"
    asked = c.post("/api/test-about", json={}).get_json()["ask"]
    said = {"answers": {"go": {"value": True, "about": asked["about"]}}}
    state.path = "/lib/B"
    again = c.post("/api/test-about", json=said).get_json()
    assert again["ask"]["about"] != asked["about"] and done == []
    state.path = "/lib/A"
    assert c.post("/api/test-about", json=said).get_json() == {"ok": True} and done == ["/lib/A"]


def test_secrets_never_leave_the_server_and_survive_saving(client, cfg):
    import kodi
    import qbit
    import telegram
    metaconf.save_settings(metaconf.Settings(tmdb_key="S-tmdb", fanart_key="S-fan", omdb_key="S-omdb"))
    subs.save_settings(subs.Settings("u", "S-os", "S-oskey", True))
    qbit.save_settings(qbit.Settings(url="http://q", password="S-qbit"))
    kodi.save_settings(kodi.Settings(url="http://k", password="S-kodi"))
    telegram.save_settings(telegram.Settings(token="S-tg", chat_id=7))
    res = client.get("/api/settings")
    assert "S-" not in res.get_data(as_text=True)
    form = res.get_json()
    client.post("/api/settings", json={k: form[k] for k in ("meta", "subs", "qbit", "kodi", "telegram")})
    s = metaconf.load_settings()
    assert (s.tmdb_key, s.fanart_key, s.omdb_key) == ("S-tmdb", "S-fan", "S-omdb")
    assert (subs.load_settings().password, subs.load_settings().apikey) == ("S-os", "S-oskey")
    assert (qbit.load_settings().password, kodi.load_settings().password) == ("S-qbit", "S-kodi")
    assert (telegram.load_settings().token, telegram.load_settings().chat_id) == ("S-tg", 7)
    # Набрали новое или стёрли — так и сохраняется.
    client.post("/api/settings", json={"qbit": {**form["qbit"], "password": "new"},
                                       "kodi": {**form["kodi"], "password": ""}})
    assert (qbit.load_settings().password, kodi.load_settings().password) == ("new", "")


def test_typed_after_dots_is_a_new_secret():
    from web import api
    assert api._secret("••••••••", "old") == "old"
    assert api._secret("••••••••new", "old") == "new" and api._secret("•••", "old") == ""


def test_keys_do_not_get_into_errors():
    import net
    e = net.NetError("HTTP 401 для https://api.themoviedb.org/3/tv/1?api_key=SECRET&language=ru", code=401)
    assert "SECRET" not in str(e) and "language=ru" in str(e) and e.code == 401
    assert "SECRET" not in str(net.NetError("https://www.omdbapi.com/?i=tt1&apikey=SECRET"))


def test_scan_of_two_folders_at_once(state, tmp_path, monkeypatch):
    """Вторая страница сканирует другую папку: операция одна, и файлы — той, что сканировали."""
    import threading
    from web import api
    a, b = tmp_path / "A", tmp_path / "B"
    a.mkdir()
    b.mkdir()
    go = threading.Event()
    monkeypatch.setattr(core, "find_tools", lambda: ("mkvmerge", "mkvpropedit"))
    monkeypatch.setattr(core, "scan_folder", lambda folder, *args, **kw: go.wait(5) and [
        core.MkvFile(Path(folder) / "x.mkv", [], duration=1.0)])
    c = server.create_app(state).test_client()
    assert c.post("/api/scan", json={"path": str(a)}).get_json()["job"]
    assert c.post("/api/scan", json={"path": str(b)}).status_code == 409
    assert state.path == str(a)
    go.set()
    assert state.jobs.wait() and not state.stale() and state.files[0].path.parent == a
    # Папку сменили уже после — файлы прежней чужие, и страница их не показывает.
    state.set_path(str(b))
    tabs = c.get("/api/state").get_json()["tabs"]
    assert state.stale() and tabs["tracks"]["rows"] == [] and not tabs["edl"]["have_eps"]
    state.set_path(str(a))
    assert c.get("/api/state").get_json()["tabs"]["edl"]["have_eps"]


def test_saved_password_stays_with_its_server(client, cfg):
    import kodi
    import qbit
    qbit.save_settings(qbit.Settings(url="http://nas:8181", password="S"))
    kodi.save_settings(kodi.Settings(url="http://tv:8080", password="S"))

    def refused(section, url):
        res = client.post("/api/settings", json={section: {"url": url, "password": "••••••••"}})
        return (res.get_json().get("error") or {}).get("title") == "Впишите пароль ещё раз"

    assert refused("qbit", "http://nas:9999") and refused("qbit", "https://nas:8181")
    assert refused("kodi", "http://tv") and not refused("qbit", "nas:8181")
    # Адрес стёрли — пароль ещё в файле, но на новый адрес не уходит и так.
    assert not refused("qbit", "") and qbit.load_settings().url == ""
    assert refused("qbit", "http://evil")
