"""Удаление лишних озвучек (strip.py): план, сверка, перепаковка настоящего MKV."""
from pathlib import Path

import pytest

import core
import strip
import trim
from test_trim import _make_mkv, needs_tools


def _track(i, kind, lang, name, default=False, size=None):
    return core.Track(id=i, uid=100 + i, number=i + 1, type=kind, codec="x", language=lang,
                      name=name, default=default, forced=False, size=size)


def _file(lostfilm_size=200 * 1024 ** 2, default="Original"):
    return core.MkvFile(Path("/lib/Show/S01E01.mkv"), [
        _track(0, "video", "und", ""),
        _track(1, "audio", "rus", "LostFilm", default == "LostFilm", lostfilm_size),
        _track(2, "audio", "eng", "Original", default == "Original", 300 * 1024 ** 2),
        _track(3, "subtitles", "rus", "Полные")])


def _key(f, name):
    return next(core.audio_identity(t) for t in f.audio if t.name == name)


# ----------------------------------------------------------------- план --

def test_plan_drops_chosen_audio_and_counts_space():
    f = _file()
    [p] = strip.plan([f], {_key(f, "LostFilm")})
    assert [t.name for t in p.drop] == ["LostFilm"]
    assert p.todo and not p.warning
    assert p.saved == 200 * 1024 ** 2


def test_plan_space_unknown_without_statistics():
    f = _file(lostfilm_size=None)
    [p] = strip.plan([f], {_key(f, "LostFilm")})
    assert p.todo and p.saved is None


def test_plan_refuses_default_and_all_audio():
    f = _file()
    [p] = strip.plan([f], {_key(f, "Original")})
    assert not p.todo and "по умолчанию" in p.warning
    [p] = strip.plan([f], {_key(f, "LostFilm"), _key(f, "Original")})
    assert not p.todo and p.warning == "удалились бы все озвучки"


def test_plan_file_without_chosen_audio_is_untouched():
    f = _file()
    [p] = strip.plan([f], {("name", "кубик в кубе", "rus")})
    assert p.drop == [] and not p.todo and not p.warning
    [p] = strip.plan([f], set())
    assert not p.todo


def test_mkvmerge_args_drop_tracks_and_keep_segment():
    args = strip.mkvmerge_args("mkvmerge", "in.mkv", "in.strip-tmp", [2, 4], "0c30")
    assert args[:2] == ["mkvmerge", "--gui-mode"]
    assert args[args.index("-o") + 1] == "in.strip-tmp"
    assert args[args.index("--segment-uid") + 1] == "0c30"
    assert args[-3:] == ["--audio-tracks", "!2,4", "in.mkv"]
    assert "--segment-uid" not in strip.mkvmerge_args("mkvmerge", "a", "b", [1], None)


# --------------------------------------------------------------- сверка --

def _info(tracks, attachments=(), chapters=0, title=None):
    return {"tracks": [{"id": i, "type": t, "properties": dict(p)}
                       for i, (t, p) in enumerate(tracks)],
            "attachments": list(attachments),
            "chapters": [{"num_entries": chapters}] if chapters else [],
            "container": {"properties": {**({"title": title} if title else {})}}}


VIDEO = {"codec_id": "V_MPEGH/ISO/HEVC", "tag_number_of_frames": "34000", "minimum_timestamp": 0}
DUB = {"codec_id": "A_AAC", "language": "rus", "track_name": "Дубляж", "default_track": True,
       "tag_number_of_frames": "64000", "minimum_timestamp": 0}
ORIG = {"codec_id": "A_AAC", "language": "jpn", "default_track": False, "minimum_timestamp": 0}
SUBS = {"codec_id": "S_TEXT/ASS", "language": "rus", "track_name": "Надписи"}
SRC = [("video", VIDEO), ("audio", DUB), ("audio", ORIG), ("subtitles", SUBS)]


def test_compare_accepts_file_without_dropped_track():
    src = _info(SRC, chapters=5, title="Серия")
    new = _info([SRC[0], SRC[1], SRC[3]], chapters=5, title="Серия")
    assert strip.compare(src, new, [2]) == []


def test_compare_allows_what_mkvmerge_adds():
    """Файл от HandBrake: mkvmerge дописывает язык IETF и длительность кадра звука."""
    src = _info(SRC)
    new = _info([("video", {**VIDEO, "language_ietf": "und"}),
                 ("audio", {**DUB, "language_ietf": "ru", "default_duration": 21333333}),
                 ("subtitles", {**SUBS, "language_ietf": "ru"})])
    assert strip.compare(src, new, [2]) == []


