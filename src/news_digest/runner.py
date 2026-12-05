"""Single-writer Markdown delivery transaction; SQLite migration is separate."""

from __future__ import annotations

import fcntl
import hashlib
import json
import re
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

import frontmatter

from . import archive
from .config import PipelineOptions
from .engine import prepare
from .ports import (
    ArchiveExporter,
    ArticleSource,
    DeliverySink,
    HtmlRenderer,
    ModelClient,
    TargetSource,
)

_COMPONENT = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}$")


class SlotAlreadyAttempted(RuntimeError):
    """A completed or uncertain slot must not be submitted again."""


class WriterBusy(RuntimeError):
    """Another invocation owns this person's writer lock."""


def delivery_key_for(person: str, slot_key: str) -> str:
    """Opaque, stable correlation that delivery transports preserve unchanged."""
    return (
        "news-digest-" + hashlib.sha256(json.dumps([person, slot_key]).encode("utf-8")).hexdigest()
    )


class MarkdownStore:
    """One person's history. Never share its directory with another person."""

    def __init__(self, root: Path, person: str):
        if not _COMPONENT.fullmatch(person):
            raise ValueError("person must be a safe, nonempty identifier")
        self.person = person
        self.directory = root / person

    @contextmanager
    def writer(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        with (self.directory / ".writer.lock").open("a") as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise WriterBusy("person writer is busy") from None
            try:
                yield
            finally:
                fcntl.flock(stream, fcntl.LOCK_UN)

    def check_slot(self, slot_key: str, now: datetime, label: str, timezone_name: str):
        for path in self.directory.glob("*.md"):
            # Malformed state fails closed rather than silently losing memory.
            post = frontmatter.load(path)
            if post.metadata.get("slot_key") == slot_key:
                raise SlotAlreadyAttempted(
                    "slot already recorded; reconcile uncertain delivery separately"
                )
        from zoneinfo import ZoneInfo

        day = now.astimezone(ZoneInfo(timezone_name)).date().isoformat()
        if archive.slot_delivery(self.directory, day, label, timezone_name=timezone_name):
            raise SlotAlreadyAttempted("historical slot already attempted")


async def run_once(
    *,
    targets: TargetSource,
    articles: ArticleSource,
    model: ModelClient,
    sink: DeliverySink,
    store: MarkdownStore,
    slot_key: str,
    now: datetime,
    label: str,
    run_id: str,
    timezone_name: str = "UTC",
    options: PipelineOptions = PipelineOptions(),
    exporter: ArchiveExporter | None = None,
    html_renderer: HtmlRenderer | None = None,
) -> Path | None:
    """Prepare under lock, persist intent, submit once, then export.

    An exception or cancellation after intent leaves attempting and reserves the
    stories. Export failure after a successful send can be retried using the
    exporter directly; it never allows another send for that slot.
    """
    if not slot_key or len(slot_key) > 200 or not _COMPONENT.fullmatch(label):
        raise ValueError("invalid slot or label")
    if now.tzinfo is None:
        raise ValueError("run clock must be timezone-aware")
    with store.writer():
        store.check_slot(slot_key, now, label, timezone_name)
        digest = await prepare(
            targets.load(),
            articles=articles,
            model=model,
            history_dir=store.directory,
            run_id=run_id,
            now=now,
            label=label,
            timezone_name=timezone_name,
            options=options,
            html_renderer=html_renderer,
        )
        if digest is None:
            return None
        metadata = digest.metadata
        metadata.update(
            person=store.person,
            slot_key=slot_key,
            delivery_key=delivery_key_for(store.person, slot_key),
        )
        filename = archive.filename_for(now, label)
        target = store.directory / filename
        # Distinct slots at the same timestamp must never overwrite old memory.
        if target.exists():
            raise ValueError("archive timestamp/label already exists")
        if digest.subject:
            metadata["delivery"] = "attempting"
        archive.write(store.directory, filename, metadata, digest.markdown)
        if digest.subject:
            send_digest = getattr(sink, "send_digest", None)
            if callable(send_digest):
                message_id = await send_digest(
                    digest,
                    delivery_key=metadata["delivery_key"],
                )
            else:
                message_id = await sink.send(
                    subject=digest.subject,
                    html=digest.html,
                    markdown=digest.markdown,
                    delivery_key=metadata["delivery_key"],
                )
            metadata.update(delivery="sent", mail_id=message_id)
            archive.write(store.directory, filename, metadata, digest.markdown)
        if exporter is not None:
            exporter.export(target)
        return target
