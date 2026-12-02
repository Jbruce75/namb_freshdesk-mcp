#!/usr/bin/env python3
"""
NAMB Freshdesk helper for the ticket routine. Uses Freshdesk's REST API directly
(no MCP server), so nothing here counts against the MCP action allowance and
nothing breaks when the MCP server renames its tools.

  python3 kb.py ticket 1084039            -> requester, status, subject, description
  python3 kb.py search "printer"          -> top matching published KB articles
  python3 kb.py article 4000225005        -> full article text + attachment text
  python3 kb.py reply 1084039 reply.html  -> send reply.html as the public reply
  python3 kb.py images 1084039 out_dir    -> save the ticket's image attachments

Safety checks built into `images` (prints REFUSED and downloads nothing):
  - Freshdesk has flagged the ticket as spam
  - the requester email is not allowed (same allowlist as `reply`)
  - the requester's display name contains an email address other than the
    requester's own address (a common spoofing pattern)
  SPF/DKIM/DMARC results are not exposed by the Freshdesk v2 API, so they are
  not checked here. Files are only saved, never opened or executed; only
  raster images whose bytes match their type are kept, and SVG is excluded.

Safety checks built into `reply` (the script refuses, whatever the caller says):
  - requester email must be allowed: listed in allowed_requesters.txt (next to
    this script; one address per line, "@domain" allows a whole domain), or
    in the ALLOWED_REQUESTERS env var (comma-separated) if that's set, which
    takes precedence over the file
  - ticket status must be Open (2)
  - the ticket must not already have a public agent reply (no double replies)
  - the body must be real HTML, not escaped or markdown

Reads the API key from the FRESHDESK_API_KEY environment variable and never prints it.
"""
import base64
import html
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser

DOMAIN = os.environ.get("FRESHDESK_DOMAIN", "namb.freshdesk.com")
MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024
MAX_RESULTS = 8
MAX_ATTACHMENT_CHARS = 15000


def _auth_header():
    key = os.environ.get("FRESHDESK_API_KEY", "").strip()
    if not key:
        sys.exit("ERROR: FRESHDESK_API_KEY is not set in this environment.")
    return "Basic " + base64.b64encode(f"{key}:X".encode()).decode()


def _get(url, with_auth=True, raw=False, method="GET", payload=None):
    """GET/POST a URL; retries once on 429. Auth is only sent to the Freshdesk domain."""
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    for attempt in range(2):
        req = urllib.request.Request(url, data=body, method=method)
        if with_auth:
            req.add_header("Authorization", _auth_header())
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = resp.read(MAX_ATTACHMENT_BYTES + 1) if raw else resp.read()
                return data if raw else json.loads(data.decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt == 0:
                time.sleep(min(int(e.headers.get("Retry-After", "30")), 60))
                continue
            err = e.read().decode("utf-8", "replace")[:300]
            sys.exit(f"ERROR: HTTP {e.code} from {urllib.parse.urlparse(url).netloc}: {err}")
        except urllib.error.URLError as e:
            sys.exit(f"ERROR: could not reach {urllib.parse.urlparse(url).netloc}: {e.reason}")


class _TextExtractor(HTMLParser):
    BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "ol", "ul", "table"}

    def __init__(self):
        super().__init__()
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag == "li":
            self.parts.append("\n- ")
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        self.parts.append(data)


def html_to_text(s):
    if not s:
        return ""
    p = _TextExtractor()
    p.feed(s)
    text = html.unescape("".join(p.parts))
    text = re.sub(r"[ \t]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n\n", text).strip()


def _attachment_text(att):
    name = att.get("name", "attachment")
    size = att.get("size") or 0
    url = att.get("attachment_url")
    lower = name.lower()
    if size > MAX_ATTACHMENT_BYTES:
        return f"(skipped: {name} is larger than 10 MB)"
    if not url:
        return f"(no download URL for {name})"
    if not lower.endswith((".pdf", ".docx", ".txt", ".md", ".csv")):
        return f"(skipped: {name} is not a text document)"
    # Attachment URLs are pre-signed; never send the Freshdesk key to them.
    data = _get(url, with_auth=False, raw=True)
    if len(data) > MAX_ATTACHMENT_BYTES:
        return f"(skipped: {name} is larger than 10 MB)"
    try:
        if lower.endswith(".pdf"):
            from pypdf import PdfReader
            reader = PdfReader(io.BytesIO(data))
            text = "\n".join((page.extract_text() or "") for page in reader.pages)
        elif lower.endswith(".docx"):
            import docx
            d = docx.Document(io.BytesIO(data))
            text = "\n".join(par.text for par in d.paragraphs)
            for table in d.tables:
                for row in table.rows:
                    text += "\n" + " | ".join(cell.text for cell in row.cells)
        else:
            text = data.decode("utf-8", "replace")
    except ImportError as e:
        return f"(could not read {name}: missing library {e.name}; add it to the setup script)"
    except Exception as e:  # noqa: BLE001
        return f"(could not read {name}: {e})"
    text = re.sub(r"\n\s*\n+", "\n\n", text).strip()
    if not text:
        return f"(no extractable text in {name}; it may be a scanned image)"
    if len(text) > MAX_ATTACHMENT_CHARS:
        text = text[:MAX_ATTACHMENT_CHARS] + "\n...(truncated)"
    return text


