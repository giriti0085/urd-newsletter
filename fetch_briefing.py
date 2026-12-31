#!/usr/bin/env python3
"""정비사업 아침 뉴스레터 자동 수집 및 정적 HTML 생성 스크립트 (중복 병합·상세 요약판).

국토교통부(molit.go.kr)와 서울특별시(opengov.seoul.go.kr, news.seoul.go.kr)
보도자료 중 주택·정비·부서 관련 항목을 수집합니다.
해외 IP(GitHub Actions 등) 방화벽으로 공식 사이트가 connect timeout 될 경우
빠르게(5초) 넘기고 대한민국 정책브리핑(korea.kr) 및 Google News RSS(쿼리당 40건)를 수집합니다.

주요 기능:
1. 내용 기반 유사 기사 중복 제거(같은 날짜 및 인접 ±1일, 토큰/바이그램 Jaccard & 핵심 어절 겹침)
2. 중복 그룹 내 우선순위 보존(서울시·국토부 공식 원문 > 정책브리핑 > 충실한 요약/주요 언론사) 및 요약 보강
3. Google News 짧은 요약 시 원문 meta description / og:description / 첫 본문 <p>에서 상세 요약(180~380자) 안전 추출

사용법:
    python fetch_briefing.py               # 수집 + data/briefings.json 누적 + index.html 생성
    python fetch_briefing.py --dry-run     # 파일 덮어쓰기 없이 수집/필터/렌더링 테스트
    python fetch_briefing.py --render-only # 네트워크 요청 없이 기존 JSON으로 index.html만 재생성
"""

from __future__ import annotations

import argparse
import email.utils
import hashlib
import html as html_lib
import json
import logging
import re
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus, urljoin, urlparse

try:
    import requests
except ImportError:  # pragma: no cover
    requests = None

try:
    from bs4 import BeautifulSoup
except ImportError:  # pragma: no cover
    BeautifulSoup = None

try:
    import feedparser
except ImportError:  # pragma: no cover
    feedparser = None

# ---------------------------------------------------------------------------
# 경로 및 기본 설정
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent
DATA_PATH = BASE_DIR / "data" / "briefings.json"
TEMPLATE_PATH = BASE_DIR / "templates" / "index.html"
OUTPUT_HTML_PATH = BASE_DIR / "index.html"

KST = timezone(timedelta(hours=9))
RETENTION_DAYS = 30
# (connect timeout, read timeout): 방화벽 차단 시 불필요하게 오래 대기하지 않도록 5초로 단축
REQUEST_TIMEOUT = (5, 8)
# 원문 상세 요약 추출 시 빠른 타임아웃 및 1회 실행 최대 건수 제한
ARTICLE_FETCH_TIMEOUT = (3, 5)
MAX_ARTICLE_FETCHES = 20
SUMMARY_MIN_CHARS = 80
SUMMARY_TARGET_MAX_CHARS = 380
WEEKDAY_KO = ("월", "화", "수", "목", "금", "토", "일")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
}

# 공식 보도자료 게시판 주소 (개별 원문 URL 미확인 시 폴백 링크)
BOARD_URLS = {
    "국토교통부": "https://www.molit.go.kr/USR/NEWS/m_71/lst.jsp",
    "서울특별시": "https://opengov.seoul.go.kr/press/list",
    "정책브리핑": "https://www.korea.kr/briefing/pressReleaseList.do",
}

PRIMARY_OFFICIAL_DOMAINS = (
    "molit.go.kr",
    "seoul.go.kr",
)
SECONDARY_OFFICIAL_DOMAINS = (
    "korea.kr",
)
OFFICIAL_DOMAINS = PRIMARY_OFFICIAL_DOMAINS + SECONDARY_OFFICIAL_DOMAINS

TRUSTED_MEDIA = (
    "연합뉴스",
    "뉴시스",
    "뉴스1",
    "매일경제",
    "한국경제",
    "서울경제",
    "머니투데이",
    "헤럴드경제",
    "파이낸셜뉴스",
    "조선일보",
    "중앙일보",
    "동아일보",
    "한겨레",
    "경향신문",
    "KBS",
    "MBC",
    "SBS",
    "YTN",
)

# 대체 공식 RSS 목록 (대한민국 정책브리핑)
KOREA_KR_RSS_URLS = [
    "https://www.korea.kr/rss/pressrelease.xml",
    "https://www.korea.kr/rss/policy.xml",
]

# Google News RSS 검색 쿼리 (포괄 쿼리 + 부서·보도자료 전용 쿼리)
GOOGLE_NEWS_QUERIES = [
    (
        "서울특별시",
        "(site:seoul.go.kr OR 서울시) (주택실 OR 도시공간본부 OR 도시계획 OR 주택 OR 정비 OR 재개발 OR 재건축)",
    ),
    (
        "서울특별시",
        '"서울시" ("주택실" OR "도시공간본부" OR "주택공급")',
    ),
    (
        "국토교통부",
        "(site:molit.go.kr OR 국토교통부) (주택토지실 OR 주택정책 OR 주택공급 OR 주택정비 OR 주택기금 OR 주택 OR 정비 OR 재개발 OR 재건축)",
    ),
    (
        "국토교통부",
        '"국토교통부" ("보도자료" OR "주택토지실" OR "주택정비정책과" OR "주택공급정책과" OR "주택기금과")',
    ),
]

# 대분류 · 담당 부서 중심 키워드 필터
KEYWORDS = [
    # 공통 / 대분류
    "주택",
    "정비",
    "재개발",
    "재건축",
    "도시계획",
    "도시공간",
    "도심복합",
    "신속통합",
    "모아타운",
    "모아주택",
    "집수리",
    "임대주택",
    "공공임대",
    "백서",
    # 서울특별시 부서
    "주택실",
    "도시공간본부",
    "도시계획국",
    "주택정책실",
    # 국토교통부 부서 / 분야
    "주택토지실",
    "주택정책",
    "주택공급",
    "주택정비",
    "주택기금",
]

