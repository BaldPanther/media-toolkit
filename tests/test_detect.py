"""Тесты detect.py и edl.detect_season на придуманном сезоне: звук и кадры задаются
формулой, поэтому известно, где у каждой серии на самом деле заставка."""
import zlib

import pytest

np = pytest.importorskip("numpy")

import detect  # noqa: E402
import edl  # noqa: E402
from detect import IPS, Window  # noqa: E402


# ----------------------------------------------------------- звук --

def _noise(rng, n):
    return rng.integers(0, 2 ** 32, n, dtype=np.uint64).astype(np.uint32)


def _worn(rng, fp, bits=2):
    """Тот же звук после кодека: в каждом отпечатке перевёрнута пара случайных бит."""
    out = fp.copy()
    for _ in range(bits):
        out ^= np.uint32(1) << rng.integers(0, 32, len(fp)).astype(np.uint32)
    return out


def _window(rng, piece, at, total=1900, base=0.0):
    """Окно серии: свой звук, а с отпечатка `at` — общий кусок (сколько влезет)."""
    fp = _noise(rng, total)
    lo, hi = max(0, at), min(total, at + len(piece))
    if hi > lo:
        fp[lo:hi] = _worn(rng, piece[lo - at:hi - at])
    return Window(fp, base)


def test_best_match_finds_shifted_piece():
    rng = np.random.default_rng(1)
    piece = _noise(rng, 600)
    a, b = _window(rng, piece, 300).fp, _window(rng, piece, 950).fp
    m = detect.best_match(a, b)
    assert m.d == 650 and abs(m.start - 300) <= 2 and abs(m.end - 900) <= 2
    stray = detect.best_match(_noise(rng, 1900), _noise(rng, 1900))
    assert stray is None or stray.length < 10                  # общего нет — разве что случайная пара


def test_season_gets_one_length_for_all():
    rng = np.random.default_rng(2)
    intro = _noise(rng, 727)                                   # 90 с
    at = [400, 150, 990, 610, 20, 1100]
    hits, groups = detect.match_season([_window(rng, intro, x) for x in at])
    assert len(groups) == 1 and len(groups[0].members) == 6
    assert len({round(h.end - h.start, 6) for h in hits}) == 1          # длина одна на всех
    for h, x in zip(hits, at):
        assert h.group == 0 and abs(h.start - x / IPS) < 0.3 and abs(h.end - (x + 727) / IPS) < 0.3


def test_intro_cut_by_window_is_completed_from_the_season():
    """Заставка началась за 12 с до конца окна — конец достраивается по остальным сериям."""
    rng = np.random.default_rng(3)
    intro = _noise(rng, 727)
    at = [400, 150, 1800, 610]
    hits, groups = detect.match_season([_window(rng, intro, x) for x in at])
    late = hits[2]
    assert late.group == 0 and abs(late.start - 1800 / IPS) < 0.3
    assert abs(late.end - (1800 + 727) / IPS) < 0.3              # за краем окна в 1900


def test_two_openings_in_one_season_make_two_groups():
    rng = np.random.default_rng(4)
    first, second = _noise(rng, 727), _noise(rng, 727)
    wins = [_window(rng, first, 100 + 90 * i) for i in range(5)]
    wins += [_window(rng, second, 200 + 70 * i) for i in range(5)]
    hits, groups = detect.match_season(wins)
    assert len(groups) == 2
    assert {h.group for h in hits[:5]} != {h.group for h in hits[5:]}
    assert all(len(g.members) == 5 for g in groups)


def test_intro_from_the_very_start_of_file():
    rng = np.random.default_rng(5)
    intro = _noise(rng, 727)
    hits, groups = detect.match_season([_window(rng, intro, 0) for _ in range(4)])
    assert groups[0].open_start
    assert all(h.start == 0.0 and abs(h.end - 727 / IPS) < 0.3 for h in hits)


def test_credits_running_to_the_end_of_file():
    """Окна конца у серий начинаются в разных местах файла — время считается от файла."""
    rng = np.random.default_rng(6)
    credits = _noise(rng, 800)
    bases = [1200.0, 1260.5, 1190.25, 1300.0]
    wins = [_window(rng, credits, 1100, base=b) for b in bases]
    hits, groups = detect.match_season(wins)
    assert groups[0].open_end and all(h.open_end for h in hits)
    for h, b in zip(hits, bases):
        assert abs(h.start - (b + 1100 / IPS)) < 0.3


def test_episode_sharing_only_a_piece_keeps_its_own_bounds():
    """У серии с сезоном совпал только хвост куска (одно превью без эндинга)."""
    rng = np.random.default_rng(7)
    credits = _noise(rng, 840)                                 # эндинг + превью
    wins = [_window(rng, credits, 1060) for _ in range(5)]
    odd = _noise(rng, 1900)
    odd[1780:1900] = _worn(rng, credits[720:840])              # только последние 15 с
    hits, groups = detect.match_season(wins + [Window(odd, 0.0)])
    assert len(groups) == 1 and 5 not in groups[0].members
    assert hits[5].group == -1 and abs(hits[5].start - 1780 / IPS) < 0.5


def test_own_bound_is_kept_when_it_differs_from_the_season():
    """Музыка заставки у серии вступает на 10 с позже — своя граница запоминается."""
    rng = np.random.default_rng(8)
    intro = _noise(rng, 727)
    wins = [_window(rng, intro, 300 + 40 * i) for i in range(5)]
    late = _window(rng, intro, 500)
    late.fp[500:581] = _noise(rng, 81)                         # первые 10 с — свой звук
    hits, _ = detect.match_season(wins + [late])
    assert abs(hits[5].start - 500 / IPS) < 0.3                # общая граница — по сезону
    assert abs(hits[5].own_start - 581 / IPS) < 0.5            # своя — на 10 с позже
    assert hits[0].own_start is None


def _start(h):
    return h.own_start if h.own_start is not None else h.start


def test_two_versions_of_ending_keep_their_own_start():
    """Re:Zero: у эндинга две версии со своим вступлением (13 с) и общей серединой.

    Группа одна — по середине, но у кого вступление совпало хоть с одной серией, у
    того начало своё: медиана по якорям отдала бы середину, а из двух — их среднее.
    """
    rng = np.random.default_rng(21)
    middle = _noise(rng, 550)
    one, two = (np.concatenate([_noise(rng, 105), middle]) for _ in range(2))
    at = [300, 420, 360, 500, 250]
    pieces = [one, one, two, two, two]
    hits, groups = detect.match_season([_window(rng, p, x) for p, x in zip(pieces, at)])
    assert len(groups) == 1 and len(groups[0].members) == 5
    for h, x in zip(hits, at):
        assert abs(_start(h) - x / IPS) < 0.5


