# SPDX-License-Identifier: GPL-3.0-only
# This file is part of Crypt Sound. See LICENSE for terms; provided without warranty.
import shutil
import subprocess
import json
import wave
import numpy as np
import pytest
from crypt_sound.dsp import COVER_GAIN, HIDDEN_RATE, PCM24_SCALE, PILOT, PILOT_SIZE, RATE, Scrambler, StreamDecoder
from crypt_sound.media import COVER_NORMALIZE, encode_file, decode_file, pcm_chunks, write_pcm


@pytest.mark.skipif(not shutil.which('ffmpeg') or not shutil.which('ffprobe'), reason='FFmpeg required')
@pytest.mark.parametrize(('suffix', 'hidden_audio'), [
    ('mp4', None), ('mkv', None), ('mp4', 'alac'), ('mkv', 'pcm_s24le'),
])
def test_video_replaces_all_audio_and_roundtrip(tmp_path, monkeypatch, suffix, hidden_audio):
    source = tmp_path / 'source.mp4'
    output = tmp_path / f'carrier.{suffix}'
    restored = tmp_path / 'restored.wav'
    subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','color=size=160x90:rate=25:duration=2',
                    '-f','lavfi','-i','sine=frequency=440:sample_rate=48000:duration=2',
                    '-map','0:v','-map','1:a','-map','1:a','-c:v','libx264','-c:a','aac',str(source)],check=True)
    codec = Scrambler('media-test')
    cover = source if hidden_audio else None

    def reject_intermediate_wav(*args, **kwargs):
        pytest.fail('Video encoding should stream PCM directly to FFmpeg')

    with monkeypatch.context() as patch:
        patch.setattr('crypt_sound.media.write_pcm', reject_intermediate_wav)
        encode_file(source, output, codec, cover=cover)
    info = json.loads(subprocess.check_output(['ffprobe','-v','error','-show_streams','-of','json',str(output)]))
    assert [s['codec_type'] for s in info['streams']] == ['video','audio']
    audio = info['streams'][1]
    rate = HIDDEN_RATE if hidden_audio else RATE
    assert (audio['codec_name'], audio['sample_rate'], audio['channels']) == (hidden_audio or 'aac', str(rate), 2)
    if hidden_audio:
        assert audio['bits_per_raw_sample'] == '24'
        wav = tmp_path / 'reference.wav'
        encode_file(source, wav, codec, cover=cover)
        np.testing.assert_array_equal(
            np.concatenate(list(pcm_chunks(output, rate))),
            np.concatenate(list(pcm_chunks(wav, rate))),
        )
    decoder = decode_file(output, restored, StreamDecoder(codec))
    assert decoder.mode == ('hidden' if hidden_audio else 'standard')
    assert decoder.packets == 2
    assert len(np.concatenate(list(pcm_chunks(restored)))) == 2 * RATE
    before = output.read_bytes()
    with pytest.raises(FileExistsError):
        encode_file(source, output, codec)
    assert output.read_bytes() == before


@pytest.mark.skipif(not shutil.which('ffmpeg'), reason='FFmpeg required')
@pytest.mark.parametrize('fail_in_encoder', [False, True])
def test_failed_video_encoding_reaps_muxer(tmp_path, monkeypatch, fail_in_encoder):
    source = tmp_path / 'source.wav'
    target = tmp_path / 'carrier.mp4'
    audio = np.zeros((RATE, 2), dtype=np.float32)
    write_pcm(source, [audio, audio])
    codec = Scrambler('media-test')
    picture = source
    expected_error = subprocess.CalledProcessError
    if fail_in_encoder:
        picture = tmp_path / 'picture.mp4'
        subprocess.run([
            'ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=size=64x64:rate=10:duration=2',
            '-c:v', 'libx264', str(picture),
        ], check=True)
        original_encode = codec.encode
        calls = 0

        def encode(packet):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise ValueError('test packet failure')
            return original_encode(packet)

        monkeypatch.setattr(codec, 'encode', encode)
        expected_error = ValueError

    real_popen = subprocess.Popen
    muxers = []

    def track_popen(command, *args, **kwargs):
        process = real_popen(command, *args, **kwargs)
        if 'pipe:0' in command:
            muxers.append(process)
        return process

    monkeypatch.setattr('crypt_sound.media.subprocess.Popen', track_popen)
    with pytest.raises(expected_error):
        encode_file(source, target, codec, video=picture)
    muxer, = muxers
    assert muxer.poll() is not None
    assert muxer.stdin.closed
    assert not target.exists()
    assert not list(tmp_path.glob('.crypt-sound-*'))


