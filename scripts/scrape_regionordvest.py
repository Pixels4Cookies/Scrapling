#!/usr/bin/env python3
"""Scrape https://regionordvest.ro/ (Programul Regional Nord-Vest 2021-2027, ADR Nord-Vest) with Scrapling.

The regional site publishes calls, guides, corrigenda and the list of submitted projects for
the North-West region (Bihor, Bistrița-Năsăud, Cluj, Maramureș, Satu Mare, Sălaj), usually
before they reach the mfe.gov.ro calendar. Meant to be run monthly; each run:

  1. reads the call list (/apeluri-de-proiecte/) into calls.json: code, title, status,
     deadline, who can apply, budget, link;
  2. fetches every site page plus news posts from --min-year on, re-fetching only pages
     whose sitemap lastmod changed since the last run;
  3. saves the table of submitted projects (county, company, title, grant) to projects.json;
  4. downloads documents (guides, corrigenda, calendars) uploaded in --min-year or later;
  5. writes changes.md: new calls, status/deadline changes, new submitted projects (the
     --counties first), new news posts, compared with the previous run.

Output (in --out, default ./regionordvest_output):
    calls.json, projects.json, pages.jsonl, pages/*.md, documents/, changes.md, failed.txt

Convert the documents to Markdown afterwards with:
    python3 extract_mfe_docs.py --out regionordvest_output --site https://regionordvest.ro

Usage:
    python scripts/scrape_regionordvest.py [--min-year 2026] [--counties CJ,BN] [--delay 1.0] [--out DIR]
"""

import argparse
import json
import re
import time
import unicodedata
from datetime import date
from pathlib import Path
from urllib.parse import urldefrag, urlparse

from scrape_mfe import DOC_EXT, block_text, download_doc, extract_tables, fetch, slugify

BASE = "https://regionordvest.ro/"
DOMAIN = "regionordvest.ro"
CALLS_PAGE = BASE + "apeluri-de-proiecte/"
TITLE_SUFFIX = re.compile(r"\s+[–-]\s+Regio Nord-Vest\s*$")
PROJECT_FIELDS = {
    "ghid": "ghid", "cod apel": "cod_apel", "nr. inregistrare": "nr", "data inregistrare": "data_inregistrare",
    "data depunere": "data_depunere", "ora depunere": "ora_depunere", "cod smis": "smis", "cod judet": "judet",
    "titlu proiect": "titlu", "beneficiar": "beneficiar", "total nerambursabil (depunere)": "total_nerambursabil_lei",
}


def body_text(page) -> str:
    return page.body.decode("utf-8", "ignore") if isinstance(page.body, bytes) else page.body


def sitemap_urls(min_year: int) -> list[dict]:
    """[{url, type, lastmod}] for all pages and for posts modified in min_year or later."""
    index = fetch(BASE + "sitemap_index.xml")
    if index is None:
        raise SystemExit("Could not read the sitemap")
    out = []
    for sm in re.findall(r"<loc>([^<]+)</loc>", body_text(index)):
        kind = re.sub(r"-?sitemap\d*\.xml$", "", sm.rsplit("/", 1)[-1]) or "other"
        if kind not in ("post", "page"):
            continue
        sub = fetch(sm)
        if sub is None:
            continue
        for block in re.findall(r"<url>(.*?)</url>", body_text(sub), re.S):
            loc = re.search(r"<loc>([^<]+)</loc>", block)
            mod = re.search(r"<lastmod>([^<]+)</lastmod>", block)
            lastmod = mod.group(1) if mod else None
            if loc and (kind == "page" or (lastmod or "")[:4] >= str(min_year)):
                out.append({"url": loc.group(1).strip(), "type": kind, "lastmod": lastmod})
    return out


def parse_calls(page) -> list[dict]:
    calls = []
    for art in page.css("article.ra-row"):
        link = art.css(".ra-title a").first
        facts = {}
        for span in art.css(".ra-facts span"):
            label = (span.css("strong::text").get() or "").strip().rstrip(":")
            facts[label] = span.get_all_text(separator=" ", strip=True).replace(label + ":", "", 1).strip()
        meta = (art.css(".ra-meta").first.get_all_text(strip=True) if art.css(".ra-meta") else "")
        calls.append({
            "code": (art.css(".ra-code::text").get() or "").strip(),
            "title": link.get_all_text(strip=True) if link else art.css(".ra-title").first.get_all_text(strip=True),
            "url": link.attrib.get("href") if link else None,
            "status": art.attrib.get("data-st", ""),
            "badge": (art.css(".ra-badge::text").get() or "").strip(),
            "deadline": (art.css(".ra-date::text").get() or "").strip(),
            "priority_and_code": meta,
            "who_can_apply": facts.get("Cine poate aplica"),
            "budget": facts.get("Buget"),
        })
    return calls


def norm(s: str) -> str:
    """Lowercase, no diacritics, single spaces (header cells mix 'județ'/'judet' and non-breaking spaces)."""
    s = unicodedata.normalize("NFKD", s.replace("\xa0", " "))
    return re.sub(r"\s+", " ", "".join(ch for ch in s if not unicodedata.combining(ch))).strip().lower()


