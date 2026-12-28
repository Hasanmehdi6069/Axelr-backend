# axelr_ring.py
"""axelr_ring.py — int16 ring buffer + watermark backpressure.

Byte layout (must match JS axelr-audio.js):
    16-byte header: <u32 head><u32 tail><u32 pad><u32 pad>
    Payload: capacity_samples * 2 B (int16 LE)

Kept separate: hot audio path. Nothing cold may be imported here.

Honest notes:
  * Anonymous mmap is NOT shared with JS/another process. The
    header mirrors Python's monotonic counters modulo 2^32 for
    layout compatibility; Python counters are authoritative, so
    the old ~74.6 h @16 kHz u32 overflow cannot corrupt used-count.
  * Lock-protected, not lock-free. read() copies once.
    read_view() aliases the mmap only when not wrapping; consume
    before the next write. Wrapping returns a copy.
  * No mmap.flush() per write: pointless on anonymous mmap and a
    syscall in the hot path.
  * selftest() runs on a throwaway buffer, never destroys live audio.
"""
from __future__ import annotations

import logging
import mmap
import struct
import threading
from dataclasses import dataclass
from enum import Enum
from typing import Any, Dict, Optional, Tuple

import numpy as np

try:
    from .axelr_utils import get_logger  # type: ignore
except Exception:
    def get_logger(name: str) -> logging.Logger:  # type: ignore
        return logging.getLogger(name)

logger = get_logger(__name__)

_HEADER_FMT = "<IIII"
_HEADER_SIZE = struct.calcsize(_HEADER_FMT)
_BYTES_PER_SAMPLE = 2
_U32 = 1 << 32

__all__ = ["WatermarkState", "RingBufferConfig", "ZeroCopyRingBuffer"]


class WatermarkState(Enum):
    LOW = "low"
    NORMAL = "normal"
    HIGH = "high"


@dataclass(frozen=True)
class RingBufferConfig:
    capacity_samples: int
    sample_rate: int = 16000
    bit_depth: int = 16
    low_watermark: float = 0.25
    high_watermark: float = 0.75

    def __post_init__(self) -> None:
        if self.capacity_samples <= 0:
            raise ValueError("capacity_samples must be > 0")
        if self.capacity_samples & (self.capacity_samples - 1):
            raise ValueError("capacity_samples must be a power of two")
        if self.bit_depth != 16:
            raise ValueError("only int16 payload supported")
        if not 0 <= self.low_watermark < self.high_watermark <= 1:
            raise ValueError("need 0 <= low_watermark < high_watermark <= 1")


