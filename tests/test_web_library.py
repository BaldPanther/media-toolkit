from pathlib import Path

import pytest

import artwork
import library
import metaconf
import metadata
import paths
from web import server
from web.state import AppState

REAL_DOWNLOAD = artwork.download      # в env скачивание подменено — здесь настоящее


def _info(name_language=metaconf.NAME_EN):
    info = metadata.MediaInfo(kind=library.TV, tmdb_id=10283, title="Арчер", title_en="Archer",
                              original_title="Archer", original_language="en", year=2009,
                              name_language=name_language)
    for n, (ru, en) in enumerate([("Охота на крота", "Mole Hunt"),
                                  ("Тренировочный день", "Training Day")], start=1):
        info.episodes[(1, n)] = metadata.EpisodeInfo(1, n, title=ru, title_en=en)
    info.art = [
        metadata.ArtCandidate(metadata.ART_POSTER, "https://x/p-en.jpg", "https://x/t-en.jpg", "en", 1000, 1500),
        metadata.ArtCandidate(metadata.ART_POSTER, "https://x/p-ru.jpg", "https://x/t-ru.jpg", "ru", 1000, 1500),
        metadata.ArtCandidate(metadata.ART_SEASON, "https://x/s1.jpg", "https://x/s1t.jpg", "en", 1000, 1500, season=1),
    ]
    return info


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "config_dir", lambda: tmp_path / "cfg")
    monkeypatch.setattr(paths, "_LEGACY_DIR", tmp_path / "legacy")
    tv = tmp_path / "tv"
    raw = tv / "Archer.S01.1080p.BluRay-GRP"
    raw.mkdir(parents=True)
    for n in (1, 2):
        (raw / f"Archer.S01E0{n}.1080p.BluRay-GRP.mkv").write_bytes(b"x")
    (raw / "RARBG.txt").write_text("junk")
    metaconf.save_settings(metaconf.Settings(tmdb_key="k", tv_roots=[str(tv)],
                                             art_languages=["ru", "en", ""]))
    hits = [metadata.SearchHit(library.TV, 10283, "Archer", 2009)]
    monkeypatch.setattr(metadata, "search", lambda kind, q, s, year=None: list(hits))
    monkeypatch.setattr(metadata, "fetch", lambda *a, **kw: _info())

    def fake_download(tasks, stop=None, progress=None):
        for t in tasks:
            t.dest.write_bytes(b"img")
        return [artwork.ArtResult(t, True) for t in tasks]

    monkeypatch.setattr(artwork, "download", fake_download)
    st = AppState("desktop")
    app = server.create_app(st)
    app.testing = True
    return st, app.test_client(), raw, hits


def _tab(c):
    return c.get("/api/state").get_json()["tabs"]["library"]


def test_path_change_guesses_title(env):
    st, c, raw, _ = env
    c.post("/api/path", json={"path": str(raw)})
    t = _tab(c)
    assert (t["query"], t["year"]) == ("Archer", "")


@pytest.mark.parametrize("folder", ["Season 04", "Specials"])
def test_season_folder_is_searched_by_show_name(env, monkeypatch, folder):
    # По словам «Season 04» TMDb находил «Digimon Frontier».
    st, c, raw, hits = env
    season = raw.parent / "High School DxD (2012)" / folder
    season.mkdir(parents=True)
    asked = []
    monkeypatch.setattr(metadata, "search",
                        lambda kind, q, s, year=None: asked.append((q, year)) or list(hits))
    c.post("/api/path", json={"path": str(season)})
    assert (_tab(c)["query"], _tab(c)["year"]) == ("High School DxD", "2012")
    c.post("/api/library/find", json={})
    assert st.jobs.wait()
    assert asked == [("High School DxD", 2012)]


def test_season_folder_in_library_root_has_no_guess(env, monkeypatch):
    st, c, raw, _ = env
    season = raw.parent / "Season 04"
    season.mkdir()
    monkeypatch.setattr(metadata, "search", lambda *a, **kw: pytest.fail("искать нечего"))
    c.post("/api/path", json={"path": str(season)})
    assert _tab(c)["query"] == ""
    assert c.post("/api/library/find", json={}).get_json()["error"]["title"] == "Нет названия"


