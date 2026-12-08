from pathlib import Path

import pytest

import library
import metadata
import numbering
import packs
import tvmaze

# Настоящий запрос: conftest в каждом тесте подменяет его заглушкой без сети.
_SPECIALS = tvmaze.specials


@pytest.mark.parametrize("name, season", [
    ("[VCB-Studio] Show [S02 SPs 2020-2021]", 2),
    ("[VCB-Studio] Show [S01 Director's Cut SPs 2016]", 1),
    ("[VCB-Studio] Show Memory Snow [OVA-1 SPs 2018]", 0),
    ("[VCB-Studio] Show [BDRip 1080p x265 FLAC]", None),
    ("Show.S02.1080p.WEB-DL", 2),
    ("Show 2nd Season", 2),
    ("Сезон 3", 3),
    ("[ТВ-2] Show", 2),
    ("Show S01-S03", None),
    ("Show S01 - S03", None),
    ("Show Season 1-3", None),
    ("Show s01-03", None),
    ("Show.S02E01", None),
    ("Extras", None),
])
def test_season_of_tag(name, season):
    assert library.season_of_tag(name) == season


def test_merge_by_runtime_like_director_cut():
    # Первая ТВ-серия — 50 минут, остальные по 25: 25 серий в 13 файлов.
    groups = packs.merge([50] + [25] * 24, 13)
    assert groups[0] == [1] and groups[1] == [2, 3] and groups[-1] == [24, 25]
    assert [e for g in groups for e in g] == list(range(1, 26))


def test_merge_refuses_to_guess():
    assert packs.merge([25] * 24 + [0], 13) is None      # длина серии неизвестна
    assert packs.merge([25] * 10 + [200], 5) is None     # куски ровными не выходят
    assert packs.merge([25] * 4, 4) is None              # файлов не меньше серий


def _scan(tmp_path, files: dict[str, int]):
    root = tmp_path / "pack"
    return library.scan_folder(root, {root / rel: size for rel, size in files.items()})


def test_layout_shifts_own_numbering_after_short_first_season(tmp_path):
    files = {f"[S01]/Show {n:02d}.mkv": 100 for n in range(1, 14)}
    files.update({f"[S02]/Show {n:02d}.mkv": 100 for n in range(14, 39)})
    nb = numbering.Numbering([numbering.Span(1, 1, 1, 25), numbering.Span(2, 1, 26, 25)])
    got = packs.layout(_scan(tmp_path, files), nb)
    by_name = {p.name: v for p, v in got.items()}
    assert by_name["Show 14.mkv"] == (2, [1]) and by_name["Show 38.mkv"] == (2, [25])
    assert "Show 01.mkv" not in by_name          # первый сезон и так верный; не режиссёрская


def test_layout_keeps_tracker_absolute_numbering(tmp_path):
    # VCB без режиссёрской: во втором сезоне «26»…«50» — сдвиг на серии первого.
    files = {f"[S02]/Show {n:02d}.mkv": 100 for n in range(26, 51)}
    nb = numbering.Numbering([numbering.Span(1, 1, 1, 25), numbering.Span(2, 1, 26, 25)])
    got = packs.layout(_scan(tmp_path, files), nb)
    assert sorted(got.values())[0] == (2, [1]) and sorted(got.values())[-1] == (2, [25])


def test_layout_leaves_partial_season_alone(tmp_path):
    # Идущий сезон: «05»…«08» в папке сезона — это и есть номера серий.
    files = {f"[S02]/Show {n:02d}.mkv": 100 for n in range(5, 9)}
    nb = numbering.Numbering([numbering.Span(1, 1, 1, 12), numbering.Span(2, 1, 13, 12)])
    assert packs.layout(_scan(tmp_path, files), nb) == {}


# Спецвыпуски «Re:Zero» в TVmaze (`tvmaze.specials`), сокращённо: режиссёрская версия
# первого сезона из 13 серий (1, 2–3, …, 24–25) и два фильма.
_MAZE = [
    {"season": 1, "type": "significant_special", "airdate": "2018-10-06", "runtime": 60,
     "name": "Re:Zero - Starting Life in Another World - Memory Snow"},
    {"season": 1, "type": "significant_special", "airdate": "2019-11-08", "runtime": 76,
     "name": "Re:Zero - Starting Life in Another World - The Frozen Bond"},
    {"season": 1, "type": "insignificant_special", "airdate": "2020-01-01", "runtime": 50,
     "name": "Director's Cut - 1 - The End of the Beginning and the Beginning of the End"},
] + [{"season": 1, "type": "insignificant_special", "airdate": "2020-01-08", "runtime": 50,
      "name": f"Director's Cut - {n} - Part {2 * n - 2} / Part {2 * n - 1}"} for n in range(2, 14)]


