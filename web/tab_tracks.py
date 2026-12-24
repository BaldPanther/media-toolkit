"""Вкладка «Дорожки и субтитры»: дорожки по умолчанию в MKV, удаление лишних
озвучек и русские .ru.srt.

Логика — в `core` (сканирование, план, mkvpropedit), `strip` (перепаковка без
озвучек) и `subs` (subliminal); здесь выбор дорожек, предпросмотр,
подтверждение и запуск в фоне.
"""
from __future__ import annotations

import json
from pathlib import Path

from flask import Blueprint, current_app, jsonify

import busy
import core
import metaconf
import mux
import strip
from web import replies, seeding
from web.replies import Info, UserError

bp = Blueprint("tracks", __name__)
# Вкладка, на которой страница показывает итог здешних операций (Job.tabs).
TABS = ("tracks",)

SUB_OFF = "off"                 # «— выключить субтитры —»


def _option_id(key: tuple) -> str:
    return json.dumps(list(key), ensure_ascii=False)


def fmt_size(n: int) -> str:
    return f"{n / 1024 ** 3:.1f} ГБ" if n >= 1024 ** 3 else f"{n / 1024 ** 2:.0f} МБ"


# Название озвучки длиннее — в переключателе «Удалить озвучки» обрезается (полное —
# во всплывающей подсказке).
CHIP_NAME = 24


def short_label(label: str) -> str:
    """Подпись озвучки для переключателя: длинное название обрезано, язык в конце
    («[rus]») остаётся — по нему различают одноимённые дорожки."""
    name, sep, lang = label.rpartition(" [")
    if not sep:
        name, lang = label, ""
    if len(name) <= CHIP_NAME + 2:          # ради пары знаков не режем
        return label
    return name[:CHIP_NAME - 1].rstrip(" -–—.,:;(/|") + "…" + sep + lang


def _quoted(names) -> str:
    return ", ".join(f"«{n}»" for n in names)