def test_find_single_hit_loads_info_and_plan(env):
    st, c, raw, _ = env
    c.post("/api/path", json={"path": str(raw)})
    res = c.post("/api/library/find", json={}).get_json()
    assert res["job"]["title"] == "Поиск в TMDb"
    assert st.jobs.wait()
    assert st.jobs.last.status == "done", st.jobs.last.error
    t = _tab(c)
    assert t["hit"]["tmdb_id"] == 10283
    assert t["info"]["folder"] == "Archer (2009)"
    # Лучший постер — русский (он первый в приоритете языков).
    poster = next(a for a in t["art"] if a["kind"] == metadata.ART_POSTER)
    assert poster["candidate"]["lang"] == "ru"
    # На Windows пути — через «\»: сравниваем без разницы в разделителе.
    nexts = [r["next"].replace("\\", "/") for r in t["rows"] if r["i"] is not None]
    assert "Archer (2009)/Season 01/Archer - S01E01 - Mole Hunt.mkv" in nexts
    junk = next(r for r in t["rows"] if r["junk"])
    assert junk["sel"] is True
    assert any(r.get("write") and r["next"].endswith("tvshow.nfo") for r in t["rows"])


def test_find_retries_with_group_tag(env, monkeypatch):
    st, c, raw, hits = env
    tagged = raw.parent / "[REC] Archer [BDRip 1080p]"
    raw.rename(tagged)
    asked = []

    def search(kind, q, s, year=None):
        asked.append(q)
        return list(hits) if q.startswith("REC]") else []

    monkeypatch.setattr(metadata, "search", search)
    c.post("/api/path", json={"path": str(tagged)})
    assert _tab(c)["query"] == "Archer"
    c.post("/api/library/find", json={})
    assert st.jobs.wait()
    assert asked == ["Archer", "REC] Archer"]
    t = _tab(c)
    assert t["hit"]["tmdb_id"] == 10283 and t["query"] == "REC] Archer"


def test_find_typed_query_is_not_retried(env, monkeypatch):
    st, c, raw, _ = env
    tagged = raw.parent / "[Group] Archer"
    raw.rename(tagged)
    asked = []
    monkeypatch.setattr(metadata, "search", lambda kind, q, s, year=None: asked.append(q) or [])
    c.post("/api/path", json={"path": str(tagged)})
    c.post("/api/library/find", json={"query": "Арчер"})
    assert st.jobs.wait()
    assert asked == ["Арчер"]


def test_art_language_choice_and_manual_pick(env):
    st, c, raw, _ = env
    c.post("/api/path", json={"path": str(raw)})
    c.post("/api/library/find", json={})
    st.jobs.wait()
    c.post("/api/library/art_language", json={"choice": "en"})
    poster = next(a for a in _tab(c)["art"] if a["kind"] == metadata.ART_POSTER)
    assert poster["candidate"]["lang"] == "en"
    opts = c.post("/api/library/art/options", json={"kind": metadata.ART_POSTER}).get_json()
    ru = next(i for i in opts["items"] if i["lang"] == "ru")
    c.post("/api/library/art/choose", json={"kind": metadata.ART_POSTER, "index": ru["i"]})
    poster = next(a for a in _tab(c)["art"] if a["kind"] == metadata.ART_POSTER)
    assert poster["candidate"]["lang"] == "ru"


def test_name_language_override_is_saved(env):
    st, c, raw, _ = env
    c.post("/api/path", json={"path": str(raw)})
    c.post("/api/library/find", json={})
    st.jobs.wait()
    c.post("/api/library/name_language", json={"choice": "local"})
    assert metaconf.load_settings().name_overrides == {"tv:10283": metaconf.NAME_LOCAL}
    t = _tab(c)
    assert t["name_choice"] == "local"
    assert t["info"]["folder"] == "Арчер (2009)"


def test_apply_renames_writes_nfo_and_switches_path(env, monkeypatch):
    st, c, raw, _ = env
    import core
    monkeypatch.setattr(core, "scan_folder", lambda folder, recursive, **kw: [])
    c.post("/api/path", json={"path": str(raw)})
    c.post("/api/library/find", json={})
    st.jobs.wait()
    junk = next(r for r in _tab(c)["rows"] if r["junk"])
    c.post("/api/library/junk", json={"index": junk["i"]})      # мусор не трогаем
    ask = c.post("/api/library/apply", json={}).get_json()
    assert ask["ask"]["id"] == "apply"
    c.post("/api/library/apply", json={"answers": {"apply": True}})
    assert st.jobs.wait()
    assert st.jobs.last.status == "done", st.jobs.last.error
    root = raw.parent / "Archer (2009)"
    assert (root / "Season 01" / "Archer - S01E01 - Mole Hunt.mkv").exists()
    assert (root / "Season 01" / "Archer - S01E02 - Training Day.nfo").exists()
    assert (root / "tvshow.nfo").exists()
    assert (root / "poster.jpg").exists()
    assert st.path == str(root)
    assert _tab(c)["hit"]["tmdb_id"] == 10283               # тайтл не сброшен сменой пути
    assert "переименовано 2" in st.jobs.last.summary


