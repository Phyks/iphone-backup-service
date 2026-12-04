import asyncio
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
