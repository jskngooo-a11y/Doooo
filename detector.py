import os
import re
import tempfile
import urllib.request
from typing import Any, Dict, List, Tuple

import cv2
import imagehash
from PIL import Image

WATCH_KEYWORDS = [
    "دولة الخلافة",
    "باقية وتتمدد",
    "أنصار المهدي",
    "بيعة",
    "عملية استشهادية",
    "تفجير",
    "تنظيم",
    "سلاح",
    "كلاشينكوف",
    "ذخيرة",
]


def normalize_arabic(text: str) -> str:
    text = re.sub(r"[\u064B-\u065F\u0670]", "", text)
    text = re.sub(r"[إأآا]", "ا", text)
    text = re.sub(r"ى", "ي", text)
    text = re.sub(r"ة", "ه", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text.lower()


def analyze_text_content(text: str) -> List[str]:
    norm_text = normalize_arabic(text)
    hits: List[str] = []
    for kw in WATCH_KEYWORDS:
        if normalize_arabic(kw) in norm_text:
            hits.append(kw)
    return hits


def load_reference_flags(folder: str = "reference_flags") -> List[Tuple[str, imagehash.ImageHash]]:
    refs: List[Tuple[str, imagehash.ImageHash]] = []
    if not os.path.isdir(folder):
        return refs

    for fname in sorted(os.listdir(folder)):
        if fname.lower().endswith((".png", ".jpg", ".jpeg", ".webp")):
            path = os.path.join(folder, fname)
            try:
                with Image.open(path) as img:
                    ph = imagehash.phash(img.convert("RGB"))
                    refs.append((fname, ph))
            except Exception:
                continue
    return refs


def analyze_video_stream(video_url: str, sample_every_sec: int = 3, max_frames: int = 12) -> Dict[str, Any]:
    ref_flags = load_reference_flags()
    result: Dict[str, Any] = {
        "video_url": video_url,
        "flag_matches": [],
        "sampled_frames": 0,
        "status": "تم الفحص",
    }

    with tempfile.NamedTemporaryFile(suffix=".mp4", delete=True) as tmp_file:
        try:
            req = urllib.request.Request(
                video_url,
                headers={"User-Agent": "Mozilla/5.0"},
            )
            with urllib.request.urlopen(req, timeout=20) as resp, open(tmp_file.name, "wb") as out:
                out.write(resp.read())
        except Exception as exc:
            result["status"] = f"تعذر تحميل الفيديو: {exc}"
            return result

        cap = cv2.VideoCapture(tmp_file.name)
        if not cap.isOpened():
            result["status"] = "تعذر فتح ملف الفيديو للمعالجة."
            return result

        fps = cap.get(cv2.CAP_PROP_FPS)
        if not fps or fps <= 0:
            fps = 25.0

        frame_step = max(1, int(fps * sample_every_sec))
        frame_idx = 0
        sampled = 0

        while cap.isOpened() and sampled < max_frames:
            ret, frame = cap.read()
            if not ret:
                break

            if frame_idx % frame_step == 0:
                sampled += 1
                sec = round(frame_idx / fps, 1)

                if ref_flags:
                    rgb_frame = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                    pil_frame = Image.fromarray(rgb_frame)
                    frame_hash = imagehash.phash(pil_frame)

                    for flag_name, ref_hash in ref_flags:
                        distance = int(frame_hash - ref_hash)
                        if distance <= 10:
                            result["flag_matches"].append({
                                "second": sec,
                                "reference_flag": flag_name,
                                "distance": distance,
                            })

            frame_idx += 1

        cap.release()
        result["sampled_frames"] = sampled

    return result
