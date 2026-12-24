// Общее для всей страницы: запросы к серверу, диалоги, опрос статуса,
// окно выбора папки. Вкладки — в своих файлах и пользуются тем, что здесь.
"use strict";

// ---------------------------------------------------------------- формат --
const fmt = {
  // Секунды → «1:02:03» / «2:03», без долей секунды — как пишет сервер.
  time(s) {
    if (s === null || s === undefined || Number.isNaN(s)) return "-";
    s = Math.max(0, Math.round(s));
    const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
    const mm = String(m).padStart(h ? 2 : 1, "0"), ss = String(sec).padStart(2, "0");
    return h ? `${h}:${mm}:${ss}` : `${mm}:${ss}`;
  },
  // То же с сотыми долями, если они есть: «2:21.14». Граница, выставленная по
  // кадру, лежит не на целой секунде — округлять её нельзя.
  exact(s) {
    if (s === null || s === undefined || Number.isNaN(s)) return "-";
    const cs = Math.round(Math.max(0, s) * 100), frac = cs % 100;
    return fmt.time((cs - frac) / 100) + (frac ? "." + String(frac).padStart(2, "0").replace(/0$/, "") : "");
  },
  // Сдвиг в секундах со знаком: «+2», «−0.25».
  delta(d) {
    const v = Math.round(d * 100) / 100;
    return (v >= 0 ? "+" : "−") + String(Math.abs(v));
  },
  // Время строки журнала.
  clock(t) {
    const d = new Date(t * 1000);
    return d.toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  },
  // «MM:SS», «H:MM:SS» или секунды → число секунд; пусто или мусор → null.
  parseTime(txt) {
    txt = String(txt ?? "").trim().replace(",", ".");
    if (!txt) return null;
    let s = 0;
    for (const part of txt.split(":")) {
      if (part === "" || Number.isNaN(Number(part))) return null;
      s = s * 60 + Number(part);
    }
    return s;
  },
  // Байты → «1.9 ГБ» / «430 МБ» — как пишет сервер.
  size(n) {
    return n >= 1024 ** 3 ? `${(n / 1024 ** 3).toFixed(1)} ГБ` : `${Math.round(n / 1024 ** 2)} МБ`;
  },
  plural(n, one, few, many) {
    const a = Math.abs(n) % 100, b = a % 10;
    if (a > 10 && a < 20) return many;
    if (b > 1 && b < 5) return few;
    if (b === 1) return one;
    return many;
  },
};

// Текст → безопасный HTML (для x-html в подписях с выделением).
function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

// Подсказка в нижней панели: «Дальше: что сделать» и тихое пояснение за ней.
// Текст пишется в коде (кавычки-ёлочки и названия кнопок — как на экране).
function nextHint(text, note = "") {
  return `<span class="lead">Дальше:</span> ${esc(text)}`
    + (note ? ` <span class="muted">${esc(note)}</span>` : "");
}

// Ошибка для нижней панели — одной короткой строкой: первая строка текста, вместо
// адреса запроса — только сайт (в адресе бывает и ключ API). Целиком она — в окне
// ошибки и в журнале.
function shortError(text) {
  const line = String(text ?? "").split("\n")[0].replace(/https?:\/\/[^\s'")]+/g, (u) => {
    try { return new URL(u).host; } catch (e) { return "…"; }
  });
  return line.length > 160 ? line.slice(0, 157).trimEnd() + "…" : line;
}

// Подсказка, когда вкладке нечего делать. MKV нет потому, что видео другого формата
// (workspace.summary_warn), — коротко и оранжевым: сама причина уже написана в шапке и
// на месте таблицы. Иначе — сводка сканирования.
function summaryHint(ws) {
  if (ws.summary_warn) return '<span class="warn-text">В папке нет MKV - этой вкладке здесь делать нечего.</span>';
  return `<span class="muted">${esc(ws.summary)}</span>`;
}

