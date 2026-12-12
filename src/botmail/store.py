"""S3-backed mailbox."""

from __future__ import annotations

import errno
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from botmail import mimeutil

if TYPE_CHECKING:
    from botmail.config import BotConfig

_CTRL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")


def _sanitize_attachment_filename(filename: str) -> str | None:
    """Return a safe single-component basename or None if invalid."""
    if not filename or "\x00" in filename:
        return None
    name = Path(filename.replace("\\", "/")).name
    name = _CTRL_CHARS_RE.sub("", name).strip()
    if not name or name in (".", "..") or "/" in name or "\\" in name:
        return None
    return name


@dataclass
class MailRef:
    id: str
    key: str
    last_modified: datetime
    size: int


@dataclass
class MailSummary:
    id: str
    date: str
    from_addr: str
    to_addr: str
    subject: str
    last_modified: datetime


def _norm_dt(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class MailStore:
    def __init__(self, config: BotConfig) -> None:
        self._config = config
        session = config.boto_session()
        self._s3 = session.client("s3", region_name=config.region)
        self._ses = session.client("ses", region_name=config.region)

    @property
    def prefix(self) -> str:
        return self._config.prefix

    def list_refs(self) -> list[MailRef]:
        refs: list[MailRef] = []
        paginator = self._s3.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=self._config.bucket, Prefix=self._config.prefix):
            for obj in page.get("Contents", []):
                key = obj["Key"]
                if key.endswith("/"):
                    continue
                mid = self.id_from_key(key)
                refs.append(
                    MailRef(
                        id=mid,
                        key=key,
                        last_modified=_norm_dt(obj["LastModified"]),
                        size=int(obj["Size"]),
                    )
                )
        refs.sort(key=lambda r: r.last_modified, reverse=True)
        return refs

    def id_from_key(self, key: str) -> str:
        if key.startswith(self._config.prefix):
            return key[len(self._config.prefix) :]
        return key

    def key_from_id(self, message_id: str) -> str:
        if not message_id or "\x00" in message_id:
            raise ValueError("Invalid message_id")
        segments = message_id.replace("\\", "/").split("/")
        if ".." in segments:
            raise ValueError("message_id escapes configured prefix")
        if "/" in message_id:
            if not message_id.startswith(self._config.prefix):
                raise ValueError("message_id escapes configured prefix")
            return message_id
        return f"{self._config.prefix}{message_id}"

    def fetch_bytes(self, message_id: str) -> bytes:
        key = self.key_from_id(message_id)
        resp = self._s3.get_object(Bucket=self._config.bucket, Key=key)
        return resp["Body"].read()

    def fetch_message(self, message_id: str):
        return mimeutil.parse_raw_mime(self.fetch_bytes(message_id))

    def summarize(
        self,
        ref: MailRef,
        *,
        fetch: Callable[[str], bytes] | None = None,
    ) -> MailSummary:
        getter = fetch or self.fetch_bytes
        try:
            data = getter(ref.id)
            if len(data) > 512 * 1024:
                msg = mimeutil.iter_header_bytes(data)
                date = mimeutil.message_date(msg)
                from_hdr = mimeutil.decode_mime_header(msg.get("From"))
                from_a = ", ".join(mimeutil.address_list(msg, "From")) or from_hdr
                to_a = ", ".join(mimeutil.address_list(msg, "To")) or mimeutil.decode_mime_header(
                    msg.get("To")
                )
                subj = mimeutil.decode_mime_header(msg.get("Subject"))
            else:
                meta = mimeutil.summary_from_bytes(data)
                date, from_a, to_a, subj = meta["date"], meta["from"], meta["to"], meta["subject"]
        except Exception:
            date, from_a, to_a, subj = "", "", "", "(parse error)"
        if not date:
            date = ref.last_modified.isoformat()
        return MailSummary(
            id=ref.id,
            date=date,
            from_addr=from_a,
            to_addr=to_a,
            subject=subj,
            last_modified=ref.last_modified,
        )

    def filter_summaries(
        self,
        *,
        to_addr: str | None = None,
        since: datetime | None = None,
        limit: int | None = None,
        unread_only: bool = False,
        is_read: Callable[[str], bool] | None = None,
    ) -> list[MailSummary]:
        out: list[MailSummary] = []
        for ref in self.list_refs():
            if since and ref.last_modified < since:
                continue
            summary = self.summarize(ref)
            if to_addr:
                if mimeutil.addresses_match(summary.to_addr, to_addr):
                    pass
                else:
                    msg = self.fetch_message(ref.id)
                    tos = mimeutil.address_list(msg, "To")
                    ccs = mimeutil.address_list(msg, "Cc")
                    delivered = mimeutil.address_list(msg, "Delivered-To")
                    all_to = ", ".join(tos + ccs + delivered)
                    if not mimeutil.addresses_match(all_to, to_addr):
                        continue
            if unread_only and is_read and is_read(ref.id):
                continue
            out.append(summary)
            if limit and len(out) >= limit:
                break
        return out

    def send_raw(self, raw: bytes, *, source: str, destinations: list[str]) -> str:
        resp = self._ses.send_raw_email(
            Source=source,
            Destinations=destinations,
            RawMessage={"Data": raw},
        )
        return resp.get("MessageId", "")

    def save_attachments(self, message_id: str, dest_dir: str) -> list[str]:
        msg = self.fetch_message(message_id)
        saved: list[str] = []
        dest = Path(dest_dir)
        dest.mkdir(parents=True, exist_ok=True)
        dest_resolved = dest.resolve()
        open_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        for part in msg.walk():
            if part.get_content_disposition() not in ("attachment", "inline"):
                continue
            filename = part.get_filename()
            if not filename:
                continue
            decoded = mimeutil.decode_mime_header(filename)
            safe_name = _sanitize_attachment_filename(decoded)
            if not safe_name:
                continue
            payload = part.get_payload(decode=True)
            if payload is None:
                continue

            stem = Path(safe_name).stem
            suffix = Path(safe_name).suffix
            counter = 0
            while True:
                candidate = safe_name if counter == 0 else f"{stem}_{counter}{suffix}"
                target = dest_resolved / candidate
                if target.is_symlink() or target.exists():
                    counter += 1
                    continue
                if not target.resolve().is_relative_to(dest_resolved):
                    raise ValueError(f"Attachment path escapes destination directory: {candidate}")
                try:
                    fd = os.open(target, open_flags, 0o600)
                except FileExistsError:
                    counter += 1
                    continue
                except OSError as exc:
                    if exc.errno == errno.ELOOP:
                        counter += 1
                        continue
                    raise
                with os.fdopen(fd, "wb") as fh:
                    fh.write(payload)
                saved.append(str(target))
                break
        return saved