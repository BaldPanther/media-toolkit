"""Вкладка «Медиатека»: опознание тайтла, картинки, план раскладки, применение.

Логика — в `library`, `metadata`, `artwork`, `nfo`; здесь состояние выбора,
предпросмотр плана с записями .nfo и картинок, подтверждения и запуск в фоне.
"""
from __future__ import annotations

import os
from pathlib import Path

from flask import Blueprint, abort, current_app, jsonify, send_file

import arrange
import artwork
import busy
import core
import edl
import kodisync
import library
import metaconf
import metadata
import net
import packs
import qbit
import tmdb
from web import replies
from web.replies import Info, UserError

bp = Blueprint("library", __name__)
# Вкладка, на которой страница показывает итог здешних операций (Job.tabs).
TABS = ("library",)

KIND_CHOICES = {"auto": None, "movie": library.MOVIE, "tv": library.TV}

ART_ROWS = (
    (metadata.ART_POSTER, "Постер"),
    (metadata.ART_FANART, "Фанарт"),
    (metadata.ART_LOGO, "Логотип"),
)
ART_TITLES = {metadata.ART_POSTER: "Постер", metadata.ART_FANART: "Фанарт",
              metadata.ART_LOGO: "Логотип", metadata.ART_SEASON: "Постер сезона"}

# Выбор языка сразу для всех видов арта. «как в настройках» — приоритет из
# meta_settings.json, остальное поднимает выбранный язык на первое место.
ART_LANG_CHOICES = {
    "settings": ("как в настройках", None),
    "ru": ("русский", "ru"),
    "en": ("английский", "en"),
    "orig": ("язык оригинала", metaconf.ART_ORIGINAL),
    "none": ("без текста", ""),
}

# Язык имени для одного тайтла. «как в настройках» — исключения нет,
# остальное кладётся в `name_overrides` и переживает перезапуск. «Русское» —
# это язык описаний (`meta_language`); подписано так, потому что он русский.
NAME_CHOICES = {
    "settings": ("как в настройках", None),
    "en": ("английское", metaconf.NAME_EN),
    "local": ("русское", metaconf.NAME_LOCAL),
    "original": ("оригинальное", metaconf.NAME_ORIGINAL),
    "auto": ("авто по языку оригинала", metaconf.NAME_AUTO),
}

_ROW_KIND = {
    library.S_OK: "nochange",
    library.S_JUNK: "warn",
    library.S_NOEP: "warn",
    library.S_CONFLICT: "error",
    library.S_CROSSDEV: "error",
    library.S_COLLECTION: "error",
}


def _rel(path: Path | None, base: Path) -> str:
    if path is None:
        return "-"
    try:
        return str(path.relative_to(base))
    except ValueError:
        return str(path)


def _local_url(kind: str, season: int | None, path: Path | None) -> str | None:
    """Адрес картинки из папки тайтла для страницы. Время правки и сезон — в
    адресе, чтобы браузер не показал прежнюю картинку из своего кэша."""
    if path is None:
        return None
    try:
        stamp = int(path.stat().st_mtime)
    except OSError:
        stamp = 0
    return f"/api/library/local-art/{kind}?s={'' if season is None else season}&v={stamp}"


def _candidate(c: metadata.ArtCandidate | None) -> dict | None:
    if c is None:
        return None
    return {"thumb": c.thumb_url, "url": c.url, "label": c.label(), "lang": c.lang,
            "png": c.is_png}


