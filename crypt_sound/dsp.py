# SPDX-License-Identifier: GPL-3.0-only
# This file is part of Crypt Sound. See LICENSE for terms; provided without warranty.
"""CS2 temporal/spectral diffusion.

Codec-tolerant scrambling, not authenticated encryption. Packet energy and
repeated content still leak. Only negative CS2 pilots are accepted.
"""
import hashlib
import numpy as np
from scipy.fft import dct, idct
from scipy.signal import chirp, fftconvolve, firwin, resample, resample_poly

RATE = 48000
HIDDEN_RATE = 2 * RATE
CHANNELS = 2
PCM24_SCALE = 1 << 23
BLOCK = 1024
PAYLOAD = 44 * BLOCK
PILOT_SIZE = 2048
GUARD = 256
START = PILOT_SIZE + GUARD
GAIN = 0.22
BANDS = 16
WIDTH = 40
ACTIVE = BANDS * WIDTH  # 15 kHz at 48 kHz before time compression
# Format-defined PBKDF2 domain for the frequency mapping. Keep these bytes
# stable so previously generated CS2 tracks remain decodable.
BAND_SALT = bytes.fromhex("63727970742d736f756e642d435331")
_t = np.arange(PILOT_SIZE) / RATE
PILOT = (chirp(_t, f0=900, f1=8500, t1=_t[-1], method="linear")
         * np.hanning(PILOT_SIZE) * 0.65).astype(np.float32)
HIDDEN_GAIN = 0.35
COVER_GAIN = 0.5
# Leave a transition band around 24 kHz. Alternating the sample signs moves
# DC to Nyquist and flips the low-pass filter into the matching high-pass.
HIDDEN_LOWPASS = firwin(257, 22800, fs=HIDDEN_RATE, window=("kaiser", 8.6)).astype(np.float32)
HIDDEN_HIGHPASS = HIDDEN_LOWPASS.copy()
HIDDEN_HIGHPASS[1::2] *= -1


def _to_hidden_band(audio):
    carrier = resample_poly(audio, 2, 1, axis=0, window=HIDDEN_LOWPASS)
    carrier[1::2] *= -1
    return carrier


# The reversed sweep distinguishes the hidden pilot from regular CS2 even
# after translating both to the same baseband.
HIDDEN_PILOT = _to_hidden_band(PILOT[::-1])


def pcm24_samples(audio):
    """Quantize normalized audio to signed 24-bit sample values."""
    audio = np.asarray(audio, dtype=np.float64)
    clipped = np.clip(audio, -1.0, (PCM24_SCALE - 1) / PCM24_SCALE)
    return np.rint(clipped * PCM24_SCALE).astype(np.int32)


