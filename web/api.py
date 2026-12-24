"""Общая часть API: статус операции, журнал, настройки, выбор папки."""
from __future__ import annotations

import os
import string
import sys
import urllib.parse
from pathlib import Path

from flask import Blueprint, current_app, jsonify, request

import core
import edl
import kodi
import library
import metaconf
import paths
import qbit
import search
import subs
import telegram
from web import replies
from web.replies import UserError
from web.state import update_app_settings

bp = Blueprint("common", __name__)

# Размеры постера у TMDb. Крупнее «original» не бывает, мельче w500 постер
# заметно мылит на большом экране.
POSTER_SIZE_LABELS = {
    "w342": "342 px (экономно)",
    "w500": "500 px",
    "w780": "780 px",
    "original": "оригинал (до 2000 px)",
}

# Страницы выдачи ключей — на них ведут ссылки «Получить…» в настройках.
KEY_URLS = {
    "tmdb": "https://www.themoviedb.org/settings/api",
    "fanart": "https://fanart.tv/get-an-api-key/",
    "omdb": "https://www.omdbapi.com/apikey.aspx",
    "opensubtitles": "https://www.opensubtitles.com/consumers",
    "jacred": search.JACRED_KEY_URL,
}

# Языки картинок, которые предлагаются в настройках. Список открытый: у TMDb
# двухбуквенные коды ISO 639-1, вписать можно любой.
ART_LANGUAGE_LABELS = {
    "ru": "русский", "en": "английский", metaconf.ART_ORIGINAL: "язык оригинала",
    "": "без текста", "uk": "украинский", "ja": "японский", "ko": "корейский",
    "zh": "китайский", "de": "немецкий", "fr": "французский", "es": "испанский",
    "it": "итальянский",
}


def state():
    return current_app.config["STATE"]


def app_version() -> str:
    """Версия: из окружения (Docker) или из файла VERSION (сборки); из исходников — пусто."""
    env = os.environ.get("MT_VERSION", "").strip()
    if env:
        return env
    try:
        return (Path(__file__).resolve().parent.parent / "VERSION").read_text("ascii").strip()
    except OSError:
        return ""


# ------------------------------------------------------------- статус --
@bp.get("/api/info")
def info():
    """Что умеет эта установка: режим, найденные инструменты, адрес медиатеки."""
    st = state()
    missing = edl.missing_tools()
    try:
        core.find_tools()
        mkv_error = ""
    except FileNotFoundError as e:
        mkv_error = str(e)
    player = edl.find_player() if st.mode == "desktop" else None
    return jsonify({
        "app": "media-toolkit",
        "version": app_version(),
        "mode": st.mode,
        "platform": sys.platform,
        "auth": bool(current_app.config.get("PASSWORD")),
        "mkvtoolnix_error": mkv_error,
        "edl_missing": missing,
        "edl_hint": edl.install_hint(missing) if missing else "",
        "send2trash": library.send_to_trash_available(),
        "player": player[0] if player else "",
    })


@bp.get("/api/status")
def status():
    """Ход операции и новые строки журнала. Страница спрашивает раз в секунду."""
    st = state()
    st.heartbeat()
    try:
        since = int(request.args.get("log", "0"))
    except ValueError:
        since = 0
    return jsonify({
        **st.jobs.status(),
        "version": st.version,
        "log": st.log.since(since),
    })


@bp.post("/api/cancel")
def cancel():
    return jsonify({"ok": state().jobs.cancel()})


@bp.get("/api/state")
def full_state():
    """Всё, что показывает страница: рабочая папка и содержимое вкладок."""
    st = state()
    with st.lock:
        return jsonify({
            "version": st.version,
            "workspace": st.to_dict(),
            "tabs": {name: tab.to_dict() for name, tab in st.tabs.items()},
        })


@bp.post("/api/path")
def set_path():
    data = replies.body()
    st = state()
    with st.choosing:
        st.jobs.ensure_idle()
        st.set_path(str(data.get("path", "")), data.get("recursive"))
    return full_state()


# ------------------------------------------------------------ настройки --
# Пароли, ключи и токен страница не получает: без пароля на вход их прочитало бы любое
# устройство в сети. Вместо сохранённого — точки; вернулись точки — значит, не меняли.
SAVED = "•" * 8