class LibraryTab:
    def __init__(self, state):
        self.st = state
        self.settings = metaconf.load_settings()
        self.kind_choice = "auto"
        self.query = ""
        self.year = ""
        self._auto_query = ""          # что подставили сами — это можно перезаписать
        self._last_path = state.path
        self.hits: list[metadata.SearchHit] = []
        self.hit: metadata.SearchHit | None = None
        self.info: metadata.MediaInfo | None = None
        self.plan: library.Plan | None = None
        # Раздачи qBittorrent в папке тайтла: их файлы переименовывает он сам.
        self.torrents: qbit.TorrentFiles | None = None
        self.torrent_error = ""        # qBittorrent настроен, но не ответил
        self.chosen: dict[tuple[str, int | None], metadata.ArtCandidate] = {}
        # Картинки, выбранные вручную («Выбрать…»): такая заменит уже лежащую в
        # папке при любой политике — иначе выбор молча пропал бы.
        self.picked: set[tuple[str, int | None]] = set()
        self.overrides: dict[Path, tuple[int, int]] = {}
        # Спецвыпуски раздачи («SP - 01»), сопоставленные с TMDb при загрузке тайтла
        # (`packs.release_specials`), и заметки к тем, что не сопоставились. Ручной номер
        # (`overrides`) главнее.
        self.auto_specials: dict[Path, tuple[int, list[int]]] = {}
        self.special_notes: dict[Path, str] = {}
        self.art_lang = "settings"
        self.season: int | None = None
        self.plan_status = ""          # базовый текст; записи дописывает _write_preview
        self.status = ""
        self.pending: list[library.Pending] = []
        self.system_junk: list[Path] = []
        self.fill_from_path()

    # ----------------------------------------------------------- события --
    def on_path_changed(self, path: str) -> None:
        """Путь наверху сменился — подставить название и год из его имени."""
        if path == self._last_path:
            return
        self._last_path = path
        # Папка другая — всё, что нашлось для прежней, к ней отношения не имеет.
        self.reset_title()
        self.fill_from_path()

    def on_scan_requested(self, path: str) -> None:
        self.fill_from_path()

    def on_settings_changed(self) -> None:
        self.settings = metaconf.load_settings()
        # Тайтл уже загружен — показать новые язык имени и приоритет картинок сразу.
        if self.info is not None:
            self.auto_choose_art()
            self.refresh_name_language()

    # ----------------------------------------------------------- помощники --
    def folder(self) -> Path | None:
        return self.st.target()

    def need_folder(self) -> Path:
        folder = self.folder()
        if folder is None:
            raise UserError("Нет папки", "Сначала укажите папку в поле наверху.")
        return folder

    def need_key(self) -> None:
        if not self.settings.has_tmdb():
            raise UserError("Нет ключа TMDb",
                            "Метаданные берутся с themoviedb.org - нужен бесплатный ключ.\n"
                            "Впишите его в «Настройках» → «Ключи API».")

    def kind(self) -> str:
        chosen = KIND_CHOICES.get(self.kind_choice)
        if chosen:
            return chosen
        folder = self.folder()
        return library.guess_kind(folder, self.settings) if folder else library.TV

    def reset_title(self) -> None:
        """Забыть прежний тайтл: картинки, таблицу, выбор и язык имени."""
        self.hits = []
        self.hit = None
        self.info = None
        self.plan = None
        self.torrents = None
        self.torrent_error = ""
        self.chosen.clear()
        self.picked.clear()
        self.overrides.clear()
        self.auto_specials = {}
        self.special_notes = {}
        self.season = None
        self.plan_status = ""
        self.status = ""

    def fill_from_path(self) -> None:
        """Подставить название из текущего пути, если поле не занято вручную."""
        target = self.folder()
        if target is None:
            return
        # Если в поле лежит наш же прежний автоподбор — заменяем. Если название
        # правили руками, оставляем как есть.
        if self.query.strip() not in ("", self._auto_query):
            return
        self.apply_guess(target)

    def apply_guess(self, path: Path) -> None:
        title, year = library.guess_title_year(self._guess_name(path))
        self.query = title
        self.year = str(year) if year else ""
        self._auto_query = title

    def _guess_name(self, path: Path) -> str:
        # У одиночного файла фильма расширение в название попасть не должно.
        if path.is_file():
            return path.stem
        if library.season_of_dir(path.name) is None:
            return path.name
        # Папка сезона: название — у папки сериала. По словам «Season 04» TMDb находит
        # чужой тайтл, и «Применить» увезло бы сезон в его папку. Сезон прямо в корне
        # медиатеки — названия нет вовсе, его впишет человек.
        roots = {library.norm(Path(r)) for r in self.settings.tv_roots + self.settings.movies_roots}
        return "" if library.norm(path.parent) in roots else path.parent.name

    def query_with_group(self, query: str) -> str:
        """Название вместе с меткой группы в начале имени папки — для повторного поиска,
        когда без неё TMDb ничего не нашёл («[REC]» — это название). "" — повторять
        нечего: название вписано вручную или метки в имени не было."""
        folder = self.folder()
        if folder is None or query != self._auto_query:
            return ""
        full = library.guess_title_year(self._guess_name(folder), keep_group=True)[0]
        return full if full != query else ""

    # ------------------------------------------------------ язык имени --
    def name_choice(self) -> str:
        if self.info is None:
            return "settings"
        saved = self.settings.name_overrides.get(
            metaconf.title_key(self.info.kind, self.info.tmdb_id))
        return next((k for k, (_, v) in NAME_CHOICES.items() if v == saved), "settings")

    def resolve_name_language(self) -> None:
        if self.info is not None:
            arrange.resolve_name_language(self.info, self.settings)

    def refresh_name_language(self) -> None:
        """Пересчитать язык имени текущего тайтла по настройкам и обновить план.

        Зовётся и после правки настроек: иначе смена общего режима ничего бы не
        делала до следующей загрузки метаданных.
        """
        if self.info is not None:
            self.resolve_name_language()
            self.build_plan(quiet=True)

    # --------------------------------------------------------------- арт --
    def art_languages(self) -> list[str]:
        """Приоритет языков картинок с учётом выбора на вкладке.

        Выбранный язык поднимается наверх, остальные из настроек остаются
        запасными — иначе у тайтла без русского постера не нашлось бы ничего.
        """
        code = ART_LANG_CHOICES.get(self.art_lang, ("", None))[1]
        base = list(self.settings.art_languages)
        if code is not None:
            base = [code] + [lang for lang in base if lang != code]
        return arrange.art_languages(base, self.info.original_language if self.info else "")

    def seasons(self) -> list[int]:
        return metadata.seasons_with_art(self.info.art) if self.info else []

    def auto_choose_art(self) -> None:
        self.chosen.clear()
        self.picked.clear()
        if self.info is None:
            return
        self.chosen.update(arrange.choose_art(self.info, self.art_languages()))
        seasons = self.seasons()
        if self.season not in seasons:
            self.season = seasons[0] if seasons else None

    def art_pool(self, kind: str, season: int | None):
        if self.info is None:
            return []
        return metadata.rank_art(metadata.art_of(self.info.art, kind, season),
                                 self.art_languages())

    def title_folder(self) -> Path | None:
        """Папка тайтла, как она лежит на диске сейчас (у папки сезона — её родитель)."""
        folder = self.folder()
        if folder is None or not folder.is_dir():
            return None
        return folder.parent if library.season_of_dir(folder.name) is not None else folder

    def local_art_file(self, kind: str, season: int | None) -> Path | None:
        """Картинка этого вида, которая уже лежит в папке тайтла, — или None.

        План построен — смотрим, откуда файл переедет на своё место: папку ещё не
        переименовали, и по новому пути его пока нет. Постер сезона до «Найти»
        (сезон ещё не известен) — первый из лежащих.
        """
        try:
            if kind == metadata.ART_SEASON and season is None:
                root = self.title_folder()
                found = sorted(root.glob("season*-poster.jpg")) if root else []
                return found[0] if found else None
            name = artwork.target_name(kind, season)
            if self.plan is not None:
                dest = self.plan.root / name
                target = library.norm(dest)
                for row in self.plan.rows:
                    if (row.dst is not None and row.src is not None
                            and row.action != library.A_SKIP
                            and library.norm(row.dst) == target and row.src.is_file()):
                        return row.src
                return dest if dest.is_file() else None
            root = self.title_folder()
            path = root / name if root else None
            return path if path is not None and path.is_file() else None
        except OSError:
            return None

    def art_cell(self, kind: str, label: str) -> dict:
        """Ячейка блока «Картинки»: что лежит в папке, что предлагается и что из
        этого окажется на диске после «Применить» (`fate`)."""
        season = self.season if kind == metadata.ART_SEASON else None
        key = (kind, season)
        candidate = self.chosen.get(key)
        local = self.local_art_file(kind, season)
        policy = self.settings.existing_policy
        if local is None:
            fate = "download" if candidate is not None else "none"
        elif candidate is not None and (key in self.picked or policy == metaconf.POLICY_OVERWRITE):
            fate = "replace"
        elif candidate is not None and policy == metaconf.POLICY_ASK:
            fate = "ask"
        else:
            fate = "keep"
        available = bool(self.info is not None and metadata.art_of(self.info.art, kind, season))
        # Куда уедет лежащая картинка, если её заменяют выбранной вручную.
        backup = (f"{self.settings.extras_folder}/{local.name}"
                  if fate == "replace" and key in self.picked else None)
        return {"kind": kind, "label": label, "season": season,
                "candidate": _candidate(candidate), "available": available,
                "local": _local_url(kind, season, local), "picked": key in self.picked,
                "fate": fate, "backup": backup}

    # ------------------------------------------------------- qBittorrent --
    def find_torrents(self, folder: Path, quiet: bool = False) -> None:
        """Раздачи qBittorrent в папке тайтла. Зовётся из фоновой операции: это сеть."""
        self.torrents, self.torrent_error = None, ""
        roots = self.settings.tv_roots + self.settings.movies_roots
        try:
            self.torrents = qbit.torrents_in(folder, qbit.load_settings(), roots)
        except qbit.QbitError as e:
            self.torrent_error = str(e)
            self.st.log.add(f"⚠ {e}")
            return
        if self.torrents is not None and not quiet:
            self.st.log.add(f"Раздача qBittorrent: {self.torrents.describe()} - её файлы "
                            "переименует qBittorrent, загрузка продолжится.")

    def owned(self, path) -> bool:
        return self.torrents is not None and self.torrents.owns(path)

    def _mark_torrent_rows(self) -> None:
        """Подписать строки, которые переименует qBittorrent."""
        for row in self.plan.rows:
            if not row.changes or not self.owned(row.src):
                continue
            if row.what == "junk":
                note = "из раздачи - только в Extras"
            elif row.src.exists():
                note = "через qBittorrent"
            else:
                note = "ещё не скачан - переименует qBittorrent"
            row.note = f"{row.note} · {note}" if row.note else note

    # --------------------------------------------------------------- план --
    def build_plan(self, quiet: bool = False) -> None:
        folder = self.folder()
        if folder is None or self.info is None:
            return
        self.plan = library.build_plan(folder, self.info.kind, self.info,
                                       self.settings, {**self.auto_specials, **self.overrides},
                                       extra=self.torrents.extra() if self.torrents else None,
                                       manual=set(self.overrides))
        for row in self.plan.rows:
            if row.src in self.special_notes and row.action == library.A_SKIP:
                row.note = self.special_notes[row.src]
        if self.torrents is not None:
            self._mark_torrent_rows()
        changed = len(self.plan.changed())
        conflicts = len(self.plan.conflicts())
        msg = f"В плане изменений: {changed}"
        if self.plan.unmatched:
            msg += f", без номера серии: {len(self.plan.unmatched)}"
        if conflicts:
            msg += f", конфликтов: {conflicts}"
        if self.plan.zero_shifted:
            msg += (", счёт серий с 00 сдвинут на 1 - сезон "
                    + ", ".join(map(str, self.plan.zero_shifted)))
        for warning in self.plan.warnings:
            msg += f"; ⚠ {warning}"
        if any(r.status == library.S_COLLECTION for r in self.plan.rows):
            msg = ("Похоже на папку-сборник: внутри несколько фильмов в своих папках. "
                   "Укажите папку одного фильма.")
            self.st.log.add("⚠ " + msg)
        elif not quiet:
            self.st.log.add(msg + f". Папка тайтла: {self.plan.root}")
        self.plan_status = msg

    def is_collection(self) -> bool:
        return self.plan is not None and any(
            r.status == library.S_COLLECTION for r in self.plan.rows)

    def _will_exist(self, path: Path) -> bool:
        """Будет ли файл лежать по этому пути после применения плана."""
        target = library.norm(path)
        for row in self.plan.rows:
            if (row.dst is not None and row.action != library.A_SKIP
                    and library.norm(row.dst) == target):
                return True
        return path.exists()

    def _current(self, dest: Path) -> Path | None:
        """Файл, который после «Применить» окажется в `dest`, — где он сейчас: там же
        или там, откуда его перенесёт план."""
        if dest.exists():
            return dest
        return next((r.src for r in self.plan.rows if r.dst is not None and r.src is not None
                     and library.norm(r.dst) == library.norm(dest) and r.src.exists()), None)

    def _write_row(self, dest: Path, base: Path, policy: str, exists: bool | None = None):
        if exists is None:
            exists = self._will_exist(dest)
        if not exists:
            return ("", _rel(dest, base), "запишется", "change")
        if policy == metaconf.POLICY_MISSING:
            return ("есть", _rel(dest, base), "уже есть - пропуск", "nochange")
        if policy == metaconf.POLICY_ASK:
            return ("есть", _rel(dest, base), "спросит при применении", "warn")
        return ("есть", _rel(dest, base), "перезапишется", "change")

    def _episodes_row(self, episodes: list, policy: str):
        """Одна строка на все `.nfo` серий: их бывает и полторы сотни."""
        have = sum(1 for r in episodes if self._will_exist(r.dst.with_suffix(".nfo")))
        missing = len(episodes) - have
        # Сменившая номер серия: .nfo описывает прежнюю - перепишется и при «не трогать».
        stale = sum(1 for r in episodes if arrange.renumbered(r)
                    and self._will_exist(r.dst.with_suffix(".nfo")))
        label = f".nfo серий: {len(episodes)}"
        now = f"есть {have}" if have else ""
        if not have:
            return (now, label, f"запишется {missing}", "change")
        if policy == metaconf.POLICY_MISSING:
            if not missing and not stale:
                return (now, label, "уже есть - пропуск", "nochange")
            parts = ([f"допишется {missing}"] if missing else []) + (
                [f"перезапишется {stale} - сменился номер"] if stale else [])
            return (now, label, ", ".join(parts), "change")
        if policy == metaconf.POLICY_ASK:
            return (now, label, "спросит при применении", "warn")
        return (now, label, f"перезапишется {have}"
                + (f", запишется {missing}" if missing else ""), "change")

    def _write_preview(self):
        """Что случится с .nfo и картинками: строки (сейчас, станет, статус, вид)."""
        if self.plan is None or self.info is None:
            return []
        policy = self.settings.existing_policy
        base = self._base()
        rows = []
        name = "movie.nfo" if self.info.kind == library.MOVIE else "tvshow.nfo"
        row = self._write_row(self.plan.root / name, base, policy)
        if row[3] == "nochange":
            # Лежащий movie.nfo не переписывается, но коллекция в нём следует выбору
            # «в коллекцию / отдельно» (`arrange.set_fix`).
            fix = arrange.set_fix(self._current(self.plan.root / name), self.info)
            if fix:
                row = (row[0], row[1], "уберётся коллекция" if fix == arrange.SET_REMOVE
                       else "допишется коллекция", "change")
        rows.append(row)
        if self.info.kind == library.TV:
            episodes = [r for r in self.plan.rows
                        if r.what == "video" and r.dst is not None
                        and r.action != library.A_SKIP]
            if episodes:
                rows.append(self._episodes_row(episodes, policy))
        for task in artwork.plan_art(self.plan.root, self.chosen, policy,
                                     exists=self._will_exist, force=self.picked,
                                     backup_dir=self.plan.root / self.settings.extras_folder):
            # Выбранная вручную заменит лежащую при любой политике, а прежняя
            # переедет в Extras — отдельной строкой, чтобы это было видно заранее.
            forced = task.action == artwork.DO_REPLACE
            if task.backup is not None:
                current = self.local_art_file(task.kind, task.season) or task.dest
                rows.append((_rel(current, base), _rel(task.backup, base),
                             "прежняя - в Extras", "change"))
            rows.append(self._write_row(task.dest, base,
                                        metaconf.POLICY_OVERWRITE if forced else policy,
                                        exists=task.action != artwork.DO_DOWNLOAD))
        return rows

    def delete_junk(self) -> bool:
        return (self.settings.junk_action == metaconf.JUNK_DELETE
                and library.send_to_trash_available())

    def _base(self) -> Path:
        """От какой папки показывать пути плана: над папкой тайтла. Раскладка уводит
        фильм в папку коллекции или из неё — на уровень выше, иначе папки коллекции в
        «Станет» не видно."""
        base = self.plan.root.parent
        sources = [str(r.src.parent) for r in self.plan.rows if r.src is not None]
        try:
            common = Path(os.path.commonpath([str(base)] + sources)) if sources else base
        except ValueError:                  # разные диски Windows
            return base
        return common if common == base.parent else base

    def _dst_text(self, row: library.Row) -> str:
        """Что показать в «Станет». У мусора при галке «удалять» — «удалить»,
        кроме файлов раздачи: удалённый qBittorrent скачал бы заново."""
        if row.what == "junk" and row.selected and self.delete_junk() and not self.owned(row.src):
            return "удалить"
        return _rel(row.dst, self._base())

    def plan_rows(self) -> tuple[list[dict], str]:
        if self.plan is None:
            return [], ""
        base = self._base()
        rows = []
        for i, row in enumerate(self.plan.rows):
            rows.append({
                "i": i,
                "junk": row.what == "junk",
                "sel": row.selected if row.what == "junk" else None,
                "video": row.what == "video" and row.src is not None,
                "now": _rel(row.src, base),
                "next": self._dst_text(row),
                "status": row.status + (f" · {row.note}" if row.note else ""),
                "kind": _ROW_KIND.get(row.status, "change"),
            })
        # Записи .nfo и картинок плана не касаются, но в предпросмотре им место:
        # иначе смена политики на «перезаписывать всё» ничем себя не выдаёт.
        writes = self._write_preview()
        for now, nxt, status, kind in writes:
            rows.append({"i": None, "junk": False, "sel": None, "video": False,
                         "now": now, "next": nxt, "status": status, "kind": kind,
                         "write": True})
        status = self.plan_status
        if status and not self.is_collection():
            pending = sum(1 for *_, kind in writes if kind != "nochange")
            status += f", записей: {pending}" if pending else ""
        return rows, status

    # ------------------------------------------------------- для страницы --
    def to_dict(self) -> dict:
        info = self.info
        rows, plan_status = self.plan_rows()
        art = [self.art_cell(kind, label)
               for kind, label in ART_ROWS + ((metadata.ART_SEASON, "Сезон"),)]
        return {
            # Постер из папки тайтла — для шапки страницы: виден сразу, до «Найти».
            "local_poster": art[0]["local"],
            "kind_choice": self.kind_choice,
            "query": self.query,
            "year": self.year,
            "hits": [{"i": i, "label": h.label(),
                      "kind": "фильм" if h.kind == library.MOVIE else "сериал",
                      "tmdb_id": h.tmdb_id, "overview": h.overview,
                      "poster": h.poster_url} for i, h in enumerate(self.hits)],
            "hit": ({"label": self.hit.label(), "tmdb_id": self.hit.tmdb_id,
                     "poster": self.hit.poster_url} if self.hit else None),
            "info": ({"folder": library.title_with_year(info.folder_title, info.year),
                      "original_language": info.original_language or "?",
                      "episodes": len(info.episodes)} if info else None),
            "name_choice": self.name_choice(),
            "name_choices": [[k, label] for k, (label, _) in NAME_CHOICES.items()],
            # Коллекция TMDb фильма и выбор «в коллекцию / отдельно» (`metaconf.no_sets`).
            "collection": info.set_name if info and info.kind == library.MOVIE else "",
            "in_set": bool(info and info.in_set),
            "art_lang": self.art_lang,
            "art_lang_choices": [[k, label] for k, (label, _) in ART_LANG_CHOICES.items()],
            "seasons": self.seasons(),
            "season": self.season,
            "art": art,
            "rows": rows,
            "plan_status": plan_status,
            "can_apply": self.plan is not None and not self.is_collection(),
            "changes": len(self.plan.changed()) if self.plan is not None else 0,
            "delete_junk": self.delete_junk(),
            "send2trash": library.send_to_trash_available(),
            "policy": self.settings.existing_policy,
            "policies": [[p, metaconf.POLICY_LABELS[p]] for p in metaconf.POLICIES],
            "pending": [{"path": str(p.path), "name": p.path.name,
                         "kind": "фильм" if p.kind == library.MOVIE else "сериал",
                         "why": p.why, "is_dir": p.path.is_dir()} for p in self.pending],
            "system_junk": len(self.system_junk),
            "status": self.status,
        }


