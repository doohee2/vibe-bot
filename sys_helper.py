"""Asynchronous Windows PC status, LHM CPU temperature, & power scheme helper.

All external commands run via asyncio.create_subprocess_exec (shell=False).
"""

from __future__ import annotations

import asyncio
import json
import locale
import re
import urllib.request
from dataclasses import dataclass
from typing import Any, Optional

try:
    import psutil
except ImportError:  # pragma: no cover - handled gracefully when psutil is not installed
    psutil = None  # type: ignore[assignment]


_GUID_PATTERN = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_GUID_EXACT_RE = re.compile(rf"^{_GUID_PATTERN}$")
_POWER_SCHEME_LINE_RE = re.compile(
    rf"(?P<guid>{_GUID_PATTERN})\s+\((?P<name>.+)\)\s*(?P<active>\*)?\s*$"
)
_TEMP_VALUE_RE = re.compile(
    r"^\s*(?P<num>[+-]?\d+(?:[.,]\d+)*)\s*(?P<unit>(?:°\s*[cCfF]|[℃℉]|[cCfF]))?\s*$"
)
_NUMERIC_VALUE_RE = re.compile(
    r"^\s*(?P<num>[+-]?\d+(?:[.,]\d+)*)\s*(?P<unit>[^\d\s].*)?\s*$"
)
_TRADEMARK_RE = re.compile(r"\((?:tm|r|c)\)|[™®]", re.IGNORECASE)

POWERCFG_TIMEOUT_SEC = 15.0
CPU_SAMPLE_INTERVAL_SEC = 0.3
DEFAULT_LHM_URL = "http://localhost:8085/data.json"
DEFAULT_LHM_TIMEOUT_SEC = 2.0

_NON_CPU_HW_HINTS = (
    "nvidia",
    "geforce",
    "radeon",
    "gpu",
    "graphics",
    "uhd",
    "iris",
    "arc",
    "ati",
    "hdd",
    "ssd",
    "nvme",
    "mainboard",
    "motherboard",
    "nic",
    "network",
    "ram",
    "memory",
    "battery",
)
_CPU_HW_TEXT_HINTS = (
    "intel",
    "ryzen",
    "athlon",
    "epyc",
    "threadripper",
    "processor",
    "cpu",
)
_GPU_HW_IMAGE_HINTS = ("nvidia.png", "ati.png", "amd.png", "gpu.png")
_GPU_HW_TEXT_HINTS = (
    "nvidia",
    "geforce",
    "quadro",
    "radeon",
    "rtx",
    "gtx",
    "intel uhd",
    "intel hd graphics",
    "intel iris",
    "intel arc",
    "graphics",
    "gpu",
)
_CPU_FALLBACK_EXCLUDE_HINTS = ("gpu", "vrm", "fan", "pump", "voltage", "power", "clock", "load")


@dataclass(frozen=True)
class PowerScheme:
    """Represents a Windows power scheme entry from powercfg."""

    guid: str
    name: str
    is_active: bool = False


@dataclass(frozen=True)
class BatteryStatus:
    """Snapshot of local battery charge state from psutil."""

    percent: float
    power_plugged: Optional[bool] = None
    secs_left: Optional[int] = None

    def format_line(self) -> str:
        """Format battery status line for display."""
        pct = max(0.0, min(100.0, float(self.percent)))
        pct_str = f"{int(round(pct))}%" if abs(pct - round(pct)) < 0.05 else f"{pct:.1f}%"
        if self.power_plugged is True:
            return f"- 배터리: {pct_str} (전원 연결됨)"
        if self.power_plugged is False:
            remaining = format_battery_remaining_time(self.secs_left)
            if remaining:
                return f"- 배터리: {pct_str} (배터리 사용 중, {remaining} 남음)"
            return f"- 배터리: {pct_str} (배터리 사용 중)"
        return f"- 배터리: {pct_str}"


@dataclass(frozen=True)
class LhmCpuStats:
    """CPU sensor details extracted from LibreHardwareMonitor."""

    name: str = ""
    load_pct: Optional[float] = None
    clock_mhz: Optional[float] = None
    temp_c: Optional[float] = None
    power_w: Optional[float] = None


@dataclass(frozen=True)
class LhmGpuStats:
    """GPU sensor details extracted from LibreHardwareMonitor."""

    name: str = ""
    load_pct: Optional[float] = None
    core_clock_mhz: Optional[float] = None
    mem_clock_mhz: Optional[float] = None
    temp_c: Optional[float] = None
    power_w: Optional[float] = None


@dataclass(frozen=True)
class LhmBatteryStats:
    """Battery/power sensor details extracted from LibreHardwareMonitor."""

    name: str = ""
    level_pct: Optional[float] = None
    charge_w: Optional[float] = None
    discharge_w: Optional[float] = None


@dataclass(frozen=True)
class LhmHardwareStats:
    """Aggregated hardware sensor snapshot from LibreHardwareMonitor."""

    cpu: Optional[LhmCpuStats] = None
    gpu: Optional[LhmGpuStats] = None
    battery: Optional[LhmBatteryStats] = None


