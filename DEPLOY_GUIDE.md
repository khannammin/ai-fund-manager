# 🚀 나만의 AI 펀드매니저 무료 클라우드 자동 배포 가이드 (초보자용)

이 가이드를 순서대로 따라 하면 **내 컴퓨터를 꺼놓아도** GitHub Actions가 매일 자동으로 미국장을 체크하고, 내 Supabase 클라우드 DB에 저장된 자산을 읽어 디스코드(`#정기-브리핑`, `#긴급-타이밍`)로 알림을 보내줍니다.

> **비용:** GitHub 비공개 저장소 + Supabase 무료 플랜 + Google Gemini API 무료 티어 기준으로 **월 0원**으로 운영할 수 있습니다.

---

## 자동 실행 시간표 (한국시간 KST 기준)

| 자동화 작업 | 실행 주기 (한국시간) | 동작 내용 |
|---|---|---|
| **정기 브리핑** (`daily_briefing.yml`) | 평일 **밤 10:00** | 미국 NYSE 개장일 자동 확인(공휴일 스킵) → `#정기-브리핑` 발송 |
| **장중 긴급 감시** (`realtime_monitor.yml`) | 미국장 시간대 **20분 간격** | 서머타임 자동 반영 · 장중이 아니면 즉시 종료 · 급등락/목표가/속보 시 `#긴급-타이밍` 발송 |
| **성적표 채점 · AI 진화** (`evolution_review.yml`) | 매주 일요일 **저녁 8:00** | 매주 배당 포함 총수익률 채점 + **매월 첫째 주 일요일** AI 월간 자가진단 & `#정기-브리핑` 요약 발송 |

---

## 1단계: GitHub 비공개(Private) 저장소 만들고 코드 올리기

> **보안 체크:** `.gitignore` 파일에 `.env`, `*.db`, `__pycache__/`가 이미 등록되어 있어 내 API 키와 로컬 DB는 GitHub에 올라가지 않습니다.

