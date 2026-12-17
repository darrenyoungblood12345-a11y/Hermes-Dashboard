"""Chat file routes: an upload in raw chunks, and downloads.

An upload never goes through a form parser (multipart spools to the temp
folder, which is a RAM disk on some servers, and caps nothing we want capped): the
browser names the file (POST /chat/files), then PUTs its bytes a chunk at a
time, each saying the byte it starts at. Files only ever leave as downloads
(Content-Disposition: attachment), whatever their type.
"""
import asyncio
import os
import stat

from fastapi import APIRouter, Form, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from starlette.requests import ClientDisconnect

from app.services import chat_files

router = APIRouter()

NO_ROOM = "The dashboard's disk has no room for this file."
NOT_FOUND = "No such file."


def _error(message: str, status_code: int, **extra) -> JSONResponse:
    return JSONResponse({"error": message, **extra}, status_code=status_code)


def _download(path, name: str, stat_result: os.stat_result) -> FileResponse:
    """*path* as a download named *name*: streamed, resumable (Range), and
    never shown as a page of the dashboard's own, whatever it holds."""
    return FileResponse(
        path, stat_result=stat_result, filename=name, media_type="application/octet-stream",
        content_disposition_type="attachment",
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


def _regular_file(path) -> os.stat_result | None:
    try:
        result = os.stat(path)
    except OSError:
        return None
    return result if stat.S_ISREG(result.st_mode) else None


@router.api_route("/chat/files/agent/{token}", methods=["GET", "HEAD"])
async def chat_agent_file_download(token: str):
    """A file Hermes handed over (chat_files.render_reply), by the signed
    link its card carries."""
    found = await asyncio.to_thread(chat_files.agent_file, token)
    if found is None:
        return _error(NOT_FOUND, 404)
    return _download(found[0], found[0].name, found[1])


@router.post("/chat/files")
async def chat_file_create(name: str = Form(""), size: str = Form("")):
    try:
        byte_count = int(size)
        upload = await asyncio.to_thread(chat_files.create_upload, name, byte_count)
    except ValueError:
        return _error("A file's size is a whole number of bytes.", 400)
    except chat_files.NoSpace:
        return _error(NO_ROOM, 507)
    return JSONResponse(upload, status_code=201)


@router.get("/chat/files/{upload_id}")
async def chat_file_status(upload_id: str):
    upload = await asyncio.to_thread(chat_files.upload_status, upload_id)
    return JSONResponse(upload) if upload else _error(NOT_FOUND, 404)


@router.put("/chat/files/{upload_id}")
async def chat_file_chunk(upload_id: str, request: Request, offset: int = 0):
    try:
        upload = await chat_files.write_chunk(upload_id, offset, request.stream())
    except chat_files.UnknownUpload:
        return _error(NOT_FOUND, 404)
    except chat_files.OffsetMismatch as e:
        return _error("The file is at another byte.", 409, offset=e.offset)
    except chat_files.Busy:
        return _error("This file is already being uploaded.", 409, busy=True)
    except chat_files.TooLong:
        return _error("More bytes arrived than the file said it has.", 400)
    except chat_files.NoSpace:
        return _error(NO_ROOM, 507)
    except ClientDisconnect:
        # Nobody is listening; what arrived is kept (its status says how much).
        return Response(status_code=400)
    return JSONResponse(upload)


@router.delete("/chat/files/{upload_id}")
async def chat_file_delete(upload_id: str):
    removed = await asyncio.to_thread(chat_files.delete_upload, upload_id)
    return Response(status_code=204) if removed else _error(NOT_FOUND, 404)


@router.api_route("/chat/files/{upload_id}/download", methods=["GET", "HEAD"])
async def chat_file_download(upload_id: str):
    found = await asyncio.to_thread(chat_files.upload_file, upload_id)
    stat_result = await asyncio.to_thread(_regular_file, found[0]) if found else None
    if stat_result is None:
        return _error(NOT_FOUND, 404)
    return _download(found[0], found[1]["name"], stat_result)