def parse_projects(page) -> list[dict]:
    """The submitted-projects table shown on call pages (it lists every call's projects)."""
    rows = []
    for table in page.css("table"):
        # the header row is repeated as a footer, so read only the first row
        first = table.css("thead tr").first or table.css("tr").first
        header = [norm(c.get_all_text(strip=True)) for c in first.css("th, td")] if first else []
        keys = [PROJECT_FIELDS.get(h) for h in header]
        if "titlu" not in keys or "beneficiar" not in keys:
            continue
        for tr in table.css("tbody tr") or table.css("tr")[1:]:
            cells = [c.get_all_text(separator=" ", strip=True) for c in tr.css("td")]
            if len(cells) == len(keys):
                rows.append({k: v for k, v in zip(keys, cells) if k})
    return rows


def has_counties(rows: list[dict]) -> bool:
    return bool(rows) and any(r.get("judet") for r in rows)


def better(a: list[dict], b: list[dict]) -> list[dict]:
    """Prefer the projects table that has the county column, then the longer one."""
    return max(a, b, key=lambda rows: (has_counties(rows), len(rows)))


def parse_page(page, meta: dict) -> dict:
    main = page.css("main").first or page.css("#content").first or page
    docs, links = [], []
    for a in main.css("a[href]"):
        href = a.attrib.get("href", "").strip()
        if not href or href.startswith(("mailto:", "tel:", "javascript:", "#")):
            continue
        url = urldefrag(page.urljoin(href))[0]
        item = {"text": a.get_all_text(separator=" ", strip=True), "url": url}
        (docs if DOC_EXT.search(urlparse(url).path) else links).append(item)
    by_url: dict[str, dict] = {}
    for d in docs:  # the same file is often linked twice (icon + text); keep one, with text if any
        if d["url"] not in by_url or not by_url[d["url"]]["text"]:
            by_url[d["url"]] = d
    documents = list(by_url.values())
    # the submitted-projects table follows this heading; it is saved separately in projects.json
    text = block_text(main)
    cut = text.find("Situația proiectelor depuse\nGhid\nCod Apel")
    if cut > 0:
        text = text[:cut].rstrip()
    return {
        "url": meta["url"],
        "type": meta["type"],
        "lastmod": meta["lastmod"],
        "title": TITLE_SUFFIX.sub("", (page.css("title::text").get() or "").strip()),
        "text": text,
        "documents": documents,
        "links": links,
        "tables": [t for t in extract_tables(main) if not (t and "Beneficiar" in t[0])],
    }


def to_markdown(p: dict) -> str:
    md = [f"# {p['title']}", "", f"URL: {p['url']}", f"Type: {p['type']}"]
    if p["lastmod"]:
        md.append(f"Last modified: {p['lastmod']}")
    md += ["", p["text"]]
    if p["documents"]:
        md += ["", "## Documents", ""] + [f"- [{d['text'] or d['url'].rsplit('/', 1)[-1]}]({d['url']})" for d in p["documents"]]
    return "\n".join(md) + "\n"


def doc_year(url: str) -> int:
    m = re.search(r"/uploads/(\d{4})/", urlparse(url).path)
    return int(m.group(1)) if m else 0