class TracksTab:
    def __init__(self, state):
        self.st = state
        self.audio_options: list[core.Option] = []
        self.sub_options: list[core.Option] = []
        self.total = 0
        self.audio_key: tuple | None = None          # None — «не трогать»
        self.sub_key: tuple | None = None            # None — «не трогать», SUB_DISABLE — выключить
        self.strip_keys: set[tuple] = set()          # озвучки, отмеченные на удаление
        self.subs_only_missing = True
        self.subs_status = ""
        # Отдельные дорожки рядом с видео (mux.py) — по путям файлов скана.
        self.mux: dict[str, mux.MuxPlan] = {}
        self._prepared: tuple = (None, {})

    # ---------------------------------------------------------- события --
    def prepare_scan(self, files) -> None:
        """Отдельные дорожки ищутся на диске (и mkvmerge -J по каждой) — до блокировки
        состояния (`AppState.apply_scan`); `on_scan` берёт готовое."""
        self._prepared = (files, self._find_mux(files))

    def _find_mux(self, files) -> dict[str, mux.MuxPlan]:
        pref = mux.pref_language(metaconf.load_settings().meta_language)
        return {str(p.file.path): p for p in mux.find(files, pref)}

    def on_scan(self, files, rescan: bool) -> None:
        prepared, plans = self._prepared
        self.mux = plans if prepared is files else self._find_mux(files)
        self._prepared = (None, {})
        ok = [f for f in files if not f.error]
        self.total = len(ok)
        self.audio_options, _ = core.aggregate_audio(ok)
        self.sub_options, _ = core.aggregate_subtitles(ok)
        if rescan:
            # После «Применить» выбор остаётся, если такая дорожка ещё есть.
            if self.audio_key not in {o.key for o in self.audio_options}:
                self.audio_key = None
            if self.sub_key not in {o.key for o in self.sub_options} | {core.SUB_DISABLE}:
                self.sub_key = None
            # Удалённые озвучки из файлов пропали — и из отмеченных тоже. Как и та, что
            # осталась только там, где стоит по умолчанию: оттуда её не удалить.
            self.strip_keys &= {o.key for o in self.audio_options}
            self.strip_keys -= self._locked()
        else:
            self.audio_key = self.sub_key = None
            self.strip_keys = set()
        self.subs_status = ""

    # ------------------------------------------------------------- план --
    def plans(self, files=None):
        return core.plan_changes(self.st.files if files is None else files,
                                 self.audio_key, self.sub_key)

    def _will_default(self, files) -> dict:
        """Путь файла → озвучка, которая станет в нём по умолчанию до удаления:
        «Удалить» сначала применяет выбранное в «Что поставить по умолчанию»."""
        if self.audio_key is None:
            return {}
        return {str(p.file.path): p.audio_target for p in self.plans(files)
                if p.audio_target is not None}

    def strip_plans(self, files=None):
        """План удаления. Озвучка, выбранная в «Аудио», считается уже стоящей по
        умолчанию — а прежнюю можно удалять."""
        files = self.st.files if files is None else files
        return strip.plan(files, self.strip_keys, self._will_default(files))

    def _default_counts(self) -> dict[tuple, int]:
        """Озвучка → в скольких файлах она по умолчанию к моменту удаления (выбранная
        в «Аудио» — там, где она есть; в остальных — помеченная сейчас). Из этих
        файлов её не удалить."""
        files = [f for f in self.st.files if not f.error]
        will = self._will_default(files)
        counts: dict[tuple, int] = {}
        for f in files:
            for key in {core.audio_identity(t) for t in strip.kept_default(f, will)}:
                counts[key] = counts.get(key, 0) + 1
        return counts

    def _locked(self) -> set[tuple]:
        """Озвучки, которые не удалить ни из одного файла: везде, где они есть, они
        по умолчанию. Такую не отметить — в «Удалить озвучки» она оранжевая."""
        counts = self._default_counts()
        return {o.key for o in self.audio_options if counts.get(o.key, 0) >= o.count}

    def default_text(self) -> str:
        """Что выбрано по умолчанию — для вопроса «Удалить?»: «озвучка «X», субтитры выключены»."""
        parts = []
        if self.audio_key is not None:
            label = next((o.label for o in self.audio_options if o.key == self.audio_key), "")
            parts.append(f"озвучка «{label}»")
        if self.sub_key == core.SUB_DISABLE:
            parts.append("субтитры выключены")
        elif self.sub_key is not None:
            label = next((o.label for o in self.sub_options if o.key == self.sub_key), "")
            parts.append(f"субтитры «{label}»")
        return ", ".join(parts)

    def strip_names(self) -> list[str]:
        return [o.label for o in self.audio_options if o.key in self.strip_keys]

    def torrent_owners(self, paths) -> tuple[dict[str, str], str]:
        """Какие файлы ещё в раздачах qBittorrent: путь → название раздачи.

        Вторым — почему не удалось спросить qBittorrent (`seeding.owners`).
        """
        return seeding.owners(self.st.path, paths)

    def scope(self, data: dict) -> list:
        """Файлы, к которым применять: все или выделенные в таблице («Применять к»)."""
        if not self.st.files or self.st.stale():
            raise Info("Нет данных", "Сначала просканируйте папку.")
        if data.get("scope") == "sel":
            wanted = {str(p) for p in data.get("selected") or []}
            files = [f for f in self.st.files if str(f.path) in wanted]
            if not files:
                raise Info("Нет выделения",
                           "Выделите файлы в таблице или переключите «Применять к: ко всем файлам».")
            return files
        return list(self.st.files)

    @staticmethod
    def scope_phrase(data: dict) -> str:
        return " - по выделенным файлам" if data.get("scope") == "sel" else ""

    @staticmethod
    def _cur_default(tracks) -> str:
        """Что стоит по умолчанию сейчас. Помеченных бывает несколько (плеер берёт
        первую) — называем все: иначе «Дубляж → Дубляж, будет изменён» не понять.
        Через « + »: запятые есть в самих названиях («русские, форсированные»)."""
        d = [t.label() for t in tracks if t.default]
        return " + ".join(d) if d else "-"

    @staticmethod
    def _strip_cell(sp: strip.StripPlan) -> dict:
        """Колонка «Удалить»: сколько озвучек уйдёт из файла и сколько это места."""
        if sp.file.error or not sp.drop:
            return {"strip": "", "strip_kind": "", "strip_title": "", "strip_bytes": None,
                    "strip_approx": False}
        names = ", ".join(t.label() for t in sp.drop)
        if sp.warning:
            return {"strip": f"⚠ {sp.warning}", "strip_kind": "warn", "strip_title": names,
                    "strip_bytes": None, "strip_approx": False}
        text = f"−{len(sp.drop)}"
        if sp.saved is not None:
            # «≈» — размер посчитан по битрейту: статистики дорожек в файле нет.
            text += f" · {'≈ ' if sp.approx else ''}{fmt_size(sp.saved)}"
        return {"strip": text, "strip_kind": "change", "strip_title": names,
                "strip_bytes": sp.saved, "strip_approx": sp.saved is not None and sp.approx}

    def _mux_cell(self, f) -> dict:
        """Колонка «Вшить»: сколько отдельных дорожек войдёт в файл; что именно — в
        подсказке. Длина озвучки не та — оранжевым, но файл склеивается."""
        mp = self.mux.get(str(f.path))
        if mp is None or not mp.todo:
            return {"mux": "", "mux_kind": "", "mux_title": ""}
        if mp.warning:
            return {"mux": f"{mp.summary()} - {mp.warning}", "mux_kind": "warn",
                    "mux_title": mp.details()}
        return {"mux": mp.summary(), "mux_kind": "change", "mux_title": mp.details()}

    def _rows(self):
        rows, n_change, n_warn = [], 0, 0
        base = Path(self.st.path) if self.st.path else None
        for plan, sp in zip(self.plans(), self.strip_plans()):
            f = plan.file
            name = f.path.name
            if base is not None and base.is_dir():
                try:
                    name = str(f.path.relative_to(base))
                except ValueError:
                    pass
            if f.error:
                rows.append({"file": name, "path": str(f.path), "acur": "", "anew": "",
                             "scur": "", "snew": "", "status": f"ошибка: {f.error}",
                             "kind": "error", **self._strip_cell(sp), **self._mux_cell(f)})
                n_warn += 1
                continue
            if self.audio_key is None:
                anew = "(не трогаем)"
            elif plan.audio_target is not None:
                anew = plan.audio_target.label()
            else:
                anew = "⚠ нет дорожки"
            if self.sub_key is None:
                snew = "(не трогаем)"
            elif plan.sub_disabled:
                snew = "выключены"
            elif plan.sub_target is not None:
                snew = plan.sub_target.label()
            else:
                snew = "⚠ нет дорожки"
            if plan.warnings:
                kind, status = "warn", "; ".join(plan.warnings)
                n_warn += 1
            elif plan.has_changes:
                kind, status = "change", "будет изменён"
                n_change += 1
            elif self.audio_key is None and self.sub_key is None:
                kind, status = "nochange", "не трогаем"
            else:
                # Выбранное уже стоит — как «уже верно» на «Медиатеке».
                kind, status = "ok", "уже верно"
            rows.append({"file": name, "path": str(f.path),
                         "acur": self._cur_default(f.audio), "anew": anew,
                         "scur": self._cur_default(f.subtitles), "snew": snew,
                         "status": status, "kind": kind, **self._strip_cell(sp),
                         **self._mux_cell(f)})
        return rows, n_change, n_warn

    def _opt_text(self, o: core.Option) -> str:
        return f"{o.label} - {o.count}/{self.total}"

    def _strip_options(self) -> list[dict]:
        """Озвучки для «Удалить озвучки» и сколько места они занимают во всех файлах.
        Размер — из статистики дорожек; нет её — примерный, по битрейту («≈»); не
        вышло и так у части файлов — «не меньше», у всех — размер неизвестен."""
        out = []
        defaults = self._default_counts()
        for o in self.audio_options:
            n_default = defaults.get(o.key, 0)
            tracks = [t for f in self.st.files if not f.error
                      for t in f.audio if core.audio_identity(t) == o.key]
            sizes = [t.size for t in tracks]
            known = sum(s for s in sizes if s is not None)
            size = ""
            if known and all(s is not None for s in sizes):
                size = ("≈ " if any(t.size_estimated for t in tracks) else "") + fmt_size(known)
            elif known:
                size = "≥ " + fmt_size(known)
            # В переключателе — название (длинное — обрезанное, `short`), «5/10» (только
            # если озвучка не во всех файлах) и размер; полная подпись — во всплывающей
            # подсказке. Озвучка по умолчанию — оранжевая: `default` — она по умолчанию
            # везде, где есть, отметить её нельзя; только в части файлов — отметить можно,
            # эти файлы будут пропущены (`default_note` говорит, в скольких).
            locked = n_default >= o.count
            note = "по умолчанию" if locked else (
                f"по умолчанию в {n_default} из {o.count}" if n_default else "")
            out.append({"id": _option_id(o.key), "label": self._opt_text(o), "name": o.label,
                        "short": short_label(o.label),
                        "files": f"{o.count}/{self.total}" if o.count < self.total else "",
                        "size": size, "size_unknown": bool(tracks) and not known,
                        "default": locked, "default_note": note,
                        "chosen": o.key == self.audio_key})
        return out

    def to_dict(self) -> dict:
        # Файлы прежней папки сервер не тронет (`scope`) — не показываем и их озвучек.
        fresh = bool(self.st.files) and not self.st.stale()
        rows, n_change, n_warn = self._rows() if fresh else ([], 0, 0)
        if self.sub_key == core.SUB_DISABLE:
            sub_choice = SUB_OFF
        else:
            sub_choice = _option_id(self.sub_key) if self.sub_key else ""
        return {
            "audio_options": [{"id": _option_id(o.key), "label": self._opt_text(o)}
                              for o in (self.audio_options if fresh else [])],
            "sub_options": [{"id": _option_id(o.key), "label": self._opt_text(o)}
                            for o in (self.sub_options if fresh else [])],
            "audio_choice": _option_id(self.audio_key) if self.audio_key else "",
            "sub_choice": sub_choice,
            "rows": rows,
            "n_change": n_change,
            "n_warn": n_warn,
            "subs_only_missing": self.subs_only_missing,
            "subs_status": self.subs_status,
            "strip_options": self._strip_options() if fresh else [],
            "strip_choice": [_option_id(o.key) for o in self.audio_options
                             if fresh and o.key in self.strip_keys],
            "mux": mux.counts(self.mux.values() if fresh else []),
            # Видео — H.264, который приставки не тянут (`core.avc_hi10`): предупредить.
            "hi10": sum(1 for f in self.st.files if f.hi10) if fresh else 0,
        }

    def choose(self, audio: str, sub: str) -> None:
        by_id = {_option_id(o.key): o.key for o in self.audio_options}
        self.audio_key = by_id.get(audio) if audio else None
        # Озвучку по умолчанию не удаляют — выбор её снимает с удаления. И наоборот:
        # выбор сняли — прежняя по умолчанию снова под защитой.
        self.strip_keys -= self._locked()
        if sub == SUB_OFF:
            self.sub_key = core.SUB_DISABLE
        else:
            by_id = {_option_id(o.key): o.key for o in self.sub_options}
            self.sub_key = by_id.get(sub) if sub else None

    def choose_strip(self, ids) -> None:
        by_id = {_option_id(o.key): o.key for o in self.audio_options}
        self.strip_keys = {by_id[i] for i in ids if i in by_id} - self._locked()


