"""Вкладка «Пропуск заставок (EDL)»: детект, ручная правка, запись .edl и глав.

Логика — в `edl` (детект, .edl, кадры), `pipeline` (серия за серией: хвост →
.edl → главы), `chapters`, `trim`. Здесь список серий с таймингами,
настройки пропуска, «Применять к», подтверждения и запуск в фоне.
"""
from __future__ import annotations

import io
import math
import operator
import re
import secrets
import statistics
import sys
import threading
import time
from pathlib import Path

from flask import Blueprint, current_app, jsonify, send_file

import busy
import chapters
import core
import edl
import paths
import pipeline
import trim
from web import replies, seeding
from web.replies import Info, UserError
from web.state import load_app_settings, update_app_settings

bp = Blueprint("edl", __name__)
# Вкладка, на которой страница показывает итог здешних операций (Job.tabs).
TABS = ("edl",)

EDL_TRACK_AUTO = "Оригинал (авто)"
PAD_KEYS = ("intro_start", "intro_end", "outro_start", "outro_end")

# Границы, которые можно проверить кадром: → отступ сезона, который её двигает.
# У recap отступа нет, поэтому и сдвигать сезон по нему нечем.
BOUND_PADS = {"is": "intro_start", "ie": "intro_end", "os": "outro_start",
              "oe": "outro_end", "rc": None}

# Шаг серии, на котором пропала сеть: (что делали, что добавить в журнал).
_NET_STEPS = {"trim": ("обрезка хвоста", "Оригинал цел. "),
              "edl": ("запись .edl", ""), "chapters": ("запись глав", "")}


def fmt_time(s) -> str:
    if s is None:
        return "-"
    s = max(0, int(round(s)))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def fmt_exact(s) -> str:
    """Время с сотыми долями — для полей правки и подсказок.

    Граница, выставленная по кадру, лежит не на целой секунде; покажи её окном
    правки округлённой — и «Сохранить» сдвинет то, чего не трогали.
    """
    if s is None:
        return ""
    whole, frac = divmod(int(round(max(0.0, s) * 100)), 100)
    return fmt_time(whole) + (f".{frac:02d}".rstrip("0") if frac else "")


def _seg_tip(seg) -> str:
    """Подсказка у ячейки: точные границы и длина куска."""
    if not seg:
        return ""
    return f"{fmt_exact(seg.start)}-{fmt_exact(seg.end)} · {seg.length:.1f} с"


def _plural(n: int, one: str, few: str, many: str) -> str:
    a, b = abs(n) % 100, abs(n) % 10
    if 10 < a < 20:
        return many
    return one if b == 1 else few if 1 < b < 5 else many


def typical_lengths(lengths) -> list[dict]:
    """Какой длины кусок у серий: [{«1:30 (90 с)», «23 серии»}, {«1:31 (91 с)», «1 серия»}].

    Длины сведены к целым секундам; показаны две самые частые — у сезона с двумя
    опенингами их бывает больше одной. Время и число серий — врозь: страница
    выделяет цветом только время.
    """
    counts: dict[int, int] = {}
    for length in lengths:
        sec = int(round(length))
        counts[sec] = counts.get(sec, 0) + 1
    top = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:2]
    return [{"time": f"{fmt_time(sec)} ({sec} с)",
             "count": f"{n} {_plural(n, 'серия', 'серии', 'серий')}"} for sec, n in top]


# Длина куска отличается от обычной больше чем на столько — серию стоит посмотреть. У
# заставки сезона она одна, меньше набегает само (наплыв, сверка по звуку); титры западных
# сериалов от серии к серии гуляют на несколько секунд, и это нормально.
ODD_S = {"intro": 2.0, "outro": 10.0}
FEW = 4                         # интро в сезоне меньше стольких — обычную длину подскажут другие сезоны
ODD_SHOWN = 6                   # столько серий перечисляется в строке над таблицей
_SEASON_DIR = re.compile(r"(season|сезон)\s*\d+", re.IGNORECASE)


def usual_length(lengths, spread: float = ODD_S["intro"]) -> float | None:
    """Обычная длина куска: та, что у половины серий и больше (в пределах spread), иначе None."""
    lengths = sorted(lengths)
    best: list[float] = []
    for k, t in enumerate(lengths):
        same = [x for x in lengths[k:] if x - t <= spread]
        if len(same) > len(best):
            best = same
    return statistics.median(best) if len(best) >= max(2, len(lengths) / 2) else None


def other_seasons_intros(folder: Path) -> list[float]:
    """Длины интро, записанных в .edl других сезонов того же сериала."""
    if not _SEASON_DIR.match(folder.name):
        return []
    out = []
    try:
        for near in sorted(folder.parent.iterdir()):
            if near == folder or not _SEASON_DIR.match(near.name) or not near.is_dir():
                continue
            out += [seg.length for p in near.glob("*.edl") if (seg := edl.read_edl(p)[1])]
    except OSError:
        pass                                          # сеть отвалилась — обойдёмся без подсказки
    return out


def decoded_by(stats: dict) -> str:
    """Кто декодировал кадры: « Кадры - на графике.» / «… у 3 файлов - на процессоре.»"""
    hw, sw = len(stats.get("hw_files", ())), len(stats.get("sw_files", ()))
    if not hw and not sw:
        return ""
    if not sw:
        return " Кадры - на графике."
    if not hw:
        return " Кадры - на процессоре."
    return (f" Кадры - на графике, у {sw} {_plural(sw, 'файла', 'файлов', 'файлов')} - на "
            "процессоре (формат графике не по силам).")


def parse_time(txt):
    txt = str(txt or "").strip().replace(",", ".")
    if not txt:
        return None
    try:
        if ":" in txt:
            s = 0.0
            for part in txt.split(":"):
                s = s * 60 + float(part)
            return s
        return float(txt)
    except ValueError:
        return None


def _seg_txt(seg) -> str:
    return f"{fmt_time(seg.start)}-{fmt_time(seg.end)}" if seg else "-"


# Расхождение с записанным .edl меньше этого — не отличие: найденное по кадрам и
# записанное по звуку или руками расходятся на доли секунды и там, где совпали.
DIFF_S = 1.0
KINDS = ("recap", "intro", "outro")
KIND_LABEL = {"recap": "recap", "intro": "интро", "outro": "титры"}
# «Вернуть из .edl»: действие → что возвращать.
FROM_FILE = {"from_file": KINDS, "from_file_intro": ("intro",), "from_file_outro": ("outro",)}


def differs(now, was) -> bool:
    """Запишется не то, что лежит в .edl: кусок появился, пропал или сдвинулся больше DIFF_S."""
    if now is None or was is None:
        return (now is None) != (was is None)
    return abs(now.start - was.start) > DIFF_S or abs(now.end - was.end) > DIFF_S


def _diff_tip(now, was) -> str:
    """«в .edl 1:30-3:00, найдено 1:32-3:02» — подсказка у отличающейся ячейки."""
    return (f"в .edl {_seg_txt(was) if was else 'нет'}, "
            + (f"найдено {_seg_txt(now)}" if now else "теперь нет"))


def diff_text(counts: dict) -> str:
    """«Отличается от .edl: интро у 3, титры у 5» — пусто, если отличий нет."""
    parts = [f"{KIND_LABEL[k]} у {counts[k]}" for k in ("intro", "outro", "recap") if counts.get(k)]
    return "Отличается от .edl: " + ", ".join(parts) if parts else ""


def _unpad(seg, pad_start: float, pad_end: float):
    """Обратное `edl.apply_padding`: граница из .edl → рабочая, без отступа сезона."""
    if seg is None:
        return None
    start, end = max(0.0, seg.start - pad_start), seg.end - pad_end
    return edl.Segment(start, end) if end > start else seg


