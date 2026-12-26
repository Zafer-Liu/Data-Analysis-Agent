"""Bounded public page reader for research and configuration workflows."""
from __future__ import annotations

import json
import re
from html.parser import HTMLParser
from urllib.parse import urlsplit

from infrastructure.public_web import open_public_url, public_link, validate_public_url as _validate_url

_MAX_READ_BYTES = 768_000
_DATA_LINK = re.compile(r"下载|附件|附表|原表|数据集|统计表|报表|download|dataset|spreadsheet|\b(?:csv|xlsx|json|pdf)\b", re.I)


def candidate_links(base: str, anchors) -> list[dict]:
    """Prefer real data attachments to navigation links; never synthesize paths."""
    ranked = {}
    for label, href in anchors:
        url = public_link(base, href)
        if not url:
            continue
        title = " ".join(str(label or "").split())[:140]
        path = urlsplit(url).path.lower()
        if path.endswith((".csv", ".json", ".xlsx")):
            score = 3
        elif path.endswith(".pdf") or _DATA_LINK.search(title + " " + path):
            score = 2
        elif title:
            score = 1
        else:
            continue
        if url not in ranked or ranked[url][0] < score:
            ranked[url] = (score, {"url": url, "title": title})
    return [item for _, item in sorted(ranked.values(), key=lambda row: -row[0])[:16]]


class _PageTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title = ""
        self._in_title = False
        self._skip_depth = 0
        self._chunks: list[str] = []
        self.anchors = []
        self._href = ""
        self._label = []
        self.table_count = 0
        self.base = ""

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self._in_title = True
        if tag in {"script", "style", "noscript", "svg", "canvas"}:
            self._skip_depth += 1
        if self._skip_depth:
            return
        if tag == "base" and not self.base:
            self.base = dict(attrs).get("href") or ""
        if tag == "a":
            props = dict(attrs)
            self._href = props.get("href") or ""
            self._label = [props.get("title") or props.get("aria-label") or ""]
        if tag == "table":
            self.table_count += 1
        if tag in {"p", "div", "section", "article", "br", "li", "tr", "h1", "h2", "h3"}:
            self._chunks.append("\n")

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        if tag in {"script", "style", "noscript", "svg", "canvas"} and self._skip_depth:
            self._skip_depth -= 1
        if tag == "a" and self._href:
            self.anchors.append((" ".join(self._label), self._href))
            self._href = ""
        if tag in {"p", "div", "section", "article", "li", "tr", "h1", "h2", "h3"}:
            self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        text = " ".join(str(data or "").split())
        if not text or self._skip_depth:
            return
        if self._in_title:
            self.title = (self.title + " " + text).strip()
        if self._href:
            self._label.append(text)
        self._chunks.extend((text, " "))

    def text(self) -> str:
        return "\n".join(" ".join(line.split()) for line in "".join(self._chunks).splitlines() if line.strip())


def browse_webpage(url: str, *, max_chars: int = 12000, timeout: int = 20, research: bool = False):
    """Keep the legacy text format for Hooks; put attachment links first for research."""
    max_chars = max(1000, min(int(max_chars or 12000), 30000))
    headers = {"User-Agent": "BusinessAnalyticsAgent/1.0", "Accept": "text/html,application/json,text/plain,*/*"}
    with open_public_url(url, headers=headers, timeout=max(1, min(int(timeout or 20), 60))) as (response, final_url):
        status = response.status_code
        if status >= 400:
            raise ValueError(f"HTTP {status}")
        content_type = response.headers.get("Content-Type", "")
        raw = bytearray()
        for chunk in response.iter_content(chunk_size=65536):
            raw.extend(chunk)
            if len(raw) > _MAX_READ_BYTES:
                break
    charset = re.search(r"charset=[\"']?([\w.-]+)", content_type, re.I)
    try:
        text = raw[:_MAX_READ_BYTES].decode(charset[1] if charset else "utf-8-sig")
    except (UnicodeDecodeError, LookupError):
        text = raw[:_MAX_READ_BYTES].decode("gb18030", errors="replace")
    title, body, links, count = final_url, text, [], 0
    if "json" in content_type.lower():
        title = "JSON response"
        try:
            body = json.dumps(json.loads(text), ensure_ascii=False, indent=2)
        except ValueError:
            pass
    elif "html" in content_type.lower() or "<html" in text[:500].lower():
        parser = _PageTextExtractor()
        parser.feed(text)
        parser.close()
        title, body, count = parser.title or final_url, parser.text(), parser.table_count
        if research:
            links = candidate_links(public_link(final_url, parser.base) or final_url, parser.anchors)
    truncated = len(raw) > _MAX_READ_BYTES or len(body) > max_chars
    body = body.strip()[:max_chars]
    if research:
        return {"url": final_url, "title": title[:300], "table_count": count,
                "truncated": truncated, "links": links, "text": body}
    if truncated:
        body += "\n...[truncated]"
    return "\n".join([f"URL: {final_url}", f"HTTP status: {status}",
                      f"Content-Type: {content_type or 'unknown'}", f"Title: {title}", "",
                      body or "(no readable text extracted)"])
