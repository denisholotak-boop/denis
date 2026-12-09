#!/usr/bin/env python3
"""
FOOTNOW bot:
- 08:00 и 20:00: фото-карусель (2 слайда, 4 чередующихся стиля, 1 подпись источника в самом низу)
- 14:00: поиск свежего видео (топ-гол / дриблинг) и брендирование под FOOTNOW (вертикаль 1080x1920 + логотип + плашка)
- Команды в Telegram: /photo, /video, /status
- Без автозапуска при старте сервера (RUN_ON_START=0 по умолчанию, чтобы не тратить баланс впустую)
"""
import argparse
import html
import io
import json
import os
import random
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE = Path(__file__).resolve().parent
OUT_ROOT = BASE / "output"
DATA_DIR = BASE / "data"
FONTS_DIR = BASE / "fonts"
LOGO_PATH = BASE / "logo.png"
SEEN_PATH = DATA_DIR / "seen.json"
STATE_PATH = DATA_DIR / "style_state.json"

W, H = 1080, 1350
VW, VH = 1080, 1920

FEEDS = [
    {"name": "BBC Sport", "url": "https://feeds.bbci.co.uk/sport/football/rss.xml"},
    {"name": "Sky Sports", "url": "https://www.skysports.com/rss/11095"},
    {"name": "CBS Sports", "url": "https://www.cbssports.com/rss/headlines/soccer/"},
    {"name": "Football Espana", "url": "https://www.football-espana.net/feed"},
    {"name": "Football Italia", "url": "https://football-italia.net/feed/"},
    {"name": "90min", "url": "https://www.90min.com/posts.rss"},
    {"name": "Sport.ua", "url": "https://sport.ua/rss/football"},
]

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")

PALETTES = {
    "split_lime": {"accent": (172, 250, 47), "pill_txt": (10, 10, 10), "tag": "FOOTNOW · ИНСАЙД"},
    "breaking_red": {"accent": (255, 59, 68), "pill_txt": (255, 255, 255), "tag": "BREAKING NEWS"},
    "glass_cyan": {"accent": (0, 229, 255), "pill_txt": (10, 10, 10), "tag": "TOP STORY"},
    "magazine_gold": {"accent": (255, 204, 51), "pill_txt": (10, 10, 10), "tag": "FOOTNOW · ОБЗОР"},
    "neon_violet": {"accent": (178, 102, 255), "pill_txt": (10, 10, 10), "tag": "FOOTNOW · ТРЕНД"},
    "fire_orange": {"accent": (255, 122, 26), "pill_txt": (10, 10, 10), "tag": "ГОРЯЧЕЕ"},
    "emerald": {"accent": (16, 214, 134), "pill_txt": (10, 10, 10), "tag": "FOOTNOW · ГЛАВНОЕ"},
    "clean_white": {"accent": (245, 245, 245), "pill_txt": (10, 10, 10), "tag": "FOOTNOW · ФАКТЫ"},
}
# раскладка фото-слайдов: split (фото сверху), magazine (рамка), full (на весь кадр), glass (карточка поверх)
LAYOUTS = {"split_lime": "split", "breaking_red": "full", "glass_cyan": "glass", "magazine_gold": "magazine",
           "neon_violet": "split", "fire_orange": "magazine", "emerald": "glass", "clean_white": "full"}
STYLES = list(PALETTES)
SWIPE_TEXTS = ["СВАЙПАЙ ВЛЕВО →", "ЧИТАЙ ДАЛЬШЕ →", "ЧТО СЛУЧИЛОСЬ? →", "ДЕТАЛИ НА СЛЕДУЮЩЕМ →"]
TASK_LOCK = threading.Lock()
CUT_LOCK = threading.Lock()      # сериал /cut делается отдельно от обычных постов
CUT_CANCEL = threading.Event()
SPLIT_LOCK = threading.Lock()    # обработка присланных YouTube-ссылок


def log(msg):
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def load_env():
    env_file = BASE / ".env"
    if not env_file.exists():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def safe_err(e):
    text = f"{type(e).__name__}: {e}"
    for name in ("TELEGRAM_TOKEN", "OPENAI_API_KEY", "FAL_KEY"):
        secret = os.getenv(name)
        if secret:
            text = text.replace(secret, "***")
    return text[:500]


def _key(name):
    return os.getenv(name, "").strip().strip('"').strip("'")


def llm_text(prompt, max_tokens=1000, system=None, json_mode=False):
    """Текст от LLM без Claude: сначала OpenAI, затем FAL (any-llm)."""
    errors = []
    if _key("OPENAI_API_KEY"):
        try:
            from openai import OpenAI
            client = OpenAI(api_key=_key("OPENAI_API_KEY"))
            msgs = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]
            kwargs = dict(model=os.getenv("OPENAI_LLM_MODEL", "gpt-4o-mini"), messages=msgs)
            if json_mode and "json" in (prompt + (system or "")).lower():
                kwargs["response_format"] = {"type": "json_object"}
            try:
                resp = client.chat.completions.create(max_tokens=max_tokens, **kwargs)
            except Exception as e:
                if "max_completion_tokens" not in str(e):
                    raise
                resp = client.chat.completions.create(max_completion_tokens=max_tokens, **kwargs)
            txt = resp.choices[0].message.content or ""
            if txt.strip():
                return txt
            errors.append("OpenAI: пустой ответ")
        except Exception as e:
            errors.append(f"OpenAI: {safe_err(e)[:160]}")
            log(errors[-1])
    if _key("FAL_KEY"):
        try:
            import fal_client
            args = {"model": os.getenv("FAL_LLM_MODEL", "google/gemini-flash-1.5"), "prompt": prompt}
            if system:
                args["system_prompt"] = system
            res = fal_client.subscribe("fal-ai/any-llm", arguments=args)
            txt = res.get("output") or ""
            if txt.strip():
                return txt
            errors.append("FAL: пустой ответ")
        except Exception as e:
            errors.append(f"FAL: {safe_err(e)[:160]}")
            log(errors[-1])
    if not errors:
        raise RuntimeError("не задан OPENAI_API_KEY или FAL_KEY в .env")
    raise RuntimeError("; ".join(errors))


def get_tz():
    from datetime import timezone as _tz
    name = os.getenv("TIMEZONE", "Europe/Kyiv")
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:
        return _tz(timedelta(hours=2))


def clean_text(s):
    s = html.unescape(re.sub(r"<[^>]+>", " ", s or ""))
    return re.sub(r"\s+", " ", s).strip()


def next_style_and_mode():
    DATA_DIR.mkdir(exist_ok=True)
    try:
        st = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        st = {}
    idx = int(st.get("idx", 0))
    style = STYLES[idx % len(STYLES)]
    mode = ("blur_arrows", "grid_arrows", "clean_arrows")[(idx // 2) % 3]
    st["idx"] = idx + 1
    STATE_PATH.write_text(json.dumps(st), encoding="utf-8")
    return style, mode


def upgrade_img_url(url):
    if not url:
        return None
    url = html.unescape(url.strip())
    url = re.sub(r"/ace/standard/\d+/", "/ace/standard/1024/", url)
    url = re.sub(r"/images/ic/\d+x\d+/", "/images/ic/1024x576/", url)
    url = re.sub(r"width=\d+", "width=1200", url)
    return url


def extract_rss_image(entry):
    for m in entry.get("media_content") or []:
        u = m.get("url")
        if u and any(x in u.lower() for x in ("jpg", "jpeg", "png", "webp")):
            return upgrade_img_url(u)
    for enc in entry.get("enclosures") or []:
        u = enc.get("href") or enc.get("url")
        if u and enc.get("type", "").startswith("image"):
            return upgrade_img_url(u)
    for t in entry.get("media_thumbnail") or []:
        u = t.get("url")
        if u:
            return upgrade_img_url(u)
    return None


def fetch_feed(feed):
    import feedparser
    import requests
    r = requests.get(feed["url"], headers={"User-Agent": UA}, timeout=25)
    r.raise_for_status()
    parsed = feedparser.parse(r.content)
    out = []
    for e in parsed.entries:
        link = e.get("link")
        title = clean_text(e.get("title"))
        if not link or not title:
            continue
        ts = e.get("published_parsed") or e.get("updated_parsed")
        published = datetime(*ts[:6], tzinfo=timezone.utc) if ts else None
        summary = clean_text(e.get("summary") or e.get("description"))[:320]
        out.append({
            "source": feed["name"],
            "title": title,
            "summary": summary,
            "link": link,
            "published": published,
            "rss_img": extract_rss_image(e),
        })
    return out


def load_seen():
    try:
        data = json.loads(SEEN_PATH.read_text(encoding="utf-8"))
    except Exception:
        data = {}
    data.setdefault("links", {})
    data.setdefault("headlines", [])
    data.setdefault("videos", {})
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=72)).isoformat()
    data["links"] = {k: v for k, v in data["links"].items() if v > cutoff}
    data["videos"] = {k: v for k, v in data["videos"].items() if v > cutoff}
    data["headlines"] = [h for h in data["headlines"] if h["t"] > cutoff]
    return data


def save_seen(seen):
    DATA_DIR.mkdir(exist_ok=True)
    SEEN_PATH.write_text(json.dumps(seen, ensure_ascii=False, indent=1), encoding="utf-8")