# Ключи сортировки таблицы — по одному на колонку. Сортируется сам список
# серий, поэтому порядок переживает перерисовку после каждой правки.
_SORT_KEYS = {
    "file": lambda e: e.path.name.casefold(),
    "se": lambda e: (e.season is None, e.season or 0, e.episode or 0),
    "recap": lambda e: (e.recap is None, e.recap.end if e.recap else 0.0),
    "intro": lambda e: (e.intro is None, e.intro.start if e.intro else 0.0),
    "intro_edl": lambda e: (e.file_intro is None, e.file_intro.start if e.file_intro else 0.0),
    "outro": lambda e: (e.outro is None, e.outro.start if e.outro else 0.0),
    "outro_edl": lambda e: (e.file_outro is None, e.file_outro.start if e.file_outro else 0.0),
    "edl": lambda e: not edl.has_external_edl(e.path),
    "ch": lambda e: -e.chapters,
    "tail": lambda e: -(e.tail or 0.0) if trim.needs_trim(e.tail) else 0.0,
    "note": lambda e: e.note.casefold(),
}


class EdlTab:
    def __init__(self, state):
        self.st = state
        self.eps: list[edl.EpisodeEdl] = []
        self.sort: tuple[str | None, bool] = (None, False)
        self.langs: list[str] = []
        self.near_intros: dict[Path, list[float]] = {}     # папка сезона → интро других сезонов
        # Настройки пропуска — переживают перезапуск (settings.json, раздел "edl").
        self.keep_first = True
        self.outro_to_end = True
        self.trim_tail = True
        # Сверять границы по кадрам: точнее, но сезон определяется на минуту-две дольше.
        self.video = True
        self.track = EDL_TRACK_AUTO
        self.pad = {k: "0" for k in PAD_KEYS}
        self.window = {"intro": f"{edl.INTRO_WINDOW:.0f}", "outro": f"{edl.OUTRO_WINDOW:.0f}"}
        self.chapters_with_edl = False
        self.chapters_force = False
        self.status = "Серии появятся после сканирования папки."
        self.frames: dict[str, dict] = {}
        self.load_settings()

    # -------------------------------------------------------- настройки --
    def load_settings(self) -> None:
        data = load_app_settings().get("edl")
        if not isinstance(data, dict):
            return
        self.keep_first = bool(data.get("keep_first", True))
        self.outro_to_end = bool(data.get("outro_to_end", True))
        self.trim_tail = bool(data.get("trim_tail", True))
        self.video = bool(data.get("video", True))
        track = data.get("track")
        if isinstance(track, str) and track:
            # Языка может не оказаться в новой папке — скан вернёт «Оригинал (авто)».
            self.track = track
        for key, value in (data.get("pad") or {}).items():
            if key in self.pad:
                self.pad[key] = str(value)
        for key, value in (data.get("window") or {}).items():
            if key in self.window:
                self.window[key] = str(value)

    def save_settings(self) -> None:
        update_app_settings(edl={
            "keep_first": self.keep_first, "outro_to_end": self.outro_to_end,
            "trim_tail": self.trim_tail, "track": self.track, "video": self.video,
            "pad": dict(self.pad), "window": dict(self.window),
        })

    def pad_val(self, key: str) -> float:
        return parse_time(self.pad[key]) or 0.0

    def window_val(self, key: str) -> float:
        """Окно поиска в секундах. Мусор или совсем мало — берём умолчание.

        Нижняя граница не придирка: сегмент короче MIN_LEN_S детект отбрасывает,
        так что окно в пару секунд гарантированно не нашло бы ничего.
        """
        default = edl.INTRO_WINDOW if key == "intro" else edl.OUTRO_WINDOW
        value = parse_time(self.window[key])
        return value if value and value >= 30 else default

    def padding(self) -> edl.Padding:
        return edl.Padding(*(self.pad_val(k) for k in PAD_KEYS))

    def prefer_lang(self) -> str | None:
        return None if self.track == EDL_TRACK_AUTO else self.track

    # ----------------------------------------------------------- события --
    def on_scan(self, files, rescan: bool) -> None:
        """Пересобирает список серий из скана, сохраняя уже найденные тайминги."""
        prev = {str(e.path): e for e in self.eps}
        eps: list[edl.EpisodeEdl] = []
        langs: list[str] = []
        for f in files:
            if f.error:
                continue
            file_langs = [t.language or "" for t in f.audio]
            for lang in file_langs:
                if lang and lang not in langs:
                    langs.append(lang)
            e = edl.EpisodeEdl.from_path(f.path, duration=f.duration, audio_langs=file_langs)
            e.chapters = f.chapters
            e.tail = trim.tail_seconds(f.tracks)
            # Записанное читается заново при каждом скане: с ним сравнивается найденное.
            e.file_recap, e.file_intro, e.file_outro = edl.read_edl(f.path)
            old = prev.get(str(f.path))
            if old:
                e.intro, e.outro, e.recap, e.note = old.intro, old.outro, old.recap, old.note
                e.outro_fixed_end, e.check = old.outro_fixed_end, old.check
                e.as_written = set(old.as_written)
            else:
                # Свежий скан: рабочие тайминги — из уже записанного .edl, можно
                # править вручную без повторного детекта.
                self.from_file(e)
            eps.append(e)
        self.eps = eps
        self.near_intros = {d: other_seasons_intros(d) for d in {e.path.parent for e in eps}}
        # Список пересобран в порядке скана — прежняя сортировка к нему не относится.
        self.sort = (None, False)
        self.langs = sorted(langs)
        if self.track != EDL_TRACK_AUTO and self.track not in self.langs:
            self.track = EDL_TRACK_AUTO
        self.update_status()

    # ----------------------------------------------------------- помощники --
    def from_file(self, e: edl.EpisodeEdl, kinds=KINDS) -> None:
        """Записанное в .edl → в рабочие тайминги, так что запись даст тот же файл.

        В файле лежат готовые границы, с отступами сезона, а рабочие — без них:
        отступы ложатся при записи. Поэтому здесь они вычитаются, иначе легли бы
        второй раз. kinds — что возвращать (recap, intro, outro).
        """
        pad = self.padding()
        if "recap" in kinds:
            e.recap = e.file_recap
        if "intro" in kinds:
            e.intro = _unpad(e.file_intro, pad.intro_start, pad.intro_end)
        if "outro" in kinds:
            out = e.file_outro
            # Титры, не доходящие до конца файла, кто-то задал руками — иначе их
            # дотянули бы до самого конца. Не пометив это, следующая запись растянула
            # бы их обратно и съела сцену после титров.
            e.outro_fixed_end = bool(out and e.duration and out.end < e.duration - edl.END_EPS)
            e.outro = _unpad(out, pad.outro_start, pad.outro_end if e.outro_fixed_end else 0.0)
        # Взятое из файла страница показывает серым, пока его не нашёл поиск или не задали руками.
        e.as_written |= set(kinds)

    @staticmethod
    def snapshot(eps) -> list:
        """Рабочие тайминги до правки — чтобы после неё понять, что поменялось."""
        return [(e, {k: getattr(e, k) for k in KINDS}) for e in eps]

    @staticmethod
    def forget_written(snap, same=operator.is_) -> None:
        """Поменявшееся с `snapshot` уже не «взято из .edl»: его нашли или задали.

        Поиск и «Задать» кладут новый сегмент, даже если время то же, — сравнение по
        тождеству; окно правки пересобирает все три, поэтому там — по значению.
        """
        for e, was in snap:
            for k, value in was.items():
                if not same(getattr(e, k), value):
                    e.as_written.discard(k)

    def planned(self, e: edl.EpisodeEdl):
        """(recap, intro, outro), которые запишутся в .edl серии."""
        return edl.planned_segments(e, self.padding(), self.keep_first, self.outro_to_end)

    def changes(self, e: edl.EpisodeEdl, planned=None) -> list[str]:
        """Что у серии запишется иначе, чем лежит в её .edl. Нет .edl — сравнивать не с чем."""
        if not (e.file_recap or e.file_intro or e.file_outro):
            return []
        now = dict(zip(KINDS, planned or self.planned(e)))
        return [k for k in KINDS if differs(now[k], getattr(e, f"file_{k}"))]

    def diff_counts(self, eps) -> dict:
        counts = dict.fromkeys(KINDS, 0)
        for e in eps:
            for k in self.changes(e):
                counts[k] += 1
        return counts

    def by_path(self, path) -> edl.EpisodeEdl:
        ep = next((e for e in self.eps if str(e.path) == str(path)), None)
        if ep is None:
            raise UserError("Нет такой серии", "Просканируйте папку заново.")
        return ep

    def scope(self, data: dict) -> list[edl.EpisodeEdl]:
        """Серии, к которым применять действие: все или выделенные («Применять к»)."""
        if not self.eps or self.st.stale():
            raise Info("Нет данных", "Сначала просканируйте папку.")
        if data.get("scope") == "sel":
            wanted = {str(p) for p in data.get("selected") or []}
            eps = [e for e in self.eps if str(e.path) in wanted]
            if not eps:
                raise Info("Нет выделения",
                           "Выделите серии в таблице или переключите «Применять к: ко всем сериям».")
            return eps
        return list(self.eps)

    @staticmethod
    def scope_word(data: dict, n: int) -> str:
        return f"выделенным ({n})" if data.get("scope") == "sel" else f"всем ({n})"

    @staticmethod
    def scope_phrase(data: dict) -> str:
        return ("выделенным сериям" if data.get("scope") == "sel"
                else "всем просканированным сериям")

    def track_info(self) -> str:
        """Какую именно дорожку выберет текущая настройка (язык + название)."""
        for f in self.st.files:
            if getattr(f, "error", "") or not f.audio:
                continue
            idx = edl.pick_audio_index([t.language or "" for t in f.audio], self.prefer_lang())
            if 0 <= idx < len(f.audio):
                t = f.audio[idx]
                name = t.name.strip()
                return f"→ {t.language or 'und'}" + (f" «{name}»" if name else "")
            break
        return ""

    def outro_end_active(self) -> bool:
        """Отступ конца титров на что-то влияет: галка снята или где-то конец задан."""
        return not self.outro_to_end or any(ep.outro_fixed_end for ep in self.eps)

    def update_status(self) -> None:
        keep, to_end, pad = self.keep_first, self.outro_to_end, self.padding()
        n_intro = n_outro = n_tail = 0
        for e in self.eps:
            if not (keep and edl.is_first_of_season(e) and e.intro is not None):
                if edl.apply_padding(edl.effective_intro(e, keep), pad.intro_start,
                                     pad.intro_end, e.duration):
                    n_intro += 1
            n_outro += bool(edl.final_outro(e, pad, to_end))
            n_tail += trim.needs_trim(e.tail)
        if self.eps:
            self.status = (f"Серий: {len(self.eps)}. К пропуску интро: {n_intro}, титры: {n_outro}."
                           + (f" Звук дольше видео: {n_tail}." if n_tail else ""))

    def segments(self, kind: str) -> list[tuple]:
        """Интро или титры серий с отступами: [(серия, кусок)] — только у кого они есть.

        У титров это они сами, без хвоста до конца файла: у них, как и у интро, длина от
        серии к серии одна.
        """
        pad = self.padding()
        out = []
        for e in self.eps:
            if kind == "intro":
                seg = edl.apply_padding(edl.effective_intro(e, self.keep_first), pad.intro_start,
                                        pad.intro_end, e.duration)
            else:
                # Отступ конца действует, только когда пропуск на конце титров и кончается.
                stretch = self.outro_to_end and not e.outro_fixed_end
                seg = edl.apply_padding(e.outro, pad.outro_start, 0.0 if stretch else pad.outro_end,
                                        e.duration)
            if seg is not None:
                out.append((e, seg))
        return out

    def odd(self, kind: str) -> dict:
        """Серии, у которых интро (титры) не обычной длины: {путь: (длина, обычная, где обычная)}.

        Обычная — своя у каждого сезона. Интро в сезоне нашлось у пары серий — сравнить их не с
        чем, и обычная берётся по .edl всего сериала.
        """
        by_season: dict = {}
        for e, seg in self.segments(kind):
            by_season.setdefault((e.path.parent, e.season), []).append((str(e.path), seg.length))
        out = {}
        for (folder, _), items in by_season.items():
            own = [length for _, length in items]
            near = self.near_intros.get(folder, []) if kind == "intro" and len(own) < FEW else []
            usual = usual_length(own + near, ODD_S[kind])
            if usual is not None:
                out.update({path: (length, usual, "в сериале" if near else "в сезоне")
                            for path, length in items if abs(length - usual) > ODD_S[kind]})
        return out

    def odd_line(self, kind: str) -> dict | None:
        """Что сказать над таблицей про серии с другой длиной; None — таких нет."""
        odd = self.odd(kind)
        if not odd:
            return None
        one_season = len({e.season for e in self.eps}) == 1
        names = []
        for e in self.eps:
            if str(e.path) in odd:
                se = "E%02d" % e.episode if one_season and e.episode is not None else (
                    f"S{e.season:02d}E{e.episode:02d}" if e.season is not None and e.episode is not None
                    else e.path.stem)
                names.append(f"{se} - {odd[str(e.path)][0]:.0f} с")
        rest = len(names) - ODD_SHOWN
        text = ", ".join(names[:ODD_SHOWN]) + (f" и ещё {rest}" if rest > 0 else "")
        # Для «Задать вручную» → «длительность»: там длина без отступов, они лягут сверху.
        pad = self.padding()
        usual = {u for _, u, _ in odd.values()}
        dur = usual.pop() + pad.intro_start - pad.intro_end if kind == "intro" and len(usual) == 1 else None
        return {"text": text, "paths": list(odd), "set": f"{dur:.2f}".rstrip("0").rstrip(".") if dur else ""}

    def lengths(self) -> dict:
        """Сколько длятся интро и титры — с отступами, как пойдёт в .edl.

        Серии, у которых длина не как у остальных, — отдельно (`odd_line`). Что пропуск
        титров идёт дальше, до конца файла, тоже сказано отдельно — «tail», сколько там
        обычно остаётся.
        """
        to_end = self.outro_to_end
        odd = {k: self.odd(k) for k in ("intro", "outro")}
        intro = [seg.length for e, seg in self.segments("intro") if str(e.path) not in odd["intro"]]
        outro, tails = [], []
        for e, seg in self.segments("outro"):
            stretch = to_end and not e.outro_fixed_end
            if str(e.path) not in odd["outro"]:
                outro.append(seg.length)
            if e.duration:
                tails.append((max(0.0, e.duration - seg.end), stretch))
        tail = ""
        # Сколько остаётся после титров у обычной серии сезона: у особых серий остаток
        # свой, и по ним судить нельзя. У всех разный — общего сказать нечего.
        usual = edl.usual_tail(t for t, _ in tails) if len(tails) > 1 else (tails[0][0] if tails else None)
        if usual is not None and usual > edl.END_EPS:
            skipped = sum(1 for _, s in tails if s) * 2 > len(tails)
            tail = (f"дальше до конца файла ещё около {fmt_time(usual)} - "
                    + ("тоже пропускается" if skipped else "остаётся"))
        return {"intro": typical_lengths(intro), "outro": typical_lengths(outro), "tail": tail}

    def rows(self) -> list[dict]:
        keep, to_end, pad = self.keep_first, self.outro_to_end, self.padding()
        odd = {k: self.odd(k) for k in ("intro", "outro")}
        out = []
        for e in self.eps:
            se = (f"S{e.season:02d}E{e.episode:02d}"
                  if e.season is not None and e.episode is not None else "-")
            planned = edl.planned_segments(e, pad, keep, to_end)
            _, intro_eff, outro_eff = planned
            first = keep and edl.is_first_of_season(e) and e.intro is not None
            chg = self.changes(e, planned)
            kept = [k for k in KINDS if k in e.as_written and k not in chg]

            def tip(kind, now, exact):
                # Отличие от .edl или «взято из .edl» — первой строкой, точные границы — второй.
                lines = ([_diff_tip(now, getattr(e, f"file_{kind}"))] if kind in chg
                         else ["взято из .edl"] if kind in kept and now else [])
                if str(e.path) in odd.get(kind, ()):
                    length, usual, where = odd[kind][str(e.path)]
                    lines.append(f"длина {length:.0f} с, обычно {where} {usual:.0f} с")
                return "\n".join(lines + ([exact] if exact else []))

            out.append({
                "path": str(e.path), "file": e.path.name, "se": se,
                "recap": f"0:00-{fmt_time(e.recap.end)}" if e.recap else "-",
                "recap_tip": tip("recap", e.recap, ""),
                "intro": "показ (1-я серия)" if first else _seg_txt(intro_eff),
                "intro_tip": tip("intro", intro_eff, _seg_tip(e.intro if first else intro_eff)),
                # Длина интро — у каждой серии, титров — только когда она не как у всех: время
                # в ячейке у них идёт до конца файла, и рядом с ним она сбивала бы с толку.
                "intro_len": f"{intro_eff.length:.0f} с" if intro_eff else "",
                "outro_len": f"{odd['outro'][str(e.path)][0]:.0f} с" if str(e.path) in odd["outro"] else "",
                "odd": [k for k in odd if str(e.path) in odd[k]],
                "first": first,
                "intro_edl": _seg_txt(e.file_intro),
                "intro_edl_tip": _seg_tip(e.file_intro),
                "outro": _seg_txt(outro_eff),
                "outro_tip": tip("outro", outro_eff, _seg_tip(outro_eff)),
                "outro_edl": _seg_txt(e.file_outro),
                "outro_edl_tip": _seg_tip(e.file_outro),
                # Запишется не то, что в .edl, — ячейка жёлтая («изменится»); просто
                # взято из .edl (поиск не нашёл, руками не задавали) — серая.
                "chg": chg,
                "kept": kept,
                "edl": edl.has_external_edl(e.path),
                "ch": e.chapters,
                # Пусто — хвоста нет или его не видно (у файла нет статистики дорожек).
                "tail": f"{e.tail:.0f} с" if trim.needs_trim(e.tail) else "",
                "note": e.note,
                # Детект просит посмотреть серию глазами — заметка оранжевым.
                "warn": e.check,
            })
        return out

    def to_dict(self) -> dict:
        if self.eps and self.st.stale():
            # Папку сменили, а новую ещё не просканировали: серии прежней не показываем, но
            # и не забываем — вернутся к ней, найденное на месте. Зовут под `st.lock`.
            eps, self.eps = self.eps, []
            try:
                return self.to_dict()
            finally:
                self.eps = eps
        rows = self.rows()
        missing = edl.missing_tools()
        counts = self.diff_counts(self.eps)
        self.update_status()
        return {
            "rows": rows,
            "sort": list(self.sort),
            "status": self.status,
            "lengths": self.lengths(),
            "odd": {k: self.odd_line(k) for k in ("intro", "outro")},
            "have_eps": bool(self.eps),
            "have_files": sum(1 for r in rows if r["edl"]),
            "diff": diff_text(counts),
            "diff_by": counts,
            "have_diff": sum(1 for r in rows if r["chg"]),
            "have_chapters": sum(1 for e in self.eps if e.chapters),
            "tools_missing": missing,
            "tools_hint": edl.install_hint(missing) if missing else "",
            "cpu_hint": edl.cpu_hint(),
            "keep_first": self.keep_first,
            "outro_to_end": self.outro_to_end,
            "trim_tail": self.trim_tail,
            "video": self.video,
            "hwdec": bool(edl.hw_device()),
            "trim_min": trim.TAIL_MIN_S,
            "track": self.track,
            "tracks": [EDL_TRACK_AUTO] + self.langs,
            "track_info": self.track_info(),
            "pad": dict(self.pad),
            "window": dict(self.window),
            "window_default": edl.INTRO_WINDOW,
            "outro_end_active": self.outro_end_active(),
            "chapters_with_edl": self.chapters_with_edl,
            "chapters_force": self.chapters_force,
            "frame_step": edl.FRAME_STEP,
        }


