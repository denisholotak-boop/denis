#!/usr/bin/env python3
"""
cut_module: вертикальные 9:16 2D-анимированные сериалы для TikTok / Shorts (команда /cut Тема).
"""
import asyncio
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
FONTS_DIR = BASE / "fonts"
DATA_ROOT = Path(os.getenv("CUT_DATA_ROOT", "/data"))
if not DATA_ROOT.is_dir():
    DATA_ROOT = BASE
_ad_from_env = Path(os.getenv("AD_BANNER_PATH", str(DATA_ROOT / "ad_banner.mp4")))
AD_PATH = _ad_from_env if _ad_from_env.is_file() else BASE / "ad_banner.mp4"
WORK_ROOT = DATA_ROOT / "cut_work"

W, H, FPS = 1080, 1920, 30
SCENE_W, SCENE_H = 1080, 960
AD_SPLIT = 30.0
EPISODE_MIN_SECONDS = 40.0
EPISODE_MAX_SECONDS = 50.0
SCENE_MIN_SECONDS = 1.55
AD_W, AD_H = 860, 1360
PAUSE = 0.10
MAX_BYTES = 47 * 1024 * 1024
CTA_SECONDS = 2.6
CTA_TEXT = "Продолжение в профиле."

_log = print


def log(msg):
    try:
        _log(f"[cut] {msg}")
    except Exception:
        pass


def _env(name, default):
    return os.getenv(name, default)


# =====================================================================
# ffmpeg
# =====================================================================
_FF = None


def find_ffmpeg():
    global _FF
    if _FF:
        return _FF
    path = shutil.which("ffmpeg")
    if not path:
        try:
            import imageio_ffmpeg
            path = imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            path = None
    if not path:
        raise RuntimeError("ffmpeg не найден")
    _FF = path
    return path


def run_ff(args, cwd=None, timeout=1500):
    t = _env("FFMPEG_THREADS", "1")
    cmd = [find_ffmpeg(), "-y", "-hide_banner", "-loglevel", "error", "-threads", t,
           "-filter_threads", t, "-filter_complex_threads", t] + [str(a) for a in args]
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError("ffmpeg: " + (r.stderr or "")[-400:].strip())


def probe(path):
    r = subprocess.run([find_ffmpeg(), "-hide_banner", "-i", str(path)], capture_output=True, text=True, timeout=60)
    t = r.stderr or ""
    info = {"dur": None, "audio": "Audio:" in t, "video": "Video:" in t, "w": 1280, "h": 720}
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", t)
    if m:
        info["dur"] = int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3])
    m_wh = re.search(r",\s(\d{2,5})x(\d{2,5})[\s,\[]", t)
    if m_wh:
        info["w"], info["h"] = int(m_wh[1]), int(m_wh[2])
    return info
# =====================================================================
# Claude: сценарий и раскадровка 2D-мультсериала
# =====================================================================
SYSTEM = (
    "Ты сценарист и режиссёр короткого 2D-мультсериала. Создавай цельный сюжет с завязкой, поступками, последствиями и эмоциями. "
    "Каждый кадр — отдельное кинематографичное место действия, а не инфографика, комната в разрезе, карточка, таблица, интерфейс или коллаж. "
    "Визуальный стиль строго рисованный 2D: плоские цветовые заливки, выразительная линия, ограниченные тени и нарисованные фоны. "
    "Запрещены объёмный CGI-рендер, 3D-персонажи, пластиковые лица и вид игрушечной студийной анимации. "
    "Персонажи сохраняют один и тот же внешний вид между кадрами. Не добавляй текст в изображение. "
    "Ответ строго JSON от { до }, без markdown. В строках JSON используй только корректно экранируемые кавычки."
)
def _anthropic_client():
    import anthropic
    os.environ.pop("ANTHROPIC_AUTH_TOKEN", None)
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip().strip('"').strip("'")
    if not key:
        raise RuntimeError("не задан ANTHROPIC_API_KEY в .env")
    return anthropic.Anthropic(api_key=key)


def _parse_json_safe(text):
    text = (text or "").strip()
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.I)
    text = re.sub(r"\s*```$", "", text)
    idx = text.find("{")
    if idx == -1:
        raise ValueError(f"в ответе нет JSON: {text[:180]}")
    text = text[idx:]
    end = text.rfind("}")
    if end != -1:
        text = text[:end + 1]
    # Models occasionally leave a trailing comma before a closing bracket.
    text = re.sub(r",\s*([}\]])", r"\1", text)
    for cand in (text, text + '"}]}', text + '"]}'):
        try:
            return json.loads(cand, strict=False)
        except Exception:
            fixed = re.sub(r'(?<!\\)"(?!(?:\s*[,:\]\}\n\r]|$))', '«', cand)
            try:
                return json.loads(fixed, strict=False)
            except Exception:
                pass
    raise ValueError(f"невалидный JSON: {text[:180]}")


def _llm_text(prompt, max_tokens):
    """Текст от LLM без Claude: сначала OpenAI, затем FAL (any-llm)."""
    errors = []
    if _openai_key():
        try:
            from openai import OpenAI
            client = OpenAI(api_key=_openai_key())
            kwargs = dict(
                model=_env("OPENAI_LLM_MODEL", "gpt-4o-mini"),
                messages=[{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}],
                response_format={"type": "json_object"},
            )
            try:
                resp = client.chat.completions.create(max_tokens=min(max_tokens, 16000), **kwargs)
            except Exception as e:
                if "max_completion_tokens" not in str(e):
                    raise
                resp = client.chat.completions.create(max_completion_tokens=max_tokens, **kwargs)
            choice = resp.choices[0]
            if getattr(choice, "finish_reason", None) == "length":
                raise ValueError("ответ обрезан лимитом токенов")
            return choice.message.content or ""
        except Exception as e:
            if getattr(e, "status_code", None) == 401:
                errors.append("OpenAI не принял ключ (401)")
            else:
                errors.append(f"OpenAI: {str(e)[:140]}")
            log(errors[-1])
    if _fal_key():
        try:
            import fal_client
            res = fal_client.subscribe("fal-ai/any-llm", arguments={
                "model": _env("FAL_LLM_MODEL", "google/gemini-flash-1.5"),
                "system_prompt": SYSTEM,
                "prompt": prompt,
            })
            return (res.get("output") or "")
        except Exception as e:
            errors.append(f"FAL: {str(e)[:140]}")
            log(errors[-1])
    if not errors:
        raise RuntimeError("не задан OPENAI_API_KEY или FAL_KEY в .env")
    raise RuntimeError("; ".join(errors))


def ask_json(prompt, model, max_tokens=6000, tries=3):
    last = None
    current_prompt = prompt
    current_max_tokens = max_tokens
    for attempt in range(tries):
        try:
            raw = _llm_text(current_prompt, current_max_tokens)
            if not raw.strip():
                raise ValueError("пустой ответ от модели")
            return _parse_json_safe(raw)
        except Exception as e:
            err_s = str(e)
            if "401" in err_s:
                raise RuntimeError("OpenAI не принял ключ (ошибка 401), проверьте OPENAI_API_KEY в .env")
            last = e
            log(f"LLM попытка {attempt + 1} не удалась: {err_s[:140]}")
            if "json" in err_s.lower() or "обрезан лимитом токенов" in err_s.lower():
                current_max_tokens = min(max(current_max_tokens + 2000, 5000), 12000)
                current_prompt = (
                    prompt
                    + "\n\nПОВТОРНЫЙ ФОРМАТНЫЙ ЗАПРОС: верни компактный валидный JSON без markdown, "
                    "без лишнего текста и без кавычек внутри значений. Сократи описания и summaries, "
                    "не превышай заданное количество элементов. Проверь закрывающие скобки."
                )
            time.sleep(2)
    raise RuntimeError(f"LLM не вернул корректный ответ: {str(last)[:200]}")


def make_outline(topic, model, max_episodes=None):
    prompt = (
        f"ТЕМА: {topic}\n"
        "Создай последовательный мини-мультсериал на 5-6 серий, каждая 40-50 секунд с рекламой внутри серии после 20-й секунды. "
        "Для каждой серии продумай ясную цель героя, конкретное препятствие, действие с последствиями и эмоциональный поворот; серии продолжают одну историю и не повторяют друг друга. "
        "Придумай самобытный мир и 3-5 разных локаций, где герои физически взаимодействуют с окружением. Персонажи и одежда одинаковы во всех сериях. "
        "Стиль строго 2D: плоская рисованная мультипликация, чёткие контуры, матовые цвета, выразительные силуэты и нарисованные фоны; никаких 3D-портретов или CGI. "
        "Сюжет показывай поступками и реакциями, а не пересказом. Историю рассказывает один герой от первого лица, без прямой речи других персонажей. Верни JSON с title, world_setting, visual_style, cast и episodes. "
        "Для cast укажи hero, char1, char2; у каждого короткие name, role, appearance. Для episodes верни ровно 5 элементов с коротким summary (до 25 слов каждое); держи историю последовательной. Ответ компактный, только нужные поля, без Markdown и без кавычек внутри значений."
    )
    data = ask_json(prompt, model, 5000)
    eps = [e for e in data.get("episodes", []) if isinstance(e, dict) and e.get("summary")]
    if len(eps) < 5:
        raise RuntimeError("Claude придумал меньше 5 серий")
    eps = eps[:6]
    if max_episodes:
        eps = eps[:max_episodes]
    acc = str(data.get("accent", "#F5C518")).strip()
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", acc):
        acc = "#F5C518"
    return {
        "title": str(data.get("title", topic))[:60].replace('"', ""),
        "world_setting": str(data.get("world_setting", topic))[:220],
        "visual_style": "flat 2D hand-drawn cel animation, ink outlines, matte colors, illustrated backgrounds",
        "cast": data.get("cast") or {},
        "accent": acc,
        "episodes": eps,
    }

