# SPDX-License-Identifier: GPL-3.0-only
# This file is part of Crypt Sound. See LICENSE for terms; provided without warranty.
import shutil
import subprocess
import json
import wave
import numpy as np
import pytest
from crypt_sound.dsp import PILOT, PILOT_SIZE, RATE, Scrambler, StreamDecoder
from crypt_sound.media import encode_file, decode_file, pcm_chunks, write_pcm


@pytest.mark.skipif(not shutil.which('ffmpeg') or not shutil.which('ffprobe'), reason='FFmpeg required')
def test_video_replaces_all_audio_and_roundtrip(tmp_path):
    source = tmp_path / 'source.mp4'
    output = tmp_path / 'carrier.mp4'
    restored = tmp_path / 'restored.wav'
    subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','color=size=160x90:rate=25:duration=2',
                    '-f','lavfi','-i','sine=frequency=440:sample_rate=48000:duration=2',
                    '-map','0:v','-map','1:a','-map','1:a','-c:v','libx264','-c:a','aac',str(source)],check=True)
    codec = Scrambler('media-test')
    encode_file(source, output, codec)
    info = json.loads(subprocess.check_output(['ffprobe','-v','error','-show_streams','-of','json',str(output)]))
    assert [s['codec_type'] for s in info['streams']] == ['video','audio']
    audio = info['streams'][1]
    assert (audio['codec_name'], audio['sample_rate'], audio['channels']) == ('aac', str(RATE), 2)
    decoder = StreamDecoder(codec)
    decode_file(output, restored, decoder)
    assert decoder.packets == 2
    assert len(np.concatenate(list(pcm_chunks(restored)))) == 2 * RATE
    with pytest.raises(FileExistsError):
        encode_file(source, output, codec)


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


@pytest.mark.skipif(not shutil.which('ffmpeg'), reason='FFmpeg required')
def test_failed_decode_does_not_publish(tmp_path):
    source = tmp_path / 'silence.wav'
    target = tmp_path / 'decoded.wav'
    write_pcm(source, [np.zeros((RATE, 2))])
    with pytest.raises(ValueError, match='同步'):
        decode_file(source, target, StreamDecoder(Scrambler('test')))
    assert not target.exists()
