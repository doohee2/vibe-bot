"""Asynchronous Antigravity CLI (agy) runner with shared locks, fallback, and abort."""

from __future__ import annotations

import asyncio
import os
import re
import signal
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable

from config import AppConfig, ProjectBusyError, ProjectEntry, ProjectLockManager

ANSI_ESCAPE_RE = re.compile(
    r"(?:\x1B\[[0-?]*[ -/]*[@-~])|(?:\x1B\][^\x07]*(?:\x07|\x1B\\))|(?:\x1B[@-Z\\-_])"
)

NO_CONVERSATION_PATTERNS = (
    "no previous conversation",
    "no recent conversation",
    "no conversation found",
    "conversation not found",
    "no conversation to continue",
    "no session to continue",
    "이전 대화",
    "대화가 없",
)


def strip_ansi(text: str) -> str:
    """Remove ANSI CSI/OSC escape sequences and normalize CRLF line endings."""
    cleaned = ANSI_ESCAPE_RE.sub("", text)
    return cleaned.replace("\r\n", "\n").replace("\r", "\n")


def build_new_session_prompt(project_path: Path, user_prompt: str) -> str:
    """Prepend read-first instructions only for HANDOFF.md / GEMINI.md that exist."""
    existing_docs = [
        name for name in ("HANDOFF.md", "GEMINI.md") if (project_path / name).is_file()
    ]
    if not existing_docs:
        return user_prompt
    docs_label = " 및 ".join(existing_docs)
    return (
        f"작업 시작 전에 프로젝트 루트의 {docs_label} 파일을 먼저 읽고 "
        f"현재 컨텍스트와 규칙을 반영해서 다음 요청을 처리해 주세요.\n\n{user_prompt}"
    )


def build_agy_args(config: AppConfig, prompt: str, *, continue_session: bool) -> list[str]:
    """Assemble agy CLI arguments without using a shell."""
    args = [config.agy_path]
    if config.agy_mode and config.agy_mode != "default":
        args.append(f"--mode={config.agy_mode}")
    if config.agy_model:
        args.extend(["--model", config.agy_model])
    if config.agy_effort:
        args.extend(["--effort", config.agy_effort])
    if config.agy_sandbox:
        args.append("--sandbox")
    if config.agy_skip_permissions:
        args.append("--dangerously-skip-permissions")
    if continue_session:
        args.append("-c")
    args.extend(["-p", prompt])
    return args


def is_permission_blocked_result(returncode: int | None, stdout: str, stderr: str) -> bool:
    """Return True when headless print mode stopped due to a missing tool permission."""
    low_err = (stderr or "").lower()
    if not low_err:
        return False
    if "no output produced" in low_err and "permission" in low_err:
        return True
    if "required the" in low_err and "permission" in low_err:
        return True
    if "cannot be granted in print mode" in low_err:
        return True
    if not (stdout or "").strip() and "permission" in low_err and (
        "denied" in low_err or "blocked" in low_err or "required" in low_err
    ):
        return True
    return False


def is_no_previous_conversation_error(returncode: int, stdout: str, stderr: str) -> bool:
    """Return True when -c failed because the project has no previous conversation."""
    if returncode == 0:
        return False
    combined = f"{stdout}\n{stderr}".lower()
    return any(pattern in combined for pattern in NO_CONVERSATION_PATTERNS)


