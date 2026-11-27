# Contributing

Use synthetic issuer names, example domains and redacted diagnostics when
reporting a bug. Never attach tokens, mail recipients, private article captures
or journal databases to an issue.

## How changes land

This repository is a release mirror. Changes are reviewed and maintained
separately, then exported as complete releases. Pull requests are reimplemented
in the maintained source and credited in release notes; they are not merged into
this mirror because the next export would replace them.

Run `make check` for offline source, recovery, TLS and installed-package tests.
With Docker available, `make check-container` additionally builds the source and
runs offline doctor/replay with networking disabled and a readonly root. Keep all
model, publisher and mail effects behind synthetic test boundaries. Editorial
changes need captured-input parity; delivery changes need interruption and
uncertain-outcome coverage. Public fixtures must be fictional.
