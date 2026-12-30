"""Тесты раскладки медиатеки: имена, план переименования, применение.

Работают на дереве файлов нулевого размера во временной папке — ни сети,
ни настоящих MKV. Главный смысл — гарантировать, что повторный прогон по уже
разложенной библиотеке не меняет ни одного имени.
"""
from pathlib import Path

import arrange
import library
import metaconf
import metadata
from metadata import EpisodeInfo, MediaInfo


def make_settings(**kw):
    s = metaconf.Settings()
    for k, v in kw.items():
        setattr(s, k, v)
    return s


def show_info(title="Archer", year=2009, episodes=()):
    info = MediaInfo(kind=library.TV, tmdb_id=1, title_en=title, title=title, year=year)
    for season, number, name in episodes:
        info.episodes[(season, number)] = EpisodeInfo(
            season=season, episode=number, title_en=name, title=name)
    return info


def movie_info(title="Deadpool & Wolverine", year=2024):
    return MediaInfo(kind=library.MOVIE, tmdb_id=1, title_en=title, title=title, year=year)


def touch(path, content=b""):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def dst_of(plan, name_part):
    for row in plan.rows:
        if row.src is not None and name_part in row.src.name:
            return row.dst
    raise AssertionError(f"нет строки с {name_part!r}")


# ------------------------------------------------------------------ имена --

def test_sanitize_name_subtitle_colon_becomes_dash():
    # Двоеточие почти всегда отделяет подзаголовок, и пробел на его месте
    # читается плохо: «The Lord of the Rings The Fellowship of the Ring».
    assert library.sanitize_name("Mission: Difficult") == "Mission - Difficult"
    assert library.sanitize_name("Solo Leveling: Ragnarok") == "Solo Leveling - Ragnarok"
    assert library.sanitize_name("Eddie Murphy: Delirious") == "Eddie Murphy - Delirious"
    # Уже стоящий в названии дефис вторым не обрастает.
    assert library.sanitize_name("Mission: Impossible - Fallout") == \
        "Mission - Impossible - Fallout"


def test_sanitize_name_keeps_tight_separator_tight():
    # Без пробелов разделитель — часть одного выражения, и дефис тоже без них.
    assert library.sanitize_name("Re:Zero") == "Re-Zero"
    assert library.sanitize_name("Сеанс в 9:30") == "Сеанс в 9-30"
    assert library.sanitize_name("Arrival/Departure") == "Arrival-Departure"
    assert library.sanitize_name("Face/Off") == "Face-Off"


def test_sanitize_name_counts_one_space_for_both_sides():
    # «Eddie Murphy: Delirious» — пробел только справа, а дефис отбивается с
    # обеих сторон: половинчатое «Eddie Murphy- Delirious» не нужно никому.
    assert library.sanitize_name("A: B") == "A - B"
    assert library.sanitize_name("A :B") == "A - B"
    assert library.sanitize_name("A : B") == "A - B"
    assert library.sanitize_name("A:B") == "A-B"


def test_sanitize_name_never_leaves_a_dangling_dash():
    assert library.sanitize_name("Название:") == "Название"
    assert library.sanitize_name(": Название") == "Название"


def test_sanitize_name_strips_forbidden_and_trailing_dot():
    assert library.sanitize_name('A*B?C"D<E>F|G') == "ABCDEFG"
    assert library.sanitize_name("Dr. Strange.") == "Dr. Strange"
    # Амперсанд и апостроф допустимы и остаются — они есть в реальной медиатеке.
    assert library.sanitize_name("Deadpool & Wolverine") == "Deadpool & Wolverine"
    assert library.sanitize_name("I'm Used to It") == "I'm Used to It"


def test_season_names_match_tinymediamanager():
    assert library.season_dir_name(1) == "Season 01"
    assert library.season_dir_name(12) == "Season 12"
    assert library.season_dir_name(0) == "Specials"
    assert library.season_poster_name(2) == "season02-poster.jpg"
    assert library.season_poster_name(0) == "season-specials-poster.jpg"


def test_season_of_dir_accepts_both_specials_spellings():
    assert library.season_of_dir("Season 01") == 1
    assert library.season_of_dir("season.3") == 3
    assert library.season_of_dir("Specials") == 0
    assert library.season_of_dir("Season 00") == 0
    assert library.season_of_dir("Extras") is None


def test_episode_file_name():
    assert library.episode_file_name("Archer", 1, 1, "Mole Hunt", ".mkv") == \
        "Archer - S01E01 - Mole Hunt.mkv"
    assert library.episode_file_name("Archer", 0, 3, "Heart of Archness (1)", ".mkv") == \
        "Archer - S00E03 - Heart of Archness (1).mkv"
    assert library.episode_file_name("Archer", 2, 4, "", ".mkv") == "Archer - S02E04.mkv"


def test_guess_title_year_cuts_release_tokens():
    assert library.guess_title_year(
        "Altered.Carbon.S01.2160p.NF.WEBRip.x265.10bit.HDR") == ("Altered Carbon", None)
    assert library.guess_title_year(
        "Deadpool.and.Wolverine.2024.2160p.WEB-DL") == ("Deadpool and Wolverine", 2024)
    assert library.guess_title_year("Solo Leveling (2024)") == ("Solo Leveling", 2024)
    assert library.guess_title_year("Top Gear") == ("Top Gear", None)


# ------------------------------------------------------- план для сериала --

def test_tv_plan_season_torrent_in_library_root(tmp_path):
    # Свежая раздача одного сезона лежит прямо в корне библиотеки: нужно создать
    # папку сериала и убрать раздачу внутрь как «Season 01».
    tv = tmp_path / "tv"
    src = tv / "Altered.Carbon.S01.2160p.NF.WEBRip"
    touch(src / "Altered.Carbon.S01E01.2160p.mkv")
    touch(src / "Altered.Carbon.S01E02.2160p.mkv")

    info = show_info("Altered Carbon", 2018,
                     [(1, 1, "Out of the Past"), (1, 2, "Fallen Angel")])
    plan = library.build_tv_plan(src, info, make_settings())

    assert plan.root == tv / "Altered Carbon (2018)"
    assert dst_of(plan, "S01E01") == \
        tv / "Altered Carbon (2018)" / "Season 01" / "Altered Carbon - S01E01 - Out of the Past.mkv"


def test_tv_plan_already_correct_changes_nothing(tmp_path):
    tv = tmp_path / "tv"
    root = tv / "Archer (2009)"
    touch(root / "Season 01" / "Archer - S01E01 - Mole Hunt.mkv")
    touch(root / "Specials" / "Archer - S00E03 - Heart of Archness (1).mkv")
    touch(root / "poster.jpg")
    touch(root / "season-specials-poster.jpg")
    touch(root / "theme.mp3")

    info = show_info("Archer", 2009, [(1, 1, "Mole Hunt"),
                                      (0, 3, "Heart of Archness (1)")])
    plan = library.build_tv_plan(root, info, make_settings())

    assert plan.root == root
    assert plan.changed() == [], [str(r.src) for r in plan.changed()]
    assert all(r.status == library.S_OK for r in plan.rows)


def test_tv_plan_new_season_dropped_into_ready_show(tmp_path):
    # Сценарий дозагрузки: первый сезон разложен, рядом появилась сырая папка S02.
    tv = tmp_path / "tv"
    root = tv / "Archer (2009)"
    touch(root / "Season 01" / "Archer - S01E01 - Mole Hunt.mkv")
    touch(root / "tvshow.nfo")
    raw = root / "Archer.S02.1080p.WEB-DL"
    touch(raw / "Archer.S02E01.1080p.mkv")

    info = show_info("Archer", 2009, [(1, 1, "Mole Hunt"), (2, 1, "Swiss Miss")])
    plan = library.build_tv_plan(root, info, make_settings())

    assert plan.root == root
    assert dst_of(plan, "S02E01") == root / "Season 02" / "Archer - S02E01 - Swiss Miss.mkv"
    # Первый сезон не тронут.
    first = [r for r in plan.rows if r.src and "S01E01" in r.src.name]
    assert [r.status for r in first] == [library.S_OK]


def test_tv_plan_pointed_at_season_folder_inside_show(tmp_path):
    # Указана сама папка сезона внутри готового сериала — сериал не должен
    # вложиться сам в себя.
    tv = tmp_path / "tv"
    root = tv / "Archer (2009)"
    touch(root / "tvshow.nfo")
    touch(root / "Season 01" / "Archer - S01E01 - Mole Hunt.mkv")
    raw = root / "Archer.S02.1080p"
    touch(raw / "Archer.S02E01.mkv")

    info = show_info("Archer", 2009, [(2, 1, "Swiss Miss")])
    plan = library.build_tv_plan(raw, info, make_settings())

    assert plan.root == root
    assert dst_of(plan, "S02E01") == root / "Season 02" / "Archer - S02E01 - Swiss Miss.mkv"


def test_tv_plan_moves_sidecars_with_episode(tmp_path):
    tv = tmp_path / "tv"
    src = tv / "Archer.S01"
    touch(src / "Archer.S01E01.mkv")
    touch(src / "Archer.S01E01.edl")
    touch(src / "Archer.S01E01.ru.srt")
    touch(src / "Archer.S01E01-thumb.jpg")

    info = show_info("Archer", 2009, [(1, 1, "Mole Hunt")])
    plan = library.build_tv_plan(src, info, make_settings())

    base = tv / "Archer (2009)" / "Season 01" / "Archer - S01E01 - Mole Hunt"
    assert dst_of(plan, ".edl") == base.with_suffix(".edl")
    assert dst_of(plan, ".ru.srt").name == "Archer - S01E01 - Mole Hunt.ru.srt"
    assert dst_of(plan, "-thumb.jpg").name == "Archer - S01E01 - Mole Hunt-thumb.jpg"


def test_tv_plan_unparsed_episode_is_skipped_not_guessed(tmp_path):
    src = tmp_path / "tv" / "Archer.S01"
    touch(src / "random-name.mkv")
    plan = library.build_tv_plan(src, show_info(), make_settings())
    row = plan.rows[0]
    assert row.action == library.A_SKIP and row.status == library.S_NOEP
    assert plan.unmatched == [src / "random-name.mkv"]


def test_tv_plan_manual_override_sets_season_episode(tmp_path):
    src = tmp_path / "tv" / "Show"
    video = touch(src / "13.mkv")
    info = show_info("Archer", 2009, [(2, 1, "Swiss Miss")])
    plan = library.build_tv_plan(src, info, make_settings(), overrides={video: (2, 1)})
    assert dst_of(plan, "13.mkv").name == "Archer - S02E01 - Swiss Miss.mkv"


def test_tv_plan_conflict_when_two_files_map_to_one_name(tmp_path):
    src = tmp_path / "tv" / "Show.S01"
    touch(src / "Show.S01E01.720p.mkv")
    touch(src / "Show.S01E01.1080p.mkv")
    info = show_info("Show", 2020, [(1, 1, "Pilot")])
    plan = library.build_tv_plan(src, info, make_settings())
    assert len(plan.conflicts()) == 2
    assert all(r.action == library.A_SKIP for r in plan.conflicts())


HERO = [(4, 1, "Holiness"), (4, 2, "Kyoto"), (4, 3, "Attack")]


def test_release_counted_from_zero_shifts_to_tmdb(tmp_path):
    # «High School DxD HERO 00»…«12»: у TMDb те же серии с первой, и без сдвига каждая
    # получала бы название предыдущей, а нулевая - никакого.
    src = tmp_path / "tv" / "HERO" / "Season 4"
    for n in range(3):
        touch(src / f"[Raws] HERO 0{n} [BDRip 1080p].mkv")
    plan = library.build_tv_plan(tmp_path / "tv" / "HERO", show_info("DxD", 2012, HERO),
                                 make_settings())
    assert dst_of(plan, "HERO 00").name == "DxD - S04E01 - Holiness.mkv"
    assert dst_of(plan, "HERO 02").name == "DxD - S04E03 - Attack.mkv"
    assert plan.zero_shifted == [4] and plan.warnings == []
    assert all("номер сдвинут на 1" in r.note for r in plan.rows if r.what == "video")