def tab() -> EdlTab:
    return current_app.config["STATE"].tabs["edl"]


def setup(state) -> None:
    state.add_tab("edl", EdlTab(state))


def _idle() -> EdlTab:
    t = tab()
    t.st.jobs.ensure_idle()
    return t


def _ok():
    tab().st.touch()
    return jsonify({"ok": True})


# ------------------------------------------------------------ настройки --
@bp.post("/api/edl/settings")
def settings():
    t = _idle()
    data = replies.body()
    for key in ("keep_first", "outro_to_end", "trim_tail", "video", "chapters_with_edl",
                "chapters_force"):
        if key in data:
            setattr(t, key, bool(data[key]))
    if data.get("track") in [EDL_TRACK_AUTO] + t.langs:
        t.track = data["track"]
    for key, value in (data.get("pad") or {}).items():
        if key in t.pad:
            t.pad[key] = str(value).strip() or "0"
    for key, value in (data.get("window") or {}).items():
        if key in t.window:
            t.window[key] = str(value).strip()
    t.save_settings()
    return _ok()


@bp.post("/api/edl/sort")
def sort():
    """Клик по заголовку: сортировка по колонке, повторный клик — наоборот.

    Пустые значения при прямом порядке уходят вниз, при обратном поднимаются
    наверх — так серии без найденного интро собираются в кучу одним кликом.
    """
    t = _idle()
    col = str(replies.body().get("col", ""))
    key = _SORT_KEYS.get(col)
    if key is None or not t.eps:
        return _ok()
    prev_col, prev_rev = t.sort
    t.sort = (col, not prev_rev if col == prev_col else False)
    t.eps.sort(key=key, reverse=t.sort[1])
    return _ok()


