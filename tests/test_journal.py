"""Offline recovery rehearsals; never access live archives, models or transports."""

import asyncio
import multiprocessing
import os
import sqlite3
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import frontmatter
import pytest
from scenario import NOW, Articles, Model, Targets, history

from news_digest import archive
from news_digest.engine import PreparedDigest, prepare
from news_digest.journal import Journal
from news_digest.runner import SlotAlreadyAttempted, WriterBusy
from news_digest.sqlite_runner import run_once


def payload(subject="Synthetic digest"):
    return PreparedDigest(
        subject,
        "<p>Synthetic</p>",
        "Synthetic",
        {
            "emitted_urls": ["https://example.com/new"],
            "filtered_urls": ["https://example.com/routine"],
            "deferred_urls": ["https://example.com/defer"],
            "stories": [{"key": "new", "gist": "Synthetic gist"}],
        },
    )


@pytest.fixture
def journal(tmp_path):
    return Journal(tmp_path / "state" / "journal.sqlite")


def stage(journal, *, person="reader", slot="slot", digest=None, label="AM"):
    return journal.stage(person, slot, digest or payload(), now=NOW, label=label)


async def execute(journal, sink, **kwargs):
    return await run_once(
        targets=Targets(),
        articles=Articles(),
        model=Model(),
        sink=sink,
        journal=journal,
        person="reader",
        slot_key="slot",
        now=NOW,
        label="AM",
        run_id="synthetic",
        **kwargs,
    )


class Sink:
    async def send(self, **kwargs):
        self.submitted = kwargs
        return "synthetic-receipt"


def test_read_only_absent_journal_creates_nothing(journal):
    assert journal.get("reader", "slot") is None
    with journal.history("reader") as directory:
        assert list(directory.iterdir()) == []
    assert not journal.path.parent.exists()


async def test_prepared_resume_and_intent_visible_before_sink(journal):
    with journal.writer("reader"):
        staged = stage(journal)
        with journal.history("reader") as directory:
            assert list(directory.iterdir()) == []

    class InspectingSink:
        async def send(self, **kwargs):
            current = Journal(journal.path).get("reader", "slot")
            assert current.state == "attempting"
            assert current.delivery_key == kwargs["delivery_key"] == staged.delivery_key
            with journal.history("reader") as directory:
                post = frontmatter.load(next(directory.glob("*.md")))
                assert post["delivery"] == "attempting"
                assert post["stories"] == staged.digest.metadata["stories"]
                assert "https://example.com/new" in post["emitted_urls"]
            return "receipt"

    with patch("news_digest.sqlite_runner.prepare", side_effect=AssertionError("regenerated")):
        final = await execute(journal, InspectingSink())
    assert final.state == "sent"
    assert final.digest.metadata["mail_id"] == "receipt"
    with pytest.raises(SlotAlreadyAttempted):
        await execute(journal, Sink())


async def test_resume_different_label_rejected(journal):
    with journal.writer("reader"):
        stage(journal, label="PM")
    with pytest.raises(ValueError, match="label"):
        await execute(journal, Sink())


async def test_prepared_payload_can_resume_later_without_regeneration(journal):
    with journal.writer("reader"):
        stage(journal)
    with patch("news_digest.sqlite_runner.prepare", side_effect=AssertionError("regenerated")):
        final = await run_once(
            targets=Targets(),
            articles=Articles(),
            model=Model(),
            sink=Sink(),
            journal=journal,
            person="reader",
            slot_key="slot",
            label="AM",
            now=NOW + timedelta(days=1),
            run_id="resume",
        )
    assert final.day == NOW.date().isoformat()


@pytest.mark.parametrize("exception", [RuntimeError("uncertain"), asyncio.CancelledError()])
async def test_exception_and_cancellation_reserve_slot(journal, exception):
    with journal.writer("reader"):
        stage(journal)

    class Broken:
        async def send(self, **kwargs):
            raise exception

    with pytest.raises(type(exception)):
        await execute(journal, Broken())
    final = journal.get("reader", "slot")
    assert final.state == "unknown"
    assert final.digest.metadata["delivery"] == "possibly_sent"
    with pytest.raises(SlotAlreadyAttempted):
        await execute(journal, Sink())
    with pytest.raises(ValueError):
        journal.export("reader", "slot", journal.path.parent.parent / "exports")


