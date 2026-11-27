# News Digest

News Digest selects material issuer news, groups coverage into stories, remembers
what a reader has already received and prepares HTML/Markdown briefings. Newsclip
owns publisher access and verified FULL articles. Issuer filings belong to
Earnings Watch. Targets, recipients and model endpoints are configured locally.
No browser, coding-agent process, earnings database or private deployment source
is required.

Install the tested wheel from this release with `uv tool install` or `pip install`.
The GitHub release includes wheel/source assets and SHA256SUMS; verify their
hashes before installation. The matching container is available from
`ghcr.io/benjamin-di/news-digest`; use an immutable version and digest.
Existing Markdown consumers keep their current runtime until a rehearsed migration.

## Try it offline

```sh
uv sync --locked
uv run news-digest replay --capture examples/replay.json --out scratch/replay
```

Replay uses synthetic captured articles, session facts, prior history and model
outputs, with no network, credentials, delivery intent or history consumption.
Outputs are `scratch/replay/replay.html` and `replay.md`. Changing a prompt or
schema invalidates its keyed captured model response. See [standalone setup](docs/standalone.md)
for installation, configuration, scheduling, TLS SMTP and container examples.

## Connect your services

Copy `examples/digest.toml` and `examples/targets.yaml` into a private configuration
directory. Replace the example Newsclip user URL, endpoint/model and key-file
paths. Credential files must be caller-owned, private (0600), regular files.
Relative paths resolve against the TOML file, independently of the working directory.

```sh
news-digest doctor --config /path/to/digest.toml
# Makes live article/model calls, without consuming local story/delivery memory:
news-digest preview --config /path/to/digest.toml --out /path/to/previews
# Commits delivery intent and submits once; use an explicit stable schedule slot:
news-digest run --config /path/to/digest.toml --slot 2026-11-01-AM --label AM
```

The initial run seeds discovered URLs and sends nothing. File delivery requires
no mail credentials. SMTP requires STARTTLS or implicit TLS with certificate
verification and supports private password files. An attempted or uncertain slot
never automatically sends again. Reusing a different key for the same local
day/label cannot bypass the guard. See [journal recovery](docs/journal.md) before
importing historical copies, exporting, backing up or reconciling uncertainty.

## Library boundaries

`engine.prepare` accepts `Target` records, an `ArticleSource`, a `ModelClient` and
a person-scoped Markdown history directory, returning a `PreparedDigest` without
writing history or submitting delivery. `YamlTargets(path).load()` accepts:

```yaml
targets:
  - issuer: Example Corp
    queries: [Example Corp, Example Products]
```

`runner.run_once` retains the Markdown writer. `sqlite_runner.run_once` explicitly
opts into `Journal(path)` with a person and stable slot. Read-only journal history
projections preserve the same editorial behavior. Sinks must preserve opaque
`news-digest-…` delivery keys unchanged for receipt correlation. The engine commits
attempting and surfaced URL/story reservations before invoking a sink. An export
is a separate operation that never submits delivery.

Editorial contracts include seven-day local date filtering with undated results
retained, 30-day URL memory, a 14-day story registry, whole-issuer triage chunks,
exact output ID coverage and delta-only updates. Recoverable retrieval failures
defer every member of a story. Deferred URLs remain eligible later. FULL authority
comes from successful Newsclip `get`; complete short articles are accepted.

## Development

```sh
make check
```

Checks include offline editorial/recovery tests, synthetic HTTP fixtures through
the official SDK, real loopback TLS SMTP and a fresh wheel installation/replay.
No real publisher, model or mailbox is contacted by these tests.

With Docker available, `make check-container` builds the one-shot image and tests
offline doctor/replay with networking disabled and a readonly root.