# ------------------------------------------------------- задать вручную --
@bp.post("/api/edl/manual")
def manual():
    """Значения «Задать вручную» — ко всем или к выделенным сериям."""
    t = _idle()
    data = replies.body()
    op = str(data.get("op", ""))
    v = data.get("values") or {}
    log = t.st.log.add

    if op == "calc_outro_last":
        return _calc_outro_last(t, data, v)

    eps = t.scope(data)
    word = t.scope_word(data, len(eps))
    snap = t.snapshot(eps)
    if op == "intro":
        s, e_ = parse_time(v.get("intro_start")), parse_time(v.get("intro_end"))
        if s is None or e_ is None or e_ <= s:
            raise Info("Интро", "Укажите начало и конец интро (например 0:00 и 0:13).")
        for ep in eps:
            ep.intro = edl.Segment(s, e_)
        log(f"Интро задано {word}: {fmt_time(s)}-{fmt_time(e_)}.")
    elif op == "intro_dur":
        # Конец интро = его начало + N сек. Начало у каждой серии остаётся своё
        # (из детекта или ручной правки) — серии без начала пропускаются.
        n = parse_time(v.get("intro_dur"))
        if not n or n <= 0:
            raise Info("Интро", "Укажите продолжительность интро в секундах (например 30) - "
                                "конец станет «начало + N» у серий с известным началом.")
        done = skipped = 0
        for ep in eps:
            if ep.intro:
                ep.intro = edl.Segment(ep.intro.start, ep.intro.start + n)
                done += 1
            else:
                skipped += 1
        msg = f"Длительность интро {fmt_time(n)} применена: {done} серий."
        if skipped:
            msg += f" Пропущено без начала интро: {skipped} (задайте начало двойным кликом)."
        log(msg)
    elif op == "outro":
        s = parse_time(v.get("outro_start"))
        if s is None:
            raise Info("Титры", "Укажите начало титров (например 20:30). "
                                "Конец можно не указывать - тогда до конца файла.")
        fixed = parse_time(v.get("outro_end"))
        if fixed is not None and fixed <= s:
            raise Info("Титры", "Конец титров должен быть позже начала.")
        for ep in eps:
            end = fixed if fixed is not None else (ep.duration or (s + 60))
            ep.outro = edl.Segment(s, end) if end > s else None
            ep.outro_fixed_end = ep.outro is not None and fixed is not None
        tail = f"по {fmt_time(fixed)}" if fixed is not None else "до конца файла"
        log(f"Титры заданы {word}: с {fmt_time(s)} {tail}.")
    elif op == "outro_last":
        n = parse_time(v.get("outro_last"))
        if not n or n <= 0:
            raise Info("Титры", "Укажите длительность титров в секундах (например 60) - "
                                "вырежутся последними N сек каждой серии.")
        done = 0
        for ep in eps:
            if ep.duration:
                ep.outro = edl.Segment(max(0.0, ep.duration - n), ep.duration)
                ep.outro_fixed_end = False
                done += 1
        log(f"Титры заданы как последние {fmt_time(n)} ({done} серий с известной длительностью).")
    elif op == "recap":
        x = parse_time(v.get("recap_end"))
        if not x or x <= 0:
            raise Info("Recap", "Укажите конец recap (например 0:13) - начало с начала файла.")
        for ep in eps:
            ep.recap = edl.Segment(0.0, x)
        log(f"Recap задан {word}: 0:00-{fmt_time(x)}.")
    elif op in ("clear_intro", "clear_outro", "clear_recap"):
        kind = op[len("clear_"):]
        label = {"intro": "интро", "outro": "титры", "recap": "recap"}[kind]
        for ep in eps:
            setattr(ep, kind, None)
            if kind == "outro":
                ep.outro_fixed_end = False
        log(f"Убрано «{label}» у {len(eps)} серий.")
    elif op == "clear_all":
        replies.confirm("clear", "Убрать всё?",
                        f"Сбросить интро, титры и recap у {len(eps)} серий?", yes="Сбросить",
                        danger=True, about=[e.path for e in eps])
        for ep in eps:
            ep.intro = ep.outro = ep.recap = None
            ep.outro_fixed_end = False
        log(f"Сброшены интро/титры/recap у {len(eps)} серий.")
    elif op in FROM_FILE:
        # Записанное → в рабочие: где найденное хуже того, что уже лежит в .edl.
        kinds = FROM_FILE[op]
        what = {"from_file": "то, что запишется, не отличается", "from_file_intro": "интро не отличается",
                "from_file_outro": "титры не отличаются"}[op]
        back = [ep for ep in eps if set(t.changes(ep)) & set(kinds)]
        if not back:
            raise Info("Нечего возвращать",
                       f"У этих серий {what} от записанного в .edl."
                       if any(ep.file_recap or ep.file_intro or ep.file_outro for ep in eps)
                       else "У этих серий нет .edl.")
        for ep in back:
            t.from_file(ep, kinds)
        n = len(back)
        done = {"from_file": "Возвращено", "from_file_intro": "Интро возвращено",
                "from_file_outro": "Титры возвращены"}[op]
        log(f"{done} из .edl у {n} {_plural(n, 'серии', 'серий', 'серий')}.")
    else:
        raise UserError("Неизвестное действие", op)
    if op not in FROM_FILE:
        t.forget_written(snap)
    return _ok()


