# CLAUDE.md — media-toolkit

Подготовка медиатеки Kodi: метаданные и картинки с TMDb/Fanart.tv, раскладка папок и
имён файлов, аудио/субтитры по умолчанию в MKV (`mkvpropedit`), удаление лишних озвучек
(`mkvmerge`, без перекодирования), русские субтитры
(subliminal/OpenSubtitles), `.edl` для пропуска заставок. Python, интерфейс —
веб-страница (Flask + HTML/CSS + Alpine.js, без сборки).
Для пользователя — [README.md](README.md), подробности по вкладкам и устройству —
[docs/](docs/). Раньше жил в приватном репо `toolbox` (ещё раньше — `mkv-default-tracks`);
история перенесена.

**Репозиторий публичный** (лицензия MIT) — всё, что коммитится, видят все.

## Личные заметки — `notes/`, не в этот репозиторий

`notes/` — отдельный **приватный** репозиторий `BaldPanther/media-toolkit-notes`,
склонированный внутрь этой папки и исключённый `.gitignore`. Там TODO, планы,
EDL-заметки, разборы конкретных сериалов — всё личное и рабочее.

- В публичный репозиторий — только то, что нужно пользователю или разработчику:
  README, инструкции, код, тесты, этот файл.
- Заметки коммитятся в `notes/` отдельно (`git -C notes commit …`, `git -C notes push`).
- Нет `notes/` (свежий клон) — `git clone https://github.com/BaldPanther/media-toolkit-notes.git notes`.

## Документация

- `README.md` — коротко и для пользователя: что решает, возможности, установка, первая
  настройка, как пользоваться по шагам. Подробности — в `docs/`: `setup.md` (ключи,
  где лежат настройки), `library.md`, `tracks.md`, `edl.md` (по вкладкам),
  `technical.md` (исходники, устройство, замеры, тесты, файлы проекта).
- Описывать **только текущее поведение**. «Раньше было так, теперь так», разборы
  прошлых багов, личная медиатека и её пути — в `notes/` или в коммит, не в документацию.
- Подписи кнопок и вкладок в инструкциях — дословно как в коде.

## Где запускается

Одна кодовая база — три способа запуска, логика и интерфейс общие:

- **Windows / macOS из исходников** — `python app.py`: сервер на `127.0.0.1:5800` и
  страница в браузере по умолчанию; ярлыки `make_shortcut.ps1` / `make_app.sh`.
- **Docker** — `python app.py --server` (слушает сеть), для ZimaOS и любого
  сервера: обработка идёт рядом с медиатекой, без копирования по Wi-Fi. Один образ, два
  compose-файла: `docker-compose.yaml` (обычный Docker, относительные пути) и
  `docker-compose.zimaos.yaml` (то же + метаданные `x-casaos` и пути ZimaOS
  `/DATA/AppData/…`, `/media`).
- **Сборки** — GitHub Actions по тегу: Windows и macOS через PyInstaller,
  Docker-образ в GHCR (`ghcr.io/baldpanther/media-toolkit`, amd64 + arm64). См. «Релиз».

Код держать кроссплатформенным: Windows-специфику закрывать `os.name == "nt"` /
`sys.platform == "win32"`, внешние бинарники искать через `shutil.which` (+ запасные
папки brew — см. `edl._TOOL_DIRS`), а не по зашитым путям. Linux (Docker) идёт по
тем же веткам, что и macOS.

## Docker-образ

База — `python:3.13-slim-trixie` (Debian 13) + `mkvtoolnix`, `ffmpeg`, `libchromaprint-tools`
из apt (`--no-install-recommends`). Запуск — `python /app/app.py --server` (веб-интерфейс,
порт 5800). `docker/entrypoint.sh` отдаёт `/config` пользователю `USER_ID:GROUP_ID` (по
умолчанию 1000) и через `setpriv` запускает программу от него; `USER_ID=0` — от root.

- Настройки — там же, где их держал прежний образ на `jlesage/baseimage-gui`:
  `HOME=/config`, `XDG_CONFIG_HOME=/config/xdg/config`, `XDG_CACHE_HOME=/config/xdg/cache`.
  **Эти пути не менять** — иначе после обновления пропадут введённые ключи и корни.
