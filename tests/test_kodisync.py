from pathlib import Path

import pytest

import kodi
import kodisync
import paths

T0 = 10_000.0
STEP = kodisync.CHECK + 1


@pytest.fixture
def lib(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "config_dir", lambda: tmp_path / "cfg")
    monkeypatch.setattr(paths, "_LEGACY_DIR", tmp_path / "legacy")
    kodi.save_settings(kodi.Settings(url="http://tv:8080", remove_folders=True))
    drive = tmp_path / "disk"
    tv, movies = drive / "media" / "tv", drive / "media" / "movies"
    tv.mkdir(parents=True)
    movies.mkdir(parents=True)
    return drive, tv, movies


def put(path: Path, data: bytes = b"video") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def run(sync, tv, movies, n, owned=lambda folder: False):
    sync.check([str(tv)], [str(movies)], "Extras", owned, now=T0 + n * STEP)


def test_snapshot_titles(lib):
    _, tv, movies = lib
    put(tv / "Show (2016)" / "Season 01" / "Show - S01E01.mkv")
    put(movies / "Film (1999)" / "Film (1999).mkv")
    put(movies / "Film (1999)" / "Extras" / "Film (1999) - old.mkv")
    put(movies / "Collection" / "Part 2 (2001)" / "Part 2 (2001).mkv")
    put(movies / "loose.mkv")                              # прямо в корне — не тайтл
    put(tv / ".trash" / "Old" / "x.mkv")                   # служебная папка
    snap = kodisync.snapshot([str(tv)], [str(movies)])
    assert set(snap) == {str(tv / "Show (2016)"), str(movies / "Film (1999)"),
                         str(movies / "Collection" / "Part 2 (2001)")}
    film = snap[str(movies / "Film (1999)")]
    assert kodisync.main_videos(film) == ["Film (1999).mkv"]


def test_removed_video_cleans_and_new_video_scans_when_settled(lib):
    _, tv, movies = lib
    ep1 = put(tv / "Show (2016)" / "Season 01" / "Show - S01E01.mkv")
    sync = kodisync.KodiSync()
    run(sync, tv, movies, 0)                               # первый снимок — без действий
    assert sync.queue == []
    ep1.rename(ep1.with_name("Show - S01E01 - Pilot.mkv"))  # раскладка переименовала
    run(sync, tv, movies, 1)
    assert sync.queue == [["clean", str(tv / "Show (2016)")]]
    run(sync, tv, movies, 2)                               # новое не менялось — скан
    assert ["scan", str(tv / "Show (2016)")] in sync.queue
    assert sync._next() == ["clean", str(tv / "Show (2016)")]   # очистка — первой


def test_growing_file_is_not_scanned_yet(lib):
    _, tv, movies = lib
    sync = kodisync.KodiSync()
    run(sync, tv, movies, 0)
    f = put(movies / "Film (1999)" / "Film.mkv", b"1")
    run(sync, tv, movies, 1)
    f.write_bytes(b"12")                                   # ещё копируется
    run(sync, tv, movies, 2)
    assert sync.queue == []
    run(sync, tv, movies, 3)
    assert sync.queue == [["scan", str(movies / "Film (1999)")]]


def test_movie_deleted_in_kodi_folder_goes_to_drive_trash(lib):
    drive, tv, movies = lib
    trash = drive / ".trash"
    trash.mkdir()
    film = movies / "Film (1999)"
    video = put(film / "Film (1999).mkv")
    put(film / "movie.nfo", b"<movie/>")
    put(film / "Extras" / "old.mkv")
    logged = []
    sync = kodisync.KodiSync(logged.append)
    run(sync, tv, movies, 0)
    video.unlink()                                         # Kodi стёр только видео
    run(sync, tv, movies, 1)
    assert film.is_dir()                                   # первая сверка — только заметили
    run(sync, tv, movies, 2)
    assert not film.exists() and (trash / "Film (1999)" / "movie.nfo").is_file()
    assert ["clean", str(film)] in sync.queue
    assert any("убрана в корзину накопителя" in t for t in logged)