def _calc_outro_last(t: EdlTab, data: dict, v: dict):
    """Продолжительность титров = длительность серии − время их начала.

    В плеере видно, КОГДА титры начались, а поле «последние N сек» просит их
    ПРОДОЛЖИТЕЛЬНОСТЬ. Достаточно одной серии — разницу посчитаем сами.
    """
    start = parse_time(v.get("outro_from_start"))
    if start is None or start < 0:
        raise Info("Титры", "Укажите, на какой минуте пошли титры - MM:SS или секунды "
                            "(например 56:10).")
    if not t.eps:
        raise Info("Нет данных", "Сначала просканируйте папку.")
    # Серия, по которой считаем: выделенная, иначе первая с известной длительностью.
    wanted = {str(p) for p in data.get("selected") or []}
    pool = [e for e in t.eps if str(e.path) in wanted] or t.eps
    ref = next((e for e in pool if e.duration), None)
    if ref is None:
        raise Info("Нет длительности", "У этих серий неизвестна длительность - считать не от чего.")
    if start >= ref.duration:
        raise Info("Титры", f"Титры не могут начинаться позже конца серии: у «{ref.path.name}» "
                            f"длительность {fmt_time(ref.duration)}.")
    length = ref.duration - start
    text = (f"{fmt_time(ref.duration)} − {fmt_time(start)} = {fmt_time(length)} → "
            f"{length:.0f} сек")
    t.st.log.add(f"Продолжительность титров по «{ref.path.name}»: {fmt_time(ref.duration)} − "
                 f"{fmt_time(start)} = {length:.0f} сек. Подставлено в «последние» - "
                 "нажмите «Задать».")
    return jsonify({"outro_last": f"{length:.0f}", "calc": text})


# ------------------------------------------------------- правка серии --
@bp.post("/api/edl/episode/get")
def episode_get():
    t = tab()
    ep = t.by_path(replies.body().get("path"))
    return jsonify({
        "path": str(ep.path), "name": ep.path.name, "duration": ep.duration,
        "rc": fmt_exact(ep.recap.end) if ep.recap else "",
        "is": fmt_exact(ep.intro.start) if ep.intro else "",
        "ie": fmt_exact(ep.intro.end) if ep.intro else "",
        "os": fmt_exact(ep.outro.start) if ep.outro else "",
        "oe": fmt_exact(ep.outro.end) if (ep.outro and ep.outro_fixed_end) else "",
    })


@bp.post("/api/edl/episode")
def episode_save():
    t = _idle()
    data = replies.body()
    e = t.by_path(data.get("path"))
    snap = t.snapshot([e])
    rc = parse_time(data.get("rc"))
    is_, ie = parse_time(data.get("is")), parse_time(data.get("ie"))
    os_, oe = parse_time(data.get("os")), parse_time(data.get("oe"))
    e.recap = edl.Segment(0.0, rc) if (rc is not None and rc > 0) else None
    if is_ is not None and ie is None:
        # Конец не задан — берём «начало + длительность интро» из «Задать вручную».
        dur = parse_time(data.get("intro_dur"))
        if dur and dur > 0:
            ie = is_ + dur
    e.intro = edl.Segment(is_, ie) if (is_ is not None and ie is not None and ie > is_) else None
    if os_ is not None and oe is not None and oe > os_:
        # Конец указан руками — он главнее галки «титры до конца файла».
        e.outro, e.outro_fixed_end = edl.Segment(os_, oe), True
    elif os_ is not None:
        end = e.duration or (e.outro.end if e.outro else os_ + 60)
        e.outro = edl.Segment(os_, end) if end > os_ else None
        e.outro_fixed_end = False
    else:
        e.outro = None
        e.outro_fixed_end = False
    e.check = False            # серию посмотрели и поправили руками
    t.forget_written(snap, same=operator.eq)
    return _ok()


@bp.post("/api/edl/shift")
def shift():
    """«Сдвинуть все серии»: поправка, найденная по кадрам, — в отступ сезона."""
    t = _idle()
    data = replies.body()
    key = BOUND_PADS.get(str(data.get("bound")))
    if key is None:
        raise UserError("Нечего сдвигать", "У recap нет отступа сезона.")
    try:
        delta = float(data.get("delta"))
    except (TypeError, ValueError):
        raise UserError("Нет сдвига", "Выберите кадр.")
    new = round(t.pad_val(key) + delta, 2)
    t.pad[key] = f"{new:.2f}".rstrip("0").rstrip(".")
    t.save_settings()
    name = Path(str(data.get("path", ""))).name
    label = {"intro_start": "начало интро", "intro_end": "конец интро",
             "outro_start": "начало титров", "outro_end": "конец титров"}[key]
    t.st.log.add(f"Отступ «{label}» сдвинут на {delta:+.2f} с (теперь {new:+.2f} с) - "
                 f"по кадрам серии «{name}».")
    t.st.touch()
    return jsonify({"ok": True, "pad": t.pad[key]})


# ----------------------------------------------------------- кадры --
@bp.post("/api/edl/frames")
def frames_start():
    """Полоса кадров вокруг границы — увидеть глазами, куда она попала.

    Кадры читаются в своём потоке, не операцией: это секунды, и правке серии
    они мешать не должны. Страница спрашивает готовые по номеру полосы.
    """
    t = tab()
    data = replies.body()
    ep = t.by_path(data.get("path"))
    ffmpeg = edl.find_ffmpeg()
    if not ffmpeg:
        raise UserError("Нет ffmpeg", edl.install_hint(["ffmpeg"]))
    try:
        center = float(data.get("center"))
        step = float(data.get("step") or edl.FRAME_STEP)
    except (TypeError, ValueError):
        raise UserError("Нет границы", "Укажите время границы.")
    times = edl.frame_times(center, ep.duration, step=step)
    token = secrets.token_hex(8)
    session = {"times": times, "pngs": {}, "done": False, "stop": False, "at": time.time()}
    # Держим только последние полосы: кадры в памяти, а смотрят их один раз.
    for old in sorted(t.frames, key=lambda k: t.frames[k]["at"])[:-3]:
        t.frames[old]["stop"] = True
        t.frames.pop(old, None)
    t.frames[token] = session

    def work():
        edl.grab_frames(ffmpeg, ep.path, times,
                        on_frame=lambda i, png: session["pngs"].__setitem__(i, png),
                        stop=lambda: session["stop"])
        session["done"] = True

    threading.Thread(target=work, daemon=True).start()
    return jsonify({"token": token, "times": times, "center": center})