def test_cut_parts_from_tvmaze():
    assert packs.cut_parts(_MAZE, 1) == [1] + [2] * 12
    assert packs.cut_parts(_MAZE, 2) == []                     # у второго сезона её нет
    assert packs.cut_parts(_MAZE[:3] + _MAZE[4:], 1) == []     # пропущена серия — не гадать


def test_layout_director_cut_from_tvmaze(tmp_path):
    # Длительностей TMDb нет (или ровно не делятся) — состав серий из TVmaze.
    files = {f"[S01 Director's Cut]/Show {n:02d}.mkv": 100 for n in range(1, 14)}
    nb = numbering.Numbering([numbering.Span(1, 1, 1, 25)])
    got = {p.name: v for p, v in packs.layout(_scan(tmp_path, files), nb, maze=lambda: _MAZE).items()}
    assert got["Show 01.mkv"] == (1, [1]) and got["Show 02.mkv"] == (1, [2, 3])
    assert got["Show 13.mkv"] == (1, [24, 25])
    # TVmaze не знает — по длительностям; нет и их — не склеивается.
    assert packs.layout(_scan(tmp_path, files), nb, maze=lambda: []) == {}


def test_specials_fall_back_to_tvmaze(tmp_path):
    scan = _scan(tmp_path, {
        "[S01]/Show 01.mkv": 1000, "[S01]/Show 02.mkv": 1000,
        "Show Memory Snow [OVA-1 2018]/Show Memory Snow.mkv": 900,
        "Show Other OVA [OVA-2 2019]/Show Other OVA.mkv": 900})
    info = metadata.MediaInfo(kind=library.TV, tmdb_id=1, title="Show",
                              title_en="Re:ZERO -Starting Life in Another World-")
    packs.specials(scan, info, movie=lambda title, year: None, maze=lambda: _MAZE)
    ep = info.episodes[(0, 1)]
    assert (ep.title, ep.aired, ep.runtime) == ("Memory Snow", "2018-10-06", 60)
    assert info.episodes[(0, 2)].aired == ""                   # в TVmaze нет — как было


def test_part_strips_show_name_written_differently():
    shows = ["re:zero -starting life in another world-"]
    assert packs._part("Re:Zero - Starting Life in Another World - The Frozen Bond", shows) == \
        "The Frozen Bond"
    assert packs._part("Memory Snow", shows) == "Memory Snow"


def test_tvmaze_specials_only_not_regular(monkeypatch):
    import net
    asked = []

    def get_json(url, timeout=None):
        asked.append(url)
        if "lookup" in url:
            return {"id": 14459}
        return [{"type": "regular", "name": "Ep"}, _MAZE[0]]

    monkeypatch.setattr(net, "get_json", get_json)
    assert _SPECIALS(tvdb_id=305089) == [_MAZE[0]]
    assert asked[-1].endswith("/shows/14459/episodes?specials=1")


def test_minis_by_size(tmp_path):
    scan = _scan(tmp_path, {
        "[S01]/Show 01.mkv": 1000, "[S01]/Show 02.mkv": 1100,
        "[S01]/SPs/Show Menu1.mkv": 90, "[OVA]/Show OVA.mkv": 900,
        "[S01]/SPs/Show NCOP1.mkv": 90})
    assert {p.name for p in packs.minis(scan)} == {"Show Menu1.mkv"}
    # Заставка без титров — не видео раздачи, а мусор: уедет в Extras.
    assert "Show NCOP1.mkv" in {p.name for p in scan.junk_files}


def test_specials_match_title_or_go_after_tmdb(tmp_path):
    scan = _scan(tmp_path, {
        "[S01]/Show 01.mkv": 1000, "[S01]/Show 02.mkv": 1000,
        "Show Frozen Bond [OVA-2 2019]/Show Frozen Bond.mkv": 900,
        "Show Memory Snow [OVA-1 2018]/Show Memory Snow.mkv": 900,
        "Show Memory Snow [OVA-1 2018]/SPs/Show Memory Snow Manner Movie.mkv": 40})
    info = metadata.MediaInfo(kind=library.TV, tmdb_id=1, title="Show")
    info.episodes[(0, 1)] = metadata.EpisodeInfo(0, 1, title_en="Memory Snow: Manner Movie")
    info.episodes[(0, 2)] = metadata.EpisodeInfo(0, 2, title_en="Recap")
    found = packs.specials(scan, info, taken={3})
    got = {p.name: v for p, v in found.items()}
    assert got["Show Memory Snow Manner Movie.mkv"] == (0, [1])
    # Не совпало — после спецвыпусков TMDb и уже лежащих в медиатеке, по году.
    assert got["Show Memory Snow.mkv"] == (0, [4])
    assert got["Show Frozen Bond.mkv"] == (0, [5])
    assert info.episodes[(0, 4)].title_en == "Memory Snow"


