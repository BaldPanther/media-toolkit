"""Отдельные дорожки внутрь MKV — перепаковкой, без перекодирования.

Зачем. Раздачи аниме часто устроены так: видео с японским звуком, а русская озвучка
(«RUS Sound/…mka»), субтитры («RUS Subs/…ass») и шрифты к ним («fonts/») — отдельными
файлами. Kodi отдельную озвучку не открывает вовсе, субтитры видит только лежащими
рядом с видео, а шрифты ему нужны внутри файла.

Что считается отдельной дорожкой видео — файл с именем видео в начале и известным
расширением («Серия 01.mka», «Серия 01.AniDub.mka», «Серия 01.надписи.ass») в папке
видео или в её подпапках без своих видео. Субтитры, которые лежат рядом с видео сами по
себе, Kodi и так показывает — их вшиваем только вместе с озвучкой или субтитрами из
подпапок. Шрифты — из папок «fonts»/«шрифты» там же, если вшиваются субтитры ASS/SSA, а
нет их там — из других папок того же сериала (`title_fonts`).

Язык — из самой дорожки, из слов в имени и папках («RUS Sound», «.eng.»), у текстовых
субтитров — по буквам; не узнали у части файлов одной раскладки — как у остальных.
По умолчанию: озвучка на языке программы, если такой в файле ещё нет, а к ней надписи;
осталась озвучка оригинала — полные субтитры (`_choose_defaults`).

Как. mkvmerge собирает новый файл: всё из оригинала как было (видео, звук, субтитры,
главы, вложения, UID сегмента), за ним отдельные дорожки и шрифты. Перед ключевыми
кадрами HEVC/AVC mkvmerge дописывает заголовки потока (VPS/SPS/PPS) — сами кадры те же,
картинка совпадает. Новый файл сверяется с оригиналом и заменяет его; отдельные файлы
потом уходят в корзину (`dispose`).
"""
from __future__ import annotations

import copy
import os
import re
import shutil
import sys
import time
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import core
import library
import strip
import trim

AUDIO = "audio"
SUBS = "subtitles"

# Те же, что раскладка увозит вместе с серией (`library.TRACK_EXTS`, шрифты — к ним).
AUDIO_EXTS = library.AUDIO_EXTS
SUB_EXTS = {".ass", ".ssa", ".srt", ".vtt", ".sup"}
FONT_EXTS = library.FONT_EXTS
FONT_DIRS = library.FONT_DIRS
_TEXT_SUBS = {".ass", ".ssa", ".srt", ".vtt"}
_STYLED_SUBS = {".ass", ".ssa"}

# Временный файл — рядом с оригиналом, с расширением не видео (как у strip.py).
TMP_SUFFIX = ".mux-tmp"
# Новый файл не меньше этой доли оригинала — иначе что-то пропало (см. `mux_file`).
SHRINK_OK = 0.95
# Длина озвучки и видео расходятся больше этого — предупреждение: другой монтаж?
LENGTH_SLACK = 3.0

# Слова в имени и папках, по которым узнаётся язык (ISO 639-2, как у mkvmerge).
_LANG_WORDS = {
    "rus": "rus", "ru": "rus", "russian": "rus", "рус": "rus", "русский": "rus",
    "русская": "rus", "русские": "rus",
    "eng": "eng", "en": "eng", "english": "eng", "англ": "eng",
    "jpn": "jpn", "jap": "jpn", "ja": "jpn", "jp": "jpn", "japanese": "jpn",
    "ukr": "ukr", "uk": "ukr", "ua": "ukr", "ukrainian": "ukr", "укр": "ukr",
}
# Двухбуквенный язык программы → код дорожек.
_ISO2 = {"ru": "rus", "en": "eng", "uk": "ukr", "ja": "jpn", "de": "ger", "fr": "fre",
         "es": "spa", "it": "ita", "pt": "por", "pl": "pol", "zh": "chi", "ko": "kor"}