def collect_news(seen, max_age_hours):
    now = datetime.now(timezone.utc)
    all_items = []
    for feed in FEEDS:
        try:
            items = fetch_feed(feed)
            log(f"{feed['name']}: {len(items)} новостей")
            all_items.extend(items)
        except Exception as e:
            log(f"{feed['name']}: недоступна ({safe_err(e)})")

    def pick(age_h):
        res, links = [], set()
        for it in all_items:
            if it["link"] in seen["links"] or it["link"] in links:
                continue
            if it["published"] and (now - it["published"]) > timedelta(hours=age_h):
                continue
            links.add(it["link"])
            res.append(it)
        return res

    fresh = pick(max_age_hours)
    if len(fresh) < 4:
        fresh = pick(36)
    fresh.sort(key=lambda i: i["published"] or now, reverse=True)
    per_source, result = {}, []
    for it in fresh:
        c = per_source.get(it["source"], 0)
        if c < 10:
            per_source[it["source"]] = c + 1
            result.append(it)
    return result


SYSTEM_PROMPT = """Ты шеф-редактор футбольного медиа FOOTNOW для TikTok и Telegram.
Выбери 1 самую громкую новость и создай 2 слайда для TikTok-карусели на русском языке.

СТРОГАЯ ИЕРАРХИЯ ПРИОРИТЕТОВ:
1. Реал Мадрид, Барселона, Манчестер Сити, Манчестер Юнайтед, ПСЖ.
2. Громкие мировые трансферы и топ-инсайды.
3. Украина: сборная Украины, украинцы в Европе (Лунин, Довбик, Мудрик, Миколенко, Зинченко, Судаков, Цыганков, Забарный, Трубин, Ванат), Динамо Киев, Шахтёр.
4. Остальные топ-события ЛЧ и топ-лиг Европы.

ЖЁСТКИЙ ФИЛЬТР:
- ИГНОРИРУЙ любые новости про Россию, РПЛ, российские клубы, тренеров или игроков.
- НИКОГДА не используй двойные кавычки (") внутри значений JSON — заменяй их на «ёлочки» или одинарные (').

ТРЕБОВАНИЯ К ДЛИНЕ ТЕКСТА:
- teaser (Слайд 1): 3-5 слов, до 38 символов, интригующий кликбейт без точки.
- headline (Слайд 2): 4-6 слов, до 44 символов, суть новости без точки.
- text (Слайд 2): 1-2 короткие фразы, строго до 100 символов, только главные факты.
- caption: пост для ТГ/ТТ с вопросом для комментариев + 4 хэштега.

Ответ строго в JSON:
{"cards":[{"id":<номер>,"teaser":"...","headline":"...","text":"...","caption":"..."}]}"""


def extract_json(text):
    start = text.find("{")
    if start == -1:
        raise ValueError(f"в ответе нет JSON (ответ: {text[:160]})")
    raw = text[start:]
    end = raw.rfind("}")
    if end != -1:
        raw = raw[:end + 1]
    for candidate in (raw, raw + '"}]}'):
        try:
            return json.loads(candidate, strict=False)
        except Exception:
            fixed = re.sub(r'(?<!\\)"(?!(?:\s*[,:\]\}\n\r]|$))', '«', candidate)
            try:
                return json.loads(fixed, strict=False)
            except Exception:
                pass
    raise ValueError(f"битый JSON: {raw[:160]}")


def get_best_photo(item):
    import requests
    try:
        r = requests.get(item["link"], headers={"User-Agent": UA}, timeout=12)
        for pat in (
            r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
            r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']',
            r'<meta[^>]+name=["\']twitter:image["\'][^>]+content=["\']([^"\']+)["\']',
        ):
            m = re.search(pat, r.text, re.I)
            if m:
                u = upgrade_img_url(m.group(1))
                if u and "logo" not in u.lower() and "placeholder" not in u.lower():
                    return u
    except Exception:
        pass
    return item.get("rss_img")


def write_cards(items, model, recent_headlines, topic=None):
    lines = [f"[{i}] ({it['source']}) {it['title']}. {it['summary']}" for i, it in enumerate(items)]
    shown = "\n".join(f"- {h}" for h in recent_headlines) or "- (пока ничего)"
    if topic:
        head = (f"Выбери 1 новость СТРОГО по теме редактора: «{topic}» (в новостях названия могут быть на английском). "
                f"Если подходящей новости нет, верни {{\"cards\":[]}}.")
    else:
        head = "Выбери 1 главную новость по приоритетам."
    prompt = f"{head}\n\nУже показывали:\n{shown}\n\nНовости:\n" + "\n".join(lines)

    last_err = None
    for attempt in range(3):
        try:
            text = llm_text(prompt, 4096, SYSTEM_PROMPT, json_mode=True)
            data = extract_json(text)
            if topic and not data.get("cards"):
                return []
            for c in data.get("cards", []):
                idx = int(c["id"])
                if not (0 <= idx < len(items)):
                    continue
                teaser = str(c.get("teaser") or c.get("headline", "")).strip().rstrip(".")[:48]
                headline = str(c["headline"]).strip().rstrip(".")[:52]
                body = str(c["text"]).strip()[:115]
                caption = str(c.get("caption", "")).strip()[:900]
                if headline and body:
                    return [{
                        "teaser": teaser or headline,
                        "headline": headline,
                        "text": body,
                        "caption": caption or f"⚡️ {headline}\n\n{body}\n\n#футбол #новостифутбола #footnow",
                        "source": items[idx]["source"],
                        "link": items[idx]["link"],
                        "image_url": get_best_photo(items[idx]),
                    }]
            raise ValueError("нет валидной карточки")
        except Exception as e:
            last_err = e
            log(f"LLM: попытка {attempt + 1} не удалась ({safe_err(e)})")
            time.sleep(3)
    raise RuntimeError(f"LLM не ответил: {safe_err(last_err)}")


def translate_video_title(raw_title, model):
    try:
        txt = llm_text(
            f"Переведи на живой футбольный русский (до 45 символов, без кавычек и точки в конце) заголовок видео: {raw_title}",
            200).strip()
        txt = txt.replace('"', '').replace("'", "").rstrip(".")
        if txt and len(txt) <= 55:
            return txt
    except Exception:
        pass
    return "ТОП-МОМЕНТ ДНЯ В ФУТБОЛЕ"


def load_font(kind, size):
    from PIL import ImageFont
    spec = {
        "head": ("Montserrat-Italic.ttf", 900),
        "tag": ("Montserrat-Italic.ttf", 800),
        "body": ("Montserrat.ttf", 600),
    }[kind]
    path = FONTS_DIR / spec[0]
    try:
        font = ImageFont.truetype(str(path), size)
        font.set_variation_by_axes([spec[1]])
        return font
    except Exception:
        for fb in ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
                   "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf"):
            if os.path.exists(fb):
                return ImageFont.truetype(fb, size)
        return ImageFont.load_default()


def wrap(text, font, max_w):
    words, lines, cur = text.split(), [], ""
    for w in words:
        trial = (cur + " " + w).strip()
        if font.getlength(trial) <= max_w:
            cur = trial
        else:
            if cur:
                lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def fit_no_cut(text, kind, max_w, max_lines, start, minimum=22):
    size = start
    while size >= minimum:
        font = load_font(kind, size)
        lines = wrap(text, font, max_w)
        if len(lines) <= max_lines and all(font.getlength(l) <= max_w for l in lines):
            return font, lines, size
        size -= 2
    font = load_font(kind, minimum)
    return font, wrap(text, font, max_w)[:max_lines], minimum


def fetch_raw_photo(url):
    import requests
    from PIL import Image, ImageEnhance
    if not url:
        return None
    try:
        r = requests.get(url, headers={"User-Agent": UA}, timeout=15)
        r.raise_for_status()
        img = Image.open(io.BytesIO(r.content)).convert("RGB")
        if img.width < 380:
            return None
        crop_bottom = int(img.height * 0.95)
        if crop_bottom > 260:
            img = img.crop((0, 0, img.width, crop_bottom))
        img = ImageEnhance.Sharpness(img).enhance(1.15)
        img = ImageEnhance.Contrast(img).enhance(1.06)
        return img.convert("RGBA")
    except Exception:
        return None


def fit_photo_no_crop(raw_img, box_w, box_h, top_offset=0):
    from PIL import Image, ImageDraw, ImageFilter
    bg = raw_img.resize((box_w, box_h), Image.LANCZOS).filter(ImageFilter.GaussianBlur(radius=30))
    dark = Image.new("RGBA", (box_w, box_h), (8, 10, 14, 150))
    bg = Image.alpha_composite(bg, dark)

    scale = box_w / raw_img.width
    new_w = box_w
    new_h = int(raw_img.height * scale)

    if new_h <= box_h:
        fg = raw_img.resize((new_w, new_h), Image.LANCZOS)
        bg.alpha_composite(fg, (0, top_offset))
        fade_h = 70
        if top_offset + new_h > fade_h:
            fade = Image.new("RGBA", (box_w, fade_h), (0, 0, 0, 0))
            fd = ImageDraw.Draw(fade)
            for y in range(fade_h):
                fd.line([(0, y), (box_w, y)], fill=(10, 11, 14, int(235 * (y / fade_h))))
            bg.alpha_composite(fade, (0, top_offset + new_h - fade_h))
    else:
        fg = raw_img.resize((new_w, new_h), Image.LANCZOS)
        fg = fg.crop((0, 0, box_w, box_h))
        bg.alpha_composite(fg, (0, 0))

    return bg


def paste_logo(img, width=210, margin_right=45, margin_top=42):
    from PIL import Image
    if not LOGO_PATH.exists():
        return
    logo = Image.open(LOGO_PATH).convert("RGBA")
    h = int(logo.height * width / logo.width)
    logo = logo.resize((width, h), Image.LANCZOS)
    img.alpha_composite(logo, (W - width - margin_right, margin_top))


