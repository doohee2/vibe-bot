# [vibe-bot] Windows 10 로컬 Antigravity CLI(`agy`) 원격 제어 텔레그램 봇 구축 프롬프트

Windows 10 환경(항상 전원 켜짐)에서 아이폰 텔레그램 챗봇을 통해 여러 로컬 프로젝트 폴더의 Antigravity CLI(`agy`)에 원격 명령을 내리고, Git 상태 확인·Diff·Commit & Push·되돌리기까지 안전하게 제어할 수 있는 Python 비동기 프로그램 `vibe-bot`을 만들어줘.

---

### 1. 기술 스택 및 프로젝트 구조
- **언어/프레임워크:** Python 3.10+ (현재 로컬 Python 3.14 환경 호환을 위해 `python-telegram-bot>=22.0` 비동기 Long Polling 방식 사용), `python-dotenv>=1.0.1`, 가상환경(`.venv`) 기준
- **파일 구조:**
  - `.gitignore` (`.env`, `projects.json`, `state.json`, `logs/`, `.venv/`, `__pycache__/`, `*.lock`, `*.pid` 제외)
  - `.env.example` (실제 토큰 제외 템플릿, 전체 설정 키 및 Windows 경로 예시 포함)
  - `projects.example.json` (프로젝트 목록 예시 파일)
  - `config.py` (`.env` 로드·검증, `projects.json`·`state.json` 영속 관리, 별칭·경로 정규화)
  - `bot.py` (텔레그램 봇 메인, 보안 필터, 인라인 버튼 UI, 입력 상태 머신, 일회용 확인 토큰, 출력 분할/첨부, 단일 인스턴스 잠금)
  - `agy_runner.py` (`agy` 비동기 subprocess 실행, 프로젝트별 공용 `asyncio.Lock`, 실행 모드/옵션 조립, `-c` 실패 폴백, 원샷 `[새 대화]`, 경과 알림, 타임아웃/중단 `taskkill /T /F /PID`, UTF-8/ANSI 정리)
  - `git_helper.py` (`create_subprocess_exec` 기반 안전한 Git 래퍼, 공용 Lock 연동, `status`, `diff --stat`, `diff` + untracked 표시, 단계별 `add`/`commit`/`push`, `git stash push -u` 기반 안전 되돌리기)
  - `requirements.txt` (`python-telegram-bot>=22.0`, `python-dotenv>=1.0.1`)
  - `start_bot.bat` (`.venv` 활성화, 단일 인스턴스 보호, 비정상 종료 시 5초 대기 후 자동 재시작 루프, 콘솔/로그 출력 정리)
  - `tests/test_core.py` (표준 `unittest` 기반 핵심 로직 단위 테스트)
  - `GEMINI.md` (본 프로젝트 구조, 환경설정 체크리스트, 봇/`agy` 초기 설정, Windows 작업 스케줄러 및 절전 해제 가이드, 보안 규칙 문서)

---

### 2. 환경 변수, 실행 모드 설정 및 보안 규칙 (`.env.example`)
- **필수 환경 변수:**
  - `TELEGRAM_BOT_TOKEN`: 텔레그램 봇 토큰
  - `TELEGRAM_ALLOWED_CHAT_ID`: 허용할 본인 텔레그램 숫자 ID
    - **보안 검증 규칙:** `chat.id == TELEGRAM_ALLOWED_CHAT_ID` **AND** `chat.type == "private"`(1:1 개인 채팅)인 경우만 허용. 미일치 사용자와 그룹·채널의 모든 메시지·콜백은 무응답으로 즉시 무시할 것.
- **`agy` 실행 설정 (코드 수정 없이 `.env` 변경만으로 전환 가능):**
  - `AGY_PATH`: `agy.exe` 절대 경로 (예: `C:\Users\<사용자명>\AppData\Local\agy\bin\agy.exe`, 미지정 시 기본값 `agy`로 `PATH` 탐색)
  - `AGY_MODE`: `agy` 실행 모드 (기본값 `auto` → `--mode=auto`). 추후 `.env`에서 `accept-edits`, `auto`, `plan`, 또는 `default`로 자유롭게 변경 가능 (`default` 또는 빈 문자열이면 `--mode` 플래그 생략)
  - `AGY_MODEL`: 사용할 모델 (선택, 기본값 빈 문자열 — 미지정 시 `agy` 기본 모델 사용, 추후 설정 가능)
  - `AGY_EFFORT`: 추론 강도 (선택, 기본값 빈 문자열 — 예: `low`, `medium`, `high`, `xhigh`, `max`, 추후 설정 가능)
  - `AGY_SANDBOX`: 터미널 샌드박스 강제 여부 (선택, 기본값 `false` — `true`일 때 `--sandbox` 플래그 추가)
