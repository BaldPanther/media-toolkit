"""Раскладка медиатеки: разбор папки, целевые имена, план переименования и его применение.

Правила раскладки взяты не из документации, а с реальной медиатеки, которую
разложил tinyMediaManager — чтобы повторный прогон по уже готовым сериалам не
переименовал ни одного файла:

    <movies>/Deadpool & Wolverine (2024)/Deadpool & Wolverine (2024).mkv
                                        /movie.nfo, poster.jpg, fanart.jpg, clearlogo.png
    <tv>/Archer (2009)/tvshow.nfo, poster.jpg, fanart.jpg, clearlogo.png
                      /season01-poster.jpg, season-specials-poster.jpg
                      /Season 01/Archer - S01E01 - Mole Hunt.mkv + .nfo + .edl
                      /Specials/Archer - S00E03 - Heart of Archness (1).mkv

На каком языке названия в именах, решает `metadata.MediaInfo.folder_title`:
здесь берётся уже готовая строка, и про настройку языка этот модуль не знает.

Файлы никуда не «переносятся» в смысле копирования: и сериал, и фильм уже лежат
в корне библиотеки, поэтому всё — переименование в пределах тома, мгновенное.
Разные тома план помечает ошибкой и не трогает.
"""
from __future__ import annotations

import collections
import os
import re
import shutil
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

import edl
import nfo

MOVIE = "movie"
TV = "tv"

VIDEO_EXTS = {".mkv", ".mp4", ".avi", ".m4v", ".ts", ".mov", ".wmv", ".mpg", ".mpeg"}
SUB_EXTS = {".srt", ".ass", ".ssa", ".sub", ".idx", ".vtt"}
# Спутники видео — переименовываются вместе с ним. Иначе уже сгенерированные
# .edl и скачанные .ru.srt отвяжутся от серий.
SIDECAR_EXTS = {".nfo", ".edl"} | SUB_EXTS
SIDECAR_SUFFIXES = ("-thumb.jpg", "-fanart.jpg", "-thumb.png")
# Отдельная озвучка «Серия 01.mka» — та же, что вшивает «Вшить в MKV» (`mux`).
AUDIO_EXTS = {".mka", ".ac3", ".eac3", ".dts", ".aac", ".flac", ".m4a", ".mp3", ".opus",
              ".ogg", ".wav", ".thd", ".mlp"}
# Отдельные дорожки видео: озвучка и субтитры (`.sup` — картинками). Рядом с видео и в
# подпапках раздачи («RUS Sound/Серия 01.mka», «RUS Subs/надписи/Серия 01.надписи.ass»)
# они переезжают вместе с ним — под новое имя, в ту же подпапку рядом с серией.
TRACK_EXTS = AUDIO_EXTS | SUB_EXTS | {".sup"}
# Шрифты к субтитрам ASS: «RUS Subs/fonts/…ttf» — общие для папки серий, едут туда же.
FONT_EXTS = {".ttf", ".otf", ".ttc"}
FONT_DIRS = {"fonts", "font", "шрифты"}

SPECIALS_DIR = "Specials"
# .nfo и превью одной серии многосерийного файла: «Show - S01E02-E03 - Title-S01E02.nfo»,
# «…-S01E02-thumb.jpg» (так их пишет экспорт Kodi). Переезжают вместе с видео; у файла
# «S01E02+E03» лишние — их убирает запись .nfo (`arrange.write_episode_nfo`).
_EPISODE_SIDECAR = re.compile(r"(?i)^-S\d{2,}E\d{2,}(?:\.nfo|-thumb\.(?:jpe?g|png))$")

# Артефакты медиатеки: не мусор, но и не спутники — переезжают в корень тайтла.
_ART_EXACT = {
    "poster.jpg", "poster.png", "fanart.jpg", "fanart.png", "banner.jpg",
    "clearart.png", "clearlogo.png", "discart.png", "disc.png", "landscape.jpg",
    "logo.png", "thumb.jpg", "keyart.jpg", "characterart.png", "folder.jpg",
    "movie.nfo", "tvshow.nfo", "theme.mp3",
}
_ART_RE = re.compile(r"(?i)^season(\d+|-specials|-all)-(poster|banner|landscape|thumb)\.(jpe?g|png)$")
_ART_DIRS = {".actors", "extrafanart", "extrathumbs"}

# Метка «не предлагать эту папку». Кладётся внутрь папки тайтла; на ручной
# прогон не влияет — только на автоматический обход библиотеки.
IGNORE_SUFFIX = ".ignore"
IGNORE_FILE = "не обрабатывать.ignore"

_SEASON_DIR_RE = re.compile(r"(?i)^season[\s._-]*(\d{1,3})$")
_SPECIALS_DIR_RE = re.compile(r"(?i)^(specials?|sps?|season[\s._-]*0+)$")
# Сезон в имени папки внутри раздачи-сборника: «[VCB-Studio] Show [S02 SPs 2020-2021]»,
# «Show.S02.1080p», «Show Season 2», «2nd Season», «Сезон 2», «[ТВ-2]». Не сезон:
# «S02E01» (серия), «S01-S03» и «Season 1-3» (диапазон).
_SEASON_TAG = re.compile(r"""(?ix)
    (?<![^\W_])(?<![-–~])(?<![-–~][\s._])      # не конец диапазона: «S01-S03»
    (?: s(\d{1,2})(?!\d)(?![\s._]*e\d)
      | (?:season|сезон)[\s._-]*(\d{1,2})(?!\d)
      | (\d{1,2})(?:st|nd|rd|th)[\s._-]*season
      | тв[\s._-]*(\d{1,2})(?!\d) )
    (?![\s._]*[-–~][\s._]*s?\d)
""")
# Папка OVA и спецвыпусков в сборнике: «[VCB-Studio] Show Memory Snow [OVA-1 SPs 2018]».
_SPECIALS_TAG = re.compile(r"(?i)(?<![^\W_])(?:ova|oad|ona|sps?|specials?|спецвыпуски?)(?![^\W_])")

# Токен, после которого в имени раздачи начинается техническая часть.
_RELEASE_TOKEN = re.compile(
    r"(?i)^(s\d{1,2}(e\d{1,3})?|season|сезон|\d{3,4}p|4k|uhd|hd|web[-.]?dl|webrip|web|"
    r"bluray|blu-ray|bdrip|brrip|bdremux|hdtv|dvdrip|dvd|remux|hdr\d*|sdr|dovi|dv|"
    r"x264|x265|h\.?264|h\.?265|hevc|avc|xvid|divx|aac\d*|ac3|eac3|dts(-hd)?|ddp?\d?|"
    r"atmos|truehd|flac|opus|10bit|8bit|repack|proper|extended|uncut|imax|complete|"
    r"multi|dual|rus|eng|jpn|jap|ukr|sub|subs|hybrid|limited|unrated)$")
_YEAR_TOKEN = re.compile(r"^[\[(]?((?:19|20)\d{2})[\])]?$")
# Метка группы, сделавшей релиз, — в квадратных скобках в начале имени: так принято
# в раздачах аниме («[Snow-Raws] …», «[SubsPlease] …»). К названию тайтла не относится.
_GROUP_TAG = re.compile(r"^\s*\[[^\]]*\]\s*")
_LETTER = re.compile(r"[^\W\d_]")

# Действия строки плана.
A_RENAME = "rename"       # видео/спутник/артефакт переезжает на целевой путь
A_KEEP = "keep"           # уже на месте
A_JUNK = "junk"           # посторонний файл: в Extras или в Корзину
A_SKIP = "skip"           # ничего сделать нельзя (нет номера серии, конфликт)

# Статусы для таблицы.
S_OK = "уже верно"
S_RENAME = "переименование"
S_MOVE = "перемещение"
S_JUNK = "мусор"
S_NOEP = "нет номера серии"
S_CONFLICT = "конфликт имён"
S_CROSSDEV = "другой том"
S_COLLECTION = "папка-сборник"


# --------------------------------------------------------------------------- #
# Имена
# --------------------------------------------------------------------------- #

# Запрещённые в имени символы, которые просто вырезаются.
_BAD_CHARS = re.compile(r'[*?"<>|\x00-\x1f]')
# Разделители, которых в имени файла быть не может: двоеточие запрещает Windows
# (и Finder рисует его слэшем), слэш не проходит нигде. Забираем вместе с
# пробелами вокруг — по ним и решается, каким дефис будет.
_SEPARATOR = re.compile(r"(\s*)[:/\\](\s*)")
# Висящий дефис от разделителя в начале или в конце названия.
_DANGLING_DASH = re.compile(r"^-\s*|\s*-$")


def _dash(m: re.Match) -> str:
    """Разделитель → дефис. Пробел хотя бы с одной стороны считается за оба:
    половинчатое «Eddie Murphy- Delirious» не нужно никому."""
    return " - " if (m.group(1) or m.group(2)) else "-"


def sanitize_name(name: str) -> str:
    """Название → безопасное имя файла/папки.

    Двоеточие и слэш становятся дефисом. Был разделитель отбит пробелом хотя бы
    с одной стороны — дефис отбивается с обеих; не отбит вовсе — дефис тоже
    остаётся без пробелов:

        «Eddie Murphy: Delirious»  → «Eddie Murphy - Delirious» (подзаголовок)
        «Re:Zero», «9:30»          → «Re-Zero», «9-30» (часть одного выражения)
        «Arrival/Departure»        → «Arrival-Departure» (пара слов)

    Пробел на месте разделителя не годится: «The Lord of the Rings The
    Fellowship of the Ring» и «9 30» читаются заметно хуже.

    Точки и пробелы в конце обрезаются — Windows такие имена не создаёт.
    """
    s = _SEPARATOR.sub(_dash, name or "")
    s = _BAD_CHARS.sub("", s)
    s = re.sub(r"\s{2,}", " ", s).strip()
    s = _DANGLING_DASH.sub("", s).strip()
    return s.rstrip(". ").strip() or "Untitled"