@dataclass(frozen=True)
class PCStatus:
    """Snapshot of local PC resource usage and active Windows power scheme."""

    cpu_percent: Optional[float] = None
    memory_percent: Optional[float] = None
    memory_used_gb: Optional[float] = None
    memory_total_gb: Optional[float] = None
    active_power_scheme: Optional[PowerScheme] = None
    cpu_temp: Optional[float] = None  # LHM CPU 온도 (°C)
    battery: Optional[BatteryStatus] = None
    lhm_stats: Optional[LhmHardwareStats] = None
    power_error: str = ""
    error: str = ""

    def format_lines(self) -> list[str]:
        """Format status lines for plain-text display."""
        if self.lhm_stats is not None:
            return self._format_detailed_lines()

        lines: list[str] = []
        if self.error:
            lines.append(f"- 시스템 리소스: 조회 실패 ({self.error})")
        else:
            cpu_str = f"{self.cpu_percent:.1f}%" if self.cpu_percent is not None else "알 수 없음"
            lines.append(f"- CPU 사용률: {cpu_str}")
            if (
                self.memory_percent is not None
                and self.memory_used_gb is not None
                and self.memory_total_gb is not None
            ):
                lines.append(
                    f"- 메모리 사용률: {self.memory_percent:.1f}% "
                    f"({self.memory_used_gb:.2f} / {self.memory_total_gb:.2f} GB)"
                )
            else:
                lines.append("- 메모리 사용률: 알 수 없음")

        if self.cpu_temp is not None:
            lines.append(f"- CPU 온도: {self.cpu_temp:.1f}°C")
        else:
            lines.append("- 센서 상세: 확인 불가 (LHM 미연결)")

        if self.battery is not None:
            lines.append(self.battery.format_line())

        if self.active_power_scheme is not None:
            lines.append(f"- 현재 전원 모드: {self.active_power_scheme.name}")
        elif self.power_error:
            lines.append(f"- 현재 전원 모드: 조회 실패 ({self.power_error})")
        else:
            lines.append("- 현재 전원 모드: 알 수 없음")
        return lines

    def _format_detailed_lines(self) -> list[str]:
        """Format detailed LHM hardware status as plain-text lines."""
        assert self.lhm_stats is not None
        lines: list[str] = []
        if self.active_power_scheme is not None:
            lines.append(f"전원 모드: {self.active_power_scheme.name}")
        elif self.power_error:
            lines.append(f"전원 모드: 조회 실패 ({self.power_error})")
        else:
            lines.append("전원 모드: 알 수 없음")

        if self.error:
            lines.append(f"메모리: 조회 실패 ({self.error})")
        elif (
            self.memory_percent is not None
            and self.memory_used_gb is not None
            and self.memory_total_gb is not None
        ):
            lines.append(
                f"메모리: {self.memory_percent:.1f}% "
                f"({self.memory_used_gb:.1f} / {self.memory_total_gb:.1f} GB)"
            )
        else:
            lines.append("메모리: 알 수 없음")

        cpu = self.lhm_stats.cpu
        cpu_load = cpu.load_pct if (cpu and cpu.load_pct is not None) else self.cpu_percent
        cpu_clock = cpu.clock_mhz if cpu else None
        cpu_temp = cpu.temp_c if (cpu and cpu.temp_c is not None) else self.cpu_temp
        cpu_power = cpu.power_w if cpu else None

        lines.append("")
        lines.append("CPU")
        lines.append(
            f"사용률: {_fmt_pct(cpu_load)} | 클럭: {_fmt_mhz(cpu_clock)}"
        )
        lines.append(
            f"온도: {_fmt_temp(cpu_temp)} | 전력: {_fmt_watt(cpu_power)}"
        )

        gpu = self.lhm_stats.gpu
        if gpu is not None:
            lines.append("")
            gpu_header = f"GPU ({gpu.name})" if gpu.name else "GPU"
            lines.append(gpu_header)
            clock_str = _fmt_mhz(gpu.core_clock_mhz)
            if gpu.mem_clock_mhz is not None:
                clock_str = f"{clock_str} (메모리 {_fmt_mhz(gpu.mem_clock_mhz)})"
            lines.append(f"사용률: {_fmt_pct(gpu.load_pct)} | 클럭: {clock_str}")
            lines.append(
                f"온도: {_fmt_temp(gpu.temp_c)} | 전력: {_fmt_watt(gpu.power_w)}"
            )

        lhm_bat = self.lhm_stats.battery
        if lhm_bat is not None:
            level = (
                lhm_bat.level_pct
                if lhm_bat.level_pct is not None
                else (self.battery.percent if self.battery is not None else None)
            )
            lines.append("")
            lines.append("전력 (배터리)")
            lines.append(f"배터리 잔량: {_fmt_pct(level)}")
            lines.append(
                f"충전: {_fmt_watt(lhm_bat.charge_w)} | 방전: {_fmt_watt(lhm_bat.discharge_w)}"
            )
        elif self.battery is not None:
            lines.append("")
            lines.append("전력 (배터리)")
            lines.append(self.battery.format_line().removeprefix("- "))

        return lines

    def format_text(self) -> str:
        return "\n".join(self.format_lines())


def _fmt_pct(val: Optional[float]) -> str:
    return f"{val:.1f}%" if val is not None else "N/A"


def _fmt_mhz(val: Optional[float]) -> str:
    return f"{val:,.0f} MHz" if val is not None else "N/A"


def _fmt_temp(val: Optional[float]) -> str:
    return f"{val:.1f}°C" if val is not None else "N/A"


def _fmt_watt(val: Optional[float]) -> str:
    return f"{val:.1f} W" if val is not None else "N/A"


@dataclass(frozen=True)
class PowerChangeResult:
    """Result of changing the active Windows power scheme."""

    success: bool
    message: str
    guid: str = ""
    scheme_name: str = ""
    detail: str = ""


def is_valid_guid(guid: str) -> bool:
    """Validate canonical Windows GUID format (8-4-4-4-12 hex)."""
    return bool(_GUID_EXACT_RE.match((guid or "").strip()))