def tab() -> LibraryTab:
    return current_app.config["STATE"].tabs["library"]


def setup(state) -> None:
    state.add_tab("library", LibraryTab(state))


def _idle() -> LibraryTab:
    t = tab()
    t.st.jobs.ensure_idle()
    return t


def _ok():
    tab().st.touch()
    return jsonify({"ok": True})


# ---------------------------------------------------------------- поиск --
@bp.post("/api/library/form")
def form():
    """Поля «Тип», «Название», «Год» — сервер помнит их между открытиями страницы."""
    t = _idle()
    data = replies.body()
    if data.get("kind") in KIND_CHOICES:
        t.kind_choice = data["kind"]
    if "query" in data:
        t.query = str(data["query"])
    if "year" in data:
        t.year = str(data["year"]).strip()
    return _ok()


@bp.post("/api/library/guess")
def guess():
    t = _idle()
    t.apply_guess(t.need_folder())
    return _ok()


def _release_specials(t: LibraryTab, tmdb_id: int, scan, info):
    """Спецвыпуски раздачи («SP - 01») → номера TMDb по названию и длительности
    (`packs.release_specials`). Длительность — из самих файлов, окно дат — по сезонам,
    чьи серии лежат рядом (даты сезонов — из карточки сериала TMDb)."""
    durations = {}
    for v in scan.videos:
        if library.release_special(v) is not None and v.is_file():
            seconds = core.video_info(v)[1]
            if seconds:
                durations[v] = seconds
    try:
        dates = {int(s.get("season_number")): s.get("air_date") or ""
                 for s in tmdb.tv(tmdb_id, t.settings.tmdb_key).get("seasons") or []
                 if s.get("season_number") is not None}
    except net.NetError:
        dates = {}
    window = packs.special_window(dates, scan.seasons())
    return packs.release_specials(scan, info, durations, window)


