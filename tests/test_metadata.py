"""Тесты разбора ответов API в модели и выбора картинок — без сети.

Ответы TMDb/Fanart.tv подставляются вместо `_get_json` у соответствующего клиента.
"""
import artwork
import fanart
import metaconf
import metadata
import omdb
import tmdb
import tvmaze
from metaconf import POLICY_MISSING, POLICY_OVERWRITE


def settings(**kw):
    s = metaconf.Settings(tmdb_key="K")
    for k, v in kw.items():
        setattr(s, k, v)
    return s


def cand(kind, lang="", vote=0.0, width=0, source="TMDb", season=None):
    return metadata.ArtCandidate(kind=kind, url=f"u-{lang}-{vote}-{width}-{source}",
                                 thumb_url="t", lang=lang, width=width, height=width,
                                 vote=vote, source=source, season=season)


# ----------------------------------------------------- ранжирование арта --

def test_rank_prefers_language_over_votes():
    # Язык важнее оценки: русский постер с оценкой 1 обходит английский с 9.
    ru = cand("poster", "ru", vote=1.0, width=500)
    en = cand("poster", "en", vote=9.0, width=2000)
    assert metadata.rank_art([en, ru], ["ru", "en", ""])[0] is ru
    assert metadata.rank_art([en, ru], ["en", "ru", ""])[0] is en


def test_rank_prefers_tmdb_over_fanart_within_language():
    t = cand("poster", "ru", vote=1.0, source="TMDb")
    f = cand("poster", "ru", vote=99.0, source="Fanart.tv")
    assert metadata.rank_art([f, t], ["ru"])[0] is t


def test_rank_falls_back_to_votes_then_resolution():
    a = cand("poster", "ru", vote=5.0, width=1000)
    b = cand("poster", "ru", vote=5.0, width=2000)
    c = cand("poster", "ru", vote=7.0, width=500)
    assert [x.width for x in metadata.rank_art([a, b, c], ["ru"])] == [500, 2000, 1000]


def test_best_art_filters_by_kind_and_season():
    pool = [cand("poster", "ru"), cand("clearlogo", "en"),
            cand("seasonposter", "ru", season=1), cand("seasonposter", "en", season=2)]
    assert metadata.best_art(pool, "clearlogo", ["ru", "en", ""]).lang == "en"
    assert metadata.best_art(pool, "seasonposter", ["ru", "en", ""], season=2).lang == "en"
    assert metadata.best_art(pool, "seasonposter", ["ru"], season=3) is None


def test_best_art_none_when_nothing_matches():
    assert metadata.best_art([], "poster", ["ru"]) is None


def test_unknown_language_sorts_last():
    known = cand("poster", "ru")
    other = cand("poster", "de")
    assert metadata.rank_art([other, known], ["ru", "en", ""])[0] is known


# --------------------------------------------- разбор картинок из TMDb --

def test_tmdb_images_become_candidates(monkeypatch):
    monkeypatch.setattr(tmdb, "_get_json", lambda url, **kw: {
        "posters": [{"file_path": "/p.jpg", "iso_639_1": "ru",
                     "vote_average": 5.3, "width": 1000, "height": 1500}],
        "backdrops": [{"file_path": "/b.jpg", "iso_639_1": None,
                       "vote_average": 5.0, "width": 3840, "height": 2160}],
        "logos": [{"file_path": "/l.png", "iso_639_1": "en",
                   "vote_average": 1.0, "width": 800, "height": 200}],
    })
    art = metadata._collect_tmdb_art("movie", 1, "K", [], settings())
    by_kind = {c.kind: c for c in art}
    assert by_kind["poster"].lang == "ru"
    assert by_kind["poster"].url.endswith("/original/p.jpg")
    assert by_kind["poster"].thumb_url.endswith("/w185/p.jpg")   # сетка выбора
    assert by_kind["fanart"].lang == ""          # null → «без текста»
    assert by_kind["clearlogo"].width == 800


def test_svg_logos_are_dropped(monkeypatch):
    # Kodi не умеет SVG, а TMDb их отдаёт вперемешку с PNG.
    monkeypatch.setattr(tmdb, "_get_json", lambda url, **kw: {
        "logos": [{"file_path": "/l.svg", "iso_639_1": "en", "width": 800},
                  {"file_path": "/l.png", "iso_639_1": "en", "width": 800}],
    })
    art = metadata._collect_tmdb_art("movie", 1, "K", [], settings())
    assert [c.url.rsplit("/", 1)[-1] for c in art] == ["l.png"]


