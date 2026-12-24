// Вкладка «Пропуск заставок (EDL)».
"use strict";

const EDL_BOUNDS = [
  ["ie", "конец интро"], ["is", "начало интро"], ["os", "начало титров"],
  ["oe", "конец титров"], ["rc", "конец recap"],
];
// Граница → отступ сезона, который её двигает (у recap отступа нет).
const EDL_BOUND_PAD = { is: "intro_start", ie: "intro_end", os: "outro_start", oe: "outro_end", rc: null };

document.addEventListener("alpine:init", () => {
  Alpine.data("edlTab", () => ({
    ...rowSelection(),
    sub: "opt",
    manual: { intro_start: "", intro_end: "", intro_dur: "", outro_start: "", outro_end: "",
              outro_last: "", outro_from_start: "", recap_end: "" },
    calcText: "",
    edit: null,           // правка серии
    fr: null,             // полоса кадров в окне правки

    get t() { return this.$store.app.tabs.edl || {}; },
    get busy() { return this.$store.app.busy; },
    // Файлы прежней папки (новую ещё не просканировали) не показываем: сервер их не тронет.
    get rows() { return this.$store.app.workspace.stale ? [] : this.t.rows || []; },
    // Следующий шаг: серии есть, а таймингов нет — «Определить автоматически»;
    // тайминги есть, а .edl у серии ещё нет или запишется не то, что в нём, —
    // «Записать .edl».
    timed(r) { return r.intro !== "-" || r.outro !== "-"; },
    get detectNext() {
      return !!this.t.have_eps && !(this.t.tools_missing || []).length && !this.rows.some((r) => this.timed(r));
    },
    get writeNext() { return this.rows.some((r) => (this.timed(r) && !r.edl) || r.chg.length > 0); },
    get scanned() {
      const ws = this.$store.app.workspace;
      return !!ws.path && ws.path === ws.scanned_path;
    },
    // Подсказка в нижней панели (папку и сканирование до этого просит каркас).
    get hint() {
      if ((this.t.tools_missing || []).length) return "";       // чего не хватает — плашка наверху
      if (!this.t.have_eps) return summaryHint(this.$store.app.workspace);
      if (this.detectNext) {
        return nextHint("нажмите «Определить автоматически».", "Программа сама найдёт заставки и титры - только чтение.");
      }
      if (this.t.have_diff > 0) {
        return nextHint("сравните найденное с .edl (отличия жёлтым) и нажмите «Записать .edl».",
          "Где записанное лучше - выделите эти серии и «Вернуть из .edl».");
      }
      if (this.writeNext) return nextHint("проверьте тайминги в таблице и нажмите «Записать .edl».");
      return '<span class="ok-text">У всех серий с таймингами .edl уже записан.</span>'
        + ' <span class="muted">Поправите тайминги - снова «Записать .edl».</span>';
    },

    init() {
      this.$watch("t.rows", (rows) => {
        this.pruneSelection(rows);
        // Одна серия — «Применять к» спрятан: «к выделенным» не должно остаться включённым.
        if ((rows || []).length < 2) this.scope = "all";
      });
    },

    // Ячейка тайминга: в .edl кусок есть, а запишется без него — «убрано» (жёлтый «-» не видно).
    cell(r, kind) { return r[kind] === "-" && r.chg.includes(kind) ? "убрано" : r[kind]; },

    // Длина интро ("intro") или титров ("outro") для строки над таблицей.
    lens(kind) { return (this.t.lengths || {})[kind] || []; },
    // Серии с другой длиной: кто они и какая длина обычная.
    oddOf(kind) { return (this.t.odd || {})[kind] || null; },
    pickOdd(kind) {
      const odd = this.oddOf(kind);
      if (!odd) return;
      this.sel = Object.fromEntries(odd.paths.map((p) => [p, true]));
      this.selChanged();
      if (kind === "intro" && odd.set) {
        this.manual.intro_dur = odd.set;
        this.sub = "manual";
      }
    },

    // ----------------------------------------------------- настройки --
    async settings(patch) {
      await api.post("/api/edl/settings", patch);
      this.$store.app.loadState();
    },
    async sortBy(col) {
      await api.post("/api/edl/sort", { col });
      this.$store.app.loadState();
    },
    sortMark(col) {
      const [c, rev] = this.t.sort || [];
      return c === col ? (rev ? " ▼" : " ▲") : "";
    },

    // ------------------------------------------------ задать вручную --
    async manualOp(op) {
      const res = await api.post("/api/edl/manual", { op, values: this.manual, ...this.scopeBody() });
      if (res) this.$store.app.loadState();
    },
    async calc() {
      const res = await api.post("/api/edl/manual",
        { op: "calc_outro_last", values: this.manual, selected: this.selected() });
      if (res && res.outro_last) {
        this.manual.outro_last = res.outro_last;
        this.calcText = res.calc;
      }
    },

    // ---------------------------------------------------- операции --
    async detect() { await api.post("/api/edl/detect", this.scopeBody()); },
    async write() { await api.post("/api/edl/write", this.scopeBody()); },
    async del() {
      const res = await api.post("/api/edl/delete", this.scopeBody());
      if (res) this.$store.app.loadState();
    },
    async writeChapters() { await api.post("/api/edl/chapters", this.scopeBody()); },
    async clearChapters() { await api.post("/api/edl/chapters/clear", this.scopeBody()); },

    // ------------------------------------------------- правка серии --
    async openEdit(row) {
      if (this.busy) return;
      const res = await api.post("/api/edl/episode/get", { path: row.path });
      if (!res) return;
      this.edit = res;
      this.fr = { bound: "ie", step: String(this.t.frame_step || 1), token: "", times: [],
                  ready: {}, pick: null, center: null, status: "", note: "Нажмите «Показать кадры»." };
    },
    lengthText(key) {
      const e = this.edit;
      if (!e) return "";
      const p = (x) => fmt.parseTime(x);
      const put = (len, note = "") => (len !== null && len > 0
        ? `длительность ${fmt.time(len)} = ${Math.round(len * 100) / 100} сек${note}` : "");
      if (key === "rc") return put(p(e.rc));
      if (key === "ie") {
        const s = p(e.is), en = p(e.ie);
        return put(s !== null && en !== null ? en - s : null);
      }
      if (key === "oe") {
        const s = p(e.os), en = p(e.oe);
        const end = en !== null ? en : e.duration;
        return put(s !== null && end ? end - s : null, en !== null ? "" : " (до конца файла)");
      }
      return "";
    },
    async saveEdit() {
      const e = this.edit;
      const res = await api.post("/api/edl/episode", {
        path: e.path, rc: e.rc, is: e.is, ie: e.ie, os: e.os, oe: e.oe,
        intro_dur: this.manual.intro_dur });
      if (!res) return;
      this.closeEdit();
      this.$store.app.loadState();
    },
    closeEdit() {
      this.edit = null;
      if (this.fr) this.fr.token = "";
      this.fr = null;
    },

    // --------------------------------------------- проверка кадром --
    // Полоса строится вокруг ДЕЙСТВУЮЩЕЙ границы (значение серии плюс отступ
    // сезона) — именно её и пропустит Kodi.
    padOf(bound) {
      const key = EDL_BOUND_PAD[bound];
      return key ? (fmt.parseTime(this.t.pad[key]) || 0) : 0;
    },
    effective(bound) {
      const raw = fmt.parseTime(this.edit[bound]);
      return raw === null ? null : raw + this.padOf(bound);
    },
    boundLabel(bound) { return (EDL_BOUNDS.find((b) => b[0] === bound) || [])[1]; },
    boundChanged() {
      Object.assign(this.fr, { token: "", times: [], ready: {}, pick: null, center: null, status: "",
                               note: "Нажмите «Показать кадры»." });
    },
    async showFrames() {
      const center = this.effective(this.fr.bound);
      if (center === null) {
        await this.$store.ui.info("Нет границы", `У этой серии не задана граница «${this.boundLabel(this.fr.bound)}» - `
          + "показывать нечего вокруг пустого значения.");
        return;
      }
      const res = await api.post("/api/edl/frames", { path: this.edit.path, center, step: this.fr.step });
      if (!res) return;
      Object.assign(this.fr, { token: res.token, times: res.times, ready: {}, pick: null, center,
        note: `Действующая граница: ${fmt.exact(center)}. Кликните кадр, на котором граница должна быть.`,
        status: `читаю кадры 0/${res.times.length}…` });
      this.pollFrames(res.token);
    },
    async pollFrames(token) {
      let missed = 0;
      while (this.fr && this.fr.token === token) {
        let data;
        try {
          data = await (await fetch(`/api/edl/frames/${token}`)).json();
          missed = 0;
        } catch (e) {                                // разовый сбой — спросить ещё
          if (++missed > 5) {
            Object.assign(this.fr, { status: "", note: "Кадры не пришли - нажмите «Показать кадры» ещё раз." });
            return;
          }
          await new Promise((r) => setTimeout(r, 500));
          continue;
        }
        if (!this.fr || this.fr.token !== token) return;
        if (data.error) {
          Object.assign(this.fr, { status: "", note: data.error.text || data.error.title });
          return;
        }
        this.fr.ready = data.ready;
        const got = Object.keys(data.ready).length;
        this.fr.status = data.done ? "" : `читаю кадры ${got}/${this.fr.times.length}…`;
        if (data.done) return;
        await new Promise((r) => setTimeout(r, 300));
      }
    },
    frameSrc(i) { return this.fr.ready[i] ? `/api/edl/frames/${this.fr.token}/${i}.png` : ""; },
    pickFrame(i) {
      if (!this.fr.ready[i]) return;
      this.fr.pick = this.fr.times[i];
      this.fr.note = `Сейчас ${fmt.exact(this.fr.center)} → выбрано ${fmt.exact(this.fr.pick)} `
        + `(сдвиг ${fmt.delta(this.fr.pick - this.fr.center)} с)`;
    },
    // Граница почти всегда стоит на смене плана. Полоса кадров показывает её с
    // точностью до шага, склейка — до кадра.
    async snapCut() {
      const b = this.fr.bound, center = this.effective(b);
      if (center === null) {
        await this.$store.ui.info("Нет границы", `У этой серии не задана граница «${this.boundLabel(b)}» - `
          + "искать склейку не от чего.");
        return;
      }
      this.fr.status = "ищу склейку…";
      let res;
      try {
        res = await api.post("/api/edl/cut", { path: this.edit.path, at: center });
      } finally {
        if (this.fr) this.fr.status = "";
      }
      if (!res || !this.fr) return;
      if (res.at === null) {
        this.fr.note = `Рядом с ${fmt.exact(center)} (±2 с) склейки нет - граница стоит на наплыве или затемнении.`;
        return;
      }
      this.edit[b] = fmt.exact(res.at - this.padOf(b));
      this.fr.note = `Граница «${this.boundLabel(b)}» этой серии - на склейке ${res.text} `
        + `(сдвиг ${fmt.delta(res.delta)} с). Не забудьте «Сохранить».`;
    },
    delta() { return this.fr && this.fr.pick !== null ? this.fr.pick - this.fr.center : 0; },
    toEpisode() {
      // В поле живёт «сырое» значение, отступ сезона ляжет на него сверху.
      const b = this.fr.bound;
      this.edit[b] = fmt.exact(this.fr.pick - this.padOf(b));
      this.fr.note = `Граница «${this.boundLabel(b)}» этой серии - ${fmt.exact(this.fr.pick)}. `
        + "Не забудьте «Сохранить».";
    },
    async toSeason() {
      const res = await api.post("/api/edl/shift",
        { bound: this.fr.bound, delta: this.delta(), path: this.edit.path });
      if (!res) return;
      await this.$store.app.loadState();
      this.fr.note = `Отступ «${this.boundLabel(this.fr.bound)}» теперь ${res.pad} с - применён ко всем сериям.`;
    },
    async inPlayer() {
      const at = this.fr.pick !== null ? this.fr.pick : this.effective(this.fr.bound);
      if (at === null) {
        await this.$store.ui.info("Нет границы", `У этой серии не задана граница «${this.boundLabel(this.fr.bound)}» - открывать не на чем.`);
        return;
      }
      const res = await api.post("/api/edl/player", { path: this.edit.path, at });
      if (res) this.fr.note = `Открыто в ${res.player} на ${res.at}.`;
    },
  }));
});
