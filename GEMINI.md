# vibe-bot (Windows 10 Antigravity CLI 원격 제어 텔레그램 봇)

Windows 10 상시 가동 환경에서 아이폰 텔레그램으로 로컬 프로젝트 폴더의 Antigravity CLI(`agy`)를 원격 실행하고, Git 상태 조회·Diff·원격 확인/안전 Pull(`git pull --ff-only`)·Commit & Push·안전 되돌리기(`git stash push -u`), 런타임 설정 임시 변경(`/set`), 원격 PC 하드웨어 모니터링 및 Windows 전원 모드 제어까지 수행하는 비동기 Python 봇입니다.

---

## 1. 프로젝트 구조

- `.gitignore`: 민감 파일(`.env`, `projects.json`, `state.json`, `logs/`, `.venv/`, `*.lock`, `*.stop`, `*.pid`) Git 제외 규칙
- `requirements.txt`: Python 의존성 (`python-telegram-bot>=22.0`, `python-dotenv>=1.0.1`, `psutil>=5.9.0`)
- `.env.example` / `.env`: 환경 변수 템플릿 및 실제 설정(Git 제외)
- `projects.example.json` / `projects.json`: 등록 프로젝트 목록(Git 제외)
- `state.json`: 마지막 선택 프로젝트, 최근 선택 목록(`recent_aliases`), 원샷 `[새 대화]` 상태, 프로젝트별 마지막 프롬프트(기본 커밋 메시지 제안용)(Git 제외)
- `config.py`: `.env` 로드/검증(`validate_env_file` 포함), 메모리상 런타임 설정 임시 변경(`RuntimeConfigManager`), `projects.json`·`state.json` 영속 관리, ID·별칭/경로 파싱 및 최근 선택·가나다순 정렬(`split_projects_for_display`), 공용 `ProjectLockManager`
- `agy_runner.py`: `agy` 비동기 실행, 인자 조립(`AGY_MODE` 등), `-c` 실패 폴백, 원샷 `[새 대화]`, 권한 차단 감지, `agy` 커밋 메시지 자동 생성(`generate_commit_message`), `agy models` 모델 목록 조회(`list_models`), 경과 알림, `taskkill /T /F /PID`, UTF-8/ANSI 정리
- `git_helper.py`: `create_subprocess_exec`(`shell=False`) 기반 Git 래퍼, 공용 Lock 공유, `status`, `diff` + untracked 표시, 커밋 메시지 생성용 Diff 컨텍스트 수집, 원격 추적 상태 조회(`git fetch --prune` + `ahead/behind` + 원격 커밋 미리보기) 및 안전 `git pull --ff-only`, 단계별 `add`/`commit`/`push`, `git stash push -u` 되돌리기
- `sys_helper.py`: `psutil` 기반 CPU/메모리 사용률·배터리 상태(감지 시 표시) 조회, LibreHardwareMonitor(`LHM_URL`) JSON 기반 CPU(사용률·클럭·온도·전력)·GPU(사용률·클럭·온도·전력)·전력/배터리(잔량·충전/방전 전력) 상세 센서 조회(장애 시 `None` 폴백), `powercfg`(`shell=False`) 기반 Windows 전원 모드 조회·목록·변경
- `bot.py`: 텔레그램 봇 메인, 보안 필터, 텍스트 중심 인라인 버튼 UI, HTML 굵은 글자(`<b>`) 포맷팅 및 일반 텍스트 폴백, 입력 상태 머신(커밋 메시지·프로젝트 별칭·모델명 직접 입력), 일회용 확인/중단 토큰, 출력 분할/첨부, `FileReloadWatcher` 기반 안전 자동 재시작 감시 및 생명주기 알림, 런타임 설정·원격 PC 관리 UI, 단일 인스턴스 잠금
- `start_bot.bat`: `.venv` 실행, `RUN_IN_BACKGROUND` 분기, 중복 실행(`exit=2`) 및 `vibe-bot.stop` 감지 시 종료, 재시작(`exit=3`) 1초 대기 및 비정상 종료 5초 대기 자동 재시작 루프
- `start_bot_hidden.vbs`: Windows 창 없는 백그라운드 숨김 실행 런처 (`RUN_IN_BACKGROUND=true` 시 자동 호출)
- `stop_bot.bat`: `vibe-bot.stop` 신호로 정상 종료 요청 후 10초 초과 시 `taskkill /T /F /PID` 폴백(상위 `start_bot.bat` 재시작 방지 포함)
- `tests/test_core.py`: 표준 `unittest` 단위 테스트 (Windows 및 Linux/클라우드 환경 호환)
- `logs/vibe-bot.log`: 회전 로그 파일(5MB x 3, 텔레그램 송수신·명령·`agy`·Git·설정/전원 변경·자동 재시작 이력 포함, Git 제외)
- `logs/launcher.log`: `start_bot.bat` 기동·재시작·종료 이력(Git 제외)

