#!/usr/bin/env python3
"""
Weekly HKFEI -> mbwong.github.io sync script for GitHub Actions (and local dry-runs).

Implements the conservative maintain-personal-website workflow:
  1. Queries hkfei.org.hk WP REST API for hkfei_article and hkfei_research.
  2. Filters to posts authored by 王柏林 / Michael Wong newer than synced_state.json.
  3. Skips AI-translated English posts and ambiguous/unrecognized venues.
  4. Generates PDFs via make_article_pdf.py (never overwrites existing PDFs).
  5. Inserts entries reverse-chronologically into content/sections/*.md.
  6. Validates (and reorders only if out of order) data/working_papers/list.yaml
     and data/publications/list.yaml; flags forthcoming/accepted papers for review.
  7. Updates static/CV.docx (preserving raw OOXML namespaces) and re-renders
     static/pdf/CV.pdf via headless LibreOffice when new articles/reports were added.
  8. Writes touched paths to --manifest, GitHub Actions outputs, and step summary.
"""

import argparse
import html as htmlmod
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

import yaml

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
import make_article_pdf  # noqa: E402

REPO_ROOT = Path.cwd()
STATE_PATH = SCRIPT_DIR / "synced_state.json"

API = "https://hkfei.org.hk/wp-json/wp/v2"
CPTS = ("hkfei_article", "hkfei_research")
USER_AGENT = "Mozilla/5.0 (compatible; mbwong-site-sync/1.0; +https://mbwong.com)"

ZH_NEWSPAPER_MAP = {
    "明報": "明報",
    "Ming Pao": "明報",
    "MingPao": "明報",
    "信報": "信報",
    "HKEJ": "信報",
    "Hong Kong Economic Journal": "信報",
    "香港信報": "香港信報",
    "香港經濟日報": "香港經濟日報",
    "HKET": "香港經濟日報",
    "南華早報": "南華早報",
    "SCMP": "南華早報",
    "South China Morning Post": "南華早報",
}

EN_NEWSPAPER_MAP = {
    "Ming Pao": "Ming Pao",
    "MingPao": "Ming Pao",
    "HKEJ": "Hong Kong Economic Journal",
    "Hong Kong Economic Journal": "Hong Kong Economic Journal",
    "SCMP": "South China Morning Post",
    "South China Morning Post": "South China Morning Post",
    "HKET": "Hong Kong Economic Times",
}

MONTH_MAP = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}

PUNCT_RE = re.compile(r"[\s\u3000《》「」『』（）()：:；;—–\-，,、？?！!“”\"'‘’·.。]")
ENTRY_DATE_RE = re.compile(r"\(.*?(\d{4})-(\d{1,2})-(\d{1,2})")
MONTH_YEAR_RE = re.compile(
    r"\b(January|February|March|April|May|June|July|August|September|October|November|December|"
    r"Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\s+(\d{4})\b",
    re.I,
)
YEAR_ONLY_RE = re.compile(r"\b((?:19|20)\d{2})\b")

ENGLISH_STOPWORDS = {
    "a", "an", "the", "of", "in", "on", "to", "for", "and", "or", "with", "from",
    "by", "at", "as", "is", "are", "be", "that", "into", "over", "its", "their",
}


def write_summary(lines):
    text = "\n".join(lines).rstrip() + "\n"
    print(text)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(text + "\n")


def set_github_output(key, value):
    output_path = os.environ.get("GITHUB_OUTPUT")
    if not output_path:
        return
    with open(output_path, "a", encoding="utf-8") as f:
        if "\n" in value:
            delim = "EOF_SYNC_HKFEI"
            f.write(f"{key}<<{delim}\n{value}\n{delim}\n")
        else:
            f.write(f"{key}={value}\n")


def normalize_title_key(title):
    t = make_article_pdf.normalize_digits(htmlmod.unescape(title))
    return PUNCT_RE.sub("", t).lower()


def clean_title(raw_title):
    t = re.sub(r"<[^>]+>", "", raw_title or "")
    t = make_article_pdf.normalize_digits(htmlmod.unescape(t)).strip()
    return t.strip("《》").strip()