def decode_windows_output(raw: bytes) -> str:
    """Decode Windows console command output (UTF-8 or system OEM/CP949 codepage)."""
    if not raw:
        return ""
    preferred = locale.getpreferredencoding(False) or "cp949"
    encodings: list[str] = ["utf-8"]
    for enc in (preferred, "cp949", "mbcs"):
        if enc and enc.lower() not in {e.lower() for e in encodings}:
            encodings.append(enc)
    for enc in encodings:
        try:
            return raw.decode(enc).replace("\r\n", "\n").rstrip("\n")
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace").replace("\r\n", "\n").rstrip("\n")


def parse_active_power_scheme(output: str) -> Optional[PowerScheme]:
    """Parse `powercfg /getactivescheme` output (Korean or English Windows)."""
    for line in (output or "").splitlines():
        match = _POWER_SCHEME_LINE_RE.search(line.strip())
        if match:
            return PowerScheme(
                guid=match.group("guid").lower(),
                name=match.group("name").strip(),
                is_active=True,
            )
    return None


def parse_power_schemes(output: str) -> list[PowerScheme]:
    """Parse `powercfg /list` output into a list of PowerScheme objects."""
    schemes: list[PowerScheme] = []
    seen_guids: set[str] = set()
    for line in (output or "").splitlines():
        match = _POWER_SCHEME_LINE_RE.search(line.strip())
        if not match:
            continue
        guid = match.group("guid").lower()
        if guid in seen_guids:
            continue
        seen_guids.add(guid)
        schemes.append(
            PowerScheme(
                guid=guid,
                name=match.group("name").strip(),
                is_active=bool(match.group("active")),
            )
        )
    return schemes


