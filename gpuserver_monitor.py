#!/usr/bin/env python3
from __future__ import annotations

import argparse
import csv
import json
import logging
import math
import os
import re
import signal
import socket
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import parse_qs, urlparse

try:
    import pynvml
except ImportError:  # pragma: no cover - exercised only on an incomplete deployment
    pynvml = None


LOG = logging.getLogger("gpuserver-monitor")

CSV_FIELDS = [
    "ts",
    "boot_id",
    "uptime_s",
    "load1",
    "load5",
    "load15",
    "cpu_busy_pct",
    "procs_running",
    "procs_blocked",
    "mem_total_kb",
    "mem_available_kb",
    "swap_total_kb",
    "swap_free_kb",
    "psi_cpu_some10",
    "psi_mem_some10",
    "psi_io_some10",
    "root_used_pct",
    "root_free_bytes",
    "disk_read_bps",
    "disk_write_bps",
    "io_inflight",
    "net_carrier",
    "net_operstate",
    "net_speed_mbps",
    "net_duplex",
    "net_rx_bps",
    "net_tx_bps",
    "net_rx_errors",
    "net_rx_dropped",
    "net_tx_errors",
    "net_tx_dropped",
    "net_carrier_changes",
    "gpu_temp_c",
    "gpu_mem_temp_c",
    "gpu_power_w",
    "gpu_power_limit_w",
    "gpu_util_pct",
    "gpu_mem_util_pct",
    "gpu_mem_used_mib",
    "gpu_mem_total_mib",
    "gpu_pstate",
    "gpu_sm_clock_mhz",
    "gpu_mem_clock_mhz",
    "gpu_throttle_reason",
    "gpu_pcie_gen",
    "gpu_pcie_width",
    "gpu_pcie_replay",
    "gpu_ecc_corrected",
    "gpu_ecc_uncorrected",
]

NUMERIC_FIELDS = {
    name
    for name in CSV_FIELDS
    if name
    not in {
        "ts",
        "boot_id",
        "net_operstate",
        "net_duplex",
        "gpu_pstate",
        "gpu_throttle_reason",
    }
}

AVERAGE_FIELDS = {
    "load1",
    "load5",
    "load15",
    "cpu_busy_pct",
    "procs_running",
    "procs_blocked",
    "mem_available_kb",
    "swap_free_kb",
    "psi_cpu_some10",
    "psi_mem_some10",
    "psi_io_some10",
    "disk_read_bps",
    "disk_write_bps",
    "net_rx_bps",
    "net_tx_bps",
    "gpu_power_w",
    "gpu_util_pct",
    "gpu_mem_util_pct",
    "gpu_mem_used_mib",
    "gpu_sm_clock_mhz",
    "gpu_mem_clock_mhz",
}

MAX_FIELDS = {"gpu_temp_c", "gpu_mem_temp_c", "root_used_pct"}

HISTORY_FIELDS = [
    "ts",
    "uptime_s",
    "load1",
    "cpu_busy_pct",
    "mem_total_kb",
    "mem_available_kb",
    "psi_io_some10",
    "root_used_pct",
    "disk_read_bps",
    "disk_write_bps",
    "net_rx_bps",
    "net_tx_bps",
    "net_rx_errors",
    "net_rx_dropped",
    "net_carrier",
    "gpu_temp_c",
    "gpu_mem_temp_c",
    "gpu_power_w",
    "gpu_util_pct",
    "gpu_mem_used_mib",
    "gpu_sm_clock_mhz",
]

ERROR_KEYS = (
    "xid",
    "pcie_aer",
    "mce_edac",
    "oom_kill",
    "soft_lockup",
    "hung_task",
    "nic_timeout",
    "gpu_ecc",
)

ERROR_PATTERNS = {
    "xid": re.compile(r"\bNVRM:.*\bXid\b|\bXid \(PCI", re.IGNORECASE),
    "pcie_aer": re.compile(r"PCIe Bus Error|\bAER:|aer_status", re.IGNORECASE),
    # Do not count normal boot-time capability messages such as
    # "EDAC MC: Ver: 3.0.0" or "MCE: In-kernel MCE decoding enabled".
    "mce_edac": re.compile(
        r"Machine check events logged|"
        r"\bmce:.*(?:Hardware Error|Machine Check|uncorrected|corrected error)|"
        r"\bEDAC\b.*(?:\bCE\b|\bUE\b|error|failure)",
        re.IGNORECASE,
    ),
    "oom_kill": re.compile(r"Out of memory:|Killed process \d+", re.IGNORECASE),
    "soft_lockup": re.compile(r"soft lockup", re.IGNORECASE),
    "hung_task": re.compile(r"blocked for more than|hung task", re.IGNORECASE),
    "nic_timeout": re.compile(r"NETDEV WATCHDOG|transmit queue.*timed out|adapter reset|NIC.*timeout", re.IGNORECASE),
}