def test_specials_take_tmdb_movie(tmp_path):
    scan = _scan(tmp_path, {
        "[S01]/Show 01.mkv": 1000, "[S01]/Show 02.mkv": 1000,
        "Show Memory Snow [OVA-1 2018]/Show Memory Snow.mkv": 900,
        "Show Hyouketsu no Kizuna [OVA-2 2019]/Show Hyouketsu no Kizuna.mkv": 900})
    info = metadata.MediaInfo(kind=library.TV, tmdb_id=1, title="Show")
    films = {"Hyouketsu no Kizuna": metadata.EpisodeInfo(
        0, 0, title="Замороженные узы", title_en="The Frozen Bond", aired="2019-11-08")}
    found = packs.specials(scan, info, movie=lambda title, year: films.get(title))
    got = {p.name: v for p, v in found.items()}
    assert got["Show Hyouketsu no Kizuna.mkv"] == (0, [2])
    ep = info.episodes[(0, 2)]
    assert (ep.season, ep.episode, ep.title, ep.aired) == (0, 2, "Замороженные узы", "2019-11-08")
    assert info.episodes[(0, 1)].title_en == "Memory Snow"     # фильма нет — из имени файла


def test_tmdb_movies_only_of_this_title(monkeypatch):
    import tmdb
    info = metadata.MediaInfo(kind=library.TV, tmdb_id=65942, title="Re:ZERO – Жизнь с нуля",
                              title_en="Re:ZERO -Starting Life in Another World-",
                              original_title="Re:ゼロから始める異世界生活")
    found = {
        ("Memory Snow", 2018): [
            {"id": 1, "title": "Happy Family: Snowball The Memory Gobbler", "original_title": "x"},
            {"id": 532321, "title": "Re:ZERO -Starting Life in Another World- Memory Snow",
             "original_title": "Re:ゼロから始める異世界生活 Memory Snow",
             "release_date": "2018-10-06", "vote_average": 7.35, "vote_count": 330,
             "backdrop_path": "/b.jpg", "overview": "en"}],
        ("Hyouketsu no Kizuna", 2019): [],
        ("Hyouketsu no Kizuna", None): [
            {"id": 566451, "title": "Re:ZERO -Starting Life in Another World- The Frozen Bond",
             "original_title": "Re:ゼロから始める異世界生活 氷結の絆", "release_date": "2019-11-08"}],
    }
    monkeypatch.setattr(tmdb, "search", lambda kind, q, key, year=None: found.get((q, year), []))
    monkeypatch.setattr(tmdb, "movie", lambda i, key, language="en-US": {
        532321: {"title": "Re: Жизнь в другом мире с нуля: Снежные воспоминания",
                 "overview": "Холода.", "runtime": 64},
        566451: {"title": "Re:ZERO -Starting Life in Another World- The Frozen Bond"}}[i])
    movie = packs.tmdb_movies(info, "k", "ru-RU")
    ep = movie("Memory Snow", 2018)
    assert (ep.title, ep.title_en, ep.aired, ep.runtime, ep.plot) == (
        "Снежные воспоминания", "Memory Snow", "2018-10-06", 64, "Холода.")
    assert ep.rating.value == 7.35 and ep.thumb.endswith("/b.jpg")
    # Перевода нет — английское; год не совпал — без года.
    assert movie("Hyouketsu no Kizuna", 2019).title == "The Frozen Bond"
    assert movie("Unknown", 2020) is None


