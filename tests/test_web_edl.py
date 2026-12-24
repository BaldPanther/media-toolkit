from pathlib import Path

import pytest

import core
import edl
import paths
import pipeline
from web import server
from web.state import AppState, load_app_settings


def _file(folder: Path, name: str, duration=1400.0, tail=None):
    path = folder / name
    path.write_bytes(b"x")
    tracks = [core.Track(0, 1, 1, "video", "h264", "und", "", True, False, duration=duration),
              core.Track(1, 2, 2, "audio", "aac", "jpn", "Original", True, False,
                         duration=duration + tail if tail else None)]
    return core.MkvFile(path, tracks, duration=duration)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "config_dir", lambda: tmp_path / "cfg")
    monkeypatch.setattr(paths, "cache_dir", lambda: tmp_path / "cache")
    monkeypatch.setattr(paths, "_LEGACY_DIR", tmp_path / "legacy")
    show = tmp_path / "Show (2020)" / "Season 01"
    show.mkdir(parents=True)
    files = [_file(show, f"Show - S01E0{n} - Ep.mkv") for n in (1, 2, 3)]
    st = AppState("desktop")
    app = server.create_app(st)
    app.testing = True
    st.path = str(show.parent)
    return st, app.test_client(), show, files


def _tab(c):
    return c.get("/api/state").get_json()["tabs"]["edl"]


def _ep(st, n):
    return st.tabs["edl"].eps[n]


def test_scan_reads_existing_edl(env):
    st, c, show, files = env
    edl.write_edl(files[1].path, edl.Segment(90, 180), edl.Segment(1300, 1350))
    st.apply_scan(files)
    t = _tab(c)
    assert [r["se"] for r in t["rows"]] == ["S01E01", "S01E02", "S01E03"]
    row = t["rows"][1]
    assert row["intro"] == "1:30-3:00" and row["edl"] is True
    # Записанное видно отдельно, и пока найденного нет, с рабочим оно совпадает.
    assert row["intro_edl"] == "1:30-3:00" and row["outro_edl"] == "21:40-22:30"
    assert row["chg"] == [] and t["diff"] == "" and t["have_diff"] == 0
    assert t["rows"][0]["intro_edl"] == "-"
    # Поиска не было - рабочие тайминги просто взяты из .edl, страница красит их серым.
    assert row["kept"] == ["recap", "intro", "outro"]
    assert row["intro_tip"].splitlines() == ["взято из .edl", "1:30-3:00 · 90.0 с"]
    # Титры не доходят до конца файла — значит, конец задан руками.
    assert _ep(st, 1).outro_fixed_end is True
    assert t["outro_end_active"] is True


def _fake_detect(found):
    """detect_season, который кладёт серии заданные тайминги: {номер серии: (интро, титры)}."""
    def run(eps, fpcalc, ffmpeg, prefer_lang=None, progress=None, stop=None, **kw):
        for e in eps:
            intro, outro = found.get(e.episode, (None, None))
            e.intro = intro or e.intro           # не нашлось - прежнее остаётся
            if outro:
                e.outro, e.outro_fixed_end = outro, False
    return run