1. [GitHub](https://github.com)에 로그인하고 우측 상단 **`+`** → **`New repository`**를 클릭합니다.
2. **Repository name**에 `ai-fund-manager`를 입력합니다.
3. 공개 범위에서 반드시 **`Private` (비공개)** 를 선택한 뒤 **`Create repository`**를 클릭합니다.
4. 내 컴퓨터에서 PowerShell을 열고 프로젝트 폴더로 이동해 아래 명령을 한 줄씩 실행합니다:

```powershell
cd C:\Users\지용\Desktop\ai-fund-manager

git init
git status
```

5. `git status` 결과에 **`.env` 파일이나 `data/fund_manager.db`가 보이지 않는지** 꼭 확인하세요! (보이지 않아야 정상입니다.)
6. 아래 명령으로 코드를 GitHub에 올립니다 (`<내아이디>` 부분을 본인 GitHub 아이디로 바꾸세요):

```powershell
git add .
git commit -m "Initial deploy: AI Fund Manager Phase 1~4"
git branch -M main
git remote add origin https://github.com/<내아이디>/ai-fund-manager.git
git push -u origin main
```

---

## 2단계: Supabase 무료 프로젝트 만들고 `DATABASE_URL` 복사하기

내 PC의 로컬 웹 대시보드와 GitHub Actions가 **같은 자산·매매일지·전략 버전**을 공유하려면 무료 클라우드 DB(Supabase PostgreSQL)를 연결합니다.

1. [Supabase](https://supabase.com)에 GitHub 계정으로 로그인하고 **`New project`**를 클릭합니다.
2. 아래 항목을 입력하고 **`Create new project`**를 누릅니다 (생성까지 약 1~2분 소요):
   - **Name**: `ai-fund-manager`
   - **Database Password**: 안전한 비밀번호를 설정하고 **메모장에 따로 적어두세요** (특수문자 `@`, `#`, `?`, `/`는 URL 인코딩 문제가 생길 수 있으니 영문+숫자 조합을 권장합니다).
   - **Region**: `Northeast Asia (Seoul)` 선택 (한국에서 가장 빠름).
3. 프로젝트가 생성되면 상단 **`Connect`** 버튼(또는 좌측 `Project Settings → Database`)을 클릭합니다.
4. **Connection String → URI** 탭에서 **Transaction pooler (포트 `6543`)** 또는 **Session pooler** 주소를 복사합니다.
   - 형태 예시:
     ```text
     postgresql://postgres.abcdefg:[YOUR-PASSWORD]@aws-0-ap-northeast-2.pooler.supabase.com:6543/postgres
     ```
   - `[YOUR-PASSWORD]` 부분을 2번에서 만든 실제 비밀번호로 바꿉니다.

### (선택) 내 컴퓨터 로컬 DB 데이터를 클라우드로 한 번에 옮기기

1. 프로젝트 폴더의 `.env` 파일을 열고 맨 아래 `DATABASE_URL=` 뒤에 방금 복사한 주소를 붙여넣고 저장합니다.
2. PowerShell에서 먼저 드라이런(미리보기)으로 이관 건수를 확인합니다:
   ```powershell
   python jobs/migrate_to_cloud.py --dry-run
   ```
3. 문제가 없으면 실제 이관을 실행합니다:
   ```powershell
   python jobs/migrate_to_cloud.py
   ```
   - 이제 내 PC에서 `python -m uvicorn web.app:app --reload`를 실행해도 자동으로 Supabase 클라우드 DB에 연결되어, 웹에서 자산을 수정하거나 전략 버전(`v1.0 → v1.1`)을 적용하면 GitHub Actions에도 즉시 반영됩니다!
   - *(다시 로컬 SQLite만 쓰고 싶을 때는 `.env`의 `DATABASE_URL=`을 비워두면 됩니다.)*

---

## 3단계: GitHub Secrets에 키 4개 등록하기

GitHub Actions가 안전하게 비밀 키를 읽어갈 수 있도록 저장소에 등록합니다.

1. 1단계에서 만든 GitHub 저장소 페이지로 이동합니다.
2. 상단 탭에서 **`Settings`** → 좌측 메뉴 **`Secrets and variables`** → **`Actions`**를 클릭합니다.
3. **`New repository secret`** 버튼을 눌러 아래 **4개**를 하나씩 정확히 등록합니다:

| Name (이름 — 대소문자 정확히) | Secret (값) |
|---|---|
| `GEMINI_API_KEY` | 내 Google Gemini API 키 |
| `DISCORD_WEBHOOK_DAILY` | 디스코드 `#정기-브리핑` 웹후크 URL |
| `DISCORD_WEBHOOK_URGENT` | 디스코드 `#긴급-타이밍` 웹후크 URL |
| `DATABASE_URL` | 2단계에서 복사한 Supabase PostgreSQL URI |

---

## 4단계: Actions 탭에서 수동 실행으로 첫 테스트하기

1. GitHub 저장소 상단의 **`Actions`** 탭을 클릭합니다.
2. 좌측 목록에서 **`Daily Briefing (#정기-브리핑)`** 을 클릭합니다.
3. 우측의 **`Run workflow`** 버튼을 누르고 **`휴장일/주말이어도 강제로 브리핑 발송` 체크박스**가 켜진 상태에서 초록색 **`Run workflow`**를 클릭합니다.
4. 약 1~2분 뒤 실행 항목에 초록색 체크(✅)가 뜨고, 내 디스코드 `#정기-브리핑` 채널에 실제 브리핑 임베드 카드가 도착하면 배포 완료입니다!
5. 같은 방식으로 **`Realtime Intraday Monitor (#긴급-타이밍)`** 과 **`Weekly Scoring & Monthly AI Evolution`** 도 `Run workflow`로 한 번씩 테스트해 볼 수 있습니다.

---

## 자주 겪는 문제 해결 (FAQ)

- **Q. GitHub Actions에서 Supabase 연결 오류가 나요.**
  - `DATABASE_URL` 안의 `[YOUR-PASSWORD]` 대괄호까지 모두 지우고 실제 비밀번호를 넣었는지 확인해 주세요. 비밀번호에 `@`나 `#` 같은 특수문자가 있으면 영문+숫자 비밀번호로 재설정하는 것이 가장 안전합니다.
- **Q. `Realtime Intraday Monitor`가 성공(✅)했는데 디스코드가 안 와요.**
  - 정상입니다! 미국 정규장 시간대가 아니거나, 장중이라도 ±4% 급등락·목표가 도달·S&P500 -2% 급락·주요 속보 같은 긴급 조건이 없으면 알림 폭탄을 막기 위해 조용히 종료됩니다. 수동 점검 결과를 받아보려면 `Run workflow`에서 `force` 옵션을 켜고 실행하세요.
- **Q. 무료 Supabase 프로젝트가 일시 정지(Paused)되지 않나요?**
  - 평일마다 GitHub Actions가 DB를 읽기 때문에 별도로 관리하지 않아도 프로젝트가 계속 활성 상태로 유지됩니다.
