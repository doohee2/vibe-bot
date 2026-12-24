"""Configuration, project registry, persistent state, and shared project locks."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from dataclasses import dataclass, replace
from pathlib import Path, PureWindowsPath
from typing import Callable, Iterable

from dotenv import dotenv_values, load_dotenv

ALIAS_RE = re.compile(r"^[A-Za-z0-9_-]{1,24}$")
ALLOWED_AGY_MODES = {"auto", "accept-edits", "plan", "default", ""}
ALLOWED_AGY_EFFORTS = {"", "none", "low", "medium", "high", "xhigh", "max"}
MAX_ALIAS_LEN = 24
RECENT_PROJECTS_LIMIT = 3
MAX_STORED_RECENT_ALIASES = 10

RUNTIME_SETTING_SPECS: list[tuple[str, str]] = [
    ("agy_mode", "AGY_MODE"),
    ("agy_model", "AGY_MODEL"),
    ("agy_effort", "AGY_EFFORT"),
    ("agy_sandbox", "AGY_SANDBOX"),
    ("agy_skip_permissions", "AGY_SKIP_PERMISSIONS"),
    ("default_timeout_sec", "DEFAULT_TIMEOUT_SEC"),
    ("progress_notify_sec", "PROGRESS_NOTIFY_SEC"),
    ("auto_reload", "AUTO_RELOAD"),
    ("notify_lifecycle", "NOTIFY_LIFECYCLE"),
]

RUNTIME_SETTING_ALIASES: dict[str, tuple[str, str]] = {
    "agy_mode": ("agy_mode", "AGY_MODE"),
    "mode": ("agy_mode", "AGY_MODE"),
    "agy_model": ("agy_model", "AGY_MODEL"),
    "model": ("agy_model", "AGY_MODEL"),
    "agy_effort": ("agy_effort", "AGY_EFFORT"),
    "effort": ("agy_effort", "AGY_EFFORT"),
    "agy_sandbox": ("agy_sandbox", "AGY_SANDBOX"),
    "sandbox": ("agy_sandbox", "AGY_SANDBOX"),
    "agy_skip_permissions": ("agy_skip_permissions", "AGY_SKIP_PERMISSIONS"),
    "skip_permissions": ("agy_skip_permissions", "AGY_SKIP_PERMISSIONS"),
    "skip": ("agy_skip_permissions", "AGY_SKIP_PERMISSIONS"),
    "default_timeout_sec": ("default_timeout_sec", "DEFAULT_TIMEOUT_SEC"),
    "timeout": ("default_timeout_sec", "DEFAULT_TIMEOUT_SEC"),
    "progress_notify_sec": ("progress_notify_sec", "PROGRESS_NOTIFY_SEC"),
    "progress": ("progress_notify_sec", "PROGRESS_NOTIFY_SEC"),
    "auto_reload": ("auto_reload", "AUTO_RELOAD"),
    "reload": ("auto_reload", "AUTO_RELOAD"),
    "notify_lifecycle": ("notify_lifecycle", "NOTIFY_LIFECYCLE"),
    "notify": ("notify_lifecycle", "NOTIFY_LIFECYCLE"),
}

READ_ONLY_SETTINGS: set[str] = {
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_ALLOWED_CHAT_ID",
    "AGY_PATH",
    "LOG_DIR",
    "RUN_IN_BACKGROUND",
    "WORKSPACE_ROOT",
    "AUTO_RELOAD_INTERVAL_SEC",
    "LHM_URL",
    "LHM_TIMEOUT_SEC",
}


class ProjectBusyError(RuntimeError):
    """Raised when a project already has an active agy run or mutating git operation."""


def normalize_lock_key(path: str | Path) -> str:
    """Return a canonical case-insensitive lock key for a project path."""
    return str(Path(path).resolve()).lower()


class ProjectLockManager:
    """Shared asyncio.Lock registry used by both agy_runner and git_helper."""

    def __init__(self) -> None:
        self._locks: dict[str, asyncio.Lock] = {}

    def get_lock(self, path: str | Path) -> asyncio.Lock:
        key = normalize_lock_key(path)
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    def is_busy(self, path: str | Path) -> bool:
        key = normalize_lock_key(path)
        lock = self._locks.get(key)
        return lock.locked() if lock is not None else False

    def any_busy(self) -> bool:
        return any(lock.locked() for lock in self._locks.values())


def _parse_bool(raw: str | None, default: bool = False) -> bool:
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on", "y"}


def _parse_int(raw: str | None, default: int, *, min_value: int | None = None, name: str = "") -> int:
    if raw is None or raw.strip() == "":
        value = default
    else:
        try:
            value = int(raw.strip())
        except ValueError as exc:
            raise ValueError(f"환경 변수 {name or '값'}은(는) 정수여야 합니다: {raw!r}") from exc
    if min_value is not None and value < min_value:
        raise ValueError(f"환경 변수 {name or '값'}은(는) {min_value} 이상이어야 합니다: {value}")
    return value


def _parse_float(
    raw: str | None, default: float, *, min_value: float | None = None, name: str = ""
) -> float:
    if raw is None or raw.strip() == "":
        value = default
    else:
        try:
            value = float(raw.strip())
        except ValueError as exc:
            raise ValueError(f"환경 변수 {name or '값'}은(는) 숫자여야 합니다: {raw!r}") from exc
    if min_value is not None and value < min_value:
        raise ValueError(f"환경 변수 {name or '값'}은(는) {min_value} 이상이어야 합니다: {value}")
    return value


def _atomic_write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_path, path)


@dataclass(frozen=True)
class AppConfig:
    base_dir: Path
    telegram_bot_token: str
    allowed_chat_id: int
    agy_path: str = "agy"
    agy_mode: str = "auto"
    agy_model: str = ""
    agy_effort: str = ""
    agy_sandbox: bool = False
    agy_skip_permissions: bool = False
    workspace_root: str = ""
    default_timeout_sec: int = 300
    progress_notify_sec: int = 60
    log_dir: Path = Path("logs")
    run_in_background: bool = False
    auto_reload: bool = True
    auto_reload_interval_sec: int = 3
    notify_lifecycle: bool = True
    lhm_url: str = "http://localhost:8085/data.json"
    lhm_timeout_sec: float = 2.0

    @property
    def projects_file(self) -> Path:
        return self.base_dir / "projects.json"

    @property
    def state_file(self) -> Path:
        return self.base_dir / "state.json"

    @property
    def lock_file(self) -> Path:
        return self.base_dir / "vibe-bot.lock"

    @property
    def stop_file(self) -> Path:
        return self.base_dir / "vibe-bot.stop"

    def effective_agy_mode_label(self) -> str:
        if not self.agy_mode or self.agy_mode == "default":
            return "default (--mode 생략)"
        return self.agy_mode

    def safe_summary(self) -> str:
        """Format active settings for /config without ever revealing the bot token."""
        lines = [
            "[현재 적용 설정]",
            f"- AGY_PATH: {self.agy_path}",
            f"- AGY_MODE: {self.effective_agy_mode_label()}",
            f"- AGY_MODEL: {self.agy_model or '(기본 모델)'}",
            f"- AGY_EFFORT: {self.agy_effort or '(기본값)'}",
            f"- AGY_SANDBOX: {'true' if self.agy_sandbox else 'false'}",
            f"- AGY_SKIP_PERMISSIONS: {'true' if self.agy_skip_permissions else 'false'}",
            f"- WORKSPACE_ROOT: {self.workspace_root or '(미설정)'}",
            f"- DEFAULT_TIMEOUT_SEC: {self.default_timeout_sec}",
            f"- PROGRESS_NOTIFY_SEC: {self.progress_notify_sec}",
            f"- LOG_DIR: {self.log_dir}",
            f"- RUN_IN_BACKGROUND: {'true' if self.run_in_background else 'false'}",
            f"- AUTO_RELOAD: {'true' if self.auto_reload else 'false'}",
            f"- AUTO_RELOAD_INTERVAL_SEC: {self.auto_reload_interval_sec}",
            f"- NOTIFY_LIFECYCLE: {'true' if self.notify_lifecycle else 'false'}",
            f"- LHM_URL: {self.lhm_url}",
            f"- LHM_TIMEOUT_SEC: {self.lhm_timeout_sec}",
            "",
            "옵션 변경은 .env 수정 시 자동 재시작(또는 수동 재시작)으로 반영됩니다.",
        ]
        return "\n".join(lines)


def _build_config_from_mapping(
    resolved_base: Path,
    get_val: Callable[[str, str | None], str | None],
) -> AppConfig:
    token = (get_val("TELEGRAM_BOT_TOKEN", "") or "").strip()
    if not token:
        raise ValueError("필수 환경 변수 TELEGRAM_BOT_TOKEN 이 설정되지 않았습니다.")

    allowed_raw = (get_val("TELEGRAM_ALLOWED_CHAT_ID", "") or "").strip()
    if not allowed_raw:
        raise ValueError("필수 환경 변수 TELEGRAM_ALLOWED_CHAT_ID 가 설정되지 않았습니다.")
    try:
        allowed_chat_id = int(allowed_raw)
    except ValueError as exc:
        raise ValueError(
            f"TELEGRAM_ALLOWED_CHAT_ID 는 숫자여야 합니다: {allowed_raw!r}"
        ) from exc

    agy_path = (get_val("AGY_PATH", "") or "").strip() or "agy"
    agy_mode = (get_val("AGY_MODE", "auto") or "").strip().lower()
    if agy_mode not in ALLOWED_AGY_MODES:
        allowed_str = ", ".join(sorted(m for m in ALLOWED_AGY_MODES if m))
        raise ValueError(
            f"AGY_MODE 값이 올바르지 않습니다: {agy_mode!r} (허용: {allowed_str} 또는 빈 값)"
        )

    agy_model = (get_val("AGY_MODEL", "") or "").strip()
    agy_effort = (get_val("AGY_EFFORT", "") or "").strip()
    agy_sandbox = _parse_bool(get_val("AGY_SANDBOX", None), default=False)
    agy_skip_permissions = _parse_bool(get_val("AGY_SKIP_PERMISSIONS", None), default=False)
    workspace_root = (get_val("WORKSPACE_ROOT", "") or "").strip()
    default_timeout_sec = _parse_int(
        get_val("DEFAULT_TIMEOUT_SEC", None),
        300,
        min_value=10,
        name="DEFAULT_TIMEOUT_SEC",
    )
    progress_notify_sec = _parse_int(
        get_val("PROGRESS_NOTIFY_SEC", None),
        60,
        min_value=0,
        name="PROGRESS_NOTIFY_SEC",
    )

    log_dir_raw = (get_val("LOG_DIR", "logs") or "").strip() or "logs"
    log_dir = Path(log_dir_raw)
    if not log_dir.is_absolute():
        log_dir = resolved_base / log_dir

    run_in_background = _parse_bool(get_val("RUN_IN_BACKGROUND", None), default=False)
    auto_reload = _parse_bool(get_val("AUTO_RELOAD", None), default=True)
    auto_reload_interval_sec = _parse_int(
        get_val("AUTO_RELOAD_INTERVAL_SEC", None),
        3,
        min_value=1,
        name="AUTO_RELOAD_INTERVAL_SEC",
    )
    notify_lifecycle = _parse_bool(get_val("NOTIFY_LIFECYCLE", None), default=True)
    lhm_url = (get_val("LHM_URL", "") or "").strip() or "http://localhost:8085/data.json"
    if not (lhm_url.startswith("http://") or lhm_url.startswith("https://")):
        raise ValueError(
            f"환경 변수 LHM_URL 은 http:// 또는 https:// 로 시작해야 합니다: {lhm_url!r}"
        )
    lhm_timeout_sec = _parse_float(
        get_val("LHM_TIMEOUT_SEC", None),
        2.0,
        min_value=0.1,
        name="LHM_TIMEOUT_SEC",
    )

    return AppConfig(
        base_dir=resolved_base,
        telegram_bot_token=token,
        allowed_chat_id=allowed_chat_id,
        agy_path=agy_path,
        agy_mode=agy_mode,
        agy_model=agy_model,
        agy_effort=agy_effort,
        agy_sandbox=agy_sandbox,
        agy_skip_permissions=agy_skip_permissions,
        workspace_root=workspace_root,
        default_timeout_sec=default_timeout_sec,
        progress_notify_sec=progress_notify_sec,
        log_dir=log_dir,
        run_in_background=run_in_background,
        auto_reload=auto_reload,
        auto_reload_interval_sec=auto_reload_interval_sec,
        notify_lifecycle=notify_lifecycle,
        lhm_url=lhm_url,
        lhm_timeout_sec=lhm_timeout_sec,
    )


def load_config(base_dir: Path | None = None, env_path: Path | None = None) -> AppConfig:
    """Load and validate application configuration from .env and environment."""
    resolved_base = (base_dir or Path(__file__).resolve().parent).resolve()
    target_env = env_path if env_path is not None else (resolved_base / ".env")
    if target_env.exists():
        load_dotenv(dotenv_path=target_env, override=False)
    return _build_config_from_mapping(resolved_base, os.getenv)


def validate_env_file(base_dir: Path, env_path: Path) -> AppConfig:
    """Validate an edited .env file without mutating os.environ (.env overrides stale env)."""
    resolved_base = base_dir.resolve()
    merged: dict[str, str | None] = dict(os.environ)
    if env_path.exists():
        file_values = dotenv_values(dotenv_path=env_path)
        for key, value in file_values.items():
            merged[key] = value
    return _build_config_from_mapping(
        resolved_base,
        lambda key, default=None: merged.get(key, default),
    )


def _parse_strict_bool(raw: str, name: str) -> bool:
    low = (raw or "").strip().lower()
    if low in {"1", "true", "yes", "on", "y"}:
        return True
    if low in {"0", "false", "no", "off", "n"}:
        return False
    raise ValueError(f"{name} 값은 true 또는 false 여야 합니다: {raw!r}")


def resolve_runtime_setting_key(raw_key: str) -> tuple[str, str]:
    """Map env var name or short alias to (AppConfig field_name, ENV_KEY)."""
    cleaned = (raw_key or "").strip()
    if not cleaned:
        raise ValueError("변경할 설정 항목을 입력하세요.")
    upper = cleaned.upper()
    if upper in READ_ONLY_SETTINGS:
        raise ValueError(
            f"{upper} 항목은 보안/기동 구조상 실행 중 변경할 수 없습니다. .env 수정 후 재시작하세요."
        )
    spec = RUNTIME_SETTING_ALIASES.get(cleaned.lower())
    if spec is None:
        supported = "mode, model, effort, sandbox, skip, timeout, progress, reload, notify"
        raise ValueError(
            f"지원하지 않는 설정 항목입니다: {raw_key}\n사용 가능 항목: {supported}"
        )
    return spec


def parse_runtime_setting_value(field_name: str, raw_value: str) -> object:
    """Validate and convert a runtime override value for the given AppConfig field."""
    cleaned = (raw_value or "").strip()
    if field_name == "agy_mode":
        val = "default" if cleaned == "-" else cleaned.lower()
        if val not in ALLOWED_AGY_MODES:
            allowed_str = ", ".join(sorted(m for m in ALLOWED_AGY_MODES if m))
            raise ValueError(f"AGY_MODE 값이 올바르지 않습니다: {cleaned!r} (허용: {allowed_str})")
        return val
    if field_name == "agy_model":
        if cleaned == "-":
            return ""
        if not cleaned or any(ch.isspace() for ch in cleaned) or len(cleaned) > 100:
            raise ValueError("모델명은 공백 없이 100자 이내여야 합니다. (기본 모델 복원: -)")
        return cleaned
    if field_name == "agy_effort":
        val = "" if cleaned == "-" else cleaned.lower()
        if val not in ALLOWED_AGY_EFFORTS:
            allowed_str = ", ".join(sorted(e for e in ALLOWED_AGY_EFFORTS if e))
            raise ValueError(
                f"AGY_EFFORT 값이 올바르지 않습니다: {cleaned!r} (허용: {allowed_str} 또는 -)"
            )
        return val
    if field_name in {"agy_sandbox", "agy_skip_permissions", "auto_reload", "notify_lifecycle"}:
        return _parse_strict_bool(cleaned, field_name.upper())
    if field_name == "default_timeout_sec":
        return _parse_int(cleaned, 300, min_value=10, name="DEFAULT_TIMEOUT_SEC")
    if field_name == "progress_notify_sec":
        return _parse_int(cleaned, 60, min_value=0, name="PROGRESS_NOTIFY_SEC")
    raise ValueError(f"알 수 없는 설정 필드입니다: {field_name}")


def format_setting_value(field_name: str, value: object) -> str:
    if field_name == "agy_mode":
        s = str(value or "")
        return "default (--mode 생략)" if (not s or s == "default") else s
    if field_name == "agy_model":
        return str(value) if value else "(기본 모델)"
    if field_name == "agy_effort":
        return str(value) if value else "(기본값)"
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def parse_set_command_args(raw_text: str) -> tuple[str, str | None]:
    """Parse '/set <key> <value>', '/set reset', or '/set reset <key>'."""
    text = (raw_text or "").strip()
    if text.startswith("/set"):
        parts = text.split(None, 1)
        if len(parts) < 2:
            raise ValueError("사용법: /set <항목> <값> 또는 /set reset [항목]")
        text = parts[1].strip()

    tokens = text.split(None, 1)
    first = tokens[0].strip()
    if first.lower() == "reset":
        if len(tokens) == 1:
            return "reset", None
        return "reset", tokens[1].strip()
    if len(tokens) < 2:
        raise ValueError("사용법: /set <항목> <값> 또는 /set reset [항목]")
    return first, tokens[1].strip()


class RuntimeConfigManager:
    """In-memory runtime overrides on top of base .env config (never writes .env)."""

    def __init__(self, base_config: AppConfig) -> None:
        self.base_config = base_config
        self._current: AppConfig = base_config

    @property
    def current(self) -> AppConfig:
        return self._current

    def get_overrides(self) -> dict[str, tuple[object, object]]:
        overrides: dict[str, tuple[object, object]] = {}
        for field_name, env_key in RUNTIME_SETTING_SPECS:
            cur_val = getattr(self._current, field_name)
            base_val = getattr(self.base_config, field_name)
            if cur_val != base_val:
                overrides[env_key] = (cur_val, base_val)
        return overrides

    def set_value(self, raw_key: str, raw_value: str) -> tuple[str, object, object]:
        field_name, env_key = resolve_runtime_setting_key(raw_key)
        parsed = parse_runtime_setting_value(field_name, raw_value)
        old_val = getattr(self._current, field_name)
        self._current = replace(self._current, **{field_name: parsed})
        return env_key, old_val, parsed

    def reset(self, raw_key: str | None = None) -> list[str]:
        changed: list[str] = []
        if raw_key is not None and raw_key.strip():
            field_name, env_key = resolve_runtime_setting_key(raw_key)
            base_val = getattr(self.base_config, field_name)
            if getattr(self._current, field_name) != base_val:
                changed.append(env_key)
            self._current = replace(self._current, **{field_name: base_val})
            return changed

        updates: dict[str, object] = {}
        for field_name, env_key in RUNTIME_SETTING_SPECS:
            base_val = getattr(self.base_config, field_name)
            if getattr(self._current, field_name) != base_val:
                changed.append(env_key)
                updates[field_name] = base_val
        if updates:
            self._current = replace(self._current, **updates)
        return changed

    def safe_summary(self) -> str:
        """Format active settings highlighting temporary in-memory overrides."""
        cur = self._current
        base = self.base_config

        def _line(env_key: str, field_name: str) -> str:
            cur_str = format_setting_value(field_name, getattr(cur, field_name))
            if getattr(cur, field_name) != getattr(base, field_name):
                base_str = format_setting_value(field_name, getattr(base, field_name))
                return f"- {env_key}: {cur_str} (임시 변경 / .env: {base_str})"
            return f"- {env_key}: {cur_str}"

        lines = [
            "[현재 적용 설정]",
            f"- AGY_PATH: {cur.agy_path}",
            _line("AGY_MODE", "agy_mode"),
            _line("AGY_MODEL", "agy_model"),
            _line("AGY_EFFORT", "agy_effort"),
            _line("AGY_SANDBOX", "agy_sandbox"),
            _line("AGY_SKIP_PERMISSIONS", "agy_skip_permissions"),
            f"- WORKSPACE_ROOT: {cur.workspace_root or '(미설정)'}",
            _line("DEFAULT_TIMEOUT_SEC", "default_timeout_sec"),
            _line("PROGRESS_NOTIFY_SEC", "progress_notify_sec"),
            f"- LOG_DIR: {cur.log_dir}",
            f"- RUN_IN_BACKGROUND: {'true' if cur.run_in_background else 'false'}",
            _line("AUTO_RELOAD", "auto_reload"),
            f"- AUTO_RELOAD_INTERVAL_SEC: {cur.auto_reload_interval_sec}",
            _line("NOTIFY_LIFECYCLE", "notify_lifecycle"),
            f"- LHM_URL: {cur.lhm_url}",
            f"- LHM_TIMEOUT_SEC: {cur.lhm_timeout_sec}",
            "",
            "실행 중 /set 명령이나 아래 버튼으로 임시 변경할 수 있으며, "
            "재시작 시 .env 원본 값으로 자동 복원됩니다.",
        ]
        return "\n".join(lines)


@dataclass(frozen=True)
class ProjectEntry:
    alias: str
    name: str
    path: str
    title: str = ""

    @property
    def folder_name(self) -> str:
        if "\\" in self.path:
            return PureWindowsPath(self.path).name or self.name or self.alias
        return Path(self.path).name or self.name or self.alias

    @property
    def short_title(self) -> str:
        return self.title or self.folder_name

    @property
    def display_label(self) -> str:
        if self.title:
            return f"{self.title} ({self.folder_name})"
        return self.folder_name

    def to_dict(self) -> dict[str, str]:
        return {
            "alias": self.alias,
            "name": self.name,
            "path": self.path,
            "title": self.title,
        }


def validate_alias(alias: str) -> str:
    """Validate project alias: ASCII letters, digits, hyphen, underscore; 1..24 chars."""
    cleaned = alias.strip()
    if not ALIAS_RE.match(cleaned):
        raise ValueError(
            "ID는 영문, 숫자, 하이픈(-), 밑줄(_)만 사용할 수 있으며 1~24자여야 합니다."
        )
    return cleaned


def normalize_alias(raw_name: str, existing_aliases: Iterable[str] = ()) -> str:
    """Convert any folder name (including Korean/spaces) into a unique valid alias."""
    existing = {a.lower() for a in existing_aliases}
    ascii_part = re.sub(r"[^A-Za-z0-9_-]+", "-", raw_name).strip("-_").lower()
    if not ascii_part:
        digest = hashlib.sha1(raw_name.encode("utf-8")).hexdigest()[:8]
        ascii_part = f"proj-{digest}"
    base = ascii_part[:MAX_ALIAS_LEN].rstrip("-_") or "proj"

    candidate = base
    counter = 2
    while candidate.lower() in existing:
        suffix = f"-{counter}"
        candidate = f"{base[: MAX_ALIAS_LEN - len(suffix)].rstrip('-_')}{suffix}"
        counter += 1
    return candidate


def strip_wrapping_quotes(raw: str) -> str:
    cleaned = raw.strip()
    while len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in {'"', "'"}:
        cleaned = cleaned[1:-1].strip()
    return cleaned


MAX_TITLE_LEN = 30


def clean_title(raw: str, *, strict: bool = False) -> str:
    """Normalize short project title (alias); '-' clears it. Max 30 chars."""
    cleaned = re.sub(r"\s+", " ", (raw or "")).strip()
    if cleaned == "-":
        return ""
    if len(cleaned) > MAX_TITLE_LEN:
        if strict:
            raise ValueError(
                f"별칭은 {MAX_TITLE_LEN}자 이내로 입력해 주세요. (현재 {len(cleaned)}자)"
            )
        return cleaned[:MAX_TITLE_LEN].rstrip()
    return cleaned


def parse_add_command_with_title(raw_text: str) -> tuple[str, str, str]:
    """Parse '/add <id> <folder path> [| <title>]'."""
    text = raw_text.strip()
    if text.startswith("/add"):
        # Remove leading command token (/add or /add@botname)
        parts = text.split(None, 1)
        if len(parts) < 2:
            raise ValueError("사용법: /add <ID> <폴더경로> [| 별칭]")
        text = parts[1].strip()

    tokens = text.split(None, 1)
    if len(tokens) < 2:
        raise ValueError("사용법: /add <ID> <폴더경로> [| 별칭]")

    alias = validate_alias(tokens[0])
    remainder = tokens[1].strip()
    if "|" in remainder:
        path_part, title_part = remainder.split("|", 1)
        raw_path = strip_wrapping_quotes(path_part)
        title = clean_title(title_part, strict=True)
    else:
        raw_path = strip_wrapping_quotes(remainder)
        title = ""
    if not raw_path:
        raise ValueError("폴더 경로가 비어 있습니다.")
    return alias, raw_path, title


def parse_add_command_with_desc(raw_text: str) -> tuple[str, str, str]:
    """Backward-compatible alias for parse_add_command_with_title."""
    return parse_add_command_with_title(raw_text)


def parse_add_command_args(raw_text: str) -> tuple[str, str]:
    """Parse '/add <id> <folder path with optional spaces and quotes>'."""
    alias, raw_path, _ = parse_add_command_with_title(raw_text)
    return alias, raw_path


def parse_title_command_args(raw_text: str) -> tuple[str, str]:
    """Parse '/title <id> <title>' or legacy '/desc <id> <title>' ('-' clears title)."""
    text = raw_text.strip()
    if text.startswith("/title") or text.startswith("/desc"):
        parts = text.split(None, 1)
        if len(parts) < 2:
            raise ValueError("사용법: /title <ID> <별칭> (30자 이내, 삭제는 - 입력)")
        text = parts[1].strip()

    tokens = text.split(None, 1)
    if len(tokens) < 2:
        raise ValueError("사용법: /title <ID> <별칭> (30자 이내, 삭제는 - 입력)")
    alias = validate_alias(tokens[0])
    title = clean_title(tokens[1], strict=True)
    return alias, title


def resolve_existing_dir(raw_path: str) -> Path:
    """Expand ~, resolve absolute path, and ensure the directory exists."""
    cleaned = strip_wrapping_quotes(raw_path)
    if not cleaned:
        raise ValueError("폴더 경로가 비어 있습니다.")
    resolved = Path(cleaned).expanduser().resolve()
    if not resolved.exists():
        raise ValueError(f"경로가 존재하지 않습니다: {resolved}")
    if not resolved.is_dir():
        raise ValueError(f"디렉터리가 아닙니다: {resolved}")
    return resolved


class ProjectStore:
    """Manages projects.json persistence and workspace folder scanning."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._projects: list[ProjectEntry] = []
        self.load()

    def load(self) -> list[ProjectEntry]:
        if not self.path.exists():
            self._projects = []
            return []
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(raw, list):
            raise ValueError("projects.json 형식은 JSON 배열이어야 합니다.")
        loaded: list[ProjectEntry] = []
        seen_aliases: set[str] = set()
        for item in raw:
            if not isinstance(item, dict):
                continue
            alias = validate_alias(str(item.get("alias", "")))
            if alias.lower() in seen_aliases:
                continue
            seen_aliases.add(alias.lower())
            proj_path = str(Path(str(item.get("path", ""))).expanduser().resolve())
            name = str(item.get("name") or Path(proj_path).name or alias)
            raw_title = item.get("title") if "title" in item else item.get("description", "")
            title = clean_title(str(raw_title or ""), strict=False)
            loaded.append(
                ProjectEntry(alias=alias, name=name, path=proj_path, title=title)
            )
        self._projects = loaded
        return list(self._projects)

    def save(self) -> None:
        _atomic_write_json(self.path, [p.to_dict() for p in self._projects])

    def list_projects(self) -> list[ProjectEntry]:
        return list(self._projects)

    def get(self, alias: str) -> ProjectEntry | None:
        target = alias.lower()
        for entry in self._projects:
            if entry.alias.lower() == target:
                return entry
        return None

    def find_by_path(self, folder_path: str | Path) -> ProjectEntry | None:
        key = normalize_lock_key(folder_path)
        for entry in self._projects:
            if normalize_lock_key(entry.path) == key:
                return entry
        return None

    def add(
        self,
        alias: str,
        raw_path: str,
        name: str | None = None,
        title: str = "",
    ) -> ProjectEntry:
        clean_alias = validate_alias(alias)
        resolved = resolve_existing_dir(raw_path)
        if self.get(clean_alias) is not None:
            raise ValueError(f"이미 등록된 ID입니다: {clean_alias}")
        existing = self.find_by_path(resolved)
        if existing is not None:
            raise ValueError(f"이미 등록된 경로입니다 (ID: {existing.alias}).")
        entry = ProjectEntry(
            alias=clean_alias,
            name=(name.strip() if name and name.strip() else resolved.name or clean_alias),
            path=str(resolved),
            title=clean_title(title, strict=True),
        )
        self._projects.append(entry)
        self.save()
        return entry

    def update_title(self, alias: str, title: str) -> ProjectEntry:
        """Update short title (max 30 chars) for an existing project ('-' clears it)."""
        target = alias.strip().lower()
        cleaned = clean_title(title, strict=True)
        for idx, entry in enumerate(self._projects):
            if entry.alias.lower() == target:
                updated = ProjectEntry(
                    alias=entry.alias,
                    name=entry.name,
                    path=entry.path,
                    title=cleaned,
                )
                self._projects[idx] = updated
                self.save()
                return updated
        raise ValueError(f"등록되지 않은 ID입니다: {alias}")

    def delete(self, alias: str) -> ProjectEntry:
        """Remove entry from projects.json only. Never deletes local folders."""
        target = alias.strip().lower()
        for idx, entry in enumerate(self._projects):
            if entry.alias.lower() == target:
                removed = self._projects.pop(idx)
                self.save()
                return removed
        raise ValueError(f"등록되지 않은 ID입니다: {alias}")

    def toggle_scanned_folder(self, folder_path: str | Path) -> tuple[bool, ProjectEntry]:
        """Register folder if unregistered, or unregister if already registered.

        Returns (is_now_registered, entry). Never deletes local folders.
        """
        resolved = resolve_existing_dir(str(folder_path))
        existing = self.find_by_path(resolved)
        if existing is not None:
            removed = self.delete(existing.alias)
            return False, removed
        alias = normalize_alias(resolved.name, [p.alias for p in self._projects])
        entry = self.add(alias=alias, raw_path=str(resolved), name=resolved.name or alias)
        return True, entry

    @staticmethod
    def scan_workspace_folders(workspace_root: str) -> list[Path]:
        """Scan 1-level subdirectories of WORKSPACE_ROOT containing .git or GEMINI.md."""
        if not workspace_root or not workspace_root.strip():
            raise ValueError("WORKSPACE_ROOT가 설정되지 않았습니다. .env 파일에서 지정하세요.")
        root = resolve_existing_dir(workspace_root)
        matches: list[Path] = []
        for child in sorted(root.iterdir(), key=lambda p: p.name.lower()):
            if not child.is_dir():
                continue
            if (child / ".git").exists() or (child / "GEMINI.md").exists():
                matches.append(child.resolve())
        return matches