def _hero_laid_out_wrong(root):
    """Сезон, который уже разложен без сдвига: у каждой серии имя, .nfo и .edl."""
    season = root / "Season 04"
    for stem in ("S04E00", "S04E01 - Holiness", "S04E02 - Kyoto"):
        n = stem[5]
        touch(season / f"DxD - {stem}.mkv", f"video{n}".encode())
        if n != "0":
            touch(season / f"DxD - {stem}.edl", f"edl{n}".encode())
            touch(season / f"DxD - {stem}.nfo",
                  f"<episodedetails><title>old</title><season>4</season><episode>{n}</episode>"
                  f"<playcount>{n}</playcount></episodedetails>".encode())
    return season


def test_laid_out_season_counted_from_zero_is_fixed_with_its_nfo(tmp_path):
    root = tmp_path / "tv" / "DxD (2012)"
    season = _hero_laid_out_wrong(root)
    info = show_info("DxD", 2012, HERO)
    plan = library.build_tv_plan(root, info, make_settings())
    assert [bool(r.note) for r in plan.rows] == [r.what == "video" for r in plan.rows]
    out = arrange.apply(plan, info, {}, metaconf.POLICY_MISSING)
    assert not out.failed and out.nfo == 4          # три серии и tvshow.nfo
    assert (season / "DxD - S04E01 - Holiness.mkv").read_bytes() == b"video0"
    assert (season / "DxD - S04E02 - Kyoto.mkv").read_bytes() == b"video1"
    assert (season / "DxD - S04E03 - Attack.mkv").read_bytes() == b"video2"
    # Тайминги и отметка просмотра - у своего видео, описание - от нового номера.
    assert not (season / "DxD - S04E01 - Holiness.edl").exists()
    assert (season / "DxD - S04E03 - Attack.edl").read_bytes() == b"edl2"
    text = (season / "DxD - S04E03 - Attack.nfo").read_text("utf-8")
    assert "<title>Attack</title>" in text and "<episode>3</episode>" in text
    assert "<playcount>2</playcount>" in text
    # Повторный прогон ничего не меняет.
    again = library.build_tv_plan(root, info, make_settings())
    assert again.changed() == [] and again.zero_shifted == []


def test_zero_episode_is_not_shifted_when_counts_differ(tmp_path):
    # 00-02 при двух сериях TMDb: нулевая - скорее спецвыпуск, остальные на своих местах.
    root = tmp_path / "tv" / "DxD (2012)"
    _hero_laid_out_wrong(root)
    plan = library.build_tv_plan(root, show_info("DxD", 2012, HERO[:2]), make_settings())
    assert plan.changed() == [] and plan.zero_shifted == []
    assert plan.warnings == ["серии 00 нет в TMDb (сезон 4: в TMDb серий 2, здесь 3) - "
                             "номера не сдвинуты, проверьте"]
    assert [r.note for r in plan.rows if r.what == "video"] == [plan.warnings[0], "", ""]


def test_zero_episode_known_to_tmdb_stays(tmp_path):
    root = tmp_path / "tv" / "DxD (2012)"
    touch(root / "Season 04" / "DxD.S04E00.mkv")
    touch(root / "Season 04" / "DxD.S04E01.mkv")
    info = show_info("DxD", 2012, [(4, 0, "Prologue"), (4, 1, "Kyoto")])
    plan = library.build_tv_plan(root, info, make_settings())
    assert dst_of(plan, "S04E00").name == "DxD - S04E00 - Prologue.mkv"
    assert dst_of(plan, "S04E01").name == "DxD - S04E01 - Kyoto.mkv"
    assert plan.warnings == []


def test_zero_episode_set_by_hand_is_respected(tmp_path):
    src = tmp_path / "tv" / "HERO"
    videos = [touch(src / f"DxD.S04E0{n}.mkv") for n in range(3)]
    plan = library.build_tv_plan(src, show_info("DxD", 2012, HERO), make_settings(),
                                 overrides={videos[0]: (0, 5)}, manual={videos[0]})
    assert dst_of(plan, "S04E00").name == "DxD - S00E05.mkv"
    assert dst_of(plan, "S04E01").name == "DxD - S04E01 - Holiness.mkv"
    plan = library.build_tv_plan(src, show_info("DxD", 2012, HERO), make_settings(),
                                 overrides={videos[0]: (4, 0)}, manual={videos[0]})
    assert plan.zero_shifted == []


def test_art_files_follow_show_folder_rename(tmp_path):
    tv = tmp_path / "tv"
    src = tv / "Archer.2009.COMPLETE"
    touch(src / "Season 01" / "Archer.S01E01.mkv")
    touch(src / "poster.jpg")
    touch(src / "theme.mp3")

    info = show_info("Archer", 2009, [(1, 1, "Mole Hunt")])
    plan = library.build_tv_plan(src, info, make_settings())

    assert dst_of(plan, "poster.jpg") == tv / "Archer (2009)" / "poster.jpg"
    # theme.mp3 — артефакт медиатеки, а не мусор: переезжает, но не удаляется.
    theme = [r for r in plan.rows if r.src and r.src.name == "theme.mp3"]
    assert theme[0].what == "art" and theme[0].action == library.A_RENAME


# --------------------------------------------------------- мусор и Extras --

def test_junk_goes_to_extras(tmp_path):
    src = tmp_path / "tv" / "Show.S01"
    touch(src / "Show.S01E01.mkv")
    touch(src / "sample.txt")
    touch(src / "screens" / "01.png")

    info = show_info("Show", 2020, [(1, 1, "Pilot")])
    plan = library.build_tv_plan(src, info, make_settings())
    junk = {r.src.name: r for r in plan.rows if r.what == "junk"}
    assert junk["sample.txt"].dst == tmp_path / "tv" / "Show (2020)" / "Extras" / "sample.txt"
    assert "screens" in junk


def test_existing_extras_is_not_junk_again(tmp_path):
    # Регрессия: то, что отложено в Extras прошлым прогоном, не должно попасть
    # под галку «удалять» — иначе второй прогон тихо снесёт отложенное.
    tv = tmp_path / "tv"
    root = tv / "Show (2020)"
    touch(root / "Season 01" / "Show - S01E01 - Pilot.mkv")
    touch(root / "Extras" / "notes.txt")

    info = show_info("Show", 2020, [(1, 1, "Pilot")])
    plan = library.build_tv_plan(root, info, make_settings())
    rows = [r for r in plan.rows if r.src and r.src.name == "notes.txt"]
    assert rows[0].what == "art" and rows[0].action == library.A_KEEP


# --------------------------------------------------------- план для фильма --

def test_movie_plan_from_loose_file(tmp_path):
    movies = tmp_path / "movies"
    video = touch(movies / "Deadpool.and.Wolverine.2024.2160p.WEB-DL.mkv")
    plan = library.build_movie_plan(video, movie_info(), make_settings())
    target = movies / "Deadpool & Wolverine (2024)"
    assert plan.root == target
    assert dst_of(plan, ".mkv") == target / "Deadpool & Wolverine (2024).mkv"


def test_movie_plan_single_file_already_in_its_folder(tmp_path):
    # Раздача из одного файла, разложенная раньше: «Фильм (2024)/Фильм (2024).mkv» —
    # на месте, а не во вложенной «Фильм (2024)/Фильм (2024)».
    target = tmp_path / "movies" / "Deadpool & Wolverine (2024)"
    video = touch(target / "Deadpool & Wolverine (2024).mkv")
    plan = library.build_movie_plan(video, movie_info(), make_settings())
    assert plan.root == target
    assert [r.action for r in plan.rows if r.what == "video"] == [library.A_KEEP]


def test_movie_plan_extra_video_goes_to_extras(tmp_path):
    movies = tmp_path / "movies"
    src = movies / "Deadpool.2024"
    touch(src / "movie.mkv", b"x" * 100)
    touch(src / "sample.mkv", b"x")
    plan = library.build_movie_plan(src, movie_info(), make_settings())
    extra = [r for r in plan.rows if r.src.name == "sample.mkv"][0]
    assert extra.action == library.A_JUNK
    assert dst_of(plan, "movie.mkv").name == "Deadpool & Wolverine (2024).mkv"


def test_movie_plan_already_correct(tmp_path):
    movies = tmp_path / "movies"
    root = movies / "Deadpool & Wolverine (2024)"
    touch(root / "Deadpool & Wolverine (2024).mkv")
    touch(root / "movie.nfo")
    touch(root / "poster.jpg")
    plan = library.build_movie_plan(root, movie_info(), make_settings())
    assert plan.changed() == []


def _set_info(title="Code Geass: Lelouch of the Re;surrection", year=2019, tmdb_id=553837,
              set_name="Code Geass: Lelouch of the Rebellion Collection"):
    info = movie_info(title, year)
    info.tmdb_id, info.set_name = tmdb_id, set_name
    return info


def _movie_nfo(folder, tmdb_id, set_name=""):
    block = f"<set><name>{set_name}</name><overview/></set>" if set_name else ""
    touch(folder / "movie.nfo", f'<movie><uniqueid type="tmdb">{tmdb_id}</uniqueid>{block}'
                                f'</movie>'.encode())


def test_movie_of_collection_goes_to_collection_folder(tmp_path):
    # Фильм коллекции, скачанный в корень фильмов, — в папку коллекции.
    movies = tmp_path / "movies"
    src = movies / "Code.Geass.Fukkatsu.no.Lelouch.2019.BDRip"
    touch(src / "movie.mkv")
    plan = library.build_movie_plan(src, _set_info(), make_settings(movies_roots=[str(movies)]))
    target = (movies / "Code Geass - Lelouch of the Rebellion Collection"
              / "Code Geass - Lelouch of the Re;surrection (2019)")
    assert plan.root == target
    assert dst_of(plan, "movie.mkv") == target / "Code Geass - Lelouch of the Re;surrection (2019).mkv"
    # Без коллекции и вне корня фильмов — как раньше, рядом.
    plan = library.build_movie_plan(src, _set_info(set_name=""), make_settings(movies_roots=[str(movies)]))
    assert plan.root == movies / "Code Geass - Lelouch of the Re;surrection (2019)"
    plan = library.build_movie_plan(src, _set_info(), make_settings())
    assert plan.root == movies / "Code Geass - Lelouch of the Re;surrection (2019)"


def test_movie_of_collection_joins_existing_collection_folder(tmp_path):
    # Фильмы коллекции уже собраны в свою папку (как «Naked Gun» у tinyMediaManager) —
    # новый фильм коллекции туда же, а не в новую «Naked Gun Collection».
    movies = tmp_path / "movies"
    _movie_nfo(movies / "Naked Gun" / "The Naked Gun (1988)", 37136, "Naked Gun Collection")
    _movie_nfo(movies / "Other (2020)", 5)
    src = touch(movies / "Naked.Gun.33.1994.mkv")
    info = _set_info("Naked Gun 33⅓: The Final Insult", 1994, 37137, "Naked Gun Collection")
    plan = library.build_movie_plan(src, info, make_settings(movies_roots=[str(movies)]))
    assert plan.root == movies / "Naked Gun" / "Naked Gun 33⅓ - The Final Insult (1994)"


