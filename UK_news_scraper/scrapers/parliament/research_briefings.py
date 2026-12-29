from __future__ import annotations

import html
import os
import re
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from time import monotonic
from typing import Any
from urllib.parse import urlencode, urljoin

from bs4 import BeautifulSoup, Tag

from ...external_schemas import validate_parliament_api_payload
from ...http.async_client import current_request_deadline, get_json, get_text, request_deadline, trace_requests
from ...models import EndpointObservation, ParliamentBriefing, SourceHealth
from ...performance import submit, timed
from ...rss import parse_feed
from ...standard_time import now_utc
from ..ministry.utils.date import parse_datetime_text, parse_feed_datetime
from ..ministry.utils.text import clean_text

BASE_URL = "https://lda.data.parliament.uk/researchbriefings.json"
LORDS_SCIENCE_TECHNOLOGY_URL = (
    "https://lordslibrary.parliament.uk/topic/science-environment/science-environment-science-technology/"
)
TOPIC_ARCHIVE_SOURCES = (
    (
        "House of Lords Library Science & Technology",
        LORDS_SCIENCE_TECHNOLOGY_URL,
        "House of Lords",
        "House of Lords Library",
    ),
    (
        "House of Commons Library Technology",
        "https://commonslibrary.parliament.uk/topic/science/technology/",
        "House of Commons",
        "House of Commons Library",
    ),
    (
        "House of Commons Library Sciences",
        "https://commonslibrary.parliament.uk/topic/science/sciences/",
        "House of Commons",
        "House of Commons Library",
    ),
)
RSS_SOURCES = {
    "House of Commons Library": "https://commonslibrary.parliament.uk/research-briefings/feed/",
    "House of Lords Library": "https://lordslibrary.parliament.uk/research-briefings/feed/",
    "Parliamentary Office of Science and Technology": "https://post.parliament.uk/feed/",
}
CHAMBERS = {
    "House of Commons Library": "House of Commons",
    "House of Lords Library": "House of Lords",
    "Parliamentary Office of Science and Technology": "POST",
}
ID_RE = re.compile(r"\b(?:CBP|SN|LLN|POST-PN|POSTNOTE|POSTBRIEF)-?\d+\b", re.IGNORECASE)
PDF_RE = re.compile(r"https?://[^\s\"'<>]+\.pdf(?:\?[^\s\"'<>]*)?", re.IGNORECASE)


@dataclass
class ParliamentFetchResult:
    items: list[ParliamentBriefing]
    source_mode: str
    warnings: list[str] = field(default_factory=list)
    successful_sources: list[str] = field(default_factory=list)
    failed_sources: list[str] = field(default_factory=list)
    source_health: list[SourceHealth] = field(default_factory=list)

    @property
    def all_successful(self) -> bool:
        if not self.source_health:
            return not self.failed_sources
        return all(health.success and not health.warning for health in self.source_health if health.critical)

    @property
    def has_usable_data(self) -> bool:
        return bool(self.items)


def _traced_fetch(
    fn: Callable[..., list[ParliamentBriefing]],
    *args: Any,
    _request_deadline: float | None = None,
    **kwargs: Any,
) -> tuple[list[ParliamentBriefing], tuple[EndpointObservation, ...], Exception | None]:
    with request_deadline(_request_deadline), trace_requests() as observations:
        try:
            items = fn(*args, **kwargs)
        except Exception as error:
            return [], tuple(observations), error
        return items, tuple(observations), None