def write_changes(out: Path, old_calls, calls, old_projects, projects, new_posts, counties) -> str:
    today = date.today().isoformat()
    lines = [f"# Regio Nord-Vest – changes on {today}", ""]
    old_by = {c["url"] or c["code"]: c for c in old_calls}
    new = [c for c in calls if (c["url"] or c["code"]) not in old_by]
    changed = []
    for c in calls:
        o = old_by.get(c["url"] or c["code"])
        if o and (o["status"], o["deadline"]) != (c["status"], c["deadline"]):
            changed.append((o, c))
    open_calls = [c for c in calls if c["status"] != "inchis"]
    lines += [f"## Calls not closed ({len(open_calls)})", ""]
    for c in open_calls:
        lines.append(f"- **{c['code']} – {c['title']}** ({c['badge']}; {c['deadline'] or 'no deadline'}) – "
                     f"who: {c['who_can_apply'] or '?'}; budget: {c['budget'] or '?'} – {c['url']}")
    if old_calls:
        lines += ["", f"## New calls since last run ({len(new)})", ""]
        lines += [f"- {c['code']} – {c['title']} ({c['badge']}; {c['deadline']}) – {c['url']}" for c in new] or ["- none"]
        lines += ["", f"## Status or deadline changes ({len(changed)})", ""]
        lines += [f"- {c['code']} – {c['title']}: {o['badge']} / {o['deadline']} → {c['badge']} / {c['deadline']}"
                  for o, c in changed] or ["- none"]
    key = lambda r: (r.get("cod_apel"), r.get("nr"), r.get("smis"))
    old_keys = {key(r) for r in old_projects}
    new_proj = [r for r in projects if key(r) not in old_keys] if old_projects else []
    if old_projects:
        lines += ["", f"## New submitted projects ({len(new_proj)}; {', '.join(counties)} listed)", ""]
        mine = [r for r in new_proj if r.get("judet") in counties]
        lines += [f"- {r.get('judet')} | {r.get('ghid')} | {r.get('beneficiar')} | {r.get('total_nerambursabil_lei')} lei | {r.get('titlu')}"
                  for r in mine] or ["- none in these counties"]
    lines += ["", f"## News posts new or updated since last run ({len(new_posts)})", ""]
    lines += [f"- {(p['lastmod'] or '')[:10]} – {p['title']} – {p['url']}" for p in new_posts] or ["- none"]
    text = "\n".join(lines) + "\n"
    (out / "changes.md").write_text(text, encoding="utf-8")
    return text


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="regionordvest_output")
    ap.add_argument("--min-year", type=int, default=date.today().year,
                    help="news posts and documents from this year on (default: current year)")
    ap.add_argument("--counties", default="CJ,BN", help="county codes to list in changes.md (default CJ,BN)")
    ap.add_argument("--delay", type=float, default=1.0)
    ap.add_argument("--no-docs", action="store_true", help="skip document downloads")
    args = ap.parse_args()
    out = Path(args.out)
    for d in ("pages", "documents"):
        (out / d).mkdir(parents=True, exist_ok=True)
    counties = [c.strip().upper() for c in args.counties.split(",") if c.strip()]

    def load(name, default):
        f = out / name
        return json.loads(f.read_text(encoding="utf-8")) if f.exists() else default

    old_calls, old_projects = load("calls.json", []), load("projects.json", [])
    old_pages = {}
    if (out / "pages.jsonl").exists():
        with open(out / "pages.jsonl", encoding="utf-8") as f:
            old_pages = {(p := json.loads(line))["url"]: p for line in f if line.strip()}

    print("Reading call list...")
    calls_page = fetch(CALLS_PAGE)
    if calls_page is None:
        raise SystemExit("Could not read the call list")
    calls = parse_calls(calls_page)
    print(f"  {len(calls)} calls, {sum(c['status'] != 'inchis' for c in calls)} not closed")

    print("Reading sitemap...")
    urls = sitemap_urls(args.min_year)
    known = {u["url"] for u in urls}
    for c in calls:  # call pages are pages, but make sure each one is included
        if c["url"] and c["url"] not in known:
            urls.append({"url": c["url"], "type": "page", "lastmod": None})
    todo = [u for u in urls if u["url"] not in old_pages or u["lastmod"] is None or old_pages[u["url"]]["lastmod"] != u["lastmod"]]
    print(f"  {len(urls)} URLs, {len(todo)} new or changed")

    pages, failed, projects, new_posts = dict(old_pages), [], [], []
    for i, meta in enumerate(todo, 1):
        print(f"[{i}/{len(todo)}] {meta['url']}")
        page = fetch(meta["url"])
        time.sleep(args.delay)
        if page is None:
            failed.append(meta["url"])
            continue
        p = parse_page(page, meta)
        pages[p["url"]] = p
        (out / "pages" / f"{slugify(p['url'])}.md").write_text(to_markdown(p), encoding="utf-8")
        if meta["type"] == "post":
            new_posts.append(p)
        if not has_counties(projects):
            projects = better(projects, parse_projects(page))
    # Some call pages show the table without the county column; make sure we end up with one
    # that has it, reading other call pages if needed (open calls first, at most 10 fetches).
    for c in sorted(calls, key=lambda c: c["status"] == "inchis")[:10]:
        if has_counties(projects):
            break
        if c["url"] and (page := fetch(c["url"])) is not None:
            projects = better(projects, parse_projects(page))
            time.sleep(args.delay)
    if not projects:
        projects = old_projects

    with open(out / "pages.jsonl", "w", encoding="utf-8") as f:
        for p in pages.values():
            f.write(json.dumps(p, ensure_ascii=False) + "\n")
    (out / "failed.txt").write_text("\n".join(failed) + ("\n" if failed else ""), encoding="utf-8")

    n_docs = 0
    if not args.no_docs:
        wanted = {d["url"] for p in pages.values() for d in p["documents"] if doc_year(d["url"]) >= args.min_year}
        wanted |= {a.attrib["href"] for a in calls_page.css("a[href]")
                   if DOC_EXT.search(a.attrib.get("href", "")) and doc_year(a.attrib["href"]) >= args.min_year}
        print(f"{len(wanted)} documents from {args.min_year} on")
        for u in sorted(wanted):
            res = download_doc(out, u, DOMAIN)
            if res is True:
                n_docs += 1
                print(f"  saved {u}")
            if res is not False:
                time.sleep(args.delay)

    changes = write_changes(out, old_calls, calls, old_projects, projects, new_posts, counties)
    (out / "calls.json").write_text(json.dumps(calls, ensure_ascii=False, indent=1), encoding="utf-8")
    (out / "projects.json").write_text(json.dumps(projects, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\nDone: {len(todo) - len(failed)} pages fetched, {len(failed)} failed, {n_docs} documents, "
          f"{len(projects)} submitted projects -> {out.resolve()}\n")
    print(changes[:3000])


if __name__ == "__main__":
    main()
