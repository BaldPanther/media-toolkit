// Вкладка «Медиатека».
"use strict";

document.addEventListener("alpine:init", () => {
  Alpine.data("libraryTab", () => ({
    q: "",
    y: "",
    typing: false,
    // Окна вкладки.
    hitsOpen: false,
    hitIndex: 0,
    art: null,            // {title, kind, items} — сетка выбора картинки
    artFilter: "all",
    artLocalSize: "",     // размер лежащей в папке картинки («2000×3000») — узнаёт браузер
    pendingOpen: false,
    pendingSel: "",
    episode: null,        // {index, name, season, episode}

    editing: false,       // «Что это» развёрнуто, хотя тайтл уже выбран («Изменить…»)
    showSame: false,      // показывать в плане и строки «уже верно»

    get t() { return this.$store.app.tabs.library || {}; },
    get busy() { return this.$store.app.busy; },
    // Следующий шаг (синяя кнопка): папка выбрана — «Найти», тайтл выбран и в плане
    // есть изменения — «Применить».
    get findNext() { return !!this.$store.app.workspace.path && !this.t.hit; },
    get applyNext() { return !!this.t.can_apply && this.changed.length > 0; },
    // В папке уже лежат картинки — показываем их и до «Найти».
    get hasLocalArt() { return (this.t.art || []).some((c) => c.local); },
    // Тайтл выбран — «Что это» одной строкой, пока не нажали «Изменить…».
    get collapsed() { return !!this.t.hit && !this.editing; },
    // План: в таблице по умолчанию только то, что изменится; «уже верно» свёрнуто.
    get rows() { return this.t.rows || []; },
    get changed() { return this.rows.filter((r) => r.kind !== "nochange"); },
    get same() { return this.rows.filter((r) => r.kind === "nochange"); },
    get shown() { return this.showSame ? this.rows : this.changed; },
    // Номер шага в кружке: пройден (зелёный), текущий (синий), ещё впереди (серый).
    step(n) {
      if (!this.t.hit) return n === 1 && this.$store.app.workspace.path ? "cur" : "";
      return n === 3 && this.changed.length > 0 ? "cur" : "done";
    },
    // Подсказка в нижней панели (папку до этого просит каркас — app.baseHint).
    get hint() {
      if (!this.t.hit) return nextHint("проверьте название и нажмите «Найти».");
      if (this.changed.length > 0) {
        return nextHint("проверьте план и нажмите «Применить».", "На диске пока ничего не менялось.");
      }
      return this.rows.length ? '<span class="ok-text">Всё уже в порядке - менять нечего.</span>' : "";
    },

    init() {
      // Название и год подставляет сервер (из имени папки) — показываем их,
      // пока поле не правят руками.
      this.$watch("t.query", (v) => { if (!this.typing) this.q = v || ""; });
      this.$watch("t.year", (v) => { if (!this.typing) this.y = v || ""; });
    },

    async form(extra = {}) {
      await api.post("/api/library/form", { query: this.q, year: this.y, ...extra });
      this.$store.app.loadState();
    },
    async setKind(kind) { await this.form({ kind }); },

    // ------------------------------------------------------------ поиск --
    async find() {
      this.typing = false;
      const res = await api.post("/api/library/find",
        { kind: this.t.kind_choice, query: this.q, year: this.y });
      if (!res) return;
      const last = await this.$store.app.waitJob(res.job);
      await this.$store.app.loadState();
      if (!last || last.status !== "done") return;
      if (!this.t.hits.length) {
        await this.$store.ui.info("Не найдено",
          "TMDb ничего не вернул.\nПоправьте название или вставьте IMDb-ID вида tt6263850.");
      } else if (this.t.hits.length > 1) {
        this.openHits();
      } else {
        this.editing = false;
      }
    },
    openHits() { this.hitIndex = 0; this.hitsOpen = true; },
    async pickHit(i) {
      this.hitsOpen = false;
      this.editing = false;
      await api.post("/api/library/select", { index: i });
    },
    async guess() {
      this.typing = false;
      await api.post("/api/library/guess");
      await this.$store.app.loadState();
      this.q = this.t.query; this.y = this.t.year;
    },

    // ---------------------------------------------- язык и картинки --
    async nameLanguage(choice) {
      await api.post("/api/library/name_language", { choice });
      this.$store.app.loadState();
    },
    async setCollection(on) {
      await api.post("/api/library/collection", { on });
      this.$store.app.loadState();
    },
    async artLanguage(choice) {
      await api.post("/api/library/art_language", { choice });
      this.$store.app.loadState();
    },
    async setSeason(season) {
      await api.post("/api/library/season", { season });
      this.$store.app.loadState();
    },
    async openArt(kind) {
      const res = await api.post("/api/library/art/options", { kind });
      if (!res) return;
      this.artFilter = "all";
      this.artLocalSize = "";
      this.art = res;
    },
    // Ячейка «Картинок», для которой открыто окно выбора: в ней — что лежит в папке
    // (cell.local) и что с этим будет (cell.fate).
    get artCell() {
      return this.art ? (this.t.art || []).find((c) => c.kind === this.art.kind) || null : null;
    },
    // Рамкой в окне отмечено то, что окажется в папке: лежащая там (остаётся) или
    // вариант, который её заменит либо скачается.
    artOn(item) {
      const cell = this.artCell;
      return item.chosen && (!cell || !cell.local || this.artWillChange(cell));
    },
    artCurrentHint() {
      const cell = this.artCell;
      if (!cell) return "";
      if (cell.picked) return "Оставить эту: выбранная взамен не запишется";
      if (cell.fate === "replace") {
        return "Сейчас лежит в папке. Её заменит отмеченный вариант: в плане выбрано «перезаписывать всё»";
      }
      return "Эта картинка лежит в папке и останется, пока не выбран другой вариант";
    },
    // Клик по лежащей в папке: передумали менять — она остаётся.
    async keepCurrent() {
      const cell = this.artCell;
      this.art = null;
      if (cell && cell.picked) await this.keepArt(cell.kind);
    },
    artItems() {
      if (!this.art) return [];
      const f = this.artFilter;
      return this.art.items.filter((c) => f === "all" || (f === "none" ? !c.lang : c.lang === f));
    },
    async chooseArt(item) {
      const kind = this.art.kind;
      this.art = null;
      await api.post("/api/library/art/choose", { kind, index: item.i });
      this.$store.app.loadState();
    },
    async keepArt(kind) {
      await api.post("/api/library/art/keep", { kind });
      this.$store.app.loadState();
    },
    // Ячейка показывает то, что окажется в папке после «Применить» (cell.fate):
    // keep/ask — лежащая в папке остаётся; replace/download — предложенная запишется.
    artWillChange(cell) { return cell.fate === "replace" || cell.fate === "download"; },
    artSrc(cell) {
      if (this.artWillChange(cell)) return cell.candidate ? cell.candidate.thumb : "";
      return cell.local || "";
    },
    artNote(cell) {
      const label = cell.candidate ? cell.candidate.label : "";
      // Выбранная вручную: прежняя не пропадает, а переезжает в Extras (cell.backup).
      if (cell.fate === "replace" && cell.backup) return label + " - заменит; прежняя → " + cell.backup.split("/")[0];
      if (cell.fate === "replace") return label + " - заменит ту, что в папке";
      if (cell.fate === "download") return label + " - скачается";
      if (cell.fate === "ask") return "в папке - спросит при «Применить»";
      if (cell.fate === "keep") return this.t.hit ? "в папке - остаётся" : "в папке";
      return "";
    },
    artHint(cell) {
      if (cell.backup) {
        return "Картинка из папки не пропадёт: переедет в " + cell.backup
          + ". Вернуть - положить её обратно под прежним именем";
      }
      if (cell.fate === "keep" && this.t.hit) {
        return "Эта картинка уже лежит в папке и останется. Заменить её - «Выбрать…»";
      }
      return "";
    },
    artClass(kind) {
      return { poster: "art-poster", seasonposter: "art-poster", fanart: "art-fanart", clearlogo: "art-logo" }[kind];
    },

    // ------------------------------------------------------------- план --
    rowBadge(kind) {
      // «уже верно» — зелёным, как «есть» на EDL и «разложено» в «Торрентах».
      return { change: "change", warn: "warn", error: "danger", nochange: "ok" }[kind] || "";
    },
    // Колонка «Станет»: у изменяемой строки жёлтым — то, что отличается от «Сейчас»
    // (совпало целиком, а строка всё равно меняется — запись поверх — жёлтым вся);
    // удаление — красным.
    nextHtml(r) {
      if (r.kind !== "change") return esc(r.next);
      if (r.next === "удалить") return `<span class="danger-text">${esc(r.next)}</span>`;
      const html = diffHtml(r.now, r.next);
      return html.includes('class="chg"') ? html : `<span class="chg">${esc(r.next)}</span>`;
    },
    async rebuild() {
      await api.post("/api/library/plan");
      this.$store.app.loadState();
    },
    async options(values) {
      await api.post("/api/library/options", values);
      this.$store.app.loadState();
    },
    async toggleJunk(row) {
      if (!row.junk || this.busy) return;
      await api.post("/api/library/junk", { index: row.i });
      this.$store.app.loadState();
    },
    async editEpisode(row) {
      if (!row.video || this.busy) return;
      const cur = await api.post("/api/library/episode/current", { index: row.i });
      if (cur) this.episode = { index: row.i, name: cur.name, season: String(cur.season), episode: String(cur.episode) };
    },
    async saveEpisode() {
      const e = this.episode;
      this.episode = null;
      await api.post("/api/library/episode", { index: e.index, season: e.season, episode: e.episode });
      this.$store.app.loadState();
    },
    async apply() {
      await api.post("/api/library/apply");
    },

    // ------------------------------------------ что не обработано --
    async pending() {
      const res = await api.post("/api/library/pending");
      if (!res) return;
      const last = await this.$store.app.waitJob(res.job);
      await this.$store.app.loadState();
      if (!last || last.status !== "done") return;
      if (!this.t.pending.length) {
        await this.$store.ui.info("Всё готово", "В библиотеке не нашлось необработанных папок.");
        return;
      }
      this.openPending();
    },
    openPending() {
      this.pendingSel = this.t.pending.length ? this.t.pending[0].path : "";
      this.pendingOpen = true;
    },
    async take(path) {
      path = path || this.pendingSel;
      if (!path) return;
      this.pendingOpen = false;
      await api.post("/api/library/pending/take", { path });
      await this.$store.app.loadState();
      this.q = this.t.query; this.y = this.t.year;
    },
    async ignore() {
      if (!this.pendingSel) return;
      const res = await api.post("/api/library/pending/ignore", { path: this.pendingSel });
      if (!res) return;
      await this.$store.app.loadState();
      this.pendingSel = this.t.pending.length ? this.t.pending[0].path : "";
    },

    // ---------------------------------------- служебные файлы систем --
    async systemJunk() {
      const res = await api.post("/api/library/system-junk");
      if (!res) return;
      const last = await this.$store.app.waitJob(res.job);
      await this.$store.app.loadState();
      if (!last || last.status !== "done") return;
      await api.post("/api/library/system-junk/delete");
    },
  }));
});
