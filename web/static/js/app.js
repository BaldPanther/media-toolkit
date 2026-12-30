// Каркас страницы: меню, шапка тайтла, нижняя панель, настройки.
"use strict";

document.addEventListener("alpine:init", () => {
  Alpine.data("app", () => ({
    tab: "library",
    logOpen: false,
    pathInput: "",
    pathFocused: false,
    stopped: false,

    tabsList: [
      { id: "library", label: "Медиатека", icon: "i-library" },
      { id: "sets", label: "Коллекции", icon: "i-layers" },
      { id: "tracks", label: "Дорожки и субтитры", icon: "i-subtitles" },
      { id: "edl", label: "Пропуск заставок (EDL)", icon: "i-play" },
      { id: "torrents", label: "Торренты", icon: "i-download" },
    ],
    // Подразделы «Торрентов» — подпунктами меню (какой открыт — $store.nav).
    torrentViews: [
      { id: "search", label: "Поиск" },
      { id: "watch", label: "Слежение" },
      { id: "auto", label: "Автоматика" },
    ],

    init() {
      // Папку сканируем сами, как только она нужна: на «Дорожках» и «EDL» без этого
      // делать нечего. Один раз на папку — не вышло или отменили, дальше только
      // вручную («Сканировать» в шапке), без зацикливания.
      let autoScanned = "";
      Alpine.effect(() => {
        const app = this.$store.app, ws = app.workspace;
        const need = ["tracks", "edl"].includes(this.tab) && app.loaded && !app.busy
          && !this.pathFocused && !!ws.path && ws.path !== ws.scanned_path;
        if (!need) return;
        const key = ws.path + "|" + ws.recursive;
        if (autoScanned === key) return;
        autoScanned = key;
        // Путь — тот, что уже выбран на сервере, а не из поля на странице: поле
        // обновляется позже, и сканирование ушло бы на прежнюю папку, вернув её.
        this.scan(ws.path, true);
      });

      const fromHash = location.hash.slice(1);
      const saved = this.load("tab");
      this.tab = this.tabsList.some((t) => t.id === fromHash) ? fromHash
        : this.tabsList.some((t) => t.id === saved) ? saved : "library";
      this.logOpen = this.load("logOpen") === "1";
      window.addEventListener("hashchange", () => {
        const id = location.hash.slice(1);
        if (this.tabsList.some((t) => t.id === id)) this.tab = id;
      });
      // Путь с сервера подставляется в поле, пока его не правят руками.
      this.$watch("$store.app.workspace.path", (p) => { if (!this.pathFocused) this.pathInput = p; });
      this.$store.app.start().then(() => { this.pathInput = this.$store.app.workspace.path; });
    },

    load(key) { try { return localStorage.getItem("mt." + key); } catch (e) { return null; } },
    save(key, value) { try { localStorage.setItem("mt." + key, value); } catch (e) { /* ничего */ } },

    setTab(id) {
      this.tab = id;
      this.save("tab", id);
      history.replaceState(null, "", "#" + id);
    },
    toggleLog() {
      this.logOpen = !this.logOpen;
      this.save("logOpen", this.logOpen ? "1" : "0");
      if (this.logOpen) this.$nextTick(() => this.scrollLog(true));
    },
    scrollLog(force = false) {
      const el = this.$refs.log;
      if (!el) return;
      const nearBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 60;
      if (force || nearBottom) el.scrollTop = el.scrollHeight;
    },

    // -------------------------------------------------------- папка --
    // Разделы про всю медиатеку, а не про выбранную папку: шапки тайтла на них нет.
    get wide() { return ["sets", "torrents"].includes(this.tab); },
    // Следующий шаг (синяя кнопка): папка нужна всем вкладкам, кроме них;
    // сканирование — только «Дорожкам» и «EDL» («Медиатека» смотрит на имена файлов).
    get folderNext() {
      return !this.pathInput.trim() && !this.wide;
    },
    get scanned() {
      const ws = this.$store.app.workspace;
      return !!ws.path && ws.path === ws.scanned_path;
    },
    get scanNext() {
      return ["tracks", "edl"].includes(this.tab) && !!this.$store.app.workspace.path && !this.scanned;
    },

    // Шапка: название тайтла (выбран на «Медиатеке») или имя папки; у папки сезона —
    // вместе с папкой сериала.
    get ctxTitle() {
      const ws = this.$store.app.workspace;
      if (!ws.path) return "Папка не выбрана";
      const hit = (this.$store.app.tabs.library || {}).hit;
      if (hit && hit.label) return hit.label;
      const parts = ws.path.replace(/[\\/]+$/, "").split(/[\\/]/);
      const name = parts.pop() || ws.path;
      return /^(season|сезон|specials)\b/i.test(name) && parts.length ? `${parts.pop()} / ${name}` : name;
    },
    // Постер в шапке: тот, что уже лежит в папке тайтла (виден сразу, до «Найти»);
    // в папке нет — постер найденного тайтла.
    get ctxPoster() {
      const lib = this.$store.app.tabs.library || {};
      return lib.local_poster || (lib.hit && lib.hit.poster) || "";
    },
    get pendingCount() { return ((this.$store.app.tabs.library || {}).pending || []).length; },
    // Счётчики у подпунктов «Торрентов»: сколько тайтлов в слежении, сколько раздач
    // ждут ответа, куда их разложить.
    torrentCount(view) {
      const t = this.$store.app.tabs.torrents || {};
      if (view === "watch") return (t.watch || []).length;
      if (view === "auto") return (t.items || []).filter((i) => i.status === "ask").length;
      return 0;
    },

    // Подсказка «Дальше» до того, как слово берёт вкладка: нет папки или она не
    // просканирована (сканирование стартует само — сюда доходит, если оно не вышло).
    get baseHint() {
      if (this.wide) return "";
      if (!this.$store.app.workspace.path) {
        return nextHint("выберите папку сериала или фильма - «Выбрать папку…» вверху.",
          this.tab === "library" ? "Или «Что не обработано…»: программа сама найдёт, что ещё не разложено." : "");
      }
      if (this.scanNext) return nextHint("просканируйте папку - «Сканировать» в шапке.");
      return "";
    },
    // Где мы: вкладка, а у «Торрентов» — и подраздел (поиск раздач — не про «Слежение»).
    get place() {
      return this.tab === "torrents" ? "torrents." + this.$store.nav.torrents : this.tab;
    },
    // Последняя операция — только если она шла здесь (last.tabs — где её запустили;
    // пусто — общая): итог «Найти» с «Медиатеки» на «Слежении» ни о чём не говорит.
    get lastHere() {
      const last = this.$store.app.status.last;
      if (!last) return null;
      const tabs = last.tabs || [];
      return !tabs.length || tabs.includes(this.tab) || tabs.includes(this.place) ? last : null;
    },
    get lastStatus() {
      const last = this.lastHere;
      return last ? last.status : "";
    },
    // Итог последней операции — сводка сканирования, на которую надо обратить внимание
    // (видео не MKV): зелёная галочка рядом с ней была бы неправдой.
    get lastWarn() {
      const ws = this.$store.app.workspace, last = this.lastHere;
      return !!ws.summary_warn && !!last && last.summary === ws.summary;
    },

    // picked — выбрали в «Выбрать папку…»/«Файл…»: даже ту же папку — это «вот этот тайтл»,
    // и «Торренты» снова подставляют его название (событие folder-picked).
    async commitPath(picked = false) {
      this.pathFocused = false;
      const ws = this.$store.app.workspace;
      const same = this.pathInput.trim() === ws.path;
      if (same && !picked) return;
      if (this.$store.app.busy) { this.pathInput = ws.path; return; }
      if (!same) await api.post("/api/path", { path: this.pathInput.trim() });
      await this.$store.app.loadState();
      window.dispatchEvent(new CustomEvent("folder-picked"));
    },
    // Окно открывается на списке тайтлов, где лежит текущая папка (она там подсвечена),
    // а не внутри неё: обычно выбирают соседний тайтл, а не подпапку этого.
    async browseFolder() {
      const p = await this.$store.browser.open(
        { start: this.pathInput || this.$store.app.workspace.path, around: true });
      if (p) { this.pathInput = p; await this.commitPath(true); }
    },
    async browseFile() {
      const p = await this.$store.browser.open({ start: this.pathInput, files: true });
      if (p) { this.pathInput = p; await this.commitPath(true); }
    },
    async setRecursive(value) {
      await api.post("/api/path", { path: this.$store.app.workspace.path, recursive: value });
      this.$store.app.pollSoon();
    },
    // Без аргумента — по кнопке: сканируется то, что в поле пути (его могли только
    // что вписать). С аргументом — автоматически, ровно эту папку; auto — без окна
    // «Идёт операция»: папку уже сканирует другая открытая страница (обе начали
    // разом), результат придёт и сюда.
    async scan(path, auto = false) {
      const ws = this.$store.app.workspace;
      const target = typeof path === "string" ? path : (this.pathInput.trim() || ws.path);
      await api.post("/api/scan", { path: target, recursive: ws.recursive }, { quietBusy: auto });
    },

    // ------------------------------------------------------ операции --
    async cancel() {
      await api.post("/api/cancel");
      this.$store.app.pollSoon();
    },
    async shutdown() {
      const ok = await this.$store.ui.confirm("Выключить программу?",
        "Сервер остановится, страница перестанет отвечать. Запустить снова - ярлыком программы.",
        "Выключить", true);
      if (!ok) return;
      const res = await api.post("/api/shutdown");
      if (res) this.stopped = true;
    },
    async logout() {
      await fetch("/api/logout", { method: "POST" });
      location.href = "/login";
    },

    // Подпись в нижней панели: что идёт сейчас или чем кончилась последняя операция
    // этой вкладки (lastHere).
    dockText() {
      const st = this.$store.app.status;
      if (st.job) {
        const j = st.job;
        return `<b>${esc(j.title)}</b>${j.text ? " · " + esc(j.text) : ""}${j.cancelling ? " · отменяю…" : ""}`;
      }
      const last = this.lastHere;
      if (!last) return "";
      if (last.summary) return esc(last.summary);
      if (last.status === "failed") return esc(`${last.title}: ${shortError(last.error)}`);
      return esc(last.title + (last.status === "cancelled" ? " - отменено" : " - готово"));
    },
    progressWidth() {
      const j = this.$store.app.status.job;
      if (!j || !j.maximum) return "0%";
      return `${Math.min(100, (100 * j.value) / j.maximum).toFixed(1)}%`;
    },
  }));

  // --------------------------------------------------------- настройки --
  Alpine.data("settings", () => ({
    visible: false,
    section: "keys",
    data: null,
    saving: false,
    showPass: false,
    showQbitPass: false,
    showKodiPass: false,
    checking: false,
    qbitResult: null,
    tgResult: null,
    kodiResult: null,
    artPick: "",
    sections: [
      { id: "keys", label: "Ключи API", icon: "i-key" },
      { id: "subs", label: "OpenSubtitles", icon: "i-subtitles" },
      { id: "lang", label: "Языки и имена", icon: "i-globe" },
      { id: "art", label: "Картинки", icon: "i-image" },
      { id: "qbit", label: "qBittorrent", icon: "i-download" },
      { id: "telegram", label: "Telegram", icon: "i-send" },
      { id: "kodi", label: "Kodi", icon: "i-tv" },
      { id: "search", label: "Поиск", icon: "i-search" },
      { id: "roots", label: "Корни библиотеки", icon: "i-library" },
    ],

    async open(section) {
      const data = await api.get("/api/settings");
      if (!data) return;
      this.data = data;
      this.section = section || "keys";
      this.showPass = false;
      this.showQbitPass = false;
      this.showKodiPass = false;
      this.qbitResult = this.tgResult = this.kodiResult = null;
      this.artPick = "";
      this.visible = true;
    },

    // Проверки — по тому, что сейчас в форме: сохранять для этого не нужно.
    async check(field, url, body) {
      this.checking = true;
      this[field] = { ok: true, text: "проверка…" };
      try {
        const roots = [...this.data.meta.tv_roots, ...this.data.meta.movies_roots];
        this[field] = await api.post(url, { ...body, roots });
      } finally {
        this.checking = false;
      }
    },
    qbitCheck() { return this.check("qbitResult", "/api/qbit/check", { qbit: this.data.qbit }); },
    tgCheck() { return this.check("tgResult", "/api/telegram/check", { telegram: this.data.telegram }); },
    tgTest() { return this.check("tgResult", "/api/telegram/test", {}); },
    kodiCheck() { return this.check("kodiResult", "/api/kodi/check", { kodi: this.data.kodi }); },
    close() { this.visible = false; },

    // Сохранённые пароли и ключи сервер не присылает - вместо них точки. Любая правка поля
    // точки убирает: дописали в конец - останется набранное, стёрли одну - поле пустое.
    isSaved(value) { return String(value || "").includes("•"); },
    typed(event) {
      const el = event.target;
      if (this.isSaved(el.value)) el.value = el.value.replaceAll("•", "");
      return el.value;
    },

    artLabel(code) {
      const labels = this.data.choices.art_languages;
      return code in labels ? labels[code] : code;
    },
    artAvailable() {
      const have = new Set(this.data.meta.art_languages);
      return Object.entries(this.data.choices.art_languages).filter(([code]) => !have.has(code));
    },
    // Выбор в списке «Добавить…» — сразу в конец приоритета; список сбрасывается.
    artAdd(event) {
      const code = event.target.value;
      event.target.value = "__none__";
      if (code === "__none__") return;
      const list = this.data.meta.art_languages;
      if (!list.includes(code)) list.push(code);
    },
    // Любой код ISO 639-1, которого нет в списке (например «pl»).
    artAddCode() {
      const code = this.artPick.trim().toLowerCase();
      this.artPick = "";
      if (!/^[a-z]{2}$/.test(code)) return;
      const list = this.data.meta.art_languages;
      if (!list.includes(code)) list.push(code);
    },
    artMove(i, d) {
      const list = this.data.meta.art_languages;
      const j = i + d;
      if (j < 0 || j >= list.length) return;
      [list[i], list[j]] = [list[j], list[i]];
    },
    artRemove(i) { this.data.meta.art_languages.splice(i, 1); },

    async addRoot(kind) {
      const list = this.data.meta[kind];
      const p = await this.$store.browser.open({
        start: list[list.length - 1] || "",
        title: kind === "movies_roots" ? "Папка с фильмами" : "Папка с сериалами",
      });
      if (p && !list.includes(p)) list.push(p);
    },
    removeRoot(kind, i) { this.data.meta[kind].splice(i, 1); },
    async pickSetsFolder() {
      const roots = this.data.meta.movies_roots;
      const p = await this.$store.browser.open({
        start: this.data.meta.sets_folder || roots[roots.length - 1] || "",
        title: "Папка картинок коллекций",
      });
      if (p) this.data.meta.sets_folder = p;
    },

    async save() {
      this.saving = true;
      try {
        const res = await api.post("/api/settings",
          { meta: this.data.meta, subs: this.data.subs, qbit: this.data.qbit,
            telegram: { token: this.data.telegram.token }, kodi: this.data.kodi,
            search: { voices: this.data.search.voices, jacred_key: this.data.search.jacred_key,
                      sources_on: Object.fromEntries(this.data.search.sources.map((s) => [s.url, s.on])) } });
        if (res) {
          this.visible = false;
          this.$store.ui.toast("Настройки сохранены");
        }
      } finally {
        this.saving = false;
      }
    },
  }));
});

