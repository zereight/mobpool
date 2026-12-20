"""Long-lived AXe helper processes behind the GUI screen viewer (iOS).

Starting `axe` once per tap costs about half a second, and one simctl
screenshot per second makes a slow viewer. Two helpers stay up instead
while a viewer is open:

- `axe serve`: one command per stdin line, one JSON line back, in order.
- `axe stream-video --format raw`: a 4-byte big-endian length, then a JPEG.

Both exit on their own when this process dies (stdin EOF, SIGPIPE), and
both are closed here after a few idle seconds.
"""

from __future__ import annotations

import itertools
import json
import queue
import struct
import subprocess
import threading
import time
from typing import Callable

SERVE_READY_TIMEOUT_SEC = 5.0
SERVE_IDLE_SEC = 30.0
STREAM_IDLE_SEC = 5.0
# A stream that is alive but silent this long is treated as stuck.
STREAM_STALE_SEC = 5.0
STREAM_FIRST_FRAME_TIMEOUT_SEC = 3.0
# After a helper fails to start, the one-shot paths are used this long.
START_RETRY_SEC = 30.0
MAX_STREAMS = 2
MAX_FRAME_BYTES = 16 * 1024 * 1024
_JPEG_MAGIC = b"\xff\xd8"

# Frame numbers grow across streams and restarts, so a viewer's "newer
# than N" stays meaningful after a stream is replaced.
_frame_counter = itertools.count(1)


class AxeSessionUnavailable(RuntimeError):
    """The helper could not take the command; nothing reached the device."""


class AxeSessionError(RuntimeError):
    """The command was sent but its outcome is unknown or failed."""


def _stop_process(proc: "subprocess.Popen[bytes]") -> None:
    """Stop a helper. stdout is closed last: its reader thread holds the
    buffer until the process is gone and the read returns."""
    try:
        if proc.stdin is not None:
            proc.stdin.close()
            # `axe serve` exits by itself once its stdin closes.
            proc.wait(timeout=0.5)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                proc.kill()
        proc.wait(timeout=2.0)
    except (OSError, subprocess.TimeoutExpired):
        pass
    try:
        if proc.stdout is not None:
            proc.stdout.close()
    except (OSError, ValueError):
        pass


