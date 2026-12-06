#!/usr/bin/env python3
"""Convert documents downloaded by scrape_mfe.py into Markdown for easy parsing.

Reads mfe_output/documents/ and writes one .md file per document to
mfe_output/documents_md/<same path>.md. Archives (.zip, .7z, .rar) are unpacked into
mfe_output/documents_extracted/ and every file inside is converted too, to
documents_md/<archive path>/<member path>.md.

Each Markdown file starts with YAML front matter: source URL, local file, format, the
page(s) on mfe.gov.ro that link to it, page count (PDF) and whether any text was found
(scanned PDFs have none). Then the content:
    PDF       text per page, separated by "<!-- page N -->" markers (pdftotext)
    DOCX      headings, paragraphs, bullet lists and tables as Markdown tables (python-docx)
    DOC/RTF/ODT  plain text (macOS textutil)
    XLSX      one Markdown table per sheet (openpyxl)

Already converted files are skipped; use --force to redo them, or --refresh-meta to only
rewrite their front matter. Also writes
mfe_output/documents_index.json with one entry per converted file.

Requires: pdftotext (poppler), bsdtar, python-docx, openpyxl.

Works for any site scraped the same way: pass --site (e.g. https://regionordvest.ro) with its --out.

Usage:
    python3 scripts/extract_mfe_docs.py [--out mfe_output] [--site https://mfe.gov.ro] [--force | --refresh-meta]
"""

import argparse
import json
import re
import subprocess
import warnings
from urllib.parse import urlparse
from datetime import date
from pathlib import Path

warnings.filterwarnings("ignore", module="openpyxl")  # noisy, harmless style/validation warnings

ARCHIVES = {".zip", ".7z", ".rar"}
MAX_XLSX_ROWS = 3000
SKIP_NAMES = {".ds_store", "thumbs.db"}


# ---------- converters: each returns (markdown_body, extra_meta) ----------

def pdf_md(src: Path):
    r = subprocess.run(["pdftotext", "-q", "-enc", "UTF-8", str(src), "-"], capture_output=True, timeout=600)
    pages = r.stdout.decode("utf-8", "ignore").split("\f")
    if pages and not pages[-1].strip():
        pages = pages[:-1]
    parts = []
    for i, pg in enumerate(pages, 1):
        text = re.sub(r"\n{3,}", "\n\n", pg.strip())
        parts.append(f"<!-- page {i} -->\n\n{text}")
    body = "\n\n".join(parts)
    chars = sum(len(re.sub(r"\s+", "", pg)) for pg in pages)
    # scanned PDFs have no text layer; treat < 20 characters per page as "no text"
    return body, {"pages": len(pages), "text_found": chars >= 20 * max(len(pages), 1)}


def _cell_text(cell) -> str:
    return " ".join(p.text.strip() for p in cell.paragraphs if p.text.strip()).replace("|", "\\|")


def _md_table(rows: list[list[str]]) -> str:
    rows = [r for r in rows if any(c.strip() for c in r)]
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    rows = [r + [""] * (width - len(r)) for r in rows]
    out = ["| " + " | ".join(rows[0]) + " |", "|" + " --- |" * width]
    out += ["| " + " | ".join(r) + " |" for r in rows[1:]]
    return "\n".join(out)


def docx_md(src: Path):
    import docx
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    d = docx.Document(str(src))
    out = []
    for child in d.element.body.iterchildren():
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "p":
            p = Paragraph(child, d)
            text = p.text.strip()
            if not text:
                continue
            style = (p.style.name if p.style is not None else "").lower()
            m = re.search(r"(heading|titlu|título|titre)\s*(\d)", style)
            if m:
                out.append("#" * min(int(m.group(2)) + 1, 6) + " " + text)
            elif style in ("title", "titlu"):
                out.append("# " + text)
            elif "list" in style or child.find(".//{*}numPr") is not None:
                out.append("- " + text)
            else:
                out.append(text)
        elif tag == "tbl":
            t = Table(child, d)
            rows = []
            for row in t.rows:
                cells, prev = [], None
                for c in row.cells:  # merged cells repeat; keep each once
                    if c._tc is prev:
                        continue
                    prev = c._tc
                    cells.append(_cell_text(c))
                rows.append(cells)
            md = _md_table(rows)
            if md:
                out.append(md)
    body = "\n\n".join(out)
    return body, {"text_found": bool(body.strip())}


