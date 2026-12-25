# MZ 클랜 노래봇 — 무료 클라우드 24시간 배포 가이드

> ⚠️ **보안 필수**: `.env` 파일(디스코드 봇 토큰)은 **절대 GitHub에 올리지 마세요!**
> 아래 클라우드 대시보드의 **환경 변수(Environment Variables)** 칸에만 직접 입력해야 합니다.

## 올릴 파일 (GitHub 비공개 저장소 추천)
- `bot.py`
- `requirements.txt` (`davey>=0.1.7,<0.2` 포함 — 무음 버그 방지)
- `Dockerfile`
- `.dockerignore`

## 1) Render.com 배포 (가장 쉬움 · 카드 불필요)
1. [render.com](https://render.com) 회원가입 (GitHub 로그인)
2. **New + → Web Service** → 내 GitHub 비공개 저장소 연결
3. 설정:
   - **Runtime**: `Docker`
   - **Instance Type**: `Free`
   - **Environment Variables**:
     - `DISCORD_TOKEN` = 내 봇 토큰
     - `PORT` = `8080` *(헬스체크 자동 응답)*
4. **Deploy Web Service** 클릭 → 로그에 `로그인 완료: Apple Music#0559` 뜨면 끝!

### 무료 티어 참고
- 무료 클라우드는 **GPU가 없어서 AI 보컬 분리(`demucs`) 대신 유튜브 MR 검색 폴백**으로만 작동합니다.
- 무료 Web Service는 **15분 동안 외부 HTTP 요청이 없으면 잠들 수** 있어요.
  - [UptimeRobot](https://uptimerobot.com) 무료 계정에서 Render 서비스 URL을 **5분마다 ping** 걸어 두면 거의 안 잠듭니다!
- **클라우드와 PC `run.bat`을 동시에 켜지 마세요!** (봇 2마리가 충돌해서 `/필터` 오류·카드 꼬임이 다시 생깁니다.)