def season_dir_name(season: int) -> str:
    """0 → «Specials», иначе «Season NN»."""
    return SPECIALS_DIR if season == 0 else f"Season {season:02d}"


def season_poster_name(season: int) -> str:
    return "season-specials-poster.jpg" if season == 0 else f"season{season:02d}-poster.jpg"


def title_with_year(title: str, year: int | None) -> str:
    base = sanitize_name(title)
    return f"{base} ({year})" if year else base


def episode_file_name(show: str, season: int, episodes, title: str, ext: str) -> str:
    """«Archer - S01E01 - Mole Hunt.mkv». Без названия серии — «Archer - S01E01.mkv».

    `episodes` — номер или список номеров. Несколько серий в одном файле — через «+»:
    «S01E02+E03», «S14E09+E10+E11». Kodi читает из такого имени одну серию (первую) и
    показывает файл одной карточкой; диапазон «S01E02-E03» он развернул бы в две
    карточки на одно видео — и после первой проиграл бы его ещё раз. Какие серии в
    файле, программа берёт из «+E03» (`parse_episodes`), Kodi — из .nfo.
    """
    nums = [episodes] if isinstance(episodes, int) else sorted(episodes)
    tag = f"S{season:02d}" + "+".join(f"E{n:02d}" for n in nums)
    stem = f"{sanitize_name(show)} - {tag}"
    if title:
        stem += f" - {sanitize_name(title)}"
    return stem + ext


def movie_file_name(title: str, year: int | None, ext: str) -> str:
    return title_with_year(title, year) + ext


def guess_title_year(name: str, keep_group: bool = False) -> tuple[str, int | None]:
    """Имя папки/файла раздачи → (название для поиска, год).

    «Altered.Carbon.S01.2160p.NF.WEBRip.x265…» → («Altered Carbon», None)
    «Deadpool.and.Wolverine.2024.2160p.WEB-DL» → («Deadpool and Wolverine», 2024)
    Разбор обрывается на первом техническом токене: всё, что после него, — параметры
    рипа, а не название.

    Метка группы в начале («[Snow-Raws] High School DxD [BDRip …]» → «High School
    DxD») отбрасывается, если после неё остаётся название с буквами: «[REC] 2» так
    и остаётся. Бывают и названия в скобках целиком — поэтому `keep_group`: поиск,
    которому название без метки ничего не дало, повторяет с ней.
    """
    if not keep_group:
        m = _GROUP_TAG.match(name or "")
        if m:
            title, year = guess_title_year(name[m.end():], keep_group=True)
            if _LETTER.search(title):
                return title, year
    # Точки-разделители заменяем на пробелы, а точку сокращения — нет: в имени
    # раздачи точка идёт вплотную к следующему слову («Altered.Carbon»), а в
    # сокращении за ней стоит пробел («Dr. STONE»).
    raw = re.sub(r"[._]+(?!\s)", " ", name or "").strip()
    year = None
    words: list[str] = []
    for token in raw.split(" "):
        if not token:
            continue
        m = _YEAR_TOKEN.match(token)
        if m:
            year = int(m.group(1))
            break
        if _RELEASE_TOKEN.match(token.strip("[]()")):
            break
        words.append(token)
    title = " ".join(words).strip(" -–—[]()")
    if not title:                       # имя целиком техническое — отдаём как есть
        title = raw.strip(" -–—[]()")
    return re.sub(r"\s{2,}", " ", title), year


# --------------------------------------------------------------------------- #
# Разбор папки
# --------------------------------------------------------------------------- #

# Где в имени заканчивается первый номер серии. Сами значения сезона и серии
# берём у edl.parse_season_episode, чтобы разбор не разъехался между модулями;
# отсюда нужна только позиция, с которой искать продолжение.
_SE_TAG = re.compile(r"[Ss]\d{1,2}[\s._-]*[Ee]\d{1,3}|(?<!\d)\d{1,2}[xX]\d{1,3}(?!\d)")

# Продолжение номера серии после первого: «-E11», «E10», «.E11», «-02» или «+E03»
# (склеенные серии, `episode_file_name`). Голый «-NN» принимается только вплотную к
# цифрам, иначе «S01E01 - 2 Girls» было бы прочитано как вторая серия в файле.
_MORE_EP = re.compile(r"(?:[\s._-]*[Ee][\s._]*(\d{1,3})|-(\d{1,3})(?=$|[\s._-])"
                      r"|\+[Ee]?(\d{1,3}))")

# Номер серии без «S01E01» — типовое именование аниме:
# «Koukaku Kidoutai - 01 [WEB-DL AMZN 1080p AVC EAC3]», «Show E05», «Show #7».
# Перед числом обязателен явный маркер, иначе «Loaded Weapon 1 (1993)» или
# «1080p» тоже стали бы номерами серий.
_BARE_EP = re.compile(r"""
    (?:^|[\s._])                 # начало имени или разделитель
    (?: -[\s._]*                 # « - 01 »
      | [Ee][Pp]?[\s._]*         # « E01 », « EP 01 »
      | \#[\s._]* )              # « #01 »
    (\d{1,3})                    # сам номер
    (?!\d)                       # не кусок числа побольше (1080p)
    (?!\w)                       # и не начало слова
""", re.X)

# Спецвыпуск с номером раздачи: «Show SP - 01», «Show SP01», «Show OVA 2», «[Special 03]».
# Номер у такого — свой, раздачи, а не спецвыпуска TMDb: SP 01 у «High School DxD» —
# это S00E02 (`packs.release_specials`). ONA сюда не входит: ONA-сериал — обычные серии.
_RELEASE_SPECIAL = re.compile(
    r"(?i)(?<![^\W_])(sp|ova|oad|specials?|спецвыпуск)[\s._#-]*(\d{1,3})(?!\d)")


# Заставка без титров (NCOP/NCED, «non-credit») из BD-раздачи аниме: «Show NCOP1»,
# «[NCED02]», «Show New OP - 01 [BDRip …]», «Creditless Opening». Голые OP и ED — только
# заглавными и отдельным словом: «Ed, Edd n Eddy» и «Opening Night» — не заставки.
_CREDITLESS_NAME = re.compile(
    r"(?i:(?<![^\W_])(?:nc[\s._-]*(?:op|ed)|creditless|textless|non[\s._-]?credit))"
    r"|(?<![^\W_])(?:OP|ED)(?:[\s._-]*\d{1,3}[a-z]?)?(?:v\d)?(?![^\W_])")
# Папка с ними: «NC», «NCOP & NCED», «OP-ED», «Creditless», «Openings and Endings».
_CREDITLESS_WORDS = {"nc", "ncs", "ncop", "nced", "op", "ed", "oped", "creditless",
                     "textless", "opening", "openings", "ending", "endings"}


def _creditless_dir(name: str) -> bool:
    words = re.findall(r"[^\W_]+", name.casefold())
    words = [w for w in words if not w.isdigit() and w not in ("and", "clean")]
    return bool(words) and set(words) <= _CREDITLESS_WORDS


def is_creditless(path, root=None) -> bool:
    """Видео — заставка без титров (`_CREDITLESS_NAME`) или лежит в папке таких внутри
    `root`. Это не серия: «OP - 01» читалось бы первой серией и сталкивалось с настоящей.
    Файл с «S01E05» в имени — серия, как бы ни лежал."""
    path = Path(path)
    if not is_video(path) or edl.parse_season_episode(path)[1] is not None:
        return False
    if _CREDITLESS_NAME.search(path.stem):
        return True
    if root is None:
        return False
    try:
        folders = path.relative_to(root).parts[:-1]
    except ValueError:
        return False
    return any(_creditless_dir(d) for d in folders)


def release_special(path) -> tuple[str, int] | None:
    """(вид, номер) спецвыпуска с номером раздачи — «SP - 01» → ("sp", 1), «OVA 2» →
    ("ova", 2); у имени с «S00E05» и обычной серии — None. Вид разделяет нумерации:
    SP 01 и OVA 01 одной раздачи — разные спецвыпуски."""
    if edl.parse_season_episode(path)[1] is not None:
        return None
    m = _RELEASE_SPECIAL.search(Path(path).stem)
    if m is None:
        return None
    kind = m.group(1).casefold()
    return ("ova" if kind in ("ova", "oad") else "sp"), int(m.group(2))


def parse_episodes(path) -> tuple[int | None, list[int]]:
    """(сезон, список серий) из имени файла. Один файл может нести несколько.

    «Archer - S14E09-E11 - Into the Cold.mkv» → (14, [9, 10, 11]): диапазон
    раскрывается целиком — уже имеющиеся серии считаются по номерам, и десятая с
    одиннадцатой не должны выглядеть недостающими. «S01E02+E03» — так же (2, 3).
    Спецвыпуск раздачи («SP - 01») — (0, [1]) с её номером (`release_special`).
    """
    stem = Path(path).stem
    season, first = edl.parse_season_episode(path)
    special = release_special(path) if first is None else None
    if special is not None:
        return 0, [special[1]]
    if season is None or first is None:
        # «S01E01» нет — пробуем голый номер. Сезон при этом неизвестен,
        # его достаёт вызывающий: из папки «Season NN» или по раскладке тайтла.
        bare = _BARE_EP.search(stem)
        return (None, [int(bare.group(1))]) if bare else (season, [])
    match = _SE_TAG.search(stem)
    if match is None:
        return season, [first]
    nums = [first]
    pos = match.end()
    while True:
        more = _MORE_EP.match(stem, pos)
        if not more:
            break
        nums.append(int(more.group(1) or more.group(2) or more.group(3)))
        pos = more.end()
    if len(nums) > 1 and nums[-1] > nums[0]:
        return season, list(range(nums[0], nums[-1] + 1))
    return season, nums


