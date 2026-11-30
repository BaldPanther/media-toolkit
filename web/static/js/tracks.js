// Вкладка «Дорожки и субтитры».
"use strict";

document.addEventListener("alpine:init", () => {
  Alpine.data("tracksTab", () => ({
    ...rowSelection(),

    get t() { return this.$store.app.tabs.tracks || {}; },
    get rows() { return this.t.rows || []; },
    hasFiles() { return this.rows.length > 0; },
    get stripChoice() { return this.t.strip_choice || []; },
    get stripOn() { return this.stripChoice.length > 0; },
    // Следующий шаг: после сканирования — выбрать в списках, потом «Применить»;
    // отмеченные озвучки — «Удалить», когда дорожки по умолчанию уже применены.
    get chooseNext() {
      return this.hasFiles() && !this.t.audio_choice && !this.t.sub_choice && !this.stripOn;
    },
    get applyNext() {
      return (!!this.t.audio_choice || !!this.t.sub_choice) && this.count("change") > 0;
    },
    get stripNext() { return this.stripOn && this.stripCount("change") > 0 && !this.applyNext; },

    init() {
      this.$watch("t.rows", (rows) => this.pruneSelection(rows));
    },

    // Строка вне «Применять к» — её «Применить» не тронет, показываем приглушённой.
    inScope(row) { return this.scope === "all" || !!this.sel[row.path]; },
    count(kind) {
      return this.rows.filter((r) => this.inScope(r)
        && (kind === "warn" ? r.kind === "warn" || r.kind === "error" : r.kind === kind)).length;
    },
    stripCount(kind) { return this.rows.filter((r) => this.inScope(r) && r.strip_kind === kind).length; },
    // Сколько места освободится в файлах «Применять к»; у части нет статистики — «не меньше».
    stripSize() {
      const rows = this.rows.filter((r) => this.inScope(r) && r.strip_kind === "change");
      const known = rows.reduce((sum, r) => sum + (r.strip_bytes || 0), 0);
      if (!known) return "";
      return (rows.some((r) => r.strip_bytes === null) ? "не меньше " : "") + fmt.size(known);
    },
    // Строка, которую ни «Применить», ни «Удалить» не изменят, — приглушённая.
    dim(r) {
      return !this.inScope(r) || ((r.kind === "nochange" || r.kind === "ok") && !r.strip_kind);
    },

    badge(kind) {
      return { change: "accent", ok: "ok", warn: "warn", error: "danger", nochange: "plain" }[kind] || "";
    },
    async choose(audio, sub) {
      await api.post("/api/tracks/choice", { audio, sub });
      this.$store.app.loadState();
    },
    async apply() {
      await api.post("/api/tracks/apply", this.scopeBody());
    },
    async toggleStrip(id, on) {
      const ids = this.stripChoice.filter((x) => x !== id);
      if (on) ids.push(id);
      await api.post("/api/tracks/strip_choice", { ids });
      this.$store.app.loadState();
    },
    async strip() {
      await api.post("/api/tracks/strip", this.scopeBody());
    },
    async downloadSubs() {
      await api.post("/api/tracks/subs", { only_missing: this.t.subs_only_missing, ...this.scopeBody() });
    },
  }));
});