def _qbit_torrent(monkeypatch, raw):
    """Папка `raw` — раздача qBittorrent; вторая серия ещё не скачана."""
    import qbit
    from test_qbit import FakeClient
    fake = FakeClient(raw.parent)
    fake.add("h", {f"{raw.name}/{p.name}": 1 for p in sorted(raw.iterdir())})
    (raw / "Archer.S01E02.1080p.BluRay-GRP.mkv").unlink()
    monkeypatch.setattr(qbit, "load_settings", lambda: qbit.Settings(url="http://q"))
    monkeypatch.setattr(qbit, "connect", lambda settings: fake)
    return fake


def test_torrent_folder_is_renamed_through_qbit(env, monkeypatch):
    st, c, raw, _ = env
    import core
    monkeypatch.setattr(core, "scan_folder", lambda folder, recursive, **kw: [])
    fake = _qbit_torrent(monkeypatch, raw)
    c.post("/api/path", json={"path": str(raw)})
    c.post("/api/library/find", json={})
    assert st.jobs.wait()
    statuses = [r["status"] for r in _tab(c)["rows"] if r["i"] is not None]
    assert any("ещё не скачан - переименует qBittorrent" in s for s in statuses)
    assert any(s.endswith("через qBittorrent") for s in statuses)
    ask = c.post("/api/library/apply", json={}).get_json()
    assert "Из них через qBittorrent: 3" in ask["ask"]["text"]
    c.post("/api/library/apply", json={"answers": {"apply": True}})
    assert st.jobs.wait()
    assert st.jobs.last.status == "done", st.jobs.last.error
    assert sorted(new for _, new in fake.renamed) == [
        "Archer (2009)/Extras/RARBG.txt",
        "Archer (2009)/Season 01/Archer - S01E01 - Mole Hunt.mkv",
        "Archer (2009)/Season 01/Archer - S01E02 - Training Day.mkv"]
    root = raw.parent / "Archer (2009)"
    # .nfo недокачанной серии уже лежит там, куда qBittorrent её докачает.
    assert (root / "Season 01" / "Archer - S01E02 - Training Day.nfo").exists()
    assert "из них через qBittorrent 3" in st.jobs.last.summary
    # После прогона план строится по новым именам раздачи: менять нечего.
    assert "В плане изменений: 0" in _tab(c)["plan_status"]


def test_unreachable_qbit_asks_before_renaming_on_disk(env, monkeypatch):
    st, c, raw, _ = env
    import qbit

    def down(*a, **kw):
        raise qbit.QbitError("qBittorrent недоступен (http://q): timed out")

    monkeypatch.setattr(qbit, "torrents_in", down)
    c.post("/api/path", json={"path": str(raw)})
    c.post("/api/library/find", json={})
    assert st.jobs.wait()
    res = c.post("/api/library/apply", json={"answers": {"apply": True}}).get_json()
    assert res["ask"]["id"] == "qbit"
    assert "timed out" in res["ask"]["text"]


def test_policy_ask_asks_second_question(env, monkeypatch):
    st, c, raw, _ = env
    import core
    monkeypatch.setattr(core, "scan_folder", lambda folder, recursive, **kw: [])
    c.post("/api/path", json={"path": str(raw)})
    c.post("/api/library/find", json={})
    st.jobs.wait()
    c.post("/api/library/options", json={"policy": metaconf.POLICY_ASK})
    res = c.post("/api/library/apply", json={"answers": {"apply": True}}).get_json()
    assert res["ask"]["id"] == "policy"
    assert [b["value"] for b in res["ask"]["buttons"]] == [None, "missing_only", "overwrite"]


