"""Safe asynchronous Git helper sharing per-project locks with agy_runner."""

from __future__ import annotations

import asyncio
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from config import ProjectBusyError, ProjectLockManager


def suggest_commit_message(last_prompt: str, max_len: int = 60) -> str:
    """Build a single-line default commit message from the previous user prompt."""
    collapsed = re.sub(r"\s+", " ", (last_prompt or "")).strip()
    if not collapsed:
        return "Update via vibe-bot"
    if len(collapsed) <= max_len:
        return collapsed
    return collapsed[: max_len - 3].rstrip() + "..."


@dataclass
class GitSummary:
    is_repo: bool
    branch: str = ""
    last_commit: str = ""
    status_short: str = ""
    untracked_files: list[str] = field(default_factory=list)
    error: str = ""

    @property
    def is_clean(self) -> bool:
        return self.is_repo and not self.status_short.strip() and not self.untracked_files

    def format_text(self) -> str:
        if not self.is_repo:
            return self.error or "Git 저장소가 아닙니다."
        status_text = self.status_short.strip() or "(변경 사항 없음)"
        lines = [
            f"브랜치: {self.branch or '(unknown)'}",
            f"최근 커밋: {self.last_commit or '(커밋 없음)'}",
            "변경 상태:",
            status_text,
        ]
        return "\n".join(lines)


@dataclass
class GitRemoteStatus:
    is_repo: bool
    branch: str = ""
    upstream: str = ""
    ahead: int = 0
    behind: int = 0
    is_clean: bool = True
    status_short: str = ""
    incoming_commits: list[str] = field(default_factory=list)
    error: str = ""

    @property
    def has_upstream(self) -> bool:
        return bool(self.upstream)

    @property
    def is_diverged(self) -> bool:
        return self.ahead > 0 and self.behind > 0

    @property
    def can_fast_forward_pull(self) -> bool:
        return (
            self.is_repo
            and not self.error
            and self.has_upstream
            and self.behind > 0
            and self.ahead == 0
            and self.is_clean
        )

    def sync_summary(self) -> str:
        if not self.is_repo:
            return self.error or "Git 저장소가 아닙니다."
        if self.error:
            return self.error
        if not self.has_upstream:
            return "원격 upstream 브랜치가 설정되어 있지 않습니다."
        if self.behind == 0 and self.ahead == 0:
            return "원격 저장소와 최신 상태입니다."
        if self.behind > 0 and self.ahead == 0:
            if self.is_clean:
                return f"원격에 새 커밋 {self.behind}건이 있습니다 (Fast-Forward Pull 가능)."
            return (
                f"원격에 새 커밋 {self.behind}건이 있지만 "
                "로컬 미커밋 변경 사항이 있어 바로 Pull할 수 없습니다."
            )
        if self.behind == 0 and self.ahead > 0:
            return f"원격보다 로컬이 {self.ahead}건 앞서 있습니다 (미푸시)."
        return f"로컬({self.ahead}건)과 원격({self.behind}건)이 분기되었습니다 (자동 Pull 불가)."


@dataclass
class GitActionResult:
    success: bool
    message: str
    detail: str = ""


def _format_fetch_error(stderr: str, stdout: str) -> str:
    """Build a concise user-facing Korean message for git fetch failures."""
    raw = (stderr or stdout).strip()
    lower = raw.lower()
    if any(
        needle in lower
        for needle in (
            "authentication failed",
            "could not read username",
            "terminal prompts disabled",
            "permission denied",
            "invalid username or token",
            "logon failed",
        )
    ):
        return (
            "원격 저장소 인증에 실패했습니다.\n"
            "로컬 PC 터미널에서 `git fetch`를 1회 실행해 자격 증명(GCM/SSH)을 갱신하세요."
            + (f"\n상세: {raw}" if raw else "")
        )
    if any(
        needle in lower
        for needle in (
            "could not resolve host",
            "unable to access",
            "failed to connect",
            "connection timed out",
        )
    ):
        return (
            "원격 저장소에 연결할 수 없습니다 (네트워크 또는 원격 주소 확인 필요)."
            + (f"\n상세: {raw}" if raw else "")
        )
    return f"git fetch 실패: {raw}" if raw else "git fetch 실행에 실패했습니다."