def test_folder_kept_when_torrent_there_or_option_off(lib):
    _, tv, movies = lib
    film = movies / "Film (1999)"
    video = put(film / "Film (1999).mkv")
    put(film / "movie.nfo", b"<movie/>")
    sync = kodisync.KodiSync()
    run(sync, tv, movies, 0)
    video.unlink()
    # Новая версия ещё качается: видео нет, а папка — раздачи.
    for n in (1, 2, 3):
        run(sync, tv, movies, n, owned=lambda folder: folder == film)
    assert film.is_dir()
    # qBittorrent не ответил — тоже не трогать.
    run(sync, tv, movies, 4, owned=None)
    assert film.is_dir()
    kodi.save_settings(kodi.Settings(url="http://tv:8080", remove_folders=False))
    for n in (5, 6):
        run(sync, tv, movies, n)
    assert film.is_dir()


def test_unplugged_drive_changes_nothing(lib):
    _, tv, movies = lib
    put(tv / "Show (2016)" / "Season 01" / "Show - S01E01.mkv")
    sync = kodisync.KodiSync()
    run(sync, tv, movies, 0)
    tv.rename(tv.with_name("tv-off"))                      # накопитель не подключён
    run(sync, tv, movies, 1)
    run(sync, tv, movies, 2)
    assert sync.queue == []


def test_remove_folder_without_drive_trash(tmp_path, monkeypatch):
    monkeypatch.setattr(kodisync.sys, "platform", "linux")
    folder = put(tmp_path / "Film (1999)" / "movie.nfo").parent
    assert kodisync.remove_folder(folder) == "насовсем" and not folder.exists()


class FakeKodi:
    sent: list = []

    def __init__(self, *a, **kw):
        pass

    def busy(self):
        return False

    def sources(self):
        return ["smb://nas/media/tv/", "smb://nas/media/movies/"]

    def scan(self, directory=""):
        FakeKodi.sent.append(("scan", directory))

    def clean(self, directory=""):
        FakeKodi.sent.append(("clean", directory))

    items: list = []          # файлы в медиатеке Kodi (пути Kodi)

    def remove_missing(self, directory, exists):
        gone = [f for f in FakeKodi.items if f.startswith(directory) and not exists(f)]
        FakeKodi.items = [f for f in FakeKodi.items if f not in gone]
        FakeKodi.sent.append(("remove", directory, len(gone)))
        return len(gone)


def test_clean_removes_entries_of_vanished_folder_itself(lib, monkeypatch):
    # Kodi успел просканировать папку раздачи, раскладка увезла её файлы в папку тайтла:
    # очистку исчезнувшей папки Kodi 22 пропускает - записи убираются по одной.
    drive, tv, movies = lib
    put(tv / "Show (2016)" / "Season 01" / "Show - S01E01.mkv")
    raw = "smb://nas/media/tv/Show.S01.1080p/"
    FakeKodi.sent = []
    FakeKodi.items = [raw + "Show.S01E01.mkv", "smb://nas/media/tv/Show (2016)/Season 01/Show - S01E01.mkv"]
    monkeypatch.setattr(kodi, "Client", FakeKodi)
    sync = kodisync.KodiSync(log=lambda text: logs.append(text))
    logs = []
    sync.request(tv / "Show.S01.1080p", kodisync.CLEAN)
    sync.flush([str(tv), str(movies)])
    assert FakeKodi.sent == [("remove", raw, 1), ("clean", raw)]
    assert FakeKodi.items == ["smb://nas/media/tv/Show (2016)/Season 01/Show - S01E01.mkv"]
    assert "убрано записей без файлов: 1" in logs[-1]