def draw_pill(img, x, y, text, fill_rgb, text_rgb=(10, 10, 10), size=24, height=46):
    from PIL import ImageDraw
    d = ImageDraw.Draw(img)
    font = load_font("tag", size)
    tw = font.getlength(text)
    skew = 14
    w = int(tw + 44 + skew)
    d.polygon([(x + skew, y), (x + w, y), (x + w - skew, y + height), (x, y + height)], fill=fill_rgb)
    bbox = font.getbbox(text)
    ty = y + (height - (bbox[3] - bbox[1])) / 2 - bbox[1]
    d.text((x + skew + 18, ty), text, font=font, fill=text_rgb)
    return w


def draw_arrows(img, cx, cy, accent):
    from PIL import ImageDraw
    d = ImageDraw.Draw(img)
    for i, a in enumerate((120, 190, 255)):
        yy = cy + i * 28
        d.polygon([(cx - 32, yy), (cx + 32, yy), (cx, yy + 20)], fill=accent + (a,))


def build_base_canvas(card, style, blur_mode=None):
    from PIL import Image, ImageDraw, ImageFilter

    pal = PALETTES[style]
    layout = LAYOUTS[style]
    accent = pal["accent"]
    canvas = Image.new("RGBA", (W, H), (10, 11, 14, 255))
    raw_photo = fetch_raw_photo(card.get("image_url"))

    if layout == "split":
        photo_h = 800
        if raw_photo:
            photo = fit_photo_no_crop(raw_photo, W, photo_h, top_offset=40)
            if blur_mode == "blur_arrows":
                photo = photo.filter(ImageFilter.GaussianBlur(radius=22))
            elif blur_mode == "grid_arrows":
                gd = ImageDraw.Draw(photo)
                for gx in range(0, W, 32):
                    gd.line([(gx, 0), (gx, photo_h)], fill=(10, 12, 16, 150), width=12)
                for gy in range(0, photo_h, 32):
                    gd.line([(0, gy), (W, gy)], fill=(10, 12, 16, 150), width=12)
            canvas.alpha_composite(photo, (0, 0))
            fade = Image.new("RGBA", (W, 160), (0, 0, 0, 0))
            fd = ImageDraw.Draw(fade)
            for y in range(160):
                fd.line([(0, y), (W, y)], fill=(10, 11, 14, int(255 * (y / 160) ** 1.4)))
            canvas.alpha_composite(fade, (0, photo_h - 160))
        d = ImageDraw.Draw(canvas)
        d.line([(65, photo_h - 8), (W - 65, photo_h - 8)], fill=accent + (180,), width=3)

    elif layout == "magazine":
        pad = 44
        photo_w, photo_h = W - pad * 2, 720
        if raw_photo:
            photo = fit_photo_no_crop(raw_photo, photo_w, photo_h, top_offset=20)
            if blur_mode == "blur_arrows":
                photo = photo.filter(ImageFilter.GaussianBlur(radius=22))
            elif blur_mode == "grid_arrows":
                gd = ImageDraw.Draw(photo)
                for gx in range(0, photo_w, 30):
                    gd.line([(gx, 0), (gx, photo_h)], fill=(10, 10, 10, 155), width=11)
            canvas.alpha_composite(photo, (pad, 130))
        d = ImageDraw.Draw(canvas)
        d.rectangle([24, 24, W - 24, H - 24], outline=accent + (190,), width=4)
        d.rectangle([pad - 2, 128, W - pad + 2, 130 + photo_h + 2], outline=accent + (130,), width=2)

    else:
        if raw_photo:
            photo = fit_photo_no_crop(raw_photo, W, H, top_offset=110)
            if blur_mode == "blur_arrows":
                photo = photo.filter(ImageFilter.GaussianBlur(radius=24))
            elif blur_mode == "grid_arrows":
                gd = ImageDraw.Draw(photo)
                for gx in range(0, W, 32):
                    gd.line([(gx, 0), (gx, H)], fill=(8, 10, 14, 155), width=12)
                for gy in range(0, H, 32):
                    gd.line([(0, gy), (W, gy)], fill=(8, 10, 14, 155), width=12)
            canvas.alpha_composite(photo, (0, 0))
        grad = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        gd = ImageDraw.Draw(grad)
        for y in range(H):
            if y < 620:
                a = 20
            else:
                p = (y - 620) / (H - 620)
                a = int(20 + 232 * (p ** 1.2))
            gd.line([(0, y), (W, y)], fill=(8, 9, 12, min(252, a)))
        canvas = Image.alpha_composite(canvas, grad)

    paste_logo(canvas, width=210, margin_right=45, margin_top=42)
    return canvas, pal


