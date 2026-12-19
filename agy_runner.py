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


def extract_generated_commit_message(raw_output: str, max_len: int = 100) -> str:
    """Extract a single clean commit message line from agy output."""
    cleaned = strip_ansi(raw_output or "").strip()
    if not cleaned:
        return ""
    candidate = ""
    for line in cleaned.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("```"):
            continue
        candidate = stripped
        break
    if not candidate:
        return ""

    for prefix in ("커밋 메시지:", "커밋메시지:", "commit message:", "- ", "* "):
        if candidate.lower().startswith(prefix.lower()):
            candidate = candidate[len(prefix) :].strip()
    while len(candidate) >= 2 and candidate[0] == candidate[-1] and candidate[0] in {'"', "'", "`"}:
        candidate = candidate[1:-1].strip()
    candidate = re.sub(r"\s+", " ", candidate).strip()
    if not candidate:
        return ""
    if len(candidate) > max_len:
        cut = candidate[: max_len - 3].rstrip()
        if " " in cut and len(cut) > max_len // 2:
            cut = cut.rsplit(" ", 1)[0].rstrip()
        return cut + "..."
    return candidate


def parse_agy_models_output(raw_output: str) -> list[tuple[str, str]]:
    """Parse 'agy models' stdout ('<id>\\t<display name>' per line) into unique pairs."""
    cleaned = strip_ansi(raw_output or "")
    models: list[tuple[str, str]] = []
    seen: set[str] = set()
    for line in cleaned.splitlines():
        if "\t" not in line:
            continue
        left, right = line.split("\t", 1)
        model_id = left.strip()
        if not model_id or any(ch.isspace() for ch in model_id):
            continue
        if model_id in seen:
            continue
        seen.add(model_id)
        display_name = right.strip() or model_id
        models.append((model_id, display_name))
    return models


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

    async def generate_commit_message(
        self,
        *,
        project: ProjectEntry,
        diff_context: str,
        timeout_sec: int = 60,
    ) -> tuple[str | None, str]:
        """Ask agy to generate a one-line Korean commit message from diff context only."""
        lock = self.lock_manager.get_lock(project.path)
        if lock.locked():
            raise ProjectBusyError(
                f"프로젝트 '{project.name}'에서 다른 작업이 실행 중이라 커밋 메시지를 생성할 수 없습니다."
            )

        prompt = (
            "아래 Git 변경 내역만 보고 핵심 내용을 요약한 한국어 Git 커밋 메시지 정확히 1줄만 출력하세요.\n"
            "규칙:\n"
            "- 파일을 읽거나 수정하거나 어떠한 도구도 호출하지 마세요.\n"
            "- Conventional Commits 형식(예: feat: ..., fix: ..., refactor: ..., docs: ...)을 사용하세요.\n"
            "- 따옴표, 백틱, 마크다운 코드블록, 부가 설명 없이 커밋 메시지 한 줄만 출력하세요.\n\n"
            f"{diff_context}"
        )
        args = build_agy_args(self.config, prompt, continue_session=False)
        effective_timeout = float(min(max(10, timeout_sec), self.config.default_timeout_sec))
        token = f"cmsg-{time.monotonic_ns()}"
        start_time = time.monotonic()

        async with lock:
            try:
                rc, stdout_text, stderr_text, timed_out, aborted, _ = await self._run_once(
                    project_path=Path(project.path),
                    args=args,
                    timeout_sec=effective_timeout,
                    stop_token=token,
                    start_time=start_time,
                    next_notify_at=None,
                )
            except FileNotFoundError:
                return None, f"agy 실행 파일을 찾을 수 없습니다: {self.config.agy_path}"
            finally:
                self._abort_requested.discard(token)

        if timed_out:
            return None, f"커밋 메시지 생성 시간이 초과되었습니다 ({int(effective_timeout)}초)."
        if aborted:
            return None, "커밋 메시지 생성이 중단되었습니다."
        if rc != 0:
            detail = stderr_text or stdout_text or f"exit={rc}"
            return None, f"agy 커밋 메시지 생성 실패: {detail}"

        msg = extract_generated_commit_message(stdout_text)
        if not msg:
            detail = stderr_text or "빈 응답이 반환되었습니다."
            return None, f"커밋 메시지를 추출하지 못했습니다: {detail}"
        return msg, ""

    async def list_models(self, timeout_sec: float = 15.0) -> tuple[list[tuple[str, str]], str]:
        """Run 'agy models' without holding any project lock and return (models, error)."""
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["NO_COLOR"] = "1"
        try:
            proc = await asyncio.create_subprocess_exec(
                self.config.agy_path,
                "models",
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
        except FileNotFoundError:
            return [], f"agy 실행 파일을 찾을 수 없습니다: {self.config.agy_path}"

        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
        except asyncio.TimeoutError:
            await kill_process_tree(proc.pid)
            await proc.wait()
            return [], f"모델 목록 조회 시간이 초과되었습니다 ({int(timeout_sec)}초)."

        stdout_text = strip_ansi(stdout_b.decode("utf-8", errors="replace")).strip()
        stderr_text = strip_ansi(stderr_b.decode("utf-8", errors="replace")).strip()
        if proc.returncode != 0:
            detail = stderr_text or stdout_text or f"exit={proc.returncode}"
            return [], f"agy models 조회 실패: {detail}"

        models = parse_agy_models_output(stdout_text)
        if not models:
            return [], "사용 가능한 모델 목록을 불러오지 못했습니다."
        return models, ""