def test_vanished_drive_removes_nothing(lib, monkeypatch):
    drive, tv, movies = lib
    pmap = kodi.PathMap(str(drive), "smb://nas/")
    exists = kodisync._exists(pmap, [str(tv), str(movies)])
    assert not exists("smb://nas/media/tv/Gone/E01.mkv")
    assert exists("smb://other/media/tv/Gone/E01.mkv")          # не наш путь
    assert kodisync._exists(pmap, [str(drive / "unplugged")])("smb://nas/media/tv/Gone/E01.mkv")
    assert pmap.to_local("smb://nas/media/tv/Show (2016)/E01.mkv") == tv / "Show (2016)" / "E01.mkv"


def test_flush_one_by_one_and_never_whole_library_clean(lib, monkeypatch):
    drive, tv, movies = lib
    FakeKodi.sent = []
    monkeypatch.setattr(kodi, "Client", FakeKodi)
    sync = kodisync.KodiSync()
    away = drive.parent / "downloads" / "Show.S01"          # раздача до раскладки
    sync.request(away)
    sync.request(away, kodisync.CLEAN)
    sync.request(tv / "Show (2016)", kodisync.SCAN)
    roots = [str(tv), str(movies)]
    sync.flush(roots)                                      # вне медиатеки — очистка отброшена
    assert FakeKodi.sent == []
    sync.flush(roots)                                      # скан вне медиатеки — вся медиатека
    sync.flush(roots)
    assert FakeKodi.sent == [("scan", ""), ("scan", "smb://nas/media/tv/Show (2016)/")]
    assert sync.queue == []


def test_library_tab_apply_asks_kodi(lib, monkeypatch):
    from types import SimpleNamespace
    from web import tab_library
    _, tv, _ = lib
    sync = kodisync.KodiSync()
    monkeypatch.setattr(sync, "flush", lambda roots, now=None: None)
    st = SimpleNamespace(tabs={"torrents": SimpleNamespace(autopilot=SimpleNamespace(kodi=sync))})
    old, new = Path("/downloads/Show.S01"), tv / "Show (2016)"
    tab_library._kodi_after(st, old, new)
    assert sync.queue == [["clean", str(old)], ["clean", str(new)], ["scan", str(new)]]


def test_client_remove_missing_by_path_prefix(monkeypatch):
    c = kodi.Client("http://tv:8080")
    calls = []

    def rpc(method, **params):
        calls.append((method, params))
        if method == "VideoLibrary.GetEpisodes":
            return {"episodes": [{"episodeid": 1, "file": "gone"}, {"episodeid": 2, "file": "gone"},
                                 {"episodeid": 3, "file": "here"}]}
        if method == "VideoLibrary.GetMovies":
            return {"movies": None}
        if params.get("episodeid") == 2:
            raise kodi.KodiError("Kodi: Invalid params")       # уже убрана - пропускаем
        return "OK"

    monkeypatch.setattr(c, "rpc", rpc)
    assert c.remove_missing("smb://nas/tv/Show/", lambda f: f == "here") == 1
    assert calls[0][1]["filter"] == {"field": "path", "operator": "startswith",
                                     "value": "smb://nas/tv/Show/"}
    assert ("VideoLibrary.RemoveEpisode", {"episodeid": 1}) in calls
    assert not any(p.get("episodeid") == 3 for m, p in calls if m.startswith("VideoLibrary.Remove"))


def test_set_folder_name_as_kodi_looks_for_it():
    assert (kodi.legal_name("Code Geass: Lelouch of the Rebellion Collection")
            == "Code Geass_ Lelouch of the Rebellion Collection")
    assert kodi.legal_name('A/B\\C?D*E"F<G>H|I.') == "A_B_C_D_E_F_G_H_I"