# Надписи — субтитры только к надписям на экране и песням, к озвучке.
_SIGNS_WORDS = {"надписи", "signs", "sign", "forced", "форсированные"}
# Слова, ничего не говорящие о дорожке: в название её не идут.
_GENERIC = {"sound", "sounds", "audio", "dub", "dubs", "voice", "voices", "track", "tracks",
            "sub", "subs", "subtitle", "subtitles", "субтитры", "сабы", "озвучка", "озвучки",
            "звук", "external", "ext"}
_WORD = re.compile(r"[^\W_]+")
_BRACKET = re.compile(r"\[([^\]]+)\]")
_CYRILLIC = re.compile(r"[а-яё]", re.I)
_LATIN = re.compile(r"[a-z]", re.I)


def pref_language(meta_language: str) -> str:
    """«ru-RU» (язык описаний в настройках) → «rus» — язык, чью озвучку ставить по
    умолчанию."""
    return _ISO2.get((meta_language or "ru").split("-")[0].lower(), "rus")


# --------------------------------------------------------------------------- #
# План
# --------------------------------------------------------------------------- #

@dataclass
class External:
    path: Path
    kind: str                        # AUDIO | SUBS
    track_ids: list[int] = field(default_factory=lambda: [0])
    language: str = ""               # ISO 639-2; "" — не узнать
    name: str = ""
    forced: bool = False             # надписи
    default: bool = False            # станет по умолчанию
    codec: str = ""
    duration: float | None = None
    charset: str = ""                # «cp1251» — текст субтитров не в UTF-8
    attachments: list[str] = field(default_factory=list)   # шрифты внутри .mka
    frames: dict[int, str] = field(default_factory=dict)   # дорожка → кадров по статистике
    group: tuple = ()                # раскладка в раздаче: папка и хвост имени
    copies: list[Path] = field(default_factory=list)       # те же байты в другом месте

    def label(self) -> str:
        lang = f"[{self.language or 'und'}]"
        return f"{self.name} {lang}" if self.name else lang


@dataclass
class MuxPlan:
    file: core.MkvFile
    add: list[External] = field(default_factory=list)
    fonts: list[Path] = field(default_factory=list)
    # id дорожки оригинала → новый флаг «по умолчанию» (только те, что меняются).
    defaults: dict[int, bool] = field(default_factory=dict)
    warning: str = ""                # обратить внимание, файл всё равно склеивается

    @property
    def todo(self) -> bool:
        return bool(self.add) and not self.file.error

    @property
    def audio(self) -> list[External]:
        return [e for e in self.add if e.kind == AUDIO]

    @property
    def subs(self) -> list[External]:
        return [e for e in self.add if e.kind == SUBS]

    @property
    def sources(self) -> list[Path]:
        """Отдельные файлы, которые после склейки не нужны: вшитые и их копии."""
        return [p for e in self.add for p in (e.path, *e.copies)]

    def summary(self) -> str:
        """«+1 аудио, +2 суб.» — для таблицы."""
        parts = []
        if self.audio:
            parts.append(f"+{len(self.audio)} аудио")
        if self.subs:
            parts.append(f"+{len(self.subs)} суб.")
        return ", ".join(parts)

    def details(self) -> str:
        """Что именно добавится — для подсказки на строке."""
        items = [f"{'озвучка' if e.kind == AUDIO else 'субтитры'} {e.label()}"
                 f"{' - по умолчанию' if e.default else ''} ({e.path.name})" for e in self.add]
        if self.fonts:
            items.append(f"шрифты: {len(self.fonts)}")
        return "; ".join(items)


def _nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def _words(text: str) -> list[str]:
    return _WORD.findall(text or "")


def _tree(folder: Path) -> list[Path]:
    """Файлы папки видео и её подпапок. В подпапку со своими видео (сезон, другой
    фильм) не заходим: дорожки оттуда — не этого видео."""
    out: list[Path] = []
    for top, dirs, files in os.walk(folder):
        top_path = Path(top)
        if top_path != folder and any(Path(f).suffix.lower() in library.VIDEO_EXTS
                                      for f in files):
            dirs[:] = []
            continue
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        out += [top_path / f for f in files if not f.startswith(".")]
    return sorted(out)