def test_season_posters_requested_only_for_existing_seasons(monkeypatch):
    seen = []

    def fake(url, **kw):
        seen.append(url)
        return {"posters": [{"file_path": "/s.jpg", "iso_639_1": "ru", "width": 1000}]}

    monkeypatch.setattr(tmdb, "_get_json", fake)
    art = metadata._collect_tmdb_art("tv", 7, "K", [1, 2], settings())
    seasons = sorted(c.season for c in art if c.kind == "seasonposter")
    assert seasons == [1, 2]
    assert sum("/season/" in u for u in seen) == 2


# ------------------------------------------------- разбор Fanart.tv --

def test_fanart_candidates_and_preview_url(monkeypatch):
    monkeypatch.setattr(fanart, "_get_json", lambda url, **kw: {
        "hdtvlogo": [{"url": "https://assets.fanart.tv/fanart/tv/1/hdtvlogo/x.png",
                      "lang": "ru", "likes": "7"}],
        "seasonposter": [{"url": "https://assets.fanart.tv/fanart/tv/1/seasonposter/s.jpg",
                          "lang": "en", "likes": "2", "season": "1"}],
    })
    art = metadata._collect_fanart_art("tv", {"tvdb": "389597"}, [1],
                                       settings(fanart_key="F"))
    logo = [c for c in art if c.kind == "clearlogo"][0]
    assert logo.source == "Fanart.tv" and logo.vote == 7.0
    assert "/preview/" in logo.thumb_url
    season = [c for c in art if c.kind == "seasonposter"][0]
    assert season.season == 1


def test_fanart_skipped_without_key():
    assert metadata._collect_fanart_art("tv", {"tvdb": "1"}, [], settings()) == []


def test_fanart_tv_skipped_without_tvdb_id():
    # TV-эндпоинт Fanart.tv адресуется только TVDb-ID; без него запроса нет.
    assert metadata._collect_fanart_art("tv", {"tmdb": "1"}, [],
                                        settings(fanart_key="F")) == []


# ------------------------------------------------------------- OMDb --

def test_omdb_rating_parses_votes(monkeypatch):
    monkeypatch.setattr(omdb, "_get_json", lambda url, **kw: {
        "Response": "True", "imdbRating": "7.5", "imdbVotes": "573,539"})
    assert omdb.rating("tt1", "K") == (7.5, 573539)


def test_omdb_na_rating_is_none(monkeypatch):
    monkeypatch.setattr(omdb, "_get_json", lambda url, **kw: {
        "Response": "True", "imdbRating": "N/A", "imdbVotes": "N/A"})
    assert omdb.rating("tt1", "K") == (None, None)


def test_omdb_without_key_does_not_call(monkeypatch):
    monkeypatch.setattr(omdb, "_get_json", lambda url, **kw: 1 / 0)
    assert omdb.rating("tt1", "") == (None, None)


# ------------------------------------------------------------ поиск --

def test_search_maps_movie_and_tv_fields(monkeypatch):
    monkeypatch.setattr(tmdb, "_get_json", lambda url, **kw: {"results": [
        {"id": 68421, "name": "Altered Carbon", "first_air_date": "2018-02-02",
         "overview": "…", "poster_path": "/p.jpg"}]})
    hit = metadata.search("tv", "Altered Carbon", settings())[0]
    assert hit.tmdb_id == 68421 and hit.year == 2018
    assert hit.label() == "Altered Carbon (2018)"
    assert hit.poster_url.endswith("/w185/p.jpg")


# ------------------------------------------------- имена файлов арта --

def test_target_names_match_library():
    assert artwork.target_name("poster") == "poster.jpg"
    assert artwork.target_name("fanart") == "fanart.jpg"
    assert artwork.target_name("clearlogo") == "clearlogo.png"
    assert artwork.target_name("seasonposter", 2) == "season02-poster.jpg"
    assert artwork.target_name("seasonposter", 0) == "season-specials-poster.jpg"


def test_plan_art_skips_existing_by_default(tmp_path):
    (tmp_path / "poster.jpg").write_bytes(b"old")
    chosen = {("poster", None): cand("poster", "ru"),
              ("fanart", None): cand("fanart", "")}
    tasks = {t.kind: t for t in artwork.plan_art(tmp_path, chosen, POLICY_MISSING)}
    assert tasks["poster"].action == artwork.DO_SKIP
    assert tasks["fanart"].action == artwork.DO_DOWNLOAD


