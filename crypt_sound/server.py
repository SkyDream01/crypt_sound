# SPDX-License-Identifier: GPL-3.0-only
# This file is part of Crypt Sound. See LICENSE for terms; provided without warranty.
import asyncio
import base64
import binascii
import json
import secrets
import shutil
import subprocess
from contextlib import ExitStack, asynccontextmanager, suppress
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from tempfile import mkdtemp
import numpy as np
from fastapi import FastAPI, Header, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import ClientDisconnect
from .dsp import Scrambler, StreamDecoder
from .media import decode_file, encode_file

WEB = Path(__file__).parent / "web"
MAX_UPLOAD_BYTES = 2 * 1024 * 1024 * 1024
RESULT_TTL_SECONDS = 15 * 60
VIDEO_OUTPUTS = {".mp4", ".mkv"}


@dataclass(frozen=True)
class _Download:
    path: Path
    filename: str
    expiry: asyncio.TimerHandle


async def _wait_for_disconnect(receive):
    while (await receive())["type"] != "http.disconnect":
        pass


class _DownloadResponse(FileResponse):
    async def __call__(self, scope, receive, send):
        disconnect = asyncio.create_task(_wait_for_disconnect(receive))

        async def send_to_client(message):
            if disconnect.done():
                raise ClientDisconnect()
            try:
                await send(message)
            except OSError as exc:
                raise ClientDisconnect() from exc

        try:
            await super().__call__(scope, receive, send_to_client)
        except ClientDisconnect:
            pass
        finally:
            disconnect.cancel()
            shutil.rmtree(Path(self.path).parent, ignore_errors=True)
            with suppress(asyncio.CancelledError):
                await disconnect


def _safe_filename(filename):
    name = "".join(c for c in filename.replace("\\", "/").rsplit("/", 1)[-1] if c.isprintable()).strip()
    if not name or name in {".", ".."} or len(name) > 255:
        raise HTTPException(status_code=400, detail="文件名无效")
    return name