def _start_fetch(t: LibraryTab, hit: metadata.SearchHit, job=None):
    """Метаданные выбранного тайтла; в своей операции или внутри текущей."""
    folder = t.need_folder()
    # Свежие с диска: что с коллекцией фильма, решают и в «Поиске», и в «Коллекциях».
    t.settings = metaconf.load_settings()
    t.hit = hit
    t.st.log.add(f"Выбран тайтл: {hit.label()} (TMDb {hit.tmdb_id})")

    def fetch(job):
        if qbit.load_settings().configured():
            job.progress(0, 0, "раздачи qBittorrent…")
        t.find_torrents(folder)
        extra = t.torrents.extra() if t.torrents else None
        scan = library.scan_folder(folder, extra) if hit.kind == library.TV else None
        seasons = scan.seasons() if scan else []
        # Размеры сезонов нужны, чтобы подобрать верную разбивку в episode
        # groups, когда обычные сезоны TMDb с диском не сошлись (аниме).
        sizes = scan.season_sizes() if scan else {}
        job.progress(0, 0, "загрузка метаданных…")
        info = metadata.fetch(hit.kind, hit.tmdb_id, t.settings, seasons=seasons,
                              season_sizes=sizes,
                              progress=lambda text: job.progress(text=text))
        specials = ({}, {})
        if scan is not None and any(library.release_special(v) for v in scan.videos):
            job.progress(0, 0, "спецвыпуски раздачи…")
            specials = _release_specials(t, hit.tmdb_id, scan, info)
        return info, specials

    def ready(job, result):
        info, (t.auto_specials, t.special_notes) = result
        t.info = info
        t.st.log.add(f"Метаданные готовы: {info.folder_title} ({info.year}), "
                     f"серий {len(info.episodes)}, вариантов арта {len(info.art)}")
        t.resolve_name_language()
        t.auto_choose_art()
        t.build_plan()

    if job is not None:
        ready(job, fetch(job))
        return None
    return t.st.jobs.start("Загрузка метаданных", fetch, on_done=ready, tabs=TABS)


