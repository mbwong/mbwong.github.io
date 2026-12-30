#!/usr/bin/env python3
"""
Generate an HKFEI-house-style PDF for an article / research report from the
hkfei.org.hk WordPress REST API.

Cross-platform version (macOS + Linux GitHub Actions). Output matches the look
of the PDFs HKFEI used to publish (navy #27275C headings, serif/CJK typography,
justified CJK body, and a repeating footer with page numbers). Newspaper PDFs
begin directly with the article text, without a CMS excerpt or summary block;
research reports retain their abstract/summary block.

Usage:
    python3 make_article_pdf.py <post-id-or-url> <output.pdf>

Requires: Google Chrome or Chromium (driven headless over the DevTools Protocol;
the minimal websocket client below avoids any third-party dependency).
"""

import base64
import html as htmlmod
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

API = "https://hkfei.org.hk/wp-json/wp/v2"
CPTS = ("hkfei_article", "hkfei_research")
ACCENT = "#27275C"
USER_AGENT = "Mozilla/5.0 (compatible; mbwong-site-sync/1.0; +https://mbwong.com)"


def find_chrome():
    """Locate a Chrome or Chromium binary on macOS or Linux."""
    candidates = [
        os.environ.get("CHROME_BIN"),
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        shutil.which("google-chrome"),
        shutil.which("google-chrome-stable"),
        shutil.which("chromium-browser"),
        shutil.which("chromium"),
    ]
    for path in candidates:
        if path and os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    raise RuntimeError(
        "Could not find Google Chrome or Chromium. Set CHROME_BIN or install chrome/chromium."
    )