def korean_sort_key(text: str) -> tuple[tuple[int, str], ...]:
    """Sort key ordering Hangul (가나다순) first, then Latin (ABC), digits, and others."""
    key: list[tuple[int, str]] = []
    for ch in (text or "").casefold():
        if "가" <= ch <= "힣" or "ㄱ" <= ch <= "ㅣ":
            key.append((0, ch))
        elif "a" <= ch <= "z":
            key.append((1, ch))
        elif "0" <= ch <= "9":
            key.append((2, ch))
        else:
            key.append((3, ch))
    return tuple(key)


def split_projects_for_display(
    projects: Iterable[ProjectEntry],
    recent_aliases: Iterable[str] = (),
    *,
    recent_limit: int = RECENT_PROJECTS_LIMIT,
) -> tuple[list[ProjectEntry], list[ProjectEntry]]:
    """Split projects into (recent up to recent_limit, remaining sorted in 가나다순 by display_label)."""
    all_projects = list(projects)
    by_alias = {p.alias.lower(): p for p in all_projects}

    recent: list[ProjectEntry] = []
    recent_keys: set[str] = set()
    limit = max(0, recent_limit)
    for raw_alias in recent_aliases:
        if len(recent) >= limit:
            break
        key = str(raw_alias).strip().lower()
        if not key or key in recent_keys:
            continue
        entry = by_alias.get(key)
        if entry is not None:
            recent.append(entry)
            recent_keys.add(key)

    others = [p for p in all_projects if p.alias.lower() not in recent_keys]
    others.sort(
        key=lambda p: (
            korean_sort_key(p.display_label),
            korean_sort_key(p.folder_name),
            p.alias.casefold(),
        )
    )
    return recent, others