@bp.get("/api/edl/frames/<token>")
def frames_status(token):
    session = tab().frames.get(token)
    if session is None:
        raise UserError("Кадры устарели", "Нажмите «Показать кадры» ещё раз.")
    return jsonify({"done": session["done"],
                    # Кадры дописывает другой поток — перебираем снимок словаря.
                    "ready": {i: bool(png) for i, png in list(session["pngs"].items())}})


@bp.get("/api/edl/frames/<token>/<int:i>.png")
def frame_png(token, i):
    session = tab().frames.get(token)
    png = session["pngs"].get(i) if session else None
    if not png:
        return ("", 404)
    return send_file(io.BytesIO(png), mimetype="image/png", max_age=3600)


@bp.post("/api/edl/cut")
def cut():
    """Ближайшая к моменту склейка: граница обычно стоит на смене плана, а на глаз
    по полосе кадров в неё не попасть точнее шага полосы."""
    t = tab()
    data = replies.body()
    ep = t.by_path(data.get("path"))
    ffmpeg = edl.find_ffmpeg()
    if not ffmpeg:
        raise UserError("Нет ffmpeg", edl.install_hint(["ffmpeg"]))
    try:
        at = float(data.get("at"))
    except (TypeError, ValueError):
        raise UserError("Нет границы", "Укажите время границы.")
    found = edl.nearest_cut(ffmpeg, ep.path, at)
    if found is None:
        return jsonify({"at": None})
    return jsonify({"at": found, "text": fmt_exact(found), "delta": found - at})


@bp.post("/api/edl/player")
def player():
    """Открыть серию в плеере на секунде — только на своей машине."""
    t = tab()
    if t.st.mode != "desktop":
        raise UserError("Плеер недоступен", "Программа работает на сервере - плеера рядом нет.")
    data = replies.body()
    ep = t.by_path(data.get("path"))
    try:
        at = float(data.get("at"))
    except (TypeError, ValueError):
        raise UserError("Нет времени", "Выберите кадр или задайте границу.")
    name = edl.open_in_player(ep.path, at)
    if not name:
        raise UserError("Плеер не найден", "Нужен IINA, mpv или VLC.")
    return jsonify({"player": name, "at": fmt_time(at)})


# ------------------------------------------------------------ детект --
CHAPTER_TOL_S = 2.0            # найденное начало интро дальше этого от главы релиза — повод посмотреть


def _compare_with_chapters(eps, before) -> None:
    """Найденное интро расходится с главой «OP» релиза — заметка «проверьте».

    Границы главы не меняют: есть они мало где, и точны не везде. before — интро серий до
    поиска: оставшееся прежним не сверяем, его поиск не находил.
    """
    extract = core.find_tool("mkvextract")
    if not extract:
        return
    for e, was in zip(eps, before):
        if not e.chapters or e.intro is None or e.intro is was:
            continue
        op = chapters.opening_start(chapters.read_chapters(e.path, extract) or [], e.intro.start)
        if op is None or abs(op - e.intro.start) <= CHAPTER_TOL_S:
            continue
        note = f"интро: в главах файла начало {fmt_time(op)}, найдено {fmt_time(e.intro.start)} - проверьте"
        e.note = "; ".join(x for x in (e.note, note) if x)
        e.check = True


@bp.post("/api/edl/detect")
def detect():
    t = _idle()
    st = t.st
    data = replies.body()
    scope = t.scope(data)
    missing = edl.missing_tools()
    if missing:
        raise UserError("Нет инструментов для детекта", edl.install_hint(missing))
    # Детект ищет то, что повторяется между сериями, поэтому по выделению он
    # сравнивает серии ТОЛЬКО внутри выделенного. Одной серии для этого мало.
    if len(scope) < 2:
        special = edl.parse_season_episode(scope[0].path)[0] == 0 if scope else False
        raise Info("Мало серий", "Детект сравнивает серии между собой - нужно хотя бы две.\n"
                   + ("Спецвыпуск выделите вместе с сериями его сезона - сравнится с ними."
                      if special else
                      "Выделите больше строк или переключите «Применять к: ко всем сериям»."))
    fpcalc, ffmpeg = edl.find_fpcalc(), edl.find_ffmpeg()
    # Свежий прогон — свежие заметки: detect_season дописывает через «; ».
    for e in scope:
        e.note, e.check = "", False
    snap = t.snapshot(scope)
    # Выделили серии сезона вместе со спецвыпуском — сравнить их вместе (`detect_groups`).
    seasons = edl.detect_groups([e.path for e in scope], joint=data.get("scope") == "sel")
    by_path = {str(e.path): e for e in scope}
    prefer = t.prefer_lang()
    win_in, win_out = t.window_val("intro"), t.window_val("outro")
    video = t.video
    where = ("на графике" if edl.hw_device() else "на процессоре") if video else ""
    st.log.add(f"АВТОДЕТЕКТ по {t.scope_word(data, len(scope))}: сезонов {len(seasons)}, "
               f"дорожка: {t.track}, окно {win_in:.0f}/{win_out:.0f} с, "
               f"сверка по кадрам: {'да, ' + where if video else 'нет'}…")
    # Отпечатки переживают прогон: повторный детект идёт из кэша, не вычитывая
    # гигабайты с диска или сетевой шары заново.
    cache = paths.cache_dir() / "fingerprints"
    stats: dict = {}
    order = sorted(seasons.items(), key=lambda kv: (kv[0] is None, kv[0] or 0))
    scale = 1000

    def work(job):
        job.progress(0, scale, "чтение звука…")
        edl.prune_cache(cache)
        for num, (season, eps_paths) in enumerate(order):
            if job.cancelled():
                break
            eps = [by_path[str(p)] for p in eps_paths]
            head = f"сезон {season} · " if len(order) > 1 and season is not None else ""

            def progress(frac, text, num=num, head=head):
                job.progress((num + frac) / len(order) * scale, scale, head + text)

            before = [e.intro for e in eps]
            edl.detect_season(eps, fpcalc, ffmpeg, prefer_lang=prefer, progress=progress,
                              stop=job.cancelled, intro_window=win_in, outro_window=win_out,
                              cache_dir=cache, stats=stats, video=video)
            _compare_with_chapters(eps, before)

    def done(job, _):
        # Найденное — уже не «взято из .edl»; не нашлось — осталось записанное, серым.
        t.forget_written(snap)
        fi = sum(1 for e in scope if e.intro)
        fo = sum(1 for e in scope if e.outro)
        look = sum(1 for e in scope if e.check)
        n = len(scope)
        cached = (f" Отпечатков из кэша: {stats.get('cached', 0)} из {stats['total']}."
                  if stats.get("total") else "")
        exact = (f" По кадрам сверено границ: {stats.get('exact', 0)} из {stats['bounds']}."
                 if video and stats.get("bounds") else "") + decoded_by(stats)
        if job.cancelled():
            msg = f"Детект отменён. Найдено до отмены: интро {fi}/{n}, титры {fo}/{n}.{cached}"
        else:
            # Recap детект ставит сам, только когда нашёл заставку канала в начале файла.
            rc = f", recap {stats['recap']}/{n}" if stats.get("recap") else ""
            diff = diff_text(t.diff_counts(scope))
            diff = f" {diff} (жёлтым)." if diff else ""
            msg = f"Детект готов: интро {fi}/{n}, титры {fo}/{n}{rc}.{diff}{exact}{cached}"
            if look:
                msg += f" Посмотрите глазами: {look} (заметка оранжевым)."
        st.log.add(msg + ("" if job.cancelled() or look else " Проверьте таблицу и при нужде поправьте."))
        job.summary = msg

    job = st.jobs.start("Определение заставок", work, on_done=done, tabs=TABS)
    return jsonify({"job": job.to_dict()})


