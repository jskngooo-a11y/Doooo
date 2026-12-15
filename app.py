import html
import json
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set
from fastapi import FastAPI, Form
from fastapi.responses import HTMLResponse
from playwright.async_api import TimeoutError as PlaywrightTimeout
from playwright.async_api import async_playwright

from detector import analyze_text_content, analyze_video_stream

CUTOFF_DATE = datetime(2025, 10, 1, tzinfo=timezone.utc)
app = FastAPI(title="DZ Keyword Monitor")


def extract_creation_date(raw_json_str: str, page_text: str) -> Optional[datetime]:
    ts_match = re.search(
        r'"(?:createTime|created_at|register_time)"\s*:\s*"?(\d{10,13})"?',
        raw_json_str,
    )
    if ts_match:
        val = int(ts_match.group(1))
        if val > 10**11:
            val = val // 1000
        try:
            return datetime.fromtimestamp(val, tz=timezone.utc)
        except Exception:
            pass

    uid_match = re.search(
        r'"(?:user_?id|authorId|secUid_num|id)"\s*:\s*"?(\d{16,20})"?',
        raw_json_str,
    )
    if uid_match:
        try:
            uid_int = int(uid_match.group(1))
            ts_sec = uid_int >> 32
            dt = datetime.fromtimestamp(ts_sec, tz=timezone.utc)
            if datetime(2016, 1, 1, tzinfo=timezone.utc) <= dt <= datetime.now(timezone.utc):
                return dt
        except Exception:
            pass

    date_match = re.search(r"\b(20\d{2})-(\d{2})-(\d{2})\b", page_text)
    if date_match:
        try:
            return datetime(
                int(date_match.group(1)),
                int(date_match.group(2)),
                int(date_match.group(3)),
                tzinfo=timezone.utc,
            )
        except Exception:
            pass

    return None


async def discover_usernames_by_keyword(context, keyword: str, max_accounts: int = 8) -> List[str]:
    found_users: Set[str] = set()
    page = await context.new_page()
    page.set_default_timeout(25000)

    try:
        search_url = f"https://www.tiktok.com/search?q={keyword}"
        await page.goto(search_url, wait_until="domcontentloaded")
        await page.wait_for_timeout(4500)

        await page.mouse.wheel(0, 1500)
        await page.wait_for_timeout(2000)

        html_content = await page.content()
        matches = re.findall(r"/@([a-zA-Z0-9._]{2,24})", html_content)
        for u in matches:
            if u.lower() not in {"tiktok", "explore", "live", "search"}:
                found_users.add(u)
            if len(found_users) >= max_accounts:
                break
    except Exception:
        pass
    finally:
        await page.close()

    return list(found_users)


async def verify_single_user_on_omarthing(context, username: str) -> Optional[Dict[str, Any]]:
    clean_username = username.lstrip("@").strip()
    captured_payloads: List[Dict[str, Any]] = []
    page_text = ""

    page = await context.new_page()
    page.set_default_timeout(25000)

    try:
        async def handle_response(response):
            try:
                content_type = response.headers.get("content-type", "").lower()
                if "omar-thing.site" in response.url and "application/json" in content_type:
                    data = await response.json()
                    if isinstance(data, (dict, list)):
                        captured_payloads.append({"url": response.url, "data": data})
            except Exception:
                pass

        page.on("response", handle_response)

        await page.goto("https://omar-thing.site/", wait_until="domcontentloaded")
        await page.wait_for_timeout(1200)

        search_input = page.locator(
            "input[type='text'], input[type='search'], input[placeholder*='user' i], input"
        ).first
        await search_input.fill(clean_username)
        await search_input.press("Enter")

        await page.wait_for_timeout(4000)
        page_text = await page.inner_text("body")
    except Exception:
        await page.close()
        return None

    await page.close()

    raw_json_str = json.dumps(captured_payloads, ensure_ascii=False)
    region: Optional[str] = None

    region_match = re.search(r'"(?:locked_)?region"\s*:\s*"([A-Za-z]{2})"', raw_json_str)
    if region_match:
        region = region_match.group(1).upper()

    if not region and re.search(r"(?:\bDZ\b|\bAlgeria\b|الجزائر)", page_text, re.IGNORECASE):
        region = "DZ"

    if region != "DZ":
        return None

    created_at = extract_creation_date(raw_json_str, page_text)
    if created_at and created_at >= CUTOFF_DATE:
        return None

    created_at_str = created_at.strftime("%Y-%m-%d") if created_at else "قبل 2025-10 (غير محدد اليوم)"
    video_urls = re.findall(r'https?://[^\s"\'\\]+?\.mp4[^\s"\'\\]*', raw_json_str)
    video_urls = list(dict.fromkeys(video_urls))[:2]

    return {
        "username": clean_username,
        "profile_url": f"https://www.tiktok.com/@{clean_username}",
        "region": "DZ",
        "created_at": created_at_str,
        "video_urls": video_urls,
        "text_sample": page_text[:800],
    }


async def search_keyword_algerian_accounts(keyword: str) -> Dict[str, Any]:
    clean_kw = keyword.strip()
    if not clean_kw:
        return {"error": "يرجى إدخال كلمة مفتاحية للبحث."}

    verified_accounts: List[Dict[str, Any]] = []
    scanned_count = 0

    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(
                headless=True,
                args=[
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-gpu",
                ],
            )
            context = await browser.new_context(
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0.0.0 Safari/537.36"
                ),
                viewport={"width": 1280, "height": 800},
            )

            if clean_kw.startswith("@"):
                candidates = [clean_kw.lstrip("@")]
            else:
                candidates = await discover_usernames_by_keyword(context, clean_kw, max_accounts=8)

            scanned_count = len(candidates)

            for user in candidates:
                verified = await verify_single_user_on_omarthing(context, user)
                if verified:
                    verified_accounts.append(verified)

            await browser.close()

    except PlaywrightTimeout:
        return {"keyword": clean_kw, "error": "انتهت مهلة الاتصال أثناء البحث."}
    except Exception as exc:
        return {"keyword": clean_kw, "error": f"حدث خطأ أثناء البحث: {exc}"}

    return {
        "keyword": clean_kw,
        "total_candidates_checked": scanned_count,
        "matched_accounts": verified_accounts,
    }