def test_movie_of_collection_new_version_goes_where_old_one_is(tmp_path):
    # Этот фильм уже есть — новая версия ложится на его место (заменит прежнюю), а не
    # второй копией в папку коллекции.
    movies = tmp_path / "movies"
    settings = make_settings(movies_roots=[str(movies)])
    old = movies / "Code Geass - Lelouch of the Re;surrection (2019)"
    _movie_nfo(old, 553837, "Code Geass: Lelouch of the Rebellion Collection")
    src = touch(movies / "Code.Geass.Resurrection.2019.2160p.mkv")
    assert library.build_movie_plan(src, _set_info(), settings).root == old
    # Лежащий прямо в корне фильм коллекции при раскладке сам переезжает в её папку.
    touch(old / "Code Geass - Lelouch of the Re;surrection (2019).mkv")
    src.unlink()
    plan = library.build_movie_plan(old, _set_info(), settings)
    assert plan.root == movies / "Code Geass - Lelouch of the Rebellion Collection" / old.name
    # Уже в папке коллекции — на месте.
    inner = movies / "Code Geass - Lelouch of the Rebellion Collection" / old.name
    touch(inner / f"{old.name}.mkv")
    _movie_nfo(inner, 553837, "Code Geass: Lelouch of the Rebellion Collection")
    assert library.build_movie_plan(inner, _set_info(), settings).changed() == []


def _names(en, local="", original=""):
    return {"en": en, "local": local, "original": original}


def test_set_name_follows_file_name_language():
    # Русский фильм — русское имя коллекции, зарубежный — английское; запись оригинала
    # у коллекций TMDb ненадёжна и русскому фильму не нужна.
    ru = _names("Peculiarities of the National… Collection", "Особенности национальной... (Коллекция)",
                "Особенности национальной… (Коллекция)")
    pick = metadata.pick_set_name
    assert pick(ru, metaconf.NAME_ORIGINAL, "ru", "ru-RU") == "Особенности национальной... (Коллекция)"
    en = _names("Scary Movie Collection", "Очень страшное кино (Коллекция)", "Scary Movie Collection")
    assert pick(en, metaconf.NAME_EN, "en", "ru-RU") == "Scary Movie Collection"
    assert pick(en, metaconf.NAME_LOCAL, "en", "ru-RU") == "Очень страшное кино (Коллекция)"
    assert pick(_names("", "Имя"), metaconf.NAME_EN, "en", "ru-RU") == "Имя"
    assert pick({}, metaconf.NAME_EN, "en", "ru-RU") == ""


def test_known_collection_keeps_its_name(tmp_path):
    # Коллекция уже есть в медиатеке под своим именем (переименована, от tinyMediaManager) —
    # новый её фильм узнаёт её по номеру TMDb или по любому из имён и идёт туда же.
    movies = tmp_path / "movies"
    settings = make_settings(movies_roots=[str(movies)], meta_language="ru-RU")
    old = movies / "Особенности" / "Особенности национальной рыбалки (1998)"
    touch(old / "movie.nfo", '<movie><uniqueid type="tmdb">20882</uniqueid>'
                             '<uniqueid type="tmdbSet">107462</uniqueid>'
                             '<set><name>Особенности</name><overview>Своё</overview></set></movie>'.encode())
    info = _set_info("Особенности национальной охоты", 1995, 20881, "")
    info.original_language = "ru"
    info.set_id, info.set_names = 107462, _names("Peculiarities Collection", "Особенности... (Коллекция)")
    info.set_poster = "https://img/p.jpg"
    arrange.resolve_name_language(info, settings)
    assert (info.set_name, info.set_overview, info.set_poster) == ("Особенности", "Своё", "")
    src = touch(movies / "Osobennosti.1995.mkv")
    assert library.build_movie_plan(src, info, settings).root.parent == movies / "Особенности"
    # Другая коллекция — своё имя из TMDb.
    info.set_id, info.set_names = 5, _names("Other Collection", "Другая")
    info.tmdb_id = 77
    arrange.resolve_name_language(info, settings)
    assert info.set_name == "Другая"


def test_film_of_own_collection_stays_in_it(tmp_path):
    # Своя коллекция: в TMDb её нет, она только в movie.nfo фильма. Повторная раскладка с
    # «перезаписывать всё» не подменяет её коллекцией TMDb.
    import nfo
    movies = tmp_path / "movies"
    settings = make_settings(movies_roots=[str(movies)])
    root = movies / "Super Collection" / "3 Days Max (2023)"
    touch(root / "3 Days Max (2023).mkv")
    _movie_nfo(root, 967582, "Super Collection")
    info = _set_info("3 Days Max", 2023, 967582, "")
    info.set_id, info.set_names = 1083334, _names("30 Days Max Collection")
    info.set_poster = "https://img/p.jpg"
    arrange.resolve_name_language(info, settings)
    assert info.in_set and info.set_name == "Super Collection" and not info.set_poster
    plan = library.build_movie_plan(root, info, settings)
    assert plan.changed() == []
    arrange.write_title_nfo(plan, info, metaconf.POLICY_OVERWRITE, {}, {}, {})
    film = nfo.read_movie(root / "movie.nfo")
    assert (film["set_name"], film["set_id"], film["tmdb_id"]) == ("Super Collection", 1083334, 967582)


def test_movie_leaves_release_folder(tmp_path):
    # Раздача из одного файла в своей папке: qBittorrent отдаёт путь файла. Фильм — эта
    # папка, а не папка внутри неё; разложенный внутрь раньше — выходит.
    movies = tmp_path / "movies"
    settings = make_settings(movies_roots=[str(movies)])
    release = movies / "Code Geass Fukkatsu no Lelouch - AniLibria.TV [BDRip 1080p HEVC]"
    name = "Code Geass - Lelouch of the Re;surrection (2019)"
    target = movies / "Code Geass - Lelouch of the Rebellion Collection" / name
    src = touch(release / "Code_Geass_[AniLibria_TV].mkv", b"video")
    touch(release / "readme.txt")
    plan = library.build_movie_plan(src, _set_info(), settings)
    assert plan.root == target
    assert all(r.ok for r in library.apply_plan(plan)) and not release.exists()
    assert (target / f"{name}.mkv").read_bytes() == b"video"
    # Лежит внутри папки раздачи.
    release.mkdir()
    target.rename(release / name)
    _movie_nfo(release / name, 553837, "Code Geass: Lelouch of the Rebellion Collection")
    for info in (_set_info(set_name=""), _set_info()):
        plan = library.build_movie_plan(release / name, info, settings)
        assert plan.root == (target if info.set_name else movies / name)
    assert all(r.ok for r in library.apply_plan(plan))
    assert (target / "movie.nfo").is_file() and not release.exists()


def test_release_folder_with_two_films_or_plain_name_is_a_group(tmp_path):
    movies = tmp_path / "movies"
    settings = make_settings(movies_roots=[str(movies)])
    for folder in ("Naked Gun", "Scary.Movie.Collection.1080p.BluRay"):
        film = movies / folder / "Film (2001)"
        touch(film / "Film (2001).mkv")
        if folder != "Naked Gun":
            touch(movies / folder / "Film 2 (2003)" / "Film 2 (2003).mkv")
        plan = library.build_movie_plan(film, _set_info("Film", 2001, 9, ""), settings)
        assert plan.root == film, folder
    assert not library.looks_release("Eddie Murphy - Delirious (1983)")
    assert not library.looks_release("Full HD")


def test_sets_folder_found_next_to_movies(tmp_path):
    # Kodi выключен: папка картинок коллекций узнаётся по содержимому.
    movies = tmp_path / "media" / "movies"
    settings = make_settings(movies_roots=[str(movies)])
    _movie_nfo(movies / "Naked Gun" / "The Naked Gun (1988)", 37136, "Naked Gun Collection")
    assert arrange.find_sets_dir(settings) is None
    # Папка с самими фильмами коллекции — не она.
    touch(tmp_path / "media" / "movies 4K" / "Naked Gun Collection" / "poster.jpg")
    touch(tmp_path / "media" / "movies 4K" / "Naked Gun Collection" / "Film" / "a.mkv")
    assert arrange.find_sets_dir(settings) is None
    touch(tmp_path / "media" / "movie_set_artwork" / "Naked Gun Collection" / "poster.jpg")
    assert arrange.find_sets_dir(settings) == tmp_path / "media" / "movie_set_artwork"


# ----------------------------------------------------------- применение --

def test_movie_kept_apart_from_collection(tmp_path):
    # «Отдельно»: в корне — на месте, без папки коллекции; в папке-подборке — в корень.
    movies = tmp_path / "movies"
    settings = make_settings(movies_roots=[str(movies)])
    info = _set_info("Deadpool & Wolverine", 2024, 533535, "Deadpool Collection")
    info.set_off = True
    src = touch(movies / "Deadpool.Wolverine.2024.mkv")
    assert library.build_movie_plan(src, info, settings).root == movies / "Deadpool & Wolverine (2024)"
    src.unlink()
    inner = movies / "Deadpool Collection" / "Deadpool & Wolverine (2024)"
    touch(inner / "Deadpool & Wolverine (2024).mkv")
    _movie_nfo(inner, 533535, "Deadpool Collection")
    assert library.build_movie_plan(inner, info, settings).root == movies / "Deadpool & Wolverine (2024)"


def test_existing_nfo_collection_follows_choice_under_missing_policy(tmp_path):
    # .nfo по политике «только недостающее» не переписывается, но коллекция в нём
    # следует выбору «в коллекцию / отдельно». Чужое имя коллекции — не трогаем.
    import nfo
    movies = tmp_path / "movies"
    root = movies / "Deadpool & Wolverine (2024)"
    touch(root / "Deadpool & Wolverine (2024).mkv")
    _movie_nfo(root, 533535, "Deadpool Collection")
    info = _set_info("Deadpool & Wolverine", 2024, 533535, "Deadpool Collection")
    info.set_off = True
    settings = make_settings(movies_roots=[str(movies)])
    plan = library.build_movie_plan(root, info, settings)
    out = arrange.apply(plan, info, {}, metaconf.POLICY_MISSING, settings=settings)
    assert nfo.read_set_name(root / "movie.nfo") == "" and out.nfo == 1 and out.set_art == 0
    assert nfo.read_tmdb_id(root / "movie.nfo") == 533535      # остальное — как было
    info.set_off = False
    arrange.write_title_nfo(plan, info, metaconf.POLICY_MISSING, {}, {}, {})
    assert nfo.read_set_name(root / "movie.nfo") == "Deadpool Collection"
    nfo.set_movie_set(root / "movie.nfo", "Дэдпул (Коллекция)")
    assert arrange.write_title_nfo(plan, info, metaconf.POLICY_MISSING, {}, {}, {}) == 0
    assert nfo.read_set_name(root / "movie.nfo") == "Дэдпул (Коллекция)"


def test_apply_movie_of_collection_writes_set_art(tmp_path, monkeypatch):
    import net
    got = []

    def download(url, dest):
        got.append((url, Path(dest)))
        Path(dest).write_bytes(b"img")

    monkeypatch.setattr(net, "download_file", download)
    sets = tmp_path / "movie_set_artwork"
    sets.mkdir()
    movies = tmp_path / "movies"
    src = touch(movies / "Resurrection.2019.mkv")
    info = _set_info()
    info.set_poster, info.set_fanart = "https://img/p.jpg", "https://img/f.jpg"
    settings = make_settings(movies_roots=[str(movies)], sets_folder=str(sets))
    plan = library.build_movie_plan(src, info, settings)
    out = arrange.apply(plan, info, {}, metaconf.POLICY_MISSING, settings=settings)
    # Подпапка — под именем, по которому её ищет Kodi: «:» → «_».
    folder = sets / "Code Geass_ Lelouch of the Rebellion Collection"
    assert out.set_art == 2 and out.set_note == ""
    assert sorted(p.name for p in folder.iterdir()) == ["fanart.jpg", "poster.jpg"]
    # Лежащие картинки коллекции не трогаются — дописывается только недостающее.
    (folder / "poster.jpg").write_bytes(b"mine")
    (folder / "fanart.jpg").unlink()
    got.clear()
    assert arrange.write_set_art(info, sets) == (1, [])
    assert got == [("https://img/f.jpg", folder / "fanart.jpg")]
    assert (folder / "poster.jpg").read_bytes() == b"mine"
    # Папки картинок коллекций нет на месте — ничего не создаётся.
    assert arrange.write_set_art(info, tmp_path / "нет")[0] == 0