def _fonts_in(tree: list[Path], folder: Path) -> list[Path]:
    fonts = []
    for p in tree:
        rel = p.relative_to(folder).parts[:-1]
        if p.suffix.lower() in FONT_EXTS and any(d.casefold() in FONT_DIRS for d in rel):
            fonts.append(p)
    return fonts


def title_root(path: Path) -> Path | None:
    """Папка сериала, в котором лежит `path`: над папкой сезона («Season 03», «Specials»).
    Не в сезоне (фильм, папка раздачи) — None."""
    for parent in Path(path).parents:
        if library.season_of_dir(parent.name) is not None:
            return parent.parent
    return None


def title_fonts(title: Path) -> list[Path]:
    """Шрифты из папок «fonts» во всём сериале. Раздача кладёт их одной папкой, а
    раскладка увозит её к сериям (`Season 03/RUS Subs/fonts`) — спецвыпускам той же
    раздачи в `Specials` они нужны не меньше. Корзина и скрытые папки — не в счёт."""
    out: list[Path] = []
    for top, dirs, files in os.walk(title):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        top_path = Path(top)
        if top_path.name.casefold() in FONT_DIRS:
            out += [top_path / f for f in files if Path(f).suffix.lower() in FONT_EXTS]
    return sorted(out)


def fonts_still_needed(fonts, gone) -> set[Path]:
    """Шрифты сериала, которые выбрасывать рано: в сериале ещё лежат субтитры ASS/SSA,
    которых нет среди `gone` (то, что сейчас уходит в корзину), — их ещё вшивать (те же
    спецвыпуски раздачи в `Specials`, что скачаются позже). Шрифты фильма и раздачи вне
    сезона — как раньше, решает сама склейка."""
    gone = {_nfc(str(p)) for p in gone}
    keep: set[Path] = set()
    by_title: dict[Path, list[Path]] = {}
    for f in fonts:
        title = title_root(f)
        if title is not None:
            by_title.setdefault(title, []).append(f)
    for title, own in by_title.items():
        for top, dirs, files in os.walk(title):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            if any(Path(f).suffix.lower() in _STYLED_SUBS and _nfc(str(Path(top) / f)) not in gone
                   for f in files):
                keep.update(own)
                break
    return keep


def _own_files(video: Path, tree: list[Path]) -> list[Path]:
    """Отдельные дорожки видео: имя начинается с имени видео и точки."""
    stem = _nfc(video.stem)
    out = []
    for p in tree:
        if p == video or p.suffix.lower() not in AUDIO_EXTS | SUB_EXTS:
            continue
        name = _nfc(p.name)
        if name.startswith(stem) and name[len(stem):].startswith("."):
            out.append(p)
    return out


def _text_of(path: Path) -> tuple[str, str]:
    """(текст субтитров, кодировка для mkvmerge: "" — UTF-8 или с BOM, «cp1251»)."""
    try:
        raw = path.read_bytes()[:4 * 1024 ** 2]
    except OSError:
        return "", ""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", "replace"), ""
    try:
        return raw.decode("utf-8-sig"), ""
    except UnicodeDecodeError:
        return raw.decode("cp1251", "replace"), "cp1251"


def _language_of_text(text: str) -> str:
    """Русские субтитры — по буквам: кириллицы больше, чем латиницы (в ASS латиница —
    ещё и стили, поэтому считаем только текст реплик)."""
    lines = [ln.split(",", 9)[-1] for ln in text.splitlines() if ln.startswith("Dialogue:")]
    body = "\n".join(lines) if lines else text
    body = re.sub(r"\{[^}]*\}", "", body)
    cyr, lat = len(_CYRILLIC.findall(body)), len(_LATIN.findall(body))
    return "rus" if cyr > 20 and cyr > lat else ""