def cmd_search(term):
    q = urllib.parse.quote(term)
    results = _get(f"https://{DOMAIN}/api/v2/search/solutions?term={q}")
    if isinstance(results, dict):
        results = results.get("results", [])
    published = [a for a in results if a.get("status") == 2][:MAX_RESULTS]
    if not published:
        print(f'No published articles match "{term}".')
        return
    print(f'{len(published)} published article(s) for "{term}":\n')
    for a in published:
        snippet = html_to_text(a.get("description_text") or a.get("description") or "")
        snippet = re.sub(r"\s+", " ", snippet)[:220]
        print(f"- ID {a.get('id')} | {a.get('title')} | folder {a.get('folder_id')} | updated {str(a.get('updated_at',''))[:10]}")
        if snippet:
            print(f"  {snippet}")


def cmd_article(article_id):
    if not str(article_id).isdigit():
        sys.exit("ERROR: article id must be a number.")
    a = _get(f"https://{DOMAIN}/api/v2/solutions/articles/{article_id}")
    print(f"# {a.get('title')}")
    print(f"ID: {a.get('id')} | folder {a.get('folder_id')} | status {a.get('status')} | updated {str(a.get('updated_at',''))[:10]}\n")
    print("## Article")
    print(html_to_text(a.get("description") or a.get("description_text") or "") or "(empty)")
    for att in a.get("attachments") or []:
        print(f"\n## Attachment: {att.get('name')}")
        print(_attachment_text(att))


def _ticket(ticket_id):
    if not str(ticket_id).isdigit():
        sys.exit("ERROR: ticket id must be a number.")
    return _get(f"https://{DOMAIN}/api/v2/tickets/{ticket_id}?include=requester")


def _requester_email(t):
    return ((t.get("requester") or {}).get("email") or "").strip().lower()


def _allowed_entries():
    raw = os.environ.get("ALLOWED_REQUESTERS")
    if raw is not None:
        return [e.strip().lower() for e in raw.split(",") if e.strip()]
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "allowed_requesters.txt")
    try:
        with open(path, encoding="utf-8") as f:
            return [
                line.strip().lower()
                for line in f
                if line.strip() and not line.strip().startswith("#")
            ]
    except FileNotFoundError:
        return ["jbruce@namb.net", "kguillen@namb.net"]


def _allowed(email):
    for entry in _allowed_entries():
        if entry.startswith("@") and email.endswith(entry):
            return True
        if email == entry:
            return True
    return False


def cmd_ticket(ticket_id):
    t = _ticket(ticket_id)
    email = _requester_email(t)
    print(f"requester_email: {email or '(none)'}")
    print(f"requester_name: {(t.get('requester') or {}).get('name') or '(none)'}")
    print(f"requester_allowed: {'yes' if email and _allowed(email) else 'no'}")
    print(f"status: {t.get('status')}")
    print(f"subject: {t.get('subject')}")
    print("description:")
    print(html_to_text(t.get("description") or t.get("description_text") or "") or "(empty)")


def cmd_reply(ticket_id, body_file):
    t = _ticket(ticket_id)
    email = _requester_email(t)
    if not email or not _allowed(email):
        sys.exit(f"REFUSED: requester {email or '(unknown)'} is not in ALLOWED_REQUESTERS. No reply sent.")
    if t.get("status") != 2:
        sys.exit(f"REFUSED: ticket status is {t.get('status')}, not Open (2). No reply sent.")
    convs = _get(f"https://{DOMAIN}/api/v2/tickets/{ticket_id}/conversations")
    if any((not c.get("incoming")) and (not c.get("private")) for c in (convs or [])):
        sys.exit("REFUSED: this ticket already has a public agent reply. No reply sent.")
    try:
        with open(body_file, encoding="utf-8") as f:
            body = f.read().strip()
    except OSError as e:
        sys.exit(f"ERROR: could not read {body_file}: {e}")
    if not body or "<p>" not in body.lower():
        sys.exit("REFUSED: reply body must be HTML with <p> tags. No reply sent.")
    if "&lt;p&gt;" in body or body.startswith("```"):
        sys.exit("REFUSED: reply body is escaped or in a code block. No reply sent.")
    r = _get(f"https://{DOMAIN}/api/v2/tickets/{ticket_id}/reply", method="POST", payload={"body": body})
    print(f"SENT: reply {r.get('id')} on ticket {ticket_id} to {email}")


