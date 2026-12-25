# A7 노래봇 최신 bot.py 받기용 원격 스크립트 (Termux의 Debian 안 venv 파이썬에서 실행)
# raw.githubusercontent 캐시(max-age 300초)를 피하려고 GitHub API로 받는다.
import base64
import json
import urllib.request as u

print("받는 중...")
req = u.Request(
    "https://api.github.com/repos/chojab0/mz-music-bot/contents/bot.py?ref=main",
    headers={"User-Agent": "a7-update"},
)
d = json.loads(u.urlopen(req).read())
data = base64.b64decode(d["content"])
open("/root/bot/bot.py", "wb").write(data)
print(f"UPDATED ({len(data)} bytes)")