def textutil_md(src: Path):
    r = subprocess.run(["textutil", "-convert", "txt", "-stdout", str(src)], capture_output=True, timeout=300)
    body = re.sub(r"\n{3,}", "\n\n", r.stdout.decode("utf-8", "ignore").strip())
    return body, {"text_found": bool(body)}


def xlsx_md(src: Path):
    import openpyxl

    wb = openpyxl.load_workbook(src, read_only=True, data_only=True)
    out = []
    for ws in wb.worksheets:
        rows, truncated = [], False
        for i, row in enumerate(ws.iter_rows(values_only=True)):
            if i >= MAX_XLSX_ROWS:
                truncated = True
                break
            cells = ["" if v is None else re.sub(r"\s+", " ", str(v)).strip().replace("|", "\\|") for v in row]
            while cells and not cells[-1]:
                cells.pop()
            rows.append(cells)
        out.append(f"## Sheet: {ws.title}")
        table = _md_table(rows)
        out.append(table or "_(empty)_")
        if truncated:
            out.append(f"_(truncated after {MAX_XLSX_ROWS} rows)_")
    wb.close()
    body = "\n\n".join(out)
    return body, {"sheets": len(wb.worksheets), "text_found": "|" in body}


CONVERTERS = {
    ".pdf": ("pdf", pdf_md),
    ".docx": ("docx", docx_md),
    ".doc": ("doc", textutil_md),
    ".rtf": ("rtf", textutil_md),
    ".odt": ("odt", textutil_md),
    ".xlsx": ("xlsx", xlsx_md),
    ".xlsm": ("xlsx", xlsx_md),
}


# ---------- helpers ----------

def yaml_str(v) -> str:
    return json.dumps(v, ensure_ascii=False)  # JSON strings are valid YAML scalars


def front_matter(meta: dict) -> str:
    lines = ["---"]
    for k, v in meta.items():
        if k == "linked_from":
            lines.append("linked_from:")
            for ref in v:
                lines.append(f"  - page: {yaml_str(ref['page'])}")
                lines.append(f"    page_title: {yaml_str(ref['page_title'])}")
                lines.append(f"    page_type: {yaml_str(ref['page_type'])}")
                lines.append(f"    link_text: {yaml_str(ref['link_text'])}")
        elif isinstance(v, bool):
            lines.append(f"{k}: {'true' if v else 'false'}")
        elif isinstance(v, (int, float)):
            lines.append(f"{k}: {v}")
        elif v is not None:
            lines.append(f"{k}: {yaml_str(v)}")
    lines.append("---")
    return "\n".join(lines)


BANNER = "Ministerul Investițiilor și Proiectelor Europene Bine ați venit"


def clean_page_title(title: str, url: str) -> str:
    """Older scrapes stored the site banner as title on program/guide pages; derive one from the URL instead."""
    if title and not title.startswith(BANNER):
        return title
    slug = url.rstrip("/").rsplit("/", 1)[-1]
    return slug.replace("-", " ").capitalize() if slug else title