def _audio_key(encoded_key):
    message = "密钥不能为空，且不能超过 1024 字符"
    if not encoded_key or len(encoded_key) > 6000:
        raise HTTPException(status_code=422, detail=message)
    try:
        key = base64.b64decode(encoded_key, validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        raise HTTPException(status_code=422, detail="音轨密钥编码无效")
    if not key or len(key) > 1024:
        raise HTTPException(status_code=422, detail=message)
    return key


def _result_name(mode, source_name, picture_name):
    if mode == "decode":
        return f"{Path(source_name).stem or 'audio'}-decrypted.wav"
    suffix = ".wav"
    if picture_name:
        picture_suffix = Path(picture_name).suffix.lower()
        suffix = picture_suffix if picture_suffix in VIDEO_OUTPUTS else ".mkv"
    return f"{Path(picture_name or source_name).stem or 'audio'}-encrypted{suffix}"


async def _receive_uploads(request, parts):
    received = 0
    with ExitStack() as files:
        destinations = iter(parts)
        path, remaining = next(destinations)
        output = files.enter_context(path.open("wb"))
        async for chunk in request.stream():
            received += len(chunk)
            if received > MAX_UPLOAD_BYTES:
                raise HTTPException(status_code=413, detail="文件超过 2 GB 限制")
            data = memoryview(chunk)
            while remaining is not None and len(data) >= remaining:
                output.write(data[:remaining])
                data = data[remaining:]
                output.close()
                path, remaining = next(destinations)
                output = files.enter_context(path.open("wb"))
            output.write(data)
            if remaining is not None:
                remaining -= len(data)
    return received


def _process_upload(mode, key, source, result, cover, video):
    codec = Scrambler(key)
    if mode == "encode":
        encode_file(source, result, codec, cover=cover, video=video)
        carrier_mode = "hidden" if cover is not None else "standard"
    else:
        carrier_mode = decode_file(source, result, StreamDecoder(codec)).mode
    shutil.rmtree(source.parent)
    return carrier_mode


def _discard_abandoned_upload(directory, task):
    if not task.cancelled():
        task.exception()
    shutil.rmtree(directory, ignore_errors=True)


async def _wait_for_processing(request, work):
    disconnect = asyncio.create_task(_wait_for_disconnect(request.receive))
    try:
        await asyncio.wait((work, disconnect), return_when=asyncio.FIRST_COMPLETED)
        if disconnect.done():
            disconnect.result()
            raise ClientDisconnect()
        return work.result()
    finally:
        disconnect.cancel()


def create_app(token: str, port: int = 8765):
    origins = {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}
    active = set()
    downloads: dict[str, _Download] = {}
    processing_tasks: set[asyncio.Task] = set()

    @asynccontextmanager
    async def lifespan(app):
        try:
            yield
        finally:
            if processing_tasks:
                await asyncio.gather(*(asyncio.shield(task) for task in processing_tasks), return_exceptions=True)
            for result in downloads.values():
                result.expiry.cancel()
                shutil.rmtree(result.path.parent, ignore_errors=True)
            downloads.clear()

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"])

    @app.get("/")
    async def index():
        return FileResponse(WEB / "index.html")

    @app.get("/client.js")
    async def client():
        return FileResponse(WEB / "client.js", media_type="application/javascript")

    @app.get("/capture.js")
    async def capture():
        return FileResponse(WEB / "capture.js", media_type="application/javascript")

    def check_local_request(request: Request, supplied_token: str):
        if request.headers.get("origin") not in origins:
            raise HTTPException(status_code=403, detail="本地网页来源无效")
        if not secrets.compare_digest(supplied_token, token):
            raise HTTPException(status_code=403, detail="本地访问令牌错误")

    def expire_download(job_id: str):
        result = downloads.pop(job_id, None)
        if result is not None:
            shutil.rmtree(result.path.parent, ignore_errors=True)

    @app.post("/api/process")
    async def process_file(
        request: Request,
        mode: str,
        filename: str = "audio",
        source_kind: str | None = None,
        source_bytes: int | None = None,
        cover_bytes: int | None = None,
        video_filename: str | None = None,
        x_local_token: str = Header(default=""),
        x_audio_key_b64: str = Header(default=""),
    ):
        check_local_request(request, x_local_token)
        if mode not in {"encode", "decode"}:
            raise HTTPException(status_code=422, detail="请选择加密或解密")
        if source_kind not in {None, "audio", "video"}:
            raise HTTPException(status_code=422, detail="请选择音频或视频来源")
        separate_video = video_filename is not None
        if mode == "decode" and any(x is not None for x in (source_kind, source_bytes, cover_bytes, video_filename)):
            raise HTTPException(status_code=422, detail="解密只需要一个载波文件")
        if (source_bytes is not None and source_bytes <= 0
                or separate_video and source_bytes is None
                or cover_bytes is not None and (not separate_video or cover_bytes <= 0)):
            raise HTTPException(status_code=422, detail="独立素材的文件长度无效")
        audio_key = _audio_key(x_audio_key_b64)
        try:
            content_length = int(request.headers.get("content-length", "0"))
        except ValueError:
            raise HTTPException(status_code=400, detail="上传长度无效")
        if content_length > MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail="文件超过 2 GB 限制")
        minimum_body = (source_bytes or 0) + (cover_bytes or 0)
        missing_part = "缺少独立视频或上传的素材不完整" if separate_video else "缺少伪装音频"
        if minimum_body and content_length and content_length <= minimum_body:
            raise HTTPException(status_code=422, detail=missing_part)

        safe_name = _safe_filename(filename)
        source_suffix = Path(safe_name).suffix.lower()
        picture_name = None
        if separate_video:
            picture_name = _safe_filename(video_filename)
        elif source_kind == "video" or (source_kind is None and source_suffix in VIDEO_OUTPUTS):
            picture_name = safe_name
        result_name = _result_name(mode, safe_name, picture_name)
        result_suffix = Path(result_name).suffix

        directory = Path(mkdtemp(prefix="crypt-sound-web-"))
        work = None
        try:
            uploads = directory / "uploads"
            uploads.mkdir()
            source_path = uploads / f"source{source_suffix}"
            cover_path = None
            video_path = None
            parts = [(source_path, source_bytes)]
            # Legacy uploads end in the cover. A separate video always comes last.
            if cover_bytes is not None or (source_bytes is not None and not separate_video):
                cover_path = uploads / "cover"
                parts.append((cover_path, cover_bytes))
            if separate_video:
                video_path = uploads / f"video{Path(picture_name).suffix.lower()}"
                parts.append((video_path, None))
            result_path = directory / f"result{result_suffix}"

            received = await _receive_uploads(request, parts)
            if received == 0:
                raise HTTPException(status_code=422, detail="请选择一个非空文件")
            if received <= minimum_body:
                raise HTTPException(status_code=422, detail=missing_part)

            work = asyncio.create_task(asyncio.to_thread(
                _process_upload, mode, audio_key, source_path, result_path, cover_path, video_path,
            ))
            processing_tasks.add(work)
            work.add_done_callback(processing_tasks.discard)
            carrier_mode = await _wait_for_processing(request, work)

            job_id = secrets.token_urlsafe(24)
            expiry = asyncio.get_running_loop().call_later(RESULT_TTL_SECONDS, expire_download, job_id)
            downloads[job_id] = _Download(result_path, result_name, expiry)
            directory = None
            return JSONResponse({"id": job_id, "filename": result_name, "carrier_mode": carrier_mode},
                                headers={"Cache-Control": "no-store"})
        except ClientDisconnect:
            raise HTTPException(status_code=400, detail="上传连接已中断") from None
        except FileNotFoundError:
            raise HTTPException(status_code=503, detail="请安装 FFmpeg 并确认 ffmpeg 和 ffprobe 位于 PATH。")
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        except RuntimeError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        except subprocess.CalledProcessError:
            raise HTTPException(status_code=422, detail="FFmpeg 处理失败。请确认文件有效，并且视频文件包含视频轨道。")
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"本地文件处理失败：{exc}")
        finally:
            if directory is not None:
                if work is None:
                    shutil.rmtree(directory, ignore_errors=True)
                elif work.done():
                    _discard_abandoned_upload(directory, work)
                else:
                    # A disconnected request cannot stop a thread that's still using the files.
                    work.add_done_callback(partial(_discard_abandoned_upload, directory))

    @app.get("/api/download/{job_id}")
    async def download_file(job_id: str, request: Request, token_query: str = Query(default="", alias="token")):
        origin = request.headers.get("origin")
        if origin is not None and origin not in origins:
            raise HTTPException(status_code=403, detail="本地网页来源无效")
        if not secrets.compare_digest(token_query, token):
            raise HTTPException(status_code=403, detail="本地访问令牌错误")
        result = downloads.pop(job_id, None)
        if result is None:
            raise HTTPException(status_code=404, detail="下载已过期或已使用，请重新处理文件")
        result.expiry.cancel()
        return _DownloadResponse(
            result.path,
            filename=result.filename,
            media_type="application/octet-stream",
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer"},
        )

    @app.websocket("/stream")
    async def stream(ws: WebSocket):
        if ws.headers.get("origin") not in origins or len(active) >= 2:
            await ws.close(code=1008)
            return
        active.add(ws)
        try:
            await ws.accept()
            raw = await asyncio.wait_for(ws.receive_text(), timeout=10)
            if len(raw) > 4096:
                raise ValueError("Handshake too large")
            hello = json.loads(raw)
            if not isinstance(hello, dict) or not isinstance(hello.get("token"), str):
                raise ValueError("Invalid handshake")
            if not secrets.compare_digest(hello["token"], token):
                await ws.close(code=1008, reason="本地访问令牌错误")
                return
            key = hello.get("key")
            if not isinstance(key, str):
                raise ValueError("Invalid key")
            decoder = StreamDecoder(await asyncio.to_thread(Scrambler, key))
            await ws.send_json({"ready": True, "rate": 48000})
            while True:
                raw = await asyncio.wait_for(ws.receive_bytes(), timeout=30)
                if not raw or len(raw) > 65536 or len(raw) % 8:
                    raise ValueError("Invalid PCM length")
                blocks = await asyncio.to_thread(decoder.feed, np.frombuffer(raw, "<f4").reshape(-1, 2))
                for block in blocks:
                    await ws.send_bytes(block.astype("<f4").tobytes())
                await ws.send_json({"packets": decoder.packets, "discarded": decoder.discarded})
        except WebSocketDisconnect:
            pass
        except (ValueError, TypeError, KeyError, asyncio.TimeoutError):
            await ws.close(code=1008, reason="无效输入或连接超时")
        finally:
            active.discard(ws)
    return app