// «Сейчас → Станет»: в новом имени жёлтым (.chg) — только то, что отличается.
// Сравнение по кускам пути: папки, части имени через « - », расширение.
function diffHtml(now, next) {
  const split = (t) => String(t ?? "").split(/(\/| - |\.(?=[A-Za-z0-9]+$))/);
  const a = split(now), b = split(next);
  if (!String(now ?? "").trim() || now === "-") return `<span class="chg">${esc(next)}</span>`;
  if (a.length === b.length) {
    return b.map((tok, i) => (tok === a[i] ? esc(tok) : `<span class="chg">${esc(tok)}</span>`)).join("");
  }
  // Кусков разное число (файл уходит в другую папку): общее начало и конец — как есть.
  let head = 0;
  while (head < a.length && head < b.length && a[head] === b[head]) head++;
  let tail = 0;
  while (tail < a.length - head && tail < b.length - head
         && a[a.length - 1 - tail] === b[b.length - 1 - tail]) tail++;
  const mid = b.slice(head, b.length - tail).join("");
  return esc(b.slice(0, head).join("")) + (mid ? `<span class="chg">${esc(mid)}</span>` : "")
    + esc(b.slice(b.length - tail).join(""));
}

// ------------------------------------------------- выделение строк --
// Общее для таблиц с «Применять к»: клик — одна строка, Shift — диапазон,
// ⌘/Ctrl — добавить или убрать строку, галка в первой колонке — то же для
// мыши и тачскрина. Компонент, который это подмешивает, отдаёт строки в `rows`
// (у каждой есть `path`), а выбранное уходит на сервер через scopeBody().
function rowSelection() {
  return {
    scope: "all",
    sel: {},              // выделенные строки: путь → true
    anchor: null,         // от какой строки тянуть выделение с Shift

    selected() { return Object.keys(this.sel).filter((p) => this.sel[p]); },
    scopeBody() { return { scope: this.scope, selected: this.selected() }; },
    rowClick(ev, row, i) {
      if (ev.detail > 1) return;                  // второй клик двойного — не трогаем выделение
      if (ev.shiftKey && this.anchor !== null) {
        const [a, b] = [Math.min(this.anchor, i), Math.max(this.anchor, i)];
        if (!(ev.metaKey || ev.ctrlKey)) this.sel = {};
        for (let k = a; k <= b; k++) this.sel[this.rows[k].path] = true;
      } else if (ev.metaKey || ev.ctrlKey) {
        this.sel[row.path] = !this.sel[row.path];
        this.anchor = i;
      } else {
        const only = this.sel[row.path] && this.selected().length === 1;
        this.sel = only ? {} : { [row.path]: true };
        this.anchor = i;
      }
      this.selChanged();
    },
    toggleRow(row, i) {
      this.sel[row.path] = !this.sel[row.path];
      this.anchor = i;
      this.selChanged();
    },
    allSelected() { return this.rows.length > 0 && this.selected().length === this.rows.length; },
    toggleAll() {
      if (this.allSelected()) this.sel = {};
      else this.sel = Object.fromEntries(this.rows.map((r) => [r.path, true]));
      this.selChanged();
    },
    // Выделили строку — значит, обрабатывать хотят её: «Применять к» само переходит на
    // «к выделенным», забытый переключатель не обработает все серии разом. Сняли
    // выделение — на «ко всем» само не возвращается: случайное «Применить» тогда задело
    // бы всё. Одна строка — переключателя нет, его не трогаем.
    selChanged() {
      if (this.scope === "all" && this.rows.length > 1 && this.selected().length) this.scope = "sel";
    },
    // Пересканировали — выделение по путям, которых больше нет, снимаем.
    pruneSelection(rows) {
      const have = new Set((rows || []).map((r) => r.path));
      for (const p of Object.keys(this.sel)) if (!have.has(p)) delete this.sel[p];
    },
  };
}