def _shown(secret: str) -> str:
    return SAVED if secret else ""


def _secret(value, old: str) -> str:
    value = str(value or "")
    return old if value == SAVED else value.replace(SAVED[0], "")


def _same_server(data: dict, old, name: str) -> None:
    """Сохранённый пароль — только прежнему серверу: иначе, сменив адрес, его можно было бы
    отправить куда угодно, не зная."""
    def server(url) -> tuple:
        url = str(url or "").strip()
        if not url:
            return ()
        u = urllib.parse.urlsplit(url if "://" in url else "http://" + url)
        try:
            port = u.port
        except ValueError:
            port = -1
        return u.scheme.lower(), (u.hostname or "").lower(), port or {"https": 443}.get(u.scheme, 80)

    new = server(data["url"]) if "url" in data else server(old.url)
    if old.password and new and data.get("password", SAVED) == SAVED and new != server(old.url):
        raise UserError("Впишите пароль ещё раз", f"Адрес {name} теперь другой. Сохранённый пароль "
                                                  "отправляется только прежнему серверу.")


def _settings_dict() -> dict:
    meta = metaconf.load_settings()
    sub = subs.load_settings()
    qb = qbit.load_settings()
    tg = telegram.load_settings()
    kd = kodi.load_settings()
    return {
        "meta": {
            "tmdb_key": _shown(meta.tmdb_key), "fanart_key": _shown(meta.fanart_key),
            "omdb_key": _shown(meta.omdb_key), "meta_language": meta.meta_language,
            "name_language": meta.name_language, "art_languages": meta.art_languages,
            "poster_size": meta.poster_size, "movies_roots": meta.movies_roots,
            "tv_roots": meta.tv_roots, "sets_folder": meta.sets_folder,
        },
        "subs": {"username": sub.username, "password": _shown(sub.password),
                 "apikey": _shown(sub.apikey), "use_fallback": sub.use_fallback},
        "qbit": {"url": qb.url, "username": qb.username,
                 "password": _shown(qb.password),
                 "remote_root": qb.remote_root, "local_root": qb.local_root,
                 "auto": qb.auto, "tv_category": qb.tv_category,
                 "movies_category": qb.movies_category},
        "telegram": {"token": _shown(tg.token), "bound": tg.configured() and bool(tg.chat_id)},
        "kodi": {"url": kd.url, "username": kd.username,
                 "password": _shown(kd.password),
                 "remove_folders": kd.remove_folders},
        "search": {"voices": search.load_prefs().voices,
                   "jacred_key": _shown(search.jacred_key()),
                   "sources": [{"url": s.get("url", ""), "on": not s.get("off"),
                                "label": s.get("url", "") + (f" ({s['type']})" if s.get("type") != "jacred" else "")}
                               for s in search.all_sources(with_off=True)],
                   "sources_file": str(paths.settings_path("search_sources.json"))},
        "choices": {
            "languages": metaconf.LANGUAGES,
            "name_modes": {m: metaconf.NAME_LABELS[m] for m in metaconf.NAME_MODES},
            "poster_sizes": POSTER_SIZE_LABELS,
            "art_languages": ART_LANGUAGE_LABELS,
        },
        "key_urls": KEY_URLS,
    }


def _str_list(value) -> list[str]:
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for item in value:
        item = str(item).strip() if item is not None else ""
        if item not in out:
            out.append(item)
    return out


def _text(data: dict, old, key: str) -> str:
    """Поле формы; чего в ней нет — как было. Пароли не обрезаются."""
    value = _secret(data.get(key, getattr(old, key)), getattr(old, key))
    return value if key == "password" else value.strip()


def _qbit_from(data: dict, old: qbit.Settings) -> qbit.Settings:
    """Настройки qBittorrent из формы; чего в ней нет — как было."""
    def text(key: str) -> str:
        return _text(data, old, key)
    _same_server(data, old, "qBittorrent")
    return qbit.Settings(url=text("url"), username=text("username"),
                         password=text("password"), remote_root=text("remote_root"),
                         local_root=text("local_root"),
                         auto=bool(data.get("auto", old.auto)),
                         tv_category=text("tv_category") or old.tv_category,
                         movies_category=text("movies_category") or old.movies_category)