def test_set_art_folder_asked_from_kodi_and_remembered(tmp_path, monkeypatch):
    import kodi
    import paths
    monkeypatch.setattr(paths, "config_dir", lambda: tmp_path / "cfg")
    monkeypatch.setattr(paths, "_LEGACY_DIR", tmp_path / "legacy")
    movies = tmp_path / "movies"
    monkeypatch.setattr(kodi, "sets_folder", lambda ks, roots: None)
    info = _set_info()
    info.set_poster = "https://img/p.jpg"
    settings = make_settings(movies_roots=[str(movies)])
    src = touch(movies / "Resurrection.2019.mkv")
    out = arrange.apply(library.build_movie_plan(src, info, settings), info, {},
                        metaconf.POLICY_MISSING, settings=settings)
    assert out.set_art == 0 and "не задана папка картинок коллекций" in out.set_note
    # Kodi назвал папку — запоминается в настройках: в следующий раз без Kodi.
    monkeypatch.setattr(kodi, "sets_folder", lambda ks, roots: tmp_path / "sets")
    assert arrange.set_art_dir(settings) == tmp_path / "sets"
    assert metaconf.load_settings().sets_folder == str(tmp_path / "sets")


def test_apply_renames_files_and_removes_empty_folder(tmp_path):
    tv = tmp_path / "tv"
    src = tv / "Archer.S01.WEB-DL"
    touch(src / "Archer.S01E01.mkv", b"video")
    touch(src / "Archer.S01E01.edl", b"0 10 3")

    info = show_info("Archer", 2009, [(1, 1, "Mole Hunt")])
    plan = library.build_tv_plan(src, info, make_settings())
    results = library.apply_plan(plan)

    assert all(r.ok for r in results), [r.error for r in results if not r.ok]
    target = tv / "Archer (2009)" / "Season 01"
    assert (target / "Archer - S01E01 - Mole Hunt.mkv").read_bytes() == b"video"
    assert (target / "Archer - S01E01 - Mole Hunt.edl").read_bytes() == b"0 10 3"
    assert not src.exists()


def test_apply_handles_name_cycle(tmp_path):
    # Перенумерация внутри уже разложенного сезона: E01→E02, E02→E01. Источник и
    # цель лежат в одной папке, прямое переименование затёрло бы соседний файл.
    season = tmp_path / "tv" / "Show (2020)" / "Season 01"
    first = touch(season / "Show - S01E01 - A.mkv", b"first")
    second = touch(season / "Show - S01E02 - B.mkv", b"second")
    info = show_info("Show", 2020, [(1, 1, "A"), (1, 2, "B")])
    plan = library.build_tv_plan(tmp_path / "tv" / "Show (2020)", info, make_settings(),
                                 overrides={first: (1, 2), second: (1, 1)})
    # Цель каждой строки — путь соседнего файла: это и есть цикл.
    assert {r.dst for r in plan.changed()} == {first, second}

    results = library.apply_plan(plan)
    assert all(r.ok for r in results), [r.error for r in results if not r.ok]
    assert (season / "Show - S01E02 - B.mkv").read_bytes() == b"first"
    assert (season / "Show - S01E01 - A.mkv").read_bytes() == b"second"


def test_apply_case_only_rename(tmp_path):
    # На APFS/SMB прямое переименование в отличающийся только регистром путь
    # либо падает, либо молча ничего не делает — нужен проход через временное имя.
    root = tmp_path / "tv" / "Show (2020)"
    season = root / "Season 01"
    touch(season / "show - S01E01 - a.mkv", b"v")
    info = show_info("Show", 2020, [(1, 1, "A")])
    plan = library.build_tv_plan(root, info, make_settings())
    results = library.apply_plan(plan)

    assert all(r.ok for r in results), [r.error for r in results if not r.ok]
    names = [p.name for p in season.iterdir()]
    assert names == ["Show - S01E01 - A.mkv"]


def test_apply_junk_moves_to_extras_when_not_deleting(tmp_path):
    src = tmp_path / "tv" / "Show.S01"
    touch(src / "Show.S01E01.mkv")
    touch(src / "readme.txt", b"junk")
    info = show_info("Show", 2020, [(1, 1, "Pilot")])
    plan = library.build_tv_plan(src, info, make_settings())
    library.apply_plan(plan, delete_junk=False)
    assert (tmp_path / "tv" / "Show (2020)" / "Extras" / "readme.txt").read_bytes() == b"junk"


def test_apply_skips_unselected_junk(tmp_path):
    src = tmp_path / "tv" / "Show.S01"
    touch(src / "Show.S01E01.mkv")
    touch(src / "keep.txt", b"keep")
    info = show_info("Show", 2020, [(1, 1, "Pilot")])
    plan = library.build_tv_plan(src, info, make_settings())
    for row in plan.rows:
        if row.what == "junk":
            row.selected = False
    library.apply_plan(plan, delete_junk=False)
    assert (src / "keep.txt").exists()


def test_junk_inside_junk_folder_moves_with_it(tmp_path):
    # Папка «Sample» едет целиком: отдельной строки на файл внутри быть не должно,
    # иначе в Extras окажется и файл, и пустая папка рядом.
    src = tmp_path / "tv" / "Show.S01"
    touch(src / "Show.S01E01.mkv")
    touch(src / "Sample" / "sample.jpg")
    touch(src / "Sample" / "nested" / "deep.txt")

    info = show_info("Show", 2020, [(1, 1, "Pilot")])
    plan = library.build_tv_plan(src, info, make_settings())
    junk = [r for r in plan.rows if r.what == "junk"]
    assert [r.src.name for r in junk] == ["Sample"]

    library.apply_plan(plan)
    extras = tmp_path / "tv" / "Show (2020)" / "Extras"
    assert (extras / "Sample" / "sample.jpg").is_file()
    assert (extras / "Sample" / "nested" / "deep.txt").is_file()


# ----------------------------------------- заставки без титров и дорожки --

def test_creditless_names_and_folders():
    root = Path("/tv/[Snow-Raws] Show New [BDRip]")
    for name in ("[Snow-Raws] Show New OP - 01 [BDRip 1920x1080 HEVC FLAC].mkv",
                 "[Snow-Raws] Show New ED - 02 [BDRip].mkv", "[VCB-Studio] Show [NCOP01][Ma10p].mkv",
                 "Show NCED2.mkv", "Show - Creditless Opening.mkv", "Show [NC ED v2].mkv"):
        assert library.is_creditless(root / name, root), name
    for folder in ("NC", "NCOP & NCED", "OP-ED", "Creditless", "Openings and Endings"):
        assert library.is_creditless(root / folder / "Show 01.mkv", root), folder
    for name in ("[Snow-Raws] Show New - 01 [BDRip].mkv", "Ed, Edd n Eddy - 05.mkv",
                 "Show - 03 - Opening Night.mkv", "Show S01E01 OP.mkv", "Show - 01.mka"):
        assert not library.is_creditless(root / name, root), name
    # Папка выше раздачи не в счёт.
    assert not library.is_creditless(Path("/NC/Show/Show - 01.mkv"), Path("/NC/Show"))


def _snow(src):
    """Раздача BDRip аниме с отдельными дорожками («[RUS(ext)]»): видео с японским звуком,
    русская озвучка, субтитры и надписи, шрифты и заставки без титров — по папкам."""
    for n in (1, 2):
        stem = f"[Snow-Raws] Show New - {n:02d} [BDRip]"
        touch(src / f"{stem}.mkv", b"video")
        touch(src / "RUS Sound" / f"{stem}.mka", b"audio")
        touch(src / "RUS Subs" / f"{stem}.ass", b"subs")
        touch(src / "RUS Subs" / "надписи" / f"{stem}.надписи.ass", b"signs")
        touch(src / "NC" / f"[Snow-Raws] Show New OP - {n:02d} [BDRip].mkv", b"op")
    touch(src / "RUS Subs" / "fonts" / "tahoma.ttf", b"font")
    touch(src / "RUS Subs" / "readme.txt", b"txt")


def test_tracks_in_subfolders_move_with_episode(tmp_path):
    tv = tmp_path / "tv"
    src = tv / "[Snow-Raws] Show New [BDRip]"
    _snow(src)
    info = show_info("Show", 2020, [(1, 1, "Pilot"), (1, 2, "Second")])
    plan = library.build_tv_plan(src, info, make_settings())
    assert not plan.conflicts() and not plan.unmatched
    season = tv / "Show (2020)" / "Season 01"
    assert dst_of(plan, "Show New - 01 [BDRip].mka") == \
        season / "RUS Sound" / "Show - S01E01 - Pilot.mka"
    assert dst_of(plan, "Show New - 02 [BDRip].ass") == \
        season / "RUS Subs" / "Show - S01E02 - Second.ass"
    assert dst_of(plan, "Show New - 01 [BDRip].надписи.ass") == \
        season / "RUS Subs" / "надписи" / "Show - S01E01 - Pilot.надписи.ass"
    assert dst_of(plan, "tahoma.ttf") == season / "RUS Subs" / "fonts" / "tahoma.ttf"
    junk = {r.src.name: r for r in plan.rows if r.what == "junk"}
    # Заставки без титров — не серии 1 и 2: папкой в Extras.
    assert set(junk) == {"NC", "readme.txt"}
    assert junk["NC"].dst == tv / "Show (2020)" / "Extras" / "NC"
    assert junk["NC"].note == "заставки без титров"

    results = library.apply_plan(plan)
    assert all(r.ok for r in results), [r.error for r in results]
    assert (season / "RUS Subs" / "надписи" / "Show - S01E02 - Second.надписи.ass").read_bytes() \
        == b"signs"
    assert (tv / "Show (2020)" / "Extras" / "NC" / "[Snow-Raws] Show New OP - 01 [BDRip].mkv").exists()
    assert not src.exists()
    # Повторный прогон по разложенному ничего не трогает.
    again = library.build_tv_plan(tv / "Show (2020)", info, make_settings())
    assert [r for r in again.rows if r.changes] == []


def test_audio_next_to_video_is_sidecar(tmp_path):
    src = tmp_path / "tv" / "Show.S01"
    touch(src / "Show.S01E01.mkv")
    touch(src / "Show.S01E01.rus.mka")
    plan = library.build_tv_plan(src, show_info("Show", 2020, [(1, 1, "Pilot")]), make_settings())
    row = next(r for r in plan.rows if r.src.name == "Show.S01E01.rus.mka")
    assert row.what == "sidecar" and row.dst.name == "Show - S01E01 - Pilot.rus.mka"


def test_track_goes_to_longest_matching_video(tmp_path):
    src = tmp_path / "tv" / "Show"
    touch(src / "Show - 1.mkv")
    touch(src / "Show - 1.5.mkv")
    touch(src / "Sound" / "Show - 1.5.mka")
    scan = library.scan_folder(src)
    assert [p.name for p in scan.sidecars[src / "Show - 1.5.mkv"]] == ["Show - 1.5.mka"]
    assert scan.sidecars[src / "Show - 1.mkv"] == []


def test_tracks_are_not_pulled_out_of_extras_or_other_video_folders(tmp_path):
    root = tmp_path / "tv" / "Show (2020)"
    touch(root / "Season 01" / "Show - S01E01 - Pilot.mkv")
    touch(root / "Show - S01E01 - Pilot.mkv")
    touch(root / "Extras" / "Show - S01E01 - Pilot.rus.mka")
    scan = library.scan_folder(root)
    # Видео в корне: Extras — отложенное, «Season 01» — папка своих видео.
    assert scan.sidecars[root / "Show - S01E01 - Pilot.mkv"] == []