def test_episode_override_rebuilds_plan(env, tmp_path):
    st, c, raw, _ = env
    (raw / "Archer.S01E02.1080p.BluRay-GRP.mkv").rename(raw / "Archer - bonus.mkv")
    c.post("/api/path", json={"path": str(raw)})
    c.post("/api/library/find", json={})
    st.jobs.wait()
    row = next(r for r in _tab(c)["rows"] if r["video"] and "bonus" in r["now"])
    assert "нет номера" in row["status"]
    c.post("/api/library/episode", json={"index": row["i"], "season": "1", "episode": "2"})
    nexts = [r["next"].replace("\\", "/") for r in _tab(c)["rows"]]
    assert "Archer (2009)/Season 01/Archer - S01E02 - Training Day.mkv" in nexts


def test_pending_take_and_ignore(env):
    st, c, raw, _ = env
    c.post("/api/library/pending", json={})
    assert st.jobs.wait()
    t = _tab(c)
    assert [p["name"] for p in t["pending"]] == [raw.name]
    c.post("/api/library/pending/take", json={"path": str(raw)})
    assert st.path == str(raw)
    assert _tab(c)["kind_choice"] == "tv"
    c.post("/api/library/pending/ignore", json={"path": str(raw)})
    assert _tab(c)["pending"] == []
    assert library.is_ignored(raw)


def test_system_junk_find_then_delete(env, monkeypatch):
    st, c, raw, _ = env
    ds = raw / ".DS_Store"
    ds.write_bytes(b"x")
    monkeypatch.setattr(library, "send_to_trash_available", lambda: False)
    c.post("/api/library/system-junk", json={})
    assert st.jobs.wait()
    assert _tab(c)["system_junk"] == 1
    ask = c.post("/api/library/system-junk/delete", json={}).get_json()
    assert ask["ask"]["id"] == "delete"
    assert ".DS_Store - 1" in ask["ask"]["text"]
    c.post("/api/library/system-junk/delete", json={"answers": {"delete": True}})
    assert st.jobs.wait()
    assert not ds.exists()


def test_find_without_key(env):
    st, c, raw, _ = env
    metaconf.save_settings(metaconf.Settings())
    st.tabs["library"].on_settings_changed()
    c.post("/api/path", json={"path": str(raw)})
    res = c.post("/api/library/find", json={})
    assert res.status_code == 400
    assert res.get_json()["error"]["title"] == "Нет ключа TMDb"


# ------------------------------------------------ картинки из папки --

def _poster(c):
    return next(a for a in _tab(c)["art"] if a["kind"] == metadata.ART_POSTER)


def test_local_art_is_shown_before_find_and_kept_by_default(env):
    st, c, raw, _ = env
    (raw / "poster.jpg").write_bytes(b"old")
    c.post("/api/path", json={"path": str(raw)})
    # Тайтл ещё не искали, а постер из папки уже виден — и в шапке, и в «Картинках».
    poster = _poster(c)
    assert poster["fate"] == "keep" and poster["candidate"] is None
    assert _tab(c)["local_poster"] == poster["local"]
    assert c.get(poster["local"]).data == b"old"
    c.post("/api/library/find", json={})
    st.jobs.wait()
    # Нашли: лежащий постер остаётся (политика «докачивать недостающее»), хотя
    # папку переименуют; чего в папке нет — скачается.
    poster = _poster(c)
    assert poster["fate"] == "keep" and not poster["picked"]
    assert c.get(poster["local"]).data == b"old"
    season = next(a for a in _tab(c)["art"] if a["kind"] == metadata.ART_SEASON)
    assert season["fate"] == "download" and season["local"] is None