@pytest.mark.skipif(not shutil.which('ffmpeg'), reason='FFmpeg required')
def test_audio_encode_writes_48khz_24_bit_stereo(tmp_path):
    source = tmp_path / 'source.flac'
    carrier = tmp_path / 'carrier.wav'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
                    'sine=frequency=440:sample_rate=44100:duration=0.5', str(source)], check=True)
    codec = Scrambler('media-test')
    encode_file(source, carrier, codec)

    with wave.open(str(carrier), 'rb') as wav:
        assert (wav.getframerate(), wav.getsampwidth(), wav.getnchannels()) == (RATE, 3, 2)
        assert wav.getnframes() == RATE
    packet, = pcm_chunks(carrier)
    np.testing.assert_allclose(packet[:PILOT_SIZE, 0], -PILOT, rtol=0, atol=2.0**-24)
    assert len(StreamDecoder(codec).feed(packet)) == 1


@pytest.mark.skipif(not shutil.which('ffmpeg') or not shutil.which('ffprobe'), reason='FFmpeg required')
def test_failed_decode_does_not_publish(tmp_path):
    source = tmp_path / 'silence.wav'
    target = tmp_path / 'decoded.wav'
    write_pcm(source, [np.zeros((RATE, 2))])
    with pytest.raises(ValueError, match='同步'):
        decode_file(source, target, StreamDecoder(Scrambler('test')))
    assert not target.exists()


@pytest.mark.skipif(not shutil.which('ffmpeg') or not shutil.which('ffprobe'), reason='FFmpeg required')
def test_hidden_wav_normalizes_both_inputs_and_autodetects(tmp_path):
    source = tmp_path / 'source.wav'
    cover = tmp_path / 'cover.wav'
    hidden = tmp_path / 'hidden.wav'
    restored = tmp_path / 'restored.wav'
    time = np.arange(44100) / 44100
    original = .5 * np.sin(2*np.pi*311*time)
    write_pcm(source, [np.column_stack((original, -original))], rate=44100, pcm24=True)
    time = np.arange(HIDDEN_RATE) / HIDDEN_RATE
    audible = .7 * np.sin(2*np.pi*1100*time)
    ultrasound = .25 * np.sin(2*np.pi*31000*time)
    disguise = np.column_stack((audible + ultrasound, audible - ultrasound))
    write_pcm(cover, [disguise], rate=HIDDEN_RATE, pcm24=True)

    codec = Scrambler('media-test')
    encode_file(source, hidden, codec, cover=cover)
    with wave.open(str(hidden), 'rb') as wav:
        assert (wav.getframerate(), wav.getsampwidth(), wav.getnchannels()) == (HIDDEN_RATE, 3, 2)
        assert wav.getnframes() == HIDDEN_RATE
    packet, = pcm_chunks(hidden, HIDDEN_RATE)
    outside_pilot = slice(2 * PILOT_SIZE + 512, -512)
    np.testing.assert_allclose(packet[outside_pilot].mean(axis=1), (COVER_GAIN * audible)[outside_pilot],
                               atol=2e-4)
    # The cover's original 31 kHz tone must disappear in the first resampling.
    difference = (packet[:, 0] - packet[:, 1])[512:-512]
    assert abs(np.mean(difference * np.exp(-2j*np.pi*31000*time[512:-512]))) < 2e-5
    decoder = decode_file(hidden, restored, StreamDecoder(codec))
    assert (decoder.mode, decoder.packets, decoder.rate) == ('hidden', 1, HIDDEN_RATE)
    real_48, = pcm_chunks(source)
    recovered, = pcm_chunks(restored)
    with wave.open(str(restored), 'rb') as wav:
        assert wav.getframerate() == RATE
    assert np.sqrt(np.mean((real_48 - recovered)**2)) < .005

    downsampled = tmp_path / 'downsampled.wav'
    write_pcm(downsampled, pcm_chunks(hidden), pcm24=True)
    with pytest.raises(ValueError, match='同步'):
        decode_file(downsampled, tmp_path / 'unrecoverable.wav', StreamDecoder(codec))


