from pathlib import Path

import pytest

import core
import paths
from web import server
from web.state import AppState


def _track(i, kind, lang, name, default=False):
    return core.Track(id=i, uid=100 + i, number=i + 1, type=kind, codec="x", language=lang,
                      name=name, default=default, forced=False)


def _file(name, audio_default="Original"):
    tracks = [_track(0, "video", "und", ""),
              _track(1, "audio", "rus", "LostFilm", audio_default == "LostFilm"),
              _track(2, "audio", "eng", "Original", audio_default == "Original"),
              _track(3, "subtitles", "rus", "Полные")]
    return core.MkvFile(Path("/lib/Show") / name, tracks, duration=1500.0)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "config_dir", lambda: tmp_path / "cfg")
    monkeypatch.setattr(paths, "_LEGACY_DIR", tmp_path / "legacy")
    st = AppState("desktop")
    app = server.create_app(st)
    app.testing = True
    st.path = "/lib/Show"
    return st, app.test_client()


def _tab(client):
    return client.get("/api/state").get_json()["tabs"]["tracks"]


def test_scan_result_fills_options_and_rows(env):
    st, c = env
    st.apply_scan([_file("S01E01.mkv"), _file("S01E02.mkv", "LostFilm")])
    t = _tab(c)
    assert [o["label"] for o in t["audio_options"]] == ["LostFilm [rus] - 2/2", "Original [eng] - 2/2"]
    assert t["audio_choice"] == ""
    assert [r["kind"] for r in t["rows"]] == ["nochange", "nochange"]
    assert [r["status"] for r in t["rows"]] == ["не трогаем", "не трогаем"]


def test_hi10_files_counted_for_warning(env):
    # 10-битный H.264 приставки не тянут — вкладка предупреждает, в скольких файлах.
    st, c = env
    hi10 = _file("S01E01.mkv")
    hi10.tracks[0].hi10 = True
    st.apply_scan([hi10, _file("S01E02.mkv")])
    assert _tab(c)["hi10"] == 1
    st.apply_scan([_file("S01E01.mkv")])
    assert _tab(c)["hi10"] == 0


def test_choice_changes_preview(env):
    st, c = env
    st.apply_scan([_file("S01E01.mkv"), _file("S01E02.mkv", "LostFilm")])
    lostfilm = _tab(c)["audio_options"][0]["id"]
    c.post("/api/tracks/choice", json={"audio": lostfilm, "sub": "off"})
    t = _tab(c)
    assert t["audio_choice"] == lostfilm
    assert t["sub_choice"] == "off"
    assert [r["anew"] for r in t["rows"]] == ["LostFilm", "LostFilm"]
    assert [r["kind"] for r in t["rows"]] == ["change", "ok"]     # LostFilm уже стоит
    assert [r["status"] for r in t["rows"]] == ["будет изменён", "уже верно"]
    assert t["n_change"] == 1


def test_current_default_names_every_flagged_track(env):
    """Помечены по умолчанию две дорожки — в «Аудио сейчас» обе: иначе смена выглядит
    как «LostFilm → LostFilm, будет изменён»."""
    st, c = env
    f = _file("S01E01.mkv", "LostFilm")
    for t in f.audio:
        t.default = True
    for t in f.subtitles:
        t.default = False
    st.apply_scan([f])
    c.post("/api/tracks/choice", json={"audio": _tab(c)["audio_options"][0]["id"], "sub": ""})
    [row] = _tab(c)["rows"]
    assert (row["acur"], row["anew"], row["status"]) == ("LostFilm + Original", "LostFilm", "будет изменён")
    assert row["scur"] == "-"