def test_detect_compared_with_written_edl(env, monkeypatch):
    """После детекта видно, чем найденное отличается от записанного .edl."""
    st, c, show, files = env
    for f in files:
        edl.write_edl(f.path, edl.Segment(90, 180), edl.Segment(1310, 1400))
    st.apply_scan(files)
    c.post("/api/edl/settings", json={"keep_first": False})
    monkeypatch.setattr(edl, "missing_tools", lambda: [])
    monkeypatch.setattr(edl, "find_fpcalc", lambda: "fpcalc")
    monkeypatch.setattr(edl, "find_ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(edl, "detect_season", _fake_detect({
        1: (edl.Segment(90.4, 180.3), None),                     # меньше секунды - то же самое
        2: (edl.Segment(92.0, 182.0), edl.Segment(1300, 1395)),  # и интро, и титры другие
        3: (None, None),                                         # не нашлось - осталось записанное
    }))
    c.post("/api/edl/detect", json={"scope": "all"})
    assert st.jobs.wait() and st.jobs.last.status == "done", st.jobs.last.error
    assert "Отличается от .edl: интро у 1, титры у 1 (жёлтым)." in st.jobs.last.summary
    t = _tab(c)
    assert [r["chg"] for r in t["rows"]] == [[], ["intro", "outro"], []]
    # Найденное - белым, даже совпав с .edl; не нашлось - осталось записанное, серым.
    assert [r["kept"] for r in t["rows"]] == [["recap", "outro"], ["recap"], ["recap", "intro", "outro"]]
    assert t["diff"] == "Отличается от .edl: интро у 1, титры у 1" and t["have_diff"] == 1
    row = t["rows"][1]
    assert row["intro"] == "1:32-3:02" and row["intro_edl"] == "1:30-3:00"
    assert row["intro_tip"].splitlines() == ["в .edl 1:30-3:00, найдено 1:32-3:02",
                                             "1:32-3:02 · 90.0 с"]
    # Титры тянутся до конца файла - сравнивается то, что запишется.
    assert row["outro_tip"].startswith("в .edl 21:50-23:20, найдено 21:40-23:20")
    # Пропало у найденного то, что в .edl есть, - тоже отличие.
    c.post("/api/edl/manual", json={"op": "clear_intro", "scope": "sel", "selected": [str(files[0].path)]})
    assert _tab(c)["rows"][0]["intro_tip"] == "в .edl 1:30-3:00, теперь нет"
    assert _tab(c)["diff_by"] == {"recap": 0, "intro": 2, "outro": 1}
    # «Вернуть из .edl: титры» - только титры, интро остаётся найденным.
    c.post("/api/edl/manual", json={"op": "from_file_outro", "scope": "sel", "selected": [str(files[1].path)]})
    assert _tab(c)["rows"][1]["chg"] == ["intro"]
    assert _tab(c)["rows"][1]["kept"] == ["recap", "outro"]
    res = c.post("/api/edl/manual", json={"op": "from_file_outro", "scope": "sel",
                                          "selected": [str(files[1].path)]}).get_json()
    assert res["message"]["text"] == "У этих серий титры не отличаются от записанного в .edl."
    # «Вернуть из .edl: всё» по «Применять к»: записанное - обратно в рабочие.
    c.post("/api/edl/manual", json={"op": "from_file", "scope": "sel", "selected": [str(files[1].path)]})
    t = _tab(c)
    assert [r["chg"] for r in t["rows"]] == [["intro"], [], []]
    assert _ep(st, 1).intro == edl.Segment(90, 180) and _ep(st, 1).outro_fixed_end is False
    assert t["rows"][1]["kept"] == ["recap", "intro", "outro"]         # снова взято из .edl
    # Окно правки: поменяли интро - белым только оно, титры остаются серыми.
    got = c.post("/api/edl/episode/get", json={"path": str(files[2].path)}).get_json()
    c.post("/api/edl/episode", json={**got, "path": str(files[2].path), "is": "1:31", "ie": "3:01"})
    assert _tab(c)["rows"][2]["kept"] == ["recap", "outro"]
    res = c.post("/api/edl/manual", json={"op": "from_file", "scope": "sel",
                                          "selected": [str(files[2].path)]}).get_json()
    assert res["message"]["title"] == "Нечего возвращать"
    c.post("/api/edl/manual", json={"op": "from_file", "scope": "all"})
    assert _tab(c)["have_diff"] == 0


def test_edl_read_without_double_padding(env):
    """В .edl границы уже с отступами - прочитанные не сдвигаются ими второй раз."""
    st, c, show, files = env
    c.post("/api/edl/settings", json={"keep_first": False, "outro_to_end": False,
                                      "pad": {"intro_start": "-1", "intro_end": "2", "outro_end": "-3"}})
    edl.write_edl(files[1].path, edl.Segment(89, 182), edl.Segment(1300, 1350))
    st.apply_scan(files)
    assert _ep(st, 1).intro == edl.Segment(90, 180) and _ep(st, 1).outro == edl.Segment(1300, 1353)
    row = _tab(c)["rows"][1]
    assert row["intro"] == "1:29-3:02" and row["outro"] == "21:40-22:30" and row["chg"] == []
    # Отступ поменяли - запишется уже не то, что в файле.
    c.post("/api/edl/settings", json={"pad": {"intro_start": "-3"}})
    assert _tab(c)["rows"][1]["chg"] == ["intro"]