def test_compare_catches_changes():
    src = _info([("video", VIDEO), ("audio", {**DUB, "language_ietf": "ru"}), SRC[2], SRC[3]],
                attachments=[{"file_name": "font.ttf", "size": 5}], chapters=5)
    new = _info([("video", VIDEO),
                 ("audio", {**DUB, "language_ietf": "en", "tag_number_of_frames": "63990"}),
                 SRC[3]], chapters=5)
    problems = " | ".join(strip.compare(src, new, [2]))
    for word in ("language_ietf", "кадров было 64000", "вложения"):
        assert word in problems
    assert strip.compare(src, _info(SRC[:2]), [2]) == ["должно остаться дорожек 3, а их 2"]


# ------------------------------------------------- настоящий MKV --

TOOLS, MISSING = strip.find_tools()


def _drop(path, *names):
    scan = core.scan_file(TOOLS.mkvmerge, path)
    return [t for t in scan.audio if t.name in names]


@needs_tools
def test_strip_real_file(tmp_path):
    path = _make_mkv(tmp_path, audio_len=3)
    before = trim.identify(TOOLS.mkvmerge, path)
    size = path.stat().st_size
    seen = []
    res = strip.strip_file(path, _drop(path, "Original"), TOOLS, progress=seen.append)
    assert res.ok, res.message
    assert res.saved > 0 and path.stat().st_size == size - res.saved
    assert "Original" in res.message
    assert seen and seen[-1] == 1.0
    assert not strip.tmp_path(path).exists()

    after = trim.identify(TOOLS.mkvmerge, path)
    assert [t["type"] for t in after["tracks"]] == ["video", "audio", "subtitles"]
    assert [t["properties"].get("track_name") for t in after["tracks"]] == [None, "Дубляж", "Forced"]
    assert after["tracks"][1]["properties"].get("default_track") is True
    assert after["tracks"][2]["properties"].get("forced_track") is True
    assert [(a["file_name"], a["content_type"]) for a in after["attachments"]] == \
        [("cover", "image/jpeg"), ("font.ttf", "font/ttf")]
    assert sum(c["num_entries"] for c in after["chapters"]) == 3
    props = lambda info: info["container"]["properties"]
    assert props(after).get("title") == "Серия"
    assert props(after).get("segment_uid") == props(before).get("segment_uid")


@needs_tools
def test_strip_refuses_last_audio_and_changed_file(tmp_path):
    path = _make_mkv(tmp_path, audio_len=3)
    data = path.read_bytes()
    res = strip.strip_file(path, _drop(path, "Original", "Дубляж"), TOOLS)
    assert not res.ok and res.message == "удалились бы все озвучки"
    gone = _drop(path, "Original")[0]
    gone.uid = 12345
    res = strip.strip_file(path, [gone], TOOLS)
    assert not res.ok and "просканируйте" in res.message
    assert path.read_bytes() == data


@needs_tools
def test_strip_cancel_leaves_original(tmp_path):
    path = _make_mkv(tmp_path, audio_len=3)
    data = path.read_bytes()
    res = strip.strip_file(path, _drop(path, "Original"), TOOLS, cancel=lambda: True)
    assert res.cancelled and not res.ok
    assert path.read_bytes() == data
    assert not strip.tmp_path(path).exists()


@needs_tools
def test_strip_mismatch_leaves_original(tmp_path, monkeypatch):
    path = _make_mkv(tmp_path, audio_len=3)
    data = path.read_bytes()
    monkeypatch.setattr(strip, "compare", lambda *a: ["вложения не совпали"])
    res = strip.strip_file(path, _drop(path, "Original"), TOOLS)
    assert not res.ok and "вложения не совпали" in res.message
    assert path.read_bytes() == data
    assert not strip.tmp_path(path).exists()


def test_strip_not_enough_space(tmp_path, monkeypatch):
    path = tmp_path / "S01E01.mkv"
    path.write_bytes(b"\0" * 1000)
    info = {"tracks": [{"id": 1, "type": "audio", "properties": {"uid": 101}},
                       {"id": 2, "type": "audio", "properties": {"uid": 102}}]}
    monkeypatch.setattr(trim, "identify", lambda mkvmerge, p: info)
    monkeypatch.setattr(strip.shutil, "disk_usage", lambda p: type("U", (), {"free": 10})())
    drop = [_track(1, "audio", "rus", "LostFilm", size=100)]
    res = strip.strip_file(path, drop, strip.Tools("mkvmerge", "mkvextract"))
    assert not res.ok and res.message.startswith("мало места на диске")
    assert path.stat().st_size == 1000


def test_plan_allows_old_default_when_new_one_will_be_set():
    """В «Аудио» выбрана другая — прежнюю по умолчанию удалять можно, выбранную — нет."""
    f = _file()                                            # по умолчанию Original
    lost = next(t for t in f.audio if t.name == "LostFilm")
    [p] = strip.plan([f], {_key(f, "Original")}, {str(f.path): lost})
    assert p.todo and not p.warning
    [p] = strip.plan([f], {_key(f, "LostFilm")}, {str(f.path): lost})
    assert not p.todo and p.warning == strip.WARN_DEFAULT