def sort_projects_for_display(
    projects: Iterable[ProjectEntry],
    recent_aliases: Iterable[str] = (),
    *,
    recent_limit: int = RECENT_PROJECTS_LIMIT,
) -> list[ProjectEntry]:
    """Return recent projects (up to recent_limit) first, then remaining in 가나다순."""
    recent, others = split_projects_for_display(
        projects, recent_aliases, recent_limit=recent_limit
    )
    return recent + others


class StateStore:
    """Persists selected project alias, recent selection order, one-shot new-session flags, and last prompts."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.selected_alias: str | None = None
        self.recent_aliases: list[str] = []
        self.new_session_flags: dict[str, bool] = {}
        self.last_prompts: dict[str, str] = {}
        self.load()

    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return
        if not isinstance(raw, dict):
            return
        selected = raw.get("selected_alias")
        self.selected_alias = str(selected) if selected else None

        raw_recent = raw.get("recent_aliases")
        loaded_recent: list[str] = []
        seen: set[str] = set()
        if isinstance(raw_recent, list):
            for item in raw_recent:
                alias_str = str(item).strip()
                if alias_str and alias_str.lower() not in seen:
                    loaded_recent.append(alias_str)
                    seen.add(alias_str.lower())
        if self.selected_alias and self.selected_alias.lower() not in seen:
            loaded_recent.insert(0, self.selected_alias)
        self.recent_aliases = loaded_recent[:MAX_STORED_RECENT_ALIASES]

        flags = raw.get("new_session_flags")
        if isinstance(flags, dict):
            self.new_session_flags = {str(k): bool(v) for k, v in flags.items()}
        prompts = raw.get("last_prompts")
        if isinstance(prompts, dict):
            self.last_prompts = {str(k): str(v) for k, v in prompts.items()}

    def save(self) -> None:
        _atomic_write_json(
            self.path,
            {
                "selected_alias": self.selected_alias,
                "recent_aliases": self.recent_aliases,
                "new_session_flags": self.new_session_flags,
                "last_prompts": self.last_prompts,
            },
        )

    def set_selected(self, alias: str | None) -> None:
        self.selected_alias = alias
        if alias:
            target = alias.lower()
            self.recent_aliases = [
                alias,
                *[a for a in self.recent_aliases if a.lower() != target],
            ][:MAX_STORED_RECENT_ALIASES]
        self.save()

    def remove_recent(self, alias: str) -> None:
        target = alias.lower()
        updated = [a for a in self.recent_aliases if a.lower() != target]
        if len(updated) != len(self.recent_aliases):
            self.recent_aliases = updated
            self.save()

    def is_new_session_armed(self, alias: str) -> bool:
        return bool(self.new_session_flags.get(alias, False))

    def set_new_session_armed(self, alias: str, armed: bool) -> None:
        if armed:
            self.new_session_flags[alias] = True
        else:
            self.new_session_flags.pop(alias, None)
        self.save()

    def set_last_prompt(self, alias: str, prompt: str) -> None:
        self.last_prompts[alias] = prompt[:500]
        self.save()

    def get_last_prompt(self, alias: str) -> str:
        return self.last_prompts.get(alias, "")
