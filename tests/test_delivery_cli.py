"""Loopback TLS and offline CLI acceptance, with no real mail or API calls."""

import asyncio
import ssl
from contextlib import asynccontextmanager
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import patch

import pytest
import trustme
from scenario import NOW, Articles, Model, Targets, history

from news_digest import archive, cli
from news_digest.engine import prepare
from news_digest.journal import Journal
from news_digest.settings import SmtpSettings
from news_digest.sinks import DeliveryError, FileSink, SmtpSink


@pytest.fixture
def tls():
    ca = trustme.CA()
    certificate = ca.issue_cert("localhost", "127.0.0.1")
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    certificate.configure_cert(server)
    client = ssl.create_default_context()
    ca.configure_trust(client)
    return server, client


@asynccontextmanager
async def smtp_server(
    server_context, *, implicit=False, reject_second=False, drop_after_data=False
):
    records = {"auth_tls": [], "messages": [], "connections": 0}
    handlers = set()

    async def handle(reader, writer):
        task = asyncio.current_task()
        handlers.add(task)
        records["connections"] += 1
        recipients = 0
        try:
            writer.write(b"220 fixture ESMTP\r\n")
            await writer.drain()
            while line := await reader.readline():
                upper = line.upper()
                if upper.startswith(b"EHLO"):
                    if writer.get_extra_info("ssl_object"):
                        writer.write(b"250-fixture\r\n250 AUTH PLAIN\r\n")
                    else:
                        writer.write(b"250-fixture\r\n250 STARTTLS\r\n")
                elif upper.startswith(b"STARTTLS"):
                    writer.write(b"220 Begin TLS\r\n")
                    await writer.drain()
                    await writer.start_tls(server_context)
                    continue
                elif upper.startswith(b"AUTH"):
                    records["auth_tls"].append(bool(writer.get_extra_info("ssl_object")))
                    writer.write(b"235 Authenticated\r\n")
                elif upper.startswith(b"MAIL"):
                    writer.write(b"250 Sender accepted\r\n")
                elif upper.startswith(b"RCPT"):
                    recipients += 1
                    writer.write(
                        b"550 Rejected\r\n"
                        if reject_second and recipients == 2
                        else b"250 Accepted\r\n"
                    )
                elif upper.startswith(b"DATA"):
                    writer.write(b"354 Message follows\r\n")
                    await writer.drain()
                    body = bytearray()
                    while (part := await reader.readline()) != b".\r\n":
                        if not part:
                            return
                        body.extend(part)
                    records["messages"].append(bytes(body))
                    if drop_after_data:
                        return
                    writer.write(b"250 Queued\r\n")
                elif upper.startswith(b"QUIT"):
                    writer.write(b"221 Bye\r\n")
                    await writer.drain()
                    return
                else:
                    writer.write(b"250 OK\r\n")
                await writer.drain()
        except (ConnectionError, ssl.SSLError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, ssl.SSLError):
                pass
            handlers.discard(task)

    server = await asyncio.start_server(
        handle, "127.0.0.1", 0, ssl=server_context if implicit else None
    )
    try:
        yield server.sockets[0].getsockname()[1], records
    finally:
        server.close()
        await server.wait_closed()
        if handlers:
            await asyncio.wait_for(asyncio.gather(*handlers, return_exceptions=True), 5)


def smtp_config(tmp_path, port, *, implicit=False, second=False):
    password = tmp_path / "password"
    password.write_text("synthetic-password")
    password.chmod(0o600)
    return SmtpSettings(
        host="127.0.0.1",
        port=port,
        tls="implicit" if implicit else "starttls",
        username="example-reader",
        password_file=password,
        sender="digest@example.com",
        recipients=["one@example.com", "two@example.com"] if second else ["one@example.com"],
        timeout_seconds=2,
    )


@pytest.mark.parametrize("implicit", [False, True])
async def test_tls_smtp_submits_once_with_exact_correlation(tmp_path, tls, implicit):
    server_context, client_context = tls
    async with smtp_server(server_context, implicit=implicit) as (port, records):
        with patch("news_digest.sinks.ssl.create_default_context", return_value=client_context):
            receipt = await SmtpSink(smtp_config(tmp_path, port, implicit=implicit)).send(
                subject="Synthetic digest",
                html="<p>Complete</p>",
                markdown="Complete",
                delivery_key="news-digest-synthetic-key",
            )
    assert records["auth_tls"] == [True]
    assert records["connections"] == 1 and len(records["messages"]) == 1
    message = BytesParser(policy=policy.default).parsebytes(records["messages"][0])
    assert message["X-News-Digest-Delivery-Key"] == "news-digest-synthetic-key"
    assert message["Message-ID"] == receipt == "<news-digest-synthetic-key@example.com>"
    assert message.get_body("plain").get_content().strip() == "Complete"
    assert "<p>Complete</p>" in message.get_body("html").get_content()


