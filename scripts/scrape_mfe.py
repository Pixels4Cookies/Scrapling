#!/usr/bin/env python3
"""Scrape https://mfe.gov.ro/ (Ministerul Investițiilor și Proiectelor Europene) with Scrapling.

Every public URL is listed in the WordPress sitemap (~13.5k: news posts, pages,
guides, calls, taxonomy archives), so the crawl reads the sitemap rather than
following links. Results are appended as they are fetched, so the run can be
stopped (Ctrl+C) and resumed by running the same command again.

Output (in --out, default ./mfe_output):
    urls.json       the sitemap URL list with its type (post, page, ghiduri_pids, ...)
    pages.jsonl     one JSON object per scraped page (append-only, used for resume)
    failed.txt      URLs that failed (retried on the next run)
    pages/*.md      one readable Markdown file per page
    tables/*.csv    each HTML table found, as CSV
    documents/      attached files (PDF, Excel, Word...) with --download-docs or --docs-only
    failed_documents.txt  documents that could not be downloaded (--docs-only)

Usage:
    python scripts/scrape_mfe.py [--types post,page] [--max-pages N] [--delay 1.0] [--download-docs] [--out DIR]
    python scripts/scrape_mfe.py --docs-only [--min-year 2026] [--out DIR]   # fetch attachments of pages already saved
"""

import argparse
import csv
import json
import re
import time
from pathlib import Path
from urllib.parse import unquote, urldefrag, urlparse

from lxml import html as lxml_html
from scrapling.fetchers import Fetcher

BASE = "https://mfe.gov.ro/"
DOMAIN = "mfe.gov.ro"
SITEMAP = BASE + "wp-sitemap.xml"
DOC_EXT = re.compile(r"\.(pdf|docx?|xlsx?|pptx?|odt|ods|zip|rar|7z|csv|rtf|p7s)$", re.I)


def fetch(url: str, timeout: int = 45):
    try:
        page = Fetcher.get(url, stealthy_headers=True, timeout=timeout, retries=3)
    except Exception as e:
        print(f"  ! failed {url}: {e}")
        return None
    if page.status != 200:
        print(f"  ! HTTP {page.status} for {url}")
        return None
    return page


def body_text(page) -> str:
    return page.body.decode("utf-8", "ignore") if isinstance(page.body, bytes) else page.body


def sitemap_urls() -> list[dict]:
    """Return [{url, type, lastmod}] for every URL in the sitemap index."""
    index = fetch(SITEMAP)
    if index is None:
        raise SystemExit("Could not read the sitemap")
    out = []
    for sm in re.findall(r"<loc>([^<]+)</loc>", body_text(index)):
        m = re.search(r"wp-sitemap-(?:posts|taxonomies)-(.+?)-\d+\.xml", sm)
        kind = m.group(1) if m else "other"
        if "taxonomies" in sm:
            kind = "tax:" + kind
        sub = fetch(sm)
        if sub is None:
            continue
        for block in re.findall(r"<url>(.*?)</url>", body_text(sub), re.S):
            loc = re.search(r"<loc>([^<]+)</loc>", block)
            mod = re.search(r"<lastmod>([^<]+)</lastmod>", block)
            if loc:
                out.append({"url": loc.group(1).strip(), "type": kind, "lastmod": mod.group(1) if mod else None})
    return out


BLOCK_TAGS = {"p", "div", "li", "ul", "ol", "br", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "table", "section",
              "article", "blockquote", "pre", "dd", "dt", "figcaption", "hr"}


def block_text(el) -> str:
    """Element text with line breaks only between block elements, so inline tags (<strong>, <a>) don't split sentences."""
    tree = lxml_html.fromstring(el.html_content)
    for bad in tree.xpath('.//script|.//style|.//noscript|.//svg|.//*[contains(@style,"opacity:0")]'):
        bad.drop_tree()
    for node in tree.iter():
        if isinstance(node.tag, str) and node.tag in BLOCK_TAGS:
            node.tail = "\n" + (node.tail or "")
            if node.tag in ("td", "th"):
                node.tail = " " + (node.tail or "")
    text = tree.text_content()
    return clean_text("\n".join(re.sub(r"[ \t\r\f\v\xa0]+", " ", ln) for ln in text.splitlines()))


def clean_text(text: str) -> str:
    out, blank = [], False
    for ln in (ln.strip() for ln in str(text).splitlines()):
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
        rows = [cells for tr in table.css("tr") if any(cells := [c.get_all_text(separator=" ", strip=True) for c in tr.css("th, td")])]
        if rows:
            tables.append(rows)
    return tables