# ------------------------------------------------------ главы Matroska --
def _chapters_plan(t: EdlTab, scope):
    """Что и куда писать: (mkvpropedit, план, пропущенные).

    Пропущенные — файлы с чужими главами: mkvpropedit заменяет набор целиком,
    и деление фильма на сцены пропало бы безвозвратно. Берём их в работу,
    только когда это разрешено галкой.
    """
    propedit = core.find_tool("mkvpropedit")
    extract = core.find_tool("mkvextract")
    if not (propedit and extract):
        raise UserError("Нет MKVToolNix", "Для глав нужны mkvpropedit и mkvextract из MKVToolNix.\n"
                        + ("choco install mkvtoolnix" if sys.platform == "win32"
                           else "brew install mkvtoolnix"))
    keep, to_end, pad = t.keep_first, t.outro_to_end, t.padding()
    plan, skipped = [], []
    for e in scope:
        points = chapters.build_points(e, pad, keep, to_end)
        if not points:
            continue
        # Глав нет — проверять нечего; иначе смотрим, наша ли это разметка.
        state = chapters.state(e.path, extract) if e.chapters else "none"
        if state == "none" and e.chapters:
            state = "foreign"           # скан главы видел, а прочитать их не вышло
        if state == "foreign" and not t.chapters_force:
            skipped.append(e)
        else:
            plan.append((e, points))
    return propedit, plan, skipped


@bp.post("/api/edl/chapters")
def write_chapters():
    t = _idle()
    st = t.st
    data = replies.body()
    scope = t.scope(data)
    propedit, plan, skipped = _chapters_plan(t, scope)
    if not plan:
        raise Info("Нечего размечать",
                   "Нет ни интро, ни титров, ни recap - главы строить не из чего."
                   if not skipped else
                   f"У всех серий ({len(skipped)}) свои главы, они не тронуты.\n"
                   "Чтобы заменить их, включите «перезаписывать чужие главы».")
    tail = f"\nПропущено с чужими главами: {len(skipped)}." if skipped else ""
    replies.confirm("go", "Запись глав",
                    f"Записать главы в {len(plan)} файлов - по {t.scope_phrase(data)}?\n"
                    "Правится только заголовок MKV, видео не перекодируется." + tail
                    + seeding.header_note(st.path, [e.path for e, _ in plan]),
                    yes="Записать", about=[f"{e.path}|{points}" for e, points in plan])

    def work(job):
        ok = 0
        for n, (ep, points) in enumerate(plan, 1):
            if job.cancelled():
                break
            job.progress(n - 1, len(plan), f"{n}/{len(plan)}: {ep.path.name}")
            with busy.hold(ep.path.parent, cancel=job.cancelled) as mine:
                done = mine and chapters.write_chapters(ep.path, points, propedit)
            if done:
                ep.chapters = len(points)
                ok += 1
                st.log.add(f"  ✓ {ep.path.name}: глав {len(points)}")
            else:
                st.log.add(f"  ✗ {ep.path.name}: записать не удалось")
            st.touch()
        st.log.add(f"Главы записаны: {ok}.")
        job.summary = f"Готово: главы записаны у {ok} из {len(plan)}"

    job = st.jobs.start("Запись глав", work, tabs=TABS)
    return jsonify({"job": job.to_dict()})


@bp.post("/api/edl/chapters/clear")
def clear_chapters():
    """Убирает ТОЛЬКО свою разметку: чужие главы не наши, чтобы их удалять."""
    t = _idle()
    st = t.st
    data = replies.body()
    scope = t.scope(data)
    propedit = core.find_tool("mkvpropedit")
    extract = core.find_tool("mkvextract")
    if not (propedit and extract):
        raise UserError("Нет MKVToolNix", "Нужны mkvpropedit и mkvextract.")
    ours = [e for e in scope if e.chapters and chapters.state(e.path, extract) == "ours"]
    if not ours:
        raise Info("Нет наших глав", "Среди этих серий нет файлов с нашей разметкой. "
                                     "Чужие главы кнопка не трогает.")
    replies.confirm("go", "Удаление глав", f"Убрать главы из {len(ours)} файлов?"
                    + seeding.header_note(st.path, [e.path for e in ours]),
                    yes="Убрать", danger=True, about=[e.path for e in ours])

    def work(job):
        gone = 0
        for n, e in enumerate(ours, 1):
            if job.cancelled():
                break
            job.progress(n - 1, len(ours), f"{n}/{len(ours)}: {e.path.name}")
            with busy.hold(e.path.parent, cancel=job.cancelled) as mine:
                done = mine and chapters.clear_chapters(e.path, propedit)
            if done:
                e.chapters = 0
                gone += 1
        st.log.add(f"Главы убраны: {gone}.")
        job.summary = f"Главы убраны: {gone}"

    job = st.jobs.start("Удаление глав", work, tabs=TABS)
    return jsonify({"job": job.to_dict()})


@bp.post("/api/edl/delete")
def delete_edl():
    t = _idle()
    data = replies.body()
    scope = t.scope(data)
    existing = [e for e in scope if edl.has_external_edl(e.path)]
    if not existing:
        raise Info("Нет .edl", f"Рядом с этими сериями ({t.scope_phrase(data)}) нет .edl файлов.")
    replies.confirm("go", "Удаление .edl",
                    f"Удалить {len(existing)} файлов .edl - по {t.scope_phrase(data)}?",
                    yes="Удалить", danger=True, about=[e.path for e in existing])
    n = 0
    for e in existing:
        if edl.delete_edl(e.path):
            e.file_recap = e.file_intro = e.file_outro = None
            n += 1
    t.st.log.add(f"Удалено .edl: {n}.")
    return _ok()


# ----------------------------------------------------------- запись .edl --
@bp.post("/api/edl/write")
def write_edl():
    t = _idle()
    data = replies.body()
    scope = t.scope(data)
    keep, to_end, pad = t.keep_first, t.outro_to_end, t.padding()
    to_write = [e for e in scope
                if edl.apply_padding(edl.effective_intro(e, keep), pad.intro_start, pad.intro_end,
                                     e.duration)
                or edl.final_outro(e, pad, to_end) or e.recap]
    if not to_write:
        raise Info("Нечего записывать", "Нет ни интро, ни титров. Сначала «Определить "
                                        "автоматически» или задайте вручную.")
    prepared = _chapters_plan(t, scope) if t.chapters_with_edl else None
    # Хвост режется до записи .edl этой серии: конец титров в .edl и главах
    # должен лечь на новый конец файла, а не на старый, за концом видео.
    to_trim = [e for e in scope if trim.needs_trim(e.tail)] if t.trim_tail else []
    # Обрезка переписывает файл целиком, поэтому раздаваемые — только .edl, без неё.
    owners, qbit_error = seeding.owners(t.st.path, [e.path for e in to_trim]) if to_trim else ({}, "")
    seeded = [e for e in to_trim if str(e.path) in owners]
    to_trim = [e for e in to_trim if str(e.path) not in owners]
    tools = None
    if to_trim:
        tools, missing = trim.find_tools()
        if tools is None:
            raise UserError("Нечем обрезать хвост",
                            f"Не найдены: {', '.join(missing)}.\n"
                            + ("Установите ffmpeg и MKVToolNix и добавьте их в PATH."
                               if sys.platform == "win32" else "brew install ffmpeg mkvtoolnix")
                            + "\n\nИли снимите галку «Обрезать хвост после конца видео».")
    extra = ""
    if prepared:
        _, plan, skipped = prepared
        extra = f"\nЗаодно главы в MKV: {len(plan)} файлов."
        if skipped:
            extra += f" Пропущено с чужими главами: {len(skipped)}."
        extra += seeding.header_note(t.st.path, [e.path for e, _ in plan])
    if to_trim and qbit_error:
        replies.confirm("qbit", "qBittorrent не ответил",
                        f"{qbit_error}\n\nНе проверить, нет ли этих файлов в раздаче, а хвост "
                        "после конца видео обрезается перепаковкой. Если есть, qBittorrent при "
                        "перепроверке будет докачивать их заново поверх.\n\nЗаписать без "
                        "обрезки - снимите галку «Обрезать хвост после конца видео».",
                        yes="Обрезать всё равно", danger=True, about=[e.path for e in to_trim])
    if seeded:
        extra += (f"\n\nЕщё раздаются в qBittorrent (хвост не обрезается): {len(seeded)} - "
                  "уберите раздачу и запишите .edl ещё раз.")
    if to_trim:
        longest = max(e.tail for e in to_trim)
        extra += (f"\n\nУ {len(to_trim)} файлов звук идёт дальше картинки (до {longest:.0f} с) - "
                  "перед записью их .edl хвост обрезается. Без перекодирования, но каждый файл "
                  "переписывается целиком - несколько минут на серию. Оригинал заменяется только "
                  "после сверки с ним.")
    replies.confirm("go", "Запись .edl",
                    f"Записать {len(to_write)} файлов .edl - по {t.scope_phrase(data)}?\n"
                    "Существующие .edl будут перезаписаны."
                    + ("" if to_trim else " Видео не трогается.") + extra, yes="Записать",
                    about=[f"{e.path}|{e.recap}|{e.intro}|{e.outro}|{e in to_trim}" for e in scope]
                    + [keep, to_end, pad, len(prepared[1]) if prepared else 0])
    job = _run_edl(t, scope, pad, keep, to_end, tools, to_trim, prepared)
    return jsonify({"job": job.to_dict()})