def tab() -> TracksTab:
    return current_app.config["STATE"].tabs["tracks"]


def setup(state) -> None:
    state.add_tab("tracks", TracksTab(state))


# --------------------------------------------------------------- API --
@bp.post("/api/tracks/choice")
def choice():
    t = tab()
    t.st.jobs.ensure_idle()
    data = replies.body()
    t.choose(str(data.get("audio") or ""), str(data.get("sub") or ""))
    if "subs_only_missing" in data:
        t.subs_only_missing = bool(data["subs_only_missing"])
    t.st.touch()
    return jsonify({"ok": True})


@bp.post("/api/tracks/apply")
def apply():
    t = tab()
    st = t.st
    st.jobs.ensure_idle()
    data = replies.body()
    files = t.scope(data)
    if t.audio_key is None and t.sub_key is None:
        raise Info("Ничего не выбрано", "Выберите аудио и/или субтитры.")
    try:
        _, propedit = core.find_tools()
    except FileNotFoundError as e:
        raise UserError("MKVToolNix не найден", str(e))
    plans = t.plans(files)
    todo = [p for p in plans if not p.file.error and core.build_command(propedit, p)]
    if not todo:
        raise Info("Нечего применять", "В этих файлах уже стоят нужные дорожки.")
    warns = sum(1 for p in plans if p.warnings)
    text = f"Будет изменено файлов: {len(todo)}{t.scope_phrase(data)}."
    if warns:
        text += f"\nС предупреждениями (будут пропущены или частично): {warns}."
    text += "\n\nИзменения обратимы - само видео не трогается."
    text += seeding.header_note(st.path, [p.file.path for p in todo])
    replies.confirm("apply", "Применить дорожки?", text, yes="Применить",
                    about=[core.build_command(propedit, p) for p in todo])

    folder, recursive = st.path, st.recursive
    st.log.add(f"ПРИМЕНЕНИЕ: {len(todo)} файл(ов)")

    def work(job):
        ok = 0
        job.progress(0, len(todo))
        for i, p in enumerate(todo, 1):
            if job.cancelled():
                st.log.add("Применение отменено.")
                break
            with busy.hold(p.file.path.parent, cancel=job.cancelled) as mine:
                if not mine:
                    continue            # отменили, пока папку держала автоматика
                res = core.apply_plan(propedit, p)
            ok += 1 if res.ok else 0
            name = res.plan.file.path.name
            st.log.add(f"  ✓ {name}" if res.ok else f"  ✗ {name}: {res.output}")
            job.progress(i, len(todo), f"{i}/{len(todo)}: {name}")
        # И после отмены пересканируем: часть файлов уже изменена.
        msg = f"Готово: успешно {ok}/{len(todo)}."
        st.log.add(msg + " Обновляю состояние…")
        job.summary = msg
        job.progress(0, 0, "обновляю состояние…")
        return core.scan_folder(folder, recursive, skip=metaconf.load_settings().extras_folder)

    def done(job, files):
        st.apply_scan(files, rescan=True, path=folder)

    job = st.jobs.start("Применение дорожек", work, on_done=done, tabs=TABS)
    return jsonify({"job": job.to_dict()})