# «Show - S02E01 - Название» → «Название». Только строгий формат медиатеки:
# хвост вроде «.2160p.NF.WEBRip» из имени раздачи названием не считается.
_EXISTING_TITLE = re.compile(r" - [Ss]\d{1,2}[Ee]\d{1,3}(?:[-+][Ee]\d{1,3})* - (.+)$")


def existing_episode_title(path) -> str:
    """Название серии, уже записанное в имени файла, — или пустая строка.

    Нужно, когда у TMDb нет такой серии. Самый частый случай — аниме: TMDb
    держит «Solo Leveling» одним сезоном из 25 серий, а на диске (нумерация
    TVDb, как у tinyMediaManager) их два по 12–13. Переименовать в таком случае
    в «Solo Leveling - S02E01.mkv» значит потерять верное название, поэтому имя
    сохраняем как есть.
    """
    m = _EXISTING_TITLE.search(Path(path).stem)
    return m.group(1).strip() if m else ""


def is_video(path: Path) -> bool:
    return path.suffix.lower() in VIDEO_EXTS and not path.name.startswith(".")


def is_art_file(path: Path) -> bool:
    n = path.name.lower()
    # Метка игнорирования мусором не считается: иначе прогон увёз бы её в
    # Extras, и папка снова начала бы предлагаться.
    return (n in _ART_EXACT or bool(_ART_RE.match(path.name))
            or n.endswith(IGNORE_SUFFIX))


def is_ignored(folder) -> bool:
    """Есть ли в папке метка «не предлагать» — любой файл с расширением .ignore."""
    try:
        return any(p.is_file() and p.name.lower().endswith(IGNORE_SUFFIX)
                   for p in Path(folder).iterdir())
    except OSError:
        return False


def write_ignore_marker(folder) -> Path:
    """Создаёт метку игнорирования. Удалить — обычным удалением файла."""
    path = Path(folder) / IGNORE_FILE
    path.write_text(
        "Пока этот файл лежит здесь, «Что не обработано» пропускает эту папку.\n"
        "Удалите его, чтобы вернуть её в список.\n"
        "Ручной прогон работает в любом случае - метка на него не влияет.\n",
        encoding="utf-8")
    return path


def season_of_dir(name: str) -> int | None:
    """«Season 02» → 2, «Specials»/«Season 00» → 0, иначе None."""
    if _SPECIALS_DIR_RE.match(name):
        return 0
    m = _SEASON_DIR_RE.match(name)
    return int(m.group(1)) if m else None


def season_of_tag(name: str) -> int | None:
    """Сезон по пометке в имени папки сборника: «[VCB-Studio] Show [S02 SPs 2020-2021]» → 2,
    «… Memory Snow [OVA-1 SPs 2018]» → 0 (OVA, спецвыпуски), без пометки или с
    диапазоном «S01-S03» — None.

    Только для папок внутри раздачи: имя папки в корне медиатеки («Show.S02.1080p»)
    так читать нельзя — по ней `_looks_like_show_folder` принял бы корень за сериал."""
    seasons = {int(next(g for g in m.groups() if g)) for m in _SEASON_TAG.finditer(name)}
    if len(seasons) == 1:
        return seasons.pop()
    if not seasons and _SPECIALS_TAG.search(name):
        return 0
    return None


def find_sidecars(video: Path, siblings=None) -> list[Path]:
    """Файлы-спутники рядом с видео: те же имя+точка и известное расширение.

    Ловит и `Show - S01E01.ru.srt`, и `Show - S01E01-thumb.jpg` — у первого между
    именем и расширением вклинивается языковой код, у второго дефис-суффикс. Отдельная
    озвучка `Show - S01E01.rus.mka` — тоже спутник.
    `siblings` — уже известные файлы той же папки; без них папка читается с диска.
    """
    stem = video.stem
    out = []
    candidates = sorted(siblings) if siblings is not None else sorted(video.parent.iterdir())
    for p in candidates:
        if p == video or (siblings is None and not p.is_file()):
            continue
        name = p.name
        if not name.startswith(stem):
            continue
        rest = name[len(stem):]
        if rest.lower().endswith(SIDECAR_SUFFIXES) or _EPISODE_SIDECAR.match(rest):
            out.append(p)
        elif rest.startswith(".") and p.suffix.lower() in SIDECAR_EXTS | TRACK_EXTS:
            out.append(p)
    return out


def _track_trees(videos, files, extras_name: str) -> dict[Path, list[Path]]:
    """Файлы подпапок каждой папки с видео, где своих видео нет («RUS Sound», «RUS
    Subs/надписи»), — там отдельные дорожки и шрифты этих видео. Так же их ищет «Вшить
    в MKV» (`mux._tree`); `Extras`, папки картинок и скрытые не в счёт: отложенное туда
    к сериям не возвращается. → {папка видео: файлы}."""
    video_dirs = {v.parent for v in videos}
    trees: dict[Path, list[Path]] = {d: [] for d in video_dirs}
    for p in files:
        for folder in video_dirs:
            if p.parent == folder or folder not in p.parents:
                continue
            rel = p.relative_to(folder).parts[:-1]
            if any(d.casefold() == extras_name.casefold() or d in _ART_DIRS
                   or d.startswith(".") for d in rel):
                continue
            if any(folder.joinpath(*rel[:i]) in video_dirs for i in range(1, len(rel) + 1)):
                continue                 # подпапка со своими видео — дорожки оттуда не эти
            trees[folder].append(p)
    return trees


def _deep_tracks(scan: Scan, files, extras_name: str) -> set[Path]:
    """Отдельные дорожки из подпапок — в спутники своих видео (`Scan.sidecars`), шрифты
    при них — в `Scan.fonts`. Дорожка — файл с именем видео и точкой в начале; подходит
    нескольким видео («Серия 1» и «Серия 1.5») — тому, чьё имя длиннее. → что забрали."""
    taken: set[Path] = set()
    trees = _track_trees(scan.videos, files, extras_name)
    for folder, tree in trees.items():
        stems = sorted(((norm(v.stem), v) for v in scan.videos if v.parent == folder),
                       key=lambda sv: -len(sv[0]))
        found = False
        for p in tree:
            if p.suffix.lower() not in TRACK_EXTS:
                continue
            name = norm(p.name)
            video = next((v for stem, v in stems
                          if name.startswith(stem) and name[len(stem):].startswith(".")), None)
            if video is not None:
                scan.sidecars[video].append(p)
                taken.add(p)
                found = True
        if found:
            fonts = [p for p in tree if p.suffix.lower() in FONT_EXTS
                     and any(d.casefold() in FONT_DIRS for d in p.relative_to(folder).parts[:-1])]
            if fonts:
                scan.fonts[folder] = fonts
                taken.update(fonts)
    return taken


@dataclass
class Scan:
    root: Path
    videos: list[Path] = field(default_factory=list)
    arts: list[Path] = field(default_factory=list)
    junk_files: list[Path] = field(default_factory=list)
    junk_dirs: list[Path] = field(default_factory=list)
    season_dirs: dict[Path, int] = field(default_factory=dict)
    sidecars: dict[Path, list[Path]] = field(default_factory=dict)
    # Размеры файлов, которых на диске может ещё не быть (см. `scan_folder`).
    sizes: dict[Path, int] = field(default_factory=dict)
    # Номера серий без маркера, угаданные по соседям (`sibling_numbers`).
    guessed: dict[Path, int] = field(default_factory=dict)
    # Шрифты к отдельным субтитрам по папкам видео (`_deep_tracks`): едут туда, куда
    # уехали серии этой папки.
    fonts: dict[Path, list[Path]] = field(default_factory=dict)

    def size_of(self, path: Path) -> int:
        if path in self.sizes:
            return self.sizes[path]
        try:
            return path.stat().st_size
        except OSError:
            return 0

    def episodes_of(self, video: Path) -> tuple[int | None, list[int]]:
        """(сезон, серии) видео: из имени, номер — и по соседям, сезон — и по папке."""
        season, numbers = parse_episodes(video)
        if not numbers and video in self.guessed:
            numbers = [self.guessed[video]]
        if season is None:
            season = self.season_dirs.get(video.parent)
        if season is None and numbers and not any(self.season_dirs.values()):
            # Номер серии есть, а сезона нет и папок сезонов в тайтле тоже нет (папка
            # спецвыпусков не в счёт) — плоская раскладка одного сезона, обычное дело у аниме.
            season = 1
        return season, numbers

    def season_of(self, video: Path) -> int | None:
        return self.episodes_of(video)[0]

    def seasons(self) -> list[int]:
        found = {s for s in (self.season_of(v) for v in self.videos) if s is not None}
        found.update(self.season_dirs.values())
        return sorted(found)

    def season_sizes(self) -> dict[int, int]:
        """Сколько серий в каждом сезоне на диске.

        Считаем серии, а не файлы: многосерийный «S14E09-E11» — это три штуки.
        По этим числам выбирается подходящая разбивка в episode groups TMDb.
        """
        sizes: dict[int, int] = {}
        for v in self.videos:
            season, numbers = self.episodes_of(v)
            if season is None:
                continue
            sizes[season] = sizes.get(season, 0) + max(len(numbers), 1)
        return sizes


_DIGITS = re.compile(r"\d+")