async def test_untrusted_tls_certificate_rejected_before_auth_or_data(tmp_path, tls):
    server_context, _ = tls
    async with smtp_server(server_context) as (port, records):
        with pytest.raises(DeliveryError) as error:
            await SmtpSink(smtp_config(tmp_path, port)).send(
                subject="Synthetic",
                html="Synthetic",
                markdown="Synthetic",
                delivery_key="synthetic-key",
            )
    assert records["auth_tls"] == [] and records["messages"] == []
    assert "synthetic-password" not in str(error.value)


@pytest.mark.parametrize("failure", ["partial", "disconnect"])
async def test_uncertain_smtp_submission_never_retries(tmp_path, tls, failure):
    server_context, client_context = tls
    async with smtp_server(
        server_context, reject_second=failure == "partial", drop_after_data=failure == "disconnect"
    ) as (port, records):
        with patch("news_digest.sinks.ssl.create_default_context", return_value=client_context):
            with pytest.raises(DeliveryError):
                await SmtpSink(smtp_config(tmp_path, port, second=True)).send(
                    subject="Synthetic",
                    html="Synthetic",
                    markdown="Synthetic",
                    delivery_key="synthetic-key",
                )
    assert records["connections"] == 1 and len(records["messages"]) == 1


async def test_file_sink_needs_no_credentials_and_rejects_traversal(tmp_path):
    sink = FileSink(tmp_path / "output")
    assert (
        await sink.send(
            subject="Synthetic",
            html="<p>Synthetic</p>",
            markdown="Synthetic",
            delivery_key="synthetic-key",
        )
        == "synthetic-key"
    )
    assert (tmp_path / "output/synthetic-key.html").read_text() == "<p>Synthetic</p>"
    with pytest.raises(ValueError):
        await sink.send(subject="Synthetic", html="", markdown="", delivery_key="../escape")
    assert not (tmp_path / "escape.html").exists()


def test_replay_cli_is_offline_and_writes_no_journal(tmp_path, monkeypatch, capsys):
    def forbidden(*args, **kwargs):
        raise AssertionError("live dependency accessed")

    monkeypatch.setattr(cli, "NewsclipArticles", forbidden)
    monkeypatch.setattr(cli, "ResponsesModel", forbidden)
    monkeypatch.setattr(cli, "Journal", forbidden)
    capture = Path("examples/replay.json")
    assert cli.main(["replay", "--capture", str(capture), "--out", str(tmp_path)]) == 0
    assert "Offline replay complete" in capsys.readouterr().out
    assert (tmp_path / "replay.html").exists() and (tmp_path / "replay.md").exists()
    assert len(list(tmp_path.iterdir())) == 2


def config(tmp_path):
    text = Path("examples/digest.toml").read_text()
    path = tmp_path / "digest.toml"
    path.write_text(text)
    (tmp_path / "targets.yaml").write_text(Path("examples/targets.yaml").read_text())
    (tmp_path / "secrets").mkdir(mode=0o700)
    for name in ["newsclip-token", "model-key"]:
        target = tmp_path / "secrets" / name
        target.write_text("synthetic-secret")
        target.chmod(0o600)
    return path


def test_offline_doctor_does_not_initialize_state_or_contact_endpoints(
    tmp_path, monkeypatch, capsys
):
    path = config(tmp_path)
    monkeypatch.setattr(cli, "NewsclipArticles", lambda *_: pytest.fail("network"))
    monkeypatch.setattr(cli, "ResponsesModel", lambda *_: pytest.fail("model"))
    assert cli.main(["doctor", "--config", str(path)]) == 0
    assert "not contacted" in capsys.readouterr().out
    assert not (tmp_path / "state").exists()


def test_preview_and_stable_run_cli_do_not_share_state_effects(tmp_path, monkeypatch, capsys):
    path = config(tmp_path)
    journal = Journal(tmp_path / "state/journal.sqlite")
    copy = tmp_path / "copy"
    history(copy, archive)
    with journal.writer("example-reader"):
        journal.import_markdown("example-reader", copy)
    before = journal.path.read_bytes(), journal.path.stat().st_mtime_ns
    monkeypatch.setattr(cli, "NewsclipArticles", lambda *_: Articles())
    monkeypatch.setattr(cli, "ResponsesModel", lambda *_: Model())

    class Clock:
        @classmethod
        def now(cls, *_):
            return NOW

    monkeypatch.setattr(cli, "datetime", Clock)
    assert cli.main(["preview", "--config", str(path), "--out", str(tmp_path / "preview")]) == 0
    assert "live article/model calls" in capsys.readouterr().err
    assert (journal.path.read_bytes(), journal.path.stat().st_mtime_ns) == before
    arguments = ["run", "--config", str(path), "--slot", "2026-11-01-AM"]
    assert cli.main(arguments) == 0
    assert journal.get("example-reader", "2026-11-01-AM").state == "sent"
    assert cli.main(arguments) == 3
    assert len(list((tmp_path / "output").glob("*.html"))) == 1
    assert (
        cli.main(
            [
                "export",
                "--config",
                str(path),
                "--slot",
                "2026-11-01-AM",
                "--out",
                str(tmp_path / "export"),
            ]
        )
        == 0
    )
    assert len(list((tmp_path / "output").glob("*.html"))) == 1