def fetch_parliament_briefings(
    since: datetime,
    page_size: int = 500,
    max_pages: int = 20,
) -> ParliamentFetchResult:
    warnings: list[str] = []
    successful_sources: list[str] = []
    failed_sources: list[str] = []
    source_health: list[SourceHealth] = []
    deadline = current_request_deadline()
    if os.environ.get("UK_PARLIAMENT_TRY_API") == "1":
        started_at = monotonic()
        api_items, api_endpoints, api_error = _traced_fetch(
            _fetch_api, since, page_size=page_size, max_pages=max_pages, _request_deadline=deadline
        )
        try:
            if api_error is not None:
                raise api_error
            if not api_items:
                raise RuntimeError("API 未回傳指定期間內的 research briefings")
            print(f"[info] UK Parliament Research Briefings API：{len(api_items)} 筆")
            successful_sources.append("Research Briefings API")
            source_health.append(
                _source_health(
                    "Research Briefings API",
                    False,
                    True,
                    api_items,
                    monotonic() - started_at,
                    since=since,
                    endpoints=api_endpoints,
                )
            )
            _extend_with_topic_archives(api_items, since, warnings, successful_sources, failed_sources, source_health)
            return ParliamentFetchResult(
                items=_dedupe(api_items),
                source_mode="Research Briefings API + official topic archives",
                warnings=warnings,
                successful_sources=successful_sources,
                failed_sources=failed_sources,
                source_health=source_health,
            )
        except Exception as exc:
            warning = f"Research Briefings API 無法使用，改抓官方 RSS：{exc}"
            warnings.append(warning)
            failed_sources.append("Research Briefings API")
            source_health.append(
                _source_health(
                    "Research Briefings API",
                    False,
                    False,
                    [],
                    monotonic() - started_at,
                    warning,
                    since=since,
                    endpoints=api_endpoints,
                )
            )
            print(f"[warn] {warning}")
    else:
        print("[info] UK Parliament Research Briefings：使用官方 RSS（API 健康檢查已停用）")

    items: list[ParliamentBriefing] = []
    # Each official feed is independent.  Fetching them serially adds their
    # network waits together, while parallel reads preserve the same records.
    with ThreadPoolExecutor(max_workers=len(RSS_SOURCES)) as executor:
        futures = {
            publisher: (
                submit(executor, _traced_fetch, _fetch_rss, publisher, feed_url, since, _request_deadline=deadline),
                monotonic(),
            )
            for publisher, feed_url in RSS_SOURCES.items()
        }
        for publisher in RSS_SOURCES:
            future, started_at = futures[publisher]
            endpoints: tuple[EndpointObservation, ...] = ()
            try:
                feed_items, endpoints, error = future.result()
                if error is not None:
                    raise error
            except Exception as exc:
                warning = f"{publisher} RSS 讀取失敗：{exc}"
                warnings.append(warning)
                failed_sources.append(f"{publisher} RSS")
                source_health.append(
                    _source_health(
                        f"{publisher} RSS",
                        True,
                        False,
                        [],
                        monotonic() - started_at,
                        warning,
                        since=since,
                        endpoints=endpoints,
                    )
                )
                print(f"[warn] {warning}")
                continue
            print(f"[info] {publisher} RSS：{len(feed_items)} 筆")
            successful_sources.append(f"{publisher} RSS")
            source_health.append(
                _source_health(
                    f"{publisher} RSS",
                    True,
                    True,
                    feed_items,
                    monotonic() - started_at,
                    minimum=1,
                    since=since,
                    maximum_age_days=14,
                    endpoints=endpoints,
                )
            )
            items.extend(feed_items)
    _extend_with_topic_archives(items, since, warnings, successful_sources, failed_sources, source_health)
    return ParliamentFetchResult(
        items=_dedupe(items),
        source_mode="Official RSS + official topic archives",
        warnings=warnings,
        successful_sources=successful_sources,
        failed_sources=failed_sources,
        source_health=source_health,
    )