def test_sets_folder_from_kodi_setting(monkeypatch):
    def rpc(self, method, **params):
        if method == "Settings.GetSettingValue":
            assert params == {"setting": "videolibrary.moviesetsfolder"}
            return {"value": "smb://nas/share/media/movie_set_artwork/"}
        return {"sources": [{"file": "smb://nas/share/media/movies/"}]}

    monkeypatch.setattr(kodi.Client, "rpc", rpc)
    s = kodi.Settings(url="http://tv:8080")
    roots = ["/media/disk/share/media/movies"]
    assert kodi.sets_folder(s, roots) == Path("/media/disk/share/media/movie_set_artwork")
    assert kodi.sets_folder(kodi.Settings(), roots) is None          # Kodi не подключён

    def offline(self, method, **params):
        raise kodi.KodiOffline("Kodi недоступен")
    monkeypatch.setattr(kodi.Client, "rpc", offline)
    assert kodi.sets_folder(s, roots) is None


def test_collection_folder_with_films_below_is_never_removed(lib):
    """Фильм лежал прямо в папке коллекции и переехал в свою подпапку: своих видео у
    коллекции больше нет, но фильмы внутри — есть."""
    _, tv, movies = lib
    loose = put(movies / "Collection" / "Film.mkv")
    other = put(movies / "Collection" / "Other (2001)" / "Other (2001).mkv")
    sync = kodisync.KodiSync()
    run(sync, tv, movies, 0)
    home = movies / "Collection" / "Film (2000)" / "Film (2000).mkv"
    home.parent.mkdir()
    loose.rename(home)
    for n in range(1, 5):
        run(sync, tv, movies, n)
    assert home.exists() and other.exists()


def test_unreadable_folder_is_not_an_empty_one(lib, monkeypatch):
    """Диск не отдал папку тайтла две сверки подряд — это не «видео удалили»."""
    _, tv, movies = lib
    ep = put(tv / "Show (2016)" / "Season 01" / "Show - S01E01.mkv")
    sync = kodisync.KodiSync()
    run(sync, tv, movies, 0)
    real = kodisync.os.scandir

    def scandir(path="."):
        if Path(path).name == "Season 01":
            raise OSError(5, "Input/output error", str(path))
        return real(path)

    monkeypatch.setattr(kodisync.os, "scandir", scandir)
    for n in range(1, 5):
        run(sync, tv, movies, n)
    monkeypatch.undo()
    assert ep.exists() and sync.queue == []


def test_root_taken_out_of_settings_does_not_empty_its_titles(lib):
    _, tv, movies = lib
    film = put(movies / "Film (1999)" / "Film (1999).mkv")
    sync = kodisync.KodiSync()
    run(sync, tv, movies, 0)
    film.rename(movies / "gone.mkv")
    run(sync, tv, movies, 1)                               # отмечена: видео нет
    for n in (2, 3):
        sync.check([str(tv)], [], "Extras", lambda f: False, now=T0 + n * STEP)
    assert film.parent.is_dir()


def test_previous_version_of_film_in_extras_keeps_the_folder(lib):
    """Новая версия не докачалась и убрана: в Extras — единственная копия фильма."""
    _, tv, movies = lib
    film = put(movies / "Film (1999)" / "Film (1999).mkv")
    old = put(movies / "Film (1999)" / "Extras" / "Film (1999) (2).mkv")
    other = put(movies / "Other (2001)" / "Other (2001).mkv")
    put(movies / "Other (2001)" / "Extras" / "Making of.mkv")
    sync = kodisync.KodiSync()
    run(sync, tv, movies, 0)
    film.unlink()
    other.unlink()
    for n in range(1, 4):
        run(sync, tv, movies, n)
    assert old.exists() and not other.parent.exists()       # просто бонусы папку не держат


def test_film_put_into_folder_while_qbittorrent_was_asked(lib):
    _, tv, movies = lib
    film = put(movies / "Film (1999)" / "Film (1999).mkv")
    sync = kodisync.KodiSync()
    run(sync, tv, movies, 0)
    film.unlink()
    run(sync, tv, movies, 1)

    def owned(folder):
        put(film, b"new")
        return False

    run(sync, tv, movies, 2, owned)
    assert film.read_bytes() == b"new"