class GitHelper:
    """Runs git commands via create_subprocess_exec (shell=False) with shared locking."""

    def __init__(self, lock_manager: ProjectLockManager) -> None:
        self.lock_manager = lock_manager

    async def _run_git(self, project_path: str | Path, *args: str, timeout_sec: float = 60) -> tuple[int, str, str]:
        target_dir = Path(project_path)
        if not target_dir.is_dir():
            return 127, "", f"프로젝트 폴더를 찾을 수 없습니다: {target_dir}"
        env = os.environ.copy()
        env["GIT_TERMINAL_PROMPT"] = "0"
        try:
            proc = await asyncio.create_subprocess_exec(
                "git",
                "-c",
                "core.quotepath=false",
                *args,
                cwd=str(target_dir),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
        except FileNotFoundError:
            return 127, "", "git 실행 파일을 찾을 수 없습니다."

        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return 124, "", f"git 명령 시간이 초과되었습니다 ({int(timeout_sec)}초)."

        stdout = stdout_b.decode("utf-8", errors="replace").replace("\r\n", "\n").rstrip("\n")
        stderr = stderr_b.decode("utf-8", errors="replace").replace("\r\n", "\n").rstrip("\n")
        return proc.returncode or 0, stdout, stderr

    async def get_project_summary(self, project_path: str | Path) -> GitSummary:
        rc, out, err = await self._run_git(project_path, "rev-parse", "--is-inside-work-tree")
        if rc != 0 or out.strip() != "true":
            return GitSummary(is_repo=False, error=err or "Git 저장소가 아닙니다.")

        _, branch_out, _ = await self._run_git(project_path, "rev-parse", "--abbrev-ref", "HEAD")
        _, commit_out, _ = await self._run_git(project_path, "log", "-1", "--oneline")
        _, status_out, _ = await self._run_git(project_path, "status", "--short")
        _, untracked_out, _ = await self._run_git(
            project_path, "ls-files", "--others", "--exclude-standard"
        )
        untracked = [line for line in untracked_out.splitlines() if line.strip()]
        return GitSummary(
            is_repo=True,
            branch=branch_out.strip(),
            last_commit=commit_out.strip(),
            status_short=status_out,
            untracked_files=untracked,
        )

    async def get_diff_stat(self, project_path: str | Path) -> str:
        summary = await self.get_project_summary(project_path)
        if not summary.is_repo:
            return summary.error or "Git 저장소가 아닙니다."

        _, unstaged, _ = await self._run_git(project_path, "diff", "--stat")
        _, staged, _ = await self._run_git(project_path, "diff", "--cached", "--stat")

        sections: list[str] = []
        if staged.strip():
            sections.append("[Staged diff --stat]\n" + staged.strip())
        if unstaged.strip():
            sections.append("[Unstaged diff --stat]\n" + unstaged.strip())
        if summary.untracked_files:
            listed = "\n".join(f"  + {f}" for f in summary.untracked_files)
            sections.append(f"[Untracked 신규 파일 ({len(summary.untracked_files)}개)]\n{listed}")

        return "\n\n".join(sections) if sections else "변경 사항이 없습니다."

    async def get_diff_detail(self, project_path: str | Path) -> str:
        summary = await self.get_project_summary(project_path)
        if not summary.is_repo:
            return summary.error or "Git 저장소가 아닙니다."

        _, unstaged, _ = await self._run_git(project_path, "diff")
        _, staged, _ = await self._run_git(project_path, "diff", "--cached")

        sections: list[str] = []
        if staged.strip():
            sections.append("[Staged diff]\n" + staged)
        if unstaged.strip():
            sections.append("[Unstaged diff]\n" + unstaged)
        if summary.untracked_files:
            listed = "\n".join(f"  + {f}" for f in summary.untracked_files)
            sections.append(f"[Untracked 신규 파일 ({len(summary.untracked_files)}개)]\n{listed}")

        return "\n\n".join(sections) if sections else "표시할 Diff 또는 신규 파일이 없습니다."

    async def get_commit_context(
        self, project_path: str | Path, max_diff_chars: int = 6000
    ) -> str:
        """Build compact git status/diff/untracked context for AI commit message generation."""
        summary = await self.get_project_summary(project_path)
        if not summary.is_repo:
            return summary.error or "Git 저장소가 아닙니다."

        _, staged_stat, _ = await self._run_git(project_path, "diff", "--cached", "--stat")
        _, unstaged_stat, _ = await self._run_git(project_path, "diff", "--stat")
        _, staged_diff, _ = await self._run_git(project_path, "diff", "--cached")
        _, unstaged_diff, _ = await self._run_git(project_path, "diff")

        parts = [
            f"브랜치: {summary.branch or '(unknown)'}",
            "git status --short:",
            summary.status_short.strip() or "(없음)",
        ]
        if staged_stat.strip():
            parts.extend(["", "Staged diff --stat:", staged_stat.strip()])
        if unstaged_stat.strip():
            parts.extend(["", "Unstaged diff --stat:", unstaged_stat.strip()])

        combined_diff_parts: list[str] = []
        if staged_diff.strip():
            combined_diff_parts.append("[Staged diff]\n" + staged_diff.strip())
        if unstaged_diff.strip():
            combined_diff_parts.append("[Unstaged diff]\n" + unstaged_diff.strip())

        if combined_diff_parts:
            combined_diff = "\n\n".join(combined_diff_parts)
            if len(combined_diff) > max_diff_chars:
                combined_diff = combined_diff[:max_diff_chars].rstrip() + "\n...(이하 생략)"
            parts.extend(["", "변경 Diff:", combined_diff])

        if summary.untracked_files:
            parts.extend(
                [
                    "",
                    f"신규(untracked) 파일 ({len(summary.untracked_files)}개):",
                    "\n".join(f"- {f}" for f in summary.untracked_files),
                ]
            )
            root = Path(project_path)
            preview_count = 0
            for rel in summary.untracked_files:
                if preview_count >= 3:
                    break
                candidate = root / rel
                try:
                    if not candidate.is_file() or candidate.stat().st_size > 4096:
                        continue
                    content = candidate.read_bytes().decode("utf-8")
                    lines = content.replace("\r\n", "\n").splitlines()[:30]
                    if lines:
                        parts.extend(
                            ["", f"[신규 파일 미리보기: {rel}]", "\n".join(lines)]
                        )
                        preview_count += 1
                except (OSError, UnicodeDecodeError):
                    continue

        return "\n".join(parts)

    async def commit_and_push(self, project_path: str | Path, commit_message: str) -> GitActionResult:
        """Stage all changes, commit with safe argv message, and push step-by-step."""
        lock = self.lock_manager.get_lock(project_path)
        if lock.locked():
            raise ProjectBusyError("현재 이 프로젝트에서 다른 작업이 실행 중이라 Commit & Push할 수 없습니다.")

        clean_msg = commit_message.strip()
        if not clean_msg:
            return GitActionResult(success=False, message="커밋 메시지가 비어 있습니다.")

        async with lock:
            summary = await self.get_project_summary(project_path)
            if not summary.is_repo:
                return GitActionResult(success=False, message=summary.error or "Git 저장소가 아닙니다.")
            if summary.is_clean:
                return GitActionResult(success=False, message="커밋할 변경 사항이 없습니다 (working tree clean).")

            rc, out, err = await self._run_git(project_path, "add", "-A")
            if rc != 0:
                return GitActionResult(success=False, message="git add -A 실패", detail=err or out)

            rc, out, err = await self._run_git(project_path, "commit", "-m", clean_msg)
            if rc != 0:
                combined = f"{out}\n{err}".lower()
                if "nothing to commit" in combined:
                    return GitActionResult(success=False, message="커밋할 변경 사항이 없습니다.", detail=out or err)
                return GitActionResult(success=False, message="git commit 실패", detail=err or out)

            commit_output = out or err

            rc, push_out, push_err = await self._run_git(project_path, "push", timeout_sec=120)
            if rc != 0:
                combined = f"{push_out}\n{push_err}".lower()
                if "no upstream branch" in combined or "has no upstream" in combined:
                    hint = (
                        "로컬 커밋은 완료되었지만 원격 upstream 브랜치가 설정되어 있지 않습니다.\n"
                        f"로컬에서 `git push -u origin {summary.branch}`를 먼저 실행하세요."
                    )
                elif "non-fast-forward" in combined or "rejected" in combined or "fetch first" in combined:
                    hint = (
                        "로컬 커밋은 완료되었지만 원격 저장소에 새 커밋이 있어 Push가 거부되었습니다(non-fast-forward).\n"
                        "[원격 확인 / Pull]로 원격 상태를 확인하거나 로컬에서 pull/rebase 후 다시 시도하세요."
                    )
                else:
                    hint = "로컬 커밋은 완료되었지만 git push에 실패했습니다."
                return GitActionResult(
                    success=False,
                    message=hint,
                    detail="\n".join(part for part in (commit_output, push_err or push_out) if part),
                )

            return GitActionResult(
                success=True,
                message=f"Commit & Push 완료 (브랜치: {summary.branch})",
                detail="\n".join(part for part in (commit_output, push_out or push_err) if part),
            )

    async def revert_changes(self, project_path: str | Path) -> GitActionResult:
        """Safely revert tracked and untracked changes via git stash push -u."""
        lock = self.lock_manager.get_lock(project_path)
        if lock.locked():
            raise ProjectBusyError("현재 이 프로젝트에서 다른 작업이 실행 중이라 변경 취소할 수 없습니다.")

        async with lock:
            summary = await self.get_project_summary(project_path)
            if not summary.is_repo:
                return GitActionResult(success=False, message=summary.error or "Git 저장소가 아닙니다.")
            if summary.is_clean:
                return GitActionResult(success=False, message="되돌릴 변경 사항이 없습니다.")

            label = f"vibe-bot-revert-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
            rc, out, err = await self._run_git(project_path, "stash", "push", "-u", "-m", label)
            if rc != 0:
                return GitActionResult(success=False, message="git stash 되돌리기 실패", detail=err or out)

            combined = f"{out}\n{err}".lower()
            if "no local changes to save" in combined:
                return GitActionResult(success=False, message="되돌릴 변경 사항이 없습니다.", detail=out or err)

            return GitActionResult(
                success=True,
                message=(
                    f"변경 사항을 stash로 안전하게 보관했습니다.\n"
                    f"라벨: {label}\n"
                    "복구 방법: git stash list 확인 후 git stash pop"
                ),
                detail=out or err,
            )

    async def _resolve_upstream_and_remote(
        self, project_path: str | Path, branch: str
    ) -> tuple[str, str]:
        rc, upstream_out, _ = await self._run_git(
            project_path, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"
        )
        upstream = upstream_out.strip() if rc == 0 else ""
        if not upstream:
            return "", ""
        rc_rem, remote_out, _ = await self._run_git(
            project_path, "config", "--get", f"branch.{branch}.remote"
        )
        remote = remote_out.strip() if rc_rem == 0 and remote_out.strip() else upstream.split("/", 1)[0]
        return upstream, remote

    async def _get_ahead_behind(self, project_path: str | Path) -> tuple[int, int] | None:
        rc, out, _ = await self._run_git(
            project_path, "rev-list", "--left-right", "--count", "HEAD...@{u}"
        )
        if rc != 0:
            return None
        parts = out.strip().split()
        if len(parts) != 2:
            return None
        try:
            return int(parts[0]), int(parts[1])
        except ValueError:
            return None

    async def check_remote_status(
        self, project_path: str | Path, *, max_commits: int = 10
    ) -> GitRemoteStatus:
        """Fetch remote tracking branch and inspect ahead/behind status safely."""
        lock = self.lock_manager.get_lock(project_path)
        if lock.locked():
            raise ProjectBusyError(
                "현재 이 프로젝트에서 다른 작업이 실행 중이라 원격 상태를 확인할 수 없습니다."
            )

        async with lock:
            summary = await self.get_project_summary(project_path)
            if not summary.is_repo:
                return GitRemoteStatus(
                    is_repo=False,
                    error=summary.error or "Git 저장소가 아닙니다.",
                )
            if not summary.branch or summary.branch == "HEAD":
                return GitRemoteStatus(
                    is_repo=True,
                    branch=summary.branch or "HEAD",
                    is_clean=summary.is_clean,
                    status_short=summary.status_short,
                    error="detached HEAD 상태라 원격 브랜치와 비교할 수 없습니다.",
                )

            upstream, remote = await self._resolve_upstream_and_remote(
                project_path, summary.branch
            )
            if not upstream:
                return GitRemoteStatus(
                    is_repo=True,
                    branch=summary.branch,
                    is_clean=summary.is_clean,
                    status_short=summary.status_short,
                    error=(
                        "원격 upstream 브랜치가 설정되어 있지 않습니다.\n"
                        f"로컬에서 `git branch --set-upstream-to=origin/{summary.branch}` 또는 "
                        f"`git push -u origin {summary.branch}`를 먼저 설정하세요."
                    ),
                )

            rc, fetch_out, fetch_err = await self._run_git(
                project_path, "fetch", "--prune", remote, timeout_sec=60
            )
            if rc != 0:
                return GitRemoteStatus(
                    is_repo=True,
                    branch=summary.branch,
                    upstream=upstream,
                    is_clean=summary.is_clean,
                    status_short=summary.status_short,
                    error=_format_fetch_error(fetch_err, fetch_out),
                )

            counts = await self._get_ahead_behind(project_path)
            if counts is None:
                return GitRemoteStatus(
                    is_repo=True,
                    branch=summary.branch,
                    upstream=upstream,
                    is_clean=summary.is_clean,
                    status_short=summary.status_short,
                    error="원격 브랜치와의 커밋 차이를 계산하지 못했습니다.",
                )
            ahead, behind = counts

            incoming: list[str] = []
            if behind > 0:
                _, log_out, _ = await self._run_git(
                    project_path,
                    "log",
                    "--oneline",
                    f"-n{max(1, max_commits)}",
                    "HEAD..@{u}",
                )
                incoming = [line.strip() for line in log_out.splitlines() if line.strip()]

            return GitRemoteStatus(
                is_repo=True,
                branch=summary.branch,
                upstream=upstream,
                ahead=ahead,
                behind=behind,
                is_clean=summary.is_clean,
                status_short=summary.status_short,
                incoming_commits=incoming,
            )

    async def pull_ff_only(self, project_path: str | Path) -> GitActionResult:
        """Safely pull remote changes using fast-forward only on a clean working tree."""
        lock = self.lock_manager.get_lock(project_path)
        if lock.locked():
            raise ProjectBusyError(
                "현재 이 프로젝트에서 다른 작업이 실행 중이라 Pull할 수 없습니다."
            )

        async with lock:
            summary = await self.get_project_summary(project_path)
            if not summary.is_repo:
                return GitActionResult(
                    success=False,
                    message=summary.error or "Git 저장소가 아닙니다.",
                )
            if not summary.branch or summary.branch == "HEAD":
                return GitActionResult(
                    success=False,
                    message="detached HEAD 상태에서는 자동 Pull을 실행할 수 없습니다.",
                )
            if not summary.is_clean:
                return GitActionResult(
                    success=False,
                    message=(
                        "로컬에 커밋되지 않은 변경 사항이 있어 Pull을 중단했습니다.\n"
                        "[Commit & Push] 또는 [변경 취소]로 정리한 뒤 다시 시도하세요."
                    ),
                    detail=summary.status_short.strip(),
                )

            upstream, remote = await self._resolve_upstream_and_remote(
                project_path, summary.branch
            )
            if not upstream:
                return GitActionResult(
                    success=False,
                    message="원격 upstream 브랜치가 설정되어 있지 않아 Pull할 수 없습니다.",
                )

            rc, fetch_out, fetch_err = await self._run_git(
                project_path, "fetch", "--prune", remote, timeout_sec=60
            )
            if rc != 0:
                return GitActionResult(
                    success=False,
                    message=_format_fetch_error(fetch_err, fetch_out),
                )

            counts = await self._get_ahead_behind(project_path)
            if counts is None:
                return GitActionResult(
                    success=False,
                    message="원격 브랜치와의 커밋 차이를 확인하지 못했습니다.",
                )
            ahead, behind = counts
            if behind == 0:
                extra = f" (로컬 미푸시 {ahead}건)" if ahead > 0 else ""
                return GitActionResult(
                    success=True,
                    message=f"이미 최신 상태입니다 (브랜치: {summary.branch}){extra}.",
                )
            if ahead > 0:
                return GitActionResult(
                    success=False,
                    message=(
                        f"로컬({ahead}건)과 원격({behind}건)이 분기되어 Fast-Forward Pull할 수 없습니다.\n"
                        "로컬 PC에서 직접 merge 또는 rebase 하세요."
                    ),
                )

            rc, pull_out, pull_err = await self._run_git(
                project_path, "pull", "--ff-only", timeout_sec=120
            )
            if rc != 0:
                return GitActionResult(
                    success=False,
                    message="git pull --ff-only 실행에 실패했습니다.",
                    detail="\n".join(part for part in (pull_out, pull_err) if part),
                )

            _, latest_commit, _ = await self._run_git(project_path, "log", "-1", "--oneline")
            detail_parts = []
            if latest_commit.strip():
                detail_parts.append(f"현재 최신 커밋: {latest_commit.strip()}")
            pull_detail = "\n".join(part for part in (pull_out, pull_err) if part).strip()
            if pull_detail:
                detail_parts.append(pull_detail)
            return GitActionResult(
                success=True,
                message=f"Pull 완료 (브랜치: {summary.branch}, 원격 커밋 {behind}건 반영)",
                detail="\n\n".join(detail_parts),
            )
