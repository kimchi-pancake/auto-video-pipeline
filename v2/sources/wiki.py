"""
v2/sources/wiki.py
===================
위키백과 본문 + 위키미디어 커먼즈 이미지(라이선스 확인된 것만).

반환하는 모든 사실 자료에는 출처 URL·제목·확인일을 붙인다(사실 검증 엔진이 그대로 저장).
이미지는 커먼즈 extmetadata의 라이선스를 허용 목록과 대조하고, 아니면 버린다.
"""
from __future__ import annotations

import html
import re
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional

from utils.logger import get_logger
from v2.sources.http import get_json

logger = get_logger(__name__)
_COMMONS = "https://commons.wikimedia.org/w/api.php"

_SKIP_FILE = re.compile(
    r"(logo|icon|flag of|coat of arms|symbol|commons-|wiki|button|edit-|question|ambox|pictogram|disambig|"
    r"stub|portal|increase|decrease|steady|\.svg$|\.gif$|\.ogg$|\.ogv$|\.webm$|\.pdf$|\.tif)",
    re.IGNORECASE,
)
_OK_EXT = (".jpg", ".jpeg", ".png", ".webp")

# 허용: 퍼블릭 도메인, CC0, CC BY, CC BY-SA, 공공누리 1유형(KOGL Type 1)
_LICENSE_OK = re.compile(
    r"^(public domain|pd[-\s]|cc0|cc[-\s]?by(-sa)?[\s-]?[0-9.]*|attribution|kogl.*(type\s*)?1|공공누리)", re.IGNORECASE
)
_LICENSE_BAD = re.compile(r"(\bnc\b|-nc|\bnd\b|-nd|fair use|non-?free|all rights reserved|copyrighted)", re.IGNORECASE)


_PERSON_PHOTO = re.compile(r"(portrait|headshot|selfie|초상|인물 사진|프로필 사진|mr\.|ms\.|president|대통령|배우|가수)", re.IGNORECASE)


def _strip_html(s: str) -> str:
    s = re.sub(r"<[^>]+>", "", s or "")
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def license_ok(short_name: str) -> bool:
    s = (short_name or "").strip()
    if not s or _LICENSE_BAD.search(s):
        return False
    # 2026-11-18: CC BY-SA(동일조건변경허락)는 확대·블러 같은 변경물에 같은 조건을 요구해서 영상 전체에 번지는지
    # 해석이 갈린다 → 쓰지 않는다. 퍼블릭 도메인/CC0/CC BY/공공누리 1유형만.
    if re.search(r"(^|[\s-])sa([\s\d.]|$)|share\s*-?alike", s, re.IGNORECASE):
        return False
    return bool(_LICENSE_OK.search(s))


_POW = re.compile(r"(?<![\d.,])(\d{1,3})<sup[^>]*>\s*([-−–]?)(\d{1,3})\s*</sup>")
_KO_POW10 = {4: "1만", 5: "10만", 6: "100만", 7: "1000만", 8: "1억", 9: "10억", 10: "100억", 11: "1000억", 12: "1조", 13: "10조", 14: "100조", 15: "1000조"}


def _pow_text(m: re.Match, lang: str) -> str:
    base, neg, exp = m.group(1), bool(m.group(2)), int(m.group(3))
    scaled = re.search(r"[×x·*]\s*(</span>)?\s*$", m.string[max(0, m.start() - 20):m.start()])  # 4.2×10²² 꼴은 풀지 않는다
    if base == "10" and not neg and not scaled and exp in _KO_POW10:
        return _KO_POW10[exp] if lang == "ko" else f"{10 ** exp:,}"
    return f"{base}의 {'-' if neg else ''}{exp}제곱" if lang == "ko" else f"{base}^{'-' if neg else ''}{exp}"


def extract_to_text(raw: str, lang: str) -> str:
    """HTML 본문 → 글자. 평문 추출(explaintext)은 위첨자를 지워 10⁸을 108로 만들기 때문에 직접 변환한다."""
    t = _POW.sub(lambda m: _pow_text(m, lang), raw)
    t = re.sub(r"<(style|script|math)\b.*?</\1>", "", t, flags=re.S | re.I)
    t = re.sub(r"</(p|li|h[1-6]|dd|dt|tr|blockquote|div)>|<br\s*/?>", "\n", t, flags=re.I)
    t = html.unescape(re.sub(r"<[^>]+>", "", t)).replace("\xa0", " ")
    return re.sub(r"[ \t]*\n\s*", "\n", t).strip()


def _api(lang: str) -> str:
    return f"https://{lang}.wikipedia.org/w/api.php"


