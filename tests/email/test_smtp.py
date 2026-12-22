# tests/email/test_smtp.py
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from receptionist.config import SMTPConfig
from receptionist.email.sender import EmailAttachment, EmailSendError
from receptionist.email.smtp import SMTPSender


@pytest.mark.asyncio
async def test_smtp_send_calls_aiosmtplib():
    cfg = SMTPConfig(host="smtp.test", port=587, username="u", password="p", use_tls=True)
    sender = SMTPSender(cfg)
    with patch("aiosmtplib.send", AsyncMock(return_value=({}, "OK"))) as mock_send:
        await sender.send(
            from_="from@test",
            to=["to@test"],
            subject="Hi",
            body_text="body",
            body_html=None,
        )
    assert mock_send.called
    kwargs = mock_send.call_args.kwargs
    assert kwargs["hostname"] == "smtp.test"
    assert kwargs["port"] == 587
    assert kwargs["username"] == "u"
    assert kwargs["password"] == "p"
    assert kwargs["start_tls"] is True


@pytest.mark.asyncio
async def test_smtp_connection_error_is_transient():
    import aiosmtplib
    cfg = SMTPConfig(host="smtp.test", port=587, username="u", password="p", use_tls=True)
    sender = SMTPSender(cfg)
    with patch("aiosmtplib.send", AsyncMock(side_effect=aiosmtplib.SMTPConnectError("down"))):
        with pytest.raises(EmailSendError) as exc:
            await sender.send(from_="a@b", to=["c@d"], subject="s", body_text="t", body_html=None)
    assert exc.value.transient is True


@pytest.mark.asyncio
async def test_smtp_auth_error_is_permanent():
    import aiosmtplib
    cfg = SMTPConfig(host="smtp.test", port=587, username="u", password="p", use_tls=True)
    sender = SMTPSender(cfg)
    # SMTPAuthenticationError takes positional-only (code, message) per aiosmtplib>=3
    with patch("aiosmtplib.send", AsyncMock(side_effect=aiosmtplib.SMTPAuthenticationError(535, "bad auth"))):
        with pytest.raises(EmailSendError) as exc:
            await sender.send(from_="a@b", to=["c@d"], subject="s", body_text="t", body_html=None)
    assert exc.value.transient is False


@pytest.mark.asyncio
async def test_smtp_includes_body_html_when_provided():
    cfg = SMTPConfig(host="smtp.test", port=587, username="u", password="p", use_tls=True)
    sender = SMTPSender(cfg)
    with patch("aiosmtplib.send", AsyncMock(return_value=({}, "OK"))) as mock_send:
        await sender.send(
            from_="a@b",
            to=["c@d"],
            subject="s",
            body_text="plain",
            body_html="<p>html</p>",
        )
    msg = mock_send.call_args.args[0]
    assert msg.is_multipart()


@pytest.mark.asyncio
async def test_smtp_text_attachment_roundtrips_utf8(mocker):
    send_mock = AsyncMock(return_value=({}, "OK"))
    mocker.patch("aiosmtplib.send", send_mock)
    sender = SMTPSender(SMTPConfig(host="h", port=587, username="u", password="p", use_tls=True))
    await sender.send(
        from_="a@x.com", to=["b@x.com"], subject="s",
        body_text="t", body_html=None,
        attachments=[EmailAttachment(
            filename="t.txt",
            content="• Caf\xe9 — “na\xefve” r\xe9sum\xe9".encode("utf-8"),
            content_type="text/plain",
        )],
    )
    msg = send_mock.call_args.args[0]
    attachment_part = next(p for p in msg.iter_attachments())
    assert attachment_part.get_content_type() == "text/plain"
    assert attachment_part.get_content_charset() == "utf-8"
    assert attachment_part.get_content() == "• Caf\xe9 — “na\xefve” r\xe9sum\xe9"
    msg.as_bytes()


@pytest.mark.asyncio
@pytest.mark.parametrize("code,transient", [(451, True), (550, False)])
async def test_smtp_response_code_classification(code, transient):
    """RFC 5321 4.2.1: 4xx is temporary and worth retrying, 5xx is permanent."""
    import aiosmtplib

    sender = SMTPSender(SMTPConfig(host="h", port=587, username="u", password="p", use_tls=True))
    error = aiosmtplib.SMTPResponseException(code, "nope")
    with patch("aiosmtplib.send", AsyncMock(side_effect=error)):
        with pytest.raises(EmailSendError) as exc:
            await sender.send(
                from_="f@test", to=["t@test"], subject="s", body_text="b", body_html=None,
            )
    assert exc.value.transient is transient


@pytest.mark.asyncio
async def test_smtp_logs_refused_recipients(caplog):
    sender = SMTPSender(SMTPConfig(host="h", port=587, username="u", password="p", use_tls=True))
    result = ({"bad@test": (550, "no such user")}, "OK")
    with patch("aiosmtplib.send", AsyncMock(return_value=result)):
        with caplog.at_level("INFO", logger="receptionist"):
            await sender.send(
                from_="f@test", to=["ok@test", "bad@test"], subject="s",
                body_text="b", body_html=None,
            )
    assert "1 of 2 recipients refused: ['bad@test']" in caplog.text
    assert "sent to=['ok@test']" in caplog.text