def sibling_numbers(videos) -> dict[Path, int]:
    """Номер серии без маркера — «[VCB-Studio] Show 08 [BDRip 1080p x265 FLAC].mkv».

    Одно такое имя ничего не говорит («Loaded Weapon 1 (1993)»), а у серий одной
    папки всё одинаковое, кроме одного числа, — оно и есть номер серии. Файлы с
    другим шаблоном имени (спецвыпуски, NCOP) образуют свою группу.
    """
    groups: dict[tuple, list[Path]] = {}
    for v in videos:
        v = Path(v)
        if not parse_episodes(v)[1]:
            groups.setdefault((v.parent, tuple(_DIGITS.split(v.stem))), []).append(v)
    out: dict[Path, int] = {}
    for vids in groups.values():
        if len(vids) < 2:
            continue
        nums = [_DIGITS.findall(v.stem) for v in vids]
        varying = [i for i in range(len(nums[0])) if len({n[i] for n in nums}) > 1]
        if len(varying) != 1:
            continue
        values = [int(n[varying[0]]) for n in nums]
        if len(set(values)) == len(values) and max(values) < 1000:
            out.update(zip(vids, values))
    return out


def _list_tree(root: Path, extra: dict[Path, int], sizes: dict[Path, int]):
    """Файлы и папки под `root`: с диска плюс `extra`. → (файлы, папки), по порядку.

    Один и тот же файл с диска и из `extra` может прийти в разной юникод-форме
    (SMB отдаёт NFD, API — NFC), поэтому сводятся они по `norm`, и остаётся
    путь с диска. Пути из `extra` пересаживаются на `root` как он есть, чтобы
    дальше работал `relative_to`.
    """
    files: dict[str, Path] = {}
    dirs: dict[str, Path] = {}
    if root.is_dir():
        for path in root.rglob("*"):
            (dirs if path.is_dir() else files)[norm(path)] = path
    root_key = norm(root)
    for path, size in extra.items():
        base = next((p for p in path.parents if norm(p) == root_key), None)
        if base is None:
            continue
        rel = path.parts[len(base.parts):]
        key = norm(root.joinpath(*rel))
        files.setdefault(key, root.joinpath(*rel))
        sizes[files[key]] = size
        # Недокачанный файл qBittorrent может держать как «Серия.mkv.!qB».
        files.pop(key + ".!qB", None)
        for n in range(1, len(rel)):
            d = root.joinpath(*rel[:n])
            dirs.setdefault(norm(d), d)
    return sorted(files.values()), sorted(dirs.values())


def scan_folder(folder, extra=None, extras_name: str = "Extras") -> Scan:
    """Обходит папку тайтла: видео, спутники, артефакты медиатеки, мусор.

    Спутники в результат не попадают отдельной строкой — они привязаны к своему
    видео и переезжают вместе с ним (`Scan.sidecars`), как и отдельные дорожки из
    подпапок раздачи (`_deep_tracks`). Заставки без титров (`is_creditless`) — не
    видео, а мусор: уедут в `Extras`. Видео, что уже лежат в `Extras` (прежняя версия
    фильма, бонусы), — тоже не фильм и не серии: остаются там.

    `extra` — {путь: размер} файлов, которых на диске может ещё не быть: раздача
    qBittorrent знает весь свой список сразу, а серии создаёт по мере загрузки.
    `extras_name` — папка Extras тайтла (`Settings.extras_folder`).
    """
    root = Path(folder)
    scan = Scan(root=root)
    extra = extra or {}
    if root.is_file() or root in extra:
        scan.videos = [root] if is_video(root) else []
        scan.root = root.parent
        if root in extra:
            scan.sizes[root] = extra[root]
        if scan.videos and root.parent.is_dir():
            scan.sidecars[root] = find_sidecars(root)
        return scan

    files, dirs = _list_tree(root, extra, scan.sizes)
    by_dir: dict[Path, list[Path]] = {}
    for path in files:
        by_dir.setdefault(path.parent, []).append(path)
    sidecars: set[Path] = set()
    for path in files:
        if (is_video(path) and not is_creditless(path, root)
                and path.relative_to(root).parts[0] != extras_name):
            scan.videos.append(path)
            scan.sidecars[path] = find_sidecars(path, by_dir[path.parent])
            sidecars.update(scan.sidecars[path])
    sidecars |= _deep_tracks(scan, [p for p in files if p not in sidecars], extras_name)
    videos = set(scan.videos)
    scan.guessed = sibling_numbers(scan.videos)
    for path in dirs:
        s = season_of_dir(path.name)
        if s is None and any(is_video(p) for p in by_dir.get(path, ())):
            s = season_of_tag(path.name)     # папка сезона в сборнике: «… [S02 SPs 2020-2021]»
        if s is not None:
            scan.season_dirs[path] = s
    for path in files:
        if path in sidecars or path in videos:
            continue
        if is_art_file(path):
            scan.arts.append(path)
        elif any(part in _ART_DIRS for part in path.relative_to(root).parts[:-1]):
            scan.arts.append(path)
        elif path.name.startswith("."):
            continue                     # .DS_Store и прочая служебка — не наше дело
        else:
            scan.junk_files.append(path)
    for path in dirs:
        if path.name not in _ART_DIRS and path not in scan.season_dirs:
            # Папка с сериями или с дорожками и шрифтами к ним — не мусор; с одними
            # заставками без титров («NC») — мусор целиком.
            if not any((p in videos or p in sidecars) for p in files if path in p.parents):
                scan.junk_dirs.append(path)
    return scan


def guess_kind(path, settings) -> str:
    """Фильм или сериал. Корень библиотеки из настроек — сильнейший признак."""
    p = Path(path).resolve()
    for root in settings.tv_roots:
        if _is_within(p, Path(root)):
            return TV
    for root in settings.movies_roots:
        if _is_within(p, Path(root)):
            return MOVIE
    scan = scan_folder(p)
    if scan.season_dirs:
        return TV
    for v in scan.videos:
        if edl.parse_season_episode(v)[0] is not None:
            return TV
    return TV if len(scan.videos) > 2 else MOVIE


# --------------------------------------------------------------------------- #
# Что в библиотеке ещё не обработано
# --------------------------------------------------------------------------- #

@dataclass
class Pending:
    """Папка (или одиночный файл), которую стоит прогнать через скрапер."""
    path: Path
    kind: str
    reasons: list[str] = field(default_factory=list)

    @property
    def why(self) -> str:
        return ", ".join(self.reasons)


def _has_file(folder: Path, *names: str) -> bool:
    return any((folder / n).is_file() for n in names)


def _poster_missing(folder: Path) -> bool:
    return not _has_file(folder, "poster.jpg", "poster.png")


def _videos_in(folder: Path) -> list[Path]:
    try:
        return [p for p in folder.iterdir() if p.is_file() and is_video(p)]
    except OSError:
        return []


def _subdirs(folder: Path) -> list[Path]:
    try:
        return sorted(p for p in folder.iterdir()
                      if p.is_dir() and p.name not in _ART_DIRS
                      and not p.name.startswith("."))
    except OSError:
        return []


def _check_movie(folder: Path) -> Pending | None:
    reasons = []
    if not _has_file(folder, "movie.nfo"):
        reasons.append("нет movie.nfo")
    if _poster_missing(folder):
        reasons.append("нет постера")
    return Pending(folder, MOVIE, reasons) if reasons else None


def _check_show(folder: Path, extras_name: str) -> Pending | None:
    """Сериал: есть ли tvshow.nfo, постер и .nfo у каждой серии.

    Обход всего на два уровня (сериал → сезоны → файлы) и через `iterdir`:
    библиотека лежит на сетевом диске, и рекурсивный обход целиком заметно
    медленнее.
    """
    reasons = []
    if not _has_file(folder, "tvshow.nfo"):
        reasons.append("нет tvshow.nfo")
    if _poster_missing(folder):
        reasons.append("нет постера")

    loose = _videos_in(folder)
    if loose:
        reasons.append(f"серии не разложены по сезонам: {len(loose)}")

    no_nfo = 0
    raw_dirs = []
    for sub in _subdirs(folder):
        if sub.name == extras_name:
            continue
        videos = _videos_in(sub)
        if season_of_dir(sub.name) is None:
            if videos:
                raw_dirs.append(sub.name)
            continue
        no_nfo += sum(1 for v in videos if not v.with_suffix(".nfo").is_file())
    if raw_dirs:
        reasons.append("новый сезон: " + ", ".join(raw_dirs[:3]))
    if no_nfo:
        reasons.append(f"серий без .nfo: {no_nfo}")
    return Pending(folder, TV, reasons) if reasons else None


def find_unprocessed(settings, stop=None, progress=None) -> list[Pending]:
    """Обходит корни библиотеки и собирает то, что скрапер ещё не разложил.

    Никакой базы: состояние целиком выводится из самих файлов. Отдельный список
    обработанного пришлось бы синхронизировать вручную после каждого
    переименования или удаления в Finder, и он бы врал.
    """
    found: list[Pending] = []
    roots = ([(MOVIE, r) for r in settings.movies_roots]
             + [(TV, r) for r in settings.tv_roots])
    for kind, raw_root in roots:
        root = Path(raw_root)
        if not root.is_dir():
            continue
        entries = _subdirs(root)
        loose = _videos_in(root) if kind == MOVIE else []
        total = len(entries) + len(loose)
        for i, entry in enumerate(entries, 1):
            if stop and stop():
                return found
            if progress:
                progress(i, total, entry.name)
            if is_ignored(entry):
                continue
            if kind == MOVIE:
                # Папка-сборник: фильмов внутри несколько, проверяем каждый.
                if not _videos_in(entry) and any(_videos_in(d) for d in _subdirs(entry)):
                    for inner in _subdirs(entry):
                        if is_ignored(inner):
                            continue
                        item = _check_movie(inner)
                        if item:
                            found.append(item)
                    continue
                item = _check_movie(entry)
            else:
                item = _check_show(entry, settings.extras_folder)
            if item:
                found.append(item)
        # Фильм, скачанный одним файлом прямо в корень, папки ещё не имеет.
        for video in loose:
            found.append(Pending(video, MOVIE, ["файл без папки фильма"]))
    return found


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent.resolve())
        return True
    except (ValueError, OSError):
        return False


# --------------------------------------------------------------------------- #
# План
# --------------------------------------------------------------------------- #