@bp.post("/api/library/find")
def find():
    t = _idle()
    data = replies.body()
    if data.get("kind") in KIND_CHOICES:
        t.kind_choice = data["kind"]
    if "query" in data:
        t.query = str(data["query"])
    if "year" in data:
        t.year = str(data["year"]).strip()
    t.need_key()
    folder = t.need_folder()
    if not t.query.strip():
        t.apply_guess(folder)
    query = t.query.strip()
    if not query:
        raise UserError("Нет названия", "Впишите название для поиска.")
    year = int(t.year) if t.year.isdigit() else None
    kind = t.kind()
    with_group = t.query_with_group(query)
    t.st.log.add(f"Поиск в TMDb: {query}" + (f" ({year})" if year else ""))

    def work(job):
        job.progress(0, 0, "поиск…")
        if query.lower().startswith("tt") and query[2:].isdigit():
            hits = metadata.search_by_imdb(query, t.settings)
        else:
            hits = metadata.search(kind, query, t.settings, year=year)
            if not hits and with_group:
                t.st.log.add(f"Ничего - ищу с меткой в начале имени: {with_group}")
                hits = metadata.search(kind, with_group, t.settings, year=year)
                if hits:
                    t.query = t._auto_query = with_group
        t.hits = hits
        if not hits:
            t.st.log.add("Ничего не найдено - поправьте название или вставьте IMDb-ID (tt…).")
            job.summary = "TMDb ничего не нашёл"
            return None
        if len(hits) == 1:
            _start_fetch(t, hits[0], job=job)
            job.summary = f"Выбрано: {hits[0].label()}"
        else:
            job.summary = f"Найдено вариантов: {len(hits)} - выберите нужный"
        return None

    job = t.st.jobs.start("Поиск в TMDb", work, tabs=TABS)
    return jsonify({"job": job.to_dict()})


@bp.post("/api/library/select")
def select():
    t = _idle()
    try:
        hit = t.hits[int(replies.body().get("index"))]
    except (TypeError, ValueError, IndexError):
        raise UserError("Нет такого варианта", "Выполните поиск заново.")
    job = _start_fetch(t, hit)
    return jsonify({"job": job.to_dict()})


# ------------------------------------------------------ язык и картинки --
@bp.post("/api/library/name_language")
def name_language():
    t = _idle()
    info = t.info
    if info is None:
        raise Info("Нет тайтла", "Сначала найдите тайтл.")
    choice = str(replies.body().get("choice", "settings"))
    if choice not in NAME_CHOICES:
        raise UserError("Неизвестный вариант", choice)
    label, mode = NAME_CHOICES[choice]
    key = metaconf.title_key(info.kind, info.tmdb_id)
    # Свежие с диска: автоматика могла записать в настройки своё (папку коллекций).
    t.settings = metaconf.load_settings()
    if mode is None:
        t.settings.name_overrides.pop(key, None)
    else:
        t.settings.name_overrides[key] = mode
    metaconf.save_settings(t.settings)
    t.refresh_name_language()
    t.st.log.add(f"Язык имени ({label}): "
                 f"{library.title_with_year(info.folder_title, info.year)}")
    return _ok()