def test_strip_option_has_short_name_and_keeps_language(env):
    from web import tab_tracks
    assert tab_tracks.short_label("LostFilm [rus]") == "LostFilm [rus]"
    long = "Профессиональный (многоголосый закадровый) - HDRezka Studio [rus]"
    assert tab_tracks.short_label(long) == "Профессиональный (много… [rus]"
    # Ради пары знаков название не режется.
    assert tab_tracks.short_label("Дубляж - Blu-ray CEE, 5.1 [ukr]") == "Дубляж - Blu-ray CEE, 5.1 [ukr]"
    st, c = env
    f = _file("S01E01.mkv")
    f.audio[0].name = long[:-6]
    st.apply_scan([f])
    opt = next(o for o in _tab(c)["strip_options"] if o["name"] == long)
    assert opt["short"] == "Профессиональный (много… [rus]" and opt["label"].startswith(long)


def test_apply_asks_then_runs_and_rescans(env, monkeypatch):
    st, c = env
    files = [_file("S01E01.mkv"), _file("S01E02.mkv", "LostFilm")]
    st.apply_scan(files)
    monkeypatch.setattr(core, "find_tools", lambda: ("mkvmerge", "mkvpropedit"))
    applied = []

    def fake_apply(propedit, plan):
        applied.append(plan.file.path.name)
        return core.ApplyResult(plan=plan, ok=True)

    monkeypatch.setattr(core, "apply_plan", fake_apply)
    rescanned = [_file("S01E01.mkv", "LostFilm"), _file("S01E02.mkv", "LostFilm")]
    monkeypatch.setattr(core, "scan_folder", lambda folder, recursive, **kw: rescanned)

    lostfilm = _tab(c)["audio_options"][0]["id"]
    c.post("/api/tracks/choice", json={"audio": lostfilm, "sub": ""})
    ask = c.post("/api/tracks/apply", json={}).get_json()
    assert ask["ask"]["id"] == "apply"
    assert "Будет изменено файлов: 1" in ask["ask"]["text"]
    assert applied == []                                  # без ответа ничего не тронуто
    run = c.post("/api/tracks/apply", json={"answers": {"apply": True}}).get_json()
    assert run["job"]["title"] == "Применение дорожек"
    assert st.jobs.wait()
    assert applied == ["S01E01.mkv"]
    t = _tab(c)
    assert t["audio_choice"] == lostfilm                  # выбор пережил пересканирование
    assert [r["kind"] for r in t["rows"]] == ["ok", "ok"]
    assert st.jobs.last.summary == "Готово: успешно 1/1."


def test_apply_without_choice_is_a_message(env):
    st, c = env
    st.apply_scan([_file("S01E01.mkv")])
    res = c.post("/api/tracks/apply", json={}).get_json()
    assert res["message"]["title"] == "Ничего не выбрано"


def test_apply_without_scan(env):
    _, c = env
    assert c.post("/api/tracks/apply", json={}).get_json()["message"]["title"] == "Нет данных"


def test_subs_download_asks_and_reports(env, monkeypatch):
    import subs
    st, c = env
    st.apply_scan([_file("S01E01.mkv"), _file("S01E02.mkv")])
    monkeypatch.setattr(subs, "subliminal_available", lambda: "")
    monkeypatch.setattr(subs, "load_settings", lambda: subs.Settings("u", "p", "k", False))
    monkeypatch.setattr(subs, "has_external_ru", lambda p: p.name == "S01E02.mkv")
    got = {}

    def fake_download(targets, settings, progress=None, stop=None):
        got["targets"] = [p.name for p in targets]
        return [subs.SubResult(p, "downloaded", provider="opensubtitlescom") for p in targets]

    monkeypatch.setattr(subs, "download", fake_download)
    # Во всех файлах есть встроенные русские — качать нечего.
    assert c.post("/api/tracks/subs", json={}).get_json()["message"]["title"] == "Нечего качать"
    # А без галки «только где нет» — берутся все.
    ask = c.post("/api/tracks/subs", json={"only_missing": False}).get_json()
    assert "для 2 серий" in ask["ask"]["text"]
    c.post("/api/tracks/subs", json={"only_missing": False, "answers": {"go": True}})
    assert st.jobs.wait()
    assert got["targets"] == ["S01E01.mkv", "S01E02.mkv"]
    assert _tab(c)["subs_status"] == "Субтитры: скачано 2, не найдено 0, ошибок 0."


