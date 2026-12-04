import asyncio

import pytest

from iphone_backup_service import main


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
def test_streams_bounded_chunks_without_waiting_for_newline(monkeypatch, returncode):
    # Exact upstream-style four-line save/restore redraw, deliberately split
    # across reads, followed by legacy CR-only progress and UTF-8 split bytes.
    chunks = [
        b"Starting \xe2",
        b"\x9c\x85\r\n\x1b[sline 1\nline 2\nline 3\n",
        b"\x1b[4A\x1b[Knew status\x1b[u\r40%\r50%",
    ]
    process = FakeProcess(chunks, returncode)

    async def create_process(*args, **kwargs):
        return process

    monkeypatch.setattr(main.config, "HC_ENDPOINT", None)
    monkeypatch.setattr(main.asyncio, "create_subprocess_exec", create_process)

    async def collect():
        return "".join([part async for part in main.run_command(["fake"], "device")])

    output = asyncio.run(collect())
    assert output.startswith("Starting ✅\r\n\x1b[s")
    assert "\x1b[4A\x1b[Knew status\x1b[u\r40%\r50%" in output
    assert f"DONE WITH EXIT CODE {returncode}" in output
    assert process.stdout.read_sizes and set(process.stdout.read_sizes) == {4096}
