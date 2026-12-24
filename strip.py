"""Удаление лишних озвучек из MKV — перепаковкой, без перекодирования.

Зачем. Сериал оставляют в коллекции, а в каждой серии по шесть озвучек, из
которых слушают одну-две. Дубляж AC3 5.1 на 640 кбит/с — около 200 МБ на
45-минутную серию, 2 ГБ на сезон за каждую лишнюю.

Как. mkvmerge собирает новый файл из тех же пакетов без выбранных аудиодорожек:
видео, оставшийся звук и субтитры переносятся бит в бит, вместе с вложениями
(шрифты субтитров), главами, тегами, названием и флагами; UID сегмента остаётся
прежним. Статистику дорожек mkvmerge пишет заново. Новый файл сверяется с
оригиналом и только после этого занимает его место; не сошлось или отменили —
оригинал не тронут, временный файл удалён. Обрыв сети посреди серии — как у
обрезки хвоста: ждём сеть и начинаем серию заново (trim.retry_on_drop).

Раздачи qBittorrent здесь не проверяются — это делает вкладка «Дорожки»: файл,
который ещё в раздаче, перепаковывать нельзя (при перепроверке qBittorrent
«докачал» бы недостающее поверх него).
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

import core
import trim

# Временный файл — рядом с оригиналом (замена — переименование в пределах
# диска), с расширением не видео, чтобы медиатека не подхватила недописанный.
TMP_SUFFIX = ".strip-tmp"

# Свободного места нужно на новый файл и ещё столько про запас.
SPACE_MARGIN = 256 * 1024 ** 2

# Свойства, которые mkvmerge дописывает файлам других муксеров (HandBrake,
# ffmpeg): язык IETF, длительность кадра звука, размер картинки на экране.
# Сверяются, только если были в оригинале.
_ADDED_BY_MKVMERGE = ("language_ietf", "default_duration", "display_dimensions",
                      "display_unit")

# Число кадров из статистики оригинала обязано совпасть у видео и звука:
# так видно, что ни один пакет не потерялся.
_FRAMES = ("video", "audio")

_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


# --------------------------------------------------------------------------- #
# Инструменты
# --------------------------------------------------------------------------- #

@dataclass
class Tools:
    mkvmerge: str
    mkvextract: str


def find_tools() -> tuple[Tools | None, list[str]]:
    """(инструменты, []) или (None, [чего не хватает])."""
    found = {"mkvmerge": core.find_tool("mkvmerge"), "mkvextract": core.find_tool("mkvextract")}
    missing = [name for name, path in found.items() if not path]
    return (None if missing else Tools(**found)), missing


# --------------------------------------------------------------------------- #
# План
# --------------------------------------------------------------------------- #

@dataclass
class StripPlan:
    file: core.MkvFile
    drop: list[core.Track] = field(default_factory=list)
    warning: str = ""         # непусто — файл пропускается

    @property
    def todo(self) -> bool:
        return bool(self.drop) and not self.warning and not self.file.error

    @property
    def saved(self) -> int | None:
        """Сколько байт освободится; None — у дорожек нет статистики."""
        sizes = [t.size for t in self.drop]
        if not sizes or any(s is None for s in sizes):
            return None
        return sum(sizes)

    @property
    def approx(self) -> bool:
        """Размер примерный: у части удаляемых дорожек он посчитан по битрейту."""
        return any(t.size_estimated for t in self.drop)


# Почему файл пропускается (StripPlan.warning) — вкладка по ним объясняет, что делать.
WARN_ALL = "удалились бы все озвучки"
WARN_DEFAULT = "удаляется озвучка по умолчанию - выберите другую в «Аудио»"


def kept_default(f, will_default=None) -> list[core.Track]:
    """Озвучки файла, которые будут стоять по умолчанию к моменту удаления, — их
    из него не удаляют.

    will_default — путь файла → озвучка, которая станет по умолчанию до удаления
    (вкладка сначала применяет выбранное в «Аудио»). Тогда прежнюю по умолчанию
    удалять можно: на её месте уже будет другая.
    """
    new = (will_default or {}).get(str(f.path))
    return [new] if new is not None else [t for t in f.audio if t.default]


def plan(files, keys, will_default=None) -> list[StripPlan]:
    """Что удалить в каждом файле: все аудиодорожки с ключами `keys`
    (core.audio_identity — по названию и языку, как в выборе по умолчанию).
    will_default — см. kept_default.
    """
    keys = set(keys)
    plans = []
    for f in files:
        if f.error or not keys:
            plans.append(StripPlan(f))
            continue
        drop = [t for t in f.audio if core.audio_identity(t) in keys]
        defaults = kept_default(f, will_default)
        warning = ""
        if drop and len(drop) == len(f.audio):
            warning = WARN_ALL
        elif any(t in drop for t in defaults):
            warning = WARN_DEFAULT
        plans.append(StripPlan(f, drop, warning))
    return plans


# --------------------------------------------------------------------------- #
# Перепаковка
# --------------------------------------------------------------------------- #

@dataclass
class StripResult:
    ok: bool
    message: str              # для лога
    cancelled: bool = False
    saved: int = 0            # на сколько байт файл стал меньше


def tmp_path(path) -> Path:
    return Path(path).with_suffix(TMP_SUFFIX)


def _remove(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def mkvmerge_args(mkvmerge: str, src, dst, drop_ids, segment_uid: str | None) -> list[str]:
    """Новый файл без дорожек drop_ids, остальное — как в оригинале.

    --gui-mode: проценты строками «#GUI#progress 45%» на любом языке системы.
    """
    args = [mkvmerge, "--gui-mode", "-o", str(dst)]
    if segment_uid:
        args += ["--segment-uid", segment_uid]
    args += ["--audio-tracks", "!" + ",".join(str(i) for i in drop_ids), str(src)]
    return args


def compare(src: dict, new: dict, drop_ids) -> list[str]:
    """Чем новый файл расходится с оригиналом без drop_ids. Пусто — можно заменять."""
    kept = [t for t in src.get("tracks", []) if t.get("id") not in set(drop_ids)]
    got = new.get("tracks", [])
    if len(kept) != len(got):
        return [f"должно остаться дорожек {len(kept)}, а их {len(got)}"]
    problems: list[str] = []
    for a, b in zip(kept, got):
        problems += trim.track_problems(a, b, if_present=_ADDED_BY_MKVMERGE, frames=_FRAMES)
    problems += trim.container_problems(src, new, _chapter_count(src))
    return problems


def _chapter_count(info: dict) -> int:
    return sum((c or {}).get("num_entries", 0) for c in info.get("chapters", []) or [])


def _linked_segments(mkvextract: str, path, work: Path) -> bool:
    """Главы ссылаются на другие файлы (связанные сегменты: опенинг отдельным
    файлом). Такой серии нужна та же раскладка дорожек, что у тех файлов."""
    xml = work / "chapters.xml"
    subprocess.run([mkvextract, str(path), "chapters", str(xml)], capture_output=True,
                   creationflags=_CREATE_NO_WINDOW)
    try:
        return "<ChapterSegmentUID" in xml.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False


def strip_file(path, drop: list[core.Track], tools: Tools,
               progress=None, cancel=None) -> StripResult:
    """Удаляет из файла дорожки drop и ставит результат на место оригинала.

    Дорожки ищутся заново по UID: файл могли изменить после сканирования.
    progress(доля 0..1) и cancel() -> bool зовутся из того же потока.
    """
    path = Path(path)
    try:
        before = trim.signature(path)
    except OSError as ex:
        return StripResult(False, f"нет доступа к файлу: {ex}")
    src = trim.identify(tools.mkvmerge, path)
    if src is None:
        return StripResult(False, "mkvmerge не прочитал файл")
    tracks = src.get("tracks", [])
    by_uid = {(t.get("properties") or {}).get("uid"): t for t in tracks}
    drop_ids = []
    for t in drop:
        found = by_uid.get(t.uid) if t.uid else next(
            (x for x in tracks if x.get("id") == t.id), None)
        if found is None or found.get("type") != "audio":
            return StripResult(False, "дорожки в файле уже другие - просканируйте папку заново")
        drop_ids.append(found["id"])
    audio = [t for t in tracks if t.get("type") == "audio"]
    if len(drop_ids) >= len(audio):
        return StripResult(False, "удалились бы все озвучки")

    size = path.stat().st_size
    known = sum(t.size or 0 for t in drop)
    try:
        free = shutil.disk_usage(path.parent).free
    except OSError:
        free = None
    if free is not None and free < size - known + SPACE_MARGIN:
        return StripResult(False, f"мало места на диске: нужно около "
                                  f"{(size - known + SPACE_MARGIN) / 1024 ** 3:.1f} ГБ, "
                                  f"свободно {free / 1024 ** 3:.1f} ГБ")

    tmp = tmp_path(path)
    with tempfile.TemporaryDirectory(prefix="mkv-strip-") as work:
        if _chapter_count(src) and _linked_segments(tools.mkvextract, path, Path(work)):
            return StripResult(False, "главы ссылаются на другие файлы (связанные "
                                      "сегменты) - такой файл не трогаю")

    def fail(message: str) -> StripResult:
        _remove(tmp)
        return StripResult(False, message)

    segment = ((src.get("container") or {}).get("properties") or {}).get("segment_uid")
    percent = (lambda p: progress(0.95 * p / 100)) if progress else None
    code, out = trim.run_mkvtool(mkvmerge_args(tools.mkvmerge, path, tmp, drop_ids, segment),
                                 percent, cancel)
    if code is None:
        _remove(tmp)
        return StripResult(False, "отменено", cancelled=True)
    if code not in (0, 1):
        # «#GUI#error …» — сообщение без служебной приставки
        text = " ".join(re.sub(r"^#GUI#\w+\s*", "", line).strip() for line in out[-3:])
        return fail(f"mkvmerge: {text[-300:] or 'код ' + str(code)}")

    new = trim.identify(tools.mkvmerge, tmp)
    if new is None:
        return fail("mkvmerge не прочитал результат")
    problems = compare(src, new, drop_ids)
    if problems:
        return fail("не сошлось с оригиналом: " + "; ".join(problems[:4]))
    new_size = tmp.stat().st_size
    if new_size >= size:
        return fail("новый файл не меньше оригинала")

    try:
        shutil.copymode(path, tmp)       # права как у оригинала (на шаре может не выйти)
    except OSError:
        pass
    problem = trim.replace_original(tmp, path, before)
    if problem:
        return StripResult(False, problem)
    if progress:
        progress(1.0)
    names = ", ".join(t.label() for t in drop)
    return StripResult(True, f"удалено: {names} (−{(size - new_size) / 1024 ** 2:.0f} МБ)",
                       saved=size - new_size)


def strip_file_retrying(path, drop, tools: Tools, progress=None, cancel=None,
                        waiting=None) -> StripResult:
    """strip_file, который переживает обрыв сети (см. trim.trim_file_retrying)."""
    def attempt():
        res = strip_file(path, drop, tools, progress, cancel)
        return res.ok or res.cancelled, res

    res, cancelled = trim.retry_on_drop(path, attempt, cancel, waiting,
                                        cleanup=lambda: _remove(tmp_path(path)))
    if cancelled:
        return StripResult(False, f"отменено без сети - если рядом остался "
                                  f"{tmp_path(path).name}, его можно удалить", cancelled=True)
    return res
