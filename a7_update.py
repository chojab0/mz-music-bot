# A7 노래봇 최신 bot.py 받기용 원격 스크립트 (Termux의 Debian 안 venv 파이썬에서 실행)
import urllib.request as u

print("받는 중...")
data = u.urlopen("https://raw.githubusercontent.com/chojab0/mz-music-bot/main/bot.py").read()
open("/root/bot/bot.py", "wb").write(data)
print(f"UPDATED ({len(data)} bytes)")
