"""Какие файлы ещё в раздачах qBittorrent — общая проверка перед записью в MKV.

Файл, который раздаётся, после правки перестаёт совпадать с раздачей: при перепроверке
qBittorrent докачает прежнее поверх. Поэтому то, что переписывает файл целиком
(«Удалить озвучки», «Вшить в MKV», обрезка хвоста), такие файлы пропускает, а правка
заголовка (дорожки по умолчанию, главы) — предупреждает: решает человек.
"""
from __future__ import annotations

import metaconf
import qbit


def owners(folder: str, paths) -> tuple[dict[str, str], str]:
    """Путь файла → название раздачи, в которой он лежит.

    Вторым — почему не удалось спросить qBittorrent ("" — ответил или не настроен).
    Это сеть, но быстрая: список раздач и файлы тех, что в папке."""
    meta = metaconf.load_settings()
    try:
        found = qbit.torrents_in(folder, qbit.load_settings(), meta.tv_roots + meta.movies_roots)
    except qbit.QbitError as e:
        return {}, str(e)
    if found is None:
        return {}, ""
    out = {}
    for p in paths:
        torrent = found.owner(p)
        if torrent is not None:
            out[str(p)] = torrent.name
    return out, ""


def header_note(folder: str, paths) -> str:
    """Предупреждение к вопросу о правке заголовка MKV; раздач нет — пусто."""
    got, error = owners(folder, paths)
    if error:
        return ("\n\nqBittorrent не ответил - не проверить, раздаются ли эти файлы. Правка "
                "изменит их, и раздача перестанет с ними совпадать.")
    if not got:
        return ""
    return (f"\n\n⚠ Ещё раздаются в qBittorrent: {len(got)} - "
            f"{', '.join('«' + n + '»' for n in sorted(set(got.values())))}. После правки файл не "
            "совпадёт с раздачей: при перепроверке qBittorrent вернёт прежний заголовок.")