def _kodi_from(data: dict, old: kodi.Settings) -> kodi.Settings:
    _same_server(data, old, "Kodi")
    return kodi.Settings(url=_text(data, old, "url"), username=_text(data, old, "username"),
                         password=_text(data, old, "password"),
                         remove_folders=bool(data.get("remove_folders", old.remove_folders)))


def _roots(data: dict) -> list[str]:
    """Корни библиотеки из формы (ещё не сохранённые) или из настроек."""
    meta = metaconf.load_settings()
    roots = _str_list(data["roots"]) if "roots" in data else meta.tv_roots + meta.movies_roots
    return [r for r in roots if r]


@bp.get("/api/settings")
def get_settings():
    return jsonify(_settings_dict())


@bp.post("/api/qbit/check")
def qbit_check():
    """«Проверить подключение» — по тому, что сейчас в форме, ещё до сохранения."""
    data = replies.body()
    s = _qbit_from(data.get("qbit") or {}, qbit.load_settings())
    if not s.configured():
        raise UserError("Нет адреса", "Впишите адрес веб-интерфейса qBittorrent.")
    try:
        text = qbit.check(s, _roots(data))
    except qbit.QbitError as e:
        return jsonify({"ok": False, "text": str(e)})
    return jsonify({"ok": True, "text": text})


@bp.post("/api/telegram/check")
def telegram_check():
    """Имя бота по токену из формы и привязан ли чат."""
    token = _secret((replies.body().get("telegram") or {}).get("token"),
                    telegram.load_settings().token).strip()
    if not token:
        raise UserError("Нет токена", "Впишите токен бота от @BotFather.")
    try:
        return jsonify({"ok": True, "text": telegram.check(token)})
    except telegram.TelegramError as e:
        return jsonify({"ok": False, "text": str(e)})


@bp.post("/api/telegram/test")
def telegram_test():
    """Пробное сообщение в привязанный чат — по сохранённым настройкам."""
    s = telegram.load_settings()
    if not s.configured() or not s.chat_id:
        return jsonify({"ok": False, "text": "Сначала сохраните токен и напишите боту /start."})
    try:
        telegram.Bot(s.token).send(s.chat_id, "Проверка: бот медиатеки на связи.")
    except telegram.TelegramError as e:
        return jsonify({"ok": False, "text": str(e)})
    return jsonify({"ok": True, "text": "Сообщение отправлено."})


@bp.post("/api/kodi/check")
def kodi_check():
    data = replies.body()
    s = _kodi_from(data.get("kodi") or {}, kodi.load_settings())
    if not s.configured():
        raise UserError("Нет адреса", "Впишите адрес Kodi.")
    try:
        return jsonify({"ok": True, "text": kodi.check(s, _roots(data))})
    except kodi.KodiError as e:
        return jsonify({"ok": False, "text": str(e)})


