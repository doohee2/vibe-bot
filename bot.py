"""Telegram bot for remote Antigravity CLI (agy) control on Windows 10."""

from __future__ import annotations

import asyncio
import logging
import os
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
from telegram.error import TelegramError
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
    ProjectBusyError,
    ProjectEntry,
    ProjectLockManager,
    ProjectStore,
    StateStore,
    load_config,
    parse_add_command_args,
)
from git_helper import GitHelper, suggest_commit_message

logger = logging.getLogger("vibe-bot")

MAX_CALLBACK_BYTES = 64
MAX_CHUNK_LEN = 3800
ATTACH_CHAR_THRESHOLD = 10000
ATTACH_MAX_CHUNKS = 3
TOKEN_TTL_SEC = 300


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


class ChatStateManager:
    """Tracks chat input state: IDLE or AWAITING_COMMIT_MSG."""

    IDLE = "IDLE"
    AWAITING_COMMIT_MSG = "AWAITING_COMMIT_MSG"

    def __init__(self) -> None:
        self._state: str = self.IDLE
        self._target_alias: str | None = None

    def get(self) -> tuple[str, str | None]:
        return self._state, self._target_alias

    def set_awaiting_commit(self, alias: str) -> None:
        self._state = self.AWAITING_COMMIT_MSG
        self._target_alias = alias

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
        handle = open(self.lock_path, "a+", encoding="utf-8")
        try:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                handle.write(" ")
                handle.flush()
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            handle.seek(0)
            handle.truncate()
            handle.write(str(os.getpid()))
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
        self.lock_manager = ProjectLockManager()
        self.projects = ProjectStore(config.projects_file)
        self.state = StateStore(config.state_file)
        self.agy = AgyRunner(config, self.lock_manager)
        self.git = GitHelper(self.lock_manager)
        self.tokens = ActionTokenStore(ttl_sec=TOKEN_TTL_SEC)
        self.chat_state = ChatStateManager()
        self._scan_cache: list[Path] = []
        self._running_stop_tokens: dict[str, str] = {}

    def _is_allowed_update(self, update: Update) -> bool:
        chat = update.effective_chat
        if chat is None:
            return False
        return is_authorized_chat(chat.id, chat.type, self.config.allowed_chat_id)

    @staticmethod
    def _build_main_menu_keyboard(projects: list[ProjectEntry]) -> InlineKeyboardMarkup:
        rows: list[list[InlineKeyboardButton]] = []
        for entry in projects:
            rows.append(
                [
                    InlineKeyboardButton(
                        f"{entry.name} ({entry.alias})",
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
            [InlineKeyboardButton("현재 설정", callback_data=make_callback_data("menu", "cfg"))]
        )
        return InlineKeyboardMarkup(rows)

    @staticmethod
    def _build_project_keyboard(alias: str, new_armed: bool) -> InlineKeyboardMarkup:
        new_label = "새 대화 해제" if new_armed else "새 대화 전환"
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("상태", callback_data=make_callback_data("act:status", alias)),
                    InlineKeyboardButton("Diff 보기", callback_data=make_callback_data("act:diff", alias)),
                ],
                [
                    InlineKeyboardButton(new_label, callback_data=make_callback_data("act:new", alias)),
                    InlineKeyboardButton("프로젝트 목록", callback_data=make_callback_data("menu", "list")),
                ],
            ]
        )

    @staticmethod
    def _build_done_keyboard(alias: str) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [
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
    ) -> None:
        content = text.strip() or "(빈 응답)"
        if should_attach_as_file(content):
            preview = content[:1200].rstrip()
            summary = (
                f"{preview}\n\n"
                f"... (전체 {len(content):,}자 — 아래 첨부 파일로 전체 내용을 확인하세요)"
            )
            chunks = split_message_chunks(summary)
            await context.bot.send_message(chat_id=chat_id, text=chunks[0], parse_mode=None)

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
                    await context.bot.send_document(
                        chat_id=chat_id,
                        document=fp,
                        filename=f"{filename_prefix}.txt",
                        reply_markup=reply_markup,
                    )
            finally:
                if tmp_path is not None and tmp_path.exists():
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass
            return

        chunks = split_message_chunks(content)
        for idx, chunk in enumerate(chunks):
            markup = reply_markup if idx == len(chunks) - 1 else None
            await context.bot.send_message(
                chat_id=chat_id,
                text=chunk,
                parse_mode=None,
                reply_markup=markup,
            )

    async def _send_main_menu(self, context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> None:
        projects = self.projects.list_projects()
        selected = self.state.selected_alias or "(없음)"
        if projects:
            header = f"[프로젝트 목록] 등록 {len(projects)}개 / 현재 선택: {selected}"
        else:
            header = (
                "[프로젝트 목록] 등록된 프로젝트가 없습니다.\n"
                "[폴더 스캔] 버튼이나 /add <별칭> <폴더경로> 로 추가하세요."
            )
        await context.bot.send_message(
            chat_id=chat_id,
            text=header,
            parse_mode=None,
            reply_markup=self._build_main_menu_keyboard(projects),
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
        lines = [
            f"[프로젝트] {entry.name} ({entry.alias})",
            f"경로: {entry.path}",
            f"상태: {busy_text} / 대화 모드: {mode_text} / AGY_MODE: {self.config.effective_agy_mode_label()}",
            "",
            summary.format_text(),
            "",
            "일반 텍스트를 보내면 이 프로젝트에서 agy를 실행합니다.",
        ]
        await self._send_long_text(
            context,
            chat_id,
            "\n".join(lines),
            filename_prefix=f"status_{entry.alias}",
            reply_markup=self._build_project_keyboard(entry.alias, new_armed),
        )

    async def _send_scan_list(self, context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> None:
        try:
            folders = self.projects.scan_workspace_folders(self.config.workspace_root)
        except ValueError as exc:
            await context.bot.send_message(
                chat_id=chat_id,
                text=str(exc),
                parse_mode=None,
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("프로젝트 목록", callback_data=make_callback_data("menu", "list"))]]
                ),
            )
            return

        self._scan_cache = folders
        if not folders:
            await context.bot.send_message(
                chat_id=chat_id,
                text=(
                    f"WORKSPACE_ROOT ({self.config.workspace_root}) 하위에서 "
                    ".git 또는 GEMINI.md가 있는 폴더를 찾지 못했습니다."
                ),
                parse_mode=None,
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("프로젝트 목록", callback_data=make_callback_data("menu", "list"))]]
                ),
            )
            return

        rows: list[list[InlineKeyboardButton]] = []
        lines = [f"[폴더 스캔] {self.config.workspace_root}", "버튼을 눌러 등록/해제하세요."]
        for idx, folder in enumerate(folders):
            existing = self.projects.find_by_path(folder)
            status = f"등록됨({existing.alias})" if existing else "미등록"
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
            lines.append(f"- {folder.name}: {status}")
        rows.append(
            [InlineKeyboardButton("프로젝트 목록", callback_data=make_callback_data("menu", "list"))]
        )
        await context.bot.send_message(
            chat_id=chat_id,
            text="\n".join(lines),
            parse_mode=None,
            reply_markup=InlineKeyboardMarkup(rows),
        )

    async def _send_all_git_status(self, context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> None:
        projects = self.projects.list_projects()
        if not projects:
            await context.bot.send_message(
                chat_id=chat_id, text="등록된 프로젝트가 없습니다.", parse_mode=None
            )
            return
        sections = ["[전체 Git 상태]"]
        for entry in projects:
            summary = await self.git.get_project_summary(entry.path)
            if not summary.is_repo:
                sections.append(f"\n- {entry.name} ({entry.alias}): {summary.error}")
            else:
                changed = len([ln for ln in summary.status_short.splitlines() if ln.strip()])
                sections.append(
                    f"\n- {entry.name} ({entry.alias}) [{summary.branch}] "
                    f"변경 {changed}건 | {summary.last_commit or '(커밋 없음)'}"
                )
        await self._send_long_text(
            context,
            chat_id,
            "\n".join(sections),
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
            await context.bot.send_message(chat_id=chat_id, text=summary.error, parse_mode=None)
            return
        if summary.is_clean:
            await context.bot.send_message(
                chat_id=chat_id, text="커밋할 변경 사항이 없습니다.", parse_mode=None
            )
            return

        default_msg = suggest_commit_message(self.state.get_last_prompt(entry.alias))
        token = self.tokens.create(
            {"kind": "commit_choice", "alias": entry.alias, "default_msg": default_msg}
        )
        text = (
            f"[Commit & Push 준비] {entry.name} ({entry.alias})\n"
            f"브랜치: {summary.branch}\n"
            f"제안 커밋 메시지: {default_msg}\n\n"
            "진행 방식을 선택하세요."
        )
        markup = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "기본 메시지로 진행", callback_data=make_callback_data("cmsg:def", token)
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
        await context.bot.send_message(
            chat_id=chat_id, text=text, parse_mode=None, reply_markup=markup
        )

    async def _send_push_confirmation(
        self,
        context: ContextTypes.DEFAULT_TYPE,
        chat_id: int,
        entry: ProjectEntry,
        commit_message: str,
    ) -> None:
        summary = await self.git.get_project_summary(entry.path)
        if not summary.is_repo:
            await context.bot.send_message(chat_id=chat_id, text=summary.error, parse_mode=None)
            return
        if summary.is_clean:
            await context.bot.send_message(
                chat_id=chat_id, text="커밋할 변경 사항이 없습니다.", parse_mode=None
            )
            return

        token = self.tokens.create(
            {"kind": "confirm_push", "alias": entry.alias, "commit_msg": commit_message}
        )
        text = (
            f"[Commit & Push 최종 확인] {entry.name} ({entry.alias})\n"
            f"브랜치: {summary.branch}\n"
            f"커밋 메시지: {commit_message}\n\n"
            "대상 파일 (git status --short):\n"
            f"{summary.status_short.strip() or '(없음)'}\n\n"
            "5분 내에 확인을 누르면 git add -A, commit, push를 실행합니다."
        )
        markup = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("확인", callback_data=make_callback_data("cfm:ok", token)),
                    InlineKeyboardButton("취소", callback_data=make_callback_data("cfm:no", token)),
                ]
            ]
        )
        await self._send_long_text(
            context,
            chat_id,
            text,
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
            await context.bot.send_message(chat_id=chat_id, text=summary.error, parse_mode=None)
            return
        if summary.is_clean:
            await context.bot.send_message(
                chat_id=chat_id, text="되돌릴 변경 사항이 없습니다.", parse_mode=None
            )
            return

        token = self.tokens.create({"kind": "confirm_revert", "alias": entry.alias})
        text = (
            f"[변경 취소 최종 확인] {entry.name} ({entry.alias})\n"
            f"브랜치: {summary.branch}\n\n"
            "보관(되돌리기) 대상 파일 (수정 및 신규 파일):\n"
            f"{summary.status_short.strip() or '(없음)'}\n\n"
            "git stash push -u 로 안전하게 보관하며 로컬에서 복구 가능합니다.\n"
            "5분 내에 확인을 눌러 진행하세요."
        )
        markup = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("확인", callback_data=make_callback_data("cfm:ok", token)),
                    InlineKeyboardButton("취소", callback_data=make_callback_data("cfm:no", token)),
                ]
            ]
        )
        await self._send_long_text(
            context,
            chat_id,
            text,
            filename_prefix=f"confirm_revert_{entry.alias}",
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
            await context.bot.send_message(
                chat_id=chat_id,
                text=f"[진행 중] {entry.name} ({entry.alias}) — 경과 {elapsed_sec}초",
                parse_mode=None,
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
            await context.bot.send_message(chat_id=chat_id, text=str(exc), parse_mode=None)
            return
        except Exception as exc:
            logger.exception("Unexpected error during agy execution")
            await self._safe_clear_markup(running_msg)
            self._running_stop_tokens.pop(stop_token, None)
            self.tokens.revoke(stop_token)
            await context.bot.send_message(
                chat_id=chat_id,
                text=f"[실행 오류] {entry.name} ({entry.alias}): {exc}",
                parse_mode=None,
            )
            return

        await self._safe_clear_markup(running_msg)
        self._running_stop_tokens.pop(stop_token, None)
        self.tokens.revoke(stop_token)

        # One-shot new session always returns to continue mode after execution
        if not use_continue:
            self.state.set_new_session_armed(entry.alias, False)

        diff_stat = await self.git.get_diff_stat(entry.path)
        elapsed_label = f"{result.elapsed_sec:.1f}초"

        if result.aborted:
            status_line = f"[중단됨] {entry.name} ({entry.alias}) — {elapsed_label}"
        elif result.timed_out:
            status_line = (
                f"[타임아웃] {entry.name} ({entry.alias}) — "
                f"{self.config.default_timeout_sec}초 초과로 종료됨"
            )
        elif result.returncode == 0:
            mode_note = " (이전 대화 없음 -> 새 대화로 자동 전환)" if result.fallback_to_new else ""
            status_line = f"[완료] {entry.name} ({entry.alias}) — {elapsed_label}{mode_note}"
        else:
            status_line = (
                f"[실패 (exit={result.returncode})] {entry.name} ({entry.alias}) — {elapsed_label}"
            )

        body_parts = [status_line]
        if result.output:
            body_parts.append("\n[agy 응답]\n" + result.output)
        if result.stderr and (result.returncode != 0 or not result.output):
            body_parts.append("\n[stderr]\n" + result.stderr)
        body_parts.append("\n[변경 요약]\n" + diff_stat)

        await self._send_long_text(
            context,
            chat_id,
            "\n".join(body_parts),
            filename_prefix=f"agy_{entry.alias}",
            reply_markup=self._build_done_keyboard(entry.alias),
        )

    # ------------------------------------------------------------------
    # Telegram Handlers
    # ------------------------------------------------------------------

    async def cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed_update(update):
            return
        chat_id = update.effective_chat.id  # type: ignore[union-attr]
        await self._send_main_menu(context, chat_id)

    async def cmd_add(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed_update(update):
            return
        chat_id = update.effective_chat.id  # type: ignore[union-attr]
        raw_text = update.effective_message.text if update.effective_message else ""
        try:
            alias, raw_path = parse_add_command_args(raw_text)
            entry = self.projects.add(alias=alias, raw_path=raw_path)
        except ValueError as exc:
            await context.bot.send_message(chat_id=chat_id, text=str(exc), parse_mode=None)
            return
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"프로젝트를 등록했습니다.\n별칭: {entry.alias}\n이름: {entry.name}\n경로: {entry.path}",
            parse_mode=None,
            reply_markup=self._build_main_menu_keyboard(self.projects.list_projects()),
        )

    async def cmd_del(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed_update(update):
            return
        chat_id = update.effective_chat.id  # type: ignore[union-attr]
        if not context.args:
            await context.bot.send_message(
                chat_id=chat_id, text="사용법: /del <별칭>", parse_mode=None
            )
            return
        alias = context.args[0].strip()
        try:
            removed = self.projects.delete(alias)
        except ValueError as exc:
            await context.bot.send_message(chat_id=chat_id, text=str(exc), parse_mode=None)
            return
        if self.state.selected_alias and self.state.selected_alias.lower() == removed.alias.lower():
            self.state.set_selected(None)
        await context.bot.send_message(
            chat_id=chat_id,
            text=(
                f"목록에서 제거했습니다 (로컬 폴더는 유지됨).\n"
                f"별칭: {removed.alias}\n경로: {removed.path}"
            ),
            parse_mode=None,
        )

    async def cmd_reload(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed_update(update):
            return
        chat_id = update.effective_chat.id  # type: ignore[union-attr]
        try:
            loaded = self.projects.load()
        except Exception as exc:
            await context.bot.send_message(
                chat_id=chat_id, text=f"projects.json 읽기 실패: {exc}", parse_mode=None
            )
            return
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"projects.json을 다시 불러왔습니다. (등록 {len(loaded)}개)",
            parse_mode=None,
            reply_markup=self._build_main_menu_keyboard(loaded),
        )

    async def cmd_config(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed_update(update):
            return
        chat_id = update.effective_chat.id  # type: ignore[union-attr]
        await context.bot.send_message(
            chat_id=chat_id, text=self.config.safe_summary(), parse_mode=None
        )

    async def cmd_cancel(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed_update(update):
            return
        chat_id = update.effective_chat.id  # type: ignore[union-attr]
        state, _ = self.chat_state.get()
        if state == ChatStateManager.AWAITING_COMMIT_MSG:
            self.chat_state.clear()
            await context.bot.send_message(
                chat_id=chat_id,
                text="커밋 메시지 입력 대기를 취소했습니다. 일반 명령 모드로 복귀했습니다.",
                parse_mode=None,
            )
        else:
            await context.bot.send_message(
                chat_id=chat_id, text="취소할 입력 대기 상태가 없습니다.", parse_mode=None
            )

    async def on_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed_update(update):
            return
        query = update.callback_query
        if query is None:
            return
        await query.answer()
        chat_id = update.effective_chat.id  # type: ignore[union-attr]
        data = query.data or ""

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
            await context.bot.send_message(
                chat_id=chat_id, text=self.config.safe_summary(), parse_mode=None
            )
            return

        if data.startswith("proj:"):
            alias = data.split(":", 1)[1]
            entry = self.projects.get(alias)
            if entry is None:
                await context.bot.send_message(
                    chat_id=chat_id, text=f"등록되지 않은 프로젝트입니다: {alias}", parse_mode=None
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
                await context.bot.send_message(
                    chat_id=chat_id,
                    text="스캔 목록이 만료되었습니다. [폴더 스캔]을 다시 실행하세요.",
                    parse_mode=None,
                )
                return
            try:
                registered, entry = self.projects.toggle_scanned_folder(folder)
            except ValueError as exc:
                await context.bot.send_message(chat_id=chat_id, text=str(exc), parse_mode=None)
                return
            action = "등록" if registered else "해제"
            await context.bot.send_message(
                chat_id=chat_id,
                text=f"프로젝트 {action} 완료: {entry.name} ({entry.alias})\n경로: {entry.path}",
                parse_mode=None,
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
                await context.bot.send_message(
                    chat_id=chat_id, text=f"등록되지 않은 프로젝트입니다: {alias}", parse_mode=None
                )
                return
            if action == "status":
                await self._send_project_detail(context, chat_id, entry)
                return
            if action == "diff":
                detail = await self.git.get_diff_detail(entry.path)
                await self._send_long_text(
                    context,
                    chat_id,
                    f"[Diff 상세] {entry.name} ({entry.alias})\n\n{detail}",
                    filename_prefix=f"diff_{entry.alias}",
                    reply_markup=self._build_done_keyboard(entry.alias),
                )
                return
            if action == "new":
                armed = not self.state.is_new_session_armed(entry.alias)
                self.state.set_new_session_armed(entry.alias, armed)
                msg = (
                    f"[{entry.name}] 다음 1회 실행을 새 대화 모드로 전환했습니다.\n"
                    "실행 시 루트의 HANDOFF.md / GEMINI.md가 있으면 먼저 읽도록 안내하며, "
                    "완료 후 자동으로 이어가기 모드(-c)로 복귀합니다."
                    if armed
                    else f"[{entry.name}] 새 대화 예약을 해제하고 이어가기 모드(-c)로 유지합니다."
                )
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=msg,
                    parse_mode=None,
                    reply_markup=self._build_project_keyboard(entry.alias, armed),
                )
                return
            if action == "push":
                if self.lock_manager.is_busy(entry.path):
                    await context.bot.send_message(
                        chat_id=chat_id,
                        text=f"'{entry.name}'에서 작업이 실행 중입니다. 완료 후 시도하세요.",
                        parse_mode=None,
                    )
                    return
                await self._prompt_commit_options(context, chat_id, entry)
                return
            if action == "rev":
                if self.lock_manager.is_busy(entry.path):
                    await context.bot.send_message(
                        chat_id=chat_id,
                        text=f"'{entry.name}'에서 작업이 실행 중입니다. 완료 후 시도하세요.",
                        parse_mode=None,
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
                await context.bot.send_message(
                    chat_id=chat_id, text=err or "유효하지 않은 요청입니다.", parse_mode=None
                )
                return
            if choice == "can":
                await context.bot.send_message(
                    chat_id=chat_id, text="Commit & Push를 취소했습니다.", parse_mode=None
                )
                return
            entry = self.projects.get(str(payload.get("alias", "")))
            if entry is None:
                await context.bot.send_message(
                    chat_id=chat_id, text="프로젝트를 찾을 수 없습니다.", parse_mode=None
                )
                return
            if choice == "def":
                await self._send_push_confirmation(
                    context, chat_id, entry, str(payload.get("default_msg", "Update via vibe-bot"))
                )
                return
            if choice == "cus":
                self.chat_state.set_awaiting_commit(entry.alias)
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=(
                        f"[{entry.name}] 커밋 메시지를 텍스트로 입력하세요.\n"
                        "다음 메시지 1회는 agy 실행이 아닌 커밋 메시지로 사용됩니다. "
                        "취소하려면 /cancel 을 입력하세요."
                    ),
                    parse_mode=None,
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
                await context.bot.send_message(
                    chat_id=chat_id, text=err or "유효하지 않은 요청입니다.", parse_mode=None
                )
                return
            kind = payload.get("kind")
            if decision != "ok":
                label = "Commit & Push" if kind == "confirm_push" else "변경 취소"
                await context.bot.send_message(
                    chat_id=chat_id, text=f"{label} 작업을 취소했습니다.", parse_mode=None
                )
                return
            entry = self.projects.get(str(payload.get("alias", "")))
            if entry is None:
                await context.bot.send_message(
                    chat_id=chat_id, text="프로젝트를 찾을 수 없습니다.", parse_mode=None
                )
                return
            try:
                if kind == "confirm_push":
                    res = await self.git.commit_and_push(
                        entry.path, str(payload.get("commit_msg", ""))
                    )
                else:
                    res = await self.git.revert_changes(entry.path)
            except ProjectBusyError as exc:
                await context.bot.send_message(chat_id=chat_id, text=str(exc), parse_mode=None)
                return

            body = res.message + (f"\n\n{res.detail}" if res.detail else "")
            await self._send_long_text(
                context,
                chat_id,
                body,
                filename_prefix=f"git_{entry.alias}",
                reply_markup=self._build_project_keyboard(
                    entry.alias, self.state.is_new_session_armed(entry.alias)
                ),
            )
            return

        if data.startswith("stop:"):
            token = data.split(":", 1)[1]
            payload, err = self.tokens.consume(token)
            await self._safe_clear_markup(query.message)
            if err or payload is None:
                await context.bot.send_message(
                    chat_id=chat_id,
                    text="이미 종료되었거나 유효하지 않은 중단 버튼입니다.",
                    parse_mode=None,
                )
                return
            aborted = await self.agy.abort(token)
            if aborted:
                await context.bot.send_message(
                    chat_id=chat_id,
                    text="강제 중단을 요청했습니다. 프로세스 트리를 종료하는 중입니다...",
                    parse_mode=None,
                )
            else:
                await context.bot.send_message(
                    chat_id=chat_id,
                    text="작업이 이미 종료되었거나 곧 종료됩니다.",
                    parse_mode=None,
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
        if state == ChatStateManager.AWAITING_COMMIT_MSG:
            self.chat_state.clear()
            entry = self.projects.get(target_alias or "")
            if entry is None:
                await context.bot.send_message(
                    chat_id=chat_id,
                    text="대상 프로젝트를 찾을 수 없어 커밋 메시지 입력을 취소했습니다.",
                    parse_mode=None,
                )
                return
            await self._send_push_confirmation(context, chat_id, entry, user_text)
            return

        selected_alias = self.state.selected_alias
        if not selected_alias:
            await context.bot.send_message(
                chat_id=chat_id,
                text="먼저 프로젝트를 선택하세요.",
                parse_mode=None,
                reply_markup=self._build_main_menu_keyboard(self.projects.list_projects()),
            )
            return

        entry = self.projects.get(selected_alias)
        if entry is None:
            self.state.set_selected(None)
            await context.bot.send_message(
                chat_id=chat_id,
                text=f"선택된 프로젝트({selected_alias})를 찾을 수 없습니다. 다시 선택하세요.",
                parse_mode=None,
                reply_markup=self._build_main_menu_keyboard(self.projects.list_projects()),
            )
            return

        if self.lock_manager.is_busy(entry.path):
            await context.bot.send_message(
                chat_id=chat_id,
                text=f"프로젝트 '{entry.name}'에서 이미 다른 작업이 실행 중입니다.",
                parse_mode=None,
            )
            return

        use_continue = not self.state.is_new_session_armed(entry.alias)
        self.state.set_last_prompt(entry.alias, user_text)

        stop_token = self.tokens.create({"kind": "stop", "alias": entry.alias})
        self._running_stop_tokens[stop_token] = entry.alias

        conv_label = "이어가기(-c)" if use_continue else "새 대화(1회)"
        running_msg = await context.bot.send_message(
            chat_id=chat_id,
            text=(
                f"[실행 중] {entry.name} ({entry.alias})\n"
                f"대화 모드: {conv_label}\n"
                f"실행 모드: {self.config.effective_agy_mode_label()}\n"
                f"타임아웃: {self.config.default_timeout_sec}초"
            ),
            parse_mode=None,
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "강제 중단", callback_data=make_callback_data("stop", stop_token)
                        )
                    ]
                ]
            ),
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
    app = Application.builder().token(bot.config.telegram_bot_token).build()
    app.add_handler(CommandHandler(["start", "menu"], bot.cmd_start))
    app.add_handler(CommandHandler("add", bot.cmd_add))
    app.add_handler(CommandHandler("del", bot.cmd_del))
    app.add_handler(CommandHandler("reload", bot.cmd_reload))
    app.add_handler(CommandHandler("config", bot.cmd_config))
    app.add_handler(CommandHandler("cancel", bot.cmd_cancel))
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
        return 2

    try:
        bot = VibeBot(config)
        app = build_application(bot)
        logger.info(
            "vibe-bot 시작: AGY_MODE=%s, TIMEOUT=%ss, PROJECTS=%d",
            config.effective_agy_mode_label(),
            config.default_timeout_sec,
            len(bot.projects.list_projects()),
        )
        app.run_polling(bootstrap_retries=-1, drop_pending_updates=True)
        return 0
    except KeyboardInterrupt:
        logger.info("사용자에 의해 종료되었습니다.")
        return 0
    except Exception:
        logger.exception("vibe-bot 치명적 오류로 종료")
        return 1
    finally:
        instance_lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
