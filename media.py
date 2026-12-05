"""Видео, документы и рисование."""
import base64
import io
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import zipfile
from xml.etree import ElementTree

import requests

from core import (CF_ACCOUNT_ID, CF_API_TOKEN, CF_BASE, TEXT_MODEL, BotError, chat, download,
                  log, transcribe)

DOC_LIMIT = 8000  # сколько символов документа отдаём ИИ
last_draw = {}
draw_lock = threading.Lock()


def ffmpeg_path():
    found = shutil.which("ffmpeg")
    if found:
        return found
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def extract_video(video):
    """Кадры (сеткой 2x2) и текст речи из видео."""
    if video.get("file_size", 0) > 20 * 1024 * 1024:
        raise BotError("Видео слишком большое: Telegram отдаёт ботам файлы только до 20 МБ.")
    ffmpeg = ffmpeg_path()
    duration = max(video.get("duration") or 4, 1)
    with tempfile.TemporaryDirectory() as folder:
        source, grid, sound = (os.path.join(folder, n) for n in ("in.mp4", "grid.jpg", "sound.ogg"))
        with open(source, "wb") as f:
            f.write(download(video["file_id"]))
        base = [ffmpeg, "-v", "error", "-y", "-i", source]
        subprocess.run(base + ["-vf", f"fps=4/{duration},scale=384:-2,tile=2x2",
                               "-frames:v", "1", grid], capture_output=True, timeout=120)
        if not os.path.exists(grid):
            raise BotError("Не смог открыть это видео.")
        with open(grid, "rb") as f:
            image = f.read()
        # звука может не быть: тогда файл не появится
        subprocess.run(base + ["-vn", "-t", "600", "-ac", "1", "-c:a", "libopus", "-b:a", "32k", sound],
                       capture_output=True, timeout=120)
        speech = ""
        if os.path.exists(sound) and os.path.getsize(sound) > 1000:
            with open(sound, "rb") as f:
                audio = f.read()
            try:
                speech = transcribe(audio)
            except BotError as e:
                log.warning("Звук видео не распознан: %s", e)
    return image, speech


def convert_image(data, filters):
    with tempfile.TemporaryDirectory() as folder:
        source, result = os.path.join(folder, "in.img"), os.path.join(folder, "out.jpg")
        with open(source, "wb") as f:
            f.write(data)
        subprocess.run([ffmpeg_path(), "-v", "error", "-y", "-i", source, "-vf", filters,
                        "-frames:v", "1", result], capture_output=True, timeout=60)
        if not os.path.exists(result):
            raise BotError("Не смог обработать картинку.")
        with open(result, "rb") as f:
            return f.read()


def to_ogg(data):
    """Любую запись из браузера превращает в ogg для распознавания."""
    with tempfile.TemporaryDirectory() as folder:
        source, result = os.path.join(folder, "in.bin"), os.path.join(folder, "out.ogg")
        with open(source, "wb") as f:
            f.write(data)
        subprocess.run([ffmpeg_path(), "-v", "error", "-y", "-i", source, "-vn", "-t", "300",
                        "-ac", "1", "-c:a", "libopus", "-b:a", "32k", result],
                       capture_output=True, timeout=60)
        if not os.path.exists(result):
            raise BotError("Не смог открыть запись.")
        with open(result, "rb") as f:
            return f.read()


def audio_clip(data):
    """Первые 15 секунд звука для распознавания песни. None, если звука нет."""
    with tempfile.TemporaryDirectory() as folder:
        source, result = os.path.join(folder, "in.bin"), os.path.join(folder, "out.wav")
        with open(source, "wb") as f:
            f.write(data)
        subprocess.run([ffmpeg_path(), "-v", "error", "-y", "-i", source, "-vn", "-t", "15",
                        "-ac", "1", "-ar", "22050", result], capture_output=True, timeout=60)
        if not os.path.exists(result) or os.path.getsize(result) < 2000:
            return None
        with open(result, "rb") as f:
            return f.read()


def read_member(archive, name, budget):
    budget[0] -= archive.getinfo(name).file_size
    if budget[0] < 0:
        raise BotError("Документ слишком большой после распаковки.")
    return archive.read(name)


