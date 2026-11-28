# SPDX-License-Identifier: GPL-3.0-only
# This file is part of Crypt Sound. See LICENSE for terms; provided without warranty.
import base64
import numpy as np
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from crypt_sound.server import create_app
from crypt_sound.dsp import Scrambler, RATE


def test_origin_and_token():
    client = TestClient(create_app('token'))
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect('/stream', headers={'origin':'https://example.com'}):
            pass
    with client.websocket_connect('/stream', headers={'origin':'http://127.0.0.1:8765'}) as ws:
        ws.send_json({'token':'bad', 'key':'abc'})
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()


def test_websocket_decodes():
    client = TestClient(create_app('token'))
    assert client.get('/').status_code == 200
    packet = Scrambler('abc').encode(np.zeros((RATE, 2), np.float32))
    with client.websocket_connect('/stream', headers={'origin':'http://127.0.0.1:8765'}) as ws:
        ws.send_json({'token':'token', 'key':'abc'})
        assert ws.receive_json()['ready']
        for offset in range(0, RATE, 4096):
            ws.send_bytes(packet[offset:offset+4096].tobytes())
            if offset + 4096 >= RATE:
                assert len(ws.receive_bytes()) == RATE*2*4
            update = ws.receive_json()
        assert update['packets'] == 1


@pytest.mark.parametrize('with_cover', [False, True])
def test_process_splits_independent_uploads(monkeypatch, with_cover):
    source_bytes = b'real audio bytes'
    cover_bytes = b'cover audio bytes' if with_cover else b''
    video_bytes = b'video bytes here'

    def encode(source, result, codec, *, video, cover):
        assert source.read_bytes() == source_bytes
        assert video.read_bytes() == video_bytes
        if with_cover:
            assert cover.read_bytes() == cover_bytes
        else:
            assert cover is None
        result.write_bytes(b'result')

    monkeypatch.setattr('crypt_sound.server.encode_file', encode)
    params = {'mode': 'encode', 'source_kind': 'audio', 'filename': 'real.wav',
              'source_bytes': len(source_bytes), 'video_filename': 'picture.mov'}
    if with_cover:
        params['cover_bytes'] = len(cover_bytes)
    body = source_bytes + cover_bytes + video_bytes
    headers = {'origin': 'http://127.0.0.1:8765', 'x-local-token': 'token',
               'x-audio-key-b64': base64.b64encode(b'key').decode()}
    with TestClient(create_app('token')) as client:
        chunks = (body[i:i+7] for i in range(0, len(body), 7))
        response = client.post('/api/process', params=params, headers=headers, content=chunks)
        assert response.status_code == 200, response.text
        result = response.json()
        assert result['filename'] == 'picture-encrypted.mkv'
        assert result['carrier_mode'] == ('hidden' if with_cover else 'standard')
        download = client.get(f"/api/download/{result['id']}", params={'token': 'token'})
        assert download.content == b'result'
