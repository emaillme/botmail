"""MIME parsing, HTML-to-text, link extraction, reply headers."""

from __future__ import annotations

import html as html_lib
import re
from email import policy
from email.header import decode_header, make_header
from email.message import EmailMessage, Message
from email.parser import BytesParser
from email.utils import getaddresses, parseaddr
from html.parser import HTMLParser

_URL_RE = re.compile(r"https?://[^\s<>\"')}\]]+", re.IGNORECASE)
_SKIP_TAGS = frozenset({"script", "style"})
_HTML_MARKUP_RE = re.compile(r"<(?:!doctype|!--|[a-z][a-z0-9]*(?:\s|>|/))", re.IGNORECASE)


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._chunks: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in _SKIP_TAGS:
            self._skip_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in _SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._chunks.append(data)

    def get_text(self) -> str:
        return " ".join(self._chunks)


class _LinkExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self.links: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        if tag_l in _SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth == 0 and tag_l == "a":
            for attr, val in attrs:
                if attr.lower() == "href" and val:
                    href = val.strip()
                    if href.lower().startswith(("http://", "https://")):
                        self.links.append(href)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in _SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            for url in _URL_RE.findall(data):
                self.links.append(url)


def parse_raw_mime(data: bytes) -> Message:
    return BytesParser(policy=policy.default).parsebytes(data)


def decode_mime_header(value: str | None) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return value


def address_list(msg: Message, header: str) -> list[str]:
    raw = msg.get(header)
    if not raw:
        return []
    from email.utils import getaddresses

    return [addr for _, addr in getaddresses([raw]) if addr]


def message_date(msg: Message) -> str:
    from email.utils import parsedate_to_datetime

    raw = msg.get("Date")
    if not raw:
        return ""
    try:
        dt = parsedate_to_datetime(raw)
        return dt.isoformat()
    except Exception:
        return raw


def html_to_text(html: str) -> str:
    parser = _TextExtractor()
    try:
        parser.feed(html)
        parser.close()
    except Exception:
        return re.sub(r"<[^>]+>", " ", html)
    text = parser.get_text()
    return re.sub(r"\s+", " ", text).strip()


def extract_body_parts(msg: Message) -> tuple[str | None, str | None]:
    """Return (text/plain, text/html) bodies, preferring leaf parts."""
    text: str | None = None
    html: str | None = None

    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_maintype() == "multipart":
                continue
            if part.get_content_disposition() == "attachment":
                continue
            ctype = part.get_content_type()
            try:
                payload = part.get_content()
            except Exception:
                payload = part.get_payload(decode=True)
                if isinstance(payload, bytes):
                    charset = part.get_content_charset() or "utf-8"
                    payload = payload.decode(charset, errors="replace")
            if not isinstance(payload, str):
                continue
            if ctype == "text/plain" and text is None:
                text = payload
            elif ctype == "text/html" and html is None:
                html = payload
    else:
        ctype = msg.get_content_type()
        try:
            payload = msg.get_content()
        except Exception:
            raw = msg.get_payload(decode=True)
            if raw is None:
                payload = ""
            elif isinstance(raw, bytes):
                charset = msg.get_content_charset() or "utf-8"
                payload = raw.decode(charset, errors="replace")
            else:
                payload = str(raw)
        if ctype == "text/html":
            html = payload if isinstance(payload, str) else str(payload)
        else:
            text = payload if isinstance(payload, str) else str(payload)

    return text, html


def best_text_body(msg: Message, *, prefer_html: bool = False) -> str:
    text, html = extract_body_parts(msg)
    if prefer_html and html:
        return html_to_text(html) if not text else text
    if text:
        return text.strip()
    if html:
        return html_to_text(html)
    return ""


def list_attachments(msg: Message) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for part in msg.walk():
        disp = part.get_content_disposition()
        if disp not in ("attachment", "inline"):
            continue
        filename = part.get_filename()
        if not filename:
            continue
        out.append(
            {
                "filename": decode_mime_header(filename),
                "content_type": part.get_content_type(),
            }
        )
    return out


