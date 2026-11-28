# SPDX-License-Identifier: GPL-3.0-only
# This file is part of Crypt Sound. See LICENSE for terms; provided without warranty.
"""FFmpeg pipe I/O; memory use is independent of input duration."""
import os
import subprocess
import tempfile
import wave
from contextlib import closing, suppress
from pathlib import Path
import numpy as np
from .dsp import RATE, HIDDEN_RATE, CHANNELS, PCM24_SCALE, HiddenScrambler, StreamDecoder, pcm24_samples


# Quantize the 48 kHz cover before interpolating, on the same 24-bit grid
# Scrambler.encode uses for the real audio. Pad before interpolation to filter
# the transition to silence, and interpolate continuously across packet edges.
COVER_NORMALIZE = (
    f"aresample={RATE}:ochl=stereo:filter_size=96:cutoff=0.92,"
    f"aeval='round(clip(val(ch)*{PCM24_SCALE},-{PCM24_SCALE},{PCM24_SCALE - 1}))/{PCM24_SCALE}':c=same"
)
COVER_FILTER = f"{COVER_NORMALIZE},apad=pad_dur=0.005,aresample={HIDDEN_RATE}:filter_size=96:cutoff=0.92"


def pcm_chunks(path, rate=RATE, *, audio_filter=None):
    filter_args = ["-af", audio_filter] if audio_filter else []
    with tempfile.TemporaryFile() as err:
        proc = subprocess.Popen(["ffmpeg", "-v", "error", "-nostdin", "-i", str(path), "-map", "0:a:0",
                                 *filter_args, "-f", "f32le", "-ar", str(rate), "-ac", str(CHANNELS), "-"],
                                stdout=subprocess.PIPE, stderr=err)
        try:
            while True:
                raw = proc.stdout.read(rate * CHANNELS * 4)
                if not raw:
                    break
                yield np.frombuffer(raw, dtype="<f4").reshape(-1, CHANNELS).copy()
            if proc.wait() != 0:
                err.seek(0)
                raise RuntimeError(err.read().decode(errors="replace"))
        finally:
            proc.stdout.close()
            if proc.poll() is None:
                proc.kill()
            proc.wait()


def _pcm24_frames(chunk):
    samples = pcm24_samples(chunk).astype("<i4", copy=False)
    return samples.view(np.uint8).reshape(-1, 4)[:, :3].tobytes()


def write_pcm(path, chunks, *, pcm24=False, rate=RATE):
    with wave.open(str(path), "wb") as out:
        out.setnchannels(CHANNELS)
        out.setsampwidth(3 if pcm24 else 2)
        out.setframerate(rate)
        for chunk in chunks:
            if pcm24:
                frames = _pcm24_frames(chunk)
            else:
                frames = (np.clip(chunk, -1, 1) * 32767).astype("<i2").tobytes()
            out.writeframes(frames)


def _pad_block(block, size):
    return np.pad(block, ((0, size - len(block)), (0, 0))) if len(block) < size else block


def _encode_packets(source, codec, cover):
    with closing(pcm_chunks(source, RATE)) as original:
        if cover is None:
            for block in original:
                yield codec.encode(_pad_block(block, RATE))
            return

        with closing(pcm_chunks(cover, HIDDEN_RATE, audio_filter=COVER_FILTER)) as disguise:
            silence = np.zeros((HIDDEN_RATE, CHANNELS), np.float32)
            for block in original:
                cover_block = _pad_block(next(disguise, silence), HIDDEN_RATE)
                yield codec.encode(_pad_block(block, RATE), cover_block)


def _mux_video(picture, target, packets, rate):
    if rate == RATE:
        audio_args = ["-c:a", "aac", "-b:a", "256k"]
    elif target.suffix.lower() == ".mp4":
        audio_args = ["-c:a", "alac"]
    else:
        audio_args = ["-c:a", "copy"]
    command = [
        "ffmpeg", "-v", "error", "-nostdin", "-n", "-i", str(picture),
        "-f", "s24le", "-ar", str(rate), "-ac", str(CHANNELS), "-i", "pipe:0",
        "-map", "0:V:0", "-map", "1:a:0", "-map_metadata", "-1",
        "-c:v", "copy", *audio_args, str(target),
    ]
    with subprocess.Popen(command, stdin=subprocess.PIPE) as proc:
        try:
            pipe_error = None
            for packet in packets:
                frames = _pcm24_frames(packet)
                try:
                    proc.stdin.write(frames)
                except OSError as exc:
                    # Windows can report EINVAL when FFmpeg closes its input early.
                    pipe_error = exc
                    break
            try:
                proc.stdin.close()
            except OSError as exc:
                pipe_error = pipe_error or exc
            if returncode := proc.wait():
                raise subprocess.CalledProcessError(returncode, command) from pipe_error
            if pipe_error is not None:
                raise pipe_error
        finally:
            if proc.poll() is None:
                proc.kill()
            with suppress(OSError):
                proc.stdin.close()


def _encode_file(source, target, codec, cover, video):
    suffix = target.suffix.lower()
    if suffix not in (".wav", ".mp4", ".mkv"):
        raise ValueError("输出格式必须为 .wav / .mp4 / .mkv")
    if video is not None and suffix == ".wav":
        raise ValueError("指定独立视频时，输出格式必须为 .mp4 或 .mkv")
    if cover is not None:
        codec = HiddenScrambler(codec)
    with closing(_encode_packets(source, codec, cover)) as packets:
        if suffix == ".wav":
            write_pcm(target, packets, pcm24=True, rate=codec.rate)
        else:
            picture = source if video is None else video
            _mux_video(picture, target, packets, codec.rate)


def _source_rate(source):
    rate = subprocess.check_output(
        ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=sample_rate",
         "-of", "default=noprint_wrappers=1:nokey=1", str(source)], text=True,
    ).strip()
    if not rate.isdecimal() or int(rate) <= 0:
        raise ValueError("无法读取第一条音轨的采样率")
    return int(rate)


def _decoded_packets(source, decoder):
    with closing(pcm_chunks(source, decoder.rate)) as chunks:
        for chunk in chunks:
            yield from decoder.feed(chunk)


def _decode_file(source, target, decoder):
    if target.suffix.lower() != ".wav":
        raise ValueError("离线解码输出必须是 .wav")
    if _source_rate(source) == HIDDEN_RATE:
        hidden = StreamDecoder(HiddenScrambler(decoder.scrambler))
        with closing(_decoded_packets(source, hidden)) as packets:
            write_pcm(target, packets)
        if hidden.packets:
            return hidden

    # A 96 kHz file can contain a regular CS2 track that was upsampled.
    with closing(_decoded_packets(source, decoder)) as packets:
        write_pcm(target, packets)
    if decoder.packets:
        return decoder
    raise ValueError("未检测到普通或隐藏 CS2 同步信号")


def _atomic_output(target, operation):
    target = Path(target).resolve()
    if target.exists():
        raise FileExistsError(f"输出已存在：{target}")
    # Same filesystem: publish only complete output, without overwriting a race winner.
    with tempfile.TemporaryDirectory(prefix=".crypt-sound-", dir=target.parent) as folder:
        temporary = Path(folder) / target.name
        result = operation(temporary)
        os.link(temporary, target)
        return result


def encode_file(source, target, codec, *, cover=None, video=None):
    """Encode the first audio track of source and optionally mux separate video."""
    _atomic_output(target, lambda path: _encode_file(source, path, codec, cover, video))


def decode_file(source, target, decoder):
    """Autodetect the carrier format and return the decoder that restored it."""
    return _atomic_output(target, lambda path: _decode_file(source, path, decoder))