def _extend_with_topic_archives(
    items: list[ParliamentBriefing],
    since: datetime,
    warnings: list[str],
    successful_sources: list[str],
    failed_sources: list[str],
    source_health: list[SourceHealth],
) -> None:
    with ThreadPoolExecutor(max_workers=len(TOPIC_ARCHIVE_SOURCES)) as executor:
        futures = {
            label: (
                submit(executor,
                    _traced_fetch,
                    _fetch_topic_archive,
                    since,
                    archive_url=archive_url,
                    chamber=chamber,
                    publisher=publisher,
                    _request_deadline=current_request_deadline(),
                ),
                monotonic(),
            )
            for label, archive_url, chamber, publisher in TOPIC_ARCHIVE_SOURCES
        }
        for label, archive_url, _, publisher in TOPIC_ARCHIVE_SOURCES:
            future, started_at = futures[label]
            endpoints: tuple[EndpointObservation, ...] = ()
            try:
                topic_items, endpoints, error = future.result()
                if error is not None:
                    raise error
            except Exception as exc:
                archive_warning = f"{label} 主題頁讀取失敗：{exc}"
                feed_url = f"{archive_url}feed/"
                with trace_requests() as feed_observations:
                    try:
                        topic_items = _fetch_rss(publisher, feed_url, since, document_type="Topic publication")
                    except Exception as feed_error:
                        warning = f"{archive_warning}；官方主題 RSS 讀取失敗：{feed_error}"
                        warnings.append(warning)
                        failed_sources.append(f"{label} topic archive")
                        source_health.append(
                            _source_health(
                                f"{label} topic archive", False, False, [], monotonic() - started_at,
                                warning, since=since, endpoints=endpoints + tuple(feed_observations),
                            )
                        )
                        print(f"[warn] {warning}")
                        continue
                warning = f"{archive_warning}；改用官方主題 RSS"
                warnings.append(warning)
                print(f"[warn] {warning}")
                endpoints += tuple(feed_observations)
            else:
                warning = ""
            print(f"[info] {label} 主題頁：{len(topic_items)} 筆")
            successful_sources.append(f"{label} topic archive")
            source_health.append(
                _source_health(
                    f"{label} topic archive",
                    False,
                    True,
                    topic_items,
                    monotonic() - started_at,
                    warning,
                    since=since,
                    endpoints=endpoints,
                )
            )
            items.extend(topic_items)


def _fetch_api(since: datetime, page_size: int, max_pages: int) -> list[ParliamentBriefing]:
    items: list[ParliamentBriefing] = []
    for page in range(max_pages):
        params = urlencode({"_view": "all", "_page": page, "_pageSize": page_size, "_sort": "-date"})
        payload = get_json(f"{BASE_URL}?{params}", timeout=5)
        page_items = validate_parliament_api_payload(payload)
        parsed = [_parse_api_item(item) for item in page_items]
        items.extend(item for item in parsed if item and item.published_at >= since)
        dates = [item.published_at for item in parsed if item]
        if len(page_items) < page_size or (dates and min(dates) < since):
            break
    return items


def _parse_api_item(item: dict[str, Any]) -> ParliamentBriefing | None:
    publisher = _first_text(item, "publisher", "publisher.prefLabel", "publisher_label")
    published_at = parse_datetime_text(_first_text(item, "date", "published", "publicationDate"))
    title = _first_text(item, "title", "label")
    webpage_url = _first_text(item, "_about", "url", "webpage", "uri")
    if not publisher or not published_at or not title:
        return None
    return ParliamentBriefing(
        published_at=published_at,
        chamber=CHAMBERS.get(publisher, ""),
        publisher=publisher,
        title=title,
        summary=_first_text(item, "abstract", "description", "summary"),
        identifier=_first_text(item, "identifier", "id") or _identifier(webpage_url, title),
        webpage_url=webpage_url,
        pdf_url=_first_text(item, "pdf", "pdfUrl", "attachment", "document"),
        topics=_list_text(item.get("topic") or item.get("topics") or item.get("topic.prefLabel")),
        document_type=_first_text(item, "type", "publicationType") or "Research Briefing",
        fetched_from="Research Briefings API",
    )