- **운영 및 탐색 설정:**
  - `WORKSPACE_ROOT`: 하위 프로젝트를 자동 탐색할 상위 폴더 경로 (예: `C:\dev` 또는 `C:\Users\<사용자명>\OneDrive\Desktop\바이브코딩`)
  - `DEFAULT_TIMEOUT_SEC`: `agy` 실행 타임아웃 초 (기본값 `300`)
  - `PROGRESS_NOTIFY_SEC`: 장시간 작업 중 경과 알림 전송 간격 초 (기본값 `60`, `0`이면 비활성화)
  - `LOG_DIR`: 로그 저장 디렉터리 (기본값 `logs`, `RotatingFileHandler` 적용)
- **민감 파일 보호:**
  - `.env`, `projects.json`, `state.json`, `logs/`는 `.gitignore`에 반드시 포함하고 절대 Git에 커밋하지 말 것.

---

### 3. 사전 환경 설정 및 Windows 운영 체크리스트 (구현 및 `GEMINI.md` 반영 사항)
`GEMINI.md`와 실행 안내에 아래 절차를 빠짐없이 정리할 것.

1. **Python 가상환경 및 패키지 설치**
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\pip install -r requirements.txt
   ```
   - `python-telegram-bot>=22.0` 설치 여부 확인 (Python 3.14 이벤트 루프 호환).
2. **텔레그램 봇 준비 및 `.env` 작성**
   - `@BotFather`에서 `/newbot`으로 봇을 생성하고 `TELEGRAM_BOT_TOKEN` 발급.
   - 본인 숫자 Chat ID 확인 (`@userinfobot` 메시지 전송 또는 `https://api.telegram.org/bot<토큰>/getUpdates` 확인).
   - `.env.example`을 `.env`로 복사한 뒤 토큰, 본인 Chat ID, `WORKSPACE_ROOT`, `AGY_PATH` 기입.
3. **Antigravity CLI(`agy`) 사전 준비**
   - 로컬 터미널에서 `agy login`을 실행해 계정 인증 완료.
   - `where.exe agy`로 절대 경로를 확인해 `.env`의 `AGY_PATH`에 기입.
   - 필요 시 `~/.gemini/antigravity-cli/settings.json`의 도구 권한 규칙(`allow`/`ask`/`deny`)을 점검하고, 원격 무인 실행 정책에 맞게 조정.
4. **Windows 10 상시 가동 및 자동 실행 설정**
   - 제어판/설정 전원 옵션에서 **절전 모드 해제** 및 네트워크 어댑터의 "전원을 절약하기 위해 컴퓨터가 이 장치를 끌 수 있음" 해제.
   - **작업 스케줄러 등록:**
     - 트리거: 사용자 로그온 시(또는 시스템 시작 시)
     - 동작: `start_bot.bat` 실행, **"시작 위치(옵션)"**에 반드시 `vibe-bot` 프로젝트 폴더 절대 경로 지정
     - 주의: 작업 스케줄러 환경에서는 사용자 `PATH`가 누락될 수 있으므로 `.env`의 `AGY_PATH`는 반드시 절대 경로로 지정할 것.
   - **비정상 종료 자동 복구:** `start_bot.bat`은 `.venv\Scripts\python.exe bot.py`를 호출하고, 비정상 종료 시 즉시 폭주하지 않도록 `timeout /t 5 /nobreak` 대기 후 재시작하며, 봇 자체 단일 인스턴스 잠금(`*.lock`/`*.pid`)으로 중복 실행(`getUpdates Conflict`)을 방지할 것.

---