def parse_page(page, meta: dict) -> dict:
    main = page.css("main").first or page
    # Post/page body; archive pages (categories etc.) have no .post-body, so fall back to <main>.
    body = page.css("article.post-body").first or page.css(".page-element").first or main

    documents, links = [], []
    for a in main.css("a[href]"):
        href = a.attrib.get("href", "").strip()
        if not href or href.startswith(("mailto:", "tel:", "javascript:", "#")):
            continue
        url = urldefrag(page.urljoin(href))[0]
        text = a.get_all_text(separator=" ", strip=True)
        if DOC_EXT.search(urlparse(url).path):
            documents.append({"text": text, "url": url})
        else:
            links.append({"text": text, "url": url})

    images = []
    for img in body.css("img"):
        src = img.attrib.get("src") or img.attrib.get("data-src") or ""
        if src and not src.startswith("data:"):
            images.append({"src": page.urljoin(src), "alt": img.attrib.get("alt", "")})

    h1 = page.css("h1.post-title").first
    # <title> is "<page title> – Ministerul Investițiilor și Proiectelor Europene"; the first <h1>
    # on program/guide pages is the site banner, so only h1.post-title is trusted.
    head_title = re.sub(r"\s+[–-]\s+Ministerul Investițiilor și Proiectelor Europene\s*$", "", (page.css("title::text").get() or "").strip())
    return {
        "url": meta["url"],
        "type": meta["type"],
        "lastmod": meta["lastmod"],
        "title": h1.get_all_text(separator=" ", strip=True) if h1 else head_title,
        "categories": [c.strip() for c in page.css(".post-cat-label::text").getall() if c.strip()],
        "breadcrumbs": [b.strip() for b in page.css(".breadcrumbs a::text").getall() if b.strip()],
        "meta_description": page.css('meta[name="description"]::attr(content)').get()
        or page.css('meta[property="og:description"]::attr(content)').get(),
        "text": block_text(body),
        "headings": [
            {"level": int(h.tag[1]), "text": h.get_all_text(separator=" ", strip=True)}
            for h in body.css("h2, h3, h4")
            if h.get_all_text(strip=True)
        ],
        "documents": documents,
        "links": links,
        "images": images,
        "tables": extract_tables(body),
        "iframes": [page.urljoin(s) for s in main.css("iframe::attr(src)").getall() if s],
    }


def slugify(url: str) -> str:
    path = unquote(urlparse(url).path).strip("/")
    return (re.sub(r"[^\w-]+", "_", path) or "home")[:180]


def to_markdown(p: dict) -> str:
    md = [f"# {p['title']}", "", f"URL: {p['url']}", f"Type: {p['type']}"]
    if p["lastmod"]:
        md.append(f"Last modified: {p['lastmod']}")
    if p["categories"]:
        md.append("Categories: " + ", ".join(p["categories"]))
    md += ["", p["text"]]
    if p["documents"]:
        md += ["", "## Documents", ""] + [f"- [{d['text'] or d['url']}]({d['url']})" for d in p["documents"]]
    for t in p["tables"]:
        width = max(len(r) for r in t)
        rows = [[c.replace("|", "\\|") for c in r] + [""] * (width - len(r)) for r in t]
        md += ["", "| " + " | ".join(rows[0]) + " |", "|" + "---|" * width] + ["| " + " | ".join(r) + " |" for r in rows[1:]]
    if p["iframes"]:
        md += ["", "## Embedded iframes", ""] + [f"- {u}" for u in p["iframes"]]
    return "\n".join(md) + "\n"


