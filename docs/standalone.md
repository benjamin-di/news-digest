# Standalone configuration and operation

The source application uses Python 3.12+ and installs with `pip install .` or
`uv tool install .` from a sanitized source distribution. Release wheel/source assets and checksums are published on GitHub. Use the
matching immutable container version and digest when choosing a registry image. Run
`news-digest --help` for the available one-shot commands. A clean installation
needs neither private source nor browser/acquisition packages.

## Configuration

Start with [digest.toml](../examples/digest.toml) and
[targets.yaml](../examples/targets.yaml). All relative paths resolve against the
configuration file. Keep it outside version control. Use an owned directory with
mode 0700 and existing private credential files with mode 0600. Do not put inline
keys, passwords, URL credentials, publisher sessions or recipients into examples.
No environment credential discovery occurs. Proxy environment variables and HTTP
redirects are disabled for authenticated API calls. HTTPS is mandatory except
for explicitly configured loopback HTTP, useful with local compatible endpoints.

The Newsclip URL/token pair selects the authenticated person's server-side
routing and grants. Use the user URL provided by the service; the local `person`
is a journal namespace and cannot override server identity or accounts. One
journal namespace/configuration must correspond to one authenticated reader.
The adapter implements the lightweight Newsclip 2.0.1 public `/api` read contract
without importing its acquisition runtime: `session_status`, `search` and `get`.
Newsclip owns FULL verification; a successful public `get` returns an Article
without a separate `access_state` field. Error category, retryability, retry delay
and action survive translation; raw remote error messages are not diagnostics.
No login, save or account-switching API is exposed.