async def kill_process_tree(pid: int) -> None:
    """Force-terminate a subprocess and all of its children on Windows (fallback POSIX)."""
    if os.name == "nt":
        try:
            killer = await asyncio.create_subprocess_exec(
                "taskkill",
                "/T",
                "/F",
                "/PID",
                str(pid),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(killer.wait(), timeout=10)
        except Exception:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
    else:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


@dataclass
class AgyResult:
    output: str
    stderr: str
    returncode: int | None
    timed_out: bool
    aborted: bool
    used_continue: bool
    fallback_to_new: bool
    elapsed_sec: float
    permission_blocked: bool = False


class _ActiveProcess:
    def __init__(self, proc: asyncio.subprocess.Process) -> None:
        self.proc = proc
        self.aborted = False


class AgyRunner:
    """Runs agy CLI per project with shared locking, abort support, and -c fallback."""

    def __init__(self, config: AppConfig, lock_manager: ProjectLockManager) -> None:
        self.config = config
        self.lock_manager = lock_manager
        self._active: dict[str, _ActiveProcess] = {}
        self._abort_requested: set[str] = set()

    def is_running(self, stop_token: str) -> bool:
        return stop_token in self._active

    async def abort(self, stop_token: str) -> bool:
        """Request termination of an active run identified by stop_token."""
        self._abort_requested.add(stop_token)
        active = self._active.get(stop_token)
        if active is None:
            return False
        active.aborted = True
        if active.proc.returncode is None:
            await kill_process_tree(active.proc.pid)
        return True

    async def _run_once(
        self,
        *,
        project_path: Path,
        args: list[str],
        timeout_sec: float,
        stop_token: str,
        on_progress: Callable[[int], Awaitable[None]] | None = None,
        on_typing: Callable[[], Awaitable[None]] | None = None,
        start_time: float,
        next_notify_at: float | None,
    ) -> tuple[int | None, str, str, bool, bool, float | None]:
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["NO_COLOR"] = "1"

        proc = await asyncio.create_subprocess_exec(
            *args,
            cwd=str(project_path),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        active = _ActiveProcess(proc)
        self._active[stop_token] = active

        if stop_token in self._abort_requested:
            active.aborted = True
            await kill_process_tree(proc.pid)

        comm_task = asyncio.create_task(proc.communicate())
        timed_out = False
        next_typing_at = time.monotonic() + 4.0

        try:
            while not comm_task.done():
                now = time.monotonic()
                elapsed = now - start_time
                if elapsed >= timeout_sec:
                    timed_out = True
                    await kill_process_tree(proc.pid)
                    break

                if active.aborted:
                    await kill_process_tree(proc.pid)
                    break

                if on_typing is not None and now >= next_typing_at:
                    next_typing_at = now + 4.0
                    try:
                        await on_typing()
                    except Exception:
                        pass

                if (
                    on_progress is not None
                    and next_notify_at is not None
                    and now >= next_notify_at
                ):
                    interval = max(1, self.config.progress_notify_sec)
                    next_notify_at = now + interval
                    try:
                        await on_progress(int(elapsed))
                    except Exception:
                        pass

                await asyncio.sleep(0.5)

            try:
                stdout_bytes, stderr_bytes = await asyncio.wait_for(comm_task, timeout=15)
            except asyncio.TimeoutError:
                await kill_process_tree(proc.pid)
                await proc.wait()
                stdout_bytes, stderr_bytes = b"", b""
            else:
                if proc.returncode is None:
                    await proc.wait()
        finally:
            self._active.pop(stop_token, None)

        stdout_text = strip_ansi(stdout_bytes.decode("utf-8", errors="replace")).strip()
        stderr_text = strip_ansi(stderr_bytes.decode("utf-8", errors="replace")).strip()
        return (
            proc.returncode,
            stdout_text,
            stderr_text,
            timed_out,
            active.aborted,
            next_notify_at,
        )

    async def run(
        self,
        *,
        project: ProjectEntry,
        user_prompt: str,
        use_continue: bool,
        stop_token: str,
        on_progress: Callable[[int], Awaitable[None]] | None = None,
        on_typing: Callable[[], Awaitable[None]] | None = None,
    ) -> AgyResult:
        """Execute agy for a project while holding its shared asyncio.Lock."""
        lock = self.lock_manager.get_lock(project.path)
        if lock.locked():
            raise ProjectBusyError(
                f"프로젝트 '{project.name}'에서 다른 작업이 실행 중입니다."
            )

        project_path = Path(project.path)
        timeout_sec = float(self.config.default_timeout_sec)
        start_time = time.monotonic()
        next_notify_at: float | None = (
            start_time + self.config.progress_notify_sec
            if self.config.progress_notify_sec > 0
            else None
        )

        async with lock:
            try:
                actual_prompt = (
                    user_prompt
                    if use_continue
                    else build_new_session_prompt(project_path, user_prompt)
                )
                args = build_agy_args(
                    self.config, actual_prompt, continue_session=use_continue
                )
                try:
                    rc, stdout_text, stderr_text, timed_out, aborted, next_notify_at = (
                        await self._run_once(
                            project_path=project_path,
                            args=args,
                            timeout_sec=timeout_sec,
                            stop_token=stop_token,
                            on_progress=on_progress,
                            on_typing=on_typing,
                            start_time=start_time,
                            next_notify_at=next_notify_at,
                        )
                    )
                except FileNotFoundError:
                    return AgyResult(
                        output="",
                        stderr=(
                            f"agy 실행 파일을 찾을 수 없습니다: {self.config.agy_path}\n"
                            ".env의 AGY_PATH를 확인하세요 (확인 명령: where.exe agy)."
                        ),
                        returncode=None,
                        timed_out=False,
                        aborted=False,
                        used_continue=use_continue,
                        fallback_to_new=False,
                        elapsed_sec=time.monotonic() - start_time,
                    )

                fallback_to_new = False
                if (
                    use_continue
                    and not timed_out
                    and not aborted
                    and rc is not None
                    and is_no_previous_conversation_error(rc, stdout_text, stderr_text)
                ):
                    fallback_to_new = True
                    fallback_prompt = build_new_session_prompt(project_path, user_prompt)
                    fallback_args = build_agy_args(
                        self.config, fallback_prompt, continue_session=False
                    )
                    rc, stdout_text, stderr_text, timed_out, aborted, _ = (
                        await self._run_once(
                            project_path=project_path,
                            args=fallback_args,
                            timeout_sec=timeout_sec,
                            stop_token=stop_token,
                            on_progress=on_progress,
                            on_typing=on_typing,
                            start_time=start_time,
                            next_notify_at=next_notify_at,
                        )
                    )

                permission_blocked = (
                    not timed_out
                    and not aborted
                    and is_permission_blocked_result(rc, stdout_text, stderr_text)
                )
                return AgyResult(
                    output=stdout_text,
                    stderr=stderr_text,
                    returncode=rc,
                    timed_out=timed_out,
                    aborted=aborted,
                    used_continue=use_continue and not fallback_to_new,
                    fallback_to_new=fallback_to_new,
                    elapsed_sec=time.monotonic() - start_time,
                    permission_blocked=permission_blocked,
                )
            finally:
                self._abort_requested.discard(stop_token)
