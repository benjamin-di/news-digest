"""Opt-in journal orchestration; existing Markdown consumers remain unchanged."""

from datetime import datetime
from zoneinfo import ZoneInfo

from .config import PipelineOptions
from .engine import prepare
from .journal import Journal, Run
from .ports import ArticleSource, DeliverySink, HtmlRenderer, ModelClient, TargetSource
from .runner import _COMPONENT, SlotAlreadyAttempted


async def run_once(
    *,
    targets: TargetSource,
    articles: ArticleSource,
    model: ModelClient,
    sink: DeliverySink,
    journal: Journal,
    person: str,
    slot_key: str,
    now: datetime,
    label: str,
    run_id: str,
    timezone_name: str = "UTC",
    options: PipelineOptions = PipelineOptions(),
    html_renderer: HtmlRenderer | None = None,
) -> Run | None:
    """Resume only unattempted prepared payloads; never regenerate or replay uncertainty.

    Export is deliberately separate. A crash after the attempting commit leaves
    the slot and all surfaced stories reserved, even if no receipt was recorded.
    """
    if not slot_key or len(slot_key) > 200 or not _COMPONENT.fullmatch(label) or now.tzinfo is None:
        raise ValueError("invalid slot, label or run clock")
    day = now.astimezone(ZoneInfo(timezone_name)).date().isoformat()
    with journal.writer(person):
        journal.check_slot(person, slot_key, day, label)
        current = journal.get(person, slot_key)
        if current is not None and current.label != label:
            raise ValueError("prepared slot label does not match")
        if current is not None and (current.state != "prepared" or current.origin != "run"):
            raise SlotAlreadyAttempted(
                "slot already recorded; reconcile uncertain delivery separately"
            )
        if current is None:
            with journal.history(person) as directory:
                digest = await prepare(
                    targets.load(),
                    articles=articles,
                    model=model,
                    history_dir=directory,
                    now=now,
                    label=label,
                    run_id=run_id,
                    timezone_name=timezone_name,
                    options=options,
                    html_renderer=html_renderer,
                )
            if digest is None:
                return None
            current = journal.stage(
                person, slot_key, digest, now=now, label=label, timezone_name=timezone_name
            )
        if current.digest.subject:
            journal.transition(person, slot_key, "attempting")
            try:
                send_digest = getattr(sink, "send_digest", None)
                if callable(send_digest):
                    message_id = await send_digest(
                        current.digest,
                        delivery_key=current.delivery_key,
                    )
                else:
                    message_id = await sink.send(
                        subject=current.digest.subject,
                        html=current.digest.html,
                        markdown=current.digest.markdown,
                        delivery_key=current.delivery_key,
                    )
            except BaseException:
                # If this write also fails, durable attempting still blocks replay.
                journal.transition(person, slot_key, "unknown")
                raise
            journal.transition(person, slot_key, "sent", mail_id=message_id)
        else:
            # Finalized seeding/no-mail fire; sent here denotes completion only.
            journal.transition(person, slot_key, "sent")
        return journal.get(person, slot_key)