@bp.post("/api/library/collection")
def collection():
    """«В коллекцию «…»»: фильм в своей коллекции TMDb (общая папка, одна плитка в Kodi)
    или отдельно. Выбор запоминается для фильма — его берёт и автоматика."""
    t = _idle()
    info = t.info
    if info is None or info.kind != library.MOVIE or not info.set_name:
        raise Info("Нет коллекции", "У этого фильма нет коллекции в TMDb.")
    on = bool(replies.body().get("on", True))
    t.settings = metaconf.set_in_collection(info.kind, info.tmdb_id, on, info.set_id)
    info.set_off = not on
    t.build_plan(quiet=True)
    t.st.log.add(f"{'В коллекцию' if on else 'Отдельно от коллекции'} «{info.set_name}»: "
                 f"{library.title_with_year(info.folder_title, info.year)}")
    return _ok()


@bp.post("/api/library/art_language")
def art_language():
    t = _idle()
    choice = str(replies.body().get("choice", "settings"))
    if choice in ART_LANG_CHOICES:
        t.art_lang = choice
        t.auto_choose_art()
    return _ok()


@bp.post("/api/library/season")
def season():
    t = _idle()
    try:
        value = int(replies.body().get("season"))
    except (TypeError, ValueError):
        value = None
    if value in t.seasons():
        t.season = value
    return _ok()


def _art_key(t: LibraryTab, data: dict):
    kind = str(data.get("kind", ""))
    if kind not in ART_TITLES:
        raise UserError("Неизвестный вид картинки", kind)
    return kind, (t.season if kind == metadata.ART_SEASON else None)


@bp.post("/api/library/art/options")
def art_options():
    """Варианты для сетки выбора — в порядке приоритета языков."""
    t = tab()
    kind, season = _art_key(t, replies.body())
    pool = t.art_pool(kind, season)
    if not pool:
        raise Info("Нет вариантов", "Для этого вида картинок ничего не нашлось.")
    chosen = t.chosen.get((kind, season))
    title = ART_TITLES[kind] + (f", сезон {season}" if season is not None else "")
    return jsonify({"title": title, "kind": kind, "items": [
        {**_candidate(c), "i": i, "chosen": c is chosen} for i, c in enumerate(pool)]})


@bp.post("/api/library/art/choose")
def art_choose():
    t = _idle()
    data = replies.body()
    kind, season = _art_key(t, data)
    pool = t.art_pool(kind, season)
    try:
        candidate = pool[int(data.get("index"))]
    except (TypeError, ValueError, IndexError):
        raise UserError("Нет такого варианта", "Откройте выбор заново.")
    t.chosen[(kind, season)] = candidate
    t.picked.add((kind, season))
    t.st.log.add(f"Выбрана картинка: {ART_TITLES[kind]} - {candidate.label()}")
    return _ok()


@bp.post("/api/library/art/keep")
def art_keep():
    """Передумали менять: картинка, что лежит в папке, остаётся."""
    t = _idle()
    t.picked.discard(_art_key(t, replies.body()))
    return _ok()


@bp.get("/api/library/local-art/<kind>")
def local_art(kind: str):
    """Картинка из папки тайтла — как она лежит на диске сейчас. Путь страница не
    передаёт: он берётся из состояния вкладки, по виду картинки."""
    t = tab()
    if kind not in ART_TITLES:
        abort(404)
    path = t.local_art_file(kind, t.season if kind == metadata.ART_SEASON else None)
    if path is None:
        abort(404)
    return send_file(path, max_age=0, conditional=True)


# --------------------------------------------------------------- план --
@bp.post("/api/library/plan")
def rebuild_plan():
    t = _idle()
    t.need_folder()
    if t.info is None:
        raise Info("Нет тайтла", "Сначала найдите тайтл.")
    t.build_plan()
    return _ok()


@bp.post("/api/library/options")
def options():
    """Галка «удалять мусор» и судьба существующих .nfo и картинок."""
    t = _idle()
    data = replies.body()
    # Свежие с диска: коллекции фильмов («Торренты») и папку их картинок (автоматика)
    # записывают мимо этой вкладки — старая копия затёрла бы их.
    t.settings = metaconf.load_settings()
    if "delete_junk" in data:
        want = bool(data["delete_junk"]) and library.send_to_trash_available()
        t.settings.junk_action = metaconf.JUNK_DELETE if want else metaconf.JUNK_EXTRAS
    if data.get("policy") in metaconf.POLICIES:
        t.settings.existing_policy = data["policy"]
    metaconf.save_settings(t.settings)
    return _ok()


@bp.post("/api/library/junk")
def junk_toggle():
    t = _idle()
    try:
        row = t.plan.rows[int(replies.body().get("index"))]
    except (AttributeError, TypeError, ValueError, IndexError):
        raise UserError("Нет такой строки", "Пересчитайте план.")
    if row.what == "junk":
        row.selected = not row.selected
    return _ok()


@bp.post("/api/library/episode")
def episode():
    """Сезон и серия вручную — когда из имени файла они не прочитались."""
    t = _idle()
    data = replies.body()
    try:
        row = t.plan.rows[int(data.get("index"))]
    except (AttributeError, TypeError, ValueError, IndexError):
        raise UserError("Нет такой строки", "Пересчитайте план.")
    if row.what != "video" or row.src is None:
        raise UserError("Это не серия", "Номер задаётся только видеофайлу.")
    s, e = str(data.get("season", "")).strip(), str(data.get("episode", "")).strip()
    if s.isdigit() and e.isdigit():
        t.overrides[row.src] = (int(s), int(e))
    else:
        t.overrides.pop(row.src, None)
    t.build_plan()
    return _ok()


@bp.post("/api/library/episode/current")
def episode_current():
    """Что сейчас стоит у серии: ручной номер или прочитанный из имени."""
    t = tab()
    try:
        row = t.plan.rows[int(replies.body().get("index"))]
    except (AttributeError, TypeError, ValueError, IndexError):
        raise UserError("Нет такой строки", "Пересчитайте план.")
    season, ep = t.overrides.get(row.src, edl.parse_season_episode(row.src))
    return jsonify({"name": row.src.name,
                    "season": "" if season is None else season,
                    "episode": "" if ep is None else ep})