def _dedupe_urls(urls: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for raw in urls:
        url = raw.rstrip(".,;")
        if url and url not in seen:
            seen.add(url)
            out.append(url)
    return out


def extract_links_from_html(html_text: str) -> list[str]:
    parser = _LinkExtractor()
    try:
        parser.feed(html_text)
        parser.close()
    except Exception:
        return _dedupe_urls([html_lib.unescape(u) for u in _URL_RE.findall(html_text)])
    return _dedupe_urls(parser.links)


def extract_links(text: str) -> list[str]:
    if _HTML_MARKUP_RE.search(text):
        return extract_links_from_html(text)
    return _dedupe_urls([html_lib.unescape(u) for u in _URL_RE.findall(text)])


def sanitize_header_value(value: str) -> str:
    """Strip CR, LF, and NUL characters from outbound header values."""
    return re.sub(r"[\r\n\x00]+", " ", value).strip()


def is_valid_domain_address(address: str, domain: str) -> bool:
    """Verify address is a single bare addr-spec belonging to domain (case-insensitive)."""
    if not address or not domain:
        return False
    if any(ch in address for ch in ("\r", "\n", "\x00")):
        return False
    stripped = address.strip()
    parsed_list = getaddresses([stripped])
    if len(parsed_list) != 1:
        return False
    _, addr_spec = parseaddr(stripped)
    if not addr_spec or addr_spec != stripped or addr_spec != parsed_list[0][1]:
        return False
    if any(ch.isspace() for ch in addr_spec):
        return False
    local, sep, addr_domain = addr_spec.partition("@")
    if not sep or not local or not addr_domain or "@" in addr_domain:
        return False
    return addr_domain.lower() == domain.strip().lower()


def authentication_results(msg: Message) -> str:
    for key in msg.keys():
        if key.lower() == "authentication-results":
            return msg[key] or ""
    return ""


def summary_from_bytes(data: bytes) -> dict[str, str]:
    msg = parse_raw_mime(data)
    return {
        "date": message_date(msg),
        "from": ", ".join(address_list(msg, "From")) or decode_mime_header(msg.get("From")),
        "to": ", ".join(address_list(msg, "To")) or decode_mime_header(msg.get("To")),
        "subject": decode_mime_header(msg.get("Subject")),
    }


def build_reply_headers(original: Message, reply_from: str) -> EmailMessage:
    """Prepare a reply shell with threading headers and Re: subject."""
    reply = EmailMessage()
    reply["From"] = sanitize_header_value(reply_from)
    orig_msg_id = sanitize_header_value(
        original.get("Message-ID") or original.get("Message-Id") or ""
    )
    refs = sanitize_header_value(original.get("References") or "")
    if orig_msg_id:
        reply["In-Reply-To"] = orig_msg_id
        combined = f"{refs} {orig_msg_id}".strip() if refs else orig_msg_id
        reply["References"] = combined
    subj = sanitize_header_value(decode_mime_header(original.get("Subject")))
    if subj.lower().startswith("re:"):
        reply["Subject"] = subj
    else:
        reply["Subject"] = f"Re: {subj}" if subj else "Re:"
    return reply


def recipient_for_reply(original: Message, *, domain: str | None = None) -> str:
    """Address this bot received mail at (preferring To/Cc over spoofable Delivered-To)."""
    for header in ("To", "Cc", "Delivered-To", "X-Original-To"):
        for addr in address_list(original, header):
            if domain is not None:
                if is_valid_domain_address(addr, domain):
                    return addr
            else:
                if addr and not any(ch in addr for ch in ("\r", "\n", "\x00")):
                    return addr
    return ""


def addresses_match(haystack: str, needle: str) -> bool:
    if not haystack or not needle:
        return False
    _, needle_addr = parseaddr(needle)
    target = (needle_addr or needle).strip().lower()
    if not target:
        return False
    parsed = [addr.strip().lower() for _, addr in getaddresses([haystack]) if addr]
    if parsed:
        return target in parsed
    return haystack.strip().lower() == target


def subject_contains(subject: str, fragment: str) -> bool:
    return fragment.lower() in (subject or "").lower()


def iter_header_bytes(data: bytes, max_bytes: int = 262144) -> Message:
    """Parse headers from a prefix of raw MIME (for list)."""
    chunk = data[:max_bytes]
    return BytesParser(policy=policy.default).parsebytes(chunk)