def test_write_and_delete_refresh_written(env, monkeypatch):
    st, c, show, files = env
    edl.write_edl(files[0].path, edl.Segment(90, 180), None)
    st.apply_scan(files)
    c.post("/api/edl/settings", json={"keep_first": False})
    c.post("/api/edl/manual", json={"op": "intro", "values": {"intro_start": "1:00", "intro_end": "2:30"},
                                    "scope": "all"})
    assert _tab(c)["rows"][0]["chg"] == ["intro"]
    c.post("/api/edl/write", json={"scope": "all", "answers": {"go": True}})
    assert st.jobs.wait() and st.jobs.last.status == "done", st.jobs.last.error
    t = _tab(c)
    assert t["rows"][0]["intro_edl"] == "1:00-2:30" and t["have_diff"] == 0
    c.post("/api/edl/delete", json={"scope": "all", "answers": {"go": True}})
    t = _tab(c)
    assert [r["intro_edl"] for r in t["rows"]] == ["-", "-", "-"] and t["have_diff"] == 0


def test_manual_ops_follow_scope(env):
    st, c, show, files = env
    st.apply_scan(files)
    sel = [str(files[2].path)]
    c.post("/api/edl/manual", json={"op": "intro", "values": {"intro_start": "1:30", "intro_end": "3:00"},
                                    "scope": "sel", "selected": sel})
    assert [e.intro for e in st.tabs["edl"].eps] == [None, None, edl.Segment(90, 180)]
    c.post("/api/edl/manual", json={"op": "outro_last", "values": {"outro_last": "60"}, "scope": "all"})
    assert all(e.outro == edl.Segment(1340, 1400) for e in st.tabs["edl"].eps)
    c.post("/api/edl/manual", json={"op": "intro_dur", "values": {"intro_dur": "30"}, "scope": "all"})
    assert _ep(st, 2).intro == edl.Segment(90, 120)
    res = c.post("/api/edl/manual", json={"op": "recap", "values": {}, "scope": "sel", "selected": []})
    assert res.get_json()["message"]["title"] == "Нет выделения"
    ask = c.post("/api/edl/manual", json={"op": "clear_all", "scope": "all"}).get_json()
    assert ask["ask"]["id"] == "clear"
    c.post("/api/edl/manual", json={"op": "clear_all", "scope": "all", "answers": {"clear": True}})
    assert all(e.intro is None and e.outro is None for e in st.tabs["edl"].eps)


def test_calc_outro_last_uses_selected_episode(env):
    st, c, show, files = env
    files[1] = _file(show, "Show - S01E02 - Ep.mkv", duration=1500.0)
    st.apply_scan(files)
    res = c.post("/api/edl/manual", json={"op": "calc_outro_last",
                                          "values": {"outro_from_start": "24:00"},
                                          "selected": [str(files[1].path)]}).get_json()
    assert res["outro_last"] == "60"
    assert "25:00 − 24:00" in res["calc"]


def test_episode_edit_semantics(env):
    st, c, show, files = env
    st.apply_scan(files)
    path = str(files[0].path)
    got = c.post("/api/edl/episode/get", json={"path": path}).get_json()
    assert got["is"] == "" and got["duration"] == 1400.0
    # Конец интро пуст — берётся «начало + длительность» из «Задать вручную».
    c.post("/api/edl/episode", json={"path": path, "is": "1:00", "ie": "", "os": "22:00",
                                     "oe": "23:00", "rc": "0:10", "intro_dur": "45"})
    ep = _ep(st, 0)
    assert ep.intro == edl.Segment(60, 105)
    assert ep.outro == edl.Segment(1320, 1380) and ep.outro_fixed_end is True
    assert ep.recap == edl.Segment(0, 10)
    c.post("/api/edl/episode", json={"path": path, "is": "1:00", "ie": "1:30", "os": "22:00", "oe": ""})
    assert ep.outro == edl.Segment(1320, 1400) and ep.outro_fixed_end is False