# ---------------------------------------------------------- применение --
@bp.post("/api/library/apply")
def apply():
    t = _idle()
    st = t.st
    if t.plan is None or t.info is None:
        raise Info("Нет плана", "Сначала найдите тайтл - план построится сам.")
    t.need_folder()
    if t.is_collection():
        raise UserError("Папка-сборник", t.plan_status)
    changed = t.plan.changed()
    delete = t.delete_junk()
    # Мусор из раздачи не удаляется даже с галкой — он уедет в Extras и посчитан
    # среди переименованных.
    junk = [r for r in changed if r.what == "junk" and r.selected
            and not (delete and t.owned(r.src))]
    via = sum(1 for r in changed if t.owned(r.src))
    action = ("удалены - в Корзину, а если у тома её нет, то насовсем"
              if delete else "перенесены в Extras")
    text = (f"Файлов будет переименовано: {len(changed) - len(junk)}\n"
            + (f"Из них через qBittorrent: {via} - раздача продолжит качаться\n" if via else "")
            + f"Посторонних файлов ({action}): {len(junk)}\n"
            f"Папка тайтла: {t.plan.root}\n\n"
            "Плюс будут записаны .nfo и скачаны картинки.")
    if t.plan.conflicts():
        text = f"⚠ Конфликтных строк: {len(t.plan.conflicts())} - они будут пропущены.\n\n" + text
    about = [t.info.kind, t.info.tmdb_id, delete,
             *(f"{r.src}|{r.dst}|{r.selected}" for r in changed)]
    replies.confirm("apply", "Применить план?", text, yes="Применить", about=about)
    if t.torrent_error:
        replies.confirm("qbit", "qBittorrent не ответил",
                        f"{t.torrent_error}\n\nФайлы будут переименованы прямо на диске. Если "
                        "это раздача, которая ещё качается или раздаётся, qBittorrent потеряет "
                        "её файлы.", yes="Переименовать на диске", danger=True, about=about)
    policy = t.settings.existing_policy
    if policy == metaconf.POLICY_ASK:
        policy = replies.choose("policy", "Существующие файлы",
                                "Перезаписать уже существующие .nfo и картинки?",
                                [("Отмена", None, "secondary"),
                                 ("Оставить как есть", metaconf.POLICY_MISSING, "secondary"),
                                 ("Перезаписать", metaconf.POLICY_OVERWRITE, "primary")],
                                about=about)
    plan, recursive = t.plan, st.recursive
    picked = set(t.picked)
    before = Path(st.path) if st.path else None

    def work(job):
        with busy.hold(plan.root, before, cancel=job.cancelled) as mine:
            if not mine:                # отменили, пока папку держала автоматика
                job.summary = t.status = "Отменено"
                return None
            return run(job)

    def run(job):
        stop = job.cancelled
        progress = lambda i, total, item: job.progress(i, total, f"{i}/{total}: {Path(str(item)).name}")
        torrents = t.torrents
        out = arrange.apply(plan, t.info, t.chosen, policy, delete_junk=delete,
                            torrents=torrents, stop=stop, progress=progress,
                            status=lambda text: job.progress(0, 0, text), force_art=picked,
                            art_backup=plan.root / t.settings.extras_folder, settings=t.settings)
        if not stop():
            # Выбранные вручную картинки записаны — дальше это просто «лежит в папке».
            t.picked.difference_update(picked)
        results, failed, via, written = out.results, out.failed, out.via_qbit, out.nfo
        art_done, art_skipped = out.art_done, out.art_skipped
        for r in failed:
            st.log.add(f"✗ {r.row.src}: {r.error}")
        # Удалённое насовсем называем поимённо: восстановить его уже неоткуда.
        for r in results:
            if r.disposal == library.DISPOSE_DELETE:
                st.log.add(f"Удалено насовсем: {r.row.src}")
        for e in out.errors:
            st.log.add(f"✗ {e}")
        disposed = [r for r in results if r.disposal]
        parts = [f"переименовано {len(results) - len(failed) - len(disposed)}"]
        if via:
            parts.append(f"из них через qBittorrent {via}")
        trashed = sum(1 for r in results if r.disposal == library.DISPOSE_TRASH)
        deleted = sum(1 for r in results if r.disposal == library.DISPOSE_DELETE)
        if trashed:
            parts.append(f"в Корзину {trashed}")
        if deleted:
            parts.append(f"удалено насовсем {deleted}")
        if failed:
            parts.append(f"ошибок {len(failed)}")
        parts.append(f".nfo {written}")
        parts.append(f"картинок {art_done}")
        for kept in out.art_kept:
            st.log.add(f"Прежняя картинка сохранена: {kept}")
        if out.art_kept:
            parts.append(f"прежних картинок в {t.settings.extras_folder} {len(out.art_kept)}")
        if art_skipped:
            parts.append(f"пропущено картинок {art_skipped}")
        if out.set_art:
            parts.append(f"картинок коллекции {out.set_art}")
        if out.set_note:
            st.log.add(f"⚠ {out.set_note}")
        if stop():
            parts.append("ОТМЕНЕНО")
        summary = "Готово: " + ", ".join(parts)
        st.log.add(summary)
        job.summary = t.status = summary
        _kodi_after(st, before, plan.root, out.set_folder)
        # Путь в общем поле теперь другой — иначе вкладки «Дорожки» и «EDL»
        # остались бы со старым именем папки. Меняем его сами, без сброса
        # тайтла: итог прогона должен остаться на экране.
        if torrents is not None:
            # Пути файлов раздачи сменились — план после прогона строится по новым.
            t.find_torrents(plan.root, quiet=True)
        if plan.root.exists():
            t._last_path = str(plan.root)
            st.set_path(str(plan.root))
            try:
                job.progress(0, 0, "сканирование папки…")
                files = core.scan_folder(plan.root, recursive, skip=t.settings.extras_folder)
            except FileNotFoundError:
                return None                   # нет MKVToolNix — вкладкам «Дорожки»/EDL нечем
            st.summary = f"Найдено MKV: {len(files)}."
            return files
        return None

    def done(job, files):
        t.build_plan(quiet=True)
        if files is not None:
            # Новую папку только что просканировали сами — страница не должна
            # сканировать её второй раз.
            st.scanned_path = st.path
            st.apply_scan(files, path=st.path)

    job = st.jobs.start("Применение плана", work, on_done=done, tabs=TABS)
    return jsonify({"job": job.to_dict()})


def _kodi_after(st, before: Path | None, root: Path, pictures: Path | None = None) -> None:
    """Kodi после раскладки: записи о старых именах и прежней папке — очистить, новое —
    просканировать, картинки коллекции (`pictures`, их папка) — показать. Очередью автоматики (`kodisync`): уйдёт, когда Kodi свободен."""
    torrents = st.tabs.get("torrents")
    sync = getattr(getattr(torrents, "autopilot", None), "kodi", None)
    if sync is None:
        return
    for folder in dict.fromkeys(f for f in (before, root) if f is not None):
        sync.request(folder, kodisync.CLEAN)
    sync.request(root, kodisync.SCAN)
    if pictures is not None:
        sync.request(pictures, kodisync.ART)
    meta = metaconf.load_settings()
    sync.flush(meta.tv_roots + meta.movies_roots)