# Raster image types only. SVG is excluded because it can carry script.
IMAGE_SIGNATURES = {
    ".png": (b"\x89PNG\r\n\x1a\n",),
    ".jpg": (b"\xff\xd8\xff",),
    ".jpeg": (b"\xff\xd8\xff",),
    ".gif": (b"GIF87a", b"GIF89a"),
    ".bmp": (b"BM",),
    ".webp": (b"RIFF",),  # plus "WEBP" at offset 8, checked below
}
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def _image_check_refusal(t):
    """Return a refusal reason if the ticket looks like spam/phishing, else None."""
    if t.get("spam"):
        return "Freshdesk has flagged this ticket as spam"
    email = _requester_email(t)
    if not email or not _allowed(email):
        return f"requester {email or '(unknown)'} is not an allowed address"
    name = ((t.get("requester") or {}).get("name") or "").strip().lower()
    for addr in EMAIL_RE.findall(name):
        if addr.lower() != email:
            return f"sender display name contains {addr.lower()}, which does not match the allowed address {email}"
    return None


def _safe_name(name, index, ext):
    stem = os.path.splitext(os.path.basename(name or ""))[0]
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._")[:80] or "image"
    return f"{index:02d}_{stem}{ext}"


def _looks_like(ext, data):
    if not any(data.startswith(sig) for sig in IMAGE_SIGNATURES[ext]):
        return False
    return ext != ".webp" or data[8:12] == b"WEBP"


def cmd_images(ticket_id, out_dir):
    t = _ticket(ticket_id)
    reason = _image_check_refusal(t)
    if reason:
        print(f"REFUSED: {reason}. Nothing downloaded.")
        sys.exit(1)
    atts = list(t.get("attachments") or [])
    convs = _get(f"https://{DOMAIN}/api/v2/tickets/{ticket_id}/conversations")
    for c in convs or []:
        if c.get("incoming") and not c.get("private"):
            atts.extend(c.get("attachments") or [])
    if os.path.exists(out_dir) and os.listdir(out_dir):
        sys.exit(f"ERROR: {out_dir} is not empty; use a new, empty directory.")
    os.makedirs(out_dir, exist_ok=True)
    saved = 0
    for att in atts:
        name = att.get("name") or "attachment"
        ext = os.path.splitext(name.lower())[1]
        ctype = (att.get("content_type") or "").lower()
        url = att.get("attachment_url") or ""
        if ext not in IMAGE_SIGNATURES or not ctype.startswith("image/") or "svg" in ctype:
            print(f"skipped: {name} (not a supported image type)", file=sys.stderr)
            continue
        if (att.get("size") or 0) > MAX_ATTACHMENT_BYTES:
            print(f"skipped: {name} (larger than 10 MB)", file=sys.stderr)
            continue
        if urllib.parse.urlparse(url).scheme != "https":
            print(f"skipped: {name} (no https download URL)", file=sys.stderr)
            continue
        # Attachment URLs are pre-signed; never send the Freshdesk key to them.
        data = _get(url, with_auth=False, raw=True)
        if len(data) > MAX_ATTACHMENT_BYTES:
            print(f"skipped: {name} (larger than 10 MB)", file=sys.stderr)
            continue
        if not _looks_like(ext, data):
            print(f"skipped: {name} (contents are not a {ext} image)", file=sys.stderr)
            continue
        saved += 1
        path = os.path.join(out_dir, _safe_name(name, saved, ext))
        # O_EXCL: never overwrite; 0o600: never executable.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        print(os.path.abspath(path))
    if not saved:
        print("No image attachments saved.", file=sys.stderr)


def main():
    cmds = ("ticket", "search", "article", "reply", "requester", "images")
    if len(sys.argv) < 3 or sys.argv[1] not in cmds:
        sys.exit('Usage: python3 kb.py ticket <id> | search "<keywords>" | article <id> | reply <ticket_id> <file.html> | images <ticket_id> <out_dir>')
    cmd = sys.argv[1]
    if cmd == "search":
        cmd_search(" ".join(sys.argv[2:]))
    elif cmd == "article":
        cmd_article(sys.argv[2])
    elif cmd in ("ticket", "requester"):
        cmd_ticket(sys.argv[2])
    elif cmd == "images":
        if len(sys.argv) < 4:
            sys.exit("Usage: python3 kb.py images <ticket_id> <out_dir>")
        cmd_images(sys.argv[2], sys.argv[3])
    else:
        if len(sys.argv) < 4:
            sys.exit("Usage: python3 kb.py reply <ticket_id> <file.html>")
        cmd_reply(sys.argv[2], sys.argv[3])


if __name__ == "__main__":
    main()
