"""Telegram bot for remote Antigravity CLI (agy) control on Windows 10."""

from __future__ import annotations

import asyncio
import html
import logging
import os
import re
import secrets
import sys
import tempfile
import time
from dataclasses import dataclass
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction
from telegram.error import BadRequest, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from agy_runner import AgyResult, AgyRunner
from config import (
    AppConfig,
    MAX_TITLE_LEN,
    ProjectBusyError,
    ProjectEntry,
    ProjectLockManager,
    ProjectStore,
    RuntimeConfigManager,
    StateStore,
    format_setting_value,
    load_config,
    parse_add_command_with_title,
    parse_runtime_setting_value,
    parse_set_command_args,
    parse_title_command_args,
    resolve_runtime_setting_key,
    sort_projects_for_display,
    split_projects_for_display,
    validate_env_file,
)
from git_helper import GitHelper, GitRemoteStatus, suggest_commit_message
from sys_helper import (
    PCStatus,
    PowerScheme,
    get_pc_status,
    get_power_schemes,
    set_power_scheme,
)

logger = logging.getLogger("vibe-bot")

MAX_CALLBACK_BYTES = 64
MAX_CHUNK_LEN = 3800
ATTACH_CHAR_THRESHOLD = 10000
ATTACH_MAX_CHUNKS = 3
TOKEN_TTL_SEC = 300

EXIT_CODE_NORMAL = 0
EXIT_CODE_DUPLICATE = 2
EXIT_CODE_RESTART = 3

WATCHED_FILENAMES = (
    "bot.py",
    "config.py",
    "agy_runner.py",
    "git_helper.py",
    "sys_helper.py",
    ".env",
)
RELOAD_DEBOUNCE_SEC = 2.0


def format_log_preview(text: str, max_len: int = 400, secret_token: str = "") -> str:
    """Redact secrets, flatten newlines, and truncate text for readable logs."""
    cleaned = text or ""
    if secret_token and secret_token in cleaned:
        cleaned = cleaned.replace(secret_token, "[REDACTED]")
    total_len = len(cleaned)
    flattened = cleaned.replace("\r\n", "\n").replace("\r", "\n").replace("\n", " \\n ").strip()
    if len(flattened) > max_len:
        return f"{flattened[:max_len]}... (총 {total_len}자)"
    return flattened


class FileReloadWatcher:
    """Watches core Python files and .env for modifications and validates before restart."""

    def __init__(self, base_dir: Path, filenames: tuple[str, ...] = WATCHED_FILENAMES) -> None:
        self.base_dir = base_dir.resolve()
        self.paths: list[Path] = [self.base_dir / name for name in filenames]
        self._baseline: dict[Path, tuple[bool, int, int]] = self._snapshot()

    def _snapshot(self) -> dict[Path, tuple[bool, int, int]]:
        snap: dict[Path, tuple[bool, int, int]] = {}
        for path in self.paths:
            try:
                st = path.stat()
                snap[path] = (True, st.st_mtime_ns, st.st_size)
            except OSError:
                snap[path] = (False, 0, 0)
        return snap

    def detect_changes(self) -> list[Path]:
        current = self._snapshot()
        return [p for p in self.paths if current[p] != self._baseline.get(p)]

    def refresh_baseline(self) -> None:
        self._baseline = self._snapshot()

    def validate_changes(self, changed_files: list[Path]) -> str | None:
        """Return an error string if any changed .py or .env file is invalid; None if OK."""
        for path in changed_files:
            if not path.exists():
                return f"필수 파일이 삭제되었거나 접근할 수 없습니다: {path.name}"
            if path.suffix == ".py":
                try:
                    src = path.read_text(encoding="utf-8")
                    compile(src, str(path), "exec")
                except (SyntaxError, OSError, UnicodeDecodeError) as exc:
                    return f"{path.name} 문법/읽기 오류: {exc}"
            elif path.name == ".env":
                try:
                    validate_env_file(self.base_dir, path)
                except (ValueError, OSError) as exc:
                    return f".env 설정 오류: {exc}"
        return None


# ---------------------------------------------------------------------------
# Pure, unit-testable security / callback / formatting / state helpers
# ---------------------------------------------------------------------------


def is_authorized_chat(chat_id: int | None, chat_type: str | None, allowed_chat_id: int) -> bool:
    """Allow strictly matching private 1:1 chat IDs only."""
    return chat_id == allowed_chat_id and chat_type == "private"


def make_callback_data(prefix: str, value: str = "") -> str:
    """Build callback_data and enforce Telegram's 64-byte UTF-8 hard limit."""
    data = f"{prefix}:{value}" if value != "" else prefix
    encoded_len = len(data.encode("utf-8"))
    if encoded_len > MAX_CALLBACK_BYTES:
        raise ValueError(f"callback_data exceeds 64 UTF-8 bytes ({encoded_len}): {data!r}")
    return data


def split_message_chunks(text: str, max_len: int = MAX_CHUNK_LEN) -> list[str]:
    """Split text into chunks up to max_len, preferring newline boundaries."""
    if not text:
        return ["(빈 응답)"]
    if len(text) <= max_len:
        return [text]

    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= max_len:
            chunks.append(remaining)
            break
        split_at = remaining.rfind("\n", 0, max_len)
        if split_at <= 0:
            split_at = max_len
        else:
            split_at += 1  # Keep newline attached to prior chunk
        chunks.append(remaining[:split_at].rstrip("\n"))
        remaining = remaining[split_at:].lstrip("\n")
    return [c for c in chunks if c] or ["(빈 응답)"]


def should_attach_as_file(
    text: str,
    max_chars: int = ATTACH_CHAR_THRESHOLD,
    max_chunks: int = ATTACH_MAX_CHUNKS,
) -> bool:
    """Return True when output is too large for chat messages and should be attached."""
    if len(text) > max_chars:
        return True
    return len(split_message_chunks(text)) > max_chunks


@dataclass
class _TokenRecord:
    payload: dict[str, Any]
    expires_at: float


class ActionTokenStore:
    """One-time expiring tokens protecting confirmation/abort buttons from stale taps."""

    def __init__(self, ttl_sec: int = TOKEN_TTL_SEC) -> None:
        self.ttl_sec = ttl_sec
        self._tokens: dict[str, _TokenRecord] = {}

    def _purge(self, now: float | None = None) -> None:
        current = time.monotonic() if now is None else now
        expired = [tok for tok, rec in self._tokens.items() if rec.expires_at <= current]
        for tok in expired:
            self._tokens.pop(tok, None)

    def create(self, payload: dict[str, Any], *, now: float | None = None) -> str:
        current = time.monotonic() if now is None else now
        self._purge(current)
        token = secrets.token_hex(6)
        self._tokens[token] = _TokenRecord(payload=payload, expires_at=current + self.ttl_sec)
        return token

    def consume(
        self, token: str, *, now: float | None = None
    ) -> tuple[dict[str, Any] | None, str | None]:
        current = time.monotonic() if now is None else now
        record = self._tokens.pop(token, None)
        if record is None:
            return None, "이미 처리되었거나 유효하지 않은 버튼입니다."
        if record.expires_at <= current:
            return None, "확인 유효 시간(5분)이 만료되었습니다. 다시 요청하세요."
        return record.payload, None

    def revoke(self, token: str) -> None:
        self._tokens.pop(token, None)


_BOLD_TAG_RE = re.compile(r"</?b>")
_CODE_FENCE_RE = re.compile(r"^\s*```")
_MD_HEADING_RE = re.compile(r"^(\s*)#{1,6}\s+(.+?)\s*$")
_BRACKET_TITLE_RE = re.compile(r"^(\s*)(\[[^\[\]\n]{1,60}\])\s*$")
_NUMBERED_LINE_RE = re.compile(
    r"^(\s*)((?:\d+(?:[.-]\d+)*[.)]|\(\d+\)|[①-⑳]))(\s+)(.*)$"
)
_INLINE_CODE_SPLIT_RE = re.compile(r"(`[^`\n]+`)")
_MD_BOLD_RE = re.compile(r"\*\*([^\n*]+(?:\*(?!\*)[^\n*]*)*)\*\*")
_ADJACENT_BOLD_RE = re.compile(r"</b>(\s*)<b>")
_DIFF_SECTION_HEADER_RE = re.compile(
    r"^\[(?:Staged diff|Unstaged diff|Untracked 신규 파일)[^\n\]]*\]$"
)


def escape_html(text: str) -> str:
    """Escape text for Telegram HTML parse_mode."""
    return html.escape(text or "", quote=False)


def bold_html(text: str) -> str:
    """Wrap escaped text in Telegram HTML bold tags."""
    if not text:
        return ""
    return f"<b>{escape_html(text)}</b>"


def strip_html_for_log(text: str) -> str:
    """Convert Telegram HTML bold formatting back to readable plain text."""
    return html.unescape(_BOLD_TAG_RE.sub("", text or ""))


def _is_bold_open(html_fragment: str) -> bool:
    open_bold = False
    for match in _BOLD_TAG_RE.finditer(html_fragment):
        open_bold = match.group(0) == "<b>"
    return open_bold


def _safe_html_cut_index(text: str, limit: int) -> int:
    """Return a split index <= limit without breaking an HTML tag or entity."""
    if len(text) <= limit:
        return len(text)
    nl = text.rfind("\n", 0, limit)
    if nl > 0:
        return nl + 1
    cut = limit
    last_lt = text.rfind("<", 0, cut)
    last_gt = text.rfind(">", 0, cut)
    if last_lt > last_gt:
        cut = last_lt
    last_amp = text.rfind("&", 0, cut)
    last_semi = text.rfind(";", 0, cut)
    if last_amp > last_semi and (cut - last_amp) <= 10:
        cut = last_amp
    return cut if cut > 0 else limit


def split_html_message_chunks(html_text: str, max_len: int = MAX_CHUNK_LEN) -> list[str]:
    """Split Telegram HTML text into balanced chunks <= max_len without breaking <b> tags."""
    if not html_text:
        return ["(빈 응답)"]
    if len(html_text) <= max_len:
        return [html_text]

    effective_limit = max(16, max_len - 7)
    chunks: list[str] = []
    remaining = html_text
    while remaining:
        if len(remaining) <= max_len:
            chunks.append(remaining)
            break
        split_at = _safe_html_cut_index(remaining, effective_limit)
        head = remaining[:split_at].rstrip("\n")
        tail = remaining[split_at:].lstrip("\n")
        if _is_bold_open(head):
            head = f"{head}</b>"
            tail = f"<b>{tail}"
        head = head.replace("<b></b>", "")
        tail = tail.replace("<b></b>", "")
        if head:
            chunks.append(head)
        remaining = tail
    return chunks or ["(빈 응답)"]


def truncate_html_preview(html_text: str, max_chars: int = 1200) -> str:
    """Truncate Telegram HTML safely while keeping <b> tags balanced."""
    if len(html_text) <= max_chars:
        return html_text
    cut = _safe_html_cut_index(html_text, max_chars)
    preview = html_text[:cut].rstrip()
    if _is_bold_open(preview):
        preview = f"{preview}</b>"
    return preview.replace("<b></b>", "")


def _format_inline_bold_html(text: str) -> str:
    """Escape text for Telegram HTML and convert Markdown **bold** outside inline code."""
    parts = _INLINE_CODE_SPLIT_RE.split(text)
    rendered: list[str] = []
    for idx, part in enumerate(parts):
        escaped = escape_html(part)
        if idx % 2 == 1:
            rendered.append(escaped)
        else:
            rendered.append(_MD_BOLD_RE.sub(r"<b>\1</b>", escaped))
    return _ADJACENT_BOLD_RE.sub(r"\1", "".join(rendered))


def format_rich_text_to_html(text: str) -> str:
    """Convert plain/Markdown text to safe Telegram HTML with bold titles and numbers."""
    lines = (text or "").split("\n")
    out: list[str] = []
    in_code_block = False

    for line in lines:
        if _CODE_FENCE_RE.match(line):
            in_code_block = not in_code_block
            out.append(escape_html(line))
            continue
        if in_code_block:
            out.append(escape_html(line))
            continue

        heading_m = _MD_HEADING_RE.match(line)
        if heading_m:
            indent, title_body = heading_m.group(1), heading_m.group(2)
            cleaned_title = _MD_BOLD_RE.sub(r"\1", title_body).strip()
            out.append(f"{indent}{bold_html(cleaned_title)}")
            continue

        bracket_m = _BRACKET_TITLE_RE.match(line)
        if bracket_m:
            indent, bracket_title = bracket_m.group(1), bracket_m.group(2)
            out.append(f"{indent}{bold_html(bracket_title)}")
            continue

        num_m = _NUMBERED_LINE_RE.match(line)
        if num_m:
            indent, num_token, sep, rest = (
                num_m.group(1),
                num_m.group(2),
                num_m.group(3),
                num_m.group(4),
            )
            rendered_rest = _format_inline_bold_html(rest)
            combined = f"{indent}{bold_html(num_token)}{sep}{rendered_rest}"
            out.append(_ADJACENT_BOLD_RE.sub(r"\1", combined))
            continue

        out.append(_format_inline_bold_html(line))

    return "\n".join(out)


def format_diff_text_to_html(text: str) -> str:
    """Escape git diff/stat output for Telegram HTML and bold only section title lines."""
    out: list[str] = []
    for line in (text or "").split("\n"):
        if _DIFF_SECTION_HEADER_RE.match(line.strip()):
            out.append(bold_html(line))
        else:
            out.append(escape_html(line))
    return "\n".join(out)


def format_project_label_html(entry: ProjectEntry) -> str:
    """Format project alias and folder name in bold HTML."""
    return bold_html(entry.display_label)


def format_project_banner(entry: ProjectEntry) -> str:
    """Prominent plain-text header banner shown at the top of project messages."""
    bar = "━━━━━━━━━━━━━━━━━━━━"
    if entry.title:
        lines = [bar, f"[ {entry.title} ]", f"폴더: {entry.folder_name}", bar]
    else:
        lines = [bar, f"[ {entry.folder_name} ]", bar]
    return "\n".join(lines)