def test_guess_title_year_drops_release_group():
    # Метка группы в начале имени - не название.
    assert library.guess_title_year("[Snow-Raws] High School DxD [BDRip 1920x1080 HEVC FLAC]") \
        == ("High School DxD", None)
    assert library.guess_title_year("[VCB-Studio].Re.Zero.2016.1080p") == ("Re Zero", 2016)
    assert library.guess_title_year("[Erai raws] Dr. STONE [1080p]") == ("Dr. STONE", None)
    # Без букв после скобок - скобки и есть название.
    assert library.guess_title_year("[REC] 2 (2009)") == library.guess_title_year(
        "[REC] 2 (2009)", keep_group=True)
    assert library.guess_title_year("[REC] 2 (2009)")[1] == 2009
    # Для повторного поиска - с меткой, как раньше.
    assert library.guess_title_year("[Snow-Raws] High School DxD [BDRip]",
                                    keep_group=True)[0] == "Snow-Raws] High School DxD"


def test_guess_title_year_keeps_abbreviation_dot():
    # «Dr. STONE» — точка сокращения, а не разделитель имени раздачи.
    assert library.guess_title_year("Dr. STONE (2019)") == ("Dr. STONE", 2019)
    assert library.guess_title_year("Оно 2.2019.UHD.Blu-Ray.Remux.2160p") == ("Оно 2", 2019)


def test_movie_plan_refuses_collection_folder(tmp_path):
    # Регрессия: в папке-сборнике три из четырёх фильмов нельзя признать
    # «лишним видео» и увезти в Extras.
    coll = tmp_path / "movies" / "Scary Movie Collection"
    touch(coll / "Scary Movie (2000)" / "Scary Movie (2000).mkv", b"x" * 10)
    touch(coll / "Scary Movie 2 (2001)" / "Scary Movie 2 (2001).mkv", b"x" * 20)

    plan = library.build_movie_plan(coll, movie_info(), make_settings())
    assert plan.changed() == []
    assert {r.status for r in plan.rows} == {library.S_COLLECTION}


# ------------------------------------------- многосерийные файлы и юникод --

def test_parse_episodes_single():
    assert library.parse_episodes("Archer - S01E01 - Mole Hunt.mkv") == (1, [1])


def test_parse_episodes_expands_range():
    # Регрессия с реальной медиатеки: в файле лежат серии 9, 10 и 11.
    # Раньше читалась только девятая, а десятая и одиннадцатая пропадали.
    assert library.parse_episodes("Archer - S14E09-E11 - Into the Cold.mkv") == \
        (14, [9, 10, 11])
    assert library.parse_episodes("Show.S01E01-02.mkv") == (1, [1, 2])
    assert library.parse_episodes("Show.S01E01E02.mkv") == (1, [1, 2])
    # Склеенные серии — одна карточка в Kodi, программе — обе.
    assert library.parse_episodes("Archer - S14E09+E10+E11 - Into the Cold.mkv") == \
        (14, [9, 10, 11])
    assert library.parse_episodes("Show - S01E02+E03 - Title.mkv") == (1, [2, 3])


def test_parse_episodes_does_not_eat_title_starting_with_digit():
    # «- 2 Girls» не должно превратиться во вторую серию файла.
    assert library.parse_episodes("Show - S01E01 - 2 Girls.mkv") == (1, [1])


def test_multi_episode_file_name_is_one_kodi_episode():
    # Диапазон «S14E09-E11» Kodi развернул бы в три карточки на одно видео.
    assert library.episode_file_name("Archer", 14, [9, 10, 11], "Into the Cold", ".mkv") == \
        "Archer - S14E09+E10+E11 - Into the Cold.mkv"


def test_multi_episode_plan_keeps_range(tmp_path):
    src = tmp_path / "tv" / "Archer (2009)" / "Season 14"
    touch(src / "Archer.S14E09-E11.Into.the.Cold.mkv")
    info = show_info("Archer", 2009, [(14, 9, "Into the Cold"), (14, 10, "Into the Cold"),
                                      (14, 11, "Into the Cold")])
    plan = library.build_tv_plan(tmp_path / "tv" / "Archer (2009)", info, make_settings())
    assert dst_of(plan, "S14E09").name == "Archer - S14E09+E10+E11 - Into the Cold.mkv"


def test_multi_episode_range_narrowed_to_tmdb(tmp_path):
    # По TheTVDB «Into the Cold» — три части (так назвал tinyMediaManager), у TMDb —
    # одна серия S14E09: лишние номера из имени уходят.
    src = tmp_path / "tv" / "Archer (2009)" / "Season 14"
    touch(src / "Archer - S14E09-E11 - Into the Cold.mkv")
    info = show_info("Archer", 2009, [(14, 8, "Saturn"), (14, 9, "Into the Cold")])
    plan = library.build_tv_plan(tmp_path / "tv" / "Archer (2009)", info, make_settings())
    assert dst_of(plan, "S14E09").name == "Archer - S14E09 - Into the Cold.mkv"


def test_nfd_and_nfc_names_are_the_same_file(tmp_path):
    # macOS хранит «ö» разложенной, TMDb отдаёт слитную. Без нормализации
    # каждый прогон предлагал бы переименовать файл сам в себя.
    season = tmp_path / "tv" / "Archer (2009)" / "Season 08"
    import unicodedata
    title_nfc = unicodedata.normalize("NFC", "Aufl\u00f6sung")  # слитная ö
    title_nfd = unicodedata.normalize("NFD", title_nfc)          # o + умляут
    assert title_nfc != title_nfd            # формы действительно разные
    touch(season / f"Archer - S08E08 - {title_nfd}.mkv")
    info = show_info("Archer", 2009, [(8, 8, title_nfc)])
    plan = library.build_tv_plan(tmp_path / "tv" / "Archer (2009)", info, make_settings())
    assert plan.changed() == [], [str(r.dst) for r in plan.changed()]


def test_missing_tmdb_episode_keeps_existing_title(tmp_path):
    # Аниме: у TMDb «Solo Leveling» — один сезон из 25 серий, а на диске два
    # (нумерация TVDb, как у tinyMediaManager). Название терять нельзя.
    root = tmp_path / "tv" / "Solo Leveling (2024)"
    touch(root / "Season 02" / "Solo Leveling - S02E01 - You Aren't E-Rank, Are You.mkv")
    info = show_info("Solo Leveling", 2024, [(1, 1, "I'm Used to It")])   # сезона 2 нет
    plan = library.build_tv_plan(root, info, make_settings())
    assert plan.changed() == [], [str(r.dst) for r in plan.changed()]
    assert "название оставлено прежним" in plan.rows[0].note


def test_missing_tmdb_episode_without_title_still_organised(tmp_path):
    # Свежая раздача: названия в имени нет, и терять нечего — раскладываем.
    src = tmp_path / "tv" / "Show.S01"
    touch(src / "Show.S01E01.2160p.NF.WEBRip.mkv")
    info = show_info("Show", 2020)          # серий в TMDb нет вовсе
    plan = library.build_tv_plan(src, info, make_settings())
    assert dst_of(plan, "S01E01").name == "Show - S01E01.mkv"


def test_existing_episode_title_ignores_release_tail():
    assert library.existing_episode_title("Show - S01E01 - Pilot.mkv") == "Pilot"
    assert library.existing_episode_title("Archer - S14E09-E11 - Into the Cold.mkv") == \
        "Into the Cold"
    assert library.existing_episode_title("Archer - S14E09+E10+E11 - Into the Cold.mkv") == \
        "Into the Cold"
    assert library.existing_episode_title("Show.S01E01.2160p.NF.WEBRip.mkv") == ""


def test_guess_kind_honours_several_roots(tmp_path):
    # Корней каждого вида может быть несколько — проверяем все, а не первый.
    movies_a, movies_b = tmp_path / "m1", tmp_path / "m2"
    tv_a, tv_b = tmp_path / "t1", tmp_path / "t2"
    for d in (movies_a, movies_b, tv_a, tv_b):
        d.mkdir()
    s = make_settings(movies_roots=[str(movies_a), str(movies_b)],
                      tv_roots=[str(tv_a), str(tv_b)])

    film = movies_b / "Some Film (2020)"
    touch(film / "film.mkv")
    show = tv_b / "Some.Show.S01"
    touch(show / "Some.Show.S01E01.mkv")

    assert library.guess_kind(film, s) == library.MOVIE
    assert library.guess_kind(show, s) == library.TV


def test_guess_kind_without_roots_uses_structure(tmp_path):
    s = make_settings()
    show = tmp_path / "Some.Show.S01"
    touch(show / "Some.Show.S01E01.mkv")
    film = tmp_path / "Some Film (2020)"
    touch(film / "film.mkv")
    assert library.guess_kind(show, s) == library.TV
    assert library.guess_kind(film, s) == library.MOVIE


# ------------------------------------------- что в библиотеке не обработано --

def ready_show(root, name="Archer (2009)", seasons=(1,)):
    """Полностью разложенный сериал: nfo, постер, .nfo у каждой серии."""
    show = root / name
    touch(show / "tvshow.nfo")
    touch(show / "poster.jpg")
    for s in seasons:
        for e in (1, 2):
            base = show / f"Season {s:02d}" / f"Archer - S{s:02d}E{e:02d} - Ep.mkv"
            touch(base)
            touch(base.with_suffix(".nfo"))
    return show


def ready_movie(root, name="Deadpool & Wolverine (2024)"):
    folder = root / name
    touch(folder / f"{name}.mkv")
    touch(folder / "movie.nfo")
    touch(folder / "poster.jpg")
    return folder


def roots(tmp_path):
    movies, tv = tmp_path / "movies", tmp_path / "tv"
    movies.mkdir(parents=True)
    tv.mkdir(parents=True)
    return movies, tv, make_settings(movies_roots=[str(movies)], tv_roots=[str(tv)])


def test_unprocessed_empty_when_library_is_ready(tmp_path):
    movies, tv, s = roots(tmp_path)
    ready_show(tv)
    ready_movie(movies)
    assert library.find_unprocessed(s) == []


def test_unprocessed_finds_raw_show(tmp_path):
    movies, tv, s = roots(tmp_path)
    touch(tv / "Altered.Carbon.S01.2160p" / "Altered.Carbon.S01E01.mkv")
    found = library.find_unprocessed(s)
    assert [p.path.name for p in found] == ["Altered.Carbon.S01.2160p"]
    assert found[0].kind == library.TV
    assert "нет tvshow.nfo" in found[0].why


def test_unprocessed_finds_new_season_in_ready_show(tmp_path):
    # Главный сценарий: сериал разложен, внутрь положили сырую папку сезона.
    movies, tv, s = roots(tmp_path)
    show = ready_show(tv)
    touch(show / "Archer.S02.1080p.WEB-DL" / "Archer.S02E01.mkv")
    found = library.find_unprocessed(s)
    assert len(found) == 1
    assert found[0].path == show
    assert "новый сезон: Archer.S02.1080p.WEB-DL" in found[0].why


def test_unprocessed_finds_episodes_without_nfo(tmp_path):
    movies, tv, s = roots(tmp_path)
    show = ready_show(tv)
    touch(show / "Season 02" / "Archer - S02E01 - Ep.mkv")      # без .nfo рядом
    found = library.find_unprocessed(s)
    assert "серий без .nfo: 1" in found[0].why


def test_unprocessed_ignores_extras_folder(tmp_path):
    movies, tv, s = roots(tmp_path)
    show = ready_show(tv)
    touch(show / "Extras" / "sample.mkv")
    assert library.find_unprocessed(s) == []


def test_unprocessed_finds_loose_movie_file(tmp_path):
    movies, tv, s = roots(tmp_path)
    video = touch(movies / "Some.Film.2019.2160p.mkv")
    found = library.find_unprocessed(s)
    assert [p.path for p in found] == [video]
    assert found[0].kind == library.MOVIE