@bp.post("/api/tracks/strip_choice")
def strip_choice():
    t = tab()
    t.st.jobs.ensure_idle()
    ids = replies.body().get("ids") or []
    t.choose_strip([str(i) for i in ids] if isinstance(ids, list) else [])
    t.st.touch()
    return jsonify({"ok": True})


def _skipped_text(skipped, whole: bool) -> str:
    """Почему файлы пропускаются и что сделать. whole — пропускаются все, удалять
    нечего (сообщение вместо вопроса «Удалить?»)."""
    default = [p for p in skipped if p.warning == strip.WARN_DEFAULT]
    every = [p for p in skipped if p.warning == strip.WARN_ALL]
    parts = []
    if default:
        names = _quoted(sorted({core.audio_label(t) for p in default for t in p.drop if t.default}))
        how = ("Выберите в «Аудио» другую озвучку, которая есть в этих файлах, - "
               "«Удалить отмеченные озвучки» поставит её по умолчанию тем же проходом.")
        if whole and not every:
            parts.append(f"В этих файлах по умолчанию стоит {names}. {how}")
        else:
            parts.append(f"Будут пропущены файлы, где по умолчанию стоит {names}: {len(default)} - "
                         f"озвучку по умолчанию удалить нельзя. {how}")
    if every and whole and not default:
        parts.append("В этих файлах удалились бы все озвучки - хотя бы одна должна остаться.")
    elif every:
        parts.append(f"Будут пропущены файлы, где удалились бы все озвучки: {len(every)} - "
                     "хотя бы одна должна остаться.")
    return "\n\n".join(parts)