The sibling configuration shape is `[llm] backends = ["openai-responses"]`.
`[[llm.endpoints]]` lists explicit `base_url`, `model` and `api_key_file` entries in
fallback order (at most three). The official OpenAI SDK calls Responses with
strict JSON schemas, `tools=[]`, `tool_choice="none"` and `store=false`. Endpoints
must implement this contract; Chat Completions-only endpoints are unsupported.
See the [official Structured Outputs documentation](https://developers.openai.com/api/docs/guides/structured-outputs).

SDK retries are disabled. Connection/authentication/capacity/server failures may
try the next configured endpoint. A request has one overall deadline across
fallback/repair, a per-request timeout and a shared per-run request budget. One
schema repair is allowed on an answering endpoint, without echoing raw output;
exhausted repair, refusal, incomplete output and other request errors abort.
The editorial engine independently requires exact input ID coverage; missing,
duplicate or invented IDs abort before delivery. Fallback does not guarantee
capacity if an earlier endpoint consumes the overall deadline. Configure request
timeouts below the editorial timeout to leave time for later endpoints.

## Commands and effects

- `doctor --config ...` validates configuration, private credential files, targets
  and readable journal projections. It creates no journal or persistent state.
  It does not contact endpoints or SMTP. `--online` explicitly probes Newsclip's
  doctor API and each configured model with a constrained schema request; this
  can incur model charges, but never sends mail or writes delivery/story memory.
- `preview --config ... --out ...` makes live article/model calls and renders
  uniquely named HTML/Markdown files. It reads a history snapshot without
  consuming local delivery/story memory. A preview is not schedule acceptance.
- `replay --capture ... --out ...` uses only the explicit local capture. It needs
  no config, keys, journal or network. The example is entirely synthetic.
- `run --config ... --slot ... --label AM` opts into SQLite and submits to the
  selected sink once. The first fire seeds discovered URLs without submitting.
  Further fires remember surfaced/filtered URLs and stories; deferred URLs stay
  eligible. Every schedule firing needs a stable person-local slot key.
- `import-history --config ... --copy ...` atomically imports a stopped writer's
  copied archives. Never point it at a running producer. It refuses changed,
  foreign-person or malformed records and imports after new journal execution.
- `backup --config ... --out ...` creates a consistent snapshot at a **new** path.
  Restore with the library's backup API into another new path, then rehearse its
  slot guards before considering a runtime switch. Never raw-copy an open DB.
- `export --config ... --slot ... --out ...` exports only a finalized new archive.
  It never contacts mail/model/article services. Imported source directories for
  every person are protected against overwrite.
- `fail-prepared --config ... --slot ...` terminally discards only an unattempted
  prepared payload. It cannot reset attempting/sent/unknown. An outstanding
  prepared payload otherwise blocks later slots until resumed with its saved
  content. Never reset an uncertain slot or invent a key to force another send.

CLI exit codes: 0 success, 1 failed configuration/execution (bounded diagnostics),
2 argument usage, 3 guarded slot/busy writer, 130 interrupted. A failure after
attempting always requires receipt reconciliation before any retry. The CLI does
not print raw configuration, prompts, remote replies or exception tracebacks.
Embedding applications own their logging and must keep editorial facts private.

## Delivery

`[delivery] kind="file"` writes `<delivery-key>.html` and `.md` to `directory`.
No SMTP configuration or mail credential is needed. Files are durable atomic
replacements; failure partway through leaves the slot conservatively uncertain.
A successful finalized journal export can be retried separately without sending.

For SMTP, set `kind="smtp"` and `[delivery.smtp]` as shown in the example. Choose
`tls="starttls"` (usually port 587) or `tls="implicit"` (usually 465), using your
server's actual port. Certificate/hostname verification is mandatory. STARTTLS
must be advertised and succeed before authentication; there is no downgrade or
plaintext option. Configure ASCII envelope mailbox addresses; MIME headers and
body text can be Unicode. Username/password file are optional together for a
TLS relay that supports unauthenticated submission. The total submission has a
deadline and makes no retry. Partial recipient acceptance, disconnect after DATA
and cancellation remain uncertain, even when the server may have delivered.

`X-News-Digest-Delivery-Key` preserves the journal's exact opaque key. The same
key forms the Message-ID local part for receipt searches. MIME serialization
keeps the key unfolded within SMTP's line limits. A successful DATA acceptance
finalizes the receipt; closing the connection adds no subsequent QUIT failure.
See [journal recovery](journal.md) for intent states, locks and reconciliation.

## Schedule and container

Scheduling is external. Configure cron/systemd to call the one-shot `run`, using
a local-date/label slot key that remains identical for retries of one scheduled
fire. Set the scheduler timezone consistently with `timezone` in TOML. A manual
retry must reuse the original key; do not derive a fresh key from retry time.
Never overlap the old Markdown writer and a SQLite writer for the same reader.
Persistent local state and a stopped-writer migration rehearsal are prerequisites.

The [Compose example](../compose.yaml) builds local source. You can also replace
`build: .` with your accepted `ghcr.io/benjamin-di/news-digest:VERSION@sha256:DIGEST`
reference from that release. The build uses pinned Python/uv base digests and
the locked dependency set. Copy the example TOML/targets into `config/`, edit the
TOML paths to `/state/journal.sqlite`, `/output`, `/config/targets.yaml` and
`/config/secrets/...`, then create the private credential files separately.

```sh
mkdir -p config/secrets state output
chmod 700 config config/secrets state output
# Copy/edit the two synthetic configuration files, then supply private key files.
# Run the container as the owner of these directories and credential files.
export DIGEST_UID=$(id -u) DIGEST_GID=$(id -g)
docker compose build digest
docker compose run --rm digest doctor --config /config/digest.toml
docker compose run --rm digest replay --capture /app/examples/replay.json --out /output/replay
```

Config mounts are read-only, state/output are persistent writable binds, no
application ports are published, and the process has no browser or host socket.
The default command is the offline doctor. To preview or run, explicitly choose
that command and slot. A Compose configuration/build is not evidence of real
endpoint compatibility, natural scheduled acceptance or migration completeness.