---

## 2. 초기 환경 설정 체크리스트

### 2-1. Python 가상환경 및 패키지 설치
```powershell
python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt
```
- Python 3.10+ (Python 3.14 호환을 위해 `python-telegram-bot>=22.0` 사용).

### 2-2. 텔레그램 봇 토큰 및 본인 Chat ID 확인
1. 텔레그램에서 `@BotFather`에게 `/newbot`을 보내 봇을 생성하고 `TELEGRAM_BOT_TOKEN`을 발급받습니다.
2. `@userinfobot`에게 메시지를 보내거나 아래 URL을 열어 본인 숫자 Chat ID를 확인합니다.
   - `https://api.telegram.org/bot<토큰>/getUpdates` (봇에게 먼저 아무 메시지 전송 후 `message.chat.id` 확인)
3. `.env.example`을 `.env`로 복사한 뒤 필수 값을 입력합니다.
   ```powershell
   Copy-Item .env.example .env
   ```

### 2-3. Antigravity CLI(`agy`) 및 LibreHardwareMonitor(선택) 사전 준비
1. 로컬 터미널에서 `agy login`을 실행해 계정 인증을 완료합니다.
2. `where.exe agy`로 실행 파일 절대 경로를 확인해 `.env`의 `AGY_PATH`에 기입합니다.
   - 현재 PC 기본 예시: `C:\Users\doohe\AppData\Local\agy\bin\agy.exe`
3. 필요 시 `~/.gemini/antigravity-cli/settings.json`에서 도구 권한 규칙(`allow`/`ask`/`deny`)을 원격 무인 실행 환경에 맞게 점검합니다.
4. **(선택) 원격 PC 상세 센서 조회:** Windows PC에서 LibreHardwareMonitor를 실행하고 `Options > Remote Web Server > Run`(기본 포트 `8085`)을 활성화하면 `[원격 PC 관리]`에서 CPU·GPU·배터리 상세 센서를 조회할 수 있습니다(미실행 시 `psutil` 기본 정보로 자동 폴백).

### 2-4. 실행 테스트 및 단위 테스트
- **Windows (로컬 PC):**
  ```powershell
  .\.venv\Scripts\python.exe -m py_compile config.py agy_runner.py git_helper.py sys_helper.py bot.py tests\test_core.py
  .\.venv\Scripts\python.exe -m unittest discover -s tests -v
  .\start_bot.bat
  ```
- **Linux / 클라우드 에이전트 환경 (코드 수정·검증용):**
  ```bash
  python3 -m venv .venv
  .venv/bin/pip install -r requirements.txt
  .venv/bin/python -m py_compile config.py agy_runner.py git_helper.py sys_helper.py bot.py tests/test_core.py
  .venv/bin/python -m unittest discover -s tests -v
  ```

---

## 3. 실행 모드 및 옵션 변경 (`.env`)