@bp.post("/api/settings")
def save_settings():
    """Сохраняет то, что пришло: только известные поля, остальные — как были.

    Настройки скрапера и OpenSubtitles — разные файлы, и прислать можно любой
    из разделов: вкладка «Дорожки» правит только OpenSubtitles.
    """
    data = replies.body()
    st = state()
    # Раскладка идёт по плану, а новые настройки его пересобирают — сначала пусть закончит.
    if st.jobs.busy() and "library" in getattr(st.jobs.current, "tabs", ()):
        st.jobs.ensure_idle()
    qbit_in, kodi_in = data.get("qbit"), data.get("kodi")
    # Проверка форм — до первой записи: отказ не должен оставить половину настроек новой.
    qbit_new = _qbit_from(qbit_in, qbit.load_settings()) if isinstance(qbit_in, dict) else None
    kodi_new = _kodi_from(kodi_in, kodi.load_settings()) if isinstance(kodi_in, dict) else None
    meta_in = data.get("meta")
    if isinstance(meta_in, dict):
        s = metaconf.load_settings()
        for key in ("tmdb_key", "fanart_key", "omdb_key"):
            if key in meta_in:
                setattr(s, key, _secret(meta_in[key], getattr(s, key)).strip())
        if meta_in.get("meta_language") in metaconf.LANGUAGES:
            s.meta_language = meta_in["meta_language"]
        if meta_in.get("name_language") in metaconf.NAME_MODES:
            s.name_language = meta_in["name_language"]
        if "art_languages" in meta_in:
            s.art_languages = _str_list(meta_in["art_languages"]) or ["ru", "en", ""]
        if meta_in.get("poster_size") in POSTER_SIZE_LABELS:
            s.poster_size = meta_in["poster_size"]
        for key in ("movies_roots", "tv_roots"):
            if key in meta_in:
                setattr(s, key, [p for p in _str_list(meta_in[key]) if p])
        if "sets_folder" in meta_in:
            s.sets_folder = str(meta_in["sets_folder"] or "").strip()
        metaconf.save_settings(s)
    subs_in = data.get("subs")
    if isinstance(subs_in, dict):
        old = subs.load_settings()
        subs.save_settings(subs.Settings(
            username=str(subs_in.get("username", old.username) or "").strip(),
            password=_secret(subs_in.get("password", old.password), old.password),
            apikey=_secret(subs_in.get("apikey", old.apikey), old.apikey).strip(),
            use_fallback=bool(subs_in.get("use_fallback", old.use_fallback)),
        ))
    if qbit_new is not None:
        qbit.save_settings(qbit_new)
    tg_in = data.get("telegram")
    if isinstance(tg_in, dict) and "token" in tg_in:
        old = telegram.load_settings()
        token = _secret(tg_in.get("token"), old.token).strip()
        # Другой бот — другой чат: привязку начинаем заново.
        telegram.save_settings(telegram.Settings(
            token=token, chat_id=old.chat_id if token == old.token.strip() else 0))
    if kodi_new is not None:
        kodi.save_settings(kodi_new)
    search_in = data.get("search")
    if isinstance(search_in, dict) and isinstance(search_in.get("voices"), list):
        prefs = search.load_prefs()
        prefs.voices = [v for v in _str_list(search_in["voices"]) if v]
        search.save_prefs(prefs)
    if isinstance(search_in, dict) and isinstance(search_in.get("sources_on"), dict):
        search.set_sources_on({str(k): bool(v) for k, v in search_in["sources_on"].items()})
    if isinstance(search_in, dict) and isinstance(search_in.get("jacred_key"), str):
        key = _secret(search_in["jacred_key"], search.jacred_key()).strip()
        if key != search.jacred_key():
            search.set_jacred_key(key)
    st.log.add("Настройки сохранены.")
    for tab in st.tabs.values():
        hook = getattr(tab, "on_settings_changed", None)
        if hook is not None:
            hook()
    st.touch()
    return jsonify(_settings_dict())


# --------------------------------------------------------- выбор папки --
def _browse_roots(st) -> list[dict]:
    """С чего начинается выбор папки: медиатека, диски, домашняя папка."""
    roots: list[dict] = []

    def add(name: str, path) -> None:
        path = str(path)
        if Path(path).is_dir() and all(r["path"] != path for r in roots):
            roots.append({"name": name, "path": path})

    media = os.environ.get("MEDIA_ROOT", "").strip()
    if media:
        add(media, media)
    meta = metaconf.load_settings()
    for p in meta.movies_roots:
        add(f"Фильмы: {Path(p).name or p}", p)
    for p in meta.tv_roots:
        add(f"Сериалы: {Path(p).name or p}", p)
    if media:
        return roots                   # в контейнере за пределами /media смотреть нечего
    if sys.platform == "win32":
        for letter in string.ascii_uppercase:
            add(f"Диск {letter}:", f"{letter}:\\")
    elif sys.platform == "darwin":
        volumes = Path("/Volumes")
        try:
            # «Macintosh HD» там — ссылка на сам корень, её пропускаем.
            for v in sorted(volumes.iterdir(), key=lambda p: p.name.casefold()):
                if not v.is_symlink():
                    add(v.name, v)
        except OSError:
            pass
        add("Домашняя папка", Path.home())
    else:
        add("Домашняя папка", Path.home())
        add("/", "/")
    return roots


def _parent(path: Path) -> str:
    parent = path.parent
    return "" if parent == path else str(parent)