def test_plan_art_overwrite_policy(tmp_path):
    (tmp_path / "poster.jpg").write_bytes(b"old")
    chosen = {("poster", None): cand("poster", "ru")}
    tasks = artwork.plan_art(tmp_path, chosen, POLICY_OVERWRITE)
    assert tasks[0].action == artwork.DO_REPLACE


def test_download_skips_and_reports(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(artwork.net, "download_file",
                        lambda url, dest, **kw: calls.append(dest) or 10)
    chosen = {("poster", None): cand("poster", "ru"),
              ("fanart", None): cand("fanart", "")}
    (tmp_path / "poster.jpg").write_bytes(b"old")
    tasks = artwork.plan_art(tmp_path, chosen, POLICY_MISSING)
    # Порядок задач осмысленный: постер, фанарт, логотип, постеры сезонов.
    assert [t.kind for t in tasks] == ["poster", "fanart"]
    results = artwork.download(tasks)
    assert [r.skipped for r in results] == [True, False]
    assert calls == [tmp_path / "fanart.jpg"]


def test_download_reports_network_error(tmp_path, monkeypatch):
    def boom(url, dest, **kw):
        raise artwork.net.NetError("сеть упала")

    monkeypatch.setattr(artwork.net, "download_file", boom)
    tasks = artwork.plan_art(tmp_path, {("poster", None): cand("poster", "ru")})
    result = artwork.download(tasks)[0]
    assert not result.ok and "сеть упала" in result.error


def test_chosen_urls_split_title_and_season_art():
    chosen = {("poster", None): cand("poster", "ru"),
              ("seasonposter", 1): cand("seasonposter", "ru", season=1)}
    tasks = artwork.plan_art("/tmp/x", chosen)
    art, seasons = artwork.chosen_urls(tasks)
    assert set(art) == {"poster"} and set(seasons) == {1}


# --------------------------------- правила выбора по видам арта --

def test_fanart_prefers_resolution_over_language():
    # Регрессия с живых данных Altered Carbon: русский фон 1280×720 обходил
    # безтекстовый 4K. На фоне надписей нет, язык там ни о чём не говорит.
    ru_small = cand("fanart", "ru", vote=0.0, width=1280)
    plain_4k = cand("fanart", "", vote=4.8, width=3840)
    assert metadata.rank_art([ru_small, plain_4k], ["ru", "en", ""])[0] is plain_4k


def test_fanart_prefers_textless_over_titled():
    plain = cand("fanart", "", width=1920)
    titled = cand("fanart", "en", width=1920)
    assert metadata.rank_art([titled, plain], ["en", "ru", ""])[0] is plain


def test_tiny_logo_loses_to_big_one_despite_language():
    # Регрессия: единственный русский логотип 425×46 обходил английский 2241×1233.
    ru_tiny = cand("clearlogo", "ru", width=425)
    en_big = cand("clearlogo", "en", width=2241)
    assert metadata.rank_art([ru_tiny, en_big], ["ru", "en", ""])[0] is en_big


def test_language_still_wins_for_posters_of_sane_size():
    ru = cand("poster", "ru", vote=0.0, width=1000)
    en = cand("poster", "en", vote=9.0, width=2000)
    assert metadata.rank_art([ru, en], ["ru", "en", ""])[0] is ru


def test_unknown_width_is_not_treated_as_small():
    # Fanart.tv размеров не отдаёт, но картинки там крупные.
    unknown = cand("clearlogo", "ru", source="Fanart.tv")
    unknown.width = unknown.height = None
    tiny = cand("clearlogo", "ru", width=100)
    assert metadata.rank_art([tiny, unknown], ["ru"])[0] is unknown


def test_tv_runtime_falls_back_to_episode_median(monkeypatch):
    # У Altered Carbon episode_run_time пустой, а Kodi ждёт число.
    def fake(url, **kw):
        if "/season/" in url:
            return {"episodes": [
                {"episode_number": 1, "name": "A", "runtime": 70},
                {"episode_number": 2, "name": "B", "runtime": 55},
                {"episode_number": 3, "name": "C", "runtime": 57},
            ]}
        if "/tv/" in url:
            return {"id": 1, "name": "Show", "episode_run_time": [],
                    "external_ids": {}, "first_air_date": "2018-02-02"}
        return {}

    monkeypatch.setattr(tmdb, "_get_json", fake)
    info = metadata.fetch("tv", 1, settings(meta_language="en-US"), seasons=[1])
    assert info.runtime == 57


def test_movie_collection_name_and_art(monkeypatch):
    def fake(url, **kw):
        if "/collection/" in url:
            ru = "language=ru-RU" in url
            return {"id": 680435, "name": "Код Гиас" if ru else "Code Geass: Lelouch of the Rebellion Collection",
                    "overview": "Фильмы…" if ru else "Films…",
                    "poster_path": "/ru.jpg" if ru else "/en.jpg", "backdrop_path": "/bg.jpg"}
        if "/movie/" in url:
            return {"id": 553837, "title": "Code Geass: Lelouch of the Re;surrection",
                    "release_date": "2019-02-09",
                    "belongs_to_collection": {"id": 680435, "name": "Code Geass Collection"}}
        return {}

    monkeypatch.setattr(tmdb, "_get_json", fake)
    info = metadata.fetch("movie", 553837, settings())
    # Название — английское (так его увидит Kodi), картинки — на языке описаний.
    assert info.set_name == "Code Geass: Lelouch of the Rebellion Collection"
    assert info.set_overview == "Фильмы…"
    assert info.set_poster == "https://image.tmdb.org/t/p/original/ru.jpg"
    assert info.set_fanart == "https://image.tmdb.org/t/p/original/bg.jpg"
    assert info.in_set and not info.set_off
    assert info.set_id == 680435 and info.set_names["local"] == "Код Гиас"
    # Выбрано «отдельно» — коллекция известна, но фильм не в ней.
    info = metadata.fetch("movie", 553837, settings(no_sets=["movie:553837"]))
    assert info.set_name and info.set_off and not info.in_set


def test_season_poster_from_tvmaze_only_when_missing(monkeypatch):
    # «Монолог фармацевта»: в TMDb один сезон без постеров, на Fanart.tv — 1-й и 2-й,
    # свежего 3-го нет ни там, ни там. TVmaze — только для него.
    def fake(url, **kw):
        if "/season/" in url and "/images" in url:
            return {"posters": []}
        if "/season/" in url:
            return {"episodes": [{"episode_number": 1, "name": "A", "runtime": 24}]}
        if "/tv/" in url:
            return {"id": 1, "name": "Show", "external_ids": {"tvdb_id": 431162},
                    "first_air_date": "2023-10-21"}
        return {}

    monkeypatch.setattr(tmdb, "_get_json", fake)
    monkeypatch.setattr(fanart, "_get_json", lambda url, **kw: {"seasonposter": [
        {"url": "https://assets.fanart.tv/fanart/s1.jpg", "season": "1", "lang": "en"},
        {"url": "https://assets.fanart.tv/fanart/s2.jpg", "season": "2", "lang": "fr"}]})
    asked = []

    def show(tvdb_id=None, imdb_id=None):
        asked.append(tvdb_id)
        return {"_embedded": {"seasons": [
            {"number": n, "image": {"medium": f"m{n}.jpg", "original": f"o{n}.jpg"}}
            for n in (1, 2, 3)]}}

    monkeypatch.setattr(tvmaze, "show", show)
    info = metadata.fetch("tv", 1, settings(meta_language="en-US", fanart_key="f"), seasons=[1],
                          art_seasons=[1, 2, 3])
    by_season = {n: [c.source for c in metadata.art_of(info.art, metadata.ART_SEASON, n)]
                 for n in (1, 2, 3)}
    assert by_season == {1: ["Fanart.tv"], 2: ["Fanart.tv"], 3: ["TVmaze"]}
    assert asked == ["431162"]
    assert metadata.best_art(info.art, metadata.ART_SEASON, ["ru", "en", ""], season=3).url == "o3.jpg"


# ------------------------------- альтернативная нумерация (episode groups) --

def _group(name, episodes):
    return {"name": name, "episodes": episodes}


def _ep(season, number):
    return {"season_number": season, "episode_number": number,
            "name": f"S{season}E{number}"}


SOLO_GROUP = {"groups": [
    _group("Season 1", [_ep(1, n) for n in range(1, 13)]),      # 12 серий
    _group("Season 2", [_ep(1, n) for n in range(13, 26)]),     # 13 серий
]}


def test_renumbering_map_matches_disk_layout():
    # Реальный случай Solo Leveling: на диске два сезона 12 и 13,
    # в TMDb один из 25. S02E01 должен указать на S01E13.
    mapping = metadata.renumbering_map(SOLO_GROUP, {1: 12, 2: 13})
    assert mapping[(2, 1)] == (1, 13)
    assert mapping[(2, 13)] == (1, 25)
    assert mapping[(1, 1)] == (1, 1)


def test_renumbering_skips_season_with_wrong_size():
    # Если число серий не сошлось, сезон не сопоставляем: неверная привязка
    # записала бы в .nfo описания чужих серий.
    mapping = metadata.renumbering_map(SOLO_GROUP, {1: 12, 2: 99})
    assert (2, 1) not in mapping
    assert (1, 1) in mapping


def test_group_season_number_from_name_then_order():
    assert metadata._group_season_number({"name": "Season 2"}, 0) == 2
    assert metadata._group_season_number({"name": "Part Two", "order": 1}, 5) == 2
    assert metadata._group_season_number({"name": "Прочее"}, 3) == 4


def test_find_renumbering_picks_best_matching_group(monkeypatch):
    # Две группы: «Air Date» делит 13+13, «Seasons» — 12+13. Диск говорит 12+13.
    air_date = {"groups": [
        _group("Season 1", [_ep(1, n) for n in range(1, 14)]),
        _group("Season 2", [_ep(1, n) for n in range(13, 26)]),
    ]}
    monkeypatch.setattr(tmdb, "episode_groups", lambda tid, key: [
        {"id": "air", "name": "Air Date"}, {"id": "seasons", "name": "Seasons"}])
    monkeypatch.setattr(tmdb, "episode_group",
                        lambda gid, key, language="en-US":
                        air_date if gid == "air" else SOLO_GROUP)
    mapping = metadata.find_renumbering(127532, "K", {1: 12, 2: 13})
    assert mapping[(2, 1)] == (1, 13)
    assert mapping[(1, 12)] == (1, 12)      # взята группа «Seasons», не «Air Date»


def test_find_renumbering_empty_when_nothing_matches(monkeypatch):
    monkeypatch.setattr(tmdb, "episode_groups", lambda tid, key: [{"id": "g"}])
    monkeypatch.setattr(tmdb, "episode_group",
                        lambda gid, key, language="en-US": SOLO_GROUP)
    assert metadata.find_renumbering(1, "K", {1: 7, 2: 7}) == {}


def test_find_renumbering_survives_network_error(monkeypatch):
    def boom(*a, **kw):
        raise metadata.net.NetError("нет сети")

    monkeypatch.setattr(tmdb, "episode_groups", boom)
    assert metadata.find_renumbering(1, "K", {1: 12}) == {}


def test_fetch_uses_group_and_keeps_disk_numbering(monkeypatch):
    # Сквозной сценарий: сезона 2 в TMDb нет, он берётся из группы, но в модели
    # остаётся под дисковыми номерами — иначе Kodi не свяжет .nfo с файлом.
    def fake(url, **kw):
        if "/season/2" in url:
            return {"episodes": []}
        if "/season/1" in url:
            return {"episodes": [{"episode_number": n, "name": f"Episode {n}",
                                  "overview": f"описание {n}", "id": 1000 + n}
                                 for n in range(1, 26)]}
        if "/tv/" in url:
            return {"id": 127532, "name": "Solo Leveling", "external_ids": {},
                    "first_air_date": "2024-01-07", "episode_run_time": []}
        return {}

    monkeypatch.setattr(tmdb, "_get_json", fake)
    monkeypatch.setattr(tmdb, "episode_groups", lambda tid, key: [{"id": "g"}])
    monkeypatch.setattr(tmdb, "episode_group",
                        lambda gid, key, language="en-US": SOLO_GROUP)

    info = metadata.fetch("tv", 127532, settings(meta_language="en-US"),
                          seasons=[1, 2], season_sizes={1: 12, 2: 13})
    ep = info.episodes[(2, 1)]
    assert (ep.season, ep.episode) == (2, 1)        # нумерация диска
    assert ep.tmdb_id == 1013                        # данные 13-й серии TMDb
    assert ep.plot == "описание 13"


def test_fetch_without_sizes_does_not_query_groups(monkeypatch):
    # Без размеров сезонов подбирать разбивку не по чему — лишних запросов нет.
    def boom(*a, **kw):
        raise AssertionError("episode_groups не должен вызываться")

    monkeypatch.setattr(tmdb, "episode_groups", boom)
    monkeypatch.setattr(tmdb, "_get_json", lambda url, **kw: (
        {"episodes": []} if "/season/" in url
        else {"id": 1, "name": "X", "external_ids": {}, "episode_run_time": []}))
    metadata.fetch("tv", 1, settings(meta_language="en-US"), seasons=[2])


# ------------------------------------------- язык имён папок и файлов --

def title_info(**kw):
    base = dict(kind="movie", tmdb_id=10986, title="Укрощение строптивого",
                title_en="The Taming of the Scoundrel",
                original_title="Il bisbetico domato", original_language="it")
    base.update(kw)
    return metadata.MediaInfo(**base)


def test_auto_takes_original_when_it_is_in_the_reading_language():
    # «Что было дальше?» — оригинал русский, значит имя папки русское.
    assert metadata.resolve_name_language(
        metaconf.NAME_AUTO, "ru", "ru-RU") == metaconf.NAME_ORIGINAL


def test_auto_falls_back_to_english_for_foreign_originals():
    # Японский оригинал нечитаем — «Solo Leveling», а не «俺だけレベルアップな件».
    for code in ("ja", "it", "fr", "en", ""):
        assert metadata.resolve_name_language(
            metaconf.NAME_AUTO, code, "ru-RU") == metaconf.NAME_EN


def test_explicit_modes_are_passed_through():
    for mode in (metaconf.NAME_EN, metaconf.NAME_LOCAL, metaconf.NAME_ORIGINAL):
        assert metadata.resolve_name_language(mode, "ru", "ru-RU") == mode


def test_folder_title_per_mode():
    info = title_info()
    info.name_language = metaconf.NAME_EN
    assert info.folder_title == "The Taming of the Scoundrel"
    info.name_language = metaconf.NAME_LOCAL
    assert info.folder_title == "Укрощение строптивого"
    info.name_language = metaconf.NAME_ORIGINAL
    assert info.folder_title == "Il bisbetico domato"


def test_folder_title_falls_back_when_translation_is_missing():
    # У TMDb перевода может не оказаться — без имени папки остаться нельзя.
    info = title_info(title="", title_en="")
    info.name_language = metaconf.NAME_LOCAL
    assert info.folder_title == "Il bisbetico domato"


def test_episode_name_follows_the_title_language():
    # Иначе выходит «Что было дальше - S06E01 - Episode 1».
    info = title_info(kind="tv")
    ep = metadata.EpisodeInfo(season=6, episode=1, title="Гость — Бурунов", title_en="Guest: Burunov")
    info.name_language = metaconf.NAME_EN
    assert info.episode_name(ep) == "Guest: Burunov"
    for mode in (metaconf.NAME_LOCAL, metaconf.NAME_ORIGINAL):
        info.name_language = mode
        assert info.episode_name(ep) == "Гость — Бурунов"


def test_episode_name_skips_tmdb_placeholders():
    # TMDb подписывает серию без названия (или без перевода) «Эпизод 1» / «Episode 1».
    info = title_info(kind="tv")
    info.name_language = metaconf.NAME_LOCAL
    no_ru = metadata.EpisodeInfo(season=1, episode=1, title="Эпизод 1", title_en="Behind the Door")
    assert info.episode_name(no_ru) == "Behind the Door"       # нет перевода — английское
    none = metadata.EpisodeInfo(season=1, episode=2, title="Эпизод 2", title_en="Episode 2")
    assert info.episode_name(none) == ""                       # нет вовсе — без названия
    info.name_language = metaconf.NAME_EN
    assert info.episode_name(none) == ""
    for t in ("Серия 3", "Episode #1.2", "第1集", "Épisode 4"):
        assert metadata.real_title(t) == "", t
    assert metadata.real_title("Episode One") == "Episode One"


def test_fetch_resolves_name_language_and_honours_override(monkeypatch):
    def fake(url, **kw):
        return {"id": 10986, "title": "Укрощение строптивого",
                "original_title": "Il bisbetico domato", "original_language": "it",
                "release_date": "1980-12-19", "external_ids": {}}

    monkeypatch.setattr(tmdb, "_get_json", fake)
    s = settings()
    info = metadata.fetch("movie", 10986, s)
    assert info.original_language == "it"
    assert info.name_language == metaconf.NAME_EN         # «авто»: оригинал не русский

    s.name_overrides[metaconf.title_key("movie", 10986)] = metaconf.NAME_LOCAL
    assert metadata.fetch("movie", 10986, s).name_language == metaconf.NAME_LOCAL


def test_art_request_adds_the_original_language():
    # Без этого постера на языке оригинала просто не придёт: TMDb отдаёт
    # только те языки, которые спросили.
    assert metadata.art_languages_param("fr") == "ru,en,null,fr"
    for known in ("ru", "en", ""):
        assert metadata.art_languages_param(known) == "ru,en,null"


def test_plan_art_force_replaces_existing_whatever_the_policy(tmp_path):
    # Картинку выбрали вручную — она заменяет лежащую и при «докачивать недостающее».
    (tmp_path / "poster.jpg").write_bytes(b"old")
    (tmp_path / "fanart.jpg").write_bytes(b"old")
    chosen = {("poster", None): cand("poster", "ru"),
              ("fanart", None): cand("fanart", "")}
    tasks = {t.kind: t for t in artwork.plan_art(tmp_path, chosen, POLICY_MISSING,
                                                 force={("poster", None)})}
    assert tasks["poster"].action == artwork.DO_REPLACE
    assert tasks["fanart"].action == artwork.DO_SKIP


def test_manual_replace_keeps_previous_picture_in_extras(tmp_path, monkeypatch):
    # Выбрали другой постер руками: прежний не пропадает, а переезжает в Extras.
    new = {"body": b"new"}
    monkeypatch.setattr(artwork.net, "download_file",
                        lambda url, dest, **kw: dest.write_bytes(new["body"]) or 3)
    (tmp_path / "poster.jpg").write_bytes(b"old")
    chosen = {("poster", None): cand("poster", "ru")}
    plan = lambda: artwork.plan_art(tmp_path, chosen, POLICY_MISSING,
                                    force={("poster", None)}, backup_dir=tmp_path / "Extras")
    task = plan()[0]
    # Имя то же: вернуть — просто положить файл обратно.
    assert task.backup == tmp_path / "Extras" / "poster.jpg"
    result = artwork.download([task])[0]
    assert result.ok and result.kept == task.backup
    assert (tmp_path / "poster.jpg").read_bytes() == b"new"
    assert task.backup.read_bytes() == b"old"
    assert not list((tmp_path / "Extras").glob("*.tmp"))
    # Заменили ещё раз — в Extras одна прежняя копия: последняя.
    new["body"] = b"newer"
    artwork.download(plan())
    assert task.backup.read_bytes() == b"new"
    assert sorted(p.name for p in (tmp_path / "Extras").iterdir()) == ["poster.jpg"]
    # Выбрали ту же самую картинку — копия не нужна, прежняя «прежняя» цела.
    result = artwork.download(plan())[0]
    assert result.ok and result.kept is None
    assert task.backup.read_bytes() == b"new"


def test_manual_replace_failure_leaves_everything_as_it_was(tmp_path, monkeypatch):
    def boom(url, dest, **kw):
        raise artwork.net.NetError("сеть упала")

    monkeypatch.setattr(artwork.net, "download_file", boom)
    (tmp_path / "poster.jpg").write_bytes(b"old")
    tasks = artwork.plan_art(tmp_path, {("poster", None): cand("poster", "ru")}, POLICY_MISSING,
                             force={("poster", None)}, backup_dir=tmp_path / "Extras")
    result = artwork.download(tasks)[0]
    assert not result.ok and "сеть упала" in result.error
    assert (tmp_path / "poster.jpg").read_bytes() == b"old"
    assert not (tmp_path / "Extras").exists()        # пустую папку за собой не оставляем


def test_overwrite_policy_keeps_no_copies(tmp_path):
    # «Перезаписывать всё» — именно перезаписать: копий в Extras не оставляет.
    (tmp_path / "poster.jpg").write_bytes(b"old")
    tasks = artwork.plan_art(tmp_path, {("poster", None): cand("poster", "ru")}, POLICY_OVERWRITE,
                             backup_dir=tmp_path / "Extras")
    assert tasks[0].action == artwork.DO_REPLACE and tasks[0].backup is None
