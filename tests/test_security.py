"""Regression tests for security findings C-3, H-17, H-18, M-19, M-20, M-21, L-11."""

from __future__ import annotations

import argparse
import os
import stat
from email.message import EmailMessage
from pathlib import Path

import boto3
import pytest
import yaml
from moto import mock_aws

from botmail import cli, compose, mimeutil
from botmail.config import _bot_name_from_path, load_config
from botmail.state import ReadState
from botmail.store import MailStore


def _make_config(tmp_path: Path, monkeypatch) -> object:
    env = tmp_path / "agent.env"
    env.write_text(
        "AWS_ACCESS_KEY_ID=testing\n"
        "AWS_SECRET_ACCESS_KEY=testing\n"
        "BOTMAIL_BUCKET=test-botmail\n"
        "BOTMAIL_PREFIX=example.com/\n"
        "BOTMAIL_DOMAIN=example.com\n",
        encoding="utf-8",
    )
    os.chmod(env, 0o600)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    return load_config(env_path=env)


# --- C-3: Attachment path traversal, absolute path, symlink, deduplication ---


@mock_aws
def test_save_attachments_blocks_traversal_abs_and_symlink(tmp_path: Path, monkeypatch):
    cfg = _make_config(tmp_path, monkeypatch)
    s3 = boto3.client("s3", region_name=cfg.region)
    s3.create_bucket(Bucket=cfg.bucket)

    msg = EmailMessage()
    msg["From"] = "attacker@evil.com"
    msg["To"] = "bot@example.com"
    msg["Subject"] = "Malicious attachments"
    msg.set_content("see attached")
    attachments = [
        (b"trav", "../../escape.txt"),
        (b"win", r"..\..\win.txt"),
        (b"abs", "/etc/abs.txt"),
        (b"dotdot", ".."),
        (b"null", "bad\x00name.txt"),
        (b"dup1", "report.txt"),
        (b"dup2", "report.txt"),
        (b"sym", "trap.txt"),
    ]
    for data, fname in attachments:
        msg.add_attachment(data, maintype="application", subtype="octet-stream", filename=fname)

    s3.put_object(Bucket=cfg.bucket, Key=f"{cfg.prefix}att-1", Body=msg.as_bytes())

    dest_dir = tmp_path / "downloads"
    dest_dir.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"ORIGINAL")
    (dest_dir / "trap.txt").symlink_to(outside)

    store = MailStore(cfg)
    saved = store.save_attachments("att-1", str(dest_dir))
    saved_names = {Path(p).name for p in saved}

    # Every saved file must be strictly inside dest_dir with 0o600 permissions
    dest_resolved = dest_dir.resolve()
    for path_str in saved:
        p = Path(path_str)
        assert not p.is_symlink()
        assert p.resolve().is_relative_to(dest_resolved)
        assert stat.S_IMODE(p.stat().st_mode) == 0o600

    assert not (tmp_path / "escape.txt").exists()
    assert not (tmp_path / "win.txt").exists()
    assert outside.read_bytes() == b"ORIGINAL"
    assert "escape.txt" in saved_names
    assert "win.txt" in saved_names
    assert "abs.txt" in saved_names
    assert "report.txt" in saved_names
    assert "report_1.txt" in saved_names
    assert "trap_1.txt" in saved_names
    assert ".." not in saved_names
    assert (dest_dir / "report.txt").read_bytes() == b"dup1"
    assert (dest_dir / "report_1.txt").read_bytes() == b"dup2"


# --- H-17: S3 key prefix escape ---


@mock_aws
def test_key_from_id_prefix_escape_rejected(tmp_path: Path, monkeypatch):
    cfg = _make_config(tmp_path, monkeypatch)
    store = MailStore(cfg)

    assert store.key_from_id("msg-1") == "example.com/msg-1"
    assert store.key_from_id("example.com/msg-1") == "example.com/msg-1"

    for bad_id in (
        "",
        "other.com/secret",
        "/etc/passwd",
        "../other/secret",
        "example.com/../other/secret",
        "..",
        "msg\x001",
    ):
        with pytest.raises(ValueError):
            store.key_from_id(bad_id)


# --- H-18: Domain validator, spoofed Reply-From, --from flag, header CRLF sanitization ---