- `MEDIA_ROOT=/media` — окно выбора папки не выходит за медиатеку; `MT_SERVER=1` — режим
  сервера (слушать сеть, браузер не открывать, не выключаться самому).
- `LANG=C.UTF-8` задан явно: без локали mkvmerge не открывает файлы с кириллицей в имени.
- Пароль на вход — необязательная `WEB_PASSWORD`.
- Обновление на ZimaOS — вручную: «⋯» → Manage → Save (ZimaOS заново скачивает образ;
  своей проверки обновлений для Custom Install нет — проверено на 1.7.1). Форма
  Manage/Custom Install сама дописывает в compose лимит 1 CPU и 4 ГБ — для программы
  не страшно (обрезка — `-c copy`, детект декодирует только звук).
- В режиме сервера программа — процесс 1 контейнера: SIGTERM ловится сама
  (`web/server.py`), иначе `docker stop` ждёт таймаута и убивает.
- Тесты внутри образа (там другие версии ffmpeg/MKVToolNix, чем на маке):
  ```bash
  docker build -t media-toolkit:dev .
  docker run --rm --entrypoint sh -v "$PWD/tests:/app/tests:ro" media-toolkit:dev -c \
    'pip install -q pytest && cd /app && python -m pytest tests -q -p no:cacheprovider'
  ```

## Релиз

```bash
git tag v1.2.0 && git push origin v1.2.0
```
`.github/workflows/release.yml`: тесты → сборки Windows (zip), macOS arm64 (zip с .app),
Docker (теги `1.2.0`, `1.2`, `latest`) → GitHub Release с файлами. Ручной запуск
(`gh workflow run release`) — те же сборки без релиза, образ с тегом `dev`.
Тег с дефисом (`v1.2.0-rc.1`) — пробная версия: pre-release, образ без `latest`.
Compose-файлы тянут `:latest`: после релиза на ZimaOS — «⋯» → Manage → Save.

- Сборка — `packaging/media-toolkit.spec` (одна на обе ОС). Локально на маке:
  `pip install pyinstaller pillow -r requirements.txt && pyinstaller --noconfirm packaging/media-toolkit.spec`.
  Pillow нужен только сборщику — сделать `.icns` из PNG (без него BUNDLE падает).
- Каждая сборка проверяется `--selfcheck` (`selfcheck.py`): зависимости дёргаются
  по-настоящему, отчёт в файл. **Новая зависимость → добавить её проверку в
  `selfcheck.default_checks()`**, а модули, которые она грузит по имени, — в
  `hiddenimports`/`collect_all` спеки. Иначе сборка «зелёная», а кнопка падает.
- `fpcalc.exe` в Windows-сборку скачивается из релизов Chromaprint (`FPCALC_VERSION`
  в workflow); на macOS — из brew, как ffmpeg и MKVToolNix.
- К архивам прикладываются `LICENSE` и `packaging/THIRD-PARTY.txt` — при новой
  зависимости дописать её лицензию туда.

## Настройки пользователя