def test_apply_only_selected_files(env, monkeypatch):
    st, c = env
    files = [_file("S01E01.mkv"), _file("S01E02.mkv"), _file("S01E03.mkv")]
    st.apply_scan(files)
    monkeypatch.setattr(core, "find_tools", lambda: ("mkvmerge", "mkvpropedit"))
    applied = []
    monkeypatch.setattr(core, "apply_plan", lambda pe, plan: (applied.append(plan.file.path.name),
                                                             core.ApplyResult(plan=plan, ok=True))[1])
    monkeypatch.setattr(core, "scan_folder", lambda folder, recursive, **kw: files)
    lostfilm = _tab(c)["audio_options"][0]["id"]
    c.post("/api/tracks/choice", json={"audio": lostfilm, "sub": ""})
    body = {"scope": "sel", "selected": [str(files[1].path)]}
    ask = c.post("/api/tracks/apply", json=body).get_json()
    assert "Будет изменено файлов: 1 - по выделенным файлам." in ask["ask"]["text"]
    c.post("/api/tracks/apply", json={**body, "answers": {"apply": True}})
    assert st.jobs.wait()
    assert applied == ["S01E02.mkv"]
    empty = c.post("/api/tracks/apply", json={"scope": "sel", "selected": []}).get_json()
    assert empty["message"]["title"] == "Нет выделения"


def test_subs_only_selected_files(env, monkeypatch):
    import subs
    st, c = env
    st.apply_scan([_file("S01E01.mkv"), _file("S01E02.mkv")])
    monkeypatch.setattr(subs, "subliminal_available", lambda: "")
    monkeypatch.setattr(subs, "load_settings", lambda: subs.Settings("u", "p", "k", False))
    ask = c.post("/api/tracks/subs", json={"only_missing": False, "scope": "sel",
                                           "selected": [str(Path("/lib/Show/S01E02.mkv"))]}).get_json()
    assert "для 1 серий - по выделенным файлам?" in ask["ask"]["text"]


# ------------------------------------------------------ удаление озвучек --

def _sized(name, audio_default="Original"):
    f = _file(name, audio_default)
    for t in f.audio:
        t.size = 200 * 1024 ** 2
    return f


def _strip_id(c, label):
    return next(o["id"] for o in _tab(c)["strip_options"] if o["label"].startswith(label))


def test_strip_options_rows_and_default_guard(env):
    st, c = env
    st.apply_scan([_sized("S01E01.mkv"), _sized("S01E02.mkv", "LostFilm")])
    opts = _tab(c)["strip_options"]
    assert [(o["name"], o["files"]) for o in opts] == [("LostFilm [rus]", ""), ("Original [eng]", "")]
    assert [(o["label"], o["size"]) for o in opts] == \
        [("LostFilm [rus] - 2/2", "400 МБ"), ("Original [eng] - 2/2", "400 МБ")]
    lostfilm = _strip_id(c, "LostFilm")
    c.post("/api/tracks/strip_choice", json={"ids": [lostfilm]})
    t = _tab(c)
    assert t["strip_choice"] == [lostfilm]
    assert [(r["strip"], r["strip_kind"]) for r in t["rows"]] == [
        ("−1 · 200 МБ", "change"),
        ("⚠ удаляется озвучка по умолчанию - выберите другую в «Аудио»", "warn")]
    # Выбранная по умолчанию озвучка снимается с удаления и не отмечается снова.
    c.post("/api/tracks/choice", json={"audio": _tab(c)["audio_options"][0]["id"], "sub": ""})
    t = _tab(c)
    assert t["strip_choice"] == [] and t["strip_options"][0]["default"] is True
    c.post("/api/tracks/strip_choice", json={"ids": [lostfilm]})
    assert _tab(c)["strip_choice"] == []


def _default_marks(c):
    return {o["name"]: (o["default"], o["default_note"], o["chosen"])
            for o in _tab(c)["strip_options"]}