def fetch_article(title: str, lang: str = "ko") -> Optional[Dict]:
    """본문(plain text) 전체를 가져온다. 없는 제목이면 검색으로 한 번 더 시도한다."""
    for attempt_title in (title, None):
        t = attempt_title
        if t is None:
            hit = search_title(title, lang)
            if not hit:
                return None
            t = hit
        data = get_json(_api(lang), {
            "action": "query", "prop": "extracts|info", "exsectionformat": "plain",
            "redirects": 1, "inprop": "url", "titles": t, "format": "json", "formatversion": 2,
        })
        pages = data.get("query", {}).get("pages", [])
        if pages and not pages[0].get("missing") and pages[0].get("extract"):
            p = pages[0]
            return {
                "title": p["title"], "lang": lang, "url": p.get("fullurl") or f"https://{lang}.wikipedia.org/wiki/{p['title']}",
                "text": extract_to_text(p["extract"], lang), "fetched_at": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                "published": (p.get("touched") or "")[:10],
            }
    return None


def langlink(title: str, lang_from: str, lang_to: str) -> Optional[str]:
    """다른 언어판 문서 제목(예: 누리호 → Nuri (rocket)). 없으면 None."""
    data = get_json(_api(lang_from), {"action": "query", "prop": "langlinks", "lllang": lang_to, "lllimit": 1,
                                       "titles": title, "redirects": 1, "format": "json", "formatversion": 2})
    pages = data.get("query", {}).get("pages", [])
    ll = pages[0].get("langlinks") if pages else None
    return ll[0]["title"] if ll else None


def search_title(query: str, lang: str = "ko") -> Optional[str]:
    data = get_json(_api(lang), {"action": "query", "list": "search", "srsearch": query, "srlimit": 1, "format": "json", "formatversion": 2})
    hits = data.get("query", {}).get("search", [])
    return hits[0]["title"] if hits else None


def _article_file_titles(title: str, lang: str) -> List[str]:
    data = get_json(_api(lang), {"action": "query", "prop": "images", "imlimit": "max", "titles": title, "redirects": 1, "format": "json", "formatversion": 2})
    pages = data.get("query", {}).get("pages", [])
    return [i["title"] for p in pages for i in p.get("images", [])] if pages else []


def _imageinfo(file_titles: List[str], width: int = 1600) -> List[Dict]:
    out: List[Dict] = []
    for i in range(0, len(file_titles), 40):
        batch = file_titles[i:i + 40]
        data = get_json("https://commons.wikimedia.org/w/api.php", {
            "action": "query", "prop": "imageinfo", "titles": "|".join(batch), "format": "json", "formatversion": 2,
            "iiprop": "url|size|mime|extmetadata", "iiurlwidth": width,
            "iiextmetadatafilter": "LicenseShortName|Artist|ImageDescription|Credit|Restrictions|ObjectName|DateTimeOriginal",
        })
        for p in data.get("query", {}).get("pages", []):
            info = (p.get("imageinfo") or [None])[0]
            if not info or p.get("missing"):
                continue
            out.append({"file": p["title"], "info": info})
    return out


def _to_asset(entry: Dict) -> Optional[Dict]:
    f, info = entry["file"], entry["info"]
    if _SKIP_FILE.search(f) or not f.lower().endswith(_OK_EXT):
        return None
    if info.get("mime") not in ("image/jpeg", "image/png", "image/webp"):
        return None
    w, h = info.get("width", 0), info.get("height", 0)
    if w < 900 or h < 600:
        return None
    meta = info.get("extmetadata", {})
    lic = (meta.get("LicenseShortName", {}) or {}).get("value", "")
    if not license_ok(lic):
        return None
    if "trademark" in (meta.get("Restrictions", {}) or {}).get("value", "").lower():
        return None
    artist = _strip_html((meta.get("Artist", {}) or {}).get("value", "")) or _strip_html((meta.get("Credit", {}) or {}).get("value", ""))
    desc = _strip_html((meta.get("ImageDescription", {}) or {}).get("value", "")) or _strip_html((meta.get("ObjectName", {}) or {}).get("value", ""))
    if _PERSON_PHOTO.search(f + " " + desc):
        return None
    return {
        "file": f,
        "url": info.get("thumburl") or info.get("url"),
        "orig_url": info.get("url"),
        "page": info.get("descriptionurl"),
        "width": w, "height": h,
        "license": lic,
        "artist": artist[:120],
        "caption": (desc or f.replace("File:", "").rsplit(".", 1)[0])[:160],
    }