def _base(folder: str) -> Path:
    """Папка операции: выбранная или, у одиночного файла, та, где он лежит."""
    return Path(folder) if Path(folder).is_dir() else Path(folder).parent


@bp.post("/api/tracks/strip")
def strip_apply():
    """«Удалить озвучки»: сначала выбранное в «Что поставить по умолчанию» (как
    «Применить»), потом перепаковка без отмеченных озвучек (strip.py) — одним
    проходом по файлам. Так прежнюю озвучку по умолчанию можно удалить сразу.

    Файл, который ещё в раздаче qBittorrent, не трогаем вовсе: после перепаковки
    он перестанет совпадать с раздачей, и при перепроверке qBittorrent начнёт
    докачивать «недостающее» прямо поверх него. Раздачу убирает человек сам.
    """
    t = tab()
    st = t.st
    st.jobs.ensure_idle()
    data = replies.body()
    files = t.scope(data)
    if not t.strip_keys:
        raise Info("Ничего не отмечено", "Отметьте озвучки, которые удалить.")
    tools, missing = strip.find_tools()
    if tools is None:
        raise UserError("MKVToolNix не найден", "Нужны " + ", ".join(missing) + ".")
    plans = t.strip_plans(files)
    todo = [p for p in plans if p.todo]
    skipped = [p for p in plans if p.warning and not p.file.error]
    if not todo:
        if skipped and all(p.warning == strip.WARN_DEFAULT for p in skipped):
            raise Info("Озвучку по умолчанию удалить нельзя", _skipped_text(skipped, whole=True))
        if skipped:
            raise Info("Нечего удалять", _skipped_text(skipped, whole=True))
        raise Info("Нечего удалять", "В этих файлах нет отмеченных озвучек.")

    # Выбранное по умолчанию — тем же проходом, во всех файлах «Применять к».
    defaults = {str(p.file.path): p for p in t.plans(files)
                if not p.file.error and p.has_changes}
    propedit = None
    if defaults:
        propedit = core.find_tool("mkvpropedit")
        if propedit is None:
            raise UserError("MKVToolNix не найден", "Нужен mkvpropedit.")

    by_path = {str(p.file.path): p for p in todo}
    touched = [f for f in files if str(f.path) in by_path or str(f.path) in defaults]
    owners, qbit_error = t.torrent_owners([f.path for f in touched])
    torrents = _quoted(sorted(set(owners.values())))
    if all(str(p.file.path) in owners for p in todo):
        raise UserError("Файлы ещё в qBittorrent",
                        f"Сначала уберите из qBittorrent раздачу {torrents}.\n\n"
                        "После удаления озвучки файл перестанет совпадать с раздачей, и при "
                        "перепроверке qBittorrent начнёт докачивать его заново поверх.")
    in_torrent = [f for f in touched if str(f.path) in owners]
    touched = [f for f in touched if str(f.path) not in owners]
    todo = [p for p in todo if str(p.file.path) not in owners]
    n_default = sum(1 for f in touched if str(f.path) in defaults)
    if qbit_error:
        replies.confirm("qbit", "qBittorrent не ответил",
                        f"{qbit_error}\n\nНе проверить, нет ли этих файлов в раздаче. Если есть, "
                        "qBittorrent при перепроверке будет докачивать их заново поверх.",
                        yes="Удалять всё равно", danger=True, about=[f.path for f in touched])

    sizes = [p.saved for p in todo]
    known = sum(s for s in sizes if s is not None)
    text = (f"Удалить озвучки {_quoted(t.strip_names())}\n"
            f"из файлов: {len(todo)}{t.scope_phrase(data)}.")
    if known:
        text += f"\nОсвободится {'не меньше ' if None in sizes else 'около '}{fmt_size(known)}."
    if n_default:
        text += f"\nПо умолчанию - {t.default_text()} (файлов: {n_default})."
    if skipped:
        text += "\n\n" + _skipped_text(skipped, whole=False)
    if in_torrent:
        text += (f"\n\nЕщё в раздаче qBittorrent (будут пропущены): {len(in_torrent)} - "
                 f"сначала уберите раздачу {torrents}.")
    text += ("\n\nВидео и остальные дорожки не перекодируются, но каждый файл "
             "переписывается целиком. Удалённые озвучки не вернуть - только скачав заново.")
    replies.confirm("strip", "Удалить озвучки?", text, yes="Удалить", danger=True,
                    about=[f"{p.file.path}|{[x.uid or x.id for x in p.drop]}" for p in todo]
                    + [f"{path}|{core.build_command(propedit, p)}" for path, p in defaults.items()])

    folder, recursive = st.path, st.recursive
    st.log.add(f"УДАЛЕНИЕ ОЗВУЧЕК {_quoted(t.strip_names())}: {len(todo)} файл(ов)"
               + (f", по умолчанию - {t.default_text()}: {n_default}" if n_default else ""))
    for f in in_torrent:
        st.log.add(f"  - {f.path.name}: ещё в раздаче «{owners[str(f.path)]}» - пропущен")

    def work(job):
        with busy.hold(_base(folder), cancel=job.cancelled) as mine:
            # Не наша — отменили, пока папку держала автоматика: менять ничего не будем.
            return run(job, touched if mine else [])

    def run(job, touched):
        # Перепаковка — секунды и минуты на файл, смена по умолчанию — доли секунды.
        weights = []
        for f in touched:
            try:
                weights.append(max(1, f.path.stat().st_size) if str(f.path) in by_path else 1)
            except OSError:
                weights.append(1)
        total = sum(weights)
        ok, saved, set_ok = 0, 0, 0
        for n, f in enumerate(touched):
            if job.cancelled():
                break
            name = f.path.name
            before = sum(weights[:n])
            label = f"{n + 1}/{len(touched)}: {name}"
            job.progress(before, total, label)
            sp = by_path.get(str(f.path))
            dp = defaults.get(str(f.path))
            if dp is not None:
                res = core.apply_plan(propedit, dp)
                if res.ok:
                    set_ok += 1
                    if sp is None:
                        st.log.add(f"  ✓ {name}: дорожки по умолчанию")
                else:
                    st.log.add(f"  ✗ {name}: дорожки по умолчанию: {res.output}")
                    # Удаляется прежняя по умолчанию, а новая не встала — не удаляем.
                    if sp is not None and any(t.default for t in sp.drop):
                        st.log.add(f"  - {name}: озвучка по умолчанию не сменилась - "
                                   "удаление пропущено")
                        continue
            if sp is None:
                continue

            def waiting(on, name=name, label=label, before=before):
                if on:
                    job.progress(before, total, f"{label} · нет доступа к файлу - жду сеть")
                    st.log.add(f"  ⚠ {name}: пропал доступ к файлу - похоже, отвалилась сеть. "
                               "Оригинал цел. Жду связь и повторю. Не ждать - «Отмена».")
                else:
                    st.log.add(f"  … {name}: связь вернулась, перепаковываю заново")

            res = strip.strip_file_retrying(
                f.path, sp.drop, tools,
                progress=lambda frac, n=n, before=before, label=label: job.progress(
                    before + frac * weights[n], total, f"{label} · {frac * 100:.0f}%"),
                cancel=job.cancelled, waiting=waiting)
            done_default = " (и дорожки по умолчанию)" if dp is not None and res.ok else ""
            if res.ok:
                ok += 1
                saved += res.saved
                st.log.add(f"  ✓ {name}: {res.message}{done_default}")
            elif res.cancelled:
                st.log.add(f"  - {name}: {res.message}")
            else:
                st.log.add(f"  ✗ {name}: {res.message} - оригинал не тронут")
        msg = f"Озвучки удалены в {ok}/{len(todo)} файлах, освобождено {fmt_size(saved)}."
        if n_default:
            msg += f" Дорожки по умолчанию: {set_ok}/{n_default}."
        if job.cancelled():
            msg = "Отменено. " + msg
        st.log.add(msg + " Обновляю состояние…")
        job.summary = msg
        job.progress(0, 0, "обновляю состояние…")
        return core.scan_folder(folder, recursive, skip=metaconf.load_settings().extras_folder)

    def done(job, files):
        st.apply_scan(files, rescan=True, path=folder)

    job = st.jobs.start("Удаление озвучек", work, on_done=done, tabs=TABS)
    return jsonify({"job": job.to_dict()})


