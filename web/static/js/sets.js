// Раздел «Коллекции».
"use strict";

// Картинка с компьютера → JPEG нужного размера: Kodi читает JPEG и PNG, а у человека
// бывает и WebP, и снимок на 40 мегапикселей. Не картинка — исключение.
async function pictureData(file, kind) {
  const [w, h] = kind === "poster" ? [2000, 3000] : [3840, 2160];
  const image = await createImageBitmap(file);
  const scale = Math.min(1, w / image.width, h / image.height);
  const canvas = document.createElement("canvas");
  canvas.width = Math.round(image.width * scale);
  canvas.height = Math.round(image.height * scale);
  const ctx = canvas.getContext("2d");
  ctx.fillStyle = "#000";                       // прозрачное — чёрным: в JPEG его нет
  ctx.fillRect(0, 0, canvas.width, canvas.height);
  ctx.drawImage(image, 0, 0, canvas.width, canvas.height);
  return canvas.toDataURL("image/jpeg", 0.92);
}

document.addEventListener("alpine:init", () => {
  Alpine.data("setsTab", () => ({
    edit: null,           // {old, name, overview, films: {путь: true}, order, now, poster, fanart}
    pics: null,           // {title, kind, items} — выбор картинки
    filter: "",
    loading: false,

    get t() { return this.$store.app.tabs.sets || { sets: [], offers: [], films: [] }; },
    get busy() { return this.$store.app.busy; },
    get sets() { return this.t.sets || []; },
    get offers() { return this.t.offers || []; },
    get hint() {
      if (!this.t.loaded || !this.t.roots) return "";
      if (this.sets.some((s) => s.apart)) return nextHint("нажмите «Собрать в папку» - фильмы коллекции лягут в её папку.");
      if (this.sets.some((s) => s.better)) return nextHint("нажмите «Исправить название» - у коллекции есть имя на языке её фильмов.");
      if (this.offers.length) return nextHint("посмотрите, что можно собрать из фильмов, которые уже есть.");
      return this.sets.length ? '<span class="ok-text">Все коллекции собраны.</span>' : "";
    },

    init() {
      // Список читается с диска каждый раз, как раздел открывают: фильмы раскладывают и
      // автоматика, и «Медиатека».
      let opened = false;
      Alpine.effect(() => {
        const app = this.$store.app;
        if (this.tab !== "sets") { opened = false; return; }
        if (opened || !app.loaded || app.busy || !this.t.roots) return;
        opened = true;
        this.scan(true);
      });
    },
    async scan(auto = false) {
      await api.post("/api/sets/scan", {}, { quietBusy: auto });
    },

    count(s) {
      const films = s.count + " " + fmt.plural(s.count, "фильм", "фильма", "фильмов");
      return s.folder ? `${films} · папка «${s.folder}»` : films;
    },

    // ---------------------------------------------------- окно коллекции --
    open(values) {
      const films = Object.fromEntries((values.films || []).map((p) => [p, true]));
      this.filter = "";
      this.edit = { old: "", name: "", overview: "", poster: null, fanart: null,
                    now: { poster: "", fanart: "" }, ...values, films,
                    // Отмеченные — сверху; порядок не меняется, пока окно открыто.
                    order: [...this.t.films].sort((a, b) => !!films[b.path] - !!films[a.path]) };
    },
    create() { this.open({}); },
    change(s) {
      this.open({ old: s.name, name: s.name, overview: s.overview, films: s.films,
                  now: { poster: s.poster, fanart: s.fanart } });
    },
    takeOffer(o) {
      const s = o.into && this.sets.find((x) => x.name === o.into);
      if (!s) {
        this.open({ name: o.name, films: o.films });
        this.edit.overview = this.tmdb.overview || "";
        return;
      }
      this.change(s);
      for (const p of o.films) this.edit.films[p] = true;
      this.edit.order.sort((a, b) => !!this.edit.films[b.path] - !!this.edit.films[a.path]);
    },
    selected() { return this.edit ? Object.keys(this.edit.films).filter((p) => this.edit.films[p]) : []; },
    filmRows() {
      if (!this.edit) return [];
      const q = this.filter.trim().toLowerCase();
      return this.edit.order.filter((f) => !q
        || [f.label, f.folder, f.set, ...this.partOf(f)].join(" ").toLowerCase().includes(q));
    },
    // Имена коллекции TMDb, чья это часть (первое — по-русски), — и у несобранных: по ним
    // видно и ищется, какие фильмы друг к другу относятся.
    partOf(f) { return ((this.t.tmdb || {})[f.tmdb] || { names: [] }).names; },
    filmNote(f) {
      if (f.set) return f.set === this.edit.old ? "" : `в «${f.set}»`;
      const names = this.partOf(f);
      return names.length ? `часть «${names[0].replace(/ \((коллекция|collection)\)$/i, "")}»` : "";
    },
    // Коллекция TMDb, если все отмеченные фильмы из неё одной: её имена — под названием,
    // её картинки — пока нет своих.
    get tmdb() {
      const picked = this.edit ? this.t.films.filter((f) => this.edit.films[f.path]) : [];
      const ids = new Set(picked.map((f) => f.tmdb));
      return (ids.size === 1 && (this.t.tmdb || {})[picked[0].tmdb]) || { names: [] };
    },

    // Коротким путём, без окна: собрать как есть или взять имя из TMDb.
    gather(s) { return this.send({ old: s.name, name: s.name, overview: s.overview, films: s.films }); },
    rename(s) { return this.send({ old: s.name, name: s.better, overview: s.overview, films: s.films }); },
    // Не нужна: фильмы остаются, каждый сам по себе.
    drop(s) { return this.send({ old: s.name, name: s.name, overview: s.overview, films: [] }); },
    async decline(o) {
      await api.post("/api/sets/decline", { films: o.films, into: o.into });
      this.$store.app.loadState();
    },
    save() {
      const e = this.edit;
      return this.send({ old: e.old, name: e.name, overview: e.overview, films: this.selected(),
                         poster: e.poster && e.poster.source, fanart: e.fanart && e.fanart.source });
    },
    async send(body) {
      const res = await api.post("/api/sets/save", body);
      if (!res || !res.job) return;
      this.edit = null;
      await this.$store.app.waitJob(res.job);
      await this.$store.app.loadState();
    },

    // --------------------------------------------------------- картинки --
    shown(kind) {
      if (this.edit[kind]) return this.edit[kind].thumb;
      return this.edit.now[kind] || (this.t.art_dir && this.tmdb[kind]) || "";
    },
    pictureNote(kind) {
      if (this.edit[kind] && this.edit.now[kind]) return "заменит прежнюю";
      return this.shown(kind) && !this.edit.now[kind] ? "запишется" : "";
    },
    async openPictures(kind) {
      this.loading = true;
      try {
        this.pics = await api.post("/api/sets/pictures", { kind, films: this.selected() });
      } finally {
        this.loading = false;
      }
    },
    takePicture(p) {
      this.edit[this.pics.kind] = { thumb: p.thumb, source: p.url ? { url: p.url } : { film: p.film } };
      this.pics = null;
    },
    async ownPicture(file) {
      if (!file) return;
      const kind = this.pics.kind;
      try {
        const data = await pictureData(file, kind);
        this.edit[kind] = { thumb: data, source: { data } };
        this.pics = null;
      } catch (e) {
        this.$store.ui.error("Не картинка", "Файл не открылся. Подойдут JPEG, PNG и WebP.");
      }
    },
  }));
});