def test_settings_persist(env):
    st, c, show, files = env
    c.post("/api/edl/settings", json={"keep_first": False, "pad": {"intro_end": "-2"},
                                      "window": {"outro": "300"}})
    saved = load_app_settings()["edl"]
    assert saved["keep_first"] is False
    assert saved["pad"]["intro_end"] == "-2"
    assert saved["window"]["outro"] == "300"
    fresh = AppState("desktop")
    server.create_app(fresh)
    assert fresh.tabs["edl"].pad["intro_end"] == "-2"


def test_sort_toggles_direction(env):
    st, c, show, files = env
    st.apply_scan(files)
    c.post("/api/edl/sort", json={"col": "se"})
    assert _tab(c)["sort"] == ["se", False]
    c.post("/api/edl/sort", json={"col": "se"})
    t = _tab(c)
    assert t["sort"] == ["se", True]
    assert [r["se"] for r in t["rows"]] == ["S01E03", "S01E02", "S01E01"]


def test_detect_runs_by_season(env, monkeypatch):
    st, c, show, files = env
    st.apply_scan(files)
    monkeypatch.setattr(edl, "missing_tools", lambda: [])
    monkeypatch.setattr(edl, "find_fpcalc", lambda: "fpcalc")
    monkeypatch.setattr(edl, "find_ffmpeg", lambda: "ffmpeg")
    seen = {}

    def fake_detect(eps, fpcalc, ffmpeg, prefer_lang=None, progress=None, stop=None, **kw):
        seen["n"] = len(eps)
        seen["video"] = kw["video"]
        for e in eps:
            e.intro = edl.Segment(60.04, 150.05)
            progress(0.5, f"звук начала: {e.path.name}")
        eps[1].check, eps[1].note = True, "титры: не найдено"
        kw["stats"].update(bounds=6, exact=5)

    monkeypatch.setattr(edl, "detect_season", fake_detect)
    res = c.post("/api/edl/detect", json={"scope": "sel", "selected": [str(files[0].path)]}).get_json()
    assert res["message"]["title"] == "Мало серий"
    c.post("/api/edl/detect", json={"scope": "all"})
    assert st.jobs.wait()
    assert st.jobs.last.status == "done", st.jobs.last.error
    assert seen["n"] == 3
    assert seen["video"] is True                 # сверка по кадрам включена, пока её не сняли
    assert "интро 3/3" in st.jobs.last.summary
    assert "По кадрам сверено границ: 5 из 6" in st.jobs.last.summary
    assert "Посмотрите глазами: 1" in st.jobs.last.summary
    rows = _tab(c)["rows"]
    assert rows[1]["warn"] is True and rows[0]["warn"] is False
    assert rows[1]["intro"] == "1:00-2:30"                       # в таблице — целые секунды
    assert rows[1]["intro_tip"] == "1:00.04-2:30.05 · 90.0 с"    # точные — в подсказке
    # Окно правки показывает границу как есть: «Сохранить» не должно её округлить.
    got = c.post("/api/edl/episode/get", json={"path": str(files[1].path)}).get_json()
    assert got["is"] == "1:00.04" and got["ie"] == "2:30.05"
    c.post("/api/edl/episode", json={"path": str(files[1].path), "is": got["is"], "ie": got["ie"],
                                     "os": "", "oe": "", "rc": ""})
    assert _ep(st, 1).intro == edl.Segment(60.04, 150.05)
    assert _ep(st, 1).check is False                             # серию посмотрели руками
    # Сняли галку сверки по кадрам — определение идёт по одному звуку.
    c.post("/api/edl/settings", json={"video": False})
    c.post("/api/edl/detect", json={"scope": "all"})
    assert st.jobs.wait()
    assert seen["video"] is False and load_app_settings()["edl"]["video"] is False
    assert "По кадрам сверено" not in st.jobs.last.summary


