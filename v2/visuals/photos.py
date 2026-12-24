"""
v2/visuals/photos.py — 커먼즈 사진을 시각자료 창(1080x920)에 배치.
창과 비율이 비슷한 사진은 꽉 채우고, 아주 넓거나 세로로 긴 사진은 '흐린 배경 + 원본 전체'로 잘림 없이 보여준다.
이후 합성 단계가 창 안에서 천천히 줌/팬을 건다.
"""
from __future__ import annotations

from io import BytesIO
from pathlib import Path
from typing import Dict

from PIL import Image, ImageEnhance, ImageFilter, ImageOps

from v2.sources.http import get
from v2.visuals.common import W, WIN_H


def download(asset: Dict, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    r = get(asset["url"], timeout=60)
    r.raise_for_status()
    Image.open(BytesIO(r.content)).verify()  # 깨진 파일 차단
    dest.write_bytes(r.content)
    return dest


def compose_canvas(src: Path, out: Path) -> Path:
    im = ImageOps.exif_transpose(Image.open(src)).convert("RGB")
    w, h = im.size
    ratio = w / h
    if 0.95 <= ratio <= 1.45:  # 창(1080x920)과 비율이 비슷하면 조금만 잘라 꽉 채움
        canvas = ImageOps.fit(im, (W, WIN_H), method=Image.LANCZOS, centering=(0.5, 0.45))
    else:
        bg = ImageOps.fit(im, (W, WIN_H), method=Image.LANCZOS).filter(ImageFilter.GaussianBlur(38))
        bg = ImageEnhance.Brightness(bg).enhance(0.45)
        k = min(W / w, WIN_H / h)
        fw, fh = max(int(w * k), 1), max(int(h * k), 1)
        canvas = bg.copy()
        canvas.paste(im.resize((fw, fh), Image.LANCZOS), ((W - fw) // 2, (WIN_H - fh) // 2))
    out.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out, "JPEG", quality=92)
    return out
