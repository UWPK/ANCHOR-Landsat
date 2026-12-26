"""OpenAI-compatible vision review and mask-constrained display editing."""

import base64
import io
import json
import os
from urllib.parse import urlparse

from PIL import Image, ImageOps, ImageChops
import requests


def settings(role):
    prefix = "SR_" + role + "_"
    base = os.environ.get(prefix + "BASE_URL", "https://api.openai.com/v1").rstrip("/")
    url = urlparse(base)
    local = url.hostname in ("localhost", "127.0.0.1", "::1")
    if not url.hostname or (url.scheme != "https" and not (local and url.scheme == "http")):
        raise ValueError("模型地址需要 HTTPS 或本机 HTTP")
    model = os.environ.get(prefix + "MODEL")
    key = os.environ.get(prefix + "API_KEY")
    if not model or not key:
        raise ValueError(f"请设置 {prefix}MODEL 和 {prefix}API_KEY")
    return base, model, {"Authorization": "Bearer " + key}


def ask(prompt, paths):
    base, model, headers = settings("MAIN")
    content = [{"type": "text", "text": prompt}]
    for path in paths:
        png = base64.b64encode(path.read_bytes()).decode("ascii")
        content.append({"type": "image_url", "image_url": {"url": "data:image/png;base64," + png}})
    body = dict(model=model, messages=[dict(role="user", content=content)])
    response = requests.post(base + "/chat/completions", json=body, headers=headers,
                             timeout=(15, 180), allow_redirects=False)
    response.raise_for_status()
    result = json.loads(response.json()["choices"][0]["message"]["content"])
    if not isinstance(result, dict):
        raise ValueError("主控须返回 JSON 对象")
    return result


def square(image, size, color):
    scaled = ImageOps.contain(image, (size, size), Image.Resampling.NEAREST)
    x, y = (size - scaled.width) // 2, (size - scaled.height) // 2
    canvas = Image.new(image.mode, (size, size), color)
    canvas.paste(scaled, (x, y))
    stream = io.BytesIO()
    canvas.save(stream, "PNG")
    return stream.getvalue(), (x, y, x + scaled.width, y + scaled.height)


def edit(folder, packet, *, host=False):
    base, model, headers = settings("IMAGE")
    original = Image.open(folder / "base.png").convert("RGB")
    mask = Image.open(folder / "mask.png").convert("RGBA")
    if max(original.size) > 1024:
        raise ValueError("补绘范围超过 1024 像元，请分块")
    source, box = square(original, 1024, "black")
    alpha, _ = square(mask, 1024, "white")
    files = [("image[]", ("base.png", source, "image/png")), ("mask", ("mask.png", alpha, "image/png"))]
    refs = []
    supported = Image.new("L", original.size, 0)
    for item in packet["references"]:
        path = folder / item["file"]
        refs.append(path)
        reference = Image.open(path).convert("RGBA")
        if item["sensor"] not in ("MODIS", "GoogleEarth", "Wayback"):
            supported = ImageChops.lighter(supported, reference.getchannel("A"))
        image, _ = square(reference, 1024, (0, 0, 0, 0))
        files.append(("image[]", (path.name, image, "image/png")))
    data = dict(model=model, size="1024x1024", prompt=packet["instructions"] + "保持画布尺寸、像元位置及黑边。")
    response = requests.post(base + "/images/edits", headers=headers, files=files,
                             data=data, timeout=(15, 300), allow_redirects=False)
    response.raise_for_status()
    raw = base64.b64decode(response.json()["data"][0]["b64_json"], validate=True)
    with Image.open(io.BytesIO(raw)) as reply:
        if reply.size != (1024, 1024):
            raise ValueError("生成尺寸异常")
        patch = reply.convert("RGB").crop(box).resize(original.size, Image.Resampling.LANCZOS)
    candidate = folder / "candidate.png"
    protected = ImageChops.lighter(mask.getchannel("A"), ImageOps.invert(supported))
    Image.composite(original, patch, protected).save(candidate)
    if host:
        return candidate
    review = ask('依次为原图、掩膜、候选及参考。检查条带、云雾、位移和新增地物。'
                 '仅在改善且地物一致时返回 {"approve":true}，否则返回 {"approve":false}。',
                 [folder / "base.png", folder / "mask.png", candidate, *refs])
    return candidate if review.get("approve") is True else None