def test_manual_pick_replaces_existing_art(env, monkeypatch):
    st, c, raw, _ = env
    import core
    monkeypatch.setattr(core, "scan_folder", lambda folder, recursive, **kw: [])
    (raw / "poster.jpg").write_bytes(b"old")
    c.post("/api/path", json={"path": str(raw)})
    c.post("/api/library/find", json={})
    st.jobs.wait()
    opts = c.post("/api/library/art/options", json={"kind": metadata.ART_POSTER}).get_json()
    en = next(i for i in opts["items"] if i["lang"] == "en")
    c.post("/api/library/art/choose", json={"kind": metadata.ART_POSTER, "index": en["i"]})
    # Выбрали сами — заменит лежащую, хотя политика «докачивать недостающее».
    poster = _poster(c)
    assert poster["fate"] == "replace" and poster["picked"]
    row = next(r for r in _tab(c)["rows"] if r.get("write") and r["status"] == "перезапишется")
    assert row["next"].replace("\\", "/") == "Archer (2009)/poster.jpg" and row["kind"] == "change"
    # Прежний постер не пропадёт: в плане видно, что он переедет в Extras.
    assert poster["backup"] == "Extras/poster.jpg"
    kept = next(r for r in _tab(c)["rows"] if r["status"] == "прежняя - в Extras")
    assert kept["now"].replace("\\", "/").endswith("/poster.jpg")
    assert kept["next"].replace("\\", "/") == "Archer (2009)/Extras/poster.jpg"
    # Передумали — остаётся прежняя.
    c.post("/api/library/art/keep", json={"kind": metadata.ART_POSTER})
    poster = _poster(c)
    assert poster["fate"] == "keep" and not poster["picked"]
    # Выбрали снова и применили: постер перезаписан, выбор больше не висит.
    c.post("/api/library/art/choose", json={"kind": metadata.ART_POSTER, "index": en["i"]})
    c.post("/api/library/apply", json={"answers": {"apply": True}})
    assert st.jobs.wait()
    assert st.jobs.last.status == "done", st.jobs.last.error
    assert (raw.parent / "Archer (2009)" / "poster.jpg").read_bytes() == b"img"
    poster = _poster(c)
    assert poster["fate"] == "keep" and not poster["picked"] and poster["backup"] is None


def test_apply_moves_replaced_picture_to_extras(env, monkeypatch):
    # То же, но со скачиванием по-настоящему (подменена только сеть): прежний постер
    # после «Применить» лежит в Extras, и следующий план его мусором не считает.
    st, c, raw, _ = env
    import core
    monkeypatch.setattr(core, "scan_folder", lambda folder, recursive, **kw: [])
    monkeypatch.setattr(artwork, "download", REAL_DOWNLOAD)
    monkeypatch.setattr(artwork.net, "download_file",
                        lambda url, dest, **kw: dest.write_bytes(b"new:" + url.encode()) or 1)
    (raw / "poster.jpg").write_bytes(b"old")
    c.post("/api/path", json={"path": str(raw)})
    c.post("/api/library/find", json={})
    st.jobs.wait()
    junk = next(r for r in _tab(c)["rows"] if r["junk"])
    c.post("/api/library/junk", json={"index": junk["i"]})      # мусор раздачи не трогаем
    opts = c.post("/api/library/art/options", json={"kind": metadata.ART_POSTER}).get_json()
    en = next(i for i in opts["items"] if i["lang"] == "en")
    c.post("/api/library/art/choose", json={"kind": metadata.ART_POSTER, "index": en["i"]})
    c.post("/api/library/apply", json={"answers": {"apply": True}})
    assert st.jobs.wait()
    assert st.jobs.last.status == "done", st.jobs.last.error
    root = raw.parent / "Archer (2009)"
    assert (root / "poster.jpg").read_bytes() == b"new:https://x/p-en.jpg"
    assert (root / "Extras" / "poster.jpg").read_bytes() == b"old"
    assert "прежних картинок в Extras 1" in st.jobs.last.summary
    # Следующий план: постер из Extras — не мусор и в корень на место нового не едет.
    t = _tab(c)
    kept = next(r for r in t["rows"] if r["now"].replace("\\", "/").endswith("Extras/poster.jpg"))
    assert kept["next"].replace("\\", "/") == "Archer (2009)/Extras/poster.jpg"
    assert kept["kind"] == "nochange" and not kept["junk"]
    assert "В плане изменений: 0" in t["plan_status"] and "конфликт" not in t["plan_status"]
    assert _poster(c)["fate"] == "keep"


def test_local_art_route_serves_only_known_kinds(env):
    st, c, raw, _ = env
    c.post("/api/path", json={"path": str(raw)})
    assert c.get("/api/library/local-art/poster").status_code == 404        # в папке постера нет
    assert c.get("/api/library/local-art/RARBG.txt").status_code == 404     # не вид картинки


