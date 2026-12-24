"""Генерация EDL-файлов для авто-пропуска интро/титров в Kodi.

Kodi читает `<video>.edl` рядом с видео (то же имя, расширение `.edl`). Формат —
текст «start end action», где для интро/титров используем action 3 (commercial
break): Kodi авто-пропускает сегмент один раз за сеанс, при этом можно отмотать
назад. Время — в секундах. Строки, начинающиеся с `##`, — комментарии (Kodi v19+).
См. https://kodi.wiki/view/Edit_decision_list.

Модуль делится на две части:
  - каркас: парсинг S/E, группировка по сезонам, padding, запись .edl, фича «первая
    серия сезона» (интро оставляем видимым);
  - автодетект (detect_season внизу): достаёт из файлов звук и кадры (ffmpeg, fpcalc)
    и раскладывает найденное по сериям. Сам поиск общего куска — в detect.py.

Каркас не зависит ни от fpcalc, ни от numpy и пригоден для юнит-тестов.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path

import detect

# action 3 = commercial break: авто-пропуск один раз, с возможностью отмотать назад.
EDL_ACTION_SKIP = 3

# Насколько конец титров должен не доходить до конца файла, чтобы считать его
# заданным руками, а не «до конца». Время в .edl пишется с тремя знаками, а
# длительность из ffprobe может отличаться на доли секунды — секунды хватает.
END_EPS = 1.0

_HERE = Path(__file__).resolve().parent


# --------------------------------------------------------------------------- #
# Разбор имени: сезон / эпизод
# --------------------------------------------------------------------------- #

# Ловит S01E01, s1e1, "S01.E01", "1x01". Первая группа — сезон, вторая — эпизод.
_SXXEYY = re.compile(r"[Ss](\d{1,2})[\s._-]*[Ee](\d{1,3})")
_NxNN = re.compile(r"(?<!\d)(\d{1,2})[xX](\d{1,3})(?!\d)")


def parse_season_episode(path) -> tuple[int | None, int | None]:
    """Возвращает (season, episode) из имени файла или (None, None)."""
    stem = Path(path).stem
    m = _SXXEYY.search(stem) or _NxNN.search(stem)
    if m:
        return int(m.group(1)), int(m.group(2))
    return None, None


def group_by_season(paths) -> dict[int | None, list[Path]]:
    """Группирует пути по номеру сезона (сортировка внутри — по эпизоду)."""
    groups: dict[int | None, list[Path]] = {}
    for p in paths:
        season, _ = parse_season_episode(p)
        groups.setdefault(season, []).append(Path(p))
    for season in groups:
        groups[season].sort(key=lambda p: (parse_season_episode(p)[1] or 0, p.name))
    return groups


def detect_groups(paths, joint: bool = False) -> dict[int | None, list[Path]]:
    """Группы для детекта: серии по сезонам (`group_by_season`).

    `joint` — серии выделены вместе: спецвыпуски, выделенные с сериями одного сезона,
    сравниваются в его группе (после его серий). OVA, что идёт серией сезона, —
    у «High School DxD New» S00E11 с теми же интро и титрами — одна в «сезоне 0»
    сравнить не с чем («нужно ≥2 серий в сезоне»). В выделении сезонов больше одного —
    спецвыпуски отдельно, как без выделения: к какому их, не понять."""
    groups = group_by_season(paths)
    regular = [s for s in groups if s not in (0, None)]
    if joint and 0 in groups and len(regular) == 1:
        groups[regular[0]] += groups.pop(0)
    return groups


# --------------------------------------------------------------------------- #
# Сегменты и padding
# --------------------------------------------------------------------------- #

@dataclass
class Segment:
    start: float
    end: float

    @property
    def length(self) -> float:
        return max(0.0, self.end - self.start)


@dataclass
class Padding:
    """Ручной сдвиг границ (в секундах) поверх автодетекта, на весь сезон.

    Отрицательный сдвиг начала = начать пропуск раньше; положительный конца =
    отпустить пропуск позже. По умолчанию нули (границы как нашёл детект).
    """
    intro_start: float = 0.0
    intro_end: float = 0.0
    outro_start: float = 0.0
    outro_end: float = 0.0


def apply_padding(seg: Segment | None, pad_start: float, pad_end: float,
                  duration: float | None = None) -> Segment | None:
    """Сдвигает границы сегмента, зажимая в [0, duration]. None → None."""
    if seg is None:
        return None
    start = max(0.0, seg.start + pad_start)
    end = seg.end + pad_end
    if duration is not None:
        end = min(end, duration)
    if end <= start:
        return None
    return Segment(start, end)


# --------------------------------------------------------------------------- #
# Модель серии и «первая серия сезона»
# --------------------------------------------------------------------------- #

@dataclass
class EpisodeEdl:
    path: Path
    season: int | None = None
    episode: int | None = None
    duration: float | None = None
    intro: Segment | None = None      # найденное/заданное интро (до фичи первой серии)
    outro: Segment | None = None
    # Конец титров задан руками, а не «до конца файла». Такой конец главнее общей
    # галки outro_to_end: иначе указанное время молча растягивалось бы до конца
    # файла и сцена после титров всё равно проглатывалась бы.
    outro_fixed_end: bool = False
    recap: Segment | None = None      # начальный recap «в предыдущих сериях» (0..X), вручную
    note: str = ""                    # диагностика детекта (для показа в таблице)
    check: bool = False               # детект просит посмотреть серию глазами (см. note)
    chapters: int = 0                 # сколько глав уже в файле (из скана, см. core.MkvFile)
    tail: float | None = None         # на сколько файл длиннее своего видео (см. trim.py)

    audio_langs: list[str] = field(default_factory=list)  # языки аудиодорожек по порядку

    # Что лежит в .edl рядом с серией — готовые границы, с отступами, как в файле. С ними
    # страница сравнивает то, что запишется (`planned_segments`). Все три None — .edl нет.
    file_recap: Segment | None = None
    file_intro: Segment | None = None
    file_outro: Segment | None = None
    # Какие из recap/intro/outro просто взяты из .edl: поиск их не нашёл, руками не задавали.
    as_written: set[str] = field(default_factory=set)

    @classmethod
    def from_path(cls, path, duration: float | None = None,
                  audio_langs: list[str] | None = None) -> "EpisodeEdl":
        s, e = parse_season_episode(path)
        return cls(Path(path), season=s, episode=e, duration=duration,
                   audio_langs=list(audio_langs or []))


def is_first_of_season(ep: EpisodeEdl) -> bool:
    return ep.episode == 1


def effective_intro(ep: EpisodeEdl, keep_first_intro: bool) -> Segment | None:
    """Интро с учётом фичи первой серии: у E01 сезона интро оставляем видимым."""
    if keep_first_intro and is_first_of_season(ep):
        return None
    return ep.intro


# --------------------------------------------------------------------------- #
# Формирование и запись .edl
# --------------------------------------------------------------------------- #

def edl_path(video_path) -> Path:
    return Path(video_path).with_suffix(".edl")


def has_external_edl(video_path) -> bool:
    return edl_path(video_path).is_file()


def format_edl(intro: Segment | None, outro: Segment | None,
               recap: Segment | None = None) -> str:
    """Текст .edl из сегментов. Пустая строка, если все None."""
    lines: list[str] = []
    if recap is not None:
        lines.append("## Recap (в предыдущих сериях)")
        lines.append(f"{recap.start:.3f}\t{recap.end:.3f}\t{EDL_ACTION_SKIP}")
    if intro is not None:
        lines.append("## Intro")
        lines.append(f"{intro.start:.3f}\t{intro.end:.3f}\t{EDL_ACTION_SKIP}")
    if outro is not None:
        lines.append("## Outro / Credits")
        lines.append(f"{outro.start:.3f}\t{outro.end:.3f}\t{EDL_ACTION_SKIP}")
    return "\n".join(lines) + "\n" if lines else ""


def write_edl(video_path, intro: Segment | None, outro: Segment | None,
              recap: Segment | None = None) -> Path | None:
    """Пишет `<video>.edl` рядом с видео. Возвращает путь или None (нечего писать)."""
    text = format_edl(intro, outro, recap)
    if not text:
        return None
    p = edl_path(video_path)
    p.write_text(text, encoding="utf-8")
    return p


def delete_edl(video_path) -> bool:
    """Удаляет .edl, если он есть. True — если файл был удалён."""
    p = edl_path(video_path)
    if p.is_file():
        p.unlink()
        return True
    return False


def read_edl(video_path) -> tuple[Segment | None, Segment | None, Segment | None]:
    """Читает `<video>.edl` обратно в сегменты → (recap, intro, outro).

    Свои файлы разбираются точно — по комментариям-маркерам `## Recap` /
    `## Intro` / `## Outro` перед строками (их пишет format_edl). Чужой .edl без
    маркеров классифицируем эвристикой: сегмент, начинающийся с нуля, — интро,
    с наибольшим началом — титры, остальное игнорируем.
    Нечитаемый/битый файл → (None, None, None).
    """
    p = edl_path(video_path)
    try:
        # Чужой файл бывает и не в UTF-8: числам в нём кодировка не важна.
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None, None, None

    recap = intro = outro = None
    unmarked: list[Segment] = []
    marker = ""
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("##"):
            marker = line.casefold()
            continue
        parts = line.split()
        if len(parts) < 3:
            continue
        try:
            start, end = float(parts[0]), float(parts[1])
        except ValueError:
            continue
        if end <= start:
            continue
        seg = Segment(start, end)
        if "recap" in marker:
            recap = seg
        elif "intro" in marker:
            intro = seg
        elif "outro" in marker or "credits" in marker:
            outro = seg
        else:
            unmarked.append(seg)
        marker = ""

    if unmarked:
        unmarked.sort(key=lambda s: s.start)
        if intro is None and unmarked[0].start < 1.0:
            intro = unmarked.pop(0)
        if outro is None and unmarked:
            outro = unmarked.pop()
        if intro is None and unmarked:
            intro = unmarked.pop(0)
    return recap, intro, outro


def final_outro(ep: EpisodeEdl, padding: Padding,
                outro_to_end: bool = True) -> Segment | None:
    """Титры с учётом отступов и того, тянуть ли их до конца файла.

    Обычно после титров ничего нет, и пропуск честнее вести до самого конца —
    иначе Kodi отдаст последние секунды чёрного экрана. Но там, где после титров
    идёт сцена (post-credits), так она бы тоже проглатывалась: для этого
    outro_to_end=False оставляет найденную границу, к которой применён
    padding.outro_end.

    Галка — политика на случай «конец неизвестен». Если конец задан руками
    (ep.outro_fixed_end), он главнее: растягивать до конца файла именно то время,
    которое пользователь только что вписал, значит молча его отменить.
    """
    outro = apply_padding(ep.outro, padding.outro_start, padding.outro_end, ep.duration)
    if outro is not None and outro_to_end and ep.duration and not ep.outro_fixed_end:
        outro = Segment(outro.start, ep.duration)
    return outro


def planned_segments(ep: EpisodeEdl, padding: Padding, keep_first_intro: bool,
                     outro_to_end: bool = True):
    """Что запишется в .edl серии: (recap, intro, outro) — с отступами и фичей первой серии."""
    intro = apply_padding(effective_intro(ep, keep_first_intro),
                          padding.intro_start, padding.intro_end, ep.duration)
    return ep.recap, intro, final_outro(ep, padding, outro_to_end)


def build_and_write(ep: EpisodeEdl, padding: Padding, keep_first_intro: bool,
                    outro_to_end: bool = True) -> Path | None:
    """Применяет padding + фичу первой серии и пишет .edl для одной серии."""
    recap, intro, outro = planned_segments(ep, padding, keep_first_intro, outro_to_end)
    return write_edl(ep.path, intro, outro, recap)


# --------------------------------------------------------------------------- #
# Поиск fpcalc (Chromaprint) — для автодетекта
# --------------------------------------------------------------------------- #

# Запасные папки на случай, если инструмента нет в PATH. На macOS это основной
# случай: GUI, запущенный из Dock или Finder, получает от launchd урезанный PATH
# (/usr/bin:/bin:/usr/sbin:/sbin) — brew-каталогов там нет, и shutil.which не
# находит fpcalc, даже когда он установлен. На Windows PATH тот же, что в консоли,
# а fpcalc.exe и так лежит портативным в assets/, так что искать больше негде.
_TOOL_DIRS = [] if os.name == "nt" else ["/opt/homebrew/bin", "/usr/local/bin"]


def _find_tool(name: str) -> str | None:
    exe = name + ".exe" if os.name == "nt" else name
    found = shutil.which(name) or shutil.which(exe)
    if found:
        return found
    for d in _TOOL_DIRS:
        cand = os.path.join(d, exe)
        if os.path.isfile(cand):
            return cand
    return None


def find_fpcalc() -> str | None:
    """Ищет fpcalc: сперва портативный в assets/, затем в PATH и папках brew."""
    exe = "fpcalc.exe" if os.name == "nt" else "fpcalc"
    local = _HERE / "assets" / exe
    if local.is_file():
        return str(local)
    return _find_tool("fpcalc")


def find_ffmpeg() -> str | None:
    return _find_tool("ffmpeg")


def find_ffprobe() -> str | None:
    return _find_tool("ffprobe")


def cpu_limit(root: str = "/sys/fs/cgroup") -> float | None:
    """Сколько ядер разрешено контейнеру лимитом Docker (cgroup): 1.0 — одно ядро.
    None — лимита нет (или это не Linux). `os.cpu_count()` лимита не видит: в
    контейнере он отвечает числом ядер всей машины."""
    base = Path(root)
    try:
        quota, period = (base / "cpu.max").read_text().split()[:2]              # cgroup v2
    except (OSError, ValueError):
        try:                                                                     # cgroup v1
            quota = (base / "cpu" / "cpu.cfs_quota_us").read_text().strip()
            period = (base / "cpu" / "cpu.cfs_period_us").read_text().strip()
        except OSError:
            return None
    try:
        q, p = int(quota), int(period)
    except ValueError:              # «max» — лимита нет
        return None
    return q / p if q > 0 and p > 0 else None


def cpu_hint() -> str:
    """Предупреждение, когда контейнеру дано меньше ядер, чем занимает поиск заставок
    (detect_season гонит до 4 процессов): на одном ядре из четырёх он вчетверо дольше."""
    cores = os.cpu_count() or 1
    limit = cpu_limit()
    if limit is None or limit > min(4, cores) - 0.05:
        return ""
    return (f"У контейнера лимит процессора: {limit:g} из {cores} ядер - «Определить автоматически» "
            "идёт медленнее, чем могло бы. Лимит снимается в настройках контейнера "
            "(в ZimaOS: «⋯» → Manage → Advanced → Resources → CPU → Unlimited).")


def missing_tools() -> list[str]:
    """Каких инструментов автодетекта не хватает: ['fpcalc', 'ffmpeg'] или []."""
    return [n for n, f in (("fpcalc", find_fpcalc()), ("ffmpeg", find_ffmpeg())) if not f]


def install_hint(names) -> str:
    """Человеческая подсказка «как поставить» для списка из missing_tools()."""
    if not names:
        return ""
    listed = " и ".join(names)
    if os.name == "nt":
        if names == ["fpcalc"]:
            return ("Не найден fpcalc (Chromaprint). Положите fpcalc.exe в assets/ "
                    "или добавьте Chromaprint в PATH.")
        return f"Не найдены: {listed}. Установите их и добавьте в PATH."
    pkgs = " ".join({"fpcalc": "chromaprint", "ffmpeg": "ffmpeg"}[n] for n in names)
    return f"Не найдены: {listed}. Установите: brew install {pkgs}"


# Языки дубляжа, которые пропускаем при авто-выборе «оригинала»: на них поверх
# заставки часто проговаривают название серии, что сбивает детект. Оригинал (eng
# для западного, jpn для аниме) — чистая музыка. Украинская дорожка в раздачах —
# тоже озвучка, и стоит она обычно перед оригиналом.
_DUB_LANGS = {"rus", "ru", "ukr", "uk"}


def pick_audio_index(langs, prefer_lang: str | None = None) -> int:
    """Индекс аудиодорожки (0-based среди аудио) для детекта.

    prefer_lang — конкретный код языка (напр. 'eng'); None — «оригинал (авто)»:
    первая дорожка не на языке дубляжа. Всегда возвращает валидный индекс (0 —
    запасной, если ничего не подошло).
    """
    norm = [(l or "").lower() for l in langs]
    if prefer_lang:
        pl = prefer_lang.lower()
        for i, l in enumerate(norm):
            if l == pl:
                return i
        # запрошенного языка нет — падаем в авто-логику ниже
    for i, l in enumerate(norm):          # первая не-дубляж и не «неизвестный»
        if l not in _DUB_LANGS and l not in ("", "und"):
            return i
    for i, l in enumerate(norm):          # запасной: любая не-дубляж
        if l not in _DUB_LANGS:
            return i
    return 0


# --------------------------------------------------------------------------- #
# Автодетект интро/титров (аудио-фингерпринтинг)
# --------------------------------------------------------------------------- #
#
# Идея (как в Jellyfin intro-skipper): интро и титры — это повторяющийся между
# сериями сезона кусок. Для каждой серии берём окно у начала (интро) и у конца
# (титры), считаем Chromaprint-отпечаток звука и ищем кусок, общий с другими
# сериями, — со сдвигом, чтобы поймать «плавающую» из-за cold open заставку. Потом
# границы сверяются по кадрам: звук даёт их с точностью около секунды, картинка —
# до кадра. Как именно — в detect.py; здесь извлечение и раскладка по сериям.

_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

# Параметры детекта по умолчанию (подобраны под сериалы/мультсериалы ~20–45 мин).
# Пороги сравнения — в detect.py.
INTRO_WINDOW = 240.0          # сек от начала, где ищем интро
OUTRO_WINDOW = 240.0          # сек от конца, где ищем титры
WIDE_INTRO = 600.0            # окно для серий, где заставка в обычном не нашлась
WIDE_OUTRO = 420.0
# Граница по одному звуку — к ближайшей смене плана: где её искать относительно звука, с.
# Музыка вступает раньше картинки, поэтому начало ищем больше вперёд, конец — больше назад
# (замер на эталонах, `notes/edl-замеры/snap_exp.py`).
SNAP_START = (0.7, 2.5)       # начало пропуска: до звука, после него
SNAP_END = (1.0, 0.7)         # конец пропуска: до звука, после него
TAIL_EXTRA_S = 20.0           # после титров осталось на столько больше обычного — там, похоже, сцена
SHORT_SHARE = 0.8              # заставка короче этой доли обычной в сезоне — нашёлся только её кусок
TAIL_SAME_S = 3.0              # остатки серий расходятся не больше чем на столько в обе стороны — одинаковые


def _run(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, creationflags=_CREATE_NO_WINDOW)


# --------------------------------------------------------------------------- #
# Кэш отпечатков
# --------------------------------------------------------------------------- #
#
# Отпечаток считается из нескольких минут звука, но чтобы добраться до звука в
# MKV, ffmpeg вынужден прочитать весь этот кусок вместе с видео: дорожки в
# контейнере переплетены. На сетевой шаре это сотни мегабайт на окно и почти всё
# время детекта — при том, что от прогона к прогону данные те же, файл не менялся.
# Поэтому посчитанное складываем на диск и при повторном детекте берём оттуда:
# повторный запуск и подбор порогов становятся мгновенными.
#
# В ключ входит всё, от чего отпечаток зависит: файл (путь, размер, время правки),
# номер дорожки и границы окна. Пороги сравнения в ключ не входят намеренно — на
# извлечение они не влияют, и крутить их можно бесплатно.

CACHE_TTL_DAYS = 90            # записи, которых столько не касались, удаляем


def _cache_key(path, start: float, length: float, audio_index: int) -> str | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    raw = (f"v2|{os.fspath(path)}|{st.st_size}|{st.st_mtime_ns}"
           f"|{audio_index}|{start:.3f}|{length:.0f}")
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _cache_load(cache_dir, key: str):
    """(fp, dur) из кэша или None. Битую или чужую запись молча игнорируем."""
    import numpy as np
    f = Path(cache_dir) / f"{key}.json"
    try:
        data = json.loads(f.read_text("utf-8"))
        fp = np.frombuffer(base64.b64decode(data["fp"]), dtype="<u4").astype(np.uint32)
    except Exception:  # noqa: BLE001 — нет файла, битый JSON, чужой формат: считаем заново
        return None
    if fp.size == 0:
        return None
    try:
        os.utime(f, None)      # запись живая — по этой метке чистим старьё
    except OSError:
        pass
    return fp, data.get("dur")


def _cache_store(cache_dir, key: str, fp, dur) -> None:
    import numpy as np  # noqa: F401 — нужен вызывающему, здесь только для симметрии
    d = Path(cache_dir)
    try:
        d.mkdir(parents=True, exist_ok=True)
        payload = {"fp": base64.b64encode(fp.astype("<u4").tobytes()).decode("ascii"),
                   "dur": dur}
        tmp = d / f"{key}.tmp"
        tmp.write_text(json.dumps(payload), "utf-8")
        tmp.replace(d / f"{key}.json")   # подмена целиком: недописанного файла не увидим
    except Exception:  # noqa: BLE001 — кэш это ускорение, а не обязанность
        pass


def prune_cache(cache_dir, ttl_days: int = CACHE_TTL_DAYS) -> int:
    """Удаляет записи, которых давно не касались. Возвращает число удалённых."""
    cutoff = time.time() - ttl_days * 86400
    removed = 0
    try:
        entries = list(Path(cache_dir).glob("*.json"))
    except OSError:
        return 0
    for f in entries:
        try:
            if f.stat().st_mtime < cutoff:
                f.unlink()
                removed += 1
        except OSError:
            pass
    return removed


def _extract_fp(ffmpeg: str, fpcalc: str, path, start: float, length: float,
                audio_index: int = 0, cache_dir=None):
    """Отпечаток куска звука [start, start + length) → (np.uint32 array | None, из_кэша).

    cache_dir=None отключает кэш и всегда считает заново.
    """
    import numpy as np
    key = _cache_key(path, start, length, audio_index) if cache_dir else None
    if key:
        hit = _cache_load(cache_dir, key)
        if hit is not None:
            return hit[0], True

    tmp = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
    tmp.close()
    try:
        # Начало куска — секундой файла, а не «столько-то от конца»: так известно
        # точно, какому моменту файла соответствует каждый отпечаток.
        cp = _run([ffmpeg, "-v", "error", "-ss", f"{max(0.0, start):.3f}", "-i", str(path),
                   "-t", f"{length:.0f}", "-map", f"0:a:{audio_index}", "-ac", "1",
                   "-ar", "11025", "-y", tmp.name])
        if cp.returncode != 0:
            return None, False
        cp2 = _run([fpcalc, "-raw", "-length", "100000", tmp.name])
        fp = None
        for line in cp2.stdout.decode("utf-8", "replace").splitlines():
            if line.startswith("FINGERPRINT="):
                vals = line[len("FINGERPRINT="):].split(",")
                fp = np.array([int(x) for x in vals if x], dtype=np.uint32)
        if key and fp is not None:
            _cache_store(cache_dir, key, fp, length)
        return fp, False
    finally:
        try:
            os.unlink(tmp.name)
        except OSError:
            pass


# --------------------------------------------------------------------------- #
# Кадры для проверки границ
# --------------------------------------------------------------------------- #
#
# По числу «конец интро: 0:29» не понять, попала граница куда надо: там может
# идти ещё логотип, а может уже затемнение или сама серия. Показываем границу
# кадрами — ряд снимков вокруг неё, и всё видно сразу.
#
# PNG, а не JPEG: без потерь на тонких титрах, браузер показывает его как есть. Кадр берётся
# поиском по входу (-ss перед -i) — ffmpeg прыгает на ближайший опорный кадр и
# декодирует до нужного, читая доли секунды видео вместо всего файла.

FRAME_WIDTH = 190              # ширина снимка в точках
FRAME_HEIGHT = 107             # высота: 16:9 от ширины
FRAME_COUNT = 8                # сколько кадров в полосе
FRAME_STEP = 1.0               # шаг между ними по умолчанию, секунды


def grab_frame(ffmpeg: str, path, at: float, width: int = FRAME_WIDTH,
               height: int = FRAME_HEIGHT) -> bytes | None:
    """Кадр в указанной секунде как PNG. None — если вытащить не вышло.

    Кадр вписывается в коробку ровно width×height с чёрными полями: у сериалов
    бывает и 16:9, и 2.40:1, а полоса не должна прыгать от кадра к кадру.
    """
    box = (f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
           f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2")
    cp = _run([ffmpeg, "-v", "error", "-ss", f"{max(0.0, at):.3f}", "-i", str(path),
               "-frames:v", "1", "-vf", box, "-c:v", "png", "-f", "image2", "-"])
    return cp.stdout if cp.returncode == 0 and cp.stdout else None


def frame_times(center: float, duration: float | None, count: int = FRAME_COUNT,
                step: float = FRAME_STEP) -> list[float]:
    """Моменты для полосы вокруг границы, в пределах файла.

    Окно смещено назад на треть: у границы важнее увидеть, что идёт ПОСЛЕ неё —
    кончилась ли заставка. Упирается в край файла — сдвигаем окно целиком, а не
    прижимаем кадры к краю: иначе несколько снимков окажутся одинаковыми.
    """
    span = (count - 1) * step
    start = max(0.0, center - (count // 3) * step)
    if duration:
        start = min(start, max(0.0, duration - span - 0.1))
    return [start + i * step for i in range(count)]


def grab_frames(ffmpeg: str, path, times, width: int = FRAME_WIDTH,
                on_frame=None, stop=None) -> list[bytes | None]:
    """Кадры в указанные моменты. on_frame(i, png) зовётся по готовности каждого."""
    out: list[bytes | None] = [None] * len(times)

    def work(i):
        if stop and stop():
            return
        out[i] = grab_frame(ffmpeg, path, times[i], width)
        if on_frame and not (stop and stop()):
            on_frame(i, out[i])

    if times:
        with ThreadPoolExecutor(max_workers=min(8, len(times))) as ex:
            list(ex.map(work, range(len(times))))
    return out


# --------------------------------------------------------------------------- #
# Открыть серию в плеере на нужной секунде
# --------------------------------------------------------------------------- #
#
# Кадры отвечают на вопрос «что там», но иногда хочется просто посмотреть кусок.
# Плееры, умеющие стартовать с заданной секунды, перечислены по предпочтению.
#
# Важный нюанс macOS: у IINA есть iina-cli, но в PATH его обычно нет — symlink
# ставится вручную через меню «IINA → Install Command Line Tool…». Сам бинарник
# при этом всегда лежит внутри бандла, поэтому shutil.which его не находит, а
# запустить можно. Отсюда и поиск по явным путям, а не только по PATH.

# Два обязательных флага для IINA, оба выяснены опытом.
#
# --no-stdin: её справка честно предупреждает — «sometimes iina-cli can detect
# whether stdin has file, but sometimes not». Запущенная из программы, она
# получает нетерминальный stdin, принимает его за поданный поток и играет его
# вместо файла: наружу это выходит ошибкой «не удаётся открыть файл или поток».
#
# --mpv-resume-playback=no: IINA (и mpv) держат сохранённую позицию просмотра в
# watch_later-файлах строкой «start=<секунды>», и при возобновлении она побеждает
# --start из командной строки. Замерено через IPC mpv: просим 5-ю секунду у файла
# с сохранёнными 45 — открывается на 45. С этим флагом открывается на 5.
_PLAYERS = (
    ("IINA", ("/Applications/IINA.app/Contents/MacOS/iina-cli",),
     lambda t: ["--no-stdin", "--mpv-resume-playback=no", f"--mpv-start={t:.3f}"]),
    ("mpv", ("mpv",), lambda t: ["--no-resume-playback", f"--start={t:.3f}"]),
    ("VLC", ("vlc", "/Applications/VLC.app/Contents/MacOS/VLC",
             r"C:\Program Files\VideoLAN\VLC\vlc.exe",
             r"C:\Program Files (x86)\VideoLAN\VLC\vlc.exe"),
     lambda t: [f"--start-time={t:.0f}"]),
)


def find_player():
    """Первый доступный плеер, умеющий стартовать с секунды → (имя, путь, аргументы)."""
    for name, candidates, args in _PLAYERS:
        for cand in candidates:
            path = os.path.abspath(cand) if os.path.isfile(cand) else shutil.which(cand)
            if path:
                return name, path, args
    return None


def open_in_player(path, at: float) -> str | None:
    """Открывает файл на указанной секунде. Возвращает имя плеера или None."""
    found = find_player()
    if not found:
        return None
    name, exe, args = found
    subprocess.Popen([exe, *args(max(0.0, at)), str(path)],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, creationflags=_CREATE_NO_WINDOW)
    return name


# --------------------------------------------------------------------------- #
# Кадры для сверки границ
# --------------------------------------------------------------------------- #

_PTS_TIME = re.compile(rb"pts_time:\s*(-?[0-9.]+)")


# Аппаратное декодирование. Сверка по кадрам упирается в процессор: на 4 ядрах
# Intel N150 он декодирует 1080p HEVC 10 бит со скоростью ~135 кадров/с, и один ffmpeg
# уже занимает все ядра — больше процессов не помогают. Встроенная графика (VAAPI)
# делает то же в 2–2,6 раза быстрее, а процессор остаётся свободным. В Docker ей нужно
# устройство /dev/dri и драйвер (в образе — intel-media-va-driver).
#
# Не всякий файл графика осилит: AV1 на N150 не декодируется вовсе. Такой файл после
# первой неудачи идёт через процессор — у него не бывает, что часть кадров с графики,
# часть с процессора, а кадры других файлов на это не смотрят.
DRI_NODE = "/dev/dri/renderD128"
_hw_lock = threading.Lock()
_hw_failed: set[str] = set()        # файлы, которые графика не декодировала


def hw_device() -> str | None:
    """Устройство графики для декодирования кадров или None — декодирует процессор.

    Только Linux (Docker, сервер). MT_HWDEC=0 выключает, если графика вдруг даёт
    неверную картинку.
    """
    if os.environ.get("MT_HWDEC", "").strip().lower() in ("0", "off", "no", "false"):
        return None
    if not sys.platform.startswith("linux"):
        return None
    return DRI_NODE if os.path.exists(DRI_NODE) and os.access(DRI_NODE, os.R_OK | os.W_OK) else None


def grab_gray(ffmpeg: str, path, t0: float, t1: float, stats=None):
    """Все кадры куска видео маленькими серыми картинками → (времена, кадры) или None.

    Время кадра — его метка в файле (showinfo), а не «номер ÷ частота»: у видео с
    переменной частотой кадров счёт по номеру уплывает. Декодирует графика, если она
    есть и справляется с этим файлом, иначе процессор. stats — словарь, в который
    дописываются «hw_files» и «sw_files»: какие файлы чем декодировались.
    """
    t0 = max(0.0, t0)
    if t1 - t0 < 0.1:
        return None
    key = os.fspath(path)
    device = hw_device()
    if device and key not in _hw_failed:
        got = _grab_gray(ffmpeg, path, t0, t1, device)
        if got is not None:
            _count(stats, "hw_files", key)
            return got
        with _hw_lock:
            _hw_failed.add(key)
    got = _grab_gray(ffmpeg, path, t0, t1, None)
    if got is not None:
        _count(stats, "sw_files", key)
    return got


def _count(stats, name: str, key: str) -> None:
    if stats is not None:
        with _hw_lock:
            stats.setdefault(name, set()).add(key)


def grab_keyframes(ffmpeg: str, path, t0: float, t1: float):
    """Только ключевые кадры куска (у сериалов — раз в 2-5 с) → (времена, кадры) или None.

    Чтобы окинуть взглядом минуты видео: декодер пропускает остальные кадры, поэтому
    это быстро и на процессоре.
    """
    t0 = max(0.0, t0)
    if t1 - t0 < 0.1:
        return None
    return _grab_gray(ffmpeg, path, t0, t1, None, keyframes=True)


def _grab_gray(ffmpeg: str, path, t0: float, t1: float, device: str | None,
               keyframes: bool = False):
    import numpy as np
    w, h = detect.FRAME_W, detect.FRAME_H
    if device:
        # Графика сама ужимает кадр до 320×180 и отдаёт его в 8 битах (у HEVC 10 бит
        # тоже); дальше — тот же переход к 32×18, что и у процессора, чтобы картинка
        # не отличалась от декодированной программно.
        head = ["-hwaccel", "vaapi", "-hwaccel_device", device, "-hwaccel_output_format", "vaapi"]
        chain = "scale_vaapi=w=320:h=180:format=nv12,hwdownload,format=nv12,"
    else:
        # Кадр ужимается до 32×18 — сглаживание блоков декодеру ни к чему, а без него
        # (-skip_loop_filter) он заметно быстрее.
        head = ["-skip_loop_filter", "all"] + (["-skip_frame", "nokey"] if keyframes else [])
        chain = ""
    cp = _run([ffmpeg, "-hide_banner", "-nostats", "-loglevel", "info", *head,
               "-ss", f"{t0:.3f}", "-copyts", "-i", str(path), "-to", f"{t1:.3f}",
               "-map", "0:v:0", "-an", "-sn", "-dn",
               "-vf", f"{chain}scale={w}:{h}:flags=area,format=gray,showinfo=checksum=0",
               "-fps_mode", "passthrough", "-f", "rawvideo", "-"])
    if cp.returncode != 0 or not cp.stdout:
        return None
    times = np.array([float(x) for x in _PTS_TIME.findall(cp.stderr)])
    n = min(len(cp.stdout) // (w * h), len(times))
    if n < (1 if keyframes else 2):      # ключевой кадр и один что-то говорит
        return None
    frames = np.frombuffer(cp.stdout, dtype=np.uint8)[:n * w * h].reshape(n, h, w)
    return times[:n], frames


def nearest_cut(ffmpeg: str, path, at: float, radius: float = 2.0) -> float | None:
    """Ближайшая к моменту склейка — время первого кадра нового плана — или None."""
    got = grab_gray(ffmpeg, path, at - radius - 0.5, at + radius + 0.5)
    if got is None:
        return None
    cuts = [c for c in detect.find_cuts(*got) if abs(c - at) <= radius]
    return min(cuts, key=lambda c: abs(c - at)) if cuts else None


# --------------------------------------------------------------------------- #
# Детект сезона
# --------------------------------------------------------------------------- #

KIND_RU = {"intro": "интро", "outro": "титры", "recap": "recap"}


def _clock(s: float) -> str:
    s = max(0, int(round(s)))
    return f"{s // 60}:{s % 60:02d}"


def _quiet(note: str) -> bool:
    """Заметка только сообщает, глазами смотреть не просит: граница по звуку, в том числе
    своя — у серии своя версия вступления, и её подтвердила другая серия (`_own_bounds`)."""
    return note == "начало по звуку" or note.endswith("чем в сезоне - по звуку")


def usual_tail(tails) -> float | None:
    """Сколько обычно остаётся после титров (превью, логотипы) или None, если обычного нет.

    Обычное — то, что повторяется: одинаковый остаток хотя бы у половины серий. Середина
    по всем сериям не годится: когда сцены после титров есть у многих, за обычное сошла
    бы одна из них, а длина у сцен каждый раз своя.
    """
    import numpy as np
    tails = sorted(tails)
    best: list[float] = []
    for k, t in enumerate(tails):
        same = [x for x in tails[k:] if x - t <= 2 * TAIL_SAME_S]
        if len(same) > len(best):
            best = same
    return float(np.median(best)) if len(best) >= max(2, len(tails) / 2) else None


def detect_season(episodes, fpcalc: str, ffmpeg: str, kinds=("intro", "outro"),
                  intro_window=INTRO_WINDOW, outro_window=OUTRO_WINDOW,
                  prefer_lang: str | None = None, progress=None, stop=None,
                  cache_dir=None, stats=None, video: bool = True,
                  fingerprint=None, frames=None):
    """Проставляет intro/outro для серий ОДНОГО сезона.

    episodes — список EpisodeEdl (одного сезона, отсортированы). prefer_lang — язык
    дорожки для детекта (None = «оригинал (авто)», см. pick_audio_index).
    progress(доля 0..1, текст) — ход работы. stop() -> True прерывает работу: сезон
    остаётся как был. Заполняет ep.intro/ep.outro, ep.note и ep.check; возвращает
    тот же список.

    В ep.outro кладутся сами титры — от их начала до их конца. До конца файла пропуск
    тянет final_outro (галка «титры до конца файла»), а не детект: так видно, сколько
    длятся титры и сколько после них осталось.

    video — сверять границы по кадрам.

    cache_dir — куда складывать отпечатки (None = считать всё заново). stats —
    словарь, в который дописываются «cached» и «total» (сколько окон звука взято из
    кэша и сколько всего), «bounds» и «exact» (сколько границ поставлено и сколько
    из них сверено по кадрам), «hw_files» и «sw_files» (какие файлы декодировала
    графика, а какие процессор).

    fingerprint(ep, start, length) и frames(ep, t0, t1) — подмена извлечения звука
    и кадров (для тестов): отпечаток или None, (времена, кадры) или None.
    """
    eps = list(episodes)
    n = len(eps)
    if n < 2:
        for e in eps:
            # Спецвыпуск один — его можно сравнить с его сезоном (`detect_groups`).
            e.note = ("спецвыпуск один - выделите вместе с сериями его сезона"
                      if parse_season_episode(e.path)[0] == 0 else "нужно ≥2 серий в сезоне")
        return eps
    stats = stats if stats is not None else {}
    stopped = stop or (lambda: False)
    # ffmpeg и fpcalc — внешние процессы, гоним пачкой; ffmpeg CPU-тяжёлый, поэтому
    # пул скромнее, чем при скане.
    workers = min(4, os.cpu_count() or 1)
    audio_share, wide_share = (0.45, 0.55) if video else (0.85, 1.0)

    def say(frac: float, text: str) -> None:
        if progress:
            progress(min(1.0, frac), text)

    def windows(kind: str, length: float, who, f0: float, f1: float, label: str):
        """Отпечатки окон серий who → {серия: Window | None}; None — работу прервали."""
        def one(i):
            e = eps[i]
            start = 0.0
            if kind == "outro":
                if not e.duration:
                    return None, False
                start = max(0.0, e.duration - length)
            if fingerprint:
                fp, cached = fingerprint(e, start, length), False
            else:
                idx = pick_audio_index(e.audio_langs, prefer_lang)
                fp, cached = _extract_fp(ffmpeg, fpcalc, e.path, start, length, idx, cache_dir)
            win = detect.Window(fp, start, e.duration) if fp is not None and len(fp) > 2 else None
            return win, cached

        out = {}
        who = list(who)
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futures = {ex.submit(one, i): i for i in who}
            for done, fut in enumerate(as_completed(futures), 1):
                if stopped():
                    for f in futures:
                        f.cancel()
                    return None
                i = futures[fut]
                out[i], cached = fut.result()
                stats["total"] = stats.get("total", 0) + 1
                stats["cached"] = stats.get("cached", 0) + int(cached)
                say(f0 + (f1 - f0) * done / len(who), f"{label} {done}/{len(who)}: {eps[i].path.name}")
        return out

    # 1. Звук: окна всех серий, группы с общей заставкой. Recap (заданный руками
    #    или найденный прошлым прогоном) — не заставка: её ищем после него.
    skip = {i: e.recap.end for i, e in enumerate(eps) if e.recap is not None}
    found: dict = {}
    ident = None
    for k, kind in enumerate(kinds):
        length = intro_window if kind == "intro" else outro_window
        got = windows(kind, length, range(n), audio_share * k / len(kinds),
                      audio_share * (k + 1) / len(kinds),
                      "звук начала" if kind == "intro" else "звук конца")
        if got is None:
            return eps
        wins = [got.get(i) for i in range(n)]
        if kind == "intro":
            wins = [detect.after(w, skip.get(i, 0.0)) for i, w in enumerate(wins)]
            # Короткий общий кусок с самого начала файла — заставка канала: это recap,
            # интро ищем после него. Иначе серия, у которой интро позже окна, осталась
            # бы в группе заставки канала и широким окном не досматривалась.
            ident = detect.find_ident(wins)
            if ident is not None:
                for i, off in ident.members.items():
                    skip[i] = max(skip.get(i, 0.0), ident.end + off)
                wins = [detect.after(w, skip.get(i, 0.0)) for i, w in enumerate(wins)]
        hits, groups = detect.match_season(wins)
        found[kind] = (wins, hits, groups, {})

    # 2. Серии, где в обычном окне заставки нет: она может идти позже (длинное
    #    вступление) — ищем уже известный кусок в окне пошире.
    for kind in kinds:
        wins, hits, groups, wide = found[kind]
        length = intro_window if kind == "intro" else outro_window
        wide_len = WIDE_INTRO if kind == "intro" else WIDE_OUTRO
        # Общий кусок упёрся в край окна у всей группы (свой опенинг двух последних серий
        # начался на третьей минуте): где он кончается, не видно ни у кого, и сравнивать серии
        # надо заново — длинное окно с длинным.
        for gid, g in enumerate(groups):
            if not (g.open_end if kind == "intro" else g.open_start) or wide_len < length + 30:
                continue
            got = windows(kind, wide_len, g.members, audio_share, audio_share, "широкое окно")
            if got is None:
                return eps
            if kind == "intro":
                got = {i: detect.after(w, skip.get(i, 0.0)) for i, w in got.items()}
            if detect.regroup(g, gid, hits, got):
                for i in g.members:
                    wins[i] = got[i]
        who = [i for i in range(n) if wins[i] is not None and (hits[i] is None or hits[i].group < 0)]
        # Серии группы, у которых общий кусок выходит за край их окна (титры начались
        # раньше последних минут, заставка кончилась позже первых): граница у них
        # досчитана от группы, а своя видна только в окне пошире.
        cut = [i for i in range(n) if wins[i] is not None and hits[i] is not None
               and hits[i].group >= 0 and (hits[i].start < wins[i].base + 1.0 if kind == "outro"
                                           else hits[i].end > wins[i].end - 1.0)]
        if not groups or not (who or cut) or wide_len < length + 30:
            continue
        got = windows(kind, wide_len, who + cut, audio_share, wide_share, "широкое окно")
        if got is None:
            return eps
        for i, win in got.items():
            if kind == "intro":
                win = detect.after(win, skip.get(i, 0.0))
            if win is None:
                continue
            if i in cut:
                detect.own_bounds_in(hits[i], i, win, groups[hits[i].group], wins)
                continue
            wide[i] = win
            for gid, g in enumerate(groups):
                res = detect.match_template(win, g, wins[g.ref], gid)
                if res:
                    hits[i], g.members[i] = res
                    detect.own_bounds_in(hits[i], i, win, g, wins)
                    break

    # 3. Титров в конце нет, а звучит там опенинг (первая серия, финал): серия
    #    входит в группу опенинга своим концом — под ключом −(номер + 1).
    cross: dict = {}
    if "intro" in found and "outro" in found:
        wins_i, _, groups_i, _ = found["intro"]
        wins_o, hits_o, _, wide_o = found["outro"]
        for i in range(n):
            if hits_o[i] is not None and hits_o[i].group >= 0:
                continue
            for win in (wide_o.get(i), wins_o[i]):
                if win is None or i in cross:
                    continue
                for gid, g in enumerate(groups_i):
                    res = detect.match_template(win, g, wins_i[g.ref], gid)
                    if res:
                        cross[i] = (gid, res[1])
                        g.members[-(i + 1)] = res[1]
                        break

    # 4. Картинка: сверка границ групп по кадрам.
    refined: dict = {}
    usual_len: dict = {}           # вид → длина заставки сезона, если она стандартная
    listed: dict = {}
    earlier: dict = {}             # серия → начало титров на чёрном раньше общего звука
    if video:
        def frames_fn(reqs):
            def one(req):
                key, t0, t1 = req
                e = eps[key] if key >= 0 else eps[-key - 1]
                if e.duration:
                    t1 = min(t1, e.duration)
                if stopped():
                    return None
                return frames(e, t0, t1) if frames else grab_gray(ffmpeg, e.path, t0, t1, stats)
            with ThreadPoolExecutor(max_workers=workers) as ex:
                return list(ex.map(one, reqs))

        jobs = []
        if ident is not None and len(ident.members) >= 2:
            jobs.append(("recap", 0, "end"))          # начало у заставки канала — начало файла
        for kind in kinds:
            for gid, g in enumerate(found[kind][2]):
                if len(g.members) < 2:
                    continue
                jobs.append((kind, gid, "start"))
                jobs.append((kind, gid, "end"))
        # Серии, чьих титров звук не нашёл (музыка у каждой своя), — их досматриваем
        # по картинке: титры списком на чёрном.
        listing = [] if "outro" not in found else [
            i for i in range(n) if eps[i].duration and i not in cross
            and (found["outro"][1][i] is None or found["outro"][1][i].group < 0)]
        # Общий звук нашёл только хвост титров (логотипы, списки дубляжа) — о том, что
        # и раньше идёт текст на чёрном, узнаем после сверки кадров: сколько серий
        # проверять, пока неизвестно, поэтому в шагах — все серии групп титров.
        tail_only = [] if "outro" not in found else [
            (gid, key) for gid, g in enumerate(found["outro"][2]) for key in g.members if key >= 0]
        steps = max(1, len(jobs) + len(listing) + len(tail_only))
        for num, (kind, gid, side) in enumerate(jobs):
            if stopped():
                return eps
            g = ident if kind == "recap" else found[kind][2][gid]
            say(wide_share + (1 - wide_share) * num / steps,
                f"кадры {num + 1}/{len(jobs)}: {KIND_RU[kind]}, "
                f"{'начало' if side == 'start' else 'конец'} - серий {len(g.members)}")
            # Кто подтвердил начало своей картинкой, тому на конце хватит своей склейки.
            first = refined.get((kind, gid, "start")) if side == "end" else None
            if side == "start" or kind == "recap":
                seen: dict = {}                    # кадры группы: поиск пары и сверка просят одни и те же

                def frames_of(reqs, seen=seen):
                    new = [r for r in reqs if r not in seen]
                    seen.update(zip(new, frames_fn(new) if new else ()))
                    return [seen[r] for r in reqs]

                # Заставка стандартной длины от склейки до склейки — тогда границы известны,
                # и картинка только проверяет, что у серии заставка на месте.
                std = detect.standard_pair(g.members, g.start, g.end, frames_of) if kind != "recap" else None
            at = 0 if side == "start" else 1
            refined[(kind, gid, side)] = detect.refine_boundary(
                g.members, g.start if side == "start" else g.end, side, frames_of, stop=stop,
                inner_limit=max(10.0, min(80.0, g.length - 5.0)),
                trusted=set(first.times) - first.joined if first else (),
                fixed=std[at] if std else None,
                known={i: t[at] for i, t in std[2].items()} if std else None,
                likely=detect.standard_guess(std, side, first) if std else None,
                card=kind == "intro")
            if std:
                usual_len[kind] = std[1] - std[0]

        def keyframes_fn(e, t0, t1):
            t0 = max(0.0, t0)
            return frames(e, t0, t1) if frames else grab_keyframes(ffmpeg, e.path, t0, t1)

        def list_credits(i):
            """Титры списком на чёрном в конце серии → (начало, конец, сверено, сверено) или None."""
            e = eps[i]
            if stopped():
                return None
            t0 = max(0.0, e.duration - outro_window)
            got = keyframes_fn(e, t0, e.duration)
            run = detect.list_run(*got) if got is not None else None
            if run is None:
                return None
            times = got[0]
            k0, k1 = run
            start, end, exact_s, exact_e = float(times[k0]), e.duration, False, True
            # Граница — между редкими кадрами: смотрим там все кадры.
            if k0 > 0:
                near = frames_fn([(i, float(times[k0 - 1]), float(times[k0]) + 0.05)])[0]
                edge = detect.list_edge(*near, "start") if near is not None else None
                if edge is not None:
                    start, exact_s = edge, True
            if k1 + 1 < len(times):
                end, exact_e = float(times[k1 + 1]), False
                near = frames_fn([(i, float(times[k1]), float(times[k1 + 1]) + 0.05)])[0]
                edge = detect.list_edge(*near, "end") if near is not None else None
                if edge is not None:
                    end, exact_e = edge, True
            return start, end, exact_s, exact_e

        with ThreadPoolExecutor(max_workers=workers) as ex:
            futures = {ex.submit(list_credits, i): i for i in listing}
            for done, fut in enumerate(as_completed(futures), 1):
                i = futures[fut]
                say(wide_share + (1 - wide_share) * (len(jobs) + done) / steps,
                    f"титры по картинке {done}/{len(listing)}: {eps[i].path.name}")
                if fut.result() is not None:
                    listed[i] = fut.result()

        def earlier_start(gid, key):
            """Титры на чёрном идут и до общего звука → их настоящее начало или None."""
            g = found["outro"][2][gid]
            rs = refined.get(("outro", gid, "start"))
            at = rs.times[key] if rs is not None and key in rs.times else g.start + g.members[key]
            e = eps[key]
            if stopped():
                return None
            # Сначала пара ключевых кадров перед началом: там сцена или затемнение перед
            # эндингом — дальше не смотрим.
            probe = keyframes_fn(e, at - 20.0, at + 0.5)
            if (probe is None or detect.list_before(*probe, at, min_len=0.0) is None
                    or not detect.has_text_on_black(probe[1][probe[0] <= at])):
                return None
            got = keyframes_fn(e, at - detect.LIST_BACK_S, at + 0.5)
            k0 = detect.list_before(*got, at) if got is not None else None
            if k0 is None:
                return None
            times = got[0]
            if k0 > 0:
                near = frames_fn([(key, float(times[k0 - 1]), float(times[k0]) + 0.05)])[0]
                edge = detect.list_edge(*near, "start") if near is not None else None
                if edge is not None:
                    return edge
            return float(times[k0])

        with ThreadPoolExecutor(max_workers=workers) as ex:
            futures = {ex.submit(earlier_start, gid, key): key for gid, key in tail_only}
            for done, fut in enumerate(as_completed(futures), 1):
                say(wide_share + (1 - wide_share) * (len(jobs) + len(listing) + done) / steps,
                    f"титры на чёрном {done}/{len(tail_only)}: {eps[futures[fut]].path.name}")
                if fut.result() is not None:
                    earlier[futures[fut]] = fut.result()
    if stopped():
        return eps

    # 5. Раскладка по сериям.
    notes: dict = {i: [] for i in range(n)}

    def missing(kind: str, i: int) -> str:
        # Не нашлось — прежнее значение серии (из .edl или заданное руками) не трогаем.
        kept = " - оставлено прежнее" if getattr(eps[i], kind) is not None else ""
        return f"{KIND_RU[kind]}: не найдено{kept}"

    def bounds(kind: str, gid: int, key: int, off: float, hit):
        """Границы серии в группе → ((начало, конец, сверено, сверено), заметки) или (None, заметки)."""
        g = found[kind][2][gid]
        rs, re_ = refined.get((kind, gid, "start")), refined.get((kind, gid, "end"))
        what = "заставки" if kind == "intro" else "титров"
        start = hit.own_start if hit is not None and hit.own_start is not None else g.start + off
        end = hit.own_end if hit is not None and hit.own_end is not None else g.end + off
        out, exact_s, exact_e = [], False, False
        if rs is not None:
            if key in rs.times:
                # Сошлась с остальными позже — на секунду-другую это обычное дело
                # (у серии свой наплыв), а на десятки секунд — титры поверх сцены.
                if key in rs.joined and abs(rs.times[key] - start) > 3.0:
                    out.append(f"картинка {what} началась на {abs(rs.times[key] - start):.0f} с "
                               "позже музыки - проверьте")
                start, exact_s = rs.times[key], True
            elif key in rs.rejected:
                if key not in rs.dark:
                    return None, [f"музыка {what} идёт поверх сцены - пропуск не поставлен"]
                out.append("вместо картинки список на чёрном - границы по звуку")
        if re_ is not None and key in re_.times:
            end, exact_e = re_.times[key], True
        if exact_s and exact_e and key not in rs.joined and key not in re_.joined:
            # Одна граница на склейке, другая нет (наплыв, мелькание): вторую берём
            # от первой через общую длину — у серий группы она одна.
            length = re_.tau_of(key) - rs.tau_of(key)
            if key in re_.snapped and key not in rs.snapped:
                start = end - length
            elif key in rs.snapped and key not in re_.snapped:
                end = start + length
        if not exact_s and hit is not None and hit.own_start is not None:
            out.append(f"начало на {abs(start - g.start - off):.0f} с "
                       f"{'позже' if start > g.start + off else 'раньше'}, чем в сезоне - по звуку")
        if not exact_e and hit is not None and hit.own_end is not None:
            out.append(f"конец на {abs(end - g.end - off):.0f} с "
                       f"{'позже' if end > g.end + off else 'раньше'}, чем в сезоне - по звуку")
        if video and not exact_s and not out:
            out.append("начало по звуку")
        return (start, end, exact_s, exact_e), out

    placed: set[tuple[str, int]] = set()      # что поставил этот прогон: (вид, серия)
    loose: list[tuple[str, int, str]] = []    # границы по одному звуку: (вид, серия, "start"/"end")

    def put(kind: str, i: int, start: float, end: float, exact_s: bool, exact_e: bool,
            to_end: bool = False) -> bool:
        e = eps[i]
        start = 0.0 if start < 0.3 else start
        if e.duration:
            end = min(end, e.duration)
            # Общий звук идёт до самого края окна — титры кончаются вместе с файлом.
            if kind == "outro" and to_end and e.duration - end < 5.0:
                end, exact_e = e.duration, True
        if end - start < 1.0:
            return False
        seg = Segment(round(start, 3), round(end, 3))
        if kind == "intro":
            e.intro = seg
        else:
            e.outro, e.outro_fixed_end = seg, False
        placed.add((kind, i))
        loose.extend((kind, i, side) for side, exact in (("start", exact_s), ("end", exact_e))
                     if not exact)
        stats["bounds"] = stats.get("bounds", 0) + 2
        stats["exact"] = stats.get("exact", 0) + int(exact_s) + int(exact_e)
        return True

    # Заставка канала — в recap; заданный руками (или прошлым прогоном) не трогаем.
    if ident is not None:
        r_end = refined.get(("recap", 0, "end"))
        for key, off in ident.members.items():
            if key < 0 or eps[key].recap is not None:
                continue
            exact = r_end is not None and key in r_end.times
            end = r_end.times[key] if exact else ident.end + off
            eps[key].recap = Segment(0.0, round(end, 3))
            stats["recap"] = stats.get("recap", 0) + 1
            stats["bounds"] = stats.get("bounds", 0) + 1
            stats["exact"] = stats.get("exact", 0) + int(exact)

    for kind in kinds:
        wins, hits, groups, _ = found[kind]
        ru = KIND_RU[kind]
        for gid, g in enumerate(groups):
            for key, off in g.members.items():
                if key < 0:
                    continue
                res, why = bounds(kind, gid, key, off, hits[key])
                if res is None:
                    notes[key] += [f"{ru}: {w}" for w in why]
                    eps[key].check = True
                    continue
                start, end, exact_s, exact_e = res
                moved = kind == "outro" and key in earlier and earlier[key] < start - 1.0
                if moved:
                    start, exact_s, why = earlier[key], True, []
                if not put(kind, key, start, end, exact_s, exact_e, to_end=g.open_end):
                    notes[key].append(missing(kind, key))
                    continue
                if any(not _quiet(w) for w in why):
                    eps[key].check = True
                if not why and end - start < SHORT_SHARE * usual_len.get(kind, 0.0):
                    # Общим у этих серий оказался только кусок: опенинг финала идёт
                    # поверх сцен, и звук в них у каждой свой.
                    why.append(f"{_clock(end - start)} вместо обычных {_clock(usual_len[kind])} - проверьте")
                    eps[key].check = True
                if moved:
                    why.insert(0, "начало по картинке - текст на чёрном идёт раньше общего звука")
                notes[key] += [f"{ru}: {w}" for w in why]
        for i in range(n):
            hit = hits[i]
            if hit is not None and hit.group >= 0:
                continue
            if kind == "outro" and i in cross:
                gid, off = cross[i]
                res, why = bounds("intro", gid, -(i + 1), off, None)
                eps[i].check = True
                if res is None:
                    notes[i].append("титры: в конце серии музыка опенинга поверх сцены - "
                                    "пропуск не поставлен")
                elif put(kind, i, *res):
                    notes[i] += ["титры: в конце серии идёт опенинг - проверьте"] + [
                        f"титры: {w}" for w in why if w != "начало по звуку"]
                continue
            if kind == "outro" and i in listed:
                start, end, exact_s, exact_e = listed[i]
                if put(kind, i, start, end, exact_s, exact_e, to_end=True):
                    notes[i].append("титры: по картинке - текст на чёрном")
                    continue
            if hit is not None and put(kind, i, hit.start, hit.end, False, False, to_end=hit.open_end):
                notes[i].append(f"{ru}: с сезоном совпал только кусок - проверьте")
                eps[i].check = True
            elif wins[i] is None:
                notes[i].append(f"{ru}: нет отпечатка")
            else:
                notes[i].append(missing(kind, i))
    # 6. Граница, которую кадрами сверить не вышло, стоит по звуку, а он ошибается на
    #    секунду, и чаще в одну сторону: музыка вступает раньше картинки. Ставим её на
    #    ближайшую смену плана рядом (на эталонах — в 0,3 с от границы по кадрам 340 из
    #    493 вместо 13). Склейки рядом нет (наплыв, затемнение) — остаётся по звуку.
    if video and loose and not stopped():
        jobs_s = []
        for kind, i, side in loose:
            seg = eps[i].intro if kind == "intro" else eps[i].outro
            if seg is None:
                continue
            at = seg.start if side == "start" else seg.end
            before, after_ = SNAP_START if side == "start" else SNAP_END
            jobs_s.append((kind, i, side, at, at - before, at + after_))
        got_s = frames_fn([(i, lo - 0.5, hi + 0.5) for _, i, _, _, lo, hi in jobs_s])
        for (kind, i, side, at, lo, hi), got in zip(jobs_s, got_s):
            cuts = [c for c in detect.find_cuts(*got) if lo <= c <= hi] if got is not None else []
            if not cuts:
                continue
            new = min(cuts, key=lambda c: abs(c - at))
            e = eps[i]
            seg = e.intro if kind == "intro" else e.outro
            start, end = (new, seg.end) if side == "start" else (seg.start, new)
            if end - start < 1.0:
                continue
            seg = Segment(round(start, 3), round(end, 3))
            if kind == "intro":
                e.intro = seg
            else:
                e.outro = seg
            stats["exact"] = stats.get("exact", 0) + 1
            if side == "start":
                # Начало теперь на склейке — «по звуку» про него уже не скажешь.
                notes[i] = [w for w in notes[i] if w != f"{KIND_RU[kind]}: начало по звуку"]

    # Файл короче окна интро (мини-спецвыпуск в 3-4 минуты) целиком попадает и в окно
    # интро, и в окно титров: общая концовка находится дважды. Интро и титры одной серии
    # пересеклись — оставляем то, чему место по положению: во второй половине файла —
    # титры, в первой — интро.
    for i, e in enumerate(eps):
        if not {("intro", i), ("outro", i)} <= placed:
            continue
        a, b = e.intro, e.outro
        if a.end <= b.start or b.end <= a.start:
            continue
        middle = (max(a.start, b.start) + min(a.end, b.end)) / 2
        # Заметки к убранному («интро: начало по звуку») — вместе с ним.
        if e.duration and middle < e.duration / 2:
            e.outro, e.outro_fixed_end = None, False
            notes[i] = [w for w in notes[i] if not w.startswith("титры:")]
            notes[i].append("титры: совпали с интро - не поставлены")
        else:
            e.intro = None
            notes[i] = [w for w in notes[i] if not w.startswith("интро:")]
            notes[i].append("интро: совпало с титрами - не поставлено")

    # 7. Сцена после титров: у серии их конец заметно дальше от конца файла, чем обычно в
    #    сезоне. Пропуск кончается вместе с титрами, галка «до конца файла» его не тянет.
    tails = {i: e.duration - e.outro.end for i, e in enumerate(eps)
             if ("outro", i) in placed and e.outro is not None and e.duration}
    usual = usual_tail(tails.values())
    for i, tail in tails.items():
        if tail - (usual or 0.0) <= TAIL_EXTRA_S:
            continue
        # Песня кончилась, а титры идут дальше, текстом на чёрном, — это ещё не сцена.
        rest = keyframes_fn(eps[i], eps[i].outro.end + 0.5, eps[i].duration) if video else None
        if rest is not None and detect.is_list(rest[1]):
            continue
        eps[i].outro_fixed_end = eps[i].check = True
        notes[i].append(f"титры: после титров ещё {_clock(tail)}"
                        + (f" (обычно {_clock(usual)})" if usual and usual >= 1.0 else "")
                        + " - похоже, сцена: пропуск только до конца титров")
    for i, e in enumerate(eps):
        if notes[i]:
            e.note = "; ".join(([e.note] if e.note else []) + notes[i])
    return eps