def test_strip_option_marks_current_default(env):
    # Озвучка, которая стоит по умолчанию во всех своих файлах, помечена (на странице —
    # оранжевая) и не отмечается на удаление, пока в «Аудио» не выбрана другая.
    st, c = env
    st.apply_scan([_sized("S01E01.mkv"), _sized("S01E02.mkv")])
    assert _default_marks(c) == {"LostFilm [rus]": (False, "", False),
                                 "Original [eng]": (True, "по умолчанию", False)}
    original, lostfilm = _strip_id(c, "Original"), _strip_id(c, "LostFilm")
    c.post("/api/tracks/strip_choice", json={"ids": [original]})
    assert _tab(c)["strip_choice"] == []
    # Выбрали в «Аудио» другую — она под защитой, прежнюю можно отметить.
    c.post("/api/tracks/choice", json={"audio": lostfilm, "sub": ""})
    assert _default_marks(c) == {"LostFilm [rus]": (True, "по умолчанию", True),
                                 "Original [eng]": (False, "", False)}
    c.post("/api/tracks/strip_choice", json={"ids": [original]})
    assert _tab(c)["strip_choice"] == [original]
    # Выбор в «Аудио» сняли — прежняя снова по умолчанию, отметка с неё снята.
    c.post("/api/tracks/choice", json={"audio": "", "sub": ""})
    t = _tab(c)
    assert t["strip_choice"] == []
    assert _default_marks(c)["Original [eng]"] == (True, "по умолчанию", False)


def test_strip_option_default_in_part_of_files(env):
    # По умолчанию только в части файлов — отметить можно (эти файлы будут пропущены),
    # пометка говорит, в скольких.
    st, c = env
    st.apply_scan([_sized("S01E01.mkv"), _sized("S01E02.mkv"), _sized("S01E03.mkv", "LostFilm")])
    assert _default_marks(c) == {"LostFilm [rus]": (False, "по умолчанию в 1 из 3", False),
                                 "Original [eng]": (False, "по умолчанию в 2 из 3", False)}
    lostfilm = _strip_id(c, "LostFilm")
    c.post("/api/tracks/strip_choice", json={"ids": [lostfilm]})
    assert _tab(c)["strip_choice"] == [lostfilm]


def _strip_env(st, monkeypatch, files, rescanned=None):
    import strip
    st.apply_scan(files)
    monkeypatch.setattr(strip, "find_tools", lambda: (strip.Tools("mkvmerge", "mkvextract"), []))
    done = []

    def fake(path, drop, tools, progress=None, cancel=None, waiting=None):
        done.append(Path(path).name)
        progress(1.0)
        return strip.StripResult(True, "удалено", saved=sum(t.size or 0 for t in drop))

    monkeypatch.setattr(strip, "strip_file_retrying", fake)
    monkeypatch.setattr(core, "scan_folder", lambda folder, recursive, **kw: rescanned or files)
    return done


def _seeding(monkeypatch, *names):
    import qbit
    torrent = qbit.Torrent("abc", "Show.S01.1080p", "tv", 1.0, Path("/lib"), Path("/lib/Show"),
                           [qbit.TorrentFile(f"Show/{n}", 1, 1.0) for n in names])
    monkeypatch.setattr(qbit, "torrents_in",
                        lambda folder, settings, roots: qbit.TorrentFiles(None, [torrent]))


def test_strip_sizes_estimated_and_unknown(env):
    # В файлах нет статистики дорожек: размер, посчитанный по битрейту, помечен «≈»;
    # а где не посчитать и так — прямо сказано, что он неизвестен.
    st, c = env
    f = _file("S01E01.mkv")
    lostfilm, original = f.audio
    lostfilm.size, lostfilm.size_estimated = 200 * 1024 ** 2, True
    st.apply_scan([f])
    opts = {o["name"]: o for o in _tab(c)["strip_options"]}
    assert (opts["LostFilm [rus]"]["size"], opts["LostFilm [rus]"]["size_unknown"]) == ("≈ 200 МБ", False)
    assert (opts["Original [eng]"]["size"], opts["Original [eng]"]["size_unknown"]) == ("", True)
    c.post("/api/tracks/strip_choice", json={"ids": [opts["LostFilm [rus]"]["id"]]})
    row = _tab(c)["rows"][0]
    assert (row["strip"], row["strip_bytes"], row["strip_approx"]) == ("−1 · ≈ 200 МБ", 200 * 1024 ** 2, True)