def _describe(video: Path, p: Path, probe) -> External | None:
    """Отдельный файл → дорожка: вид, язык, название, надписи ли. None — mkvmerge его
    не читает (такой и не вшить)."""
    ext = p.suffix.lower()
    middle = _nfc(p.name)[len(_nfc(video.stem)) + 1:-len(p.suffix)]
    folders = list(p.relative_to(video.parent).parts[:-1])
    words = _words(middle) + [w for d in folders for w in _words(d)]
    lower = [w.casefold() for w in words]
    token_lang = next((_LANG_WORDS[w] for w in lower if w in _LANG_WORDS), "")
    signs = any(w in _SIGNS_WORDS for w in lower)
    own = [w for w in _words(middle)
           if w.casefold() not in _LANG_WORDS and w.casefold() not in _SIGNS_WORDS
           and w.casefold() not in _GENERIC]
    bracket = next((m.group(1).strip() for d in reversed(folders)
                    for m in [_BRACKET.search(d)] if m), "")
    e = External(p, AUDIO if ext in AUDIO_EXTS else SUBS,
                 group=(tuple(folders), _nfc(p.name)[len(_nfc(video.stem)):]))
    if e.kind == SUBS and ext in _TEXT_SUBS:
        text, e.charset = _text_of(p)
        e.language = token_lang or _language_of_text(text)
        e.codec = ext[1:].upper()
    else:
        info = probe(p)
        if info is None:
            return None
        tracks = [t for t in info.get("tracks") or [] if t.get("type") == e.kind]
        if not tracks:
            return None
        e.track_ids = [t.get("id", 0) for t in tracks]
        props = tracks[0].get("properties") or {}
        lang = props.get("language") or ""
        e.language = lang if lang and lang != "und" else token_lang
        e.codec = str(tracks[0].get("codec") or "")
        own_name = (props.get("track_name") or "").strip()
        if own_name:
            own = [own_name]
        dur = ((info.get("container") or {}).get("properties") or {}).get("duration")
        e.duration = dur / 1e9 if isinstance(dur, (int, float)) else None
        e.attachments = [a.get("file_name") or "" for a in info.get("attachments") or []]
        e.frames = {t.get("id", 0): str((t.get("properties") or {}).get("tag_number_of_frames"))
                    for t in tracks if (t.get("properties") or {}).get("tag_number_of_frames")}
    if signs and e.kind == SUBS:
        e.forced = True
        e.name = "Надписи" if e.language == "rus" else "Signs"
    else:
        e.name = " ".join(own) or bracket
    return e


def _probe(path: Path):
    mkvmerge = core.find_tool("mkvmerge")
    return trim.identify(mkvmerge, path) if mkvmerge else None


def find(files, pref_lang: str = "rus", probe=None) -> list[MuxPlan]:
    """Отдельные дорожки у каждого MKV из `files` (core.MkvFile) → план склейки; файлы
    без отдельных дорожек в план не попадают. `probe(path)` → mkvmerge -J (подменяется
    в тестах)."""
    probe = probe or _probe
    trees: dict[Path, list[Path]] = {}
    shared: dict[Path, list[Path]] = {}
    plans: list[MuxPlan] = []
    for f in files:
        if f.error:
            continue
        folder = f.path.parent
        if folder not in trees:
            trees[folder] = _tree(folder)
        own = _own_files(f.path, trees[folder])
        deep = [p for p in own if p.suffix.lower() in AUDIO_EXTS or p.parent != folder]
        if not deep:
            continue                 # одни субтитры рядом с видео — Kodi их и так видит
        add = _unique([e for e in (_describe(f.path, p, probe) for p in own) if e is not None])
        if not any(e.kind == AUDIO or e.path.parent != folder for e in add):
            continue
        plan = MuxPlan(f, add)
        if any(e.path.suffix.lower() in _STYLED_SUBS for e in add):
            plan.fonts = _fonts_in(trees[folder], folder)
            title = title_root(f.path) if not plan.fonts else None
            if title is not None:
                # Рядом шрифтов нет — из других папок сериала (`title_fonts`).
                if title not in shared:
                    shared[title] = title_fonts(title)
                plan.fonts = list(shared[title])
        plans.append(plan)
    _share_languages(plans)
    for plan in plans:
        _name_full_subs(plan)
        _choose_defaults(plan, pref_lang)
        _check_length(plan)
    return plans