// ------------------------------------------------------------ запросы --
// Ответ сервера бывает четырёх видов: данные, ошибка (показать и остановиться),
// сообщение (показать и продолжить) и вопрос. На вопрос страница показывает
// диалог и повторяет тот же запрос с ответом в `answers` (вместе с меткой вопроса `about`:
// если за это время сменили папку или план, сервер спросит заново) — см. web/replies.py.
// quietBusy — не показывать окно «Идёт операция» (ответ 409): так делает то, что страница
// запускает сама, без нажатия.
const api = {
  async call(method, url, body = {}, { quietBusy = false } = {}) {
    const answers = {};
    for (;;) {
      let res, data;
      try {
        res = await fetch(url, {
          method,
          headers: method === "GET" ? {} : { "Content-Type": "application/json" },
          body: method === "GET" ? undefined : JSON.stringify({ ...body, answers }),
        });
      } catch (e) {
        await Alpine.store("ui").error("Нет связи с программой",
          "Сервер не отвечает. Если программа выключена - запустите её снова.");
        return null;
      }
      try {
        data = await res.json();
      } catch (e) {
        await Alpine.store("ui").error("Ошибка сервера", `Ответ ${res.status} - подробности в журнале сервера.`);
        return null;
      }
      if (data.login) { location.href = "/login"; return null; }
      if (data.error) {
        if (!(quietBusy && res.status === 409)) await Alpine.store("ui").error(data.error.title, data.error.text);
        return null;
      }
      if (data.ask) {
        const value = await Alpine.store("ui").ask(data.ask);
        if (value === null || value === undefined) return null;
        answers[data.ask.id] = { value, about: data.ask.about };
        continue;
      }
      if (data.message) await Alpine.store("ui").info(data.message.title, data.message.text);
      if (data.job) Alpine.store("app").watchJob(data.job);
      return data;
    }
  },
  get(url) { return this.call("GET", url); },
  post(url, body = {}, opts = {}) { return this.call("POST", url, body, opts); },
};