# ------------------------------------------------ что в библиотеке не готово --
def _need_roots(t: LibraryTab, what: str) -> None:
    if not (t.settings.movies_roots or t.settings.tv_roots):
        raise Info("Не заданы корни",
                   "Укажите папки с фильмами и сериалами в «Настройках» → «Корни "
                   f"библиотеки» - по ним {what}.")


@bp.post("/api/library/pending")
def pending():
    """Пробегает по корням библиотеки и собирает необработанное."""
    t = _idle()
    _need_roots(t, "и составляется список")

    def work(job):
        job.progress(0, 0, "обход библиотеки…")
        items = library.find_unprocessed(
            t.settings, stop=job.cancelled,
            progress=lambda i, total, name: job.progress(i, total, f"{i}/{total}: {Path(str(name)).name}"))
        t.pending = items
        job.summary = f"Не обработано: {len(items)}"
        t.st.log.add(f"Обход библиотеки: не обработано {len(items)}")

    job = t.st.jobs.start("Что не обработано", work, tabs=TABS)
    return jsonify({"job": job.to_dict()})


def _pending_item(t: LibraryTab) -> library.Pending:
    path = str(replies.body().get("path", ""))
    item = next((p for p in t.pending if str(p.path) == path), None)
    if item is None:
        raise UserError("Нет в списке", "Обновите список «Что не обработано».")
    return item


@bp.post("/api/library/pending/take")
def pending_take():
    t = _idle()
    item = _pending_item(t)
    t.st.set_path(str(item.path))
    t.kind_choice = "movie" if item.kind == library.MOVIE else "tv"
    t.apply_guess(item.path)
    t.st.log.add(f"Выбрано из списка: {item.path}")
    return _ok()


@bp.post("/api/library/pending/ignore")
def pending_ignore():
    t = _idle()
    item = _pending_item(t)
    if not item.path.is_dir():
        raise Info("Нечего пометить",
                   "Это отдельный файл, а не папка - метку положить некуда.\n"
                   "Обработайте его: папка вокруг него создастся сама.")
    marker = library.write_ignore_marker(item.path)
    t.pending = [p for p in t.pending if p is not item]
    t.st.log.add(f"Папка исключена из списка: {item.path} (метка {marker.name})")
    return _ok()


# ------------------------------------------------- служебные файлы систем --
@bp.post("/api/library/system-junk")
def system_junk():
    """Thumbs.db, .DS_Store, desktop.ini, «._…» по корням — сначала найти.

    Два шага: поиск (на большой медиатеке — минуты), потом
    вопрос со сводкой (`/system-junk/delete`). Каждый поиск начинается заново.
    """
    t = _idle()
    st = t.st
    _need_roots(t, "и идёт уборка")
    t.system_junk = []

    def find(job):
        job.progress(0, 0, "поиск служебных файлов…")
        items = library.find_system_junk(
            t.settings, stop=job.cancelled,
            progress=lambda i, total, name: job.progress(i, total, f"{i}/{total}: {Path(str(name)).name}"))
        if job.cancelled():
            return
        t.system_junk = items
        if items:
            job.summary = f"Служебных файлов найдено: {len(items)}"
        else:
            st.log.add("Служебных файлов не найдено.")
            job.summary = "Служебных файлов нет"

    job = st.jobs.start("Поиск служебных файлов", find, tabs=TABS)
    return jsonify({"job": job.to_dict()})


@bp.post("/api/library/system-junk/delete")
def system_junk_delete():
    t = _idle()
    st = t.st
    items = t.system_junk
    if not items:
        raise Info("Чисто", "Служебных файлов в библиотеке нет.")
    # Группируем по виду, а не показываем список из тысячи путей: важно
    # понять, что именно уедет, а не прочитать каждый путь.
    groups: dict[str, int] = {}
    size = 0
    for path in items:
        key = ("«._…» (macOS)" if path.name.startswith(library.APPLEDOUBLE_PREFIX)
               else path.name)
        groups[key] = groups.get(key, 0) + 1
        try:
            size += path.stat().st_size
        except OSError:
            pass
    st.log.add(f"Служебных файлов найдено: {len(items)} ({size / 1048576:.1f} МБ)")
    lines = [f"  {name} - {count}" for name, count in sorted(groups.items(), key=lambda kv: -kv[1])]
    text = (f"Найдено файлов: {len(items)} ({size / 1048576:.1f} МБ)\n\n"
            + "\n".join(lines[:8]) + ("\n  …" if len(lines) > 8 else "")
            + "\n\nЭто кэши превью и настройки папок: содержимого в них нет, "
              "системы создают их заново сами.\n\n"
              "Уйдут в Корзину, а на сетевом томе - сразу и безвозвратно: Корзины у него нет. "
              "Папки, которые после этого останутся пустыми, тоже уберутся.")
    replies.confirm("delete", "Убрать служебные файлы?", text, yes="Убрать", danger=True,
                    about=items)
    t.system_junk = []
    roots = list(t.settings.movies_roots) + list(t.settings.tv_roots)

    def delete(job):
        results = library.delete_files(
            items, stop=job.cancelled,
            progress=lambda i, total, name: job.progress(i, total, f"{i}/{total}: {Path(str(name)).name}"))
        pruned = library.prune_empty_dirs([r.path for r in results if r.ok], roots)
        failed = [r for r in results if not r.ok]
        trashed = sum(1 for r in results if r.ok and r.trashed)
        deleted = sum(1 for r in results if r.ok and not r.trashed)
        for r in failed:
            st.log.add(f"✗ {r.path}: {r.error}")
        for d in pruned:
            st.log.add(f"Убрана опустевшая папка: {d}")
        parts = []
        if trashed:
            parts.append(f"в Корзину {trashed}")
        if deleted:
            parts.append(f"удалено насовсем {deleted}")
        if pruned:
            parts.append(f"пустых папок {len(pruned)}")
        if failed:
            parts.append(f"не удалось {len(failed)}")
        summary = "Служебные файлы: " + (", ".join(parts) if parts else "ничего не тронуто")
        st.log.add(summary)
        job.summary = t.status = summary

    job = st.jobs.start("Уборка служебных файлов", delete, tabs=TABS)
    return jsonify({"job": job.to_dict()})