def _unique(add: list[External]) -> list[External]:
    """Одинаковые файлы (надписи, скопированные из «RUS Subs/надписи» к видео) —
    одной дорожкой; копия уходит вместе с вшитым (`MuxPlan.sources`). Первым остаётся
    тот, что глубже в подпапках: там раскладка раздачи, и по папкам виден язык."""
    out: list[External] = []
    for e in sorted(add, key=lambda e: (-len(e.group[0]), str(e.path))):
        twin = next((o for o in out if o.kind == e.kind and _same_bytes(o.path, e.path)), None)
        if twin is None:
            out.append(e)
        else:
            twin.copies.append(e.path)
    order = {id(e): i for i, e in enumerate(add)}
    return sorted(out, key=lambda e: (e.kind != AUDIO, order[id(e)]))


def _same_bytes(a: Path, b: Path, chunk: int = 1024 ** 2) -> bool:
    """Те же байты. Сначала размер и края — почти все разные файлы отсеиваются на них;
    совпали — сверяется всё: у двух озвучек с постоянным битрейтом размер один, а общими
    бывают и заставка в начале, и музыка в конце."""
    try:
        size = a.stat().st_size
        if size != b.stat().st_size:
            return False
        with a.open("rb") as fa, b.open("rb") as fb:
            if size > 8 * chunk:
                if fa.read(chunk) != fb.read(chunk):
                    return False
                fa.seek(-chunk, os.SEEK_END)
                fb.seek(-chunk, os.SEEK_END)
                if fa.read() != fb.read():
                    return False
                fa.seek(0)
                fb.seek(0)
            while True:
                part = fa.read(4 * chunk)
                if part != fb.read(4 * chunk):
                    return False
                if not part:
                    return True
    except OSError:
        return False


def _share_languages(plans: list[MuxPlan]) -> None:
    """Язык не узнали у части дорожек одной раскладки (тот же хвост имени и те же
    папки) — берём тот, что у остальных, если он у них один: у «.mka» 7-12 серий нет
    метки языка, а у 1-6 — русский."""
    known: dict[tuple, set[str]] = {}
    for plan in plans:
        for e in plan.add:
            if e.language:
                known.setdefault((e.kind, e.group), set()).add(e.language)
    for plan in plans:
        for e in plan.add:
            langs = known.get((e.kind, e.group), set())
            if not e.language and len(langs) == 1:
                e.language = next(iter(langs))


def _name_full_subs(plan: MuxPlan) -> None:
    """Рядом с надписями — полные субтитры того же языка: без названия их не различить."""
    for e in plan.subs:
        if e.forced or e.name:
            continue
        if any(o.forced and o.language == e.language for o in plan.subs):
            e.name = "Полные" if e.language == "rus" else "Full"


def _choose_defaults(plan: MuxPlan, pref: str) -> None:
    """Озвучка на языке программы, которой в файле ещё нет, — по умолчанию, а к ней —
    надписи. Озвучка остаётся прежней не на этом языке — по умолчанию полные субтитры."""
    f = plan.file
    added_pref = [e for e in plan.audio if e.language == pref]
    if added_pref and not any(t.language == pref for t in f.audio):
        added_pref[0].default = True
        plan.defaults.update({t.id: False for t in f.audio if t.default})
        pref_audio = True
    else:
        current = next((t for t in f.audio if t.default), f.audio[0] if f.audio else None)
        pref_audio = current is not None and current.language == pref
    subs = [e for e in plan.subs if e.language == pref]
    target = next((e for e in subs if e.forced == pref_audio), None)
    if target is not None:
        target.default = True
        plan.defaults.update({t.id: False for t in f.subtitles if t.default})