### 4. 프로젝트 폴더 동적 관리 (`projects.json`, `state.json` & 버튼 UI)
- **`projects.json`:** 프로젝트별 `alias`(영문/숫자/`-`/`_`, 최대 24자), `name`(표시 이름), `path`(정규화된 절대 경로)를 저장할 것.
- **`state.json`:** 마지막으로 선택한 프로젝트 `alias`와 프로젝트별 원샷 `[새 대화]` 플래그를 저장해 봇 재시작 후에도 상태가 유지되도록 할 것.
- **명령어 기반 관리:**
  - `/add <별칭> <폴더경로>`: 공백이 포함된 Windows 경로를 안전하게 파싱(첫 번째 토큰만 별칭으로 취하고 나머지를 결합한 뒤 양쪽 따옴표 제거), `Path(...).resolve()`로 정규화, 디렉터리 존재 여부·별칭 규칙·중복 여부를 검증한 뒤 `projects.json`에 추가.
  - `/del <별칭>`: `projects.json` 목록에서만 제거 (실제 로컬 폴더는 절대 삭제하지 않음).
  - `/reload`: 봇 재시작 없이 `projects.json` 다시 읽기.
  - `/config`: 토큰을 제외한 현재 적용 설정(`AGY_MODE`, `AGY_MODEL`, `AGY_EFFORT`, `AGY_SANDBOX`, `DEFAULT_TIMEOUT_SEC`, `PROGRESS_NOTIFY_SEC`, `WORKSPACE_ROOT`, `AGY_PATH`)을 읽기 전용으로 표시.
  - `/cancel`: 진행 중인 커밋 메시지 입력 대기(`AWAITING_COMMIT_MSG`) 상태를 취소하고 `IDLE`로 복귀.
- **폴더 자동 스캔 (`[폴더 스캔]` 버튼):**
  - `WORKSPACE_ROOT`가 미설정이거나 존재하지 않으면 설정 안내 메시지를 반환.
  - `WORKSPACE_ROOT` 바로 아래(1단계) 하위 폴더 중 `.git` 또는 `GEMINI.md`가 존재하는 폴더를 탐색해 인라인 버튼 목록으로 표시.
  - 한글·공백이 포함된 폴더명은 안전한 영문/숫자/`-`/`_` 별칭(최대 24자, 충돌 시 숫자 접미사)으로 자동 정규화해 등록.
  - 버튼 클릭 한 번으로 `projects.json`에 등록 또는 해제 가능하도록 구현.
- **`callback_data` 64바이트 제한 엄수:**
  - 텔레그램 인라인 버튼의 `callback_data`는 UTF-8 최대 64바이트이므로, **한글이나 긴 Windows 경로를 절대 직접 넣지 말 것.**
  - 짧은 식별자/인덱스(`scan:0`, `proj:<alias>`, `cfm:<token>`, `stop:<token>` 등)만 사용하고, 실제 경로와 대상 작업은 메모리 캐시 또는 `projects.json`에서 매핑 조회할 것.

---

### 5. `agy` 실행 및 컨텍스트 인계 (`agy_runner.py`)
- 선택된 프로젝트 폴더를 `cwd`로 지정하고 `asyncio.create_subprocess_exec`(`shell=False`, `stdin=asyncio.subprocess.DEVNULL`)로 실행할 것.
- **실행 인자 조립:**
  - 기본 실행 인자:
    `[AGY_PATH, ("--mode=" + AGY_MODE, 단 default/빈값이면 생략), (AGY_MODEL 설정 시 "--model", AGY_MODEL), (AGY_EFFORT 설정 시 "--effort", AGY_EFFORT), (AGY_SANDBOX=true 시 "--sandbox"), "-c", "-p", prompt]`
  - 기본값 `AGY_MODE=auto`로 시작하되 `.env` 값만 변경하면 코드 수정 없이 실행 모드/모델/추론 강도/샌드박스를 조정할 수 있게 구현할 것.
- **대화 이어가기 및 원샷 `[새 대화]` 전환:**
  - 일반 모드에서는 `-c`로 프로젝트별 CLI 대화 맥락을 분리·유지할 것.
  - **최초 실행 `-c` 폴백:** 기존 대화 이력이 없는 폴더에서 `-c` 실행이 "이전 대화 없음" 등으로 실패하면, 자동으로 `-c`를 제외한 새 세션으로 1회 폴백 재시도할 것.
  - **`[새 대화 전환]` 원샷 동작:** 버튼 클릭 시 **다음 1회 실행에만** `-c`를 제외하고 새 세션으로 시작하며, 프로젝트 루트에 실제 존재하는 `HANDOFF.md` 또는 `GEMINI.md`만 확인해 해당 파일을 먼저 읽으라는 안내 문구를 프롬프트 앞에 자동 삽입할 것. 실행이 끝나면 자동으로 이어가기 모드(`-c`)로 복귀시킬 것.
