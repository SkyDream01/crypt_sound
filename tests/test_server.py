# SPDX-License-Identifier: GPL-3.0-only
# This file is part of Crypt Sound. See LICENSE for terms; provided without warranty.
import asyncio
import base64
import tempfile
import threading
from functools import partial
from urllib.parse import urlencode

import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient
from starlette.responses import FileResponse
from starlette.websockets import WebSocketDisconnect
from crypt_sound.server import create_app
from crypt_sound.dsp import Scrambler, RATE


UPLOAD_HEADERS = {
    'origin': 'http://127.0.0.1:8765',
    'x-local-token': 'token',
    'x-audio-key-b64': base64.b64encode(b'key').decode(),
}
UPLOAD_PARAMS = {'mode': 'encode', 'filename': 'source.wav'}
DOWNLOAD_QUERY = {'token': 'token'}


@pytest.fixture
def job_directories(monkeypatch, tmp_path):
    monkeypatch.setattr('crypt_sound.server.mkdtemp', partial(tempfile.mkdtemp, dir=tmp_path))
    return tmp_path


def _write_result(source, result, codec, *, cover, video):
    result.write_bytes(b'result')


def _http_scope(method, path, params, headers):
    return {
        'type': 'http', 'asgi': {'version': '3.0', 'spec_version': '2.4'}, 'http_version': '1.1',
        'method': method, 'path': path, 'query_string': urlencode(params).encode(), 'scheme': 'http',
        'headers': [(name.encode(), value.encode()) for name, value in {'host': 'testserver', **headers}.items()],
    }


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


@pytest.mark.parametrize(('separate_video', 'with_cover'), [(True, False), (True, True), (False, True)])
def test_process_splits_uploads(monkeypatch, job_directories, separate_video, with_cover):
    source_bytes = b'real audio bytes'
    cover_bytes = b'cover audio bytes' if with_cover else b''
    video_bytes = b'video bytes here' if separate_video else b''

    def encode(source, result, codec, *, video, cover):
        assert source.read_bytes() == source_bytes
        if separate_video:
            assert video.read_bytes() == video_bytes
        else:
            assert video is None
        if with_cover:
            assert cover.read_bytes() == cover_bytes
        else:
            assert cover is None
        result.write_bytes(b'result')

    monkeypatch.setattr('crypt_sound.server.encode_file', encode)
    params = {'mode': 'encode', 'source_kind': 'audio', 'filename': 'real.wav',
              'source_bytes': len(source_bytes)}
    if separate_video:
        params['video_filename'] = 'picture.mov'
        if with_cover:
            params['cover_bytes'] = len(cover_bytes)
    body = source_bytes + cover_bytes + video_bytes
    with TestClient(create_app('token')) as client:
        chunks = (body[i:i+7] for i in range(0, len(body), 7))
        response = client.post('/api/process', params=params, headers=UPLOAD_HEADERS, content=chunks)
        assert response.status_code == 200, response.text
        result = response.json()
        directory, = job_directories.iterdir()
        assert [path.name for path in directory.iterdir()] == [
            'result.mkv' if separate_video else 'result.wav',
        ]
        assert result['filename'] == ('picture-encrypted.mkv' if separate_video else 'real-encrypted.wav')
        assert result['carrier_mode'] == ('hidden' if with_cover else 'standard')
        url = f"/api/download/{result['id']}"
        download = client.get(url, params=DOWNLOAD_QUERY)
        assert download.content == b'result'
        assert not directory.exists()
        assert client.get(url, params=DOWNLOAD_QUERY).status_code == 404


