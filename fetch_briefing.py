#!/usr/bin/env python3
"""정비사업 아침 뉴스레터 자동 수집 및 정적 HTML 생성 스크립트 (Google News RSS 지원판).

국토교통부(molit.go.kr)와 서울특별시(opengov.seoul.go.kr, news.seoul.go.kr)
보도자료 중 정비사업 관련 키워드가 포함된 항목을 수집합니다.
해외 IP(GitHub Actions 등) 방화벽으로 공식 사이트가 connect timeout 될 경우
빠르게(5초) 넘기고 대한민국 정책브리핑(korea.kr) 및 Google News RSS를 수집합니다.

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

OFFICIAL_DOMAINS = (
    "molit.go.kr",
    "seoul.go.kr",
    "korea.kr",
)

# 대체 공식 RSS 목록 (대한민국 정책브리핑)
KOREA_KR_RSS_URLS = [
    "https://www.korea.kr/rss/pressrelease.xml",
    "https://www.korea.kr/rss/policy.xml",
]

# Google News RSS 검색 쿼리 (해외 IP에서도 정상 접속 가능)
GOOGLE_NEWS_QUERIES = [
    # 서울특별시: 포괄 쿼리 + 부서 전용 쿼리
    (
        "서울특별시",
        "(site:seoul.go.kr OR 서울시) (주택실 OR 도시공간본부 OR 도시계획 OR 주택 OR 정비 OR 재개발 OR 재건축)",
    ),
    (
        "서울특별시",
        '"서울시" ("주택실" OR "도시공간본부" OR "주택공급")',
    ),
    # 국토교통부: 포괄 쿼리 + 부서·보도자료 전용 쿼리
    (
        "국토교통부",
        "(site:molit.go.kr OR 국토교통부) (주택토지실 OR 주택정책 OR 주택공급 OR 주택정비 OR 주택기금 OR 주택 OR 정비 OR 재개발 OR 재건축)",
    ),
    (
        "국토교통부",
        '"국토교통부" ("보도자료" OR "주택토지실" OR "주택정비정책과" OR "주택공급정책과" OR "주택기금과")',
    ),
]

# 정비사업 키워드 필터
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
    # 끝부분 언론사 접미사(" - 언론사") 제거
    if " - " in cleaned:
        head, tail = cleaned.rsplit(" - ", 1)
        if head.strip() and tail.strip() and len(tail.strip()) <= 35:
            cleaned = head
    # 말줄임표(..., …) 및 공백·특수문자 제거 후 소문자 정규화
    cleaned = cleaned.replace("…", "").replace("...", "")
    return re.sub(r"[^0-9A-Za-z가-힣]", "", cleaned.lower())


def strip_html(raw_html: str) -> str:
    if not raw_html:
        return ""
    unescaped = html_lib.unescape(raw_html)
    if BeautifulSoup is not None:
        return normalize_whitespace(BeautifulSoup(unescaped, "html.parser").get_text(" "))
    return normalize_whitespace(re.sub(r"<[^>]+>", " ", unescaped))


def is_official_url(url: str) -> bool:
    if not url or not url.startswith(("http://", "https://")):
        return False
    host = (urlparse(url).hostname or "").lower()
    return any(host == dom or host.endswith("." + dom) for dom in OFFICIAL_DOMAINS)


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

    # 1) RFC 2822 / Google News RSS pubDate 우선 파싱 (UTC/GMT -> KST 변환)
    try:
        dt = email.utils.parsedate_to_datetime(raw)
        if dt is not None:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(KST).strftime("%Y-%m-%d")
    except (TypeError, ValueError, IndexError):
        pass

    # 2) ISO 8601 형식 시도
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=KST)
        return dt.astimezone(KST).strftime("%Y-%m-%d")
    except ValueError:
        pass

    # 3) 일반 YYYY-MM-DD / YYYY.MM.DD / YYYY년 M월 D일 패턴
    match = re.search(r"(20\d{2})[.\-/년\s]+(\d{1,2})[.\-/월\s]+(\d{1,2})", raw)
    if match:
        y, m, d = match.groups()
        return f"{int(y):04d}-{int(m):02d}-{int(d):02d}"

    return now_kst().strftime("%Y-%m-%d")


def make_item_id(agency: str, date_str: str, title: str) -> str:
    digest = hashlib.sha1(f"{agency}|{date_str}|{normalize_title_key(title)}".encode("utf-8")).hexdigest()[:12]
    return f"{agency[:2]}-{date_str.replace('-', '')}-{digest}"


def build_summary(
    raw_summary: str,
    agency: str,
    department: str,
    matched_kws: list[str],
    link_type: str,
    note_line: str = "",
) -> str:
    """2~4줄 분량의 깔끔한 요약 텍스트 생성."""
    cleaned = normalize_whitespace(raw_summary)
    if len(cleaned) >= 35:
        clipped = cleaned[:260].rstrip()
        if len(cleaned) > 260:
            clipped += "…"
        lines = [clipped]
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
        "summary": build_summary(raw_summary, agency, clean_dept, keywords, resolved_link_type, note_line=note_line),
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
# 1차 공식 수집기: 국토교통부 / 서울특별시 (짧은 connect timeout 5초)
# ---------------------------------------------------------------------------
def fetch_molit_official() -> list[dict[str, Any]]:
    """국토교통부 보도자료 게시판 스크래핑."""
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
    """서울특별시 정보소통광장 보도자료 수집."""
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
    """서울특별시 분야별 새소식(news.seoul.go.kr) 보조 수집."""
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
    """대한민국 정책브리핑 공식 RSS에서 국토교통부·서울시 관련 정비사업 기사 수집."""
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
# 3차 핵심 폴백 수집기: Google News RSS (해외 IP 방화벽 우회, GitHub Actions 안정 동작)
# ---------------------------------------------------------------------------
def _extract_google_news_title_and_publisher(raw_title: str, raw_source_name: str = "") -> tuple[str, str]:
    """Google News 제목 끝의 ' - 언론사명' 접미사를 깔끔하게 분리."""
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
    """feedparser가 있을 때 우선 사용하고, 없으면 표준 라이브러리 ElementTree로 파싱."""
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


def parse_google_news_xml(xml_bytes: bytes, agency: str, max_items: int = 40) -> list[dict[str, Any]]:
    """Google News RSS XML 바이트를 파싱해 뉴스레터 항목 리스트로 변환."""
    raw_entries = _iter_rss_entries_from_xml(xml_bytes)
    items: list[dict[str, Any]] = []

    for entry in raw_entries:
        title, publisher = _extract_google_news_title_and_publisher(
            entry.get("title", ""),
            entry.get("source_name", ""),
        )
        if not title:
            continue

        desc_text = strip_html(entry.get("description", ""))
        # Google News description에 제목·언론사명이 그대로 반복되는 경우 제거
        if publisher and desc_text.endswith(publisher):
            desc_text = desc_text[: -len(publisher)].strip()
        if desc_text == title:
            desc_text = ""

        kws = match_keywords(title, desc_text, publisher)
        if not kws:
            continue

        article_url = (entry.get("link") or "").strip()
        source_url = (entry.get("source_url") or "").strip()
        date_str = parse_date_string(entry.get("published", ""))

        # 원문 또는 출처 도메인이 공식 도메인(molit.go.kr, seoul.go.kr, korea.kr)인지 판별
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
            # 기존 templates/index.html의 '보도자료 게시판' 배지/버튼과 정확히 일치하도록 공식 게시판 연결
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


def deduplicate_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """URL 및 정규화 제목(공백·특수문자·말줄임·언론사 접미사 제거) 기준 중복 제거."""
    deduped: list[dict[str, Any]] = []
    seen_titles: set[tuple[str, str, str]] = set()
    seen_urls: set[str] = set()

    for item in items:
        agency = item.get("agency", "")
        date_str = item.get("date", "")
        title_key = normalize_title_key(item.get("title", ""))
        link = (item.get("link") or "").strip()
        is_board = item.get("link_type") == "board" or link in BOARD_URLS.values()

        if title_key and (agency, date_str, title_key) in seen_titles:
            continue
        if link and not is_board and link in seen_urls:
            continue

        if title_key:
            seen_titles.add((agency, date_str, title_key))
        if link and not is_board:
            seen_urls.add(link)
        deduped.append(item)

    return deduped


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
        parsed = parse_google_news_xml(resp.content, agency=agency, max_items=max_items_per_query)
        logger.info("Google News RSS 쿼리 수집 (%s): %d건", agency, len(parsed))
        raw_items.extend(parsed)

    deduped = deduplicate_items(raw_items)
    logger.info("Google News RSS 중복 제거 후 합계: %d건 (원본 %d건)", len(deduped), len(raw_items))
    return deduped


# ---------------------------------------------------------------------------
# 데이터 병합, 중복 제거, 30일 유지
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
    """기존 날짜별 데이터에 새 항목을 병합하고 중복 제거 및 최근 30일 유지."""
    cutoff_date = (now_kst() - timedelta(days=RETENTION_DAYS - 1)).strftime("%Y-%m-%d")
    by_date: dict[str, list[dict[str, Any]]] = {}
    seen_keys: set[tuple[str, str, str]] = set()
    seen_links: set[str] = set()

    def register(date_str: str, item: dict[str, Any]) -> bool:
        if date_str < cutoff_date:
            return False
        key = (date_str, item.get("agency", ""), normalize_title_key(item.get("title", "")))
        link = (item.get("link") or "").strip()
        is_board_link = item.get("link_type") == "board" or link in BOARD_URLS.values()

        if key in seen_keys:
            return False
        if link and not is_board_link and link in seen_links:
            return False

        seen_keys.add(key)
        if link and not is_board_link:
            seen_links.add(link)
        by_date.setdefault(date_str, []).append(item)
        return True

    for day in existing.get("days", []):
        d_str = day.get("date", "")
        for item in day.get("items", []):
            register(d_str, item)

    added_count = 0
    for raw_item in new_items:
        item_copy = dict(raw_item)
        d_str = item_copy.pop("date", now_kst().strftime("%Y-%m-%d"))
        if register(d_str, item_copy):
            added_count += 1

    sorted_days = [
        {
            "date": d_str,
            "label": format_date_label(d_str),
            "items": by_date[d_str],
        }
        for d_str in sorted(by_date.keys(), reverse=True)
    ]

    merged = {
        "updated_at": format_kst(),
        "retention_days": RETENTION_DAYS,
        "days": sorted_days,
    }
    return merged, added_count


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

    # 공식 사이트 중 하나라도 비어 있으면 정책브리핑 RSS -> Google News RSS 순으로 폴백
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
    merged, added_count = merge_and_prune(existing, new_items)
    html = render_html(merged)

    total_days = len(merged.get("days", []))
    total_items = sum(len(d.get("items", [])) for d in merged.get("days", []))
    logger.info("집계 결과: 신규 추가 %d건 / 총 %d일 %d건", added_count, total_days, total_items)

    if args.dry_run:
        logger.info("[DRY-RUN] 파일 저장 생략 (렌더링 HTML 크기: %d bytes)", len(html.encode("utf-8")))
        return 0

    if added_count > 0 or not OUTPUT_HTML_PATH.exists():
        save_outputs(merged, html)
    else:
        logger.info("신규 보도자료가 없어 기존 data/briefings.json과 index.html을 유지합니다.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