def test_release_specials_matched_on_fetch(env, monkeypatch):
    import core
    import tmdb
    st, c, raw, _ = env
    show = raw.parent / "[Snow-Raws] Archer [BDRip]"
    raw.rename(show)
    for name in ("SP - 01", "SP - 02", "OVA - 01"):
        (show / f"[Snow-Raws] Archer {name} [BDRip].mkv").write_bytes(b"x")
    info = _info()
    for n, aired, runtime in [(1, "2009-08-01", 24), (2, "2010-02-01", 4),
                              (3, "2010-03-01", 4), (4, "2010-04-01", 24), (5, "2011-05-01", 24)]:
        info.episodes[(0, n)] = metadata.EpisodeInfo(0, n, title=f"Спешл {n}",
                                                     title_en=f"Special {n}",
                                                     aired=aired, runtime=runtime)
    monkeypatch.setattr(metadata, "fetch", lambda *a, **kw: info)
    monkeypatch.setattr(core, "video_info",
                        lambda p: (1920, 1440.0 if "OVA" in p.name else 230.0, "HEVC"))
    monkeypatch.setattr(tmdb, "tv", lambda tid, key, **kw: {"seasons": [
        {"season_number": 0, "air_date": "2009-08-01"},
        {"season_number": 1, "air_date": "2009-09-17"},
        {"season_number": 2, "air_date": "2011-01-27"}]})
    c.post("/api/path", json={"path": str(show)})
    c.post("/api/library/find", json={})
    assert st.jobs.wait() and st.jobs.last.status == "done", st.jobs.last.error
    rows = {r["now"].replace("\\", "/").rsplit("/", 1)[-1]: r for r in _tab(c)["rows"] if r["video"]}
    # Мини-спешлы - однозначно по длине в окне первого сезона.
    assert rows["[Snow-Raws] Archer SP - 01 [BDRip].mkv"]["next"].replace("\\", "/") \
        .endswith("Specials/Archer - S00E02 - Special 2.mkv")
    assert rows["[Snow-Raws] Archer SP - 02 [BDRip].mkv"]["next"].replace("\\", "/") \
        .endswith("Specials/Archer - S00E03 - Special 3.mkv")
    # Получасовых в окне два (S00E01 и S00E04) - не угадываем, подсказываем.
    ova = rows["[Snow-Raws] Archer OVA - 01 [BDRip].mkv"]
    assert "нет номера" in ova["status"] and "S00E01, S00E04" in ova["status"]


def test_movie_collection_choice_saved_and_changes_plan(env, monkeypatch, tmp_path):
    st, c, raw, hits = env
    movies = tmp_path / "movies"
    src = movies / "Deadpool.and.Wolverine.2024.WEB-DL"
    src.mkdir(parents=True)
    (src / "movie.mkv").write_bytes(b"x")
    c.post("/api/settings", json={"meta": {"movies_roots": [str(movies)]}})
    hits[:] = [metadata.SearchHit(library.MOVIE, 533535, "Deadpool & Wolverine", 2024)]

    def fetch(kind, tmdb_id, s, **kw):
        info = metadata.MediaInfo(kind=library.MOVIE, tmdb_id=533535, title="Дэдпул и Росомаха",
                                  title_en="Deadpool & Wolverine", year=2024,
                                  set_name="Deadpool Collection")
        info.set_off = not metaconf.in_collection(s, kind, tmdb_id)
        return info

    monkeypatch.setattr(metadata, "fetch", fetch)
    c.post("/api/path", json={"path": str(src)})
    c.post("/api/library/find", json={"kind": "movie"})
    st.jobs.wait()
    t = _tab(c)
    assert t["collection"] == "Deadpool Collection" and t["in_set"]
    assert any("Deadpool Collection/Deadpool & Wolverine (2024)" in str(r.get("next")).replace("\\", "/")
               for r in t["rows"]), [(r["now"], r["next"]) for r in t["rows"]]
    c.post("/api/library/collection", json={"on": False})
    assert metaconf.load_settings().no_sets == ["movie:533535"]
    t = _tab(c)
    assert not t["in_set"]
    assert not any("Deadpool Collection" in str(r.get("next")) for r in t["rows"])
    c.post("/api/library/collection", json={"on": True})
    assert metaconf.load_settings().no_sets == [] and _tab(c)["in_set"]