def test_is_valid_domain_address():
    assert mimeutil.is_valid_domain_address("bot@example.com", "example.com")
    assert mimeutil.is_valid_domain_address("Bot@EXAMPLE.COM", "example.com")

    for bad in (
        "",
        "@example.com",
        "bot@notexample.com",
        "bot@sub.example.com",
        "bot@example.com.evil.com",
        "attacker@evil.com, bot@example.com",
        "bot@example.com, attacker@evil.com",
        "Evil <bot@example.com>",
        '"bot@example.com" <attacker@evil.com>',
        "bot@example.com\r\nBcc: evil@evil.com",
    ):
        assert not mimeutil.is_valid_domain_address(bad, "example.com"), f"Should reject {bad!r}"


def test_recipient_for_reply_prefers_to_over_spoofed_delivered_to():
    orig = EmailMessage()
    orig["From"] = "sender@external.com"
    orig["Delivered-To"] = "ceo@example.com"
    orig["To"] = "external@other.com, bot@example.com"
    assert mimeutil.recipient_for_reply(orig, domain="example.com") == "bot@example.com"

    spoofed_only = EmailMessage()
    spoofed_only["From"] = "sender@external.com"
    spoofed_only["Delivered-To"] = "attacker@evil.com"
    assert mimeutil.recipient_for_reply(spoofed_only, domain="example.com") == ""


@mock_aws
def test_cmd_reply_from_flag_and_send_validation(tmp_path: Path, monkeypatch):
    cfg = _make_config(tmp_path, monkeypatch)
    s3 = boto3.client("s3", region_name=cfg.region)
    s3.create_bucket(Bucket=cfg.bucket)
    ses = boto3.client("ses", region_name=cfg.region)
    ses.verify_domain_identity(Domain="example.com")

    orig = EmailMessage()
    orig["From"] = "user@external.com"
    orig["To"] = "bot@example.com"
    orig["Delivered-To"] = "spoof@example.com"
    orig["Subject"] = "Hi"
    orig["Message-ID"] = "<orig@external.com>"
    orig.set_content("hello")
    s3.put_object(Bucket=cfg.bucket, Key=f"{cfg.prefix}m1", Body=orig.as_bytes())

    store = MailStore(cfg)
    state = ReadState(cfg.state_dir / "read.json")

    # Explicit --from overrides header
    args = argparse.Namespace(
        message_id="m1",
        from_addr="explicit@example.com",
        body="Reply body",
        body_file=None,
        html_file=None,
        attach=[],
        as_json=True,
    )
    assert cli.cmd_reply(args, store, cfg, state) == 0

    # Invalid multi-address --from rejected in reply and send
    bad_reply = argparse.Namespace(
        message_id="m1",
        from_addr="attacker@evil.com, bot@example.com",
        body="Reply",
        body_file=None,
        html_file=None,
        attach=[],
        as_json=True,
    )
    with pytest.raises(SystemExit):
        cli.cmd_reply(bad_reply, store, cfg, state)

    bad_send = argparse.Namespace(
        from_addr="attacker@evil.com, bot@example.com",
        to_addr="user@external.com",
        cc=[],
        subject="Hi",
        body="hello",
        body_file=None,
        html_file=None,
        attach=[],
        as_json=True,
    )
    with pytest.raises(SystemExit):
        cli.cmd_send(bad_send, store, cfg)


def test_reply_and_compose_strip_crlf_headers():
    # Craft raw MIME with folded/injected header values
    orig = EmailMessage()
    orig["Subject"] = "Normal"
    orig.replace_header("Subject", "Hello")
    # Simulate untrusted values containing CR/LF passed to build_reply_headers & compose
    shell = mimeutil.build_reply_headers(orig, "bot@example.com\r\nBcc: evil@evil.com")
    assert "\r" not in shell["From"]
    assert "\n" not in shell["From"]

    msg = compose.build_message(
        from_addr="bot@example.com",
        to_addrs=["user@external.com"],
        subject="Re: test\r\nBcc: evil@evil.com",
        body_text="hi",
        extra_headers={
            "In-Reply-To": "<id@example.com>\r\nX-Injected: yes",
            "References": "<r1@example.com>\n<r2@example.com>",
        },
    )
    assert "Bcc" not in msg
    assert "X-Injected" not in msg
    assert "\r" not in msg["Subject"]
    assert "\n" not in msg["In-Reply-To"]

    with pytest.raises(ValueError):
        compose.build_message(
            from_addr="bot@example.com",
            to_addrs=["user@external.com"],
            subject="ok",
            body_text="hi",
            extra_headers={"Bad\r\nHeader": "val"},
        )


