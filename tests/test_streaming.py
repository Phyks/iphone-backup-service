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
        ("import time; time.sleep(30)", -15),
        (
            "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            "print('x'*200000, flush=True); time.sleep(30)",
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
        async def consume() -> None:
            command = main.run_command([sys.executable, "-c", script], "device")
            try:
                async for _ in command:
                    await asyncio.sleep(30)
            finally:
                await command.aclose()

        task = asyncio.create_task(consume())
        while child is None:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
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

        await response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send)
        assert closed.is_set()

    asyncio.run(scenario())


def test_normal_real_child_stream_finishes() -> None:
    async def collect() -> str:
        return "".join(
            [
                part
                async for part in main.run_command(
                    [sys.executable, "-c", "print('complete')"], "device"
                )
            ]
        )

    output = asyncio.run(collect())
    assert "complete\n" in output
    assert "DONE WITH EXIT CODE 0" in output
