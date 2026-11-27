"""One-shot portable execution; scheduling belongs to cron/systemd/container owners."""

import argparse
import asyncio
import logging
import sys
import uuid
from datetime import datetime, timezone
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import BaseModel

from .config import PipelineOptions
from .engine import prepare
from .journal import Journal
from .newsclip import NewsclipArticles
from .replay import Capture
from .responses import ResponsesModel
from .runner import _COMPONENT, SlotAlreadyAttempted, WriterBusy
from .settings import load, read_secret
from .sinks import FileSink, SmtpSink
from .sqlite_runner import run_once
from .targets import YamlTargets


def parser():
    root = argparse.ArgumentParser(prog="news-digest")
    root.add_argument("--version", action="version", version=version("news-digest"))
    sub = root.add_subparsers(dest="command", required=True)
    for name in ("preview", "run", "doctor", "import-history", "backup", "export", "fail-prepared"):
        command = sub.add_parser(name)
        command.add_argument("--config", type=Path, required=True)
        if name in ("preview", "run"):
            command.add_argument("--label", default="AM")
        if name in ("run", "export", "fail-prepared"):
            command.add_argument("--slot", required=True)
        if name in ("preview", "export", "backup"):
            command.add_argument("--out", type=Path, required=True)
        if name == "doctor":
            command.add_argument(
                "--online",
                action="store_true",
                help="probe Newsclip and each Responses endpoint; makes model calls",
            )
        if name == "import-history":
            command.add_argument("--copy", type=Path, required=True)
    replay = sub.add_parser("replay")
    replay.add_argument("--capture", type=Path, required=True)
    replay.add_argument("--out", type=Path, required=True)
    return root


async def _write_preview(digest, directory: Path, key: str):
    if digest is not None:
        await FileSink(directory).send(
            subject=digest.subject or "Seed/no-mail preview",
            html=digest.html,
            markdown=digest.markdown,
            delivery_key=key,
        )


class Probe(BaseModel):
    ok: bool


async def execute(args):
    if args.command == "replay":
        capture = Capture(args.capture)
        clock = datetime.fromisoformat(capture.data["now"])
        if clock.tzinfo is None or not _COMPONENT.fullmatch(capture.data["label"]):
            raise ValueError("capture clock or label is invalid")
        with TemporaryDirectory(prefix="news-digest-replay-") as temporary:
            directory = Path(temporary)
            capture.history(directory)
            digest = await prepare(
                capture.load(),
                articles=capture,
                model=capture,
                history_dir=directory,
                now=clock,
                label=capture.data["label"],
                run_id="offline-replay",
                timezone_name=capture.data.get("timezone", "UTC"),
                options=PipelineOptions(**capture.data.get("options", {})),
            )
        if capture.missing:
            raise ValueError("incomplete capture")
        await _write_preview(digest, args.out, "replay")
        print("Offline replay complete; delivery history unchanged.")
        return
    cfg = load(args.config)
    journal = Journal(cfg.journal)
    targets = YamlTargets(cfg.targets)
    if args.command == "import-history":
        with journal.writer(cfg.person):
            count = journal.import_markdown(cfg.person, args.copy, timezone_name=cfg.timezone)
        print(f"Imported {count} copied archives. Originals unchanged.")
    elif args.command == "backup":
        journal.backup(args.out)
        print("Consistent snapshot created at the new destination.")
    elif args.command == "export":
        journal.export(cfg.person, args.slot, args.out)
        print("Finalized archive exported; no delivery submitted.")
    elif args.command == "fail-prepared":
        with journal.writer(cfg.person):
            journal.transition(cfg.person, args.slot, "failed")
        print("Unattempted preparation marked failed; attempted slots cannot be reset.")
    elif args.command == "doctor":
        targets.load()
        read_secret(cfg.newsclip.token_file)
        for endpoint in cfg.llm.endpoints:
            read_secret(endpoint.api_key_file)
        if cfg.delivery.smtp and cfg.delivery.smtp.password_file:
            read_secret(cfg.delivery.smtp.password_file)
        with journal.history(cfg.person):
            pass
        if args.online:
            print(
                "Online doctor: Newsclip read and constrained model probes; no mail or history writes."
            )
            async with NewsclipArticles(cfg.newsclip) as articles:
                await articles.request("doctor")
            for endpoint in cfg.llm.endpoints:
                model = ResponsesModel(cfg.llm.model_copy(update={"endpoints": [endpoint]}))
                result = await model.call_json(
                    user_prompt='Return {"ok":true}.',
                    system_prompt="Return the requested probe as JSON.",
                    model_cls=Probe,
                    run_id="doctor",
                    timeout_seconds=30,
                    tools="",
                )
                if result.parsed.ok is not True:
                    raise ValueError("endpoint probe failed")
            print("Configured Newsclip and Responses probes passed. SMTP was not contacted.")
        else:
            print(
                "Local configuration, private key files, targets and readable history passed. "
                "Endpoints and SMTP were not contacted; use --online for read/model probes."
            )
    elif args.command == "preview":
        print(
            "Preview makes live article/model calls; delivery history remains unchanged.",
            file=sys.stderr,
        )
        async with NewsclipArticles(cfg.newsclip) as articles:
            with journal.history(cfg.person) as directory:
                digest = await prepare(
                    targets.load(),
                    articles=articles,
                    model=ResponsesModel(cfg.llm),
                    history_dir=directory,
                    now=datetime.now(timezone.utc),
                    label=args.label,
                    run_id="preview",
                    timezone_name=cfg.timezone,
                    options=cfg.pipeline(),
                )
        await _write_preview(digest, args.out, "preview-" + uuid.uuid4().hex)
        print("Preview rendered; no delivery intent or story memory consumed.")
    elif args.command == "run":
        sink = (
            FileSink(cfg.delivery.directory)
            if cfg.delivery.kind == "file"
            else SmtpSink(cfg.delivery.smtp)
        )
        async with NewsclipArticles(cfg.newsclip) as articles:
            result = await run_once(
                targets=targets,
                articles=articles,
                model=ResponsesModel(cfg.llm),
                sink=sink,
                journal=journal,
                person=cfg.person,
                slot_key=args.slot,
                now=datetime.now(timezone.utc),
                label=args.label,
                run_id=uuid.uuid4().hex,
                timezone_name=cfg.timezone,
                options=cfg.pipeline(),
            )
        print("No digest prepared." if result is None else "Slot finalized: " + result.state + ".")


def main(argv=None) -> int:
    args = parser().parse_args(argv)
    # Library events include issuer/article facts; CLI diagnostics are deliberately
    # bounded. Embedders can configure their own private application logging.
    for namespace in ("news_digest", "openai", "httpx", "httpcore", "aiosmtplib"):
        logger = logging.getLogger(namespace)
        logger.handlers = [logging.NullHandler()]
        logger.propagate = False
    try:
        asyncio.run(execute(args))
        return 0
    except (SlotAlreadyAttempted, WriterBusy):
        print("Slot guarded or writer busy; inspect local state before retrying.", file=sys.stderr)
        return 3
    except KeyboardInterrupt:
        print("Interrupted; reconcile any attempted delivery before retrying.", file=sys.stderr)
        return 130
    except Exception:
        # Do not print exception repr/tracebacks: URLs, remote replies and config
        # validation can contain credentials or private editorial text.
        print(
            "Command failed; check configuration and saved state. "
            "Reconcile any attempted delivery before retrying.",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