@dataclass
class Row:
    src: Path | None
    dst: Path | None
    action: str
    status: str
    what: str = "video"      # video | sidecar | art | junk
    note: str = ""
    selected: bool = True    # для строк мусора — галка в таблице

    @property
    def changes(self) -> bool:
        return self.action in (A_RENAME, A_JUNK)


@dataclass
class Plan:
    kind: str
    root: Path               # папка тайтла после применения плана
    rows: list[Row] = field(default_factory=list)
    unmatched: list[Path] = field(default_factory=list)   # видео без номера серии
    zero_shifted: list[int] = field(default_factory=list)  # сезоны, где счёт с 00 сдвинут
    warnings: list[str] = field(default_factory=list)      # проверить глазами (`zero_based`)
    # Папки над тайтлом, которые он покидает (папка раздачи, папка коллекции): опустели —
    # убираются вместе с прежней папкой тайтла.
    leaves: list[Path] = field(default_factory=list)

    def changed(self) -> list[Row]:
        return [r for r in self.rows if r.changes]

    def conflicts(self) -> list[Row]:
        return [r for r in self.rows if r.status in (S_CONFLICT, S_CROSSDEV)]


def norm(path) -> str:
    """Путь в единой юникод-форме для сравнения.

    macOS и SMB хранят имена в NFD («o» + комбинирующее умляут-двоеточие), а
    TMDb отдаёт NFC (готовая «ö»). Без нормализации «Auflösung.mkv» на диске и
    «Auflösung.mkv» из API считаются разными, и каждый прогон предлагал бы
    переименовать файл сам в себя. Регистр при этом важен и не трогается.
    """
    return unicodedata.normalize("NFC", str(path))


def _row_for(src: Path, dst: Path, what: str) -> Row:
    if norm(src) == norm(dst):
        return Row(src, dst, A_KEEP, S_OK, what)
    status = S_RENAME if src.parent == dst.parent else S_MOVE
    return Row(src, dst, A_RENAME, status, what)


def _add_with_sidecars(rows: list[Row], video: Path, dst: Path, sidecars: list[Path],
                       movie_extras: Path | None = None) -> None:
    """Видео и его спутники: `.nfo`, `.edl`, субтитры, превью.

    `movie_extras` задан (это фильм) — старый комплект tinyMediaManager рядом с
    видео уезжает туда мусором: `Фильм (1994).nfo` и `Фильм (1994)-fanart.jpg`
    это те же самые `movie.nfo` и `fanart.jpg`, что программа держит в папке
    тайтла, и двух комплектов быть не должно. `movie.nfo` пишется в этом же
    прогоне, так что дубль уезжает не раньше, чем появится замена; отметки
    просмотра из него вкладка «Медиатека» забирает до применения плана.

    У серий `S01E01.nfo` и `S01E01-thumb.jpg` — единственно верные имена,
    поэтому для сериала правило не включается.

    Отдельная дорожка из подпапки («RUS Sound/Серия 01.mka») остаётся в такой же
    подпапке рядом с видео: «Season 01/RUS Sound/Show - S01E01 - Title.mka».
    """
    rows.append(_row_for(video, dst, "video"))
    for side in sidecars:
        rest = norm(side.name)[len(norm(video.stem)):]
        if movie_extras is not None and side.parent == video.parent and (
                rest.lower() == ".nfo" or rest.lower().endswith(SIDECAR_SUFFIXES)):
            rows.append(Row(side, movie_extras / side.name, A_JUNK, S_JUNK, "junk",
                            note="дубль комплекта в папке тайтла"))
            continue
        where = dst.parent.joinpath(*side.parent.relative_to(video.parent).parts)
        rows.append(_row_for(side, where / (dst.stem + rest), "sidecar"))


def _font_rows(plan: Plan, scan: Scan) -> list[Row]:
    """Шрифты к отдельным субтитрам («RUS Subs/fonts») — с теми же подпапками туда, куда
    уехали серии их папки: оттуда их берёт «Вшить в MKV». Ни одна серия папки не
    разложена — шрифты остаются на месте."""
    rows = []
    for folder, fonts in scan.fonts.items():
        targets = collections.Counter(
            r.dst.parent for r in plan.rows
            if r.what == "video" and r.src is not None and r.src.parent == folder
            and r.dst is not None and r.action in (A_RENAME, A_KEEP))
        if not targets:
            continue
        target = targets.most_common(1)[0][0]
        rows += [_row_for(p, target.joinpath(*p.relative_to(folder).parts), "art")
                 for p in fonts]
    return rows


def _art_rows(scan: Scan, target_root: Path, settings) -> list[Row]:
    """Картинки и `.nfo` тайтла переезжают в его корень.

    То, что лежит в `Extras/`, остаётся там: туда уходит прежняя картинка, когда
    её заменяют выбранной вручную (`artwork.plan_art`), — под своим же именем
    `poster.jpg`. В корень она поехала бы на место новой.
    """
    rows = []
    for art in scan.arts:
        rel = art.relative_to(scan.root)
        in_extras = len(rel.parts) > 1 and rel.parts[0] == settings.extras_folder
        rows.append(_row_for(art, target_root / (rel if in_extras else art.name), "art"))
    return rows


def _junk_rows(scan: Scan, target_root: Path, settings) -> list[Row]:
    """Строки для посторонних файлов.

    То, что уже лежит в `Extras/` с прошлого прогона, мусором заново не считается:
    иначе включённая галка «удалять» снесла бы отложенное туда в прошлый раз.
    Такие файлы просто переезжают вместе с папкой тайтла.
    """
    extras_name = settings.extras_folder
    extras = target_root / extras_name
    rows = []
    for p in scan.junk_files:
        rel = p.relative_to(scan.root)
        if rel.parts and rel.parts[0] == extras_name:
            rows.append(_row_for(p, target_root / rel, "art"))
        elif any(d in p.parents for d in scan.junk_dirs):
            continue        # переедет вместе со своей папкой, отдельной строкой не дублируем
        else:
            # `.edl`, субтитры и `.nfo` со своим видео переименовываются вместе.
            # Если такой файл попал в мусор — значит видео с таким именем нет,
            # и молча увозить его в Extras нельзя: пропуск заставок и субтитры
            # к серии отвяжутся незаметно.
            note = ("заставка без титров" if is_video(p)
                    else "спутник без своего видео - проверьте имя"
                    if p.suffix.lower() in SIDECAR_EXTS else "")
            rows.append(Row(p, extras / p.name, A_JUNK, S_JUNK, "junk", note=note))
    for d in scan.junk_dirs:
        rel = d.relative_to(scan.root)
        if rel.parts and rel.parts[0] == extras_name:
            continue                    # содержимое уже обработано выше
        if any(other in d.parents for other in scan.junk_dirs):
            continue                    # вложенная в другую мусорную папку — поедет с ней
        # Видео в мусорной папке бывают только заставками без титров («NC»).
        note = ("заставки без титров" if any(is_video(p) and d in p.parents
                                             for p in scan.junk_files)
                else "папка без видео")
        rows.append(Row(d, extras / d.name, A_JUNK, S_JUNK, "junk", note=note))
    return rows


def _looks_like_show_folder(d: Path) -> bool:
    """Похожа ли папка на корень сериала: есть tvshow.nfo или папки сезонов."""
    try:
        if (d / "tvshow.nfo").is_file():
            return True
        return any(season_of_dir(c.name) is not None for c in d.iterdir() if c.is_dir())
    except OSError:
        return False


def _show_root_for(folder: Path, target_name: str) -> Path:
    """Куда ляжет сериал, если указали `folder`.

    Указать можно и папку сериала целиком, и отдельную папку одного сезона —
    и лежать она может как в корне библиотеки (свежая раздача), так и уже внутри
    готового сериала (дозагруженный второй сезон). Различаем по родителю: если он
    сам похож на папку сериала, значит указан сезон внутри неё.
    """
    base = folder.parent if _looks_like_show_folder(folder.parent) else folder
    return base if base.name == target_name else base.parent / target_name


def zero_based(placed: dict, known: dict[int, set[int]]) -> tuple[dict, dict[int, str]]:
    """Сезон, который раздача считает с нуля: «High School DxD HERO 00»…«12», а у TMDb
    те же 13 серий — с первой. Без сдвига серия 00 осталась бы без описания, а каждая
    следующая получила бы чужое — предыдущей.

    `placed` — {видео: (сезон, [серии])}, `known` — {сезон: номера серий в TMDb}. → (те
    же серии, в таких сезонах — со сдвигом на 1; {сезон: заметка} — где серия 00 есть, а
    сдвигать нельзя: число серий другое, и это, вероятно, спецвыпуск, а не начало счёта).
    """
    found: dict[int, set[int]] = {}
    for season, numbers in placed.values():
        if season:
            found.setdefault(season, set()).update(numbers)
    out, doubts = dict(placed), {}
    for season, numbers in found.items():
        theirs = known.get(season) or set()
        if 0 not in numbers or 0 in theirs:
            continue
        count = len(numbers)
        if numbers == set(range(count)) and theirs == set(range(1, count + 1)):
            for video, (s, eps) in placed.items():
                if s == season:
                    out[video] = (s, [n + 1 for n in eps])
        elif theirs:
            doubts[season] = (f"серии 00 нет в TMDb (сезон {season}: в TMDb серий {len(theirs)}, "
                              f"здесь {count}) - номера не сдвинуты, проверьте")
    return out, doubts


