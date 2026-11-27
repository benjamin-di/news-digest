# Security

Use this repository's private vulnerability reporting for security issues. Do
not publish credentials, recipient lists, private pages, journal files or raw
remote diagnostics in an issue. Report ordinary bugs with synthetic inputs.

Keep configuration and state directories private and credential files owned by
the runtime user with mode 0600. API endpoints require HTTPS except for explicitly
configured loopback HTTP. SMTP always requires verified STARTTLS or implicit TLS.
Never expose or share one person's journal as another person's state.

Article text and model output are untrusted input. Models have no tools, outputs
are schema/ID checked, and delivery intent commits before submission. These
boundaries cannot prove an uncertain mail was not delivered: reconcile its saved
key using the transport's receipts and never reset the slot to force a resend.
See [recovery](docs/journal.md). Source history imports are opt-in and require a
stopped writer's copy; a release does not migrate an existing installation.

Security fixes receive new immutable releases. Do not reuse or move a version
tag, publish private source artifacts, or upload captured account data.
