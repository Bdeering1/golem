import ctypes
import os
import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, NamedTuple

from golem import ledger

if TYPE_CHECKING:
    from pathlib import Path

LIBSYSTEM_PATH = "/usr/lib/libSystem.B.dylib"
HOST_CPU_LOAD_INFO = 3
CPU_STATE_COUNT = 4
CPU_STATE_IDLE = 2
TICK_MODULUS = 2**32
WINDOW_SECONDS = 30
MAX_RESULT_AGE = timedelta(seconds=90)


class TickReading(NamedTuple):
    read_at: float
    ticks: tuple[int, ...]


def idle_cpus_path() -> Path:
    return ledger.state_directory() / "measurements" / "idle_cpus.json"


def save_idle_cpu_count(idle_cpu_count: float, measured_at: datetime) -> None:
    path = idle_cpus_path()
    path.parent.mkdir(exist_ok=True)
    ledger.save_json(path, {"idle_cpus": idle_cpu_count, "measured_at": measured_at.isoformat()})


def read_cpu_ticks() -> TickReading | None:
    libsystem = ctypes.CDLL(LIBSYSTEM_PATH)
    libsystem.mach_host_self.restype = ctypes.c_uint
    host = ctypes.c_uint()
    host.value = libsystem.mach_host_self()
    ticks = (ctypes.c_uint * CPU_STATE_COUNT)()
    tick_count = ctypes.c_uint(CPU_STATE_COUNT)
    result = ctypes.c_int()
    result.value = libsystem.host_statistics(
        host, HOST_CPU_LOAD_INFO, ticks, ctypes.byref(tick_count)
    )
    libsystem.mach_port_deallocate(ctypes.c_uint.in_dll(libsystem, "mach_task_self_"), host)
    if result.value != 0:
        return None
    return TickReading(time.monotonic(), tuple(ticks))


def idle_cpu_count(start: TickReading, end: TickReading, logical_cpu_count: int) -> float:
    deltas = [
        (end_ticks - start_ticks) % TICK_MODULUS
        for start_ticks, end_ticks in zip(start.ticks, end.ticks, strict=True)
    ]
    return deltas[CPU_STATE_IDLE] / sum(deltas) * logical_cpu_count


def measure_idle_cpus(window_start: TickReading | None) -> TickReading | None:
    reading = read_cpu_ticks()
    if reading is None or window_start is None:
        return reading
    if reading.read_at - window_start.read_at < WINDOW_SECONDS:
        return window_start
    logical_cpu_count = os.cpu_count()
    if logical_cpu_count is not None:
        save_idle_cpu_count(
            idle_cpu_count(window_start, reading, logical_cpu_count), datetime.now(UTC)
        )
    return reading


def recent_idle_cpu_count(now: datetime) -> float | None:
    try:
        result = ledger.json_object(ledger.parse_json(idle_cpus_path().read_text(encoding="utf-8")))
    except FileNotFoundError, ValueError:
        return None
    if result is None:
        return None
    saved_count = result.get("idle_cpus")
    measured_at = result.get("measured_at")
    if not isinstance(saved_count, int | float) or not isinstance(measured_at, str):
        return None
    try:
        is_stale = now - datetime.fromisoformat(measured_at) > MAX_RESULT_AGE
    except ValueError:
        return None
    return None if is_stale else saved_count