코드 수정 없이 `.env` 값만 변경하면 `AUTO_RELOAD=true` 환경에서 유휴 시 자동 재시작으로 즉시 반영되며(수동 `/restart` 가능), 주요 옵션은 텔레그램 `/config` 버튼이나 `/set` 명령으로 재시작 없이 메모리상 임시 변경할 수 있습니다(토큰은 표시되지 않음).

| 키 | 기본값 | 설명 |
|---|---|---|
| `AGY_PATH` | `agy` | `agy.exe` 절대 경로 (작업 스케줄러에서 `PATH` 누락 방지를 위해 절대 경로 지정 권장) |
| `AGY_MODE` | `auto` | `auto`, `accept-edits`, `plan`, `default`(빈 값이면 `--mode` 생략). Windows 10에서는 `accept-edits` 권장 |
| `AGY_MODEL` | (빈 값) | 미지정 시 `agy` 기본 모델 사용 |
| `AGY_EFFORT` | (빈 값) | 예: `none`, `low`, `medium`, `high`, `xhigh`, `max` |
| `AGY_SANDBOX` | `false` | `true`면 `--sandbox` 플래그 추가 |
| `AGY_SKIP_PERMISSIONS` | `false` | `true`면 `--dangerously-skip-permissions` 추가(파일·터미널 명령 모두 무인 승인, 주의 필요) |
| `DEFAULT_TIMEOUT_SEC` | `300` | `agy` 1회 실행 타임아웃(초, 최소 10) |
| `PROGRESS_NOTIFY_SEC` | `60` | 경과 알림 주기(초, `0`이면 비활성화) |
| `WORKSPACE_ROOT` | (경로) | `[폴더 스캔]`이 탐색할 상위 폴더 |
| `LOG_DIR` | `logs` | 회전 로그 파일(`vibe-bot.log`) 저장 폴더 |
| `RUN_IN_BACKGROUND` | `false` | `true`면 `start_bot.bat` 실행 시 창 없는 백그라운드 모드로 자동 전환 |
| `AUTO_RELOAD` | `true` | 핵심 `.py` 파일 또는 `.env` 변경 시 유휴 대기·검증 후 자동 재시작 |
| `AUTO_RELOAD_INTERVAL_SEC` | `3` | 자동 재시작 파일 변경 감시 주기(초, 최소 1) |
| `NOTIFY_LIFECYCLE` | `true` | 시작/재시작/종료 및 자동 재시작 보류 시 텔레그램 알림 발송 |
| `LHM_URL` | `http://localhost:8085/data.json` | LibreHardwareMonitor Remote Web Server JSON 주소 (원격 PC 관리 CPU·GPU·전력/배터리 상세 센서 조회) |
| `LHM_TIMEOUT_SEC` | `2.0` | LibreHardwareMonitor HTTP 조회 타임아웃(초, 최소 0.1) |

- 백그라운드 숨김 실행 중에는 `.\stop_bot.bat`으로 정상 종료(텔레그램 종료 알림 포함)할 수 있습니다.
- 코드(`.py`)나 `.env` 저장 시 문법/설정 검증에 실패하면 기존 봇을 유지한 채 `[자동 재시작 보류]` 알림만 보냅니다.
- 텔레그램 송수신 메시지·명령·버튼 클릭(`[TG IN]` / `[TG OUT]`)과 `agy`·Git·설정/전원 변경 이력이 터미널과 `logs/vibe-bot.log`에 함께 기록됩니다(토큰 자동 마스킹).

---

## 4. Windows 10 상시 가동 및 작업 스케줄러 등록

1. **절전 해제:**
   - Windows 설정 > 시스템 > 전원 및 절전에서 절전 모드를 **안 함**으로 설정합니다.
   - 장치 관리자 > 네트워크 어댑터 속성 > 전원 관리에서 **전원을 절약하기 위해 컴퓨터가 이 장치를 끌 수 있음**을 해제합니다.