async def _run_powercfg(
    *args: str, timeout_sec: float = POWERCFG_TIMEOUT_SEC
) -> tuple[int, str, str]:
    """Run powercfg safely via create_subprocess_exec (shell=False)."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "powercfg",
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError:
        return 127, "", "powercfg 명령을 찾을 수 없습니다. (Windows 환경이 필요합니다.)"
    except OSError as exc:
        return 1, "", f"powercfg 실행 실패: {exc}"

    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return 124, "", f"powercfg 명령 시간이 초과되었습니다 ({int(timeout_sec)}초)."

    stdout = decode_windows_output(stdout_b)
    stderr = decode_windows_output(stderr_b)
    return proc.returncode or 0, stdout, stderr


def format_battery_remaining_time(secs_left: Optional[int]) -> str:
    """Format remaining battery time in seconds into a concise Korean string."""
    if secs_left is None or isinstance(secs_left, bool):
        return ""
    if secs_left <= 0 or secs_left > 7 * 86400:
        return ""
    if secs_left < 60:
        return "1분 미만"
    total_minutes = int(secs_left) // 60
    hours, minutes = divmod(total_minutes, 60)
    if hours == 0:
        return f"약 {minutes}분"
    if minutes == 0:
        return f"약 {hours}시간"
    return f"약 {hours}시간 {minutes}분"


def _read_battery_sync() -> Optional[BatteryStatus]:
    """Synchronous psutil battery query; returns None when no battery exists or on error."""
    if psutil is None or not hasattr(psutil, "sensors_battery"):
        return None
    try:
        raw = psutil.sensors_battery()
    except Exception:
        return None
    if raw is None:
        return None

    raw_pct = getattr(raw, "percent", None)
    if not isinstance(raw_pct, (int, float)) or isinstance(raw_pct, bool):
        return None
    percent = max(0.0, min(100.0, float(raw_pct)))

    raw_plugged = getattr(raw, "power_plugged", None)
    power_plugged = bool(raw_plugged) if raw_plugged is not None else None

    raw_secs = getattr(raw, "secsleft", None)
    unknown_sentinels = {
        getattr(psutil, "POWER_TIME_UNKNOWN", -1),
        getattr(psutil, "POWER_TIME_UNLIMITED", -2),
    }
    secs_left: Optional[int] = None
    if (
        isinstance(raw_secs, (int, float))
        and not isinstance(raw_secs, bool)
        and raw_secs not in unknown_sentinels
        and 0 < int(raw_secs) <= 7 * 86400
    ):
        secs_left = int(raw_secs)

    return BatteryStatus(
        percent=percent,
        power_plugged=power_plugged,
        secs_left=secs_left,
    )


def _read_cpu_and_memory_sync(interval_sec: float = CPU_SAMPLE_INTERVAL_SEC) -> tuple[float, float, float, float]:
    """Synchronous psutil query intended to run in a worker thread."""
    if psutil is None:
        raise RuntimeError(
            "psutil 패키지가 설치되어 있지 않습니다. `pip install -r requirements.txt`를 실행하세요."
        )
    cpu_pct = float(psutil.cpu_percent(interval=interval_sec))
    mem = psutil.virtual_memory()
    gb_div = float(1024 ** 3)
    return (
        cpu_pct,
        float(mem.percent),
        float(mem.used) / gb_div,
        float(mem.total) / gb_div,
    )


def _normalize_numeric_token(num_str: str) -> Optional[float]:
    """Parse a localized number token with optional thousands separators or comma decimals."""
    token = (num_str or "").strip()
    if not token:
        return None

    has_comma = "," in token
    has_dot = "." in token
    if has_comma and has_dot:
        # Whichever separator appears last is the decimal point.
        if token.rfind(",") > token.rfind("."):
            normalized = token.replace(".", "").replace(",", ".")
        else:
            normalized = token.replace(",", "")
    elif has_comma:
        if token.count(",") >= 2:
            normalized = token.replace(",", "")
        else:
            int_part, frac_part = token.split(",", 1)
            unsigned_int = int_part.lstrip("+-")
            if (
                len(frac_part) == 3
                and 1 <= len(unsigned_int) <= 3
                and unsigned_int != "0"
            ):
                normalized = int_part + frac_part
            else:
                normalized = f"{int_part}.{frac_part}"
    elif has_dot:
        if token.count(".") >= 2:
            normalized = token.replace(".", "")
        else:
            normalized = token
    else:
        normalized = token

    try:
        return float(normalized)
    except ValueError:
        return None


def parse_lhm_numeric_value(
    raw_value: object, *, unit_kind: str = ""
) -> Optional[float]:
    """Extract a numeric value safely from an LHM Value field (e.g. '2,400 MHz', '48.5 °C').

    Supports thousands commas, European decimal commas, optional unit spaces, and unit scaling.
    """
    if isinstance(raw_value, (int, float)) and not isinstance(raw_value, bool):
        val = float(raw_value)
        if unit_kind == "temp":
            return round(val, 2) if -50.0 <= val <= 200.0 else None
        if unit_kind == "percent":
            return round(val, 2) if 0.0 <= val <= 100.0 else None
        return round(val, 2)

    text = str(raw_value or "").strip()
    if not text or text.lower() in {"-", "n/a", "nan", "none"}:
        return None

    match = _NUMERIC_VALUE_RE.match(text)
    if not match:
        return None

    num = _normalize_numeric_token(match.group("num"))
    if num is None:
        return None

    unit = (match.group("unit") or "").replace(" ", "").lower()
    if unit_kind == "temp":
        if unit in {"°f", "℉", "f"}:
            num = (num - 32.0) * 5.0 / 9.0
        if not (-50.0 <= num <= 200.0):
            return None
    elif unit_kind == "clock":
        if unit == "ghz":
            num *= 1000.0
        elif unit == "khz":
            num /= 1000.0
        if num < 0.0 or num > 100000.0:
            return None
    elif unit_kind == "power":
        if unit == "mw":
            num /= 1000.0
        if num < 0.0 or num > 5000.0:
            return None
    elif unit_kind == "percent":
        if not (0.0 <= num <= 100.0):
            return None

    return round(num, 2)


def parse_temperature_value(
    raw_value: object, *, allow_unitless: bool = False
) -> Optional[float]:
    """Parse a sensor value string (e.g. '46.5 °C') into Celsius float, or None."""
    if isinstance(raw_value, (int, float)) and not isinstance(raw_value, bool):
        val = float(raw_value)
        return val if -50.0 <= val <= 200.0 else None

    text = str(raw_value or "").strip()
    if not text or text in {"-", "N/A", "NaN", "nan"}:
        return None
    match = _TEMP_VALUE_RE.match(text)
    if not match:
        return None
    unit = (match.group("unit") or "").replace(" ", "").lower()
    if not unit and not allow_unitless:
        return None
    num = _normalize_numeric_token(match.group("num"))
    if num is None:
        return None
    if unit in {"°f", "℉", "f"}:
        num = (num - 32.0) * 5.0 / 9.0
    if not (-50.0 <= num <= 200.0):
        return None
    return round(num, 2)


def shorten_gpu_name(name: str, max_len: int = 36) -> str:
    """Clean trademark symbols and trim overly long GPU model names for mobile display."""
    cleaned = _TRADEMARK_RE.sub("", (name or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) <= max_len:
        return cleaned
    shortened = cleaned[:max_len].rsplit(" ", 1)[0].strip()
    return shortened or cleaned[:max_len].strip()


def _detect_sensor_group(node: dict[str, Any], current_group: str) -> str:
    """Infer LHM sensor group ('load', 'clock', 'temp', 'power', 'level') from node metadata."""
    text_low = str(node.get("Text") or "").strip().lower()
    image_url = str(node.get("ImageURL") or "").strip().lower()
    sensor_id = str(node.get("SensorId") or "").strip().lower()
    node_type = str(node.get("Type") or "").strip().lower()

    if (
        "load.png" in image_url
        or text_low in {"load", "loads", "부하", "사용률"}
        or node_type == "load"
        or "/load/" in sensor_id
    ):
        return "load"
    if (
        "clock.png" in image_url
        or text_low in {"clocks", "clock", "클럭"}
        or node_type == "clock"
        or "/clock/" in sensor_id
    ):
        return "clock"
    if (
        "temperature.png" in image_url
        or text_low in {"temperatures", "temperature", "온도"}
        or node_type == "temperature"
        or "/temperature/" in sensor_id
    ):
        return "temp"
    if (
        "power.png" in image_url
        or text_low in {"powers", "power", "전력"}
        or node_type == "power"
        or "/power/" in sensor_id
    ):
        return "power"
    if (
        "level.png" in image_url
        or text_low in {"levels", "level", "잔량"}
        or node_type == "level"
        or "/level/" in sensor_id
    ):
        return "level"
    return current_group


def _subtree_has_battery_sensors(node: dict[str, Any]) -> bool:
    """Return True if a hardware node's subtree contains battery-specific sensor names."""
    stack = list(node.get("Children") or [])
    while stack:
        cur = stack.pop()
        if not isinstance(cur, dict):
            continue
        t = str(cur.get("Text") or "").strip().lower()
        if t in {"charge level", "charge rate", "discharge rate"}:
            return True
        ch = cur.get("Children")
        if isinstance(ch, list):
            stack.extend(ch)
    return False