@pytest.mark.parametrize('outcome', ['range', 'expiry', 'shutdown'])
def test_unclaimed_or_failed_download_is_cleaned(monkeypatch, job_directories, outcome):
    monkeypatch.setattr('crypt_sound.server.encode_file', _write_result)
    if outcome == 'expiry':
        monkeypatch.setattr('crypt_sound.server.RESULT_TTL_SECONDS', 0)
    with TestClient(create_app('token')) as client:
        response = client.post('/api/process', params=UPLOAD_PARAMS, headers=UPLOAD_HEADERS, content=b'source')
        assert response.status_code == 200, response.text
        url = f"/api/download/{response.json()['id']}"
        if outcome == 'range':
            download = client.get(url, params=DOWNLOAD_QUERY, headers={'range': 'bytes=100-200'})
            supports_ranges = 'accept-ranges' in FileResponse(job_directories / 'unused').headers
            assert download.status_code == (416 if supports_ranges else 200)
        if outcome != 'shutdown':
            assert client.get(url, params=DOWNLOAD_QUERY).status_code == 404
            assert not list(job_directories.iterdir())
        else:
            assert len(list(job_directories.iterdir())) == 1
    assert not list(job_directories.iterdir())


def test_download_disconnect_cleans_result(monkeypatch, job_directories):
    def encode(source, result, codec, *, cover, video):
        result.write_bytes(b'x' * (2 * FileResponse.chunk_size))

    monkeypatch.setattr('crypt_sound.server.encode_file', encode)
    app = create_app('token')

    async def download_then_disconnect():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://testserver') as client:
            response = await client.post('/api/process', params=UPLOAD_PARAMS, headers=UPLOAD_HEADERS, content=b'source')
            assert response.status_code == 200, response.text
            path = f"/api/download/{response.json()['id']}"
            disconnected = asyncio.Event()
            bodies = []

            async def receive():
                await disconnected.wait()
                return {'type': 'http.disconnect'}

            async def send(message):
                if message['type'] == 'http.response.body':
                    bodies.append(message['body'])
                    disconnected.set()
                    await asyncio.sleep(0)

            await app(_http_scope('GET', path, DOWNLOAD_QUERY, {}), receive, send)
            assert [len(body) for body in bodies] == [FileResponse.chunk_size]
            assert not list(job_directories.iterdir())
            assert (await client.get(path, params=DOWNLOAD_QUERY)).status_code == 404

    asyncio.run(download_then_disconnect())


@pytest.mark.parametrize('disconnect_client', [False, True])
def test_cancelled_processing_keeps_uploads_until_worker_finishes(monkeypatch, job_directories, disconnect_client):
    app = create_app('token')
    media_read = threading.Event()

    async def cancel_processing():
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = threading.Event()
        disconnected = asyncio.Event()
        sent_body = False
        statuses = []

        def encode(source, result, codec, *, cover, video):
            loop.call_soon_threadsafe(started.set)
            if not release.wait(timeout=5):
                raise TimeoutError('processing was not released')
            if source.read_bytes() == b'source':
                media_read.set()
            result.write_bytes(b'result')

        async def receive():
            nonlocal sent_body
            if not sent_body:
                sent_body = True
                return {'type': 'http.request', 'body': b'source', 'more_body': False}
            await disconnected.wait()
            return {'type': 'http.disconnect'}

        async def send(message):
            if message['type'] == 'http.response.start':
                statuses.append(message['status'])

        monkeypatch.setattr('crypt_sound.server.encode_file', encode)
        async with app.router.lifespan_context(app):
            scope = _http_scope('POST', '/api/process', UPLOAD_PARAMS, UPLOAD_HEADERS)
            request = asyncio.create_task(app(scope, receive, send))
            try:
                await asyncio.wait_for(started.wait(), timeout=5)
                if disconnect_client:
                    disconnected.set()
                    await asyncio.wait_for(request, timeout=5)
                    assert statuses == [400]
                else:
                    request.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await request
                    assert not statuses
                directory, = job_directories.iterdir()
                assert (directory / 'uploads' / 'source.wav').is_file()
            finally:
                release.set()

    asyncio.run(cancel_processing())
    assert media_read.is_set()
    assert not list(job_directories.iterdir())