def build_tv_plan(folder, info, settings, overrides=None, extra=None, manual=()) -> Plan:
    """План для сериала. `overrides` — (season, episode) по путям видео; episode —
    номер или список номеров (склеенные серии режиссёрской версии: [2, 3] → «S01E02-E03»).
    `manual` — видео, чей номер задал человек: сдвиг счёта с нуля (`zero_based`) не для них.
    `extra` — файлы раздачи, которых на диске может ещё не быть (`scan_folder`)."""
    folder = Path(folder)
    scan = scan_folder(folder, extra, settings.extras_folder)
    overrides = overrides or {}
    show = info.folder_title
    target_name = title_with_year(show, info.year)
    show_root = _show_root_for(folder, target_name)

    plan = Plan(kind=TV, root=show_root)
    placed: dict[Path, tuple[int | None, list[int]]] = {}
    for video in scan.videos:
        if video in overrides:
            season, ep = overrides[video]
            placed[video] = season, sorted(ep) if isinstance(ep, (list, tuple)) else [ep]
        elif release_special(video) is None:
            placed[video] = scan.episodes_of(video)
    known_numbers: dict[int, set[int]] = {}
    for season, number in info.episodes:
        known_numbers.setdefault(season, set()).add(number)
    counted, doubts = zero_based({v: se for v, se in placed.items() if v not in manual},
                                 known_numbers)
    plan.zero_shifted = sorted({se[0] for v, se in counted.items() if se != placed[v]})
    plan.warnings += doubts.values()
    placed.update(counted)

    for video in scan.videos:
        if video not in placed:
            # «SP - 01»: номер раздачи, а не TMDb. Сопоставленный (`packs.release_specials`)
            # приходит в overrides; нет — назвать его S00E01 значило бы ошибиться.
            plan.rows.append(Row(video, None, A_SKIP, S_NOEP, "video",
                                 note="спецвыпуск раздачи - номер у TMDb не определился; "
                                      "двойной клик - задать вручную"))
            plan.unmatched.append(video)
            continue
        season, numbers = placed[video]
        if season is None or not numbers:
            plan.rows.append(Row(video, None, A_SKIP, S_NOEP, "video",
                                 note="двойной клик - задать вручную"))
            plan.unmatched.append(video)
            continue
        known = [n for n in numbers if (season, n) in info.episodes]
        if known and len(known) < len(numbers):
            # Серий из имени у TMDb меньше: «Into the Cold» у Archer — по TheTVDB три
            # части («S14E09-E11» от tinyMediaManager), у TMDb одна серия S14E09.
            numbers = known
        # Название берём у первой серии файла: так подписан и многосерийный
        # файл в уже разложенной медиатеке («S14E09-E11 - Into the Cold»).
        ep = info.episodes.get((season, numbers[0]))
        if ep:
            title = info.episode_name(ep)
            note = "" if title else "у TMDb нет названия серии - имя без названия"
        else:
            # У TMDb такой серии нет — сохраняем название, уже стоящее в имени,
            # вместо того чтобы его потерять.
            title = existing_episode_title(video)
            note = ("серии нет в TMDb - название оставлено прежним" if title
                    else "серии нет в TMDb - имя без названия")
        if season in plan.zero_shifted and video not in manual:
            note = "счёт серий с 00 - номер сдвинут на 1" + (f"; {note}" if note else "")
        elif numbers == [0] and season in doubts:
            note = doubts[season]
        dst = show_root / season_dir_name(season) / episode_file_name(
            show, season, numbers, title, video.suffix.lower())
        at = len(plan.rows)                 # строка видео, за ней — его спутники
        _add_with_sidecars(plan.rows, video, dst, scan.sidecars.get(video, []))
        if note:
            plan.rows[at].note = note

    plan.rows += _font_rows(plan, scan)
    plan.rows += _art_rows(scan, show_root, settings)
    plan.rows += _junk_rows(scan, show_root, settings)
    _mark_conflicts(plan)
    return plan


def build_movie_plan(path, info, settings, overrides=None, extra=None) -> Plan:
    """План для фильма. Путь может быть как папкой, так и одиночным файлом."""
    path = Path(path)
    scan = scan_folder(path, extra, settings.extras_folder)
    # И для одиночного файла, и для папки раздачи целевая папка фильма создаётся
    # рядом: `…/movies/Deadpool.2024.WEB-DL` и `…/movies/Deadpool.2024.mkv` дают
    # один и тот же `…/movies/Deadpool & Wolverine (2024)`. Фильм из коллекции прямо
    # в корне фильмов — в папку коллекции (`set_home`): `…/movies/Deadpool Collection/…`;
    # отмеченный «отдельно» (`info.set_off`) — наоборот, из папки-подборки в корень.
    target_name = title_with_year(info.folder_title, info.year)
    roots = [Path(r) for r in settings.movies_roots]
    plan = Plan(kind=MOVIE, root=path)
    if _file_folder(path, roots, scan):
        # Файл в своей папке прямо в корне («Релиз [BDRip]/фильм.mkv» — так отдаёт
        # qBittorrent раздачу из одного файла): фильм — эта папка, а не папка внутри неё.
        path = path.parent
        scan = scan_folder(path, extra, settings.extras_folder)
    parent = path.parent
    if release_shell(parent, roots):
        # Фильм разложен внутрь папки раздачи: она ему не подборка — выходит в корень.
        plan.leaves.append(parent)
        parent = parent.parent
    if info.in_set and any(_same_dir(parent, r) for r in roots):
        parent = set_home(parent, info, path)
    elif info.set_off and _grouping(parent, roots):
        # Выбрано «отдельно», а фильм лежит в папке-подборке — из неё в корень фильмов.
        plan.leaves.append(parent)
        parent = parent.parent
    movie_root = parent / target_name
    if path.suffix and norm(path.parent.name) == norm(target_name):
        # Одиночный файл уже в папке фильма (раздача из одного файла, разложенная
        # раньше): папка — она же, а не вложенная «Фильм (2026)/Фильм (2026)».
        movie_root = path.parent
    plan.root = movie_root

    # Папка-сборник («Scary Movie Collection» с четырьмя фильмами внутри) — не
    # один фильм. Молча признать три из четырёх «лишним видео» и увезти их в
    # Extras было бы катастрофой, поэтому просто отказываемся строить план.
    if len({v.parent for v in scan.videos}) > 1:
        for video in scan.videos:
            plan.rows.append(Row(video, None, A_SKIP, S_COLLECTION, "video",
                                 note="укажите папку одного фильма"))
        return plan

    videos = sorted(scan.videos, key=scan.size_of, reverse=True)
    for i, video in enumerate(videos):
        if i == 0:
            dst = movie_root / movie_file_name(info.folder_title, info.year,
                                               video.suffix.lower())
            _add_with_sidecars(plan.rows, video, dst, scan.sidecars.get(video, []),
                               movie_extras=movie_root / settings.extras_folder)
        else:
            # Второй видеофайл в папке фильма — трейлер, сэмпл или «бонус».
            # Сам фильм угадан по размеру, остальное уезжает в Extras.
            plan.rows.append(Row(video, movie_root / settings.extras_folder / video.name,
                                 A_JUNK, S_JUNK, "junk", note="лишнее видео в папке фильма"))
    plan.rows += _font_rows(plan, scan)
    plan.rows += _art_rows(scan, movie_root, settings)
    plan.rows += _junk_rows(scan, movie_root, settings)
    _mark_conflicts(plan)
    return plan


def _same_dir(a: Path, b: Path) -> bool:
    return (norm(os.path.normcase(os.path.normpath(str(a))))
            == norm(os.path.normcase(os.path.normpath(str(b)))))


def _file_folder(path: Path, roots, scan: Scan) -> bool:
    """`path` — единственное видео своей папки, а она лежит прямо в корне фильмов."""
    folder = path.parent
    if path.is_dir() or not scan.videos or not any(_same_dir(folder.parent, r) for r in roots):
        return False
    return not [v for v in _videos_in(folder) if norm(v) != norm(path)] and not any(
        (d / "movie.nfo").is_file() or _videos_in(d) for d in _subdirs(folder))


def looks_release(name: str) -> bool:
    """Имя папки — от раздачи, а не название: «Code Geass … - AniLibria.TV [BDRip 1080p
    HEVC]», «Movie.2024.WEB-DL»."""
    words = [w.strip("[](){}") for w in re.split(r"[\s._]+", name) if w.strip("[](){}")]
    return sum(bool(_RELEASE_TOKEN.match(w)) for w in words[1:]) >= 2 or (
        any(_RELEASE_TOKEN.match(w) for w in words[1:]) and any(_YEAR_TOKEN.match(w) for w in words[1:]))


def release_shell(folder: Path, roots) -> bool:
    """Папка раздачи прямо в корне фильмов, в которой лежит папка одного фильма: своего
    видео и movie.nfo у неё нет. Имя коллекции так не выглядит, а с двумя фильмами это
    уже подборка."""
    if not looks_release(folder.name) or not _grouping(folder, roots):
        return False
    return sum(1 for d in _subdirs(folder)
               if (d / "movie.nfo").is_file() or _videos_in(d)) <= 1


def movie_folders(roots):
    """Папки разложенных фильмов (с movie.nfo) — прямо в корнях и на уровень глубже, в
    папках-подборках. → (папка фильма, корень, папка-подборка или None)."""
    for root in map(Path, roots):
        for d in _subdirs(root):
            if is_ignored(d):
                continue
            if (d / "movie.nfo").is_file():
                yield d, root, None
                continue
            for sub in _subdirs(d):
                if (sub / "movie.nfo").is_file() and not is_ignored(sub):
                    yield sub, root, d