def make_scenes(topic, outline, idx, recaps, model):
    n = len(outline["episodes"])
    ep = outline["episodes"][idx]
    cast = outline.get("cast") or {}
    plan = "\n".join(f"Серия {i + 1}: {e.get('summary', '')}" for i, e in enumerate(outline["episodes"]))
    last = idx == n - 1
    prompt = (
        f"ТЕМА: {topic}\nМИР: {outline.get('world_setting', topic)}\nСТИЛЬ: строго плоский рисованный 2D, тушевые контуры, матовые заливки, нарисованные фоны; без 3D и CGI.\n"
        f"ПЕРСОНАЖИ И ИХ НЕИЗМЕННАЯ ВНЕШНОСТЬ: {cast}\nПЛАН СЕРИАЛА:\n{plan}\nУЖЕ БЫЛО: {' '.join(recaps) if recaps else 'пока ничего'}\n"
        f"Сделай ровно 20 различных сцен для серии {idx + 1}/{n}: {ep.get('summary', '')}."
        "Пиши режиссёрскую раскадровку связного 2D-мультфильма, не набор иллюстраций. Начни с места и цели героя; в середине усиль препятствие; затем покажи поступок, последствия и эмоциональный крючок следующей серии. "
        "Каждая сцена меняет действие, место или композицию: герой входит, ищет, замечает след, ошибается, помогает, прячется, бежит, чинит, спорит, принимает решение. Не ставь героев неподвижно для портретов. "
        "Меняй локации и планы: общий план места, средний план действия, через плечо, вид глазами героя, деталь важного предмета. Крупных портретов максимум два из двадцати. "
        "Кадр должен быть понятен без текста и точно соответствовать реплике. "
        "Верни строго JSON: {\"scenes\":[{\"lines\":[{\"voice\":\"hero\",\"text\":\"фраза рассказчика от первого лица\"}],"
        "\"location\":\"конкретное место\",\"shot\":\"wide|medium|close-up|POV|over-shoulder\","
        "\"action\":\"видимое действие\",\"emotion\":\"эмоция персонажа\",\"camera\":\"static|pan-left|pan-right|tilt-up|tracking|handheld\","
        "\"visual_fx\":\"rain|snow|dust|sparks|electric|smoke|fire|magic|none\","
        "\"transition\":\"cut|dissolve|flash|glitch|wipe\",\"sfx_query\":\"точный краткий звуковой эффект на английском\"}],"
        "\"recap\":\"краткое продолжение сюжета\"}."
        "Итоговая серия длится 40-50 секунд вместе с рекламной вставкой после 20-й секунды и коротким финалом. "
        "Единственный голос — рассказчик-герой от первого лица. Все 20 фраз говорит только hero; char1 и char2 никогда не произносят реплик. "
        "Пиши от лица Я: герой описывает, что видит, чувствует и делает; остальные персонажи только действуют без прямой речи. Не используй диалоги, кавычки и смену диктора. "
        "В каждой сцене одна естественная законченная фраза рассказчика на 4-7 слов. Суммарно около 90-105 произносимых слов на серию. "
        "Пиши живой разговорный русский: законченные предложения, конкретные слова, личные наблюдения и естественные реакции. Избегай канцелярита, общих фраз, повторов, лозунгов и телеграфных обрывков. "
        "Фраза должна звучать как живая мысль человека в момент опасности или удивления. Не объясняй уже видимое и не пересказывай одну мысль разными словами. "
        "Персонажи должны действовать и реагировать, а конфликт развиваться от кадра к кадру. Чередуй общий план, средний, крупный, POV и через плечо. "
        "Каждый кадр меняет место, действие или крупность. Не повторяй одну позу и один фон. Не используй комнаты в разрезе, карточки, панели, рамки и надписи. "
        "Не делай зум постоянным: выбирай движение камеры только если оно уместно. SFX должен точно соответствовать действию. "
        + ("Двадцатый кадр завершает историю." if last else "Двадцатый кадр заканчивается новым вопросом или опасностью для следующей серии.")
    )
    data = ask_json(prompt, model, 12000)
    scenes = []
    fx_allowed = {"rain", "snow", "dust", "sparks", "electric", "smoke", "fire", "magic", "none"}
    transitions = {"cut", "dissolve", "flash", "glitch", "wipe"}
    cameras = {"static", "pan-left", "pan-right", "tilt-up", "tracking", "handheld"}
    for raw in data.get("scenes", []):
        if not isinstance(raw, dict):
            continue
        lines = []
        for ln in raw.get("lines") or []:
            if isinstance(ln, dict) and str(ln.get("text", "")).strip():
                role = str(ln.get("voice", "hero")).strip().lower()
                # The series has a single first-person narrator. Other characters never speak.
                role = "hero"
                lines.append({"voice": role, "text": str(ln["text"]).strip()})
        if not lines:
            fallback_line = str(raw.get("action", "Я оглядываюсь вокруг.")).strip() or "Я оглядываюсь вокруг."
            lines = [{"voice": "hero", "text": fallback_line}]
        fx = str(raw.get("visual_fx", "none")).strip().lower()
        trans = str(raw.get("transition", "cut")).strip().lower()
        camera = str(raw.get("camera", "static")).strip().lower()
        scenes.append({
            "lines": lines,
            "location": str(raw.get("location", "")).strip()[:100],
            "shot": str(raw.get("shot", "medium")).strip().lower(),
            "action": str(raw.get("action", "")).strip()[:200],
            "emotion": str(raw.get("emotion", "")).strip()[:80],
            "camera": camera if camera in cameras else "static",
            "visual_fx": fx if fx in fx_allowed else "none",
            "transition": trans if trans in transitions else "cut",
            "sfx_query": str(raw.get("sfx_query", "soft cinematic whoosh")).strip()[:80],
        })
    if len(scenes) < 20:
        raise RuntimeError(f"Claude написал {len(scenes)} кадров вместо 20")
    scenes = scenes[:20]
    word_budget = 102 if AD_PATH.exists() else 115
    base_words, extra = divmod(word_budget, len(scenes))
    for si, scene in enumerate(scenes):
        budget = base_words + (1 if si < extra else 0)
        short_lines, remaining = [], budget
        for line in scene["lines"]:
            if remaining <= 0:
                break
            words = line["text"].split()[:remaining]
            if words:
                text = " ".join(words)
                if text[-1:] not in ".!?…":
                    text += "."
                short_lines.append({"voice": line["voice"], "text": text})
                remaining -= len(words)
        scene["lines"] = short_lines or [{"voice": "hero", "text": "Вдалеке что-то резко изменилось."}]
    return scenes, str(data.get("recap", ep.get("summary", "")))[:200]

# =====================================================================
# Шрифты
# =====================================================================
_FONT = {}


def pick_font():
    if "path" in _FONT:
        return _FONT["path"]
    from PIL import ImageFont
    cands = []
    if FONTS_DIR.exists():
        files = sorted(p for p in FONTS_DIR.iterdir() if p.suffix.lower() in (".ttf", ".otf"))
        files = [p for p in files if "italic" not in p.stem.lower()]
        pref = [p for p in files if re.search(r"black|extrabold|heavy|bold", p.stem, re.I)]
        cands += pref + [p for p in files if p not in pref]
    cands += [Path(x) for x in ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
                                "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf")]
    for p in cands:
        if not p.exists():
            continue
        try:
            f = ImageFont.truetype(str(p), 40)
            try:
                f.get_variation_axes()
                static = WORK_ROOT / f"{p.stem}-static.ttf"
                if not static.exists():
                    WORK_ROOT.mkdir(parents=True, exist_ok=True)
                    from fontTools.ttLib import TTFont
                    from fontTools.varLib import instancer
                    inst = instancer.instantiateVariableFont(TTFont(str(p)), {"wght": 800})
                    inst.save(str(static))
                p = static
                f = ImageFont.truetype(str(p), 40)
            except OSError:
                pass
            fam, style = f.getname()
            _FONT["path"], _FONT["family"] = p, (f"{fam} {style}" if style not in ("Regular", "Bold", "Book") else fam)
            return p
        except Exception:
            continue
    raise RuntimeError("не нашёл подходящий шрифт с кириллицей в папке fonts/")


def font(size):
    from PIL import ImageFont
    return ImageFont.truetype(str(pick_font()), size)


def load_font(size, bold=True):
    return font(int(size))


def wrap(text, f, max_w):
    lines, cur = [], ""
    for w in text.split():
        t = (cur + " " + w).strip()
        if f.getlength(t) <= max_w:
            cur = t
        else:
            if cur:
                lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def fit(text, max_w, max_lines, start, minimum):
    size = start
    while True:
        f = font(size)
        lines = wrap(text, f, max_w)
        if (len(lines) <= max_lines and all(f.getlength(l) <= max_w for l in lines)) or size <= minimum:
            if len(lines) > max_lines:
                lines = lines[:max_lines]
                lines[-1] = lines[-1].rstrip(" .,") + "…"
            return f, lines, size
        size -= 2


def hex_rgb(h):
    h = h.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


# =====================================================================
# Генерация полноэкранных кадров 2D-мультфильма через FLUX Schnell
# =====================================================================
def fallback_card(accent, out, prompt=""):
    """Запасной живописный фон 9:16 без карточек и панелей."""
    import math
    from PIL import Image, ImageDraw
    w, h = 720, 1280
    img = Image.new("RGB", (w,h), (16,22,34))
    d = ImageDraw.Draw(img)
    for y in range(h):
        k = y / h
        d.line((0,y,w,y), fill=(int(22+26*k),int(42+24*k),int(66+18*k)))
    q = (prompt or "").lower()
    if any(x in q for x in ("forest", "woods", "лес", "дерев")):
        d.polygon([(0,760),(150,420),(290,760)], fill=(33,76,66)); d.polygon([(300,780),(510,390),(720,780)], fill=(28,64,58))
        for x in range(-20,w+50,95):
            d.rectangle((x,610,x+22,h), fill=(36,48,42)); d.polygon([(x-52,700),(x+12,450),(x+78,700)], fill=(39,92,70))
    elif any(x in q for x in ("city", "street", "город", "улиц", "переул")):
        for i,x in enumerate(range(-10,w,95)):
            top=420+(i%3)*70
            d.rectangle((x,top,x+82,h),fill=(38+i%3*7,46+i%3*5,61+i%3*4))
            for wy in range(top+30,h-20,75):
                for wx in range(x+15,x+72,29): d.rectangle((wx,wy,wx+10,wy+22),fill=(232,182,95))
        d.polygon([(180,h),(320,720),(400,720),(560,h)], fill=(28,31,38))
    elif any(x in q for x in ("sea", "ocean", "берег", "море", "океан")):
        d.ellipse((390,180,560,350),fill=(246,185,123)); d.rectangle((0,660,w,h),fill=(35,89,113))
        for yy in range(700,h,45): d.arc((-90,yy-25,w+100,yy+35),0,180,fill=(100,166,177),width=3)
        d.polygon([(0,760),(160,650),(280,795),(430,635),(720,760),(720,h),(0,h)],fill=(45,62,64))
    elif any(x in q for x in ("interior", "room", "hall", "kitchen", "коридор", "комнат", "кухн", "внутри")):
        d.polygon([(0,180),(w,180),(w,900),(0,900)],fill=(67,67,71)); d.polygon([(0,900),(w,900),(w,h),(0,h)],fill=(49,42,44))
        d.line((80,180,250,900),fill=(107,98,91),width=5); d.line((640,180,470,900),fill=(107,98,91),width=5)
        d.rectangle((460,390,650,850),fill=(33,44,56),outline=(143,118,94),width=10)
    else:
        d.ellipse((455,180,600,325),fill=(245,197,130))
        d.polygon([(0,790),(140,530),(270,790),(440,420),(720,805)],fill=(48,76,73))
        d.polygon([(0,920),(230,700),(420,900),(590,660),(720,830),(720,h),(0,h)],fill=(34,58,57))
    img.save(out, "JPEG", quality=90)

def _anthropic_client():
    import anthropic
    os.environ.pop("ANTHROPIC_AUTH_TOKEN", None)
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip().strip('"').strip("'")
    if not key:
        raise RuntimeError("не задан ANTHROPIC_API_KEY в .env")
    return anthropic.Anthropic(api_key=key)


def _parse_json_safe(text):
    text = (text or "").strip()
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.I)
    text = re.sub(r"\s*```$", "", text)
    idx = text.find("{")
    if idx == -1:
        raise ValueError(f"в ответе нет JSON: {text[:180]}")
    text = text[idx:]
    end = text.rfind("}")
    if end != -1:
        text = text[:end + 1]
    for cand in (text, text + '"}]}', text + '"]}'):
        try:
            return json.loads(cand, strict=False)
        except Exception:
            fixed = re.sub(r'(?<!\\)"(?!(?:\s*[,:\]\}\n\r]|$))', '«', cand)
            try:
                return json.loads(fixed, strict=False)
            except Exception:
                pass
    raise ValueError(f"невалидный JSON: {text[:180]}")


def _draw_flat_person(d, cx, cy, scale, body_col, hair_col, is_female=False, badge_num=None,
                      bob=0.0, wave=0.0, talking=False, t_sec=0.0):
    """Плоский 2D-человечек в стиле Fallout Shelter: голова, комбинезон, руки, бейдж."""
    import math
    s = scale
    cy = cy + bob
    skin, dark = (240, 200, 160), (28, 30, 36)

    def box(x1, y1, x2, y2):
        return [cx + x1 * s, cy + y1 * s, cx + x2 * s, cy + y2 * s]

    # ноги
    d.rounded_rectangle(box(-24, 42, -4, 90), radius=int(6 * s), fill=(48, 54, 68), outline=dark, width=2)
    d.rounded_rectangle(box(4, 42, 24, 90), radius=int(6 * s), fill=(48, 54, 68), outline=dark, width=2)
    d.rounded_rectangle(box(-28, 82, -2, 94), radius=int(5 * s), fill=dark)
    d.rounded_rectangle(box(2, 82, 28, 94), radius=int(5 * s), fill=dark)
    # левая рука (опущена)
    d.rounded_rectangle(box(-46, -30, -30, 28), radius=int(8 * s), fill=body_col, outline=dark, width=2)
    d.ellipse(box(-47, 24, -29, 42), fill=skin, outline=dark, width=2)
    # правая рука (машет, если wave > 0)
    ang = -0.25 - wave * (0.9 + 0.35 * math.sin(t_sec * 9.0)) if wave else 0.1
    sx, sy = cx + 38 * s, cy - 26 * s
    ex, ey = sx + math.sin(-ang) * 58 * s, sy + math.cos(ang) * 58 * s
    d.line([(sx, sy), (ex, ey)], fill=body_col, width=max(4, int(16 * s)))
    d.ellipse([ex - 9 * s, ey - 9 * s, ex + 9 * s, ey + 9 * s], fill=skin, outline=dark, width=2)
    # торс
    d.rounded_rectangle(box(-34, -36, 34, 52), radius=int(14 * s), fill=body_col, outline=dark, width=3)
    d.rectangle(box(-34, 28, 34, 34), fill=(235, 200, 70))
    if is_female:
        d.polygon([(cx - 34 * s, cy + 40 * s), (cx + 34 * s, cy + 40 * s),
                   (cx + 44 * s, cy + 56 * s), (cx - 44 * s, cy + 56 * s)], fill=body_col, outline=dark)
    # бейдж с номером
    if badge_num is not None:
        bx, by, r = cx - 16 * s, cy - 8 * s, 13 * s
        d.ellipse([bx - r, by - r, bx + r, by + r], fill=(245, 245, 235), outline=dark, width=2)
        fb = font(max(12, int(18 * s)))
        tw = d.textlength(str(badge_num), font=fb)
        d.text((bx - tw / 2, by - 10 * s), str(badge_num), font=fb, fill=dark)
    # шея и голова
    d.rectangle(box(-8, -46, 8, -34), fill=skin)
    d.ellipse(box(-30, -92, 30, -34), fill=skin, outline=dark, width=3)
    # волосы
    if is_female:
        d.pieslice(box(-33, -98, 33, -42), 180, 360, fill=hair_col)
        d.rounded_rectangle(box(-34, -78, -22, -30), radius=int(6 * s), fill=hair_col)
        d.rounded_rectangle(box(22, -78, 34, -30), radius=int(6 * s), fill=hair_col)
    else:
        d.pieslice(box(-32, -98, 32, -46), 180, 360, fill=hair_col)
    # глаза (моргание)
    blink = (int(t_sec * 10) % 37) == 0
    for ex_ in (-11, 11):
        if blink:
            d.line([cx + (ex_ - 5) * s, cy - 62 * s, cx + (ex_ + 5) * s, cy - 62 * s], fill=dark, width=2)
        else:
            d.ellipse(box(ex_ - 4, -67, ex_ + 4, -57), fill=dark)
    # рот
    if talking:
        mh = (3 + 5 * abs(math.sin(t_sec * 14.0))) * s
        d.ellipse([cx - 8 * s, cy - 48 * s, cx + 8 * s, cy - 48 * s + mh * 2], fill=(120, 40, 45), outline=dark)
    else:
        d.arc(box(-8, -54, 8, -42), 20, 160, fill=dark, width=2)


