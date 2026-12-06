#!/usr/bin/env python3
"""Crawl https://cspaduribistritene.ro/ with Scrapling and save its content.

Seeds the crawl from the WordPress sitemap and the homepage, then follows
internal links. For each page it saves the title, meta description, headings,
main text, links, images and any HTML tables.

Output (in --out, default ./cspaduribistritene_output):
    pages.json      every page as structured data
    pages/*.md      one readable Markdown file per page
    tables/*.csv    each HTML table found, as CSV

Usage:
    python scripts/scrape_cspaduribistritene.py [--max-pages 200] [--delay 1.0] [--out DIR]
"""

import argparse
import csv
import json
import re
import time
from collections import deque
from pathlib import Path
from urllib.parse import urldefrag, urlparse

from scrapling.fetchers import Fetcher

BASE = "https://cspaduribistritene.ro/"
DOMAIN = urlparse(BASE).netloc
SITEMAP = BASE + "wp-sitemap.xml"

# Paths that are not content pages (WordPress internals, feeds, admin).
SKIP_PATTERNS = re.compile(r"/(wp-json|wp-admin|wp-login|xmlrpc\.php|feed|comments/feed|wp-content|wp-includes)(/|$|\?)")
SKIP_EXTENSIONS = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".pdf", ".zip", ".mp4", ".mp3", ".css", ".js", ".xml")
# Selectors tried in order to find the main content area.
CONTENT_SELECTORS = ("main", "article", ".entry-content", "#content", "#primary", "body")


def normalize(url: str) -> str:
    """Drop fragments and query strings (WordPress pages here don't need them) and unify the root URL."""
    url, _ = urldefrag(url)
    url = url.split("?")[0].replace("://www.", "://")
    parsed = urlparse(url)
    if parsed.path == "":
        url += "/"
    return url


def is_internal_page(url: str) -> bool:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or parsed.netloc.replace("www.", "") != DOMAIN:
        return False
    if SKIP_PATTERNS.search(parsed.path) or parsed.path.lower().endswith(SKIP_EXTENSIONS):
        return False
    return True


def fetch(url: str):
    try:
        page = Fetcher.get(url, stealthy_headers=True, timeout=30, retries=3)
    except Exception as e:  # network errors etc.
        print(f"  ! failed {url}: {e}")
        return None
    if page.status != 200:
        print(f"  ! HTTP {page.status} for {url}")
        return None
    return page


def sitemap_urls() -> list[str]:
    """Collect page URLs from the WordPress sitemap index."""
    urls = []
    index = fetch(SITEMAP)
    if index is None:
        return urls
    sub_maps = re.findall(r"<loc>([^<]+)</loc>", index.body.decode() if isinstance(index.body, bytes) else index.body)
    for sm in sub_maps:
        sub = fetch(sm)
        if sub is None:
            continue
        body = sub.body.decode() if isinstance(sub.body, bytes) else sub.body
        urls.extend(re.findall(r"<loc>([^<]+)</loc>", body))
    return urls


def clean_text(text: str) -> str:
    lines = [ln.strip() for ln in str(text).splitlines()]
    out, blank = [], False
    for ln in lines:
        if ln:
            out.append(ln)
            blank = False
        elif not blank:
            out.append("")
            blank = True
    return "\n".join(out).strip()


def extract_tables(content) -> list[list[list[str]]]:
    tables = []
    for table in content.css("table"):
        rows = []
        for tr in table.css("tr"):
            cells = [c.get_all_text(separator=" ", strip=True) for c in tr.css("th, td")]
            if any(cells):
                rows.append(cells)
        if rows:
            tables.append(rows)
    return tables