def format_project_banner_html(entry: ProjectEntry) -> str:
    """Prominent Telegram HTML header banner with bold title and folder name."""
    bar = "━━━━━━━━━━━━━━━━━━━━"
    if entry.title:
        lines = [
            bar,
            bold_html(f"[ {entry.title} ]"),
            f"폴더: {bold_html(entry.folder_name)}",
            bar,
        ]
    else:
        lines = [bar, bold_html(f"[ {entry.folder_name} ]"), bar]
    return "\n".join(lines)


class ChatStateManager:
    """Tracks chat input state: IDLE, AWAITING_COMMIT_MSG, AWAITING_PROJECT_TITLE, or AWAITING_MODEL_NAME."""

    IDLE = "IDLE"
    AWAITING_COMMIT_MSG = "AWAITING_COMMIT_MSG"
    AWAITING_PROJECT_TITLE = "AWAITING_PROJECT_TITLE"
    AWAITING_MODEL_NAME = "AWAITING_MODEL_NAME"

    def __init__(self) -> None:
        self._state: str = self.IDLE
        self._target_alias: str | None = None

    def get(self) -> tuple[str, str | None]:
        return self._state, self._target_alias

    def set_awaiting_commit(self, alias: str) -> None:
        self._state = self.AWAITING_COMMIT_MSG
        self._target_alias = alias

    def set_awaiting_title(self, alias: str) -> None:
        self._state = self.AWAITING_PROJECT_TITLE
        self._target_alias = alias

    def set_awaiting_model(self) -> None:
        self._state = self.AWAITING_MODEL_NAME
        self._target_alias = None

    def clear(self) -> None:
        self._state = self.IDLE
        self._target_alias = None