- **동시성·중단·피드백 제어:**
  - 프로젝트별 **공용 `asyncio.Lock`**을 두어 `agy` 실행 중에는 같은 프로젝트의 중복 `agy` 실행과 Git 쓰기 작업(`commit`/`push`/`revert`)을 모두 차단할 것.
  - 실행 중 주기적으로 `ChatAction.TYPING`을 보내고, `PROGRESS_NOTIFY_SEC` 간격으로 경과 시간 알림을 전송할 것.
  - 타임아웃(`DEFAULT_TIMEOUT_SEC`) 또는 `[강제 중단]` 버튼 클릭 시 Windows 프로세스 트리 전체 종료(`taskkill /T /F /PID <pid>`)를 수행한 뒤 `await proc.wait()`로 완전히 정리할 것.
- **출력 처리 및 전송:**
  - `stdout`/`stderr`를 UTF-8(`errors="replace"`)로 디코딩하고 ANSI 이스케이프 색상 코드를 제거할 것.
  - 특수문자(`_`, `*`, `<`, `>`)로 인한 마크다운 파싱 에러를 방지하기 위해 `agy` 응답과 `git diff`는 기본 `parse_mode=None`(순수 텍스트)으로 전송할 것.
  - **3,800자 단위 줄바꿈 기준 분할 전송**하되, 전체 길이가 **10,000자(또는 3개 메시지)를 초과**하면 앞부분 요약 메시지와 함께 임시 `.txt` 파일로 첨부 전송(`send_document`)한 뒤 임시 파일을 즉시 삭제할 것.

---

### 6. Git 제어 및 안전장치 (`git_helper.py`)
- 모든 Git 명령은 `asyncio.create_subprocess_exec`(`shell=False`)로 **인자 배열을 사용해 단계별 실행**할 것 (셸 문자열 결합 및 인젝션 금지).
- 프로젝트별 **공용 `asyncio.Lock`**을 공유해 `agy` 실행 중에는 Git 쓰기 작업을 차단하고 실행 중 안내 메시지를 반환할 것.
- **제공 기능:**
  - **상태 조회:** 현재 브랜치명 + 최근 커밋 1줄 + `git status --short`
  - **Diff 조회:** `git diff --stat` / `git diff` 결과와 함께 **untracked(신규) 파일 목록**을 반드시 병기할 것.
  - **`[Commit & Push]`:** `git add -A` → `git commit -m <메시지>` → `git push`를 단계별로 실행. 변경사항 없음(`nothing to commit`), 원격 충돌(`non-fast-forward`), upstream 미설정 등 실패 원인을 단계별로 명확히 안내할 것.
  - **`[변경 취소]`:** 신규(untracked) 파일까지 빠짐없이 정리하면서도 모바일 오조작 시 로컬에서 즉시 복구할 수 있도록 **`git stash push -u -m "vibe-bot-revert-<YYYYMMDD-HHMMSS>"`**를 실행하고, 복구 방법(`git stash list` / `git stash pop`)을 함께 안내할 것.
- **커밋 메시지 입력 상태 머신 & 2단계 확인:**
  - `[Commit & Push]` 클릭 시 직전 사용자 프롬프트 앞부분(개행 제거, 최대 60자)을 기본 커밋 메시지로 제안하고 `[기본 메시지로 진행]` `[커밋 메시지 직접 입력]` `[취소]` 버튼을 표시할 것.
  - `[커밋 메시지 직접 입력]` 클릭 시 채팅 상태를 `AWAITING_COMMIT_MSG`로 전환하고, 다음 일반 텍스트 1회를 커밋 메시지로 소비한 뒤 `IDLE`로 복귀할 것 (대기 중에는 절대 `agy`를 실행하지 않으며 `/cancel` 또는 `[취소]`로 복귀 가능).
  - 최종 2단계 확인 메시지에 **현재 브랜치명 + `git status --short` 전체 목록 + 커밋 메시지**(변경 취소 시 되돌릴 수정/신규 파일 전체 목록)를 표시하고 `[확인]` `[취소]` 버튼을 띄울 것.
  - **오탭 방지 일회용 토큰:** 위험 작업 확인·중단 콜백에는 일회용 랜덤 토큰과 만료 시간(5분)을 부여해 이전 메시지의 오래된 버튼 오탭을 차단하고, 확정·취소·만료 시 해당 확인 메시지의 인라인 키보드만 제거(`edit_message_reply_markup(None)`)한 뒤 결과는 새 메시지로 전송할 것.