def _check_length(plan: MuxPlan) -> None:
    dur = plan.file.duration
    for e in plan.audio:
        if dur and e.duration and abs(e.duration - dur) > max(LENGTH_SLACK, dur * 0.01):
            plan.warning = (f"длина озвучки другая: {_clock(e.duration)} при видео "
                            f"{_clock(dur)}")
            return


def _clock(seconds: float) -> str:
    s = int(round(seconds))
    return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


# --------------------------------------------------------------------------- #
# Перепаковка
# --------------------------------------------------------------------------- #

@dataclass
class MuxResult:
    ok: bool
    message: str
    cancelled: bool = False
    fonts: int = 0                   # сколько шрифтов вшито


def tmp_path(path) -> Path:
    return Path(path).with_suffix(TMP_SUFFIX)


def _remove(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def fonts_to_attach(plan: MuxPlan, src: dict) -> list[Path]:
    """Шрифты, которых в файле и в отдельных дорожках ещё нет (по имени файла)."""
    have = {(a.get("file_name") or "").casefold() for a in src.get("attachments") or []}
    have |= {n.casefold() for e in plan.add for n in e.attachments}
    out = []
    for p in plan.fonts:
        if p.name.casefold() not in have:
            have.add(p.name.casefold())
            out.append(p)
    return out


def mkvmerge_args(mkvmerge: str, plan: MuxPlan, dst, fonts, segment_uid: str | None) -> list[str]:
    """Оригинал как есть (меняются только флаги «по умолчанию» из plan.defaults), за ним
    отдельные дорожки и шрифты. --gui-mode — проценты строками на любом языке системы."""
    args = [mkvmerge, "--gui-mode", "-o", str(dst)]
    if segment_uid:
        args += ["--segment-uid", segment_uid]
    for tid, flag in sorted(plan.defaults.items()):
        args += ["--default-track-flag", f"{tid}:{int(flag)}"]
    args.append(str(plan.file.path))
    for e in plan.add:
        for n, tid in enumerate(e.track_ids):
            args += ["--language", f"{tid}:{e.language or 'und'}"]
            if e.name:
                args += ["--track-name", f"{tid}:{e.name}"]
            args += ["--default-track-flag", f"{tid}:{int(e.default and n == 0)}",
                     "--forced-display-flag", f"{tid}:{int(e.forced)}"]
            if e.charset:
                args += ["--sub-charset", f"{tid}:{e.charset}"]
        if e.kind == AUDIO:
            # Из .mka — только звук: ни видео, ни глав, ни общих тегов чужого файла.
            args += ["--no-video", "--no-subtitles", "--no-chapters", "--no-global-tags"]
        args.append(str(e.path))
    for p in fonts:
        args += ["--attach-file", str(p)]
    # Порядок — явно: сам mkvmerge раскладывает дорожки по типам, и новая озвучка
    # встала бы между старыми звуком и субтитрами.
    order = [f"0:{t.id}" for t in plan.file.tracks]
    order += [f"{i}:{tid}" for i, e in enumerate(plan.add, 1) for tid in e.track_ids]
    return args + ["--track-order", ",".join(order)]


def compare(src: dict, new: dict, plan: MuxPlan, fonts: int) -> list[str]:
    """Чем новый файл расходится с ожидаемым: оригинал с новыми флагами «по умолчанию»
    плюс отдельные дорожки и шрифты. Пусто — можно заменять."""
    st, nt = src.get("tracks") or [], new.get("tracks") or []
    added = sum(len(e.track_ids) for e in plan.add)
    if len(nt) != len(st) + added:
        return [f"дорожек должно быть {len(st) + added}, а их {len(nt)}"]
    problems: list[str] = []
    for a, b in zip(st, nt):
        if a.get("id") in plan.defaults:
            a = copy.deepcopy(a)
            a.setdefault("properties", {})["default_track"] = plan.defaults[a.get("id")]
        problems += trim.track_problems(a, b, if_present=strip._ADDED_BY_MKVMERGE,
                                        frames=strip._FRAMES)
    rest = iter(nt[len(st):])
    for e in plan.add:
        for tid in e.track_ids:
            b = next(rest)
            pb = b.get("properties") or {}
            label = f"{e.path.name}: дорожка {tid}"
            if b.get("type") != e.kind:
                problems.append(f"{label}: тип {b.get('type')}")
            if e.language and pb.get("language") != e.language:
                problems.append(f"{label}: язык {pb.get('language')}")
            if e.frames.get(tid) and str(pb.get("tag_number_of_frames")) != e.frames[tid]:
                problems.append(f"{label}: кадров было {e.frames[tid]}, "
                                f"стало {pb.get('tag_number_of_frames')}")
    want = len(src.get("attachments") or []) + sum(len(e.attachments) for e in plan.add) + fonts
    if len(new.get("attachments") or []) != want:
        problems.append(f"вложений {len(new.get('attachments') or [])} вместо {want}")
    if strip._chapter_count(new) != strip._chapter_count(src):
        problems.append(f"глав {strip._chapter_count(new)} вместо {strip._chapter_count(src)}")
    title = lambda info: ((info.get("container") or {}).get("properties") or {}).get("title")  # noqa: E731
    if title(src) != title(new):
        problems.append("название файла не совпало")
    return problems


def mux_file(plan: MuxPlan, tools: strip.Tools, progress=None, cancel=None) -> MuxResult:
    """Вшивает отдельные дорожки плана и ставит результат на место оригинала.
    Отдельные файлы не трогает — их убирает `dispose`, когда склеено всё."""
    path = plan.file.path
    try:
        before = trim.signature(path)
    except OSError as ex:
        return MuxResult(False, f"нет доступа к файлу: {ex}")
    src = trim.identify(tools.mkvmerge, path)
    if src is None:
        return MuxResult(False, "mkvmerge не прочитал файл")
    if len(src.get("tracks") or []) != len(plan.file.tracks):
        return MuxResult(False, "дорожки в файле уже другие - просканируйте папку заново")
    missing = [e.path.name for e in plan.add if not e.path.is_file()]
    if missing:
        return MuxResult(False, f"нет файла {missing[0]} - просканируйте папку заново")
    fonts = fonts_to_attach(plan, src)

    size = path.stat().st_size
    extra = sum(p.stat().st_size for p in plan.sources + fonts)
    try:
        free = shutil.disk_usage(path.parent).free
    except OSError:
        free = None
    need = size + extra + strip.SPACE_MARGIN
    if free is not None and free < need:
        return MuxResult(False, f"мало места на диске: нужно около {need / 1024 ** 3:.1f} ГБ, "
                                f"свободно {free / 1024 ** 3:.1f} ГБ")

    tmp = tmp_path(path)

    def fail(message: str) -> MuxResult:
        _remove(tmp)
        return MuxResult(False, message)

    segment = ((src.get("container") or {}).get("properties") or {}).get("segment_uid")
    percent = (lambda p: progress(0.95 * p / 100)) if progress else None
    code, out = trim.run_mkvtool(mkvmerge_args(tools.mkvmerge, plan, tmp, fonts, segment),
                                 percent, cancel)
    if code is None:
        _remove(tmp)
        return MuxResult(False, "отменено", cancelled=True)
    if code not in (0, 1):
        text = " ".join(re.sub(r"^#GUI#\w+\s*", "", line).strip() for line in out[-3:])
        return fail(f"mkvmerge: {text[-300:] or 'код ' + str(code)}")
    new = trim.identify(tools.mkvmerge, tmp)
    if new is None:
        return fail("mkvmerge не прочитал результат")
    problems = compare(src, new, plan, len(fonts))
    if problems:
        return fail("не сошлось: " + "; ".join(problems[:4]))
    # Дорожки, кадры и вложения сверены (`compare`). Чуть меньше оригинала — нормально:
    # mkvmerge убирает пустое место, которое оставил в заголовке mkvpropedit.
    if tmp.stat().st_size < size * SHRINK_OK:
        return fail("новый файл заметно меньше оригинала")
    try:
        shutil.copymode(path, tmp)
    except OSError:
        pass
    problem = trim.replace_original(tmp, path, before)
    if problem:
        return MuxResult(False, problem)
    if progress:
        progress(1.0)
    text = ", ".join(e.label() for e in plan.add)
    if fonts:
        text += f", шрифты: {len(fonts)}"
    return MuxResult(True, f"вшито: {text}", fonts=len(fonts))


def mux_file_retrying(plan: MuxPlan, tools: strip.Tools, progress=None, cancel=None,
                      waiting=None) -> MuxResult:
    """mux_file, который переживает обрыв сети (см. trim.retry_on_drop)."""
    path = plan.file.path

    def attempt():
        res = mux_file(plan, tools, progress, cancel)
        return res.ok or res.cancelled, res

    res, cancelled = trim.retry_on_drop(path, attempt, cancel, waiting,
                                        cleanup=lambda: _remove(tmp_path(path)))
    if cancelled:
        return MuxResult(False, f"отменено без сети - если рядом остался "
                                f"{tmp_path(path).name}, его можно удалить", cancelled=True)
    return res


# --------------------------------------------------------------------------- #
# Уборка
# --------------------------------------------------------------------------- #

def dispose(paths, base: Path) -> str:
    """Отдельные файлы, уже вшитые в MKV, — прочь: в корзину накопителя (`.trash` того
    же диска, `library.drive_trash`) с теми же подпапками, иначе в Корзину системы,
    иначе насовсем. Опустевшие папки («RUS Sound», «fonts») — следом.
    → куда делись (для журнала); "" — убирать было нечего."""
    paths = [Path(p) for p in paths if Path(p).exists()]
    if not paths:
        return ""
    trash = library.drive_trash(base)
    if trash is not None:
        dest = trash / f"{base.name} (отдельные дорожки)"
        if dest.exists():
            dest = trash / f"{base.name} (отдельные дорожки) {time.strftime('%Y-%m-%d %H-%M-%S')}"
        for p in paths:
            try:
                rel = p.relative_to(base)
            except ValueError:
                rel = Path(p.name)
            (dest / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(p), str(dest / rel))
        where = f"в корзину накопителя ({dest})"
    else:
        trashed = 0
        for p in paths:
            if _system_trash(p):
                trashed += 1
            else:
                p.unlink(missing_ok=True)
        where = ("в Корзину" if trashed == len(paths) else
                 "насовсем" if not trashed else "в Корзину, где её нет - насовсем")
    library.prune_empty_dirs(paths, keep=[base])
    return where


def _system_trash(path: Path) -> bool:
    """В Корзину Windows/macOS; у сетевого тома её нет — False."""
    if sys.platform not in ("win32", "darwin"):
        return False
    try:
        from send2trash import send2trash
        send2trash(str(path))
        return True
    except (ImportError, OSError):
        return False


def counts(plans) -> dict:
    """Сколько чего вшивается — для строки над таблицей."""
    fonts = {p for plan in plans for p in plan.fonts}
    return {"files": sum(1 for p in plans if p.todo),
            "audio": sum(len(p.audio) for p in plans),
            "subs": sum(len(p.subs) for p in plans),
            "fonts": len(fonts),
            "warn": sum(1 for p in plans if p.warning)}


def default_names(plans) -> str:
    """Что станет по умолчанию — для вопроса «Вшить?»: «озвучка [rus], субтитры
    Надписи [rus]» (самое частое по файлам)."""
    audio = Counter(e.label() for p in plans for e in p.audio if e.default)
    subs = Counter(e.label() for p in plans for e in p.subs if e.default)
    parts = []
    if audio:
        parts.append(f"озвучка «{audio.most_common(1)[0][0]}»")
    if subs:
        parts.append(f"субтитры «{subs.most_common(1)[0][0]}»")
    return ", ".join(parts)