def test_strip_asks_then_runs_and_rescans(env, monkeypatch):
    st, c = env
    files = [_sized("S01E01.mkv"), _sized("S01E02.mkv", "LostFilm")]
    after = [_file("S01E01.mkv"), _file("S01E02.mkv", "LostFilm")]
    after[0].tracks = [t for t in after[0].tracks if t.name != "LostFilm"]
    done = _strip_env(st, monkeypatch, files, rescanned=after)
    c.post("/api/tracks/strip_choice", json={"ids": [_strip_id(c, "LostFilm")]})
    ask = c.post("/api/tracks/strip", json={}).get_json()["ask"]
    assert ask["id"] == "strip"
    assert "Удалить озвучки «LostFilm [rus]»\nиз файлов: 1." in ask["text"]
    assert "Освободится около 200 МБ." in ask["text"]
    assert "Будут пропущены файлы, где по умолчанию стоит «LostFilm [rus]»: 1 - озвучку по " \
           "умолчанию удалить нельзя. Выберите в «Аудио» другую озвучку" in ask["text"]
    assert "По умолчанию -" not in ask["text"]           # в «Аудио» ничего не выбрано
    assert done == []
    run = c.post("/api/tracks/strip", json={"answers": {"strip": True}}).get_json()
    assert run["job"]["title"] == "Удаление озвучек"
    assert st.jobs.wait()
    assert st.jobs.last.status == "done", st.jobs.last.error
    assert done == ["S01E01.mkv"]
    assert st.jobs.last.summary == "Озвучки удалены в 1/1 файлах, освобождено 200 МБ."
    # LostFilm остался только во второй серии, где он по умолчанию: удалять больше
    # неоткуда — отметка снята, озвучка помечена «по умолчанию».
    t = _tab(c)
    assert t["strip_choice"] == []
    files = {o["name"]: (o["files"], o["default"]) for o in t["strip_options"]}
    assert files == {"Original [eng]": ("", False), "LostFilm [rus]": ("1/2", True)}   # «1/2» — не во всех файлах


def test_strip_refuses_files_still_in_qbittorrent(env, monkeypatch):
    st, c = env
    done = _strip_env(st, monkeypatch, [_sized("S01E01.mkv"), _sized("S01E02.mkv")])
    c.post("/api/tracks/strip_choice", json={"ids": [_strip_id(c, "LostFilm")]})
    _seeding(monkeypatch, "S01E01.mkv", "S01E02.mkv")
    err = c.post("/api/tracks/strip", json={"answers": {"strip": True}}).get_json()["error"]
    assert err["title"] == "Файлы ещё в qBittorrent"
    assert "уберите из qBittorrent раздачу «Show.S01.1080p»" in err["text"]
    # Часть сезона в раздаче — эти серии пропускаются, остальные идут.
    _seeding(monkeypatch, "S01E02.mkv")
    ask = c.post("/api/tracks/strip", json={}).get_json()["ask"]
    assert "из файлов: 1." in ask["text"]
    assert "Ещё в раздаче qBittorrent (будут пропущены): 1" in ask["text"]
    c.post("/api/tracks/strip", json={"answers": {"strip": True}})
    assert st.jobs.wait()
    assert done == ["S01E01.mkv"]