class AxeServeSession:
    """One `axe serve` process bound to one simulator."""

    def __init__(
        self, axe: str, udid: str, *, ready_timeout: float = SERVE_READY_TIMEOUT_SEC
    ) -> None:
        self.udid = udid
        self.last_used = time.monotonic()
        self._lock = threading.Lock()
        self._broken = False
        self._lines: "queue.Queue[bytes | None]" = queue.Queue()
        # stderr carries logs; an unread pipe would fill up and stall axe.
        self._proc = subprocess.Popen(
            [axe, "serve", "--udid", udid],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        threading.Thread(target=self._read_lines, daemon=True).start()
        try:
            ready = self._read_reply(ready_timeout)
            result = ready.get("data", {}).get("result", {})
            if ready.get("didError") or not result.get("ready"):
                raise AxeSessionError("axe serve did not become ready")
        except Exception:
            self.close()
            raise

    def _read_lines(self) -> None:
        stdout = self._proc.stdout
        try:
            while stdout is not None:
                line = stdout.readline()
                if not line:
                    break
                self._lines.put(line)
        except (OSError, ValueError):
            pass
        self._lines.put(None)

    def _read_reply(self, timeout: float) -> dict[str, object]:
        try:
            line = self._lines.get(timeout=timeout)
        except queue.Empty:
            raise AxeSessionError("axe serve did not answer in time") from None
        if line is None:
            raise AxeSessionError("axe serve exited")
        try:
            reply = json.loads(line)
        except ValueError:
            raise AxeSessionError("axe serve sent an unreadable answer") from None
        if not isinstance(reply, dict):
            raise AxeSessionError("axe serve sent an unreadable answer")
        return reply

    @property
    def alive(self) -> bool:
        return not self._broken and self._proc.poll() is None

    def request(self, args: list[str], timeout: float) -> None:
        """Run one command. Arguments must be plain words without spaces.

        Replies carry no request id, so after a timeout or a bad answer the
        process is discarded: a late answer must never pair with the next
        command.
        """
        if any((not arg) or any(ch.isspace() for ch in arg) for arg in args):
            raise ValueError("axe serve arguments must not contain whitespace")
        with self._lock:
            self.last_used = time.monotonic()
            stdin = self._proc.stdin
            if not self.alive or stdin is None or not self._lines.empty():
                self._discard()
                raise AxeSessionUnavailable("axe serve is not running")
            try:
                stdin.write((" ".join(args) + "\n").encode("ascii"))
                stdin.flush()
            except (OSError, ValueError):
                self._discard()
                raise AxeSessionUnavailable("axe serve is not running") from None
            try:
                reply = self._read_reply(timeout)
            except AxeSessionError:
                self._discard()
                raise
            self.last_used = time.monotonic()
        if reply.get("didError"):
            error = reply.get("error")
            message = error.get("message") if isinstance(error, dict) else None
            raise AxeSessionError(str(message or "axe command failed"))

    def _discard(self) -> None:
        self._broken = True
        _stop_process(self._proc)

    def close(self) -> None:
        self._discard()


class AxeVideoStream:
    """One `axe stream-video` process; keeps only the newest frame."""

    def __init__(
        self, axe: str, udid: str, *, fps: int, scale: float, quality: int
    ) -> None:
        self.udid = udid
        self.scale = scale
        self.last_used = time.monotonic()
        self._cond = threading.Condition()
        self._frame: bytes | None = None
        self._seq = 0
        self._frame_at = time.monotonic()
        self._closed = False
        self._proc = subprocess.Popen(
            [
                axe, "stream-video", "--udid", udid, "--format", "raw",
                "--fps", str(fps), "--scale", f"{scale:g}", "--quality", str(quality),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        threading.Thread(target=self._read_frames, daemon=True).start()

    def _read_exact(self, size: int) -> bytes | None:
        stdout = self._proc.stdout
        chunks: list[bytes] = []
        while size > 0 and stdout is not None:
            chunk = stdout.read(size)
            if not chunk:
                return None
            chunks.append(chunk)
            size -= len(chunk)
        return b"".join(chunks)

    def _read_frames(self) -> None:
        try:
            while True:
                header = self._read_exact(4)
                if header is None:
                    break
                (length,) = struct.unpack(">I", header)
                if not 0 < length <= MAX_FRAME_BYTES:
                    break
                data = self._read_exact(length)
                if data is None or not data.startswith(_JPEG_MAGIC):
                    break
                with self._cond:
                    if self._closed:
                        break
                    self._frame = data
                    self._seq = next(_frame_counter)
                    self._frame_at = time.monotonic()
                    self._cond.notify_all()
        except (OSError, ValueError):
            pass
        self.close()

    @property
    def alive(self) -> bool:
        return not self._closed

    def frame(self, after: int | None, timeout: float) -> tuple[bytes, int] | None:
        """Newest frame and its number, waiting up to `timeout` for one
        newer than `after`. None when the stream is gone or stuck."""
        deadline = time.monotonic() + max(0.0, timeout)
        with self._cond:
            self.last_used = time.monotonic()
            first = self._frame is None
            if first:
                deadline = max(deadline, time.monotonic() + STREAM_FIRST_FRAME_TIMEOUT_SEC)
            while not self._closed and (
                self._frame is None or (after is not None and self._seq <= after)
            ):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(remaining)
            self.last_used = time.monotonic()
            if self._closed or self._frame is None:
                return None
            if time.monotonic() - self._frame_at > STREAM_STALE_SEC:
                return None
            return self._frame, self._seq

    def close(self) -> None:
        with self._cond:
            already = self._closed
            self._closed = True
            self._cond.notify_all()
        if not already:
            _stop_process(self._proc)


class AxeSessionPool:
    """Per-simulator serve sessions and video streams, closed when idle."""

    def __init__(
        self,
        find_axe: Callable[[], str | None],
        *,
        fps: int = 8,
        scale: float = 0.5,
        quality: int = 65,
        max_streams: int = MAX_STREAMS,
        serve_idle_sec: float = SERVE_IDLE_SEC,
        stream_idle_sec: float = STREAM_IDLE_SEC,
    ) -> None:
        self._find_axe = find_axe
        self.fps, self.scale, self.quality = fps, scale, quality
        self.max_streams = max(1, max_streams)
        self.serve_idle_sec = serve_idle_sec
        self.stream_idle_sec = stream_idle_sec
        self._lock = threading.Lock()
        self._serves: dict[str, AxeServeSession] = {}
        self._streams: dict[str, AxeVideoStream] = {}
        self._retry_at: dict[tuple[str, str], float] = {}
        self._reaper: threading.Thread | None = None
        self._closed = False

    # -- input ---------------------------------------------------------

    def send(self, udid: str, args: list[str], timeout: float) -> bool:
        """Run one command through the simulator's serve session.

        False means nothing was sent and the caller may fall back to a
        one-shot `axe`. Once a command was written it is never repeated:
        a failure after that raises AxeSessionError.
        """
        session = self._serve_session(udid)
        if session is None:
            return False
        try:
            session.request(args, timeout)
        except AxeSessionUnavailable:
            self._drop_serve(udid, session)
            return False
        except AxeSessionError:
            if not session.alive:
                self._drop_serve(udid, session)
            raise
        return True

    def _serve_session(self, udid: str) -> AxeServeSession | None:
        with self._lock:
            if self._closed:
                return None
            session = self._serves.get(udid)
            if session is not None and session.alive:
                return session
            if session is not None:
                del self._serves[udid]
                session.close()
            if time.monotonic() < self._retry_at.get(("serve", udid), 0.0):
                return None
            axe = self._find_axe()
            if not axe:
                return None
            try:
                session = AxeServeSession(axe, udid)
            except (OSError, AxeSessionError):
                self._retry_at[("serve", udid)] = time.monotonic() + START_RETRY_SEC
                return None
            self._serves[udid] = session
            self._ensure_reaper_locked()
            return session

    def _drop_serve(self, udid: str, session: AxeServeSession) -> None:
        with self._lock:
            if self._serves.get(udid) is session:
                del self._serves[udid]
        session.close()

    # -- screen --------------------------------------------------------

    def frame(
        self, udid: str, after: int | None, timeout: float
    ) -> tuple[bytes, int, float] | None:
        """Newest stream frame as (jpeg, number, scale), or None when the
        stream cannot be used and the caller should take a screenshot."""
        stream = self._stream(udid)
        if stream is None:
            return None
        got = stream.frame(after, timeout)
        if got is None:
            self._drop_stream(udid, stream, failed=True)
            return None
        return got[0], got[1], stream.scale

    def _stream(self, udid: str) -> AxeVideoStream | None:
        evicted: list[AxeVideoStream] = []
        try:
            with self._lock:
                if self._closed:
                    return None
                stream = self._streams.get(udid)
                if stream is not None and stream.alive:
                    return stream
                if stream is not None:
                    del self._streams[udid]
                if time.monotonic() < self._retry_at.get(("stream", udid), 0.0):
                    return None
                axe = self._find_axe()
                if not axe:
                    return None
                while len(self._streams) >= self.max_streams:
                    oldest = min(self._streams, key=lambda k: self._streams[k].last_used)
                    evicted.append(self._streams.pop(oldest))
                try:
                    stream = AxeVideoStream(
                        axe, udid, fps=self.fps, scale=self.scale, quality=self.quality
                    )
                except OSError:
                    self._retry_at[("stream", udid)] = time.monotonic() + START_RETRY_SEC
                    return None
                self._streams[udid] = stream
                self._ensure_reaper_locked()
                return stream
        finally:
            for old in evicted:
                old.close()

    def _drop_stream(self, udid: str, stream: AxeVideoStream, *, failed: bool) -> None:
        with self._lock:
            if self._streams.get(udid) is stream:
                del self._streams[udid]
                if failed:
                    self._retry_at[("stream", udid)] = time.monotonic() + START_RETRY_SEC
        stream.close()

    # -- lifetime ------------------------------------------------------

    def _ensure_reaper_locked(self) -> None:
        if self._reaper is None or not self._reaper.is_alive():
            self._reaper = threading.Thread(target=self._reap, daemon=True)
            self._reaper.start()

    def _reap(self) -> None:
        while True:
            time.sleep(min(1.0, self.stream_idle_sec, self.serve_idle_sec) or 0.05)
            now = time.monotonic()
            idle: list[AxeServeSession | AxeVideoStream] = []
            with self._lock:
                for udid, serve in list(self._serves.items()):
                    if not serve.alive or now - serve.last_used > self.serve_idle_sec:
                        idle.append(self._serves.pop(udid))
                for udid, stream in list(self._streams.items()):
                    if not stream.alive or now - stream.last_used > self.stream_idle_sec:
                        idle.append(self._streams.pop(udid))
                done = self._closed or not (self._serves or self._streams)
                if done:
                    self._reaper = None
            for item in idle:
                item.close()
            if done:
                return

    def active(self) -> dict[str, list[str]]:
        with self._lock:
            return {"serve": sorted(self._serves), "stream": sorted(self._streams)}

    def close_device(self, udid: str) -> None:
        with self._lock:
            items = [self._serves.pop(udid, None), self._streams.pop(udid, None)]
        for item in items:
            if item is not None:
                item.close()

    def close(self) -> None:
        """Stop every helper; the pool starts nothing afterwards."""
        with self._lock:
            self._closed = True
            items: list[AxeServeSession | AxeVideoStream] = [
                *self._serves.values(), *self._streams.values()
            ]
            self._serves.clear()
            self._streams.clear()
        for item in items:
            item.close()