def effective_date(post):
    meta = post.get("meta") or {}
    d = (meta.get("hkfei_report_date") or "").strip() or (post.get("date") or "")
    return d[:10]


def format_date_no_zero(date_iso):
    y, m, d = date_iso[:10].split("-")
    return f"{int(y)}-{int(m)}-{int(d)}"


def parse_date_tuple_from_text(text):
    m = ENTRY_DATE_RE.search(text)
    if m:
        return (int(m.group(1)), int(m.group(2)), int(m.group(3)))
    mm = MONTH_YEAR_RE.search(text)
    if mm:
        return (int(mm.group(2)), MONTH_MAP[mm.group(1).lower()], 0)
    ym = YEAR_ONLY_RE.search(text)
    if ym:
        return (int(ym.group(1)), 0, 0)
    return (0, 0, 0)


def fetch_posts():
    all_posts = {}
    for cpt in CPTS:
        url = (
            f"{API}/{cpt}?per_page=20&orderby=date&order=desc"
            "&_fields=id,date,link,title,content,excerpt,meta"
        )
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.load(resp)
        except Exception as exc:
            raise RuntimeError(f"Failed to fetch {cpt} from HKFEI API: {exc}") from exc

        if not isinstance(data, list):
            raise RuntimeError(f"Unexpected API response shape for {cpt}: expected list")
        for item in data:
            if not isinstance(item, dict):
                raise RuntimeError(f"Unexpected item shape in {cpt}")
            for required in ("id", "date", "title", "meta"):
                if required not in item:
                    raise RuntimeError(f"Missing field {required!r} in {cpt} item")
            if not isinstance(item.get("title"), dict) or "rendered" not in item["title"]:
                raise RuntimeError(f"Unexpected title shape in {cpt} item {item.get('id')}")
        all_posts[cpt] = data
    return all_posts


def parse_zh_coauthors(byline):
    b = make_article_pdf.normalize_digits(byline or "").strip()
    if "王柏林" not in b:
        return None
    parts = [p.strip() for p in re.split(r"[、,，/＆&]+", b) if p.strip()]
    coauthors = [p for p in parts if p != "王柏林"]
    if not coauthors:
        return ""
    if len(coauthors) == 1:
        return f", 與{coauthors[0]}"
    if len(coauthors) == 2:
        return f", 與{coauthors[0]}和{coauthors[1]}"
    return f", 與{'、'.join(coauthors[:-1])}和{coauthors[-1]}"


def parse_en_coauthors(byline):
    b = (byline or "").strip()
    if not re.search(r"\bMichael(?:\s+B\.?)?\s+Wong\b", b):
        return None
    parts = [
        p.strip()
        for p in re.split(r"(?:,|\band\b|、)+", b)
        if p.strip()
    ]
    coauthors = [
        p for p in parts if not re.fullmatch(r"Michael(?:\s+B\.?)?\s+Wong", p)
    ]
    if not coauthors:
        return ""
    if len(coauthors) == 1:
        return f", with {coauthors[0]}"
    if len(coauthors) == 2:
        return f", with {coauthors[0]} and {coauthors[1]}"
    return f", with {', '.join(coauthors[:-1])}, and {coauthors[-1]}"


def is_ai_translation(post):
    content = (post.get("content") or {}).get("rendered") or ""
    low = htmlmod.unescape(content).lower()
    return (
        "translation supported by ai" in low
        or "translated by ai" in low
    )


def load_existing_title_keys(rel_paths):
    keys = set()
    for rel in rel_paths:
        path = REPO_ROOT / rel
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8")
        for m in re.finditer(r"\[([^\]]+)\]\(", text):
            keys.add(normalize_title_key(m.group(1)))
    return keys


def make_zh_pdf_filename(title):
    name = re.sub(r"[\s\u3000]+", "-", title.strip())
    name = re.sub(r"[/\\:]", "", name)
    name = re.sub(r"-{2,}", "-", name).strip("-")
    return f"{name}.pdf"