def page_links(out: Path, domain: str) -> dict[str, list[dict]]:
    """Map 'wp-content/uploads/...' path -> pages on the site that link to it."""
    refs: dict[str, list[dict]] = {}
    with open(out / "pages.jsonl", encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            p = json.loads(line)
            for d in p["documents"]:
                if f"{domain}/" not in d["url"]:
                    continue
                key = d["url"].split(f"{domain}/", 1)[1]
                lst = refs.setdefault(key, [])
                if not any(r["page"] == p["url"] for r in lst):
                    lst.append({"page": p["url"], "page_title": clean_page_title(p["title"], p["url"]), "page_type": p["type"], "link_text": d["text"]})
    return refs


def unpack(archive: Path, dest: Path) -> bool:
    if dest.exists() and any(dest.iterdir()):
        return True
    dest.mkdir(parents=True, exist_ok=True)
    # bsdtar refuses absolute paths and ".." entries by default, so members stay inside dest.
    r = subprocess.run(["bsdtar", "-xf", str(archive), "-C", str(dest)], capture_output=True, timeout=600)
    if r.returncode != 0:
        print(f"  ! unpack failed {archive.name}: {r.stderr.decode('utf-8', 'ignore')[:200]}")
    return any(dest.rglob("*"))


CONVERSION_KEYS = ("format", "pages", "sheets", "text_found", "converted")


def split_md(dest: Path) -> tuple[dict, str]:
    """Return (conversion fields from the front matter, body after the front matter) of an existing .md."""
    text = dest.read_text(encoding="utf-8")
    end = text.find("\n---\n", 4)
    head, body = text[4:end], text[end + 5:].lstrip("\n")
    fields = {}
    for line in head.splitlines():
        k, _, v = line.partition(": ")
        if k in CONVERSION_KEYS:
            fields[k] = json.loads(v) if v[:1] in '"[{' or v in ("true", "false") or v.isdigit() else v
    # drop the old "# title" heading; it is rewritten from the current metadata
    if body.startswith("# "):
        body = body.split("\n", 1)[1].lstrip("\n") if "\n" in body else ""
    return fields, body


def write_md(dest: Path, meta: dict, body: str) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(f"{front_matter(meta)}\n\n# {meta.get('title') or dest.stem}\n\n{body}\n", encoding="utf-8")


def convert(src: Path, dest: Path, meta: dict, force: bool, refresh_meta: bool):
    """Return (status, final metadata). status is None for unsupported file types."""
    kind = CONVERTERS.get(src.suffix.lower())
    if not kind:
        return None, meta
    if dest.exists() and not force:
        fields, body = split_md(dest)
        meta = {**meta, **fields}
        if refresh_meta:
            write_md(dest, meta, body)
        return "skipped", meta
    fmt, fn = kind
    try:
        body, extra = fn(src)
    except Exception as e:
        try:  # e.g. an old .doc saved with a .docx name: textutil sniffs the real format
            body, extra = textutil_md(src)
            if not extra["text_found"]:
                raise ValueError("no text")
            fmt = "textutil"
        except Exception:
            print(f"  ! {src.name}: {type(e).__name__}: {e}")
            return "failed", meta
    meta = {**meta, "format": fmt, **extra, "converted": date.today().isoformat()}
    write_md(dest, meta, body)
    return "converted", meta


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="mfe_output")
    ap.add_argument("--site", default="https://mfe.gov.ro", help="site the documents were downloaded from")
    ap.add_argument("--force", action="store_true", help="reconvert files that already have a .md")
    ap.add_argument("--refresh-meta", action="store_true",
                    help="rewrite the front matter (titles, linking pages) of existing .md files without reconverting")
    args = ap.parse_args()
    out = Path(args.out)
    docs, md_root, ex_root = out / "documents", out / "documents_md", out / "documents_extracted"
    site = args.site.rstrip("/")
    refs = page_links(out, urlparse(site).netloc.replace("www.", ""))

    index, counts = [], {"converted": 0, "skipped": 0, "failed": 0, "unsupported": 0}

    def record(result, src, dest):
        status, meta = result
        if status is None:
            counts["unsupported"] += 1
            print(f"  - unsupported: {src}")
            return
        counts[status] += 1
        if dest.exists():
            index.append({**{k: v for k, v in meta.items() if k != "linked_from"},
                          "md": str(dest.relative_to(out)), "linked_from": meta.get("linked_from", [])})

    for src in sorted(p for p in docs.rglob("*") if p.is_file()):
        if src.name.lower() in SKIP_NAMES or src.name.endswith(".part"):
            continue
        rel = src.relative_to(docs).as_posix()
        linked = refs.get(rel, [])
        base = {
            "title": linked[0]["link_text"] if linked and linked[0]["link_text"] else src.stem,
            "source_url": f"{site}/{rel}",
            "file": f"documents/{rel}",
            "linked_from": linked,
        }
        if src.suffix.lower() in ARCHIVES:
            ex_dir = ex_root / rel
            if not unpack(src, ex_dir):
                counts["failed"] += 1
                continue
            for member in sorted(p for p in ex_dir.rglob("*") if p.is_file()):
                if member.name.lower() in SKIP_NAMES or member.name.startswith("._") or "__MACOSX" in member.parts:
                    continue
                mrel = member.relative_to(ex_dir).as_posix()
                meta = {**base, "title": member.stem, "archive": base["file"], "archive_member": mrel,
                        "file": f"documents_extracted/{rel}/{mrel}"}
                dest = md_root / rel / (mrel + ".md")
                record(convert(member, dest, meta, args.force, args.refresh_meta), member, dest)
            continue
        dest = md_root / (rel + ".md")
        record(convert(src, dest, base, args.force, args.refresh_meta), src, dest)

    (out / "documents_index.json").write_text(json.dumps(index, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"{len(index)} Markdown files in {md_root} | " + ", ".join(f"{k}: {v}" for k, v in counts.items()))


if __name__ == "__main__":
    main()
