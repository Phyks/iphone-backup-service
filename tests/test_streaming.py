import asyncio
import sys
from typing import Any

import pytest

from iphone_backup_service import main  # type: ignore[import-untyped]


class FakeStdout:
    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = iter(chunks)
        self.read_sizes: list[int] = []

    async def read(self, size: int) -> bytes:
        self.read_sizes.append(size)
        return next(self.chunks, b"")


class FakeProcess:
    def __init__(self, chunks: list[bytes], returncode: int) -> None:
        self.stdout = FakeStdout(chunks)
        self.returncode = returncode

    async def wait(self) -> int:
        return self.returncode


@pytest.mark.parametrize("returncode", [0, 7])
def test_streams_bounded_chunks_without_waiting_for_newline(
    monkeypatch: pytest.MonkeyPatch, returncode: int
) -> None:
    # libimobiledevice/tools/idevicebackup2.c progress_init/render:
    # reserve 4 lines; restore, move up 3, then clear each line with CSI 2K.
    # Split the actual frame over reads and also split a UTF-8 character.
    chunks = [
        b"Starting \xe2",
        b"\x9c\x85\n\n\n\x1b[s\x1b[u\x1b[1A\x1b[1A\x1b[1A",
        b"\x1b[2K\rBackup [########] 40%\n\x1b[2K\rSending file\n",
        b"\x1b[2K\r[====>] 50%\n\x1b[2K\rStatus Receiving files\x1b[s",
        b"\r40%\r50%",
    ]
    process = FakeProcess(chunks, returncode)

    async def create_process(*args: Any, **kwargs: Any) -> FakeProcess:
        return process

    monkeypatch.setattr(main.config, "HC_ENDPOINT", None)
    monkeypatch.setattr(main.asyncio, "create_subprocess_exec", create_process)

    async def collect() -> str:
        output: list[str] = []
        stream = main.run_command(["fake"], "device")
        output.append(await anext(stream))
        # The first chunk is yielded before requesting another pipe read.
        assert len(process.stdout.read_sizes) == 1
        output.extend([part async for part in stream])
        return "".join(output)

    output = asyncio.run(collect())
    assert output.startswith("Starting ✅\n\n\n\x1b[s")
    assert "\x1b[u\x1b[1A\x1b[1A\x1b[1A\x1b[2K\rBackup" in output
    assert "\x1b[2K\rStatus Receiving files\x1b[s" in output
    # Normal log lines use LF while progress redraws with CR/CSI.
    assert "\r\n" not in output
    assert f"DONE WITH EXIT CODE {returncode}" in output
    assert process.stdout.read_sizes and set(process.stdout.read_sizes) == {4096}


@pytest.mark.parametrize(
    ("script", "expected_signal"),
    [
        ("import time; print('READY', flush=True); time.sleep(30)", -15),
        (
            "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            "print('READY', flush=True); print('x'*2000000, flush=True); time.sleep(30)",
            -9,
        ),
    ],
)
def test_cancel_reaps_real_child_and_drains_pipe(
    monkeypatch: pytest.MonkeyPatch, script: str, expected_signal: int
) -> None:
    monkeypatch.setattr(main.config, "HC_ENDPOINT", None)
    monkeypatch.setattr(main, "TERMINATE_GRACE_SECONDS", 0.1)

    async def cancel_after_start() -> int:
        ready = asyncio.Event()

        async def consume() -> None:
            command = main.run_command([sys.executable, "-c", script], "device")
            try:
                async for chunk in command:
                    if "READY" in chunk:
                        ready.set()
                    await asyncio.Event().wait()
            finally:
                await command.aclose()

        task = asyncio.create_task(consume())
        async with asyncio.timeout(5):
            await ready.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            async with asyncio.timeout(5):
                await task
        assert child.returncode is not None
        return int(child.returncode)

    original = main.asyncio.create_subprocess_exec
    child: Any = None

    async def capture(*args: Any, **kwargs: Any) -> Any:
        nonlocal child
        child = await original(*args, **kwargs)
        return child

    monkeypatch.setattr(main.asyncio, "create_subprocess_exec", capture)
    assert asyncio.run(cancel_after_start()) == expected_signal


def test_disconnect_cancels_stream_even_when_send_is_blocked() -> None:
    async def scenario() -> None:
        started = asyncio.Event()
        closed = asyncio.Event()
        allow_send = asyncio.Event()

        async def body() -> Any:
            try:
                started.set()
                yield "payload"
                await asyncio.sleep(30)
            finally:
                closed.set()

        response = main.DisconnectStreamingResponse(body())
        received = False

        async def receive() -> dict[str, str]:
            nonlocal received
            if not received:
                received = True
                await started.wait()
                return {"type": "http.disconnect"}
            await asyncio.sleep(30)
            return {"type": "http.disconnect"}

        async def send(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.body" and message.get("body"):
                await allow_send.wait()

        async with asyncio.timeout(5):
            await response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send)
        assert closed.is_set()

    asyncio.run(scenario())


