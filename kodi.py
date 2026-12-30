"""Kodi: обновить медиатеку после раскладки — клиент JSON-RPC и настройки. Когда и что
отправлять, решает очередь `kodisync.py` (Kodi нельзя дёргать, пока он сканирует).

Kodi принимает команды по сети (JSON-RPC; в Kodi: «Настройки» → «Службы» →
«Управление» → «Разрешить удалённое управление по HTTP»). `VideoLibrary.Scan` с
папкой сканирует только её — быстро и в тот момент, когда файлы уже на местах.

Kodi видит медиатеку по своему пути — обычно `smb://nas/share/media/tv/`, — а
программа по своему. Соответствие находится само: по общему хвосту путей
источников Kodi (`Files.GetSources`) и корней библиотеки. Не нашлось —
сканируется вся медиатека.

Только stdlib.
"""
from __future__ import annotations

import base64
import json
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path

import paths

_SETTINGS_NAME = "kodi_settings.json"
TIMEOUT = 10


class KodiError(RuntimeError):
    """Kodi недоступен или отказал."""


class KodiOffline(KodiError):
    """Kodi не отвечает — обычно просто выключена приставка."""


@dataclass
class Settings:
    url: str = ""              # http://192.168.1.20:8080
    username: str = "kodi"
    password: str = ""
    # Удалили фильм в Kodi (он стирает только видео) — убрать и его папку (`kodisync`).
    remove_folders: bool = False

    def configured(self) -> bool:
        return bool(self.url.strip())


def load_settings() -> Settings:
    d = paths.read_json(paths.settings_path(_SETTINGS_NAME))
    if isinstance(d, dict):
        try:
            base = Settings()
            return Settings(url=str(d.get("url", "")),
                            username=str(d.get("username", base.username)),
                            password=str(d.get("password", "")),
                            remove_folders=bool(d.get("remove_folders", base.remove_folders)))
        except Exception:  # noqa: BLE001 — поле неожиданного типа: значения по умолчанию
            pass
    return Settings()


def save_settings(s: Settings) -> None:
    paths.write_json(paths.settings_path(_SETTINGS_NAME), asdict(s))