def parse_page(page, url: str) -> dict:
    content = next((c for sel in CONTENT_SELECTORS if (c := page.css(sel).first) is not None), page)

    links = []
    for a in page.css("a[href]"):
        href = a.attrib.get("href", "").strip()
        if not href or href.startswith(("mailto:", "tel:", "javascript:", "#")):
            continue
        links.append({"text": a.get_all_text(separator=" ", strip=True), "url": normalize(page.urljoin(href))})

    images = []
    for img in content.css("img"):
        src = img.attrib.get("src") or img.attrib.get("data-src") or ""
        if src and not src.startswith("data:"):
            images.append({"src": page.urljoin(src), "alt": img.attrib.get("alt", "")})

    return {
        "url": url,
        "title": (page.css("title::text").get() or "").strip(),
        "meta_description": page.css('meta[name="description"]::attr(content)').get()
        or page.css('meta[property="og:description"]::attr(content)').get(),
        "published": page.css('meta[property="article:published_time"]::attr(content)').get(),
        "modified": page.css('meta[property="article:modified_time"]::attr(content)').get(),
        "headings": [
            {"level": int(h.tag[1]), "text": h.get_all_text(separator=" ", strip=True)}
            for h in content.css("h1, h2, h3, h4")
            if h.get_all_text(strip=True)
        ],
        "text": clean_text(content.get_all_text(separator="\n", ignore_tags=("script", "style", "noscript", "svg"))),
        "links": links,
        "images": images,
        "tables": extract_tables(content),
        # Embedded third-party content (e.g. the participant list is an iframe from racehub.ro).
        "iframes": [page.urljoin(src) for src in page.css("iframe::attr(src)").getall() if src],
    }


def slugify(url: str) -> str:
    path = urlparse(url).path.strip("/")
    return re.sub(r"[^a-zA-Z0-9_-]+", "_", path) or "home"


def to_markdown(p: dict) -> str:
    md = [f"# {p['title']}", "", f"URL: {p['url']}"]
    if p["published"]:
        md.append(f"Published: {p['published']}")
    if p["meta_description"]:
        md += ["", f"> {p['meta_description']}"]
    md += ["", "## Content", "", p["text"]]
    if p["tables"]:
        md += ["", "## Tables"]
        for t in p["tables"]:
            md.append("")
            width = max(len(r) for r in t)
            rows = [r + [""] * (width - len(r)) for r in t]
            md.append("| " + " | ".join(rows[0]) + " |")
            md.append("|" + "---|" * width)
            md += ["| " + " | ".join(r) + " |" for r in rows[1:]]
    if p["iframes"]:
        md += ["", "## Embedded iframes", ""] + [f"- {u}" for u in p["iframes"]]
    if p["images"]:
        md += ["", "## Images", ""] + [f"- {i['src']}" + (f" ({i['alt']})" if i["alt"] else "") for i in p["images"]]
    return "\n".join(md) + "\n"


def crawl(max_pages: int, delay: float) -> list[dict]:
    queue = deque([BASE])
    seen = {BASE}
    print("Reading sitemap...")
    for u in sitemap_urls():
        u = normalize(u)
        if is_internal_page(u) and u not in seen:
            seen.add(u)
            queue.append(u)
    print(f"  {len(queue)} URLs queued from sitemap")

    results = []
    while queue and len(results) < max_pages:
        url = queue.popleft()
        print(f"[{len(results) + 1}] {url}")
        page = fetch(url)
        if page is not None:
            data = parse_page(page, url)
            results.append(data)
            for link in data["links"]:
                u = link["url"]
                if is_internal_page(u) and u not in seen:
                    seen.add(u)
                    queue.append(u)
        time.sleep(delay)
    return results


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="cspaduribistritene_output", help="output directory")
    ap.add_argument("--max-pages", type=int, default=200)
    ap.add_argument("--delay", type=float, default=1.0, help="seconds between requests")
    args = ap.parse_args()

    out = Path(args.out)
    (out / "pages").mkdir(parents=True, exist_ok=True)
    (out / "tables").mkdir(exist_ok=True)

    pages = crawl(args.max_pages, args.delay)

    (out / "pages.json").write_text(json.dumps(pages, ensure_ascii=False, indent=2), encoding="utf-8")
    n_tables = 0
    for p in pages:
        slug = slugify(p["url"])
        (out / "pages" / f"{slug}.md").write_text(to_markdown(p), encoding="utf-8")
        for i, t in enumerate(p["tables"], 1):
            with open(out / "tables" / f"{slug}_{i}.csv", "w", newline="", encoding="utf-8") as f:
                csv.writer(f).writerows(t)
            n_tables += 1

    print(f"\nDone: {len(pages)} pages, {n_tables} tables -> {out.resolve()}")


if __name__ == "__main__":
    main()
