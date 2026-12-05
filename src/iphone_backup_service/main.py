#!/usr/bin/env python3
from __future__ import annotations

import asyncio
import codecs
import subprocess
from pathlib import Path
from typing import Any, AsyncGenerator

import anyio
import requests
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from slugify import slugify

from iphone_backup_service import config

app = FastAPI(title="iPhone Backup Service", version="1.0.0")
TERMINATE_GRACE_SECONDS = 2.0
HEALTHCHECK_TIMEOUT_SECONDS = 2.0

# DeviceID type is an alias for string
DeviceID = str


async def run_command(
    cmd: list[str], slug: str, cwd: Path | None = None
) -> AsyncGenerator[str, None]:
    """
    Async subprocess helper

    :param cmd: The command to start as a list of arguments.
    :param slug: Device slug to infer the HealthChecks endpoint URL.
    :param cwd: The working directory (optional).
    :return: A generator for the subprocess stdout.
    """
    if config.HC_ENDPOINT:
        # Ping start healthchecks
        try:
            req = requests.get(f"{config.HC_ENDPOINT}/{slug}/start?create=1")
            req.raise_for_status()
        except requests.exceptions.RequestException:
            yield "\n[ERROR] UNABLE TO REACH HEALTHCHECKS INSTANCE\n"

    launch = asyncio.create_task(
        asyncio.create_subprocess_exec(
            *cmd,
            limit=1024 * 128,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            cwd=str(cwd) if cwd else None,
        )
    )
    try:
        process = await asyncio.shield(launch)
    except (asyncio.CancelledError, GeneratorExit):
        # If cancellation raced process creation, take ownership of the child.
        with anyio.CancelScope(shield=True):
            try:
                process = await launch
            except Exception:
                raise
            await _stop_process(process)
            if config.HC_ENDPOINT:
                await _report_abandoned_backup(slug)
        raise
    except Exception as exc:
        raise HTTPException(500, f"Failed to start process: {exc}") from exc

    assert process.stdout is not None

    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    try:
        while chunk := await process.stdout.read(4096):
            text = decoder.decode(chunk)
            if text:
                yield text
        remainder = decoder.decode(b"", final=True)
        if remainder:
            yield remainder

        rc = await process.wait()
    except (asyncio.CancelledError, GeneratorExit):
        with anyio.CancelScope(shield=True):
            await _stop_process(process)
            if config.HC_ENDPOINT:
                await _report_abandoned_backup(slug)
        raise
    if rc != 0:
        yield f"\n[ERROR] exited with code {rc}\n"
        if config.HC_ENDPOINT:
            try:
                req = requests.get(f"{config.HC_ENDPOINT}/{slug}/fail?create=1")
                req.raise_for_status()
            except requests.exceptions.RequestException:
                yield "\n[ERROR] UNABLE TO REACH HEALTHCHECKS INSTANCE\n"
    elif config.HC_ENDPOINT:
        try:
            req = requests.get(f"{config.HC_ENDPOINT}/{slug}?create=1")
            req.raise_for_status()
        except requests.exceptions.RequestException:
            yield "\n[ERROR] UNABLE TO REACH HEALTHCHECKS INSTANCE\n"

    yield "\n\n=====================\n"
    yield f"DONE WITH EXIT CODE {rc}\n"
    yield "=====================\n"


async def _stop_process(process: asyncio.subprocess.Process) -> None:
    """Terminate a disconnected backup, continuously draining its bounded pipe."""

    async def discard_output() -> None:
        if process.stdout is not None:
            while await process.stdout.read(4096):
                pass

    drain = asyncio.create_task(discard_output())
    try:
        if process.returncode is None:
            try:
                process.terminate()
            except ProcessLookupError:
                pass
        try:
            async with asyncio.timeout(TERMINATE_GRACE_SECONDS):
                await process.wait()
        except TimeoutError:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            await process.wait()
        await drain
    finally:
        if not drain.done():
            drain.cancel()
            await asyncio.gather(drain, return_exceptions=True)


async def _report_abandoned_backup(slug: str) -> None:
    """Best-effort HealthChecks failure ping without blocking ASGI cleanup."""
    url = f"{config.HC_ENDPOINT}/{slug}/fail?create=1"
    try:
        with anyio.fail_after(HEALTHCHECK_TIMEOUT_SECONDS):
            await anyio.to_thread.run_sync(_healthcheck_request, url, abandon_on_cancel=True)
    except (TimeoutError, requests.exceptions.RequestException):
        pass