def render_animated_scene(sc, outline, accent, dur, line_spans, out_mp4, art_path):
    """Анимирует полноэкранный рисованный 2D кадр без интерфейсов и карточек."""
    import math
    import subprocess
    from PIL import Image, ImageDraw

    W, H, anim_fps = 1080, 1920, 24
    total_frames = max(1, int(math.ceil(dur * anim_fps)))
    source = Image.open(art_path).convert("RGB")
    # Оставляем запас по краям для небольшого горизонтального или вертикального движения камеры.
    source = source.resize((1140, 2028), Image.LANCZOS)
    camera = sc.get("camera", "static")
    fx = sc.get("visual_fx", "none")
    transition = sc.get("transition", "cut")
    cmd = [
        find_ffmpeg(), "-y", "-loglevel", "error", "-f", "rawvideo", "-vcodec", "rawvideo",
        "-s", f"{W}x{H}", "-pix_fmt", "rgb24", "-r", str(anim_fps), "-i", "-",
        "-threads", "1", "-r", str(FPS), "-c:v", "libx264", "-preset", "ultrafast",
        "-crf", "19", "-pix_fmt", "yuv420p", str(out_mp4)
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        for fi in range(total_frames):
            t = fi / anim_fps
            p = fi / max(1, total_frames - 1)
            max_x, max_y = source.width - W, source.height - H
            if camera == "pan-left":
                ox, oy = int(max_x * p), max_y // 2
            elif camera == "pan-right":
                ox, oy = int(max_x * (1-p)), max_y // 2
            elif camera == "tilt-up":
                ox, oy = max_x // 2, int(max_y * (1-p))
            elif camera == "tracking":
                ox, oy = int(max_x * (0.25 + 0.5*p)), max_y // 2
            elif camera == "handheld":
                ox = max_x // 2 + int(math.sin(t*23)*4)
                oy = max_y // 2 + int(math.cos(t*19)*4)
            else:
                ox, oy = max_x // 2, max_y // 2
            frame = source.crop((ox, oy, ox+W, oy+H)).copy()
            layer = Image.new("RGBA", (W,H), (0,0,0,0))
            d = ImageDraw.Draw(layer)
            if fx == "rain":
                for k in range(95):
                    x = (k*137 + int(t*430)) % W
                    y = (k*83 + int(t*780)) % H
                    d.line((x,y,x-10,y+30), fill=(190,220,255,100), width=2)
            elif fx == "snow":
                for k in range(55):
                    x = int((k*193 + math.sin(t*2+k)*20) % W)
                    y = int((k*127 + t*(65+k%5)*5) % H)
                    r = 2 + k%3
                    d.ellipse((x-r,y-r,x+r,y+r), fill=(245,250,255,185))
            elif fx in ("dust", "smoke"):
                for k in range(28):
                    x = int((k*173 + math.sin(t+k)*22) % W)
                    y = int((k*97 - t*(35+k%4)*4) % H)
                    r = 5 + k%8
                    col = (190,175,150,90) if fx == "dust" else (70,72,82,95)
                    d.ellipse((x-r,y-r,x+r,y+r), fill=col)
            elif fx == "sparks":
                for k in range(45):
                    x = int((k*137 + t*(100+k%6*16)) % W)
                    y = int((k*79 + t*(180+k%5*22)) % H)
                    d.line((x,y,x-5,y+14), fill=(255,205,90,235), width=2+k%2)
            elif fx == "electric":
                for k in range(4):
                    x0 = 80 + k*290 + int(math.sin(t*20+k)*50)
                    pts = [(x0, 150 + k*90)]
                    pts += [(x0 + int(math.sin(t*30+j*3+k)*45), 150+k*90+j*95) for j in range(1,9)]
                    d.line(pts, fill=(130,225,255,220), width=5)
            elif fx == "fire":
                for k in range(24):
                    x = int((k*103 + math.sin(t*7+k)*18) % W)
                    y = H - int((k*57 + t*260) % 430)
                    r = 8 + k%12
                    d.ellipse((x-r,y-r,x+r,y+r), fill=(255,120+k%3*30,28,105))
            elif fx == "magic":
                for k in range(40):
                    x = int((k*149 + math.sin(t*2+k)*26) % W)
                    y = int((k*89 + math.cos(t*2+k)*24) % H)
                    d.ellipse((x-3,y-3,x+3,y+3), fill=(205,175,255,220))
            if fi < 2 and transition == "flash":
                d.rectangle((0,0,W,H), fill=(255,245,225,115-fi*50))
            elif fi < 4 and transition == "glitch":
                for y in range(0,H,70):
                    if (y//70+fi)%2 == 0:
                        d.rectangle((0,y,W,y+8), fill=(100,220,255,85))
            elif fi < 4 and transition == "wipe":
                d.rectangle((0,0,int(W*(fi+1)/4),H), fill=(*accent,95))
            frame = Image.alpha_composite(frame.convert("RGBA"), layer).convert("RGB")
            proc.stdin.write(frame.tobytes())
    finally:
        if proc.stdin:
            proc.stdin.close()
        proc.stdin = None
        _, err = proc.communicate(timeout=300)
        if proc.returncode != 0:
            raise RuntimeError(f"рендер 2D-кадра: {(err or b'').decode('utf-8','ignore')[-250:]}")
    log(f"кинокадр отрендерен: {sc.get('location','место')} / {sc.get('shot','medium')}")

def gen_image(prompt, char_desc, style, seed, accent, out):
    """Создаёт отдельный полноэкранный кадр через FLUX Schnell и кэширует его."""
    from pathlib import Path
    try:
        if not _fal_key():
            fallback_card(accent, out, prompt)
            return False
        import fal_client
        import requests
        full_prompt = (
            "STRICT 2D CARTOON CEL, hand-drawn animation frame, flat graphic shapes, visible ink outlines, "
            "matte limited color palette, hand-painted 2D background, simple expressive drawn faces, "
            "stylized 2D anatomy, clear silhouette and readable action. Portrait 9:16 composition, "
            "one continuous illustrated environment filling the whole frame. Character appearance: " + char_desc + ". "
            "Scene and visible action: " + prompt + ". "
            "The result must look drawn on paper and colored as a 2D animation cel. "
            "FORBIDDEN: 3D, CGI, Blender render, Pixar-like render, photorealistic skin, volumetric 3D lighting, "
            "plastic materials, glossy toy faces, sculpted 3D portrait, photorealism, panels, cards, borders, "
            "infographic, UI, lettering, captions, watermark."
        )
        result = fal_client.subscribe("fal-ai/flux/schnell", arguments={
            "prompt": full_prompt,
            "image_size": {"width": 1024, "height": 1792},
            "num_inference_steps": 4,
            "seed": int(seed) % 2147483647,
            "output_format": "jpeg",
        })
        images = result.get("images") or []
        if not images or not images[0].get("url"):
            raise RuntimeError("FLUX не вернул изображение")
        response = requests.get(images[0]["url"], timeout=90)
        response.raise_for_status()
        Path(out).write_bytes(response.content)
        if Path(out).stat().st_size < 10000:
            raise RuntimeError("FLUX вернул пустой кадр")
        return True
    except Exception as e:
        log(f"FLUX кадр не получен, использую локальный фон: {str(e)[:120]}")
        fallback_card(accent, out, prompt)
        return False

def _openai_key():
    return _env("OPENAI_API_KEY", "").strip().strip('"').strip("'")


# Голоса, которые текущий OpenAI endpoint уже отклонил в этом запуске.
_OPENAI_REJECTED_VOICES = set()


def _fal_key():
    return _env("FAL_KEY", "").strip().strip('"').strip("'")










def render_scene_clip(img, motion_prompt, dur, idx, out, wd):
    """Вертикальный кадр 9:16 (1080x1920): крупная квадратная 2D-сцена (1080x960) по центру + размытый фон."""
    raw_anim = Path(wd) / f"anim_{idx}.mp4"
    use_i2v = (idx % 3 == 0)


    if use_i2v and animate_scene_fal(img, motion_prompt, raw_anim):
        info = probe(raw_anim)
        vdur = info["dur"] or 5.0
        ratio = dur / max(0.5, vdur)
        if ratio <= 2.6:
            graph = (
                f"[0:v]setpts={ratio:.4f}*PTS,fps={FPS},split=2[bg_in][fg_in];"
                "[bg_in]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,"
                "scale=180:320,boxblur=6:2,scale=1080:1920,eq=brightness=-0.24[bg];"
                f"[fg_in]scale={SCENE_W}:{SCENE_H}:force_original_aspect_ratio=increase,"
                f"crop={SCENE_W}:{SCENE_H},unsharp=5:5:0.7:5:5:0.0,setsar=1[fg];"
                "[bg][fg]overlay=0:(H-h)/2,format=yuv420p,setsar=1[v]"
            )
            run_ff(["-i", raw_anim, "-filter_complex", graph, "-map", "[v]", "-an", "-t", f"{dur:.3f}",
                    "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18", "-pix_fmt", "yuv420p", out])
            raw_anim.unlink(missing_ok=True)
            return
        raw_anim.unlink(missing_ok=True)

    graph = (
        "[0:v]split=2[bg_in][fg_in];"
        "[bg_in]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,"
        "scale=180:320,boxblur=6:2,scale=1080:1920,eq=brightness=-0.24[bg];"
        "[fg_in]scale=1200:1066:flags=lanczos,setsar=1[fg];"
        "[bg][fg]overlay=0:(H-h)/2,format=yuv420p,setsar=1[v]"
    )
    run_ff([
        "-loop", "1", "-framerate", FPS, "-t", f"{dur:.3f}", "-i", img,
        "-filter_complex", graph, "-map", "[v]", "-an", "-t", f"{dur:.3f}", "-r", FPS,
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18", "-pix_fmt", "yuv420p", out
    ])


# =====================================================================
# Озвучка: MiniMax через FAL — основной голос; OpenAI и Edge — запасные.
# =====================================================================
def _synth_openai(text, out_mp3, role="hero", emotion=""):
    from openai import OpenAI
    key = _openai_key()
    if not key:
        raise RuntimeError("нет OPENAI_API_KEY")
    client = OpenAI(api_key=key)
    role_voices = {"hero": "fable", "char1": "marin", "char2": "alloy"}
    voice = role_voices.get(role, "fable")
    model = _env("OPENAI_TTS_MODEL", "gpt-4o-mini-tts")
    speed = float(_env("OPENAI_SPEED", "1.02"))
    kwargs = {"model": model, "voice": voice, "input": text, "speed": speed}
    if "gpt-4o" in model:
        style = {"hero": "Живой мужской голос рассказчика, тёплый и выразительный, с естественной разговорной интонацией.", "char1": "Живой женский голос, тёплый и выразительный, без нарочитого дикторского тона.", "char2": "Живой мужской голос с более лёгким тембром и непринуждённой разговорной подачей."}.get(role, "Живая естественная разговорная подача.")
        kwargs["instructions"] = (
            "Говори только по-русски, с естественным русским произношением и русской интонацией; "
            "без английского акцента, английской мелодики речи и английской артикуляции. "
            "Сохраняй правильные русские ударения. Играй реплику как живой актёр в коротком мультфильме: "
            "меняй темп и мелодику между фразами, делай естественные дыхательные паузы, не выравнивай "
            "каждое слово по громкости и длительности. Не читай как диктор, не скандируй и не переигрывай. "
            + style + (f" Эмоция момента: {emotion}." if emotion else "")
        )
    voice_key = (model, voice)
    legacy_voice = {"cedar": "fable", "marin": "nova"}.get(voice)
    using_legacy = bool(legacy_voice and voice_key in _OPENAI_REJECTED_VOICES)
    if using_legacy:
        kwargs["voice"] = legacy_voice
    try:
        with client.audio.speech.with_streaming_response.create(**kwargs) as resp:
            resp.stream_to_file(str(out_mp3))
    except Exception as exc:
        # Older API gateways may still expose only the original voice enum.
        # Keep Cedar/Marin as the preferred voices, but retry compatibly if
        # that endpoint explicitly rejects them.
        error_text = str(exc).lower()
        if using_legacy or not legacy_voice or not any(x in error_text for x in ("enum", "invalid value", "unsupported", "400")):
            raise
        _OPENAI_REJECTED_VOICES.add(voice_key)
        log(f"OpenAI TTS: {voice} недоступен на этом API, пробую совместимый голос {legacy_voice}")
        kwargs["voice"] = legacy_voice
        with client.audio.speech.with_streaming_response.create(**kwargs) as resp:
            resp.stream_to_file(str(out_mp3))


async def _tts(text, out_mp3):
    import edge_tts
    voice = _env("CUT_VOICE", "ru-RU-DmitryNeural")
    rate, pitch = _env("CUT_RATE", "+4%"), _env("CUT_PITCH", "-2Hz")
    proxy = _env("TTS_PROXY", "").strip() or None
    try:
        comm = edge_tts.Communicate(text, voice, rate=rate, pitch=pitch, boundary="WordBoundary", proxy=proxy)
    except TypeError:
        comm = edge_tts.Communicate(text, voice, rate=rate, pitch=pitch, proxy=proxy)
    marks = []
    with open(out_mp3, "wb") as f:
        async for ch in comm.stream():
            if ch["type"] == "audio":
                f.write(ch["data"])
            elif ch["type"] in ("WordBoundary", "SentenceBoundary"):
                marks.append((ch["offset"] / 1e7, (ch["offset"] + ch["duration"]) / 1e7, ch["text"]))
    return marks


def _synth_gtts(text, out_mp3):
    from gtts import gTTS
    raw = str(out_mp3) + ".raw.mp3"
    gTTS(text=text, lang="ru").save(raw)
    run_ff(["-i", raw, "-filter:a", "atempo=1.0", "-vn", out_mp3])
    Path(raw).unlink(missing_ok=True)


FAL_CAST_PROFILES = {
    "hero":  {"voice_id": "Friendly_Person", "speed": 1.0, "pitch": 0},
    "char1": {"voice_id": "Wise_Woman",      "speed": 1.0, "pitch": 2},
    "char2": {"voice_id": "Deep_Voice_Man",  "speed": 1.0, "pitch": -2},
}


def _fal_emotion(value):
    value = (value or "").lower()
    groups = {
        "fearful": ("страх", "испуг", "тревог", "опас", "паник", "fear", "nerv"),
        "sad": ("груст", "печал", "одиноч", "потер", "sad", "sorrow"),
        "angry": ("злост", "гнев", "ярост", "сердит", "angry", "furious"),
        "surprised": ("удив", "шок", "невероят", "surpris", "shock"),
        "happy": ("радост", "счаст", "облегч", "восторг", "happy", "joy", "relief"),
        "disgusted": ("отвращ", "брезг", "disgust"),
    }
    for emotion, clues in groups.items():
        if any(clue in value for clue in clues):
            return emotion
    return "neutral"

EDGE_CAST_VOICES = {
    "hero": ("ru-RU-DmitryNeural", "+0%", "+0Hz"),
    "char1": ("ru-RU-SvetlanaNeural", "+0%", "+0Hz"),
    "char2": ("ru-RU-DmitryNeural", "-1%", "-2Hz"),
}


async def _tts(text, out_mp3, role="hero"):
    import edge_tts
    v_name, rate, pitch = EDGE_CAST_VOICES.get(role, EDGE_CAST_VOICES["hero"])
    proxy = _env("TTS_PROXY", "").strip() or None
    try:
        comm = edge_tts.Communicate(text, v_name, rate=rate, pitch=pitch, boundary="WordBoundary", proxy=proxy)
    except TypeError:
        comm = edge_tts.Communicate(text, v_name, rate=rate, pitch=pitch, proxy=proxy)
    marks = []
    with open(out_mp3, "wb") as f:
        async for ch in comm.stream():
            if ch["type"] == "audio":
                f.write(ch["data"])
            elif ch["type"] in ("WordBoundary", "SentenceBoundary"):
                marks.append((ch["offset"] / 1e7, (ch["offset"] + ch["duration"]) / 1e7, ch["text"]))
    return marks


def synth(text, out_mp3, role="hero", emotion=""):
    import requests
    # Возвращаем выбранную ранее озвучку FAL/MiniMax в основной приоритет.
    if _fal_key():
        prof = FAL_CAST_PROFILES.get(role, FAL_CAST_PROFILES["hero"])
        try:
            import fal_client
            res = fal_client.subscribe("fal-ai/minimax/speech-02-turbo", arguments={
                "text": text, "language_boost": "Russian",
                "voice_setting": {
                    "voice_id": prof["voice_id"], "speed": prof["speed"], "pitch": prof["pitch"],
                    "vol": 1.0, "emotion": _fal_emotion(emotion),
                },
                "audio_setting": {"sample_rate": 44100, "bitrate": 128000, "format": "mp3", "channel": 1},
            })
            r = requests.get(res["audio"]["url"], timeout=60)
            r.raise_for_status()
            Path(out_mp3).write_bytes(r.content)
            if Path(out_mp3).exists() and Path(out_mp3).stat().st_size > 1000:
                log(f"голос озвучен: {role} (MiniMax/FAL, основной)")
                return []
            raise RuntimeError("FAL вернул пустой аудиофайл")
        except Exception as e:
            log(f"MiniMax/FAL TTS ({role}) ошибка, включаю запасной голос: {str(e)[:100]}")
    # При недоступности FAL пробуем OpenAI, затем Edge и gTTS.
    if _openai_key():
        try:
            _synth_openai(text, out_mp3, role=role, emotion=emotion)
            if Path(out_mp3).exists() and Path(out_mp3).stat().st_size > 1000:
                log(f"голос озвучен: {role} (OpenAI TTS)")
                return []
        except Exception as e:
            log(f"OpenAI TTS ({role}) ошибка: {str(e)[:100]}")
    for _ in range(2):
        try:
            marks = asyncio.run(_tts(text, out_mp3, role=role))
            if Path(out_mp3).exists() and Path(out_mp3).stat().st_size > 1000:
                return marks
        except Exception as e:
            log(f"Edge TTS ({role}) ошибка: {str(e)[:80]}")
            time.sleep(1)
    _synth_gtts(text, out_mp3)
    return []

def words_from_marks(marks, text, dur):
    words = []
    for s, e, txt in marks:
        ws = txt.split()
        for i, w in enumerate(ws):
            step = (e - s) / len(ws)
            words.append((s + i * step, s + (i + 1) * step, w))
    if not words:
        ws = text.split()
        weights = []
        for w in ws:
            wt = max(2, len(re.sub(r"[^\wа-яА-ЯёЁ]", "", w)))
            if w[-1:] in ".!?…":
                wt += 5
            elif w[-1:] in ",;:—-":
                wt += 2.5
            weights.append(wt)
        tot_w = sum(weights) or 1
        cur = 0.0
        for w, wt in zip(ws, weights):
            step = dur * (wt / tot_w)
            words.append((cur, cur + step, w))
            cur += step
    return words


def make_phrases(words, offset):
    groups, cur = [], []
    for w in words:
        cur.append(w)
        text = " ".join(x[2] for x in cur)
        end = w[2][-1:] in ".!?…"
        soft = w[2][-1:] in ",;:—-"
        if len(cur) >= 3 or len(text) >= 22 or end or (soft and len(cur) >= 2):
            groups.append([(offset + x[0], offset + x[1], x[2]) for x in cur])
            cur = []
    if cur:
        groups.append([(offset + x[0], offset + x[1], x[2]) for x in cur])
    return groups
# =====================================================================
#Плавные стыки сцен, верхний титр, финальная карточка и субтитры
# =====================================================================
def concat_scenes_fast(clips, durs, out_mp4, wd):
    """Склеивает сцены с короткими плавными затуханиями на стыках."""
    if len(clips) == 1:
        shutil.copy(clips[0], out_mp4)
        return sum(durs)
    # Плавные стыки без изменения длительности сохраняют синхронность речи и субтитров.
    fade = min(0.067, max(0.05, min(durs) / 30))
    args = []
    for clip in clips:
        args += ["-i", str(Path(clip).resolve())]
    graph = []
    for i, dur in enumerate(durs):
        st = max(0.0, dur - fade)
        graph.append(f"[{i}:v]setpts=PTS-STARTPTS,fade=t=in:st=0:d={fade:.3f},fade=t=out:st={st:.3f}:d={fade:.3f}[v{i}]")
    graph.append("".join(f"[v{i}]" for i in range(len(clips))) + f"concat=n={len(clips)}:v=1:a=0[outv]")
    run_ff(args + ["-filter_complex", ";".join(graph), "-map", "[outv]", "-r", str(FPS),
                   "-c:v", "libx264", "-preset", "ultrafast", "-crf", "20", "-pix_fmt", "yuv420p", out_mp4], cwd=wd)
    return sum(durs)

def render_hud(title, part, total, accent, out):
    """Заглушка без титров поверх кадров: заголовки не закрывают иллюстрации."""
    from PIL import Image
    Image.new("RGBA", (W,H), (0,0,0,0)).save(out, "PNG")

def render_outro_card(title, part, total, accent, last, out):
    """Без рекламной карточки: история остаётся полноэкранным мультфильмом до последнего кадра."""
    from PIL import Image
    Image.new("RGBA", (W,H), (0,0,0,0)).save(out, "PNG")

def ass_time(t):
    t = max(0.0, t)
    return f"{int(t // 3600)}:{int(t % 3600 // 60):02d}:{t % 60:05.2f}"


def write_ass(path, word_groups, accent_hex, family):
    r, g, b = hex_rgb(accent_hex)
    acc_ass = f"&H00{b:02X}{g:02X}{r:02X}"
    white_ass = "&H00FFFFFF"

    head = (
        "[Script Info]\nScriptType: v4.00+\nPlayResX: 1080\nPlayResY: 1920\nWrapStyle: 2\nScaledBorderAndShadow: yes\n\n"
        "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Sub,{family},64,{white_ass},&H000000FF,&H00000000,&H80000000,1,0,0,0,100,100,0,0,1,6,2,2,60,60,360,1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )

    def esc(t):
        return t.replace("{", "(").replace("}", ")").replace("\n", " ")

    lines = []
    pop = r"{\fscx88\fscy88\t(0,80,\fscx100\fscy100)}"

    for grp in word_groups:
        for wi, (ws, we, _) in enumerate(grp):
            if we <= ws:
                continue
            parts = []
            for j, (_, _, wtxt) in enumerate(grp):
                clean_w = esc(wtxt.upper())
                if j == wi:
                    parts.append(rf"{{\c{acc_ass}&}}{clean_w}{{\c{white_ass}&}}")
                else:
                    parts.append(clean_w)
            prefix = pop if wi == 0 else ""
            lines.append(f"Dialogue: 0,{ass_time(ws)},{ass_time(we)},Sub,,0,0,0,,{prefix}{' '.join(parts)}")

    Path(path).write_text(head + "\n".join(lines) + "\n", encoding="utf-8")


def choose_split(word_groups, total):
    if not word_groups or total < 20.0:
        return None
    # Never start the ad before 20 seconds. Prefer a phrase boundary after 20s.
    ends = [g[-1][1] for g in word_groups if g and g[-1][1] >= 20.0]
    return round(min(ends), 2) if ends else 20.0
def assemble_episode(wd, base, narr, word_groups, total, title, part, n, accent_hex, outro_wav, outro_dur, has_ad, out_name):
    wd = Path(wd)
    pick_font()
    fam = _FONT["family"]
    fonts_local = wd / "fonts_local"
    fonts_local.mkdir(exist_ok=True)
    shutil.copy(_FONT["path"], fonts_local / Path(_FONT["path"]).name)

    accent_rgb = hex_rgb(accent_hex)
    last = part == n
    render_hud(title, part, n, accent_rgb, wd / "hud.png")
    render_outro_card(title, part, n, accent_rgb, last, wd / "outro.png")

    ts = choose_split(word_groups, total) if has_ad else None
    adur = 0.0
    ad_w_real, ad_h_real = AD_W, AD_H
    if ts:
        info = probe(AD_PATH)
        adur = round(min(info["dur"] or 7.0, 10.0), 2)
        if not info["video"]:
            ts = None
        else:
            sc = min(AD_W / max(1, info["w"]), AD_H / max(1, info["h"]))
            ad_w_real = max(2, int(info["w"] * sc) // 2 * 2)
            ad_h_real = max(2, int(info["h"] * sc) // 2 * 2)

    body_total = total + (adur if ts else 0.0)
    final_total = body_total + outro_dur

    shifted = []
    for grp in word_groups:
        new_grp = []
        for s, e, t in grp:
            if ts and s >= ts - 0.01:
                new_grp.append((s + adur, e + adur, t))
            else:
                new_grp.append((s, e, t))
        shifted.append(new_grp)

    write_ass(wd / "subs.ass", shifted, accent_hex, fam)
    subs = "subtitles=subs.ass:fontsdir=fonts_local"

    amb_filter = (
        f"anoisesrc=d={final_total:.3f}:c=brown:r=44100:a=0.00001,"
        "lowpass=f=120,aformat=channel_layouts=stereo[amb];"
    )

    out_mp4 = wd / out_name
    for crf, maxrate in (("21", "5M"), ("26", "3M"), ("31", "1800k")):
        if ts:
            real_dur = probe(base)["dur"] or total
            safe_ts = min(ts, max(1.0, real_dur * 0.5))
            run_ff(["-ss", f"{safe_ts:.3f}", "-i", base, "-frames:v", "1", "frozen.png"], cwd=wd)
            if not (wd / "frozen.png").exists():
                run_ff(["-i", base, "-frames:v", "1", "frozen.png"], cwd=wd)
            run_ff(["-sseof", "-0.2", "-i", base, "-frames:v", "1", "end_frame.png"], cwd=wd)
            if not (wd / "end_frame.png").exists():
                shutil.copy(wd / "frozen.png", wd / "end_frame.png")

            ad_audio = probe(AD_PATH)["audio"]
            a2 = (f"[2:a]atrim=0:{adur},asetpts=PTS-STARTPTS,aresample=44100,volume=1.25,apad=whole_dur={adur},"
                  "aformat=channel_layouts=stereo[a2];" if ad_audio else
                  f"anullsrc=channel_layout=stereo:sample_rate=44100,atrim=0:{adur},asetpts=PTS-STARTPTS[a2];")
            fade_out_st = max(0.0, adur - 0.25)
            graph = (
                "[0:v]split=2[v0a][v0b];"
                f"[v0a]trim=0:{ts:.3f},setpts=PTS-STARTPTS,setsar=1[va];"
                f"[v0b]trim=start={ts:.3f},setpts=PTS-STARTPTS,setsar=1[vb];"
                "[3:v]scale=1080:1920,gblur=sigma=5,eq=brightness=-0.12,format=yuv420p,setsar=1[fz];"
                f"[2:v]scale={ad_w_real}:{ad_h_real}:flags=lanczos,"
                f"setsar=1,fps={FPS},format=yuva420p,"
                "colorkey=0x000000:0.18:0.12,"
                f"fade=t=in:st=0:d=0.25:alpha=1,fade=t=out:st={fade_out_st:.3f}:d=0.25:alpha=1[adv];"
                "[fz][adv]overlay=(W-w)/2:240:shortest=1,format=yuv420p,setsar=1[vad];"
                "[va][vad][vb]concat=n=3:v=1:a=0[vc];"
                f"[vc][4:v]overlay=0:0:shortest=1,{subs},format=yuv420p,setsar=1[vbody];"
                "[5:v]scale=1080:1920,gblur=sigma=6,format=yuv420p,setsar=1[ebg];"
                "[ebg][6:v]overlay=0:0:shortest=1,format=yuv420p,setsar=1[voutro];"
                "[vbody][voutro]concat=n=2:v=1:a=0[outv];"
                "[1:a]asplit=2[n1][n2];"
                f"[n1]atrim=0:{ts:.3f},asetpts=PTS-STARTPTS,aresample=44100,aformat=channel_layouts=stereo[a1];"
                + a2 +
                f"[n2]atrim=start={ts:.3f},asetpts=PTS-STARTPTS,aresample=44100,aformat=channel_layouts=stereo[a3];"
                "[7:a]aresample=44100,aformat=channel_layouts=stereo[a4];"
                "[a1][a2][a3][a4]concat=n=4:v=0:a=1[voice];"
                + amb_filter +
                "[voice]dynaudnorm=f=150:g=8:p=0.95[vnorm];[vnorm][amb]amix=inputs=2:duration=first:dropout_transition=2,alimiter=limit=0.93[outa]"
            )
            args = ["-i", base, "-i", narr, "-i", AD_PATH,
                    "-loop", "1", "-framerate", FPS, "-t", f"{adur}", "-i", "frozen.png",
                    "-loop", "1", "-framerate", FPS, "-i", "hud.png",
                    "-loop", "1", "-framerate", FPS, "-t", f"{outro_dur:.3f}", "-i", "end_frame.png",
                    "-loop", "1", "-framerate", FPS, "-t", f"{outro_dur:.3f}", "-i", "outro.png",
                    "-i", outro_wav]
        else:
            run_ff(["-sseof", "-0.2", "-i", base, "-frames:v", "1", "end_frame.png"], cwd=wd)
            graph = (
                f"[0:v][2:v]overlay=0:0:shortest=1,{subs},format=yuv420p,setsar=1[vbody];"
                "[3:v]scale=1080:1920,gblur=sigma=6,format=yuv420p,setsar=1[ebg];"
                "[ebg][4:v]overlay=0:0:shortest=1,format=yuv420p,setsar=1[voutro];"
                "[vbody][voutro]concat=n=2:v=1:a=0[outv];"
                "[1:a]aresample=44100,aformat=channel_layouts=stereo[a1];"
                "[5:a]aresample=44100,aformat=channel_layouts=stereo[a2];"
                "[a1][a2]concat=n=2:v=0:a=1[voice];"
                + amb_filter +
                "[voice]dynaudnorm=f=150:g=8:p=0.95[vnorm];[vnorm][amb]amix=inputs=2:duration=first:dropout_transition=2,alimiter=limit=0.93[outa]"
            )
            args = ["-i", base, "-i", narr, "-loop", "1", "-framerate", FPS, "-i", "hud.png",
                    "-loop", "1", "-framerate", FPS, "-t", f"{outro_dur:.3f}", "-i", "end_frame.png",
                    "-loop", "1", "-framerate", FPS, "-t", f"{outro_dur:.3f}", "-i", "outro.png",
                    "-i", outro_wav]

        run_ff(args + ["-filter_complex", graph, "-map", "[outv]", "-map", "[outa]", "-t", f"{final_total:.3f}",
                       "-threads", "1", "-r", str(FPS), "-c:v", "libx264", "-preset", "ultrafast",
                       "-x264-params", "rc-lookahead=10:ref=1:bframes=0", "-crf", crf,
                       "-maxrate", maxrate, "-bufsize", "2M", "-pix_fmt", "yuv420p",
                       "-c:a", "aac", "-b:a", "160k", "-ar", "44100", "-movflags", "+faststart", out_name],
               cwd=wd, timeout=2400)
        if out_mp4.exists() and out_mp4.stat().st_size < MAX_BYTES:
            return out_mp4, final_total
    raise RuntimeError("серия получилась тяжелее 48 МБ, Telegram её не примет")

SFX_CACHE = DATA_ROOT / "sfx_cache"
_SFX_ARCHIVE_COOLDOWN_UNTIL = 0.0
_SFX_ARCHIVE_WARNED = False


def _fetch_real_sfx(query):
    """Сам находит и скачивает настоящий живой звук (MP3/WAV) по смыслу сцены без ключей и трат."""
    global _SFX_ARCHIVE_COOLDOWN_UNTIL, _SFX_ARCHIVE_WARNED
    import hashlib
    import requests
    SFX_CACHE.mkdir(parents=True, exist_ok=True)
    clean_q = re.sub(r"[^a-zA-Z0-9 ]+", " ", (query or "cinematic impact")).strip()[:50] or "cinematic impact"
    key = hashlib.md5(clean_q.lower().encode("utf-8")).hexdigest()[:10]
    cached = SFX_CACHE / f"{key}.mp3"
    if cached.exists() and cached.stat().st_size > 2000:
        return cached
    if time.monotonic() < _SFX_ARCHIVE_COOLDOWN_UNTIL:
        return None

    try:
        search_url = "https://" + "archive.org/advancedsearch.php"
        params = {
            "q": f'({clean_q}) AND mediatype:audio',
            "fl[]": "identifier",
            "rows": 3,
            "page": 1,
            "output": "json",
        }
        r = requests.get(search_url, params=params, timeout=(2.5, 4))
        docs = r.json().get("response", {}).get("docs", []) if r.ok else []
        for doc in docs[:2]:
            ident = doc.get("identifier")
            if not ident:
                continue
            meta_url = "https://" + f"archive.org/metadata/{ident}/files"
            files = requests.get(meta_url, timeout=(2.5, 4)).json().get("result", [])
            for f in files:
                name = str(f.get("name", ""))
                sz = int(f.get("size") or 0)
                if name.lower().endswith((".mp3", ".ogg", ".wav")) and 5_000 < sz < 1_500_000:
                    dl_url = "https://" + f"archive.org/download/{ident}/{name}"
                    audio_data = requests.get(dl_url, timeout=(2.5, 5))
                    if audio_data.ok and len(audio_data.content) > 5000:
                        raw_f = SFX_CACHE / f"{key}_raw{Path(name).suffix}"
                        raw_f.write_bytes(audio_data.content)
                        run_ff(["-i", raw_f, "-t", "1.8", "-ar", "44100", "-ac", "2", cached])
                        raw_f.unlink(missing_ok=True)
                        if cached.exists() and cached.stat().st_size > 2000:
                            log(f"живой звук найден ({clean_q})")
                            return cached
    except Exception as e:
        _SFX_ARCHIVE_COOLDOWN_UNTIL = time.monotonic() + 600
        if not _SFX_ARCHIVE_WARNED:
            log(f"Archive.org не отвечает; на 10 минут использую локальные звуковые эффекты ({str(e)[:80]})")
            _SFX_ARCHIVE_WARNED = True
    return None


def make_scene_sfx(dur, sfx_query, out_wav):
    """Подбирает живой шум или синтезирует короткий эффект под тип действия."""
    query = (sfx_query or "").lower()
    real_sfx = _fetch_real_sfx(sfx_query)
    if real_sfx and real_sfx.exists():
        run_ff(["-i", real_sfx, "-af",
                f"atrim=0:1.8,afade=t=out:st=1.35:d=0.45,volume=0.52,aresample=44100,apad=whole_dur={dur:.3f}",
                "-t", f"{dur:.3f}", "-ar", "44100", "-ac", "2", out_wav])
        return
    fx_dur = min(max(0.25, dur), 0.8)
    if any(x in query for x in ("alarm", "beep", "warning", "electric", "spark")):
        freq, noise_filter, tone_filter = 880, "highpass=f=700,lowpass=f=5200,", "tremolo=f=5:d=0.8,"
    elif any(x in query for x in ("water", "wave", "rain", "sea", "ocean")):
        freq, noise_filter, tone_filter = 115, "lowpass=f=1500,", "tremolo=f=0.7:d=0.7,"
    elif any(x in query for x in ("wind", "whoosh", "sweep", "rush")):
        freq, noise_filter, tone_filter = 190, "highpass=f=120,lowpass=f=1800,", "tremolo=f=2:d=0.8,"
    elif any(x in query for x in ("step", "foot", "knock", "impact", "hit", "thud", "door")):
        fx_dur = min(max(0.25, dur), 0.48)
        freq, noise_filter, tone_filter = 58, "lowpass=f=950,", ""
    else:
        freq, noise_filter, tone_filter = 260, "lowpass=f=2200,", "tremolo=f=1.4:d=0.8,"
    run_ff([
        "-f", "lavfi", "-i", f"sine=frequency={freq}:duration={fx_dur:.3f}:sample_rate=44100",
        "-f", "lavfi", "-i", f"anoisesrc=color=pink:duration={fx_dur:.3f}:sample_rate=44100:amplitude=0.13",
        "-filter_complex",
        f"[0:a]afade=t=in:st=0:d=0.015,afade=t=out:st=0.08:d={max(0.08,fx_dur-0.08):.3f},{tone_filter}volume=0.58[t];"
        f"[1:a]{noise_filter}afade=t=in:st=0:d=0.02,afade=t=out:st=0.03:d={max(0.08,fx_dur-0.03):.3f},volume=0.62[n];"
        f"[t][n]amix=inputs=2:normalize=0,apad=whole_dur={dur:.3f},atrim=0:{dur:.3f}[out]",
        "-map", "[out]", "-ar", "44100", "-ac", "2", out_wav
    ])

def build_episode(topic, outline, idx, scenes, wd, send_text_progress=None):
    import hashlib
    topic_hash = hashlib.md5(("cartoon_v6:" + topic).encode("utf-8")).hexdigest()[:10]
    cache_dir = DATA_ROOT / "cut_cache" / topic_hash / f"ep{idx + 1}"
    cache_dir.mkdir(parents=True, exist_ok=True)

    wd = Path(wd)
    wd.mkdir(parents=True, exist_ok=True)
    accent = hex_rgb(outline["accent"])
    n = len(outline["episodes"])
    wavs, clips, durs, word_groups = [], [], [], []
    real_images = 0
    t0 = 0.0
    ad_seconds = min((probe(AD_PATH)["dur"] or 7.0), 10.0) if AD_PATH.exists() else 0.0
    # Preserve a 40 s minimum even if the ad itself is unusually short.
    scene_min_seconds = max(SCENE_MIN_SECONDS, (EPISODE_MIN_SECONDS - ad_seconds - 2.0) / max(1, len(scenes)))

    for si, sc in enumerate(scenes):
        lines = sc.get("lines") or [{"voice": "hero", "text": sc.get("narration", "")}]
        line_wavs, line_spans, all_words = [], [], []
        cur = 0.0
        for li, ln in enumerate(lines):
            voice = ln.get("voice", "hero")
            mp3 = cache_dir / f"s{si}_l{li}_v8.mp3"
            if mp3.exists() and mp3.stat().st_size > 1000:
                marks = []
            else:
                marks = synth(ln["text"], mp3, role=voice, emotion=sc.get("emotion", ""))
            ldur = (probe(mp3)["dur"] or 2.0) + 0.05
            lw = wd / f"s{si}_l{li}.wav"
            run_ff(["-i", mp3, "-af", f"highpass=f=75,lowpass=f=14000,acompressor=threshold=-18dB:ratio=2.0:attack=18:release=160:makeup=1.2,loudnorm=I=-16:TP=-1.5:LRA=11,aresample=44100,apad=whole_dur={ldur:.3f}",
                    "-t", f"{ldur:.3f}", "-ac", 2, "-ar", 44100, lw])
            line_wavs.append(lw)
            line_spans.append((cur, cur + ldur, voice))
            for ws, we, wt in words_from_marks(marks, ln["text"], ldur):
                all_words.append((cur + ws, cur + we, wt))
            cur += ldur

        adur = cur
        dur = max(scene_min_seconds, adur + 0.12)
        word_groups += make_phrases(all_words, t0)

        # склейка реплик сцены
        if len(line_wavs) == 1:
            speech = line_wavs[0]
        else:
            lst = wd / f"s{si}_lines.txt"
            lst.write_text("\n".join(f"file '{w.name}'" for w in line_wavs) + "\n", encoding="utf-8")
            speech = wd / f"s{si}_speech.wav"
            run_ff(["-f", "concat", "-safe", "0", "-i", lst.name, "-c", "copy", speech.name], cwd=wd)

        # звуковой эффект сцены + озвучка
        sfx = wd / f"s{si}_sfx.wav"
        make_scene_sfx(dur, str(sc.get("sfx_query", "cinematic whoosh")) + " " + str(sc.get("visual_fx", "impact")), sfx)
        wav = wd / f"s{si}.wav"
        run_ff(["-i", speech, "-i", sfx, "-filter_complex",
                f"[0:a]apad=whole_dur={dur:.3f},volume=1.0[v];[1:a]volume=0.18[sfx];[v][sfx]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.93[a]",
                "-map", "[a]", "-t", f"{dur:.3f}", "-ac", 2, "-ar", 44100, wav])
        wavs.append(wav)
        for f in line_wavs + [sfx]:
            Path(f).unlink(missing_ok=True)

        art_path = cache_dir / f"s{si}_art_v6.jpg"
        art_flag = cache_dir / f"s{si}_art_v6.ai"
        cast = outline.get("cast") or {}
        cast_desc = "; ".join(
            f"{role} {info.get('name','')}: {info.get('appearance','')}"
            for role, info in cast.items() if isinstance(info, dict)
        )
        art_prompt = (
            f"Location: {sc.get('location','a vivid story location')}. "
            f"Shot: {sc.get('shot','medium')}. Action: {sc.get('action','the characters react to the moment')}. "
            f"Emotion: {sc.get('emotion','dramatic')}. Keep recurring cast recognizable: {cast_desc}."
        )
        if art_path.exists() and art_flag.exists():
            real_images += 1
        else:
            scene_seed = int(hashlib.md5(f"{topic_hash}:{idx}:{si}:art-v6".encode("utf-8")).hexdigest()[:8], 16)
            if gen_image(art_prompt, cast_desc, outline.get("visual_style", "cinematic hand-painted 2D animation"), scene_seed, accent, art_path):
                art_flag.write_text("flux", encoding="utf-8")
                real_images += 1
        clip = cache_dir / f"s{si}_v6.mp4"
        if not (clip.exists() and (probe(clip)["dur"] or 0) > 0.5):
            clip.unlink(missing_ok=True)
            render_animated_scene(sc, outline, accent, dur, line_spans, clip, art_path)
        else:
            log(f"кинокадр {si + 1} взят из кэша")
        clips.append(clip)
        durs.append(dur)
        t0 += dur

    total_v = concat_scenes_fast(clips, durs, "base.mp4", wd)

    if len(wavs) == 1:
        shutil.copy(wavs[0], wd / "narr.wav")
    else:
        wlst = wd / "wav_list.txt"
        wlst.write_text("\n".join(f"file '{w.name}'" for w in wavs) + "\n", encoding="utf-8")
        run_ff(["-f", "concat", "-safe", "0", "-i", wlst.name, "-c", "copy", "narr.wav"], cwd=wd)

    for w in wavs:
        w.unlink(missing_ok=True)

    last = idx == n - 1
    outro_phrase = "Я наконец понял, что делать." if last else "Но я ещё не знал, что дальше."
    outro_mp3, outro_v, outro_sfx, outro_wav = wd / "outro.mp3", wd / "outro_v.wav", wd / "outro_sfx.wav", wd / "outro.wav"
    synth(outro_phrase, outro_mp3, role="hero")
    odur = (probe(outro_mp3)["dur"] or 2.8) + 0.45
    run_ff(["-i", outro_mp3, "-af", f"highpass=f=75,lowpass=f=14000,acompressor=threshold=-18dB:ratio=2.0:attack=18:release=160:makeup=1.2,loudnorm=I=-16:TP=-1.5:LRA=11,aresample=44100,apad=whole_dur={odur:.3f}",
            "-t", f"{odur:.3f}", "-ac", 2, "-ar", 44100, outro_v])
    make_scene_sfx(odur, "cinematic bass boom", outro_sfx)
    run_ff(["-i", outro_v, "-i", outro_sfx, "-filter_complex",
            "[1:a]volume=0.14[sfx];[0:a][sfx]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.93[a]",
            "-map", "[a]", "-t", f"{odur:.3f}", "-ac", 2, "-ar", 44100, outro_wav])
    for f in (outro_mp3, outro_v, outro_sfx):
        f.unlink(missing_ok=True)

    video, total = assemble_episode(
        wd, wd / "base.mp4", wd / "narr.wav", word_groups, total_v,
        outline["title"], idx + 1, n, outline["accent"], outro_wav, odur, AD_PATH.exists(), f"episode_{idx + 1}.mp4"
    )
    if total < EPISODE_MIN_SECONDS or total > EPISODE_MAX_SECONDS:
        Path(video).unlink(missing_ok=True)
        raise RuntimeError(f"Длительность серии {total:.1f} сек вне лимита 40–50 секунд; видео не отправлено.")
    return video, total, real_images, len(scenes)



# =====================================================================
# Нарезка видео по YouTube-ссылке с рекламной плашкой
# =====================================================================
def render_profile_cta(width, height, out_path):
    """Рисует отдельную финальную карточку, поэтому она не закрывает исходный кадр."""
    from PIL import Image, ImageDraw, ImageFont

    img = Image.new("RGB", (width, height), (12, 18, 29))
    draw = ImageDraw.Draw(img)
    for y in range(height):
        t = y / max(1, height - 1)
        color = (int(12 + 9*t), int(18 + 14*t), int(29 + 19*t))
        draw.line((0, y, width, y), fill=color)

    scale = min(width, height)
    accent = (245, 197, 24)
    margin_x = int(width * 0.08)
    panel_h = int(height * 0.43)
    panel_y = (height - panel_h) // 2
    draw.rounded_rectangle(
        (margin_x, panel_y, width-margin_x, panel_y+panel_h),
        radius=max(18, int(scale*0.035)), fill=(23, 32, 47), outline=(61, 77, 96), width=max(2, scale//500)
    )
    bar_w = max(8, int(width*0.018))
    draw.rounded_rectangle(
        (margin_x, panel_y+int(panel_h*0.2), margin_x+bar_w, panel_y+int(panel_h*0.8)),
        radius=bar_w//2, fill=accent
    )

    font_path = None
    for candidate in (
        BASE / "fonts" / "Montserrat-ExtraBold.ttf",
        BASE / "Montserrat-ExtraBold.ttf",
        Path("C:/Windows/Fonts/arialbd.ttf"),
        Path("C:/Windows/Fonts/Arial.ttf"),
    ):
        if candidate.is_file():
            font_path = candidate
            break
    size = max(24, int(min(width*0.075, height*0.14)))
    lines = ("ПРОДОЛЖЕНИЕ", "В ПРОФИЛЕ")
    while size > 20:
        try:
            fnt = ImageFont.truetype(str(font_path), size) if font_path else ImageFont.load_default(size=size)
        except TypeError:
            fnt = ImageFont.load_default()
        widths = [draw.textbbox((0, 0), line, font=fnt, stroke_width=max(1, size//32))[2] for line in lines]
        if max(widths) <= width - 2*margin_x - bar_w - int(scale*0.12):
            break
        size -= 2
    gap = int(size * 0.3)
    heights = [draw.textbbox((0, 0), line, font=fnt, stroke_width=max(1, size//32))[3] for line in lines]
    y = panel_y + (panel_h - sum(heights) - gap) // 2
    text_x = margin_x + bar_w + int(scale*0.06)
    for line, line_h in zip(lines, heights):
        draw.text((text_x, y), line, font=fnt, fill=(250, 250, 248),
                  stroke_width=max(1, size//32), stroke_fill=(8, 12, 20))
        y += line_h + gap
    img.save(out_path, "PNG")
    return Path(out_path)


def profile_cta_voice(log=print):
    """Однажды озвучивает финальную фразу голосом MiniMax через FAL и кэширует MP3."""
    import hashlib
    import requests

    cache = DATA_ROOT / "cut_cache"
    cache.mkdir(parents=True, exist_ok=True)
    voice_path = cache / ("profile_cta_fal_" + hashlib.md5(CTA_TEXT.encode("utf-8")).hexdigest()[:8] + ".mp3")
    if voice_path.is_file() and voice_path.stat().st_size > 1000:
        return voice_path
    if not _fal_key():
        log("FAL_KEY не задан: текстовая финальная карточка будет без озвучки")
        return None
    try:
        import fal_client
        result = fal_client.subscribe("fal-ai/minimax/speech-02-turbo", arguments={
            "text": CTA_TEXT,
            "language_boost": "Russian",
            "voice_setting": {
                "voice_id": FAL_CAST_PROFILES["hero"]["voice_id"],
                "speed": 1.0, "pitch": 0, "vol": 1.0, "emotion": "neutral",
            },
        })
        response = requests.get(result["audio"]["url"], timeout=60)
        response.raise_for_status()
        voice_path.write_bytes(response.content)
        if voice_path.stat().st_size <= 1000:
            raise RuntimeError("FAL вернул пустую озвучку")
        log("Фраза «Продолжение в профиле» озвучена через FAL и сохранена в кэш")
        return voice_path
    except Exception as e:
        log(f"FAL не озвучил финальную карточку: {str(e)[:120]}")
        return None


def render_profile_cta_clip(width, height, card_png, voice_mp3, out_mp4):
    """Создаёт отдельный короткий финальный кадр с голосом и тишиной под ним."""
    args = ["-loop", "1", "-framerate", FPS, "-t", f"{CTA_SECONDS:.3f}", "-i", card_png]
    if voice_mp3 and Path(voice_mp3).is_file():
        args += ["-i", voice_mp3, "-filter_complex",
                 f"[1:a]aresample=44100,aformat=channel_layouts=stereo,"
                 f"afade=t=out:st={max(0, CTA_SECONDS-0.25):.3f}:d=0.25,"
                 f"apad=whole_dur={CTA_SECONDS:.3f},atrim=duration={CTA_SECONDS:.3f}[a]"]
        audio_map = ["-map", "[a]"]
    else:
        args += ["-f", "lavfi", "-t", f"{CTA_SECONDS:.3f}", "-i", "anullsrc=r=44100:cl=stereo"]
        audio_map = ["-map", "1:a"]
    run_ff(args + ["-map", "0:v"] + audio_map + ["-t", f"{CTA_SECONDS:.3f}", "-r", str(FPS),
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-maxrate", "5M", "-bufsize", "10M",
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k", "-ar", "44100", "-ac", "2",
            "-movflags", "+faststart", out_mp4])


def make_clip_caption(title, part, total, model=None):
    """Короткое описание + хештеги для поста. Сначала OpenAI, затем FAL, без Claude."""
    title = (title or "").strip()
    prompt = (
        f"Видео: «{title}». Это часть {part} из {total}. "
        "Придумай очень короткое описание для поста в TikTok/Shorts: одна цепляющая строка "
        "до 70 символов (без кавычек, без слов «часть» и «смотрите») и 3-4 хештега по теме. "
        "Описание не должно выглядеть шаблонно. Ответ строго одной-двумя строками: "
        "первая строка — описание, вторая — хештеги через пробел. Без пояснений."
    )
    text = ""
    if _openai_key():
        try:
            from openai import OpenAI
            resp = OpenAI(api_key=_openai_key()).chat.completions.create(
                model=_env("OPENAI_CAPTION_MODEL", "gpt-4o-mini"),
                max_tokens=200,
                messages=[{"role": "user", "content": prompt}],
            )
            text = (resp.choices[0].message.content or "").strip()
        except Exception as e:
            log(f"Описание через OpenAI не создано: {str(e)[:120]}")
    if not text and _fal_key():
        try:
            import fal_client
            res = fal_client.subscribe("fal-ai/any-llm", arguments={
                "model": _env("FAL_LLM_MODEL", "google/gemini-flash-1.5"),
                "prompt": prompt,
            })
            text = (res.get("output") or "").strip()
        except Exception as e:
            log(f"Описание через FAL не создано: {str(e)[:120]}")
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    if lines:
        return "\n".join(lines[:2])[:300]
    words = re.findall(r"[\w]+", title)[:2]
    tags = " ".join("#" + w.lower() for w in words) + " #shorts"
    return f"{title[:70]}\n{tags}".strip()


def cut_youtube_url(url, send_text, send_video, log=print):
    """Скачивает ролик YouTube и передаёт его в общий конвейер нарезки."""
    return _cut_video_source(url, send_text, send_video, log=log)


def cut_uploaded_video(source_path, send_text, send_video, log=print):
    """Передаёт загруженный пользователем видеофайл в тот же конвейер."""
    return _cut_video_source(None, send_text, send_video, log=log, source_file=source_path)


def _cut_video_source(url, send_text, send_video, log=print, source_file=None):
    """Нарезает локальный файл или предварительно загруженный ролик YouTube."""
    import math
    import tempfile
    from urllib.parse import urlparse

    if source_file is None:
        parsed = urlparse((url or "").strip())
        host = (parsed.hostname or "").lower()
        if parsed.scheme not in ("http", "https") or host not in ("youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be", "music.youtube.com"):
            send_text("Пришли ссылку на один ролик YouTube (youtube.com или youtu.be).")
            return 0
        source_path = None
    else:
        source_path = Path(source_file)
        if not source_path.is_file():
            send_text("Не нашёл загруженный видеофайл для обработки.")
            return 0
    if not AD_PATH.is_file():
        send_text(f"Не найден файл рекламы {AD_PATH.name}. Положи его рядом с cut_module.py.")
        return 0

    WORK_ROOT.mkdir(parents=True, exist_ok=True)
    run_dir = Path(tempfile.mkdtemp(prefix="uploaded_parts_" if source_path else "youtube_parts_", dir=WORK_ROOT))
    try:
        if source_path is None:
            send_text("⏬ Скачиваю ролик и подготовлю части по 40–50 секунд…")
            try:
                import yt_dlp
            except ImportError as e:
                raise RuntimeError("Не установлен yt-dlp. Установи зависимости из requirements.txt.") from e

            # Диагностика окружения бота: у терминала и у процесса бота могут быть разные
            # версии yt-dlp и разные PATH (из-за этого пропадают видеоформаты).
            try:
                from yt_dlp.version import __version__ as _ytv
            except Exception:
                _ytv = "?"
            _js = {n: shutil.which(n) for n in ("deno", "node", "bun", "qjs") if shutil.which(n)}
            try:
                import yt_dlp_ejs  # noqa: F401
                _ejs = "есть"
            except Exception:
                _ejs = "НЕТ"
            diag_line = f"[yt-dlp {_ytv}; JS-рантайм: {', '.join(_js) or 'НЕ НАЙДЕН'}; yt-dlp-ejs: {_ejs}; python: {sys.executable}]"
            log("YouTube: " + diag_line)

            opts = {
                "format": "bv*[height<=1080]+ba/b[height<=1080]/bv*+ba/b/best",
                "outtmpl": str(run_dir / "source.%(ext)s"),
                "merge_output_format": "mp4",
                "noplaylist": True,
                "quiet": True,
                "no_warnings": True,
                "retries": 3,
                "extractor_retries": 5,
                "fragment_retries": 3,
                "socket_timeout": 30,
            }
            if _js.get("deno"):
                opts["js_runtimes"] = {"deno": {"path": _js["deno"]}}
            elif _js:
                _name = next(iter(_js))
                opts["js_runtimes"] = {_name: {"path": _js[_name]}}
            proxy_setting = _env("YOUTUBE_PROXY", "").strip().strip('"').strip("'")
            if proxy_setting:
                opts["proxy"] = proxy_setting
                log("YouTube: использую прокси из YOUTUBE_PROXY")
            cookies_setting = _env("YOUTUBE_COOKIES", "").strip().strip('"').strip("'")
            cookie_paths = []
            if cookies_setting:
                configured_path = Path(cookies_setting)
                if not configured_path.is_absolute():
                    configured_path = BASE / configured_path
                cookie_paths.append(configured_path)
            cookie_paths.extend((
                BASE / "cookies.txt",
                BASE / "www.youtube.com_cookies.txt",
                BASE / "youtube_cookies.txt",
            ))
            cookie_candidates = []
            seen_cookie_paths = set()
            for path in cookie_paths:
                path_key = str(path.resolve()).lower()
                if path.is_file() and path_key not in seen_cookie_paths:
                    cookie_candidates.append(path)
                    seen_cookie_paths.add(path_key)

            info = None
            selected_cookie = None
            last_cookie_error = None
            auth_error = False
            # Сначала найденные cookie-файлы, в конце запасная попытка без cookies.
            for cookies_path in (cookie_candidates + [None]):
                test_opts = dict(opts)
                if cookies_path:
                    test_opts["cookiefile"] = str(cookies_path)
                    log(f"Проверяю доступ YouTube с cookie-файлом: {cookies_path}")
                try:
                    info, fmt_err = None, None
                    # Если YouTube отдал урезанный список форматов, пробуем другие клиенты.
                    for client_args in (None, ["tv", "web_safari"], ["mweb"], ["android_vr"]):
                        variant = dict(test_opts)
                        if client_args:
                            variant["extractor_args"] = {"youtube": {"player_client": client_args}}
                        try:
                            with yt_dlp.YoutubeDL(variant) as ydl:
                                info = ydl.extract_info(url, download=False)
                            if client_args:
                                opts["extractor_args"] = variant["extractor_args"]
                                log(f"Форматы нашлись через клиент YouTube: {', '.join(client_args)}")
                            break
                        except Exception as e2:
                            if "requested format is not available" in str(e2).lower():
                                fmt_err = e2
                                continue
                            raise
                    if info is None:
                        raise RuntimeError(
                            "YouTube не отдал ни одного формата для этого ролика. Обычно это старый yt-dlp "
                            "(обнови: pip install -U yt-dlp) или устаревшие cookies (выгрузи заново из приватного окна). "
                            "Также проверь, что ролик не приватный, не с возрастным ограничением и не прямой эфир."
                        ) from fmt_err
                    selected_cookie = cookies_path
                    break
                except Exception as e:
                    last_cookie_error = e
                    text_error = str(e).lower()
                    if ("sign in to confirm" in text_error or "not a bot" in text_error
                            or "needs to be reloaded" in text_error or "не отдал ни одного формата" in text_error):
                        auth_error = True
                        log(f"YouTube не принял этот вариант доступа ({str(e)[:90]}); пробую следующий")
                        continue
                    raise

            if info is None:
                if auth_error:
                    if cookie_candidates:
                        raise RuntimeError(
                            "YouTube отклонил все найденные cookie-файлы. Сессия устарела, неверно экспортирована "
                            "или хостинг сам получил проверку YouTube; нужен новый вход и экспорт cookies.txt, "
                            "а также свежий yt-dlp (pip install -U yt-dlp). "
                            f"Последняя ошибка: {str(last_cookie_error)[:200]} "
                            f"Файлы cookies: {', '.join(str(c) for c in cookie_candidates)}. {diag_line}"
                        ) from last_cookie_error
                    raise RuntimeError(
                        "YouTube требует вход, но cookies.txt не найден. Положи файл рядом с cut_module.py "
                        "или задай YOUTUBE_COOKIES с путём к нему."
                    ) from last_cookie_error
                raise RuntimeError(f"Не удалось проверить доступ к YouTube. {diag_line}") from last_cookie_error

            download_opts = dict(opts)
            if selected_cookie:
                download_opts["cookiefile"] = str(selected_cookie)
                log("Скачиваю YouTube-видео с проверенной cookie-сессией")
            with yt_dlp.YoutubeDL(download_opts) as ydl:
                info = ydl.extract_info(url, download=True)
                expected = Path(ydl.prepare_filename(info))
            source = expected if expected.is_file() else next(
                (p for p in run_dir.glob("source.*") if p.suffix.lower() in (".mp4", ".mkv", ".webm", ".mov")), None
            )
            if not source or not source.is_file():
                raise RuntimeError("YouTube не отдал скачиваемый видеофайл.")
        else:
            send_text("📥 Видео получено. Подготавливаю нарезку по текущим настройкам…")
            ext = source_path.suffix.lower() or ".mp4"
            source = run_dir / f"source{ext}"
            shutil.copy2(source_path, source)
            info = {"title": source_path.stem}

        src = probe(source)
        ad = probe(AD_PATH)
        if not src["video"] or not src["dur"]:
            raise RuntimeError("В скачанном файле не нашёл видео или его длительность.")
        if not ad["video"] or not ad["dur"]:
            raise RuntimeError(f"{AD_PATH.name} должен содержать видео.")

        # Reserve time for one ad pause and the spoken end card.
        duration = float(src["dur"])
        ad_dur = min(float(ad["dur"]), 10.0)
        content_max = 50.0 - CTA_SECONDS - ad_dur
        count = max(1, math.ceil(duration / content_max))
        bounds = [(duration * i / count, duration * (i + 1) / count) for i in range(count)]

        out_w, out_h = int(src["w"]), int(src["h"])
        scale = min(1.0, 1920.0 / max(out_w, out_h))
        out_w, out_h = max(2, int(out_w * scale) // 2 * 2), max(2, int(out_h * scale) // 2 * 2)
        # The ad fills about 96% of the frame (cover + crop), centered.
        ad_w = max(2, int(out_w * 0.96) // 2 * 2)
        ad_h = max(2, int(out_h * 0.96) // 2 * 2)
        card_png = render_profile_cta(out_w, out_h, run_dir / "profile_cta.png")
        cta_voice = profile_cta_voice(log)
        if cta_voice is None:
            send_text("⚠️ Финальная карточка будет с текстом, но без голоса: не удалось получить озвучку FAL.")
        cta_clip = run_dir / "profile_cta.mp4"
        render_profile_cta_clip(out_w, out_h, card_png, cta_voice, cta_clip)
        sent = 0
        for i, (start, end) in enumerate(bounds, 1):
            part_dur = end - start
            if part_dur <= 0.25:
                continue
            rendered_dur = max(part_dur, 40.0 - CTA_SECONDS - ad_dur)
            ad_start = min(25.0, max(0.05, part_dur - ad_dur))
            this_ad = min(ad_dur, max(0.1, rendered_dur - ad_start))
            post_source_dur = max(0.0, part_dur - ad_start)
            post_dur = max(0.0, rendered_dur - ad_start)
            ad_fade = min(0.12, this_ad / 4.0)
            ad_fade_out = max(0.0, this_ad - ad_fade)
            out = run_dir / f"part_{i:03d}.mp4"
            args = []
            # Decode from the actual first frame for part 1; use accurate seeking
            # only for later parts so the opening second cannot be skipped.
            if start > 0.001:
                args += ["-accurate_seek", "-ss", f"{start:.3f}"]
            args += ["-i", source,
                    "-stream_loop", "-1", "-t", f"{this_ad:.3f}", "-i", AD_PATH,
                    "-f", "lavfi", "-t", f"{rendered_dur+this_ad:.3f}", "-i", "anullsrc=r=44100:cl=stereo"]
            graph = (
                f"[0:v]split=3[vpre0][vfreeze0][vpost0];"
                f"[vpre0]trim=duration={ad_start:.3f},setpts=PTS-STARTPTS,scale={out_w}:{out_h}:flags=lanczos,setsar=1,fps={FPS}[pre];"
                f"[vfreeze0]trim=start={ad_start:.3f}:duration=0.05,setpts=PTS-STARTPTS,scale={out_w}:{out_h}:flags=lanczos,setsar=1,fps={FPS},"
                f"tpad=stop_mode=clone:stop_duration={this_ad:.3f},trim=duration={this_ad:.3f}[freeze];"
                f"[1:v]trim=duration={this_ad:.3f},setpts=PTS-STARTPTS,"
                f"scale={ad_w}:{ad_h}:force_original_aspect_ratio=increase:flags=lanczos,crop={ad_w}:{ad_h},"
                f"format=yuva420p,colorkey=0x000000:0.10:0.08,"
                f"fade=t=in:st=0:d={ad_fade:.3f}:alpha=1,"
                f"fade=t=out:st={ad_fade_out:.3f}:d={ad_fade:.3f}:alpha=1[adv];"
                "[freeze][adv]overlay=(W-w)/2:(H-h)/2:shortest=1,format=yuv420p[adscene];"
                f"[vpost0]trim=start={ad_start:.3f}:duration={post_source_dur:.3f},setpts=PTS-STARTPTS,"
                f"scale={out_w}:{out_h}:flags=lanczos,setsar=1,fps={FPS},"
                f"tpad=stop_mode=clone:stop_duration={max(0.0,post_dur-post_source_dur):.3f},trim=duration={post_dur:.3f}[post];"
                "[pre][adscene][post]concat=n=3:v=1:a=0,format=yuv420p[outv];"
            )
            # Create only the silence branches that are actually needed. An
            # asplit output left unused makes FFmpeg reject the whole graph.
            silent_labels = []
            if not src["audio"]:
                silent_labels.extend(("silpre", "silpost"))
            if not ad["audio"]:
                silent_labels.append("silad")
            if len(silent_labels) == 1:
                graph += f"[2:a]anull[{silent_labels[0]}];"
            elif silent_labels:
                graph += f"[2:a]asplit={len(silent_labels)}" + "".join(
                    f"[{label}]" for label in silent_labels
                ) + ";"
            if src["audio"]:
                graph += (
                    f"[0:a]asplit=2[srcpre][srcpost];"
                    f"[srcpre]atrim=duration={ad_start:.3f},asetpts=PTS-STARTPTS,aresample=44100,aformat=channel_layouts=stereo[prea];"
                    f"[srcpost]atrim=start={ad_start:.3f}:duration={post_source_dur:.3f},asetpts=PTS-STARTPTS,aresample=44100,"
                    f"aformat=channel_layouts=stereo,apad=whole_dur={post_dur:.3f},atrim=duration={post_dur:.3f}[posta];"
                )
            else:
                graph += (
                    f"[silpre]atrim=duration={ad_start:.3f},asetpts=PTS-STARTPTS[prea];"
                    f"[silpost]atrim=duration={post_dur:.3f},asetpts=PTS-STARTPTS[posta];"
                )
            if ad["audio"]:
                graph += (
                    f"[1:a]atrim=duration={this_ad:.3f},asetpts=PTS-STARTPTS,aresample=44100,"
                    "aformat=channel_layouts=stereo[ada];"
                )
            else:
                graph += f"[silad]atrim=duration={this_ad:.3f},asetpts=PTS-STARTPTS[ada];"
            graph += "[prea][ada][posta]concat=n=3:v=0:a=1,alimiter=limit=0.95[outa]"
            cmd = ["-filter_complex", graph, "-map", "[outv]", "-map", "[outa]",
                   "-t", f"{rendered_dur+this_ad:.3f}", "-r", str(FPS), "-c:v", "libx264", "-preset", "veryfast",
                    "-crf", "22", "-maxrate", "5M", "-bufsize", "10M", "-pix_fmt", "yuv420p"]
            cmd += ["-c:a", "aac", "-b:a", "160k", "-ar", "44100", "-movflags", "+faststart", out]
            run_ff(args + cmd, cwd=run_dir, timeout=1200)
            if not out.is_file() or out.stat().st_size < 5000:
                raise RuntimeError(f"Не удалось собрать часть {i}.")
            final_out = run_dir / f"final_{i:03d}.mp4"
            concat_list = run_dir / f"concat_{i:03d}.txt"
            concat_list.write_text(f"file '{out.name}'\nfile '{cta_clip.name}'\n", encoding="utf-8")
            run_ff(["-f", "concat", "-safe", "0", "-i", concat_list.name,
                    "-c", "copy", "-movflags", "+faststart", final_out], cwd=run_dir, timeout=600)
            final_dur = rendered_dur + this_ad + CTA_SECONDS
            caption = make_clip_caption(info.get("title"), i, len(bounds))
            send_video(str(final_out), f"Часть {i}/{len(bounds)} · {final_dur:.0f} сек\n\n{caption}")
            sent += 1
            log(f"YouTube: отправлена часть {i}/{len(bounds)} ({final_dur:.1f} с; реклама с паузой на {ad_start:.1f} с; карточка с FAL)")
        send_text(f"✅ Готово: отправлено частей {sent}. Реклама ставит видео на паузу около 25-й секунды; в конце каждой части — озвученная карточка «Продолжение в профиле».")
        return sent
    except Exception as e:
        log(f"Нарезка YouTube не удалась: {str(e)[:200]}")
        send_text(f"⚠️ Не получилось обработать ссылку: {str(e)[:900]}")
        return 0
    finally:
        shutil.rmtree(run_dir, ignore_errors=True)


# =====================================================================
# Главная функция
# =====================================================================
def run_cut(topic, send_text, send_video, model="claude-sonnet-4-6", log=print, cancel=None, max_episodes=None):
    import hashlib
    global _log
    _log = log
    topic = (topic or "").strip()
    if not topic:
        send_text("Напишите тему: /cut Ваша тема")
        return 0
    if not AD_PATH.is_file():
        send_text(f"⚠️ Не найден обязательный рекламный ролик {AD_PATH.name}. Положите его рядом с cut_module.py и запустите серию заново.")
        return 0
    if max_episodes is None and _env("CUT_EPISODES", ""):
        max_episodes = int(_env("CUT_EPISODES", "0")) or None

    topic_hash = hashlib.md5(("cartoon_v6:" + topic).encode("utf-8")).hexdigest()[:10]
    series_dir = DATA_ROOT / "cut_cache" / topic_hash
    series_dir.mkdir(parents=True, exist_ok=True)
    outline_file = series_dir / "outline_cartoon_v6.json"

    if outline_file.exists():
        outline = json.loads(outline_file.read_text(encoding="utf-8"))
        send_text(f"♻️ Нашёл сохранённый сериал «{outline['title']}», продолжаю с места остановки...")
    else:
        send_text(f"🎬 Пишу сценарий сериала по теме «{topic}»...")
        outline = make_outline(topic, model, max_episodes)
        outline_file.write_text(json.dumps(outline, ensure_ascii=False, indent=2), encoding="utf-8")

    n = len(outline["episodes"])
    plan = "\n".join(f"• Серия {i + 1}: {e['summary']}" for i, e in enumerate(outline["episodes"]))
    ad_note = "" if AD_PATH.exists() else "\n⚠️ Файла ad_banner.mp4 нет рядом с ботом, серии будут без рекламной паузы."
    send_text(f"«{outline['title']}»\nСерий: {n}\nДлительность каждой: 40–50 секунд\n{plan}\n\n"
              f"Собираю серии по одной (весь прогресс сохраняется в кэш). "
              f"Остановить: /cutstop{ad_note}")

    run_root = WORK_ROOT / time.strftime("%Y%m%d_%H%M%S")
    run_root.mkdir(parents=True, exist_ok=True)
    sent, recaps, no_images = 0, [], 0
    try:
        for idx in range(n):
            if cancel is not None and cancel.is_set():
                send_text("⏹ Остановил, как просили.")
                break

            ep_cache = series_dir / f"ep{idx + 1}"
            ep_cache.mkdir(parents=True, exist_ok=True)
            scenes_file = ep_cache / "scenes_cartoon_v6.json"
            sent_flag = ep_cache / "sent.flag"

            if sent_flag.exists():
                recaps.append(sent_flag.read_text(encoding="utf-8").strip())
                sent += 1
                log(f"серия {idx + 1}/{n} уже была отправлена ранее — пропускаю")
                continue

            wd = run_root / f"ep{idx + 1}"
            try:
                saved = None
                if scenes_file.exists():
                    saved = json.loads(scenes_file.read_text(encoding="utf-8"))
                    if len(saved.get("scenes", [])) != 20 or not all(isinstance(x, dict) and x.get("location") for x in saved.get("scenes", [])):
                        log(f"кэш серии {idx + 1} от старой версии — пересоздаю")
                        for f in ep_cache.glob("s*"):
                            f.unlink(missing_ok=True)
                        saved = None
                if saved:
                    scenes, recap = saved["scenes"], saved["recap"]
                    log(f"сценарий серии {idx + 1} взят из кэша")
                else:
                    scenes, recap = make_scenes(topic, outline, idx, recaps, model)
                    scenes_file.write_text(json.dumps({"scenes": scenes, "recap": recap}, ensure_ascii=False, indent=2), encoding="utf-8")

                video, total, real, tot = build_episode(topic, outline, idx, scenes, wd)
                no_images += (tot - real)
                send_video(str(video), f"«{outline['title']}» — Серия {idx + 1}/{n}")
                sent_flag.write_text(recap, encoding="utf-8")
                recaps.append(recap)
                sent += 1
                log(f"серия {idx + 1}/{n} отправлена ({total:.0f} сек)")
            except RuntimeError as e:
                if "401" in str(e):
                    raise
                log(f"серия {idx + 1} не получилась: {e}")
                send_text(f"⚠️ Серия {idx + 1} не получилась: {str(e)[:250]}")
            finally:
                shutil.rmtree(wd, ignore_errors=True)
        if sent:
            note = ""
            if no_images:
                note = f"\nВ {no_images} кадрах FLUX недоступен, использованы локальные живописные фоны. Для полноценных AI-сцен задайте FAL_KEY."
            send_text(f"✅ Готово: отправлено серий {sent} из {n}.{note}")
    finally:
        shutil.rmtree(run_root, ignore_errors=True)
    return sent



if __name__ == "__main__":
    import sys
    run_cut(" ".join(sys.argv[1:]), print, lambda p, c: print("VIDEO:", p, c))