def _classify_hardware_node(node: dict[str, Any]) -> Optional[str]:
    """Identify whether an LHM tree node represents a CPU, GPU, or Battery hardware device."""
    children = node.get("Children")
    if not isinstance(children, list) or not children:
        return None

    text_low = str(node.get("Text") or "").strip().lower()
    image_url = str(node.get("ImageURL") or "").strip().lower()
    sensor_id = str(node.get("SensorId") or "").strip().lower()

    # Ignore top-level root/computer/sensor-group containers.
    if text_low in {
        "sensor",
        "clocks",
        "temperatures",
        "load",
        "loads",
        "powers",
        "levels",
        "voltages",
        "fans",
        "controls",
        "data",
        "throughput",
        "factors",
    } or "computer.png" in image_url:
        return None

    # Battery hardware node
    if (
        "battery" in image_url
        or sensor_id.startswith("/battery/")
        or "battery" in text_low
    ):
        return "battery"

    # CPU hardware node
    if "cpu.png" in image_url or sensor_id.startswith(("/intelcpu/", "/amdcpu/", "/cpu/")):
        return "cpu"

    # GPU hardware node
    if (
        sensor_id.startswith(
            ("/gpu-nvidia/", "/nvidiagpu/", "/gpu-amd/", "/atigpu/", "/gpu-intel/", "/intelgpu/")
        )
        or any(hint in image_url for hint in _GPU_HW_IMAGE_HINTS)
        or any(hint in text_low for hint in _GPU_HW_TEXT_HINTS)
    ):
        return "gpu"

    # CPU text fallback (exclude non-CPU hints such as mainboard/gpu/memory/storage)
    if not any(hint in image_url for hint in _NON_CPU_HW_HINTS) and not any(
        hint in text_low for hint in _NON_CPU_HW_HINTS
    ):
        if any(hint in text_low for hint in _CPU_HW_TEXT_HINTS):
            return "cpu"

    # Battery chipset-named node fallback (e.g. MacBook SMBus 'bq20z451')
    if (
        not any(
            h in image_url
            for h in ("mainboard.png", "hdd.png", "ram.png", "nic.png", "chip.png")
        )
        and _subtree_has_battery_sensors(node)
    ):
        return "battery"

    return None


def _gpu_priority(node: dict[str, Any]) -> int:
    """Rank GPU nodes: discrete NVIDIA/AMD (0) > AMD APU / Intel Arc (1) > Intel iGPU / other (2)."""
    text_low = str(node.get("Text") or "").strip().lower()
    image_url = str(node.get("ImageURL") or "").strip().lower()
    sensor_id = str(node.get("SensorId") or "").strip().lower()

    if (
        "nvidia.png" in image_url
        or sensor_id.startswith(("/gpu-nvidia/", "/nvidiagpu/"))
        or any(k in text_low for k in ("nvidia", "geforce", "quadro", "rtx", "gtx"))
    ):
        return 0

    is_amd = (
        "ati.png" in image_url
        or "amd.png" in image_url
        or sensor_id.startswith(("/gpu-amd/", "/atigpu/"))
        or "radeon" in text_low
        or "amd" in text_low
    )
    if is_amd:
        normalized = _TRADEMARK_RE.sub("", text_low)
        normalized = re.sub(r"\s+", " ", normalized).strip()
        if normalized in {"amd radeon graphics", "radeon graphics"}:
            return 1
        return 0

    if "intel arc" in text_low:
        return 1
    return 2


def _iter_sensor_leaves(
    node: dict[str, Any], initial_group: str = ""
) -> list[tuple[str, str, object]]:
    """Collect (group, sensor_text_lower, raw_value) tuples under a hardware subtree."""
    leaves: list[tuple[str, str, object]] = []

    def _walk(cur: Any, group: str) -> None:
        if isinstance(cur, list):
            for item in cur:
                _walk(item, group)
            return
        if not isinstance(cur, dict):
            return
        next_group = _detect_sensor_group(cur, group)
        raw_value = cur.get("Value")
        text_low = str(cur.get("Text") or "").strip().lower()
        if raw_value is not None and str(raw_value).strip() != "":
            leaves.append((next_group, text_low, raw_value))
        children = cur.get("Children")
        if isinstance(children, list):
            for child in children:
                _walk(child, next_group)

    _walk(node, initial_group)
    return leaves


def _extract_cpu_stats_from_node(node: dict[str, Any]) -> LhmCpuStats:
    name = str(node.get("Text") or "").strip()
    leaves = _iter_sensor_leaves(node)

    load_exact: Optional[float] = None
    load_fallback: Optional[float] = None
    core_clocks: list[float] = []
    effective_clocks: list[float] = []
    temp_tiers: dict[int, list[float]] = {0: [], 1: []}
    power_tiers: dict[int, list[float]] = {0: [], 1: [], 2: []}

    for group, text_low, raw_value in leaves:
        if group == "load":
            val = parse_lhm_numeric_value(raw_value, unit_kind="percent")
            if val is not None:
                if text_low == "cpu total" and load_exact is None:
                    load_exact = val
                elif "cpu total" in text_low and load_fallback is None:
                    load_fallback = val
        elif group == "clock":
            if any(excl in text_low for excl in ("bus", "memory", "fabric", "uncore", "ring")):
                continue
            val = parse_lhm_numeric_value(raw_value, unit_kind="clock")
            if val is not None and val > 0.0:
                if "effective" in text_low:
                    effective_clocks.append(val)
                elif "core" in text_low:
                    core_clocks.append(val)
        elif group == "temp":
            if "tjmax" in text_low:
                continue
            val = parse_temperature_value(raw_value, allow_unitless=True)
            if val is not None:
                if _is_primary_cpu_temp_name(text_low, True):
                    temp_tiers[0].append(val)
                else:
                    temp_tiers[1].append(val)
        elif group == "power":
            val = parse_lhm_numeric_value(raw_value, unit_kind="power")
            if val is not None:
                if text_low == "cpu package" or "cpu package" in text_low:
                    power_tiers[0].append(val)
                elif text_low == "cpu cores" or "cpu cores" in text_low:
                    power_tiers[1].append(val)
                elif "package" in text_low or "cpu" in text_low:
                    power_tiers[2].append(val)

    clocks = core_clocks or effective_clocks
    clock_mhz = round(sum(clocks) / len(clocks), 1) if clocks else None
    temp_c = temp_tiers[0][0] if temp_tiers[0] else (temp_tiers[1][0] if temp_tiers[1] else None)
    power_w = (
        power_tiers[0][0]
        if power_tiers[0]
        else (
            power_tiers[1][0]
            if power_tiers[1]
            else (power_tiers[2][0] if power_tiers[2] else None)
        )
    )
    return LhmCpuStats(
        name=name,
        load_pct=load_exact if load_exact is not None else load_fallback,
        clock_mhz=clock_mhz,
        temp_c=temp_c,
        power_w=power_w,
    )