2. **작업 스케줄러 등록:**
   - `작업 스케줄러` > `기본 작업 만들기` (이름: `vibe-bot`)
   - 트리거: **로그온할 때** (필요 시 시스템 시작 시)
   - 동작: **프로그램 시작** -> 프로그램/스크립트: `C:\...\vibe-bot\start_bot.bat`
   - **시작 위치(옵션):** 반드시 `C:\...\vibe-bot` 폴더 절대 경로 입력
   - 주의: 작업 스케줄러에서는 사용자 `PATH`가 누락될 수 있으므로 `.env`에 `AGY_PATH` 절대 경로를 반드시 지정하세요.
   - 창 없이 백그라운드로 실행하고 싶다면 `.env`에서 `RUN_IN_BACKGROUND=true`로 설정하세요(작업 스케줄러에서 `start_bot.bat`을 그대로 실행해도 숨김 모드로 전환됩니다).

---

## 5. Git 안전장치 및 `git stash` 복구 방법

- `[변경 취소]` 버튼은 `git checkout -- .` 대신 **`git stash push -u -m "vibe-bot-revert-YYYYMMDD-HHMMSS"`**를 실행합니다.
- 프로젝트 상태 화면의 **`[원격 확인 / Pull]`** 버튼은 `git fetch --prune`으로 원격 추적 브랜치의 `ahead/behind` 및 새 커밋 목록을 조회하고, 로컬 작업 트리가 깨끗하며 분기되지 않은 경우에만 5분 만료 일회용 확인 버튼을 거쳐 **`git pull --ff-only`**를 실행합니다(로컬 미커밋 변경이나 분기 시 충돌 방지를 위해 자동 Pull을 차단).
- 추적 파일뿐 아니라 새로 생성된(untracked) 파일도 안전하게 보관되며, `.gitignore`된 `.env` 등은 건드리지 않습니다.
- 실수로 되돌린 경우 해당 프로젝트 폴더에서 아래 명령으로 복구할 수 있습니다.
  ```powershell
  git stash list
  git stash pop stash@{0}
  ```

---

## 6. 텔레그램 명령어 및 보안 규칙

- `/start`, `/menu`: 현재 선택 프로젝트 배너/버튼 + 프로젝트 선택 목록(최근 선택 최대 3개 상단 `★` 표시 + 나머지 별칭 포함 가나다순) + `[폴더 스캔]` + `[전체 Git 상태]` + `[현재 설정]` + `[원격 PC 관리]`
  - `[원격 PC 관리]`: 현재 Windows 전원 모드·메모리 사용률 및 LibreHardwareMonitor 연결 시 **CPU(사용률·클럭·온도·전력)**, **GPU(외장 GPU 우선, 사용률·코어/메모리 클럭·온도·전력)**, **전력/배터리(잔량·충전/방전 전력)** 상세 센서 조회(미연결 시 `psutil` 기본 정보 + 미연결 안내 폴백, 누락 센서는 `N/A` 또는 섹션 생략), `[새로고침]`, `[전원 모드 변경]`(`powercfg /list` 동적 목록 + `powercfg /setactive <GUID>`), `[프로젝트 목록]` 제공