def test_cli_sanitizes_configuration_errors(tmp_path, capsys):
    path = tmp_path / "bad.toml"
    path.write_text('token="synthetic-secret"')
    assert cli.main(["doctor", "--config", str(path)]) == 1
    output = capsys.readouterr()
    assert "synthetic-secret" not in output.err
    assert "Traceback" not in output.err


async def test_capture_matches_original_synthetic_preparation(tmp_path):
    from news_digest.replay import Capture

    capture = Capture(Path("examples/replay.json"))
    capture.history(tmp_path)
    original = await prepare(
        Targets().load(),
        articles=Articles(),
        model=Model(),
        history_dir=tmp_path,
        now=NOW,
        label="AM",
        run_id="parity",
    )
    replayed = await prepare(
        capture.load(),
        articles=capture,
        model=capture,
        history_dir=tmp_path,
        now=NOW,
        label="AM",
        run_id="parity",
    )
    assert replayed.html == original.html
    assert replayed.markdown == original.markdown
    assert replayed.subject == original.subject
    assert replayed.metadata["stories"] == original.metadata["stories"]


@pytest.mark.parametrize("disconnect", [False, True])
async def test_real_smtp_transport_matches_durable_intent_and_guards_unknown(
    tmp_path, tls, disconnect
):
    from news_digest.runner import SlotAlreadyAttempted
    from news_digest.sqlite_runner import run_once

    server_context, client_context = tls
    journal = Journal(tmp_path / "state/journal.sqlite")
    source = tmp_path / "copy"
    history(source, archive)
    with journal.writer("reader"):
        journal.import_markdown("reader", source)
    async with smtp_server(server_context, drop_after_data=disconnect) as (port, records):
        sink = SmtpSink(smtp_config(tmp_path, port))

        async def execute():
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
                run_id="test",
            )

        with patch("news_digest.sinks.ssl.create_default_context", return_value=client_context):
            if disconnect:
                with pytest.raises(DeliveryError):
                    await execute()
            else:
                await execute()
            with pytest.raises(SlotAlreadyAttempted):
                await execute()
    current = journal.get("reader", "slot")
    assert current.state == ("unknown" if disconnect else "sent")
    assert records["connections"] == 1 and len(records["messages"]) == 1
    message = BytesParser(policy=policy.default).parsebytes(records["messages"][0])
    assert message["X-News-Digest-Delivery-Key"] == current.delivery_key


def test_cli_suppresses_transport_debug_diagnostics(tmp_path, monkeypatch, capsys):
    import logging

    async def noisy(args):
        for namespace in ("news_digest.engine", "openai._base_client", "httpx", "httpcore"):
            logger = logging.getLogger(namespace)
            logger.setLevel(logging.DEBUG)
            logger.warning("synthetic-secret and private editorial prompt")

    monkeypatch.setattr(cli, "execute", noisy)
    assert cli.main(["doctor", "--config", str(tmp_path / "unused")]) == 0
    captured = capsys.readouterr()
    assert "synthetic-secret" not in captured.out + captured.err


async def test_dated_capture_search_preserves_datetime_port_contract(tmp_path):
    import json
    from datetime import timedelta

    from news_digest.replay import Capture

    data = json.loads(Path("examples/replay.json").read_text())
    data["history"] = []
    rows = data["searches"]["Example Corp"]["results"]
    rows[0]["published"] = NOW.isoformat()
    rows[1]["published"] = (NOW - timedelta(days=8)).isoformat()
    path = tmp_path / "dated.json"
    path.write_text(json.dumps(data))
    capture = Capture(path)
    hits, _ = await capture.search("Example Corp")
    assert hits[0]["published"] == NOW
    digest = await prepare(
        capture.load(),
        articles=capture,
        model=capture,
        history_dir=tmp_path / "empty",
        now=NOW,
        label="AM",
        run_id="dated-capture",
    )
    assert "https://example.com/new" in digest.metadata["filtered_urls"]
    assert "https://example.com/sibling" not in digest.metadata["filtered_urls"]