# 유사 기사 판별용 불용어 (기관명·보통명사 제외)
SIMILARITY_STOPWORDS = {
    "서울", "서울시", "서울특별시", "국토교통부", "국토부", "정부", "기자", "뉴스",
    "보도자료", "발표", "추진", "계획", "관련", "대한", "위한", "통해", "따라",
    "있도록", "있다", "한다", "된다", "밝혔다", "예정", "올해", "내년", "최근",
    "확대", "지원", "안내", "공식", "원문", "게시판", "확인", "버튼", "눌러",
    "상세", "내용", "첨부파일", "연결됩니다", "보도", "기반", "수집", "항목",
    "주택", "정비", "정비사업", "사업", "도시계획", "도시공간", "정책",
    "및", "등", "의", "을", "를", "이", "가", "은", "는", "에", "에서", "로", "으로",
}

BOILERPLATE_MARKERS = (
    "아래 '공식 원문 보기' 버튼을 눌러",
    "개별 공식 원문 URL이 확인되지 않아",
    "개별 원문 URL이 확인되지 않아",
    "공식 기관 도메인 원문으로 바로 연결됩니다",
    "공식 기관 보도자료 출처가 확인된 항목입니다",
    "언론 보도(",
    "버튼은 서울특별시 공식 보도자료 게시판",
    "버튼은 국토교통부 공식 보도자료 게시판",
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("urban_renewal_briefing")


# ---------------------------------------------------------------------------
# 공통 유틸리티
# ---------------------------------------------------------------------------
def now_kst() -> datetime:
    return datetime.now(KST)


def format_kst(dt: datetime | None = None) -> str:
    return (dt or now_kst()).strftime("%Y-%m-%d %H:%M KST")


def format_date_label(date_str: str) -> str:
    """'YYYY-MM-DD' -> 'M/D(요일)' 형식."""
    try:
        dt = datetime.strptime(date_str, "%Y-%m-%d")
        return f"{dt.month}/{dt.day}({WEEKDAY_KO[dt.weekday()]})"
    except ValueError:
        return date_str


def normalize_whitespace(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip()


def normalize_title_key(title: str) -> str:
    cleaned = html_lib.unescape(title or "")
    if " - " in cleaned:
        head, tail = cleaned.rsplit(" - ", 1)
        if head.strip() and tail.strip() and len(tail.strip()) <= 35:
            cleaned = head
    cleaned = cleaned.replace("…", "").replace("...", "")
    return re.sub(r"[^0-9A-Za-z가-힣]", "", cleaned.lower())


def strip_html(raw_html: str) -> str:
    if not raw_html:
        return ""
    unescaped = html_lib.unescape(raw_html)
    if BeautifulSoup is not None:
        return normalize_whitespace(BeautifulSoup(unescaped, "html.parser").get_text(" "))
    return normalize_whitespace(re.sub(r"<[^>]+>", " ", unescaped))


def _url_matches_domains(url: str, domains: tuple[str, ...]) -> bool:
    if not url or not url.startswith(("http://", "https://")):
        return False
    host = (urlparse(url).hostname or "").lower()
    return any(host == dom or host.endswith("." + dom) for dom in domains)


def is_primary_official_url(url: str) -> bool:
    return _url_matches_domains(url, PRIMARY_OFFICIAL_DOMAINS)


def is_secondary_official_url(url: str) -> bool:
    return _url_matches_domains(url, SECONDARY_OFFICIAL_DOMAINS)


def is_official_url(url: str) -> bool:
    return _url_matches_domains(url, OFFICIAL_DOMAINS)


def match_keywords(*texts: str) -> list[str]:
    joined = " ".join(t or "" for t in texts)
    matched: list[str] = []
    for kw in KEYWORDS:
        if kw in joined and kw not in matched:
            matched.append(kw)
    return matched


def parse_date_string(raw: str) -> str:
    """RFC 2822(RSS pubDate) 및 한국어/영문 날짜 표기를 KST 'YYYY-MM-DD'로 정규화."""
    if not raw:
        return now_kst().strftime("%Y-%m-%d")

    try:
        dt = email.utils.parsedate_to_datetime(raw)
        if dt is not None:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(KST).strftime("%Y-%m-%d")
    except (TypeError, ValueError, IndexError):
        pass

    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=KST)
        return dt.astimezone(KST).strftime("%Y-%m-%d")
    except ValueError:
        pass

    match = re.search(r"(20\d{2})[.\-/년\s]+(\d{1,2})[.\-/월\s]+(\d{1,2})", raw)
    if match:
        y, m, d = match.groups()
        return f"{int(y):04d}-{int(m):02d}-{int(d):02d}"

    return now_kst().strftime("%Y-%m-%d")


def parse_iso_date(date_str: str) -> datetime | None:
    try:
        return datetime.strptime(date_str, "%Y-%m-%d")
    except ValueError:
        return None


def make_item_id(agency: str, date_str: str, title: str) -> str:
    digest = hashlib.sha1(f"{agency}|{date_str}|{normalize_title_key(title)}".encode("utf-8")).hexdigest()[:12]
    return f"{agency[:2]}-{date_str.replace('-', '')}-{digest}"


# ---------------------------------------------------------------------------
# 요약 정제 및 원문 상세 요약 추출
# ---------------------------------------------------------------------------
def strip_leading_title(summary: str, title: str) -> str:
    """요약 앞부분에 제목과 똑같은 문구가 반복되면 깔끔하게 제거."""
    s = normalize_whitespace(summary)
    t = normalize_whitespace(title)
    if not s or not t:
        return s

    if s.startswith(t):
        s = s[len(t):].lstrip(" -–—·:.,/|\t")
    else:
        t_key = normalize_title_key(t)
        if t_key and len(t_key) >= 8:
            # 앞부분 첫 절/문장과 제목 핵심키가 같을 때 제거
            parts = re.split(r"(?<=[.!?])\s+|\s+-\s+", s, maxsplit=1)
            if len(parts) == 2 and normalize_title_key(parts[0]) == t_key:
                s = parts[1].strip()
    return s


def extract_summary_body(full_summary: str) -> str:
    """요약문에서 안내 문구(볼러플레이트)를 제외한 실제 내용 부분만 반환."""
    lines = [ln.strip() for ln in (full_summary or "").splitlines() if ln.strip()]
    body_lines = [ln for ln in lines if not any(marker in ln for marker in BOILERPLATE_MARKERS)]
    return "\n".join(body_lines).strip()


def format_multiline_summary(raw_text: str, max_chars: int = SUMMARY_TARGET_MAX_CHARS) -> str:
    """긴 본문을 읽기 좋은 2~4줄(약 180~380자)로 정리."""
    cleaned = normalize_whitespace(raw_text)
    if not cleaned:
        return ""
    if len(cleaned) > max_chars:
        cut = cleaned[:max_chars]
        # 문장 끝 또는 어절 경계에서 자르기
        last_period = max(cut.rfind(". "), cut.rfind("다."), cut.rfind("요."))
        if last_period >= int(max_chars * 0.55):
            cleaned = cut[: last_period + 1].rstrip()
        else:
            last_space = cut.rfind(" ")
            cleaned = (cut[:last_space] if last_space > 80 else cut).rstrip() + "…"

    # 문장 단위로 2~3개 문장씩 자연스럽게 줄바꿈(가독성 향상)
    sentences = [s.strip() for s in re.split(r"(?<=[.!?다])\s+", cleaned) if s.strip()]
    if len(sentences) >= 2:
        return "\n".join(sentences[:4])
    return cleaned


def extract_article_summary_from_html(html_text: str, title: str = "") -> str:
    """원문 HTML에서 meta description / og:description / 첫 본문 <p> 2~3문장 추출."""
    if not html_text or BeautifulSoup is None:
        return ""

    soup = BeautifulSoup(html_text, "html.parser")
    candidates: list[str] = []

    for attrs in ({"name": "description"}, {"property": "og:description"}, {"name": "twitter:description"}):
        meta = soup.find("meta", attrs=attrs)
        if meta and meta.get("content"):
            text = strip_leading_title(strip_html(str(meta["content"])), title)
            if len(text) >= 40:
                candidates.append(text)

    # 불필요 영역 제거 후 본문 <p> 수집
    for tag in soup.select("script, style, nav, header, footer, aside, form"):
        tag.decompose()

    paragraphs: list[str] = []
    for p in soup.find_all("p"):
        txt = normalize_whitespace(p.get_text(" "))
        if len(txt) < 35:
            continue
        if any(skip in txt for skip in ("무단전재", "재배포 금지", "저작권", "구독", "로그인", "이메일 주소", "Copyright")):
            continue
        txt = strip_leading_title(txt, title)
        if txt and txt not in paragraphs:
            paragraphs.append(txt)
        if len(" ".join(paragraphs)) >= SUMMARY_TARGET_MAX_CHARS or len(paragraphs) >= 3:
            break

    para_joined = " ".join(paragraphs).strip()
    if len(para_joined) >= 120:
        best = para_joined
    elif candidates:
        best = max(candidates, key=len)
        if len(best) < 100 and para_joined:
            best = f"{best} {para_joined}".strip()
    else:
        best = para_joined

    return format_multiline_summary(best, max_chars=SUMMARY_TARGET_MAX_CHARS)


def fetch_article_summary(url: str, title: str = "") -> str:
    """빠른 타임아웃((3, 5))으로 원문 페이지에서 상세 요약 추출 (실패 시 빈 문자열)."""
    if not url or not url.startswith(("http://", "https://")) or requests is None:
        return ""
    try:
        resp = requests.get(
            url,
            headers=HEADERS,
            timeout=ARTICLE_FETCH_TIMEOUT,
            allow_redirects=True,
        )
        resp.raise_for_status()
        content_type = (resp.headers.get("Content-Type") or "").lower()
        if "text/html" not in content_type and "xhtml" not in content_type:
            return ""
        if not resp.encoding or resp.encoding.lower() in {"iso-8859-1", "latin-1"}:
            resp.encoding = resp.apparent_encoding or "utf-8"
        return extract_article_summary_from_html(resp.text, title=title)
    except Exception as exc:
        logger.debug("원문 요약 추출 생략 (%s): %s", url, exc)
        return ""


def build_summary(
    raw_summary: str,
    agency: str,
    department: str,
    matched_kws: list[str],
    link_type: str,
    title: str = "",
    note_line: str = "",
) -> str:
    """제목 반복을 제거한 2~4줄 상세 요약 텍스트 생성."""
    cleaned = strip_leading_title(raw_summary, title)
    body = format_multiline_summary(cleaned, max_chars=SUMMARY_TARGET_MAX_CHARS)

    if len(body) >= 35:
        lines = [body]
    else:
        kw_text = ", ".join(matched_kws[:4]) if matched_kws else "정비사업"
        dept_text = department or agency
        lines = [f"{agency}({dept_text}) 관련 {kw_text} 소식입니다."]

    if note_line:
        lines.append(note_line)
    elif link_type == "direct":
        lines.append("아래 '공식 원문 보기' 버튼을 눌러 상세 내용과 첨부파일을 확인하세요.")
    else:
        lines.append("개별 공식 원문 URL이 확인되지 않아 해당 기관의 공식 보도자료 게시판으로 연결됩니다.")
    return "\n".join(lines)


def create_item(
    *,
    agency: str,
    department: str,
    title: str,
    date_str: str,
    raw_summary: str,
    keywords: list[str],
    link: str,
    link_type: str,
    source: str,
    note_line: str = "",
) -> dict[str, Any]:
    clean_title = normalize_whitespace(title)
    clean_dept = normalize_whitespace(department) or agency
    clean_link = (link or "").strip()
    resolved_link_type = link_type if clean_link.startswith("http") else "board"
    if not clean_link.startswith("http"):
        clean_link = BOARD_URLS.get(agency, BOARD_URLS["정책브리핑"])

    return {
        "id": make_item_id(agency, date_str, clean_title),
        "agency": agency,
        "department": clean_dept,
        "title": clean_title,
        "date": date_str,
        "summary": build_summary(
            raw_summary,
            agency,
            clean_dept,
            keywords,
            resolved_link_type,
            title=clean_title,
            note_line=note_line,
        ),
        "keywords": keywords[:6],
        "link_type": resolved_link_type,
        "link": clean_link,
        "source": source,
        "fetched_at": format_kst(),
    }


def safe_get(url: str, timeout: tuple[int, int] | int = REQUEST_TIMEOUT) -> requests.Response | None:
    if requests is None:
        logger.warning("requests 패키지가 설치되어 있지 않습니다.")
        return None
    try:
        resp = requests.get(url, headers=HEADERS, timeout=timeout)
        resp.raise_for_status()
        if not resp.encoding or resp.encoding.lower() in {"iso-8859-1", "latin-1"}:
            resp.encoding = resp.apparent_encoding or "utf-8"
        return resp
    except Exception as exc:
        logger.warning("요청 실패 (%s): %s", url, exc)
        return None


# ---------------------------------------------------------------------------
# 내용 기반 유사 기사 판별 및 공식 원문 최우선 병합
# ---------------------------------------------------------------------------
def _strip_korean_particle(token: str) -> str:
    """간단한 한국어 조사 접미사 제거(유사도 정밀도 향상)."""
    for suffix in ("으로", "에서", "에게", "부터", "까지", "처럼", "은", "는", "이", "가", "을", "를", "의", "에", "로", "와", "과", "도"):
        if len(token) > len(suffix) + 1 and token.endswith(suffix):
            return token[: -len(suffix)]
    return token


def tokenize_korean(text: str) -> set[str]:
    """불용어를 제외한 핵심 명사/숫자 어절 토큰 추출."""
    cleaned = html_lib.unescape(text or "")
    cleaned = cleaned.replace("…", " ").replace("...", " ")
    raw_tokens = re.findall(r"[0-9A-Za-z가-힣]{2,}", cleaned.lower())
    tokens: set[str] = set()
    for tok in raw_tokens:
        stem = _strip_korean_particle(tok)
        if len(stem) < 2:
            continue
        if stem in SIMILARITY_STOPWORDS or tok in SIMILARITY_STOPWORDS:
            continue
        tokens.add(stem)
    return tokens


def bigrams(tokens: set[str]) -> set[str]:
    if len(tokens) < 2:
        return set()
    sorted_t = sorted(tokens)
    return {f"{sorted_t[i]}_{sorted_t[i+1]}" for i in range(len(sorted_t) - 1)}


def jaccard_similarity(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def is_similar_item(item_a: dict[str, Any], date_a: str, item_b: dict[str, Any], date_b: str) -> bool:
    """같은 기관, 인접 ±1일 내에서 동일/유사 보도자료 여부를 판별."""
    if item_a.get("agency", "") != item_b.get("agency", ""):
        return False

    da = parse_iso_date(date_a)
    db = parse_iso_date(date_b)
    if da and db and abs((da - db).days) > 1:
        return False

    # 1) 비-게시판 원문 URL 일치
    link_a = (item_a.get("link") or "").strip()
    link_b = (item_b.get("link") or "").strip()
    is_board_a = item_a.get("link_type") == "board" or link_a in BOARD_URLS.values()
    is_board_b = item_b.get("link_type") == "board" or link_b in BOARD_URLS.values()
    if link_a and link_b and not is_board_a and not is_board_b and link_a == link_b:
        return True

    # 2) 정규화 제목 완전 일치
    title_a = item_a.get("title", "")
    title_b = item_b.get("title", "")
    tk_a = normalize_title_key(title_a)
    tk_b = normalize_title_key(title_b)
    if tk_a and tk_b and tk_a == tk_b:
        return True

    # 3) 핵심 제목 어절 겹침 (overlap coefficient >= 0.50 & 최소 2개 이상 핵심 어절 공유)
    t_tok_a = tokenize_korean(title_a)
    t_tok_b = tokenize_korean(title_b)
    if t_tok_a and t_tok_b:
        shared_title = t_tok_a & t_tok_b
        overlap_ratio = len(shared_title) / min(len(t_tok_a), len(t_tok_b))
        title_jaccard = jaccard_similarity(t_tok_a, t_tok_b)
        if len(shared_title) >= 2 and (overlap_ratio >= 0.50 or title_jaccard >= 0.42):
            return True

    # 4) 제목+요약 본문 토큰/바이그램 Jaccard 유사도 >= 0.42
    body_a = extract_summary_body(item_a.get("summary", ""))
    body_b = extract_summary_body(item_b.get("summary", ""))
    all_tok_a = tokenize_korean(f"{title_a} {body_a}")
    all_tok_b = tokenize_korean(f"{title_b} {body_b}")
    if len(all_tok_a & all_tok_b) >= 3:
        tok_sim = jaccard_similarity(all_tok_a, all_tok_b)
        bg_sim = jaccard_similarity(bigrams(all_tok_a), bigrams(all_tok_b))
        if tok_sim >= 0.42 or bg_sim >= 0.35:
            return True

    return False


def item_priority_score(item: dict[str, Any]) -> tuple[int, int, int, int]:
    """중복 그룹 내 대표 항목 선정 점수.

    1순위: seoul.go.kr / molit.go.kr 공식 원문 (tier 4)
    2순위: korea.kr 정책브리핑 공식 원문 (tier 3)
    3순위: 기존 샘플/수동 정제 요약 등 충실한 요약 항목 (tier 2)
    4순위: 신뢰도 높은 통신사/주요 언론사 (tier 1)
    동점 시 요약 본문 길이 -> 매칭 키워드 수 순.
    """
    link = (item.get("link") or "").strip()
    link_type = item.get("link_type", "")
    source = item.get("source", "")
    item_id = item.get("id", "")
    body_len = len(extract_summary_body(item.get("summary", "")))
    kw_count = len(item.get("keywords") or [])

    if link_type == "direct" and is_primary_official_url(link):
        tier = 4
    elif link_type == "direct" and is_secondary_official_url(link):
        tier = 3
    elif item_id.startswith("sample-") or (body_len >= 120 and "Google News" not in source):
        tier = 2
    elif any(media in source for media in TRUSTED_MEDIA):
        tier = 1
    else:
        tier = 0

    is_direct_bonus = 1 if link_type == "direct" else 0
    return (tier, is_direct_bonus, body_len, kw_count)


def merge_duplicate_pair(base: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    """두 중복 항목을 병합: 우선순위 높은 쪽의 메타/링크 유지 + 더 상세한 요약/키워드 보강."""
    if item_priority_score(incoming) > item_priority_score(base):
        winner, loser = dict(incoming), base
    else:
        winner, loser = dict(base), incoming

    # 요약 보강: 대표 기사의 본문 요약이 짧고 다른 기사 요약이 더 길고 충실하면 본문만 교체(안내줄은 대표 유지)
    w_lines = [ln.strip() for ln in (winner.get("summary") or "").splitlines() if ln.strip()]
    w_body = extract_summary_body(winner.get("summary", ""))
    l_body = extract_summary_body(loser.get("summary", ""))

    if len(l_body) > len(w_body) + 25:
        w_note_lines = [ln for ln in w_lines if any(marker in ln for marker in BOILERPLATE_MARKERS)]
        new_lines = [l_body] + w_note_lines
        winner["summary"] = "\n".join(new_lines)

    # 키워드 병합(최대 6개)
    merged_kws: list[str] = []
    for kw in (winner.get("keywords") or []) + (loser.get("keywords") or []):
        if kw not in merged_kws:
            merged_kws.append(kw)
    winner["keywords"] = merged_kws[:6]

    return winner


def deduplicate_dated_items(dated_items: list[tuple[str, dict[str, Any]]]) -> list[tuple[str, dict[str, Any]]]:
    """날짜 포함 항목 리스트[(date_str, item)]에 내용 기반 중복 제거 + 공식 우선 병합 수행."""
    # 공식 원문/충실한 항목을 먼저 배치해 대표 선정 안정성 향상
    ordered = sorted(dated_items, key=lambda pair: item_priority_score(pair[1]), reverse=True)
    kept: list[tuple[str, dict[str, Any]]] = []

    for date_str, item in ordered:
        matched_idx: int | None = None
        for idx, (k_date, k_item) in enumerate(kept):
            if is_similar_item(k_item, k_date, item, date_str):
                matched_idx = idx
                break

        if matched_idx is not None:
            k_date, k_item = kept[matched_idx]
            merged_item = merge_duplicate_pair(k_item, item)
            # 공식 원문이 포함된 날짜 유지 (둘 다 동급이면 먼저 선정된 날짜 유지)
            if item_priority_score(item) > item_priority_score(k_item):
                kept[matched_idx] = (date_str, merged_item)
            else:
                kept[matched_idx] = (k_date, merged_item)
        else:
            kept.append((date_str, dict(item)))

    return kept


def deduplicate_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """단순 item 리스트용 래퍼(date 필드 기준)."""
    pairs = [(item.get("date") or now_kst().strftime("%Y-%m-%d"), item) for item in items]
    merged_pairs = deduplicate_dated_items(pairs)
    result: list[dict[str, Any]] = []
    for d_str, item in merged_pairs:
        copied = dict(item)
        copied["date"] = d_str
        result.append(copied)
    return result


# ---------------------------------------------------------------------------
# 1차 공식 수집기: 국토교통부 / 서울특별시 (짧은 connect timeout 5초)
# ---------------------------------------------------------------------------
def fetch_molit_official() -> list[dict[str, Any]]:
    if BeautifulSoup is None:
        return []

    url = BOARD_URLS["국토교통부"]
    resp = safe_get(url)
    if resp is None:
        return []

    items: list[dict[str, Any]] = []
    soup = BeautifulSoup(resp.text, "html.parser")
    rows = soup.select("table.bd_tbl tbody tr, table tbody tr")

    for row in rows:
        link_el = row.select_one("td.bd_title a, a[href*='dtl.jsp']")
        if not link_el:
            continue
        title = normalize_whitespace(link_el.get_text(" "))
        if not title:
            continue
        row_text = normalize_whitespace(row.get_text(" "))
        kws = match_keywords(title, row_text)
        if not kws:
            continue

        href = (link_el.get("href") or "").strip()
        full_link = urljoin(url, href) if href and not href.startswith("javascript") else url
        link_type = "direct" if full_link != url and "dtl.jsp" in full_link else "board"
        date_str = parse_date_string(row_text)

        department = "국토교통부"
        for td in row.select("td"):
            txt = normalize_whitespace(td.get_text(" "))
            if any(token in txt for token in ("과", "실", "국", "단")) and len(txt) <= 25 and txt != title:
                department = txt
                break

        items.append(
            create_item(
                agency="국토교통부",
                department=department,
                title=title,
                date_str=date_str,
                raw_summary="",
                keywords=kws,
                link=full_link,
                link_type=link_type,
                source="국토교통부 공식 보도자료",
            )
        )

    logger.info("국토교통부 공식 게시판 수집: %d건", len(items))
    return items


def fetch_seoul_opengov() -> list[dict[str, Any]]:
    if BeautifulSoup is None:
        return []

    url = BOARD_URLS["서울특별시"]
    resp = safe_get(url)
    if resp is None:
        return []

    items: list[dict[str, Any]] = []
    soup = BeautifulSoup(resp.text, "html.parser")
    rows = soup.select("table tbody tr, ul.board-list li")

    for row in rows:
        link_el = row.select_one("a")
        if not link_el:
            continue
        title = normalize_whitespace(link_el.get_text(" "))
        if len(title) < 6:
            continue
        row_text = normalize_whitespace(row.get_text(" "))
        kws = match_keywords(title, row_text)
        if not kws:
            continue

        href = (link_el.get("href") or "").strip()
        full_link = urljoin(url, href) if href and not href.startswith("javascript") else url
        link_type = "direct" if full_link != url else "board"
        date_str = parse_date_string(row_text)

        department = "서울특별시"
        for td in row.select("td"):
            txt = normalize_whitespace(td.get_text(" "))
            if any(token in txt for token in ("과", "관", "국", "본부", "실")) and len(txt) <= 30 and txt != title:
                department = txt
                break

        items.append(
            create_item(
                agency="서울특별시",
                department=department,
                title=title,
                date_str=date_str,
                raw_summary="",
                keywords=kws,
                link=full_link,
                link_type=link_type,
                source="서울특별시 정보소통광장",
            )
        )

    logger.info("서울특별시 정보소통광장 수집: %d건", len(items))
    return items


def fetch_seoul_news() -> list[dict[str, Any]]:
    if BeautifulSoup is None:
        return []

    urls = [
        "https://news.seoul.go.kr/citybuild/news-all",
        "https://news.seoul.go.kr/gov/news-all",
    ]
    items: list[dict[str, Any]] = []

    for url in urls:
        resp = safe_get(url)
        if resp is None:
            continue
        soup = BeautifulSoup(resp.text, "html.parser")
        for item_el in soup.select("div.item, ul.list li, article"):
            link_el = item_el.select_one("a[href*='archives'], a")
            if not link_el:
                continue
            title = normalize_whitespace(link_el.get_text(" "))
            if len(title) < 8:
                continue
            block_text = normalize_whitespace(item_el.get_text(" "))
            kws = match_keywords(title, block_text)
            if not kws:
                continue
            href = (link_el.get("href") or "").strip()
            full_link = urljoin(url, href) if href and not href.startswith("javascript") else url
            link_type = "direct" if "archives" in full_link or full_link != url else "board"
            date_str = parse_date_string(block_text)

            items.append(
                create_item(
                    agency="서울특별시",
                    department="서울특별시",
                    title=title,
                    date_str=date_str,
                    raw_summary=block_text,
                    keywords=kws,
                    link=full_link,
                    link_type=link_type,
                    source="서울특별시 분야별 새소식",
                )
            )

    logger.info("서울특별시 새소식 수집: %d건", len(items))
    return items


# ---------------------------------------------------------------------------
# 2차 폴백 수집기: 대한민국 정책브리핑(korea.kr) RSS
# ---------------------------------------------------------------------------
def fetch_korea_kr_rss() -> list[dict[str, Any]]:
    if feedparser is None:
        logger.warning("feedparser 패키지가 설치되어 있지 않습니다.")
        return []

    items: list[dict[str, Any]] = []
    for rss_url in KOREA_KR_RSS_URLS:
        resp = safe_get(rss_url)
        if resp is None:
            continue
        try:
            feed = feedparser.parse(resp.content)
        except Exception as exc:
            logger.warning("RSS 파싱 실패 (%s): %s", rss_url, exc)
            continue

        for entry in getattr(feed, "entries", []):
            title = normalize_whitespace(getattr(entry, "title", ""))
            summary_raw = strip_html(getattr(entry, "summary", "") or getattr(entry, "description", ""))
            author = normalize_whitespace(getattr(entry, "author", ""))
            if not title:
                continue

            combined = f"{title} {summary_raw} {author}"
            kws = match_keywords(combined)
            if not kws:
                continue

            if "서울" in combined:
                agency = "서울특별시"
                department = author or "서울특별시 (정책브리핑 연동)"
            else:
                if not any(tag in combined for tag in ("국토교통부", "국토부", "주택토지실", "주택정책", "주택공급", "주택정비", "주택기금", "주택", "정비", "재건축", "재개발", "도심복합")):
                    continue
                agency = "국토교통부"
                department = author or "국토교통부 (정책브리핑 연동)"

            link = (getattr(entry, "link", "") or "").strip()
            pub_raw = getattr(entry, "published", "") or getattr(entry, "updated", "")
            date_str = parse_date_string(pub_raw)

            items.append(
                create_item(
                    agency=agency,
                    department=department,
                    title=title,
                    date_str=date_str,
                    raw_summary=summary_raw,
                    keywords=kws,
                    link=link or BOARD_URLS["정책브리핑"],
                    link_type="direct" if is_official_url(link) else "board",
                    source="대한민국 정책브리핑 RSS",
                )
            )

    logger.info("대한민국 정책브리핑 RSS 수집: %d건", len(items))
    return items


# ---------------------------------------------------------------------------
# 3차 핵심 폴백 수집기: Google News RSS (쿼리당 40건 + 상세 요약 추출)
# ---------------------------------------------------------------------------
def _extract_google_news_title_and_publisher(raw_title: str, raw_source_name: str = "") -> tuple[str, str]:
    title = normalize_whitespace(html_lib.unescape(raw_title))
    publisher = normalize_whitespace(raw_source_name)
    if " - " in title:
        head, tail = title.rsplit(" - ", 1)
        if head.strip() and tail.strip() and len(tail.strip()) <= 35:
            if not publisher:
                publisher = tail.strip()
            if tail.strip() == publisher:
                title = head.strip()
    return title, publisher


def _iter_rss_entries_from_xml(xml_bytes: bytes) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []

    if feedparser is not None:
        try:
            feed = feedparser.parse(xml_bytes)
            for entry in getattr(feed, "entries", []):
                src = getattr(entry, "source", None)
                src_name = ""
                src_url = ""
                if isinstance(src, dict):
                    src_name = src.get("title", "")
                    src_url = src.get("href", "")
                elif src is not None:
                    src_name = getattr(src, "title", "")
                    src_url = getattr(src, "href", "")
                entries.append(
                    {
                        "title": getattr(entry, "title", "") or "",
                        "link": getattr(entry, "link", "") or "",
                        "description": getattr(entry, "summary", "") or getattr(entry, "description", "") or "",
                        "published": getattr(entry, "published", "") or getattr(entry, "updated", "") or "",
                        "source_name": src_name or "",
                        "source_url": src_url or "",
                    }
                )
            if entries:
                return entries
        except Exception as exc:
            logger.warning("feedparser 파싱 실패, 표준 XML 파서로 재시도: %s", exc)

    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        logger.warning("Google News XML 파싱 실패: %s", exc)
        return []

    for item_el in root.findall(".//item"):
        source_el = item_el.find("source")
        entries.append(
            {
                "title": (item_el.findtext("title") or "").strip(),
                "link": (item_el.findtext("link") or "").strip(),
                "description": (item_el.findtext("description") or "").strip(),
                "published": (item_el.findtext("pubDate") or "").strip(),
                "source_name": (source_el.text or "").strip() if source_el is not None else "",
                "source_url": (source_el.attrib.get("url") or "").strip() if source_el is not None else "",
            }
        )
    return entries


def parse_google_news_xml(
    xml_bytes: bytes,
    agency: str,
    max_items: int = 40,
    enrich_summaries: bool = False,
) -> list[dict[str, Any]]:
    """Google News RSS XML 바이트를 파싱해 뉴스레터 항목 리스트로 변환."""
    raw_entries = _iter_rss_entries_from_xml(xml_bytes)
    items: list[dict[str, Any]] = []
    fetched_detail_count = 0

    for entry in raw_entries:
        title, publisher = _extract_google_news_title_and_publisher(
            entry.get("title", ""),
            entry.get("source_name", ""),
        )
        if not title:
            continue

        desc_text = strip_html(entry.get("description", ""))
        if publisher and desc_text.endswith(publisher):
            desc_text = desc_text[: -len(publisher)].strip()
        desc_text = strip_leading_title(desc_text, title)

        article_url = (entry.get("link") or "").strip()
        source_url = (entry.get("source_url") or "").strip()

        # 키워드 매칭
        kws = match_keywords(title, desc_text, publisher)
        if not kws:
            continue

        # 요약이 짧거나 제목과 거의 같을 때 원문에서 상세 요약(180~380자) 추출 시도
        if (
            enrich_summaries
            and fetched_detail_count < MAX_ARTICLE_FETCHES
            and article_url.startswith("http")
            and len(desc_text) < SUMMARY_MIN_CHARS
        ):
            fetched_detail_count += 1
            detailed = fetch_article_summary(article_url, title=title)
            if len(detailed) > len(desc_text):
                desc_text = detailed

        date_str = parse_date_string(entry.get("published", ""))

        if is_official_url(article_url):
            link = article_url
            link_type = "direct"
            source_label = f"{publisher} (공식 원문)" if publisher else f"{agency} 공식 원문"
            note_line = "공식 기관 도메인 원문으로 바로 연결됩니다."
            dept = publisher or agency
        elif is_official_url(source_url):
            link = article_url if article_url.startswith("http") else source_url
            link_type = "direct"
            source_label = f"{publisher} (Google News·공식)" if publisher else f"{agency} 공식 출처"
            note_line = "공식 기관 보도자료 출처가 확인된 항목입니다."
            dept = publisher or agency
        else:
            link = BOARD_URLS.get(agency, BOARD_URLS["정책브리핑"])
            link_type = "board"
            source_label = f"관련 보도: {publisher} (Google News)" if publisher else "관련 보도 (Google News RSS)"
            note_line = (
                f"언론 보도({publisher or '매체 미상'}) 기반 수집 항목으로, 버튼은 {agency} 공식 보도자료 게시판으로 연결됩니다."
            )
            dept = f"{agency} · {publisher}" if publisher else f"{agency} (관련 보도)"

        items.append(
            create_item(
                agency=agency,
                department=dept,
                title=title,
                date_str=date_str,
                raw_summary=desc_text,
                keywords=kws,
                link=link,
                link_type=link_type,
                source=source_label,
                note_line=note_line,
            )
        )
        if len(items) >= max_items:
            break

    return items


def fetch_google_news_rss(max_items_per_query: int = 40) -> list[dict[str, Any]]:
    """Google News RSS에서 국토교통부·서울특별시 정비사업 소식을 쿼리별 최대 40건 수집."""
    raw_items: list[dict[str, Any]] = []
    for agency, query in GOOGLE_NEWS_QUERIES:
        rss_url = (
            "https://news.google.com/rss/search"
            f"?q={quote_plus(query)}&hl=ko&gl=KR&ceid=KR:ko"
        )
        resp = safe_get(rss_url, timeout=REQUEST_TIMEOUT)
        if resp is None:
            continue
        parsed = parse_google_news_xml(
            resp.content,
            agency=agency,
            max_items=max_items_per_query,
            enrich_summaries=True,
        )
        logger.info("Google News RSS 쿼리 수집 (%s): %d건", agency, len(parsed))
        raw_items.extend(parsed)

    deduped = deduplicate_items(raw_items)
    logger.info("Google News RSS 중복 병합 후 합계: %d건 (원본 %d건)", len(deduped), len(raw_items))
    return deduped


# ---------------------------------------------------------------------------
# 데이터 병합, 내용 기반 중복 제거, 30일 유지
# ---------------------------------------------------------------------------
def load_existing_data() -> dict[str, Any]:
    if not DATA_PATH.exists():
        return {"updated_at": format_kst(), "retention_days": RETENTION_DAYS, "days": []}
    try:
        return json.loads(DATA_PATH.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("기존 데이터 로드 실패, 새로 시작합니다: %s", exc)
        return {"updated_at": format_kst(), "retention_days": RETENTION_DAYS, "days": []}


def merge_and_prune(existing: dict[str, Any], new_items: list[dict[str, Any]]) -> tuple[dict[str, Any], int]:
    """기존 데이터와 새 항목 전체에 내용 기반 중복 제거 + 공식 원문 우선 병합 + 최근 30일 유지."""
    cutoff_date = (now_kst() - timedelta(days=RETENTION_DAYS - 1)).strftime("%Y-%m-%d")

    existing_pairs: list[tuple[str, dict[str, Any]]] = []
    for day in existing.get("days", []):
        d_str = day.get("date", "")
        if d_str < cutoff_date:
            continue
        for item in day.get("items", []):
            existing_pairs.append((d_str, dict(item)))

    new_pairs: list[tuple[str, dict[str, Any]]] = []
    for raw_item in new_items:
        item_copy = dict(raw_item)
        d_str = item_copy.pop("date", now_kst().strftime("%Y-%m-%d"))
        if d_str < cutoff_date:
            continue
        new_pairs.append((d_str, item_copy))

    before_count = len(existing_pairs)
    merged_pairs = deduplicate_dated_items(existing_pairs + new_pairs)
    added_delta = max(0, len(merged_pairs) - before_count)

    by_date: dict[str, list[dict[str, Any]]] = {}
    for d_str, item in merged_pairs:
        by_date.setdefault(d_str, []).append(item)

    sorted_days = [
        {
            "date": d_str,
            "label": format_date_label(d_str),
            "items": sorted(by_date[d_str], key=item_priority_score, reverse=True),
        }
        for d_str in sorted(by_date.keys(), reverse=True)
    ]

    merged = {
        "updated_at": format_kst(),
        "retention_days": RETENTION_DAYS,
        "days": sorted_days,
    }
    return merged, added_delta


# ---------------------------------------------------------------------------
# 정적 HTML 렌더링
# ---------------------------------------------------------------------------
def render_html(data: dict[str, Any]) -> str:
    if not TEMPLATE_PATH.exists():
        raise FileNotFoundError(f"템플릿 파일을 찾을 수 없습니다: {TEMPLATE_PATH}")

    template = TEMPLATE_PATH.read_text(encoding="utf-8")
    json_payload = json.dumps(data, ensure_ascii=False, indent=2).replace("</", "<\\/")
    html = template.replace("__BRIEFING_DATA_JSON__", json_payload)
    html = html.replace("__UPDATED_AT__", str(data.get("updated_at", format_kst())))
    return html


def save_outputs(data: dict[str, Any], html: str) -> None:
    DATA_PATH.parent.mkdir(parents=True, exist_ok=True)
    DATA_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    OUTPUT_HTML_PATH.write_text(html, encoding="utf-8")
    logger.info("저장 완료: %s, %s", DATA_PATH.relative_to(BASE_DIR), OUTPUT_HTML_PATH.relative_to(BASE_DIR))


# ---------------------------------------------------------------------------
# 메인 실행
# ---------------------------------------------------------------------------
def collect_all() -> list[dict[str, Any]]:
    collected: list[dict[str, Any]] = []

    molit_items = fetch_molit_official()
    collected.extend(molit_items)

    seoul_items = fetch_seoul_opengov()
    if not seoul_items:
        seoul_items = fetch_seoul_news()
    collected.extend(seoul_items)

    if not molit_items or not seoul_items:
        logger.info("공식 사이트 수집 결과가 부족해 대한민국 정책브리핑 RSS 폴백을 시도합니다.")
        korea_items = fetch_korea_kr_rss()
        collected.extend(korea_items)

        has_molit = any(i.get("agency") == "국토교통부" for i in collected)
        has_seoul = any(i.get("agency") == "서울특별시" for i in collected)
        if not has_molit or not has_seoul:
            logger.info("정책브리핑 RSS도 차단/부족하여 Google News RSS 폴백을 실행합니다.")
            collected.extend(fetch_google_news_rss())

    return collected


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="정비사업 아침 뉴스레터 수집 및 렌더링 스크립트")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="파일을 덮어쓰지 않고 수집·병합·HTML 렌더링 검증만 수행합니다.",
    )
    parser.add_argument(
        "--render-only",
        action="store_true",
        help="외부 사이트 수집을 건너뛰고 기존 data/briefings.json으로 index.html만 생성합니다.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    existing = load_existing_data()

    if args.render_only:
        logger.info("렌더링 전용 모드(--render-only)로 index.html을 생성합니다.")
        html = render_html(existing)
        if args.dry_run:
            logger.info("[DRY-RUN] 렌더링 길이: %d bytes (파일 미저장)", len(html.encode("utf-8")))
        else:
            OUTPUT_HTML_PATH.write_text(html, encoding="utf-8")
            logger.info("index.html 생성 완료: %s", OUTPUT_HTML_PATH)
        return 0

    new_items = collect_all()
    old_total = sum(len(d.get("items", [])) for d in existing.get("days", []))
    merged, _ = merge_and_prune(existing, new_items)
    new_total = sum(len(d.get("items", [])) for d in merged.get("days", []))
    changed = (new_total != old_total) or bool(new_items)

    html = render_html(merged)
    total_days = len(merged.get("days", []))
    logger.info("집계 결과: 총 %d일 %d건 (기존 %d건)", total_days, new_total, old_total)

    if args.dry_run:
        logger.info("[DRY-RUN] 파일 저장 생략 (렌더링 HTML 크기: %d bytes)", len(html.encode("utf-8")))
        return 0

    if changed or not OUTPUT_HTML_PATH.exists():
        save_outputs(merged, html)
    else:
        logger.info("변경된 내용이 없어 기존 data/briefings.json과 index.html을 유지합니다.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
