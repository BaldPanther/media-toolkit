// Вкладка «Дорожки и субтитры».
"use strict";

document.addEventListener("alpine:init", () => {
  Alpine.data("tracksTab", () => ({
    ...rowSelection(),

    get t() { return this.$store.app.tabs.tracks || {}; },
    // Файлы прежней папки (новую ещё не просканировали) не показываем: сервер их не тронет.
    get rows() { return this.$store.app.workspace.stale ? [] : this.t.rows || []; },
    hasFiles() { return this.rows.length > 0; },
    get stripChoice() { return this.t.strip_choice || []; },
    get stripOn() { return this.stripChoice.length > 0; },
    // Отдельные дорожки рядом с видео (озвучка .mka, субтитры, шрифты) — их вшить.
    get muxOn() { return ((this.t.mux || {}).files || 0) > 0; },
    muxCount() { return this.rows.filter((r) => this.inScope(r) && r.mux_kind).length; },
    // Сначала вшить: дорожки по умолчанию выбирают уже среди вшитых.
    get muxNext() {
      return this.muxCount() > 0 && !this.stripOn && !this.t.audio_choice && !this.t.sub_choice;
    },
    // Следующий шаг: после сканирования — выбрать в списках, потом «Применить».
    // Отмечены озвучки — «Удалить»: она применяет и выбранное по умолчанию.
    get chooseNext() {
      return this.hasFiles() && !this.t.audio_choice && !this.t.sub_choice && !this.stripOn
        && !this.muxOn;
    },
    get stripNext() { return this.stripOn && this.stripCount("change") > 0; },
    get applyNext() {
      return (!!this.t.audio_choice || !!this.t.sub_choice) && this.count("change") > 0 && !this.stripNext;
    },

    // Папка просканирована (а MKV в ней может и не оказаться — тогда сводка
    // сканирования объясняет почему: например, фильм лежит файлом .mp4).
    get scanned() {
      const ws = this.$store.app.workspace;
      return !!ws.path && ws.path === ws.scanned_path;
    },
    // Сколько файлов «Применить» тронет: изменяемые и с предупреждением (эти
    // меняются частично). Ноль — применять нечего, кнопка выключена.
    get applyCount() {
      return this.rows.filter((r) => this.inScope(r) && (r.kind === "change" || r.kind === "warn")).length;
    },
    // Подсказка в нижней панели (папку и сканирование до этого просит каркас).
    get hint() {
      if (!this.hasFiles()) return summaryHint(this.$store.app.workspace);
      if (this.muxNext) {
        return nextHint("нажмите «Вшить в MKV».", "Озвучка, субтитры и шрифты окажутся внутри файлов, видео не перекодируется.");
      }
      if (this.stripNext) {
        return nextHint("нажмите «Удалить отмеченные озвучки».", "Файлы пересоберутся без них, видео не перекодируется.");
      }
      if (this.chooseNext) {
        return nextHint("выберите аудио или субтитры по умолчанию.", "В таблице сразу будет видно, что поменяется.");
      }
      if (this.applyNext) return nextHint("проверьте таблицу и нажмите «Применить».");
      if (this.t.audio_choice || this.t.sub_choice) {
        return '<span class="ok-text">Всё уже так и стоит - менять нечего.</span>';
      }
      return "";
    },

    init() {
      this.$watch("t.rows", (rows) => {
        this.pruneSelection(rows);
        // Один файл — «Применять к» спрятан: «к выделенным» не должно остаться включённым.
        if ((rows || []).length < 2) this.scope = "all";
      });
    },

    // Строка вне «Применять к» — её «Применить» не тронет, показываем приглушённой.
    inScope(row) { return this.scope === "all" || !!this.sel[row.path]; },
    count(kind) {
      return this.rows.filter((r) => this.inScope(r)
        && (kind === "warn" ? r.kind === "warn" || r.kind === "error" : r.kind === kind)).length;
    },
    // «- рядом с видео лежат отдельно: озвучки 18, субтитры 36, шрифты 9».
    muxText() {
      const m = this.t.mux || {};
      const parts = [];
      if (m.audio) parts.push(`озвучки ${m.audio}`);
      if (m.subs) parts.push(`субтитры ${m.subs}`);
      if (m.fonts) parts.push(`шрифты ${m.fonts}`);
      return `- рядом с видео лежат отдельно: ${parts.join(", ")}`;
    },
    stripCount(kind) { return this.rows.filter((r) => this.inScope(r) && r.strip_kind === kind).length; },
    // Сколько места освободится в файлах «Применять к»; у части нет статистики — «не меньше».
    stripSize() {
      const rows = this.rows.filter((r) => this.inScope(r) && r.strip_kind === "change");
      const known = rows.reduce((sum, r) => sum + (r.strip_bytes || 0), 0);
      if (!known) return "";
      // «≈» — у части файлов размер посчитан по битрейту: статистики дорожек в них нет.
      const prefix = rows.some((r) => r.strip_bytes === null) ? "не меньше "
        : rows.some((r) => r.strip_approx) ? "≈ " : "";
      return prefix + fmt.size(known);
    },
    // Подсказка на озвучке в «Удалить озвучки»: полное название, почему её не удалить
    // (по умолчанию) и откуда размер.
    stripTitle(o) {
      let text = o.label;
      if (o.default && o.chosen) {
        text += " · выбрана в «Аудио» по умолчанию - её не удалить";
      } else if (o.default) {
        text += " · стоит по умолчанию - её не удалить. Чтобы удалить, выберите в «Аудио» другую озвучку";
      } else if (o.default_note) {
        text += ` · ${o.default_note} файлов - из них её не удалить, пока в «Аудио» не выбрана другая`;
      }
      if (o.size_unknown) {
        text += " · размер неизвестен: в файле нет статистики дорожек, а битрейт у этой озвучки переменный";
      } else if (o.size.startsWith("≈")) {
        text += " · размер примерный, по битрейту: статистики дорожек в файле нет";
      }
      return text;
    },
    // Строка, которую ни «Применить», ни «Удалить» не изменят, — приглушённая.
    dim(r) {
      return !this.inScope(r) || ((r.kind === "nochange" || r.kind === "ok") && !r.strip_kind
        && !r.mux_kind);
    },

    badge(kind) {
      return { change: "change", ok: "ok", warn: "warn", error: "danger", nochange: "plain" }[kind] || "";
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
    async muxApply() {
      await api.post("/api/tracks/mux", this.scopeBody());
    },
    async strip() {
      await api.post("/api/tracks/strip", this.scopeBody());
    },
    async downloadSubs() {
      await api.post("/api/tracks/subs", { only_missing: this.t.subs_only_missing, ...this.scopeBody() });
    },
  }));
});