def test_separate_choice_shows_nfo_collection_change(env, monkeypatch, tmp_path):
    # Фильм на своём месте, а в его movie.nfo коллекция есть: «отдельно» — в плане
    # «уберётся коллекция», и «Применить» есть что применять.
    st, c, raw, hits = env
    movies = tmp_path / "movies"
    root = movies / "Deadpool & Wolverine (2024)"
    root.mkdir(parents=True)
    (root / "Deadpool & Wolverine (2024).mkv").write_bytes(b"x")
    (root / "movie.nfo").write_text('<movie><uniqueid type="tmdb">533535</uniqueid>'
                                    '<set><name>Deadpool Collection</name></set></movie>',
                                    encoding="utf-8")
    c.post("/api/settings", json={"meta": {"movies_roots": [str(movies)]}})
    metaconf.set_in_collection(library.MOVIE, 533535, False)
    hits[:] = [metadata.SearchHit(library.MOVIE, 533535, "Deadpool & Wolverine", 2024)]

    def fetch(kind, tmdb_id, s, **kw):
        info = metadata.MediaInfo(kind=library.MOVIE, tmdb_id=533535, title="Дэдпул и Росомаха",
                                  title_en="Deadpool & Wolverine", year=2024,
                                  set_name="Deadpool Collection")
        info.set_off = not metaconf.in_collection(metaconf.load_settings(), kind, tmdb_id)
        return info

    monkeypatch.setattr(metadata, "fetch", fetch)
    c.post("/api/path", json={"path": str(root)})
    c.post("/api/library/find", json={"kind": "movie"})
    st.jobs.wait()
    rows = [r for r in _tab(c)["rows"] if r["kind"] != "nochange"]
    assert [(r["next"], r["status"]) for r in rows] == [
        (str(Path("Deadpool & Wolverine (2024)") / "movie.nfo"), "уберётся коллекция")]


def test_separate_movie_later_joins_existing_collection(env, monkeypatch, tmp_path):
    # Deadpool & Wolverine разложен отдельно (в .nfo коллекции нет), потом скачались
    # Deadpool и Deadpool 2 — в папку коллекции. Галка «В коллекцию» у разложенного
    # фильма: он переезжает к ним, а в его movie.nfo дописывается коллекция.
    st, c, raw, hits = env
    movies = tmp_path / "movies"
    root = movies / "Deadpool & Wolverine (2024)"
    root.mkdir(parents=True)
    (root / "Deadpool & Wolverine (2024).mkv").write_bytes(b"x")
    (root / "movie.nfo").write_text('<movie><uniqueid type="tmdb">533535</uniqueid></movie>',
                                    encoding="utf-8")
    other = movies / "Deadpool Collection" / "Deadpool (2016)"
    other.mkdir(parents=True)
    (other / "movie.nfo").write_text('<movie><uniqueid type="tmdb">293660</uniqueid>'
                                     '<set><name>Deadpool Collection</name></set></movie>',
                                     encoding="utf-8")
    c.post("/api/settings", json={"meta": {"movies_roots": [str(movies)]}})
    metaconf.set_in_collection(library.MOVIE, 533535, False)
    hits[:] = [metadata.SearchHit(library.MOVIE, 533535, "Deadpool & Wolverine", 2024)]

    def fetch(kind, tmdb_id, s, **kw):
        info = metadata.MediaInfo(kind=library.MOVIE, tmdb_id=533535, title="Дэдпул и Росомаха",
                                  title_en="Deadpool & Wolverine", year=2024,
                                  set_name="Deadpool Collection")
        info.set_off = not metaconf.in_collection(metaconf.load_settings(), kind, tmdb_id)
        return info

    monkeypatch.setattr(metadata, "fetch", fetch)
    c.post("/api/path", json={"path": str(root)})
    c.post("/api/library/find", json={"kind": "movie"})
    st.jobs.wait()
    assert [r for r in _tab(c)["rows"] if r["kind"] != "nochange"] == []     # отдельно: всё на месте
    c.post("/api/library/collection", json={"on": True})
    rows = {r["next"].replace("\\", "/"): r["status"] for r in _tab(c)["rows"] if r["kind"] != "nochange"}
    target = "Deadpool Collection/Deadpool & Wolverine (2024)"
    assert rows[f"{target}/Deadpool & Wolverine (2024).mkv"] == "перемещение"
    assert "допишется коллекция" in rows.values()
    c.post("/api/library/apply", json={"answers": {"apply": True}})
    assert st.jobs.wait() and st.jobs.last.status == "done", st.jobs.last.error
    moved = movies / target
    assert (moved / "Deadpool & Wolverine (2024).mkv").is_file() and not root.exists()
    import nfo
    assert nfo.read_set_name(moved / "movie.nfo") == "Deadpool Collection"
    assert nfo.read_tmdb_id(moved / "movie.nfo") == 533535
