"""Drive logger: records every OBD request and answer to a CSV, for analysis
and for replaying the drive later without the car.

Usage (from the Pi/ folder):
    python -m tools.obd_logger COM5            # Windows, ELM327 paired over Bluetooth
    python -m tools.obd_logger /dev/rfcomm0    # Raspberry Pi
    python -m tools.obd_logger COM5 --with-speed   # also poll 010D, to re-test the ECU speed signal

While it runs, type a note and press Enter (e.g. "50" when the speedometer
shows a steady 50 km/h) to add a marker row. Ctrl+C stops and prints a summary.
"""

from __future__ import annotations

import argparse
import csv
import queue
import sys
import threading
import time
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

from backend.controllers.obd_poller import DEFAULT_SCHEDULE, WITH_SPEED_SCHEDULE, Sample
from backend.controllers.obd_session import ObdSession, SessionEvent
from backend.hardware_drivers.elm327 import Elm327

LOG_DIR = Path(__file__).resolve().parent.parent / "logs"
COLUMNS = ("time", "kind", "pid", "status", "value", "unit", "elapsed_s", "raw")
STATUS_EVERY_S = 2.0


class DriveLog:
    """One CSV row per request ("sample"), adapter event ("event") or typed note ("note")."""

    def __init__(self, path: Path):
        self._file = open(path, "w", newline="", encoding="utf-8")
        self._writer = csv.writer(self._file)
        self._writer.writerow(COLUMNS)

    def sample(self, s: Sample) -> None:
        self._row(s.timestamp, "sample", s.pid.name, s.status, s.value, s.pid.unit, s.elapsed_s, s.raw)

    def event(self, e: SessionEvent) -> None:
        self._row(e.timestamp, "event", "", e.name, None, "", e.elapsed_s, e.detail)

    def note(self, timestamp: float, text: str) -> None:
        self._row(timestamp, "note", "", "", None, "", None, text)

    def close(self) -> None:
        self._file.close()

    def _row(self, timestamp, kind, pid, status, value, unit, elapsed_s, raw) -> None:
        self._writer.writerow((
            datetime.fromtimestamp(timestamp).isoformat(timespec="milliseconds"),
            kind, pid, status,
            "" if value is None else value,
            unit,
            "" if elapsed_s is None else f"{elapsed_s:.3f}",
            raw.encode("unicode_escape").decode("ascii"),  # "\r" stays visible as \\r
        ))
        self._file.flush()  # Ctrl+C, a crash or a flat battery keep everything written so far


class Stats:
    """Counts for the live status line and the final summary."""

    def __init__(self):
        self.started = False
        self._start = self._window_start = time.monotonic()
        self._window_count = 0
        self.by_status: Counter[str] = Counter()
        self.by_event: Counter[str] = Counter()
        self.latencies: defaultdict[str, list[float]] = defaultdict(list)
        self.last_value: dict[str, str] = {}

    def add_event(self, e: SessionEvent) -> None:
        self.by_event[e.name] += 1
        if e.name == "session_open" and not self.started:
            # Clock starts after the first bus init so its seconds don't lower the rate.
            self.started = True
            self._start = self._window_start = time.monotonic()

    def add(self, s: Sample) -> None:
        self._window_count += 1
        self.by_status[s.status] += 1
        self.latencies[s.pid.name].append(s.elapsed_s)
        self.last_value[s.pid.name] = f"{s.value:g} {s.pid.unit}" if s.value is not None else s.status

    def status_line(self) -> str:
        now = time.monotonic()
        rate = self._window_count / (now - self._window_start)
        self._window_start, self._window_count = now, 0
        values = " | ".join(f"{name} {value}" for name, value in self.last_value.items())
        return f"{values} | {rate:.1f} req/s | {_format_counter(self.by_status)}"

    def summary(self) -> str:
        duration = time.monotonic() - self._start
        total = sum(self.by_status.values())
        lines = [f"Duration {duration:.0f} s, {total} requests ({total / duration:.1f} req/s)",
                 f"Status: {_format_counter(self.by_status)}",
                 f"Events: {_format_counter(self.by_event)}"]
        for name, values in self.latencies.items():
            lines.append(f"{name}: {len(values)} requests ({len(values) / duration:.1f}/s), "
                         f"latency mean {sum(values) / len(values):.3f} s, max {max(values):.3f} s")
        return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Record OBD polling to a CSV.")
    parser.add_argument("device", help="serial device of the ELM327, e.g. COM5 or /dev/rfcomm0")
    parser.add_argument("--out", type=Path, help="CSV path (default: Pi/logs/drive_<date>.csv)")
    parser.add_argument("--with-speed", action="store_true",
                        help="also poll 010D (returns a fixed value on this car, ADR-021)")
    args = parser.parse_args(argv)

    LOG_DIR.mkdir(exist_ok=True)
    path = args.out or LOG_DIR / f"drive_{datetime.now():%Y%m%d_%H%M%S}.csv"
    log, stats = DriveLog(path), Stats()
    notes: queue.Queue[tuple[float, str]] = queue.Queue()
    threading.Thread(target=_read_notes, args=(notes,), daemon=True).start()
    print(f"Logging to {path}\nType a note + Enter to mark the log, Ctrl+C to stop.")

    schedule = WITH_SPEED_SCHEDULE if args.with_speed else DEFAULT_SCHEDULE
    session = ObdSession(lambda: Elm327.open(args.device), schedule)
    next_status = time.monotonic() + STATUS_EVERY_S
    try:
        for item in session.run():
            if isinstance(item, SessionEvent):
                log.event(item)
                stats.add_event(item)
                print(f"[{item.name}] {item.detail.strip()}" if item.name != "session_open" else "[session_open]")
            else:
                log.sample(item)
                stats.add(item)
            while not notes.empty():
                typed_at, text = notes.get()
                log.note(typed_at, text)
                print(f"note saved: {text}")
            if stats.started and time.monotonic() >= next_status:
                print(stats.status_line())
                next_status = time.monotonic() + STATUS_EVERY_S
    except KeyboardInterrupt:
        pass
    finally:
        log.close()
        if stats.started:
            print(stats.summary())
    return 0


def _read_notes(notes: queue.Queue) -> None:
    # Runs in a daemon thread because input() blocks; the polling loop never waits for it.
    # The time is taken here: the loop may only drain the queue seconds later (a bus
    # init with the ignition off can block it for up to 10 s).
    for line in sys.stdin:
        if line.strip():
            notes.put((time.time(), line.strip()))


def _format_counter(counter: Counter) -> str:
    return ", ".join(f"{key} {count}" for key, count in sorted(counter.items()))


if __name__ == "__main__":
    sys.exit(main())