def test_unprocessed_movie_missing_poster(tmp_path):
    movies, tv, s = roots(tmp_path)
    folder = ready_movie(movies)
    (folder / "poster.jpg").unlink()
    found = library.find_unprocessed(s)
    assert found[0].why == "нет постера"


def test_unprocessed_looks_inside_collection_folder(tmp_path):
    # «Scary Movie Collection» — папка с фильмами внутри, проверяем каждый.
    movies, tv, s = roots(tmp_path)
    coll = movies / "Scary Movie Collection"
    ready_movie(coll, "Scary Movie (2000)")
    touch(coll / "Scary Movie 2 (2001)" / "Scary Movie 2 (2001).mkv")
    found = library.find_unprocessed(s)
    assert [p.path.name for p in found] == ["Scary Movie 2 (2001)"]


def test_unprocessed_flat_show_without_season_folders(tmp_path):
    movies, tv, s = roots(tmp_path)
    show = tv / "Some Show (2020)"
    touch(show / "tvshow.nfo")
    touch(show / "poster.jpg")
    touch(show / "Some Show - S01E01 - Pilot.mkv")
    found = library.find_unprocessed(s)
    assert "серии не разложены по сезонам: 1" in found[0].why


def test_unprocessed_respects_stop(tmp_path):
    movies, tv, s = roots(tmp_path)
    for i in range(5):
        touch(tv / f"Raw.Show.{i}" / f"Raw.Show.S01E0{i}.mkv")
    assert library.find_unprocessed(s, stop=lambda: True) == []


def test_unprocessed_skips_missing_root(tmp_path):
    s = make_settings(tv_roots=[str(tmp_path / "нет-такой-папки")])
    assert library.find_unprocessed(s) == []


def test_loose_movie_takes_its_subtitles_and_nothing_else(tmp_path):
    # Фильм лежит в корне одним файлом, рядом субтитры — они едут вместе с ним.
    # Остальное содержимое корня библиотеки трогать нельзя ни в коем случае.
    movies = tmp_path / "movies"
    video = touch(movies / "Some.Film.2019.2160p.mkv", b"v")
    touch(movies / "Some.Film.2019.2160p.ru.srt", b"s")
    touch(movies / "Другой Фильм (2001).mkv", b"x")          # чужой фильм рядом
    ready = movies / "Ready Movie (2010)"
    touch(ready / "Ready Movie (2010).mkv")

    plan = library.build_movie_plan(video, movie_info("It Chapter Two", 2019),
                                    make_settings())
    target = movies / "It Chapter Two (2019)"
    assert plan.root == target
    assert {r.src.name for r in plan.rows} == {"Some.Film.2019.2160p.mkv",
                                               "Some.Film.2019.2160p.ru.srt"}
    library.apply_plan(plan)
    assert (target / "It Chapter Two (2019).mkv").read_bytes() == b"v"
    assert (target / "It Chapter Two (2019).ru.srt").read_bytes() == b"s"
    assert (movies / "Другой Фильм (2001).mkv").exists()
    assert (ready / "Ready Movie (2010).mkv").exists()


# ------------------------------------------------ метка «не предлагать» --

def test_ignore_marker_hides_folder_from_list(tmp_path):
    movies, tv, s = roots(tmp_path)
    raw = tv / "Top Gear"
    touch(raw / "Top Gear - 01.mkv")
    assert len(library.find_unprocessed(s)) == 1

    library.write_ignore_marker(raw)
    assert library.find_unprocessed(s) == []


def test_ignore_marker_accepts_any_dot_ignore_file(tmp_path):
    movies, tv, s = roots(tmp_path)
    raw = tv / "Top Gear"
    touch(raw / "Top Gear - 01.mkv")
    touch(raw / "потом разберусь.ignore")
    assert library.find_unprocessed(s) == []


def test_ignore_marker_does_not_block_manual_run(tmp_path):
    # Метка влияет только на автоматический обход: вручную папка обрабатывается.
    src = tmp_path / "tv" / "Show.S01"
    touch(src / "Show.S01E01.mkv")
    library.write_ignore_marker(src)
    info = show_info("Show", 2020, [(1, 1, "Pilot")])
    plan = library.build_tv_plan(src, info, make_settings())
    assert dst_of(plan, "S01E01").name == "Show - S01E01 - Pilot.mkv"


def test_ignore_marker_is_not_junk(tmp_path):
    # Регрессия: если метку считать мусором, прогон увезёт её в Extras
    # и папка снова начнёт предлагаться.
    src = tmp_path / "tv" / "Show.S01"
    touch(src / "Show.S01E01.mkv")
    marker = library.write_ignore_marker(src)
    info = show_info("Show", 2020, [(1, 1, "Pilot")])
    plan = library.build_tv_plan(src, info, make_settings())
    row = [r for r in plan.rows if r.src == marker][0]
    assert row.what == "art"
    assert row.dst == tmp_path / "tv" / "Show (2020)" / marker.name


def test_ignore_marker_works_inside_collection(tmp_path):
    movies, tv, s = roots(tmp_path)
    coll = movies / "Scary Movie Collection"
    touch(coll / "Scary Movie 2 (2001)" / "Scary Movie 2 (2001).mkv")
    library.write_ignore_marker(coll / "Scary Movie 2 (2001)")
    assert library.find_unprocessed(s) == []


# ------------------------------- номер серии без «S01E01» (типично для аниме) --

def test_parse_episodes_bare_number():
    # «Koukaku Kidoutai - 01 [WEB-DL AMZN 1080p AVC EAC3]» — сезон неизвестен,
    # серия читается. 1080p и EAC3 номером серии стать не должны.
    assert library.parse_episodes(
        "Koukaku Kidoutai - 01 [WEB-DL AMZN 1080p AVC EAC3].mkv") == (None, [1])
    assert library.parse_episodes("Show E05.mkv") == (None, [5])
    assert library.parse_episodes("Show EP 12.mkv") == (None, [12])
    assert library.parse_episodes("Show #7.mkv") == (None, [7])


def test_parse_episodes_bare_number_false_positives():
    # Всё это номерами серий быть не должно — иначе фильмы поедут в сезоны.
    for name in ("National Lampoon's Loaded Weapon 1 (1993).mkv",
                 "The Conjuring 2 (2016).mkv",
                 "Deadpool & Wolverine (2024).mkv",
                 "Some.Film.2019.2160p.WEB-DL.mkv",
                 "Top Gear - Patagonia Special 2014 (AlexFilm) 1080i.mkv"):
        assert library.parse_episodes(name) == (None, []), name


def test_flat_anime_folder_gets_season_one(tmp_path):
    # Папок сезонов нет, номера голые — считаем это первым сезоном,
    # иначе серии вообще некуда разложить.
    root = tmp_path / "tv" / "Koukaku Kidoutai (2026)"
    for n in (1, 2):
        touch(root / f"Koukaku Kidoutai - 0{n} [WEB-DL AMZN 1080p].mkv")
    scan = library.scan_folder(root)
    assert scan.seasons() == [1]
    assert scan.season_sizes() == {1: 2}

    info = show_info("THE GHOST IN THE SHELL", 2026,
                     [(1, 1, "Prologue"), (1, 2, "Super Spartan")])
    plan = library.build_tv_plan(root, info, make_settings())
    assert dst_of(plan, "- 01").name == \
        "THE GHOST IN THE SHELL - S01E01 - Prologue.mkv"


def test_season_folder_wins_over_assumption(tmp_path):
    # Если папка сезона есть, номер берётся из неё, а не «первый по умолчанию».
    root = tmp_path / "tv" / "Show (2020)"
    touch(root / "Season 03" / "Show - 04 [1080p].mkv")
    scan = library.scan_folder(root)
    assert scan.seasons() == [3]
    info = show_info("Show", 2020, [(3, 4, "Fourth")])
    plan = library.build_tv_plan(root, info, make_settings())
    assert dst_of(plan, "- 04").name == "Show - S03E04 - Fourth.mkv"


# ----------------------------------------- язык имён папок и файлов --

def test_movie_plan_renames_to_the_chosen_language(tmp_path):
    # Личное исключение для тайтла: «Il bisbetico domato» и «The Taming of the
    # Scoundrel» одинаково ни о чём не говорят, а «Укрощение строптивого» — нет.
    movies = tmp_path / "movies"
    root = movies / "The Taming of the Scoundrel (1980)"
    touch(root / "The Taming of the Scoundrel (1980).mkv")

    info = MediaInfo(kind=library.MOVIE, tmdb_id=10986, year=1980,
                     title="Укрощение строптивого",
                     title_en="The Taming of the Scoundrel",
                     original_title="Il bisbetico domato", original_language="it")
    info.name_language = metaconf.NAME_LOCAL
    plan = library.build_movie_plan(root, info, make_settings())

    assert plan.root == movies / "Укрощение строптивого (1980)"
    assert dst_of(plan, ".mkv").name == "Укрощение строптивого (1980).mkv"


def test_tv_plan_switches_episode_titles_with_the_show(tmp_path):
    # Иначе выходит «Что было дальше - S06E01 - Episode 1».
    tv = tmp_path / "tv"
    src = tv / "Chto.bylo.dalshe.S06"
    touch(src / "S06E01.mkv")

    info = MediaInfo(kind=library.TV, tmdb_id=2, year=2020,
                     title="Что было дальше?", title_en="What Happened Next",
                     original_title="Что было дальше?", original_language="ru")
    info.episodes[(6, 1)] = EpisodeInfo(season=6, episode=1,
                                        title="Гость — Сергей Бурунов",
                                        title_en="Episode 1")
    info.name_language = metaconf.NAME_ORIGINAL
    plan = library.build_tv_plan(src, info, make_settings())

    # Вопросительный знак в имени на диске жить не может — его срезает sanitize_name.
    assert plan.root == tv / "Что было дальше (2020)"
    assert dst_of(plan, "S06E01").name == \
        "Что было дальше - S06E01 - Гость — Сергей Бурунов.mkv"


def test_tv_plan_without_episode_titles_names_by_number(tmp_path):
    src = tmp_path / "tv" / "Polden.S01"
    touch(src / "S01E01.mkv")
    info = MediaInfo(kind=library.TV, tmdb_id=3, year=2026, title="Полдень",
                     title_en="Polden", original_title="Полдень", original_language="ru")
    info.episodes[(1, 1)] = EpisodeInfo(season=1, episode=1, title="Эпизод 1", title_en="Episode 1")
    info.name_language = metaconf.NAME_ORIGINAL
    plan = library.build_tv_plan(src, info, make_settings())
    assert dst_of(plan, "S01E01").name == "Полдень - S01E01.mkv"
    assert "нет названия серии" in next(r for r in plan.rows if r.what == "video").note


# --------------------------------------- служебные файлы систем --

def test_recognises_system_junk():
    names = ["Thumbs.db", "thumbs.db", "desktop.ini", ".DS_Store",
             "._Archer - S01E01.mkv", "ehthumbs.db"]
    for name in names:
        assert library.is_system_junk(Path(name)), name
    for name in ["Archer - S01E01.mkv", "movie.nfo", "poster.jpg", "._", "database.db"]:
        assert not library.is_system_junk(Path(name)), name


def test_find_system_junk_walks_every_root(tmp_path):
    movies, tv = tmp_path / "movies", tmp_path / "tv"
    touch(movies / "Deadpool (2024)" / "Deadpool (2024).mkv")
    touch(movies / "Deadpool (2024)" / "Thumbs.db")
    touch(movies / ".DS_Store")                       # файл самого корня — тоже наш
    touch(tv / "Archer (2009)" / "Season 01" / "._Archer - S01E01.mkv")  # в глубине
    touch(tv / "Archer (2009)" / "poster.jpg")

    found = library.find_system_junk(
        make_settings(movies_roots=[str(movies)], tv_roots=[str(tv)]))

    assert sorted(p.name for p in found) == [".DS_Store", "._Archer - S01E01.mkv",
                                             "Thumbs.db"]