def test_ending_song_over_a_scene_does_not_pull_the_start():
    """У двух серий песня эндинга вступила ещё поверх сцены, на минуту раньше: общий
    звук у них длиннее, но это сцена — начало остаётся по сезону."""
    rng = np.random.default_rng(22)
    song = _noise(rng, 727)
    early = np.concatenate([_noise(rng, 485), song])           # +60 с песни поверх сцены
    wins = [_window(rng, early, 300), _window(rng, early, 250)]
    wins += [_window(rng, song, x) for x in (600, 700, 650)]
    hits, groups = detect.match_season(wins)
    assert len(groups) == 1
    assert abs(_start(hits[0]) - 785 / IPS) < 0.5 and abs(_start(hits[1]) - 735 / IPS) < 0.5


def test_own_start_found_in_a_wider_window():
    """Титры начались раньше окна серии — своё вступление видно только в окне пошире."""
    rng = np.random.default_rng(23)
    middle = _noise(rng, 550)
    one, two = (np.concatenate([_noise(rng, 105), middle]) for _ in range(2))
    wins = [_window(rng, one, 300), _window(rng, one, -200, base=100.0),
            _window(rng, two, 360), _window(rng, two, 500)]
    hits, groups = detect.match_season(wins)
    h = hits[1]
    assert h.group == 0 and h.own_start is None                # в своём окне начала не видно
    wide = _window(rng, one, 300, total=2400, base=100.0 - 500 / IPS)
    detect.own_bounds_in(h, 1, wide, groups[0], wins)
    assert abs(h.own_start - (100.0 - 200 / IPS)) < 0.5


def test_own_bound_note_does_not_ask_to_look():
    """Своя граница, подтверждённая другой серией, — серая заметка, как «начало по звуку»."""
    assert edl._quiet("начало по звуку")
    assert edl._quiet("начало на 15 с раньше, чем в сезоне - по звуку")
    assert not edl._quiet("картинка титров началась на 12 с позже музыки - проверьте")


def test_after_drops_what_goes_before_the_moment():
    rng = np.random.default_rng(21)
    win = Window(_noise(rng, 1900), 0.0, 600.0)
    cut = detect.after(win, 15.0)
    assert 15.0 <= cut.base < 15.0 + 1 / IPS and cut.duration == 600.0
    assert np.array_equal(cut.fp, win.fp[len(win) - len(cut):])
    assert detect.after(win, 0.0) is win and detect.after(None, 5.0) is None


def test_channel_ident_at_the_start_of_file_is_found_apart_from_intro():
    """У всех серий в начале 15 с заставки канала, у части её первые секунды звучат
    иначе; интро у одной серии — за окном."""
    rng = np.random.default_rng(22)
    ident, intro = _noise(rng, int(15 * IPS)), _noise(rng, 727)
    wins = []
    for k, at in enumerate((300, 150, 2500, 610, 400)):
        w = _window(rng, intro, at)
        w.fp[:len(ident)] = _worn(rng, ident)
        if k == 3:
            w.fp[:int(7 * IPS)] = _noise(rng, int(7 * IPS))        # своё начало звука
        wins.append(w)
    g = detect.find_ident(wins)
    assert g is not None and set(g.members) == set(range(5))
    assert all(abs(g.end + off - 15.0) < 0.5 for off in g.members.values())
    # Интро с начала файла — не заставка канала: длинное.
    long = [_window(rng, intro, 0) for _ in range(4)]
    assert detect.find_ident(long) is None


def test_template_finds_late_intro_in_wide_window():
    rng = np.random.default_rng(9)
    intro = _noise(rng, 727)
    wins = [_window(rng, intro, x) for x in (400, 150, 610)] + [Window(_noise(rng, 1900), 0.0)]
    hits, groups = detect.match_season(wins)
    assert hits[3] is None
    wide = _window(rng, intro, 4300, total=4846)               # заставка на 9-й минуте
    hit, off = detect.match_template(wide, groups[0], wins[groups[0].ref], 0)
    assert abs(hit.start - 4300 / IPS) < 0.3 and abs(hit.end - (4300 + 727) / IPS) < 0.3
    assert detect.match_template(Window(_noise(rng, 4846), 0.0), groups[0], wins[groups[0].ref]) is None


# ---------------------------------------------------------- кадры --

FPS = 25.0
_SHOTS: dict = {}


def _shot(seed, k=0):
    """Кадр плана: один и тот же для одного (кто, номер плана)."""
    key = f"{seed}:{k}"
    if key not in _SHOTS:
        rng = np.random.default_rng(zlib.crc32(key.encode()))
        _SHOTS[key] = rng.integers(0, 256, (detect.FRAME_H, detect.FRAME_W), dtype=np.uint8)
    return _SHOTS[key]