def _fetch_rss(
    publisher: str,
    feed_url: str,
    since: datetime,
    max_pages: int = 20,
    document_type: str = "Research Briefing",
) -> list[ParliamentBriefing]:
    items: list[ParliamentBriefing] = []
    for page in range(1, max_pages + 1):
        page_url = _rss_page_url(feed_url, page)
        feed = parse_feed(page_url)
        page_dates: list[datetime] = []
        for entry in feed.entries:
            published_at = parse_feed_datetime(entry)
            if not published_at:
                continue
            page_dates.append(published_at)
            if published_at < since:
                continue
            title = clean_text(str(getattr(entry, "title", "")))
            webpage_url = str(getattr(entry, "link", ""))
            content = _entry_content(entry)
            identifier = _identifier(webpage_url, str(getattr(entry, "id", "")), title)
            pdf_url = _pdf_url(content, identifier)
            if not pdf_url and identifier.startswith(("CBP-", "SN-")):
                pdf_url = f"https://researchbriefings.files.parliament.uk/documents/{identifier}/{identifier}.pdf"
            items.append(
                ParliamentBriefing(
                    published_at=published_at,
                    chamber=CHAMBERS[publisher],
                    publisher=publisher,
                    title=title,
                    summary=clean_text(str(getattr(entry, "summary", ""))),
                    identifier=identifier,
                    webpage_url=webpage_url,
                    pdf_url=pdf_url,
                    topics=_rss_topics(entry),
                    document_type=document_type,
                    fetched_from=f"Official RSS: {feed_url}",
                )
            )
        if len(feed.entries) < 10 or not page_dates or min(page_dates) < since:
            break
    return _dedupe(items)


def _rss_page_url(feed_url: str, page: int) -> str:
    if page <= 1:
        return feed_url
    separator = "&" if "?" in feed_url else "?"
    return f"{feed_url}{separator}paged={page}"


def _fetch_lords_science_technology_archive(
    since: datetime,
    max_pages: int = 20,
) -> list[ParliamentBriefing]:
    return _fetch_topic_archive(
        since,
        archive_url=LORDS_SCIENCE_TECHNOLOGY_URL,
        chamber="House of Lords",
        publisher="House of Lords Library",
        max_pages=max_pages,
    )


def _fetch_topic_archive(
    since: datetime,
    archive_url: str,
    chamber: str,
    publisher: str,
    max_pages: int = 20,
) -> list[ParliamentBriefing]:
    items: list[ParliamentBriefing] = []
    for page in range(1, max_pages + 1):
        page_url = archive_url if page == 1 else urljoin(archive_url, f"page/{page}/")
        soup = BeautifulSoup(get_text(page_url), "html.parser")
        page_items = [
            item
            for article in soup.select("article.card")
            if (
                item := _parse_topic_article(
                    article,
                    page_url=page_url,
                    archive_url=archive_url,
                    chamber=chamber,
                    publisher=publisher,
                )
            )
        ]
        if not page_items:
            break
        items.extend(item for item in page_items if item.published_at >= since)
        if min(item.published_at for item in page_items) < since:
            break
    return items


def _parse_topic_article(
    article: Tag,
    page_url: str,
    archive_url: str,
    chamber: str,
    publisher: str,
) -> ParliamentBriefing | None:
    title_link = article.select_one(".card__heading a[href]")
    time_tag = article.select_one("time[datetime]")
    if not title_link or not time_tag:
        return None
    published_at = parse_datetime_text(str(time_tag.get("datetime", "")))
    title = clean_text(title_link.get_text(" ", strip=True))
    webpage_url = urljoin(page_url, str(title_link.get("href", "")))
    if not published_at or not title or not webpage_url:
        return None
    tags = [clean_text(link.get_text(" ", strip=True)) for link in article.select(".tag-list a[href]")]
    type_tags = [clean_text(link.get_text(" ", strip=True)) for link in article.select('.tag-list a[href*="/type/"]')]
    summary_tag = article.select_one(".card__date + p")
    identifier = _identifier(webpage_url, title)
    pdf_url = ""
    if identifier.startswith(("CBP-", "SN-")):
        pdf_url = f"https://researchbriefings.files.parliament.uk/documents/{identifier}/{identifier}.pdf"
    return ParliamentBriefing(
        published_at=published_at,
        chamber=chamber,
        publisher=publisher,
        title=title,
        summary=clean_text(summary_tag.get_text(" ", strip=True)) if summary_tag else "",
        identifier=identifier,
        webpage_url=webpage_url,
        pdf_url=pdf_url,
        topics=[topic for topic in tags if topic not in type_tags],
        document_type=type_tags[0] if type_tags else "Research Briefing",
        fetched_from=f"Official topic archive: {archive_url}",
    )


