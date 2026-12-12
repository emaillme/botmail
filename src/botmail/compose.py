"""Build outbound MIME messages."""

from __future__ import annotations

from email.message import EmailMessage
from pathlib import Path

from botmail import mimeutil


def build_message(
    *,
    from_addr: str,
    to_addrs: list[str],
    subject: str,
    body_text: str | None = None,
    body_html: str | None = None,
    cc_addrs: list[str] | None = None,
    attach_paths: list[str] | None = None,
    extra_headers: dict[str, str] | None = None,
) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = mimeutil.sanitize_header_value(from_addr)
    msg["To"] = ", ".join(mimeutil.sanitize_header_value(a) for a in to_addrs)
    if cc_addrs:
        msg["Cc"] = ", ".join(mimeutil.sanitize_header_value(a) for a in cc_addrs)
    msg["Subject"] = mimeutil.sanitize_header_value(subject)
    if extra_headers:
        for k, v in extra_headers.items():
            if any(ch in k for ch in ("\r", "\n", "\x00", ":")):
                raise ValueError(f"Invalid header name: {k!r}")
            msg[k] = mimeutil.sanitize_header_value(v)

    if body_html and body_text:
        msg.set_content(body_text)
        msg.add_alternative(body_html, subtype="html")
    elif body_html:
        msg.set_content(mimeutil.html_to_text(body_html), subtype="plain")
        msg.add_alternative(body_html, subtype="html")
    elif body_text:
        msg.set_content(body_text)
    else:
        msg.set_content("")

    for path in attach_paths or []:
        p = Path(path)
        data = p.read_bytes()
        msg.add_attachment(
            data,
            maintype="application",
            subtype="octet-stream",
            filename=p.name,
        )

    return msg


def message_as_bytes(msg: EmailMessage) -> bytes:
    return msg.as_bytes()


def all_destinations(
    to_addrs: list[str], cc_addrs: list[str] | None = None, bcc_addrs: list[str] | None = None
) -> list[str]:
    dest: list[str] = []
    for group in (to_addrs, cc_addrs or [], bcc_addrs or []):
        for a in group:
            if a and a not in dest:
                dest.append(a)
    return dest