def render_slide_1(path, card, style, mode):
    from PIL import ImageDraw
    img, pal = build_base_canvas(card, style, blur_mode=mode)
    accent = pal["accent"]
    d = ImageDraw.Draw(img)

    draw_arrows(img, W // 2, 430, accent)

    left, max_w = 70, W - 140
    h_font, h_lines, h_size = fit_no_cut(card["teaser"].upper(), "head", max_w, 2, 48, 32)
    h_lh = int(h_size * 1.15)

    y = H - 150 - h_lh * len(h_lines) - 70
    draw_pill(img, left, y, random.choice(SWIPE_TEXTS), accent, pal["pill_txt"], size=24, height=46)
    y += 66

    d.rectangle([left, y + 4, left + 8, y + h_lh * len(h_lines) - 4], fill=accent)
    for line in h_lines:
        d.text((left + 24, y), line, font=h_font, fill=(255, 255, 255))
        y += h_lh

    img.convert("RGB").save(path, "JPEG", quality=94)


def render_slide_2(path, card, style):
    from PIL import ImageDraw
    img, pal = build_base_canvas(card, style, blur_mode=None)
    accent = pal["accent"]
    d = ImageDraw.Draw(img)

    left, max_w = 70, W - 140
    if LAYOUTS[style] == "glass":
        d.rounded_rectangle([44, 830, W - 44, H - 44], radius=26, fill=(10, 14, 22, 225), outline=accent + (180,), width=3)
        left, max_w = 78, W - 156

    h_font, h_lines, h_size = fit_no_cut(card["headline"].upper(), "head", max_w, 2, 44, 28)
    h_lh = int(h_size * 1.14)

    b_font, b_lines, b_size = fit_no_cut(card["text"], "body", max_w, 3, 29, 22)
    b_lh = int(b_size * 1.32)

    total_h = 48 + 22 + h_lh * len(h_lines) + 18 + b_lh * len(b_lines) + 24 + 24
    y = H - 68 - total_h

    draw_pill(img, left, y, pal["tag"], accent, pal["pill_txt"], size=23, height=44)
    y += 64

    d.rectangle([left, y + 4, left + 8, y + h_lh * len(h_lines) - 4], fill=accent)
    for line in h_lines:
        d.text((left + 22, y), line, font=h_font, fill=(255, 255, 255))
        y += h_lh
    y += 18

    for line in b_lines:
        d.text((left, y), line, font=b_font, fill=(225, 228, 232))
        y += b_lh
    y += 22

    s_font = load_font("tag", 21)
    d.text((left, y), f"FOOTNOW · {card['source'].upper()}", font=s_font, fill=(150, 155, 165))
    img.convert("RGB").save(path, "JPEG", quality=94)


# =====================================================================
# Видео: поиск (Reddit -> Dailymotion -> YouTube) + монтаж под пост 1080x1920
# =====================================================================
MAX_CLIP_SEC = 45
CLIP_EXTS = (".mp4", ".mkv", ".webm", ".mov")
BAD_WORDS = ("russia", "russian", "rpl", "zenit", "spartak", "cska moscow", "lokomotiv moscow",
             "рпл", "россия", "зенит", "спартак", "цска", "локомотив")
GOOD_WORDS = ("goal", "skill", "dribbl", "nutmeg", "golazo", "volley", "free kick", "free-kick",
              "bicycle", "overhead", "solo", "rabona", "save", "assist", "banger")


def find_ffmpeg():
    path = shutil.which("ffmpeg")
    if path:
        return path
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


NOT_FOOTBALL_STEMS = ("tennis", "basketball", "nba", "nfl", "rugby", "cricket", "hockey", "volleyball",
                      "handball", "formula", "mma", "ufc", "boxing", "wwe", "baseball", "golf", "futsal",
                      "padel", "olympic")
NOT_CLIP_STEMS = ("tactic", "formation", "line-up", "lineup", "line up", "preview", "press conference",
                  "interview", "predict", "analysis", "podcast", "fifa", "efootball", "gameplay",
                  "full match", "fc 24", "fc 25", "fc 26", "pes ", "meme", "quiz", "reaction")
_BAD_RE = re.compile(r"\b(?:" + "|".join(re.escape(w) for w in BAD_WORDS + NOT_FOOTBALL_STEMS + NOT_CLIP_STEMS) + ")")
QUERY_STOP = {"goal", "goals", "vs", "against", "today", "todays", "video", "football", "soccer", "match",
              "highlights", "skill", "skills", "the", "and", "for", "with", "free", "kick", "best", "new",
              "latest", "scores", "scored", "from", "after", "last", "night", "top", "great"}


def norm_text(s):
    import unicodedata
    s = unicodedata.normalize("NFKD", s or "")
    return "".join(ch for ch in s if not unicodedata.combining(ch)).lower()


def title_ok(title):
    """Отсекает не футбол, тактические схемы, игры, интервью и российский контент."""
    return not _BAD_RE.search(norm_text(title))


def query_tokens(q):
    return [w for w in re.findall(r"[a-z0-9]{3,}", norm_text(q)) if w not in QUERY_STOP]


def match_count(title, tokens):
    t = norm_text(title)
    return sum(1 for w in tokens if w in t)


def required_matches(n):
    return 0 if n == 0 else (n if n <= 2 else n - 1)


GOAL_WORDS = ("goal", "golazo", "scores", "scored", "strike", "volley", "free kick", "free-kick", "screamer",
              "stunner", "banger", "bicycle", "overhead", "header", "penalty", "hat-trick", "hat trick", "brace")
SKILL_WORDS = ("skill", "dribbl", "nutmeg", "megs", "rabona", "flick", "trick", "juggl", "elastico",
               "stepover", "step over", "feint", "turn and", "roulette")
THEME_LABELS = {"goal": ["ГОЛ ДНЯ", "ТОП-ГОЛ", "ЭТО ГОЛ!"],
                "skill": ["ДРИБЛИНГ ДНЯ", "ТОП-ДРИБЛИНГ", "ЭТО ТЕХНИКА"]}


def theme_match(title, theme):
    words = GOAL_WORDS if theme == "goal" else SKILL_WORDS
    low = (title or "").lower()
    return bool(re.search(r"\b(?:" + "|".join(re.escape(w) for w in words) + ")", low))


def title_score(title):
    low = (title or "").lower()
    return sum(10 for k in GOOD_WORDS if k in low)


def classify_error(e):
    """Превращает техническую ошибку в понятную причину."""
    m = str(e).lower()
    if "no module named" in m:
        return "не установлен yt-dlp (добавьте строку yt-dlp в requirements.txt и перезапустите)"
    if "impersonat" in m:
        return "yt-dlp нужен пакет curl-cffi: в requirements.txt замените строку yt-dlp на yt-dlp[default,curl-cffi] и перезапустите"
    if "unsupported url scheme" in m or "nosupportinghandlers" in m:
        return "yt-dlp устарел или установлен неполностью: используйте yt-dlp[default,curl-cffi] и перезапустите"
    if "not a bot" in m or "sign in" in m or "login" in m:
        return "сайт просит вход (блокирует IP хостинга)"
    if "403" in m or "forbidden" in m:
        return "доступ закрыт (403)"
    if "429" in m or "too many" in m:
        return "слишком много запросов (429)"
    if "404" in m or "not found" in m or "unavailable" in m or "removed" in m or "deleted" in m:
        return "видео удалено или недоступно"
    if "ffmpeg" in m:
        return "нет ffmpeg для склейки видео и звука"
    return safe_err(e)[:90]


def reddit_candidates(query, diag, theme=None):
    import requests
    from urllib.parse import quote
    if query:
        urls = [f"https://www.reddit.com/r/soccer/search.json?q={quote(query)}&restrict_sr=1&sort=top&t=week&limit=40",
                f"https://old.reddit.com/r/soccer/search.json?q={quote(query)}&restrict_sr=1&sort=top&t=week&limit=40"]
    else:
        urls = ["https://www.reddit.com/r/soccer/top.json?t=day&limit=40",
                "https://old.reddit.com/r/soccer/top/.json?t=day&limit=40",
                "https://www.reddit.com/r/footballhighlights/top.json?t=day&limit=30"]
    out = []
    for url in urls:
        try:
            r = requests.get(url, headers={"User-Agent": "Mozilla/5.0 (compatible; FootNowBot/1.0)"}, timeout=15)
            if not r.ok:
                diag["Reddit"] = f"доступ закрыт ({r.status_code})" if r.status_code in (401, 403) else f"ответ {r.status_code}"
                continue
            for p in r.json().get("data", {}).get("children", []):
                d = p.get("data", {})
                title = d.get("title", "")
                ext = d.get("url_overridden_by_dest") or d.get("url") or ""
                is_vid = d.get("is_video") or any(x in ext for x in ("v.redd.it", "streamable.com", "youtube.com", "youtu.be"))
                if not is_vid or not title_ok(title):
                    continue
                if theme == "skill" and not theme_match(title, "skill"):
                    continue
                bonus = 0
                if theme == "goal":   # заголовки r/soccer про голы: «Team [1] - 0 Team - Игрок 23'»
                    bonus = (15 if re.search(r"\d+\]?\s*[-–]\s*\[?\d+", title) else 0) + \
                            (10 if theme_match(title, "goal") else 0) + (5 if re.search(r"\d+'", title) else 0)
                out.append({"title": title, "src": "Reddit r/soccer",
                            "url": "https://www.reddit.com" + d.get("permalink", ""),
                            "score": title_score(title) + bonus + min(d.get("score", 0) / 500, 20)})
            if out:
                diag.pop("Reddit", None)
                break
        except Exception as e:
            diag["Reddit"] = classify_error(e)
    return out


def dailymotion_candidates(query, diag, theme=None):
    import requests
    if query:
        toks = " ".join(query_tokens(query))
        queries = [query] + ([toks] if toks and toks != query.lower() else [])
    elif theme == "goal":
        queries = ["football goal", "golazo", "best goal football"]
    elif theme == "skill":
        queries = ["football skills", "dribbling football", "football dribble skill"]
    else:
        queries = ["football goal", "football skills", "dribbling football", "golazo"]
    since = int(time.time()) - (168 if query else 72) * 3600
    out, ids = [], set()
    for q in queries:
        try:
            r = requests.get("https://api.dailymotion.com/videos", timeout=15, params={
                "search": q, "sort": "recent", "limit": 25, "created_after": since,
                "fields": "id,title,url,duration,created_time,owner.screenname"})
            if not r.ok:
                diag["Dailymotion"] = f"ответ {r.status_code}"
                continue
            for v in r.json().get("list", []):
                title, dur = v.get("title", ""), v.get("duration") or 0
                if v["id"] in ids or not title_ok(title) or not (5 <= dur <= 120):
                    continue
                if theme and not query and not theme_match(title, theme):
                    continue
                ids.add(v["id"])
                age_h = max(0, (time.time() - (v.get("created_time") or time.time())) / 3600)
                out.append({"title": title, "src": "Dailymotion", "url": v["url"],
                            "created": v.get("created_time"),
                            "score": title_score(title) - dur / 60 - age_h / 24})
        except Exception as e:
            diag["Dailymotion"] = classify_error(e)
    if out:
        diag.pop("Dailymotion", None)
    return out


def youtube_candidates(query, diag, theme=None):
    import yt_dlp
    if query:
        queries = [query + " football"]
    elif theme == "goal":
        queries = ["football best goal"]
    elif theme == "skill":
        queries = ["football best skills dribbling"]
    else:
        queries = ["football best goal", "football best skills dribbling"]
    out = []
    for q in queries:
        try:
            with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "extract_flat": True,
                                   "skip_download": True, "socket_timeout": 15}) as ydl:
                info = ydl.extract_info(f"ytsearch15:{q}", download=False)
            for e in (info or {}).get("entries", []) or []:
                title, dur = e.get("title") or "", e.get("duration")
                url = e.get("url") or e.get("webpage_url")
                if not url or not title_ok(title) or (dur and not (5 <= dur <= 120)):
                    continue
                if theme and not query and not theme_match(title, theme):
                    continue
                out.append({"title": title, "src": "YouTube", "url": url,
                            "score": title_score(title) - (dur or 60) / 60})
        except Exception as e:
            diag["YouTube"] = classify_error(e)
    if out:
        diag.pop("YouTube", None)
    return out


def download_video(url, run_dir):
    """Скачивает ролик через yt-dlp. Возвращает (путь, мета) или (None, {})."""
    import yt_dlp
    from yt_dlp.utils import match_filter_func
    for f in run_dir.glob("raw_clip.*"):
        f.unlink(missing_ok=True)
    ff = find_ffmpeg()
    opts = {
        "outtmpl": str(run_dir / "raw_clip.%(ext)s"),
        "noplaylist": True, "quiet": True, "no_warnings": True,
        "format": "bv*[height<=1080]+ba/b[height<=1080]/b" if ff else "b[ext=mp4]/b",
        "merge_output_format": "mp4",
        "max_filesize": 45 * 1024 * 1024,
        "match_filter": match_filter_func("duration <=? 120"),
        "socket_timeout": 20, "retries": 2,
        "http_headers": {"User-Agent": UA},
    }
    if ff:
        opts["ffmpeg_location"] = ff
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True) or {}
    files = [f for f in run_dir.glob("raw_clip.*")
             if f.suffix.lower() in CLIP_EXTS and f.stat().st_size > 100_000]
    if not files:
        return None, {}
    files.sort(key=lambda f: f.stat().st_size, reverse=True)
    return files[0], {"uploader": info.get("uploader") or info.get("channel") or "",
                      "title": info.get("title") or ""}