def save_page(out: Path, p: dict) -> None:
    slug = slugify(p["url"])
    (out / "pages" / f"{slug}.md").write_text(to_markdown(p), encoding="utf-8")
    for i, t in enumerate(p["tables"], 1):
        with open(out / "tables" / f"{slug}_{i}.csv", "w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerows(t)


def download_doc(out: Path, url: str, domain: str = DOMAIN) -> bool | None:
    """Save an attachment hosted on `domain` under documents/ mirroring its URL path.

    Returns True if downloaded, False if skipped (external or already saved), None on failure.
    """
    parsed = urlparse(url)
    if parsed.netloc.replace("www.", "") != domain:
        return False
    dest = out / "documents" / unquote(parsed.path.lstrip("/"))
    if dest.exists():
        return False
    page = fetch(url, timeout=300)
    if page is None:
        return None
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    tmp.write_bytes(page.body if isinstance(page.body, bytes) else page.body.encode())
    tmp.rename(dest)
    return True


def doc_year(url: str, page_lastmod: str | None) -> int | None:
    """Upload year from the wp-content/uploads/YYYY/ path, else the linking page's last-modified year."""
    m = re.search(r"/uploads/(\d{4})/", urlparse(url).path)
    if m:
        return int(m.group(1))
    return int(page_lastmod[:4]) if page_lastmod else None


def download_all_docs(out: Path, delay: float, min_year: int = 0) -> None:
    """Download every mfe.gov.ro document linked from the pages saved so far in pages.jsonl."""
    urls = {}
    with open(out / "pages.jsonl", encoding="utf-8") as f:
        for line in f:
            if line.strip():
                p = json.loads(line)
                for d in p["documents"]:
                    urls.setdefault(d["url"], p["lastmod"])
    local = [u for u in urls if urlparse(u).netloc.replace("www.", "") == DOMAIN]
    if min_year:
        local = [u for u in local if (doc_year(u, urls[u]) or 0) >= min_year]
    print(f"{len(urls)} document links, {len(local)} hosted on {DOMAIN}" + (f" from {min_year} on" if min_year else ""))
    n_new, failed = 0, []
    for i, u in enumerate(local, 1):
        res = download_doc(out, u)
        if res is None:
            failed.append(u)
        elif res:
            n_new += 1
            print(f"[{i}/{len(local)}] saved {u}")
            time.sleep(delay)
        if res is None:
            time.sleep(delay)
    (out / "failed_documents.txt").write_text("\n".join(failed) + ("\n" if failed else ""), encoding="utf-8")
    print(f"\nDocuments: {n_new} new, {len(failed)} failed")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="mfe_output", help="output directory")
    ap.add_argument("--types", help="comma-separated sitemap types to include, e.g. post,page,apeluri (default: all)")
    ap.add_argument("--max-pages", type=int, default=0, help="stop after this many new pages (0 = no limit)")
    ap.add_argument("--delay", type=float, default=1.0, help="seconds between requests")
    ap.add_argument("--download-docs", action="store_true", help="also download attached PDF/Excel/Word files")
    ap.add_argument("--docs-only", action="store_true", help="only download documents linked from pages already in pages.jsonl")
    ap.add_argument("--posts-since", type=int, default=0, help="only news posts last modified in this year or later")
    ap.add_argument("--skip-taxonomies", action="store_true", help="skip category/taxonomy archive pages")
    ap.add_argument("--min-year", type=int, default=0, help="only download documents uploaded in this year or later")
    ap.add_argument("--refresh-sitemap", action="store_true", help="re-read the sitemap instead of using urls.json")
    args = ap.parse_args()

    out = Path(args.out)
    for d in ("pages", "tables", "documents"):
        (out / d).mkdir(parents=True, exist_ok=True)
    if args.docs_only:
        download_all_docs(out, args.delay, args.min_year)
        return

    urls_file = out / "urls.json"
    if urls_file.exists() and not args.refresh_sitemap:
        urls = json.loads(urls_file.read_text(encoding="utf-8"))
    else:
        print("Reading sitemap...")
        urls = sitemap_urls()
        urls_file.write_text(json.dumps(urls, ensure_ascii=False, indent=1), encoding="utf-8")
    if args.types:
        wanted = set(args.types.split(","))
        urls = [u for u in urls if u["type"] in wanted]
    if args.skip_taxonomies:
        urls = [u for u in urls if not u["type"].startswith("tax:")]
    if args.posts_since:
        urls = [u for u in urls if u["type"] != "post" or (u["lastmod"] or "")[:4] >= str(args.posts_since)]

    jsonl = out / "pages.jsonl"
    done = set()
    if jsonl.exists():
        with open(jsonl, encoding="utf-8") as f:
            done = {json.loads(line)["url"] for line in f if line.strip()}
    todo = [u for u in urls if u["url"] not in done]
    print(f"{len(urls)} URLs selected, {len(done)} already saved, {len(todo)} to go")

    failed, n_new, n_docs = [], 0, 0
    with open(jsonl, "a", encoding="utf-8") as fh:
        for i, meta in enumerate(todo, 1):
            if args.max_pages and n_new >= args.max_pages:
                break
            print(f"[{len(done) + i}/{len(urls)}] {meta['url']}")
            page = fetch(meta["url"])
            time.sleep(args.delay)
            if page is None:
                failed.append(meta["url"])
                continue
            p = parse_page(page, meta)
            fh.write(json.dumps(p, ensure_ascii=False) + "\n")
            fh.flush()
            save_page(out, p)
            n_new += 1
            if args.download_docs:
                for d in p["documents"]:
                    if (doc_year(d["url"], p["lastmod"]) or 0) < args.min_year:
                        continue
                    if download_doc(out, d["url"]) is True:
                        n_docs += 1
                        time.sleep(args.delay)

    (out / "failed.txt").write_text("\n".join(failed) + ("\n" if failed else ""), encoding="utf-8")
    print(f"\nDone: {n_new} new pages ({len(done) + n_new} total), {n_docs} documents, {len(failed)} failed -> {out.resolve()}")


if __name__ == "__main__":
    main()
