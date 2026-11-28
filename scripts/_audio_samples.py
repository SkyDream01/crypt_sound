# SPDX-License-Identifier: GPL-3.0-only
# This file is part of Crypt Sound. See LICENSE for terms; provided without warranty.
"""Shared deterministic audio fixtures for tests and benchmarks."""
import numpy as np

from crypt_sound.dsp import RATE


def music(seconds=4):
    time = np.arange(RATE * seconds) / RATE
    rng = np.random.default_rng(40)
    left = sum(
        0.06 / harmonic * np.sin(2 * np.pi * frequency * harmonic * time + 0.1 * harmonic)
        for frequency in (220, 277.18, 329.63)
        for harmonic in range(1, 9)
    )
    envelope = 0.4 + 0.6 * np.sin(np.pi * time)**2
    percussion = rng.normal(0, 0.018, len(time)) * np.exp(-18 * (time % 0.5))
    left = left * envelope + percussion
    right = 0.8 * left + 0.04 * np.sin(2 * np.pi * 440 * time)
    return np.column_stack((left, right)).astype(np.float32)


def snr(reference, actual):
    signal = np.sum(reference**2)
    error = np.sum((reference - actual)**2)
    return float(10 * np.log10(signal / max(1e-20, error)))