def find_video(run_dir, seen, query=None, theme=None):
    """Ищет и скачивает свежее видео. Возвращает (результат или None, причины по источникам)."""
    diag, started = {}, time.time()
    if query and query.startswith(("http://", "https://")):
        domain = re.sub(r"^https?://(www\.)?", "", query).split("/")[0]
        try:
            path, meta = download_video(query, run_dir)
        except Exception as e:
            diag["Ваша ссылка"] = classify_error(e)
            return None, diag
        if path:
            return {"path": path, "title": meta.get("title") or "Футбольный момент", "url": query,
                    "created": None, "source": domain, "uploader": meta.get("uploader", "")}, diag
        diag["Ваша ссылка"] = "не скачалось (файл больше 45 МБ или защита от скачивания)"
        return None, diag
    for name, finder in (("Reddit", reddit_candidates), ("Dailymotion", dailymotion_candidates),
                         ("YouTube", youtube_candidates)):
        if time.time() - started > 240:
            diag.setdefault(name, "пропущен (поиск шёл слишком долго)")
            continue
        try:
            cands = finder(query, diag, theme)
        except Exception as e:
            diag[name] = classify_error(e)
            continue
        cands = [c for c in cands if c["url"] not in seen["videos"]]
        if query and cands:
            toks = query_tokens(query)
            need = required_matches(len(toks))
            if need:
                total = len(cands)
                for c in cands:
                    c["m"] = match_count(c["title"], toks)
                cands = [c for c in cands if c["m"] >= need]
                for c in cands:
                    c["score"] += c["m"] * 100
                if not cands:
                    diag[name] = f"нашлось {total} видео, но ни одно по названию не про «{query}», пропустил"
                    continue
        if not cands:
            diag.setdefault(name, "нет подходящих свежих видео")
            continue
        cands.sort(key=lambda c: c["score"], reverse=True)
        log(f"{name}: кандидатов {len(cands)}")
        for c in cands[:3]:
            try:
                path, meta = download_video(c["url"], run_dir)
            except Exception as e:
                diag[name] = classify_error(e)
                log(f"{name}: не скачалось «{c['title'][:50]}» ({diag[name]})")
                continue
            if path:
                return {"path": path, "title": c["title"], "url": c["url"], "created": c.get("created"),
                        "source": c["src"], "uploader": meta.get("uploader", "")}, diag
            diag[name] = "не скачалось (файл слишком большой или защита от скачивания)"
    return None, diag


def format_diag(diag):
    return "\n".join(f"• {k}: {v}" for k, v in diag.items()) or "• источники не ответили"


def to_english_query(q, model):
    """Для поиска по видео: русский запрос -> короткий английский."""
    if not q or not re.search(r"[а-яА-ЯёЁіїєІЇЄ]", q):
        return q
    try:
        txt = llm_text(
            f"Преврати в короткий английский поисковый запрос по футбольному видео: только фамилии игроков (без имён) и названия клубов латиницей, как их пишут в англоязычных заголовках, плюс слово goal или skill, если оно есть. Без дат, без слов today и vs. Только запрос, 2-5 слов: {q}",
            60).strip().strip('"')
        return txt[:80] or q
    except Exception:
        return q


VIDEO_LABELS = ["МОМЕНТ ДНЯ", "ЭТО НАДО ВИДЕТЬ", "ЖЁСТКИЙ МОМЕНТ", "ТОП-ЭПИЗОД", "ВИРАЛ ДНЯ", "СМОТРИ ДО КОНЦА"]
VIDEO_LOOKS = ["blur", "frame", "fill"]


def load_state():
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_state(st):
    DATA_DIR.mkdir(exist_ok=True)
    STATE_PATH.write_text(json.dumps(st), encoding="utf-8")


def next_video_look(portrait, theme=None):
    """Каждое видео оформляется по-разному: раскладка, цвет акцента и надпись на плашке меняются по кругу."""
    st = load_state()
    v = int(st.get("vidx", 0))
    st["vidx"] = v + 1
    save_state(st)
    look = VIDEO_LOOKS[v % len(VIDEO_LOOKS)]
    if look == "fill" and not portrait:   # "на весь экран" имеет смысл только для вертикальных исходников
        look = "blur" if (v // 3) % 2 == 0 else "frame"
    pal = PALETTES[list(PALETTES)[v % len(PALETTES)]]
    labels = THEME_LABELS.get(theme) or VIDEO_LABELS
    return look, pal, labels[v % len(labels)]


def probe_video(ffmpeg, path):
    """Размер, длительность, fps и наличие звука (через вывод ffmpeg -i)."""
    r = subprocess.run([ffmpeg, "-hide_banner", "-i", str(path)], capture_output=True, text=True, timeout=60)
    t = r.stderr or ""
    info = {"w": 1280, "h": 720, "fps": 30.0, "dur": None, "audio": "Audio:" in t}
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", t)
    if m:
        info["dur"] = int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3])
    m = re.search(r",\s(\d{2,5})x(\d{2,5})[\s,\[]", t)
    if m:
        info["w"], info["h"] = int(m[1]), int(m[2])
    m = re.search(r"(\d+(?:\.\d+)?)\s+fps", t)
    if m:
        info["fps"] = float(m[1])
    m = re.search(r"rotation of (-?\d+(?:\.\d+)?) degrees", t)
    if m and abs(float(m[1])) in (90.0, 270.0):
        info["w"], info["h"] = info["h"], info["w"]
    return info