class Scrambler:
    rate = RATE
    pilot = PILOT
    mode = "standard"

    def __init__(self, password: str):
        if not password or len(password) > 1024:
            raise ValueError("密钥不能为空，且不能超过 1024 字符")
        seed = hashlib.pbkdf2_hmac("sha256", password.encode(), BAND_SALT, 100000)
        order = sorted(range(BANDS), key=lambda i: hashlib.sha256(seed + bytes([i])).digest())
        # Avoid leaving any frequency band in place.
        while any(i == x for i, x in enumerate(order)):
            seed = hashlib.sha256(seed).digest()
            order = sorted(range(BANDS), key=lambda i: hashlib.sha256(seed + bytes([i])).digest())
        self.indices = np.concatenate([np.arange(i*WIDTH, (i+1)*WIDTH)[::-1] for i in order])
        self.signs = np.repeat([1 if b & 1 else -1 for b in seed[:BANDS]], WIDTH)
        seed2 = hashlib.pbkdf2_hmac("sha256", password.encode(), b"crypt-sound-CS2", 100000)
        # Specify expansion byte-for-byte so the standalone browser matches.
        masks = []
        for domain in (0, 1):
            rows = []
            for block in range(44):
                raw = b"".join(hashlib.sha256(seed2 + bytes([domain, block, counter])).digest()
                               for counter in range(3))
                rows.append([1 if raw[i // 8] & (1 << (i % 8)) else -1 for i in range(ACTIVE)])
            masks.append(np.asarray(rows, dtype=np.float64)[:, :, None])
        self.pre_mask, self.post_mask = masks

    def transform(self, audio, inverse=False):
        blocks = np.asarray(audio, dtype=np.float64).reshape(-1, BLOCK, CHANNELS)
        coeff = dct(blocks, axis=1, norm="ortho")
        result = np.zeros_like(coeff)
        if inverse:
            active = coeff[:, :ACTIVE, :]
            active = idct(active * self.post_mask, axis=0, norm="ortho") * self.pre_mask
            result[:, self.indices, :] = active * self.signs[None, :, None]
        else:
            active = coeff[:, self.indices, :] * self.signs[None, :, None]
            active = dct(active * self.pre_mask, axis=0, norm="ortho") * self.post_mask
            result[:, :ACTIVE, :] = active
        return idct(result, axis=1, norm="ortho").reshape(-1, CHANNELS).astype(np.float32)

    def encode(self, audio):
        if audio.shape != (RATE, CHANNELS):
            raise ValueError("CS2 requires 48000 stereo samples per packet")
        if not np.isfinite(audio).all():
            raise ValueError("Non-finite PCM")
        audio = pcm24_samples(audio).astype(np.float32) / PCM24_SCALE
        packet = np.zeros((RATE, CHANNELS), np.float32)
        packet[:PILOT_SIZE] = -PILOT[:, None]
        packet[START:START+PAYLOAD] = self.transform(resample(audio, PAYLOAD)) * GAIN
        if np.max(np.abs(packet)) > 1:
            raise ValueError("扰乱后峰值溢出，请先降低源音频音量")
        return packet

    def decode(self, packet):
        if np.sum(packet[:PILOT_SIZE] * PILOT[:, None]) >= 0:
            raise ValueError("Only CS2 packets are supported")
        return self._decode_payload(packet)

    def _decode_payload(self, packet):
        data = packet[START:START+PAYLOAD] / GAIN
        return resample(self.transform(data, inverse=True), RATE).astype(np.float32)


class HiddenScrambler:
    """Carry CS2 in the upper half of the 96 kHz spectrum."""
    rate = HIDDEN_RATE
    pilot = HIDDEN_PILOT
    mode = "hidden"

    def __init__(self, scrambler):
        self.scrambler = scrambler

    def encode(self, audio, cover):
        if cover.shape != (HIDDEN_RATE, CHANNELS) or not np.isfinite(cover).all():
            raise ValueError("伪装音频需要已低通的 96 kHz 双声道 PCM")
        packet = self.scrambler.encode(audio)
        packet[:PILOT_SIZE] = -PILOT[::-1, None]
        combined = COVER_GAIN * cover + HIDDEN_GAIN * _to_hidden_band(packet)
        if np.max(np.abs(combined)) > 1:
            raise ValueError("混合后峰值溢出，请先降低源音频或伪装音频音量")
        return combined

    def decode(self, packet):
        if np.sum(packet[:len(self.pilot)] * self.pilot[:, None]) >= 0:
            raise ValueError("未检测到隐藏 CS2 导频")
        baseband = packet.copy()
        baseband[1::2] *= -1
        baseband = resample_poly(baseband, 1, 2, axis=0, window=HIDDEN_LOWPASS)
        return self.scrambler._decode_payload(baseband / HIDDEN_GAIN)


class StreamDecoder:
    """Bounded incremental decoder; reacquires sync after seeking or dropped input."""
    def __init__(self, scrambler):
        self.scrambler = scrambler
        self.rate = scrambler.rate
        self.mode = scrambler.mode
        self.buffer = np.empty((0, CHANNELS), np.float32)
        self.locked = False
        self.packets = 0
        self.discarded = 0

    def feed(self, audio):
        audio = np.asarray(audio, np.float32)
        if audio.ndim != 2 or audio.shape[1] != CHANNELS or len(audio) > self.rate * 4:
            raise ValueError("Invalid PCM shape or oversized input")
        if not np.isfinite(audio).all():
            raise ValueError("Non-finite PCM")
        self.buffer = np.concatenate((self.buffer, audio))
        output = []
        pilot = self.scrambler.pilot
        size = len(pilot)
        while len(self.buffer) >= size:
            if not self.locked:
                mono = self.buffer.mean(axis=1)
                if self.mode == "hidden":
                    mono = fftconvolve(mono.astype(np.float64), HIDDEN_HIGHPASS, mode="same")
                corr = fftconvolve(mono, pilot[::-1], mode="valid")
                energy = np.maximum(fftconvolve(mono*mono, np.ones(size), mode="valid"), 1e-12)
                score = np.abs(corr) / np.sqrt(energy * np.dot(pilot, pilot))
                candidates = np.flatnonzero(score > 0.72)
                if not len(candidates):
                    n = len(self.buffer) - size + 1
                    self.buffer = self.buffer[n:]
                    self.discarded += n
                    break
                # Select the peak around the first match, never skip an earlier packet.
                first = int(candidates[0])
                end = first + 128 * self.rate // RATE
                if end > len(score):
                    self.buffer = self.buffer[first:]
                    self.discarded += first
                    break
                offset = first + int(np.argmax(score[first:end]))
                # Find the true peak before checking polarity; a positive pilot
                # has negative sidelobes that must not be mistaken for CS2.
                if corr[offset] >= 0:
                    self.buffer = self.buffer[offset + size:]
                    self.discarded += offset + size
                    continue
                self.buffer = self.buffer[offset:]
                self.discarded += offset
                self.locked = True
            if len(self.buffer) < self.rate:
                break
            output.append(self.scrambler.decode(self.buffer[:self.rate]))
            self.buffer = self.buffer[self.rate:]
            self.packets += 1
            self.locked = False
        return output
