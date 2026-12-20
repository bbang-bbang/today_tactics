"""팀별 공유 미리보기 이미지(1200x630) 생성 → static/img/og/<team_id>.png
서버에 Pillow·한글 폰트가 없어 로컬에서 미리 만들어 커밋한다. 이미지에는 데이터(순위 등)를 넣지 않는다(낡지 않게).
사용: python analysis/make_og_images.py [--api http://127.0.0.1:5000]   (팀 목록은 /api/teams)
폰트: Windows 맑은 고딕(개발 PC 전용 — 폰트 파일 자체는 저장소에 넣지 않는다)."""
import json, os, sys, urllib.request
from PIL import Image, ImageDraw, ImageFont

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
API = sys.argv[sys.argv.index("--api") + 1] if "--api" in sys.argv else "https://suwon.today-tactics.co.kr"
BOLD, REG = "C:/Windows/Fonts/malgunbd.ttf", "C:/Windows/Fonts/malgun.ttf"
W, H = 1200, 630

def hex2rgb(h): h = h.lstrip("#"); return tuple(int(h[i:i+2], 16) for i in (0, 2, 4))
def mix(a, b, t): return tuple(int(a[i] * (1 - t) + b[i] * t) for i in range(3))

def make(t):
    base = hex2rgb(t.get("primary") or "#1d5fa5")
    dark = (12, 18, 34)
    bg = mix(base, dark, 0.62)             # 흰 글자 대비 확보(WCAG AA 이상)
    im = Image.new("RGB", (W, H), bg); d = ImageDraw.Draw(im)
    for y in range(H):
        d.line([(0, y), (W, y)], fill=mix(bg, dark, 0.55 * y / H))
    d.rectangle([0, 0, 18, H], fill=base)  # 좌측 팀 컬러 띠
    em = Image.open(os.path.join(ROOT, "static/img/emblems", t["emblem"])).convert("RGBA").resize((300, 300))
    glow = Image.new("RGBA", (380, 380), (255, 255, 255, 0)); ImageDraw.Draw(glow).ellipse([0, 0, 379, 379], fill=(255, 255, 255, 235))
    im.paste(glow, (770, 125), glow); im.paste(em, (810, 165), em)
    d.text((70, 70), "Today Tactics", font=ImageFont.truetype(BOLD, 40), fill=(244, 63, 94))
    name = t["name"]; f = ImageFont.truetype(BOLD, 84 if len(name) <= 8 else 70)
    d.text((70, 210), name, font=f, fill=(255, 255, 255))
    d.text((70, 330), ("K리그1" if t["league"] == "K1" else "K리그2") + " · 내 팀 소식", font=ImageFont.truetype(REG, 38), fill=(226, 232, 240))
    for i, line in enumerate(["다음 경기 승부 예측", "시즌 결산 · 영입 추천 · 이적 소식"]):
        d.text((70, 420 + i * 54), line, font=ImageFont.truetype(REG, 34), fill=(203, 213, 225))
    out = os.path.join(ROOT, "static/img/og", t["id"] + ".png"); im.save(out, optimize=True); return out

teams = [t for t in json.load(urllib.request.urlopen(API + "/api/teams", timeout=60)) if t["league"] in ("K1", "K2")]
for t in teams: make(t)
print(len(teams), "images")