async def test_final_write_failure_leaves_durable_attempting(journal):
    with journal.writer("reader"):
        stage(journal)
    real = journal.transition

    def transition(*args, **kwargs):
        if args[2] == "sent":
            raise OSError("disk unavailable")
        return real(*args, **kwargs)

    with patch.object(journal, "transition", side_effect=transition):
        with pytest.raises(OSError):
            await execute(journal, Sink())
    assert Journal(journal.path).get("reader", "slot").state == "attempting"
    with pytest.raises(SlotAlreadyAttempted):
        await execute(journal, Sink())


def _interrupted_writer(path, pipe):
    journal = Journal(Path(path))
    with journal.writer("reader"):
        stage(journal)
        journal.transition("reader", "slot", "attempting")
        pipe.send("intent-committed")
        pipe.recv()


async def test_process_kill_preserves_intent_and_releases_lock(journal):
    context = multiprocessing.get_context("fork")
    parent, child = context.Pipe()
    process = context.Process(target=_interrupted_writer, args=(journal.path, child))
    process.start()
    try:
        assert parent.poll(10)
        assert parent.recv() == "intent-committed"
        with pytest.raises(WriterBusy):
            with journal.writer("reader"):
                pytest.fail("competing writer entered")
        # A distinct person has a distinct writer lock and ledger.
        with journal.writer("second"):
            stage(journal, person="second")
        process.kill()
        process.join(10)
        assert not process.is_alive()
        with pytest.raises(SlotAlreadyAttempted):
            await execute(journal, Sink())
    finally:
        if process.is_alive():
            process.kill()
            process.join(10)
        parent.close()
        child.close()


def test_writer_required_person_isolation_and_slot_alias_guard(journal):
    with pytest.raises(RuntimeError):
        stage(journal)
    with journal.writer("reader"):
        stage(journal)
        with pytest.raises(SlotAlreadyAttempted):
            stage(journal, slot="new-alias")
        with pytest.raises(ValueError):
            journal.transition("reader", "slot", "sent")
        journal.transition("reader", "slot", "failed")
        with pytest.raises(ValueError):
            journal.transition("reader", "slot", "prepared")
    assert journal.get("other", "slot") is None
    with journal.writer("other"):
        stage(journal, person="other")
    assert journal.get("other", "slot").state == "prepared"


def test_snapshot_read_does_not_mutate_authority(journal):
    with journal.writer("reader"):
        stage(journal)
        journal.transition("reader", "slot", "attempting")
    before = journal.path.read_bytes(), journal.path.stat().st_mtime_ns
    with journal.history("reader") as directory:
        assert len(list(directory.glob("*.md"))) == 1
        next(directory.glob("*.md")).write_text("mutated projection")
    assert (journal.path.read_bytes(), journal.path.stat().st_mtime_ns) == before
    assert journal.get("reader", "slot").state == "attempting"


def test_export_retry_is_derived_and_seed_has_no_delivery(journal, tmp_path):
    with journal.writer("reader"):
        stage(journal, digest=payload(None))
        journal.transition("reader", "slot", "sent")
    target = journal.export("reader", "slot", tmp_path / "exports")
    original = target.read_bytes()
    journal.export("reader", "slot", tmp_path / "exports")
    assert target.read_bytes() == original
    assert frontmatter.load(target)["delivery"] is None
    with pytest.raises(ValueError):
        journal.export("reader", "slot", journal.path.parent)


def write_legacy(directory, *, delta=0, label="AM", **metadata):
    return archive.write(
        directory,
        archive.filename_for(NOW + timedelta(seconds=delta), label),
        metadata,
        "Synthetic historical record",
    )


@pytest.mark.parametrize(
    "metadata,expected",
    [
        ({"delivery": "sent"}, "sent"),
        ({"delivery": "attempting"}, "unknown"),
        ({"delivery": "possibly_sent"}, "unknown"),
        ({"emitted_urls": ["https://example.com/old"]}, "unknown"),
        ({"emitted_urls": ["https://example.com/old"], "seed": True}, "sent"),
        ({"emitted_urls": []}, "sent"),
    ],
)
def test_import_states_idempotency_and_originals(journal, tmp_path, metadata, expected):
    source = tmp_path / "copy"
    path = write_legacy(source, **metadata)
    before = path.read_bytes(), path.stat().st_mtime_ns
    with journal.writer("reader"):
        assert journal.import_markdown("reader", source) == 1
        assert journal.import_markdown("reader", source) == 0
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    assert journal.get("reader", "2026-11-01-AM").state == expected
    with journal.history("reader") as directory:
        assert (directory / path.name).read_bytes() == path.read_bytes()


