"""Async subprocess runner with bounded output capture."""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Optional


@dataclass
class ProcessResult:
    returncode: int
    stdout: str
    stderr: str
    duration_ms: int
    timed_out: bool = False
    stdout_truncated: bool = False
    stderr_truncated: bool = False


async def _read_limited(
    stream: asyncio.StreamReader | None,
    limit_bytes: int,
    sink: list[bytes],
) -> tuple[int, bool]:
    """Read stream in chunks, keeping only the first limit_bytes."""
    if stream is None:
        return 0, False
    kept = 0
    total = 0
    truncated = False
    while True:
        chunk = await stream.read(4096)
        if not chunk:
            break
        total += len(chunk)
        if kept < limit_bytes:
            take = min(len(chunk), limit_bytes - kept)
            sink.append(chunk[:take])
            kept += take
            if take < len(chunk):
                truncated = True
        else:
            truncated = True
    return total, truncated


async def run_command(
    argv: list[str],
    *,
    timeout: Optional[float] = None,
    input_data: bytes | str | None = None,
    max_output_bytes: int = 256 * 1024,
    env: Optional[dict[str, str]] = None,
    cwd: Optional[str] = None,
) -> ProcessResult:
    started = time.monotonic()
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE if input_data is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            cwd=cwd,
        )
    except FileNotFoundError as exc:
        return ProcessResult(
            returncode=127,
            stdout="",
            stderr=f"executable not found: {argv[0] if argv else ''} ({exc})",
            duration_ms=int((time.monotonic() - started) * 1000),
        )
    except Exception as exc:
        return ProcessResult(
            returncode=1,
            stdout="",
            stderr=f"failed to start process: {exc}",
            duration_ms=int((time.monotonic() - started) * 1000),
        )

    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []
    out_task = asyncio.create_task(_read_limited(proc.stdout, max_output_bytes, out_chunks))
    err_task = asyncio.create_task(_read_limited(proc.stderr, max_output_bytes, err_chunks))

    async def _write_input() -> None:
        if input_data is None or proc.stdin is None:
            return
        data = input_data.encode("utf-8") if isinstance(input_data, str) else bytes(input_data)
        try:
            proc.stdin.write(data)
            await proc.stdin.drain()
        except Exception:
            pass
        finally:
            try:
                proc.stdin.close()
            except Exception:
                pass

    writer = asyncio.create_task(_write_input()) if input_data is not None else None
    timed_out = False
    try:
        if timeout and timeout > 0:
            returncode = await asyncio.wait_for(proc.wait(), timeout=timeout)
        else:
            returncode = await proc.wait()
    except asyncio.TimeoutError:
        timed_out = True
        try:
            proc.kill()
        except Exception:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
        except Exception:
            pass
        returncode = 124
    except asyncio.CancelledError:
        try:
            proc.kill()
        except Exception:
            pass
        for task in (writer, out_task, err_task):
            if task is not None:
                task.cancel()
        try:
            await asyncio.wait_for(proc.wait(), timeout=2)
        except Exception:
            pass
        raise

    for task in (writer, out_task, err_task):
        if task is None:
            continue
        try:
            await asyncio.wait_for(task, timeout=5)
        except Exception:
            task.cancel()

    out_truncated = False
    err_truncated = False
    try:
        _, out_truncated = await asyncio.wait_for(out_task, timeout=1)
    except Exception:
        pass
    try:
        _, err_truncated = await asyncio.wait_for(err_task, timeout=1)
    except Exception:
        pass

    stdout = b"".join(out_chunks).decode("utf-8", errors="replace")
    stderr = b"".join(err_chunks).decode("utf-8", errors="replace")
    return ProcessResult(
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
        duration_ms=int((time.monotonic() - started) * 1000),
        timed_out=timed_out,
        stdout_truncated=out_truncated,
        stderr_truncated=err_truncated,
    )
