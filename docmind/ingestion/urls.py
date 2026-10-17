"""SSRF-guarded URL fetching and sitemap expansion.

The URL is user input, so before every request (including each redirect hop) every IP the
host resolves to must be public, unless ALLOW_PRIVATE_URLS is on (tests only).
"""

import ipaddress
import socket
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from urllib.parse import urljoin, urlparse

import httpx

from docmind.core.config import get_settings

MAX_BYTES = 5 * 1024 * 1024
MAX_REDIRECTS = 5
USER_AGENT = "DocMindBot/1.0 (+https://github.com/Md-Huzaifa-Islam/docmind-backend)"


class UrlError(Exception):
    pass


@dataclass
class Fetched:
    url: str
    content_type: str
    body: bytes


def check_url(url: str) -> str:
    parsed = urlparse(url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise UrlError("Only http(s) URLs are supported")
    if get_settings().allow_private_urls:
        return parsed.geturl()
    try:
        infos = socket.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80))
    except socket.gaierror as e:
        raise UrlError(f"Cannot resolve host '{parsed.hostname}'") from e
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            raise UrlError("URL points to a private or reserved address")
    return parsed.geturl()


def fetch(url: str) -> Fetched:
    s = get_settings()
    current = check_url(url)
    with httpx.Client(
        timeout=s.url_fetch_timeout_s, follow_redirects=False, headers={"User-Agent": USER_AGENT}
    ) as c:
        for _ in range(MAX_REDIRECTS + 1):
            with c.stream("GET", current) as res:
                if res.is_redirect:
                    location = res.headers.get("location")
                    if not location:
                        raise UrlError("Redirect without a location")
                    current = check_url(urljoin(current, location))
                    continue
                if res.status_code >= 400:
                    raise UrlError(f"Fetching {current} failed with HTTP {res.status_code}")
                body = bytearray()
                for part in res.iter_bytes():
                    body.extend(part)
                    if len(body) > MAX_BYTES:
                        raise UrlError("Page is larger than 5 MB")
                return Fetched(current, res.headers.get("content-type", ""), bytes(body))
    raise UrlError("Too many redirects")


def _locs(xml: bytes) -> tuple[str, list[str]]:
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as e:
        raise UrlError("Sitemap is not valid XML") from e
    tag = root.tag.rsplit("}", 1)[-1]
    locs = [el.text.strip() for el in root.iter() if el.tag.rsplit("}", 1)[-1] == "loc" and el.text]
    return tag, locs


def expand_sitemap(url: str, limit: int | None = None) -> list[str]:
    """Page URLs from a sitemap (or a sitemap index, one level deep), capped at `limit`."""
    limit = limit or get_settings().max_sitemap_pages
    tag, locs = _locs(fetch(url).body)
    if tag == "sitemapindex":
        pages: list[str] = []
        for child in locs:
            if len(pages) >= limit:
                break
            _, child_locs = _locs(fetch(child).body)
            pages.extend(child_locs)
        locs = pages
    elif tag != "urlset":
        raise UrlError("Not a sitemap (expected <urlset> or <sitemapindex>)")
    seen: list[str] = []
    for loc in locs:
        if loc not in seen:
            seen.append(loc)
        if len(seen) >= limit:
            break
    return seen