def test_import_multiple_archives_same_slot_keeps_all_and_unknown(journal, tmp_path):
    source = tmp_path / "copy"
    write_legacy(source, delivery="sent", emitted_urls=["https://example.com/a"])
    write_legacy(source, delta=1, delivery="attempting", emitted_urls=["https://example.com/b"])
    with journal.writer("reader"):
        assert journal.import_markdown("reader", source) == 2
        assert journal.import_markdown("reader", source) == 0
        with pytest.raises(SlotAlreadyAttempted):
            stage(journal, slot="bypass")
    assert journal.get("reader", "2026-11-01-AM").state == "unknown"
    with journal.history("reader") as directory:
        assert len(list(directory.glob("*.md"))) == 2


def test_import_conflict_rolls_back_entire_batch(journal, tmp_path):
    source = tmp_path / "copy"
    path = write_legacy(source, delta=1, delivery="sent")
    with journal.writer("reader"):
        journal.import_markdown("reader", source)
    path.write_text("Changed archive")
    write_legacy(source, delta=0, delivery="sent")
    with journal.writer("reader"):
        with pytest.raises(ValueError, match="changed"):
            journal.import_markdown("reader", source)
    with journal.history("reader") as directory:
        assert len(list(directory.glob("*.md"))) == 1


@pytest.mark.parametrize("case", ["foreign", "filename", "symlink", "state"])
def test_import_malformed_records_fail_without_partial_history(journal, tmp_path, case):
    source = tmp_path / "copy"
    path = write_legacy(source, delivery="sent")
    if case == "foreign":
        write_legacy(source, delta=1, person="other")
    elif case == "filename":
        (source / "2026-11-01T120001Z-AM-extra.md.broken.md").write_text("broken")
    elif case == "symlink":
        (source / "2026-11-01T120001Z-AM.md").symlink_to(path)
    else:
        write_legacy(source, delta=1, delivery="unsupported")
    with journal.writer("reader"):
        with pytest.raises(ValueError):
            journal.import_markdown("reader", source)
    with journal.history("reader") as directory:
        assert list(directory.iterdir()) == []


def test_import_timezone_label_and_source_export_protection(journal, tmp_path):
    source = tmp_path / "copy"
    write_legacy(source, label="early-AM", delivery="sent")
    with journal.writer("reader"):
        journal.import_markdown("reader", source, timezone_name="Pacific/Auckland")
        current = journal.get("reader", "2026-11-02-early-AM")
        assert current.label == "early-AM"
        stage(journal, label="PM", digest=payload(None))
        journal.transition("reader", "slot", "sent")
        with pytest.raises(ValueError, match="precede"):
            journal.import_markdown("reader", source)
    with pytest.raises(ValueError, match="separate"):
        journal.export("reader", "slot", source)


async def test_copied_history_editorial_parity_and_deferred_eligibility(journal, tmp_path):
    source = tmp_path / "copy"
    history(source, archive)
    expected = await prepare(
        Targets().load(),
        articles=Articles(),
        model=Model(),
        history_dir=source,
        now=NOW,
        label="AM",
        run_id="synthetic",
    )
    before = {p.name: p.read_bytes() for p in source.iterdir()}
    with journal.writer("reader"):
        journal.import_markdown("reader", source)
    sink = Sink()
    result = await execute(journal, sink)
    assert result.digest.subject == expected.subject
    assert result.digest.html == expected.html
    assert result.digest.markdown == expected.markdown
    for key, value in expected.metadata.items():
        if key not in {"delivery", "delivery_key", "mail_id"}:
            assert result.digest.metadata[key] == value
    with journal.history("reader") as directory:
        from news_digest.selection import load_seen_urls

        seen = load_seen_urls(directory, now=NOW)
    assert "https://example.com/new" in seen
    assert "https://example.com/routine" in seen
    assert "https://example.com/defer" not in seen
    assert {p.name: p.read_bytes() for p in source.iterdir()} == before


def test_backup_restore_preserves_unknown_without_overwriting(journal, tmp_path):
    with journal.writer("reader"):
        stage(journal)
        journal.transition("reader", "slot", "attempting")
    backup = tmp_path / "backup" / "snapshot.sqlite"
    journal.backup(backup)
    restored = Journal(backup)
    assert restored.get("reader", "slot").state == "attempting"
    with pytest.raises(FileExistsError):
        journal.backup(backup)
    with restored.writer("reader"):
        with pytest.raises(SlotAlreadyAttempted):
            stage(restored, slot="new-alias")
    restored.backup(tmp_path / "restore" / "journal.sqlite")
    assert os.stat(backup).st_mode & 0o077 == 0