---

### 7. 모바일 최적화 텔레그램 UI 및 안정성 규칙 (`bot.py`)
- **순수 텍스트 버튼:** 모든 인라인 키보드 라벨에는 이모지를 넣지 않고 순수 텍스트만 사용할 것.
- **새 메시지 전송 방식:** 버튼 클릭 및 명령어 응답 시 대화 흐름을 놓치지 않도록 항상 새 메시지로 응답하고(단, 처리 완료된 일회성 확인/중단 버튼의 키보드 제거만 예외), 콜백 수신 즉시 `await query.answer()`를 호출할 것.
- **입력 범위 명확화:** 프로젝트가 선택되어 있고 입력 상태가 `IDLE`일 때 보내는 일반 텍스트(아이폰 키보드 내장 받아쓰기로 입력된 텍스트 포함; **텔레그램 음성 녹음 `.ogg` 파일 STT 변환은 범위 외**)를 받으면 즉시 해당 폴더에서 `agy`를 실행할 것.
- **메뉴 및 동선:**
  - `/start`, `/menu`: 등록된 프로젝트 선택 버튼 목록 + `[폴더 스캔]` + `[전체 Git 상태]` + `[현재 설정]`
  - 프로젝트 선택 시: 프로젝트명, 현재 경로, 현재 브랜치, 최근 커밋 1줄, `git status` 요약 표시 + `[상태]` `[Diff 보기]` `[새 대화 전환]` `[프로젝트 목록]`
  - 실행 중 메시지: 프로젝트명, 대화 모드(이어가기/새 대화), 실행 모드(`AGY_MODE`), 타임아웃 초 + `[강제 중단]`
  - 실행 완료 메시지: `agy` 응답 요약 + `git diff --stat` + untracked 파일 요약 + `[Diff 상세]` `[Commit & Push]` `[변경 취소]` `[프로젝트 목록]`
- **연결 안정성:** Long Polling 시 네트워크 일시 단절에 대비해 `bootstrap_retries=-1` 등 자동 재연결 옵션을 적용하고, 시작 시 단일 인스턴스 잠금을 확인해 중복 실행을 방지할 것.

---

### 8. 구현 완료 후 검증
- `python -m py_compile`로 모든 `.py` 파일의 문법 오류가 없는지 검증할 것.
- `python -m unittest discover -s tests -v`로 아래 핵심 단위 테스트를 작성하고 모두 통과시킬 것:
  1. 미허용 `chat_id` 및 비-`private` 채팅(`group`/`supergroup`/`channel`) 차단
  2. 한글·긴 Windows 경로가 포함된 프로젝트 목록/스캔 결과에서도 모든 `callback_data`가 UTF-8 64바이트 이하인지 검증
  3. 공백·따옴표 포함 `/add` 경로 파싱, 별칭 규칙 검증, 비존재 경로 거부
  4. `agy` 실행 인자 조립(`AGY_MODE` 반영 및 `default` 생략, `--model`/`--effort`/`--sandbox` 선택 반영, `-c` 기본 및 최초 실패 폴백, 원샷 `[새 대화]` + `HANDOFF.md`/`GEMINI.md` 존재 여부 분기)
  5. ANSI 이스케이프 제거, 3,800자 줄바꿈 분할 및 10,000자 초과 `.txt` 파일 첨부 분기
  6. 일회용 확인 토큰 만료·중복 사용 차단 및 `AWAITING_COMMIT_MSG` 상태 전이(`/cancel` 복귀 포함)
- `GEMINI.md`에 전체 환경설정(가상환경, `.env`, `AGY_MODE` 등 추후 옵션 변경 방법, BotFather/Chat ID 발급, `agy login`, Windows 10 절전 해제 및 작업 스케줄러 자동 실행, `git stash` 복구법, 보안 규칙)을 간략하고 명확하게 정리해 줘.