def test_delete_files_falls_back_to_permanent_when_trash_refuses(tmp_path, monkeypatch):
    # У сетевого тома Корзины нет: send2trash кидает OSError, и файл должен
    # уйти обычным удалением — иначе кнопка не работает именно там, где нужна.
    def no_trash(path):
        raise OSError("Корзина в этом томе отсутствует.")

    monkeypatch.setattr(library, "_trash_func", lambda: no_trash)
    victim = touch(tmp_path / "Thumbs.db", b"x")
    results = library.delete_files([victim])

    assert [(r.ok, r.trashed) for r in results] == [(True, False)]
    assert not victim.exists()


def test_delete_files_reports_failures(tmp_path, monkeypatch):
    monkeypatch.setattr(library, "_trash_func", lambda: None)
    missing = tmp_path / "нет-такого.db"
    results = library.delete_files([missing], to_trash=False)
    assert results[0].ok is False and results[0].error


def _no_trash(path):
    raise OSError("Корзина в этом томе отсутствует.")


def test_junk_is_deleted_outright_when_volume_has_no_trash(tmp_path, monkeypatch):
    # Регрессия с живых данных: Thumbs.db на NAS остался лежать, а прогон
    # отчитался об ошибке. Галка «удалять мусор» — это уже принятое решение,
    # так что при отсутствии Корзины файл удаляется насовсем, как и в Finder.
    monkeypatch.setattr(library, "_trash_func", lambda: _no_trash)
    src = tmp_path / "movies" / "Deadpool.2024"
    touch(src / "movie.mkv", b"v")
    touch(src / "Thumbs.db", b"t")

    plan = library.build_movie_plan(src, movie_info(), make_settings())
    results = library.apply_plan(plan, delete_junk=True)

    assert all(r.ok for r in results), [r.error for r in results if not r.ok]
    assert not (src / "Thumbs.db").exists()
    extras = tmp_path / "movies" / "Deadpool & Wolverine (2024)" / "Extras"
    assert not extras.exists()
    junk = [r for r in results if r.row.what == "junk"][0]
    assert junk.disposal == library.DISPOSE_DELETE
    assert "нет Корзины" in junk.row.note


def test_junk_folder_is_deleted_whole_without_trash(tmp_path, monkeypatch):
    # Мусором бывает и папка целиком («Screens» из раздачи) — unlink её не возьмёт.
    monkeypatch.setattr(library, "_trash_func", lambda: _no_trash)
    src = tmp_path / "movies" / "Deadpool.2024"
    touch(src / "movie.mkv", b"v")
    touch(src / "Screens" / "01.png", b"s")

    plan = library.build_movie_plan(src, movie_info(), make_settings())
    library.apply_plan(plan, delete_junk=True)

    assert not (src / "Screens").exists()


def test_junk_goes_to_trash_when_the_volume_has_one(tmp_path, monkeypatch):
    # На обычном диске ничего не меняется: мусор уходит в Корзину, а не насовсем.
    trashed = []
    monkeypatch.setattr(library, "_trash_func", lambda: trashed.append)
    src = tmp_path / "movies" / "Deadpool.2024"
    touch(src / "movie.mkv", b"v")
    touch(src / "Thumbs.db", b"t")

    plan = library.build_movie_plan(src, movie_info(), make_settings())
    results = library.apply_plan(plan, delete_junk=True)

    assert [Path(p).name for p in trashed] == ["Thumbs.db"]
    junk = [r for r in results if r.row.what == "junk"][0]
    assert junk.disposal == library.DISPOSE_TRASH


def test_prune_empty_dirs_removes_only_what_emptied(tmp_path):
    # Ровно случай с NAS: в папке от старого имени остался один Thumbs.db,
    # и пока он лежал, папка не удалялась.
    movies = tmp_path / "movies"
    old = movies / "The Taming of the Scoundrel (1980)"
    junk = touch(old / "Thumbs.db")
    kept = touch(movies / "Deadpool (2024)" / "Thumbs.db")
    touch(movies / "Deadpool (2024)" / "Deadpool (2024).mkv")

    junk.unlink()
    kept.unlink()
    removed = library.prune_empty_dirs([junk, kept], keep=[movies])

    assert removed == [old]
    assert not old.exists()
    assert (movies / "Deadpool (2024)").is_dir()      # там осталось видео


def test_prune_empty_dirs_never_removes_a_library_root(tmp_path):
    movies = tmp_path / "movies"
    junk = touch(movies / ".DS_Store")
    junk.unlink()
    assert library.prune_empty_dirs([junk], keep=[movies]) == []
    assert movies.is_dir()


def test_cleanup_removes_folder_left_with_only_a_ds_store(tmp_path):
    # Регрессия с живых данных: Finder роняет .DS_Store в каждую открытую папку,
    # и папка от старого имени тайтла оставалась висеть после переименования.
    movies = tmp_path / "movies"
    src = movies / "Martin Lawrence You So Crazy (1994)"
    touch(src / "Martin Lawrence You So Crazy (1994).avi", b"v")
    touch(src / ".DS_Store", b"d")

    info = movie_info("Martin Lawrence - You So Crazy", 1994)
    plan = library.build_movie_plan(src, info, make_settings())
    library.apply_plan(plan)

    assert not src.exists()
    assert (movies / "Martin Lawrence - You So Crazy (1994)" /
            "Martin Lawrence - You So Crazy (1994).avi").read_bytes() == b"v"


def test_cleanup_keeps_a_folder_that_still_holds_something(tmp_path):
    # С мусора сняли галку — он остаётся на месте, и папку удалять нельзя,
    # даже если кроме него там один только .DS_Store.
    src = tmp_path / "tv" / "Show.S01"
    touch(src / "Show.S01E01.mkv", b"v")
    touch(src / "keep.txt", b"keep")
    touch(src / ".DS_Store", b"d")

    plan = library.build_tv_plan(src, show_info("Show", 2020, [(1, 1, "Pilot")]),
                                 make_settings())
    for row in plan.rows:
        if row.what == "junk":
            row.selected = False
    library.apply_plan(plan)

    assert (src / "keep.txt").read_bytes() == b"keep"
    assert src.is_dir() and (src / ".DS_Store").exists()


# --------------------- старый комплект tinyMediaManager у фильма --

def _tmm_movie(folder, stem="Old Name (1994)", with_title_nfo=True):
    """Фильм, как его оставил tinyMediaManager: комплект в папке и дубли рядом."""
    touch(folder / f"{stem}.avi", b"v")
    touch(folder / f"{stem}.nfo", b"<movie/>")
    touch(folder / f"{stem}-fanart.jpg", b"f")
    touch(folder / f"{stem}-thumb.jpg", b"t")
    touch(folder / f"{stem}-poster.jpg", b"p")
    touch(folder / f"{stem}.ru.srt", b"s")
    touch(folder / f"{stem}.edl", b"e")
    if with_title_nfo:
        touch(folder / "movie.nfo", b"<movie/>")
    touch(folder / "poster.jpg", b"P")
    return folder


def test_movie_tmm_duplicates_go_to_junk(tmp_path):
    # Регрессия с живых данных «Martin Lawrence You So Crazy»: рядом с видео
    # лежал второй комплект от tinyMediaManager, и -fanart.jpg переезжал
    # спутником, а -poster.jpg уезжал в Extras. Теперь все они мусор.
    movies = tmp_path / "movies"
    src = _tmm_movie(movies / "Old Name (1994)")
    plan = library.build_movie_plan(src, movie_info("New Name", 1994), make_settings())

    junk = {r.src.name for r in plan.rows if r.what == "junk"}
    assert junk == {"Old Name (1994).nfo", "Old Name (1994)-fanart.jpg",
                    "Old Name (1994)-thumb.jpg", "Old Name (1994)-poster.jpg"}
    # Субтитры и .edl — не дубли, они переезжают вместе с видео.
    assert dst_of(plan, ".ru.srt").name == "New Name (1994).ru.srt"
    assert dst_of(plan, ".edl").name == "New Name (1994).edl"
    # Комплект самой папки остаётся комплектом.
    assert dst_of(plan, "poster.jpg").name == "poster.jpg"


def test_movie_drops_old_nfo_even_without_movie_nfo_yet(tmp_path):
    # movie.nfo пишется в этом же прогоне, так что ждать второго незачем.
    # Отметки просмотра из старого файла metaui забирает до применения плана.
    movies = tmp_path / "movies"
    src = _tmm_movie(movies / "Old Name (1994)", with_title_nfo=False)
    plan = library.build_movie_plan(src, movie_info("New Name", 1994), make_settings())

    junk = {r.src.name for r in plan.rows if r.what == "junk"}
    assert "Old Name (1994).nfo" in junk


def test_orphan_sidecar_is_flagged_not_silently_binned(tmp_path):
    # .edl и субтитры без своего видео молча увозить в Extras нельзя: пропуск
    # заставок отвяжется незаметно.
    src = tmp_path / "tv" / "Show.S01"
    touch(src / "Show.S01E01.mkv", b"v")
    touch(src / "Старое имя серии.edl", b"e")
    touch(src / "RARBG.txt", b"x")

    plan = library.build_tv_plan(src, show_info("Show", 2020, [(1, 1, "Pilot")]),
                                 make_settings())
    notes = {r.src.name: r.note for r in plan.rows if r.what == "junk"}

    assert "спутник без своего видео" in notes["Старое имя серии.edl"]
    assert notes["RARBG.txt"] == ""


def test_episode_nfo_and_thumb_are_not_duplicates(tmp_path):
    # У серий эти имена единственно верные — правило фильма их не касается.
    tv = tmp_path / "tv"
    src = tv / "Show.S01"
    touch(src / "Show.S01E01.mkv", b"v")
    touch(src / "Show.S01E01.nfo", b"<episodedetails/>")
    touch(src / "Show.S01E01-thumb.jpg", b"t")

    plan = library.build_tv_plan(src, show_info("Show", 2020, [(1, 1, "Pilot")]),
                                 make_settings())

    assert [r for r in plan.rows if r.what == "junk"] == []
    assert dst_of(plan, ".nfo").name == "Show - S01E01 - Pilot.nfo"
    assert dst_of(plan, "-thumb.jpg").name == "Show - S01E01 - Pilot-thumb.jpg"


def test_delete_falls_back_to_rename_when_unlink_is_refused(tmp_path, monkeypatch):
    # Живой случай на SMB-шаре: .DS_Store, открытый Finder, не удалялся с
    # «нет такого файла», хотя stat его видел. Переименование проходило.
    victim = touch(tmp_path / ".DS_Store", b"d")
    real_unlink = Path.unlink
    refused = []

    def stubborn(self, *a, **kw):
        if self.name == ".DS_Store":
            refused.append(self)
            raise OSError(2, "No such file or directory")
        return real_unlink(self, *a, **kw)

    monkeypatch.setattr(Path, "unlink", stubborn)
    library._delete(victim)

    assert refused, "подмена не сработала — тест ничего не проверил"
    assert not victim.exists()
    assert list(tmp_path.iterdir()) == []      # временное имя за собой не оставили


def test_art_in_extras_stays_in_extras(tmp_path):
    # Прежний постер, убранный в Extras при замене, лежит там под своим именем
    # poster.jpg. План не должен тащить его в корень — на место нового постера.
    settings = metaconf.Settings()
    show = tmp_path / "Archer (2009)"
    (show / "Season 01").mkdir(parents=True)
    (show / "Season 01" / "Archer - S01E01 - Mole Hunt.mkv").write_bytes(b"x")
    (show / "poster.jpg").write_bytes(b"new")
    (show / settings.extras_folder).mkdir()
    (show / settings.extras_folder / "poster.jpg").write_bytes(b"old")
    info = MediaInfo(kind=library.TV, tmdb_id=1, title="Арчер", title_en="Archer",
                     original_title="Archer", original_language="en", year=2009,
                     name_language=metaconf.NAME_EN)
    info.episodes[(1, 1)] = EpisodeInfo(1, 1, title="Охота на крота", title_en="Mole Hunt")
    plan = library.build_plan(show, library.TV, info, settings)
    dst = {r.src: r.dst for r in plan.rows if r.src is not None}
    assert dst[show / "poster.jpg"] == show / "poster.jpg"
    assert dst[show / "Extras" / "poster.jpg"] == show / "Extras" / "poster.jpg"
    assert not plan.conflicts() and not plan.changed()