def test_strip_asks_when_qbittorrent_silent(env, monkeypatch):
    import qbit
    st, c = env
    _strip_env(st, monkeypatch, [_sized("S01E01.mkv")])
    c.post("/api/tracks/strip_choice", json={"ids": [_strip_id(c, "LostFilm")]})

    def down(folder, settings, roots):
        raise qbit.QbitError("qBittorrent недоступен")

    monkeypatch.setattr(qbit, "torrents_in", down)
    ask = c.post("/api/tracks/strip", json={}).get_json()["ask"]
    assert ask["id"] == "qbit" and "qBittorrent недоступен" in ask["text"]
    assert c.post("/api/tracks/strip", json={"answers": {"qbit": True}}).get_json()["ask"]["id"] == "strip"


def test_strip_nothing_chosen_or_nothing_to_do(env, monkeypatch):
    st, c = env
    _strip_env(st, monkeypatch, [_sized("S01E01.mkv"), _sized("S01E02.mkv", "LostFilm")])
    assert c.post("/api/tracks/strip", json={}).get_json()["message"]["title"] == "Ничего не отмечено"
    c.post("/api/tracks/strip_choice", json={"ids": [_strip_id(c, "Original")]})
    # В выделенной серии Original стоит по умолчанию — объясняем, что сделать сначала.
    only_first = {"scope": "sel", "selected": [str(Path("/lib/Show/S01E01.mkv"))]}
    msg = c.post("/api/tracks/strip", json=only_first).get_json()["message"]
    assert msg["title"] == "Озвучку по умолчанию удалить нельзя"
    assert msg["text"] == ("В этих файлах по умолчанию стоит «Original [eng]». Выберите в «Аудио» "
                           "другую озвучку, которая есть в этих файлах, - «Удалить отмеченные "
                           "озвучки» поставит её по умолчанию тем же проходом.")
    # Отмечены обе озвучки — в файле не осталось бы ни одной.
    c.post("/api/tracks/strip_choice", json={"ids": [_strip_id(c, "Original"), _strip_id(c, "LostFilm")]})
    msg = c.post("/api/tracks/strip", json={}).get_json()["message"]
    assert msg["title"] == "Нечего удалять"
    assert msg["text"] == "В этих файлах удалились бы все озвучки - хотя бы одна должна остаться."


def test_strip_sets_chosen_default_in_same_pass(env, monkeypatch):
    """В «Аудио» выбран LostFilm, отмечен Original — прежний по умолчанию в первой
    серии: «Удалить» сначала ставит LostFilm (mkvpropedit), потом удаляет Original."""
    import strip
    st, c = env
    files = [_sized("S01E01.mkv"), _sized("S01E02.mkv", "LostFilm")]
    done = _strip_env(st, monkeypatch, files)
    monkeypatch.setattr(core, "find_tool", lambda name: name)
    order = []

    def fake_apply(propedit, plan):
        order.append(("default", plan.file.path.name, plan.audio_target.name))
        return core.ApplyResult(plan=plan, ok=True)

    monkeypatch.setattr(core, "apply_plan", fake_apply)
    fake_strip = strip.strip_file_retrying

    def logged_strip(path, drop, *a, **kw):
        order.append(("strip", Path(path).name))
        return fake_strip(path, drop, *a, **kw)

    monkeypatch.setattr(strip, "strip_file_retrying", logged_strip)
    c.post("/api/tracks/choice", json={"audio": _tab(c)["audio_options"][0]["id"], "sub": ""})
    c.post("/api/tracks/strip_choice", json={"ids": [_strip_id(c, "Original")]})
    t = _tab(c)
    assert [r["strip_kind"] for r in t["rows"]] == ["change", "change"]   # не предупреждение
    ask = c.post("/api/tracks/strip", json={}).get_json()["ask"]
    assert "из файлов: 2." in ask["text"]
    assert "По умолчанию - озвучка «LostFilm [rus]» (файлов: 1)." in ask["text"]
    c.post("/api/tracks/strip", json={"answers": {"strip": True}})
    assert st.jobs.wait()
    assert st.jobs.last.status == "done", st.jobs.last.error
    assert order == [("default", "S01E01.mkv", "LostFilm"), ("strip", "S01E01.mkv"),
                     ("strip", "S01E02.mkv")]
    assert done == ["S01E01.mkv", "S01E02.mkv"]
    assert st.jobs.last.summary == ("Озвучки удалены в 2/2 файлах, освобождено 400 МБ. "
                                    "Дорожки по умолчанию: 1/1.")


