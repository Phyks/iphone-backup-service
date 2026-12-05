#!/usr/bin/env python3
from __future__ import annotations

import asyncio
import codecs
import subprocess
from pathlib import Path
from typing import AsyncGenerator, Awaitable, Callable

import anyio
import requests
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from slugify import slugify
from starlette.types import Message, Receive, Scope, Send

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
        if not await _ping_healthchecks(f"{config.HC_ENDPOINT}/{slug}/start?create=1"):
            yield "\n[ERROR] UNABLE TO REACH HEALTHCHECKS INSTANCE\n"

    terminal_ping_started = False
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
    except (asyncio.CancelledError, GeneratorExit) as cancellation:
        # If cancellation raced process creation, take ownership of the child.
        with anyio.CancelScope(shield=True):
            try:
                process = await launch
            except BaseException:
                raise cancellation
            await _stop_process(process)
            if config.HC_ENDPOINT and not terminal_ping_started:
                terminal_ping_started = True
                await _ping_healthchecks(_terminal_url(slug, process.returncode))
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
            if config.HC_ENDPOINT and not terminal_ping_started:
                terminal_ping_started = True
                await _ping_healthchecks(_terminal_url(slug, process.returncode))
        raise
    except Exception:
        with anyio.CancelScope(shield=True):
            await _stop_process(process)
            if config.HC_ENDPOINT and not terminal_ping_started:
                terminal_ping_started = True
                await _ping_healthchecks(_terminal_url(slug, process.returncode))
        raise
    healthcheck_ok = True
    if config.HC_ENDPOINT and not terminal_ping_started:
        terminal_ping_started = True
        healthcheck_ok = await _ping_healthchecks(_terminal_url(slug, rc))
    if rc != 0:
        yield f"\n[ERROR] exited with code {rc}\n"
    if config.HC_ENDPOINT and not healthcheck_ok:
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


def _terminal_url(slug: str, returncode: int | None) -> str:
    outcome = "" if returncode == 0 else "/fail"
    return f"{config.HC_ENDPOINT}/{slug}{outcome}?create=1"


async def _ping_healthchecks(url: str) -> bool:
    """Bounded HealthChecks request, performed away from the event loop."""
    try:
        with anyio.fail_after(HEALTHCHECK_TIMEOUT_SECONDS):
            await anyio.to_thread.run_sync(_healthcheck_request, url, abandon_on_cancel=True)
        return True
    except (TimeoutError, requests.exceptions.RequestException):
        return False


def _healthcheck_request(url: str) -> None:
    response = requests.get(url, timeout=HEALTHCHECK_TIMEOUT_SECONDS)
    response.raise_for_status()


class DisconnectStreamingResponse(StreamingResponse):
    """Stream while independently listening for ASGI http.disconnect."""

    async def listen_for_disconnect(self, receive: Receive) -> None:
        await super().listen_for_disconnect(receive)

    async def stream_response(self, send: Send) -> None:
        async def safe_send(message: Message) -> None:
            try:
                await send(message)
            except OSError as exc:
                raise _ASGISendDisconnected from exc

        try:
            await super().stream_response(safe_send)
        except _ASGISendDisconnected:
            return

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def run_and_cancel(
            other: Callable[[], Awaitable[None]], task_group: anyio.abc.TaskGroup
        ) -> None:
            await other()
            task_group.cancel_scope.cancel()

        try:
            async with anyio.create_task_group() as task_group:
                task_group.start_soon(
                    run_and_cancel, lambda: self.stream_response(send), task_group
                )
                task_group.start_soon(
                    run_and_cancel, lambda: self.listen_for_disconnect(receive), task_group
                )
            if self.background is not None:
                await self.background()
        finally:
            close = getattr(self.body_iterator, "aclose", None)
            if close is not None:
                with anyio.CancelScope(shield=True):
                    await close()


class _ASGISendDisconnected(Exception):
    """Internal marker: the ASGI server's send callable raised OSError."""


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
        return next(
            line.split(":")[1].strip()
            for line in info
            if line.startswith("DeviceName:")
        )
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
    uuids = (
        subprocess.check_output(["idevice_id"] + config.NETWORK_SWITCH)
        .decode()
        .splitlines()
    )
    return {uuid: get_device_name(uuid) for uuid in uuids}


@app.get("/backup/{device_id}")
async def backup_device(device_id: DeviceID) -> StreamingResponse:
    """
    Run the device backup with idevicebackup2 and stream output to the browser.

    :param device_id: A device UUID.
    """
    device_name = get_device_name(device_id)
    if not device_name:
        return StreamingResponse(
            f"ERROR: Device {device_id} not found!", media_type="text/plain"
        )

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