def finite(value: Any) -> float | int | None:
    if value is None or value == "" or value == "NA" or value == "N/A":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    if number.is_integer():
        return int(number)
    return round(number, 4)


def parse_timestamp(value: Any) -> float | None:
    if value is None:
        return None
    number = finite(value)
    if number is not None and float(number) > 1_000_000_000:
        return float(number)
    text = str(value).strip()
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def clean_sample(row: dict[str, Any]) -> dict[str, Any]:
    sample: dict[str, Any] = {}
    timestamp = parse_timestamp(row.get("ts"))
    if timestamp is None:
        return sample
    sample["ts"] = timestamp
    for field in CSV_FIELDS:
        if field == "ts" or field not in row:
            continue
        if field in NUMERIC_FIELDS:
            sample[field] = finite(row[field])
        else:
            sample[field] = row[field]
    return sample


class Bucket:
    def __init__(self, seconds: int):
        self.seconds = seconds
        self.bucket_id: int | None = None
        self.last: dict[str, Any] = {}
        self.sums: dict[str, float] = {}
        self.counts: dict[str, int] = {}
        self.maxima: dict[str, float] = {}

    def reset(self, bucket_id: int, sample: dict[str, Any]) -> None:
        self.bucket_id = bucket_id
        self.last = dict(sample)
        self.sums = {}
        self.counts = {}
        self.maxima = {}
        self.add_values(sample)

    def add_values(self, sample: dict[str, Any]) -> None:
        self.last.update(sample)
        for field in AVERAGE_FIELDS:
            value = finite(sample.get(field))
            if value is not None:
                self.sums[field] = self.sums.get(field, 0.0) + float(value)
                self.counts[field] = self.counts.get(field, 0) + 1
        for field in MAX_FIELDS:
            value = finite(sample.get(field))
            if value is not None:
                self.maxima[field] = max(self.maxima.get(field, float("-inf")), float(value))

    def result(self) -> dict[str, Any] | None:
        if self.bucket_id is None:
            return None
        result = dict(self.last)
        result["ts"] = (self.bucket_id + 1) * self.seconds
        for field, total in self.sums.items():
            result[field] = round(total / self.counts[field], 3)
        for field, value in self.maxima.items():
            result[field] = round(value, 3)
        return result

    def ingest(self, sample: dict[str, Any]) -> dict[str, Any] | None:
        timestamp = float(sample["ts"])
        bucket_id = int(timestamp // self.seconds)
        if self.bucket_id is None:
            self.reset(bucket_id, sample)
            return None
        if bucket_id == self.bucket_id:
            self.add_values(sample)
            return None
        finished = self.result()
        self.reset(bucket_id, sample)
        return finished


class MetricStore:
    RANGE_SECONDS = {"15m": 15 * 60, "1h": 3600, "6h": 6 * 3600, "24h": 24 * 3600}

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.latest: dict[str, Any] = {}
        self.raw = deque(maxlen=920)
        self.series = {
            5: deque(maxlen=760),
            30: deque(maxlen=760),
            60: deque(maxlen=1500),
        }
        self.buckets = {seconds: Bucket(seconds) for seconds in self.series}

    def ingest(self, sample: dict[str, Any]) -> None:
        if not sample or "ts" not in sample:
            return
        with self.lock:
            self.latest = dict(sample)
            self.raw.append(dict(sample))
            for seconds, bucket in self.buckets.items():
                finished = bucket.ingest(sample)
                if finished:
                    self.series[seconds].append(finished)

    def history(self, range_name: str) -> list[dict[str, Any]]:
        range_name = range_name if range_name in self.RANGE_SECONDS else "6h"
        seconds = {"15m": 1, "1h": 5, "6h": 30, "24h": 60}[range_name]
        cutoff = time.time() - self.RANGE_SECONDS[range_name]
        with self.lock:
            if seconds == 1:
                values = list(self.raw)
            else:
                values = list(self.series[seconds])
                current = self.buckets[seconds].result()
                if current:
                    values.append(current)
            return [
                {key: item.get(key) for key in HISTORY_FIELDS if key in item}
                for item in values
                if float(item.get("ts", 0)) >= cutoff
            ]

    def latest_copy(self) -> dict[str, Any]:
        with self.lock:
            return dict(self.latest)

    def load_csv(self, files: Iterable[Path], cutoff: float) -> int:
        loaded = 0
        for path in sorted(files):
            try:
                with path.open("r", encoding="utf-8", newline="") as handle:
                    for row in csv.DictReader(handle):
                        sample = clean_sample(row)
                        if sample and float(sample["ts"]) >= cutoff:
                            self.ingest(sample)
                            loaded += 1
            except (OSError, csv.Error) as exc:
                LOG.warning("cannot load history %s: %s", path, exc)
        return loaded


@dataclass(frozen=True)
class Config:
    log_dir: Path
    static_dir: Path
    iface: str
    block_device: str
    listen: str
    port: int
    sample_interval: float
    slow_interval: float
    sync_interval: float
    gpu_index: int


def read_text(path: str | Path, default: str = "") -> str:
    try:
        return Path(path).read_text(encoding="utf-8").strip()
    except OSError:
        return default


def read_int(path: str | Path, default: int = -1) -> int:
    value = finite(read_text(path))
    return int(value) if value is not None else default


def parse_key_values(path: str | Path) -> dict[str, int]:
    result: dict[str, int] = {}
    try:
        for line in Path(path).read_text(encoding="utf-8").splitlines():
            if ":" not in line:
                continue
            key, value = line.split(":", 1)
            number = finite(value.strip().split()[0])
            if number is not None:
                result[key] = int(number)
    except OSError:
        pass
    return result


class NVMLReader:
    def __init__(self, index: int):
        self.index = index
        self.handle = None
        self.name = "Unavailable"
        self.driver_version = "unknown"
        self.error = ""
        if pynvml is None:
            self.error = "nvidia-ml-py is not installed"
            return
        try:
            pynvml.nvmlInit()
            self.handle = pynvml.nvmlDeviceGetHandleByIndex(index)
            self.name = self._decode(pynvml.nvmlDeviceGetName(self.handle))
            self.driver_version = self._decode(pynvml.nvmlSystemGetDriverVersion())
        except Exception as exc:  # NVML raises its own exception hierarchy
            self.error = str(exc)
            LOG.error("NVML initialization failed: %s", exc)

    @staticmethod
    def _decode(value: Any) -> str:
        return value.decode("utf-8", "replace") if isinstance(value, bytes) else str(value)

    def _call(self, name: str, *args: Any, scale: float = 1.0) -> Any:
        if self.handle is None or pynvml is None:
            return None
        try:
            value = getattr(pynvml, name)(self.handle, *args)
            if isinstance(value, (int, float)):
                return round(float(value) / scale, 3)
            return value
        except Exception:
            return None

    def _temperature(self, constant_name: str) -> Any:
        if pynvml is None:
            return None
        sensor = getattr(pynvml, constant_name, None)
        if sensor is None:
            return None
        return self._call("nvmlDeviceGetTemperature", sensor)

    def _field_value(self, field_name: str) -> Any:
        if self.handle is None or pynvml is None:
            return None
        field_id = getattr(pynvml, field_name, None)
        if field_id is None:
            return None
        try:
            result = pynvml.nvmlDeviceGetFieldValues(self.handle, [field_id])[0]
            if int(result.nvmlReturn) != int(getattr(pynvml, "NVML_SUCCESS", 0)):
                return None
            value_type = int(result.valueType)
            union_field = {
                int(getattr(pynvml, "NVML_VALUE_TYPE_DOUBLE", 0)): "dVal",
                int(getattr(pynvml, "NVML_VALUE_TYPE_UNSIGNED_INT", 1)): "uiVal",
                int(getattr(pynvml, "NVML_VALUE_TYPE_UNSIGNED_LONG", 2)): "ulVal",
                int(getattr(pynvml, "NVML_VALUE_TYPE_UNSIGNED_LONG_LONG", 3)): "ullVal",
                int(getattr(pynvml, "NVML_VALUE_TYPE_SIGNED_LONG_LONG", 4)): "sllVal",
                int(getattr(pynvml, "NVML_VALUE_TYPE_SIGNED_INT", 5)): "iVal",
                int(getattr(pynvml, "NVML_VALUE_TYPE_UNSIGNED_SHORT", 6)): "usVal",
            }.get(value_type)
            if union_field and hasattr(result.value, union_field):
                return finite(getattr(result.value, union_field))
        except Exception:
            return None
        return None

    def _throttle_reasons(self) -> str:
        value = self._call("nvmlDeviceGetCurrentClocksThrottleReasons")
        if value is None or pynvml is None:
            return "unknown"
        mask = int(value)
        if mask == 0:
            return "Not Active"
        definitions = [
            ("GPU Idle", "GPU_IDLE"),
            ("Applications Clocks", "APPLICATIONS_CLOCKS_SETTING"),
            ("SW Power Cap", "SW_POWER_CAP"),
            ("SW Thermal", "SW_THERMAL_SLOWDOWN"),
            ("HW Thermal", "HW_THERMAL_SLOWDOWN"),
            ("HW Slowdown", "HW_SLOWDOWN"),
            ("HW Power Brake", "HW_POWER_BRAKE_SLOWDOWN"),
            ("Sync Boost", "SYNC_BOOST"),
            ("Display Clock", "DISPLAY_CLOCK_SETTING"),
        ]
        active: list[str] = []
        for label, suffix in definitions:
            bit = getattr(pynvml, f"NVML_CLOCKS_THROTTLE_REASON_{suffix}", None)
            if bit is None:
                bit = getattr(pynvml, f"NVML_CLOCK_THROTTLE_REASON_{suffix}", None)
            if bit is not None and mask & int(bit):
                active.append(label)
        return ", ".join(active) if active else f"0x{mask:x}"

    def sample(self) -> dict[str, Any]:
        if self.handle is None or pynvml is None:
            return {
                "gpu_name": self.name,
                "gpu_driver_version": self.driver_version,
                "gpu_error": self.error or "NVML unavailable",
            }
        util = self._call("nvmlDeviceGetUtilizationRates")
        memory = self._call("nvmlDeviceGetMemoryInfo")
        pstate = self._call("nvmlDeviceGetPerformanceState")
        memory_temperature = self._temperature("NVML_TEMPERATURE_MEMORY")
        if memory_temperature is None:
            memory_temperature = self._field_value("NVML_FI_DEV_MEMORY_TEMP")
        values: dict[str, Any] = {
            "gpu_name": self.name,
            "gpu_driver_version": self.driver_version,
            "gpu_temp_c": self._temperature("NVML_TEMPERATURE_GPU"),
            "gpu_mem_temp_c": memory_temperature,
            "gpu_power_w": self._call("nvmlDeviceGetPowerUsage", scale=1000.0),
            "gpu_power_limit_w": self._call("nvmlDeviceGetPowerManagementLimit", scale=1000.0),
            "gpu_pstate": f"P{int(pstate)}" if pstate is not None else None,
            "gpu_sm_clock_mhz": self._call("nvmlDeviceGetClockInfo", getattr(pynvml, "NVML_CLOCK_SM", 1)),
            "gpu_mem_clock_mhz": self._call("nvmlDeviceGetClockInfo", getattr(pynvml, "NVML_CLOCK_MEM", 2)),
            "gpu_throttle_reason": self._throttle_reasons(),
            "gpu_pcie_gen": self._call("nvmlDeviceGetCurrPcieLinkGeneration"),
            "gpu_pcie_width": self._call("nvmlDeviceGetCurrPcieLinkWidth"),
            "gpu_pcie_replay": self._call("nvmlDeviceGetPcieReplayCounter"),
        }
        if util is not None:
            values["gpu_util_pct"] = finite(getattr(util, "gpu", None))
            values["gpu_mem_util_pct"] = finite(getattr(util, "memory", None))
        if memory is not None:
            values["gpu_mem_used_mib"] = round(float(memory.used) / 1024 / 1024, 1)
            values["gpu_mem_total_mib"] = round(float(memory.total) / 1024 / 1024, 1)
        corrected = self._call(
            "nvmlDeviceGetTotalEccErrors",
            getattr(pynvml, "NVML_MEMORY_ERROR_TYPE_CORRECTED", 0),
            getattr(pynvml, "NVML_VOLATILE_ECC", 0),
        )
        uncorrected = self._call(
            "nvmlDeviceGetTotalEccErrors",
            getattr(pynvml, "NVML_MEMORY_ERROR_TYPE_UNCORRECTED", 1),
            getattr(pynvml, "NVML_VOLATILE_ECC", 0),
        )
        values["gpu_ecc_corrected"] = corrected
        values["gpu_ecc_uncorrected"] = uncorrected
        return values

    def processes(self) -> list[dict[str, Any]]:
        if self.handle is None or pynvml is None:
            return []
        process_list = None
        for function_name in (
            "nvmlDeviceGetComputeRunningProcesses_v3",
            "nvmlDeviceGetComputeRunningProcesses_v2",
            "nvmlDeviceGetComputeRunningProcesses",
        ):
            function = getattr(pynvml, function_name, None)
            if function is None:
                continue
            try:
                process_list = function(self.handle)
                break
            except Exception:
                continue
        if process_list is None:
            return []
        result = []
        for process in process_list:
            used = getattr(process, "usedGpuMemory", None)
            if used is not None and used > 0:
                used = round(float(used) / 1024 / 1024, 1)
            else:
                used = None
            result.append({"pid": int(process.pid), "gpu_memory_mib": used})
        return result

    def shutdown(self) -> None:
        if self.handle is not None and pynvml is not None:
            try:
                pynvml.nvmlShutdown()
            except Exception:
                pass


class Collector:
    def __init__(self, config: Config, store: MetricStore):
        self.config = config
        self.store = store
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None
        self.kernel_thread: threading.Thread | None = None
        self.kernel_process: subprocess.Popen[str] | None = None
        self.lock = threading.RLock()
        self.nvml = NVMLReader(config.gpu_index)
        self.errors = {key: 0 for key in ERROR_KEYS}
        self.process_rows: list[dict[str, Any]] = []
        self.process_ticks: dict[int, tuple[int, float]] = {}
        self.sample_count = 0
        self.started_at = time.time()
        self.last_sample_at = 0.0
        self.last_sync = 0.0
        self.last_slow_sample = 0.0
        self.previous_cpu: tuple[int, int] | None = None
        self.previous_disk: tuple[int, int, float] | None = None
        self.previous_net: tuple[int, int, float] | None = None
        self.boot_id = read_text("/proc/sys/kernel/random/boot_id", "unknown")
        self.hostname = socket.gethostname()
        self.net_slow: dict[str, Any] = {}
        self.metrics_handle: Any = None
        self.metrics_writer: csv.DictWriter | None = None
        self.metrics_date = ""
        self.kernel_handle: Any = None
        self.events_handle: Any = None

    def start(self) -> None:
        self.config.log_dir.mkdir(parents=True, exist_ok=True)
        self.kernel_handle = (self.config.log_dir / "kernel-events.log").open("a", encoding="utf-8", buffering=1)
        self.events_handle = (self.config.log_dir / "events.log").open("a", encoding="utf-8", buffering=1)
        self._load_boot_kernel_errors()
        self.kernel_thread = threading.Thread(target=self._kernel_loop, name="kernel-events", daemon=True)
        self.kernel_thread.start()
        self.thread = threading.Thread(target=self._sample_loop, name="metric-collector", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        if self.kernel_process is not None:
            self.kernel_process.terminate()
        if self.thread is not None:
            self.thread.join(timeout=10)
        if self.kernel_thread is not None:
            self.kernel_thread.join(timeout=5)
        self._sync(force=True)
        for handle in (self.metrics_handle, self.kernel_handle, self.events_handle):
            if handle is not None:
                try:
                    handle.close()
                except OSError:
                    pass
        self.nvml.shutdown()

    def _event(self, event_type: str, details: dict[str, Any]) -> None:
        if self.events_handle is None:
            return
        record = {"ts": datetime.now(timezone.utc).isoformat(), "type": event_type, **details}
        self.events_handle.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")

    def _classify_kernel_line(self, line: str) -> None:
        matched = False
        with self.lock:
            for key, pattern in ERROR_PATTERNS.items():
                if pattern.search(line):
                    self.errors[key] += 1
                    matched = True
            if re.search(r"ECC.*(uncorrect|error)", line, re.IGNORECASE):
                self.errors["gpu_ecc"] += 1
                matched = True
        if matched:
            self._event("KERNEL_ERROR", {"line": line[-1000:]})

    def _load_boot_kernel_errors(self) -> None:
        try:
            result = subprocess.run(
                ["journalctl", "-k", "-b", "-o", "short-iso", "--no-pager"],
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            for line in result.stdout.splitlines():
                self._classify_kernel_line(line)
        except (OSError, subprocess.SubprocessError) as exc:
            LOG.warning("cannot read boot kernel journal: %s", exc)

    def _kernel_loop(self) -> None:
        command = ["journalctl", "-k", "-f", "-o", "short-iso", "--no-pager", "--since", "now"]
        try:
            self.kernel_process = subprocess.Popen(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
            assert self.kernel_process.stdout is not None
            for line in self.kernel_process.stdout:
                if self.stop_event.is_set():
                    break
                if self.kernel_handle is not None:
                    self.kernel_handle.write(line)
                self._classify_kernel_line(line.strip())
        except OSError as exc:
            LOG.error("kernel journal follower failed: %s", exc)

    def _open_metrics(self, now: datetime) -> None:
        wanted_date = now.strftime("%Y%m%d")
        if self.metrics_handle is not None and self.metrics_date == wanted_date:
            return
        if self.metrics_handle is not None:
            self._sync(force=True)
            self.metrics_handle.close()
        path = self.config.log_dir / f"metrics-v2-{wanted_date}.csv"
        new_file = not path.exists() or path.stat().st_size == 0
        self.metrics_handle = path.open("a", encoding="utf-8", newline="", buffering=1)
        self.metrics_writer = csv.DictWriter(self.metrics_handle, fieldnames=CSV_FIELDS, extrasaction="ignore")
        if new_file:
            self.metrics_writer.writeheader()
        self.metrics_date = wanted_date

    def _sync(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self.last_sync < self.config.sync_interval:
            return
        for handle in (self.metrics_handle, self.kernel_handle, self.events_handle):
            if handle is None:
                continue
            try:
                handle.flush()
                os.fdatasync(handle.fileno())
            except OSError:
                pass
        self.last_sync = now

    def _cpu_metrics(self) -> dict[str, Any]:
        lines = Path("/proc/stat").read_text(encoding="utf-8").splitlines()
        cpu_parts = [int(value) for value in lines[0].split()[1:]]
        total = sum(cpu_parts)
        idle = cpu_parts[3] + (cpu_parts[4] if len(cpu_parts) > 4 else 0)
        busy = None
        if self.previous_cpu is not None:
            delta_total = total - self.previous_cpu[0]
            delta_idle = idle - self.previous_cpu[1]
            if delta_total > 0:
                busy = round(max(0.0, min(100.0, 100 * (delta_total - delta_idle) / delta_total)), 2)
        self.previous_cpu = (total, idle)
        values: dict[str, Any] = {"cpu_busy_pct": busy}
        for line in lines:
            if line.startswith("procs_running "):
                values["procs_running"] = finite(line.split()[1])
            elif line.startswith("procs_blocked "):
                values["procs_blocked"] = finite(line.split()[1])
        return values

    @staticmethod
    def _psi(path: str) -> Any:
        try:
            for line in Path(path).read_text(encoding="utf-8").splitlines():
                if not line.startswith("some "):
                    continue
                for item in line.split()[1:]:
                    if item.startswith("avg10="):
                        return finite(item.split("=", 1)[1])
        except OSError:
            pass
        return None

    def _disk_metrics(self, now_mono: float) -> dict[str, Any]:
        path = Path("/sys/block") / self.config.block_device / "stat"
        try:
            parts = [int(value) for value in path.read_text(encoding="utf-8").split()]
            read_sectors, write_sectors, inflight = parts[2], parts[6], parts[8]
        except (OSError, ValueError, IndexError):
            return {"disk_read_bps": None, "disk_write_bps": None, "io_inflight": None}
        read_bps = write_bps = None
        if self.previous_disk is not None:
            elapsed = now_mono - self.previous_disk[2]
            if elapsed > 0:
                read_bps = max(0.0, (read_sectors - self.previous_disk[0]) * 512 / elapsed)
                write_bps = max(0.0, (write_sectors - self.previous_disk[1]) * 512 / elapsed)
        self.previous_disk = (read_sectors, write_sectors, now_mono)
        return {
            "disk_read_bps": round(read_bps, 1) if read_bps is not None else None,
            "disk_write_bps": round(write_bps, 1) if write_bps is not None else None,
            "io_inflight": inflight,
        }

    def _network_metrics(self, now_mono: float, slow: bool) -> dict[str, Any]:
        base = Path("/sys/class/net") / self.config.iface
        stats = base / "statistics"
        names = (
            "rx_bytes",
            "tx_bytes",
            "rx_errors",
            "rx_dropped",
            "tx_errors",
            "tx_dropped",
        )
        counters = {name: read_int(stats / name) for name in names}
        rx_bps = tx_bps = None
        if self.previous_net is not None:
            elapsed = now_mono - self.previous_net[2]
            if elapsed > 0 and counters["rx_bytes"] >= 0 and counters["tx_bytes"] >= 0:
                rx_bps = max(0.0, (counters["rx_bytes"] - self.previous_net[0]) / elapsed)
                tx_bps = max(0.0, (counters["tx_bytes"] - self.previous_net[1]) / elapsed)
        if counters["rx_bytes"] >= 0 and counters["tx_bytes"] >= 0:
            self.previous_net = (counters["rx_bytes"], counters["tx_bytes"], now_mono)
        if slow or not self.net_slow:
            self.net_slow = {
                "net_speed_mbps": read_int(base / "speed"),
                "net_duplex": read_text(base / "duplex", "unknown"),
                "net_carrier_changes": read_int(stats / "carrier_changes", 0),
            }
        return {
            **self.net_slow,
            "net_carrier": read_int(base / "carrier"),
            "net_operstate": read_text(base / "operstate", "unknown"),
            "net_rx_bps": round(rx_bps, 1) if rx_bps is not None else None,
            "net_tx_bps": round(tx_bps, 1) if tx_bps is not None else None,
            **{f"net_{name}": value for name, value in counters.items() if name not in {"rx_bytes", "tx_bytes"}},
        }

    def _process_cpu(self, pid: int, now_mono: float) -> tuple[str, float | None]:
        name = read_text(f"/proc/{pid}/comm", str(pid))
        try:
            text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
            rest = text[text.rfind(")") + 2 :].split()
            ticks = int(rest[11]) + int(rest[12])
        except (OSError, ValueError, IndexError):
            return name, None
        cpu = None
        previous = self.process_ticks.get(pid)
        if previous:
            elapsed = now_mono - previous[1]
            if elapsed > 0:
                cpu = max(0.0, (ticks - previous[0]) / os.sysconf("SC_CLK_TCK") / elapsed * 100)
        self.process_ticks[pid] = (ticks, now_mono)
        return name, round(cpu, 1) if cpu is not None else None

    def _update_processes(self, now_mono: float, gpu_util: Any) -> None:
        rows = []
        gpu_processes = self.nvml.processes()
        for process in gpu_processes:
            pid = int(process["pid"])
            name, cpu = self._process_cpu(pid, now_mono)
            rows.append(
                {
                    "pid": pid,
                    "name": name,
                    "gpu_memory_mib": process.get("gpu_memory_mib"),
                    "gpu_util_pct": gpu_util if len(gpu_processes) == 1 else None,
                    "cpu_pct": cpu,
                }
            )
        active_pids = {row["pid"] for row in rows}
        self.process_ticks = {pid: value for pid, value in self.process_ticks.items() if pid in active_pids}
        with self.lock:
            self.process_rows = rows

    def collect_once(self, now_wall: float | None = None, now_mono: float | None = None) -> dict[str, Any]:
        now_wall = now_wall if now_wall is not None else time.time()
        now_mono = now_mono if now_mono is not None else time.monotonic()
        slow = now_mono - self.last_slow_sample >= self.config.slow_interval
        load_parts = Path("/proc/loadavg").read_text(encoding="utf-8").split()
        uptime = finite(Path("/proc/uptime").read_text(encoding="utf-8").split()[0])
        memory = parse_key_values("/proc/meminfo")
        disk = os.statvfs("/")
        sample: dict[str, Any] = {
            "ts": now_wall,
            "boot_id": self.boot_id,
            "uptime_s": uptime,
            "load1": finite(load_parts[0]),
            "load5": finite(load_parts[1]),
            "load15": finite(load_parts[2]),
            "mem_total_kb": memory.get("MemTotal"),
            "mem_available_kb": memory.get("MemAvailable"),
            "swap_total_kb": memory.get("SwapTotal"),
            "swap_free_kb": memory.get("SwapFree"),
            "psi_cpu_some10": self._psi("/proc/pressure/cpu"),
            "psi_mem_some10": self._psi("/proc/pressure/memory"),
            "psi_io_some10": self._psi("/proc/pressure/io"),
            "root_used_pct": round((1 - disk.f_bavail / disk.f_blocks) * 100, 2) if disk.f_blocks else None,
            "root_free_bytes": disk.f_bavail * disk.f_frsize,
        }
        sample.update(self._cpu_metrics())
        sample.update(self._disk_metrics(now_mono))
        sample.update(self._network_metrics(now_mono, slow))
        sample.update(self.nvml.sample())
        if slow:
            self.last_slow_sample = now_mono
            self._update_processes(now_mono, sample.get("gpu_util_pct"))
        with self.lock:
            ecc = finite(sample.get("gpu_ecc_uncorrected")) or 0
            self.errors["gpu_ecc"] = max(self.errors["gpu_ecc"], int(ecc))
        return sample

    def _sample_loop(self) -> None:
        deadline = time.monotonic()
        while not self.stop_event.is_set():
            started = time.monotonic()
            try:
                sample = self.collect_once(now_mono=started)
                self.store.ingest(sample)
                self._open_metrics(datetime.now())
                assert self.metrics_writer is not None
                row = {field: sample.get(field, "") for field in CSV_FIELDS}
                row["ts"] = datetime.fromtimestamp(float(sample["ts"]), timezone.utc).astimezone().isoformat()
                self.metrics_writer.writerow(row)
                self.sample_count += 1
                self.last_sample_at = float(sample["ts"])
                self._sync()
            except Exception:
                LOG.exception("metric collection failed")
            deadline += self.config.sample_interval
            remaining = deadline - time.monotonic()
            if remaining < -self.config.sample_interval:
                deadline = time.monotonic()
                remaining = 0
            self.stop_event.wait(max(0.0, remaining))

    def snapshot(self) -> dict[str, Any]:
        latest = self.store.latest_copy()
        with self.lock:
            errors = dict(self.errors)
            processes = [dict(row) for row in self.process_rows]
        log_bytes = 0
        try:
            log_bytes = sum(path.stat().st_size for path in self.config.log_dir.glob("*") if path.is_file())
        except OSError:
            pass
        return {
            "host": {
                "hostname": self.hostname,
                "interface": self.config.iface,
                "block_device": self.config.block_device,
            },
            "metrics": latest,
            "errors": errors,
            "processes": processes,
            "service": {
                "started_at": self.started_at,
                "sample_count": self.sample_count,
                "sample_interval_s": self.config.sample_interval,
                "last_sample_age_s": round(max(0.0, time.time() - self.last_sample_at), 3) if self.last_sample_at else None,
                "log_bytes": log_bytes,
                "nvml_error": self.nvml.error or None,
            },
        }


class MonitorHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_handler(collector: Collector, store: MetricStore, static_dir: Path) -> type[BaseHTTPRequestHandler]:
    index_path = static_dir / "index.html"

    class Handler(BaseHTTPRequestHandler):
        server_version = "GPUStatus/1.0"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            LOG.debug("http %s - %s", self.address_string(), fmt % args)

        def _send(self, status: int, content_type: str, payload: bytes, cache: str = "no-store") -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", cache)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; connect-src 'self'; img-src 'self' data:",
            )
            self.end_headers()
            self.wfile.write(payload)

        def _json(self, value: Any, status: int = 200) -> None:
            payload = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
            self._send(status, "application/json; charset=utf-8", payload)

        def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
            parsed = urlparse(self.path)
            if parsed.path in {"/", "/index.html"}:
                try:
                    payload = index_path.read_bytes()
                except OSError as exc:
                    self._json({"error": str(exc)}, 500)
                    return
                self._send(200, "text/html; charset=utf-8", payload, "no-cache")
                return
            if parsed.path == "/api/current":
                self._json(collector.snapshot())
                return
            if parsed.path == "/api/history":
                query = parse_qs(parsed.query)
                range_name = query.get("range", ["6h"])[0]
                self._json({"range": range_name, "points": store.history(range_name)})
                return
            if parsed.path == "/healthz":
                snapshot = collector.snapshot()
                age = snapshot["service"]["last_sample_age_s"]
                healthy = age is not None and age <= max(5, collector.config.sample_interval * 4)
                self._json({"ok": healthy, "last_sample_age_s": age}, 200 if healthy else 503)
                return
            self._json({"error": "not found"}, 404)

    return Handler


def history_candidates(log_dir: Path) -> list[Path]:
    today = datetime.now().date()
    names = []
    for offset in (1, 0):
        stamp = (today - timedelta(days=offset)).strftime("%Y%m%d")
        names.extend([log_dir / f"metrics-{stamp}.csv", log_dir / f"metrics-v2-{stamp}.csv"])
    return [path for path in names if path.exists()]


def configure_from_args(argv: list[str] | None = None) -> Config:
    parser = argparse.ArgumentParser(description="GPU server metrics collector and dashboard")
    parser.add_argument("--log-dir", default=os.getenv("GPUSERVER_LOG_DIR", "/var/log/gpuserver-diag"))
    parser.add_argument("--static-dir", default=os.getenv("GPUSERVER_STATIC_DIR", str(Path(__file__).parent / "static")))
    parser.add_argument("--iface", default=os.getenv("GPUSERVER_IFACE", "enp8s0"))
    parser.add_argument("--block-device", default=os.getenv("GPUSERVER_BLOCK_DEVICE", "dm-0"))
    parser.add_argument("--listen", default=os.getenv("GPUSERVER_LISTEN", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("GPUSERVER_PORT", "8787")))
    parser.add_argument("--sample-interval", type=float, default=float(os.getenv("GPUSERVER_SAMPLE_INTERVAL", "1")))
    parser.add_argument("--slow-interval", type=float, default=float(os.getenv("GPUSERVER_SLOW_INTERVAL", "5")))
    parser.add_argument("--sync-interval", type=float, default=float(os.getenv("GPUSERVER_SYNC_INTERVAL", "5")))
    parser.add_argument("--gpu-index", type=int, default=int(os.getenv("GPUSERVER_GPU_INDEX", "0")))
    args = parser.parse_args(argv)
    return Config(
        log_dir=Path(args.log_dir),
        static_dir=Path(args.static_dir),
        iface=args.iface,
        block_device=args.block_device,
        listen=args.listen,
        port=args.port,
        sample_interval=max(0.5, args.sample_interval),
        slow_interval=max(1.0, args.slow_interval),
        sync_interval=max(1.0, args.sync_interval),
        gpu_index=max(0, args.gpu_index),
    )


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=os.getenv("GPUSERVER_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    config = configure_from_args(argv)
    config.log_dir.mkdir(parents=True, exist_ok=True)
    store = MetricStore()
    loaded = store.load_csv(history_candidates(config.log_dir), time.time() - 24 * 3600)
    LOG.info("loaded %d historical samples", loaded)
    collector = Collector(config, store)
    collector.start()
    deadline = time.monotonic() + 8
    while not collector.last_sample_at and time.monotonic() < deadline:
        time.sleep(0.05)
    handler = make_handler(collector, store, config.static_dir)
    server = MonitorHTTPServer((config.listen, config.port), handler)
    shutting_down = threading.Event()

    def request_shutdown(signum: int, _frame: Any) -> None:
        if shutting_down.is_set():
            return
        shutting_down.set()
        LOG.info("received signal %s, shutting down", signum)
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, request_shutdown)
    signal.signal(signal.SIGINT, request_shutdown)
    LOG.info("dashboard listening on http://%s:%d", config.listen, config.port)
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()
        collector.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