def known_set(info, roots) -> tuple[str, str]:
    """Под каким именем коллекция фильма уже есть в медиатеке: (имя, описание) или
    ("", ""). Сам фильм уже разложен — та, что в его movie.nfo: бывает и своя, которой в
    TMDb нет. Иначе — у других фильмов этой коллекции TMDb: по номеру или по любому из её
    имён. Своё имя главнее нового: второе завело бы в Kodi вторую плитку."""
    names = {n.casefold() for n in info.set_names.values() if n}
    if info.set_name:
        names.add(info.set_name.casefold())
    found: dict[str, list] = {}
    for folder, _, _ in movie_folders(roots):
        film = nfo.read_movie(folder / "movie.nfo")
        if not film or not film["set_name"]:
            continue
        got = (film["set_name"], film["set_overview"])
        if film["tmdb_id"] and film["tmdb_id"] == info.tmdb_id:
            return got
        if (info.set_id and film["set_id"] == info.set_id) or got[0].casefold() in names:
            found.setdefault(got[0], []).append(got)
    return max(found.values(), key=len)[0] if found else ("", "")


def _grouping(folder: Path, roots) -> bool:
    """Папка-подборка фильмов прямо в корне фильмов («Naked Gun», «Scary Movie
    Collection»): своего movie.nfo и видео у неё нет."""
    return (any(_same_dir(folder.parent, r) for r in roots)
            and not (folder / "movie.nfo").is_file() and not _videos_in(folder))


def set_home(root: Path, info, source: Path) -> Path:
    """Куда ляжет папка фильма из коллекции, скачанного в корень фильмов `root`.

    Этот фильм уже есть в медиатеке (номер TMDb в movie.nfo) — туда же, где он: новая
    версия заменит прежнюю, а не ляжет второй копией. Фильмы коллекции уже собраны в
    папку (своя, как «Naked Gun» от tinyMediaManager) — в неё. Иначе — новая папка
    коллекции: «Code Geass - Lelouch of the Rebellion Collection». Сам `source` (папка
    раскладываемого фильма) не в счёт."""
    def own(d: Path) -> bool:
        return _same_dir(d, source) or any(_same_dir(d, p) for p in source.parents)

    want, group = info.set_name.casefold(), None
    for d in _subdirs(root):
        if is_ignored(d) or own(d):
            continue
        if (d / "movie.nfo").is_file():
            if nfo.read_tmdb_id(d / "movie.nfo") == info.tmdb_id:
                return root
            continue
        for sub in _subdirs(d):
            if own(sub) or not (sub / "movie.nfo").is_file():
                continue
            if nfo.read_tmdb_id(sub / "movie.nfo") == info.tmdb_id:
                return d
            if (group is None and nfo.read_set_name(sub / "movie.nfo").casefold() == want
                    and not release_shell(d, [root])):
                group = d
    return group or root / sanitize_name(info.set_name)


def build_plan(path, kind: str, info, settings, overrides=None, extra=None, manual=()) -> Plan:
    if kind == MOVIE:
        return build_movie_plan(path, info, settings, overrides, extra)
    return build_tv_plan(path, info, settings, overrides, extra, manual)


def _mark_conflicts(plan: Plan) -> None:
    """Две строки в один путь или переезд на другой том — помечаем и не применяем."""
    seen: dict[str, Row] = {}
    for row in plan.rows:
        if row.dst is None or not row.changes:
            continue
        other = seen.get(norm(row.dst))
        if other is not None:
            for r in (row, other):
                r.action, r.status = A_SKIP, S_CONFLICT
                r.note = r.note or "два файла претендуют на одно имя"
            continue
        seen[norm(row.dst)] = row
        if row.src is not None and _cross_device(row.src, row.dst):
            row.action, row.status = A_SKIP, S_CROSSDEV
            row.note = "источник и цель на разных томах"


def _existing_device(path: Path) -> int | None:
    p = path
    for _ in range(6):
        try:
            return p.stat().st_dev
        except OSError:
            if p.parent == p:
                return None
            p = p.parent
    return None


def _cross_device(src: Path, dst: Path) -> bool:
    a, b = _existing_device(src), _existing_device(dst)
    return a is not None and b is not None and a != b


# --------------------------------------------------------------------------- #
# Применение
# --------------------------------------------------------------------------- #

def send_to_trash_available() -> bool:
    try:
        import send2trash  # noqa: F401
    except ImportError:
        return False
    return True


def _same_name_ci(a: Path, b: Path) -> bool:
    """Отличаются только регистром: на APFS и SMB это один и тот же файл."""
    return a.parent == b.parent and a.name != b.name and a.name.lower() == b.name.lower()


def _taken(src: Path, dst: Path) -> bool:
    """На месте `dst` лежит другой файл. Имя, что отличается от `src` только регистром,
    на Windows, macOS и SMB — он сам, а на диске Linux — отдельный: переименование молча
    затёрло бы его."""
    if not dst.exists():
        return False
    if not _same_name_ci(src, dst):
        return True
    try:
        return not os.path.samefile(src, dst)
    except OSError:
        return True