class ZeroCopyRingBuffer:
    __slots__ = ("config", "_mask", "_total_size", "_mmap", "_lock",
                 "_head", "_tail", "_closed")

    HEADER_SIZE: int = _HEADER_SIZE

    def __init__(self, config: RingBufferConfig) -> None:
        self.config = config
        self._mask = config.capacity_samples - 1
        self._total_size = _HEADER_SIZE + config.capacity_samples * _BYTES_PER_SAMPLE
        self._mmap = mmap.mmap(-1, self._total_size)
        self._lock = threading.RLock()
        self._head = 0
        self._tail = 0
        self._closed = False
        self._write_header()

    def __enter__(self) -> "ZeroCopyRingBuffer":
        return self

    def __exit__(self, *exc) -> None:
        self.dispose()

    def _check_open(self) -> None:
        if self._closed:
            raise ValueError("ring buffer is disposed")

    def _write_header(self) -> None:
        self._mmap.seek(0)
        self._mmap.write(struct.pack(_HEADER_FMT, self._head % _U32,
                                     self._tail % _U32, 0, 0))

    def _read_header(self) -> Tuple[int, int]:
        """Raw u32 header values (layout check / JS parity)."""
        self._mmap.seek(0)
        head, tail, _, _ = struct.unpack(_HEADER_FMT, self._mmap.read(_HEADER_SIZE))
        return head, tail

    def _used(self) -> int:
        return self._head - self._tail

    def _watermark(self, used: int) -> WatermarkState:
        frac = used / self.config.capacity_samples
        if frac >= self.config.high_watermark:
            return WatermarkState.HIGH
        if frac <= self.config.low_watermark:
            return WatermarkState.LOW
        return WatermarkState.NORMAL

    def _payload_offset(self, index: int) -> int:
        return _HEADER_SIZE + index * _BYTES_PER_SAMPLE

    def _write_slice(self, start: int, data: np.ndarray) -> None:
        cap = self.config.capacity_samples
        first = min(len(data), cap - start)
        self._mmap.seek(self._payload_offset(start))
        self._mmap.write(data[:first].tobytes())
        if first < len(data):
            self._mmap.seek(_HEADER_SIZE)
            self._mmap.write(data[first:].tobytes())

    def _read_slice_copy(self, start: int, length: int) -> np.ndarray:
        cap = self.config.capacity_samples
        first = min(length, cap - start)
        head = np.frombuffer(self._mmap, dtype=np.int16, count=first,
                             offset=self._payload_offset(start)).copy()
        if first == length:
            return head
        tail = np.frombuffer(self._mmap, dtype=np.int16, count=length - first,
                             offset=_HEADER_SIZE).copy()
        return np.concatenate([head, tail])

    _read_slice_view = _read_slice_copy  # old name; it always copied

    def write(self, samples: np.ndarray) -> Tuple[int, WatermarkState]:
        """Overwrite-oldest on overflow. Returns (written, watermark)."""
        samples = np.asarray(samples)
        if samples.dtype != np.int16:
            samples = samples.astype(np.int16)
        samples = samples.reshape(-1)
        cap = self.config.capacity_samples
        if samples.size > cap:
            samples = samples[-cap:]
        n = int(samples.size)
        with self._lock:
            self._check_open()
            if n == 0:
                return 0, self._watermark(self._used())
            drop = max(0, n - (cap - self._used()))
            self._write_slice(self._head & self._mask, samples)
            self._head += n
            self._tail += drop
            self._write_header()
            return n, self._watermark(self._used())

    write_view = write

    def read(self, max_samples: int) -> Optional[np.ndarray]:
        with self._lock:
            self._check_open()
            take = min(self._used(), max_samples)
            if take <= 0:
                return None
            out = self._read_slice_copy(self._tail & self._mask, take)
            self._tail += take
            self._write_header()
            return out

    def read_view(self, max_samples: int) -> Optional[np.ndarray]:
        """Aliasing view if contiguous, copy if wrapping. Consume
        before next write; do not hold across dispose()."""
        with self._lock:
            self._check_open()
            take = min(self._used(), max_samples)
            if take <= 0:
                return None
            start = self._tail & self._mask
            if take <= self.config.capacity_samples - start:
                view = np.frombuffer(self._mmap, dtype=np.int16, count=take,
                                     offset=self._payload_offset(start))
            else:
                view = self._read_slice_copy(start, take)
            self._tail += take
            self._write_header()
            return view

    def peek(self, max_samples: int) -> Optional[np.ndarray]:
        with self._lock:
            self._check_open()
            take = min(self._used(), max_samples)
            if take <= 0:
                return None
            return self._read_slice_copy(self._tail & self._mask, take)

    def available(self) -> int:
        with self._lock:
            return self._used()

    def level(self) -> float:
        return self.available() / self.config.capacity_samples

    def watermark(self) -> WatermarkState:
        return self._watermark(self.available())

    def reset(self) -> None:
        with self._lock:
            self._check_open()
            self._head = self._tail = 0
            self._write_header()

    def dispose(self) -> None:
        with self._lock:
            if not self._closed:
                self._closed = True
                self._mmap.close()

    def integrity_check(self) -> Tuple[bool, str]:
        with self._lock:
            if self._closed:
                return False, "disposed"
            if self._head < self._tail:
                return False, f"head({self._head}) < tail({self._tail})"
            if self._used() > self.config.capacity_samples:
                return False, f"used({self._used()}) > capacity"
            raw_head, raw_tail = self._read_header()
            if (raw_head, raw_tail) != (self._head % _U32, self._tail % _U32):
                return False, "header mirror mismatch"
            return True, "ok"

    def selftest(self) -> Dict[str, Any]:
        """Non-destructive: exercises wrap + overflow on a temp buffer."""
        try:
            with ZeroCopyRingBuffer(RingBufferConfig(128)) as tmp:
                data = np.arange(100, dtype=np.int16)
                tmp.write(data)
                if not np.array_equal(tmp.read(100), data):
                    return {"ok": False, "reason": "roundtrip mismatch"}
                tmp.write(np.arange(100, 220, dtype=np.int16))  # wraps
                got = tmp.read(128)
                if got is None or got[-1] != 219 or len(got) != 120:
                    return {"ok": False, "reason": "wrap mismatch"}
                ok, msg = tmp.integrity_check()
                if not ok:
                    return {"ok": False, "reason": msg}
            return {"ok": True, "samples": 220}
        except Exception as e:
            return {"ok": False, "reason": str(e)}

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            used = self._used()
            return {"capacity": self.config.capacity_samples,
                    "head": self._head, "tail": self._tail,
                    "available": used,
                    "level": used / self.config.capacity_samples,
                    "watermark": self._watermark(used).value,
                    "total_bytes": self._total_size}