def test_schema_private_paths_symlinks_and_tampered_filenames(journal, tmp_path):
    with journal.writer("reader"):
        stage(journal)
        journal.transition("reader", "slot", "attempting")
    with sqlite3.connect(journal.path) as db:
        db.execute("UPDATE history SET filename='../escape.md'")
    with pytest.raises(ValueError, match="filename"):
        with journal.history("reader"):
            pytest.fail("unsafe projection")
    link = tmp_path / "alias.sqlite"
    link.symlink_to(journal.path)
    with pytest.raises(ValueError, match="symlink"):
        Journal(link)
    journal.path.chmod(0o644)
    with pytest.raises(ValueError, match="private"):
        journal.get("reader", "slot")
    journal.path.chmod(0o600)
    with sqlite3.connect(journal.path) as db:
        db.execute("PRAGMA user_version=99")
    with pytest.raises(ValueError, match="unsupported"):
        journal.get("reader", "slot")


async def test_outstanding_preparation_blocks_later_slot_until_explicit_failure(journal):
    with journal.writer("reader"):
        stage(journal)
    with patch("news_digest.sqlite_runner.prepare", side_effect=AssertionError("prepared again")):
        with pytest.raises(SlotAlreadyAttempted, match="outstanding"):
            await run_once(
                targets=Targets(),
                articles=Articles(),
                model=Model(),
                sink=Sink(),
                journal=journal,
                person="reader",
                slot_key="later",
                label="PM",
                now=NOW + timedelta(days=1),
                run_id="later",
            )
    assert journal.get("reader", "slot").state == "prepared"
    with journal.writer("reader"):
        journal.transition("reader", "slot", "failed")
        stage(journal, slot="later", label="PM")
    with pytest.raises(SlotAlreadyAttempted):
        await execute(journal, Sink())


def test_export_protects_other_persons_imported_originals(journal, tmp_path):
    source = tmp_path / "copy"
    original = write_legacy(source, person="first", delivery="sent")
    before = original.read_bytes()
    with journal.writer("first"):
        journal.import_markdown("first", source)
    with journal.writer("second"):
        stage(journal, person="second", digest=payload(None))
        journal.transition("second", "slot", "sent")
    with pytest.raises(ValueError, match="separate"):
        journal.export("second", "slot", source)
    assert original.read_bytes() == before


async def test_custom_html_renderer_metadata_and_send_digest_hook(journal, tmp_path):
    source = tmp_path / "seed_history"
    history(source, archive)
    with journal.writer("reader"):
        journal.import_markdown("reader", source)
    received: list[tuple[object, str]] = []

    class DigestSink:
        async def send(self, *, subject, html, markdown, delivery_key):
            raise AssertionError("send() should not be called when send_digest() is defined")

        async def send_digest(self, digest, *, delivery_key):
            received.append((digest, delivery_key))
            return "digest-msg-1"

    def custom_renderer(groups, footer, date_str, *, timezone_name="UTC"):
        return (
            f"<section data-tz='{timezone_name}' data-issuers='{len(groups)}'>{date_str}</section>"
        )

    class UnavailableArticles(Articles):
        async def session_status(self, provider):
            from news_digest.schemas import SessionHealthSummary

            if provider == "ft":
                return SessionHealthSummary(provider="ft", status="expired", health="stale")
            return await super().session_status(provider)

    result = await run_once(
        targets=Targets(),
        articles=UnavailableArticles(),
        model=Model(),
        sink=DigestSink(),
        journal=journal,
        person="reader",
        slot_key="slot-custom",
        label="AM",
        now=NOW,
        run_id="custom-run",
        timezone_name="America/New_York",
        html_renderer=custom_renderer,
    )
    assert result is not None
    assert result.state == "sent"
    assert result.digest.metadata["mail_id"] == "digest-msg-1"
    assert result.digest.html.startswith("<section data-tz='America/New_York'")
    assert "FT session unavailable" in result.digest.metadata["coverage_note"]
    assert len(received) == 1
    digest_arg, key_arg = received[0]
    assert digest_arg.html == result.digest.html
    assert digest_arg.metadata["coverage_note"] == result.digest.metadata["coverage_note"]
    assert key_arg == result.delivery_key