def _extract_gpu_stats_from_node(node: dict[str, Any]) -> LhmGpuStats:
    name = shorten_gpu_name(str(node.get("Text") or "").strip())
    leaves = _iter_sensor_leaves(node)

    load_tiers: dict[int, list[float]] = {0: [], 1: []}
    core_clock_tiers: dict[int, list[float]] = {0: [], 1: []}
    mem_clock: Optional[float] = None
    temp_tiers: dict[int, list[float]] = {0: [], 1: [], 2: []}
    power_tiers: dict[int, list[float]] = {0: [], 1: [], 2: [], 3: []}

    for group, text_low, raw_value in leaves:
        if group == "load":
            val = parse_lhm_numeric_value(raw_value, unit_kind="percent")
            if val is not None:
                if text_low == "gpu core" or "gpu core" in text_low:
                    load_tiers[0].append(val)
                elif text_low == "d3d 3d":
                    load_tiers[1].append(val)
        elif group == "clock":
            val = parse_lhm_numeric_value(raw_value, unit_kind="clock")
            if val is not None:
                if text_low == "gpu core":
                    core_clock_tiers[0].append(val)
                elif "gpu core" in text_low or ("core" in text_low and "memory" not in text_low):
                    core_clock_tiers[1].append(val)
                elif "gpu memory" in text_low or ("memory" in text_low and mem_clock is None):
                    if mem_clock is None:
                        mem_clock = val
        elif group == "temp":
            if "tjmax" in text_low:
                continue
            val = parse_temperature_value(raw_value, allow_unitless=True)
            if val is not None:
                if text_low == "gpu core" or "gpu core" in text_low:
                    temp_tiers[0].append(val)
                elif "hot spot" in text_low or "hotspot" in text_low:
                    temp_tiers[1].append(val)
                else:
                    temp_tiers[2].append(val)
        elif group == "power":
            val = parse_lhm_numeric_value(raw_value, unit_kind="power")
            if val is not None:
                if "gpu package" in text_low:
                    power_tiers[0].append(val)
                elif "gpu core" in text_low:
                    power_tiers[1].append(val)
                elif "gpu total" in text_low:
                    power_tiers[2].append(val)
                else:
                    power_tiers[3].append(val)

    load_pct = load_tiers[0][0] if load_tiers[0] else (load_tiers[1][0] if load_tiers[1] else None)
    core_clock_mhz = (
        core_clock_tiers[0][0]
        if core_clock_tiers[0]
        else (core_clock_tiers[1][0] if core_clock_tiers[1] else None)
    )
    temp_c = (
        temp_tiers[0][0]
        if temp_tiers[0]
        else (
            temp_tiers[1][0]
            if temp_tiers[1]
            else (temp_tiers[2][0] if temp_tiers[2] else None)
        )
    )
    power_w = None
    for tier in (0, 1, 2, 3):
        if power_tiers[tier]:
            power_w = power_tiers[tier][0]
            break

    return LhmGpuStats(
        name=name,
        load_pct=load_pct,
        core_clock_mhz=core_clock_mhz,
        mem_clock_mhz=mem_clock,
        temp_c=temp_c,
        power_w=power_w,
    )


def _extract_battery_stats_from_node(node: dict[str, Any]) -> LhmBatteryStats:
    name = str(node.get("Text") or "").strip()
    leaves = _iter_sensor_leaves(node)

    level_exact: Optional[float] = None
    level_fallback: Optional[float] = None
    charge_w: Optional[float] = None
    discharge_w: Optional[float] = None

    for group, text_low, raw_value in leaves:
        if group == "level":
            val = parse_lhm_numeric_value(raw_value, unit_kind="percent")
            if val is not None:
                if text_low == "charge level" and level_exact is None:
                    level_exact = val
                elif "charge" in text_low and "wear" not in text_low and level_fallback is None:
                    level_fallback = val
        elif group == "power":
            val = parse_lhm_numeric_value(raw_value, unit_kind="power")
            if val is not None:
                if "discharge" in text_low:
                    if discharge_w is None:
                        discharge_w = val
                elif "charge" in text_low:
                    if charge_w is None:
                        charge_w = val

    return LhmBatteryStats(
        name=name,
        level_pct=level_exact if level_exact is not None else level_fallback,
        charge_w=charge_w,
        discharge_w=discharge_w,
    )