def office_text(data, ext):
    """Текст из docx, xlsx, pptx (это zip-архивы с XML)."""
    budget = [30 * 1024 * 1024]
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        names = z.namelist()

        def texts(name, paragraph):
            root = ElementTree.fromstring(read_member(z, name, budget))
            return ["".join(t.text or "" for t in p.iter() if t.tag.endswith("}t"))
                    for p in root.iter() if p.tag.endswith("}" + paragraph)]

        def numbered(pattern):
            return sorted((n for n in names if re.fullmatch(pattern, n)),
                          key=lambda n: int(re.findall(r"\d+", n)[-1]))

        if ext == "docx":
            return "\n".join(texts("word/document.xml", "p"))
        if ext == "pptx":
            return "\n\n".join("\n".join(texts(n, "p"))
                               for n in numbered(r"ppt/slides/slide\d+\.xml"))
        shared = texts("xl/sharedStrings.xml", "si") if "xl/sharedStrings.xml" in names else []
        rows = []
        for name in numbered(r"xl/worksheets/sheet\d+\.xml"):
            root = ElementTree.fromstring(read_member(z, name, budget))
            for row in (e for e in root.iter() if e.tag.endswith("}row")):
                cells = []
                for cell in row:
                    value = "".join(e.text or "" for e in cell.iter()
                                    if e.tag.endswith(("}v", "}t")))
                    if cell.get("t") == "s" and value.isdigit() and int(value) < len(shared):
                        value = shared[int(value)]
                    cells.append(value)
                rows.append(" | ".join(cells))
        return "\n".join(rows)


def document_text(name, data):
    ext = name.lower().rsplit(".", 1)[-1]
    try:
        if ext == "pdf":
            from pypdf import PdfReader
            text = ""
            for page in PdfReader(io.BytesIO(data)).pages:
                text += (page.extract_text() or "") + "\n"
                if len(text) > DOC_LIMIT:
                    break
        elif ext in ("docx", "xlsx", "pptx"):
            text = office_text(data, ext)
        else:
            if b"\x00" in data[:4000]:
                raise BotError("Такой формат читать не умею. Могу: PDF, DOCX, XLSX, PPTX и текстовые файлы.")
            try:
                text = data.decode("utf-8-sig")
            except UnicodeDecodeError:
                text = data.decode("cp1251", errors="replace")
    except BotError:
        raise
    except Exception as e:
        log.warning("Документ не прочитан: %s", e)
        raise BotError("Не смог открыть файл. Возможно, он повреждён или защищён паролем.")
    text = text.strip()
    if not text:
        raise BotError("В файле не нашёл текста (если это скан, пришли страницу фотографией).")
    if len(text) > DOC_LIMIT:
        text = text[:DOC_LIMIT] + "\n[дальше обрезано: файл слишком длинный]"
    return text


def draw_enabled():
    return bool(CF_ACCOUNT_ID and CF_API_TOKEN)


def draw(who, prompt):
    """Рисунок в любом стиле (3D, аниме, масло, пиксель-арт, фото, карандаш…). Возвращает JPEG."""
    prompt = prompt.strip()[:600]
    if not prompt:
        raise BotError("Что нарисовать? Например: нарисуй кота на велосипеде")
    if not draw_enabled():
        raise BotError("Рисование пока не настроено.")
    with draw_lock:
        if time.time() - last_draw.get(who, 0) < 15:
            raise BotError("Не так быстро, подожди несколько секунд.")
        last_draw[who] = time.time()
    english = chat(TEXT_MODEL, [{"role": "user", "content":
        "Turn this picture request into one English prompt for an image generator. Keep the subject and "
        "EXACTLY the art style the person asked for (for example 3D render, anime, oil painting, watercolor, "
        "pixel art, photorealistic photo, cartoon, comic, low poly, neon, pencil sketch) and add a few fitting "
        "style keywords: for 3D use '3D render, Blender, soft studio lighting, smooth shading, high detail'. "
        "If no style is given, pick a vivid, detailed digital illustration. No text or letters in the image. "
        "Make it safe for all ages. Reply with the prompt only, up to 60 words:\n" + prompt}])
    r = requests.post(
        f"{CF_BASE}/accounts/{CF_ACCOUNT_ID}/ai/run/@cf/black-forest-labs/flux-1-schnell",
        headers={"Authorization": f"Bearer {CF_API_TOKEN}"}, timeout=90,
        json={"prompt": f"{english.strip()[:800]}, high quality, detailed", "steps": 6})
    if not r.ok:
        log.error("Cloudflare: %s %s", r.status_code, r.text[:500])
        last_draw.pop(who, None)  # неудачная попытка не должна заставлять ждать
        if r.status_code == 429:
            raise BotError("Лимит рисования на сегодня кончился, попробуй завтра.")
        raise BotError(f"Рисование не получилось (код {r.status_code}). Попробуй позже.")
    if r.headers.get("Content-Type", "").startswith("image/"):
        image = r.content
    else:
        image = base64.b64decode(r.json()["result"]["image"])
    return convert_image(image, "format=rgb24")  # цвета сохраняем как есть