@bp.post("/api/tracks/mux")
def mux_apply():
    """«Вшить в MKV»: отдельные озвучки, субтитры и шрифты — внутрь MKV (mux.py), потом
    отдельные файлы — в корзину. Файл, который или чья дорожка ещё в раздаче
    qBittorrent, не трогаем — как в «Удалить озвучки»."""
    t = tab()
    st = t.st
    st.jobs.ensure_idle()
    data = replies.body()
    files = t.scope(data)
    plans = [t.mux[str(f.path)] for f in files
             if str(f.path) in t.mux and t.mux[str(f.path)].todo]
    if not plans:
        raise Info("Нечего вшивать", "У этих файлов нет отдельных озвучек и субтитров.")
    tools, missing = strip.find_tools()
    if tools is None:
        raise UserError("MKVToolNix не найден", "Нужны " + ", ".join(missing) + ".")

    def paths_of(plan):
        return [plan.file.path, *plan.sources]

    owners, qbit_error = t.torrent_owners(
        [p for plan in plans for p in (*paths_of(plan), *plan.fonts)])
    torrents = _quoted(sorted(set(owners.values())))
    in_torrent = [plan for plan in plans if any(str(p) in owners for p in paths_of(plan))]
    todo = [plan for plan in plans if all(plan is not s for s in in_torrent)]
    if not todo:
        raise UserError("Файлы ещё в qBittorrent",
                        f"Сначала уберите из qBittorrent раздачу {torrents}.\n\n"
                        "После склейки файлы перестанут совпадать с раздачей, и при "
                        "перепроверке qBittorrent начнёт докачивать их заново.")
    if qbit_error:
        replies.confirm("qbit", "qBittorrent не ответил",
                        f"{qbit_error}\n\nНе проверить, нет ли этих файлов в раздаче. Если есть, "
                        "qBittorrent при перепроверке будет докачивать их заново.",
                        yes="Вшивать всё равно", danger=True,
                        about=[p.file.path for p in todo])

    c = mux.counts(todo)
    parts = [f"{name}: {c[key]}" for key, name in
             (("audio", "озвучки"), ("subs", "субтитры"), ("fonts", "шрифты")) if c[key]]
    text = f"Вшить в файлы: {len(todo)}{t.scope_phrase(data)}.\nДобавятся {', '.join(parts)}."
    defaults = mux.default_names(todo)
    if defaults:
        text += f"\nПо умолчанию станут: {defaults}."
    warned = [p for p in todo if p.warning]
    if warned:
        text += (f"\n\nДлина озвучки не совпадает с видео в файлах: {len(warned)} "
                 f"({warned[0].file.path.name}: {warned[0].warning}) - после склейки "
                 "проверьте, не отстаёт ли звук.")
    if in_torrent:
        text += (f"\n\nЕщё в раздаче qBittorrent (будут пропущены): {len(in_torrent)} - "
                 f"сначала уберите раздачу {torrents}.")
    text += ("\n\nВидео не перекодируется, но каждый файл переписывается целиком. "
             "Отдельные файлы после склейки уйдут в корзину.")
    replies.confirm("mux", "Вшить дорожки?", text, yes="Вшить",
                    about=[p for plan in todo for p in paths_of(plan)])

    folder, recursive = st.path, st.recursive
    base = _base(folder)
    st.log.add(f"ВШИТЬ ОТДЕЛЬНЫЕ ДОРОЖКИ: {len(todo)} файл(ов), {', '.join(parts)}")
    for plan in in_torrent:
        st.log.add(f"  - {plan.file.path.name}: ещё в раздаче qBittorrent - пропущен")

    def work(job):
        with busy.hold(base, cancel=job.cancelled) as mine:
            return run(job, todo if mine else [])      # не наша — отменили, пока ждали

    def run(job, todo):
        weights = []
        for plan in todo:
            try:
                weights.append(max(1, plan.file.path.stat().st_size))
            except OSError:
                weights.append(1)
        total = sum(weights)
        done_plans = []
        for n, plan in enumerate(todo):
            if job.cancelled():
                break
            name = plan.file.path.name
            before = sum(weights[:n])
            label = f"{n + 1}/{len(todo)}: {name}"
            job.progress(before, total, label)

            def waiting(on, name=name, label=label, before=before):
                if on:
                    job.progress(before, total, f"{label} · нет доступа к файлу - жду сеть")
                    st.log.add(f"  ⚠ {name}: пропал доступ к файлу - похоже, отвалилась сеть. "
                               "Оригинал цел. Жду связь и повторю. Не ждать - «Отмена».")
                else:
                    st.log.add(f"  … {name}: связь вернулась, склеиваю заново")

            res = mux.mux_file_retrying(
                plan, tools,
                progress=lambda frac, n=n, before=before, label=label: job.progress(
                    before + frac * weights[n], total, f"{label} · {frac * 100:.0f}%"),
                cancel=job.cancelled, waiting=waiting)
            if res.ok:
                done_plans.append(plan)
                st.log.add(f"  ✓ {name}: {res.message}")
            elif res.cancelled:
                st.log.add(f"  - {name}: {res.message}")
            else:
                st.log.add(f"  ✗ {name}: {res.message} - оригинал не тронут")
        # Отдельные файлы — прочь только у склеенных; шрифты — если они больше не
        # нужны ни одному ещё не склеенному файлу: ни в этой папке, ни в других папках
        # сериала (субтитры спецвыпусков в Specials, что ещё не вшиты, `mux.fonts_still_needed`).
        done_ids = {id(p) for p in done_plans}
        left = [p for p in t.mux.values() if id(p) not in done_ids]
        # Шрифты, что ещё раздаются, — тоже остаются.
        keep = {f for p in left for f in p.fonts} | {Path(p) for p in owners}
        fonts = {f for p in done_plans for f in p.fonts} - keep
        gone = [s for p in done_plans for s in p.sources]
        fonts -= mux.fonts_still_needed(fonts, gone)
        sources = gone + sorted(fonts)
        try:
            where = mux.dispose(sources, base)
            if where:
                st.log.add(f"  Отдельные файлы ({len(sources)}) - {where}")
        except OSError as e:
            st.log.add(f"  ✗ отдельные файлы не убраны: {e}")
        msg = f"Вшито в {len(done_plans)}/{len(todo)} файлах."
        if job.cancelled():
            msg = "Отменено. " + msg
        st.log.add(msg + " Обновляю состояние…")
        job.summary = msg
        job.progress(0, 0, "обновляю состояние…")
        return core.scan_folder(folder, recursive, skip=metaconf.load_settings().extras_folder)

    def done(job, files):
        st.apply_scan(files, rescan=True, path=folder)

    job = st.jobs.start("Склейка дорожек", work, on_done=done, tabs=TABS)
    return jsonify({"job": job.to_dict()})