def _first_text(item: dict[str, Any], *keys: str) -> str:
    for key in keys:
        value = item.get(key)
        values = _list_text(value)
        if values:
            return values[0]
    return ""


def _list_text(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        output: list[str] = []
        for part in value:
            output.extend(_list_text(part))
        return list(dict.fromkeys(filter(None, output)))
    if isinstance(value, dict):
        for key in ("_value", "prefLabel", "label", "title", "name"):
            if value.get(key):
                return _list_text(value[key])
        return []
    text = str(value).strip()
    if re.fullmatch(r"https?://[^\s<>]+", text, re.IGNORECASE):
        # HTML entity decoding can turn a query parameter such as &copy= into ©=.
        return [text.replace("&amp;", "&")]
    normalized = clean_text(html.unescape(text))
    return [normalized] if normalized else []


def _rss_topics(entry: Any) -> list[str]:
    topics: list[str] = []
    for tag in getattr(entry, "tags", []) or []:
        topic = clean_text(str(tag.get("term", "")))
        if topic:
            topics.append(topic)
    return list(dict.fromkeys(topics))


def _entry_content(entry: Any) -> str:
    content = getattr(entry, "content", "") or ""
    if isinstance(content, list):
        return " ".join(str(part.get("value", part)) for part in content)
    return str(content)


def _identifier(*values: str) -> str:
    combined = " ".join(values)
    match = ID_RE.search(combined)
    if match:
        return match.group(0).upper()
    slug = re.search(r"/(?:research-briefings/)?((?:cbp|sn|lln|post-pn)-\d+)/?", combined, re.IGNORECASE)
    return slug.group(1).upper() if slug else ""


def _pdf_url(content: str, identifier: str) -> str:
    if not identifier:
        return ""
    for match in PDF_RE.finditer(html.unescape(content)):
        if identifier.casefold() in match.group(0).casefold():
            return match.group(0)
    return ""


@timed("dedupe_work_seconds")
def _dedupe(items: list[ParliamentBriefing]) -> list[ParliamentBriefing]:
    seen: set[str] = set()
    output: list[ParliamentBriefing] = []
    for item in sorted(items, key=lambda briefing: briefing.published_at, reverse=True):
        key = item.identifier or item.webpage_url.rstrip("/") or f"{item.publisher}:{item.title}"
        if key in seen:
            continue
        seen.add(key)
        output.append(item)
    return output


def _source_health(
    source: str,
    critical: bool,
    success: bool,
    items: list[ParliamentBriefing],
    duration_seconds: float,
    warning: str = "",
    minimum: int = 0,
    since: datetime | None = None,
    maximum_age_days: int | None = None,
    endpoints: tuple[EndpointObservation, ...] = (),
) -> SourceHealth:
    if success and len(items) < minimum:
        warning = f"{source} 筆數異常：取得 {len(items)} 筆，低於健康門檻 {minimum} 筆"
    newest = max((item.published_at for item in items), default=None)
    now = now_utc()
    if (
        not warning
        and newest
        and since
        and maximum_age_days is not None
        and since >= now - timedelta(days=30)
        and newest < now - timedelta(days=maximum_age_days)
    ):
        warning = f"{source} 最新資料已超過 {maximum_age_days} 天"
    return SourceHealth(
        source=source,
        critical=critical,
        success=success,
        item_count=len(items),
        duration_seconds=round(duration_seconds, 3),
        newest_published_at=newest.isoformat() if newest else "",
        warning=warning,
        candidate_count=len(items),
        fetched_at=endpoints[-1].fetched_at if endpoints else now_utc().isoformat(),
        endpoints=endpoints,
    )