def _fetch_json(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


# ---------------------------------------------------------------- fetch

def fetch_post(ref):
    """Accept a numeric post id or a hkfei.org.hk URL; return (cpt, post json)."""
    post_id = None
    if str(ref).isdigit():
        post_id = int(ref)
    else:
        slug = urllib.parse.unquote(urllib.parse.urlparse(ref).path).strip("/").split("/")[-1]
        for cpt in CPTS:
            url = f"{API}/{cpt}?slug={urllib.parse.quote(slug)}&_fields=id"
            try:
                data = _fetch_json(url, timeout=30)
            except Exception:
                continue
            if data:
                post_id = data[0]["id"]
                break
        if post_id is None:
            raise SystemExit(f"Could not resolve a post from: {ref}")

    for cpt in CPTS:
        try:
            url = f"{API}/{cpt}/{post_id}?_fields=id,date,link,title,content,excerpt,meta"
            return cpt, _fetch_json(url, timeout=30)
        except urllib.error.HTTPError:
            continue
    raise SystemExit(f"Post {post_id} not found in {CPTS}")


# ---------------------------------------------------------------- content

def clean_content(raw):
    """Strip WP chrome, keeping only the article body markup we want to print."""
    c = raw
    # HKFEI's focus-topic chip ("AI and Education") is site furniture, not content.
    c = re.sub(r'<div class="hkfei-focus-topic-label".*?</div>', "", c, flags=re.S)
    # WP emits clamp()/line-height inline styles tuned for the web; drop them so
    # the print stylesheet wins.
    c = re.sub(r'\sstyle="[^"]*"', "", c)
    c = re.sub(r'\sclass="[^"]*"', "", c)
    # Empty paragraphs used as web spacers.
    c = re.sub(r"<p>\s*(?:&nbsp;)?\s*</p>", "", c)
    # The standalone "2026年7月30日《明報》" line is rendered in our byline instead.
    c = re.sub(r"<p>\s*\d{4}年[\d⼀-⿿]{0,4}?月?[^<]{0,24}?《[^》]+》\s*</p>", "", c, count=1)
    c = re.sub(r"<p>\s*\d{4}年[^<]{0,30}《[^》]+》\s*</p>", "", c, count=1)
    return c.strip()


def normalize_digits(s):
    """WP content mixes fullwidth/compat forms (⽉ ⼈ ⾹) in from the CMS."""
    table = {
        "⽉": "月", "⼈": "人", "⾹": "香", "⼦": "子", "⼤": "大", "⼩": "小",
        "⼿": "手", "⽔": "水", "⽯": "石", "⽜": "牛", "⽽": "而", "⾯": "面",
        "⾰": "革", "⿎": "鼓", "⼆": "二", "⽤": "用", "⾏": "行", "⽊": "木",
        "⻑": "長", "⾃": "自", "⽣": "生", "⽬": "目", "⻄": "西", "⿒": "齒",
    }
    for a, b in table.items():
        s = s.replace(a, b)
    return s


def _text(s):
    """Tags out, entities in, whitespace collapsed (no spaces injected in CJK)."""
    t = htmlmod.unescape(re.sub(r"<[^>]+>", "", s))
    return normalize_digits(re.sub(r"[ \t\r\n]+", " ", t)).strip()


def _dense(s):
    """Whitespace-free form, for comparing an excerpt against the body."""
    return re.sub(r"\s+", "", s)


def drop_leading_title(body, title):
    """Remove a duplicated title block at the start of the CMS body."""
    m = re.match(r"\s*<(p|h[1-6])(?:\s[^>]*)?>(.*?)</\1>", body, flags=re.S | re.I)
    if m and _dense(_text(m.group(2))) == _dense(title):
        return body[m.end():].strip()
    return body


def extract_summary(post, body):
    """Return (summary, body) — the abstract lifted out of the body."""
    m = re.match(r"\s*<p[^>]*>\s*(?:文章)?摘要\s*[:：]\s*(.*?)</p>", body, flags=re.S)
    if m:
        summary = _text(m.group(1))
        if summary:
            return summary, body[m.end():].strip()

    summary = _text(post.get("excerpt", {}).get("rendered", ""))
    summary = re.sub(r"\[\s*(?:…|\.\.\.)\s*\]\s*$", "", summary).strip()
    summary = re.sub(r"^(?:文章)?摘要\s*[:：]\s*", "", summary).strip()
    if not summary:
        return "", body
    dense = _dense(summary)
    if len(dense) > 400 or (dense[:40] and dense[:40] in _dense(_text(body))):
        return "", body
    return summary, body


def build_html(post, cpt):
    meta = post.get("meta") or {}
    lang = (meta.get("_hkfei_lang") or "zh").strip().lower()
    is_en = lang == "en"
    title = normalize_digits(
        htmlmod.unescape(re.sub(r"<[^>]+>", "", post["title"]["rendered"])).strip()
    )
    # Research reports come wrapped in 《》 upstream; the house PDFs print bare.
    title = title.strip("《》")

    byline = normalize_digits((meta.get("hkfei_author_byline") or "").strip())
    if is_en:
        byline = re.sub(r"\s*、\s*", ", ", byline)
    venue = (meta.get("hkfei_publication") or "").strip()
    if is_en:
        venue = {"MingPao": "Ming Pao", "HKFEI": "HKFEI"}.get(venue, venue)
    else:
        venue = {
            "MingPao": "明報",
            "Ming Pao": "明報",
            "HKEJ": "信報",
            "HKFEI": "未來經濟學院",
        }.get(venue, venue)

    date_raw = (meta.get("hkfei_report_date") or "").strip() or post["date"][:10]
    y, m, d = date_raw[:10].split("-")
    date_cn = f"{y} 年 {int(m)} 月 {int(d)} 日"
    month = (
        "January", "February", "March", "April", "May", "June",
        "July", "August", "September", "October", "November", "December",
    )[int(m) - 1]
    date_en = f"{month} {int(d)}, {y}"

    if is_en and cpt == "hkfei_research":
        source = f"HKFEI research report · {date_en}"
    elif is_en and venue:
        source = f"Originally published in {venue} · {date_en}"
    elif is_en:
        source = date_en
    elif cpt == "hkfei_research":
        source = f"未來經濟學院研究報告　{date_cn}"
    elif venue:
        source = f"原載於《{venue}》{date_cn}"
    else:
        source = date_cn

    body = normalize_digits(clean_content(post["content"]["rendered"]))
    body = drop_leading_title(body, title)
    # Newspaper PDFs begin with the article itself; research reports retain summary.
    summary, body = extract_summary(post, body)

    notes_html = ""
    try:
        notes = json.loads(meta.get("footnotes") or "[]")
    except Exception:
        notes = []
    if notes:
        items = "".join(f"<li>{n.get('content', '')}</li>" for n in notes)
        notes_heading = "Footnotes" if is_en else "註釋"
        notes_html = f'<div class="notes"><h3>{notes_heading}</h3><ol>{items}</ol></div>'

    summary_html = ""
    if cpt == "hkfei_research" and summary:
        label = "Abstract: " if is_en else "文章摘要："
        summary_html = f'<div class="summary">{label}{htmlmod.escape(summary)}</div>'

    return f"""<!doctype html>
<html lang="{'en' if is_en else 'zh-Hant'}"><head><meta charset="utf-8">
<title>{htmlmod.escape(title)}</title>
<style>
  @page {{ size: A4; margin: 20mm 18mm 18mm 18mm; }}
  html, body {{ margin: 0; padding: 0; }}
  body {{
    font-family: "Times", "Times New Roman", "Liberation Serif", "Songti TC", "Songti SC", "Noto Serif CJK TC", "Noto Serif CJK SC", serif;
    color: #000; font-size: 11.7pt; line-height: 1.95;
    text-align: justify; text-justify: inter-ideograph;
  }}
  h1 {{
    font-family: "Songti TC", "Songti SC", "Noto Serif CJK TC", "Noto Serif CJK SC", serif;
    color: {ACCENT}; font-size: 21pt; line-height: 1.32;
    margin: 0 0 14px 0; font-weight: 600;
  }}
  .byline {{ font-size: 12.5pt; margin: 0 0 10px 0; line-height: 1.5; }}
  .byline .authors {{ font-weight: 700; font-size: 14pt; }}
  .byline .source {{ font-size: 11.5pt; }}
  .summary {{
    font-style: italic; font-size: 11.5pt; line-height: 1.75;
    margin: 0 0 26px 0;
  }}
  h2 {{
    color: {ACCENT}; font-size: 14pt; font-weight: 700;
    margin: 22px 0 4px 0; line-height: 1.45; page-break-after: avoid;
  }}
  h2 strong {{ font-weight: 700; }}
  p {{ margin: 0 0 10px 0; }}
  figure {{ margin: 14px 0; break-inside: avoid; page-break-inside: avoid; }}
  img {{ max-width: 100%; height: auto; display: block; margin: 0 auto; }}
  table {{ width: 100%; border-collapse: collapse; margin: 10px 0; font-size: 9.8pt; line-height: 1.45; }}
  th, td {{ border: 1px solid #bbb; padding: 4px 8px; text-align: center; }}
  .notes {{ margin-top: 26px; border-top: 1px solid #bbb; padding-top: 10px; }}
  .notes h3 {{ color: {ACCENT}; font-size: 11.5pt; margin: 0 0 6px 0; }}
  .notes ol {{ margin: 0; padding-left: 18px; }}
  .notes li {{ font-size: 9.5pt; line-height: 1.6; margin-bottom: 4px; }}
  a {{ color: inherit; text-decoration: none; }}
</style></head>
<body>
  <h1>{htmlmod.escape(title)}</h1>
  <div class="byline">
    <span class="authors">{htmlmod.escape(byline)}</span>
    <span class="source"> {htmlmod.escape(source)}</span>
  </div>
  {summary_html}
  {body}
  {notes_html}
</body></html>"""


# ------------------------------------------------- minimal CDP over websocket

class WS:
    """Just enough RFC6455 client to drive Chrome; no third-party deps."""

    def __init__(self, url):
        u = urllib.parse.urlparse(url)
        self.sock = socket.create_connection((u.hostname, u.port), timeout=120)
        key = base64.b64encode(os.urandom(16)).decode()
        path = u.path + (("?" + u.query) if u.query else "")
        req = (
            f"GET {path} HTTP/1.1\r\nHost: {u.hostname}:{u.port}\r\n"
            f"Upgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            buf += self.sock.recv(4096)
        if b"101" not in buf.split(b"\r\n")[0]:
            raise RuntimeError("websocket upgrade failed: " + buf[:200].decode("latin1"))
        self.buf = buf.split(b"\r\n\r\n", 1)[1]

    def _read(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise RuntimeError("socket closed")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def send(self, obj):
        payload = json.dumps(obj).encode()
        header = bytearray([0x81])
        n = len(payload)
        if n < 126:
            header.append(0x80 | n)
        elif n < 1 << 16:
            header.append(0x80 | 126)
            header += struct.pack(">H", n)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", n)
        mask = os.urandom(4)
        header += mask
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def recv(self):
        """Return one complete (possibly fragmented) text message."""
        chunks = []
        while True:
            b0, b1 = self._read(2)
            fin, opcode = b0 & 0x80, b0 & 0x0F
            ln = b1 & 0x7F
            if ln == 126:
                ln = struct.unpack(">H", self._read(2))[0]
            elif ln == 127:
                ln = struct.unpack(">Q", self._read(8))[0]
            data = self._read(ln)
            if opcode == 0x8:
                raise RuntimeError("websocket closed by peer")
            if opcode in (0x9, 0xA):  # ping/pong: ignore
                continue
            chunks.append(data)
            if fin:
                return json.loads(b"".join(chunks).decode())


def print_to_pdf(html_path, out_pdf, lang="zh"):
    chrome = find_chrome()
    port = 9333
    profile = tempfile.mkdtemp(prefix="hkfei-chrome-")
    proc = subprocess.Popen(
        [
            chrome,
            "--headless=new",
            "--no-sandbox",
            "--disable-dev-shm-usage",
            f"--remote-debugging-port={port}",
            f"--user-data-dir={profile}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-gpu",
            "--run-all-compositor-stages-before-draw",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        target = None
        for _ in range(80):
            time.sleep(0.25)
            try:
                url = f"http://127.0.0.1:{port}/json/new?" + urllib.parse.quote(
                    "file://" + html_path, safe=":/"
                )
                req = urllib.request.Request(url, method="PUT")
                target = json.load(urllib.request.urlopen(req, timeout=10))
                break
            except Exception:
                continue
        if not target:
            raise RuntimeError("Chrome did not come up on the debugging port")

        ws = WS(target["webSocketDebuggerUrl"])
        i = 0

        def call(method, params=None, wait=True):
            nonlocal i
            i += 1
            mid = i
            ws.send({"id": mid, "method": method, "params": params or {}})
            if not wait:
                return None
            while True:
                msg = ws.recv()
                if msg.get("id") == mid:
                    if "error" in msg:
                        raise RuntimeError(f"{method}: {msg['error']}")
                    return msg.get("result", {})

        call("Page.enable")
        # Give webfonts/layout/images a beat to settle before printing.
        time.sleep(2.0)

        footer_label = (
            "Hong Kong Future Economy Institute" if lang == "en" else "未來經濟學院文摘"
        )
        footer = (
            '<div style="width:100%;font-size:7pt;color:#27275C;'
            'font-family:Songti TC,Noto Serif CJK TC,serif;padding:0 18mm;'
            'display:flex;align-items:center;gap:6px;">'
            f'<span style="white-space:nowrap;">{footer_label}</span>'
            '<span style="flex:1;border-top:0.6pt solid #27275C;"></span>'
            '<span style="color:#000;font-size:9pt;" class="pageNumber"></span>'
            "</div>"
        )
        res = call(
            "Page.printToPDF",
            {
                "printBackground": True,
                "paperWidth": 8.27,
                "paperHeight": 11.69,
                "marginTop": 0.79,
                "marginBottom": 0.71,
                "marginLeft": 0.71,
                "marginRight": 0.71,
                "displayHeaderFooter": True,
                "headerTemplate": "<div></div>",
                "footerTemplate": footer,
                "preferCSSPageSize": False,
            },
        )
        with open(out_pdf, "wb") as f:
            f.write(base64.b64decode(res["data"]))
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()
        shutil.rmtree(profile, ignore_errors=True)


def generate_pdf(ref, out_pdf):
    """Fetch post, build HTML, render PDF. Return (cpt, post, notes_warning, has_images)."""
    cpt, post = fetch_post(ref)
    html = build_html(post, cpt)
    raw_content = post.get("content", {}).get("rendered", "")
    has_images = "<img" in raw_content.lower() or "<figure" in raw_content.lower()

    notes_warning = False
    if "¹" in html or "²" in html:
        try:
            notes = json.loads((post.get("meta") or {}).get("footnotes") or "[]")
        except Exception:
            notes = []
        if not notes:
            notes_warning = True

    html_path = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", suffix=".html", delete=False, encoding="utf-8"
        ) as f:
            f.write(html)
            html_path = f.name
        lang = ((post.get("meta") or {}).get("_hkfei_lang") or "zh").strip().lower()
        print_to_pdf(html_path, out_pdf, lang=lang)
    finally:
        if html_path and os.path.exists(html_path):
            os.remove(html_path)

    return cpt, post, notes_warning, has_images


def main():
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    ref, out_pdf = sys.argv[1], sys.argv[2]
    cpt, post, notes_warning, has_images = generate_pdf(ref, out_pdf)
    size = os.path.getsize(out_pdf)
    print(f"wrote {out_pdf} ({size:,} bytes) from {cpt} {post['id']}")
    if notes_warning:
        print(
            "NOTE: body has inline footnote markers but the CMS stores no "
            "footnote texts — PDF shows markers only."
        )
    if has_images:
        print(
            "NOTE: post contains embedded images/figures — visually spot-check "
            "the generated PDF layout."
        )


if __name__ == "__main__":
    main()
