# Engine boundaries

`TargetSource` supplies issuer identities and bounded query aliases. `ArticleSource`
provides discovery, stored session status and verified article reads. `ModelClient`
provides tool-free, schema-validated triage and synthesis; the adapter owns model
selection, authentication, time budgets and any bounded repair policy.

`engine.prepare` reads a snapshot of Markdown history and returns a digest. It
never calls a delivery sink or exporter. It retains the established seed behavior,
local date floor, URL memory, story registry, issuer-preserving chunks, sibling
fallback, whole-story deferral and exact output-ID coverage. The bundled prompts
and templates retain the investor briefing policy.

`runner.run_once` owns the local single-writer transaction. Each person's state
lives in a separate directory. The writer checks recorded slots under a lock,
prepares, writes attempting intent and surfaced story sets, then calls
`DeliverySink` once. A successful response finalizes sent state. An interrupted or
unknown response leaves attempting; the same slot cannot run again automatically.
`ArchiveExporter` runs after finalization, and can be retried independently.

Publisher session ownership and article verification remain with Newsclip. Issuer
event/document monitoring remains with Earnings Watch. Holdings projection,
recipient selection, private model policy and external mail/wiki transports stay
in consumer adapters. No application in this boundary shares another application's
database or needs its source tree to import the editorial engine.

Markdown is authoritative in this extraction. SQLite changes storage semantics
and requires a separate historical-import rehearsal, backup/restore verification
and interruption acceptance. Public connectors and publication require their own
compatibility and export qualification; a library build does not activate a
runtime or a scheduled sender.

The opt-in standalone composition uses `sqlite_runner` and the person/slot
`Journal`, whose ephemeral history projections feed the same preparation engine.
Prepared payloads can resume without regeneration; attempting atomically reserves
surfaced memory before submission. Uncertainty is never replayed. The original
Markdown runner is retained for existing consumers. See [journal recovery](docs/journal.md).

Portable adapters own the public Newsclip read contract, official-SDK Responses,
private key files, file output and TLS SMTP. The one-shot CLI composes these
without any consumer's source or infrastructure. Offline captured replay and
live read-only preview are distinct commands. The application has no built-in
scheduler, account-management API, login flow or automatic data migration.
Standalone source does not establish publication or live adoption; both retain
their separate compatibility and operational acceptance.