class Client:
    def __init__(self, url: str, username: str = "", password: str = "", timeout: int = TIMEOUT):
        base = url.strip().rstrip("/")
        if base and "://" not in base:
            base = "http://" + base
        self.base = base
        self.username = username
        self.password = password
        self.timeout = timeout

    def rpc(self, method: str, **params):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        headers = {"Content-Type": "application/json"}
        if self.username or self.password:
            token = base64.b64encode(f"{self.username}:{self.password}".encode()).decode()
            headers["Authorization"] = f"Basic {token}"
        req = urllib.request.Request(f"{self.base}/jsonrpc", data=body.encode(), headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                data = json.loads(r.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            if e.code == 401:
                raise KodiError("Kodi: неверный логин или пароль.") from e
            raise KodiError(f"Kodi ответил HTTP {e.code}") from e
        except (urllib.error.URLError, OSError) as e:
            raise KodiOffline(f"Kodi недоступен ({self.base}): {getattr(e, 'reason', e)}") from e
        except ValueError as e:
            raise KodiError("Kodi: битый ответ") from e
        if "error" in data:
            raise KodiError(f"Kodi: {data['error'].get('message', 'ошибка')}")
        return data.get("result")

    def version(self) -> str:
        v = (self.rpc("Application.GetProperties", properties=["version"]) or {}).get("version", {})
        return f"{v.get('major', '?')}.{v.get('minor', '?')}"

    def sources(self) -> list[str]:
        result = self.rpc("Files.GetSources", media="video") or {}
        return [str(s.get("file", "")) for s in result.get("sources", []) if s.get("file")]

    def scan(self, directory: str = "") -> None:
        """Скан папки (или всей медиатеки). ⚠ Kodi уже сканирует — этот вызов его
        скан обрывает, а свой не начинает: сначала `busy()` (см. `kodisync`)."""
        if directory:
            self.rpc("VideoLibrary.Scan", directory=directory, showdialogs=False)
        else:
            self.rpc("VideoLibrary.Scan", showdialogs=False)

    def clean(self, directory: str = "") -> None:
        """Убрать из медиатеки записи о пропавших файлах — в папке или во всей."""
        if directory:
            self.rpc("VideoLibrary.Clean", directory=directory, showdialogs=False)
        else:
            self.rpc("VideoLibrary.Clean", showdialogs=False)

    def remove_missing(self, directory: str, exists) -> int:
        """Убрать из медиатеки серии и фильмы из папки `directory` (путь Kodi), файлов
        которых больше нет: `exists(путь Kodi)` → False. `VideoLibrary.Clean` с папкой Kodi
        22 для папки, которой больше нет, не делает ничего (папка раздачи после раскладки:
        Kodi успел её просканировать) — серии оставались в Kodi вторыми копиями. Запись,
        которую убрать не вышло, пропускается. → сколько убрано."""
        removed = 0
        rule = {"field": "path", "operator": "startswith", "value": directory}
        for get, key, id_name, remove in (
                ("VideoLibrary.GetEpisodes", "episodes", "episodeid", "VideoLibrary.RemoveEpisode"),
                ("VideoLibrary.GetMovies", "movies", "movieid", "VideoLibrary.RemoveMovie")):
            for item in (self.rpc(get, properties=["file"], filter=rule) or {}).get(key) or []:
                if exists(str(item.get("file", ""))):
                    continue
                try:
                    self.rpc(remove, **{id_name: item[id_name]})
                except KodiError:
                    continue
                removed += 1
        return removed

    def set_collection(self, directory: str, name: str) -> int:
        """Коллекция фильмов из папки `directory` (путь Kodi) — в самой базе Kodi: фильм на
        прежнем месте он заново не читает, что бы ни поменялось в movie.nfo. Пустое имя —
        убрать из коллекции. Фильм, который Kodi править отказался, пропускается: очередь
        из-за него не встанет. → скольким записано."""
        rule = {"field": "path", "operator": "startswith", "value": directory}
        movies = (self.rpc("VideoLibrary.GetMovies", properties=["set"], filter=rule) or {}).get("movies")
        done = 0
        for m in movies or []:
            if str(m.get("set") or "") == name:
                continue
            try:
                self.rpc("VideoLibrary.SetMovieDetails", movieid=m["movieid"], set=name)
            except KodiOffline:
                raise
            except KodiError:
                continue
            done += 1
        return done

    def set_collection_art(self, folder_name: str, art: dict[str, str]) -> bool:
        """Картинки коллекции — в базу Kodi: `art` — {"poster": путь Kodi, …}. Сам он берёт
        их из своей папки только когда коллекция появляется, а если адрес папки в его
        настройках устарел — не найдёт вовсе. Запомненная под этим путём картинка (кэш)
        сбрасывается: файл под прежним именем мог смениться. `folder_name` — имя подпапки
        (`legal_name`). → False — такой коллекции в Kodi нет."""
        sets = (self.rpc("VideoLibrary.GetMovieSets", properties=["title"]) or {}).get("sets") or []
        found = next((s for s in sets if legal_name(str(s.get("title") or "")) == folder_name), None)
        if found is None:
            return False
        for url in art.values():
            rule = {"field": "url", "operator": "is", "value": url}
            for t in (self.rpc("Textures.GetTextures", filter=rule) or {}).get("textures") or []:
                self.rpc("Textures.RemoveTexture", textureid=t["textureid"])
        self.rpc("VideoLibrary.SetMovieSetDetails", setid=found["setid"], art=art)
        return True

    def busy(self) -> bool:
        """Kodi сканирует или чистит медиатеку (`Library.IsScanningVideo`)."""
        result = self.rpc("XBMC.GetInfoBooleans", booleans=["Library.IsScanningVideo"]) or {}
        return bool(result.get("Library.IsScanningVideo"))


def _segments(path: str) -> list[str]:
    return [p for p in path.replace("\\", "/").split("/") if p]


@dataclass(frozen=True)
class PathMap:
    """Префикс пути у программы ↔ тот же префикс у Kodi (`smb://nas/share/`)."""
    local: str
    remote: str

    def to_kodi(self, local_path) -> str | None:
        parts, prefix = Path(local_path).parts, Path(self.local).parts
        if parts[:len(prefix)] != prefix:
            return None
        rest = "/".join(parts[len(prefix):])
        return self.remote.rstrip("/") + "/" + (rest + "/" if rest else "")

    def to_local(self, kodi_path: str) -> Path | None:
        """Путь Kodi (`smb://nas/share/media/tv/Show/S01E01.mkv`) → путь программы; не
        под этим префиксом — None."""
        head = self.remote.rstrip("/") + "/"
        if not kodi_path.startswith(head):
            return None
        return Path(self.local).joinpath(*_segments(kodi_path[len(head):]))


def detect_map(sources, local_roots) -> PathMap | None:
    """По общему хвосту: `smb://nas/share/media/tv/` и `/media/disk1/share/media/tv`
    дают `/media/disk1/share` ↔ `smb://nas/share/`."""
    best, best_len = None, 0
    for source in sources:
        src = _segments(source.split("://", 1)[-1])
        scheme = source.split("://", 1)[0] + "://" if "://" in source else "/"
        for local in local_roots:
            loc = Path(local)
            lp = list(loc.parts[1:])
            n = 0
            while n < len(src) and n < len(lp) and src[-1 - n].casefold() == lp[-1 - n].casefold():
                n += 1
            if n > best_len:
                best_len = n
                remote_head = src[:len(src) - n]
                remote = scheme + "/".join(remote_head) + ("/" if remote_head else "")
                best = PathMap(str(loc.parents[n - 1]), remote)
    return best


def legal_name(name: str) -> str:
    """Имя подпапки коллекции в папке картинок коллекций — как его ищет Kodi
    (`CUtil::MakeLegalFileName`, LEGAL_WIN32_COMPAT): недопустимые в Windows символы
    — «_», точки и пробелы в конце обрезаны. «Code Geass: Lelouch of the Rebellion
    Collection» → «Code Geass_ Lelouch of the Rebellion Collection»."""
    for ch in '/\\?:*"<>|':
        name = name.replace(ch, "_")
    return name.rstrip(". ")


def sets_folder(settings: Settings, library_roots) -> Path | None:
    """Папка картинок коллекций в Kodi («Movie set information folder», настройки
    видео) — путем программы. Не задана в Kodi, не ложится на корни медиатеки или Kodi
    не отвечает (приставка выключена) — None."""
    if not settings.configured():
        return None
    client = Client(settings.url, settings.username, settings.password)
    try:
        value = str((client.rpc("Settings.GetSettingValue",
                                setting="videolibrary.moviesetsfolder") or {}).get("value") or "")
        pmap = detect_map(client.sources(), library_roots) if value else None
    except KodiError:
        return None
    return pmap.to_local(value) if pmap is not None else None


def check(settings: Settings, library_roots) -> str:
    client = Client(settings.url, settings.username, settings.password)
    version = client.version()
    pmap = detect_map(client.sources(), library_roots)
    where = (f"пути «{pmap.local}» ↔ «{pmap.remote}»" if pmap
             else "источники Kodi не совпали с корнями - будет сканироваться вся медиатека")
    return f"Kodi {version}, {where}."