document.addEventListener("alpine:init", () => {
  // --------------------------------------------------------------- меню --
  // Какой подраздел «Торрентов» открыт: выбирается в меню слева (каркас), а
  // показывает его вкладка — поэтому хранится здесь, а не в ней.
  Alpine.store("nav", {
    torrents: "search",
    init() {
      try { this.torrents = localStorage.getItem("mt.torrents.view") || "search"; } catch (e) { /* без хранилища */ }
    },
    set(view) {
      this.torrents = view;
      try { localStorage.setItem("mt.torrents.view", view); } catch (e) { /* без хранилища */ }
    },
  });

  // ------------------------------------------------------------ диалоги --
  Alpine.store("ui", {
    dialogs: [],        // стек: {kind, title, text, buttons, resolve}
    toasts: [],

    _seq: 0,
    open(dialog) {
      const id = ++this._seq;
      return new Promise((resolve) => this.dialogs.push({ ...dialog, id, resolve }));
    },
    close(dialog, value) {
      this.dialogs = this.dialogs.filter((d) => d !== dialog);
      dialog.resolve(value);
    },
    ask(q) {
      return this.open({ kind: "ask", title: q.title, text: q.text, buttons: q.buttons });
    },
    error(title, text = "") {
      return this.open({ kind: "error", title, text,
        buttons: [{ label: "Понятно", value: true, kind: "primary" }] });
    },
    info(title, text = "") {
      return this.open({ kind: "info", title, text,
        buttons: [{ label: "OK", value: true, kind: "primary" }] });
    },
    confirm(title, text, yes = "Да", danger = false) {
      return this.open({ kind: "ask", title, text, buttons: [
        { label: "Отмена", value: null, kind: "secondary" },
        { label: yes, value: true, kind: danger ? "danger" : "primary" }] });
    },
    toast(text, ms = 3500) {
      const t = { id: Date.now() + Math.random(), text };
      this.toasts.push(t);
      // По id: в хранилище Alpine лежит обёртка, а не сам объект `t`.
      setTimeout(() => { this.toasts = this.toasts.filter((x) => x.id !== t.id); }, ms);
    },
    // Клавиши в верхнем диалоге: Esc — отмена, Enter — главная кнопка.
    key(e) {
      const top = this.dialogs[this.dialogs.length - 1];
      if (!top) return false;
      if (e.key === "Escape") {
        const cancel = top.buttons.find((b) => b.value === null);
        this.close(top, cancel ? null : top.buttons[top.buttons.length - 1].value);
        return true;
      }
      if (e.key === "Enter") {
        const main = top.buttons.find((b) => b.kind === "primary" || b.kind === "danger")
          || top.buttons[top.buttons.length - 1];
        this.close(top, main.value);
        return true;
      }
      return false;
    },
  });

  // ---------------------------------------------------------- состояние --
  // Всё, что показывает страница, приходит с сервера (/api/state). Здесь —
  // его копия и опрос: раз в секунду /api/status, а когда на сервере что-то
  // поменялось (растёт version), — заново /api/state.
  Alpine.store("app", {
    info: { mode: "desktop", edl_missing: [], auth: false },
    version: -1,
    workspace: { path: "", recursive: true, summary: "" },
    tabs: {},
    status: { busy: false, job: null, last: null },
    log: [],
    logSeq: 0,
    connected: true,
    loaded: false,
    watched: new Set(),   // операции, начатые с этой страницы, — их ошибки показать
    shownFailures: new Set(),
    waiters: [],          // кто ждёт конца операции (waitJob)

    get busy() { return this.status.busy; },

    watchJob(job) {
      if (job && job.id) this.watched.add(job.id);
      this.status.busy = true;
      this.pollSoon();
    },

    async loadState() {
      try {
        const res = await fetch("/api/state");
        if (res.status === 401) { location.href = "/login"; return; }
        const data = await res.json();
        this.version = data.version;
        this.workspace = data.workspace;
        this.tabs = data.tabs;
        this.loaded = true;
      } catch (e) { /* связи нет — опрос покажет */ }
    },

    async poll() {
      clearTimeout(this._timer);
      try {
        const res = await fetch(`/api/status?log=${this.logSeq}`);
        if (res.status === 401) { location.href = "/login"; return; }
        const data = await res.json();
        this.connected = true;
        if (data.job) this.watched.add(data.job.id);
        this.status = { busy: data.busy, job: data.job, last: data.last };
        if (data.log.length) {
          this.log.push(...data.log);
          if (this.log.length > 1500) this.log.splice(0, this.log.length - 1500);
          this.logSeq = data.log[data.log.length - 1].seq;
        }
        if (data.version !== this.version) await this.loadState();
        const last = data.last;
        if (this.waiters.length) {
          this.waiters = this.waiters.filter((w) => {
            if (data.job && data.job.id === w.id) return true;
            if (last && last.id >= w.id) { w.resolve(last.id === w.id ? last : null); return false; }
            return true;
          });
        }
        if (last && last.status === "failed" && this.watched.has(last.id)
            && !this.shownFailures.has(last.id)) {
          this.shownFailures.add(last.id);
          Alpine.store("ui").error(last.title, last.error);
        }
      } catch (e) {
        this.connected = false;
      }
      this._timer = setTimeout(() => this.poll(), this.status.busy ? 500 : 1000);
    },

    // Дождаться конца операции: отдаёт её итог (status: done/failed/cancelled).
    waitJob(job) {
      if (!job) return Promise.resolve(null);
      return new Promise((resolve) => {
        this.waiters.push({ id: job.id, resolve });
        this.pollSoon();
      });
    },

    pollSoon() {
      clearTimeout(this._timer);
      this._timer = setTimeout(() => this.poll(), 150);
    },

    async start() {
      try {
        const res = await fetch("/api/info");
        this.info = await res.json();
      } catch (e) { /* покажет опрос */ }
      await this.loadState();
      this.poll();
    },
  });

  // -------------------------------------------------- окно выбора папки --
  // Системного диалога у браузера нет (он не видит диски сервера), поэтому
  // своё окно: ходит по папкам через /api/fs. open() отдаёт выбранный путь
  // или null, если окно закрыли.
  Alpine.store("browser", {
    visible: false,
    files: false,         // выбираем файл (фильм одним файлом), а не папку
    title: "",
    path: "",
    parent: "",
    entries: [],
    roots: [],
    selected: "",
    typed: "",
    filter: "",           // поиск по названию в открытой папке
    mark: "",             // папка, с которой пришли: подсвечена в списке
    current: "",          // рабочая папка (тайтл), с которой окно открыли: «сейчас открыта»
    loading: false,
    _resolve: null,

    // around — открыть не саму папку `start`, а список, в котором она лежит
    // (список тайтлов), и подсветить её в нём.
    open({ start = "", files = false, title = "", around = false } = {}) {
      this.files = files;
      this.title = title || (files ? "Выбор файла" : "Выбор папки");
      this.selected = "";
      this.filter = "";
      this.mark = "";
      this.current = "";
      this.visible = true;
      this.go(start, around).then(() => { this.current = this.mark; });
      return new Promise((resolve) => { this._resolve = resolve; });
    },
    async go(path, around = false) {
      this.loading = true;
      try {
        const q = new URLSearchParams({ path: path || "", files: this.files ? "1" : "0" });
        if (around) q.set("around", "1");
        const res = await fetch(`/api/fs?${q}`);
        const data = await res.json();
        if (data.error) {
          // Такой папки нет — остаёмся где были, но показываем список мест.
          Alpine.store("ui").toast(`${data.error.title}: ${data.error.text}`);
          if (!this.roots.length) await this.go("");
        } else {
          this.path = data.path;
          this.parent = data.parent;
          this.entries = data.entries;
          this.roots = data.roots;
          this.typed = data.path;
          this.selected = "";
          this.filter = "";
          this.mark = data.focus || "";
        }
      } finally {
        this.loading = false;
      }
    },
    // На уровень выше — папка, из которой вышли, остаётся подсвеченной.
    async up() {
      const from = this.path;
      await this.go(this.parent);
      if (this.path !== from) this.mark = from;
    },
    // Список с учётом поиска: по части названия, без регистра, «ё» = «е».
    norm(s) { return String(s ?? "").toLowerCase().replace(/ё/g, "е").trim(); },
    get shown() {
      const q = this.norm(this.filter);
      return q ? this.entries.filter((e) => this.norm(e.name).includes(q)) : this.entries;
    },
    // Enter в поиске — открыть первое найденное.
    enterFirst() {
      const first = this.shown[0];
      if (this.filter.trim() && first) this.pick(first);
    },
    // Esc в поиске сначала очищает его, и только потом закрывает окно.
    clearFilter(event) {
      if (!this.filter) return;
      this.filter = "";
      event.stopPropagation();
    },
    // Папка открылась — курсор в поиск: можно сразу печатать название. Только с мышью
    // и клавиатурой: на телефоне всплывшая клавиатура закрыла бы список.
    // (Эта и следующая зовутся из x-effect: всё, что они читают, — их зависимости.)
    focusFilter(input) {
      if (this.visible && this.path && !this.loading && matchMedia("(pointer: fine)").matches) {
        // После отрисовки: поле включается (:disabled) тем же проходом, что и эта функция.
        Alpine.nextTick(() => requestAnimationFrame(() => input.focus()));
      }
    },
    // Подсвеченную папку — на середину списка.
    showMark(list) {
      if (!this.mark || this.filter) return;
      Alpine.nextTick(() => {
        const el = list.querySelector(".fs-item.mark");
        if (el) list.scrollTop = el.offsetTop - (list.clientHeight - el.offsetHeight) / 2;
      });
    },
    crumbs() {
      if (!this.path) return [];
      const sep = this.path.includes("\\") && !this.path.includes("/") ? "\\" : "/";
      const parts = this.path.split(sep).filter(Boolean);
      const out = [];
      let acc = this.path.startsWith(sep) ? sep : "";
      for (const part of parts) {
        acc = acc && !acc.endsWith(sep) ? acc + sep + part : acc + part;
        out.push({ name: part, path: acc.endsWith(":") ? acc + sep : acc });
      }
      return out;
    },
    click(entry) {
      if (entry.dir) this.go(entry.path);
      else this.selected = entry.path;
    },
    pick(entry) {
      if (entry.dir) this.go(entry.path);
      else this.done(entry.path);
    },
    done(value) {
      this.visible = false;
      if (this._resolve) this._resolve(value ?? null);
      this._resolve = null;
    },
    choose() {
      if (this.files) { if (this.selected) this.done(this.selected); }
      else if (this.path) this.done(this.path);
    },
  });
});