def _run_edl(t: EdlTab, scope, pad, keep, to_end, tools, to_trim, prepared):
    """Пишет .edl в фоне — серия за серией (pipeline.run_episode).

    Серия с хвостом сначала обрезается, и сразу за этим пишутся её .edl и
    главы; только потом берёмся за следующую. Обрезка занимает минуты, поэтому
    прогресс идёт долями внутри файла, а обрезанная серия пересканируется —
    длительность и хвост в таблице сразу новые. Оборвалась сеть — ждём её и
    повторяем шаг. Отмена не начинает следующую серию, а обрезку посреди серии
    бросает, оставляя файл как был.
    """
    st = t.st
    log = st.log.add
    trim_set = {str(e.path) for e in to_trim}
    propedit, planned = ((prepared[0], {str(e.path) for e, _ in prepared[1]})
                         if prepared else (None, set()))
    # Обрезка — минуты, .edl и главы — секунды: вес в полосе прогресса по этому.
    weights = [100 if str(e.path) in trim_set else 1 for e in scope]
    total = sum(weights)
    tally = {"edl": 0, "edl_failed": 0, "trimmed": 0, "trim_failed": 0,
             "chapters": 0, "chapters_failed": 0, "seen": 0}
    # Время без сети в оценку «осталось» не входит: иначе после получаса
    # ожидания она бы раздулась до конца пачки.
    clock = {"started": time.monotonic(), "offline_since": None}

    def work(job):
        def show(n, frac, offline=""):
            done = (sum(weights[:n]) + frac * weights[n]) / total
            text = f"Серия {n + 1}/{len(scope)}"
            if offline:
                text += f" · {offline} · нет доступа к файлу - жду сеть"
            elif str(scope[n].path) in trim_set and frac < 1:
                stage = "перепаковка" if frac < trim.REMUX_SHARE else "проверка"
                text += f" · обрезка хвоста · {stage} · {frac * 100:.0f}%"
            else:
                text += " · запись .edl" + (" и глав" if str(scope[n].path) in planned else "")
            elapsed = time.monotonic() - clock["started"]
            # Первые секунды оценка скачет — показываем её, когда есть на что опереться.
            if not offline and done > 0.02 and elapsed > 20:
                left = elapsed * (1 - done) / done
                text += " · осталось " + (f"~{math.ceil(left / 60)} мин" if left >= 60 else "<1 мин")
            job.progress(done * total, total, text)

        def waiting(on, step, n, ep):
            what, note = _NET_STEPS[step]
            if on:
                clock["offline_since"] = time.monotonic()
                show(n, 0.0, offline=what)
                log(f"  ⚠ {ep.path.name}: пропал доступ к файлу ({what}) - похоже, отвалилась "
                    f"сеть. {note}Жду связь и повторю. Не ждать - «Отмена».")
            else:
                if clock["offline_since"] is not None:
                    clock["started"] += time.monotonic() - clock["offline_since"]
                    clock["offline_since"] = None
                log(f"  … {ep.path.name}: связь вернулась, {what} заново")
                show(n, 0.0)

        def trimmed(run, ep):
            """Обрезка серии кончилась — в журнал и в таблицу, не дожидаясь .edl."""
            name, res = ep.path.name, run.trim
            if res.ok and not res.skipped:
                tally["trimmed"] += 1
                fresh = run.fresh
                if fresh is not None and not fresh.error:
                    st.replace_file(fresh)
                    ep.duration = fresh.duration
                    ep.chapters = fresh.chapters
                    ep.tail = trim.tail_seconds(fresh.tracks)
                log(f"  ✓ {name}: {res.message}, {fmt_time(res.old_duration)} → "
                    f"{fmt_time(res.new_duration)}")
            elif res.ok or res.cancelled:
                log(f"  - {name}: {res.message}")
            else:
                tally["trim_failed"] += 1
                log(f"  ✗ {name}: {res.message} - оригинал не тронут")
            st.touch()

        for n, ep in enumerate(scope):
            if job.cancelled():
                break
            if str(ep.path) in trim_set:
                log(f"  … {ep.path.name}: хвост {ep.tail:.0f} с, обрезаю")
            show(n, 0.0)
            with busy.hold(ep.path.parent, cancel=job.cancelled) as mine:
                if not mine:
                    break               # отменили, пока папку держала автоматика
                run = pipeline.run_episode(
                    ep, pad, keep, to_end,
                    tools=tools if str(ep.path) in trim_set else None,
                    propedit=propedit if str(ep.path) in planned else None,
                    progress=lambda frac, n=n: show(n, frac),
                    cancel=job.cancelled,
                    waiting=lambda on, step, n=n, ep=ep: waiting(on, step, n, ep),
                    trimmed=lambda run, ep=ep: trimmed(run, ep))
            tally["seen"] += 1
            name = ep.path.name
            if run.edl:
                tally["edl"] += 1
                # Записанное теперь такое — отличий от .edl у серии больше нет.
                ep.file_recap, ep.file_intro, ep.file_outro = edl.read_edl(ep.path)
                log(f"  ✓ {run.edl.name}")
            elif run.edl_error:
                tally["edl_failed"] += 1
                log(f"  ✗ {edl.edl_path(ep.path).name}: {run.edl_error}")
            if run.chapters is not None:
                tally["chapters"] += 1
                ep.chapters = run.chapters
                log(f"  ✓ {name}: глав {run.chapters}")
            elif run.chapters_failed:
                tally["chapters_failed"] += 1
                log(f"  ✗ {name}: главы записать не удалось")
            show(n, 1.0)
            st.touch()
            if run.cancelled:
                break

        cancelled = job.cancelled()
        parts = [f".edl записано {tally['edl']}"]
        if trim_set:
            parts.append(f"хвост обрезан у {tally['trimmed']} из {len(trim_set)}")
        if planned:
            parts.append(f"главы у {tally['chapters']}")
        failed = [f"{what} {tally[key]}" for key, what in
                  (("edl_failed", ".edl"), ("trim_failed", "обрезка"),
                   ("chapters_failed", "главы")) if tally[key]]
        text = ", ".join(parts) + (f"; не вышло: {', '.join(failed)}" if failed else "")
        if cancelled and tally["seen"] < len(scope):
            text += f"; не начаты: {len(scope) - tally['seen']}"
        text = ("Отменено: " if cancelled else "Готово: ") + text
        log(text + ".")
        if tally["edl_failed"]:
            log("Не записанные .edl - проверьте доступ к папке и запишите ещё раз.")
        job.summary = text
        t.save_settings()

    return st.jobs.start("Запись .edl", work, tabs=TABS)