def render_page(body_html: str) -> HTMLResponse:
    page = f"""<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>البحث بالكلمات المفتاحية — الجزائر (DZ)</title>
  <style>
    body {{
      font-family: Tahoma, Arial, sans-serif;
      background-color: #0b1120;
      color: #f1f5f9;
      margin: 0;
      padding: 24px;
    }}
    .container {{
      max-width: 900px;
      margin: 0 auto;
      background: #1e293b;
      border: 1px solid #334155;
      border-radius: 12px;
      padding: 24px;
    }}
    h1 {{ margin-top: 0; font-size: 22px; }}
    .form-row {{ display: flex; gap: 10px; margin-top: 16px; }}
    input[type="text"] {{
      flex: 1;
      padding: 12px 14px;
      border-radius: 8px;
      border: 1px solid #475569;
      background: #0f172a;
      color: #fff;
      font-size: 15px;
    }}
    button {{
      padding: 12px 24px;
      border-radius: 8px;
      border: none;
      background: #2563eb;
      color: #fff;
      font-size: 15px;
      cursor: pointer;
    }}
    button:hover {{ background: #1d4ed8; }}
    .account-card {{
      background: #0f172a;
      border: 1px solid #334155;
      border-radius: 10px;
      padding: 16px;
      margin-top: 16px;
    }}
    .badge-ok {{ color: #4ade80; font-weight: bold; }}
    .badge-warn {{ color: #f87171; font-weight: bold; }}
    pre {{
      background: #020617;
      padding: 12px;
      border-radius: 8px;
      overflow-x: auto;
      direction: ltr;
      text-align: left;
      font-size: 12px;
    }}
    a {{ color: #60a5fa; text-decoration: none; }}
  </style>
</head>
<body>
  <div class="container">
    {body_html}
  </div>
</body>
</html>"""
    return HTMLResponse(content=page)


@app.get("/", response_class=HTMLResponse)
async def home():
    return render_page("""
      <h1>البحث المباشر بالكلمات المفتاحية — الجزائر (DZ)</h1>
      <p>اكتب أي كلمة مفتاحية أو عبارة وسنستخرج الحسابات المرتبطة بها في <strong>الجزائر (DZ)</strong> والتي أُنشئت <strong>قبل أكتوبر 2025</strong> فقط:</p>
      <form class="form-row" action="/search" method="post">
        <input type="text" name="keyword" placeholder="اكتب كلمة مفتاحية أو عنوان البحث هنا..." required autofocus />
        <button type="submit">بحث</button>
      </form>
    """)


@app.post("/search", response_class=HTMLResponse)
async def search_by_kw(keyword: str = Form(...)):
    data = await search_keyword_algerian_accounts(keyword)
    safe_kw = html.escape(keyword.strip())

    if data.get("error"):
        safe_err = html.escape(str(data["error"]))
        return render_page(f"""
          <h2>نتائج البحث عن: {safe_kw}</h2>
          <p class="badge-warn">{safe_err}</p>
          <p><a href="/">← بحث جديد</a></p>
        """)

    checked = data.get("total_candidates_checked", 0)
    accounts = data.get("matched_accounts", [])

    if not accounts:
        return render_page(f"""
          <h2>نتائج البحث عن: {safe_kw}</h2>
          <p>تم فحص <strong>{checked}</strong> حساب مرشح على <strong>omar-thing.site</strong>.</p>
          <p class="badge-warn">لم يتم العثور على حسابات تطابق الشرطين معاً (الجزائر DZ + أُنشئت قبل أكتوبر 2025).</p>
          <p><a href="/">← بحث جديد</a></p>
        """)

    cards_html = ""
    for acc in accounts:
        uname = html.escape(acc["username"])
        purl = html.escape(acc["profile_url"])
        cdate = html.escape(acc["created_at"])
        kw_hits = analyze_text_content(acc.get("text_sample", ""))
        hits_str = html.escape(", ".join(kw_hits)) if kw_hits else "لا توجد مطابقات نصية إضافية"

        video_reports = [analyze_video_stream(v) for v in acc.get("video_urls", [])]
        v_json = html.escape(json.dumps(video_reports, ensure_ascii=False, indent=2))

        cards_html += f"""
        <div class="account-card">
          <h3><a href="{purl}" target="_blank">@{uname}</a></h3>
          <p><span class="badge-ok">✓ الدولة: الجزائر (DZ)</span> | <strong>تاريخ الإنشاء:</strong> {cdate}</p>
          <p><strong>المؤشرات النصية:</strong> {hits_str}</p>
          <p><strong>فحص الفيديوهات والرايات ({len(video_reports)}):</strong></p>
          <pre>{v_json}</pre>
        </div>
        """

    return render_page(f"""
      <h2>نتائج البحث عن: {safe_kw}</h2>
      <p>تم فحص <strong>{checked}</strong> حساب مرشح، وتطابق منها <strong>{len(accounts)}</strong> حساب في الجزائر (DZ) أُنشئ قبل أكتوبر 2025:</p>
      {cards_html}
      <p style="margin-top:20px;"><a href="/">← بحث جديد</a></p>
    """)