def _title_list(path: Path, roots: list[dict], fence: Path | None) -> tuple[Path, str]:
    """Где лежит тайтл: папка со списком тайтлов и он сам в ней.

    «Выбрать папку…» открывается здесь, а не внутри текущей папки: обычно выбирают
    соседний тайтл, а не подпапку этого. У папки сезона тайтл — её родитель. Корень
    библиотеки (и граница медиатеки в контейнере) — сам себе список.
    """
    title = path.parent if library.season_of_dir(path.name) is not None else path
    tops = {library.norm(Path(r["path"])) for r in roots}
    if fence is not None:
        tops.add(library.norm(fence))
    parent = title.parent
    if library.norm(title) in tops or parent == title:
        return title, ""
    return parent, str(title)


@bp.get("/api/fs")
def browse():
    """Содержимое папки для окна выбора: подпапки и (по просьбе) видеофайлы.

    Системного диалога у браузера нет — он не видит диски сервера, — поэтому
    папку выбирают в своём окне, которое ходит сюда. `around=1` — открыть не саму
    папку, а список, в котором она лежит (`_title_list`); в `focus` — она сама.
    """
    st = state()
    raw = request.args.get("path", "").strip()
    want_files = request.args.get("files") == "1"
    roots = _browse_roots(st)
    if not raw:
        return jsonify({"path": "", "parent": "", "entries": [], "roots": roots, "focus": ""})
    path = Path(raw).expanduser()
    # В контейнере за пределами медиатеки смотреть нечего: там системные папки.
    media = os.environ.get("MEDIA_ROOT", "").strip()
    fence = Path(media).resolve() if media else None
    focus = ""
    if path.is_file():
        path = path.parent
    elif request.args.get("around") == "1" and path.is_dir():
        path, focus = _title_list(path, roots, fence)
    if not path.is_dir():
        raise UserError("Нет такой папки", str(path))
    if fence is not None and not path.resolve().is_relative_to(fence):
        raise UserError("Вне медиатеки", f"Выбирать можно только внутри {fence}.")
    entries = []
    try:
        for child in path.iterdir():
            if child.name.startswith((".", "$")) or child.name.startswith(library.APPLEDOUBLE_PREFIX):
                continue
            try:
                is_dir = child.is_dir()
            except OSError:
                continue
            if is_dir:
                entries.append({"name": child.name, "path": str(child), "dir": True})
            elif want_files and library.is_video(child):
                entries.append({"name": child.name, "path": str(child), "dir": False})
    except PermissionError:
        raise UserError("Нет доступа", f"Нет прав читать папку {path}")
    except OSError as e:
        raise UserError("Папка недоступна", f"{path}: {e}")
    entries.sort(key=lambda e: (not e["dir"], e["name"].casefold()))
    parent = "" if fence is not None and path.resolve() == fence else _parent(path)
    return jsonify({"path": str(path), "parent": parent, "entries": entries,
                    "roots": roots, "focus": focus})


def remember_path(path: str) -> None:
    update_app_settings(last_path=path)


# --------------------------------------------------------- сканирование --
def other_videos(folder: Path, recursive: bool, skip: str = "") -> list[str]:
    """Имена видеофайлов папки, которые не MKV (.mp4, .avi…): с ними «Дорожки» и
    «EDL» не работают, и человеку надо сказать, почему папка «пустая». `skip` — как
    у `core.list_mkv`: в Extras не заглядываем."""
    try:
        found = folder.rglob("*") if recursive else folder.iterdir()
        return sorted(p.name for p in found
                      if p.suffix.lower() != ".mkv" and library.is_video(p) and p.is_file()
                      and not core.in_skipped(p, folder, skip))
    except OSError:
        return []


def scan_summary(files, target: Path, recursive: bool = True) -> str:
    return scan_report(files, target, recursive)[0]