def test_strip_keeps_file_when_default_not_set(env, monkeypatch):
    """mkvpropedit не смог поставить новую по умолчанию — прежнюю не удаляем."""
    st, c = env
    files = [_sized("S01E01.mkv"), _sized("S01E02.mkv", "LostFilm")]
    done = _strip_env(st, monkeypatch, files)
    monkeypatch.setattr(core, "find_tool", lambda name: name)
    monkeypatch.setattr(core, "apply_plan",
                        lambda propedit, plan: core.ApplyResult(plan=plan, ok=False, output="занят"))
    c.post("/api/tracks/choice", json={"audio": _tab(c)["audio_options"][0]["id"], "sub": ""})
    c.post("/api/tracks/strip_choice", json={"ids": [_strip_id(c, "Original")]})
    c.post("/api/tracks/strip", json={"answers": {"strip": True}})
    assert st.jobs.wait()
    assert done == ["S01E02.mkv"]
    log = " | ".join(line["text"] for line in st.log.since(0))
    assert "S01E01.mkv: озвучка по умолчанию не сменилась - удаление пропущено" in log


# ----------------------------------------------------- отдельные дорожки --

def _mux_env(tmp_path, monkeypatch, st, names=("S01E01", "S01E02")):
    """Папка как у раздач аниме: видео, рядом .mka с русской озвучкой, в «RUS Subs» -
    субтитры и шрифты. mkvmerge -J и сама склейка подменены."""
    import mux
    import strip
    show = tmp_path / "Show"
    files = []
    for n in names:
        (show / "RUS Subs" / "fonts").mkdir(parents=True, exist_ok=True)
        (show / f"{n}.mkv").write_bytes(b"v")
        (show / f"{n}.mka").write_bytes(n.encode())
        (show / "RUS Subs" / f"{n}.ass").write_text(
            f"[Events]\nDialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,Русская реплика серии {n}",
            encoding="utf-8")
        f = _file(f"{n}.mkv")
        f.path = show / f"{n}.mkv"
        f.tracks = [t for t in f.tracks if t.language != "rus"]     # русской озвучки нет
        files.append(f)
    (show / "RUS Subs" / "fonts" / "arial.ttf").write_bytes(b"font")
    monkeypatch.setattr(mux, "_probe", lambda p: {
        "tracks": [{"id": 0, "type": "audio", "codec": "AAC", "properties": {"language": "rus"}}],
        "container": {"properties": {"duration": 1500_000_000_000}}})
    monkeypatch.setattr(strip, "find_tools", lambda: (strip.Tools("mkvmerge", "mkvextract"), []))
    done = []

    def fake(plan, tools, progress=None, cancel=None, waiting=None):
        done.append(plan.file.path.name)
        progress(1.0)
        return mux.MuxResult(True, "вшито")

    monkeypatch.setattr(mux, "mux_file_retrying", fake)
    st.path = str(show)
    st.apply_scan(files)
    return show, files, done


def test_mux_found_on_scan_and_shown(env, tmp_path, monkeypatch):
    st, c = env
    _mux_env(tmp_path, monkeypatch, st)
    t = _tab(c)
    assert t["mux"] == {"files": 2, "audio": 2, "subs": 2, "fonts": 1, "warn": 0}
    row = t["rows"][0]
    assert (row["mux"], row["mux_kind"]) == ("+1 аудио, +1 суб.", "change")
    assert "озвучка [rus] - по умолчанию (S01E01.mka)" in row["mux_title"]