def extract_lhm_hardware_stats(data: Any) -> LhmHardwareStats:
    """Recursively parse LibreHardwareMonitor data.json for CPU, GPU, and Battery sensors."""
    cpu_nodes: list[dict[str, Any]] = []
    gpu_nodes: list[dict[str, Any]] = []
    battery_nodes: list[dict[str, Any]] = []

    def _collect(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                _collect(item)
            return
        if not isinstance(node, dict):
            return

        kind = _classify_hardware_node(node)
        if kind == "cpu":
            cpu_nodes.append(node)
            return
        if kind == "gpu":
            gpu_nodes.append(node)
            return
        if kind == "battery":
            battery_nodes.append(node)
            return

        children = node.get("Children")
        if isinstance(children, list):
            for child in children:
                _collect(child)

    _collect(data)

    cpu_stats: Optional[LhmCpuStats] = None
    if cpu_nodes:
        cpu_stats = _extract_cpu_stats_from_node(cpu_nodes[0])
        if cpu_stats.temp_c is None:
            fallback_temp = extract_lhm_cpu_temperature(data)
            if fallback_temp is not None:
                cpu_stats = LhmCpuStats(
                    name=cpu_stats.name,
                    load_pct=cpu_stats.load_pct,
                    clock_mhz=cpu_stats.clock_mhz,
                    temp_c=fallback_temp,
                    power_w=cpu_stats.power_w,
                )
    else:
        fallback_temp = extract_lhm_cpu_temperature(data)
        if fallback_temp is not None:
            cpu_stats = LhmCpuStats(temp_c=fallback_temp)

    gpu_stats: Optional[LhmGpuStats] = None
    if gpu_nodes:
        ranked_gpus = sorted(
            enumerate(gpu_nodes),
            key=lambda pair: (_gpu_priority(pair[1]), pair[0]),
        )
        gpu_stats = _extract_gpu_stats_from_node(ranked_gpus[0][1])

    battery_stats: Optional[LhmBatteryStats] = None
    if battery_nodes:
        battery_stats = _extract_battery_stats_from_node(battery_nodes[0])

    return LhmHardwareStats(
        cpu=cpu_stats,
        gpu=gpu_stats,
        battery=battery_stats,
    )


def _is_primary_cpu_temp_name(text_low: str, in_cpu_branch: bool) -> bool:
    if text_low in {"cpu package", "core (tctl/tdie)", "tctl/tdie"}:
        return True
    if "cpu package" in text_low or "tctl/tdie" in text_low:
        return True
    if in_cpu_branch and text_low == "package":
        return True
    return False


def extract_lhm_cpu_temperature(data: Any) -> Optional[float]:
    """Recursively search LibreHardwareMonitor data.json tree for CPU temperature (°C).

    Priority:
      0. Primary CPU package/die sensor ('CPU Package', 'Core (Tctl/Tdie)') under CPU branch
      1. Primary CPU package/die sensor anywhere in the tree
      2. First valid CPU core/package temperature sensor under CPU branch
      3. Fallback CPU-labeled temperature sensor outside CPU branch (e.g. motherboard CPU sensor)
    """
    candidates: dict[int, list[float]] = {0: [], 1: [], 2: [], 3: []}

    def _walk(node: Any, in_cpu_branch: bool, in_temp_group: bool) -> None:
        if isinstance(node, list):
            for item in node:
                _walk(item, in_cpu_branch, in_temp_group)
            return
        if not isinstance(node, dict):
            return

        text = str(node.get("Text") or "").strip()
        text_low = text.lower()
        image_url = str(node.get("ImageURL") or "").strip().lower()
        sensor_id = str(node.get("SensorId") or "").strip().lower()
        node_type = str(node.get("Type") or "").strip().lower()
        children = node.get("Children")
        has_children = isinstance(children, list) and len(children) > 0

        next_cpu = in_cpu_branch
        if "cpu.png" in image_url or sensor_id.startswith(("/intelcpu/", "/amdcpu/", "/cpu/")):
            next_cpu = True
        elif any(hint in image_url for hint in _NON_CPU_HW_HINTS):
            next_cpu = False
        elif has_children and not any(hint in text_low for hint in _NON_CPU_HW_HINTS):
            if any(hint in text_low for hint in _CPU_HW_TEXT_HINTS):
                next_cpu = True

        next_temp = (
            in_temp_group
            or "temperature.png" in image_url
            or text_low in {"temperatures", "temperature", "온도"}
            or node_type == "temperature"
            or "/temperature/" in sensor_id
        )

        raw_value = node.get("Value")
        if raw_value is not None and str(raw_value).strip() != "":
            if "tjmax" not in text_low:
                raw_str = str(raw_value).lower()
                has_temp_unit = any(u in raw_str for u in ("°c", "℃", "°f", "℉"))
                is_temp_leaf = next_temp or has_temp_unit
                if is_temp_leaf:
                    temp_val = parse_temperature_value(raw_value, allow_unitless=next_temp)
                    if temp_val is not None:
                        if _is_primary_cpu_temp_name(text_low, next_cpu):
                            candidates[0 if next_cpu else 1].append(temp_val)
                        elif next_cpu:
                            candidates[2].append(temp_val)
                        elif "cpu" in text_low and not any(
                            excl in text_low for excl in _CPU_FALLBACK_EXCLUDE_HINTS
                        ):
                            candidates[3].append(temp_val)

        if has_children:
            for child in children:
                _walk(child, next_cpu, next_temp)

    _walk(data, False, False)
    for tier in (0, 1, 2, 3):
        if candidates[tier]:
            return candidates[tier][0]
    return None


def _fetch_lhm_json_sync(lhm_url: str, timeout_sec: float) -> Any:
    """Fetch and decode LibreHardwareMonitor JSON synchronously (run in worker thread)."""
    req = urllib.request.Request(
        lhm_url,
        headers={"Accept": "application/json", "User-Agent": "vibe-bot"},
    )
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        raw = resp.read()
    return json.loads(raw.decode("utf-8", errors="replace"))


async def get_lhm_hardware_stats(
    lhm_url: str = DEFAULT_LHM_URL,
    *,
    timeout_sec: float = DEFAULT_LHM_TIMEOUT_SEC,
) -> Optional[LhmHardwareStats]:
    """Query LibreHardwareMonitor Remote Web Server for CPU, GPU, and Battery stats.

    Returns None on connection, timeout, HTTP, or JSON parsing errors.
    """
    url = (lhm_url or "").strip()
    if not url:
        return None
    try:
        payload = await asyncio.to_thread(_fetch_lhm_json_sync, url, timeout_sec)
        if not isinstance(payload, (dict, list)):
            return None
        return extract_lhm_hardware_stats(payload)
    except Exception:
        return None


async def get_cpu_temperature(
    lhm_url: str = DEFAULT_LHM_URL,
    *,
    timeout_sec: float = DEFAULT_LHM_TIMEOUT_SEC,
) -> Optional[float]:
    """Query LibreHardwareMonitor Remote Web Server for CPU temperature (°C).

    Gracefully returns None on any connection, timeout, HTTP, or parsing error.
    """
    url = (lhm_url or "").strip()
    if not url:
        return None
    try:
        payload = await asyncio.to_thread(_fetch_lhm_json_sync, url, timeout_sec)
        return extract_lhm_cpu_temperature(payload)
    except Exception:
        return None


async def get_active_power_scheme() -> tuple[Optional[PowerScheme], str]:
    """Return the currently active Windows power scheme and any error message."""
    rc, stdout, stderr = await _run_powercfg("/getactivescheme")
    if rc != 0:
        return None, stderr or stdout or f"powercfg /getactivescheme 실패 (exit={rc})"
    scheme = parse_active_power_scheme(stdout)
    if scheme is None:
        return None, "활성 전원 모드를 파싱할 수 없습니다."
    return scheme, ""


async def get_pc_status(
    *,
    cpu_interval_sec: float = CPU_SAMPLE_INTERVAL_SEC,
    lhm_url: str = DEFAULT_LHM_URL,
    lhm_timeout_sec: float = DEFAULT_LHM_TIMEOUT_SEC,
) -> PCStatus:
    """Collect CPU usage, memory usage, LHM hardware details, battery, and active power scheme."""
    resource_task = asyncio.to_thread(_read_cpu_and_memory_sync, cpu_interval_sec)
    power_task = get_active_power_scheme()
    lhm_task = get_lhm_hardware_stats(lhm_url, timeout_sec=lhm_timeout_sec)
    battery_task = asyncio.to_thread(_read_battery_sync)

    cpu_pct: Optional[float] = None
    mem_pct: Optional[float] = None
    mem_used_gb: Optional[float] = None
    mem_total_gb: Optional[float] = None
    resource_error = ""

    resource_res, power_res, lhm_res, battery_res = await asyncio.gather(
        resource_task, power_task, lhm_task, battery_task, return_exceptions=True
    )

    if isinstance(resource_res, BaseException):
        resource_error = str(resource_res)
    else:
        cpu_pct, mem_pct, mem_used_gb, mem_total_gb = resource_res

    active_scheme: Optional[PowerScheme] = None
    power_error = ""
    if isinstance(power_res, BaseException):
        power_error = str(power_res)
    else:
        active_scheme, power_error = power_res

    lhm_stats: Optional[LhmHardwareStats] = (
        None if isinstance(lhm_res, BaseException) else lhm_res
    )
    cpu_temp: Optional[float] = (
        lhm_stats.cpu.temp_c if (lhm_stats is not None and lhm_stats.cpu is not None) else None
    )
    battery: Optional[BatteryStatus] = None if isinstance(battery_res, BaseException) else battery_res

    return PCStatus(
        cpu_percent=cpu_pct,
        memory_percent=mem_pct,
        memory_used_gb=mem_used_gb,
        memory_total_gb=mem_total_gb,
        active_power_scheme=active_scheme,
        cpu_temp=cpu_temp,
        battery=battery,
        lhm_stats=lhm_stats,
        power_error=power_error,
        error=resource_error,
    )


async def get_power_schemes() -> tuple[list[PowerScheme], str]:
    """Read all available Windows power schemes dynamically via `powercfg /list`."""
    rc, stdout, stderr = await _run_powercfg("/list")
    if rc != 0:
        return [], stderr or stdout or f"powercfg /list 실패 (exit={rc})"
    schemes = parse_power_schemes(stdout)
    if not schemes:
        return [], "사용 가능한 전원 관리 옵션을 찾지 못했습니다."
    return schemes, ""


async def set_power_scheme(guid: str) -> PowerChangeResult:
    """Activate the specified Windows power scheme GUID via `powercfg /setactive <GUID>`."""
    clean_guid = (guid or "").strip().lower()
    if not is_valid_guid(clean_guid):
        return PowerChangeResult(
            success=False,
            message=f"유효하지 않은 전원 모드 GUID입니다: {guid}",
            guid=clean_guid,
        )

    rc, stdout, stderr = await _run_powercfg("/setactive", clean_guid)
    detail = "\n".join(part for part in (stdout, stderr) if part).strip()
    if rc != 0:
        lower_detail = detail.lower()
        if (
            "access" in lower_detail
            or "denied" in lower_detail
            or "0x80070005" in lower_detail
            or "액세스" in detail
            or "거부" in detail
            or "권한" in detail
        ):
            msg = (
                "전원 모드 변경 권한이 거부되었습니다. "
                "봇을 관리자 권한으로 실행하거나 Windows 전원 정책 권한을 확인해 주세요."
            )
        else:
            msg = f"전원 모드 변경에 실패했습니다 (exit={rc})."
        return PowerChangeResult(
            success=False,
            message=msg,
            guid=clean_guid,
            detail=detail,
        )

    active, _ = await get_active_power_scheme()
    scheme_name = active.name if (active and active.guid == clean_guid) else ""
    display_name = scheme_name or clean_guid
    return PowerChangeResult(
        success=True,
        message=f"전원 모드를 '{display_name}'(으)로 변경했습니다.",
        guid=clean_guid,
        scheme_name=scheme_name,
        detail=detail,
    )
