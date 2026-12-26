import random

from TongGuOCR.repetition import MAX_UNIT, MIN_SPAN, WINDOW, is_looping


def real_text(n, seed=1):
    return [random.Random(seed + i).randrange(5000) for i in range(n)]


def test_short_and_long_units_are_loops():
    for unit in (1, 2, 7, 150, MAX_UNIT):
        assert is_looping((real_text(500) + real_text(unit, 9000) * WINDOW)[: 500 + WINDOW])


def test_loop_cut_mid_unit_is_still_a_loop():
    assert is_looping(real_text(50) + [1, 2, 3] * 200 + [1, 2])


def test_real_text_is_not_a_loop():
    assert not is_looping([])
    assert not is_looping(real_text(5000))


def test_short_genuine_repeat_is_left_alone():
    assert not is_looping(real_text(500) + [7, 8] * (MIN_SPAN // 2 - 1))


def test_text_after_a_repeat_is_not_a_loop():
    assert not is_looping([7, 8] * 500 + real_text(5))