def _even(n):
    return max(2, int(n) // 2 * 2)


def write_video_text(raw_title, uploader, source, model, theme=None):
    """Редакторский текст для видео: цепляющий заголовок, вопрос к зрителю, хэштеги."""
    try:
        prompt = (
            "Ты редактор футбольного TikTok-канала FOOTNOW. По названию видео сделай подачу на русском.\n"
            f"Название видео: {raw_title}\nКанал-источник: {uploader or source}\n"
            f"Тип момента: {'гол' if theme == 'goal' else 'дриблинг и финты' if theme == 'skill' else 'футбольный момент'}\n\n"
            "Правила:\n"
            "- headline: цепкий заголовок, до 42 символов, без точки и кавычек. Только то, что следует из названия, "
            "ничего не выдумывай (счёт, минуты, суммы).\n"
            "- Имена игроков и клубов пиши по-русски, как их пишут русскоязычные болельщики.\n"
            "- hook: один вопрос зрителю для комментариев, до 60 символов.\n"
            "- tags: 4 хэштега через пробел (русские и английские, по теме видео).\n"
            'Ответ строго JSON: {"headline":"...","hook":"...","tags":"#... #... #... #..."}')
        data = extract_json(llm_text(prompt, 300, json_mode=True))
        headline = str(data["headline"]).replace('"', "").replace("«", "").replace("»", "").strip().rstrip(".")
        if 3 <= len(headline) <= 55:
            return headline, str(data.get("hook", "")).strip()[:90] or "Оцени от 1 до 10 в комментариях 👇", \
                str(data.get("tags", "")).strip()[:120] or "#футбол #гол #footnow"
    except Exception as e:
        log(f"Редактор текста видео не сработал ({safe_err(e)}), использую запасной вариант")
    return translate_video_title(raw_title, model), "Оцени от 1 до 10 в комментариях 👇", "#футбол #гол #skills #footnow"


def _draw_stripes(img, accent):
    from PIL import Image, ImageDraw
    ov = Image.new("RGBA", img.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(ov)
    w, h = img.size
    for c1, c2, a in ((300, 400, 30), (460, 500, 18)):
        d.polygon([(c1, 0), (c2, 0), (0, c2), (0, c1)], fill=accent + (a,))
    for c1, c2, a in ((420, 540, 30), (620, 680, 18)):
        d.polygon([(w - c1, h), (w - c2, h), (w, h - c2), (w, h - c1)], fill=accent + (a,))
    img.alpha_composite(ov)


def make_video_layers(run_dir, look, pal, label, headline, credit, geo):
    """Два прозрачных слоя 1080x1920: статичный (фон, логотип, подпись) и анимированный (плашка с заголовком)."""
    from PIL import Image, ImageDraw
    accent, pill_txt = pal["accent"], pal["pill_txt"]
    static = Image.new("RGBA", (VW, VH), (10, 11, 14, 255) if look == "frame" else (0, 0, 0, 0))
    title = Image.new("RGBA", (VW, VH), (0, 0, 0, 0))

    left, max_w = 65, VW - 65 - 165
    h_font, h_lines, h_size = fit_no_cut(headline.upper(), "head", max_w, 2, 48, 28)
    h_lh = int(h_size * 1.15)
    block_h = 52 + 22 + h_lh * len(h_lines)

    if look == "frame":
        _draw_stripes(static, accent)
        group_h = block_h + 44 + geo["fh"]
        y0 = 330 + max(0, (1230 - group_h) // 2)
        geo["fy"] = y0 + block_h + 44
        by = y0
        sd = ImageDraw.Draw(static)
        fx, fy, fw, fh = geo["fx"], geo["fy"], geo["fw"], geo["fh"]
        sd.rectangle([fx - 8, fy - 8, fx + fw + 7, fy + fh + 7], outline=accent + (255,), width=5)
    else:
        grad_h = 760
        gd = ImageDraw.Draw(static)
        for i in range(grad_h):
            a = int(205 * (i / grad_h) ** 1.5)
            gd.line([(0, VH - grad_h + i), (VW, VH - grad_h + i)], fill=(8, 9, 12, a))
        by = VH - 440 - block_h

    if LOGO_PATH.exists():
        logo = Image.open(LOGO_PATH).convert("RGBA")
        lw = 250
        static.alpha_composite(logo.resize((lw, int(logo.height * lw / logo.width)), Image.LANCZOS),
                               (VW - lw - 55, 170))

    # подпись источника: внизу, мелко, по центру
    c_font = load_font("body", 21)
    credit_txt = f"Видео: {credit}"
    while c_font.getlength(credit_txt) > VW - 200 and len(credit_txt) > 12:
        credit_txt = credit_txt[:-2].rstrip() + "…"
    sd = ImageDraw.Draw(static)
    sd.text(((VW - c_font.getlength(credit_txt)) / 2, VH - 130), credit_txt, font=c_font, fill=(205, 210, 220, 215))

    draw_pill(title, left, by, label, accent, pill_txt, size=26, height=52)
    y = by + 74
    td = ImageDraw.Draw(title)
    td.rectangle([left, y + 4, left + 8, y + h_lh * len(h_lines) - 4], fill=accent)
    for line in h_lines:
        td.text((left + 24, y), line, font=h_font, fill=(255, 255, 255))
        y += h_lh

    sp, tp = run_dir / "layer_static.png", run_dir / "layer_title.png"
    static.save(sp, "PNG")
    title.save(tp, "PNG")
    return sp, tp


def brand_video_for_post(raw_path, run_dir, headline, credit, theme=None):
    """Готовый пост 1080x1920: одна из трёх раскладок, плавное появление, плашка выезжает,
    звук выровнен. Бросает ошибку, если не получилось."""
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise RuntimeError("ffmpeg не найден")
    info = probe_video(ffmpeg, raw_path)
    dur = round(min(info["dur"] or MAX_CLIP_SEC, MAX_CLIP_SEC), 2)
    look, pal, label = next_video_look(portrait=info["h"] > info["w"], theme=theme)
    log(f"Оформление видео: {look}, {pal['tag']}, {info['w']}x{info['h']}, {dur} сек")

    geo = {}
    if look == "frame":
        k = min(960 / info["w"], 1000 / info["h"])
        geo["fw"], geo["fh"] = _even(info["w"] * k), _even(info["h"] * k)
        geo["fx"] = (VW - geo["fw"]) // 2
        geo["fy"] = 0
    static_png, title_png = make_video_layers(run_dir, look, pal, label, headline, credit, geo)

    pre = "[0:v]" + ("fps=30," if info["fps"] > 31 else "")
    sharp = "unsharp=3:3:0.4:3:3:0.0"
    slide = "overlay=x='-W*pow(1-min(t/0.5,1),2)':y=0:shortest=1"
    fades = f"fade=t=in:st=0:d=0.3,fade=t=out:st={max(0.0, dur - 0.4)}:d=0.4,format=yuv420p"
    if look == "blur":
        graph = (f"{pre}split=2[a][b];"
                 "[a]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,"
                 "scale=216:384,boxblur=6:2,scale=1080:1920,eq=brightness=-0.16[bg];"
                 f"[b]scale=1080:1920:force_original_aspect_ratio=decrease:flags=lanczos,{sharp}[fg];"
                 "[bg][fg]overlay=(W-w)/2:(H-h)/2[v1];[v1][1:v]overlay=0:0[v2];"
                 f"[v2][2:v]{slide}[v3];[v3]{fades}[outv]")
    elif look == "fill":
        graph = (f"{pre}scale=1080:1920:force_original_aspect_ratio=increase:flags=lanczos,crop=1080:1920,{sharp}[v1];"
                 f"[v1][1:v]overlay=0:0[v2];[v2][2:v]{slide}[v3];[v3]{fades}[outv]")
    else:  # frame
        graph = (f"{pre}scale={geo['fw']}:{geo['fh']}:flags=lanczos,{sharp}[vid];"
                 f"[1:v][vid]overlay={geo['fx']}:{geo['fy']}:shortest=1[v2];"
                 f"[v2][2:v]{slide}[v3];[v3]{fades}[outv]")

    out_mp4 = run_dir / "footnow_post.mp4"
    for crf, maxrate in (("20", "8M"), ("26", "4M"), ("31", "2500k")):   # дальше пересжатие, если файл тяжелее лимита Telegram
        cmd = [ffmpeg, "-y", "-loglevel", "error", "-t", str(MAX_CLIP_SEC), "-i", str(raw_path),
               "-loop", "1", "-framerate", "30", "-i", str(static_png),
               "-loop", "1", "-framerate", "30", "-i", str(title_png),
               "-filter_complex", graph, "-map", "[outv]"]
        if info["audio"]:
            af = "loudnorm=I=-16:TP=-1.5:LRA=11,afade=t=in:st=0:d=0.2," + f"afade=t=out:st={max(0.0, dur - 0.4)}:d=0.4"
            cmd += ["-map", "0:a:0", "-af", af, "-c:a", "aac", "-b:a", "160k", "-ar", "48000"]
        else:
            cmd += ["-an"]
        cmd += ["-t", str(dur), "-c:v", "libx264", "-preset", "veryfast", "-crf", crf, "-profile:v", "high",
                "-maxrate", maxrate, "-bufsize", "16M", "-threads", "2", "-pix_fmt", "yuv420p",
                "-movflags", "+faststart", str(out_mp4)]
        subprocess.run(cmd, check=True, timeout=900)
        if out_mp4.exists() and out_mp4.stat().st_size < 48 * 1024 * 1024:
            return out_mp4
    raise RuntimeError("готовое видео больше 50 МБ, Telegram его не примет")



# =====================================================================
# Telegram API и обработка команд (/photo, /video, /status)
# =====================================================================
def tg_send_message(text):
    import requests
    chat = os.environ["TELEGRAM_CHAT_ID"]
    r = requests.post(tg_api_url("sendMessage"),
                      data={"chat_id": chat, "text": text[:4000]}, timeout=60)
    r.raise_for_status()


def tg_api_url(method):
    token = os.environ["TELEGRAM_TOKEN"]
    base = os.getenv("TELEGRAM_API_BASE", "https://api.telegram.org").rstrip("/")
    return f"{base}/bot{token}/{method}"


def tg_file_url(file_path):
    token = os.environ["TELEGRAM_TOKEN"]
    base = os.getenv("TELEGRAM_API_BASE", "https://api.telegram.org").rstrip("/")
    return f"{base}/file/bot{token}/{file_path.lstrip('/')}"


def tg_download_video(file_id, file_name, declared_size=None):
    import requests
    import tempfile

    api_base = os.getenv("TELEGRAM_API_BASE", "https://api.telegram.org").rstrip("/")
    local_api = api_base != "https://api.telegram.org"
    cloud_limit = 20 * 1024 * 1024
    if not local_api and declared_size and int(declared_size) > cloud_limit:
        raise RuntimeError("Telegram Bot API ограничивает скачивание 20 МБ. Нужен локальный Bot API на FadeHost.")

    meta_response = requests.get(tg_api_url("getFile"), params={"file_id": file_id}, timeout=30)
    meta_response.raise_for_status()
    meta = meta_response.json()
    if not meta.get("ok"):
        raise RuntimeError(f"Telegram getFile: {meta.get('description', 'ошибка запроса')}")
    file_info = meta.get("result") or {}
    size = int(file_info.get("file_size") or declared_size or 0)
    if not local_api and size > cloud_limit:
        raise RuntimeError("Telegram Bot API ограничивает скачивание 20 МБ. Нужен локальный Bot API на FadeHost.")

    ext = Path(file_name or "video.mp4").suffix.lower()
    if ext not in {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".mpeg", ".mpg"}:
        ext = ".mp4"
    incoming = OUT_ROOT / "incoming"
    incoming.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix="telegram_video_", suffix=ext, dir=incoming)
    os.close(fd)
    destination = Path(temp_name)
    file_path = file_info.get("file_path") or ""
    try:
        if local_api and Path(file_path).is_file():
            shutil.copyfile(file_path, destination)
            return destination
        response = requests.get(tg_file_url(file_path), stream=True, timeout=(30, 300))
        response.raise_for_status()
        downloaded = 0
        with destination.open("wb") as f:
            for chunk in response.iter_content(chunk_size=1024 * 1024):
                if not chunk:
                    continue
                downloaded += len(chunk)
                if not local_api and downloaded > cloud_limit:
                    raise RuntimeError("Telegram Bot API ограничивает скачивание 20 МБ. Нужен локальный Bot API на FadeHost.")
                f.write(chunk)
        if downloaded == 0:
            raise RuntimeError("Telegram вернул пустой видеофайл.")
        return destination
    except Exception:
        destination.unlink(missing_ok=True)
        raise


def tg_send_album(paths, caption):
    import requests
    token, chat = os.environ["TELEGRAM_TOKEN"], os.environ["TELEGRAM_CHAT_ID"]
    media, files = [], {}
    for i, p in enumerate(paths):
        key = f"photo{i}"
        item = {"type": "photo", "media": f"attach://{key}"}
        if i == 0:
            item["caption"] = caption[:1024]
        media.append(item)
        files[key] = open(p, "rb")
    try:
        r = requests.post(tg_api_url("sendMediaGroup"),
                          data={"chat_id": chat, "media": json.dumps(media)},
                          files=files, timeout=120)
        if not r.ok:
            raise RuntimeError(f"Telegram вернул {r.status_code}: {r.text[:300]}")
    finally:
        for f in files.values():
            f.close()


def tg_send_video(path, caption):
    import requests
    token, chat = os.environ["TELEGRAM_TOKEN"], os.environ["TELEGRAM_CHAT_ID"]
    width, height = VW, VH
    try:
        import cut_module
        info = cut_module.probe(path)
        width, height = int(info.get("w") or width), int(info.get("h") or height)
    except Exception:
        pass
    with open(path, "rb") as f:
        r = requests.post(tg_api_url("sendVideo"),
                          data={"chat_id": chat, "caption": caption[:1024], "supports_streaming": "true",
                                "width": width, "height": height},
                          files={"video": f}, timeout=240)
    if not r.ok:
        raise RuntimeError(f"Telegram вернул {r.status_code}: {r.text[:300]}")


def cleanup_old_runs(days=3):
    if not OUT_ROOT.exists():
        return
    cutoff = time.time() - days * 86400
    for d in OUT_ROOT.iterdir():
        if d.is_dir() and d.stat().st_mtime < cutoff:
            shutil.rmtree(d, ignore_errors=True)


def item_from_url(url):
    """Своя новость по ссылке: берём заголовок, описание и картинку со страницы."""
    import requests
    r = requests.get(url, headers={"User-Agent": UA}, timeout=15)
    r.raise_for_status()

    def meta(prop):
        for pat in (rf'<meta[^>]+(?:property|name)=["\']{prop}["\'][^>]+content=["\']([^"\']*)["\']',
                    rf'<meta[^>]+content=["\']([^"\']*)["\'][^>]+(?:property|name)=["\']{prop}["\']'):
            m = re.search(pat, r.text, re.I)
            if m:
                return clean_text(m.group(1))
        return ""

    title = meta("og:title")
    if not title:
        m = re.search(r"<title[^>]*>(.*?)</title>", r.text, re.I | re.S)
        title = clean_text(m.group(1)) if m else ""
    if not title:
        raise ValueError("не нашёл заголовок на странице")
    domain = re.sub(r"^https?://(www\.)?", "", url).split("/")[0]
    return {"source": domain, "title": title, "summary": meta("og:description")[:320],
            "link": url, "published": None, "rss_img": None}


def run_photo_issue(no_send=False, topic=None):
    with TASK_LOCK:
        tz = get_tz()
        now = datetime.now(tz)
        run_dir = OUT_ROOT / now.strftime("%Y%m%d_%H%M%S_photo")
        run_dir.mkdir(parents=True, exist_ok=True)

        model = os.getenv("MODEL", "claude-haiku-5-5")
        max_age = int(os.getenv("MAX_AGE_HOURS", "12"))
        topic = (topic or "").strip()

        seen = load_seen()
        topic_for_ai = None
        if topic.startswith(("http://", "https://")):
            items = [item_from_url(topic)]
        else:
            items = collect_news(seen, 48 if topic else max_age)
            topic_for_ai = topic or None
        if not items:
            if not no_send:
                tg_send_message("FOOTNOW: свежих новостей пока нет.")
            return

        recent = [h["h"] for h in seen["headlines"]][-20:]
        cards = write_cards(items, model, recent, topic_for_ai)
        if not cards:
            if not no_send:
                tg_send_message(f"По теме «{topic}» свежих новостей не нашёл. Попробуйте другое слово, "
                                f"например название клуба или игрока, или пришлите ссылку: /photo https://...")
            return
        c = cards[0]

        style, mode = next_style_and_mode()
        p1 = run_dir / "01_teaser.jpg"
        p2 = run_dir / "02_full.jpg"
        render_slide_1(p1, c, style, mode)
        render_slide_2(p2, c, style)
        log(f"Фото-карусель готова [{style}]: {c['headline']}")

        if not no_send:
            tg_send_album([p1, p2], c["caption"])

        stamp = datetime.now(timezone.utc).isoformat()
        seen["links"][c["link"]] = stamp
        seen["headlines"].append({"t": stamp, "h": c["headline"]})
        save_seen(seen)
        cleanup_old_runs()


def run_video_issue(no_send=False, fallback_to_photo=True, query=None, theme=None):
    diag = {}
    with TASK_LOCK:
        tz = get_tz()
        now = datetime.now(tz)
        run_dir = OUT_ROOT / now.strftime("%Y%m%d_%H%M%S_video")
        run_dir.mkdir(parents=True, exist_ok=True)

        model = os.getenv("MODEL", "claude-haiku-5-5")
        seen = load_seen()
        en_query = to_english_query(query, model) if query else None
        if en_query:
            log(f"Поиск видео по запросу: {en_query}")
        found, diag = find_video(run_dir, seen, en_query, theme)

        if found:
            ru_title, hook, tags = write_video_text(found["title"], found["uploader"], found["source"], model, theme)
            credit = f"{found['uploader']} · {found['source']}" if found["uploader"] else found["source"]
            try:
                final_video = brand_video_for_post(found["path"], run_dir, ru_title, credit, theme)
            except Exception as e:
                log(f"Монтаж не удался ({safe_err(e)}), отправляю оригинал")
                final_video = found["path"]
            caption = (
                f"🔥 {ru_title}\n\n"
                f"{hook}\n"
                f"Больше футбола в нашем ТГ!\n"
                f"Видео: {credit}\n"
                f"{tags} #footnow"
            )
            if not no_send:
                tg_send_video(final_video, caption)
                when = ""
                if found.get("created"):
                    when = " от " + datetime.fromtimestamp(found["created"], tz).strftime("%d.%m %H:%M")
                tg_send_message(f"Нашёл: «{found['title'][:120]}» ({found['source']}{when})\n"
                                f"Проверьте, что это то, что нужно, и права на видео перед публикацией:\n{found['url']}")
            seen["videos"][found["url"]] = datetime.now(timezone.utc).isoformat()
            save_seen(seen)
            cleanup_old_runs()
            log(f"Видео готово и отправлено: {ru_title}")
            return True

    log("Видео не найдено: " + "; ".join(f"{k}: {v}" for k, v in diag.items()))
    if fallback_to_photo:
        log("Делаю фото-карусель вместо видео")
        run_photo_issue(no_send=no_send)
    elif not no_send:
        tg_send_message("FOOTNOW: свежего видео не нашёл. Что пробовал:\n" + format_diag(diag) +
                        "\n\nМожно повторить позже или нажать /photo.")
    return False


def run_safe(kind="photo", no_send=False, arg=None, manual=False):
    try:
        if kind in ("video", "goal", "skill"):
            run_video_issue(no_send=no_send, fallback_to_photo=not manual, query=arg,
                            theme=kind if kind in ("goal", "skill") else None)
        else:
            run_photo_issue(no_send=no_send, topic=arg)
    except Exception as e:
        err = safe_err(e)
        log(f"ОШИБКА: {err}")
        if not no_send:
            try:
                tg_send_message(f"FOOTNOW: выпуск не получился.\n{err}")
            except Exception:
                pass


def run_cut_safe(topic):
    """Сериал по теме: модуль cut_module.py. Серии приходят по одной."""
    if not CUT_LOCK.acquire(blocking=False):
        tg_send_message("⏳ Сериал уже делается. Остановить: /cutstop")
        return
    CUT_CANCEL.clear()
    try:
        import cut_module
        cut_module.run_cut(topic, tg_send_message, tg_send_video,
                           model=os.getenv("CUT_MODEL", "claude-sonnet-5-5"), log=log, cancel=CUT_CANCEL)
    except Exception as e:
        err = safe_err(e)
        log(f"ОШИБКА /cut: {err}")
        try:
            tg_send_message(f"/cut: не получилось.\n{err}")
        except Exception:
            pass
    finally:
        CUT_LOCK.release()


def run_youtube_split_safe(url):
    if not SPLIT_LOCK.acquire(blocking=False):
        tg_send_message("⏳ Уже обрабатываю YouTube-видео. Дождись отправки частей.")
        return
    try:
        import cut_module
        cut_module.cut_youtube_url(url, tg_send_message, tg_send_video, log=log)
    except Exception as e:
        err = safe_err(e)
        log(f"ОШИБКА нарезки YouTube: {err}")
        try:
            tg_send_message(f"⚠️ Не получилось обработать видео.\n{err}")
        except Exception:
            pass
    finally:
        SPLIT_LOCK.release()


def run_uploaded_video_safe(file_id, file_name, file_size):
    if not SPLIT_LOCK.acquire(blocking=False):
        tg_send_message("⏳ Уже обрабатываю видео. Дождись отправки частей.")
        return
    local_path = None
    try:
        tg_send_message("📥 Принял видео. Скачиваю файл и готовлю части…")
        local_path = tg_download_video(file_id, file_name, file_size)
        import cut_module
        cut_module.cut_uploaded_video(local_path, tg_send_message, tg_send_video, log=log)
    except Exception as e:
        err = safe_err(e)
        log(f"ОШИБКА обработки загруженного видео: {err}")
        try:
            tg_send_message(f"⚠️ Не получилось обработать видео: {err}")
        except Exception:
            pass
    finally:
        if local_path:
            Path(local_path).unlink(missing_ok=True)
        SPLIT_LOCK.release()


def start_uploaded_video(file_id, file_name, file_size):
    if SPLIT_LOCK.locked():
        tg_send_message("⏳ Уже обрабатываю видео. Дождись отправки частей.")
        return
    api_base = os.getenv("TELEGRAM_API_BASE", "https://api.telegram.org").rstrip("/")
    if api_base == "https://api.telegram.org" and file_size and int(file_size) > 20 * 1024 * 1024:
        tg_send_message("Файл больше 20 МБ. Для таких роликов нужен локальный Bot API на FadeHost.")
        return
    threading.Thread(
        target=run_uploaded_video_safe,
        args=(file_id, file_name, file_size),
        daemon=True,
    ).start()


def start_youtube_split(url):
    if SPLIT_LOCK.locked():
        tg_send_message("⏳ Уже обрабатываю YouTube-видео. Дождись отправки частей.")
        return
    tg_send_message("🎞 Принял ссылку. Нарежу видео на части по 40–50 секунд и покажу рекламу около 25-й секунды.")
    threading.Thread(target=run_youtube_split_safe, args=(url,), daemon=True).start()


def parse_command(raw):
    """'/photo@bot Реал Мадрид' -> ('/photo', 'Реал Мадрид')"""
    raw = (raw or "").strip()
    if not raw.startswith("/"):
        return None, ""
    head, _, arg = raw.partition(" ")
    return head.split("@")[0].lower(), arg.strip()


DEFAULT_SCHEDULE = "07:30:photo,12:00:photo,14:00:goal,16:10:skill,20:00:photo"
KIND_TEXT = {"photo": "фото-карусель", "goal": "видео: гол", "skill": "видео: дриблинг"}


def parse_schedule(raw):
    """'07:30:photo,14:00:goal' -> [(7, 30, 'photo'), (14, 0, 'goal')]. Виды: photo, goal, skill (video = goal)."""
    slots = []
    for part in (raw or "").replace(" ", "").split(","):
        if not part:
            continue
        bits = part.split(":")
        try:
            h = int(bits[0])
            m = int(bits[1]) if len(bits) > 1 and bits[1] != "" else 0
        except ValueError:
            continue
        kind = (bits[2].lower() if len(bits) > 2 else "photo")
        kind = "goal" if kind == "video" else kind
        if kind not in KIND_TEXT:
            kind = "photo"
        if 0 <= h < 24 and 0 <= m < 60:
            slots.append((h, m, kind))
    return sorted(set(slots)) or parse_schedule(DEFAULT_SCHEDULE)


def get_slots():
    return parse_schedule(os.getenv("SCHEDULE", DEFAULT_SCHEDULE))


def next_slot(now, slots):
    for h, m, kind in slots:
        t = now.replace(hour=h, minute=m, second=0, microsecond=0)
        if t > now:
            return t, kind
    h, m, kind = slots[0]
    return (now + timedelta(days=1)).replace(hour=h, minute=m, second=0, microsecond=0), kind


def schedule_text(slots):
    return "\n".join(f"• {h:02d}:{m:02d} — {KIND_TEXT[k]}" for h, m, k in slots)


def help_text():
    return (
        "✅ FOOTNOW онлайн!\n\n"
        f"📅 Расписание (постов в день: {len(get_slots())}):\n{schedule_text(get_slots())}\n\n"
        "🎮 Команды (в любое время):\n"
        "Просто отправь полный видеофайл — нарежу его на части по 40–50 секунд.\n"
        "Также можно отправить ссылку: /split https://youtu.be/…\n"
        "/photo — фото-пост по главной новости\n"
        "/photo Реал Мадрид — фото-пост на свою тему\n"
        "/photo https://… — фото-пост по вашей ссылке на новость\n"
        "/goal — видео с голом\n"
        "/skill — видео с дриблингом\n"
        "/video — любое свежее видео\n"
        "/video Мбаппе гол — видео по своему запросу\n"
        "/video https://… — оформить под пост видео по вашей ссылке (самый точный способ)\n"
        "/cut Тема — авторский сериал на 8-10 серий с русской озвучкой (стоп: /cutstop)"
    )


def tools_status():
    """Короткая сводка, что установлено: помогает понять, почему не качается видео."""
    parts = []
    try:
        from yt_dlp.version import __version__ as v
        parts.append(f"yt-dlp {v}")
    except Exception:
        parts.append("yt-dlp НЕ установлен")
    try:
        import curl_cffi  # noqa: F401
        parts.append("curl-cffi есть")
    except Exception:
        parts.append("curl-cffi НЕТ")
    parts.append("ffmpeg есть" if find_ffmpeg() else "ffmpeg НЕТ")
    return ", ".join(parts)


def tg_setup_commands():
    import requests
    token = os.environ["TELEGRAM_TOKEN"]
    try:
        requests.post(tg_api_url("deleteWebhook"), timeout=15)
        requests.post(tg_api_url("setMyCommands"), timeout=15, json={"commands": [
            {"command": "photo", "description": "Фото-пост сейчас (можно: /photo тема или ссылка)"},
            {"command": "cut", "description": "Сериал из 8-10 серий по вашей теме"},
            {"command": "cutstop", "description": "Остановить сериал"},
            {"command": "split", "description": "Нарезать видеофайл или ссылку"},
            {"command": "goal", "description": "Видео с голом сейчас"},
            {"command": "skill", "description": "Видео с дриблингом сейчас"},
            {"command": "video", "description": "Видео сейчас (можно: /video запрос или ссылка)"},
            {"command": "status", "description": "Расписание и подсказка"}]})
    except Exception as e:
        log(f"Не удалось настроить меню команд: {safe_err(e)}")


def handle_command(cmd, arg):
    if cmd in ("/start", "/status", "/help"):
        tg_send_message(help_text() + "\n\n🔧 " + tools_status())
        return
    if cmd == "/cutstop":
        if CUT_LOCK.locked():
            CUT_CANCEL.set()
            tg_send_message("⏹ Закончу текущую серию и остановлюсь.")
        else:
            tg_send_message("Сейчас сериал не делается.")
        return
    if cmd == "/cut":
        if not arg:
            tg_send_message("Напишите тему сериала: /cut Тайна заброшенного дома")
            return
        if re.match(r"^https?://(?:(?:www|m|music)\.)?(?:youtube\.com|youtu\.be)/", arg, flags=re.I):
            start_youtube_split(arg)
            return
        if CUT_LOCK.locked():
            tg_send_message("⏳ Сериал уже делается. Остановить: /cutstop")
            return
        tg_send_message(f"🎬 Принял тему «{arg}». Сначала придумаю сериал, потом буду присылать серии по одной.")
        threading.Thread(target=run_cut_safe, args=(arg,), daemon=True).start()
        return
    if cmd == "/split":
        if not arg:
            tg_send_message("Пришли ссылку так: /split https://youtu.be/…")
            return
        start_youtube_split(arg)
        return
    if cmd not in ("/photo", "/video", "/goal", "/skill"):
        return
    if TASK_LOCK.locked():
        tg_send_message("⏳ Я ещё делаю предыдущий выпуск, подождите минуту и повторите.")
        return
    kind = {"/video": "video", "/goal": "goal", "/skill": "skill"}.get(cmd, "photo")
    if kind == "photo":
        tg_send_message(f"⏳ Делаю фото-пост{' по теме «' + arg + '»' if arg and not arg.startswith('http') else ''}...")
    else:
        tg_send_message(f"⏳ Ищу видео{' по запросу «' + arg + '»' if arg else ''} и оформляю под пост (до 2-3 минут)...")
    threading.Thread(target=run_safe, args=(kind, False, arg or None, True), daemon=True).start()


def command_listener():
    import requests
    token = os.environ["TELEGRAM_TOKEN"]
    allowed_chat = str(os.environ["TELEGRAM_CHAT_ID"]).strip()
    tg_setup_commands()
    offset, last_err = 0, ""
    while True:
        try:
            r = requests.get(tg_api_url("getUpdates"),
                             params={"timeout": 30, "offset": offset}, timeout=40)
            if not r.ok:
                msg = f"getUpdates {r.status_code}"
                if r.status_code == 409:
                    msg += " (бот запущен в двух местах одновременно, остановите лишний)"
                if msg != last_err:
                    log(f"Команды: {msg}")
                    last_err = msg
                time.sleep(5)
                continue
            last_err = ""
            for upd in r.json().get("result", []):
                offset = upd["update_id"] + 1
                m = upd.get("message") or {}
                if str(m.get("chat", {}).get("id", "")) != allowed_chat:
                    continue
                media = m.get("video")
                document = m.get("document") or {}
                if media is None and document:
                    doc_name = document.get("file_name") or ""
                    doc_mime = (document.get("mime_type") or "").lower()
                    if doc_mime.startswith("video/") or Path(doc_name).suffix.lower() in {
                        ".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".mpeg", ".mpg"
                    }:
                        media = document
                if media:
                    start_uploaded_video(
                        media.get("file_id"),
                        media.get("file_name") or "video.mp4",
                        media.get("file_size"),
                    )
                    continue
                cmd, arg = parse_command(m.get("text"))
                if cmd:
                    handle_command(cmd, arg)
                else:
                    raw_text = m.get("text") or ""
                    match = re.search(r"https?://(?:(?:www|m|music)\.)?(?:youtube\.com|youtu\.be)/[^\s<>()]+", raw_text, flags=re.I)
                    if match:
                        start_youtube_split(match.group(0).rstrip(".,!?;:)]}"))
        except Exception as e:
            msg = safe_err(e)
            if msg != last_err:
                log(f"Команды: {msg}")
                last_err = msg
            time.sleep(5)


def loop():
    for key in ("TELEGRAM_TOKEN", "TELEGRAM_CHAT_ID"):
        if not os.getenv(key):
            raise RuntimeError(f"Не задана переменная {key}")
    if not (_key("OPENAI_API_KEY") or _key("FAL_KEY")):
        raise RuntimeError("Не задана переменная OPENAI_API_KEY или FAL_KEY")

    slots = get_slots()
    threading.Thread(target=command_listener, daemon=True).start()

    log("FOOTNOW запущен. Расписание: " + ", ".join(f"{h:02d}:{m:02d} {k}" for h, m, k in slots))
    log(f"Инструменты: {tools_status()}")
    try:
        tg_send_message(f"FOOTNOW запущен! Постов в день: {len(slots)}\n{schedule_text(slots)}\n\n"
                        "Команды: /photo, /goal, /skill, /video. Подробности: /status")
    except Exception as e:
        log(f"Telegram ошибка: {safe_err(e)}")

    if os.getenv("RUN_ON_START", "0") == "1":
        run_safe("photo")

    while True:
        tz = get_tz()
        target, kind = next_slot(datetime.now(tz), get_slots())
        log(f"Следующий выпуск: {target.strftime('%d.%m %H:%M')} ({KIND_TEXT[kind]})")
        while True:
            left = (target - datetime.now(tz)).total_seconds()
            if left <= 0:
                break
            time.sleep(min(60, left))
        run_safe(kind)
        time.sleep(5)


def main():
    load_env()
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-send", action="store_true")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--video", action="store_true", help="один видео-выпуск и выход")
    args = ap.parse_args()
    if args.no_send or args.once or args.video:
        run_safe("video" if args.video else "photo", no_send=args.no_send, manual=args.video)
        return 0
    try:
        loop()
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