def test_release_special_numbering():
    assert library.release_special("[Snow-Raws] High School DxD SP - 01 [BDRip].mkv") == ("sp", 1)
    assert library.release_special("High School DxD OVA - 02 (BDRip 1920x1080).mkv") == ("ova", 2)
    assert library.release_special("Show.S01.SP03.mkv") == ("sp", 3)
    assert library.release_special("Show [Special 04].mkv") == ("sp", 4)
    assert library.release_special("Show OAD 1.mkv") == ("ova", 1)
    # Обычные серии и явный номер TMDb - не спецвыпуски раздачи.
    for name in ("Spy x Family - 01.mkv", "Show - S00E05 - OVA 2.mkv", "Show - 01.mkv",
                 "Show ONA - 01.mkv"):
        assert library.release_special(name) is None, name
    # Номер раздачи - спецвыпуск, а не серия 01 первого сезона.
    assert library.parse_episodes("[Snow-Raws] High School DxD SP - 01 [BDRip].mkv") == (0, [1])
    assert library.parse_episodes("[Snow-Raws] High School DxD - 01 [BDRip].mkv") == (None, [1])


def test_tv_plan_release_specials_not_named_by_their_own_number(tmp_path):
    raw = tmp_path / "tv" / "[Snow-Raws] High School DxD [BDRip]"
    for name in ("- 01", "- 02", "SP - 01", "SP - 02"):
        touch(raw / f"[Snow-Raws] High School DxD {name} [BDRip].mkv")
    info = show_info("High School DxD", 2012, [(1, 1, "One"), (1, 2, "Two"),
                                               (0, 1, "Before"), (0, 2, "Sunbathing")])
    plan = library.build_tv_plan(raw, info, make_settings())
    # Конфликта имён с сериями больше нет: SP без сопоставления - «задать вручную».
    assert not plan.conflicts()
    sp = [r for r in plan.rows if "SP" in r.src.name]
    assert all(r.status == library.S_NOEP and "вручную" in r.note for r in sp)
    assert dst_of(plan, "- 01 [").name == "High School DxD - S01E01 - One.mkv"
    # Сопоставленный (packs.release_specials) приходит в overrides.
    sp1 = next(r.src for r in sp if "SP - 01" in r.src.name)
    plan = library.build_tv_plan(raw, info, make_settings(), overrides={sp1: (0, [2])})
    assert dst_of(plan, "SP - 01").relative_to(plan.root).as_posix() == \
        "Specials/High School DxD - S00E02 - Sunbathing.mkv"


def _renames(root, *pairs):
    return library.Plan(kind=library.TV, root=root, rows=[
        library.Row(root / a, root / b, library.A_RENAME, "", "video") for a, b in pairs])


def test_cancel_in_the_middle_of_a_chain_leaves_no_hidden_files(tmp_path):
    """E00→E01→…→E05: где ни отмени, каждая серия — под своим прежним или новым именем."""
    names = [f"E{n:02}.mkv" for n in range(6)]
    for after in range(1, 6):
        root = tmp_path / str(after)
        for n in names[:5]:
            touch(root / n, n.encode())
        calls = []
        out = library.apply_plan(_renames(root, *zip(names, names[1:])),
                                 stop=lambda: calls.append(1) or len(calls) > after)
        left = {p.name: p.read_bytes().decode() for p in root.iterdir()}
        assert sorted(left.values()) == names[:5] and all(r.ok for r in out)
        assert all(name in (was, names[names.index(was) + 1]) for name, was in left.items()), left


def _ring(root, names=("A.mkv", "B.mkv", "C.mkv")):
    for n in names:
        touch(root / n, n.encode())
    return _renames(root, *zip(names, (*names[1:], names[0])))


def test_ring_of_names_is_not_interrupted_by_cancel(tmp_path):
    calls = []
    out = library.apply_plan(_ring(tmp_path), stop=lambda: calls.append(1) or len(calls) > 1)
    assert [r.ok for r in out] == [True] * 3
    assert {p.name: p.read_bytes().decode() for p in tmp_path.iterdir()} == {
        "B.mkv": "A.mkv", "C.mkv": "B.mkv", "A.mkv": "C.mkv"}


def test_ring_that_fails_returns_as_it_was(tmp_path, monkeypatch):
    plan, real = _ring(tmp_path), library._move

    def move(src, dst):
        if src.name == "B.mkv" and dst.name == "C.mkv":
            raise OSError("занят")
        real(src, dst)

    monkeypatch.setattr(library, "_move", move)
    out = library.apply_plan(plan)
    assert [r.ok for r in out] == [False] * 3 and "занят" in out[0].error
    assert {p.name: p.read_bytes().decode() for p in tmp_path.iterdir()} == {
        n: n for n in ("A.mkv", "B.mkv", "C.mkv")}


def test_place_that_qbittorrent_did_not_free_is_not_taken(tmp_path):
    for n in ("E00.mkv", "E01.mkv"):
        touch(tmp_path / n, n.encode())

    class Files:
        def owns(self, path):
            return path is not None

        def moves(self, a, b):
            return [(a, b)]

        def rename(self, a, b):
            pass                                    # так и не переложил

        def wait(self, stop=None):
            return [tmp_path / "E02.mkv"]

    out = library.apply_plan(_renames(tmp_path, ("E00.mkv", "E01.mkv"), ("E01.mkv", "E02.mkv")),
                             files=Files())
    assert [r.ok for r in out] == [False, False]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["E00.mkv", "E01.mkv"]


def test_long_chain_is_renamed_whole(tmp_path):
    names = [f"E{n:02}.mkv" for n in range(5)]
    for n in names[:4]:
        touch(tmp_path / n, n.encode())
    out = library.apply_plan(_renames(tmp_path, *zip(names, names[1:])))
    assert all(r.ok for r in out)
    assert [(tmp_path / n).read_bytes().decode() for n in names[1:]] == names[:4]


def test_chain_through_qbittorrent_waits_for_the_first_renames(tmp_path):
    """qBittorrent переименовывает не сразу: до `wait` прежние имена ещё заняты."""
    for n in ("E00.mkv", "E01.mkv"):
        touch(tmp_path / n, n.encode())

    class Files:
        def __init__(self):
            self.queue = []

        def owns(self, path):
            return path is not None

        def moves(self, a, b):
            return [(a, b)]

        def rename(self, a, b):
            self.queue.append((a, b))

        def wait(self, stop=None):
            for a, b in self.queue:
                a.rename(b)
            self.queue = []
            return []

    out = library.apply_plan(_renames(tmp_path, ("E00.mkv", "E01.mkv"), ("E01.mkv", "E02.mkv")),
                             files=Files())
    assert all(r.ok for r in out), [r.error for r in out]
    assert {p.name: p.read_bytes().decode() for p in tmp_path.iterdir()} == {
        "E01.mkv": "E00.mkv", "E02.mkv": "E01.mkv"}


def test_name_differing_by_case_may_be_another_file(tmp_path, monkeypatch):
    """На диске Linux «film.mkv» и «Film.mkv» — два файла: второй нельзя затереть."""
    src, dst = touch(tmp_path / "film.mkv", b"1"), tmp_path / "Film.mkv"
    monkeypatch.setattr(library.Path, "exists", lambda self: True)
    monkeypatch.setattr(library.os.path, "samefile", lambda a, b: False)
    assert library._taken(src or tmp_path / "film.mkv", dst)
    monkeypatch.setattr(library.os.path, "samefile", lambda a, b: True)
    assert not library._taken(tmp_path / "film.mkv", dst)


def test_movie_with_old_version_in_extras_is_not_a_collection(tmp_path):
    root = tmp_path / "movies" / "Deadpool & Wolverine (2024)"
    touch(root / "Deadpool & Wolverine (2024).mkv", b"x" * 50)
    touch(root / "Extras" / "Deadpool & Wolverine (2024).mkv", b"x" * 90)
    plan = library.build_movie_plan(root, movie_info(),
                                    make_settings(movies_roots=[str(tmp_path / "movies")]))
    assert not any(r.status == library.S_COLLECTION for r in plan.rows)
    assert [r.src.parent for r in plan.rows if r.what == "video"] == [root]
    assert not plan.changed()


class _LateFiles:
    """Раздача qBittorrent: переименования — по `wait`, а названное в `stuck` он не успевает."""

    def __init__(self, root, stuck=()):
        self.root, self.stuck, self.asked, self.queue = root, set(stuck), [], []

    def owns(self, path):
        return path is not None

    def moves(self, a, b):
        return [(a, b)]

    def rename(self, a, b):
        self.asked.append((a.name, b.name))
        self.queue.append((a, b))

    def wait(self, stop=None):
        late = [b for a, b in self.queue if (a.name, b.name) in self.stuck]
        for a, b in self.queue:
            if b not in late:
                a.rename(b)
        self.queue = []
        return late


def test_ring_through_qbittorrent(tmp_path):
    out = library.apply_plan(_ring(tmp_path, ("A.mkv", "B.mkv")), files=_LateFiles(tmp_path))
    assert [r.ok for r in out] == [True, True]
    assert {p.name: p.read_bytes().decode() for p in tmp_path.iterdir()} == {"A.mkv": "B.mkv", "B.mkv": "A.mkv"}


def test_ring_that_qbittorrent_did_not_finish_is_not_a_success(tmp_path):
    """Последний перенос не выполнен: обе строки — ошибка, и сказано, где искать файл."""
    stage = f".stage-{library.os.getpid()}-A.mkv"
    files = _LateFiles(tmp_path, stuck=[(stage, "B.mkv")])
    out = library.apply_plan(_ring(tmp_path, ("A.mkv", "B.mkv")), files=files)
    assert [r.ok for r in out] == [False, False] and stage in out[0].error


def test_no_new_renames_while_qbittorrent_has_not_done_the_old_ones(tmp_path):
    """Он переименовывает поверх молча: «A → B» не выполнено — «временное → B» затёрло бы."""
    files = _LateFiles(tmp_path, stuck=[("B.mkv", "A.mkv")])
    out = library.apply_plan(_ring(tmp_path, ("A.mkv", "B.mkv")), files=files)
    stage = f".stage-{library.os.getpid()}-A.mkv"
    assert files.asked == [("A.mkv", stage), ("B.mkv", "A.mkv")]
    assert [r.ok for r in out] == [False, False]


def test_junk_folder_that_got_a_film_is_not_deleted(tmp_path, monkeypatch):
    """План построен, папку «Промо» он счёл мусором — а потом туда положили фильм."""
    root = tmp_path / "movies" / "Deadpool & Wolverine (2024)"
    touch(root / "Deadpool & Wolverine (2024).mkv", b"x" * 50)
    touch(root / "Promo" / "cover.txt")
    plan = library.build_movie_plan(root, movie_info(),
                                    make_settings(movies_roots=[str(tmp_path / "movies")]))
    assert any(r.src == root / "Promo" for r in plan.rows)
    touch(root / "Promo" / "Another Film (2020).mkv", b"film")
    monkeypatch.setattr(library, "_trash_func", lambda: lambda path: library._delete(Path(path)))
    for delete in (True, False):
        out = library.apply_plan(plan, delete_junk=delete)
        assert any(not r.ok and "Another Film" in r.error for r in out)
        assert (root / "Promo" / "Another Film (2020).mkv").exists()