# --- M-19: Exact address matching in addresses_match ---


def test_addresses_match_exact():
    assert mimeutil.addresses_match("bot@example.com", "bot@example.com")
    assert mimeutil.addresses_match("Bot <BOT@EXAMPLE.COM>, other@example.com", "bot@example.com")
    assert not mimeutil.addresses_match("notbot@example.com", "bot@example.com")
    assert not mimeutil.addresses_match("bot@example.com.evil.com", "bot@example.com")
    assert not mimeutil.addresses_match("", "bot@example.com")


# --- M-20: HTML parsing & link extraction ---


def test_html_to_text_skips_script_and_style():
    html = (
        "<html><head><style>body { color: red; } .secret { display:none; }</style></head>"
        "<body><script>alert('xss'); var x = 1;</script><p>Hello <b>world</b></p></body></html>"
    )
    text = mimeutil.html_to_text(html)
    assert "Hello world" in text
    assert "alert" not in text
    assert "color: red" not in text
    assert "secret" not in text


def test_extract_links_html_unescape_and_ignore_comments_script_style():
    html = (
        "<!-- https://comment.evil/1 -->"
        "<style>.a { background: url(https://css.evil/2); }</style>"
        '<script>location = "https://js.evil/3";</script>'
        '<p><a href="https://example.com/verify?a=1&amp;b=2">Verify</a></p>'
        "<p>Plain: https://example.com/plain?x=1&amp;y=2.</p>"
    )
    links = mimeutil.extract_links(html)
    assert "https://example.com/verify?a=1&b=2" in links
    assert "https://example.com/plain?x=1&y=2" in links
    assert "https://comment.evil/1" not in links
    assert "https://css.evil/2" not in links
    assert "https://js.evil/3" not in links


# --- M-21: Env file permissions, bot_name sanitization, atomic ReadState ---


def test_env_file_permission_warning(tmp_path: Path, monkeypatch, capsys):
    env = tmp_path / "agent.env"
    env.write_text(
        "AWS_ACCESS_KEY_ID=AKIA_TEST\n"
        "AWS_SECRET_ACCESS_KEY=secret\n"
        "BOTMAIL_DOMAIN=example.com\n"
        "BOTMAIL_PREFIX=example.com/\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    os.chmod(env, 0o644)
    load_config(env_path=env)
    err = capsys.readouterr().err
    assert "permissive" in err.lower()

    os.chmod(env, 0o600)
    load_config(env_path=env)
    err_secure = capsys.readouterr().err
    assert err_secure == ""


def test_bot_name_sanitization():
    assert _bot_name_from_path(Path("..env")) == "default"
    assert _bot_name_from_path(Path("...env")) == "default"
    assert _bot_name_from_path(Path("agent.env")) == "agent"
    assert "/" not in _bot_name_from_path(Path("weird name!.env"))


def test_read_state_permissions_and_atomic_write(tmp_path: Path):
    state_dir = tmp_path / "state"
    path = state_dir / "read.json"
    st = ReadState(path)
    st.mark_read("m1")

    assert stat.S_IMODE(state_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert list(state_dir.glob("*.tmp")) == []


# --- L-11: Terminal escape injection, TLS policy, CI permissions ---


def test_terminal_sanitization_in_table_and_read(capsys):
    rows = [
        {
            "id": "m1",
            "date": "2026-01-01",
            "from": "\x1b[31mevil@example.com\x1b[0m",
            "to": "bot@example.com",
            "subject": "\x1b]0;pwned\x07Hello\x07World",
        }
    ]
    cli._print_table(rows)
    out = capsys.readouterr().out
    assert "\x1b" not in out
    assert "\x07" not in out
    assert "evil@example.com" in out
    assert "Hello World" in out

    assert cli._sanitize_terminal("line1\n\tline2\x1b[31m!\x1b[0m", allow_newlines=True) == (
        "line1\n\tline2!"
    )


def test_ci_permissions_and_cfn_tls_policy():
    root = Path(__file__).resolve().parents[1]
    ci = yaml.safe_load((root / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    assert ci.get("permissions") == {"contents": "read"}

    cfn_text = (root / "infra" / "botmail.yaml").read_text(encoding="utf-8")
    assert "TlsPolicy:" in cfn_text
    assert "Default: Require" in cfn_text
    assert "TlsPolicy: !Ref TlsPolicy" in cfn_text