def _move(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if _taken(src, dst):
        raise FileExistsError(f"уже существует: {dst}")
    if _same_name_ci(src, dst):
        # Регистронезависимая ФС не даст переименовать напрямую — через временное имя.
        tmp = src.with_name(f".rename-{os.getpid()}-{src.name}")
        src.rename(tmp)
        tmp.rename(dst)
        return
    src.rename(dst)


# Как именно избавились от мусора — у тома может не быть Корзины.
DISPOSE_TRASH = "trash"
DISPOSE_DELETE = "delete"


def _delete(path: Path) -> None:
    """Удаление без Корзины. Мусором бывает и папка целиком («Sample»)."""
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
        return
    try:
        path.unlink()
    except OSError:
        # Файл, открытый другим приложением, SMB-шара удалять отказывается —
        # причём с «нет такого файла», хотя stat его прекрасно видит. А вот
        # переименовать даёт. Сверено на живой шаре: `.DS_Store`, который
        # держал Finder, не удалялся никак, пока его не переименовали.
        tmp = path.with_name(f"delete-{os.getpid()}-{path.name}")
        path.rename(tmp)
        tmp.unlink()


@dataclass
class ApplyResult:
    row: Row
    ok: bool
    error: str = ""
    disposal: str = ""       # DISPOSE_* — только у строк мусора


class NotYet(RuntimeError):
    """qBittorrent принял переименование, но ещё не выполнил: где файл, пока неизвестно."""


def _new_videos(row: Row) -> list[str]:
    """Настоящие видео в папке, которую план счёл мусором: папка без видео — а фильм туда
    положили уже после того, как план построили."""
    if row.src is None or not row.src.is_dir():
        return []
    return [p.name for p in row.src.rglob("*")
            if is_video(p) and p.is_file() and not is_creditless(p, row.src.parent)]


def _torrent_move(files, src: Path, dst: Path) -> None:
    """Файл раздачи — или папку с её файлами («NC» в Extras) по файлу: переносит их
    qBittorrent (`TorrentFiles.moves`), на диске папки может ещё не быть."""
    moves = files.moves(src, dst)
    for a, b in moves:
        # Проверка — наша: libtorrent переименовывает поверх существующего файла молча.
        if _taken(a, b):
            raise FileExistsError(f"уже существует: {b}")
    for a, b in moves:
        files.rename(a, b)


def apply_plan(plan: Plan, delete_junk: bool = False,
               stop=None, progress=None, files=None) -> list[ApplyResult]:
    """Применяет план. Порядок: сначала файлы по местам, потом уборка пустых папок.

    Каждый файл едет со своего текущего места сразу на конечное — так строки не
    зависят друг от друга и прерывание на середине оставляет корректное состояние.
    Цепочки (E00→E01, E01→E02) идут с конца: сначала уезжает тот, кто занимает место, — и
    остановиться можно после любого. Временное имя нужно только кругу (E01→E02, E02→E01),
    его отмена не прерывает: файл под скрытым именем пропал бы из виду и у Kodi, и у нас.

    `files` — раздачи qBittorrent (`qbit.TorrentFiles`). Их файлы переименовывает
    сам qBittorrent, чтобы загрузка продолжилась, а удалить их нельзя — он скачал
    бы их заново, поэтому мусор из раздачи всегда едет в Extras.
    """
    results: list[ApplyResult] = []
    todo = [r for r in plan.rows if r.changes and (r.what != "junk" or r.selected)]
    trash = _trash_func() if delete_junk else None
    pending = {norm(r.src): r for r in todo if r.src is not None}    # чьи файлы ещё не уехали
    freed: dict[str, str] = {}      # место, что освобождает qBittorrent → куда уезжает файл
    late: set[str] = set()          # что он так и не переложил
    done = 0

    def owned(path) -> bool:
        return files is not None and files.owns(path)

    def move(src: Path, dst: Path) -> None:
        if norm(dst) in freed:
            # Место освобождает qBittorrent, а он переименовывает не сразу — дождаться.
            late.update(norm(p) for p in files.wait())
            if freed.pop(norm(dst)) in late:
                raise NotYet("место ещё занято: qBittorrent не успел переложить прежний файл")
        if owned(src):
            _torrent_move(files, src, dst)
            freed[norm(src)] = norm(dst)
        else:
            _move(src, dst)

    def start(row: Row) -> None:
        nonlocal done
        done += 1
        pending.pop(norm(row.src), None)
        if progress:
            progress(done, len(todo), row.src)

    def one(row: Row) -> None:
        start(row)
        try:
            if row.action == A_JUNK and (found := _new_videos(row)):
                raise RuntimeError(f"в папке появилось видео ({found[0]}) - пересчитайте план")
            if row.action == A_JUNK and delete_junk and not owned(row.src):
                if trash is None:
                    raise RuntimeError("нет пакета send2trash - удаление недоступно")
                try:
                    trash(str(row.src))
                    results.append(ApplyResult(row, True, disposal=DISPOSE_TRASH))
                except OSError:
                    # У сетевого тома Корзины нет вовсе («Корзина в этом томе
                    # отсутствует»), и Finder там тоже удаляет сразу. Галка —
                    # это уже принятое решение удалить, так что удаляем.
                    _delete(row.src)
                    row.note = "на этом томе нет Корзины - удалено насовсем"
                    results.append(ApplyResult(row, True, disposal=DISPOSE_DELETE))
                return
            move(row.src, row.dst)
            results.append(ApplyResult(row, True))
        except (OSError, RuntimeError) as e:
            results.append(ApplyResult(row, False, str(e)))

    def ring(rows: list[Row]) -> None:
        """Круг: каждый хочет на место следующего, последний — на место первого. Первый
        ждёт под временным именем. Не вышло — всё возвращается, как было. Кроме случая,
        когда не ответил qBittorrent: он переименовывает поверх молча, и новые просьбы
        вдогонку к невыполненным могли бы затереть файл — тогда только сказать, где искать."""
        first = rows[0]
        tmp = first.src.with_name(f".stage-{os.getpid()}-{first.src.name}")
        undo: list[tuple[Path, Path]] = []
        for row in rows:
            start(row)
        try:
            move(first.src, tmp)
            undo.append((tmp, first.src))
            for row in reversed(rows[1:]):
                move(row.src, row.dst)
                undo.append((row.dst, row.src))
            via_qbit = owned(tmp)
            move(tmp, first.dst)
            if via_qbit:
                late.update(norm(p) for p in files.wait())
                if norm(first.dst) in late:
                    raise NotYet("qBittorrent не успел переложить файл")
        except NotYet as e:
            results.extend(ApplyResult(row, False, f"{e}; проверьте раздачу - файл может остаться "
                                                   f"под именем «{tmp.name}»") for row in rows)
            return
        except (OSError, RuntimeError) as e:
            error = str(e)
            while undo:
                now, was = undo.pop()
                try:
                    move(now, was)
                except (OSError, RuntimeError) as e2:
                    # Дальше ехать некуда: место, куда шёл следующий, не освободилось.
                    names = ", ".join(f"«{p.name}»" for p, _ in [(now, was), *reversed(undo)])
                    error += f"; остались под другими именами: {names} - {e2}"
                    break
            results.extend(ApplyResult(row, False, error) for row in rows)
            return
        results.extend(ApplyResult(row, True) for row in rows)

    for row in todo:
        # Кто стоит на нужном месте, едет раньше, перед ним — тот, кто стоит на его месте…
        chain = [row] if pending.get(norm(row.src)) is row else []
        loop = False
        while chain and chain[-1].dst is not None:
            other = pending.get(norm(chain[-1].dst))
            if other is None or other is chain[-1]:
                break
            if other in chain:
                loop = True
                break
            chain.append(other)
        if loop:
            if stop and stop():
                break
            ring(chain[chain.index(other):])
            chain = chain[:chain.index(other)]
        stopped = False
        for r in reversed(chain):
            stopped = bool(stop and stop())
            if stopped:
                break
            one(r)
        if stopped:
            break

    if files is not None:
        # Переезд у qBittorrent асинхронный: пустые папки убирать только после него.
        late |= {norm(p) for p in files.wait(stop=stop)}
        for r in results:
            if r.ok and r.row.dst is not None and norm(r.row.dst) in late:
                r.ok, r.error = False, "qBittorrent не успел переложить файл - проверьте раздачу"

    _cleanup_empty_dirs(plan)
    return results


def _trash_func():
    try:
        from send2trash import send2trash
    except ImportError:
        return None
    return send2trash


def _only_system_junk(folder: Path) -> list[Path] | None:
    """Содержимое папки, если в ней не осталось ничего, кроме служебных файлов.

    Иначе None. Finder роняет `.DS_Store` в каждую открытую папку, и из-за
    одного такого файла папка от старого имени тайтла оставалась висеть после
    переименования — она формально не пустая.
    """
    try:
        items = list(folder.iterdir())
    except OSError:
        return None
    if any(p.is_dir() or not is_system_junk(p) for p in items):
        return None
    return items


def remove_if_empty(folder: Path) -> bool:
    """Убирает папку, если в ней ничего, кроме служебных файлов систем. → убрана ли."""
    try:
        leftovers = _only_system_junk(folder) if folder.is_dir() else None
        if leftovers is None:
            return False
        for item in leftovers:
            _delete(item)
        folder.rmdir()
    except OSError:
        return False
    return True


def _cleanup_empty_dirs(plan: Plan) -> None:
    """Убирает опустевшие папки раздачи — но никогда сам корень тайтла.

    Оставшийся в такой папке `.DS_Store` или `Thumbs.db` удаляется вместе с ней:
    это кэш, который система создаёт заново, и держать из-за него пустую папку
    от старого имени незачем.
    """
    roots = {r.src.parent for r in plan.rows if r.src is not None}
    # Папку мусора из раздачи qBittorrent переносит по файлу — сама она и её подпапки
    # остаются пустыми.
    roots |= set(plan.leaves)
    for r in plan.rows:
        if r.what == "junk" and r.selected and r.src is not None and r.src.is_dir():
            roots |= {r.src} | {p for p in r.src.rglob("*") if p.is_dir()}
    for d in sorted(roots, key=lambda p: len(p.parts), reverse=True):
        # Родителя целевой папки не трогаем.
        if d != plan.root and not _is_within(plan.root, d):
            remove_if_empty(d)


# --------------------------------------------------------------------------- #
# Служебные файлы систем
# --------------------------------------------------------------------------- #

# Кэши превью и настройки папок, которые Windows и macOS рассыпают по всей
# медиатеке. Содержимого не несут и создаются заново сами, поэтому чистятся
# оптом, а не разбираются по одному. Отключение их создания в системе помогает
# не всегда: Thumbs.db возвращается после любого визита проводника.
SYSTEM_JUNK_NAMES = {
    "thumbs.db", "thumbs.db:encryptable", "ehthumbs.db", "ehthumbs_vista.db",
    "desktop.ini",              # Windows: вид папки и её иконка
    ".ds_store",                # macOS: положение окна Finder
}
# AppleDouble: macOS кладёт «._имя» рядом с файлом, когда том не умеет хранить
# расширенные атрибуты. На SMB-шаре таких набегает больше всего.
APPLEDOUBLE_PREFIX = "._"


def is_system_junk(path: Path) -> bool:
    name = path.name
    if name.lower() in SYSTEM_JUNK_NAMES:
        return True
    return name.startswith(APPLEDOUBLE_PREFIX) and len(name) > len(APPLEDOUBLE_PREFIX)


def find_system_junk(settings, stop=None, progress=None) -> list[Path]:
    """Служебные файлы систем во всех корнях библиотеки.

    Обход идёт по папкам тайтлов, а не одним `rglob` по корню: так виден
    прогресс и обход можно прервать — медиатека лежит на сетевом диске, и
    рекурсия по ней не мгновенная.
    """
    targets: list[tuple[Path, bool]] = []
    for raw in list(settings.movies_roots) + list(settings.tv_roots):
        root = Path(raw)
        if not root.is_dir():
            continue
        targets.append((root, False))       # файлы самого корня, без рекурсии
        try:
            targets += [(d, True) for d in sorted(root.iterdir())
                        if d.is_dir() and not d.name.startswith(".")]
        except OSError:
            continue
    found: list[Path] = []
    total = len(targets)
    for i, (folder, deep) in enumerate(targets, 1):
        if stop and stop():
            break
        if progress:
            progress(i, total, folder.name)
        try:
            items = folder.rglob("*") if deep else folder.iterdir()
            found += [p for p in items if is_system_junk(p) and p.is_file()]
        except OSError:
            continue
    return sorted(found)


@dataclass
class DeleteResult:
    path: Path
    ok: bool
    trashed: bool = False
    error: str = ""


def delete_files(paths, to_trash: bool = True, stop=None, progress=None) -> list[DeleteResult]:
    """Удаляет файлы: по возможности в Корзину, иначе насовсем.

    У сетевого тома Корзины нет, и Finder на нём тоже удаляет сразу — так что
    откат на обычное удаление не «опаснее ручного», а ровно то же самое.
    Применяется только к `find_system_junk`: там содержимого нет по определению.
    """
    trash = _trash_func() if to_trash else None
    results: list[DeleteResult] = []
    total = len(paths)
    for i, path in enumerate(paths, 1):
        if stop and stop():
            break
        if progress:
            progress(i, total, path.name)
        if trash is not None:
            try:
                trash(str(path))
                results.append(DeleteResult(path, True, trashed=True))
                continue
            except OSError:
                pass                     # у тома нет Корзины — удаляем обычным способом
        try:
            _delete(path)
            results.append(DeleteResult(path, True))
        except OSError as e:
            results.append(DeleteResult(path, False, error=str(e)))
    return results


def drive_trash(folder: Path) -> Path | None:
    """Корзина накопителя — папка `.trash` выше по пути на том же диске (так у
    ZimaOS/CasaOS): переезд туда мгновенный, а чистит её сама система. Нет — None."""
    try:
        dev = folder.stat().st_dev
    except OSError:
        return None
    for parent in folder.parents:
        candidate = parent / ".trash"
        try:
            if candidate.is_dir() and candidate.stat().st_dev == dev:
                return candidate
        except OSError:
            continue
    return None


def prune_empty_dirs(paths, keep) -> list[Path]:
    """Убирает папки, опустевшие после удаления файлов.

    Ровно тот случай, ради которого нужно: в папке от старого имени тайтла
    остался один `Thumbs.db`, и пока он там лежал, папка не удалялась.
    Вверх поднимаемся, пока пусто; корни библиотеки не трогаем никогда.
    """
    protected = set()
    for k in keep:
        try:
            protected.add(Path(k).resolve())
        except OSError:
            pass
    removed: list[Path] = []
    for folder in sorted({Path(p).parent for p in paths},
                         key=lambda p: len(p.parts), reverse=True):
        d = folder
        while True:
            try:
                if not d.is_dir() or d.resolve() in protected or any(d.iterdir()):
                    break
                d.rmdir()
            except OSError:
                break
            removed.append(d)
            d = d.parent
    return removed
