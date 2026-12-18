"""Поиск заставок и титров: общий звук серий сезона и сверка границ по кадрам.

Заставка и титры — кусок, который повторяется из серии в серию. Ищется он в два
приёма.

1. Звук. Отпечатки Chromaprint окон серий совмещаются попарно, сезон делится на
   группы серий с одной и той же заставкой (опенинг меняется и посреди сезона).
   У группы есть эталонная серия и общие границы — одни на всех, поэтому и длина
   заставки у серий группы одна. Заставка, не влезшая в окно, достраивается по
   эталону.
2. Картинка. Звук знает границу с точностью около секунды и не отличает заставку
   от карточки с названием серии под тот же джингл, а озвучку поверх титров
   принимает за начало серии. Кадры вокруг границы сравниваются между сериями:
   где они у серий одни и те же — заставка, где разные — серия. Граница ставится
   на склейку, общую для серий, с точностью до кадра. У одной песни бывает несколько
   версий картинки — у каждой граница сверяется отдельно.

Титры, у которых песня в каждой серии своя, звуком не найти — их узнаёт картинка:
текст на нарисованном чёрном фоне (list_run, list_edge). Если общий звук есть только
у хвоста титров, начало ведёт назад та же картинка (list_before). Заставка канала в самом
начале файла ищется отдельно от интро (find_ident) и идёт в recap.

Модуль не знает ни про файлы, ни про ffmpeg: на вход — отпечатки и функция,
отдающая кадры. Поэтому он целиком проверяется тестами на придуманных данных.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

# Chromaprint считает отпечаток по звуку 11025 Гц с шагом 1365 отсчётов (треть
# кадра в 4096). Это и есть точный масштаб времени; делить длину отпечатка на
# длительность окна нельзя — отпечаток короче окна на длину своего кадра (~2,7 с).
IPS = 11025 / 1365

BIT_THR = 11                   # отпечатки «похожи», если различаются не больше чем в стольких битах из 32
MIN_LEN_S = 10.0               # общий кусок короче — не заставка
W_CLIP = 6.0                   # вклад одного отпечатка в сумму совпадения не больше этого
MIN_DENSITY = 2.5              # средний вклад отпечатка в найденном куске не меньше этого
SNAP_TOL_S = 3.0               # своя граница серии ближе этого к общей — берётся общая
OWN_EXTRA_S = 30.0             # … а дальше этого наружу — не своё вступление эндинга, а его песня поверх сцены
MAX_ANCHORS = 8                # со сколькими сериями сезона сравнивается каждая
EDGE = 3                       # ближе стольких отпечатков к краю окна — кусок обрезан окном
IDENT_MAX_S = 30.0             # общий кусок с самого начала файла не длиннее — заставка канала, а не интро
START_EPS_S = 1.5              # «с самого начала файла» — кусок начинается не позже этого
IDENT_MIN_S = 5.0              # столько заставки канала на своём месте хватает, чтобы узнать её у серии
HEAD_S = IDENT_MAX_S + 10.0    # в скольких первых секундах серий её ищем

# Кадры
GRID = 0.04                    # шаг сетки, на которую кладутся кадры серий, с
FRAME_W, FRAME_H = 32, 18      # размер кадра для сравнения
SIM_THR = 6.0                  # средняя разница яркости (0–255): ниже — кадр тот же…
SIM_REL = 0.25                 # …и не больше этой доли контраста кадра: на чёрном фоне с
SIM_FLAT = 1.5                 # мелким текстом (разным у серий) разница мала сама по себе
MAJORITY = 0.6                 # какая доля серий должна показывать один и тот же кадр
CUT_THR = 18.0                 # скачок между соседними кадрами: выше — склейка
PROBE = 6                      # по скольким сериям ищется общая граница
ALIGN_STEPS = 25               # подгонка серии к эталону по кадрам: до стольких шагов сетки (±1 с)
CORR_THR = 0.85                # рисунок кадров совпадает (корреляция), хотя яркость другая
DARK_LUMA = 32.0               # средняя яркость кадра ниже — чёрный фон (титры списком)
SEARCH_OUT_S = 100.0           # на сколько картинка может увести границу наружу от звука
SEARCH_IN_START_S = 40.0       # … и внутрь: начало
SEARCH_IN_END_S = 20.0         # … и внутрь: конец
VERSION_IN_S = 2.0             # картинка сошлась настолько глубже звука — нет ли у заставки версий
VERSION_WIN_S = 4.0            # сколько секунд заставки у границы сравнивается, чтобы их различить
VERSION_SAME = 0.7             # доля одинаковых кадров, с которой картинка у двух серий одна
VERSION_LATE_S = 5.0           # версии нашлись, а серия сошлась с сезоном позже музыки на столько — сказать
STD_LEN_S = (89.95, 90.15)     # опенинг и эндинг аниме — 2160 кадров: 90,0 с при 24 к/с, 90,09 при 23,976
STD_START_S = (1.0, 3.5)       # где искать их склейки: начало — до звука, после него…
STD_END_S = (6.5, 2.0)         # … и конец: карточка серии под общий джингл уводит звук на секунды
STD_STRONG = 0.6               # склейка хотя бы одной границы — у стольких серий пробы…
STD_WEAK = 0.34                # … а другой — не меньше чем у стольких
FIT_SLACK = 0.1                # картинка при сдвиге по склейке похожа хуже лучшего не больше чем на столько — верим ей
STD_JOIN_S = 0.25              # сдвиг серий по звуку гуляет: их пары ближе этого — одна и та же
DIFF_PIXEL = 25                # точка кадра у двух серий разная: текст карточки, а не шум сжатия
DIFF_SHARE = 0.005             # … и таких точек в кадре не меньше этой доли
DIFF_TIME = 0.2                # … такую долю плана за границей — картинка у серий своя
DIFF_PAIRS = (0.5, 0.75)       # у какой доли пар серий: до начала (у соседних серий бывает общий пересказ), после
                               # конца (название своё у всех, а имена в титрах опенинга — лишь у части)
PLAN_S = (1.5, 5.5)            # сколько этого плана смотреть: до начала, после конца (карточка — 5 с)
CUT_JOIN_S = 0.1               # склейки серий, подогнанных по кадрам, ближе этого — одна и та же
CARD_OUT_S = 1.5               # картинка ушла за конец по звуку дальше этого — не карточка ли серии там
BLACK_JUMP = 6.0               # скачок в чёрное: тёмный кадр от чёрного отличается слабо
BLACK_OWN_S = 0.6              # своя склейка серии в чёрное ближе этого к общей — её граница

# Титры списком на чёрном
BLACK_PIXEL = 4                # яркость не выше — чистый чёрный (фон, нарисованный программой)
BLACK_SHARE = 0.8              # доля чистого чёрного в кадре — «текст на чёрном»; у тёмных сцен её
                               # не бывает: зерно и цвет держат их выше нуля, чистый — разве что полосы
LIST_WEAK = 0.6                # плотная страница титров (список в две колонки) — от 0,76: внутри
                               # титров такой кадр их не рвёт, но начинать и кончать их не может
LIST_MOST = 0.7                # доля таких кадров в куске, с которой он весь — титры (у сцен не больше 0,4)
LIST_TEXT = 0.99               # чёрного больше — пустой кадр (затемнение), текста на нём нет
LIST_MIN_S = 20.0              # текст на чёрном короче — не титры (затемнение, надпись между сценами)
LIST_GAP_S = 8.0               # светлое между кадрами титров (логотип студии) их не рвёт
LIST_BACK_S = 300.0            # на сколько назад от общего звука титров могут идти титры на чёрном


# --------------------------------------------------------------------------- #
# Звук: совмещение двух отпечатков
# --------------------------------------------------------------------------- #

@dataclass
class Window:
    """Отпечаток окна одной серии."""
    fp: object                 # np.ndarray uint32
    base: float                # секунда файла, с которой начинается окно
    duration: float | None = None      # длительность файла

    def __len__(self) -> int:
        return len(self.fp)

    @property
    def end(self) -> float:
        return self.base + len(self.fp) / IPS


@dataclass
class _Match:
    score: float
    d: int                     # b[k + d] соответствует a[k]
    start: int                 # в отпечатках a
    end: int

    @property
    def length(self) -> int:
        return self.end - self.start


def _planes(fp):
    """Отпечаток → матрица ±1 размером (n, 32): по столбцу на бит."""
    import numpy as np
    bits = ((fp[:, None] >> np.arange(32, dtype=np.uint32)) & 1).astype(np.float32)
    return bits * 2 - 1


def _offsets(a, b, top: int = 6) -> list[int]:
    """Сдвиги, при которых отпечатки похожи сильнее всего, — взаимной корреляцией бит.

    Перебирать все сдвиги по одному долго (и тем дольше, чем шире окно), а
    корреляция через БПФ даёт все сразу. Она находит кандидатов; точную длину
    общего куска на каждом считает _max_run.
    """
    import numpy as np
    na, nb = len(a), len(b)
    n = 1 << int(np.ceil(np.log2(na + nb)))
    fa = np.fft.rfft(_planes(a), n, axis=0)
    fb = np.fft.rfft(_planes(b), n, axis=0)
    c = np.fft.irfft((np.conj(fa) * fb).sum(axis=1), n)       # c[d] = Σ a[k]·b[k+d]
    shifts = np.concatenate((np.arange(0, nb), np.arange(-(na - 1), 0)))
    vals = np.concatenate((c[:nb], c[n - (na - 1):])) if na > 1 else c[:nb]
    out: list[int] = []
    for idx in np.argsort(vals)[::-1][:top * 8]:
        d = int(shifts[idx])
        if all(abs(d - x) > 3 for x in out):
            out.append(d)
            if len(out) >= top:
                break
    return out


def _diag(a, b, d: int):
    """Число различающихся бит вдоль сдвига d → (начало в a, массив)."""
    import numpy as np
    a_s, b_s = (0, d) if d >= 0 else (-d, 0)
    ln = min(len(a) - a_s, len(b) - b_s)
    if ln <= 0:
        return a_s, np.zeros(0, dtype=np.uint8)
    return a_s, np.bitwise_count(a[a_s:a_s + ln] ^ b[b_s:b_s + ln])


def _max_run(bits, bit_thr: int = BIT_THR) -> tuple[float, int, int]:
    """Отрезок с наибольшей суммой весов → (сумма, начало, конец).

    Вес отпечатка — насколько он лучше порога: похожий даёт плюс, непохожий —
    минус. Отрезок с наибольшей суммой и есть общий кусок: короткий сбой внутри
    (реплика поверх музыки) его не рвёт — дальше совпадений больше, чем сбой
    отнял, — а случайное совпадение в стороне к нему не прилипает.
    """
    import numpy as np
    w = np.clip(bit_thr + 0.5 - bits.astype(np.float32), -W_CLIP, W_CLIP)
    c = np.concatenate(([0.0], np.cumsum(w)))
    low = np.minimum.accumulate(c)
    gain = c - low
    e = int(gain.argmax())
    if gain[e] <= 0:
        return 0.0, 0, 0
    s = int(np.flatnonzero(c[:e + 1] == low[e])[-1])
    return float(gain[e]), s, e


def best_match(a, b, bit_thr: int = BIT_THR) -> _Match | None:
    """Самый весомый общий кусок двух отпечатков или None."""
    if len(a) < 2 or len(b) < 2:
        return None
    best = None
    for d0 in _offsets(a, b):
        for d in (d0 - 1, d0, d0 + 1):
            a_s, bits = _diag(a, b, d)
            if not len(bits):
                continue
            score, s, e = _max_run(bits, bit_thr)
            if e > s and (best is None or score > best.score):
                best = _Match(score, d, a_s + s, a_s + e)
    if best is None or best.score < MIN_DENSITY * best.length:
        return None
    return best


# --------------------------------------------------------------------------- #
# Звук: сезон
# --------------------------------------------------------------------------- #

@dataclass
class _Pair:
    """Общий кусок серии с якорем — в секундах файла серии."""
    start: float
    end: float
    shift: float               # t_якоря = t_серии + shift
    cut_start: bool            # начало упёрлось в край окна (серии или якоря)
    cut_end: bool

    @property
    def length(self) -> float:
        return self.end - self.start


@dataclass
class Group:
    """Серии с одной и той же заставкой."""
    ref: int                   # серия-эталон
    start: float               # общие границы — в секундах файла эталона
    end: float
    open_start: bool = False   # начало упирается в край окна (заставка с начала файла)
    open_end: bool = False     # конец упирается в край окна (титры до конца файла)
    members: dict = field(default_factory=dict)      # серия → сдвиг: t_серии = t_эталона + сдвиг

    @property
    def length(self) -> float:
        return self.end - self.start


@dataclass
class Hit:
    """Что нашлось у серии — в секундах файла."""
    start: float
    end: float
    group: int = -1            # номер группы; −1 — совпал только кусок, границы свои
    own_start: float | None = None     # своя граница, если она расходится с общей
    own_end: float | None = None
    open_end: bool = False     # общий звук идёт до конца окна
    exact_start: bool = False  # граница сверена по кадрам
    exact_end: bool = False
    note: str = ""


def _pair(m: _Match, wi: Window, wa: Window) -> _Pair:
    return _Pair(
        start=wi.base + m.start / IPS, end=wi.base + m.end / IPS,
        shift=(wa.base - wi.base) + m.d / IPS,
        cut_start=m.start <= EDGE or m.start + m.d <= EDGE,
        cut_end=m.end >= len(wi) - EDGE or m.end + m.d >= len(wa) - EDGE)


def _median(values) -> float:
    import numpy as np
    return float(np.median(values))


def _visible(group_start: float, group_end: float, shift: float, wi: Window, wr: Window):
    """Какая часть общего куска должна быть видна в окнах серии и эталона (время серии)."""
    lo = max(group_start - shift, wi.base, wr.base - shift)
    hi = min(group_end - shift, wi.end, wr.end - shift)
    return lo, hi


def match_season(windows, min_len_s: float = MIN_LEN_S, bit_thr: int = BIT_THR,
                 max_anchors: int = MAX_ANCHORS):
    """Делит серии на группы с общей заставкой → (находки по сериям, группы).

    windows — Window или None на каждую серию сезона. Находка — Hit или None.
    """
    n = len(windows)
    hits: list[Hit | None] = [None] * n
    groups: list[Group] = []
    valid = [i for i in range(n) if windows[i] is not None and len(windows[i]) > 40]
    if len(valid) < 2:
        return hits, groups
    # На длинных сезонах якоря разбросаны по сезону: и считать меньше, и в каждую
    # половину сезона (свой опенинг) попадает несколько.
    anchors = valid if len(valid) <= max_anchors else valid[:: max(1, len(valid) // max_anchors)]
    min_len = min_len_s * IPS
    pairs: dict[tuple[int, int], _Pair | None] = {}
    raw: dict[tuple[int, int], _Match | None] = {}
    for i in valid:
        for a in anchors:
            if a == i:
                continue
            if (a, i) in raw:                         # якорь с якорем уже сравнивали
                m = raw[(a, i)]
                m = _Match(m.score, -m.d, m.start + m.d, m.end + m.d) if m else None
            else:
                m = best_match(windows[i].fp, windows[a].fp, bit_thr)
                if m is not None and m.length < min_len:
                    m = None
            raw[(i, a)] = m
            pairs[(i, a)] = _pair(m, windows[i], windows[a]) if m else None

    left = set(valid)
    spent: set[int] = set()
    while True:
        cand = [a for a in anchors if a in left and a not in spent]
        if not cand:
            break
        weight = {a: sum(p.length for i in left if i != a and (p := pairs.get((i, a)))) for a in cand}
        r = max(cand, key=lambda a: weight[a])
        if weight[r] <= 0:
            break
        wr = windows[r]
        # Куски во времени эталона. Зерно — самый длинный; общие границы — по тем,
        # кто покрывает его хотя бы наполовину (или обрезан окном).
        segs = {i: (p.start + p.shift, p.end + p.shift, p)
                for i in left if i != r and (p := pairs.get((i, r)))}
        seed = max(segs, key=lambda i: segs[i][1] - segs[i][0])
        s0, e0 = segs[seed][0], segs[seed][1]
        starts, ends, cut_s, cut_e = [], [], 0, 0
        for s, e, p in segs.values():
            ov = min(e, e0) - max(s, s0)
            if ov < 0.5 * (e0 - s0) and not ((p.cut_start or p.cut_end) and ov >= 0.5 * (e - s)):
                continue
            if p.cut_start:
                cut_s += 1
            else:
                starts.append(s)
            if p.cut_end:
                cut_e += 1
            else:
                ends.append(e)
        # Большинство упёрлось в край окна — значит, общий звук идёт до самого края.
        open_start = cut_s > len(starts)
        open_end = cut_e > len(ends)
        g_start = min(s for s, _, _ in segs.values()) if open_start else _median(starts)
        g_end = max(e for _, e, _ in segs.values()) if open_end else _median(ends)
        group = Group(ref=r, start=g_start, end=g_end, open_start=open_start, open_end=open_end)
        for i, (s, e, p) in segs.items():
            lo, hi = _visible(g_start, g_end, p.shift, windows[i], wr)
            ov = min(p.end, g_end - p.shift) - max(p.start, g_start - p.shift)
            if hi - lo < min_len_s * 0.8 or ov < max(min_len_s * 0.8, 0.5 * (hi - lo)):
                continue
            group.members[i] = -p.shift
        if not group.members:
            spent.add(r)
            continue
        group.members[r] = 0.0
        gid = len(groups)
        groups.append(group)
        for i, off in group.members.items():
            hit = Hit(start=g_start + off, end=g_end + off, group=gid, open_end=open_end)
            _own_bounds(hit, i, off, group, anchors, pairs)
            hits[i] = hit
            left.discard(i)

    # Серии вне групп, у которых с сезоном совпал только кусок (например, одно
    # превью следующей серии в конце): границы — свои, по самому длинному совпадению.
    for i in left:
        found = [p for a in anchors if a != i and (p := pairs.get((i, a)))]
        if found:
            p = max(found, key=lambda p: p.length)
            hits[i] = Hit(start=p.start, end=p.end, open_end=p.cut_end,
                          note="совпал только кусок, границы свои")
    return hits, groups


def _own_bounds(hit: Hit, i: int, off: float, group: Group, anchors, pairs) -> None:
    """Свои границы серии — по якорям её же группы; расходятся с общими — запоминаем.

    Своя граница — самая дальняя, какую подтвердил хоть один якорь. У эндинга бывает
    несколько версий (у части серий своё вступление), и группа собирает их по общей
    середине; медиана по якорям отдала бы серии эту середину, а при двух якорях — их
    среднее, которого нет ни у кого. Эталону — тоже: его общая граница — медиана по
    всем сериям, а не его собственная.

    Наружу — не дальше OWN_EXTRA_S: вступления версий расходятся на секунды (Re:Zero —
    13-15 с), а на минуту общий звук двух серий уходит, когда в одной песня эндинга
    началась ещё поверх сцены, — там пропускать нельзя.
    """
    own_s, own_e = [], []
    for a in anchors:
        p = pairs.get((i, a))
        if p is None or a not in group.members:
            continue
        # t_эталона = t_якоря − сдвиг_якоря = t_серии + shift − сдвиг_якоря
        if abs((p.shift - group.members[a]) + off) > 0.5:
            continue                      # с этим якорем совпало что-то другое
        if not p.cut_start:
            own_s.append(p.start)
        if not p.cut_end:
            own_e.append(p.end)
    own_s = [s for s in own_s if s >= hit.start - OWN_EXTRA_S]
    own_e = [e for e in own_e if e <= hit.end + OWN_EXTRA_S]
    if own_s and not group.open_start and abs(min(own_s) - hit.start) > SNAP_TOL_S:
        hit.own_start = min(own_s)
    if own_e and not group.open_end and abs(max(own_e) - hit.end) > SNAP_TOL_S:
        hit.own_end = max(own_e)


def own_bounds_in(hit: Hit, i: int, window: Window, group: Group, windows,
                  bit_thr: int = BIT_THR) -> None:
    """Свои границы серии, чью заставку нашли в другом окне (`match_template`).

    Её обычное окно заставку не застало, пар с сезоном у неё нет — сравниваем это
    окно с сериями группы и дальше как у остальных (`_own_bounds`).
    """
    pairs = {}
    for a in group.members:
        if a < 0 or a == i or windows[a] is None:
            continue
        m = best_match(window.fp, windows[a].fp, bit_thr)
        if m is not None and m.length >= MIN_LEN_S * IPS:
            pairs[(i, a)] = _pair(m, window, windows[a])
    _own_bounds(hit, i, group.members[i], group, [a for _, a in pairs], pairs)


def regroup(group: Group, gid: int, hits: list, windows: dict) -> bool:
    """Сверяет серии группы заново, по окнам пошире {серия: Window | None}; меняет group и hits.

    False — в широких окнах группа не собралась целиком или начинается не там, где прежде:
    тогда всё остаётся как было.
    """
    ids = sorted(group.members)
    if any(windows.get(i) is None for i in ids):
        return False
    found, groups = match_season([windows[i] for i in ids])
    if len(groups) != 1 or len(groups[0].members) != len(ids):
        return False
    new = groups[0]
    # Общее у прежнего куска и нового — одно и то же место серии (допуск — погрешность звука).
    if any(min(h.end, hits[i].end) - max(h.start, hits[i].start) < 0.8 * group.length
           for i, h in zip(ids, found)):
        return False
    group.ref, group.start, group.end = ids[new.ref], new.start, new.end
    group.open_start, group.open_end = new.open_start, new.open_end
    group.members = {ids[k]: off for k, off in new.members.items()}
    for i, h in zip(ids, found):
        h.group = gid
        hits[i] = h
    return True


def match_template(window: Window, group: Group, ref: Window, gid: int = -1,
                   min_len_s: float = MIN_LEN_S, bit_thr: int = BIT_THR,
                   pad_s: float = 3.0) -> tuple[Hit, float] | None:
    """Ищет заставку группы в другом окне серии → (находка, сдвиг к эталону) или None.

    Для серий, у которых заставка не попала в обычное окно (позже или, наоборот,
    в конце серии): окно берётся шире, а искать в нём нужно уже известный кусок.
    """
    lo = max(0, int((group.start - ref.base - pad_s) * IPS))
    hi = min(len(ref), int((group.end - ref.base + pad_s) * IPS) + 1)
    if hi - lo < min_len_s * IPS or window is None or len(window) < 40:
        return None
    tmpl = Window(ref.fp[lo:hi], ref.base + lo / IPS, ref.duration)
    m = best_match(window.fp, tmpl.fp, bit_thr)
    if m is None or m.length < min_len_s * IPS:
        return None
    p = _pair(m, window, tmpl)
    v_lo, v_hi = _visible(group.start, group.end, p.shift, window, tmpl)
    ov = min(p.end, group.end - p.shift) - max(p.start, group.start - p.shift)
    if ov < max(min_len_s, 0.5 * (v_hi - v_lo)):
        return None
    off = -p.shift
    return Hit(start=group.start + off, end=group.end + off, group=gid,
               open_end=group.open_end), off


def after(window: Window | None, t: float) -> Window | None:
    """Окно без того, что идёт до секунды t файла (recap, заставка канала): заставку
    ищем после него."""
    if window is None:
        return None
    k = math.ceil((t - window.base) * IPS)
    if k <= 0:
        return window
    return Window(window.fp[k:], window.base + k / IPS, window.duration)


def is_ident(group: Group) -> bool:
    """Короткий общий кусок с самого начала файла у всех серий группы — заставка
    канала или студии. Сама заставка сериала, если она идёт следом, — отдельный кусок."""
    starts = [group.start + off for key, off in group.members.items() if key >= 0]
    return (bool(starts) and not group.open_end and group.length <= IDENT_MAX_S
            and max(starts) <= START_EPS_S)


def find_ident(windows) -> Group | None:
    """Заставка канала — общий короткий кусок с самого начала файла → группа или None.

    Ищется в первых секундах окон отдельно: в целом окне серия достаётся группе
    самого длинного общего куска, и заставка канала проигрывает интро. Окна, начатые
    не с начала файла (там recap), не смотрим.
    """
    head = [Window(w.fp[:int(HEAD_S * IPS)], w.base, w.duration)
            if w is not None and w.base <= START_EPS_S else None for w in windows]
    _, groups = match_season(head)
    ident = next((g for g in groups if is_ident(g)), None)
    if ident is not None:
        extend_ident(ident, head)
    return ident


def extend_ident(group: Group, windows, min_len_s: float = IDENT_MIN_S) -> None:
    """Дописывает в группу заставки канала серии, у которых она тоже в начале файла:
    серию, у которой нашлась и сама заставка сериала, её группа уже забрала.

    Хватает куска заставки на том же месте файла: картинка у неё одна, а звук в
    первые секунды у части серий бывает свой (или тишина).
    """
    ref = windows[group.ref]
    hi = min(len(ref), int((group.end - ref.base) * IPS) + 1)
    if hi < min_len_s * IPS:
        return
    tmpl = Window(ref.fp[:hi], ref.base, ref.duration)
    for i, win in enumerate(windows):
        if i in group.members or win is None or len(win) < 40:
            continue
        m = best_match(win.fp, tmpl.fp)
        if m is None or m.length < min_len_s * IPS:
            continue
        off = -_pair(m, win, tmpl).shift              # t_серии = t_эталона + off
        if abs(off) <= START_EPS_S:
            group.members[i] = off


# --------------------------------------------------------------------------- #
# Картинка: сверка границы по кадрам
# --------------------------------------------------------------------------- #

@dataclass
class Refined:
    """Граница группы, сверенная по кадрам."""
    tau: float                             # во времени эталона
    times: dict = field(default_factory=dict)    # серия → точное время в её файле
    on_cut: bool = False                   # граница стоит на склейке
    snapped: set = field(default_factory=set)    # у этих время — их собственная склейка
    joined: set = field(default_factory=set)     # у этих серий общая картинка началась позже (кончилась раньше)
    rejected: set = field(default_factory=set)   # у этих общей картинки нет вовсе
    dark: set = field(default_factory=set)       # … и вместо неё — текст на чёрном (титры списком)
    taus: dict = field(default_factory=dict)     # серия → граница её версии картинки, если она своя

    def tau_of(self, key) -> float:
        return self.taus.get(key, self.tau)


def find_cuts(times, frames) -> list[float]:
    """Склейки: время первого кадра нового плана."""
    import numpy as np
    if len(frames) < 3:
        return []
    f = frames.astype(np.float32)
    d = np.abs(f[1:] - f[:-1]).mean(axis=(1, 2))
    out = []
    for k in np.flatnonzero(d > CUT_THR):
        lo = d[max(0, k - 3):k].max() if k > 0 else 0.0
        hi = d[k + 1:k + 4].max() if k + 1 < len(d) else 0.0
        # Скачок должен выделяться над соседями: быстрое движение даёт ряд больших
        # разностей подряд, склейка — одну.
        if d[k] > 2.5 * max(lo, hi, 2.0):
            out.append(float(times[k + 1]))
    return out


def cuts_to_black(times, frames) -> list[float]:
    """Где картинка сменилась чёрным (текст на нём не в счёт) в один кадр."""
    import numpy as np
    if len(frames) < 3:
        return []
    f = frames.astype(np.float32)
    d = np.abs(f[1:] - f[:-1]).mean(axis=(1, 2))
    black = black_share(frames) >= BLACK_SHARE
    out = []
    for k in np.flatnonzero(black[1:] & ~black[:-1] & (d > BLACK_JUMP)):
        # Затемнение подходит к чёрному постепенно, склейка — одним скачком.
        if d[k] > 2.5 * max(float(d[max(0, k - 3):k].max()) if k > 0 else 0.0, 2.0):
            out.append(float(times[k + 1]))
    return out


class _Track:
    """Кадры одной серии вокруг границы — во времени эталона."""

    def __init__(self, offset: float):
        import numpy as np
        self.offset = offset
        self.t = np.zeros(0)                          # время эталона
        self.f = np.zeros((0, FRAME_H, FRAME_W), dtype=np.uint8)
        self.shift = 0.0                              # поправка совмещения по кадрам, с

    def add(self, times, frames) -> None:
        import numpy as np
        if times is None or not len(times):
            return
        t = np.concatenate((self.t, np.asarray(times, dtype=np.float64) - self.offset))
        f = np.concatenate((self.f, frames))
        order = np.argsort(t, kind="stable")
        t, f = t[order], f[order]
        keep = np.concatenate(([True], np.diff(t) > 1e-4))
        self.t, self.f = t[keep], f[keep]

    def on_grid(self, grid):
        """Кадр, который серия показывает в каждый момент сетки → (кадры, есть ли)."""
        import numpy as np
        if not len(self.t):
            return (np.zeros((len(grid), FRAME_H, FRAME_W), dtype=np.uint8),
                    np.zeros(len(grid), dtype=bool))
        t = self.t - self.shift
        idx = np.searchsorted(t, grid + 1e-3, side="right") - 1
        ok = (idx >= 0) & (grid - t[np.clip(idx, 0, len(t) - 1)] < 0.25) & (grid <= t[-1] + 0.05)
        return self.f[np.clip(idx, 0, len(t) - 1)], ok

    def cuts(self) -> list[float]:
        return [c - self.shift for c in find_cuts(self.t, self.f)]

    def blacks(self) -> list[float]:
        return [c - self.shift for c in cuts_to_black(self.t, self.f)]

    def empties(self) -> list[float]:
        """Где с экрана пропало последнее (надпись на чёрном) и остался пустой чёрный кадр."""
        import numpy as np
        if not len(self.t):
            return []
        empty = self.f.max(axis=(1, 2)) <= BLACK_PIXEL
        return [float(self.t[k + 1]) - self.shift for k in np.flatnonzero(empty[1:] & ~empty[:-1])]


def _mad(a, b):
    """Средняя разница яркости кадров попарно: (n, H, W) и (n, H, W) → (n,)."""
    import numpy as np
    return np.abs(a.astype(np.int16) - b.astype(np.int16)).mean(axis=(1, 2))


def _similar(a, b):
    """Кадры попарно те же: (n, H, W) и (n, H, W) → (n,) bool.

    Тот же кадр — это малая разница яркости. Но у заставки бывают варианты в другой
    раскраске, а у серии из другого релиза своя яркость: рисунок тот же, разница
    большая. Поэтому годится и совпадение рисунка (корреляция) — если кадр не
    пустой: у ровного чёрного рисунка нет.
    """
    import numpy as np
    x, y = a.astype(np.float32), b.astype(np.float32)
    xm = x - x.mean(axis=(1, 2), keepdims=True)
    ym = y - y.mean(axis=(1, 2), keepdims=True)
    sx, sy = np.sqrt((xm ** 2).mean(axis=(1, 2))), np.sqrt((ym ** 2).mean(axis=(1, 2)))
    limit = np.minimum(SIM_THR, np.maximum(SIM_FLAT, SIM_REL * np.maximum(sx, sy)))
    same = np.abs(x - y).mean(axis=(1, 2)) <= limit
    textured = (sx >= 8.0) & (sy >= 8.0)
    corr = (xm * ym).mean(axis=(1, 2)) / np.maximum(sx * sy, 1e-6)
    return same | (textured & (corr >= CORR_THR))


def _align(track: _Track, grid, ref_frames, ref_ok) -> None:
    """Подгоняет серию к эталону по кадрам: звук совмещает их с точностью ~0,1 с."""
    import numpy as np
    scores = {}
    for step in range(-ALIGN_STEPS, ALIGN_STEPS + 1):
        track.shift = step * GRID
        fr, ok = track.on_grid(grid)
        both = ok & ref_ok
        if both.sum() < 12:
            continue
        # Разница обрезана сверху: там, где картинка у серий разная, она велика при
        # любом сдвиге и не должна перевешивать склейки и движение в общей части.
        scores[step] = float(np.minimum(_mad(fr[both], ref_frames[both]), 20.0).mean())
    track.shift = 0.0
    if 0 not in scores:
        return
    best = min(scores, key=lambda s: (round(scores[s], 3), abs(s)))
    # Сдвигаем, только если это заметно лучше: на неподвижной картинке все сдвиги равны.
    if scores[0] - scores[best] >= 0.15:
        track.shift = best * GRID


def _clean(mask, fill: int, drop: int):
    """Заполняет короткие дыры в True и убирает короткие всплески True."""
    import numpy as np
    out = mask.copy()
    for value, limit in ((False, fill), (True, drop)):
        edges = np.flatnonzero(np.diff(np.concatenate(([False], out == value, [False]))
                                       .astype(np.int8)))
        for s, e in zip(edges[0::2], edges[1::2]):
            if e - s <= limit and s > 0 and e < len(out):
                out[s:e] = not value
    return out


def _consensus(tracks: dict, grid):
    """По сетке: общий кадр серий и у какой доли серий он на экране."""
    import numpy as np
    stack, oks = [], []
    for tr in tracks.values():
        fr, ok = tr.on_grid(grid)
        stack.append(fr)
        oks.append(ok)
    x = np.stack(stack).astype(np.float32)            # (серии, сетка, H, W)
    ok = np.stack(oks)
    x[~ok] = np.nan
    with np.errstate(all="ignore"):
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            med = np.nanmedian(x, axis=0)             # (сетка, H, W)
            mad = np.abs(x - med).mean(axis=(2, 3))   # (серии, сетка)
            limit = np.minimum(SIM_THR, np.maximum(SIM_FLAT, SIM_REL * np.nanstd(med, axis=(1, 2))))
            same = (mad <= limit) & ok
    have = ok.sum(axis=0)
    common = (have >= 2) & (same.sum(axis=0) >= np.maximum(2, np.ceil(MAJORITY * have)))
    return med, same, common


def _probe(members: dict) -> tuple[list[int], int]:
    """Серии, по которым ищется общая граница, и эталон среди них.

    Они разбросаны по всей группе: особенные серии (финал, первая) обычно стоят рядом,
    и взятые подряд они оказались бы в пробе большинством.
    """
    ids = sorted(members)
    count = min(PROBE, len(ids))
    probe = sorted({ids[int(round(k * (len(ids) - 1) / max(1, count - 1)))] for k in range(count)})
    if 0.0 not in [members[i] for i in ids]:
        return probe, probe[0]
    ref = next(i for i in ids if members[i] == 0.0)   # эталон — в пробе обязательно
    if ref not in probe:
        probe[0] = ref
    return probe, ref


def _span(tau: float, start: bool) -> tuple[float, float]:
    """Окно вокруг границы по звуку, с которого начинается сверка."""
    return (tau - 3.0, tau + 4.0) if start else (tau - 8.0, tau + 3.0)


def _request(i, off: float, lo: float, hi: float):
    """Запрос кадров серии: с запасом по краям — первый кадр куска приходит чуть позже
    запрошенного начала, и без запаса край окна выглядел бы «картинки нет»."""
    return i, lo - 0.3 + off, hi + 0.3 + off


def _cut_clusters(cuts: dict) -> list[list[tuple[float, int]]]:
    """Склейки серий {серия: [время эталона]} → общие: списки (время, серия)."""
    out: list[list[tuple[float, int]]] = []
    for c, i in sorted((c, i) for i, cs in cuts.items() for c in cs):
        if out and c - out[-1][-1][0] <= CUT_JOIN_S:
            out[-1].append((c, i))
        else:
            out.append([(c, i)])
    return out


def standard_pair(members: dict, t_start: float, t_end: float, frames_fn,
                  debug=None) -> tuple[float, float, dict, dict] | None:
    """Границы заставки стандартной длины → (начало, конец, подтвердившие, остальные).

    t_start, t_end — границы группы по звуку; времена ответа — эталона. Подтвердившие — серии
    с обеими своими склейками: {серия: (начало, конец) в её файле}. Остальные — те, у кого
    склейки нет с одной стороны или с обеих (сцена перед опенингом ушла в затемнение): None
    вместо неё. Что у них там заставка, ещё должна подтвердить картинка (`standard_guess`).

    Опенинг и эндинг аниме — ровно 90 с, от склейки до склейки. Сверка картинки этого не
    знает и ошибается там, где общее не кончается вместе с заставкой: за опенингом идёт
    карточка с названием серии (фон и джингл у всех одни, а мелкий текст разницы почти не
    даёт), а начало у части серий нарисовано по-своему. Склейки, общие для серий и
    стоящие ровно в 90 с друг от друга, случайностью не бывают: снаружи у серий свои
    сцены, и сменяться в один и тот же момент песни им незачем. Кроме одного случая —
    склеек внутри заставки подлиннее: поэтому снаружи от пары картинка у серий должна
    различаться (сцена, название на карточке), а не продолжаться общая.
    """
    import numpy as np
    if len(members) < 2:
        return None
    probe, _ = _probe(members)

    def cuts_of(who, spans):
        """Склейки серий (и уход в чёрное) в их окнах — во времени эталона."""
        got = frames_fn([_request(i, members[i], *spans) for i in who])
        return {i: sorted({round(c - members[i], 4) for c in find_cuts(*g) + cuts_to_black(*g)})
                for i, g in zip(who, got) if g is not None}

    def own_pairs(a, b):
        return [(x, y) for x in a for y in b if STD_LEN_S[0] <= y - x <= STD_LEN_S[1]]

    def apart(at, start) -> bool:
        """План снаружи от границы у серий разный: другая сцена или хотя бы своё название."""
        side, seen = -1 if start else 1, []
        lo, hi = (at - PLAN_S[0], at + 0.5) if start else (at - 0.5, at + PLAN_S[1])
        for i, g in zip(probe, frames_fn([_request(i, members[i], lo, hi) for i in probe])):
            if g is None:
                continue
            tr = _Track(members[i])
            tr.add(*g)
            cuts = tr.cuts() + tr.blacks()
            # Совмещаем серии по их склейкам на самой границе — звук для этого грубоват.
            own = [c for c in cuts if abs(c - at) <= STD_JOIN_S]
            tr.shift = min(own, key=lambda c: abs(c - at)) - at if own else 0.0
            # … и смотрим до следующей склейки: дальше и у общей картинки может начаться своё.
            far = [side * (c - tr.shift - at) for c in cuts]
            seen.append((tr, min([d for d in far if d > 0.1], default=math.inf)))
        votes = []
        for (x, x_far), (y, y_far) in zip(seen, seen[1:]):
            grid = at + side * np.arange(0.1, min(PLAN_S[0 if start else 1], x_far, y_far) - 0.05, GRID)
            if len(grid) < 3:
                continue
            if (share := _differs(x, y, grid)) is not None:
                votes.append(share >= DIFF_TIME)
        if debug:
            debug(f"{'перед началом' if start else 'после конца'} {at:.2f} картинка у серий своя: "
                  f"{sum(votes)} из {len(votes)}")
        return bool(votes) and float(np.mean(votes)) >= DIFF_PAIRS[0 if start else 1]

    starts = cuts_of(probe, _span(t_start, True))
    starts = {i: [c for c in cs if -STD_START_S[0] <= c - t_start <= STD_START_S[1]] for i, cs in starts.items()}
    if not any(starts.values()):
        return None
    ends = cuts_of(probe, _span(t_end, False))
    ends = {i: [c for c in cs if -STD_END_S[0] <= c - t_end <= STD_END_S[1]] for i, cs in ends.items()}
    # Длина сверяется внутри серии, там она точна до кадра, а вместе пары серий собираются с
    # запасом: сдвиг между сериями известен только по звуку.
    found = sorted((a, b, i) for i in starts.keys() & ends.keys() for a, b in own_pairs(starts[i], ends[i]))
    groups: list[list[tuple[float, float, int]]] = []
    for pair in found:
        if groups and pair[0] - groups[-1][0][0] <= STD_JOIN_S:
            groups[-1].append(pair)
        else:
            groups.append([pair])
    have = len(starts.keys() & ends.keys())
    best = None
    for g in groups:
        s, e = (float(np.median([p[k] for p in g])) for k in (0, 1))
        paired = len({i for _, _, i in g})
        few, many = sorted(sum(any(abs(c - at) <= STD_JOIN_S for c in cs) for cs in cuts.values())
                           for cuts, at in ((starts, s), (ends, e)))
        if paired < 2 or many < STD_STRONG * have or few < STD_WEAK * have:
            continue
        if (best is None or (paired, few + many) > best[0]) and apart(s, True) and apart(e, False):
            best = (paired, few + many), s, e
    if best is None:
        return None
    _, s, e = best
    # Остальные серии — по своим склейкам у найденных границ.
    rest = [i for i in sorted(members) if i not in probe]
    if rest:
        starts.update(cuts_of(rest, (s - 2.5, s + 2.5)))
        ends.update(cuts_of(rest, (e - 2.5, e + 2.5)))
    own, half = {}, {}
    for i, off in members.items():
        pairs = [(a, b) for a, b in own_pairs(starts.get(i, []), ends.get(i, []))
                 if abs(a - s) <= 2 * STD_JOIN_S and abs(b - e) <= 2 * STD_JOIN_S]
        if pairs:
            a, b = min(pairs, key=lambda p: abs(p[0] - s) + abs(p[1] - e))
            own[i] = (a + off, b + off)
            continue
        near = [min((c for c in cuts.get(i, []) if abs(c - at) <= 2 * STD_JOIN_S),
                    key=lambda c: abs(c - at), default=None) for cuts, at in ((starts, s), (ends, e))]
        half[i] = tuple(None if c is None else c + off for c in near)
    if debug:
        debug(f"стандартная длина: {s:.2f}-{e:.2f}, своими склейками - серии {sorted(own)}")
    return s, e, own, half


def standard_guess(std, side: str, first: Refined | None = None) -> dict:
    """Где искать границу сериям, не подтвердившим пару своими склейками → {серия: время}.

    Сначала — своя склейка у этой границы, потом длина: конец — от начала, которое уже
    сверено (first), начало — от склейки в конце.
    """
    s, e, _, half = std
    out = {}
    for i, (a, b) in half.items():
        if side == "start":
            got = a if a is not None else None if b is None else b - (e - s)
        elif b is not None:
            got = b
        else:
            got = first.times[i] + (e - s) if first and i in first.times and i not in first.joined else None
        if got is not None:
            out[i] = got
    return out


def refine_boundary(members: dict, tau: float, side: str, frames_fn, stop=None,
                    debug=None, inner_limit: float = 80.0, trusted=(),
                    fixed: float | None = None, known=None, likely=None,
                    card: bool = False) -> Refined | None:
    """Сверяет границу группы по кадрам; параметры — как у _refine.

    Под одну и ту же песню картинка у серий бывает разной: начало опенинга
    перерисовали с середины сезона, а эндинг у части серий начинается поверх сцены.
    Общей картинки у границы тогда нет, и сверка уходит внутрь заставки — туда, где
    версии сходятся. Поэтому серии, чья граница оказалась далеко от звука, сравниваются
    между собой: одна картинка на одном месте песни хотя бы у двух серий — заставка, а
    не сцена (сцена у каждой своя). Граница каждой такой версии сверяется отдельно.
    """
    out = _refine(members, tau, side, frames_fn, stop, debug, inner_limit, trusted, fixed, known, likely, card)
    if fixed is not None:
        return out                        # граница одна на все версии картинки

    def depth(i) -> float:
        """На сколько граница серии глубже внутрь заставки, чем звук."""
        if out is None or i not in out.times:
            return math.inf
        d = out.times[i] - members[i] - tau
        return d if side == "start" else -d

    late = {i: depth(i) for i in sorted(members) if depth(i) > VERSION_IN_S}
    if len(late) < 2 or (stop and stop()):
        return out
    versions = []
    for ids in _versions({i: members[i] for i in late}, tau, side, frames_fn, min(late.values())):
        ver = _refine({i: members[i] for i in ids}, tau, side, frames_fn, stop, debug,
                      inner_limit, trusted)
        if debug:
            debug(f"версия картинки у серий {ids}: {None if ver is None else round(ver.tau, 2)}")
        # Своя картинка версии идёт от самого звука — далеко от него её граница не бывает.
        if ver is not None and abs(ver.tau - tau) <= VERSION_IN_S + 1.0:
            versions.append(ver)
    if not versions:
        return out
    if out is None:
        out = Refined(tau=versions[0].tau, on_cut=versions[0].on_cut)
    for ver in versions:
        for i in ver.times.keys() - ver.joined:
            out.times[i], out.taus[i] = ver.times[i], ver.tau
            for known in (out.joined, out.rejected, out.dark, out.snapped):
                known.discard(i)
            if i in ver.snapped:
                out.snapped.add(i)
    # Остальные сошлись с сезоном позже, чем вступила музыка: у них там своя сцена. На
    # несколько секунд — обычное дело, а заметно позже — повод посмотреть.
    out.joined |= {i for i, d in late.items()
                   if i in out.times and i not in out.taus and d > VERSION_LATE_S}
    return out


def _versions(members: dict, tau: float, side: str, frames_fn, room: float) -> list[list[int]]:
    """Серии с одной и той же картинкой у границы → списки их номеров, от двух в каждом.

    Сравниваются секунды заставки сразу за границей по звуку; room — на какой глубине
    картинка уже общая у всех: дальше версии не различить.
    """
    import numpy as np
    reach = min(0.5 + VERSION_WIN_S, room - 0.2)
    lo, hi = (tau + 0.5, tau + reach) if side == "start" else (tau - reach, tau - 0.5)
    grid = np.arange(lo, hi, GRID)
    ids = sorted(members)
    tracks = {i: _Track(members[i]) for i in ids}
    # Запас по краям — на подгонку серии к серии (ALIGN_STEPS) и на первый кадр куска.
    got = frames_fn([(i, lo - 1.3 + members[i], hi + 1.3 + members[i]) for i in ids])
    for i, g in zip(ids, got):
        if g is not None:
            tracks[i].add(*g)
    out: list[list[int]] = []
    for i in ids:
        for ver in out:
            ref, ref_ok = tracks[ver[0]].on_grid(grid)
            _align(tracks[i], grid, ref, ref_ok)
            fr, ok = tracks[i].on_grid(grid)
            tracks[i].shift = 0.0
            # Пустой кадр похож на любой пустой: сравниваем только кадры с рисунком.
            seen = ok & ref_ok & (ref.std(axis=(1, 2)) >= 8.0)
            if seen.sum() < 25:
                continue
            limit = np.minimum(SIM_THR, SIM_REL * ref[seen].std(axis=(1, 2)))
            if (_mad(fr[seen], ref[seen]) <= limit).mean() >= VERSION_SAME:
                ver.append(i)
                break
        else:
            out.append([i])
    return [ver for ver in out if len(ver) >= 2]


def _refine(members: dict, tau: float, side: str, frames_fn, stop, debug,
            inner_limit: float, trusted, fixed: float | None = None,
            known=None, likely=None, card: bool = False) -> Refined | None:
    """Сверяет по кадрам границу серий, у которых картинка заставки одна.

    members — серия → сдвиг к эталону; tau — граница по звуку во времени эталона;
    side — "start" (перед границей серия, после — заставка) или "end" (наоборот).
    frames_fn([(серия, t0, t1), …]) → [(времена, кадры) | None, …] — кадры кусков
    файлов. None — сверить не вышло: общей картинки у границы нет.

    inner_limit — как далеко внутрь заставки искать, где картинка серии сходится с
    остальными, если у самой границы она своя (титры поверх сцены).

    trusted — серии, у которых эта заставка уже подтверждена на другой границе: им,
    чтобы подтвердить и эту, хватает собственной склейки на том же месте. Так
    узнаётся конец заставки в другой раскраске, уходящей в ровный цвет: картинку
    там сравнить не с чем.

    fixed — граница уже известна (`standard_pair`): общую не ищем, только сверяем с ней
    серии; known — время границы у серий, которые подтвердили её своими склейками; likely —
    у тех, кому осталось подтвердить её картинкой.

    card — за заставкой может идти карточка с названием серии (опенинг): общая картинка,
    ушедшая дальше звука, проверяется, не карточка ли это.
    """
    import numpy as np
    if len(members) < 2:
        return None
    start = side == "start"
    ids = sorted(members)
    probe, ref = _probe(members)
    tracks = {i: _Track(members[i]) for i in probe}

    def fetch(who, lo, hi):
        res = frames_fn([_request(i, members[i], lo, hi) for i in who])
        for i, got in zip(who, res):
            if got is not None:
                tracks[i].add(*got)

    lo, hi = _span(tau, start)
    lo0, hi0 = lo, hi
    fetch(probe, lo, hi)
    edge = int(round(0.5 / GRID))
    tau_c = fixed
    on_black = False                                  # за границей — текст на чёрном, имена свои
    if fixed is not None:
        side_grid = np.arange(fixed, hi, GRID) if start else np.arange(lo, fixed, GRID)
        ref_frames, ref_ok = tracks[ref].on_grid(side_grid)
        for i in probe:
            if i != ref:
                _align(tracks[i], side_grid, ref_frames, ref_ok)
    while fixed is None:
        if stop and stop():
            return None
        grid = np.arange(lo, hi, GRID)
        ref_frames, ref_ok = tracks[ref].on_grid(grid)
        for i in probe:
            if i != ref:
                _align(tracks[i], grid, ref_frames, ref_ok)
        _, _, common = _consensus(tracks, grid)
        common = _clean(common, fill=int(round(0.75 / GRID)), drop=int(round(0.3 / GRID)))
        # Смотрим снаружи внутрь: у начала «снаружи» — раньше, у конца — позже.
        c = common if start else common[::-1]
        if not c[-edge:].all():
            # Внутри, у края окна, картинка ещё разная: общий звук начался раньше
            # общей картинки (музыка титров поверх сцены, карточка серии) — смотрим глубже.
            if (hi - hi0 if start else lo0 - lo) >= (SEARCH_IN_START_S if start else SEARCH_IN_END_S):
                return None
            if start:
                fetch(probe, hi, hi + 10.0)
                hi += 10.0
            else:
                fetch(probe, lo - 10.0, lo)
                lo -= 10.0
            continue
        if c.all():
            # Картинка общая во всём окне: звук начал совпадать позже картинки
            # (озвучка поверх начала титров) — смотрим дальше наружу.
            if (lo0 - lo if start else hi - hi0) >= SEARCH_OUT_S:
                return None
            if start:
                fetch(probe, lo - 10.0, lo)
                lo -= 10.0
            else:
                fetch(probe, hi, hi + 10.0)
                hi += 10.0
            continue
        j = int(np.flatnonzero(~c)[-1]) + 1           # первый общий кадр, считая снаружи
        tau_c = float(grid[j]) if start else float(grid[len(grid) - 1 - j]) + GRID
        # Подгонка по всему окну видит и то, что снаружи границы, — а там у каждой
        # серии своё, и тёмная сцена «совпадает» с чёрным началом титров при любом
        # сдвиге. Подгоняем заново только по общей части и уточняем границу.
        side_grid = grid[grid >= tau_c] if start else grid[grid < tau_c]
        if len(side_grid) >= 25:
            ref_frames, ref_ok = tracks[ref].on_grid(side_grid)
            for i in probe:
                if i != ref:
                    _align(tracks[i], side_grid, ref_frames, ref_ok)
            _, _, common = _consensus(tracks, grid)
            common = _clean(common, fill=int(round(0.75 / GRID)), drop=int(round(0.3 / GRID)))
            c = common if start else common[::-1]
            if c[-edge:].all() and not c.all():
                j = int(np.flatnonzero(~c)[-1]) + 1
                tau_c = float(grid[j]) if start else float(grid[len(grid) - 1 - j]) + GRID
        if debug:
            debug(f"окно {lo:.2f}-{hi:.2f}, общая картинка {'с' if start else 'до'} {tau_c:.2f}; "
                  f"поправки {[round(tracks[i].shift, 2) for i in probe]}")
        if start:
            q = _black_start(tracks, tau, tau_c)
            if q is not None:
                if debug:
                    debug(f"до общей картинки - текст на чёрном, с {q:.2f}")
                tau_c, on_black = q, True
        elif card and tau_c - tau > CARD_OUT_S and _is_card(tracks, tau + 0.3, tau_c - 0.1):
            # Музыка кончилась вместе с заставкой, дальше — карточка: граница у звука, на
            # общей склейке или там, где с экрана пропала последняя надпись.
            seen = {i: [c for c in tr.cuts() + tr.blacks() + tr.empties() if tau - 1.0 <= c <= tau + CARD_OUT_S]
                    for i, tr in tracks.items()}
            need = max(2, int(np.ceil(MAJORITY * len(tracks))))
            ends = [float(np.median([c for c, _ in cl])) for cl in _cut_clusters(seen) if len({i for _, i in cl}) >= need]
            q = min(ends, key=lambda c: abs(c - tau), default=None)
            if debug:
                debug(f"за концом по звуку - карточка серии, граница {q}")
            if q is None:
                return None
            own = {i: min(cs, key=lambda c: abs(c - q)) + tracks[i].shift + members[i] for i, cs in seen.items()
                   if any(abs(c - q) <= STD_JOIN_S for c in cs)}
            return _refine(members, tau, side, frames_fn, stop, debug, inner_limit, trusted, fixed=q, likely=own)
        break

    # Остальные серии — только вокруг найденной границы.
    rest = [i for i in ids if i not in tracks]
    for i in rest:
        tracks[i] = _Track(members[i])
    w_lo, w_hi = tau_c - 2.5, tau_c + 2.5
    if rest:
        fetch(rest, w_lo, w_hi)
    grid = (np.arange(tau_c, min(hi, w_hi), GRID) if start
            else np.arange(max(lo, w_lo), tau_c, GRID))        # только общая часть
    probe_tracks = {i: tracks[i] for i in probe}
    med, _, _ = _consensus(probe_tracks, grid)
    med_ok = ~np.isnan(med).any(axis=(1, 2))
    med_u8 = np.nan_to_num(med).astype(np.uint8)
    for i in rest:
        _align(tracks[i], grid, med_u8, med_ok)

    # Склейки, общие для серий.
    cuts = {i: tr.cuts() for i, tr in tracks.items()}
    have = sum(1 for tr in tracks.values() if len(tr.t))
    need = max(2, int(np.ceil(MAJORITY * have)))
    clusters = _cut_clusters({i: [c for c in cs if w_lo <= c <= w_hi] for i, cs in cuts.items()})
    shared = [float(np.median([c for c, _ in cl])) for cl in clusters
              if len({i for _, i in cl}) >= need]
    if debug:
        debug(f"общие склейки у границы: {[round(q, 2) for q in shared]}")
    near = [q for q in shared if abs(q - tau_c) <= 0.3]
    before = [q for q in shared if tau_c - 1.6 <= q < tau_c - 0.3]
    if fixed is not None or on_black:
        tau_b, on_cut = tau_c, True
    elif near:
        tau_b, on_cut = min(near, key=lambda q: abs(q - tau_c)), True
    elif before and not start:
        # План начался общим кадром и разошёлся (пустая карточка, на которой затем
        # появляется название серии) — граница на его начале.
        tau_b, on_cut = max(before), True
    else:
        tau_b, on_cut = tau_c, False

    out = Refined(tau=tau_b, on_cut=on_cut)
    inner = np.arange(tau_b + 0.1, tau_b + 1.6, GRID) if start else np.arange(tau_b - 1.6, tau_b - 0.1, GRID)
    med_in, _, _ = _consensus(probe_tracks, inner)
    in_ok = ~np.isnan(med_in).any(axis=(1, 2))
    med_in = np.nan_to_num(med_in).astype(np.uint8)
    in_black = in_ok & (start and (on_black or black_share(med_in) >= BLACK_SHARE))
    pending = []
    known, likely = known or {}, likely or {}

    samples = []                          # картинка у известной границы: общая и каждой подтвердившей серии
    if fixed is not None:
        near_grid = np.arange(tau_b + 0.1, tau_b + 2.4, GRID) if start else np.arange(tau_b - 2.4, tau_b - 0.1, GRID)
        med_near, _, _ = _consensus(probe_tracks, near_grid)
        samples.append((np.nan_to_num(med_near).astype(np.uint8), ~np.isnan(med_near).any(axis=(1, 2))))
        for j in known:
            if len(tracks[j].t):
                kept, tracks[j].shift = tracks[j].shift, known[j] - members[j] - tau_b
                samples.append(tracks[j].on_grid(near_grid))
                tracks[j].shift = kept

    def place(i, sure: bool) -> bool:
        """Ставит границу серии, когда сама граница уже известна; sure — картинка уже сошлась."""
        guess = likely[i] - members[i] - tau_b if i in likely else tracks[i].shift
        share, shift = _fit(tracks[i], samples, near_grid, guess if abs(guess) <= 2 * STD_JOIN_S else 0.0)
        if not sure and share < 0.5:
            return False
        out.times[i] = tau_b + shift + members[i]
        out.snapped.add(i)
        return True

    for i, tr in tracks.items():
        if i in known:
            out.times[i] = known[i]
            out.snapped.add(i)
            continue
        if not len(tr.t):
            continue                      # кадров серии нет — по картинке о ней сказать нечего
        fr, ok = tr.on_grid(inner)
        # Серия подтверждает границу, если внутри от неё показывает ту же картинку.
        # Соседний кадр тоже годится: на мелькающей заставке сетка у двух серий
        # попадает то на один кадр, то на соседние.
        same = np.zeros(len(inner), dtype=bool)
        for k in (-1, 0, 1):
            a, b = slice(max(0, k), len(inner) + min(0, k)), slice(max(0, -k), len(inner) - max(0, k))
            good = ok[a] & in_ok[b]
            hit = np.zeros(good.shape, dtype=bool)
            hit[good] = _similar(fr[a][good], med_in[b][good])
            same[a] |= hit
        # Текст на чёрном: имена у серий разные, общее — сам чёрный фон.
        same |= ok & in_black & (black_share(fr) >= BLACK_SHARE)
        if ok.sum() >= 8 and same[ok].mean() >= 0.5:
            if fixed is not None:
                place(i, sure=True)
                continue
            t = tau_b
            if on_cut:
                own = [c for c in cuts[i] if abs(c - tau_b) <= 0.2]
                if not own and start and in_black[:5].all():
                    # По неподвижному тексту серию к эталону не подогнать — только по
                    # самой склейке в чёрное.
                    own = [c for c in tr.blacks() if abs(c - tau_b) <= BLACK_OWN_S]
                if own:
                    t = min(own, key=lambda c: abs(c - tau_b))
                    out.snapped.add(i)
            out.times[i] = t + tr.shift + members[i]
            continue
        if on_cut and i in trusted:
            own = [c for c in cuts[i] if abs(c - tau_b) <= 0.25]
            if own:
                out.times[i] = min(own, key=lambda c: abs(c - tau_b)) + tr.shift + members[i]
                out.snapped.add(i)
                continue
        pending.append(i)
    if len(out.times) < 2:
        return None

    # У кого картинка у границы своя: заставка может идти поверх сцены, а общая
    # картинка начаться позже. Ищем, где серия сходится с эталоном; нигде — заставки
    # в привычном виде у неё нет.
    anchor = ref if ref in out.times else next(iter(out.times))
    for i in pending:
        if stop and stop():
            break
        if fixed is not None and place(i, sure=False):
            continue
        t = _join(tracks[anchor], tracks[i], tau_b, start, inner_limit,
                  lambda lo, hi, i=i: fetch([anchor, i], lo, hi))
        if t is None:
            out.rejected.add(i)
            if _is_dark(tracks[i], tau_b, start, inner_limit):
                out.dark.add(i)
        else:
            out.times[i] = t + tracks[i].shift + members[i]
            out.joined.add(i)
    return out


def _differs(x: _Track, y: _Track, grid) -> float | None:
    """Какую долю времени картинка двух серий различается хотя бы мелочью (надписью)."""
    import numpy as np
    fx, ok = x.on_grid(grid)
    differs = np.ones(len(grid), dtype=bool)
    for k in (-GRID, 0.0, GRID):              # кадры серий не на одной сетке: соседний — тот же
        fy, y_ok = y.on_grid(grid + k)
        d = np.abs(fx.astype(np.int16) - fy.astype(np.int16))
        differs &= (d > DIFF_PIXEL).mean(axis=(1, 2)) >= DIFF_SHARE
        ok = ok & y_ok
    return float(differs[ok].mean()) if ok.any() else None


def _is_card(tracks: dict, lo: float, hi: float) -> bool:
    """Общая картинка куска — карточка серии: фон у всех один, а надпись у каждой своя."""
    import numpy as np
    grid = np.arange(lo, hi, GRID)
    seen = [tr for tr in tracks.values() if len(tr.t)]
    votes = [share >= DIFF_TIME for x, y in zip(seen, seen[1:])
             if (share := _differs(x, y, grid)) is not None]
    return bool(votes) and float(np.mean(votes)) >= DIFF_PAIRS[1]


def _black_start(tracks: dict, tau: float, tau_c: float) -> float | None:
    """Заставка начинается с текста на чёрном, а общая картинка проступает позже → где
    она началась на самом деле, или None.

    Имена в титрах у серий свои, поэтому общей картинки там нет, но склейка в чёрное у
    всех на одном месте песни. Серия, у которой сцена сама ушла в затемнение, склейки не
    даёт — она не за и не против.
    """
    import numpy as np
    if tau_c - tau < 1.0:
        return None
    votes = {i: [c for c in tr.blacks() if tau - 0.7 <= c < tau_c - 0.3] for i, tr in tracks.items()}

    def black_at(i, lo, hi) -> bool:
        t = tracks[i].t - tracks[i].shift
        f = tracks[i].f[(t >= lo) & (t < hi)]
        return len(f) > 0 and float((black_share(f) >= BLACK_SHARE).mean()) >= 0.8

    for cl in _cut_clusters(votes):
        q = float(np.median([c for c, _ in cl]))
        who = {i for _, i in cl}
        voters = [i for i, tr in tracks.items() if len(tr.t) and (i in who or not black_at(i, q - 0.15, q - 0.02))]
        need = max(2, int(np.ceil(MAJORITY * len(voters))))
        if len(who) >= need and sum(black_at(i, q + 0.1, q + 1.0) for i in who) >= need:
            return q
    return None


def _fit(track: _Track, refs, grid, guess: float) -> tuple[float, float]:
    """Насколько картинка серии похожа на образцы и при каком её сдвиге → (сходство, сдвиг).

    guess — сдвиг по склейке самой серии. Он остаётся, если при нём картинка похожа не хуже,
    чем при любом другом: склейка могла оказаться и не границей, а сменой плана внутри
    заставки (серия, которая прямо с опенинга начинается, склейки на границе не даёт).
    Подбирается само сходство, а не разница яркости (`_align`): первые кадры заставки тёмные
    и мелькают, и наименьшая разница там бывает не на своём месте.
    """
    kept = track.shift

    def score(shift: float) -> float:
        track.shift = shift
        fr, ok = track.on_grid(grid)
        shares = [0.0]
        for ref, ref_ok in refs:
            # Пустой кадр похож на любой пустой: сравниваем только кадры с рисунком.
            both = ok & ref_ok & (ref.std(axis=(1, 2)) >= 8.0)
            if both.sum() >= 25:
                shares.append(float(_similar(fr[both], ref[both]).mean()))
        return max(shares)

    steps = int(round(2 * STD_JOIN_S / GRID))
    best, _, shift = max((score(k * GRID), -abs(k * GRID - guess), k * GRID) for k in range(-steps, steps + 1))
    own = score(guess)
    track.shift = kept
    return (max(best, own), guess) if own >= best - FIT_SLACK else (best, shift)


def _is_dark(track: _Track, tau_b: float, start: bool, limit: float) -> bool:
    """Серия показывает текст на чёрном фоне — титры списком, а не сцену."""
    import numpy as np
    lo, hi = (tau_b + 2.0, tau_b + limit) if start else (tau_b - limit, tau_b - 2.0)
    pick = (track.t >= lo) & (track.t <= hi)
    if pick.sum() < 50:
        return False
    luma = track.f[pick].mean(axis=(1, 2))
    return float(np.median(luma)) < DARK_LUMA and float((luma < DARK_LUMA * 1.5).mean()) > 0.85


def _join(ref: _Track, track: _Track, tau_b: float, start: bool, limit: float, fetch) -> float | None:
    """Где серия начинает (или перестаёт) показывать то же, что эталон, — время эталона."""
    import numpy as np
    lo, hi = (tau_b - 1.0, tau_b + 12.0) if start else (tau_b - 12.0, tau_b + 1.0)
    lo0, hi0 = lo, hi
    fetch(lo, hi)
    need = int(round(2.0 / GRID))
    while True:
        grid = np.arange(lo, hi, GRID)
        rf, rok = ref.on_grid(grid)
        _align(track, grid, rf, rok)
        fr, ok = track.on_grid(grid)
        both = ok & rok
        same = np.zeros(len(grid), dtype=bool)
        same[both] = _similar(fr[both], rf[both])
        # Чёрный кадр похож на любой чёрный: сходиться серия должна на картинке.
        same &= rf.std(axis=(1, 2)) >= 8.0
        same = _clean(same, fill=int(round(0.75 / GRID)), drop=int(round(0.3 / GRID)))
        c = same if start else same[::-1]
        edges = np.flatnonzero(np.diff(np.concatenate(([False], c, [False])).astype(np.int8)))
        for s, e in zip(edges[0::2], edges[1::2]):
            if e - s >= need:
                t = float(grid[s]) if start else float(grid[len(grid) - 1 - s]) + GRID
                own = [x for x in track.cuts() if abs(x - t) <= 0.2]
                return min(own, key=lambda x: abs(x - t)) if own else t
        if (hi - hi0 if start else lo0 - lo) >= limit:
            return None
        if start:
            fetch(hi, hi + 12.0)
            hi += 12.0
        else:
            fetch(lo - 12.0, lo)
            lo -= 12.0


# --------------------------------------------------------------------------- #
# Картинка: титры списком на чёрном
# --------------------------------------------------------------------------- #

def black_share(frames):
    """Доля чистого чёрного в каждом кадре: (n, H, W) → (n,)."""
    import numpy as np
    return (np.asarray(frames) <= BLACK_PIXEL).mean(axis=(1, 2))


def list_run(times, frames, min_len: float = LIST_MIN_S, gap: float = LIST_GAP_S):
    """Последний кусок «текст на чёрном» длиннее min_len → (первый, последний) номер
    его кадра или None.

    Для титров, у которых музыка в каждой серии своя: звуком их не найти, а
    картинка у них одна — мелкий текст на чёрном фоне. Кадры — редкие (ключевые),
    точную границу ставит list_edge.
    """
    import numpy as np
    if frames is None or len(frames) < 2:
        return None
    share = black_share(frames)
    weak = share >= LIST_WEAK
    runs: list[list[int]] = []
    for k in np.flatnonzero(share >= BLACK_SHARE):
        # Соседние кадры титров — одни титры, как бы редко ни шли ключевые кадры (на
        # неподвижном тексте кодировщик ставит их и раз в 9 с); рвёт только светлое
        # между ними дольше gap.
        if runs and (weak[runs[-1][1] + 1:k].all() or times[k] - times[runs[-1][1]] <= gap):
            runs[-1][1] = int(k)
        else:
            runs.append([int(k), int(k)])
    runs = [r for r in runs if times[r[1]] - times[r[0]] >= min_len]
    return tuple(runs[-1]) if runs else None


def list_edge(times, frames, side: str) -> float | None:
    """Точная граница титров на чёрном по всем кадрам промежутка между редкими.

    side "start" — первый кадр, с которого до конца промежутка всё на чёрном
    (затемнение сцены сюда тоже входит); "end" — первый кадр не на чёрном.
    """
    import numpy as np
    if frames is None or not len(frames):
        return None
    on = black_share(frames) >= BLACK_SHARE
    if side == "start":
        off = np.flatnonzero(~on)
        if not len(off):
            return float(times[0])
        k = int(off[-1]) + 1
        return float(times[k]) if k < len(times) else None
    first = np.flatnonzero(on)
    if not len(first):
        return None
    off = np.flatnonzero(~on[first[0]:])
    return float(times[first[0] + off[0]]) if len(off) else None


def has_text_on_black(frames) -> bool:
    """Есть ли среди кадров текст на чёрном — не пустое затемнение."""
    if frames is None or not len(frames):
        return False
    share = black_share(frames)
    return bool(((share >= BLACK_SHARE) & (share < LIST_TEXT)).any())


def is_list(frames) -> bool:
    """Кусок целиком — титры на чёрном (или пустой чёрный), а не сцена. Кадры — редкие."""
    if frames is None or not len(frames):
        return False
    return float((black_share(frames) >= LIST_WEAK).mean()) >= LIST_MOST


def list_before(times, frames, at: float, min_len: float = LIST_MIN_S,
                gap: float = LIST_GAP_S) -> int | None:
    """Титры на чёрном шли и до момента at → номер первого их кадра или None.

    Общий звук бывает только у хвоста титров (логотипы студий, списки дубляжа), а
    основные титры со своей песней в каждой серии — раньше. Тогда кадры перед at —
    тот же текст на чёрном; идём от at назад, пока он не кончится.
    """
    import numpy as np
    if frames is None or not len(frames):
        return None
    share = black_share(frames)
    on, weak = share >= BLACK_SHARE, share >= LIST_WEAK
    before = np.flatnonzero(np.asarray(times) <= at)
    if not len(before):
        return None
    last = k = int(before[-1])
    while k >= 0 and not on[k] and (weak[k] or at - times[k] <= gap):
        k -= 1
    # Кадр прямо перед at — титры, как бы далеко он ни был; через светлое — не дальше gap.
    if k < 0 or not on[k] or (not weak[k + 1:last + 1].all() and at - times[k] > gap):
        return None
    first = k
    for j in range(k - 1, -1, -1):
        if on[j]:
            if weak[j + 1:first].all() or times[first] - times[j] <= gap:
                first = j
                continue
            break
        if not weak[j] and times[first] - times[j] > gap:
            break
    return first if at - times[first] >= min_len else None
