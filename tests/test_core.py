"""Unit tests for vibe-bot core logic, security, parsing, formatting, and git helper."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from agy_runner import (
    AgyRunner,
    build_agy_args,
    build_new_session_prompt,
    extract_generated_commit_message,
    is_no_previous_conversation_error,
    is_permission_blocked_result,
    parse_agy_models_output,
    strip_ansi,
)
from bot import (
    ActionTokenStore,
    ChatStateManager,
    FileReloadWatcher,
    SingleInstanceLock,
    VibeBot,
    format_diff_text_to_html,
    format_log_preview,
    format_project_banner,
    format_project_banner_html,
    format_project_label_html,
    format_rich_text_to_html,
    is_authorized_chat,
    make_callback_data,
    should_attach_as_file,
    split_html_message_chunks,
    split_message_chunks,
    strip_html_for_log,
    truncate_html_preview,
)
from config import (
    AppConfig,
    ProjectBusyError,
    ProjectEntry,
    ProjectLockManager,
    ProjectStore,
    RuntimeConfigManager,
    StateStore,
    clean_title,
    normalize_alias,
    parse_add_command_args,
    parse_add_command_with_title,
    parse_set_command_args,
    parse_title_command_args,
    resolve_existing_dir,
    sort_projects_for_display,
    split_projects_for_display,
    validate_alias,
    validate_env_file,
)
from git_helper import GitHelper, GitRemoteStatus, _format_fetch_error, suggest_commit_message
import sys_helper
from sys_helper import (
    BatteryStatus,
    LhmBatteryStats,
    LhmCpuStats,
    LhmGpuStats,
    LhmHardwareStats,
    PCStatus,
    PowerScheme,
    decode_windows_output,
    extract_lhm_cpu_temperature,
    extract_lhm_hardware_stats,
    format_battery_remaining_time,
    get_cpu_temperature,
    get_lhm_hardware_stats,
    get_pc_status,
    get_power_schemes,
    is_valid_guid,
    parse_active_power_scheme,
    parse_lhm_numeric_value,
    parse_power_schemes,
    parse_temperature_value,
    set_power_scheme,
)


def _make_config(base_dir: Path, **overrides: object) -> AppConfig:
    defaults: dict[str, object] = {
        "base_dir": base_dir,
        "telegram_bot_token": "123:SECRET_TOKEN_VALUE",
        "allowed_chat_id": 424242,
        "agy_path": r"C:\agy\agy.exe",
        "agy_mode": "auto",
        "agy_model": "",
        "agy_effort": "",
        "agy_sandbox": False,
        "workspace_root": "",
        "default_timeout_sec": 300,
        "progress_notify_sec": 60,
        "log_dir": base_dir / "logs",
    }
    defaults.update(overrides)
    return AppConfig(**defaults)  # type: ignore[arg-type]


class SecurityAndCallbackTests(unittest.TestCase):
    def test_authorization_allows_only_matching_private_chat(self) -> None:
        self.assertTrue(is_authorized_chat(424242, "private", 424242))
        self.assertFalse(is_authorized_chat(999999, "private", 424242))
        self.assertFalse(is_authorized_chat(424242, "group", 424242))
        self.assertFalse(is_authorized_chat(424242, "supergroup", 424242))
        self.assertFalse(is_authorized_chat(424242, "channel", 424242))
        self.assertFalse(is_authorized_chat(None, "private", 424242))
        self.assertFalse(is_authorized_chat(424242, None, 424242))

    def test_callback_data_enforces_64_utf8_bytes_with_korean_and_long_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            korean_dir = root / "한글프로젝트이름아주길게테스트하는폴더_바이브코딩_원격제어"
            korean_dir.mkdir()
            store = ProjectStore(root / "projects.json")
            _, entry = store.toggle_scanned_folder(korean_dir)
            self.assertLessEqual(len(entry.alias), 24)

            markup = VibeBot._build_main_menu_keyboard([entry], selected_entry=entry)
            self.assertEqual(len(markup.inline_keyboard[0]), 1)
            self.assertEqual(markup.inline_keyboard[0][0].callback_data, f"proj:{entry.alias}")
            for row in markup.inline_keyboard:
                for btn in row:
                    self.assertIsNotNone(btn.callback_data)
                    self.assertLessEqual(len(btn.callback_data.encode("utf-8")), 64)

            proj_markup = VibeBot._build_project_keyboard(entry, new_armed=True)
            done_markup = VibeBot._build_done_keyboard(entry)
            for mk in (proj_markup, done_markup):
                self.assertEqual(len(mk.inline_keyboard[0]), 1)
                self.assertEqual(mk.inline_keyboard[0][0].callback_data, f"proj:{entry.alias}")
                for row in mk.inline_keyboard:
                    for btn in row:
                        self.assertLessEqual(len(btn.callback_data.encode("utf-8")), 64)

            scan_cb = make_callback_data("scan", "999")
            self.assertLessEqual(len(scan_cb.encode("utf-8")), 64)

            with self.assertRaises(ValueError):
                make_callback_data("proj", "가" * 30)

    def test_safe_summary_never_leaks_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(Path(tmp))
            summary = cfg.safe_summary()
            self.assertNotIn("SECRET_TOKEN_VALUE", summary)
            self.assertIn("AGY_MODE: auto", summary)


class AddCommandAndAliasTests(unittest.TestCase):
    def test_parse_add_command_with_spaces_and_quotes(self) -> None:
        alias, path = parse_add_command_args(r'/add my-app "C:\Users\홍길동\OneDrive\Desktop\내 프로젝트"')
        self.assertEqual(alias, "my-app")
        self.assertEqual(path, r"C:\Users\홍길동\OneDrive\Desktop\내 프로젝트")

        alias2, path2 = parse_add_command_args(r"/add@my_vibe_bot app_2 C:\My Folder\Sub Dir")
        self.assertEqual(alias2, "app_2")
        self.assertEqual(path2, r"C:\My Folder\Sub Dir")

    def test_parse_add_command_rejects_invalid_alias_and_missing_args(self) -> None:
        with self.assertRaises(ValueError):
            parse_add_command_args("/add only-alias")
        with self.assertRaises(ValueError):
            validate_alias("한글별칭")
        with self.assertRaises(ValueError):
            validate_alias("a" * 25)

    def test_resolve_existing_dir_rejects_missing_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "does-not-exist"
            with self.assertRaises(ValueError):
                resolve_existing_dir(str(missing))

            existing = Path(tmp) / "real dir"
            existing.mkdir()
            self.assertEqual(resolve_existing_dir(str(existing)), existing.resolve())

    def test_normalize_alias_handles_korean_and_collisions(self) -> None:
        a1 = normalize_alias("한글 폴더")
        a2 = normalize_alias("한글 폴더", [a1])
        self.assertRegex(a1, r"^[A-Za-z0-9_-]{1,24}$")
        self.assertRegex(a2, r"^[A-Za-z0-9_-]{1,24}$")
        self.assertNotEqual(a1, a2)

    def test_add_with_title_update_limit_and_legacy_migration(self) -> None:
        alias, raw_path, title = parse_add_command_with_title(
            r'/add my-app "C:\dev\My App" | 일정 관리 캘린더 웹앱'
        )
        self.assertEqual(alias, "my-app")
        self.assertEqual(raw_path, r"C:\dev\My App")
        self.assertEqual(title, "일정 관리 캘린더 웹앱")

        t_alias, t_text = parse_title_command_args("/title@vibe my-app   새 별칭 제목  ")
        self.assertEqual(t_alias, "my-app")
        self.assertEqual(t_text, "새 별칭 제목")
        # Legacy /desc command still supported
        d_alias, d_text = parse_title_command_args("/desc my-app 구버전 명령")
        self.assertEqual((d_alias, d_text), ("my-app", "구버전 명령"))
        _, t_clear = parse_title_command_args("/title my-app -")
        self.assertEqual(t_clear, "")

        # 30-char limit enforced strictly
        self.assertEqual(len(clean_title("가" * 30, strict=True)), 30)
        with self.assertRaises(ValueError):
            clean_title("가" * 31, strict=True)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = root / "kiwoom-trader"
            proj.mkdir()
            # Legacy JSON using "description" migrates seamlessly to "title"
            (root / "projects.json").write_text(
                f'[{{"alias":"kiwoom-trader","name":"kiwoom-trader","path":"{str(proj).replace(chr(92), chr(92)*2)}","description":"키움증권 트래이더 봇"}}]',
                encoding="utf-8",
            )
            store = ProjectStore(root / "projects.json")
            migrated = store.get("kiwoom-trader")
            self.assertIsNotNone(migrated)
            assert migrated is not None
            self.assertEqual(migrated.title, "키움증권 트래이더 봇")
            self.assertEqual(migrated.display_label, "키움증권 트래이더 봇 (kiwoom-trader)")

            # Main menu & selected project banner buttons use "별칭 (폴더명)"
            menu = VibeBot._build_main_menu_keyboard([migrated], selected_entry=migrated)
            self.assertEqual(
                menu.inline_keyboard[0][0].text,
                "현재 선택: 키움증권 트래이더 봇 (kiwoom-trader)",
            )
            self.assertEqual(menu.inline_keyboard[1][0].text, "키움증권 트래이더 봇 (kiwoom-trader)")

            proj_kb = VibeBot._build_project_keyboard(migrated, new_armed=False)
            self.assertEqual(
                proj_kb.inline_keyboard[0][0].text,
                "키움증권 트래이더 봇 (kiwoom-trader)",
            )
            done_kb = VibeBot._build_done_keyboard(migrated)
            self.assertEqual(
                done_kb.inline_keyboard[0][0].text,
                "키움증권 트래이더 봇 (kiwoom-trader)",
            )

            # Updating and rejecting >30 chars
            with self.assertRaises(ValueError):
                store.update_title("kiwoom-trader", "가" * 31)
            updated = store.update_title("kiwoom-trader", "키움 자동매매 봇")
            self.assertEqual(updated.title, "키움 자동매매 봇")

            reloaded = ProjectStore(root / "projects.json")
            self.assertEqual(reloaded.get("kiwoom-trader").title, "키움 자동매매 봇")  # type: ignore[union-attr]

            cleared = reloaded.update_title("kiwoom-trader", "-")
            self.assertEqual(cleared.title, "")
            self.assertEqual(cleared.display_label, "kiwoom-trader")
            self.assertEqual(
                VibeBot._build_project_keyboard(cleared, new_armed=False).inline_keyboard[0][0].text,
                "kiwoom-trader",
            )

    def test_project_list_sorting_recent_top3_and_korean_alphabetical(self) -> None:
        entries = [
            ProjectEntry(alias="p-z", name="zeta-app", path=r"C:\dev\zeta-app"),
            ProjectEntry(alias="p-a", name="alpha-app", path=r"C:\dev\alpha-app"),
            ProjectEntry(alias="p-k", name="kiwoom", path=r"C:\dev\kiwoom", title="키움 트레이더"),
            ProjectEntry(alias="p-g", name="budget", path=r"C:\dev\budget", title="가계부"),
            ProjectEntry(alias="p-c", name="schedule", path=r"C:\dev\schedule", title="캘린더"),
            ProjectEntry(alias="p-m", name="memo", path=r"C:\dev\memo", title="메모장"),
        ]

        # Without recent history: Hangul (가나다순, 별칭 포함) then English (ABC순)
        ordered_default = sort_projects_for_display(entries)
        self.assertEqual(
            [e.alias for e in ordered_default],
            ["p-g", "p-m", "p-c", "p-k", "p-a", "p-z"],
        )

        # Recent selections persist in StateStore, dedupe on re-select, and cap top 3 in display
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            st = StateStore(state_path)
            st.set_selected("p-a")
            st.set_selected("p-z")
            st.set_selected("p-k")
            st.set_selected("p-m")
            st.set_selected("p-z")  # Moves p-z back to #1 without duplicating
            self.assertEqual(st.recent_aliases, ["p-z", "p-m", "p-k", "p-a"])

            reloaded_st = StateStore(state_path)
            self.assertEqual(reloaded_st.recent_aliases, ["p-z", "p-m", "p-k", "p-a"])

            recent, others = split_projects_for_display(entries, reloaded_st.recent_aliases)
            self.assertEqual([e.alias for e in recent], ["p-z", "p-m", "p-k"])
            self.assertEqual([e.alias for e in others], ["p-g", "p-c", "p-a"])

            # Main menu keyboard puts selected banner row first, then recent 3 (with ★), then 가나다순
            selected = entries[0]  # p-z
            menu = VibeBot._build_main_menu_keyboard(
                entries, selected_entry=selected, recent_aliases=reloaded_st.recent_aliases
            )
            button_callbacks = [row[0].callback_data for row in menu.inline_keyboard[:7]]
            self.assertEqual(
                button_callbacks,
                [
                    "proj:p-z",  # 현재 선택 banner
                    "proj:p-z",  # recent #1
                    "proj:p-m",  # recent #2
                    "proj:p-k",  # recent #3
                    "proj:p-g",  # 가계부
                    "proj:p-c",  # 캘린더
                    "proj:p-a",  # alpha-app
                ],
            )
            button_texts = [row[0].text for row in menu.inline_keyboard[:7]]
            self.assertEqual(
                button_texts,
                [
                    "현재 선택: zeta-app",
                    "★ zeta-app",
                    "★ 메모장 (memo)",
                    "★ 키움 트레이더 (kiwoom)",
                    "가계부 (budget)",
                    "캘린더 (schedule)",
                    "alpha-app",
                ],
            )

            menu_text = VibeBot._build_main_menu_text(
                entries, selected_entry=selected, recent_aliases=reloaded_st.recent_aliases
            )
            self.assertIn("[최근 선택]\n★ zeta-app (선택됨)\n★ 메모장 (memo)\n★ 키움 트레이더 (kiwoom)", menu_text)
            self.assertIn("[가나다순]\n- 가계부 (budget)\n- 캘린더 (schedule)\n- alpha-app", menu_text)

            # Removing a recent project lets the 4th recent project step into slot #3
            reloaded_st.remove_recent("p-k")
            recent_after, _ = split_projects_for_display(entries, reloaded_st.recent_aliases)
            self.assertEqual([e.alias for e in recent_after], ["p-z", "p-m", "p-a"])


class AgyRunnerLogicTests(unittest.TestCase):
    def test_build_agy_args_modes_and_optional_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cfg_auto = _make_config(base, agy_mode="auto")
            self.assertEqual(
                build_agy_args(cfg_auto, "hello", continue_session=True),
                [r"C:\agy\agy.exe", "--mode=auto", "-c", "-p", "hello"],
            )

            cfg_default = _make_config(
                base,
                agy_mode="default",
                agy_model="gemini-pro",
                agy_effort="high",
                agy_sandbox=True,
                agy_skip_permissions=True,
            )
            self.assertEqual(
                build_agy_args(cfg_default, "hello", continue_session=False),
                [
                    r"C:\agy\agy.exe",
                    "--model",
                    "gemini-pro",
                    "--effort",
                    "high",
                    "--sandbox",
                    "--dangerously-skip-permissions",
                    "-p",
                    "hello",
                ],
            )

    def test_permission_blocked_detection(self) -> None:
        win10_stderr = (
            "warning: --mode auto is not available: sandboxing on Windows requires Windows 11 24H2 "
            "or later; continuing in the default mode.\n"
            'jetski: no output produced — a tool required the "write_file" permission that cannot '
            "be granted in print mode."
        )
        self.assertTrue(is_permission_blocked_result(0, "", win10_stderr))
        self.assertFalse(is_permission_blocked_result(0, "수정 완료했습니다.", ""))
        self.assertFalse(is_permission_blocked_result(0, "", ""))

    def test_build_new_session_prompt_checks_existing_docs_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp)
            self.assertEqual(build_new_session_prompt(proj, "요청"), "요청")

            (proj / "GEMINI.md").write_text("# rules", encoding="utf-8")
            p1 = build_new_session_prompt(proj, "요청")
            self.assertIn("GEMINI.md", p1)
            self.assertNotIn("HANDOFF.md", p1)

            (proj / "HANDOFF.md").write_text("# handoff", encoding="utf-8")
            p2 = build_new_session_prompt(proj, "요청")
            self.assertIn("HANDOFF.md", p2)
            self.assertIn("GEMINI.md", p2)

    def test_no_previous_conversation_detection(self) -> None:
        self.assertTrue(
            is_no_previous_conversation_error(1, "", "Error: no previous conversation found")
        )
        self.assertTrue(is_no_previous_conversation_error(1, "", "이전 대화가 없습니다."))
        self.assertFalse(is_no_previous_conversation_error(0, "no previous conversation", ""))
        self.assertFalse(is_no_previous_conversation_error(1, "", "syntax error"))

    def test_runner_falls_back_once_when_continue_has_no_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "proj"
            proj.mkdir()
            (proj / "GEMINI.md").write_text("# g", encoding="utf-8")
            store = ProjectStore(Path(tmp) / "projects.json")
            entry = store.add("proj", str(proj))
            cfg = _make_config(Path(tmp), progress_notify_sec=0)
            runner = AgyRunner(cfg, ProjectLockManager())

            calls: list[list[str]] = []

            async def fake_run_once(**kwargs: object):
                args = kwargs["args"]
                calls.append(list(args))  # type: ignore[arg-type]
                if len(calls) == 1:
                    return 1, "", "no previous conversation", False, False, None
                return 0, "done", "", False, False, None

            with patch.object(runner, "_run_once", side_effect=fake_run_once):
                result = asyncio.run(
                    runner.run(
                        project=entry,
                        user_prompt="테스트",
                        use_continue=True,
                        stop_token="tok1",
                    )
                )

            self.assertEqual(len(calls), 2)
            self.assertIn("-c", calls[0])
            self.assertNotIn("-c", calls[1])
            self.assertIn("GEMINI.md", calls[1][-1])
            self.assertTrue(result.fallback_to_new)
            self.assertFalse(result.used_continue)
            self.assertEqual(result.output, "done")

    def test_extract_generated_commit_message(self) -> None:
        raw = "\x1b[32m```\n커밋 메시지: `feat: 캘린더 설정 탭을 맨 앞으로 이동`\n```\x1b[0m\n추가 설명"
        self.assertEqual(
            extract_generated_commit_message(raw),
            "feat: 캘린더 설정 탭을 맨 앞으로 이동",
        )
        self.assertEqual(extract_generated_commit_message("```\n\n```"), "")

    def test_generate_commit_message_excludes_continue_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "proj"
            proj.mkdir()
            store = ProjectStore(Path(tmp) / "projects.json")
            entry = store.add("proj", str(proj))
            cfg = _make_config(Path(tmp))
            runner = AgyRunner(cfg, ProjectLockManager())
            captured_args: list[str] = []

            async def fake_run_once(**kwargs: object):
                captured_args.extend(list(kwargs["args"]))  # type: ignore[arg-type]
                return 0, "fix: 설정 탭 정렬 순서 수정", "", False, False, None

            with patch.object(runner, "_run_once", side_effect=fake_run_once):
                msg, err = asyncio.run(
                    runner.generate_commit_message(
                        project=entry, diff_context="M settings.tsx"
                    )
                )

            self.assertEqual(err, "")
            self.assertEqual(msg, "fix: 설정 탭 정렬 순서 수정")
            self.assertNotIn("-c", captured_args)


class FormattingAndTokenTests(unittest.TestCase):
    def test_ansi_strip_chunk_split_and_attach_threshold(self) -> None:
        colored = "\x1b[32mHello\x1b[0m\r\nWorld\x1b]0;title\x07"
        self.assertEqual(strip_ansi(colored), "Hello\nWorld")

        lines = "\n".join(f"line {i:04d} " + ("x" * 90) for i in range(60))
        chunks = split_message_chunks(lines, max_len=3800)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 3800)

        self.assertFalse(should_attach_as_file("short text"))
        self.assertTrue(should_attach_as_file("a" * 10001))

    def test_action_token_expiration_and_single_use(self) -> None:
        store = ActionTokenStore(ttl_sec=300)
        tok = store.create({"kind": "confirm_push", "alias": "app"}, now=100.0)
        payload, err = store.consume(tok, now=150.0)
        self.assertIsNone(err)
        self.assertEqual(payload, {"kind": "confirm_push", "alias": "app"})

        # Second use blocked
        payload2, err2 = store.consume(tok, now=151.0)
        self.assertIsNone(payload2)
        self.assertIsNotNone(err2)

        # Expiration blocked
        tok_exp = store.create({"kind": "confirm_revert"}, now=200.0)
        payload3, err3 = store.consume(tok_exp, now=501.0)
        self.assertIsNone(payload3)
        self.assertIn("만료", err3 or "")

        # Per-token custom TTL (e.g. long-running stop token > 5 min)
        tok_long = store.create({"kind": "stop", "alias": "app"}, now=100.0, ttl_sec=960)
        payload4, err4 = store.consume(tok_long, now=600.0)
        self.assertIsNone(err4)
        self.assertEqual(payload4, {"kind": "stop", "alias": "app"})

        tok_long_exp = store.create({"kind": "stop", "alias": "app"}, now=100.0, ttl_sec=960)
        payload5, err5 = store.consume(tok_long_exp, now=1061.0)
        self.assertIsNone(payload5)
        self.assertIn("만료", err5 or "")

    def test_chat_state_transitions_and_cancel(self) -> None:
        sm = ChatStateManager()
        self.assertEqual(sm.get(), (ChatStateManager.IDLE, None))
        sm.set_awaiting_commit("my-app")
        self.assertEqual(sm.get(), (ChatStateManager.AWAITING_COMMIT_MSG, "my-app"))
        sm.set_awaiting_title("my-app")
        self.assertEqual(sm.get(), (ChatStateManager.AWAITING_PROJECT_TITLE, "my-app"))
        sm.clear()
        self.assertEqual(sm.get(), (ChatStateManager.IDLE, None))

    def test_format_project_banner(self) -> None:
        e1 = ProjectEntry(alias="cal", name="simple-schedule", path=r"C:\dev\simple-schedule")
        b1 = format_project_banner(e1)
        self.assertIn("[ simple-schedule ]", b1)
        self.assertNotIn("폴더:", b1)

        b1_html = format_project_banner_html(e1)
        self.assertIn("<b>[ simple-schedule ]</b>", b1_html)
        self.assertNotIn("폴더:", b1_html)

        e2 = ProjectEntry(
            alias="cal",
            name="simple-schedule",
            path=r"C:\dev\simple-schedule",
            title="캘린더 & 일정 <앱>",
        )
        b2 = format_project_banner(e2)
        self.assertIn("[ 캘린더 & 일정 <앱> ]", b2)
        self.assertIn("폴더: simple-schedule", b2)

        b2_html = format_project_banner_html(e2)
        self.assertIn("<b>[ 캘린더 &amp; 일정 &lt;앱&gt; ]</b>", b2_html)
        self.assertIn("폴더: <b>simple-schedule</b>", b2_html)
        self.assertEqual(
            format_project_label_html(e2),
            "<b>캘린더 &amp; 일정 &lt;앱&gt; (simple-schedule)</b>",
        )

    def test_main_menu_html_bolds_titles_and_project_labels(self) -> None:
        entries = [
            ProjectEntry(alias="p-z", name="zeta-app", path=r"C:\dev\zeta-app"),
            ProjectEntry(alias="p-g", name="budget", path=r"C:\dev\budget", title="가계부"),
        ]
        menu_html = VibeBot._build_main_menu_html(
            entries, selected_entry=entries[0], recent_aliases=["p-z"]
        )
        self.assertIn("<b>[프로젝트 목록] 등록 2개</b>", menu_html)
        self.assertIn("<b>[최근 선택]</b>", menu_html)
        self.assertIn("★ <b>zeta-app</b> (선택됨)", menu_html)
        self.assertIn("<b>[가나다순]</b>", menu_html)
        self.assertIn("- <b>가계부 (budget)</b>", menu_html)

    def test_rich_text_and_diff_html_formatting(self) -> None:
        sample = (
            "## 전체 동작 흐름\n"
            "1. **감시 대상**: `bot.py` & `config.py`\n"
            "2. 백그라운드 감시 루프 (a < b)\n"
            "  1) 세부 항목\n"
            "(3) 괄호 번호\n"
            "① 원문자 번호\n"
            "[현재 적용 설정]\n"
            "```python\n"
            "# 코드 주석은 제목 아님\n"
            "1. 코드 안의 번호\n"
            "x = a < b\n"
            "```"
        )
        rendered = format_rich_text_to_html(sample)
        self.assertIn("<b>전체 동작 흐름</b>", rendered)
        self.assertIn("<b>1. 감시 대상</b>: `bot.py` &amp; `config.py`", rendered)
        self.assertIn("<b>2.</b> 백그라운드 감시 루프 (a &lt; b)", rendered)
        self.assertIn("  <b>1)</b> 세부 항목", rendered)
        self.assertIn("<b>(3)</b> 괄호 번호", rendered)
        self.assertIn("<b>①</b> 원문자 번호", rendered)
        self.assertIn("<b>[현재 적용 설정]</b>", rendered)
        self.assertIn("# 코드 주석은 제목 아님", rendered)
        self.assertNotIn("<b># 코드 주석은 제목 아님</b>", rendered)
        self.assertIn("1. 코드 안의 번호", rendered)
        self.assertNotIn("<b>1.</b> 코드 안의 번호", rendered)
        self.assertIn("x = a &lt; b", rendered)

        diff_sample = (
            "[Staged diff --stat]\n"
            " bot.py | 10 +++++-----\n"
            "@@ -1,2 +1,2 @@\n"
            "+1. **raw diff <tag>**\n"
            "[Untracked 신규 파일 (1개)]\n"
            "  + new.py"
        )
        diff_html = format_diff_text_to_html(diff_sample)
        self.assertIn("<b>[Staged diff --stat]</b>", diff_html)
        self.assertIn("<b>[Untracked 신규 파일 (1개)]</b>", diff_html)
        self.assertIn("+1. **raw diff &lt;tag&gt;**", diff_html)

    def test_split_html_chunks_and_preview_preserve_balanced_bold_tags(self) -> None:
        long_bold = "<b>" + ("가" * 60) + "</b>"
        chunks = split_html_message_chunks(long_bold, max_len=25)
        self.assertGreater(len(chunks), 2)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 25)
            self.assertEqual(chunk.count("<b>"), chunk.count("</b>"))
        self.assertEqual(strip_html_for_log("".join(chunks)), "가" * 60)

        preview = truncate_html_preview("<b>제목 &amp; 설명 " + ("x" * 50) + "</b>", max_chars=9)
        self.assertEqual(preview, "<b>제목</b>")
        self.assertEqual(preview.count("<b>"), preview.count("</b>"))

    def test_suggest_commit_message(self) -> None:
        self.assertEqual(suggest_commit_message(""), "Update via vibe-bot")
        self.assertEqual(suggest_commit_message("  첫 줄\n두 번째 줄  "), "첫 줄 두 번째 줄")
        long_msg = suggest_commit_message("a" * 100, max_len=60)
        self.assertLessEqual(len(long_msg), 60)
        self.assertTrue(long_msg.endswith("..."))

    def test_single_instance_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "vibe-bot.lock"
            lock1 = SingleInstanceLock(lock_path)
            lock2 = SingleInstanceLock(lock_path)
            self.assertTrue(lock1.acquire())
            try:
                self.assertFalse(lock2.acquire())
            finally:
                lock1.release()
            self.assertTrue(lock2.acquire())
            lock2.release()


class LifecycleLoggingAndReloadTests(unittest.TestCase):
    def test_format_log_preview_redacts_token_and_truncates(self) -> None:
        secret = "12345:MY_SUPER_SECRET_TOKEN"
        text = f"line1\nline2 token={secret}\n" + ("x" * 500)
        preview = format_log_preview(text, max_len=80, secret_token=secret)
        self.assertNotIn(secret, preview)
        self.assertIn("[REDACTED]", preview)
        self.assertIn("총", preview)

    def test_lock_manager_any_busy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p1 = Path(tmp) / "p1"
            p2 = Path(tmp) / "p2"
            mgr = ProjectLockManager()
            self.assertFalse(mgr.any_busy())

            async def check() -> None:
                async with mgr.get_lock(p1):
                    self.assertTrue(mgr.any_busy())
                    self.assertTrue(mgr.is_busy(p1))
                    self.assertFalse(mgr.is_busy(p2))
                self.assertFalse(mgr.any_busy())

            asyncio.run(check())

    def test_validate_env_file_parses_new_options_without_mutating_environ(self) -> None:
        import os

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            env_file = base / ".env"
            env_file.write_text(
                "\n".join(
                    [
                        "TELEGRAM_BOT_TOKEN=999:TEST",
                        "TELEGRAM_ALLOWED_CHAT_ID=123456",
                        "RUN_IN_BACKGROUND=true",
                        "AUTO_RELOAD=false",
                        "AUTO_RELOAD_INTERVAL_SEC=7",
                        "NOTIFY_LIFECYCLE=true",
                        "AGY_SKIP_PERMISSIONS=true",
                    ]
                ),
                encoding="utf-8",
            )
            before_interval = os.environ.get("AUTO_RELOAD_INTERVAL_SEC")
            cfg = validate_env_file(base, env_file)
            self.assertTrue(cfg.run_in_background)
            self.assertFalse(cfg.auto_reload)
            self.assertEqual(cfg.auto_reload_interval_sec, 7)
            self.assertTrue(cfg.notify_lifecycle)
            self.assertTrue(cfg.agy_skip_permissions)
            self.assertEqual(os.environ.get("AUTO_RELOAD_INTERVAL_SEC"), before_interval)
            self.assertEqual(cfg.lhm_url, "http://localhost:8085/data.json")
            self.assertEqual(cfg.lhm_timeout_sec, 2.0)
            summary = cfg.safe_summary()
            self.assertIn("RUN_IN_BACKGROUND: true", summary)
            self.assertIn("AUTO_RELOAD: false", summary)
            self.assertIn("NOTIFY_LIFECYCLE: true", summary)
            self.assertIn("AGY_SKIP_PERMISSIONS: true", summary)
            self.assertIn("LHM_URL: http://localhost:8085/data.json", summary)
            self.assertIn("LHM_TIMEOUT_SEC: 2.0", summary)
            self.assertNotIn("999:TEST", summary)

    def test_file_reload_watcher_detects_and_validates_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            py_file = base / "bot.py"
            env_file = base / ".env"
            py_file.write_text("x = 1\n", encoding="utf-8")
            env_file.write_text(
                "TELEGRAM_BOT_TOKEN=999:OK\nTELEGRAM_ALLOWED_CHAT_ID=42\n",
                encoding="utf-8",
            )

            watcher = FileReloadWatcher(base, ("bot.py", ".env"))
            self.assertEqual(watcher.detect_changes(), [])

            # Invalid python syntax -> rejected
            py_file.write_text("def broken(:\n", encoding="utf-8")
            changed = watcher.detect_changes()
            self.assertEqual(changed, [py_file])
            err = watcher.validate_changes(changed)
            self.assertIsNotNone(err)
            self.assertIn("문법", err or "")
            watcher.refresh_baseline()

            # Fixed python syntax -> accepted
            py_file.write_text("x = 222\n", encoding="utf-8")
            changed = watcher.detect_changes()
            self.assertEqual(changed, [py_file])
            self.assertIsNone(watcher.validate_changes(changed))
            watcher.refresh_baseline()

            # Invalid .env -> rejected
            env_file.write_text(
                "TELEGRAM_BOT_TOKEN=999:OK\nTELEGRAM_ALLOWED_CHAT_ID=not_a_number\n",
                encoding="utf-8",
            )
            changed = watcher.detect_changes()
            self.assertEqual(changed, [env_file])
            err = watcher.validate_changes(changed)
            self.assertIsNotNone(err)
            self.assertIn(".env", err or "")
            watcher.refresh_baseline()

            # Valid .env -> accepted
            env_file.write_text(
                "TELEGRAM_BOT_TOKEN=999:OK\nTELEGRAM_ALLOWED_CHAT_ID=42\nAUTO_RELOAD_INTERVAL_SEC=5\n",
                encoding="utf-8",
            )
            changed = watcher.detect_changes()
            self.assertEqual(changed, [env_file])
            self.assertIsNone(watcher.validate_changes(changed))


class GitHelperTempRepoTests(unittest.TestCase):
    def _git(self, cwd: Path, *args: str) -> None:
        subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)

    def test_status_diff_untracked_stash_revert_and_shared_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            self._git(repo, "init")
            self._git(repo, "config", "user.email", "test@example.com")
            self._git(repo, "config", "user.name", "Test User")
            (repo / "app.py").write_text("print('v1')\n", encoding="utf-8")
            self._git(repo, "add", "app.py")
            self._git(repo, "commit", "-m", "initial")

            # Modify tracked file and add untracked file
            (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
            (repo / "new_file.txt").write_text("hello\n", encoding="utf-8")

            lock_mgr = ProjectLockManager()
            git = GitHelper(lock_mgr)

            summary = asyncio.run(git.get_project_summary(repo))
            self.assertTrue(summary.is_repo)
            self.assertIn("new_file.txt", summary.untracked_files)

            diff_stat = asyncio.run(git.get_diff_stat(repo))
            self.assertIn("app.py", diff_stat)
            self.assertIn("new_file.txt", diff_stat)

            commit_ctx = asyncio.run(git.get_commit_context(repo))
            self.assertIn("브랜치:", commit_ctx)
            self.assertIn("app.py", commit_ctx)
            self.assertIn("new_file.txt", commit_ctx)
            self.assertIn("hello", commit_ctx)

            # Shared lock blocks mutating git operation
            async def test_busy_block() -> None:
                async with lock_mgr.get_lock(repo):
                    with self.assertRaises(ProjectBusyError):
                        await git.revert_changes(repo)

            asyncio.run(test_busy_block())

            # Revert uses git stash push -u (clears tracked + untracked safely)
            rev = asyncio.run(git.revert_changes(repo))
            self.assertTrue(rev.success)
            self.assertIn("vibe-bot-revert-", rev.message)
            self.assertFalse((repo / "new_file.txt").exists())
            self.assertEqual((repo / "app.py").read_text(encoding="utf-8"), "print('v1')\n")

    def test_missing_directory_reports_folder_not_found(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "deleted-project"
            git = GitHelper(ProjectLockManager())
            summary = asyncio.run(git.get_project_summary(missing))
            self.assertFalse(summary.is_repo)
            self.assertIn("프로젝트 폴더를 찾을 수 없습니다", summary.error)
            self.assertNotIn("git 실행 파일", summary.error)

    def test_remote_status_and_ff_only_pull_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bare_remote = root / "remote.git"
            bare_remote.mkdir()
            self._git(bare_remote, "init", "--bare")

            local_a = root / "local_a"
            local_a.mkdir()
            self._git(local_a, "init")
            self._git(local_a, "config", "user.email", "test@example.com")
            self._git(local_a, "config", "user.name", "Test User")
            (local_a / "app.py").write_text("v1\n", encoding="utf-8")
            self._git(local_a, "add", "app.py")
            self._git(local_a, "commit", "-m", "init commit")

            lock_mgr = ProjectLockManager()
            git = GitHelper(lock_mgr)

            # 1) Without upstream branch
            no_up = asyncio.run(git.check_remote_status(local_a))
            self.assertTrue(no_up.is_repo)
            self.assertFalse(no_up.has_upstream)
            self.assertFalse(no_up.can_fast_forward_pull)
            self.assertIn("upstream", no_up.error)

            # Connect bare remote and push initial commit with upstream
            self._git(local_a, "remote", "add", "origin", str(bare_remote))
            branch_name = subprocess.run(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                cwd=local_a,
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            self._git(local_a, "push", "-u", "origin", branch_name)

            # 2) Up-to-date remote
            up_to_date = asyncio.run(git.check_remote_status(local_a))
            self.assertEqual(up_to_date.error, "")
            self.assertEqual(up_to_date.ahead, 0)
            self.assertEqual(up_to_date.behind, 0)
            self.assertFalse(up_to_date.can_fast_forward_pull)
            noop_pull = asyncio.run(git.pull_ff_only(local_a))
            self.assertTrue(noop_pull.success)
            self.assertIn("이미 최신 상태", noop_pull.message)

            # Clone into local_b and push two commits to remote
            local_b = root / "local_b"
            self._git(root, "clone", str(bare_remote), str(local_b))
            self._git(local_b, "config", "user.email", "other@example.com")
            self._git(local_b, "config", "user.name", "Other User")
            (local_b / "app.py").write_text("v2\n", encoding="utf-8")
            self._git(local_b, "add", "app.py")
            self._git(local_b, "commit", "-m", "feat: remote update 1")
            (local_b / "extra.txt").write_text("hello remote\n", encoding="utf-8")
            self._git(local_b, "add", "extra.txt")
            self._git(local_b, "commit", "-m", "feat: remote update 2")
            self._git(local_b, "push", "origin", branch_name)

            # 3) Clean local_a sees 2 incoming commits and can fast-forward pull
            behind_clean = asyncio.run(git.check_remote_status(local_a))
            self.assertEqual(behind_clean.ahead, 0)
            self.assertEqual(behind_clean.behind, 2)
            self.assertTrue(behind_clean.is_clean)
            self.assertTrue(behind_clean.can_fast_forward_pull)
            self.assertEqual(len(behind_clean.incoming_commits), 2)
            self.assertTrue(any("remote update 2" in c for c in behind_clean.incoming_commits))

            # 4) Dirty working tree blocks pull safely
            (local_a / "dirty.txt").write_text("uncommitted\n", encoding="utf-8")
            behind_dirty = asyncio.run(git.check_remote_status(local_a))
            self.assertFalse(behind_dirty.is_clean)
            self.assertFalse(behind_dirty.can_fast_forward_pull)
            dirty_pull = asyncio.run(git.pull_ff_only(local_a))
            self.assertFalse(dirty_pull.success)
            self.assertIn("커밋되지 않은 변경", dirty_pull.message)
            self.assertTrue((local_a / "dirty.txt").exists())

            # Clean untracked file and execute ff-only pull
            (local_a / "dirty.txt").unlink()
            pulled = asyncio.run(git.pull_ff_only(local_a))
            self.assertTrue(pulled.success)
            self.assertIn("2건 반영", pulled.message)
            self.assertEqual((local_a / "app.py").read_text(encoding="utf-8"), "v2\n")
            self.assertEqual((local_a / "extra.txt").read_text(encoding="utf-8"), "hello remote\n")

            # 5) Diverged branches (1 local commit + 1 remote commit) block ff-only pull
            (local_a / "local_only.txt").write_text("local\n", encoding="utf-8")
            self._git(local_a, "add", "local_only.txt")
            self._git(local_a, "commit", "-m", "feat: local commit")

            (local_b / "remote_only.txt").write_text("remote\n", encoding="utf-8")
            self._git(local_b, "add", "remote_only.txt")
            self._git(local_b, "commit", "-m", "feat: remote diverging commit")
            self._git(local_b, "push", "origin", branch_name)

            diverged = asyncio.run(git.check_remote_status(local_a))
            self.assertEqual(diverged.ahead, 1)
            self.assertEqual(diverged.behind, 1)
            self.assertTrue(diverged.is_diverged)
            self.assertFalse(diverged.can_fast_forward_pull)
            div_pull = asyncio.run(git.pull_ff_only(local_a))
            self.assertFalse(div_pull.success)
            self.assertIn("분기되어", div_pull.message)

            # 6) Busy lock blocks both remote status check and pull
            async def test_busy_blocks_remote() -> None:
                async with lock_mgr.get_lock(local_a):
                    with self.assertRaises(ProjectBusyError):
                        await git.check_remote_status(local_a)
                    with self.assertRaises(ProjectBusyError):
                        await git.pull_ff_only(local_a)

            asyncio.run(test_busy_blocks_remote())

    def test_remote_status_ui_formatting_and_project_keyboard(self) -> None:
        entry = ProjectEntry(
            alias="vibe-bot",
            name="vibe-bot",
            path=r"C:\dev\vibe-bot",
            title="바이브 봇",
        )
        kb = VibeBot._build_project_keyboard(entry, new_armed=False)
        labels = [btn.text for row in kb.inline_keyboard for btn in row]
        callbacks = [btn.callback_data for row in kb.inline_keyboard for btn in row]
        self.assertIn("원격 확인 / Pull", labels)
        self.assertIn("act:remote:vibe-bot", callbacks)
        for cb in callbacks:
            self.assertIsNotNone(cb)
            self.assertLessEqual(len(cb.encode("utf-8")), 64)

        ff_status = GitRemoteStatus(
            is_repo=True,
            branch="main",
            upstream="origin/main",
            ahead=0,
            behind=2,
            is_clean=True,
            incoming_commits=["abc1234 feat: A", "def5678 fix: B"],
        )
        plain, html_out = VibeBot._format_remote_status_messages(entry, ff_status)
        self.assertIn("Fast-Forward Pull 가능", plain)
        self.assertIn("<b>[원격 저장소 상태]</b>", html_out)
        self.assertIn("abc1234 feat: A", html_out)
        self.assertIn("[Pull 실행]", html_out)

        dirty_status = GitRemoteStatus(
            is_repo=True,
            branch="main",
            upstream="origin/main",
            ahead=0,
            behind=1,
            is_clean=False,
            incoming_commits=["abc1234 feat: A"],
        )
        _, dirty_html = VibeBot._format_remote_status_messages(entry, dirty_status)
        self.assertIn("자동 Pull을 보류했습니다", dirty_html)

        div_status = GitRemoteStatus(
            is_repo=True,
            branch="main",
            upstream="origin/main",
            ahead=1,
            behind=2,
            is_clean=True,
            incoming_commits=["abc1234 feat: A"],
        )
        _, div_html = VibeBot._format_remote_status_messages(entry, div_status)
        self.assertIn("분기된 브랜치는 자동 Pull을 실행하지 않습니다", div_html)

        auth_err = _format_fetch_error("fatal: could not read Username for 'https://github.com': terminal prompts disabled", "")
        self.assertIn("자격 증명", auth_err)
        net_err = _format_fetch_error("fatal: unable to access 'https://github.com/x/y.git/': Could not resolve host: github.com", "")
        self.assertIn("연결할 수 없습니다", net_err)


class RuntimeConfigTests(unittest.TestCase):
    def test_parse_set_command_args(self) -> None:
        self.assertEqual(parse_set_command_args("/set mode plan"), ("mode", "plan"))
        self.assertEqual(parse_set_command_args("/set@vibe timeout 600"), ("timeout", "600"))
        self.assertEqual(parse_set_command_args("/set reset"), ("reset", None))
        self.assertEqual(parse_set_command_args("/set reset mode"), ("reset", "mode"))
        with self.assertRaises(ValueError):
            parse_set_command_args("/set")
        with self.assertRaises(ValueError):
            parse_set_command_args("/set mode")

    def test_runtime_overrides_reset_and_summary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = _make_config(
                Path(tmp),
                agy_mode="accept-edits",
                agy_effort="",
                agy_model="",
                default_timeout_sec=300,
                agy_sandbox=False,
                agy_skip_permissions=False,
                auto_reload=True,
                notify_lifecycle=True,
            )
            mgr = RuntimeConfigManager(base)
            self.assertEqual(mgr.get_overrides(), {})

            key, old, new = mgr.set_value("mode", "plan")
            self.assertEqual((key, old, new), ("AGY_MODE", "accept-edits", "plan"))
            mgr.set_value("effort", "high")
            mgr.set_value("timeout", "600")
            mgr.set_value("model", "gemini-pro")
            mgr.set_value("skip", "true")
            mgr.set_value("sandbox", "true")
            mgr.set_value("reload", "false")
            mgr.set_value("notify", "false")

            self.assertEqual(mgr.current.agy_mode, "plan")
            self.assertEqual(mgr.current.agy_effort, "high")
            self.assertEqual(mgr.current.default_timeout_sec, 600)
            self.assertEqual(mgr.current.agy_model, "gemini-pro")
            self.assertTrue(mgr.current.agy_skip_permissions)
            self.assertTrue(mgr.current.agy_sandbox)
            self.assertFalse(mgr.current.auto_reload)
            self.assertFalse(mgr.current.notify_lifecycle)
            # Base config untouched (restart returns to .env values)
            self.assertEqual(base.agy_mode, "accept-edits")
            self.assertEqual(base.default_timeout_sec, 300)

            summary = mgr.safe_summary()
            self.assertNotIn("SECRET_TOKEN_VALUE", summary)
            self.assertIn("임시 변경 / .env:", summary)
            self.assertIn("plan (임시 변경 / .env: accept-edits)", summary)

            changed = mgr.reset("mode")
            self.assertEqual(changed, ["AGY_MODE"])
            self.assertEqual(mgr.current.agy_mode, "accept-edits")
            self.assertEqual(mgr.current.agy_effort, "high")

            changed_all = mgr.reset()
            self.assertIn("AGY_EFFORT", changed_all)
            self.assertIn("AGY_SKIP_PERMISSIONS", changed_all)
            self.assertEqual(mgr.get_overrides(), {})

    def test_runtime_config_rejects_readonly_and_invalid_values(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mgr = RuntimeConfigManager(_make_config(Path(tmp)))
            for ro_key in ("TELEGRAM_BOT_TOKEN", "AGY_PATH", "RUN_IN_BACKGROUND"):
                with self.assertRaises(ValueError):
                    mgr.set_value(ro_key, "foo")
            with self.assertRaises(ValueError):
                mgr.set_value("mode", "invalid")
            with self.assertRaises(ValueError):
                mgr.set_value("timeout", "5")
            with self.assertRaises(ValueError):
                mgr.set_value("sandbox", "maybe")

    def test_config_keyboards_callback_data_within_64_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vb = VibeBot(_make_config(Path(tmp)))
            keyboards = [
                vb._build_config_keyboard(),
                vb._build_mode_keyboard(),
                vb._build_effort_keyboard(),
                vb._build_timeout_keyboard(),
                vb._build_model_keyboard(),
            ]
            for kb in keyboards:
                for row in kb.inline_keyboard:
                    for btn in row:
                        self.assertIsNotNone(btn.callback_data)
                        self.assertLessEqual(len(btn.callback_data.encode("utf-8")), 64)

    def test_chat_state_awaiting_model_name(self) -> None:
        sm = ChatStateManager()
        sm.set_awaiting_model()
        self.assertEqual(sm.get(), (ChatStateManager.AWAITING_MODEL_NAME, None))
        sm.clear()
        self.assertEqual(sm.get(), (ChatStateManager.IDLE, None))

    def test_parse_agy_models_output_and_picker_keyboard(self) -> None:
        raw = (
            "Fetching available models...\n"
            "\x1b[36mgemini-4-neon-high\tGemini Neon (High)\x1b[0m\n"
            "gemini-4-neon-high\tDuplicate Should Skip\n"
            "gemini-pro-orchestrator-neon\tOrchestrator (Neon)\n"
            "claude-sonnet-5-5-high\tClaude Sonnet 5.5 (High)\n"
            "invalid line without tab\n"
        )
        models = parse_agy_models_output(raw)
        self.assertEqual(
            models,
            [
                ("gemini-4-neon-high", "Gemini Neon (High)"),
                ("gemini-pro-orchestrator-neon", "Orchestrator (Neon)"),
                ("claude-sonnet-5-5-high", "Claude Sonnet 5.5 (High)"),
            ],
        )

        kb = VibeBot._build_model_picker_keyboard(
            models, current_model="gemini-pro-orchestrator-neon"
        )
        self.assertEqual(len(kb.inline_keyboard[1]), 1)
        self.assertEqual(kb.inline_keyboard[1][0].text, "Gemini Neon (High)")
        self.assertEqual(kb.inline_keyboard[2][0].text, "[현재] Orchestrator (Neon)")
        for row in kb.inline_keyboard:
            for btn in row:
                self.assertIsNotNone(btn.callback_data)
                self.assertLessEqual(len(btn.callback_data.encode("utf-8")), 64)


class SysHelperAndRemotePCTests(unittest.TestCase):
    def test_parse_active_and_list_power_schemes_korean_and_english(self) -> None:
        ko_active = "전원 구성표 GUID: 381B4222-F694-41F0-9685-FF5BB260DF2E  (균형 조정)"
        parsed_active = parse_active_power_scheme(ko_active)
        self.assertIsNotNone(parsed_active)
        assert parsed_active is not None
        self.assertEqual(parsed_active.guid, "381b4222-f694-41f0-9685-ff5bb260df2e")
        self.assertEqual(parsed_active.name, "균형 조정")
        self.assertTrue(parsed_active.is_active)

        ko_list = (
            "기존 전원 구성표(* 활성)\n"
            "-----------------------------------\n"
            "전원 구성표 GUID: 381b4222-f694-41f0-9685-ff5bb260df2e  (균형 조정) *\n"
            "전원 구성표 GUID: 8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c  (고성능)\n"
            "전원 구성표 GUID: a1841308-3541-4fab-bc81-f71556f20b4a  (절전 (사용자 지정))\n"
        )
        schemes = parse_power_schemes(ko_list)
        self.assertEqual(len(schemes), 3)
        self.assertEqual(schemes[0], PowerScheme("381b4222-f694-41f0-9685-ff5bb260df2e", "균형 조정", True))
        self.assertEqual(schemes[1], PowerScheme("8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c", "고성능", False))
        self.assertEqual(schemes[2], PowerScheme("a1841308-3541-4fab-bc81-f71556f20b4a", "절전 (사용자 지정)", False))

        en_list = (
            "Existing Power Schemes (* Active)\n"
            "Power Scheme GUID: 8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c  (High performance) *\n"
        )
        en_schemes = parse_power_schemes(en_list)
        self.assertEqual(len(en_schemes), 1)
        self.assertEqual(en_schemes[0].name, "High performance")
        self.assertTrue(en_schemes[0].is_active)

    def test_decode_windows_output_supports_utf8_and_cp949(self) -> None:
        sample = "전원 구성표 GUID: 381b4222-f694-41f0-9685-ff5bb260df2e  (균형 조정)"
        self.assertEqual(decode_windows_output(sample.encode("utf-8")), sample)
        self.assertEqual(decode_windows_output(sample.encode("cp949")), sample)

    def test_pc_status_cpu_temp_extensibility_and_formatting(self) -> None:
        scheme = PowerScheme("381b4222-f694-41f0-9685-ff5bb260df2e", "균형 조정", True)
        disconnected = PCStatus(
            cpu_percent=18.4,
            memory_percent=52.3,
            memory_used_gb=8.37,
            memory_total_gb=16.0,
            active_power_scheme=scheme,
        )
        self.assertIsNone(disconnected.cpu_temp)
        text_disconnected = disconnected.format_text()
        self.assertIn("CPU 사용률: 18.4%", text_disconnected)
        self.assertIn("메모리 사용률: 52.3% (8.37 / 16.00 GB)", text_disconnected)
        self.assertIn("센서 상세: 확인 불가 (LHM 미연결)", text_disconnected)
        self.assertIn("현재 전원 모드: 균형 조정", text_disconnected)

        connected = PCStatus(
            cpu_percent=18.4,
            memory_percent=52.3,
            memory_used_gb=8.37,
            memory_total_gb=16.0,
            active_power_scheme=scheme,
            cpu_temp=46.5,
        )
        self.assertIn("CPU 온도: 46.5°C", connected.format_text())

    def test_lhm_recursive_parsing_priority_and_fallback(self) -> None:
        self.assertEqual(parse_temperature_value("46.5 °C"), 46.5)
        self.assertEqual(parse_temperature_value("46,5 °C"), 46.5)
        self.assertEqual(parse_temperature_value("113.0 °F"), 45.0)
        self.assertIsNone(parse_temperature_value("-"))

        # Intel sample: CPU Package should win over earlier CPU Core #1 and ignore TjMax & GPU
        intel_tree = {
            "id": 0,
            "Text": "Sensor",
            "Children": [
                {
                    "id": 1,
                    "Text": "DESKTOP-PC",
                    "ImageURL": "images_icon/computer.png",
                    "Children": [
                        {
                            "id": 2,
                            "Text": "NVIDIA GeForce RTX 4070",
                            "ImageURL": "images_icon/nvidia.png",
                            "Children": [
                                {
                                    "id": 3,
                                    "Text": "Temperatures",
                                    "ImageURL": "images_icon/temperature.png",
                                    "Children": [
                                        {"id": 4, "Text": "GPU Core", "Value": "39.0 °C", "Children": []}
                                    ],
                                }
                            ],
                        },
                        {
                            "id": 10,
                            "Text": "Intel Core i9-9900K",
                            "ImageURL": "images_icon/cpu.png",
                            "Children": [
                                {
                                    "id": 11,
                                    "Text": "Temperatures",
                                    "ImageURL": "images_icon/temperature.png",
                                    "Children": [
                                        {"id": 12, "Text": "CPU Core #1 Distance to TjMax", "Value": "58.0 °C", "Children": []},
                                        {"id": 13, "Text": "CPU Core #1", "Value": "42.0 °C", "Children": []},
                                        {"id": 14, "Text": "CPU Package", "Value": "46.5 °C", "Children": []},
                                    ],
                                }
                            ],
                        },
                    ],
                }
            ],
        }
        self.assertEqual(extract_lhm_cpu_temperature(intel_tree), 46.5)

        # AMD sample: Core (Tctl/Tdie) should win over CCD1 (Tdie)
        amd_tree = {
            "Text": "Sensor",
            "Children": [
                {
                    "Text": "AMD Ryzen 7 7800X3D",
                    "ImageURL": "images_icon/cpu.png",
                    "Children": [
                        {
                            "Text": "Temperatures",
                            "ImageURL": "images_icon/temperature.png",
                            "Children": [
                                {"Text": "CCD1 (Tdie)", "Value": "49.2 °C", "Children": []},
                                {"Text": "Core (Tctl/Tdie)", "Value": "52.8 °C", "Children": []},
                            ],
                        }
                    ],
                }
            ],
        }
        self.assertEqual(extract_lhm_cpu_temperature(amd_tree), 52.8)

        # Fallback sample: no CPU Package or Tctl/Tdie -> first CPU core temp wins
        core_only_tree = {
            "Text": "Sensor",
            "Children": [
                {
                    "Text": "Intel Core i5",
                    "ImageURL": "images_icon/cpu.png",
                    "Children": [
                        {
                            "Text": "Temperatures",
                            "ImageURL": "images_icon/temperature.png",
                            "Children": [
                                {"Text": "CPU Core #1", "Value": "41.3 °C", "Children": []},
                                {"Text": "CPU Core #2", "Value": "44.0 °C", "Children": []},
                            ],
                        }
                    ],
                }
            ],
        }
        self.assertEqual(extract_lhm_cpu_temperature(core_only_tree), 41.3)

        # GPU-only sample -> returns None
        gpu_only_tree = {
            "Text": "Sensor",
            "Children": [
                {
                    "Text": "NVIDIA GeForce",
                    "ImageURL": "images_icon/nvidia.png",
                    "Children": [
                        {
                            "Text": "Temperatures",
                            "ImageURL": "images_icon/temperature.png",
                            "Children": [{"Text": "GPU Core", "Value": "40.0 °C", "Children": []}],
                        }
                    ],
                }
            ],
        }
        self.assertIsNone(extract_lhm_cpu_temperature(gpu_only_tree))

    def test_lhm_connection_failure_graceful_fallback(self) -> None:
        with patch.object(
            sys_helper.urllib.request,
            "urlopen",
            side_effect=urllib.error.URLError("Connection refused"),
        ):
            temp = asyncio.run(get_cpu_temperature("http://localhost:8085/data.json", timeout_sec=0.5))
            self.assertIsNone(temp)
            stats = asyncio.run(get_lhm_hardware_stats("http://localhost:8085/data.json", timeout_sec=0.5))
            self.assertIsNone(stats)

        async def fake_run_powercfg(*args: str, **kwargs: object) -> tuple[int, str, str]:
            if args == ("/getactivescheme",):
                return 0, "전원 구성표 GUID: 381b4222-f694-41f0-9685-ff5bb260df2e  (균형 조정)", ""
            return 1, "", "err"

        with (
            patch.object(sys_helper, "_read_cpu_and_memory_sync", return_value=(12.5, 44.0, 7.04, 16.0)),
            patch.object(sys_helper, "_read_battery_sync", return_value=None),
            patch.object(sys_helper, "_run_powercfg", side_effect=fake_run_powercfg),
            patch.object(sys_helper.urllib.request, "urlopen", side_effect=TimeoutError("timed out")),
        ):
            status = asyncio.run(get_pc_status(lhm_url="http://localhost:8085/data.json", lhm_timeout_sec=0.5))
            self.assertEqual(status.cpu_percent, 12.5)
            self.assertEqual(status.memory_percent, 44.0)
            self.assertIsNone(status.cpu_temp)
            self.assertIsNone(status.lhm_stats)
            self.assertIsNotNone(status.active_power_scheme)
            assert status.active_power_scheme is not None
            self.assertEqual(status.active_power_scheme.name, "균형 조정")
            self.assertIn("센서 상세: 확인 불가 (LHM 미연결)", status.format_text())
            html = VibeBot._format_pc_status_html(status)
            self.assertIn("<b>[원격 PC 관리]</b>", html)
            self.assertIn("- <b>메모리 사용률</b>: 44.0%", html)
            self.assertIn("- <b>현재 전원 모드</b>: 균형 조정", html)
            self.assertIn("센서 상세: 확인 불가 (LHM 미연결)", html)
            self.assertNotIn("<b>GPU</b>", html)

    def test_lhm_config_validation_and_custom_values(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            env_file = base / ".env"
            env_file.write_text(
                "\n".join(
                    [
                        "TELEGRAM_BOT_TOKEN=999:SECRET",
                        "TELEGRAM_ALLOWED_CHAT_ID=42",
                        "LHM_URL=http://127.0.0.1:8086/data.json",
                        "LHM_TIMEOUT_SEC=3.5",
                    ]
                ),
                encoding="utf-8",
            )
            cfg = validate_env_file(base, env_file)
            self.assertEqual(cfg.lhm_url, "http://127.0.0.1:8086/data.json")
            self.assertEqual(cfg.lhm_timeout_sec, 3.5)
            summary = cfg.safe_summary()
            self.assertIn("LHM_URL: http://127.0.0.1:8086/data.json", summary)
            self.assertIn("LHM_TIMEOUT_SEC: 3.5", summary)
            self.assertNotIn("999:SECRET", summary)

            env_file.write_text(
                "TELEGRAM_BOT_TOKEN=999:SECRET\nTELEGRAM_ALLOWED_CHAT_ID=42\nLHM_URL=ftp://bad\n",
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                validate_env_file(base, env_file)

    def test_get_pc_status_and_power_scheme_actions_mocked(self) -> None:
        self.assertTrue(is_valid_guid("381b4222-f694-41f0-9685-ff5bb260df2e"))
        self.assertFalse(is_valid_guid("not-a-guid; rm -rf /"))

        async def fake_run_powercfg(*args: str, **kwargs: object) -> tuple[int, str, str]:
            if args == ("/getactivescheme",):
                return 0, "전원 구성표 GUID: 8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c  (고성능)", ""
            if args == ("/list",):
                return (
                    0,
                    "전원 구성표 GUID: 381b4222-f694-41f0-9685-ff5bb260df2e  (균형 조정)\n"
                    "전원 구성표 GUID: 8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c  (고성능) *",
                    "",
                )
            if args == ("/setactive", "8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c"):
                return 0, "", ""
            return 5, "", "액세스가 거부되었습니다."

        sample_lhm = {
            "Text": "Sensor",
            "Children": [
                {
                    "Text": "Intel Core i9",
                    "ImageURL": "images_icon/cpu.png",
                    "Children": [
                        {
                            "Text": "Temperatures",
                            "ImageURL": "images_icon/temperature.png",
                            "Children": [
                                {"Text": "CPU Package", "Value": "46.5 °C", "Children": []}
                            ],
                        }
                    ],
                }
            ],
        }

        class _FakeResponse:
            def __enter__(self) -> "_FakeResponse":
                return self

            def __exit__(self, *exc: object) -> None:
                return None

            def read(self) -> bytes:
                return json.dumps(sample_lhm).encode("utf-8")

        with (
            patch.object(sys_helper, "_read_cpu_and_memory_sync", return_value=(25.0, 50.0, 8.0, 16.0)),
            patch.object(sys_helper, "_read_battery_sync", return_value=None),
            patch.object(sys_helper, "_run_powercfg", side_effect=fake_run_powercfg),
            patch.object(sys_helper.urllib.request, "urlopen", return_value=_FakeResponse()),
        ):
            status = asyncio.run(get_pc_status())
            self.assertEqual(status.cpu_percent, 25.0)
            self.assertEqual(status.memory_percent, 50.0)
            self.assertEqual(status.cpu_temp, 46.5)
            self.assertIsNotNone(status.lhm_stats)
            self.assertIn("온도: 46.5°C", status.format_text())
            self.assertIsNotNone(status.active_power_scheme)
            assert status.active_power_scheme is not None
            self.assertEqual(status.active_power_scheme.name, "고성능")

            schemes, err = asyncio.run(get_power_schemes())
            self.assertEqual(err, "")
            self.assertEqual(len(schemes), 2)

            ok = asyncio.run(set_power_scheme("8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c"))
            self.assertTrue(ok.success)
            self.assertIn("고성능", ok.message)

            denied = asyncio.run(set_power_scheme("381b4222-f694-41f0-9685-ff5bb260df2e"))
            self.assertFalse(denied.success)
            self.assertIn("관리자 권한", denied.message)

            bad = asyncio.run(set_power_scheme("invalid"))
            self.assertFalse(bad.success)
            self.assertIn("유효하지 않은", bad.message)

    def test_battery_status_formatting_hidden_when_absent_and_psutil_fallback(self) -> None:
        self.assertEqual(format_battery_remaining_time(None), "")
        self.assertEqual(format_battery_remaining_time(-1), "")
        self.assertEqual(format_battery_remaining_time(0), "")
        self.assertEqual(format_battery_remaining_time(45), "1분 미만")
        self.assertEqual(format_battery_remaining_time(900), "약 15분")
        self.assertEqual(format_battery_remaining_time(7200), "약 2시간")
        self.assertEqual(format_battery_remaining_time(8100), "약 2시간 15분")
        self.assertEqual(format_battery_remaining_time(8 * 86400), "")

        scheme = PowerScheme("381b4222-f694-41f0-9685-ff5bb260df2e", "균형 조정", True)
        # Desktop / no battery -> battery line is hidden (Option B)
        desktop = PCStatus(
            cpu_percent=10.0,
            memory_percent=40.0,
            memory_used_gb=6.4,
            memory_total_gb=16.0,
            active_power_scheme=scheme,
            battery=None,
        )
        self.assertNotIn("배터리:", desktop.format_text())

        # Laptop plugged in
        plugged = PCStatus(
            cpu_percent=10.0,
            memory_percent=40.0,
            memory_used_gb=6.4,
            memory_total_gb=16.0,
            active_power_scheme=scheme,
            battery=BatteryStatus(percent=80.0, power_plugged=True, secs_left=None),
        )
        self.assertIn("- 배터리: 80% (전원 연결됨)", plugged.format_text())

        # Laptop on battery with remaining time
        discharging = PCStatus(
            cpu_percent=10.0,
            memory_percent=40.0,
            memory_used_gb=6.4,
            memory_total_gb=16.0,
            active_power_scheme=scheme,
            battery=BatteryStatus(percent=64.0, power_plugged=False, secs_left=8100),
        )
        self.assertIn("- 배터리: 64% (배터리 사용 중, 약 2시간 15분 남음)", discharging.format_text())

        # Laptop on battery without remaining time
        discharging_no_eta = PCStatus(
            cpu_percent=10.0,
            memory_percent=40.0,
            memory_used_gb=6.4,
            memory_total_gb=16.0,
            active_power_scheme=scheme,
            battery=BatteryStatus(percent=50.5, power_plugged=False, secs_left=None),
        )
        self.assertIn("- 배터리: 50.5% (배터리 사용 중)", discharging_no_eta.format_text())

        # _read_battery_sync handles present, None, sentinel secsleft, and exception
        class _FakeBattery:
            def __init__(self, percent: float, secsleft: int, power_plugged: bool) -> None:
                self.percent = percent
                self.secsleft = secsleft
                self.power_plugged = power_plugged

        class _FakePsutil:
            POWER_TIME_UNKNOWN = -1
            POWER_TIME_UNLIMITED = -2

            def __init__(self, result: object = None, exc: Exception | None = None) -> None:
                self._result = result
                self._exc = exc

            def sensors_battery(self) -> object:
                if self._exc is not None:
                    raise self._exc
                return self._result

        with patch.object(sys_helper, "psutil", _FakePsutil(None)):
            self.assertIsNone(sys_helper._read_battery_sync())

        with patch.object(sys_helper, "psutil", _FakePsutil(exc=OSError("no sensor"))):
            self.assertIsNone(sys_helper._read_battery_sync())

        with patch.object(
            sys_helper, "psutil", _FakePsutil(_FakeBattery(85.0, -2, True))
        ):
            res = sys_helper._read_battery_sync()
            self.assertEqual(res, BatteryStatus(percent=85.0, power_plugged=True, secs_left=None))

        with patch.object(
            sys_helper, "psutil", _FakePsutil(_FakeBattery(42.0, 5400, False))
        ):
            res = sys_helper._read_battery_sync()
            self.assertEqual(res, BatteryStatus(percent=42.0, power_plugged=False, secs_left=5400))

        # get_pc_status integrates battery and hides line when None
        async def fake_run_powercfg(*args: str, **kwargs: object) -> tuple[int, str, str]:
            return 0, "전원 구성표 GUID: 381b4222-f694-41f0-9685-ff5bb260df2e  (균형 조정)", ""

        with (
            patch.object(sys_helper, "_read_cpu_and_memory_sync", return_value=(15.0, 45.0, 7.2, 16.0)),
            patch.object(
                sys_helper,
                "_read_battery_sync",
                return_value=BatteryStatus(percent=92.0, power_plugged=True, secs_left=None),
            ),
            patch.object(sys_helper, "_run_powercfg", side_effect=fake_run_powercfg),
            patch.object(sys_helper, "get_lhm_hardware_stats", return_value=None),
        ):
            status = asyncio.run(get_pc_status())
            self.assertIn("- 배터리: 92% (전원 연결됨)", status.format_text())

        with (
            patch.object(sys_helper, "_read_cpu_and_memory_sync", return_value=(15.0, 45.0, 7.2, 16.0)),
            patch.object(sys_helper, "_read_battery_sync", return_value=None),
            patch.object(sys_helper, "_run_powercfg", side_effect=fake_run_powercfg),
            patch.object(sys_helper, "get_lhm_hardware_stats", return_value=None),
        ):
            status = asyncio.run(get_pc_status())
            self.assertIsNone(status.battery)
            self.assertNotIn("배터리:", status.format_text())

    def test_lhm_numeric_parser_and_full_hardware_stats_parsing(self) -> None:
        self.assertEqual(parse_lhm_numeric_value("48.5 °C", unit_kind="temp"), 48.5)
        self.assertEqual(parse_lhm_numeric_value("46,5 °C", unit_kind="temp"), 46.5)
        self.assertEqual(parse_lhm_numeric_value("12.3 W", unit_kind="power"), 12.3)
        self.assertEqual(parse_lhm_numeric_value("500 mW", unit_kind="power"), 0.5)
        self.assertEqual(parse_lhm_numeric_value("2,400 MHz", unit_kind="clock"), 2400.0)
        self.assertEqual(parse_lhm_numeric_value("2,400.5 MHz", unit_kind="clock"), 2400.5)
        self.assertEqual(parse_lhm_numeric_value("1.234,5 MHz", unit_kind="clock"), 1234.5)
        self.assertEqual(parse_lhm_numeric_value("2.4 GHz", unit_kind="clock"), 2400.0)
        self.assertEqual(parse_lhm_numeric_value("80.0 %", unit_kind="percent"), 80.0)
        self.assertIsNone(parse_lhm_numeric_value("-"))
        self.assertIsNone(parse_lhm_numeric_value("N/A"))

        full_lhm = {
            "id": 0,
            "Text": "Sensor",
            "Children": [
                {
                    "id": 1,
                    "Text": "MACBOOK-PRO",
                    "ImageURL": "images_icon/computer.png",
                    "Children": [
                        {
                            "id": 10,
                            "Text": "Intel Core i9-9880H",
                            "ImageURL": "images_icon/cpu.png",
                            "Children": [
                                {
                                    "Text": "Clocks",
                                    "ImageURL": "images_icon/clock.png",
                                    "Children": [
                                        {"Text": "Bus Speed", "Value": "99.8 MHz", "Children": []},
                                        {"Text": "CPU Core #1", "Value": "2,200 MHz", "Children": []},
                                        {"Text": "CPU Core #2", "Value": "2,400 MHz", "Children": []},
                                    ],
                                },
                                {
                                    "Text": "Temperatures",
                                    "ImageURL": "images_icon/temperature.png",
                                    "Children": [
                                        {"Text": "CPU Core #1", "Value": "46.0 °C", "Children": []},
                                        {"Text": "CPU Package", "Value": "48.5 °C", "Children": []},
                                    ],
                                },
                                {
                                    "Text": "Load",
                                    "ImageURL": "images_icon/load.png",
                                    "Children": [
                                        {"Text": "CPU Total", "Value": "8.4 %", "Children": []},
                                        {"Text": "CPU Core #1", "Value": "12.0 %", "Children": []},
                                    ],
                                },
                                {
                                    "Text": "Powers",
                                    "ImageURL": "images_icon/power.png",
                                    "Children": [
                                        {"Text": "CPU Cores", "Value": "5.1 W", "Children": []},
                                        {"Text": "CPU Package", "Value": "7.2 W", "Children": []},
                                    ],
                                },
                            ],
                        },
                        {
                            "id": 20,
                            "Text": "Intel(R) UHD Graphics 630",
                            "ImageURL": "images_icon/intel.png",
                            "Children": [
                                {
                                    "Text": "Load",
                                    "ImageURL": "images_icon/load.png",
                                    "Children": [{"Text": "D3D 3D", "Value": "0.5 %", "Children": []}],
                                },
                            ],
                        },
                        {
                            "id": 30,
                            "Text": "AMD Radeon(TM) Pro 5500M",
                            "ImageURL": "images_icon/ati.png",
                            "Children": [
                                {
                                    "Text": "Clocks",
                                    "ImageURL": "images_icon/clock.png",
                                    "Children": [
                                        {"Text": "GPU Core", "Value": "300 MHz", "Children": []},
                                        {"Text": "GPU Memory", "Value": "200 MHz", "Children": []},
                                    ],
                                },
                                {
                                    "Text": "Temperatures",
                                    "ImageURL": "images_icon/temperature.png",
                                    "Children": [
                                        {"Text": "GPU Hot Spot", "Value": "51.0 °C", "Children": []},
                                        {"Text": "GPU Core", "Value": "45.0 °C", "Children": []},
                                    ],
                                },
                                {
                                    "Text": "Load",
                                    "ImageURL": "images_icon/load.png",
                                    "Children": [{"Text": "GPU Core", "Value": "1.0 %", "Children": []}],
                                },
                                {
                                    "Text": "Powers",
                                    "ImageURL": "images_icon/power.png",
                                    "Children": [{"Text": "GPU Core", "Value": "5.1 W", "Children": []}],
                                },
                            ],
                        },
                        {
                            "id": 40,
                            "Text": "bq20z451",
                            "ImageURL": "images_icon/battery.png",
                            "Children": [
                                {
                                    "Text": "Levels",
                                    "ImageURL": "images_icon/level.png",
                                    "Children": [{"Text": "Charge Level", "Value": "80.0 %", "Children": []}],
                                },
                                {
                                    "Text": "Powers",
                                    "ImageURL": "images_icon/power.png",
                                    "Children": [
                                        {"Text": "Charge Rate", "Value": "0.0 W", "Children": []},
                                        {"Text": "Discharge Rate", "Value": "0.0 W", "Children": []},
                                    ],
                                },
                            ],
                        },
                    ],
                }
            ],
        }

        stats = extract_lhm_hardware_stats(full_lhm)
        self.assertIsNotNone(stats.cpu)
        assert stats.cpu is not None
        self.assertEqual(stats.cpu.load_pct, 8.4)
        self.assertEqual(stats.cpu.clock_mhz, 2300.0)
        self.assertEqual(stats.cpu.temp_c, 48.5)
        self.assertEqual(stats.cpu.power_w, 7.2)

        # Discrete AMD GPU must take priority over integrated Intel UHD GPU
        self.assertIsNotNone(stats.gpu)
        assert stats.gpu is not None
        self.assertEqual(stats.gpu.name, "AMD Radeon Pro 5500M")
        self.assertEqual(stats.gpu.load_pct, 1.0)
        self.assertEqual(stats.gpu.core_clock_mhz, 300.0)
        self.assertEqual(stats.gpu.mem_clock_mhz, 200.0)
        self.assertEqual(stats.gpu.temp_c, 45.0)
        self.assertEqual(stats.gpu.power_w, 5.1)

        self.assertIsNotNone(stats.battery)
        assert stats.battery is not None
        self.assertEqual(stats.battery.level_pct, 80.0)
        self.assertEqual(stats.battery.charge_w, 0.0)
        self.assertEqual(stats.battery.discharge_w, 0.0)

        status = PCStatus(
            cpu_percent=12.0,
            memory_percent=48.2,
            memory_used_gb=7.71,
            memory_total_gb=16.0,
            active_power_scheme=PowerScheme("381b4222-f694-41f0-9685-ff5bb260df2e", "균형 조정", True),
            cpu_temp=stats.cpu.temp_c,
            lhm_stats=stats,
        )
        html = VibeBot._format_pc_status_html(status)
        self.assertIn("<b>[원격 PC 관리]</b>", html)
        self.assertIn("<b>전원 모드</b>: 균형 조정", html)
        self.assertIn("<b>메모리</b>: 48.2% (7.7 / 16.0 GB)", html)
        self.assertIn("<b>CPU</b>", html)
        self.assertIn("사용률: 8.4% | 클럭: 2,300 MHz", html)
        self.assertIn("온도: 48.5°C | 전력: 7.2 W", html)
        self.assertIn("<b>GPU</b> (AMD Radeon Pro 5500M)", html)
        self.assertIn("사용률: 1.0% | 클럭: 300 MHz (메모리 200 MHz)", html)
        self.assertIn("온도: 45.0°C | 전력: 5.1 W", html)
        self.assertIn("<b>전력 (배터리)</b>", html)
        self.assertIn("배터리 잔량: 80.0%", html)
        self.assertIn("충전: 0.0 W | 방전: 0.0 W", html)

    def test_lhm_partial_sensors_missing_gpu_power_and_battery_node(self) -> None:
        partial_lhm = {
            "Text": "Sensor",
            "Children": [
                {
                    "Text": "DESKTOP-WIN10",
                    "ImageURL": "images_icon/computer.png",
                    "Children": [
                        {
                            "Text": "AMD Ryzen 7 7800X3D",
                            "ImageURL": "images_icon/cpu.png",
                            "Children": [
                                {
                                    "Text": "Temperatures",
                                    "ImageURL": "images_icon/temperature.png",
                                    "Children": [
                                        {"Text": "Core (Tctl/Tdie)", "Value": "54.2 °C", "Children": []}
                                    ],
                                },
                                {
                                    "Text": "Powers",
                                    "ImageURL": "images_icon/power.png",
                                    "Children": [
                                        {"Text": "CPU Cores", "Value": "32.5 W", "Children": []}
                                    ],
                                },
                            ],
                        },
                        {
                            "Text": "NVIDIA GeForce RTX 4070",
                            "ImageURL": "images_icon/nvidia.png",
                            "Children": [
                                {
                                    "Text": "Clocks",
                                    "ImageURL": "images_icon/clock.png",
                                    "Children": [
                                        {"Text": "GPU Core", "Value": "1,920 MHz", "Children": []}
                                    ],
                                },
                                {
                                    "Text": "Temperatures",
                                    "ImageURL": "images_icon/temperature.png",
                                    "Children": [
                                        {"Text": "GPU Hot Spot", "Value": "58.0 °C", "Children": []}
                                    ],
                                },
                                {
                                    "Text": "Load",
                                    "ImageURL": "images_icon/load.png",
                                    "Children": [
                                        {"Text": "GPU Core", "Value": "24.0 %", "Children": []}
                                    ],
                                },
                            ],
                        },
                    ],
                }
            ],
        }

        stats = extract_lhm_hardware_stats(partial_lhm)
        self.assertIsNotNone(stats.cpu)
        assert stats.cpu is not None
        self.assertIsNone(stats.cpu.load_pct)
        self.assertIsNone(stats.cpu.clock_mhz)
        self.assertEqual(stats.cpu.temp_c, 54.2)
        self.assertEqual(stats.cpu.power_w, 32.5)

        self.assertIsNotNone(stats.gpu)
        assert stats.gpu is not None
        self.assertEqual(stats.gpu.name, "NVIDIA GeForce RTX 4070")
        self.assertEqual(stats.gpu.load_pct, 24.0)
        self.assertEqual(stats.gpu.core_clock_mhz, 1920.0)
        self.assertIsNone(stats.gpu.mem_clock_mhz)
        self.assertEqual(stats.gpu.temp_c, 58.0)
        self.assertIsNone(stats.gpu.power_w)

        self.assertIsNone(stats.battery)

        # CPU load falls back to psutil value (19.5%), missing metrics show N/A, battery omitted
        status = PCStatus(
            cpu_percent=19.5,
            memory_percent=61.0,
            memory_used_gb=19.52,
            memory_total_gb=32.0,
            active_power_scheme=PowerScheme("8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c", "고성능", True),
            cpu_temp=stats.cpu.temp_c,
            battery=None,
            lhm_stats=stats,
        )
        html = VibeBot._format_pc_status_html(status)
        self.assertIn("사용률: 19.5% | 클럭: N/A", html)
        self.assertIn("온도: 54.2°C | 전력: 32.5 W", html)
        self.assertIn("<b>GPU</b> (NVIDIA GeForce RTX 4070)", html)
        self.assertIn("사용률: 24.0% | 클럭: 1,920 MHz", html)
        self.assertNotIn("(메모리", html)
        self.assertIn("온도: 58.0°C | 전력: N/A", html)
        self.assertNotIn("전력 (배터리)", html)

    def test_remote_pc_keyboards_labels_and_callback_limits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vb = VibeBot(_make_config(Path(tmp)))
            cfg_kb = vb._build_config_keyboard()
            cfg_labels = [btn.text for row in cfg_kb.inline_keyboard for btn in row]
            self.assertNotIn("원격 PC 관리", cfg_labels)

            main_kb = VibeBot._build_main_menu_keyboard([])
            self.assertEqual(
                [btn.text for btn in main_kb.inline_keyboard[-1]],
                ["현재 설정", "원격 PC 관리"],
            )
            self.assertEqual(
                main_kb.inline_keyboard[-1][1].callback_data,
                make_callback_data("pc", "status"),
            )

            pc_kb = VibeBot._build_pc_status_keyboard()
            pc_labels = [btn.text for row in pc_kb.inline_keyboard for btn in row]
            self.assertEqual(pc_labels, ["새로고침", "전원 모드 변경", "프로젝트 목록"])
            self.assertEqual(
                pc_kb.inline_keyboard[-1][0].callback_data,
                make_callback_data("menu", "list"),
            )

            schemes = [
                PowerScheme("381b4222-f694-41f0-9685-ff5bb260df2e", "균형 조정", True),
                PowerScheme("8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c", "고성능", False),
            ]
            pwr_kb = VibeBot._build_power_scheme_keyboard(schemes)
            self.assertEqual(pwr_kb.inline_keyboard[0][0].text, "[현재] 균형 조정")
            self.assertEqual(pwr_kb.inline_keyboard[1][0].text, "고성능")
            for kb in (cfg_kb, pc_kb, pwr_kb):
                for row in kb.inline_keyboard:
                    for btn in row:
                        self.assertIsNotNone(btn.callback_data)
                        self.assertLessEqual(len(btn.callback_data.encode("utf-8")), 64)


if __name__ == "__main__":
    unittest.main()