def make_en_pdf_filename(title):
    words = re.findall(r"[A-Za-z0-9]+", title)
    filtered = [w for w in words if w.lower() not in ENGLISH_STOPWORDS]
    chosen = (filtered or words)[:5]
    stem = "_".join(w if w.isupper() and len(w) <= 5 else w.capitalize() for w in chosen)
    if not stem:
        stem = "Article"
    return f"{stem}.pdf"


def insert_into_markdown(rel_path, entry_line, date_tuple):
    path = REPO_ROOT / rel_path
    text = path.read_text(encoding="utf-8")
    blocks = [b.strip() for b in re.split(r"\n\s*\n", text.strip()) if b.strip()]
    insert_idx = len(blocks)
    for i, block in enumerate(blocks):
        bt = parse_date_tuple_from_text(block)
        if date_tuple >= bt:
            insert_idx = i
            break
    blocks.insert(insert_idx, entry_line)
    path.write_text("\n\n".join(blocks) + "\n", encoding="utf-8")


# ------------------------------------------------------------ YAML sorting

def _yaml_sort_key(block_text, is_publications=False):
    m = re.search(r'^\s*(?:note|book):\s*"?([^"\n]+)"?', block_text, flags=re.M)
    val = m.group(1).strip() if m else ""
    low = val.lower()
    if is_publications and any(
        k in low for k in ("forthcoming", "accepted", "in press")
    ):
        return (1, 9999, 99)
    mm = MONTH_YEAR_RE.search(val)
    if mm:
        return (0, int(mm.group(2)), MONTH_MAP[mm.group(1).lower()])
    ym = YEAR_ONLY_RE.search(val)
    if ym:
        return (0, int(ym.group(1)), 0)
    return (0, 0, 0)


def check_and_sort_yaml(rel_path, is_publications=False, dry_run=False):
    """Validate YAML; reorder raw '- title:' blocks only if out of order."""
    path = REPO_ROOT / rel_path
    raw = path.read_text(encoding="utf-8")
    data = yaml.safe_load(raw)
    if not isinstance(data, dict) or not isinstance(data.get("works"), list):
        raise RuntimeError(f"Unexpected YAML structure in {rel_path}")

    forthcoming = []
    if is_publications:
        for w in data["works"]:
            book = str(w.get("book") or "")
            if any(k in book.lower() for k in ("forthcoming", "accepted", "in press")):
                forthcoming.append((str(w.get("title") or ""), book))

    # Split into header + raw '- title:' blocks
    m_first = re.search(r"(?m)^-\s+title:", raw)
    if not m_first:
        return False, forthcoming
    header = raw[: m_first.start()]
    body = raw[m_first.start() :]
    starts = [m.start() for m in re.finditer(r"(?m)^-\s+title:", body)]
    blocks = []
    for i, start in enumerate(starts):
        end = starts[i + 1] if i + 1 < len(starts) else len(body)
        blocks.append(body[start:end].strip("\n"))

    keys = [_yaml_sort_key(b, is_publications=is_publications) for b in blocks]
    sorted_indices = sorted(range(len(blocks)), key=lambda i: keys[i], reverse=True)
    if sorted_indices == list(range(len(blocks))):
        return False, forthcoming

    if not dry_run:
        reordered = header + "\n\n".join(blocks[i] for i in sorted_indices) + "\n"
        # Verify reordered YAML still parses cleanly with same number of works
        check = yaml.safe_load(reordered)
        if not isinstance(check, dict) or len(check.get("works", [])) != len(data["works"]):
            raise RuntimeError(f"Refusing to write invalid reordered YAML for {rel_path}")
        path.write_text(reordered, encoding="utf-8")

    return True, forthcoming


# ------------------------------------------------------------ CV updating

def _find_paragraphs(xml_str):
    """Return list of (start, end, p_xml, text) for every <w:p> in xml_str."""
    out = []
    for m in re.finditer(r"<w:p(?:\s[^>]*)?>.*?</w:p>", xml_str, flags=re.S):
        p_xml = m.group(0)
        texts = re.findall(r"<w:t(?:\s[^>]*)?>(.*?)</w:t>", p_xml, flags=re.S)
        joined = htmlmod.unescape("".join(texts))
        out.append((m.start(), m.end(), p_xml, joined))
    return out