def article_images(title: str, lang: str = "ko", extra_lang: Optional[str] = "en", limit: int = 24) -> List[Dict]:
    """문서에 실린 이미지 중 라이선스가 허용되는 것. ko 문서에 사진이 적으면 en 문서에서 보충."""
    titles: List[str] = []
    for lg in [lang] + ([extra_lang] if extra_lang and extra_lang != lang else []):
        try:
            t = title if lg == lang else (search_title(title, lg) or title)
            titles += [x for x in _article_file_titles(t, lg) if x not in titles]
        except Exception:
            continue
        if len(titles) >= 12 and lg == lang:
            break
    titles = [t for t in titles if not _SKIP_FILE.search(t)][:60]
    assets = []
    seen = set()
    for e in _imageinfo(titles):
        a = _to_asset(e)
        if a and a["file"] not in seen:
            seen.add(a["file"])
            assets.append(a)
    return assets[:limit]


def commons_search_images(query: str, limit: int = 10) -> List[Dict]:
    """커먼즈 직접 검색(문서에 사진이 부족할 때 보충). 같은 라이선스 필터를 거친다."""
    data: Dict = {}
    for attempt in range(2):
        data = get_json(_COMMONS, {
            "action": "query", "list": "search", "srsearch": f"{query} filetype:bitmap", "srnamespace": 6, "srlimit": 20,
            "format": "json", "formatversion": 2,
        })
        if "error" not in data:
            break
        # 검색 서버가 붐비면 HTTP 200에 오류만 담아 준다(cirrussearch-too-busy-error). 예전엔 '사진 없음'으로 오해해
        # 도개 소재가 전부 탈락했다(2026-12-24). 한 번 더 해보고, 안 되면 호출부가 분류 목록으로 넘어간다.
        logger.warning("커먼즈 검색 오류(%d/2) '%s': %s", attempt + 1, query, data["error"].get("code"))
        if attempt == 0:
            time.sleep(4)
    titles = [h["title"] for h in data.get("query", {}).get("search", [])]
    out = []
    for e in _imageinfo(titles):
        a = _to_asset(e)
        if a:
            out.append(a)
    return out[:limit]


def _commons_category(title: str, lang: str = "ko") -> Optional[str]:
    """위키백과 문서 → 위키데이터 → 커먼즈 분류 이름(P373). 이름을 추측하지 않으므로 다른 대상의 사진이 섞이지 않는다."""
    pages = get_json(_api(lang), {"action": "query", "prop": "pageprops", "ppprop": "wikibase_item", "redirects": 1, "titles": title,
                                  "format": "json", "formatversion": 2}).get("query", {}).get("pages", [])
    item = ((pages[0].get("pageprops") or {}) if pages else {}).get("wikibase_item")
    if not item:
        return None
    claims = get_json("https://www.wikidata.org/w/api.php", {"action": "wbgetclaims", "entity": item, "property": "P373", "format": "json"})
    for c in (claims.get("claims") or {}).get("P373", []):
        value = ((c.get("mainsnak") or {}).get("datavalue") or {}).get("value")
        if value:
            return value
    return None


def commons_category_images(title: str, lang: str = "ko", limit: int = 12) -> List[Dict]:
    """문서와 연결된 커먼즈 분류의 사진. 검색 서버를 쓰지 않아 검색이 막혀도 동작한다. 같은 라이선스 필터를 거친다."""
    cat = _commons_category(title, lang)
    if not cat:
        return []

    def members(name: str) -> List[Dict]:
        return get_json(_COMMONS, {"action": "query", "list": "categorymembers", "cmtitle": f"Category:{name}", "cmtype": "file|subcat",
                                   "cmlimit": 200, "format": "json", "formatversion": 2}).get("query", {}).get("categorymembers", [])

    def usable(rows: List[Dict]) -> List[Dict]:
        files = [r["title"] for r in rows if r["ns"] == 6 and not _SKIP_FILE.search(r["title"])][:120]
        return [a for a in (_to_asset(e) for e in _imageinfo(files)) if a]

    rows = members(cat)
    found = usable(rows)
    for sub in [r["title"].split(":", 1)[1] for r in rows if r["ns"] == 14][:4]:
        if len(found) >= 4:
            break
        have = {a["file"] for a in found}
        found += [a for a in usable(members(sub)) if a["file"] not in have]
    if len(found) > limit:  # 연속 촬영한 비슷한 사진만 몰리지 않게 목록 전체에서 고르게 뽑는다
        found = [found[i * len(found) // limit] for i in range(limit)]
    return found


def credit_line(asset: Dict) -> str:
    who = asset.get("artist") or "작성자 미상"
    return f"사진: {who} / {asset.get('license','')} / {asset.get('page','')}"
