"""Pluggable asynchronous email delivery for auth flows and customer notifications."""

import asyncio
import smtplib
from dataclasses import dataclass, field
from email.message import EmailMessage as StdlibEmailMessage
from typing import Protocol, runtime_checkable

from relay.core.config import Settings
from relay.core.logging import get_logger

log = get_logger("relay.email")


@dataclass(frozen=True, slots=True)
class EmailMessage:
    to: str
    subject: str
    text_body: str
    html_body: str | None = None
    tag: str | None = None


@runtime_checkable
class EmailSender(Protocol):
    async def send(self, message: EmailMessage) -> None: ...


@dataclass
class InMemoryEmailSender:
    """Captures outgoing emails in memory for tests."""

    sent: list[EmailMessage] = field(default_factory=list)

    async def send(self, message: EmailMessage) -> None:
        self.sent.append(message)


class LogEmailSender:
    """Logs email dispatch without persisting sensitive tokens in log output."""

    async def send(self, message: EmailMessage) -> None:
        log.info(
            "email.dispatched_log",
            to=message.to,
            subject=message.subject,
            tag=message.tag,
        )


class SmtpEmailSender:
    """Sends email via SMTP in a worker thread to keep the event loop unblocked."""

    def __init__(
        self,
        *,
        host: str,
        port: int,
        from_address: str,
        username: str | None = None,
        password: str | None = None,
        use_tls: bool = True,
        timeout_seconds: float = 10.0,
    ) -> None:
        self._host = host
        self._port = port
        self._from = from_address
        self._username = username
        self._password = password
        self._use_tls = use_tls
        self._timeout = timeout_seconds

    def _send_sync(self, message: EmailMessage) -> None:
        msg = StdlibEmailMessage()
        msg["From"] = self._from
        msg["To"] = message.to
        msg["Subject"] = message.subject
        msg.set_content(message.text_body)
        if message.html_body is not None:
            msg.add_alternative(message.html_body, subtype="html")

        with smtplib.SMTP(self._host, self._port, timeout=self._timeout) as smtp:
            if self._use_tls:
                smtp.starttls()
            if self._username and self._password:
                smtp.login(self._username, self._password)
            smtp.send_message(msg)

    async def send(self, message: EmailMessage) -> None:
        await asyncio.to_thread(self._send_sync, message)
        log.info("email.sent_smtp", to=message.to, subject=message.subject, tag=message.tag)


def build_email_sender(settings: Settings) -> EmailSender:
    transport = settings.effective_email_transport
    if transport == "memory":
        return InMemoryEmailSender()
    if transport == "smtp":
        assert settings.email_smtp_host is not None  # noqa: S101 - validated in Settings
        return SmtpEmailSender(
            host=settings.email_smtp_host,
            port=settings.email_smtp_port,
            from_address=settings.email_from,
            username=settings.email_smtp_username,
            password=(
                settings.email_smtp_password.get_secret_value()
                if settings.email_smtp_password is not None
                else None
            ),
            use_tls=settings.email_smtp_use_tls,
            timeout_seconds=settings.email_smtp_timeout_seconds,
        )
    return LogEmailSender()
