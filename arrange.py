"""Разложить тайтл целиком: язык имени, картинки, план, .nfo — без страницы.

Вкладка «Медиатека» делает то же по шагам, с выбором и подтверждениями;
автоматика (`autopilot.py`) — сама, по раздаче qBittorrent. Общая часть живёт
здесь, чтобы обе раскладывали одинаково.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import artwork
import kodi
import library
import metaconf
import metadata
import net
import nfo
import qbit

# Виды картинок тайтла; постеры сезонов выбираются отдельно, по сезонам.
ART_KINDS = (metadata.ART_POSTER, metadata.ART_FANART, metadata.ART_LOGO)


def resolve_name_language(info, settings) -> None:
    """Режим имени тайтла (личное исключение или общая настройка) → в `info`; у фильма за
    ним следует и имя коллекции."""
    info.name_language = metadata.resolve_name_language(
        metaconf.name_language_for(settings, info.kind, info.tmdb_id),
        info.original_language, settings.meta_language)
    if info.kind == library.MOVIE:
        resolve_set(info, settings)


def resolve_set(info, settings) -> None:
    """Коллекция фильма: уже есть в медиатеке — под тем именем, под которым лежит (своё,
    данное на «Коллекциях», или от tinyMediaManager), иначе — имя из TMDb на языке имён.
    У своей коллекции картинки от TMDb не берутся: они от другой."""
    if info.set_names:
        info.set_name = metadata.pick_set_name(info.set_names, info.name_language,
                                               info.original_language, settings.meta_language)
    name, overview = library.known_set(info, settings.movies_roots)
    if not name:
        # Такая коллекция не нужна вовсе (`metaconf.skip_sets`); собрали её всё-таки — она
        # есть в медиатеке, и до сюда не доходит.
        info.set_off = info.set_off or info.set_id in settings.skip_sets
        return
    if name.casefold() not in {n.casefold() for n in (info.set_name, *info.set_names.values())}:
        info.set_poster = info.set_fanart = ""
        info.set_overview = overview
    info.set_name = name


def art_languages(langs, original_language: str) -> list[str]:
    """Приоритет языков картинок: псевдоязык «оригинал» → код языка тайтла."""
    out: list[str] = []
    for lang in langs:
        if lang == metaconf.ART_ORIGINAL:
            if not original_language:
                continue
            lang = original_language
        if lang not in out:
            out.append(lang)
    return out


def choose_art(info, langs) -> dict:
    """Лучшая картинка каждого вида и постер каждого сезона по приоритету языков."""
    chosen = {}
    for kind in ART_KINDS:
        best = metadata.best_art(info.art, kind, langs)
        if best:
            chosen[(kind, None)] = best
    for season in metadata.seasons_with_art(info.art):
        best = metadata.best_art(info.art, metadata.ART_SEASON, langs, season=season)
        if best:
            chosen[(metadata.ART_SEASON, season)] = best
    return chosen


def title_watch_state(plan, info) -> dict:
    """Отметки просмотра тайтла — до того, как план тронет файлы.

    У фильма они могут лежать только в старом `Фильм (1994).nfo` от
    tinyMediaManager, а он в этом же прогоне уедет в мусор. Читаем, пока он
    на месте: всё остальное в .nfo придёт заново из TMDb, а просмотр — нет.
    """
    name = "movie.nfo" if info.kind == library.MOVIE else "tvshow.nfo"
    found = [r.src for r in plan.rows if r.src is not None and r.src.name.lower() == name]
    if info.kind == library.MOVIE:
        found += [r.src for r in plan.rows
                  if r.src is not None and r.what == "junk" and r.src.suffix.lower() == ".nfo"]
    for path in found:
        state = nfo.read_watch_state(path)
        if state:
            return state
    return {}


def renumbered(row) -> bool:
    """Серия меняет номер (S04E01 → S04E02): её .nfo, переехавший вместе с видео, описывает
    прежнюю серию."""
    if row.action != library.A_RENAME or row.src is None or row.dst is None:
        return False
    season, numbers = library.parse_episodes(row.src)
    to_season, to_numbers = library.parse_episodes(row.dst)
    return season is not None and (season, numbers[:1]) != (to_season, to_numbers[:1])


def write_episode_nfo(plan, info, policy: str) -> int:
    if info.kind != library.TV:
        return 0
    written = 0
    for row in plan.rows:
        if row.what != "video" or row.dst is None or row.action == library.A_SKIP:
            continue
        season, numbers = library.parse_episodes(row.dst)
        eps = [info.episodes[(season, n)] for n in numbers if (season, n) in info.episodes]
        if not eps:
            continue
        path = row.dst.with_suffix(".nfo")
        # .nfo одной серии рядом с файлом («…-S01E02.nfo») Kodi 22 читает вместо общего —
        # остался от прежнего вида «S01E02-E03» и описал бы только одну серию из двух.
        for n in numbers:
            own = row.dst.with_name(f"{row.dst.stem}-S{season:02d}E{n:02d}.nfo")
            if own.is_file():
                own.unlink()
        # Старый .nfo файла из нескольких серий — по блоку на серию: Kodi взял бы первый.
        # У серии, сменившей номер, он от прежней — пишется заново при любой политике.
        if (path.exists() and policy == metaconf.POLICY_MISSING
                and nfo.episode_blocks(path) <= 1 and not renumbered(row)):
            continue
        preserve = nfo.read_watch_state(path)
        if row.action == library.A_RENAME and row.src is not None:
            # Имя в раздаче («…WEB-DL.1080p…») — потом по нему видно источник.
            preserve.setdefault("original_filename", row.src.name)
        # Несколько серий в файле — одна серия для Kodi (`library.episode_file_name`).
        ep = eps[0] if len(eps) == 1 else metadata.join_episodes(eps)
        nfo.write(path, nfo.make_episode_nfo(info, ep, preserve=preserve))
        written += 1
    return written


def write_title_nfo(plan, info, policy: str, art_urls: dict, season_urls: dict,
                    preserve: dict) -> int:
    name = "movie.nfo" if info.kind == library.MOVIE else "tvshow.nfo"
    path = plan.root / name
    if path.exists() and policy == metaconf.POLICY_MISSING:
        return _fix_set(path, info)
    if info.kind == library.MOVIE:
        text = nfo.make_movie_nfo(info, art=art_urls, preserve=preserve)
    else:
        text = nfo.make_tvshow_nfo(info, art=art_urls, season_art=season_urls,
                                   preserve=preserve)
    nfo.write(path, text)
    return 1


SET_REMOVE, SET_ADD = "remove", "add"


def set_fix(path, info) -> str:
    """Что поправить в коллекции лежащего movie.nfo, который по политике не
    переписывается: «отдельно», а коллекция в нём есть, — убрать (SET_REMOVE); «в
    коллекцию», а её нет, — дописать (SET_ADD); иначе "". Коллекцию под другим именем
    (русское у tinyMediaManager) не трогаем: под ним в Kodi лежат её картинки."""
    if info.kind != library.MOVIE or not info.set_name or path is None:
        return ""
    has = nfo.read_set_name(path)
    if info.set_off and has:
        return SET_REMOVE
    if info.in_set and not has:
        return SET_ADD
    return ""


def _fix_set(path: Path, info) -> int:
    """Поправить коллекцию в лежащем movie.nfo (`set_fix`). → 1, если поправлен."""
    fix = set_fix(path, info)
    if fix == SET_REMOVE:
        nfo.set_movie_set(path, "")
    elif fix == SET_ADD:
        nfo.set_movie_set(path, info.set_name, info.set_overview, info.set_id)
    return 1 if fix else 0


@dataclass
class Outcome:
    results: list = field(default_factory=list)      # library.ApplyResult
    nfo: int = 0
    art_done: int = 0
    art_skipped: int = 0
    art_kept: list = field(default_factory=list)     # прежние картинки, убранные в Extras
    errors: list[str] = field(default_factory=list)  # для журнала: картинки, папки
    via_qbit: int = 0                                # переименовано через qBittorrent
    set_art: int = 0                                 # картинок коллекции записано
    set_note: str = ""                               # почему картинки коллекции не записаны
    set_folder: Path | None = None                   # куда записаны — показать Kodi

    @property
    def failed(self) -> list:
        return [r for r in self.results if not r.ok]


def set_art_dir(settings) -> Path | None:
    """Папка картинок коллекций Kodi: из настроек, а не задана — у Kodi; он выключен —
    по самой медиатеке (`find_sets_dir`). Найденное запоминается в настройках: приставка
    бывает выключена, а папка от этого не меняется."""
    if settings.sets_folder.strip():
        return Path(settings.sets_folder.strip())
    found = (kodi.sets_folder(kodi.load_settings(), settings.tv_roots + settings.movies_roots)
             or find_sets_dir(settings))
    if found is None:
        return None
    settings.sets_folder = str(found)
    fresh = metaconf.load_settings()
    fresh.sets_folder = str(found)
    metaconf.save_settings(fresh)
    return found


def find_sets_dir(settings) -> Path | None:
    """Папка картинок коллекций рядом с корнями фильмов — по содержимому: в ней подпапка с
    именем коллекции, что есть у фильмов медиатеки, а внутри картинки или set.nfo, но не
    фильмы («movie_set_artwork/Naked Gun Collection/poster.jpg»)."""
    roots = [Path(r) for r in settings.movies_roots + settings.tv_roots]
    names = {kodi.legal_name(film["set_name"]) for folder, _, _ in
             library.movie_folders(settings.movies_roots)
             if (film := nfo.read_movie(folder / "movie.nfo")) and film["set_name"]}
    if not names:
        return None

    def matches(folder: Path) -> int:
        count = 0
        for name in names:
            d = folder / name
            try:
                inside = list(d.iterdir()) if d.is_dir() else []
            except OSError:
                continue
            count += (any(p.name.lower() in ("poster.jpg", "poster.png", "fanart.jpg", "set.nfo")
                          for p in inside) and not any(p.is_dir() or library.is_video(p) for p in inside))
        return count

    best, best_count = None, 0
    for parent in dict.fromkeys(Path(r).parent for r in settings.movies_roots):
        try:
            near = sorted(d for d in parent.iterdir() if d.is_dir() and d not in roots)
        except OSError:
            continue
        for d in near:
            count = matches(d)
            if count > best_count:
                best, best_count = d, count
    return best


def write_set_art(info, folder: Path) -> tuple[int, list[str]]:
    """Постер и фон коллекции фильма — в её подпапку в папке картинок коллекций Kodi:
    `Code Geass_ Lelouch of the Rebellion Collection/poster.jpg`. Лежащие не трогаются:
    их могли выбрать руками или положить tinyMediaManager. → (сколько записано, ошибки)."""
    if not folder.is_dir():
        return 0, [f"папки картинок коллекций нет: {folder}"]
    target = folder / kodi.legal_name(info.set_name)
    done, errors = 0, []
    for url, name in ((info.set_poster, "poster.jpg"), (info.set_fanart, "fanart.jpg")):
        dest = target / name
        if not url or dest.exists():
            continue
        try:
            qbit.make_dirs(target)
            net.download_file(url, dest)
            done += 1
        except (net.NetError, OSError) as e:
            errors.append(f"{dest}: {e}")
    return done, errors


def open_torrent_dirs(plan, torrents) -> list[str]:
    """Папки, куда qBittorrent положит файлы раздачи (серии, их дорожки, Extras), и папки
    под .nfo серий — до переименования: скачанное он переносит сразу. Права — как у папки
    раздачи в qBittorrent (корень категории, `qbit.open_dirs`): созданные от root, они не
    пустили бы его положить туда ещё не скачанные серии. → ошибки для журнала."""
    dirs = {plan.root} | {r.dst.parent for r in plan.rows if r.what == "video"
                          and r.dst is not None and r.action != library.A_SKIP}
    for r in plan.rows:
        if (r.changes and r.dst is not None and (r.what != "junk" or r.selected)
                and torrents.owns(r.src)):
            dirs |= {b.parent for _, b in torrents.moves(r.src, r.dst)}
    errors = []
    for d in sorted(dirs):
        base = next((t.save_path for t in torrents.torrents if qbit.within(d, t.save_path)), None)
        try:
            if base is not None:
                qbit.open_dirs(d, base)
            else:
                qbit.make_dirs(d)
        except OSError as e:
            errors.append(f"{d}: {e}")
    return errors


def apply(plan, info, chosen: dict, policy: str, delete_junk: bool = False,
          torrents=None, stop=None, progress=None, status=None, force_art=(),
          art_backup=None, settings=None) -> Outcome:
    """Файлы по местам, затем .nfo серий, картинки и .nfo тайтла.

    `.nfo` тайтла пишется после картинок: в него идут URL именно тех, что легли
    на диск. `torrents` — раздачи qBittorrent в папке тайтла (`qbit.TorrentFiles`).
    `progress(i, total, item)` — ход по файлам, `status(text)` — смена этапа.
    `force_art` — картинки, выбранные вручную: заменяют лежащие при любой политике,
    а прежние переезжают в `art_backup` (папка Extras тайтла). `settings` (настройки
    скрапера) — у фильма из коллекции ещё и её картинки (`write_set_art`).
    """
    stop = stop or (lambda: False)
    status = status or (lambda text: None)
    out = Outcome()
    preserve = title_watch_state(plan, info)
    if info.kind == library.MOVIE:
        video = next((r for r in plan.rows if r.what == "video" and r.action == library.A_RENAME
                      and r.src is not None), None)
        if video is not None:
            preserve.setdefault("original_filename", video.src.name)
    if torrents is not None:
        status("переименование через qBittorrent…")
        out.errors += open_torrent_dirs(plan, torrents)
    out.results = library.apply_plan(plan, delete_junk=delete_junk, stop=stop,
                                     progress=progress, files=torrents)
    if torrents is not None:
        out.via_qbit = sum(1 for r in out.results if r.ok and torrents.owns(r.row.dst))
    if not stop():
        status("запись .nfo…")
        out.nfo = write_episode_nfo(plan, info, policy)
    if not stop():
        tasks = artwork.plan_art(plan.root, chosen, policy, force=force_art,
                                 backup_dir=art_backup)
        for d in sorted({t.backup.parent for t in tasks if t.backup is not None}):
            # Extras под прежние картинки — с правами родителя, как и прочие папки:
            # qBittorrent складывает туда же мусор своих раздач.
            try:
                qbit.make_dirs(d)
            except OSError as e:
                out.errors.append(f"{d}: {e}")
        art_results = artwork.download(tasks, stop=stop, progress=progress)
        out.art_kept = [r.kept for r in art_results if r.kept is not None]
        out.art_done = sum(1 for r in art_results if r.ok and not r.skipped)
        out.art_skipped = sum(1 for r in art_results if r.skipped)
        out.errors += [f"{r.task.dest.name}: {r.error}" for r in art_results if not r.ok]
        art_urls, season_urls = artwork.chosen_urls(tasks)
        out.nfo += write_title_nfo(plan, info, policy, art_urls, season_urls, preserve)
    if (not stop() and settings is not None and info.kind == library.MOVIE and info.in_set
            and (info.set_poster or info.set_fanart)):
        folder = set_art_dir(settings)
        if folder is None:
            out.set_note = ("картинки коллекции не записаны: не задана папка картинок коллекций "
                            "(«Настройки» → «Корни библиотеки»), а Kodi её не назвал")
        else:
            out.set_art, errors = write_set_art(info, folder)
            out.errors += errors
            out.set_folder = folder / kodi.legal_name(info.set_name) if out.set_art else None
    return out