def _healthcheck_request(url: str) -> None:
    response = requests.get(url, timeout=HEALTHCHECK_TIMEOUT_SECONDS)
    response.raise_for_status()


class DisconnectStreamingResponse(StreamingResponse):
    """Stream while independently listening for ASGI http.disconnect."""

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": self.status_code,
                "headers": self.raw_headers,
            }
        )
        disconnected = asyncio.Event()

        async def send_body() -> None:
            try:
                async for chunk in self.body_iterator:
                    if not isinstance(chunk, bytes):
                        chunk = chunk.encode(self.charset)
                    await send({"type": "http.response.body", "body": chunk, "more_body": True})
                await send({"type": "http.response.body", "body": b"", "more_body": False})
            finally:
                close = getattr(self.body_iterator, "aclose", None)
                if close is not None:
                    await close()

        async def watch_disconnect() -> None:
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    disconnected.set()
                    return

        sender = asyncio.create_task(send_body())
        watcher = asyncio.create_task(watch_disconnect())
        try:
            done, _ = await asyncio.wait((sender, watcher), return_when=asyncio.FIRST_COMPLETED)
            if watcher in done and disconnected.is_set():
                sender.cancel()
                await asyncio.gather(sender, return_exceptions=True)
            else:
                await asyncio.gather(sender, return_exceptions=False)
        finally:
            if not sender.done():
                sender.cancel()
            watcher.cancel()
            await asyncio.gather(sender, watcher, return_exceptions=True)


@app.get("/backup/{device_id}/view", include_in_schema=False)
async def backup_view(device_id: DeviceID) -> FileResponse:
    """Serve the browser terminal for a backup."""
    return FileResponse("index.html")


def get_device_name(device_id: DeviceID) -> str | None:
    """
    Get the device name (friendly name) from the device id.

    :param device_id: A device identifier (UUID).
    :return: The device name or ``None`` if device cannot be found.
    """
    try:
        info = (
            subprocess.check_output(
                ["ideviceinfo"] + config.NETWORK_SWITCH + ["-u", device_id],
                stderr=subprocess.STDOUT,
            )
            .decode()
            .splitlines()
        )
        return next(line.split(":")[1].strip() for line in info if line.startswith("DeviceName:"))
    except (StopIteration, subprocess.CalledProcessError):
        return None


@app.get("/", include_in_schema=False)
async def root() -> FileResponse:
    """
    Serve the webpage on root URL.
    """
    return FileResponse("index.html")


@app.get("/devices")
async def list_devices() -> dict[DeviceID, str | None]:
    """
    Get the list of available devices.

    :return: A dict mapping found device IDs with their friendly name.
    """
    uuids = subprocess.check_output(["idevice_id"] + config.NETWORK_SWITCH).decode().splitlines()
    return {uuid: get_device_name(uuid) for uuid in uuids}


@app.get("/backup/{device_id}")
async def backup_device(device_id: DeviceID) -> StreamingResponse:
    """
    Run the device backup with idevicebackup2 and stream output to the browser.

    :param device_id: A device UUID.
    """
    device_name = get_device_name(device_id)
    if not device_name:
        return StreamingResponse(f"ERROR: Device {device_id} not found!", media_type="text/plain")

    backup_dir = config.BACKUP_ROOT_PATH / device_name
    backup_dir.mkdir(parents=True, exist_ok=True)

    # Use stdbuf to ensure proper buffering of idevicebackup2 output.
    cmd = (
        ["stdbuf", "-oL", "idevicebackup2", "backup", "-u", device_id]
        + config.NETWORK_SWITCH
        + ["."]
    )

    # Read and stream output from the idevicebackup2 command
    async def stream() -> AsyncGenerator[str, None]:
        slug = slugify(device_name)
        yield f"Device slug is {slug}.\n"
        if config.HC_ENDPOINT:
            yield f"Will ping HealthChecks instance at {config.HC_ENDPOINT}/{slug}\n"
        command = run_command(cmd, slug, cwd=backup_dir)
        try:
            async for line in command:
                yield line
        finally:
            await command.aclose()

    return DisconnectStreamingResponse(stream(), media_type="text/plain")
