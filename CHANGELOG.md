# Changelog

All notable changes are recorded here. This project follows Semantic Versioning.

## [0.3.0] - 2026-11-30

### Added

- Optional `html_renderer` callback (`HtmlRenderer` protocol) on `prepare()`, `runner.run_once()`, and `sqlite_runner.run_once()` for custom consumer HTML rendering without altering standalone defaults.
- Optional `send_digest(digest, *, delivery_key)` dispatch hook in `runner.run_once()` and `sqlite_runner.run_once()` so sinks can read structured `PreparedDigest.metadata` directly while remaining backward-compatible with `DeliverySink.send()`.
- Structured `coverage_note` in `PreparedDigest.metadata` when source or session issues are present, plus public filter aliases (`first_seen_label`, `format_local_time`, `publisher_snippet`) on `news_digest.render`.

### Upgrade

- Action required: none
- Rollback: compatible with `0.2.0`

## [0.2.0] - 2026-11-27

### Changed

- Order issuer groups and stories by breaking materiality and recency before story count, tighten triage/summary prompts, and port the responsive dark-mode/Outlook HTML template with local-timezone timestamps.

### Added

- Render a zero-LLM-cost Key developments box from existing story gists with clickable jump links and company pills, plus a `FOOTER_LINKS` template injection hook.

### Fixed

- Rotate previously failed deferred cluster members behind untried siblings across fires using `deferred_failed_urls` archive counts.
- Fail closed before seeding or returning `None` when discovery returns zero candidates alongside provider `source_issues`.

### Upgrade

- Action required: none
- Rollback: compatible with `0.1.0`

## [0.1.0] - 2026-11-01

### Added

- Prepare issuer news briefings with story clustering, repeat suppression, delta updates and whole-story deferral.
- Add the public Newsclip read adapter and tool-free structured Responses inference with explicit endpoints, private key files and bounded requests.
- Add the opt-in person/slot SQLite journal, copied-history import, consistent backups and derived archive export without automatic uncertain-delivery replay.
- Add `news-digest preview`, offline `replay`, stable-slot `run`, `doctor` and explicit recovery commands with file and certificate-verified TLS SMTP delivery.
- Add standalone wheel installation, one-shot container setup, synthetic examples and recovery documentation.

### Upgrade

- Action required: configure your Newsclip user URL, explicit model endpoint and private key files; use file output or configure TLS SMTP. Existing Markdown consumers are unchanged and history migration is opt-in.
- Rollback: no earlier standalone release exists. Preserve original history and consistent journal backups; a release never automatically switches an existing writer or migrates its data.

[0.1.0]: https://github.com/benjamin-di/news-digest/releases/tag/v0.1.0
