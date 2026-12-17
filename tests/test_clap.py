"""Clap detection with made-up sounds. Run: python -m pytest tests"""

import pathlib
import sys

import numpy as np
import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "src"))
from lumina_clap import RATE, DoubleClap  # noqa: E402

rng = np.random.default_rng(1)


def clap(loudness=0.7):
    t = np.arange(int(0.15 * RATE)) / RATE
    return loudness * rng.uniform(-1, 1, len(t)) * np.exp(-t / 0.012)


def double_claps(seconds, events):
    sound = rng.normal(0, 0.005, int(seconds * RATE))
    for moment, what in events:
        start = int(moment * RATE)
        sound[start:start + len(what)] += what[: len(sound) - start]
    detector, size = DoubleClap(), RATE // 100
    blocks = (sound[i:i + size] for i in range(0, len(sound) - size, size))
    return [detector.feed(np.clip(block, -1, 1)) for block in blocks].count("double")


@pytest.mark.parametrize("gap", [0.2, 0.35, 0.5, 0.7])
def test_two_claps(gap):
    assert double_claps(3, [(1, clap()), (1 + gap, clap())]) == 1


@pytest.mark.parametrize("moments", [[1], [1, 2.5], [1, 1.3, 1.6], [1, 1.2, 1.4, 1.6, 1.8]])
def test_other_numbers_of_claps(moments):
    assert double_claps(4, [(moment, clap()) for moment in moments]) == 0


def test_quiet_taps_and_tones():
    assert double_claps(3, [(1, clap(0.1)), (1.4, clap(0.1))]) == 0
    t = np.arange(int(0.08 * RATE)) / RATE
    tone = 0.7 * np.sin(2 * np.pi * 300 * t)
    assert double_claps(3, [(1, tone), (1.4, tone)]) == 0