def test_join_episodes_one_card():
    a = metadata.EpisodeInfo(1, 6, title="Звук цепей", title_en="The Sound of Chains",
                             plot="Первая.", aired="2016-05-09", runtime=25, tmdb_id=11,
                             rating=metadata.Rating(9.1, 80))
    b = metadata.EpisodeInfo(1, 7, title="Эпизод 7", title_en="Natsuki Subaru's Restart",
                             plot="Вторая.", aired="2016-05-16", runtime=24, tmdb_id=12,
                             rating=metadata.Rating(9.2, 77))
    ep = metadata.join_episodes([a, b])
    assert (ep.season, ep.episode, ep.aired, ep.tmdb_id) == (1, 6, "2016-05-09", 11)
    assert ep.title == "Звук цепей / Natsuki Subaru's Restart"       # заглушка TMDb — английское
    assert ep.title_en == "The Sound of Chains / Natsuki Subaru's Restart"
    assert ep.plot == "Первая.\n\nВторая." and ep.runtime == 49
    assert ep.rating.value == 9.15 and ep.rating.votes == 157


def test_episode_sidecars_of_multi_episode_file(tmp_path):
    video = tmp_path / "Show - S01E02-E03 - Title.mkv"
    names = ["Show - S01E02-E03 - Title.nfo", "Show - S01E02-E03 - Title-S01E02.nfo",
             "Show - S01E02-E03 - Title-S01E03-thumb.jpg", "Show - S01E02-E03 - Title-extra.mkv"]
    for n in [video.name] + names:
        (tmp_path / n).write_bytes(b"x")
    got = {p.name for p in library.find_sidecars(video)}
    assert got == set(names[:3])


def test_old_multi_episode_file_becomes_one_card(tmp_path):
    """Файл, разложенный прежним видом «S01E02-E03» (две карточки Kodi на одно видео):
    повторная раскладка — «S01E02+E03», один блок в .nfo, отметки просмотра и имя из
    раздачи сохраняются, .nfo по сериям убраны — даже при «только недостающие»."""
    import arrange
    import metaconf
    import nfo
    season = tmp_path / "Show (2016)" / "Season 01"
    season.mkdir(parents=True)
    old = "Show - S01E02-E03 - Ep 2"
    (season / f"{old}.mkv").write_bytes(b"x")
    (season / f"{old}.nfo").write_text(
        "<episodedetails><title>Э2</title><playcount>1</playcount>"
        "<original_filename>[VCB] Show 02.mkv</original_filename></episodedetails>\n"
        "<episodedetails><title>Э3</title></episodedetails>\n", encoding="utf-8")
    for n in (2, 3):
        (season / f"{old}-S01E0{n}.nfo").write_text("<episodedetails/>", encoding="utf-8")
    info = metadata.MediaInfo(kind=library.TV, tmdb_id=1, title="Show", title_en="Show",
                              year=2016)
    for n in (2, 3):
        info.episodes[(1, n)] = metadata.EpisodeInfo(1, n, title=f"Э{n}", title_en=f"Ep {n}")
    settings = metaconf.Settings(tmdb_key="k")
    plan = library.build_tv_plan(tmp_path / "Show (2016)", info, settings)
    library.apply_plan(plan)
    assert sorted(p.name for p in season.iterdir()) == [
        "Show - S01E02+E03 - Ep 2-S01E02.nfo", "Show - S01E02+E03 - Ep 2-S01E03.nfo",
        "Show - S01E02+E03 - Ep 2.mkv", "Show - S01E02+E03 - Ep 2.nfo"]
    arrange.write_episode_nfo(plan, info, metaconf.POLICY_MISSING)
    assert sorted(p.name for p in season.iterdir()) == [
        "Show - S01E02+E03 - Ep 2.mkv", "Show - S01E02+E03 - Ep 2.nfo"]
    path = season / "Show - S01E02+E03 - Ep 2.nfo"
    text = path.read_text(encoding="utf-8")
    assert nfo.episode_blocks(path) == 1 and "<title>Э2 / Э3</title>" in text
    assert "<playcount>1</playcount>" in text and "[VCB] Show 02.mkv" in text


# Спецвыпуски «High School DxD» в TMDb: (номер, дата, минут).
_DXD_SPECIALS = [(1, "2011-12-19", 24), (2, "2012-03-21", 4), (3, "2012-04-25", 4),
                 (4, "2012-05-23", 4), (5, "2012-06-27", 3), (6, "2012-07-25", 4),
                 (7, "2012-08-29", 4), (8, "2012-09-06", 24), (9, "2013-05-31", 24),
                 (10, "2013-06-25", 10), (11, "2015-03-10", 24), (12, "2015-07-24", 4),
                 (13, "2015-08-26", 4), (14, "2015-10-28", 4), (15, "2015-11-25", 4),
                 (16, "2015-12-09", 24), (17, "2015-12-25", 4), (18, "2016-01-27", 4)]