@pytest.mark.skipif(not shutil.which('ffmpeg') or not shutil.which('ffprobe'), reason='FFmpeg required')
def test_separate_video_real_audio_and_cover(tmp_path):
    video = tmp_path / 'picture.mp4'
    original = tmp_path / 'real.wav'
    cover = tmp_path / 'cover.wav'
    carrier = tmp_path / 'carrier.mkv'
    restored = tmp_path / 'restored.wav'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=blue:size=160x90:d=1',
                    '-f', 'lavfi', '-i', 'sine=frequency=2000:duration=1',
                    '-c:v', 'libx264', '-c:a', 'aac', str(video)], check=True)
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
                    'sine=frequency=311:sample_rate=22050:duration=1',
                    '-c:a', 'pcm_u8', str(original)], check=True)
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
                    'aevalsrc=0.6*sin(2*PI*1100*t):s=192000:d=1',
                    '-c:a', 'pcm_f64le', str(cover)], check=True)

    cover_48, = pcm_chunks(cover, audio_filter=COVER_NORMALIZE)
    raw_48, = pcm_chunks(cover)
    np.testing.assert_array_equal(cover_48 * PCM24_SCALE, np.rint(cover_48 * PCM24_SCALE))
    assert np.any(raw_48 * PCM24_SCALE != np.rint(raw_48 * PCM24_SCALE))

    codec = Scrambler('separate-test')
    encode_file(original, carrier, codec, video=video, cover=cover)
    info = json.loads(subprocess.check_output(
        ['ffprobe', '-v', 'error', '-show_streams', '-of', 'json', str(carrier)]))
    assert [(stream['codec_type'], stream['codec_name']) for stream in info['streams']] == [
        ('video', 'h264'), ('audio', 'pcm_s24le')]
    assert int(info['streams'][1]['sample_rate']) == HIDDEN_RATE
    decoder = decode_file(carrier, restored, StreamDecoder(codec))
    assert (decoder.mode, decoder.packets) == ('hidden', 1)
    real_48, = pcm_chunks(original)
    restored_48, = pcm_chunks(restored)
    assert np.sqrt(np.mean((real_48 - restored_48)**2)) < .005
    with pytest.raises(ValueError, match='输出格式'):
        encode_file(original, tmp_path / 'invalid.wav', codec, video=video)


@pytest.mark.skipif(not shutil.which('ffmpeg') or not shutil.which('ffprobe'), reason='FFmpeg required')
def test_96khz_without_hidden_pilot_checks_ordinary_cs2(tmp_path):
    source = tmp_path / 'source.wav'
    restored = tmp_path / 'restored.wav'
    codec = Scrambler('media-test')
    unmarked = np.zeros((HIDDEN_RATE, 2), np.float32)
    write_pcm(source, [unmarked], rate=HIDDEN_RATE, pcm24=True)
    with pytest.raises(ValueError, match='同步'):
        decode_file(source, restored, StreamDecoder(codec))
    assert not restored.exists()

    ordinary = tmp_path / 'ordinary.wav'
    write_pcm(ordinary, [codec.encode(unmarked[::2])], pcm24=True)
    write_pcm(source, pcm_chunks(ordinary, HIDDEN_RATE), rate=HIDDEN_RATE, pcm24=True)
    decoder = decode_file(source, restored, StreamDecoder(codec))
    assert (decoder.mode, decoder.packets, decoder.rate) == ('standard', 1, RATE)