def test_mux_asks_runs_disposes_and_rescans(env, tmp_path, monkeypatch):
    st, c = env
    show, files, done = _mux_env(tmp_path, monkeypatch, st)
    after = [_file("S01E01.mkv"), _file("S01E02.mkv")]
    monkeypatch.setattr(core, "scan_folder", lambda folder, recursive, **kw: after)
    ask = c.post("/api/tracks/mux", json={}).get_json()["ask"]
    assert ask["id"] == "mux"
    assert "Вшить в файлы: 2.\nДобавятся озвучки: 2, субтитры: 2, шрифты: 1." in ask["text"]
    # Русская озвучка - по умолчанию; полные субтитры к ней не включаются.
    assert "По умолчанию станут: озвучка «[rus]»." in ask["text"]
    run = c.post("/api/tracks/mux", json={"answers": {"mux": True}}).get_json()
    assert run["job"]["title"] == "Склейка дорожек"
    assert st.jobs.wait() and st.jobs.last.status == "done", st.jobs.last.error
    assert done == ["S01E01.mkv", "S01E02.mkv"]
    assert st.jobs.last.summary == "Вшито в 2/2 файлах."
    # Отдельные файлы убраны, «RUS Subs» опустела и тоже ушла.
    assert sorted(p.name for p in show.iterdir()) == ["S01E01.mkv", "S01E02.mkv"]
    assert _tab(c)["mux"]["files"] == 0


def test_mux_selected_keeps_shared_fonts(env, tmp_path, monkeypatch):
    st, c = env
    show, files, done = _mux_env(tmp_path, monkeypatch, st)
    c.post("/api/tracks/mux", json={"scope": "sel", "selected": [str(files[0].path)],
                                    "answers": {"mux": True}})
    assert st.jobs.wait()
    assert done == ["S01E01.mkv"]
    # Шрифты ещё нужны второй серии - остаются, как и её отдельные дорожки.
    assert (show / "RUS Subs" / "fonts" / "arial.ttf").is_file()
    assert (show / "S01E02.mka").is_file() and not (show / "S01E01.mka").exists()


def test_mux_refuses_files_still_in_qbittorrent(env, tmp_path, monkeypatch):
    st, c = env
    show, files, done = _mux_env(tmp_path, monkeypatch, st)
    import qbit
    torrent = qbit.Torrent("abc", "Show [BDRip]", "tv", 1.0, tmp_path, show,
                           [qbit.TorrentFile("Show/S01E02.mka", 1, 1.0)])
    monkeypatch.setattr(qbit, "torrents_in",
                        lambda folder, settings, roots: qbit.TorrentFiles(None, [torrent]))
    ask = c.post("/api/tracks/mux", json={}).get_json()["ask"]
    assert "Вшить в файлы: 1." in ask["text"]
    assert "Ещё в раздаче qBittorrent (будут пропущены): 1" in ask["text"]


def test_files_of_the_previous_folder_are_not_touched(env, monkeypatch):
    """Папку сменили, а просканировать новую не вышло: в списке ещё файлы прежней."""
    st, c = env
    done = _strip_env(st, monkeypatch, [_sized("S01E01.mkv")])
    c.post("/api/tracks/strip_choice", json={"ids": [_strip_id(c, "LostFilm")]})
    st.set_path("/lib/Other")
    for url in ("/api/tracks/strip", "/api/tracks/apply", "/api/tracks/mux", "/api/edl/write"):
        res = c.post(url, json={"answers": {"strip": True, "apply": True}}).get_json()
        assert res["message"]["title"] == "Нет данных", url
    assert done == []


def test_apply_warns_about_seeding_files(env, monkeypatch):
    st, c = env
    st.apply_scan([_file("S01E01.mkv")])
    monkeypatch.setattr(core, "find_tools", lambda: ("mkvmerge", "mkvpropedit"))
    lost = next(o["id"] for o in _tab(c)["audio_options"] if o["label"].startswith("LostFilm"))
    c.post("/api/tracks/choice", json={"audio": lost})
    assert "раздаются" not in c.post("/api/tracks/apply", json={}).get_json()["ask"]["text"]
    _seeding(monkeypatch, "S01E01.mkv")
    text = c.post("/api/tracks/apply", json={}).get_json()["ask"]["text"]
    assert "Ещё раздаются в qBittorrent: 1 - «Show.S01.1080p»" in text