class SingleInstanceLock:
    """OS-level non-blocking file lock preventing duplicate polling instances."""

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = lock_path
        self._handle: Any = None

    def acquire(self) -> bool:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR)
        handle = os.fdopen(fd, "r+b")
        try:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            handle.seek(0)
            handle.truncate()
            handle.write(f"{os.getpid()}\n".encode("ascii"))
            handle.flush()
            self._handle = handle
            return True
        except OSError:
            handle.close()
            return False

    def release(self) -> None:
        if self._handle is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                self._handle.seek(0)
                msvcrt.locking(self._handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            self._handle.close()
            self._handle = None


# ---------------------------------------------------------------------------
# Bot controller
# ---------------------------------------------------------------------------


class VibeBot:
    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.runtime_config = RuntimeConfigManager(config)
        self.lock_manager = ProjectLockManager()
        self.projects = ProjectStore(config.projects_file)
        self.state = StateStore(config.state_file)
        self.agy = AgyRunner(config, self.lock_manager)
        self.git = GitHelper(self.lock_manager)
        self.tokens = ActionTokenStore(ttl_sec=TOKEN_TTL_SEC)
        self.chat_state = ChatStateManager()
        self._scan_cache: list[Path] = []
        self._model_cache: list[tuple[str, str]] = []
        self._running_stop_tokens: dict[str, str] = {}
        self.exit_code: int = EXIT_CODE_NORMAL
        self.shutdown_reason: str = "정상 종료 (Ctrl+C 또는 종료 신호)"
        self._monitor_task: asyncio.Task[None] | None = None
        self._reload_watcher = FileReloadWatcher(config.base_dir)

    def _sync_runtime_config(self) -> None:
        self.config = self.runtime_config.current
        self.agy.config = self.config

    def _build_config_keyboard(self) -> InlineKeyboardMarkup:
        cur = self.config
        skip_label = "권한 자동승인: ON" if cur.agy_skip_permissions else "권한 자동승인: OFF"
        sandbox_label = "샌드박스: ON" if cur.agy_sandbox else "샌드박스: OFF"
        reload_label = "자동재시작: ON" if cur.auto_reload else "자동재시작: OFF"
        notify_label = "알림: ON" if cur.notify_lifecycle else "알림: OFF"
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("모드 변경", callback_data=make_callback_data("cfg:menu", "mode")),
                    InlineKeyboardButton("추론 강도", callback_data=make_callback_data("cfg:menu", "effort")),
                ],
                [
                    InlineKeyboardButton("타임아웃", callback_data=make_callback_data("cfg:menu", "timeout")),
                    InlineKeyboardButton("모델 변경", callback_data=make_callback_data("cfg:menu", "model")),
                ],
                [
                    InlineKeyboardButton(skip_label, callback_data=make_callback_data("cfg:toggle", "skip")),
                    InlineKeyboardButton(sandbox_label, callback_data=make_callback_data("cfg:toggle", "sandbox")),
                ],
                [
                    InlineKeyboardButton(reload_label, callback_data=make_callback_data("cfg:toggle", "reload")),
                    InlineKeyboardButton(notify_label, callback_data=make_callback_data("cfg:toggle", "notify")),
                ],
                [
                    InlineKeyboardButton(".env 기본값 복원", callback_data=make_callback_data("cfg:reset", "all")),
                    InlineKeyboardButton("프로젝트 목록", callback_data=make_callback_data("menu", "list")),
                ],
            ]
        )

    @staticmethod
    def _build_pc_status_keyboard() -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("새로고침", callback_data=make_callback_data("pc", "status")),
                    InlineKeyboardButton("전원 모드 변경", callback_data=make_callback_data("pc", "power")),
                ],
                [
                    InlineKeyboardButton("프로젝트 목록", callback_data=make_callback_data("menu", "list")),
                ],
            ]
        )

    @staticmethod
    def _build_power_scheme_keyboard(schemes: list[PowerScheme]) -> InlineKeyboardMarkup:
        rows: list[list[InlineKeyboardButton]] = []
        for scheme in schemes:
            label = f"[현재] {scheme.name}" if scheme.is_active else scheme.name
            rows.append(
                [
                    InlineKeyboardButton(
                        label,
                        callback_data=make_callback_data("pc:set", scheme.guid),
                    )
                ]
            )
        rows.append(
            [
                InlineKeyboardButton("새로고침", callback_data=make_callback_data("pc", "power")),
                InlineKeyboardButton("이전 메뉴", callback_data=make_callback_data("pc", "status")),
            ]
        )
        return InlineKeyboardMarkup(rows)

    @staticmethod
    def _format_pc_status_html(
        status: PCStatus, *, title: str = "[원격 PC 관리]"
    ) -> str:
        lhm = status.lhm_stats
        if lhm is None:
            lines = [bold_html(title)]
            for line in status.format_lines():
                if line.startswith("- 메모리 사용률:"):
                    lines.append(
                        f"- {bold_html('메모리 사용률')}:{escape_html(line[len('- 메모리 사용률:'):])}"
                    )
                elif line.startswith("- 현재 전원 모드:"):
                    lines.append(
                        f"- {bold_html('현재 전원 모드')}:{escape_html(line[len('- 현재 전원 모드:'):])}"
                    )
                else:
                    lines.append(escape_html(line))
            return "\n".join(lines)

        def _fmt_pct(val: Optional[float]) -> str:
            return f"{val:.1f}%" if val is not None else "N/A"

        def _fmt_mhz(val: Optional[float]) -> str:
            return f"{val:,.0f} MHz" if val is not None else "N/A"

        def _fmt_temp(val: Optional[float]) -> str:
            return f"{val:.1f}°C" if val is not None else "N/A"

        def _fmt_watt(val: Optional[float]) -> str:
            return f"{val:.1f} W" if val is not None else "N/A"

        lines: list[str] = [bold_html(title)]
        if status.active_power_scheme is not None:
            lines.append(f"{bold_html('전원 모드')}: {escape_html(status.active_power_scheme.name)}")
        elif status.power_error:
            lines.append(f"{bold_html('전원 모드')}: 조회 실패 ({escape_html(status.power_error)})")
        else:
            lines.append(f"{bold_html('전원 모드')}: 알 수 없음")

        if status.error:
            lines.append(f"{bold_html('메모리')}: 조회 실패 ({escape_html(status.error)})")
        elif (
            status.memory_percent is not None
            and status.memory_used_gb is not None
            and status.memory_total_gb is not None
        ):
            lines.append(
                f"{bold_html('메모리')}: "
                + escape_html(
                    f"{status.memory_percent:.1f}% "
                    f"({status.memory_used_gb:.1f} / {status.memory_total_gb:.1f} GB)"
                )
            )
        else:
            lines.append(f"{bold_html('메모리')}: 알 수 없음")

        cpu = lhm.cpu
        cpu_load = cpu.load_pct if (cpu and cpu.load_pct is not None) else status.cpu_percent
        cpu_clock = cpu.clock_mhz if cpu else None
        cpu_temp = cpu.temp_c if (cpu and cpu.temp_c is not None) else status.cpu_temp
        cpu_power = cpu.power_w if cpu else None
        lines.extend(
            [
                "",
                bold_html("CPU"),
                escape_html(f"사용률: {_fmt_pct(cpu_load)} | 클럭: {_fmt_mhz(cpu_clock)}"),
                escape_html(f"온도: {_fmt_temp(cpu_temp)} | 전력: {_fmt_watt(cpu_power)}"),
            ]
        )

        gpu = lhm.gpu
        if gpu is not None:
            gpu_header = (
                f"{bold_html('GPU')} ({escape_html(gpu.name)})"
                if gpu.name
                else bold_html("GPU")
            )
            clock_str = _fmt_mhz(gpu.core_clock_mhz)
            if gpu.mem_clock_mhz is not None:
                clock_str = f"{clock_str} (메모리 {_fmt_mhz(gpu.mem_clock_mhz)})"
            lines.extend(
                [
                    "",
                    gpu_header,
                    escape_html(f"사용률: {_fmt_pct(gpu.load_pct)} | 클럭: {clock_str}"),
                    escape_html(f"온도: {_fmt_temp(gpu.temp_c)} | 전력: {_fmt_watt(gpu.power_w)}"),
                ]
            )

        lhm_bat = lhm.battery
        if lhm_bat is not None:
            level = (
                lhm_bat.level_pct
                if lhm_bat.level_pct is not None
                else (status.battery.percent if status.battery is not None else None)
            )
            lines.extend(
                [
                    "",
                    bold_html("전력 (배터리)"),
                    escape_html(f"배터리 잔량: {_fmt_pct(level)}"),
                    escape_html(
                        f"충전: {_fmt_watt(lhm_bat.charge_w)} | 방전: {_fmt_watt(lhm_bat.discharge_w)}"
                    ),
                ]
            )
        elif status.battery is not None:
            lines.extend(
                [
                    "",
                    bold_html("전력 (배터리)"),
                    escape_html(status.battery.format_line().removeprefix("- ")),
                ]
            )

        return "\n".join(lines)

    async def _send_pc_status(
        self,
        context: ContextTypes.DEFAULT_TYPE,
        chat_id: int,
        *,
        prefix_html: str = "",
    ) -> None:
        try:
            await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
        except Exception:
            pass
        status = await get_pc_status(
            lhm_url=self.config.lhm_url,
            lhm_timeout_sec=self.config.lhm_timeout_sec,
        )
        status_html = self._format_pc_status_html(status)
        body = f"{prefix_html}\n\n{status_html}" if prefix_html else status_html
        await self._send_message(
            context.bot,
            chat_id,
            body,
            reply_markup=self._build_pc_status_keyboard(),
            is_html=True,
        )

    async def _send_power_scheme_picker(
        self, context: ContextTypes.DEFAULT_TYPE, chat_id: int
    ) -> None:
        try:
            await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
        except Exception:
            pass
        schemes, err = await get_power_schemes()
        if err or not schemes:
            await self._send_message(
                context.bot,
                chat_id,
                f"{bold_html('[전원 모드 목록 조회 실패]')}\n{escape_html(err or '전원 모드를 찾지 못했습니다.')}",
                reply_markup=self._build_pc_status_keyboard(),
                is_html=True,
            )
            return

        active = next((s for s in schemes if s.is_active), None)
        active_label = active.name if active else "(알 수 없음)"
        text = (
            f"{bold_html('[전원 모드 변경]')}\n"
            f"현재 활성 모드: {bold_html(active_label)}\n"
            f"조회된 전원 모드: {len(schemes)}개\n\n"
            "적용할 전원 모드를 선택하세요."
        )
        await self._send_message(
            context.bot,
            chat_id,
            text,
            reply_markup=self._build_power_scheme_keyboard(schemes),
            is_html=True,
        )

    async def _handle_set_power_scheme(
        self, context: ContextTypes.DEFAULT_TYPE, chat_id: int, guid: str
    ) -> None:
        try:
            await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
        except Exception:
            pass
        result = await set_power_scheme(guid)
        logger.info(
            "[PC POWER] guid=%s success=%s msg=%s",
            guid,
            result.success,
            format_log_preview(result.message, max_len=120),
        )
        header = "[전원 모드 변경 완료]" if result.success else "[전원 모드 변경 실패]"
        prefix_lines = [bold_html(header), escape_html(result.message)]
        if result.detail and not result.success:
            prefix_lines.append(escape_html(result.detail))
        await self._send_pc_status(
            context,
            chat_id,
            prefix_html="\n".join(prefix_lines),
        )

    @staticmethod
    def _build_mode_keyboard() -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("accept-edits", callback_data=make_callback_data("cfg:set:mode", "accept-edits")),
                    InlineKeyboardButton("auto", callback_data=make_callback_data("cfg:set:mode", "auto")),
                ],
                [
                    InlineKeyboardButton("plan", callback_data=make_callback_data("cfg:set:mode", "plan")),
                    InlineKeyboardButton("default", callback_data=make_callback_data("cfg:set:mode", "default")),
                ],
                [InlineKeyboardButton("설정으로 돌아가기", callback_data=make_callback_data("menu", "cfg"))],
            ]
        )

    @staticmethod
    def _build_effort_keyboard() -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("기본값(-)", callback_data=make_callback_data("cfg:set:effort", "-")),
                    InlineKeyboardButton("low", callback_data=make_callback_data("cfg:set:effort", "low")),
                    InlineKeyboardButton("medium", callback_data=make_callback_data("cfg:set:effort", "medium")),
                ],
                [
                    InlineKeyboardButton("high", callback_data=make_callback_data("cfg:set:effort", "high")),
                    InlineKeyboardButton("xhigh", callback_data=make_callback_data("cfg:set:effort", "xhigh")),
                    InlineKeyboardButton("max", callback_data=make_callback_data("cfg:set:effort", "max")),
                ],
                [InlineKeyboardButton("설정으로 돌아가기", callback_data=make_callback_data("menu", "cfg"))],
            ]
        )

    @staticmethod
    def _build_timeout_keyboard() -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("180초", callback_data=make_callback_data("cfg:set:timeout", "180")),
                    InlineKeyboardButton("300초", callback_data=make_callback_data("cfg:set:timeout", "300")),
                ],
                [
                    InlineKeyboardButton("600초", callback_data=make_callback_data("cfg:set:timeout", "600")),
                    InlineKeyboardButton("900초", callback_data=make_callback_data("cfg:set:timeout", "900")),
                ],
                [InlineKeyboardButton("설정으로 돌아가기", callback_data=make_callback_data("menu", "cfg"))],
            ]
        )

    @staticmethod
    def _build_model_keyboard() -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("기본 모델로 복원", callback_data=make_callback_data("cfg:set:model", "-")),
                    InlineKeyboardButton("목록 새로고침", callback_data=make_callback_data("cfg:menu", "model")),
                ],
                [
                    InlineKeyboardButton("모델명 직접 입력", callback_data=make_callback_data("cfg:input", "model")),
                    InlineKeyboardButton("설정으로 돌아가기", callback_data=make_callback_data("menu", "cfg")),
                ],
            ]
        )

    @staticmethod
    def _build_model_picker_keyboard(
        models: list[tuple[str, str]],
        current_model: str = "",
    ) -> InlineKeyboardMarkup:
        rows: list[list[InlineKeyboardButton]] = [
            [
                InlineKeyboardButton("기본 모델로 복원", callback_data=make_callback_data("cfg:set:model", "-")),
                InlineKeyboardButton("목록 새로고침", callback_data=make_callback_data("cfg:menu", "model")),
            ]
        ]
        for idx, (model_id, display_name) in enumerate(models):
            label = f"[현재] {display_name}" if (current_model and model_id == current_model) else display_name
            rows.append(
                [
                    InlineKeyboardButton(
                        label,
                        callback_data=make_callback_data("cfg:pickmodel", str(idx)),
                    )
                ]
            )
        rows.append(
            [
                InlineKeyboardButton("모델명 직접 입력", callback_data=make_callback_data("cfg:input", "model")),
                InlineKeyboardButton("설정으로 돌아가기", callback_data=make_callback_data("menu", "cfg")),
            ]
        )
        return InlineKeyboardMarkup(rows)

    async def _send_model_picker(self, context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> None:
        try:
            await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
        except Exception:
            pass
        models, err = await self.agy.list_models()
        if err or not models:
            await self._send_message(
                context.bot,
                chat_id,
                f"{bold_html('[AGY_MODEL 목록 조회 실패]')}\n{escape_html(err or '목록이 비어 있습니다.')}\n직접 입력하거나 다시 시도해 주세요.",
                reply_markup=self._build_model_keyboard(),
                is_html=True,
            )
            return

        self._model_cache = models
        current_label = self.config.agy_model or "(기본 모델)"
        text = (
            f"{bold_html('[AGY_MODEL 선택]')}\n"
            f"현재 모델: {escape_html(current_label)}\n"
            f"조회된 모델: {len(models)}개\n\n"
            "아래 버튼에서 적용할 모델을 선택하세요.\n"
            "(재시작 시 .env 원본 값으로 복원됩니다.)"
        )
        await self._send_message(
            context.bot,
            chat_id,
            text,
            reply_markup=self._build_model_picker_keyboard(models, self.config.agy_model),
            is_html=True,
        )

    async def _send_config_menu(self, context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> None:
        await self._send_message(
            context.bot,
            chat_id,
            format_rich_text_to_html(self.runtime_config.safe_summary()),
            reply_markup=self._build_config_keyboard(),
            is_html=True,
        )

    async def _send_skip_permissions_confirmation(
        self, context: ContextTypes.DEFAULT_TYPE, chat_id: int
    ) -> None:
        token = self.tokens.create({"kind": "confirm_skip_perm"})
        text = (
            f"{bold_html('[권한 자동 승인 ON 확인]')}\n"
            "AGY_SKIP_PERMISSIONS를 임시로 true로 전환합니다.\n"
            "파일 편집과 터미널 명령 모두 사용자 확인 없이 실행되므로 주의가 필요합니다.\n"
            "(재시작 시 .env 원본 값으로 복원됩니다.)\n\n"
            "5분 내에 확인을 눌러 적용하세요."
        )
        markup = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("확인", callback_data=make_callback_data("cfm:ok", token)),
                    InlineKeyboardButton("취소", callback_data=make_callback_data("cfm:no", token)),
                ]
            ]
        )
        await self._send_message(context.bot, chat_id, text, reply_markup=markup, is_html=True)

    def _is_allowed_update(self, update: Update) -> bool:
        chat = update.effective_chat
        if chat is None:
            return False
        allowed = is_authorized_chat(chat.id, chat.type, self.config.allowed_chat_id)
        if not allowed:
            logger.warning("[TG IGNORED] chat=%s type=%s", chat.id, chat.type)
        return allowed

    @staticmethod
    def _format_buttons_for_log(reply_markup: InlineKeyboardMarkup | None) -> str:
        if reply_markup is None or not getattr(reply_markup, "inline_keyboard", None):
            return ""
        labels = [
            btn.text
            for row in reply_markup.inline_keyboard
            for btn in row
            if getattr(btn, "text", None)
        ]
        return f" | buttons={labels}" if labels else ""

    async def _send_message(
        self,
        bot_api: Any,
        chat_id: int,
        text: str,
        *,
        reply_markup: InlineKeyboardMarkup | None = None,
        is_html: bool = False,
    ) -> Any:
        log_text = strip_html_for_log(text) if is_html else text
        logger.info(
            "[TG OUT] MSG chat=%s | %s%s",
            chat_id,
            format_log_preview(log_text, secret_token=self.config.telegram_bot_token),
            self._format_buttons_for_log(reply_markup),
        )
        if not is_html:
            return await bot_api.send_message(
                chat_id=chat_id,
                text=text,
                parse_mode=None,
                reply_markup=reply_markup,
            )
        try:
            return await bot_api.send_message(
                chat_id=chat_id,
                text=text,
                parse_mode="HTML",
                reply_markup=reply_markup,
            )
        except BadRequest as exc:
            logger.warning("HTML 메시지 파싱 실패 — 일반 텍스트로 폴백 전송: %s", exc)
            return await bot_api.send_message(
                chat_id=chat_id,
                text=strip_html_for_log(text),
                parse_mode=None,
                reply_markup=reply_markup,
            )

    async def _send_document(
        self,
        bot_api: Any,
        chat_id: int,
        document: Any,
        filename: str,
        *,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> Any:
        logger.info(
            "[TG OUT] DOC chat=%s | filename=%s%s",
            chat_id,
            filename,
            self._format_buttons_for_log(reply_markup),
        )
        return await bot_api.send_document(
            chat_id=chat_id,
            document=document,
            filename=filename,
            reply_markup=reply_markup,
        )

    @staticmethod
    def _build_project_banner_row(
        entry: ProjectEntry, prefix: str = ""
    ) -> list[InlineKeyboardButton]:
        label = entry.display_label
        text = f"{prefix}: {label}" if prefix else label
        return [
            InlineKeyboardButton(
                text,
                callback_data=make_callback_data("proj", entry.alias),
            )
        ]

    @classmethod
    def _build_main_menu_keyboard(
        cls,
        projects: list[ProjectEntry],
        selected_entry: ProjectEntry | None = None,
        recent_aliases: list[str] | None = None,
    ) -> InlineKeyboardMarkup:
        recent_projects, other_projects = split_projects_for_display(
            projects, recent_aliases or ()
        )
        rows: list[list[InlineKeyboardButton]] = []
        if selected_entry is not None:
            rows.append(cls._build_project_banner_row(selected_entry, prefix="현재 선택"))
        for entry in recent_projects:
            rows.append(
                [
                    InlineKeyboardButton(
                        f"★ {entry.display_label}",
                        callback_data=make_callback_data("proj", entry.alias),
                    )
                ]
            )
        for entry in other_projects:
            rows.append(
                [
                    InlineKeyboardButton(
                        entry.display_label,
                        callback_data=make_callback_data("proj", entry.alias),
                    )
                ]
            )
        rows.append(
            [
                InlineKeyboardButton("폴더 스캔", callback_data=make_callback_data("menu", "scan")),
                InlineKeyboardButton("전체 Git 상태", callback_data=make_callback_data("menu", "gitall")),
            ]
        )
        rows.append(
            [
                InlineKeyboardButton("현재 설정", callback_data=make_callback_data("menu", "cfg")),
                InlineKeyboardButton("원격 PC 관리", callback_data=make_callback_data("pc", "status")),
            ]
        )
        return InlineKeyboardMarkup(rows)

    @classmethod
    def _build_project_keyboard(
        cls, entry: ProjectEntry, new_armed: bool
    ) -> InlineKeyboardMarkup:
        alias = entry.alias
        new_label = "새 대화 해제" if new_armed else "새 대화 전환"
        return InlineKeyboardMarkup(
            [
                cls._build_project_banner_row(entry),
                [
                    InlineKeyboardButton("상태", callback_data=make_callback_data("act:status", alias)),
                    InlineKeyboardButton("Diff 보기", callback_data=make_callback_data("act:diff", alias)),
                ],
                [
                    InlineKeyboardButton("원격 확인 / Pull", callback_data=make_callback_data("act:remote", alias)),
                    InlineKeyboardButton(new_label, callback_data=make_callback_data("act:new", alias)),
                ],
                [
                    InlineKeyboardButton("별칭 설정", callback_data=make_callback_data("act:title", alias)),
                    InlineKeyboardButton("프로젝트 목록", callback_data=make_callback_data("menu", "list")),
                ],
            ]
        )

    @classmethod
    def _build_done_keyboard(cls, entry: ProjectEntry) -> InlineKeyboardMarkup:
        alias = entry.alias
        return InlineKeyboardMarkup(
            [
                cls._build_project_banner_row(entry),
                [
                    InlineKeyboardButton("Diff 상세", callback_data=make_callback_data("act:diff", alias)),
                    InlineKeyboardButton("Commit & Push", callback_data=make_callback_data("act:push", alias)),
                ],
                [
                    InlineKeyboardButton("변경 취소", callback_data=make_callback_data("act:rev", alias)),
                    InlineKeyboardButton("프로젝트 목록", callback_data=make_callback_data("menu", "list")),
                ],
            ]
        )

    async def _safe_clear_markup(self, message: Any) -> None:
        if message is None:
            return
        try:
            await message.edit_reply_markup(reply_markup=None)
        except TelegramError:
            pass

    async def _send_long_text(
        self,
        context: ContextTypes.DEFAULT_TYPE,
        chat_id: int,
        text: str,
        *,
        filename_prefix: str = "output",
        reply_markup: InlineKeyboardMarkup | None = None,
        html_text: str | None = None,
    ) -> None:
        content = text.strip() or "(빈 응답)"
        html_content = html_text.strip() if html_text is not None else None
        too_many_html_chunks = (
            html_content is not None
            and len(split_html_message_chunks(html_content)) > ATTACH_MAX_CHUNKS
        )
        if should_attach_as_file(content) or too_many_html_chunks:
            if html_content is not None:
                preview_html = truncate_html_preview(html_content, max_chars=1200)
                summary_html = (
                    f"{preview_html}\n\n"
                    f"... (전체 {len(content):,}자 — 아래 첨부 파일로 전체 내용을 확인하세요)"
                )
                preview_chunks = split_html_message_chunks(summary_html)
                await self._send_message(context.bot, chat_id, preview_chunks[0], is_html=True)
            else:
                preview = content[:1200].rstrip()
                summary = (
                    f"{preview}\n\n"
                    f"... (전체 {len(content):,}자 — 아래 첨부 파일로 전체 내용을 확인하세요)"
                )
                chunks = split_message_chunks(summary)
                await self._send_message(context.bot, chat_id, chunks[0])

            tmp_path: Path | None = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    suffix=".txt",
                    prefix=f"{filename_prefix}_",
                    delete=False,
                ) as tmp:
                    tmp.write(content)
                    tmp_path = Path(tmp.name)
                with open(tmp_path, "rb") as fp:
                    await self._send_document(
                        context.bot,
                        chat_id,
                        fp,
                        f"{filename_prefix}.txt",
                        reply_markup=reply_markup,
                    )
            finally:
                if tmp_path is not None and tmp_path.exists():
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass
            return

        if html_content is not None:
            chunks = split_html_message_chunks(html_content)
            for idx, chunk in enumerate(chunks):
                markup = reply_markup if idx == len(chunks) - 1 else None
                await self._send_message(
                    context.bot,
                    chat_id,
                    chunk,
                    reply_markup=markup,
                    is_html=True,
                )
            return

        chunks = split_message_chunks(content)
        for idx, chunk in enumerate(chunks):
            markup = reply_markup if idx == len(chunks) - 1 else None
            await self._send_message(
                context.bot,
                chat_id,
                chunk,
                reply_markup=markup,
            )

    @staticmethod
    def _build_main_menu_text(
        projects: list[ProjectEntry],
        selected_entry: ProjectEntry | None = None,
        recent_aliases: list[str] | None = None,
    ) -> str:
        if not projects:
            return (
                "[프로젝트 목록] 등록된 프로젝트가 없습니다.\n"
                "[폴더 스캔] 버튼이나 /add <ID> <폴더경로> [| 별칭] 으로 추가하세요."
            )
        recent_projects, other_projects = split_projects_for_display(
            projects, recent_aliases or ()
        )
        lines: list[str] = []
        if selected_entry is not None:
            lines.append(format_project_banner(selected_entry))
            lines.append("")
        lines.append(f"[프로젝트 목록] 등록 {len(projects)}개")
        if recent_projects:
            lines.append("[최근 선택]")
            for p in recent_projects:
                mark = " (선택됨)" if selected_entry and p.alias == selected_entry.alias else ""
                lines.append(f"★ {p.display_label}{mark}")
            if other_projects:
                lines.append("[가나다순]")
                for p in other_projects:
                    lines.append(f"- {p.display_label}")
        else:
            for p in other_projects:
                lines.append(f"- {p.display_label}")
        return "\n".join(lines)

    @staticmethod
    def _build_main_menu_html(
        projects: list[ProjectEntry],
        selected_entry: ProjectEntry | None = None,
        recent_aliases: list[str] | None = None,
    ) -> str:
        if not projects:
            return (
                f"{bold_html('[프로젝트 목록]')} 등록된 프로젝트가 없습니다.\n"
                "[폴더 스캔] 버튼이나 /add &lt;ID&gt; &lt;폴더경로&gt; [| 별칭] 으로 추가하세요."
            )
        recent_projects, other_projects = split_projects_for_display(
            projects, recent_aliases or ()
        )
        lines: list[str] = []
        if selected_entry is not None:
            lines.append(format_project_banner_html(selected_entry))
            lines.append("")
        lines.append(bold_html(f"[프로젝트 목록] 등록 {len(projects)}개"))
        if recent_projects:
            lines.append(bold_html("[최근 선택]"))
            for p in recent_projects:
                mark = " (선택됨)" if selected_entry and p.alias == selected_entry.alias else ""
                lines.append(f"★ {format_project_label_html(p)}{mark}")
            if other_projects:
                lines.append(bold_html("[가나다순]"))
                for p in other_projects:
                    lines.append(f"- {format_project_label_html(p)}")
        else:
            for p in other_projects:
                lines.append(f"- {format_project_label_html(p)}")
        return "\n".join(lines)

    async def _send_main_menu(self, context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> None:
        projects = self.projects.list_projects()
        selected_alias = self.state.selected_alias
        selected_entry = self.projects.get(selected_alias) if selected_alias else None
        recent_aliases = self.state.recent_aliases
        header = self._build_main_menu_html(projects, selected_entry, recent_aliases)
        await self._send_message(
            context.bot,
            chat_id,
            header,
            reply_markup=self._build_main_menu_keyboard(
                projects, selected_entry, recent_aliases
            ),
            is_html=True,
        )

    async def _send_project_detail(
        self,
        context: ContextTypes.DEFAULT_TYPE,
        chat_id: int,
        entry: ProjectEntry,
    ) -> None:
        self.state.set_selected(entry.alias)
        summary = await self.git.get_project_summary(entry.path)
        new_armed = self.state.is_new_session_armed(entry.alias)
        mode_text = "새 대화(다음 1회)" if new_armed else "이어가기(-c)"
        busy_text = "실행 중" if self.lock_manager.is_busy(entry.path) else "대기"
        summary_text = summary.format_text()
        mode_label = self.config.effective_agy_mode_label()
        plain_lines = [
            format_project_banner(entry),
            f"별칭: {entry.title or '(미설정 — [별칭 설정] 또는 /title 명령)'}",
            f"폴더명: {entry.folder_name} (ID: {entry.alias})",
            f"경로: {entry.path}",
            f"상태: {busy_text} / 대화 모드: {mode_text} / AGY_MODE: {mode_label}",
            "",
            summary_text,
            "",
            "일반 텍스트를 보내면 이 프로젝트에서 agy를 실행합니다.",
        ]
        title_html = (
            bold_html(entry.title)
            if entry.title
            else "(미설정 — [별칭 설정] 또는 /title 명령)"
        )
        html_lines = [
            format_project_banner_html(entry),
            f"별칭: {title_html}",
            f"폴더명: {bold_html(entry.folder_name)} (ID: {escape_html(entry.alias)})",
            f"경로: {escape_html(entry.path)}",
            f"상태: {escape_html(busy_text)} / 대화 모드: {escape_html(mode_text)} / AGY_MODE: {escape_html(mode_label)}",
            "",
            escape_html(summary_text),
            "",
            "일반 텍스트를 보내면 이 프로젝트에서 agy를 실행합니다.",
        ]
        await self._send_long_text(
            context,
            chat_id,
            "\n".join(plain_lines),
            html_text="\n".join(html_lines),
            filename_prefix=f"status_{entry.alias}",
            reply_markup=self._build_project_keyboard(entry, new_armed),
        )

    async def _send_scan_list(self, context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> None:
        try:
            folders = self.projects.scan_workspace_folders(self.config.workspace_root)
        except ValueError as exc:
            await self._send_message(
                context.bot,
                chat_id,
                str(exc),
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("프로젝트 목록", callback_data=make_callback_data("menu", "list"))]]
                ),
            )
            return

        self._scan_cache = folders
        if not folders:
            await self._send_message(
                context.bot,
                chat_id,
                (
                    f"WORKSPACE_ROOT ({self.config.workspace_root}) 하위에서 "
                    ".git 또는 GEMINI.md가 있는 폴더를 찾지 못했습니다."
                ),
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("프로젝트 목록", callback_data=make_callback_data("menu", "list"))]]
                ),
            )
            return

        rows: list[list[InlineKeyboardButton]] = []
        lines = [
            f"{bold_html('[폴더 스캔]')} {escape_html(self.config.workspace_root)}",
            "버튼을 눌러 등록/해제하세요.",
        ]
        for idx, folder in enumerate(folders):
            existing = self.projects.find_by_path(folder)
            if existing:
                if existing.title:
                    status_html = f"등록됨({bold_html(existing.title)} / {escape_html(existing.alias)})"
                else:
                    status_html = f"등록됨({escape_html(existing.alias)})"
            else:
                status_html = "미등록"
            btn_label = f"{'해제' if existing else '등록'}: {folder.name}"
            if len(btn_label) > 36:
                btn_label = btn_label[:33] + "..."
            rows.append(
                [
                    InlineKeyboardButton(
                        btn_label,
                        callback_data=make_callback_data("scan", str(idx)),
                    )
                ]
            )
            lines.append(f"- {bold_html(folder.name)}: {status_html}")
        rows.append(
            [InlineKeyboardButton("프로젝트 목록", callback_data=make_callback_data("menu", "list"))]
        )
        await self._send_message(
            context.bot,
            chat_id,
            "\n".join(lines),
            reply_markup=InlineKeyboardMarkup(rows),
            is_html=True,
        )

    async def _send_all_git_status(self, context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> None:
        projects = sort_projects_for_display(
            self.projects.list_projects(), self.state.recent_aliases
        )
        if not projects:
            await self._send_message(context.bot, chat_id, "등록된 프로젝트가 없습니다.")
            return
        plain_sections = ["[전체 Git 상태]"]
        html_sections = [bold_html("[전체 Git 상태]")]
        for entry in projects:
            summary = await self.git.get_project_summary(entry.path)
            if not summary.is_repo:
                plain_sections.append(f"\n- {entry.display_label}: {summary.error}")
                html_sections.append(
                    f"\n- {format_project_label_html(entry)}: {escape_html(summary.error)}"
                )
            else:
                changed = len([ln for ln in summary.status_short.splitlines() if ln.strip()])
                last_commit = summary.last_commit or "(커밋 없음)"
                plain_sections.append(
                    f"\n- {entry.display_label} [{summary.branch}] "
                    f"변경 {changed}건 | {last_commit}"
                )
                html_sections.append(
                    f"\n- {format_project_label_html(entry)} [{escape_html(summary.branch)}] "
                    f"변경 {changed}건 | {escape_html(last_commit)}"
                )
        await self._send_long_text(
            context,
            chat_id,
            "\n".join(plain_sections),
            html_text="\n".join(html_sections),
            filename_prefix="git_status_all",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("프로젝트 목록", callback_data=make_callback_data("menu", "list"))]]
            ),
        )

    async def _prompt_commit_options(
        self, context: ContextTypes.DEFAULT_TYPE, chat_id: int, entry: ProjectEntry
    ) -> None:
        summary = await self.git.get_project_summary(entry.path)
        if not summary.is_repo:
            await self._send_message(
                context.bot,
                chat_id,
                f"{format_project_banner_html(entry)}\n{escape_html(summary.error)}",
                is_html=True,
            )
            return
        if summary.is_clean:
            await self._send_message(
                context.bot,
                chat_id,
                f"{format_project_banner_html(entry)}\n커밋할 변경 사항이 없습니다.",
                is_html=True,
            )
            return

        default_msg = suggest_commit_message(self.state.get_last_prompt(entry.alias))
        token = self.tokens.create(
            {"kind": "commit_choice", "alias": entry.alias, "default_msg": default_msg}
        )
        text = (
            f"{format_project_banner_html(entry)}\n"
            f"{bold_html('[Commit & Push 준비]')}\n"
            f"브랜치: {escape_html(summary.branch)}\n"
            f"제안 기본 메시지: {escape_html(default_msg)}\n\n"
            "커밋 메시지 방식을 선택하세요."
        )
        markup = InlineKeyboardMarkup(
            [
                self._build_project_banner_row(entry),
                [
                    InlineKeyboardButton(
                        "기본 메시지로 진행", callback_data=make_callback_data("cmsg:def", token)
                    )
                ],
                [
                    InlineKeyboardButton(
                        "agy로 커밋 메시지 생성", callback_data=make_callback_data("cmsg:ai", token)
                    )
                ],
                [
                    InlineKeyboardButton(
                        "커밋 메시지 직접 입력", callback_data=make_callback_data("cmsg:cus", token)
                    )
                ],
                [
                    InlineKeyboardButton(
                        "취소", callback_data=make_callback_data("cmsg:can", token)
                    )
                ],
            ]
        )
        await self._send_message(context.bot, chat_id, text, reply_markup=markup, is_html=True)

    async def _execute_commit_msg_generation(
        self,
        context: ContextTypes.DEFAULT_TYPE,
        chat_id: int,
        entry: ProjectEntry,
    ) -> None:
        try:
            await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
        except Exception:
            pass

        try:
            diff_context = await self.git.get_commit_context(entry.path)
            logger.info("[AGY COMMIT MSG START] proj=%s", entry.alias)
            generated, err = await self.agy.generate_commit_message(
                project=entry, diff_context=diff_context
            )
        except ProjectBusyError as exc:
            await self._send_message(
                context.bot,
                chat_id,
                f"{format_project_banner_html(entry)}\n{escape_html(str(exc))}",
                is_html=True,
            )
            return
        except Exception as exc:
            logger.exception("Unexpected error during commit message generation")
            await self._send_message(
                context.bot,
                chat_id,
                f"{format_project_banner_html(entry)}\n커밋 메시지 생성 중 오류: {escape_html(str(exc))}",
                is_html=True,
            )
            return

        if not generated:
            logger.warning("[AGY COMMIT MSG FAIL] proj=%s err=%s", entry.alias, err)
            await self._send_message(
                context.bot,
                chat_id,
                f"{format_project_banner_html(entry)}\n{escape_html(err)}\n다른 방식을 선택하세요.",
                is_html=True,
            )
            await self._prompt_commit_options(context, chat_id, entry)
            return

        logger.info(
            "[AGY COMMIT MSG OK] proj=%s | %s",
            entry.alias,
            format_log_preview(generated, max_len=120),
        )
        await self._send_push_confirmation(
            context, chat_id, entry, generated, source_label="agy 자동 생성"
        )

    async def _send_push_confirmation(
        self,
        context: ContextTypes.DEFAULT_TYPE,
        chat_id: int,
        entry: ProjectEntry,
        commit_message: str,
        *,
        source_label: str = "",
    ) -> None:
        summary = await self.git.get_project_summary(entry.path)
        if not summary.is_repo:
            await self._send_message(
                context.bot,
                chat_id,
                f"{format_project_banner_html(entry)}\n{escape_html(summary.error)}",
                is_html=True,
            )
            return
        if summary.is_clean:
            await self._send_message(
                context.bot,
                chat_id,
                f"{format_project_banner_html(entry)}\n커밋할 변경 사항이 없습니다.",
                is_html=True,
            )
            return

        token = self.tokens.create(
            {"kind": "confirm_push", "alias": entry.alias, "commit_msg": commit_message}
        )
        msg_header = f"커밋 메시지 ({source_label})" if source_label else "커밋 메시지"
        status_block = summary.status_short.strip() or "(없음)"
        plain_text = (
            f"{format_project_banner(entry)}\n"
            f"[Commit & Push 최종 확인]\n"
            f"브랜치: {summary.branch}\n"
            f"{msg_header}: {commit_message}\n\n"
            "대상 파일 (git status --short):\n"
            f"{status_block}\n\n"
            "5분 내에 확인을 누르면 git add -A, commit, push를 실행합니다."
        )
        html_text = (
            f"{format_project_banner_html(entry)}\n"
            f"{bold_html('[Commit & Push 최종 확인]')}\n"
            f"브랜치: {escape_html(summary.branch)}\n"
            f"{escape_html(msg_header)}: {escape_html(commit_message)}\n\n"
            f"{bold_html('대상 파일 (git status --short):')}\n"
            f"{escape_html(status_block)}\n\n"
            "5분 내에 확인을 누르면 git add -A, commit, push를 실행합니다."
        )
        markup = InlineKeyboardMarkup(
            [
                self._build_project_banner_row(entry),
                [
                    InlineKeyboardButton("확인", callback_data=make_callback_data("cfm:ok", token)),
                    InlineKeyboardButton("취소", callback_data=make_callback_data("cfm:no", token)),
                ],
                [
                    InlineKeyboardButton(
                        "agy로 다시 생성", callback_data=make_callback_data("cfm:regen", token)
                    ),
                    InlineKeyboardButton(
                        "커밋 메시지 직접 입력", callback_data=make_callback_data("cfm:edit", token)
                    ),
                ],
            ]
        )
        await self._send_long_text(
            context,
            chat_id,
            plain_text,
            html_text=html_text,
            filename_prefix=f"confirm_push_{entry.alias}",
            reply_markup=markup,
        )

    async def _send_revert_confirmation(
        self,
        context: ContextTypes.DEFAULT_TYPE,
        chat_id: int,
        entry: ProjectEntry,
    ) -> None:
        summary = await self.git.get_project_summary(entry.path)
        if not summary.is_repo:
            await self._send_message(
                context.bot,
                chat_id,
                f"{format_project_banner_html(entry)}\n{escape_html(summary.error)}",
                is_html=True,
            )
            return
        if summary.is_clean:
            await self._send_message(
                context.bot,
                chat_id,
                f"{format_project_banner_html(entry)}\n되돌릴 변경 사항이 없습니다.",
                is_html=True,
            )
            return

        token = self.tokens.create({"kind": "confirm_revert", "alias": entry.alias})
        status_block = summary.status_short.strip() or "(없음)"
        plain_text = (
            f"{format_project_banner(entry)}\n"
            f"[변경 취소 최종 확인]\n"
            f"브랜치: {summary.branch}\n\n"
            "보관(되돌리기) 대상 파일 (수정 및 신규 파일):\n"
            f"{status_block}\n\n"
            "git stash push -u 로 안전하게 보관하며 로컬에서 복구 가능합니다.\n"
            "5분 내에 확인을 눌러 진행하세요."
        )
        html_text = (
            f"{format_project_banner_html(entry)}\n"
            f"{bold_html('[변경 취소 최종 확인]')}\n"
            f"브랜치: {escape_html(summary.branch)}\n\n"
            f"{bold_html('보관(되돌리기) 대상 파일 (수정 및 신규 파일):')}\n"
            f"{escape_html(status_block)}\n\n"
            "git stash push -u 로 안전하게 보관하며 로컬에서 복구 가능합니다.\n"
            "5분 내에 확인을 눌러 진행하세요."
        )
        markup = InlineKeyboardMarkup(
            [
                self._build_project_banner_row(entry),
                [
                    InlineKeyboardButton("확인", callback_data=make_callback_data("cfm:ok", token)),
                    InlineKeyboardButton("취소", callback_data=make_callback_data("cfm:no", token)),
                ],
            ]
        )
        await self._send_long_text(
            context,
            chat_id,
            plain_text,
            html_text=html_text,
            filename_prefix=f"confirm_revert_{entry.alias}",
            reply_markup=markup,
        )

    @staticmethod
    def _format_remote_status_messages(
        entry: ProjectEntry, remote: GitRemoteStatus
    ) -> tuple[str, str]:
        plain_lines = [
            format_project_banner(entry),
            "[원격 저장소 상태]",
        ]
        html_lines = [
            format_project_banner_html(entry),
            bold_html("[원격 저장소 상태]"),
        ]

        if not remote.is_repo:
            err = remote.error or "Git 저장소가 아닙니다."
            plain_lines.append(err)
            html_lines.append(escape_html(err))
            return "\n".join(plain_lines), "\n".join(html_lines)

        branch_label = remote.branch or "(unknown)"
        upstream_label = remote.upstream or "(미설정)"
        worktree_label = "깨끗함" if remote.is_clean else "미커밋 변경 있음"
        plain_lines.extend(
            [
                f"브랜치: {branch_label} (원격: {upstream_label})",
                f"작업 트리: {worktree_label}",
            ]
        )
        html_lines.extend(
            [
                f"브랜치: {bold_html(branch_label)} (원격: {escape_html(upstream_label)})",
                f"작업 트리: {escape_html(worktree_label)}",
            ]
        )

        if remote.error:
            plain_lines.extend(["", remote.error])
            html_lines.extend(["", escape_html(remote.error)])
            return "\n".join(plain_lines), "\n".join(html_lines)

        summary_line = remote.sync_summary()
        plain_lines.append(f"동기화: {summary_line}")
        html_lines.append(f"동기화: {bold_html(summary_line)}")

        if remote.incoming_commits:
            shown = len(remote.incoming_commits)
            commit_header = f"원격 새 커밋 ({remote.behind}건 중 최근 {shown}건):" if remote.behind > shown else f"원격 새 커밋 ({remote.behind}건):"
            plain_lines.extend(["", commit_header])
            html_lines.extend(["", bold_html(commit_header)])
            for line in remote.incoming_commits:
                plain_lines.append(f"- {line}")
                html_lines.append(f"- {escape_html(line)}")
            if remote.behind > shown:
                extra = f"... 외 {remote.behind - shown}건"
                plain_lines.append(extra)
                html_lines.append(escape_html(extra))

        if remote.can_fast_forward_pull:
            guide = "5분 내에 [Pull 실행]을 누르면 git pull --ff-only로 원격 변경 사항을 반영합니다."
            plain_lines.extend(["", guide])
            html_lines.extend(["", escape_html(guide)])
        elif remote.behind > 0 and not remote.is_clean and not remote.is_diverged:
            guide = (
                "로컬에 커밋되지 않은 변경 사항이 있어 자동 Pull을 보류했습니다.\n"
                "[Commit & Push] 또는 [변경 취소]로 정리한 뒤 다시 [원격 확인 / Pull]을 눌러 주세요."
            )
            plain_lines.extend(["", guide])
            html_lines.extend(["", escape_html(guide)])
        elif remote.is_diverged:
            guide = (
                "충돌 방지를 위해 분기된 브랜치는 자동 Pull을 실행하지 않습니다.\n"
                "로컬 PC에서 직접 merge 또는 rebase 후 다시 확인하세요."
            )
            plain_lines.extend(["", guide])
            html_lines.extend(["", escape_html(guide)])

        return "\n".join(plain_lines), "\n".join(html_lines)

    async def _send_remote_status(
        self,
        context: ContextTypes.DEFAULT_TYPE,
        chat_id: int,
        entry: ProjectEntry,
    ) -> None:
        try:
            await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
        except Exception:
            pass

        try:
            remote = await self.git.check_remote_status(entry.path)
        except ProjectBusyError as exc:
            await self._send_message(
                context.bot,
                chat_id,
                f"{format_project_banner_html(entry)}\n{escape_html(str(exc))}",
                is_html=True,
            )
            return
        except Exception as exc:
            logger.exception("Unexpected error during remote git status check")
            await self._send_message(
                context.bot,
                chat_id,
                f"{format_project_banner_html(entry)}\n원격 상태 확인 중 오류: {escape_html(str(exc))}",
                is_html=True,
            )
            return

        logger.info(
            "[GIT REMOTE] proj=%s branch=%s upstream=%s ahead=%d behind=%d clean=%s err=%s",
            entry.alias,
            remote.branch,
            remote.upstream,
            remote.ahead,
            remote.behind,
            remote.is_clean,
            format_log_preview(remote.error, max_len=120) if remote.error else "",
        )

        plain_text, html_text = self._format_remote_status_messages(entry, remote)
        if remote.can_fast_forward_pull:
            token = self.tokens.create({"kind": "confirm_pull", "alias": entry.alias})
            markup = InlineKeyboardMarkup(
                [
                    self._build_project_banner_row(entry),
                    [
                        InlineKeyboardButton(
                            "Pull 실행", callback_data=make_callback_data("cfm:ok", token)
                        ),
                        InlineKeyboardButton(
                            "취소", callback_data=make_callback_data("cfm:no", token)
                        ),
                    ],
                ]
            )
        elif remote.behind > 0 and not remote.is_clean and not remote.is_diverged:
            alias = entry.alias
            markup = InlineKeyboardMarkup(
                [
                    self._build_project_banner_row(entry),
                    [
                        InlineKeyboardButton(
                            "Diff 보기", callback_data=make_callback_data("act:diff", alias)
                        ),
                        InlineKeyboardButton(
                            "원격 다시 확인", callback_data=make_callback_data("act:remote", alias)
                        ),
                    ],
                    [
                        InlineKeyboardButton(
                            "Commit & Push", callback_data=make_callback_data("act:push", alias)
                        ),
                        InlineKeyboardButton(
                            "변경 취소", callback_data=make_callback_data("act:rev", alias)
                        ),
                    ],
                    [
                        InlineKeyboardButton(
                            "프로젝트 목록", callback_data=make_callback_data("menu", "list")
                        ),
                    ],
                ]
            )
        else:
            markup = self._build_project_keyboard(
                entry, self.state.is_new_session_armed(entry.alias)
            )

        await self._send_long_text(
            context,
            chat_id,
            plain_text,
            html_text=html_text,
            filename_prefix=f"remote_{entry.alias}",
            reply_markup=markup,
        )

    async def _execute_agy_task(
        self,
        context: ContextTypes.DEFAULT_TYPE,
        chat_id: int,
        entry: ProjectEntry,
        prompt: str,
        use_continue: bool,
        stop_token: str,
        running_msg: Any,
    ) -> None:
        async def on_typing() -> None:
            await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)

        async def on_progress(elapsed_sec: int) -> None:
            await self._send_message(
                context.bot,
                chat_id,
                f"{format_project_banner_html(entry)}\n{bold_html('[진행 중]')} 경과 {elapsed_sec}초",
                is_html=True,
            )

        logger.info(
            "[AGY START] proj=%s continue=%s mode=%s | %s",
            entry.alias,
            use_continue,
            self.config.effective_agy_mode_label(),
            format_log_preview(prompt, secret_token=self.config.telegram_bot_token),
        )
        try:
            result: AgyResult = await self.agy.run(
                project=entry,
                user_prompt=prompt,
                use_continue=use_continue,
                stop_token=stop_token,
                on_progress=on_progress,
                on_typing=on_typing,
            )
        except ProjectBusyError as exc:
            await self._safe_clear_markup(running_msg)
            self._running_stop_tokens.pop(stop_token, None)
            self.tokens.revoke(stop_token)
            await self._send_message(context.bot, chat_id, str(exc))
            return
        except Exception as exc:
            logger.exception("Unexpected error during agy execution")
            await self._safe_clear_markup(running_msg)
            self._running_stop_tokens.pop(stop_token, None)
            self.tokens.revoke(stop_token)
            await self._send_message(
                context.bot,
                chat_id,
                f"{bold_html('[실행 오류]')} {format_project_label_html(entry)}: {escape_html(str(exc))}",
                is_html=True,
            )
            return

        logger.info(
            "[AGY DONE] proj=%s rc=%s aborted=%s timeout=%s perm_blocked=%s fallback=%s elapsed=%.1fs",
            entry.alias,
            result.returncode,
            result.aborted,
            result.timed_out,
            result.permission_blocked,
            result.fallback_to_new,
            result.elapsed_sec,
        )

        await self._safe_clear_markup(running_msg)
        self._running_stop_tokens.pop(stop_token, None)
        self.tokens.revoke(stop_token)

        # One-shot new session always returns to continue mode after execution
        if not use_continue:
            self.state.set_new_session_armed(entry.alias, False)

        diff_stat = await self.git.get_diff_stat(entry.path)
        elapsed_label = f"{result.elapsed_sec:.1f}초"
        label_plain = entry.display_label
        label_html = format_project_label_html(entry)

        if result.aborted:
            status_line = f"[중단됨] {label_plain} — {elapsed_label}"
            status_line_html = f"{bold_html('[중단됨]')} {label_html} — {elapsed_label}"
        elif result.timed_out:
            status_line = (
                f"[타임아웃] {label_plain} — "
                f"{self.config.default_timeout_sec}초 초과로 종료됨"
            )
            status_line_html = (
                f"{bold_html('[타임아웃]')} {label_html} — "
                f"{self.config.default_timeout_sec}초 초과로 종료됨"
            )
        elif result.permission_blocked:
            perm_guide = (
                "도구 권한 승인이 필요해 작업이 중단되었습니다.\n"
                "Windows 10에서는 .env에 AGY_MODE=accept-edits "
                "(터미널 명령까지 허용 시 AGY_SKIP_PERMISSIONS=true) 설정을 사용하세요."
            )
            status_line = f"[권한 차단] {label_plain} — {elapsed_label}\n{perm_guide}"
            status_line_html = (
                f"{bold_html('[권한 차단]')} {label_html} — {elapsed_label}\n"
                f"{escape_html(perm_guide)}"
            )
        elif result.returncode == 0:
            mode_note = " (이전 대화 없음 -> 새 대화로 자동 전환)" if result.fallback_to_new else ""
            status_line = f"[완료] {label_plain} — {elapsed_label}{mode_note}"
            status_line_html = (
                f"{bold_html('[완료]')} {label_html} — {elapsed_label}{escape_html(mode_note)}"
            )
        else:
            fail_tag = f"[실패 (exit={result.returncode})]"
            status_line = f"{fail_tag} {label_plain} — {elapsed_label}"
            status_line_html = f"{bold_html(fail_tag)} {label_html} — {elapsed_label}"

        body_parts = [format_project_banner(entry), status_line]
        html_parts = [format_project_banner_html(entry), status_line_html]
        if result.output:
            body_parts.append("\n[agy 응답]\n" + result.output)
            html_parts.append(
                f"\n{bold_html('[agy 응답]')}\n" + format_rich_text_to_html(result.output)
            )
        if result.stderr and (result.returncode != 0 or not result.output):
            body_parts.append("\n[stderr]\n" + result.stderr)
            html_parts.append(f"\n{bold_html('[stderr]')}\n" + escape_html(result.stderr))
        body_parts.append("\n[변경 요약]\n" + diff_stat)
        html_parts.append(
            f"\n{bold_html('[변경 요약]')}\n" + format_diff_text_to_html(diff_stat)
        )

        await self._send_long_text(
            context,
            chat_id,
            "\n".join(body_parts),
            html_text="\n".join(html_parts),
            filename_prefix=f"agy_{entry.alias}",
            reply_markup=self._build_done_keyboard(entry),
        )

    # ------------------------------------------------------------------
    # Telegram Handlers
    # ------------------------------------------------------------------

    async def cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed_update(update):
            return
        chat_id = update.effective_chat.id  # type: ignore[union-attr]
        raw_text = update.effective_message.text if update.effective_message else "/start"
        logger.info("[TG IN] CMD chat=%s | %s", chat_id, format_log_preview(raw_text))
        await self._send_main_menu(context, chat_id)

    async def cmd_add(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed_update(update):
            return
        chat_id = update.effective_chat.id  # type: ignore[union-attr]
        raw_text = update.effective_message.text if update.effective_message else ""
        logger.info("[TG IN] CMD chat=%s | %s", chat_id, format_log_preview(raw_text))
        try:
            alias, raw_path, title = parse_add_command_with_title(raw_text)
            entry = self.projects.add(alias=alias, raw_path=raw_path, title=title)
        except ValueError as exc:
            await self._send_message(context.bot, chat_id, str(exc))
            return
        selected_alias = self.state.selected_alias
        selected_entry = self.projects.get(selected_alias) if selected_alias else None
        title_line = f"\n별칭: {bold_html(entry.title)}" if entry.title else ""
        await self._send_message(
            context.bot,
            chat_id,
            (
                f"{bold_html('[프로젝트 등록 완료]')}\n"
                f"표시 이름: {format_project_label_html(entry)}{title_line}\n"
                f"폴더명: {bold_html(entry.folder_name)} (ID: {escape_html(entry.alias)})\n"
                f"경로: {escape_html(entry.path)}"
            ),
            reply_markup=self._build_main_menu_keyboard(
                self.projects.list_projects(), selected_entry, self.state.recent_aliases
            ),
            is_html=True,
        )

    async def cmd_title(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed_update(update):
            return
        chat_id = update.effective_chat.id  # type: ignore[union-attr]
        raw_text = update.effective_message.text if update.effective_message else ""
        logger.info("[TG IN] CMD chat=%s | %s", chat_id, format_log_preview(raw_text))
        try:
            alias, title = parse_title_command_args(raw_text)
            entry = self.projects.update_title(alias, title)
        except ValueError as exc:
            await self._send_message(context.bot, chat_id, str(exc))
            return
        msg = (
            f"{format_project_banner_html(entry)}\n"
            + (
                f"별칭을 저장했습니다: {bold_html(entry.title)}\n목록 표시: {format_project_label_html(entry)}"
                if entry.title
                else "별칭을 삭제했습니다."
            )
        )
        await self._send_message(
            context.bot,
            chat_id,
            msg,
            reply_markup=self._build_project_keyboard(
                entry, self.state.is_new_session_armed(entry.alias)
            ),
            is_html=True,
        )

    async def cmd_del(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed_update(update):
            return
        chat_id = update.effective_chat.id  # type: ignore[union-attr]
        raw_text = update.effective_message.text if update.effective_message else "/del"
        logger.info("[TG IN] CMD chat=%s | %s", chat_id, format_log_preview(raw_text))
        if not context.args:
            await self._send_message(context.bot, chat_id, "사용법: /del <별칭>")
            return
        alias = context.args[0].strip()
        try:
            removed = self.projects.delete(alias)
        except ValueError as exc:
            await self._send_message(context.bot, chat_id, str(exc))
            return
        if self.state.selected_alias and self.state.selected_alias.lower() == removed.alias.lower():
            self.state.set_selected(None)
        self.state.remove_recent(removed.alias)
        await self._send_message(
            context.bot,
            chat_id,
            (
                f"{bold_html('[프로젝트 제거 완료]')} (로컬 폴더는 유지됨)\n"
                f"표시 이름: {format_project_label_html(removed)}\n"
                f"폴더명: {bold_html(removed.folder_name)} (ID: {escape_html(removed.alias)})\n"
                f"경로: {escape_html(removed.path)}"
            ),
            is_html=True,
        )

    async def cmd_reload(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed_update(update):
            return
        chat_id = update.effective_chat.id  # type: ignore[union-attr]
        logger.info("[TG IN] CMD chat=%s | /reload", chat_id)
        try:
            loaded = self.projects.load()
        except Exception as exc:
            await self._send_message(context.bot, chat_id, f"projects.json 읽기 실패: {exc}")
            return
        selected_alias = self.state.selected_alias
        selected_entry = self.projects.get(selected_alias) if selected_alias else None
        await self._send_message(
            context.bot,
            chat_id,
            f"{bold_html('[프로젝트 목록 갱신]')} projects.json을 다시 불러왔습니다. (등록 {len(loaded)}개)",
            reply_markup=self._build_main_menu_keyboard(
                loaded, selected_entry, self.state.recent_aliases
            ),
            is_html=True,
        )

    async def cmd_config(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed_update(update):
            return
        chat_id = update.effective_chat.id  # type: ignore[union-attr]
        logger.info("[TG IN] CMD chat=%s | /config", chat_id)
        await self._send_config_menu(context, chat_id)

    async def cmd_set(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed_update(update):
            return
        chat_id = update.effective_chat.id  # type: ignore[union-attr]
        raw_text = update.effective_message.text if update.effective_message else "/set"
        logger.info("[TG IN] CMD chat=%s | %s", chat_id, format_log_preview(raw_text))

        if not context.args:
            help_text = (
                f"{bold_html('[임시 설정 변경 사용법]')}\n"
                "- /set mode accept-edits (accept-edits | auto | plan | default)\n"
                "- /set effort high (low | medium | high | xhigh | max | -)\n"
                "- /set model <모델명> (기본 모델 복원: -)\n"
                "- /set timeout 600 (10 이상 정수 초)\n"
                "- /set progress 60 (0 이상 정수 초)\n"
                "- /set sandbox true|false\n"
                "- /set skip true|false (권한 자동 승인)\n"
                "- /set reload true|false (AUTO_RELOAD)\n"
                "- /set notify true|false (NOTIFY_LIFECYCLE)\n"
                "- /set reset [항목] (.env 원본 값으로 복원)\n\n"
                ".env 파일은 수정되지 않으며 재시작 시 원본 값으로 돌아갑니다."
            )
            await self._send_message(
                context.bot,
                chat_id,
                help_text,
                reply_markup=self._build_config_keyboard(),
                is_html=True,
            )
            return

        try:
            key, val = parse_set_command_args(raw_text)
        except ValueError as exc:
            await self._send_message(context.bot, chat_id, str(exc))
            return

        if key == "reset":
            try:
                changed = self.runtime_config.reset(val)
            except ValueError as exc:
                await self._send_message(context.bot, chat_id, str(exc))
                return
            self._sync_runtime_config()
            logger.info("[CONFIG RESET] target=%s changed=%s", val or "all", changed)
            notice = (
                f"임시 설정을 .env 원본 값으로 복원했습니다: {', '.join(changed)}"
                if changed
                else "이미 .env 원본 값과 동일합니다."
            )
            await self._send_message(context.bot, chat_id, notice)
            await self._send_config_menu(context, chat_id)
            return

        assert val is not None
        try:
            field_name, env_key = resolve_runtime_setting_key(key)
            parsed = parse_runtime_setting_value(field_name, val)
        except ValueError as exc:
            await self._send_message(context.bot, chat_id, str(exc))
            return

        if (
            field_name == "agy_skip_permissions"
            and parsed is True
            and not self.config.agy_skip_permissions
        ):
            await self._send_skip_permissions_confirmation(context, chat_id)
            return

        env_key, old_val, new_val = self.runtime_config.set_value(key, val)
        self._sync_runtime_config()
        logger.info("[CONFIG SET] key=%s old=%r new=%r", env_key, old_val, new_val)
        await self._send_message(
            context.bot,
            chat_id,
            (
                f"{bold_html('[임시 설정 변경]')} {escape_html(env_key)}: "
                f"{escape_html(format_setting_value(field_name, old_val))} → "
                f"{bold_html(format_setting_value(field_name, new_val))}\n"
                "(재시작 시 .env 원본 값으로 복원됩니다.)"
            ),
            is_html=True,
        )
        await self._send_config_menu(context, chat_id)

    async def cmd_cancel(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed_update(update):
            return
        chat_id = update.effective_chat.id  # type: ignore[union-attr]
        logger.info("[TG IN] CMD chat=%s | /cancel", chat_id)
        state, _ = self.chat_state.get()
        if state == ChatStateManager.AWAITING_COMMIT_MSG:
            self.chat_state.clear()
            await self._send_message(
                context.bot,
                chat_id,
                "커밋 메시지 입력 대기를 취소했습니다. 일반 명령 모드로 복귀했습니다.",
            )
        elif state == ChatStateManager.AWAITING_PROJECT_TITLE:
            self.chat_state.clear()
            await self._send_message(
                context.bot,
                chat_id,
                "프로젝트 별칭 입력 대기를 취소했습니다. 일반 명령 모드로 복귀했습니다.",
            )
        elif state == ChatStateManager.AWAITING_MODEL_NAME:
            self.chat_state.clear()
            await self._send_message(
                context.bot,
                chat_id,
                "모델명 입력 대기를 취소했습니다. 일반 명령 모드로 복귀했습니다.",
            )
        else:
            await self._send_message(context.bot, chat_id, "취소할 입력 대기 상태가 없습니다.")

    async def cmd_restart(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed_update(update):
            return
        chat_id = update.effective_chat.id  # type: ignore[union-attr]
        logger.info("[TG IN] CMD chat=%s | /restart", chat_id)
        if self.lock_manager.any_busy():
            await self._send_message(
                context.bot,
                chat_id,
                "현재 실행 중인 작업(agy 또는 Git)이 있습니다. 완료 후 /restart 를 다시 입력하세요.",
            )
            return
        self.exit_code = EXIT_CODE_RESTART
        self.shutdown_reason = "텔레그램 /restart 명령"
        context.application.stop_running()

    async def on_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed_update(update):
            return
        query = update.callback_query
        if query is None:
            return
        await query.answer()
        chat_id = update.effective_chat.id  # type: ignore[union-attr]
        data = query.data or ""
        logger.info("[TG IN] BTN chat=%s | data=%s", chat_id, data)

        if data == "menu:list":
            await self._send_main_menu(context, chat_id)
            return
        if data == "menu:scan":
            await self._send_scan_list(context, chat_id)
            return
        if data == "menu:gitall":
            await self._send_all_git_status(context, chat_id)
            return
        if data == "menu:cfg":
            await self._send_config_menu(context, chat_id)
            return

        if data.startswith("pc:"):
            parts = data.split(":", 2)
            if len(parts) < 2:
                return
            pc_action = parts[1]
            if pc_action in ("status", "refresh"):
                await self._send_pc_status(context, chat_id)
                return
            if pc_action == "power":
                await self._send_power_scheme_picker(context, chat_id)
                return
            if pc_action == "set" and len(parts) == 3:
                await self._handle_set_power_scheme(context, chat_id, parts[2])
                return
            return

        if data.startswith("cfg:"):
            parts = data.split(":", 3)
            if len(parts) < 3:
                return
            action = parts[1]
            if action == "menu":
                submenu = parts[2]
                if submenu == "mode":
                    await self._send_message(
                        context.bot,
                        chat_id,
                        f"{bold_html('[AGY_MODE 선택]')}\n현재: {escape_html(self.config.effective_agy_mode_label())}\n(Windows 10에서는 accept-edits 권장)",
                        reply_markup=self._build_mode_keyboard(),
                        is_html=True,
                    )
                elif submenu == "effort":
                    await self._send_message(
                        context.bot,
                        chat_id,
                        f"{bold_html('[AGY_EFFORT 선택]')}\n현재: {escape_html(self.config.agy_effort or '(기본값)')}",
                        reply_markup=self._build_effort_keyboard(),
                        is_html=True,
                    )
                elif submenu == "timeout":
                    await self._send_message(
                        context.bot,
                        chat_id,
                        f"{bold_html('[DEFAULT_TIMEOUT_SEC 선택]')}\n현재: {self.config.default_timeout_sec}초",
                        reply_markup=self._build_timeout_keyboard(),
                        is_html=True,
                    )
                elif submenu == "model":
                    context.application.create_task(
                        self._send_model_picker(context, chat_id)
                    )
                return

            if action == "pickmodel":
                try:
                    idx = int(parts[2])
                    model_id, display_name = self._model_cache[idx]
                except (ValueError, IndexError):
                    await self._send_message(
                        context.bot,
                        chat_id,
                        "모델 목록이 만료되었습니다. [모델 변경]을 다시 눌러 주세요.",
                        reply_markup=InlineKeyboardMarkup(
                            [[InlineKeyboardButton("설정으로 돌아가기", callback_data=make_callback_data("menu", "cfg"))]]
                        ),
                    )
                    return
                env_key, old_val, new_val = self.runtime_config.set_value("model", model_id)
                self._sync_runtime_config()
                logger.info("[CONFIG SET] key=%s old=%r new=%r", env_key, old_val, new_val)
                await self._send_message(
                    context.bot,
                    chat_id,
                    (
                        f"{bold_html('[임시 설정 변경]')} {escape_html(env_key)}\n"
                        f"{escape_html(format_setting_value('agy_model', old_val))} → "
                        f"{bold_html(display_name)} ({escape_html(model_id)})\n"
                        "(재시작 시 .env 원본 값으로 복원됩니다.)"
                    ),
                    is_html=True,
                )
                await self._send_config_menu(context, chat_id)
                return

            if action == "input" and parts[2] == "model":
                self.chat_state.set_awaiting_model()
                await self._send_message(
                    context.bot,
                    chat_id,
                    (
                        f"{bold_html('[AGY_MODEL 직접 입력]')}\n"
                        f"현재 모델: {escape_html(self.config.agy_model or '(기본 모델)')}\n\n"
                        "적용할 모델명을 입력하세요.\n"
                        "(기본 모델 복원: - / 취소: /cancel)"
                    ),
                    is_html=True,
                )
                return

            if action == "set" and len(parts) == 4:
                key, value = parts[2], parts[3]
                try:
                    field_name, env_key = resolve_runtime_setting_key(key)
                    parsed = parse_runtime_setting_value(field_name, value)
                except ValueError as exc:
                    await self._send_message(context.bot, chat_id, str(exc))
                    return
                if (
                    field_name == "agy_skip_permissions"
                    and parsed is True
                    and not self.config.agy_skip_permissions
                ):
                    await self._send_skip_permissions_confirmation(context, chat_id)
                    return
                env_key, old_val, new_val = self.runtime_config.set_value(key, value)
                self._sync_runtime_config()
                logger.info("[CONFIG SET] key=%s old=%r new=%r", env_key, old_val, new_val)
                await self._send_message(
                    context.bot,
                    chat_id,
                    (
                        f"{bold_html('[임시 설정 변경]')} {escape_html(env_key)}: "
                        f"{escape_html(format_setting_value(field_name, old_val))} → "
                        f"{bold_html(format_setting_value(field_name, new_val))}"
                    ),
                    is_html=True,
                )
                await self._send_config_menu(context, chat_id)
                return

            if action == "toggle":
                key = parts[2]
                toggle_map = {
                    "skip": ("agy_skip_permissions", self.config.agy_skip_permissions),
                    "sandbox": ("agy_sandbox", self.config.agy_sandbox),
                    "reload": ("auto_reload", self.config.auto_reload),
                    "notify": ("notify_lifecycle", self.config.notify_lifecycle),
                }
                if key not in toggle_map:
                    return
                field_name, cur_bool = toggle_map[key]
                new_bool = not cur_bool
                if key == "skip" and new_bool:
                    await self._send_skip_permissions_confirmation(context, chat_id)
                    return
                env_key, old_val, new_val = self.runtime_config.set_value(
                    key, "true" if new_bool else "false"
                )
                self._sync_runtime_config()
                logger.info("[CONFIG SET] key=%s old=%r new=%r", env_key, old_val, new_val)
                await self._send_message(
                    context.bot,
                    chat_id,
                    (
                        f"{bold_html('[임시 설정 변경]')} {escape_html(env_key)}: "
                        f"{escape_html(format_setting_value(field_name, old_val))} → "
                        f"{bold_html(format_setting_value(field_name, new_val))}"
                    ),
                    is_html=True,
                )
                await self._send_config_menu(context, chat_id)
                return

            if action == "reset":
                changed = self.runtime_config.reset()
                self._sync_runtime_config()
                logger.info("[CONFIG RESET] target=all changed=%s", changed)
                notice = (
                    f"임시 설정을 .env 원본 값으로 복원했습니다: {', '.join(changed)}"
                    if changed
                    else "이미 .env 원본 값과 동일합니다."
                )
                await self._send_message(context.bot, chat_id, notice)
                await self._send_config_menu(context, chat_id)
                return

        if data.startswith("proj:"):
            alias = data.split(":", 1)[1]
            entry = self.projects.get(alias)
            if entry is None:
                await self._send_message(
                    context.bot, chat_id, f"등록되지 않은 프로젝트입니다: {alias}"
                )
                return
            await self._send_project_detail(context, chat_id, entry)
            return

        if data.startswith("scan:"):
            idx_raw = data.split(":", 1)[1]
            try:
                idx = int(idx_raw)
                folder = self._scan_cache[idx]
            except (ValueError, IndexError):
                await self._send_message(
                    context.bot,
                    chat_id,
                    "스캔 목록이 만료되었습니다. [폴더 스캔]을 다시 실행하세요.",
                )
                return
            try:
                registered, entry = self.projects.toggle_scanned_folder(folder)
            except ValueError as exc:
                await self._send_message(context.bot, chat_id, str(exc))
                return
            if not registered:
                if (
                    self.state.selected_alias
                    and self.state.selected_alias.lower() == entry.alias.lower()
                ):
                    self.state.set_selected(None)
                self.state.remove_recent(entry.alias)
            action = "등록" if registered else "해제"
            reg_markup = (
                InlineKeyboardMarkup(
                    [
                        self._build_project_banner_row(entry),
                        [
                            InlineKeyboardButton(
                                "별칭 입력", callback_data=make_callback_data("act:title", entry.alias)
                            )
                        ],
                    ]
                )
                if registered
                else None
            )
            await self._send_message(
                context.bot,
                chat_id,
                (
                    f"{bold_html(f'[프로젝트 {action} 완료]')} {format_project_label_html(entry)} (ID: {escape_html(entry.alias)})\n"
                    f"폴더명: {bold_html(entry.folder_name)}\n"
                    f"경로: {escape_html(entry.path)}"
                ),
                reply_markup=reg_markup,
                is_html=True,
            )
            await self._send_scan_list(context, chat_id)
            return

        if data.startswith("act:"):
            parts = data.split(":", 2)
            if len(parts) != 3:
                return
            action, alias = parts[1], parts[2]
            entry = self.projects.get(alias)
            if entry is None:
                await self._send_message(
                    context.bot, chat_id, f"등록되지 않은 프로젝트입니다: {alias}"
                )
                return
            if action == "status":
                await self._send_project_detail(context, chat_id, entry)
                return
            if action == "remote":
                if self.lock_manager.is_busy(entry.path):
                    await self._send_message(
                        context.bot,
                        chat_id,
                        f"{format_project_banner_html(entry)}\n작업이 실행 중입니다. 완료 후 시도하세요.",
                        is_html=True,
                    )
                    return
                context.application.create_task(
                    self._send_remote_status(context, chat_id, entry)
                )
                return
            if action == "diff":
                detail = await self.git.get_diff_detail(entry.path)
                await self._send_long_text(
                    context,
                    chat_id,
                    f"{format_project_banner(entry)}\n[Diff 상세]\n\n{detail}",
                    html_text=(
                        f"{format_project_banner_html(entry)}\n"
                        f"{bold_html('[Diff 상세]')}\n\n"
                        f"{format_diff_text_to_html(detail)}"
                    ),
                    filename_prefix=f"diff_{entry.alias}",
                    reply_markup=self._build_done_keyboard(entry),
                )
                return
            if action in ("title", "desc"):
                self.chat_state.set_awaiting_title(entry.alias)
                current_title_html = bold_html(entry.title) if entry.title else "(미설정)"
                await self._send_message(
                    context.bot,
                    chat_id,
                    (
                        f"{format_project_banner_html(entry)}\n"
                        f"{bold_html('[별칭 설정]')}\n"
                        f"현재 별칭: {current_title_html}\n"
                        f"폴더명: {bold_html(entry.folder_name)}\n\n"
                        f"목록에 먼저 표시할 짧은 별칭을 {MAX_TITLE_LEN}자 이내로 입력하세요.\n"
                        "(별칭 삭제: - / 취소: /cancel)"
                    ),
                    is_html=True,
                )
                return
            if action == "new":
                armed = not self.state.is_new_session_armed(entry.alias)
                self.state.set_new_session_armed(entry.alias, armed)
                msg = (
                    f"{format_project_banner_html(entry)}\n"
                    "다음 1회 실행을 새 대화 모드로 전환했습니다.\n"
                    "실행 시 루트의 HANDOFF.md / GEMINI.md가 있으면 먼저 읽도록 안내하며, "
                    "완료 후 자동으로 이어가기 모드(-c)로 복귀합니다."
                    if armed
                    else f"{format_project_banner_html(entry)}\n새 대화 예약을 해제하고 이어가기 모드(-c)로 유지합니다."
                )
                await self._send_message(
                    context.bot,
                    chat_id,
                    msg,
                    reply_markup=self._build_project_keyboard(entry, armed),
                    is_html=True,
                )
                return
            if action == "push":
                if self.lock_manager.is_busy(entry.path):
                    await self._send_message(
                        context.bot,
                        chat_id,
                        f"{format_project_banner_html(entry)}\n작업이 실행 중입니다. 완료 후 시도하세요.",
                        is_html=True,
                    )
                    return
                await self._prompt_commit_options(context, chat_id, entry)
                return
            if action == "rev":
                if self.lock_manager.is_busy(entry.path):
                    await self._send_message(
                        context.bot,
                        chat_id,
                        f"{format_project_banner_html(entry)}\n작업이 실행 중입니다. 완료 후 시도하세요.",
                        is_html=True,
                    )
                    return
                await self._send_revert_confirmation(context, chat_id, entry)
                return

        if data.startswith("cmsg:"):
            parts = data.split(":", 2)
            if len(parts) != 3:
                return
            choice, token = parts[1], parts[2]
            payload, err = self.tokens.consume(token)
            await self._safe_clear_markup(query.message)
            if err or payload is None:
                await self._send_message(
                    context.bot, chat_id, err or "유효하지 않은 요청입니다."
                )
                return
            if choice == "can":
                await self._send_message(context.bot, chat_id, "Commit & Push를 취소했습니다.")
                return
            entry = self.projects.get(str(payload.get("alias", "")))
            if entry is None:
                await self._send_message(context.bot, chat_id, "프로젝트를 찾을 수 없습니다.")
                return
            if choice == "def":
                await self._send_push_confirmation(
                    context,
                    chat_id,
                    entry,
                    str(payload.get("default_msg", "Update via vibe-bot")),
                    source_label="기본 제안",
                )
                return
            if choice == "ai":
                if self.lock_manager.is_busy(entry.path):
                    await self._send_message(
                        context.bot,
                        chat_id,
                        f"{format_project_banner_html(entry)}\n작업이 실행 중입니다. 완료 후 시도하세요.",
                        is_html=True,
                    )
                    return
                await self._send_message(
                    context.bot,
                    chat_id,
                    f"{format_project_banner_html(entry)}\n{bold_html('[커밋 메시지 생성 중]')} agy가 변경 사항을 분석하고 있습니다...",
                    is_html=True,
                )
                context.application.create_task(
                    self._execute_commit_msg_generation(context, chat_id, entry)
                )
                return
            if choice == "cus":
                self.chat_state.set_awaiting_commit(entry.alias)
                await self._send_message(
                    context.bot,
                    chat_id,
                    (
                        f"{format_project_banner_html(entry)}\n"
                        "커밋 메시지를 텍스트로 입력하세요.\n"
                        "다음 메시지 1회는 agy 실행이 아닌 커밋 메시지로 사용됩니다. "
                        "취소하려면 /cancel 을 입력하세요."
                    ),
                    is_html=True,
                )
                return

        if data.startswith("cfm:"):
            parts = data.split(":", 2)
            if len(parts) != 3:
                return
            decision, token = parts[1], parts[2]
            payload, err = self.tokens.consume(token)
            await self._safe_clear_markup(query.message)
            if err or payload is None:
                await self._send_message(
                    context.bot, chat_id, err or "유효하지 않은 요청입니다."
                )
                return
            kind = payload.get("kind")
            if kind == "confirm_skip_perm":
                if decision != "ok":
                    await self._send_message(
                        context.bot, chat_id, "권한 자동 승인 전환을 취소했습니다."
                    )
                    return
                env_key, old_val, new_val = self.runtime_config.set_value("skip", "true")
                self._sync_runtime_config()
                logger.info("[CONFIG SET] key=%s old=%r new=%r", env_key, old_val, new_val)
                await self._send_message(
                    context.bot,
                    chat_id,
                    (
                        f"{bold_html('[임시 설정 변경]')} {escape_html(env_key)}: "
                        f"{escape_html(format_setting_value('agy_skip_permissions', old_val))} → "
                        f"{bold_html('true')}\n"
                        "(재시작 시 .env 원본 값으로 복원됩니다.)"
                    ),
                    is_html=True,
                )
                await self._send_config_menu(context, chat_id)
                return

            entry = self.projects.get(str(payload.get("alias", "")))
            if decision == "no":
                label_map = {
                    "confirm_push": "Commit & Push",
                    "confirm_pull": "Pull",
                    "confirm_revert": "변경 취소",
                }
                label = label_map.get(str(kind), "요청")
                prefix = f"{format_project_banner_html(entry)}\n" if entry else ""
                await self._send_message(
                    context.bot,
                    chat_id,
                    f"{prefix}{escape_html(label)} 작업을 취소했습니다.",
                    is_html=True,
                )
                return
            if entry is None:
                await self._send_message(context.bot, chat_id, "프로젝트를 찾을 수 없습니다.")
                return
            if decision == "regen" and kind == "confirm_push":
                if self.lock_manager.is_busy(entry.path):
                    await self._send_message(
                        context.bot,
                        chat_id,
                        f"{format_project_banner_html(entry)}\n작업이 실행 중입니다. 완료 후 시도하세요.",
                        is_html=True,
                    )
                    return
                await self._send_message(
                    context.bot,
                    chat_id,
                    f"{format_project_banner_html(entry)}\n{bold_html('[커밋 메시지 재생성 중]')} agy가 변경 사항을 분석하고 있습니다...",
                    is_html=True,
                )
                context.application.create_task(
                    self._execute_commit_msg_generation(context, chat_id, entry)
                )
                return
            if decision == "edit" and kind == "confirm_push":
                self.chat_state.set_awaiting_commit(entry.alias)
                await self._send_message(
                    context.bot,
                    chat_id,
                    (
                        f"{format_project_banner_html(entry)}\n"
                        "커밋 메시지를 텍스트로 입력하세요.\n"
                        "다음 메시지 1회는 agy 실행이 아닌 커밋 메시지로 사용됩니다. "
                        "취소하려면 /cancel 을 입력하세요."
                    ),
                    is_html=True,
                )
                return
            if decision != "ok":
                return
            try:
                if kind == "confirm_push":
                    commit_msg = str(payload.get("commit_msg", ""))
                    res = await self.git.commit_and_push(entry.path, commit_msg)
                    logger.info(
                        "[GIT PUSH] proj=%s success=%s msg=%s",
                        entry.alias,
                        res.success,
                        format_log_preview(commit_msg, max_len=120),
                    )
                elif kind == "confirm_pull":
                    try:
                        await context.bot.send_chat_action(
                            chat_id=chat_id, action=ChatAction.TYPING
                        )
                    except Exception:
                        pass
                    res = await self.git.pull_ff_only(entry.path)
                    logger.info(
                        "[GIT PULL] proj=%s success=%s msg=%s",
                        entry.alias,
                        res.success,
                        format_log_preview(res.message, max_len=120),
                    )
                else:
                    res = await self.git.revert_changes(entry.path)
                    logger.info(
                        "[GIT REVERT] proj=%s success=%s",
                        entry.alias,
                        res.success,
                    )
            except ProjectBusyError as exc:
                await self._send_message(
                    context.bot,
                    chat_id,
                    f"{format_project_banner_html(entry)}\n{escape_html(str(exc))}",
                    is_html=True,
                )
                return

            body = (
                f"{format_project_banner(entry)}\n"
                + res.message
                + (f"\n\n{res.detail}" if res.detail else "")
            )
            html_body = (
                f"{format_project_banner_html(entry)}\n"
                + bold_html(res.message)
                + (f"\n\n{escape_html(res.detail)}" if res.detail else "")
            )
            await self._send_long_text(
                context,
                chat_id,
                body,
                html_text=html_body,
                filename_prefix=f"git_{entry.alias}",
                reply_markup=self._build_project_keyboard(
                    entry, self.state.is_new_session_armed(entry.alias)
                ),
            )
            return

        if data.startswith("stop:"):
            token = data.split(":", 1)[1]
            payload, err = self.tokens.consume(token)
            await self._safe_clear_markup(query.message)
            if err or payload is None:
                await self._send_message(
                    context.bot,
                    chat_id,
                    "이미 종료되었거나 유효하지 않은 중단 버튼입니다.",
                )
                return
            aborted = await self.agy.abort(token)
            if aborted:
                await self._send_message(
                    context.bot,
                    chat_id,
                    "강제 중단을 요청했습니다. 프로세스 트리를 종료하는 중입니다...",
                )
            else:
                await self._send_message(
                    context.bot,
                    chat_id,
                    "작업이 이미 종료되었거나 곧 종료됩니다.",
                )

    async def on_text(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed_update(update):
            return
        msg = update.effective_message
        if msg is None or not msg.text:
            return
        chat_id = update.effective_chat.id  # type: ignore[union-attr]
        user_text = msg.text.strip()
        if not user_text:
            return

        # Check commit-message input state first (never trigger agy while awaiting commit message)
        state, target_alias = self.chat_state.get()
        logger.info(
            "[TG IN] TEXT chat=%s state=%s | %s",
            chat_id,
            state,
            format_log_preview(user_text, secret_token=self.config.telegram_bot_token),
        )
        if state == ChatStateManager.AWAITING_COMMIT_MSG:
            self.chat_state.clear()
            entry = self.projects.get(target_alias or "")
            if entry is None:
                await self._send_message(
                    context.bot,
                    chat_id,
                    "대상 프로젝트를 찾을 수 없어 커밋 메시지 입력을 취소했습니다.",
                )
                return
            await self._send_push_confirmation(
                context, chat_id, entry, user_text, source_label="직접 입력"
            )
            return

        if state == ChatStateManager.AWAITING_MODEL_NAME:
            try:
                env_key, old_val, new_val = self.runtime_config.set_value("model", user_text)
            except ValueError as exc:
                await self._send_message(
                    context.bot,
                    chat_id,
                    f"{exc}\n다시 입력하거나 취소하려면 /cancel 을 입력하세요.",
                )
                return
            self.chat_state.clear()
            self._sync_runtime_config()
            logger.info("[CONFIG SET] key=%s old=%r new=%r", env_key, old_val, new_val)
            await self._send_message(
                context.bot,
                chat_id,
                (
                    f"{bold_html('[임시 설정 변경]')} {escape_html(env_key)}: "
                    f"{escape_html(format_setting_value('agy_model', old_val))} → "
                    f"{bold_html(format_setting_value('agy_model', new_val))}"
                ),
                is_html=True,
            )
            await self._send_config_menu(context, chat_id)
            return

        if state == ChatStateManager.AWAITING_PROJECT_TITLE:
            try:
                entry = self.projects.update_title(target_alias or "", user_text)
            except ValueError as exc:
                msg = str(exc)
                if "이내" in msg:
                    # Keep awaiting title so user can re-enter a shorter one
                    await self._send_message(
                        context.bot,
                        chat_id,
                        f"{msg}\n다시 입력하거나 취소하려면 /cancel 을 입력하세요.",
                    )
                else:
                    self.chat_state.clear()
                    await self._send_message(context.bot, chat_id, msg)
                return
            self.chat_state.clear()
            await self._send_message(
                context.bot,
                chat_id,
                f"{format_project_banner_html(entry)}\n"
                + (
                    f"별칭을 저장했습니다: {bold_html(entry.title)}\n목록 표시: {format_project_label_html(entry)}"
                    if entry.title
                    else "별칭을 삭제했습니다."
                ),
                is_html=True,
            )
            await self._send_project_detail(context, chat_id, entry)
            return

        selected_alias = self.state.selected_alias
        if not selected_alias:
            await self._send_message(
                context.bot,
                chat_id,
                "먼저 프로젝트를 선택하세요.",
                reply_markup=self._build_main_menu_keyboard(
                    self.projects.list_projects(), recent_aliases=self.state.recent_aliases
                ),
            )
            return

        entry = self.projects.get(selected_alias)
        if entry is None:
            self.state.set_selected(None)
            await self._send_message(
                context.bot,
                chat_id,
                f"선택된 프로젝트({selected_alias})를 찾을 수 없습니다. 다시 선택하세요.",
                reply_markup=self._build_main_menu_keyboard(
                    self.projects.list_projects(), recent_aliases=self.state.recent_aliases
                ),
            )
            return

        if self.lock_manager.is_busy(entry.path):
            await self._send_message(
                context.bot,
                chat_id,
                f"프로젝트 {format_project_label_html(entry)}에서 이미 다른 작업이 실행 중입니다.",
                is_html=True,
            )
            return

        use_continue = not self.state.is_new_session_armed(entry.alias)
        self.state.set_last_prompt(entry.alias, user_text)

        stop_token = self.tokens.create({"kind": "stop", "alias": entry.alias})
        self._running_stop_tokens[stop_token] = entry.alias

        conv_label = "이어가기(-c)" if use_continue else "새 대화(1회)"
        mode_line = f"실행 모드: {self.config.effective_agy_mode_label()}"
        if self.config.agy_skip_permissions:
            mode_line += " / 권한 자동 승인(AGY_SKIP_PERMISSIONS=true)"
        running_msg = await self._send_message(
            context.bot,
            chat_id,
            (
                f"{format_project_banner_html(entry)}\n"
                f"{bold_html('[실행 중]')}\n"
                f"대화 모드: {escape_html(conv_label)}\n"
                f"{escape_html(mode_line)}\n"
                f"타임아웃: {self.config.default_timeout_sec}초"
            ),
            reply_markup=InlineKeyboardMarkup(
                [
                    self._build_project_banner_row(entry),
                    [
                        InlineKeyboardButton(
                            "강제 중단", callback_data=make_callback_data("stop", stop_token)
                        )
                    ],
                ]
            ),
            is_html=True,
        )

        # Schedule as a background task so [강제 중단] callback stays responsive
        context.application.create_task(
            self._execute_agy_task(
                context=context,
                chat_id=chat_id,
                entry=entry,
                prompt=user_text,
                use_continue=use_continue,
                stop_token=stop_token,
                running_msg=running_msg,
            )
        )

    # ------------------------------------------------------------------
    # Lifecycle notifications & safe auto-reload monitor
    # ------------------------------------------------------------------

    async def on_post_init(self, app: Application) -> None:
        restarted = os.getenv("VIBE_BOT_RESTARTED") == "1"
        if self.config.notify_lifecycle:
            title = "[vibe-bot 재시작 완료]" if restarted else "[vibe-bot 시작]"
            lines = [
                bold_html(title),
                f"- AGY_MODE: {escape_html(self.config.effective_agy_mode_label())}",
                f"- AGY_SKIP_PERMISSIONS: {'true (권한 자동 승인)' if self.config.agy_skip_permissions else 'false'}",
                f"- 등록 프로젝트: {len(self.projects.list_projects())}개",
                f"- RUN_IN_BACKGROUND: {'true' if self.config.run_in_background else 'false'}",
                f"- AUTO_RELOAD: {'true' if self.config.auto_reload else 'false'}",
            ]
            text = "\n".join(lines)
            try:
                await self._send_message(
                    app.bot, self.config.allowed_chat_id, text, is_html=True
                )
            except Exception:
                logger.exception("시작/재시작 텔레그램 알림 전송 실패")

        self._monitor_task = asyncio.create_task(self._lifecycle_monitor_loop(app))

    async def _lifecycle_monitor_loop(self, app: Application) -> None:
        pending_files: list[Path] = []
        last_change_at: float | None = None
        last_scan_at = 0.0
        warned_busy = False

        while True:
            await asyncio.sleep(1.0)

            # 1) Graceful stop signal from stop_bot.bat
            if self.config.stop_file.exists():
                try:
                    self.config.stop_file.unlink()
                except OSError:
                    pass
                logger.info("stop_bot.bat 중지 신호 감지 — 정상 종료합니다.")
                self.exit_code = EXIT_CODE_NORMAL
                self.shutdown_reason = "stop_bot.bat 중지 요청"
                app.stop_running()
                return

            # 2) Safe auto-reload watcher
            if not self.config.auto_reload:
                continue

            now = time.monotonic()
            if now - last_scan_at >= max(1, self.config.auto_reload_interval_sec):
                last_scan_at = now
                changed = self._reload_watcher.detect_changes()
                if changed:
                    self._reload_watcher.refresh_baseline()
                    seen = set(pending_files)
                    for p in changed:
                        if p not in seen:
                            pending_files.append(p)
                            seen.add(p)
                    last_change_at = now
                    warned_busy = False
                    logger.info(
                        "[AUTO RELOAD] 변경 감지: %s",
                        ", ".join(p.name for p in pending_files),
                    )

            if not pending_files or last_change_at is None:
                continue

            if now - last_change_at < RELOAD_DEBOUNCE_SEC:
                continue

            if self.lock_manager.any_busy():
                if not warned_busy:
                    warned_busy = True
                    logger.info("[AUTO RELOAD] 실행 중인 작업 완료 대기 중...")
                continue

            err = self._reload_watcher.validate_changes(pending_files)
            names = ", ".join(p.name for p in pending_files)
            pending_files = []
            last_change_at = None
            warned_busy = False

            if err is not None:
                logger.warning("[AUTO RELOAD] 검증 실패로 재시작 보류 (%s): %s", names, err)
                if self.config.notify_lifecycle:
                    try:
                        await self._send_message(
                            app.bot,
                            self.config.allowed_chat_id,
                            (
                                f"{bold_html('[자동 재시작 보류]')}\n"
                                f"감지 파일: {escape_html(names)}\n"
                                f"사유: {escape_html(err)}\n"
                                "오류를 수정해 저장하면 다시 자동으로 재시작합니다."
                            ),
                            is_html=True,
                        )
                    except Exception:
                        logger.exception("자동 재시작 보류 알림 전송 실패")
                continue

            logger.info("[AUTO RELOAD] 검증 통과 — 재시작합니다: %s", names)
            self.exit_code = EXIT_CODE_RESTART
            self.shutdown_reason = f"파일 변경 감지 ({names})"
            app.stop_running()
            return

    async def on_post_stop(self, app: Application) -> None:
        if self._monitor_task is not None and not self._monitor_task.done():
            self._monitor_task.cancel()
            try:
                await self._monitor_task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass

        if self.config.notify_lifecycle:
            title = (
                "[vibe-bot 재시작 중]"
                if self.exit_code == EXIT_CODE_RESTART
                else "[vibe-bot 종료]"
            )
            text = f"{bold_html(title)}\n사유: {escape_html(self.shutdown_reason)}"
            try:
                await self._send_message(
                    app.bot, self.config.allowed_chat_id, text, is_html=True
                )
            except Exception:
                logger.exception("종료/재시작 텔레그램 알림 전송 실패")


def setup_logging(log_dir: Path) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "vibe-bot.log"
    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.handlers.clear()

    file_handler = RotatingFileHandler(
        log_file, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"
    )
    file_handler.setFormatter(formatter)
    root.addHandler(file_handler)

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(formatter)
    root.addHandler(console_handler)

    # Reduce noisy HTTP request logs
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def build_application(bot: VibeBot) -> Application:
    app = (
        Application.builder()
        .token(bot.config.telegram_bot_token)
        .post_init(bot.on_post_init)
        .post_stop(bot.on_post_stop)
        .build()
    )
    app.add_handler(CommandHandler(["start", "menu"], bot.cmd_start))
    app.add_handler(CommandHandler("add", bot.cmd_add))
    app.add_handler(CommandHandler(["title", "desc"], bot.cmd_title))
    app.add_handler(CommandHandler("del", bot.cmd_del))
    app.add_handler(CommandHandler("reload", bot.cmd_reload))
    app.add_handler(CommandHandler("config", bot.cmd_config))
    app.add_handler(CommandHandler("set", bot.cmd_set))
    app.add_handler(CommandHandler("cancel", bot.cmd_cancel))
    app.add_handler(CommandHandler("restart", bot.cmd_restart))
    app.add_handler(CallbackQueryHandler(bot.on_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, bot.on_text))
    return app


def main() -> int:
    try:
        config = load_config()
    except ValueError as exc:
        print(f"[설정 오류] {exc}", file=sys.stderr)
        return 1

    setup_logging(config.log_dir)

    instance_lock = SingleInstanceLock(config.lock_file)
    if not instance_lock.acquire():
        logger.warning("이미 다른 vibe-bot 인스턴스가 실행 중입니다. 종료합니다.")
        return EXIT_CODE_DUPLICATE

    # Clear any stale stop signal from a previous run
    if config.stop_file.exists():
        try:
            config.stop_file.unlink()
        except OSError:
            pass

    try:
        bot = VibeBot(config)
        app = build_application(bot)
        logger.info(
            "vibe-bot 시작: AGY_MODE=%s, TIMEOUT=%ss, PROJECTS=%d, BG=%s, AUTO_RELOAD=%s, NOTIFY=%s",
            config.effective_agy_mode_label(),
            config.default_timeout_sec,
            len(bot.projects.list_projects()),
            config.run_in_background,
            config.auto_reload,
            config.notify_lifecycle,
        )
        app.run_polling(bootstrap_retries=-1, drop_pending_updates=True)
        logger.info(
            "vibe-bot 종료 완료: exit=%d, reason=%s",
            bot.exit_code,
            bot.shutdown_reason,
        )
        return bot.exit_code
    except KeyboardInterrupt:
        logger.info("사용자에 의해 종료되었습니다.")
        return EXIT_CODE_NORMAL
    except Exception:
        logger.exception("vibe-bot 치명적 오류로 종료")
        return 1
    finally:
        instance_lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