def _clone_cv_paragraph(template_p, new_text):
    p = re.sub(r'\s+w14:paraId="[^"]*"', "", template_p)
    p = re.sub(r'\s+w14:textId="[^"]*"', "", p)
    t_matches = list(re.finditer(r"(<w:t(?:\s[^>]*)?>)(.*?)(</w:t>)", p, flags=re.S))
    if len(t_matches) != 1:
        raise RuntimeError(
            f"CV template paragraph expected 1 <w:t>, got {len(t_matches)}"
        )
    tm = t_matches[0]
    open_tag = tm.group(1)
    if 'xml:space="preserve"' not in open_tag:
        open_tag = open_tag[:-1] + ' xml:space="preserve">'
    return p[: tm.start()] + open_tag + xml_escape(new_text) + tm.group(3) + p[tm.end() :]


def update_cv(added_items):
    """Insert newly added items into static/CV.docx and re-render static/pdf/CV.pdf."""
    cv_docx = REPO_ROOT / "static" / "CV.docx"
    with zipfile.ZipFile(cv_docx, "r") as zin:
        contents = {
            info.filename: zin.read(info.filename)
            for info in zin.infolist()
            if not info.is_dir()
        }

    doc_xml = contents["word/document.xml"].decode("utf-8")

    for item in added_items:
        cv_section = item["cv_section"]
        cv_text = item["cv_text"]
        date_tuple = item["date_tuple"]

        if cv_text in doc_xml:
            continue

        paras = _find_paragraphs(doc_xml)
        heading_idx = None
        for i, (_, _, _, text) in enumerate(paras):
            if text.strip() == cv_section:
                heading_idx = i
                break
        if heading_idx is None:
            raise RuntimeError(f"Could not find CV section heading: {cv_section!r}")

        section_paras = []
        for i in range(heading_idx + 1, len(paras)):
            p_start, p_end, p_xml, text = paras[i]
            if not text.strip():
                break
            section_paras.append((p_start, p_end, p_xml, text))
        if not section_paras:
            raise RuntimeError(f"CV section {cv_section!r} appears empty")

        # Choose a clean single-<w:t> template paragraph from this section
        template_p = None
        for _, _, p_xml, _ in section_paras:
            if len(re.findall(r"<w:t(?:\s[^>]*)?>.*?</w:t>", p_xml, flags=re.S)) == 1:
                template_p = p_xml
                break
        if template_p is None:
            raise RuntimeError(f"No single-run template paragraph found in CV section {cv_section!r}")

        insert_pos = section_paras[-1][1]  # fallback: after last entry in section
        for p_start, _, _, text in section_paras:
            if date_tuple >= parse_date_tuple_from_text(text):
                insert_pos = p_start
                break

        new_p = _clone_cv_paragraph(template_p, cv_text)
        doc_xml = doc_xml[:insert_pos] + new_p + doc_xml[insert_pos:]

    # Validate well-formedness before writing docx
    ET.fromstring(doc_xml.encode("utf-8"))
    contents["word/document.xml"] = doc_xml.encode("utf-8")

    ordered_names = ["[Content_Types].xml"] + [
        name for name in contents.keys() if name != "[Content_Types].xml"
    ]
    with zipfile.ZipFile(cv_docx, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for name in ordered_names:
            zout.writestr(name, contents[name])

    # Render CV.pdf with LibreOffice headless
    soffice = None
    for cand in (
        os.environ.get("SOFFICE_BIN"),
        "/Users/mbwong/Applications/LibreOffice.app/Contents/MacOS/soffice",
        "/Applications/LibreOffice.app/Contents/MacOS/soffice",
        shutil.which("soffice"),
        shutil.which("libreoffice"),
    ):
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            soffice = cand
            break
    if not soffice:
        raise RuntimeError("Could not find LibreOffice soffice binary to render CV.pdf")

    pdf_dir = REPO_ROOT / "static" / "pdf"
    res = subprocess.run(
        [soffice, "--headless", "--convert-to", "pdf", "--outdir", str(pdf_dir), str(cv_docx)],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        raise RuntimeError(f"LibreOffice failed ({res.returncode}): {res.stderr or res.stdout}")
    cv_pdf = pdf_dir / "CV.pdf"
    if not cv_pdf.exists() or not cv_pdf.read_bytes().startswith(b"%PDF-"):
        raise RuntimeError("Rendered static/pdf/CV.pdf is missing or not a valid PDF")


def main():
    parser = argparse.ArgumentParser(description="Sync HKFEI publications to mbwong.github.io")
    parser.add_argument("--dry-run", action="store_true", help="Check without editing files")
    parser.add_argument("--manifest", help="Write touched repo-relative paths (one per line)")
    args = parser.parse_args()

    state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    min_date = state.get("min_date", "2026-12-25")
    processed_ids = set(int(x) for x in state.get("processed_ids", []))

    try:
        all_posts = fetch_posts()
    except RuntimeError as exc:
        write_summary([
            "## HKFEI Sync Error",
            "",
            f"HKFEI API unavailable / shape changed, couldn't crawl cleanly: `{exc}`",
        ])
        set_github_output("changed", "false")
        return 1

    # Index same-date posts by (cpt, date, lang) for cross-checks
    by_cpt_date_lang = {}
    for cpt, posts in all_posts.items():
        for p in posts:
            lang = ((p.get("meta") or {}).get("_hkfei_lang") or "zh").strip().lower()
            by_cpt_date_lang.setdefault((cpt, effective_date(p), lang), []).append(p)

    zh_existing = load_existing_title_keys([
        "content/sections/chinese_reports.md",
        "content/sections/chinese_articles.md",
    ])
    en_existing = load_existing_title_keys([
        "content/sections/policy_reports.md",
        "content/sections/newspaper_articles.md",
    ])

    candidates = []
    skipped = []
    newly_processed_ids = set()

    for cpt in CPTS:
        for post in all_posts[cpt]:
            pid = int(post["id"])
            date_iso = effective_date(post)
            if pid in processed_ids or date_iso < min_date:
                continue

            meta = post.get("meta") or {}
            lang = (meta.get("_hkfei_lang") or "zh").strip().lower()
            byline = meta.get("hkfei_author_byline") or ""
            raw_venue = (meta.get("hkfei_publication") or "").strip()
            title = clean_title(post["title"]["rendered"])
            title_key = normalize_title_key(title)

            if lang == "zh":
                coauthor_str = parse_zh_coauthors(byline)
                if coauthor_str is None:
                    continue
                if title_key in zh_existing:
                    newly_processed_ids.add(pid)
                    continue
            elif lang == "en":
                coauthor_str = parse_en_coauthors(byline)
                if coauthor_str is None:
                    continue
                if is_ai_translation(post):
                    skipped.append(f"- Skipped (AI-translated EN): `{title}` ({date_iso}, post {pid})")
                    newly_processed_ids.add(pid)
                    continue
                # Cross-check same-date zh post byline if present
                zh_peers = by_cpt_date_lang.get((cpt, date_iso, "zh"), [])
                if zh_peers and all("王柏林" not in make_article_pdf.normalize_digits((z.get("meta") or {}).get("hkfei_author_byline") or "") for z in zh_peers):
                    skipped.append(f"- Flagged (EN lists Michael Wong but same-date ZH does not): `{title}` ({date_iso}, post {pid})")
                    continue
                if title_key in en_existing:
                    newly_processed_ids.add(pid)
                    continue
            else:
                skipped.append(f"- Flagged (unknown language `{lang}`): `{title}` ({date_iso}, post {pid})")
                continue

            # Classify venue & target files conservatively
            if cpt == "hkfei_research":
                if lang == "zh":
                    venue = "香港經濟政策綠皮書" if "綠皮書" in (raw_venue + title) else "未來經濟學院研究報告"
                    md_path = "content/sections/chinese_reports.md"
                    cv_section = "政策報告"
                else:
                    venue = (
                        "Hong Kong Economic Policy Green Paper"
                        if "green paper" in (raw_venue + title).lower()
                        else "HKFEI research report"
                    )
                    md_path = "content/sections/policy_reports.md"
                    cv_section = "POLICY REPORTS"
            else:
                if not raw_venue:
                    skipped.append(f"- Flagged (missing venue): `{title}` ({date_iso}, post {pid})")
                    continue
                if lang == "zh":
                    if raw_venue in ZH_NEWSPAPER_MAP:
                        venue = ZH_NEWSPAPER_MAP[raw_venue]
                        # Skip zh translation of same-date EN SCMP op-ed (matches commit c0306cd3)
                        if venue == "南華早報":
                            en_peers = by_cpt_date_lang.get((cpt, date_iso, "en"), [])
                            has_scmp_en = any(
                                EN_NEWSPAPER_MAP.get(((e.get("meta") or {}).get("hkfei_publication") or "").strip())
                                == "South China Morning Post"
                                for e in en_peers
                            )
                            if has_scmp_en:
                                skipped.append(
                                    f"- Flagged/skipped (ZH version of same-date SCMP English op-ed): `{title}` ({date_iso}, post {pid})"
                                )
                                newly_processed_ids.add(pid)
                                continue
                        md_path = "content/sections/chinese_articles.md"
                        cv_section = "報刊文章"
                    elif raw_venue in {"HKFEI", "未來經濟學院", "未來經濟學院研究報告"}:
                        venue = "未來經濟學院研究報告"
                        md_path = "content/sections/chinese_reports.md"
                        cv_section = "政策報告"
                    else:
                        skipped.append(
                            f"- Flagged (unrecognized venue `{raw_venue}`): `{title}` ({date_iso}, post {pid})"
                        )
                        continue
                else:
                    if raw_venue in EN_NEWSPAPER_MAP:
                        venue = EN_NEWSPAPER_MAP[raw_venue]
                        md_path = "content/sections/newspaper_articles.md"
                        cv_section = "NEWSPAPER ARTICLES"
                    elif raw_venue == "HKFEI":
                        venue = "HKFEI research report"
                        md_path = "content/sections/policy_reports.md"
                        cv_section = "POLICY REPORTS"
                    else:
                        skipped.append(
                            f"- Flagged (unrecognized EN venue `{raw_venue}`): `{title}` ({date_iso}, post {pid})"
                        )
                        continue

            y, m, d = date_iso.split("-")
            date_str = format_date_no_zero(date_iso)
            date_tuple = (int(y), int(m), int(d))
            pdf_name = make_zh_pdf_filename(title) if lang == "zh" else make_en_pdf_filename(title)
            pdf_rel = f"static/pdf/{pdf_name}"
            if (REPO_ROOT / pdf_rel).exists():
                skipped.append(
                    f"- Flagged (PDF already exists at `{pdf_rel}`, refusing to overwrite): `{title}` ({date_str}, post {pid})"
                )
                continue

            if cv_section == "NEWSPAPER ARTICLES":
                cv_text = f"“{title}” ({venue}, {date_str}{coauthor_str})"
            else:
                cv_text = f"{title} ({venue}, {date_str}{coauthor_str})"

            candidates.append({
                "id": pid,
                "cpt": cpt,
                "lang": lang,
                "title": title,
                "title_key": title_key,
                "venue": venue,
                "date_iso": date_iso,
                "date_str": date_str,
                "date_tuple": date_tuple,
                "coauthor_str": coauthor_str,
                "md_path": md_path,
                "md_line": f"[{title}](/pdf/{pdf_name}) ({venue}, {date_str}{coauthor_str})",
                "pdf_name": pdf_name,
                "pdf_rel": pdf_rel,
                "cv_section": cv_section,
                "cv_text": cv_text,
            })

    # Process oldest-first so repeated insertions land cleanly newest-first
    candidates.sort(key=lambda x: (x["date_tuple"], x["id"]))

    touched_files = []
    added = []
    flags = []

    for item in candidates:
        if args.dry_run:
            added.append(item)
            continue

        pdf_abs = REPO_ROOT / item["pdf_rel"]
        cpt_used, _, notes_warning, has_images = make_article_pdf.generate_pdf(
            item["id"], str(pdf_abs)
        )
        if not pdf_abs.exists() or not pdf_abs.read_bytes().startswith(b"%PDF-"):
            raise RuntimeError(f"Generated PDF {item['pdf_rel']} is invalid for post {item['id']}")
        if notes_warning:
            flags.append(f"- `{item['title']}`: inline footnote markers present, but CMS stores no footnote texts.")
        if has_images:
            flags.append(f"- `{item['title']}`: post contains embedded images/figures — worth a quick visual check.")

        insert_into_markdown(item["md_path"], item["md_line"], item["date_tuple"])
        touched_files.append(item["pdf_rel"])
        touched_files.append(item["md_path"])
        newly_processed_ids.add(item["id"])
        added.append(item)

    # YAML list validation & ordering check
    wp_reordered, _ = check_and_sort_yaml(
        "data/working_papers/list.yaml", is_publications=False, dry_run=args.dry_run
    )
    pub_reordered, forthcoming = check_and_sort_yaml(
        "data/publications/list.yaml", is_publications=True, dry_run=args.dry_run
    )
    if wp_reordered and not args.dry_run:
        touched_files.append("data/working_papers/list.yaml")
        flags.append("- `data/working_papers/list.yaml` was re-sorted newest-first — please reconcile CV Working Papers if needed.")
    if pub_reordered and not args.dry_run:
        touched_files.append("data/publications/list.yaml")
        flags.append("- `data/publications/list.yaml` was re-sorted newest-first — please reconcile CV Publications if needed.")

    # Update CV.docx & CV.pdf only if new articles/reports were added
    if added and not args.dry_run:
        update_cv(added)
        touched_files.append("static/CV.docx")
        touched_files.append("static/pdf/CV.pdf")

    # Deduplicate touched_files preserving order
    touched_files = list(dict.fromkeys(touched_files))
    changed = bool(touched_files)

    # Only persist synced_state.json when content changes occurred (avoid empty state-only commits)
    if changed and not args.dry_run:
        merged_ids = sorted(processed_ids | newly_processed_ids)
        state["min_date"] = min_date
        state["processed_ids"] = merged_ids
        STATE_PATH.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
        touched_files.append(".github/scripts/synced_state.json")

    if args.manifest:
        Path(args.manifest).write_text("\n".join(touched_files) + ("\n" if touched_files else ""), encoding="utf-8")

    # Build commit message & summary
    if added:
        label = ", ".join(f"{a['title']} ({a['date_str']})" for a in added)
        prefix = "Add HKFEI article" if len(added) == 1 else "Add HKFEI articles"
        commit_msg = f"{prefix}: {label}"
    elif wp_reordered or pub_reordered:
        commit_msg = "Reorder academic paper YAML lists newest-first"
    else:
        commit_msg = ""

    set_github_output("changed", "true" if changed else "false")
    set_github_output("commit_message", commit_msg)

    lines = ["## HKFEI Weekly Website Sync", ""]
    if args.dry_run:
        lines.append("> **Dry run** — no files were modified, committed, or deployed.")
        lines.append("")
    if added:
        lines.append(f"### Added ({len(added)})")
        for a in added:
            lines.append(f"- **{a['title']}** ({a['venue']}, {a['date_str']}{a['coauthor_str']}) → `{a['md_path']}`")
        lines.append("")
    else:
        lines.append("No new HKFEI articles or research reports found.")
        lines.append("")
    if skipped:
        lines.append("### Skipped / Flagged")
        lines.extend(skipped)
        lines.append("")
    if flags:
        lines.append("### Notes for Manual Review")
        lines.extend(flags)
        lines.append("")
    if forthcoming:
        lines.append("### Forthcoming / Accepted Papers Reminder")
        for title, book in forthcoming:
            lines.append(f"- *{title}* — `{book}` (verify periodically on the publisher's site)")
        lines.append("")
    if touched_files and not args.dry_run:
        lines.append("### Files Touched")
        for f in touched_files:
            lines.append(f"- `{f}`")
        lines.append("")

    write_summary(lines)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