def test_normal_real_child_stream_finishes(monkeypatch: pytest.MonkeyPatch) -> None:
    async def collect() -> str:
        return "".join(
            [
                part
                async for part in main.run_command(
                    [sys.executable, "-c", "print('complete')"], "device"
                )
            ]
        )

    monkeypatch.setattr(main.config, "HC_ENDPOINT", None)
    output = asyncio.run(collect())
    assert "complete\n" in output
    assert "DONE WITH EXIT CODE 0" in output


def test_asgi_send_oserror_closes_stream() -> None:
    async def scenario() -> None:
        closed = asyncio.Event()

        async def body() -> Any:
            try:
                yield "payload"
            finally:
                closed.set()

        async def receive() -> dict[str, str]:
            await asyncio.sleep(30)
            return {"type": "http.disconnect"}

        async def send(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.body":
                raise OSError("client disconnected")

        async with asyncio.timeout(5):
            await main.DisconnectStreamingResponse(body())(
                {"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send
            )
        assert closed.is_set()

    asyncio.run(scenario())


def test_disconnect_after_process_exit_reports_actual_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        monkeypatch.setattr(main.config, "HC_ENDPOINT", "https://hc.example")
        original = main.asyncio.create_subprocess_exec
        child: Any = None
        pings: list[str] = []

        async def capture(*args: Any, **kwargs: Any) -> Any:
            nonlocal child
            child = await original(*args, **kwargs)
            return child

        monkeypatch.setattr(main.asyncio, "create_subprocess_exec", capture)
        monkeypatch.setattr(main, "_healthcheck_request", pings.append)
        stream = main.run_command([sys.executable, "-c", "print('finished')"], "device")
        assert "finished" in await anext(stream)
        async with asyncio.timeout(5):
            await child.wait()
            await stream.aclose()
        assert pings == [
            "https://hc.example/device/start?create=1",
            "https://hc.example/device?create=1",
        ]

    asyncio.run(scenario())


def test_cancel_racing_process_launch_still_reaps_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        original = main.asyncio.create_subprocess_exec
        launch_started = asyncio.Event()
        release_launch = asyncio.Event()
        child: Any = None

        async def delayed_launch(*args: Any, **kwargs: Any) -> Any:
            nonlocal child
            child = await original(*args, **kwargs)
            launch_started.set()
            await release_launch.wait()
            return child

        monkeypatch.setattr(main.config, "HC_ENDPOINT", None)
        monkeypatch.setattr(main.asyncio, "create_subprocess_exec", delayed_launch)
        stream = main.run_command([sys.executable, "-c", "import time; time.sleep(30)"], "device")
        next_chunk = asyncio.create_task(anext(stream))
        async with asyncio.timeout(5):
            await launch_started.wait()
        next_chunk.cancel()
        release_launch.set()
        with pytest.raises(asyncio.CancelledError):
            async with asyncio.timeout(5):
                await next_chunk
        assert child.returncode is not None

    asyncio.run(scenario())


def test_cancel_during_terminal_ping_does_not_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        monkeypatch.setattr(main.config, "HC_ENDPOINT", "https://hc.example")
        urls: list[str] = []
        terminal_ping_started = asyncio.Event()

        async def ping(url: str) -> bool:
            urls.append(url)
            if "/start?" not in url:
                terminal_ping_started.set()
                await asyncio.Event().wait()
            return True

        monkeypatch.setattr(main, "_ping_healthchecks", ping)
        stream = main.run_command([sys.executable, "-c", "print('finished')"], "device")
        assert "finished" in await anext(stream)
        next_chunk = asyncio.create_task(anext(stream))
        async with asyncio.timeout(5):
            await terminal_ping_started.wait()
        next_chunk.cancel()
        with pytest.raises(asyncio.CancelledError):
            async with asyncio.timeout(5):
                await next_chunk
        assert urls == [
            "https://hc.example/device/start?create=1",
            "https://hc.example/device?create=1",
        ]

    asyncio.run(scenario())


def test_term_handled_with_zero_exit_is_still_reported_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        monkeypatch.setattr(main.config, "HC_ENDPOINT", "https://hc.example")
        monkeypatch.setattr(main, "TERMINATE_GRACE_SECONDS", 0.1)
        pings: list[str] = []
        monkeypatch.setattr(main, "_healthcheck_request", pings.append)
        original = main.asyncio.create_subprocess_exec
        child: Any = None

        async def capture(*args: Any, **kwargs: Any) -> Any:
            nonlocal child
            child = await original(*args, **kwargs)
            return child

        monkeypatch.setattr(main.asyncio, "create_subprocess_exec", capture)
        ready = asyncio.Event()
        hold = asyncio.Event()

        async def consume() -> None:
            command = main.run_command(
                [
                    sys.executable,
                    "-c",
                    "import signal,sys; "
                    "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0)); "
                    "print('READY', flush=True); signal.pause()",
                ],
                "device",
            )
            try:
                async for chunk in command:
                    if "READY" in chunk:
                        ready.set()
                    await hold.wait()
            finally:
                await command.aclose()

        task = asyncio.create_task(consume())
        async with asyncio.timeout(5):
            await ready.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            async with asyncio.timeout(5):
                await task
        assert child.returncode == 0
        assert pings == [
            "https://hc.example/device/start?create=1",
            "https://hc.example/device/fail?create=1",
        ]

    asyncio.run(scenario())
