# Opt-in SQLite journal and recovery rehearsal

Markdown consumers retain their existing writer. `news_digest.sqlite_runner`
is a separate opt-in runner; importing the library does not migrate state or
change any scheduled task. Rehearse with synthetic records or a stopped writer's
**copy** before considering adoption. Keep the original archives unchanged.

Use one local database for person-keyed records. The database directory must be
owned by the caller with mode 0700; files use 0600. Use a local filesystem with
SQLite locks, `flock` and `fsync`. Network filesystems are unsupported. Independent
people have independent writer locks; one person's lock spans preparation and
submission, without holding a database transaction across network calls.

```python
from pathlib import Path
from news_digest.journal import Journal

journal = Journal(Path("scratch/state/journal.sqlite"))
with journal.writer("example-reader"):
    journal.import_markdown("example-reader", Path("scratch/history-copy"), timezone_name="UTC")
with journal.history("example-reader") as history:
    # Read-only ephemeral projection for engine.prepare(..., history_dir=history).
    # Preparation may fetch articles/use a model, but consumes no history.
    pass
journal.backup(Path("scratch/backup/journal.sqlite"))
# Restore by backing up the snapshot into another NEW path, never overwriting.
Journal(Path("scratch/backup/journal.sqlite")).backup(Path("scratch/restored/journal.sqlite"))
```

Imports are atomic and repeatable for identical records. Every source document,
including multiple archives for one historical slot, remains in history. Changes,
foreign people, unsupported delivery states and malformed filenames fail closed.
Reconcile such records explicitly on a separate copy. The importer derives local
day/label from filename timestamps and the configured timezone; it retains URL
sets, story gists and raw documents unchanged. Legacy attempting/possibly-sent
records, and emitted nonseed records without delivery state, guard their slots as
unknown. Imports must precede new journal execution for that person. They are not
an online synchronization mechanism.

`sqlite_runner.run_once` accepts the same editorial ports as the Markdown runner,
plus `journal`, `person` and an explicit stable `slot_key`. A prepared payload is
persisted before delivery intent. It can resume without another article/model
call, with its original payload and label. It is not yet surfaced story history. A person must resume or explicitly fail
an outstanding prepared payload before starting any later slot.
The attempting transition commits the slot, correlation key and surfaced
URL/story reservation **before** calling the sink. Sent finalizes a receipt;
unknown preserves an uncertain result. Process death or a failed final write can
leave attempting: it also prohibits automatic replay. Failed is only a terminal
pre-effect prepared-to-failed transition. Finalized seed/no-mail fires use journal
state sent to mean completed, with `delivery: null` and no sink call.

After uncertainty, inspect the saved delivery key and the transport receipt using
that transport's own administration. Never reset the slot or blindly resend it.
The journal offers no reset transition. Continue only with a distinct legitimate
schedule slot after reconciliation; changing a key cannot bypass a recorded
local day/label. Back up before any manual, separately reviewed correction.

`journal.export(person, slot_key, directory)` renders only finalized new runs from
the saved document. Retrying export never calls a sink or model. All people’s original import
directories and the journal directory are prohibited destinations. History
projections are ephemeral; editing one cannot change the database. Reads of a
missing journal create no persistent state. Use `backup()` for a consistent live
snapshot; copying an open SQLite file is unsupported. Backup refuses existing
paths and checks the copied database's integrity. Verify restored slot guards and
history parity on a scratch path before a separately planned runtime switch.

`tests/test_journal.py` rehearses process death, overlapping writers, cancellation,
finalization failure, prepared resume, legacy uncertainty, import rollback,
person isolation, editorial parity, deferred eligibility, read-only snapshots and
backup/restore entirely offline. These synthetic checks do not establish live
history completeness, stop a running writer or authorize a migration.
