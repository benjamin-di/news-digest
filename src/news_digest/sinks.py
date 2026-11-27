"""Derived file output and one-shot certificate-verified SMTP submission."""

import asyncio
import re
import ssl
from email import policy
from email.message import EmailMessage
from email.utils import formatdate
from pathlib import Path

import aiosmtplib

from .fs import atomic_write_text
from .settings import SmtpSettings, read_secret


class DeliveryError(RuntimeError):
    """Submission could be uncertain. Reconcile the saved key; never blindly retry."""


def _key(delivery_key: str):
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", delivery_key):
        raise ValueError("invalid delivery correlation key")


class FileSink:
    def __init__(self, directory: Path):
        self.directory = directory

    async def send(self, *, subject: str, html: str, markdown: str, delivery_key: str) -> str:
        _key(delivery_key)
        atomic_write_text(self.directory / (delivery_key + ".html"), html)
        atomic_write_text(self.directory / (delivery_key + ".md"), markdown)
        return delivery_key


class SmtpSink:
    def __init__(self, settings: SmtpSettings):
        self.settings = settings

    async def send(self, *, subject: str, html: str, markdown: str, delivery_key: str) -> str:
        _key(delivery_key)
        cfg = self.settings
        message = EmailMessage()
        message["Subject"] = subject
        message["From"] = cfg.sender
        message["To"] = ", ".join(cfg.recipients)
        message["Date"] = formatdate(localtime=False, usegmt=True)
        message_id = "<" + delivery_key + "@" + cfg.sender.split("@")[1] + ">"
        message["Message-ID"] = message_id
        message["X-News-Digest-Delivery-Key"] = delivery_key
        message.set_content(markdown)
        message.add_alternative(html, subtype="html")
        try:
            password = read_secret(cfg.password_file) if cfg.password_file else None
            # Explicit True requires STARTTLS; no opportunistic plaintext downgrade.
            client = aiosmtplib.SMTP(
                hostname=cfg.host,
                port=cfg.port,
                timeout=cfg.timeout_seconds,
                use_tls=cfg.tls == "implicit",
                start_tls=cfg.tls == "starttls",
                validate_certs=True,
                tls_context=ssl.create_default_context(),
            )
            try:
                async with asyncio.timeout(cfg.timeout_seconds):
                    await client.connect()
                    if cfg.username:
                        await client.login(cfg.username, password)
                    # send_message folds unstructured long headers at 78 columns,
                    # introducing leading whitespace into the correlation value.
                    # Serialize once within SMTP's 998-column limit, with a 7-bit
                    # MIME representation, so the saved key survives exactly.
                    wire = message.as_bytes(
                        policy=policy.SMTP.clone(max_line_length=998, cte_type="7bit")
                    )
                    refused, _ = await client.sendmail(cfg.sender, cfg.recipients, wire)
                    if refused:
                        raise DeliveryError(
                            "SMTP accepted only some recipients; reconcile delivery"
                        )
                    # Acceptance is complete. Disconnect without a second network
                    # round trip that could turn a known success into uncertainty.
                    return message_id
            finally:
                client.close()
        except (OSError, ValueError, aiosmtplib.SMTPException, TimeoutError):
            # No remote SMTP reply, password, host or address enters diagnostics.
            raise DeliveryError(
                "SMTP submission failed; reconcile the saved delivery key"
            ) from None