- `/add <ID> <폴더경로> [| 별칭]`: 공백·따옴표 포함 Windows 경로와 선택적 별칭(30자 이내)을 정규화해 `projects.json`에 등록
- `/title <ID> <별칭>` (`/desc` 호환): 등록된 프로젝트 별칭(30자 이내) 설정·수정 (`-` 입력 시 삭제). 프로젝트 상세의 `[별칭 설정]` 버튼이나 `[폴더 스캔]` 등록 직후 `[별칭 입력]` 버튼으로도 설정 가능
- `/del <ID>`: `projects.json`에서만 제거(실제 로컬 폴더는 삭제하지 않음)
- `/reload`: 봇 재시작 없이 `projects.json` 다시 읽기
- `/config`: 토큰을 제외한 현재 적용 설정 조회 + 실행 중 임시 변경 버튼(`[모드 변경]`, `[추론 강도]`, `[타임아웃]`, `[모델 변경]` — `agy models` 실시간 목록 버튼 선택 지원, `[권한 자동승인]`, `[샌드박스]`, `[자동재시작]`, `[알림]`, `[.env 기본값 복원]`)
- `/set <항목> <값>`: `.env` 파일 수정 없이 메모리상 런타임 설정 임시 변경 (재시작 시 `.env` 원본 값으로 자동 복원)
  - 지원 항목(별칭): `AGY_MODE`(`mode`), `AGY_MODEL`(`model`), `AGY_EFFORT`(`effort`), `AGY_SANDBOX`(`sandbox`), `AGY_SKIP_PERMISSIONS`(`skip`, `skip_permissions`), `DEFAULT_TIMEOUT_SEC`(`timeout`), `PROGRESS_NOTIFY_SEC`(`progress`), `AUTO_RELOAD`(`reload`), `NOTIFY_LIFECYCLE`(`notify`)
  - `/set reset [항목]`: 특정 항목 또는 전체 임시 변경 값을 `.env` 원본 값으로 복원
  - `AGY_SKIP_PERMISSIONS`를 `true`로 켤 때는 보안상 2단계 확인 버튼을 거칩니다.
- `/cancel`: 커밋 메시지, 프로젝트 별칭, 또는 모델명 입력 대기 상태 취소
- `/restart`: 실행 중인 작업이 없을 때 봇 안전 재시작(텔레그램 알림 포함)
- **프로젝트 배너 및 별칭 표시 규칙:**
  - 별칭이 설정된 프로젝트는 목록·버튼에서 **`별칭 (폴더명)`** 순서로 표시하고, 미설정 시 **`폴더명`**으로 표시합니다.
  - 텔레그램 메시지 본문은 HTML 굵은 글자(`<b>`)를 사용해 프로젝트 별칭·폴더명, 섹션/배너 제목 줄, 번호 항목(`1.`, `1)`, `(1)`, `①` 등)을 강조 표시하며, 파싱 오류 시 자동으로 일반 텍스트 폴백 전송합니다(첨부 `.txt` 파일은 순수 텍스트 유지).
  - 프로젝트 관련 메시지는 상단에 강조 배너를 표시하고, 버튼 첫 번째 열에 전체 폭 프로젝트 버튼(`별칭 (폴더명)` 또는 `폴더명`)을 배치해 클릭 시 기본 정보를 확인할 수 있습니다.
  - `[Commit & Push]` 시 `[기본 메시지로 진행]`, `[agy로 커밋 메시지 생성]`, `[커밋 메시지 직접 입력]`을 선택할 수 있으며, 생성된 메시지는 `[확인]` / `[agy로 다시 생성]` / `[커밋 메시지 직접 입력]` / `[취소]`로 검토할 수 있습니다.
- **보안 규칙:**
  - `chat.id == TELEGRAM_ALLOWED_CHAT_ID` **AND** `chat.type == "private"`가 아닌 모든 메시지·콜백은 무응답 무시합니다.
  - `.env`, `projects.json`, `state.json`, `logs/`, `.venv/`, `*.lock`, `*.stop`, `*.pid`는 `.gitignore`에 포함되어 있으며 절대 Git에 커밋하지 마세요.
  - 모든 외부 명령(`agy`, Git, `powercfg`, `taskkill`) subprocess는 `shell=False`(`create_subprocess_exec`)로 실행됩니다.
  - 위험 작업 확인 버튼에는 5분 만료 일회용 토큰이 적용되며, `[강제 중단]` 버튼 토큰은 `DEFAULT_TIMEOUT_SEC`을 포함해 작업 진행 중 만료되지 않도록 유지됩니다.