def test_folder_the_page_works_with_is_not_removed(lib):
    import busy
    _, tv, movies = lib
    film = put(movies / "Film (1999)" / "Film (1999).mkv")
    sync = kodisync.KodiSync()
    run(sync, tv, movies, 0)
    film.unlink()
    with busy.hold(film.parent):
        for n in (1, 2, 3):
            run(sync, tv, movies, n)
        assert film.parent.is_dir()
    run(sync, tv, movies, 4)
    assert not film.parent.exists()


def test_collection_of_film_left_in_place_goes_to_kodi_base(lib, monkeypatch):
    # Фильм не переехал: заново Kodi его не читает - коллекция пишется в его базу сама.
    _, tv, movies = lib
    put(movies / "Film (1999)" / "movie.nfo", "<movie><set><name>Моя</name></set></movie>".encode())
    calls = []

    def rpc(self, method, **params):
        calls.append((method, params))
        if method == "Files.GetSources":
            return {"sources": [{"file": "smb://nas/media/movies/"}]}
        if method == "VideoLibrary.GetMovies":
            return {"movies": [{"movieid": 7, "set": ""}, {"movieid": 8, "set": "Моя"}, {"movieid": 9, "set": "x"}]}
        if method == "VideoLibrary.SetMovieDetails" and params["movieid"] == 7:
            raise kodi.KodiError("Kodi: Invalid params")       # пропускаем - очередь не встаёт
        return {}

    monkeypatch.setattr(kodi.Client, "rpc", rpc)
    sync = kodisync.KodiSync()
    sync.request(movies / "Film (1999)", kodisync.SET)
    sync.request(movies / "Gone (2000)", kodisync.SET)
    assert kodisync.KodiSync().queue == sync.queue             # переживает перезапуск
    sync.flush([str(tv), str(movies)])
    assert ("VideoLibrary.SetMovieDetails", {"movieid": 9, "set": "Моя"}) in calls
    assert not any(p.get("movieid") == 8 for _, p in calls)
    calls.clear()
    sync.flush([str(tv), str(movies)])                          # папки уже нет - просто снято
    assert sync.queue == [] and not any(m.startswith("VideoLibrary") for m, _ in calls)


def test_collection_pictures_go_to_kodi_base(lib, monkeypatch):
    # Адрес папки картинок в настройках Kodi бывает устаревшим — картинки пишутся в базу
    # путём, который сработает: тем же, что у источников.
    drive, tv, movies = lib
    folder = drive / "media" / "movie_set_artwork" / "Code Geass_ Collection"
    put(folder / "poster.jpg")
    put(folder / "poster_old.jpg")
    put(folder / "fanart.png")
    base = "smb://nas/media/movie_set_artwork/Code Geass_ Collection/"
    calls = []

    def rpc(self, method, **params):
        calls.append((method, params))
        return {"Files.GetSources": {"sources": [{"file": "smb://nas/media/movies/"}]},
                "VideoLibrary.GetMovieSets": {"sets": [{"setid": 3, "title": "Other"},
                                                       {"setid": 4, "title": "Code Geass: Collection"}]},
                "Textures.GetTextures": {"textures": [{"textureid": 9}] if "poster" in str(params) else []},
                }.get(method, {})

    monkeypatch.setattr(kodi.Client, "rpc", rpc)
    sync = kodisync.KodiSync()
    sync.request(folder, kodisync.ART)
    sync.request(folder.with_name("Gone"), kodisync.ART)       # коллекции в Kodi нет — просто снято
    for _ in range(2):
        sync.flush([str(tv), str(movies)])
    assert sync.queue == []
    assert [p for m, p in calls if m == "VideoLibrary.SetMovieSetDetails"] == [
        {"setid": 4, "art": {"poster": base + "poster.jpg", "fanart": base + "fanart.png"}}]
    # Прежняя картинка под тем же именем — из кэша Kodi убрана.
    assert [p["textureid"] for m, p in calls if m == "Textures.RemoveTexture"] == [9]