_DXD_SEASONS = {0: "2011-12-19", 1: "2012-01-06", 2: "2013-07-07", 3: "2015-04-04",
                4: "2018-04-10"}


def _dxd_info():
    info = metadata.MediaInfo(kind=library.TV, tmdb_id=45950, title="High School DxD")
    for n, aired, runtime in _DXD_SPECIALS:
        info.episodes[(0, n)] = metadata.EpisodeInfo(0, n, title_en=f"Special {n}",
                                                     aired=aired, runtime=runtime)
    return info


def test_release_specials_by_runtime_in_season_window(tmp_path):
    files = {f"[Snow-Raws] High School DxD - {n:02d} [BDRip].mkv": 900 for n in range(1, 13)}
    sp = {f"[Snow-Raws] High School DxD SP - {n:02d} [BDRip].mkv": 100 for n in range(1, 7)}
    scan = _scan(tmp_path, {**files, **sp})
    seconds = [211, 223, 221, 193, 263, 231]
    durations = {v: seconds[library.release_special(v)[1] - 1] for v in scan.videos
                 if library.release_special(v)}
    window = packs.special_window(_DXD_SEASONS, scan.seasons())
    assert window == ("2011-11-07", "2013-07-07")
    found, notes = packs.release_specials(scan, _dxd_info(), durations, window)
    got = {library.release_special(p)[1]: v for p, v in found.items()}
    # SP 01-06 - это S00E02-07: S00E01 - получасовой спецвыпуск перед сериалом.
    assert got == {n: (0, [n + 1]) for n in range(1, 7)} and notes == {}


def test_release_specials_refuse_to_guess(tmp_path):
    # Четыре OVA по 24 минуты, серий рядом нет: у TMDb таких пять (S00E01, 08, 09, 11, 16).
    scan = _scan(tmp_path, {f"High School DxD OVA - {n:02d} (BDRip).mkv": 1500
                            for n in range(1, 5)})
    durations = {v: 1440 for v in scan.videos}
    window = packs.special_window(_DXD_SEASONS, scan.seasons())
    assert window == (None, None)
    found, notes = packs.release_specials(scan, _dxd_info(), durations, window)
    assert found == {}
    note = next(iter(notes.values()))
    assert "S00E01, S00E08, S00E09, S00E11, S00E16" in note and "вручную" in note


def test_release_specials_without_durations_only_by_title(tmp_path):
    scan = _scan(tmp_path, {"Show - 01.mkv": 900, "Show - 02.mkv": 900,
                            "Show SP - 01 Memory Snow.mkv": 300, "Show SP - 02.mkv": 300})
    info = metadata.MediaInfo(kind=library.TV, tmdb_id=1, title="Show")
    info.episodes[(0, 1)] = metadata.EpisodeInfo(0, 1, title_en="Recap")
    info.episodes[(0, 5)] = metadata.EpisodeInfo(0, 5, title_en="Memory Snow")
    found, notes = packs.release_specials(scan, info)
    assert {p.name: v for p, v in found.items()} == {"Show SP - 01 Memory Snow.mkv": (0, [5])}
    # Автоматика: не сопоставленное по названию не уезжает за последний спецвыпуск TMDb.
    assert {p.name for p in packs.specials(scan, info)} == {"Show SP - 01 Memory Snow.mkv"}


def test_release_specials_separate_numberings(tmp_path):
    scan = _scan(tmp_path, {"Show SP 01.mkv": 100, "Show SP 02.mkv": 100,
                            "Show OVA 01.mkv": 900})
    info = metadata.MediaInfo(kind=library.TV, tmdb_id=1, title="Show")
    for n, runtime in [(1, 24), (2, 4), (3, 4)]:
        info.episodes[(0, n)] = metadata.EpisodeInfo(0, n, runtime=runtime)
    durations = {v: (1400 if "OVA" in v.name else 230) for v in scan.videos}
    found, _ = packs.release_specials(scan, info, durations)
    assert {p.name: v for p, v in found.items()} == {
        "Show SP 01.mkv": (0, [2]), "Show SP 02.mkv": (0, [3]), "Show OVA 01.mkv": (0, [1])}


def test_special_window_open_end_and_unknown():
    assert packs.special_window(_DXD_SEASONS, [4]) == ("2018-02-09", None)
    assert packs.special_window(_DXD_SEASONS, [1, 2]) == ("2011-11-07", "2015-04-04")
    assert packs.special_window({}, [1]) == (None, None)