Лежат не в папке программы, а в каталоге ОС — см. `paths.py`
(`~/Library/Application Support/media-toolkit/`, `%APPDATA%\media-toolkit\`,
`$XDG_CONFIG_HOME/media-toolkit/`). Обновление программы их не трогает; в Docker
этот каталог выносится в volume `/config`.

- Читать и писать файлы настроек **только** через `paths.read_json` / `paths.write_json`:
  запись атомарная (оборванная не портит файл), права 0600, битый файл откладывается
  в `<имя>.bad-<время>`, а не затирается дефолтами при следующем сохранении.
- Каждое поле читается отдельно с дефолтом (`d.get(key, default)`) — новые поля
  добавлять так же, тогда старые файлы настроек читаются новой версией.
- **Поля не переименовывать** без переноса старого значения — иначе при обновлении
  оно молча потеряется (там ключи API и пароль OpenSubtitles).

## Стек

**Сервер** — Flask под `waitress` (`web/`), JSON API `/api/…`. Состояние (рабочая папка,
скан, тайтл, тайминги) хранит сервер, страница его только показывает. Длинные операции —
`web/jobs.py`: одна за раз, в потоке, с прогрессом и отменой; страница опрашивает
`/api/status` раз в секунду. Вопросы «Продолжить?» — ответом `{"ask": …}` и повтором
запроса с `answers` (`web/replies.py`). Внешние CLI (ffmpeg, mkvpropedit, fpcalc) — через
`subprocess`.

**Страница** — Jinja-шаблоны (`web/templates/`, по файлу на вкладку), свой CSS
(`web/static/css/app.css`), Alpine.js одним файлом в `web/static/vendor/` — **без сборки и
без Node.js**. Тёмная тема в духе ZimaOS, системный шрифт.

- **Единый набор компонентов:** цвета, размеры и отступы — только из CSS-переменных в
  начале `app.css`. У кнопок, полей и выпадающих списков одна высота (`--h`); кнопки
  отличаются только цветом (`btn-primary` / обычная / `btn-danger` / `btn-ghost`).
- **Синяя кнопка — следующий шаг.** На вкладках `btn-primary btn-next` ставится через
  `:class` по состоянию (геттеры `…Next` в JS вкладки: папка → «Сканировать» только для
  «Дорожек» и «EDL» → «Найти» → «Применить»), постоянно синие — только главное действие
  окна. Обычная кнопка — в синей рамке, выключенная — серая без синего. Выбранный
  фильтр — `btn-chip`: невыбранный серый, выбранный (`btn-on`) — синяя подложка, рамка и
  галочка; выбранное в `.seg` — такая же подложка. `btn-ghost` с
  текстом — ссылка (синий текст), с `btn-danger` — красный текст (убрать, отвязать).
- **Статусы (`badge`) одной схемой на всех вкладках:** `ok` зелёный — уже в порядке,
  делать нечего («уже верно», «есть», «разложено»); `accent` синий — изменится;
  `warn` жёлтый — обратить внимание; `danger` красный — ошибка, конфликт; без класса
  серый — не трогаем. Одно и то же состояние на разных вкладках — одним словом.
- Подписи кнопок и вкладок — по-русски; при правке менять и в `docs/` (дословно).
- ⚠ Alpine снимает атрибут у `:disabled` только при `false`/`null`/`undefined`: число `0`
  кнопку **выключает**. В `:disabled` — только булевы выражения (`… .length > 0`).
- ⚠ Шаблоны Flask кэширует: после правки `web/templates/` сервер разработки перезапускать
  (стили и скрипты подхватываются и так).
- Проверка вида — Playwright с установленным браузером (только для разработки, в
  `requirements.txt` не входит): `chromium.launch(executable_path=…)`.

Иконки: `assets/app-icon.png` (1254 px, **прозрачные углы**) — из неё `assets/app-icon-256.png`
(иконка в ZimaOS, по ссылке из `x-casaos`), `web/static/icons/icon-64.png` и `icon-192.png`
(значок вкладки), `.icns` для macOS (`make_app.sh`, спека). `assets/app-icon.ico` — Windows,
кадры 16–256. `assets/app-icon-source.png` — исходник на белом фоне, в сборки не идёт:
углы у него белые (скругление — окружность, центр 214,7 px от края, радиус 215,2 px).

## Тесты

```bash
python -m pytest tests/ -q
```
Окружения разные по системам: `.venv` — на маке, `.venv-win` — на Windows
(`.venv-win/Scripts/python -m pytest tests -q`; создать — `python -m venv .venv-win` и
`pip install -r requirements.txt pytest`). Пакеты одного в другом не работают (numpy).
Не трогают реальные MKV и не ходят в сеть (кроме `test_trim.py`, который сам собирает
маленький MKV, если есть ffmpeg и mkvmerge). API веб-интерфейса — `tests/test_web_*.py`
через тестовый клиент Flask; настройки в них подменяются на временную папку
(`paths.config_dir`), настоящие не трогаются.

## Git
- Commit format: `<type>: <description>` (`fix`/`add`/`update`/`refactor`/`docs`).
- **Коммитить по ходу работы**, не копить: закончил осмысленный кусок — закоммитил.
  Дерево после каждого коммита рабочее, тесты зелёные.
- Работаем прямо в `main`.