def scan_report(files, target: Path, recursive: bool = True,
                skip: str = "") -> tuple[str, bool]:
    """Сводка сканирования и признак «обратить внимание»: MKV нет не потому, что
    папка пуста, а потому, что видео в ней другого формата."""
    warn = False
    ok = [f for f in files if not f.error]
    groups = core.group_by_audio_signature(ok)
    errs = len(files) - len(ok)
    msg = f"Найдено MKV: {len(files)} (ошибок: {errs}). Раскладок аудио: {len(groups)}."
    if len(groups) > 1:
        msg += "  ⚠ Раскладки различаются между файлами - выбирайте дорожку по названию."
    if not files and target.is_file():
        # Указан одиночный файл не того формата: mkvpropedit работает
        # только с MKV, но вкладка «Медиатека» такой файл всё равно разложит.
        msg = (f"«{target.name}» - не MKV, дорожки в нём менять нечем. "
               "Разложить его по папкам можно на вкладке «Медиатека».")
        warn = True
    elif not files and target.is_dir():
        # Папка без MKV. Частый случай — фильм лежит файлом .mp4: назвать его прямо,
        # иначе «Найдено MKV: 0» выглядит как поломка.
        other = other_videos(target, recursive, skip)
        if other:
            names = ", ".join(f"«{n}»" for n in other[:2]) + (f" и ещё {len(other) - 2}" if len(other) > 2 else "")
            msg = (f"MKV в папке нет. Есть {names} - не MKV: дорожки и заставки программа "
                   "правит только в MKV.")
            warn = True
        else:
            msg = "MKV в папке нет."
    return msg, warn


def start_scan(st, folder: str, recursive: bool, rescan: bool = False, title="Сканирование"):
    """Сканирует папку в фоне; результат — во вкладки. Возвращает операцию.

    Папка Extras тайтла (из настроек медиатеки) в список не попадает: там заставки без
    титров и прежние версии, а не серии."""
    extras = metaconf.load_settings().extras_folder

    def work(job):
        job.progress(0, 0, "список файлов…")
        try:
            return core.scan_folder(
                folder, recursive, stop=job.cancelled, skip=extras,
                progress=lambda i, total, p: job.progress(i, total, f"{i}/{total}: {Path(p).name}"))
        except Exception:
            st.summary = "Ошибка сканирования."
            raise

    def done(job, files):
        if job.cancelled():
            # Частичный список не показываем — остаётся прежнее состояние.
            st.summary = "Сканирование отменено."
            st.log.add("Сканирование отменено.")
            job.summary = st.summary
            return
        msg, warn = scan_report(files, Path(folder), recursive, extras)
        st.summary = msg
        st.summary_alert = msg if warn else ""
        st.log.add(msg)
        job.summary = msg
        st.scanned_path = folder
        st.apply_scan(files, rescan, path=folder)

    # Скан читают «Дорожки» и «EDL» — на них и виден его итог.
    return st.jobs.start(title, work, on_done=done, tabs=("tracks", "edl"))


@bp.post("/api/scan")
def scan():
    st = state()
    st.jobs.ensure_idle()
    data = replies.body()
    folder = str(data.get("path") or st.path).strip()
    # Путь может указывать и на одиночный файл фильма — его выбирают
    # кнопкой «Файл…», и дорожки в нём настраиваются так же, как в сериале.
    if not folder or not Path(folder).exists():
        raise UserError("Нет такой папки", "Укажите существующую папку или файл.")
    recursive = bool(data.get("recursive", st.recursive))
    with st.choosing:
        # Две страницы могут запустить сканирование разом: папку меняет только та, чья
        # операция начнётся, — вторая получит отказ до этого.
        st.jobs.ensure_idle()
        return _scan(st, folder, recursive)


def _scan(st, folder: str, recursive: bool):
    st.set_path(folder, recursive)
    remember_path(folder)
    # Нажатие «Сканировать» — тоже подтверждение выбора папки: вкладка
    # «Медиатека» подставляет по ней название, если его ещё нет.
    for tab in st.tabs.values():
        hook = getattr(tab, "on_scan_requested", None)
        if hook is not None:
            hook(folder)
    try:
        core.find_tools()
    except FileNotFoundError as e:
        raise UserError("MKVToolNix не найден", str(e))
    st.summary = "Сканирование…"
    st.log.add(f"Сканирование: {folder} (рекурсивно: {'да' if recursive else 'нет'})")
    job = start_scan(st, folder, recursive)
    return jsonify({"job": job.to_dict()})
