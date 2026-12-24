"""Отдельные дорожки внутрь MKV (mux.py).

Разбор раскладки — на файлах-пустышках с подменённым mkvmerge -J; настоящая склейка —
в конце, на маленьком MKV (нужны ffmpeg и mkvmerge, как у test_trim.py)."""
import subprocess
from pathlib import Path

import pytest

import core
import library
import mux
import strip
import trim
from test_trim import TOOLS, _make_mkv, _sh, needs_tools

STEM = "[Snow-Raws] Show - {n:02d} [BDRip 1920x1080 HEVC FLAC]"
ASS = ("[Script Info]\nTitle: x\nScriptType: v4.00+\n\n[V4+ Styles]\n"
       "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
       "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
       "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
       "Style: Default,Arial,40,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,"
       "0,0,1,2,0,2,10,10,10,1\n\n[Events]\n"
       "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
       "Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,{\\an8}Привет, это текст реплики на русском\n")


def put(path: Path, data=b"x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        data = data.encode("utf-8")
    path.write_bytes(data)
    return path


def video(path: Path, audio=(("jpn", True),), subs=(), duration=1422.9) -> core.MkvFile:
    put(path)
    tracks = [core.Track(0, 1, 1, "video", "HEVC", "jpn", "", True, False)]
    for lang, default in audio:
        tracks.append(core.Track(len(tracks), None, None, "audio", "FLAC", lang, "", default, False))
    for lang, default in subs:
        tracks.append(core.Track(len(tracks), None, None, "subtitles", "SubStationAlpha", lang,
                                 "", default, False))
    return core.MkvFile(path, tracks, duration=duration)


def probe_of(langs: dict):
    """Подмена mkvmerge -J отдельных звуковых файлов: имя → язык дорожки ("" — нет)."""
    def probe(path: Path):
        lang = next((v for k, v in langs.items() if k in path.name), "")
        return {"tracks": [{"id": 0, "type": "audio", "codec": "AAC",
                            "properties": {"language": lang or "und",
                                           "tag_number_of_frames": "66700"}}],
                "container": {"properties": {"duration": 1422_954_000_000}}}
    return probe


def dxd(tmp_path, episodes=(1, 2)):
    """Раскладка как у «[Snow-Raws] High School DxD»: озвучка .mka рядом, полные
    субтитры в «RUS Subs», надписи в «RUS Subs/надписи» и их копия рядом с видео,
    шрифты в «RUS Subs/fonts»."""
    root = tmp_path / "tv" / "[Snow-Raws] Show [BDRip]"
    files = []
    for n in episodes:
        s = STEM.format(n=n)
        files.append(video(root / f"{s}.mkv"))
        put(root / f"{s}.mka")
        put(root / "RUS Subs" / f"{s}.ass", ASS + f"Dialogue: полные {n}\n")
        put(root / "RUS Subs" / "надписи" / f"{s}.надписи.ass", ASS + f"Comment: {n}\n")
        put(root / f"{s}.надписи.ass", ASS + f"Comment: {n}\n")
    for font in ("arial.ttf", "FedraSansPro Medium.otf"):
        put(root / "RUS Subs" / "fonts" / font, b"font")
    return root, files


def test_find_dxd_layout(tmp_path):
    root, files = dxd(tmp_path)
    plans = mux.find(files, "rus", probe_of({" - 01 ": "rus"}))
    assert [p.file.path for p in plans] == [f.path for f in files]
    p1, p2 = plans
    assert [(e.kind, e.label(), e.default, e.forced) for e in p1.add] == [
        (mux.AUDIO, "[rus]", True, False),
        (mux.SUBS, "Полные [rus]", False, False),
        (mux.SUBS, "Надписи [rus]", True, True)]
    # У второй серии в .mka языка нет - как у первой той же раскладки.
    assert p2.audio[0].language == "rus" and p2.audio[0].default
    # Японская озвучка оригинала больше не по умолчанию.
    assert p1.defaults == {1: False}
    assert sorted(f.name for f in p1.fonts) == ["FedraSansPro Medium.otf", "arial.ttf"]
    # Надписи рядом с видео - копия из «RUS Subs/надписи»: одной дорожкой, а уберутся обе.
    signs = p1.subs[1]
    assert signs.path.parent.name == "надписи" and len(signs.copies) == 1
    assert len(p1.sources) == 4
    assert p1.summary() == "+1 аудио, +2 суб."
    assert mux.counts(plans) == {"files": 2, "audio": 2, "subs": 4, "fonts": 2, "warn": 0}
    assert mux.default_names(plans) == "озвучка «[rus]», субтитры «Надписи [rus]»"


def test_subs_next_to_video_alone_are_left_to_kodi(tmp_path):
    f = video(tmp_path / "Show - S01E01.mkv")
    put(tmp_path / "Show - S01E01.ru.srt", "1\n00:00:01,000 --> 00:00:02,000\nпривет\n")
    assert mux.find([f], "rus", probe_of({})) == []


def test_audio_language_from_folder_and_name_from_bracket(tmp_path):
    f = video(tmp_path / "Show - 01.mkv")
    put(tmp_path / "RUS Sound [AniDub]" / "Show - 01.mka", b"dub")
    put(tmp_path / "ENG Sound" / "Show - 01.Commentary.mka", b"commentary")
    plan, = mux.find([f], "rus", probe_of({}))
    got = {(e.language, e.name, e.default) for e in plan.audio}
    assert got == {("rus", "AniDub", True), ("eng", "Commentary", False)}


def test_original_audio_kept_gets_full_subtitles(tmp_path):
    f = video(tmp_path / "Show - 01.mkv", audio=(("rus", True),))
    put(tmp_path / "Subs" / "Show - 01.eng.ass", ASS.replace("Привет, это текст реплики на русском",
                                                             "Hello there"))
    put(tmp_path / "Subs" / "Show - 01.ass", ASS)
    plan, = mux.find([f], "rus", probe_of({}))
    # Русская озвучка уже есть и по умолчанию: к ней русские надписей нет - полные не включаем.
    assert {e.label(): e.default for e in plan.subs} == {"[eng]": False, "[rus]": False}
    f2 = video(tmp_path / "Other" / "Show - 02.mkv")
    put(tmp_path / "Other" / "Subs" / "Show - 02.ass", ASS)
    plan2, = mux.find([f2], "rus", probe_of({}))
    assert plan2.subs[0].default and plan2.defaults == {}


def test_cp1251_subtitles_and_language_by_letters(tmp_path):
    f = video(tmp_path / "Show - 01.mkv")
    put(tmp_path / "Subs" / "Show - 01.srt",
        "1\n00:00:01,000 --> 00:00:02,000\nЭто субтитры в старой кодировке Windows\n"
        .encode("cp1251"))
    plan, = mux.find([f], "rus", probe_of({}))
    e = plan.subs[0]
    assert (e.charset, e.language, e.default) == ("cp1251", "rus", True)
    assert plan.fonts == []                  # SRT - шрифты не нужны


def test_season_subfolder_with_own_videos_is_not_searched(tmp_path):
    f = video(tmp_path / "Show - 01.mkv")
    put(tmp_path / "Season 02" / "Show - 01.mka")      # чужая папка со своими видео
    put(tmp_path / "Season 02" / "Show - S02E01.mkv")
    assert mux.find([f], "rus", probe_of({})) == []


def test_fonts_from_other_folder_of_the_show(tmp_path):
    # «High School DxD BorN»: папка fonts раздачи уехала к сериям в Season 03, а
    # спецвыпуски той же раздачи - в Specials со своими субтитрами ASS: шрифты для них -
    # из Season 03; выбрасывать их рано, пока в сериале есть невшитые ASS.
    show = tmp_path / "Show (2015)"
    font = put(show / "Season 03" / "RUS Subs" / "fonts" / "tahoma.ttf")
    ep = video(show / "Season 03" / "Show - S03E01.mkv")
    put(show / "Season 03" / "RUS Subs" / "Show - S03E01.ass", ASS)
    sp = video(show / "Specials" / "Show - S00E12.mkv")
    sp_subs = put(show / "Specials" / "RUS Subs" / "Show - S00E12.ass", ASS)
    plans = {p.file.path.name: p for p in mux.find([ep, sp], "rus", probe_of({}))}
    assert plans["Show - S03E01.mkv"].fonts == [font]
    assert plans["Show - S00E12.mkv"].fonts == [font]
    # Вшили только третий сезон - в Specials ещё невшитые ASS: шрифт не выбрасываем.
    gone = plans["Show - S03E01.mkv"].sources
    assert mux.fonts_still_needed([font], gone) == {font}
    # Вшили и спецвыпуск - больше не нужен.
    assert mux.fonts_still_needed([font], gone + [sp_subs]) == set()
    # Фильм (не в сезоне) - как раньше, без поиска по папкам.
    film = video(tmp_path / "Film (2020)" / "Film (2020).mkv")
    put(tmp_path / "Film (2020)" / "RUS Subs" / "Film (2020).ass", ASS)
    put(tmp_path / "Other" / "fonts" / "x.ttf")
    plan, = mux.find([film], "rus", probe_of({}))
    assert plan.fonts == []


def test_length_mismatch_is_a_warning(tmp_path):
    f = video(tmp_path / "Show - 01.mkv", duration=1500)
    put(tmp_path / "Show - 01.mka")
    plan, = mux.find([f], "rus", probe_of({}))
    assert plan.todo and "23:43 при видео 25:00" in plan.warning


def test_mkvmerge_args_flags(tmp_path):
    root, files = dxd(tmp_path, episodes=(1,))
    plan, = mux.find(files, "rus", probe_of({"": "rus"}))
    args = mux.mkvmerge_args("mkvmerge", plan, "out.mux-tmp", plan.fonts, "abc")
    text = " ".join(args)
    assert text.startswith("mkvmerge --gui-mode -o out.mux-tmp --segment-uid abc "
                           "--default-track-flag 1:0 " + str(plan.file.path))
    mka = args.index(str(plan.audio[0].path))
    assert args[mka - 4:mka] == ["--no-video", "--no-subtitles", "--no-chapters",
                                 "--no-global-tags"]
    signs = args.index(str(plan.subs[1].path))
    assert args[signs - 8:signs] == ["--language", "0:rus", "--track-name", "0:Надписи",
                                     "--default-track-flag", "0:1", "--forced-display-flag", "0:1"]
    assert args.count("--attach-file") == 2
    # Порядок - явно: оригинал как был, за ним новые (сам mkvmerge сортирует по типам).
    assert args[-2:] == ["--track-order", "0:0,0:1,1:0,2:0,3:0"]


def _track(tid, kind, lang, default, **props):
    return {"id": tid, "type": kind, "codec": "x",
            "properties": {"language": lang, "default_track": default, "codec_id": kind, **props}}


def test_compare_expects_new_flags_and_tracks(tmp_path):
    root, files = dxd(tmp_path, episodes=(1,))
    plan, = mux.find(files, "rus", probe_of({"": "rus"}))
    src = {"tracks": [_track(0, "video", "jpn", True), _track(1, "audio", "jpn", True)],
           "attachments": []}
    new = {"tracks": [_track(0, "video", "jpn", True), _track(1, "audio", "jpn", False),
                      _track(2, "audio", "rus", True, tag_number_of_frames="66700"),
                      _track(3, "subtitles", "rus", False), _track(4, "subtitles", "rus", True)],
           "attachments": [{}, {}]}
    assert mux.compare(src, new, plan, fonts=2) == []
    new["tracks"][2]["properties"]["tag_number_of_frames"] = "66000"
    new["tracks"][1]["properties"]["default_track"] = True
    problems = mux.compare(src, new, plan, fonts=2)
    assert any("default_track" in p for p in problems)
    assert any("кадров было 66700" in p for p in problems)
    assert mux.compare(src, {**new, "tracks": new["tracks"][:3]}, plan, 2) == [
        "дорожек должно быть 5, а их 3"]


def test_dispose_to_drive_trash_keeps_layout(tmp_path):
    (tmp_path / ".trash").mkdir()
    root, files = dxd(tmp_path, episodes=(1,))
    plan, = mux.find(files, "rus", probe_of({"": "rus"}))
    where = mux.dispose(plan.sources + plan.fonts, root)
    assert "корзину накопителя" in where
    dest = tmp_path / ".trash" / f"{root.name} (отдельные дорожки)"
    assert (dest / "RUS Subs" / "надписи" / f"{STEM.format(n=1)}.надписи.ass").is_file()
    assert (dest / f"{STEM.format(n=1)}.mka").is_file()
    # В папке сериала - одно видео, опустевшие «RUS Subs/…» убраны.
    assert sorted(p.name for p in root.iterdir()) == [f"{STEM.format(n=1)}.mkv"]


def test_dispose_without_trash_deletes(tmp_path, monkeypatch):
    monkeypatch.setattr(mux.sys, "platform", "linux")
    root = tmp_path / "show"
    a = put(root / "Sound" / "x.mka")
    assert mux.dispose([a], root) == "насовсем" and not (root / "Sound").exists()


# ------------------------------------------------- склейка настоящего MKV --

@needs_tools
def test_mux_real_file(tmp_path):
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    path = _make_mkv(src_dir, audio_len=3)
    show = tmp_path / "Show"
    show.mkdir()
    path = Path(path.replace(show / path.name))
    _sh(TOOLS.ffmpeg, "-v", "error", "-f", "lavfi", "-i", "sine=frequency=300:duration=3",
        "-c:a", "aac", "-b:a", "64k", src_dir / "dub.m4a")
    _sh(TOOLS.mkvmerge, "-q", "-o", show / "RUS Sound" / f"{path.stem}.mka", src_dir / "dub.m4a")
    put(show / "RUS Subs" / f"{path.stem}.ass", ASS)
    put(show / "RUS Subs" / "fonts" / "extra.ttf", b"\x00\x01\x00\x00other font")
    put(show / "RUS Subs" / "fonts" / "font.ttf", b"\x00\x01\x00\x00fake font")  # уже вложен
    scanned = core.scan_file(TOOLS.mkvmerge, path)
    plan, = mux.find([scanned], "rus")
    tools, _ = strip.find_tools()
    before = trim.identify(TOOLS.mkvmerge, path)
    res = mux.mux_file(plan, tools)
    assert res.ok, res.message
    after = trim.identify(TOOLS.mkvmerge, path)
    kinds = [(t["type"], t["properties"].get("language"), t["properties"].get("default_track"))
             for t in after["tracks"]]
    n = len(before["tracks"])
    assert kinds[n:] == [("audio", "rus", False), ("subtitles", "rus", False)]
    # Русская озвучка в файле уже была («Дубляж») - по умолчанию остаётся она.
    assert [t["properties"].get("track_name") for t in after["tracks"][:n]] == \
        [t["properties"].get("track_name") for t in before["tracks"]]
    names = [a["file_name"] for a in after["attachments"]]
    assert names.count("font.ttf") == 1 and "extra.ttf" in names
    assert not mux.tmp_path(path).exists()
    where = mux.dispose(plan.sources + plan.fonts, show)
    assert where and not (show / "RUS Sound").exists()


def test_same_size_and_edges_is_not_the_same_audio(tmp_path):
    """Две озвучки с постоянным битрейтом: длина одна, заставка и финальная музыка — общие."""
    edge, middle = b"\1" * 1024 ** 2, 7 * 1024 ** 2
    a = put(tmp_path / "a.ac3", edge + b"a" * middle + edge)
    b = put(tmp_path / "b.ac3", edge + b"b" * middle + edge)
    same = put(tmp_path / "c.ac3", a.read_bytes())
    assert not mux._same_bytes(a, b) and mux._same_bytes(a, same)