@bp.post("/api/tracks/subs")
def download_subs():
    import subs as subsmod  # ленивый импорт: subliminal тяжёлый, без него остальное работает

    t = tab()
    st = t.st
    st.jobs.ensure_idle()
    err = subsmod.subliminal_available()
    if err:
        raise UserError("subliminal не установлен",
                        f"Для скачивания субтитров нужен пакет subliminal:\n\n    pip install subliminal\n\n({err})")
    data = replies.body()
    files = t.scope(data)
    if "only_missing" in data:
        t.subs_only_missing = bool(data["only_missing"])
    settings = subsmod.load_settings()
    if not subsmod.providers_for(settings):
        raise UserError("Не задан источник",
                        "Укажите данные OpenSubtitles (кнопка «OpenSubtitles…») "
                        "или включите запасные провайдеры.")
    if not settings.has_opensubtitles():
        replies.confirm("no_os", "Без OpenSubtitles",
                        "Данные OpenSubtitles не заданы. Бесплатные источники для русского "
                        "почти всегда пусты.\nПродолжить только на запасных провайдерах?",
                        yes="Продолжить")
    ok_files = [f for f in files if not f.error]
    if t.subs_only_missing:
        targets = [f.path for f in subsmod.missing_russian(ok_files)]
    else:
        targets = [f.path for f in ok_files]
    if not targets:
        raise Info("Нечего качать", "У этих серий русские субтитры уже есть.")
    replies.confirm("go", "Скачивание субтитров",
                    f"Найти и скачать русские субтитры для {len(targets)} серий"
                    f"{t.scope_phrase(data)}?\n"
                    "Файлы лягут рядом как .ru.srt - видео не трогается.", yes="Скачать",
                    about=targets)

    t.subs_status = ""
    st.log.add(f"СУБТИТРЫ: ищу русские для {len(targets)} серий…")

    def work(job):
        job.progress(0, len(targets))
        return subsmod.download(
            targets, settings, stop=job.cancelled,
            progress=lambda i, total, p: job.progress(i, total, f"{i + 1}/{total}: {Path(p).name}"))

    def done(job, results):
        dl = sum(1 for r in results if r.status == "downloaded")
        nf = sum(1 for r in results if r.status == "notfound")
        errs = sum(1 for r in results if r.status == "error")
        for r in results:
            if r.status == "downloaded":
                st.log.add(f"  ✓ {r.path.name}  ({r.provider})")
            elif r.status == "notfound":
                st.log.add(f"  - {r.path.name}: нет русских")
            else:
                st.log.add(f"  ✗ {r.path.name}: {r.detail}")
        msg = f"Субтитры: скачано {dl}, не найдено {nf}, ошибок {errs}."
        if job.cancelled():
            msg = "Отменено. " + msg
        st.log.add(msg)
        t.subs_status = msg
        job.summary = msg

    job = st.jobs.start("Скачивание субтитров", work, on_done=done, tabs=TABS)
    return jsonify({"job": job.to_dict()})