class Season:
    """Придуманный сезон: у серии i заставка длиной `length` начинается в starts[i]."""

    def __init__(self, starts, length=90.0, card=0.0):
        self.starts, self.length, self.card = starts, length, card
        self.phase = [0.013 * i for i in range(len(starts))]   # кадры серий не на одной сетке
        self.special: dict = {}                                # серия → своя картинка(i, t, tau)

    def picture(self, i, t):
        tau = t - self.starts[i] + 1e-6
        if i in self.special:
            got = self.special[i](i, t, tau)
            if got is not None:
                return got
        if 0 <= tau < self.length:
            return _shot("intro", int(tau // 2.0))
        if self.card and self.length <= tau < self.length + self.card:
            # Карточка серии: полсекунды пустая (у всех одна), потом на ней за секунду
            # проступает название — у каждой серии своё.
            a = min(1.0, max(0.0, tau - self.length - 0.5))
            return (_shot("card") * (1 - a) + _shot(f"card{i}") * a).astype(np.uint8)
        return _shot(f"ep{i}", int(t // 3.0))

    def frames_fn(self, reqs):
        out = []
        for i, t0, t1 in reqs:
            k0 = int(np.ceil((max(0.0, t0) - self.phase[i]) * FPS))
            times = []
            while self.phase[i] + k0 / FPS < t1:
                times.append(self.phase[i] + k0 / FPS)
                k0 += 1
            out.append((np.array(times), np.stack([self.picture(i, t) for t in times]))
                       if len(times) > 1 else None)
        return out

    def members(self, wobble=0.07):
        """Сдвиги к серии 0 — с погрешностью звука."""
        return {i: s - self.starts[0] + (wobble if i % 2 else -wobble) * (i > 0)
                for i, s in enumerate(self.starts)}


def test_find_cuts_reports_first_frame_of_new_shot():
    season = Season([10.0])
    times, frames = season.frames_fn([(0, 5.0, 16.0)])[0]
    cuts = detect.find_cuts(times, frames)
    assert [round(c, 2) for c in cuts] == [6.0, 9.0, 10.0, 12.0, 14.0]


def test_start_is_put_on_the_shared_cut():
    """Звук ошибся на секунду с лишним — граница встаёт на склейку, у каждой серии на свою."""
    season = Season([120.0, 133.3, 112.79, 160.08, 122.5])
    r = detect.refine_boundary(season.members(), 120.0 - 1.3, "start", season.frames_fn)
    assert r.on_cut and len(r.times) == 5 and not r.rejected
    for i, s in enumerate(season.starts):
        assert 0 <= r.times[i] - s < 0.045                     # первый кадр заставки


def test_end_stops_before_episode_title_card():
    """После заставки — карточка серии под общий джингл: по звуку она тоже «общая»."""
    season = Season([120.0, 133.3, 112.79, 160.08, 122.5], card=5.0)
    end = 120.0 + 90.0
    r = detect.refine_boundary(season.members(), end + 5.6, "end", season.frames_fn)
    assert r.on_cut
    for i, s in enumerate(season.starts):
        assert 0 <= r.times[i] - (s + 90.0) < 0.045


def test_picture_wins_when_voice_over_hides_the_start():
    """Поверх начала титров 43 с читают текст: звук «начинает» титры на 43 с позже."""
    season = Season([1266.0, 1266.0, 1267.1, 1265.4, 1266.0, 1266.0])
    r = detect.refine_boundary(season.members(), 1266.0 + 43.0, "start", season.frames_fn)
    for i, s in enumerate(season.starts):
        assert 0 <= r.times[i] - s < 0.045


def test_episode_with_credits_over_a_scene():
    """У одной серии титры 20 с идут поверх сцены, у другой — весь эндинг, у третьей
    вместо картинки список на чёрном."""
    season = Season([100.0] * 9)
    season.special[3] = lambda i, t, tau: _shot("scene3", int(t // 3.0)) if tau < 20.0 else None
    season.special[4] = lambda i, t, tau: _shot("scene4", int(t // 3.0))
    season.special[5] = lambda i, t, tau: (_shot("roll", int(t * 5)) // 40) if tau >= 0 else None
    r = detect.refine_boundary(season.members(), 99.0, "start", season.frames_fn)
    assert 3 in r.joined and 0 <= r.times[3] - 120.0 < 0.045   # сошлась с остальными на 20-й секунде
    assert r.rejected == {4, 5} and r.dark == {5}
    assert all(0 <= r.times[i] - 100.0 < 0.045 for i in (0, 1, 2, 6, 7, 8))


def test_same_intro_in_another_palette_is_recognised():
    season = Season([100.0, 110.0, 95.0, 130.0, 104.0])
    season.special[2] = lambda i, t, tau: ((_shot("intro", int(tau // 2.0)) * 0.4 + 90).astype(np.uint8)
                                           if 0 <= tau < 90 else None)
    r = detect.refine_boundary(season.members(), 99.2, "start", season.frames_fn)
    assert 2 in r.times and 2 not in r.joined and 0 <= r.times[2] - 95.0 < 0.045


def test_end_of_intro_in_another_palette_fading_to_flat_colour():
    """Заставка в другой раскраске кончается ровным цветом — сравнить картинку не с
    чем. Серию, подтвердившую начало, на конце узнают по её склейке на том же месте."""
    season = Season([100.0, 110.0, 95.0, 130.0, 104.0])

    def tinted(i, t, tau):
        if 86.0 <= tau < 90.0:
            return np.full((detect.FRAME_H, detect.FRAME_W), 200, dtype=np.uint8)   # ушла в белое
        return (_shot("intro", int(tau // 2.0)) * 0.4 + 90).astype(np.uint8) if 0 <= tau < 86.0 else None

    season.special[2] = tinted
    start = detect.refine_boundary(season.members(), 99.2, "start", season.frames_fn)
    assert 2 in start.times and 2 not in start.joined
    lone = detect.refine_boundary(season.members(), 190.6, "end", season.frames_fn)
    assert lone.times[2] < 95.0 + 87.0                          # без подсказки конец уехал внутрь
    end = detect.refine_boundary(season.members(), 190.6, "end", season.frames_fn,
                                 trusted=set(start.times) - start.joined)
    assert 0 <= end.times[2] - (95.0 + 90.0) < 0.045


def _card(seed):
    """Кадр титров списком: чистый чёрный и столбик мелкого текста."""
    f = np.zeros((detect.FRAME_H, detect.FRAME_W), dtype=np.uint8)
    rng = np.random.default_rng(zlib.crc32(f"card{seed}".encode()))
    f[3:15, 12:20] = rng.integers(0, 2, (12, 8)) * 200
    return f


def _night(seed):
    """Тёмная сцена: почти чёрная, но не нарисованный чёрный — зерно держит её выше нуля."""
    rng = np.random.default_rng(zlib.crc32(f"night{seed}".encode()))
    return rng.integers(5, 40, (detect.FRAME_H, detect.FRAME_W)).astype(np.uint8)


def test_list_credits_on_black_are_told_from_a_dark_scene():
    times = np.arange(0.0, 240.0, 3.0)
    frames = np.stack([_night(k) if t < 170 else (_card(k) if t < 232 else _shot("logo"))
                       for k, t in enumerate(times)])
    frames[10:13] = 0                                           # затемнение между сценами - короткое
    k0, k1 = detect.list_run(times, frames)
    assert times[k0] == 171.0 and times[k1] == 231.0
    assert detect.list_run(times[:50], frames[:50]) is None    # только тёмная сцена
    fine = np.arange(168.0, 171.0, 0.04)
    near = np.stack([_night(0) if t < 169.5 else _card(0) for t in fine])
    assert abs(detect.list_edge(fine, near, "start") - 169.5) < 0.05
    fine = np.arange(231.0, 234.0, 0.04)
    near = np.stack([_card(1) if t < 232.2 else _shot("logo") for t in fine])
    assert abs(detect.list_edge(fine, near, "end") - 232.2) < 0.05


def test_text_on_black_before_the_shared_tail_of_credits():
    times = np.arange(0.0, 240.0, 3.0)
    frames = np.stack([_night(k) if t < 100 else _card(k) for k, t in enumerate(times)])
    frames[40] = _shot("logo")                                  # логотип студии посреди титров
    assert times[detect.list_before(times, frames, 200.0)] == 102.0
    assert detect.list_before(times, frames, 99.5) is None      # перед моментом — сцена
    assert detect.list_before(times, frames, 110.0) is None     # текста перед ним меньше 20 с
    assert times[detect.list_before(times, frames, 110.0, min_len=0.0)] == 102.0
    assert detect.has_text_on_black(frames[34:37])
    assert not detect.has_text_on_black(np.zeros((3, detect.FRAME_H, detect.FRAME_W), np.uint8))
    # Плотная страница (список в две колонки) чёрного меньше, но титры не рвёт; ключевые
    # кадры на неподвижных титрах редкие — раз в 9 с.
    sparse = np.arange(0.0, 240.0, 9.0)
    pages = np.stack([_night(k) if t < 100 else _card(k) for k, t in enumerate(sparse)])
    pages[15, :, 4:10] = 120                                    # доля чёрного ~0,76
    assert 0.6 < detect.black_share(pages[15:16])[0] < 0.8
    assert sparse[detect.list_before(sparse, pages, 200.0)] == 108.0
    k0, k1 = detect.list_run(sparse, pages)
    assert sparse[k0] == 108.0 and sparse[k1] == 234.0


def test_no_shared_picture_means_no_refinement():
    season = Season([100.0, 110.0, 95.0, 130.0])
    for i in range(4):
        season.special[i] = lambda i, t, tau: _shot(f"own{i}", int(t // 3.0))
    assert detect.refine_boundary(season.members(), 99.0, "start", season.frames_fn) is None


def _opening(version, until):
    """Первые until секунд заставки нарисованы по-своему, дальше — как у всех."""
    return lambda i, t, tau: _shot(version, int(tau // 1.5)) if 0 <= tau < until else None


def test_two_pictures_under_one_opening_song():
    """Опенинг перерисовали с середины сезона: песня одна, а первые 14 с картинки у
    половин сезона разные. Начало — там, где заставка начинается, а не где версии сошлись."""
    season = Season([128.0, 64.0, 115.0, 44.0, 26.0, 45.0, 40.0, 52.0, 25.0, 32.0, 22.0, 40.0])
    for i in range(12):
        season.special[i] = _opening("first" if i < 6 else "second", 13.8)
    r = detect.refine_boundary(season.members(), 128.0 - 0.5, "start", season.frames_fn)
    assert len(r.times) == 12 and not r.rejected and not r.joined
    for i, s in enumerate(season.starts):
        assert 0 <= r.times[i] - s < 0.045, i


def test_rare_version_of_opening_keeps_its_start():
    """Своя картинка начала только у двух серий из девяти: большинство границу нашло
    верно, а эти две не должны начинаться позже остальных."""
    season = Season([100.0] * 9)
    for i in (3, 7):
        season.special[i] = _opening("rare", 13.8)
    r = detect.refine_boundary(season.members(), 99.3, "start", season.frames_fn)
    assert not r.joined and all(0 <= r.times[i] - 100.0 < 0.045 for i in range(9))


def test_ending_starting_over_a_scene_in_half_of_episodes():
    """У половины серий эндинг начинается своей картинкой, у остальных первые секунды
    песни идут поверх сцены — у каждой своей: их граница остаётся там, где сцена кончилась."""
    season = Season([100.0] * 8)
    for i in (1, 3, 5, 7):
        season.special[i] = lambda i, t, tau: _shot(f"scene{i}", int(t // 3.0)) if tau < 8.0 else None
    r = detect.refine_boundary(season.members(), 99.5, "start", season.frames_fn)
    assert all(0 <= r.times[i] - 100.0 < 0.045 for i in (0, 2, 4, 6))
    assert all(0 <= r.times[i] - 108.0 < 0.045 for i in (1, 3, 5, 7))
    assert r.joined == {1, 3, 5, 7}


def test_few_seconds_of_scene_before_ending_ask_for_nothing():
    """Сцена под музыку на 4 с у половины серий — обычное дело: граница у них своя, а
    просить «проверьте» незачем."""
    season = Season([100.0] * 8)
    for i in (1, 3, 5, 7):
        season.special[i] = lambda i, t, tau: _shot(f"scene{i}", int(t // 3.0)) if tau < 4.0 else None
    r = detect.refine_boundary(season.members(), 99.5, "start", season.frames_fn)
    assert all(0 <= r.times[i] - 100.0 < 0.045 for i in (0, 2, 4, 6))
    assert all(0 <= r.times[i] - 104.0 < 0.045 for i in (1, 3, 5, 7))
    assert not r.joined


def test_versions_of_picture_at_the_end():
    season = Season([100.0, 110.0, 95.0, 130.0, 104.0, 120.0])
    for i in range(6):
        season.special[i] = (lambda i, t, tau: _shot(f"tail{i % 2}", int(tau // 1.5))
                             if 80.0 <= tau < 90.0 else None)
    r = detect.refine_boundary(season.members(), 190.4, "end", season.frames_fn)
    assert len(r.times) == 6
    for i, s in enumerate(season.starts):
        assert 0 <= r.times[i] - (s + 90.0) < 0.045, i


def _title(i):
    """Карточка серии: фон у всех один, а название мелкое — средняя разница кадров ничтожна."""
    f = _shot("bird").copy()
    f[13:15, 10 + i:14 + i] = 255
    return f


def _fading(i, t, start, shot):
    """Сцена серии за полсекунды до start ушла в чёрное: склейки на границе нет."""
    left = start - t
    return (shot * min(1.0, max(0.0, (left - 0.3) / 0.8))).astype(np.uint8) if 0 < left < 1.1 else None


def _by_standard(season, t_start, t_end):
    """Обе границы группы так, как их сверяет detect_season."""
    m = season.members()
    std = detect.standard_pair(m, t_start, t_end, season.frames_fn)
    assert std is not None
    out: list = [None]
    for k, (tau, side) in enumerate(((t_start, "start"), (t_end, "end"))):
        out.append(detect.refine_boundary(m, tau, side, season.frames_fn, fixed=std[k],
                                          known={i: t[k] for i, t in std[2].items()},
                                          likely=detect.standard_guess(std, side, out[-1])))
    return out[1:]


def test_title_card_looking_the_same_is_not_the_opening():
    """За опенингом — карточка с названием под общий джингл, и название такое мелкое, что
    картинка у серий «одна». Конец — там, где прошло 90 с, а не где карточка кончилась."""
    season = Season([120.0, 133.3, 112.79, 160.08, 122.5, 99.0, 141.5])
    for i in range(7):
        season.special[i] = lambda i, t, tau: _title(i) if 90.0 <= tau < 94.8 else None
    alone = detect.refine_boundary(season.members(), 214.5, "end", season.frames_fn)
    assert alone.times[0] > 214.0                              # одна картинка карточку не отличает
    start, end = _by_standard(season, 119.2, 214.5)
    for i, s in enumerate(season.starts):
        assert 0 <= start.times[i] - s < 0.045 and 0 <= end.times[i] - (s + 90.0) < 0.045, i


def test_title_card_after_an_opening_of_unusual_length():
    """Опенинг не на 90 с кончается надписью на чёрном, за ней — карточка, у всех почти одна:
    граница там, где надпись пропала (и кончилась музыка), а не где кончилась карточка."""
    season = Season([120.0, 133.3, 112.79, 160.08], length=91.1)

    def special(i, t, tau):
        if 88.0 <= tau < 91.1:
            return _card("studio")
        if 91.1 <= tau < 91.7:
            return np.zeros((detect.FRAME_H, detect.FRAME_W), dtype=np.uint8)
        return _title(i) if 91.7 <= tau < 96.0 else None

    for i in range(4):
        season.special[i] = special
    alone = detect.refine_boundary(season.members(), 211.0, "end", season.frames_fn)
    assert alone.times[0] > 215.0                              # без проверки карточка в заставке
    r = detect.refine_boundary(season.members(), 211.0, "end", season.frames_fn, card=True)
    for i, s in enumerate(season.starts):
        assert abs(r.times[i] - (s + 91.1)) < 0.1, i


def test_standard_length_holds_for_every_picture_of_the_opening():
    """Часть серий начинает опенинг другой картинкой, а сцена перед ним у двух из них и у
    одной из обычных ушла в затемнение: граница у всех одна. У последней из них картинка ещё
    и вступила на 0,2 с раньше — её граница отмерена от конца."""
    season = Season([100.0, 61.5, 70.3, 128.0, 18.6, 39.7, 36.9, 36.8, 61.8, 36.8, 45.0, 52.0])

    def special(i, t, tau):
        if i in (5, 8, 9) and (f := _fading(i, t, season.starts[i], _shot(f"ep{i}", int(t // 3.0)))) is not None:
            return f
        early = 0.2 if i == 9 else 0.0
        return _shot("second", int((tau + early) // 0.7)) if i >= 8 and -early <= tau < 9.1 - early else None

    for i in range(12):
        season.special[i] = special
    start, end = _by_standard(season, 99.0, 189.6)
    assert not start.joined and not start.rejected
    for i, s in enumerate(season.starts):
        assert abs(start.times[i] - s) < 0.1 and abs(end.times[i] - (s + 90.0)) < 0.1, i


def test_cut_inside_the_opening_is_not_taken_for_its_start():
    """Серия начинается прямо с опенинга, а кончается он наплывом: склеек на границах нет,
    и ближайшая — смена плана через 0,4 с после начала. Границей она не становится."""
    season = Season([120.0, 133.3, 112.79, 0.0, 160.08, 122.5, 99.0])

    def special(i, t, tau):
        if 0 <= tau < 0.4:
            return _shot("flash")
        if i == 3 and 90.0 <= tau < 91.0:
            a = tau - 90.0
            return (_shot("intro", 44) * (1 - a) + _shot("ep3", int(t // 3.0)) * a).astype(np.uint8)
        return None

    for i in range(7):
        season.special[i] = special
    start, end = _by_standard(season, 119.0, 209.6)
    for i, s in enumerate(season.starts):
        assert abs(start.times[i] - s) < 0.1 and abs(end.times[i] - (s + 90.0)) < 0.1, i


@pytest.mark.parametrize("length", [87.5, 92.0])
def test_opening_of_another_length_is_left_to_the_picture(length):
    season = Season([120.0, 133.3, 112.79, 160.08, 122.5], length=length)
    assert detect.standard_pair(season.members(), 119.0, 119.5 + length, season.frames_fn) is None


def test_scene_under_the_opening_song_is_not_placed_by_length():
    """Длина сезона известна, но у одной серии под песню идёт сцена: ей граница не ставится."""
    season = Season([100.0] * 7)
    season.special[3] = lambda i, t, tau: _shot("scene3", int((t + 1.3) // 3.0))
    start, _ = _by_standard(season, 99.0, 189.6)
    assert start.rejected == {3} and 3 not in start.times


def test_credits_starting_with_names_on_black():
    """Титры начинаются склейкой в чёрное с именами (у каждой серии своими), а общая
    картинка проступает на третьей секунде: начало — склейка в чёрное."""
    season = Season([100.0, 110.0, 95.0, 130.0, 104.0, 120.0, 99.5])

    def special(i, t, tau):
        if i == 4 and (f := _fading(i, t, 104.0, _shot(f"ep{i}", int(t // 3.0)))) is not None:
            return f                                           # сцена сама ушла в затемнение
        return _card(f"names{i}") if 0 <= tau < 2.8 else None

    for i in range(7):
        season.special[i] = special
    r = detect.refine_boundary(season.members(), 98.8, "start", season.frames_fn)
    assert not r.joined and not r.rejected
    for i, s in enumerate(season.starts):
        assert abs(r.times[i] - s) < 0.1, i


# ------------------------------------------------- сезон целиком --

class FakeShow:
    """Серии с заставкой, титрами и превью: звук и кадры согласованы."""

    INTRO, CREDITS = 90.0, 60.0

    def __init__(self, ident=0.0, list_credits=False, cards_before=0.0):
        """ident — столько секунд заставки канала в начале каждой серии; list_credits —
        титры списком на чёрном, а музыка в них у каждой серии своя; cards_before — до
        титров с общим звуком столько секунд текста на чёрном со своей музыкой."""
        rng = np.random.default_rng(11)
        self.intro_fp, self.credits_fp = _noise(rng, int(self.INTRO * IPS)), _noise(rng, int(self.CREDITS * IPS))
        self.ident, self.list_credits, self.cards_before = ident, list_credits, cards_before
        ident_fp = _noise(rng, int(ident * IPS))
        # (длительность, начало заставки, начало титров)
        self.spec = [(640.0, 60.0, 570.0), (650.0, 300.0, 580.0), (630.0, 35.5, 560.0),
                     (700.0, 80.0, 570.0), (640.0, 110.25, 570.0)]
        self.eps = [edl.EpisodeEdl.from_path(f"Show.S01E0{i + 1}.mkv", duration=d)
                    for i, (d, _, _) in enumerate(self.spec)]
        self.audio = []
        for d, intro, credits in self.spec:
            fp = _noise(rng, int(d * IPS))
            a, b = int(round(intro * IPS)), int(round(credits * IPS))
            fp[:len(ident_fp)] = _worn(rng, ident_fp)
            fp[a:a + len(self.intro_fp)] = _worn(rng, self.intro_fp)
            if not list_credits:
                fp[b:b + len(self.credits_fp)] = _worn(rng, self.credits_fp)
            self.audio.append(fp)

    def index(self, ep):
        return self.eps.index(ep)

    def fingerprint(self, ep, start, length):
        fp = self.audio[self.index(ep)]
        return fp[int(round(start * IPS)):int(round((start + length) * IPS))]

    def frames(self, ep, t0, t1):
        i = self.index(ep)
        d, intro, credits = self.spec[i]

        def picture(t):
            if t + 1e-6 < self.ident:
                return _shot("ident", int((t + 1e-6) // 5.0))
            if intro <= t + 1e-6 < intro + self.INTRO:
                return _shot("intro", int((t + 1e-6 - intro) // 2.0))
            if credits - self.cards_before <= t + 1e-6 < credits:
                return _card(f"{i}:{int(t // 4.0)}")             # у каждой серии свои карточки
            if credits <= t + 1e-6 < credits + self.CREDITS:
                if self.list_credits:
                    return _card(int((t + 1e-6 - credits) // 4.0))
                return _shot("credits", int((t + 1e-6 - credits) // 2.0))
            return _shot(f"ep{i}", int(t // 3.0))

        k = int(np.ceil(max(0.0, t0) * FPS))
        times = []
        while k / FPS < min(t1, d):
            times.append(k / FPS)
            k += 1
        return (np.array(times), np.stack([picture(t) for t in times])) if len(times) > 1 else None


def test_detect_season_end_to_end():
    show = FakeShow()
    stats, seen = {}, []
    edl.detect_season(show.eps, "fpcalc", "ffmpeg", fingerprint=show.fingerprint, frames=show.frames,
                      stats=stats, progress=lambda frac, text: seen.append((frac, text)))
    for ep, (d, intro, credits) in zip(show.eps, show.spec):
        assert abs(ep.intro.start - intro) < 0.05, ep.path.name
        assert abs(ep.intro.end - (intro + 90.0)) < 0.05, ep.path.name
        assert abs(ep.outro.start - credits) < 0.05, ep.path.name
    # Заставка второй серии — на 5-й минуте, за обычным окном: нашлась в широком.
    assert abs(show.eps[1].intro.start - 300.0) < 0.05
    # В ep.outro — сами титры, одной длины у всех; до конца файла их тянет галка
    # (final_outro), кроме серии, где после титров ещё минута с лишним.
    for ep, (d, intro, credits) in zip(show.eps, show.spec):
        assert abs(ep.outro.end - (credits + 60.0)) < 0.05, ep.path.name
    long_tail = show.eps[3]
    assert long_tail.outro_fixed_end and abs(long_tail.outro.end - 630.0) < 0.05
    assert long_tail.check and "после титров ещё 1:10" in long_tail.note
    assert edl.final_outro(long_tail, edl.Padding(), outro_to_end=True).end == long_tail.outro.end
    for ep in show.eps[:3] + show.eps[4:]:
        assert not ep.outro_fixed_end and not ep.check
        assert edl.final_outro(ep, edl.Padding(), outro_to_end=True).end == ep.duration
    assert stats["bounds"] == 20 and stats["exact"] == 20
    assert seen[0][0] <= seen[-1][0] <= 1.0 and any("кадры" in text for _, text in seen)


class EndingShow(FakeShow):
    """Титры у всех до самого конца файла; у серии из scenes после них — ещё столько секунд
    сцены, у серии из over первые столько секунд титров картинка — продолжение серии, а у
    серий из roll вместо сцены после титров — ещё титры, прокруткой на чёрном."""

    def __init__(self, scenes=(), over=(), roll=()):
        super().__init__()
        self.over, self.roll = dict(over), set(roll)
        rng = np.random.default_rng(23)
        tail = dict(scenes)
        self.spec = [(570.0 + self.CREDITS + tail.get(i, 0.0), intro, 570.0)
                     for i, (_, intro, _) in enumerate(self.spec)]
        for i, (d, _, credits) in enumerate(self.spec):
            self.eps[i].duration = d
            b = int(round((credits + self.CREDITS) * IPS))
            self.audio[i] = np.concatenate((self.audio[i][:b], _noise(rng, int(d * IPS) - b)))
            a = int(round(credits * IPS))
            self.audio[i][a:b] = _worn(rng, self.credits_fp)[:b - a]

    def frames(self, ep, t0, t1):
        got = super().frames(ep, t0, t1)
        i = self.index(ep)
        if got is None or not (i in self.over or i in self.roll):
            return got
        times, pics = got[0], got[1].copy()
        for k, t in enumerate(times):
            if 570.0 <= t + 1e-6 < 570.0 + self.over.get(i, 0.0):
                pics[k] = _shot(f"ep{i}", int(t // 3.0))
            elif i in self.roll and t + 1e-6 >= 630.0:
                pics[k] = _card(f"roll{i}:{int(t // 4.0)}")
        return times, pics

    def detect(self, **kw):
        edl.detect_season(self.eps, "fpcalc", "ffmpeg", fingerprint=self.fingerprint,
                          frames=self.frames, **kw)
        return self.eps


@pytest.mark.parametrize("video", [True, False])
def test_scene_after_credits_is_kept_when_credits_usually_run_to_the_end(video):
    """Титры у сезона — до конца файла, а у одной серии после них сцена на 100 с: пропуск
    кончается вместе с титрами, иначе сцену промотает."""
    eps = EndingShow(scenes={2: 100.0}).detect(video=video)
    late = eps[2]
    assert late.outro_fixed_end and late.check and "после титров ещё 1:40" in late.note
    assert abs(late.outro.end - 630.0) < (0.05 if video else 1.5)
    assert edl.final_outro(late, edl.Padding(), outro_to_end=True).end == late.outro.end
    for ep in eps[:2] + eps[3:]:
        assert not ep.outro_fixed_end and not ep.check, ep.note
        assert edl.final_outro(ep, edl.Padding(), outro_to_end=True).end == ep.duration


def test_scenes_after_credits_in_most_episodes():
    """Сцены после титров у большинства серий, у каждой своей длины: «обычного» остатка нет,
    и ни одна сцена не должна сойти за него."""
    eps = EndingShow(scenes={1: 30.0, 2: 52.0, 3: 75.0}).detect()
    assert [ep.outro_fixed_end for ep in eps] == [False, True, True, True, False]
    for ep in eps[1:4]:
        assert ep.check and abs(ep.outro.end - 630.0) < 0.05
        assert "похоже, сцена" in ep.note and "обычно" not in ep.note
    assert "после титров ещё 0:52 - похоже, сцена" in eps[2].note


def test_credits_rolling_on_after_the_song_are_not_a_scene():
    """Песня титров кончилась, а сами титры идут дальше, текстом на чёрном, — не сцена:
    пропуск до конца файла, смотреть нечего."""
    eps = EndingShow(scenes={1: 100.0, 3: 100.0}, roll={1}).detect()
    assert [ep.outro_fixed_end for ep in eps] == [False, False, False, True, False]
    assert not eps[1].check and "сцена" not in eps[1].note
    assert edl.final_outro(eps[1], edl.Padding(), outro_to_end=True).end == eps[1].duration


def test_preview_of_the_same_length_is_not_a_scene():
    """Превью на полминуты у каждой серии — одинаковый остаток: пропускается вместе с
    титрами. Сцена — только там, где осталось заметно больше."""
    eps = EndingShow(scenes={0: 30.0, 1: 31.0, 2: 90.0, 3: 30.0, 4: 29.0}).detect()
    assert [ep.outro_fixed_end for ep in eps] == [False, False, True, False, False]
    assert "после титров ещё 1:30 (обычно 0:30) - похоже, сцена" in eps[2].note
    assert not any(ep.check for ep in eps[:2] + eps[3:])


@pytest.mark.parametrize("tails, usual", [
    ([15.1, 15.0, 16.9, 102.0, 15.2], 15.15),                # превью у всех, сцена у одной
    ([17.0, 23.0, 17.0, 23.0, 17.0], 17.0),
    ([151, 2, 52, 75, 30, 2, 27, 88, 75, 97, 221], None),    # сцены почти у всех
    ([0.0, 0.0, 40.0, 60.0], 0.0),                           # ровно у половины — ещё обычное
    ([15.0, 40.0], None),                                    # двух серий мало
])
def test_usual_tail_is_the_one_that_repeats(tails, usual):
    got = edl.usual_tail(tails)
    assert got == usual if usual is None else got == pytest.approx(usual, abs=0.1)


def test_credits_over_the_running_episode():
    """Музыка и титры уже идут, а серия ещё продолжается: пропуск — с картинки титров, а
    если она так и не началась — не ставится. Две такие серии — не версия заставки:
    картинка у каждой своя."""
    eps = EndingShow(over={1: 20.0, 3: 20.0, 4: 60.0}).detect()
    for i in (0, 2):
        assert abs(eps[i].outro.start - 570.0) < 0.05 and not eps[i].check, eps[i].note
    for i in (1, 3):
        assert abs(eps[i].outro.start - 590.0) < 0.05, eps[i].note
        assert eps[i].check and "началась на 20 с позже музыки" in eps[i].note
        assert not eps[i].outro_fixed_end
    assert eps[4].outro is None and "поверх сцены - пропуск не поставлен" in eps[4].note


def test_detect_season_same_length_for_two_pictures_of_opening():
    """Две картинки начала под одну песню — границы и длина у всех серий всё равно одни."""
    show = FakeShow()

    def frames(ep, t0, t1):
        got = show.frames(ep, t0, t1)
        if got is None:
            return None
        i = show.index(ep)
        times, pics = got[0], got[1].copy()
        for k, t in enumerate(times):
            tau = t + 1e-6 - show.spec[i][1]
            if 0 <= tau < 12.0:
                pics[k] = _shot(f"version{i % 2}", int(tau // 1.5))
        return times, pics

    edl.detect_season(show.eps, "fpcalc", "ffmpeg", fingerprint=show.fingerprint, frames=frames)
    for ep, (d, intro, credits) in zip(show.eps, show.spec):
        assert abs(ep.intro.start - intro) < 0.05 and abs(ep.intro.length - 90.0) < 0.05, ep.path.name
        assert "картинка" not in ep.note


class FinaleShow(FakeShow):
    """К обычным сериям — две последние: опенинг у них свой, и общего в нём только shared секунд."""

    def __init__(self, shared=50.0, starts=(90.0, 120.0)):
        super().__init__()
        self.shared = shared
        rng = np.random.default_rng(31)
        piece = _noise(rng, int(shared * IPS))
        for k, intro in enumerate(starts):
            self.spec.append((640.0, intro, 570.0))
            self.eps.append(edl.EpisodeEdl.from_path(f"Show.S01E0{k + 6}.mkv", duration=640.0))
            fp = _noise(rng, int(640.0 * IPS))
            a, b = int(round(intro * IPS)), int(round(570.0 * IPS))
            fp[a:a + len(piece)] = _worn(rng, piece)
            fp[b:b + len(self.credits_fp)] = _worn(rng, self.credits_fp)
            self.audio.append(fp)

    def frames(self, ep, t0, t1):
        got, i = super().frames(ep, t0, t1), self.index(ep)
        if got is None or i < 5:
            return got
        times, pics = got[0], got[1].copy()
        for k, t in enumerate(times):
            tau = t + 1e-6 - self.spec[i][1]
            if 0 <= tau < 90.0:
                pics[k] = _shot("finale", int(tau // 2.0)) if tau < self.shared else _shot(f"ep{i}", int(t // 3.0))
        return times, pics


def test_piece_of_an_opening_shorter_than_in_the_season_asks_to_look():
    show = FinaleShow()
    edl.detect_season(show.eps, "fpcalc", "ffmpeg", fingerprint=show.fingerprint, frames=show.frames)
    for ep in show.eps[5:]:
        assert abs(ep.intro.length - 50.0) < 0.1
        assert ep.check and "интро: 0:50 вместо обычных 1:30 - проверьте" in ep.note
    for ep in show.eps[:3] + show.eps[4:5]:
        assert abs(ep.intro.length - 90.0) < 0.05 and not ep.check


@pytest.mark.parametrize("video", [True, False])
def test_opening_running_past_the_window_in_every_episode_of_its_group(video):
    """Свой опенинг двух последних серий начинается на третьей минуте и кончается за краем окна
    (4:00) у обеих: сравнивать надо длинный звук с длинным, иначе конец — там, где кончилось окно."""
    show = FinaleShow(shared=90.0, starts=(178.0, 193.0))
    edl.detect_season(show.eps, "fpcalc", "ffmpeg", fingerprint=show.fingerprint, frames=show.frames, video=video)
    for ep, start in zip(show.eps[5:], (178.0, 193.0)):
        limit = 0.05 if video else 0.5
        assert abs(ep.intro.start - start) < limit and abs(ep.intro.end - (start + 90.0)) < limit, ep.path.name
        assert "вместо обычных" not in ep.note


def test_detect_season_without_video_keeps_sound_bounds():
    show = FakeShow()
    edl.detect_season(show.eps, "fpcalc", "ffmpeg", fingerprint=show.fingerprint, frames=show.frames,
                      video=False)
    for ep, (d, intro, credits) in zip(show.eps, show.spec):
        assert abs(ep.intro.start - intro) < 0.5 and abs(ep.intro.end - (intro + 90.0)) < 0.5
    lengths = [ep.intro.length for ep in show.eps]
    assert max(lengths) - min(lengths) < 0.01                  # длина одна на всех


def test_detect_season_stop_leaves_season_untouched():
    show = FakeShow()
    show.eps[0].intro = edl.Segment(1.0, 2.0)
    edl.detect_season(show.eps, "fpcalc", "ffmpeg", fingerprint=show.fingerprint, frames=show.frames,
                      stop=lambda: True)
    assert show.eps[0].intro == edl.Segment(1.0, 2.0) and show.eps[1].intro is None


def test_detect_season_keeps_hand_set_value_when_nothing_found():
    """У серии нет ни заставки, ни титров сезона — заданное руками остаётся, с заметкой."""
    show = FakeShow()
    rng = np.random.default_rng(12)
    show.audio[2] = _noise(rng, len(show.audio[2]))            # свой звук от начала до конца
    odd = show.eps[2]
    odd.outro = edl.Segment(560.0, 630.0)
    edl.detect_season(show.eps, "fpcalc", "ffmpeg", fingerprint=show.fingerprint, frames=show.frames)
    assert odd.intro is None and odd.outro == edl.Segment(560.0, 630.0)
    assert odd.note == "интро: не найдено; титры: не найдено - оставлено прежнее"
    assert show.eps[0].intro is not None and show.eps[0].note == ""


def test_detect_season_needs_two_episodes():
    ep = edl.EpisodeEdl.from_path("Show.S01E01.mkv", duration=600.0)
    edl.detect_season([ep], "fpcalc", "ffmpeg")
    assert ep.note == "нужно ≥2 серий в сезоне"
    ova = edl.EpisodeEdl.from_path("Show - S00E11.mkv", duration=1500.0)
    edl.detect_season([ova], "fpcalc", "ffmpeg")
    assert ova.note == "спецвыпуск один - выделите вместе с сериями его сезона"


def test_detect_season_puts_channel_ident_into_recap():
    """В начале каждой серии заставка канала: она уходит в recap, интро ищется после неё
    и у серии, где оно за окном, находится широким окном."""
    show = FakeShow(ident=15.0)
    stats = {}
    edl.detect_season(show.eps, "fpcalc", "ffmpeg", fingerprint=show.fingerprint, frames=show.frames,
                      stats=stats)
    for ep, (d, intro, credits) in zip(show.eps, show.spec):
        assert ep.recap.start == 0.0 and abs(ep.recap.end - 15.0) < 0.05, ep.path.name
        assert abs(ep.intro.start - intro) < 0.05 and abs(ep.intro.end - (intro + 90.0)) < 0.05, ep.path.name
    assert stats["recap"] == 5


def test_detect_season_does_not_look_for_intro_inside_hand_set_recap():
    show = FakeShow(ident=15.0)
    for ep in show.eps:
        ep.recap = edl.Segment(0.0, 15.0)
    stats = {}
    edl.detect_season(show.eps, "fpcalc", "ffmpeg", fingerprint=show.fingerprint, frames=show.frames,
                      stats=stats)
    for ep, (d, intro, credits) in zip(show.eps, show.spec):
        assert ep.recap == edl.Segment(0.0, 15.0)                # заданный руками не трогаем
        assert abs(ep.intro.start - intro) < 0.05, ep.path.name
    assert "recap" not in stats


def test_detect_season_finds_credits_on_black_by_picture():
    """Музыка титров у каждой серии своя — звук их не находит, находит картинка."""
    show = FakeShow(list_credits=True)
    edl.detect_season(show.eps, "fpcalc", "ffmpeg", fingerprint=show.fingerprint, frames=show.frames)
    for ep, (d, intro, credits) in zip(show.eps, show.spec):
        assert abs(ep.outro.start - credits) < 0.05, ep.path.name
        assert abs(ep.outro.end - (credits + 60.0)) < 0.05, ep.path.name
        assert "титры: по картинке - текст на чёрном" in ep.note
    long_tail = show.eps[3]                                     # после титров ещё 1:10
    assert long_tail.outro_fixed_end and long_tail.check
    assert ("после титров ещё 1:10 (обычно 0:10) - похоже, сцена: пропуск только до конца титров"
            in long_tail.note)
    assert not any(ep.check for k, ep in enumerate(show.eps) if k != 3)
    # Без сверки по кадрам картинку не смотрим вовсе.
    plain = FakeShow(list_credits=True)
    edl.detect_season(plain.eps, "fpcalc", "ffmpeg", fingerprint=plain.fingerprint, frames=plain.frames,
                      video=False)
    assert all(ep.outro is None for ep in plain.eps)


def test_detect_season_leads_credits_back_over_text_on_black():
    """Общий звук только у хвоста титров (логотипы, списки дубляжа), а основные титры со
    своей песней в каждой серии идут раньше — текстом на чёрном."""
    show = FakeShow(cards_before=45.0)
    edl.detect_season(show.eps, "fpcalc", "ffmpeg", fingerprint=show.fingerprint, frames=show.frames)
    for k, (ep, (d, intro, credits)) in enumerate(zip(show.eps, show.spec)):
        assert abs(ep.outro.start - (credits - 45.0)) < 0.05, ep.path.name
        assert abs(ep.outro.end - (credits + 60.0)) < 0.05, ep.path.name
        assert "титры: начало по картинке - текст на чёрном идёт раньше общего звука" in ep.note
        assert ep.check == (k == 3)                             # у E04 - сцена после титров


def test_detect_season_puts_sound_bounds_on_the_nearest_cut():
    """Кадрами не сверить — у каждой серии своя картинка заставки, — и граница по звуку
    встаёт на склейку рядом: музыка вступает на 0,8 с раньше картинки."""
    show = FakeShow()

    def frames(ep, t0, t1):
        i = show.index(ep)
        d, intro, credits = show.spec[i]

        def picture(t):
            if intro + 0.8 <= t + 1e-6 < intro + show.INTRO:
                return _shot(f"intro{i}", int((t - intro) // 2.0))      # своя у каждой серии
            if credits <= t + 1e-6 < credits + show.CREDITS:
                return _shot("credits", int((t + 1e-6 - credits) // 2.0))
            return _shot(f"ep{i}", 0 if t < intro + show.INTRO else 1)  # рядом — без склеек

        k = int(np.ceil(max(0.0, t0) * FPS))
        times = []
        while k / FPS < min(t1, d):
            times.append(k / FPS)
            k += 1
        return (np.array(times), np.stack([picture(t) for t in times])) if len(times) > 1 else None

    edl.detect_season(show.eps, "fpcalc", "ffmpeg", fingerprint=show.fingerprint, frames=frames)
    for e, (_, intro, _) in zip(show.eps, show.spec):
        assert abs(e.intro.start - (intro + 0.8)) < 0.05, (e.path.name, e.intro)
        assert abs(e.intro.end - (intro + show.INTRO)) < 0.05
        assert "начало по звуку" not in e.note


def test_detect_season_short_files_get_credits_not_intro():
    """Мини-спецвыпуск короче окна интро: файл целиком попадает и в окно интро, и в окно
    титров, и общая концовка нашлась бы дважды. Во второй половине файла - титры."""
    rng = np.random.default_rng(5)
    tail = _noise(rng, int(30 * IPS))
    spec = [(211.2, 178.4), (223.3, 190.4), (193.2, 160.3)]
    eps = [edl.EpisodeEdl.from_path(f"Show.S00E0{i + 2}.mkv", duration=d) for i, (d, _) in enumerate(spec)]
    audio = []
    for d, start in spec:
        fp = _noise(rng, int(d * IPS))
        a = int(round(start * IPS))
        fp[a:a + len(tail)] = _worn(rng, tail)
        audio.append(fp)

    def fingerprint(ep, start, length):
        fp = audio[eps.index(ep)]
        return fp[int(round(max(0.0, start) * IPS)):int(round((start + length) * IPS))]

    edl.detect_season(eps, "fpcalc", "ffmpeg", fingerprint=fingerprint, video=False)
    for ep, (d, start) in zip(eps, spec):
        assert ep.intro is None, (ep.path.name, ep.intro)
        assert abs(ep.outro.start - start) < 0.5, ep.path.name
        assert "интро: совпало с титрами" in ep.note and ep.note.count("интро:") == 1
