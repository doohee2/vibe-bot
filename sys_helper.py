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
    r"^\s*(?P<num>[+-]?\d+(?:[.,]\d+)?)\s*(?P<unit>(?:°\s*[cCfF]|[℃℉]|[cCfF]))?\s*$"
)

POWERCFG_TIMEOUT_SEC = 15.0
CPU_SAMPLE_INTERVAL_SEC = 0.3
DEFAULT_LHM_URL = "http://localhost:8085/data.json"
DEFAULT_LHM_TIMEOUT_SEC = 2.0

_NON_CPU_HW_HINTS = (
    "nvidia",
    "geforce",
    "radeon",
    "gpu",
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
_CPU_FALLBACK_EXCLUDE_HINTS = ("gpu", "vrm", "fan", "pump", "voltage", "power", "clock", "load")


@dataclass(frozen=True)
class PowerScheme:
    """Represents a Windows power scheme entry from powercfg."""

    guid: str
    name: str
    is_active: bool = False


@dataclass(frozen=True)
class PCStatus:
    """Snapshot of local PC resource usage and active Windows power scheme."""

    cpu_percent: Optional[float] = None
    memory_percent: Optional[float] = None
    memory_used_gb: Optional[float] = None
    memory_total_gb: Optional[float] = None
    active_power_scheme: Optional[PowerScheme] = None
    cpu_temp: Optional[float] = None  # 2단계 확장 대비 (외부 센서 CPU 온도, °C)
    power_error: str = ""
    error: str = ""

    def format_lines(self) -> list[str]:
        """Format status lines for plain-text or HTML-escaped display."""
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
            lines.append("- CPU 온도: 확인 불가 (LHM 미연결)")

        if self.active_power_scheme is not None:
            lines.append(f"- 현재 전원 모드: {self.active_power_scheme.name}")
        elif self.power_error:
            lines.append(f"- 현재 전원 모드: 조회 실패 ({self.power_error})")
        else:
            lines.append("- 현재 전원 모드: 알 수 없음")
        return lines

    def format_text(self) -> str:
        return "\n".join(self.format_lines())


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
    try:
        num = float(match.group("num").replace(",", "."))
    except ValueError:
        return None
    if unit in {"°f", "℉", "f"}:
        num = (num - 32.0) * 5.0 / 9.0
    if not (-50.0 <= num <= 200.0):
        return None
    return round(num, 2)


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
    """Collect CPU usage, memory usage, LHM CPU temperature, and active power scheme."""
    resource_task = asyncio.to_thread(_read_cpu_and_memory_sync, cpu_interval_sec)
    power_task = get_active_power_scheme()
    temp_task = get_cpu_temperature(lhm_url, timeout_sec=lhm_timeout_sec)

    cpu_pct: Optional[float] = None
    mem_pct: Optional[float] = None
    mem_used_gb: Optional[float] = None
    mem_total_gb: Optional[float] = None
    resource_error = ""

    resource_res, power_res, temp_res = await asyncio.gather(
        resource_task, power_task, temp_task, return_exceptions=True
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

    cpu_temp: Optional[float] = None if isinstance(temp_res, BaseException) else temp_res

    return PCStatus(
        cpu_percent=cpu_pct,
        memory_percent=mem_pct,
        memory_used_gb=mem_used_gb,
        memory_total_gb=mem_total_gb,
        active_power_scheme=active_scheme,
        cpu_temp=cpu_temp,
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