def test_detect_notes_when_release_chapters_disagree(env, monkeypatch):
    """Глава «OP» релиза расходится с найденным началом интро - заметка «проверьте», не больше."""
    import chapters
    import core
    st, c, show, files = env
    for f in files:
        f.chapters = 3
    st.apply_scan(files)
    monkeypatch.setattr(edl, "missing_tools", lambda: [])
    monkeypatch.setattr(edl, "find_fpcalc", lambda: "fpcalc")
    monkeypatch.setattr(edl, "find_ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(core, "find_tool", lambda name: name)
    _ep(st, 2).intro = edl.Segment(300.0, 390.0)                 # задано раньше, поиск его не нашёл
    monkeypatch.setattr(chapters, "read_chapters", lambda path, tool: [
        (0.0, "avant"), (63.98, "OP"), (154.03, "part A")])
    monkeypatch.setattr(edl, "detect_season", _fake_detect({
        1: (edl.Segment(77.79, 154.03), None),                   # на 14 с позже главы
        2: (edl.Segment(64.4, 154.03), None)}))                  # в пределах 2 с - то же самое
    c.post("/api/edl/detect", json={"scope": "all"})
    assert st.jobs.wait() and st.jobs.last.status == "done", st.jobs.last.error
    rows = _tab(c)["rows"]
    assert rows[0]["note"] == "интро: в главах файла начало 1:04, найдено 1:18 - проверьте"
    assert [r["warn"] for r in rows] == [True, False, False]
    assert rows[1]["note"] == "" and rows[2]["note"] == ""
    assert _ep(st, 0).intro == edl.Segment(77.79, 154.03)        # найденное главами не подменяется
    assert "Посмотрите глазами: 1" in st.jobs.last.summary
    # Нет mkvextract - поиск работает как раньше, без сверки с главами.
    monkeypatch.setattr(core, "find_tool", lambda name: None)
    c.post("/api/edl/detect", json={"scope": "all"})
    assert st.jobs.wait() and st.jobs.last.status == "done", st.jobs.last.error
    assert _tab(c)["rows"][0]["note"] == ""


def test_lengths_line_shows_what_will_be_skipped(env):
    """Над таблицей — длина пропуска: одна ли она у серий и что с ней делают отступы."""
    from web.tab_edl import typical_lengths
    assert typical_lengths([89.96, 90.05, 90.01, 91.0]) == [
        {"time": "1:30 (90 с)", "count": "3 серии"}, {"time": "1:31 (91 с)", "count": "1 серия"}]
    assert typical_lengths([105.2] * 21) == [{"time": "1:45 (105 с)", "count": "21 серия"}]
    assert typical_lengths([]) == []
    st, c, show, files = env
    st.apply_scan(files)
    c.post("/api/edl/settings", json={"keep_first": False})
    c.post("/api/edl/manual", json={"op": "intro", "values": {"intro_start": "1:00", "intro_end": "2:30"},
                                    "scope": "all"})
    c.post("/api/edl/manual", json={"op": "outro_last", "values": {"outro_last": "105"}, "scope": "all"})
    assert _tab(c)["lengths"] == {"intro": [{"time": "1:30 (90 с)", "count": "3 серии"}],
                                  "outro": [{"time": "1:45 (105 с)", "count": "3 серии"}], "tail": ""}
    # Отступ «конец интро» −2 оставляет последние две секунды заставки — сразу у всех.
    c.post("/api/edl/settings", json={"pad": {"intro_end": "-2"}})
    assert _tab(c)["lengths"]["intro"] == [{"time": "1:28 (88 с)", "count": "3 серии"}]
    # Детект кладёт сами титры (90 с), а после них до конца файла ещё превью: длина
    # титров — их собственная, про остаток сказано отдельно.
    for ep in st.tabs["edl"].eps:
        ep.outro, ep.outro_fixed_end = edl.Segment(1295.0, 1385.0), False
    got = _tab(c)["lengths"]
    assert got["outro"] == [{"time": "1:30 (90 с)", "count": "3 серии"}]
    assert got["tail"] == "дальше до конца файла ещё около 0:15 - тоже пропускается"
    assert _tab(c)["rows"][0]["outro"] == "21:35-23:20"          # в .edl пропуск пойдёт до конца
    c.post("/api/edl/settings", json={"outro_to_end": False})
    assert _tab(c)["lengths"]["tail"] == "дальше до конца файла ещё около 0:15 - остаётся"
    assert _tab(c)["rows"][0]["outro"] == "21:35-23:05"
    # У большинства серий титры идут до самого конца файла - про остаток у одной особой
    # серии строка молчит.
    for ep in st.tabs["edl"].eps[:2]:
        ep.outro = edl.Segment(1305.0, 1400.0)
    got = _tab(c)["lengths"]
    assert [g["time"] + " - " + g["count"] for g in got["outro"]] == [
        "1:35 (95 с) - 2 серии", "1:30 (90 с) - 1 серия"] and got["tail"] == ""
    assert _tab(c)["odd"]["outro"] is None                       # титры на 5 с короче - обычное дело
    st.tabs["edl"].eps[2].outro = edl.Segment(1328.0, 1385.0)
    t = _tab(c)
    assert t["odd"]["outro"]["text"] == "E03 - 57 с" and t["rows"][2]["outro_len"] == "57 с"
    assert [r["outro_len"] for r in t["rows"][:2]] == ["", ""]


def test_episodes_of_unusual_length_are_named(env):
    """Интро у сезона 90 с, а у двух серий - нет: они названы, выделены в таблице, и для
    «Задать вручную» есть обычная длительность."""
    st, c, show, files = env
    files = files + [_file(show, f"Show - S01E0{n} - Ep.mkv") for n in (4, 5, 6)]
    st.apply_scan(files)
    c.post("/api/edl/settings", json={"keep_first": False})
    for ep, length in zip(st.tabs["edl"].eps, (90.09, 90.05, 55.0, 91.1, 90.09, 94.8)):
        ep.intro = edl.Segment(30.0, 30.0 + length)
    t = _tab(c)
    assert t["odd"]["intro"] == {"text": "E03 - 55 с, E06 - 95 с", "set": "90.09",
                                 "paths": [str(files[2].path), str(files[5].path)]}
    assert t["odd"]["outro"] is None
    assert [r["intro_len"] for r in t["rows"]] == ["90 с", "90 с", "55 с", "91 с", "90 с", "95 с"]
    assert [bool(r["odd"]) for r in t["rows"]] == [False, False, True, False, False, True]
    assert "длина 55 с, обычно в сезоне 90 с" in t["rows"][2]["intro_tip"]
    assert sum(int(g["count"].split()[0]) for g in t["lengths"]["intro"]) == 4
    # Отступ сезона меняет длину у всех разом - «другой» от него никто не становится, а в
    # «длительность» идёт длина без отступа: он ляжет сверху.
    c.post("/api/edl/settings", json={"pad": {"intro_end": "-2"}})
    t = _tab(c)
    assert t["odd"]["intro"]["text"] == "E03 - 53 с, E06 - 93 с" and t["odd"]["intro"]["set"] == "90.09"
    # Выделили, задали обычную длительность - выбиваться больше некому.
    c.post("/api/edl/manual", json={"op": "intro_dur", "values": {"intro_dur": t["odd"]["intro"]["set"]},
                                    "scope": "sel", "selected": t["odd"]["intro"]["paths"]})
    assert _tab(c)["odd"]["intro"] is None
    assert st.tabs["edl"].eps[2].intro.end == pytest.approx(120.09)


def test_usual_length_comes_from_other_seasons_when_there_is_nothing_to_compare(env):
    """Интро нашлось у двух серий сезона, обе по 55 с: что это мало, видно по .edl других сезонов."""
    st, c, show, files = env
    c.post("/api/edl/settings", json={"keep_first": False})
    for f in files[:2]:
        edl.write_edl(f.path, edl.Segment(31.0, 86.0), None)
    st.apply_scan(files)
    assert _tab(c)["odd"]["intro"] is None                      # сравнить не с чем
    near = show.parent / "Season 02"
    near.mkdir()
    for n in range(1, 6):
        edl.write_edl(near / f"Show - S02E0{n} - Ep.mkv", edl.Segment(60.0, 150.0), None)
    extras = show.parent / "Extras"
    extras.mkdir()
    edl.write_edl(extras / "Clip.mkv", edl.Segment(0.0, 5.0), None)
    st.apply_scan(files)
    t = _tab(c)
    assert t["odd"]["intro"]["text"] == "E01 - 55 с, E02 - 55 с" and t["odd"]["intro"]["set"] == "90"
    assert "обычно в сериале 90 с" in t["rows"][0]["intro_tip"]


def test_no_usual_length_means_nobody_is_odd():
    from web.tab_edl import usual_length
    assert usual_length([30.0, 45.0, 60.0, 75.0]) is None
    assert usual_length([90.0]) is None and usual_length([]) is None
    assert usual_length([90.0, 91.1, 90.1, 55.0]) == 90.1


def test_write_runs_pipeline_per_episode(env, monkeypatch):
    st, c, show, files = env
    st.apply_scan(files)
    c.post("/api/edl/manual", json={"op": "outro_last", "values": {"outro_last": "60"}, "scope": "all"})
    calls = []

    def fake_run(ep, pad, keep, to_end, **kw):
        calls.append((ep.path.name, kw["tools"], kw["propedit"]))
        return pipeline.EpisodeRun(edl=edl.edl_path(ep.path))

    monkeypatch.setattr(pipeline, "run_episode", fake_run)
    ask = c.post("/api/edl/write", json={"scope": "all"}).get_json()
    assert "Записать 3 файлов .edl" in ask["ask"]["text"]
    c.post("/api/edl/write", json={"scope": "all", "answers": {"go": True}})
    assert st.jobs.wait()
    assert st.jobs.last.status == "done", st.jobs.last.error
    assert [x[0] for x in calls] == [f.path.name for f in files]
    assert all(x[1] is None and x[2] is None for x in calls)     # хвоста нет, главы не просили
    assert st.jobs.last.summary == "Готово: .edl записано 3"


def test_write_asks_about_tail_trim(env, monkeypatch):
    st, c, show, files = env
    files[0] = _file(show, "Show - S01E01 - Ep.mkv", tail=6.0)
    st.apply_scan(files)
    assert _tab(c)["rows"][0]["tail"] == "6 с"
    import trim
    monkeypatch.setattr(trim, "find_tools", lambda: (object(), []))
    c.post("/api/edl/manual", json={"op": "outro_last", "values": {"outro_last": "60"}, "scope": "all"})
    ask = c.post("/api/edl/write", json={"scope": "all"}).get_json()
    assert "звук идёт дальше картинки (до 6 с)" in ask["ask"]["text"]


def test_tail_of_seeding_file_is_not_trimmed(env, monkeypatch):
    """Обрезка переписывает файл целиком: раздаваемому — только .edl."""
    st, c, show, files = env
    files[0] = _file(show, "Show - S01E01 - Ep.mkv", tail=6.0)
    st.apply_scan(files)
    import pipeline
    import qbit
    import trim
    monkeypatch.setattr(trim, "find_tools", lambda: (object(), []))
    torrent = qbit.Torrent("abc", "Show.S01", "tv", 1.0, show.parent, show, [
        qbit.TorrentFile(f"Season 01/{files[0].path.name}", 1, 1.0)])
    monkeypatch.setattr(qbit, "torrents_in",
                        lambda folder, settings, roots: qbit.TorrentFiles(None, [torrent]))
    c.post("/api/edl/manual", json={"op": "outro_last", "values": {"outro_last": "60"}, "scope": "all"})
    ask = c.post("/api/edl/write", json={"scope": "all"}).get_json()["ask"]
    assert "Ещё раздаются в qBittorrent (хвост не обрезается): 1" in ask["text"]
    given, real = [], pipeline.run_episode
    monkeypatch.setattr(pipeline, "run_episode",
                        lambda ep, *a, tools=None, **kw: given.append(tools) or real(ep, *a, **kw))
    c.post("/api/edl/write", json={"scope": "all", "answers": {"go": True}})
    assert st.jobs.wait() and given == [None, None, None]
    assert edl.has_external_edl(files[0].path)


def test_delete_edl(env):
    st, c, show, files = env
    edl.write_edl(files[0].path, edl.Segment(1, 20), None)
    st.apply_scan(files)
    ask = c.post("/api/edl/delete", json={"scope": "all"}).get_json()
    assert "Удалить 1 файлов .edl" in ask["ask"]["text"]
    c.post("/api/edl/delete", json={"scope": "all", "answers": {"go": True}})
    assert not edl.has_external_edl(files[0].path)


def test_frames_and_shift(env, monkeypatch):
    st, c, show, files = env
    st.apply_scan(files)
    monkeypatch.setattr(edl, "find_ffmpeg", lambda: "ffmpeg")

    def fake_grab(ffmpeg, path, times, on_frame=None, stop=None, **kw):
        for i in range(len(times)):
            on_frame(i, b"\x89PNG-fake" if i != 2 else None)

    monkeypatch.setattr(edl, "grab_frames", fake_grab)
    res = c.post("/api/edl/frames", json={"path": str(files[0].path), "center": 100, "step": 1}).get_json()
    assert len(res["times"]) == edl.FRAME_COUNT
    import time
    for _ in range(50):
        status = c.get(f"/api/edl/frames/{res['token']}").get_json()
        if status["done"]:
            break
        time.sleep(0.02)
    assert status["ready"]["2"] is False and status["ready"]["0"] is True
    png = c.get(f"/api/edl/frames/{res['token']}/0.png")
    assert png.status_code == 200 and png.data.startswith(b"\x89PNG")
    shift = c.post("/api/edl/shift", json={"bound": "ie", "delta": 3, "path": str(files[0].path)}).get_json()
    assert shift["pad"] == "3"
    assert st.tabs["edl"].pad["intro_end"] == "3"
    # Сдвиг по кадрам с шагом мельче секунды остаётся дробным.
    shift = c.post("/api/edl/shift", json={"bound": "ie", "delta": -0.4, "path": str(files[0].path)}).get_json()
    assert shift["pad"] == "2.6"


def test_cut_snaps_boundary_to_scene_change(env, monkeypatch):
    st, c, show, files = env
    st.apply_scan(files)
    monkeypatch.setattr(edl, "find_ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(edl, "nearest_cut", lambda ffmpeg, path, at: 141.141 if at < 200 else None)
    res = c.post("/api/edl/cut", json={"path": str(files[0].path), "at": 141.6}).get_json()
    assert res["text"] == "2:21.14" and round(res["delta"], 3) == -0.459
    assert c.post("/api/edl/cut", json={"path": str(files[0].path), "at": 300}).get_json()["at"] is None


def test_fmt_exact_keeps_fractions():
    from web.tab_edl import fmt_exact
    assert fmt_exact(141.141) == "2:21.14"
    assert fmt_exact(1335.0) == "22:15"
    assert fmt_exact(90.5) == "1:30.5"
    assert fmt_exact(3725.04) == "1:02:05.04"
    assert fmt_exact(59.999) == "1:00"
    assert fmt_exact(None) == ""


def test_decoded_by_tells_who_decoded_frames():
    from web.tab_edl import decoded_by
    assert decoded_by({}) == ""
    assert decoded_by({"hw_files": {"a", "b"}}) == " Кадры - на графике."
    assert decoded_by({"sw_files": {"a"}}) == " Кадры - на процессоре."
    assert decoded_by({"hw_files": {"a"}, "sw_files": {"b", "c", "d"}}) ==         " Кадры - на графике, у 3 файлов - на процессоре (формат графике не по силам)."
