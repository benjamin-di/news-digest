"""Opt-in person/slot SQLite journal. No automatic legacy or live migration."""

from __future__ import annotations

import fcntl
import os
import re
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

import frontmatter

from . import archive
from .engine import PreparedDigest
from .fs import atomic_write_text
from .runner import _COMPONENT, SlotAlreadyAttempted, WriterBusy, delivery_key_for

_APPLICATION_ID = 0x4E444731
_SCHEMA = """BEGIN IMMEDIATE;
CREATE TABLE runs (
    person TEXT NOT NULL, slot_key TEXT NOT NULL, day TEXT NOT NULL,
    label TEXT NOT NULL, filename TEXT NOT NULL, document TEXT NOT NULL,
    subject TEXT, html TEXT NOT NULL, markdown TEXT NOT NULL,
    delivery_key TEXT, state TEXT NOT NULL CHECK
        (state IN ('prepared','attempting','sent','unknown','failed')),
    origin TEXT NOT NULL CHECK (origin IN ('run','import')),
    PRIMARY KEY(person, slot_key), UNIQUE(person, filename)
);
CREATE TABLE history (
    person TEXT NOT NULL, filename TEXT NOT NULL, document TEXT NOT NULL,
    PRIMARY KEY(person, filename)
);
CREATE TABLE imports (
    person TEXT NOT NULL, directory TEXT NOT NULL,
    PRIMARY KEY(person, directory)
);
PRAGMA application_id = 1313097521;
PRAGMA user_version = 1;
COMMIT;
"""


def _filename(name: str) -> str:
    match = re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{6}Z-([a-zA-Z0-9][a-zA-Z0-9_-]{0,79})\.md", name)
    if match is None or archive.filename_ts(Path(name)) is None:
        raise ValueError("archive filename requires reconciliation")
    return match[1]


def _sync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _private(path: Path) -> None:
    if path.is_symlink() or path.stat().st_uid != os.geteuid() or path.stat().st_mode & 0o077:
        raise ValueError("journal paths must be owned by the caller and private (0700/0600)")


def _person(person: str) -> None:
    if not _COMPONENT.fullmatch(person):
        raise ValueError("person must be a safe, nonempty identifier")


@dataclass(frozen=True)
class Run:
    person: str
    slot_key: str
    state: str
    day: str
    label: str
    filename: str
    delivery_key: str | None
    digest: PreparedDigest
    origin: str


class Journal:
    """One local database; independent person writer locks span preparation/effects.

    Construction and history reads create no persistent state. Writers initialize
    a new database explicitly under the writer lock. Keep it on a local filesystem
    supporting SQLite locking, flock and fsync; copying a live .sqlite file is not
    a backup. Use backup() instead.
    """

    def __init__(self, path: Path):
        if path.is_symlink():
            raise ValueError("journal must not be a symlink")
        self.path = path.resolve()
        self._writers: set[str] = set()

    @contextmanager
    def _lock(self, name: str, *, blocking: bool = False):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _private(self.path.parent)
        lock = self.path.with_name(self.path.name + "." + name + ".lock")
        descriptor = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "a") as stream:
            _private(lock)
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
            except BlockingIOError:
                raise WriterBusy("person writer is busy") from None
            try:
                yield
            finally:
                fcntl.flock(stream, fcntl.LOCK_UN)

    def _validate(self, db) -> None:
        if (
            db.execute("PRAGMA application_id").fetchone()[0] != _APPLICATION_ID
            or db.execute("PRAGMA user_version").fetchone()[0] != 1
        ):
            raise ValueError("unsupported or uninitialized journal")

    def _initialize(self):
        with self._lock("schema", blocking=True):
            created = False
            try:
                descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
            except FileExistsError:
                pass
            else:
                os.close(descriptor)
                created = True
            _private(self.path)
            with closing(sqlite3.connect(self.path, timeout=5)) as db:
                db.execute("PRAGMA synchronous=FULL")
                if created:
                    db.executescript(_SCHEMA)
                self._validate(db)
            if created:
                _sync_directory(self.path.parent)

    @contextmanager
    def _db(self, *, write=False):
        _private(self.path)
        with closing(
            sqlite3.connect(
                self.path.as_uri() + "?mode=" + ("rw" if write else "ro"), uri=True, timeout=5
            )
        ) as db:
            db.row_factory = sqlite3.Row
            self._validate(db)
            if write:
                db.execute("PRAGMA synchronous=FULL")
            with db:
                yield db

    @contextmanager
    def writer(self, person: str):
        _person(person)
        with self._lock("writer-" + person):
            self._initialize()
            self._writers.add(person)
            try:
                yield
            finally:
                self._writers.remove(person)

    def _require_writer(self, person: str):
        if person not in self._writers:
            raise RuntimeError("journal mutation requires the person's writer lock")

    def get(self, person: str, slot_key: str) -> Run | None:
        _person(person)
        if not self.path.exists():
            return None
        with self._db() as db:
            row = db.execute(
                "SELECT * FROM runs WHERE person=? AND slot_key=?", (person, slot_key)
            ).fetchone()
        if row is None:
            return None
        post = frontmatter.loads(row["document"])
        return Run(
            person,
            slot_key,
            row["state"],
            row["day"],
            row["label"],
            row["filename"],
            row["delivery_key"],
            PreparedDigest(row["subject"], row["html"], row["markdown"], post.metadata),
            row["origin"],
        )

    def check_slot(self, person: str, slot_key: str, day: str, label: str):
        self._require_writer(person)
        with self._db() as db:
            pending = db.execute(
                "SELECT 1 FROM runs WHERE person=? AND state='prepared' AND slot_key<>?",
                (person, slot_key),
            ).fetchone()
            if pending:
                raise SlotAlreadyAttempted("resume or fail the outstanding prepared slot first")
            other = db.execute(
                "SELECT 1 FROM runs WHERE person=? AND day=? AND label=? AND slot_key<>?",
                (person, day, label, slot_key),
            ).fetchone()
        if other:
            raise SlotAlreadyAttempted("another key already owns this scheduled slot")

    def stage(
        self,
        person: str,
        slot_key: str,
        digest: PreparedDigest,
        *,
        now: datetime,
        label: str,
        timezone_name: str = "UTC",
    ) -> Run:
        self._require_writer(person)
        if (
            not slot_key
            or len(slot_key) > 200
            or not _COMPONENT.fullmatch(label)
            or now.tzinfo is None
        ):
            raise ValueError("invalid slot, label or run clock")
        day = now.astimezone(ZoneInfo(timezone_name)).date().isoformat()
        self.check_slot(person, slot_key, day, label)
        filename = archive.filename_for(now, label)
        metadata = dict(
            digest.metadata,
            person=person,
            slot_key=slot_key,
            delivery_key=delivery_key_for(person, slot_key),
            delivery=None,
        )
        document = frontmatter.dumps(frontmatter.Post(digest.markdown, **metadata))
        with self._db(write=True) as db:
            if db.execute(
                "SELECT 1 FROM history WHERE person=? AND filename=?", (person, filename)
            ).fetchone():
                raise ValueError("archive timestamp/label already exists")
            db.execute(
                "INSERT INTO runs VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    person,
                    slot_key,
                    day,
                    label,
                    filename,
                    document,
                    digest.subject,
                    digest.html,
                    digest.markdown,
                    metadata["delivery_key"],
                    "prepared",
                    "run",
                ),
            )
        return self.get(person, slot_key)

    def transition(self, person: str, slot_key: str, state: str, *, mail_id: str | None = None):
        """No reset/replay transition exists for attempted or uncertain effects."""
        self._require_writer(person)
        allowed = {
            "attempting": {"prepared"},
            "sent": {"prepared", "attempting"},
            "unknown": {"attempting"},
            "failed": {"prepared"},
        }
        current = self.get(person, slot_key)
        if (
            current is None
            or current.origin != "run"
            or current.state not in allowed.get(state, set())
        ):
            raise ValueError("invalid journal state transition")
        if state == "sent" and current.state == "prepared" and current.digest.subject:
            raise ValueError("delivery intent must precede submission")
        metadata = dict(current.digest.metadata)
        metadata["delivery"] = (
            {"unknown": "possibly_sent"}.get(state, state) if current.digest.subject else None
        )
        if state == "sent":
            metadata["mail_id"] = mail_id
        document = frontmatter.dumps(frontmatter.Post(current.digest.markdown, **metadata))
        with self._db(write=True) as db:
            updated = db.execute(
                "UPDATE runs SET state=?,document=? WHERE person=? AND slot_key=? AND state=?",
                (state, document, person, slot_key, current.state),
            )
            if updated.rowcount != 1:
                raise ValueError("journal state changed concurrently")
            if state != "failed":
                db.execute(
                    "INSERT INTO history VALUES(?,?,?) ON CONFLICT(person,filename) "
                    "DO UPDATE SET document=excluded.document",
                    (person, current.filename, document),
                )

    @contextmanager
    def history(self, person: str):
        """Ephemeral read-only projection for the unchanged editorial engine."""
        _person(person)
        rows = []
        if self.path.exists():
            with self._db() as db:
                rows = db.execute(
                    "SELECT filename,document FROM history WHERE person=?", (person,)
                ).fetchall()
        with TemporaryDirectory(prefix="news-digest-history-") as temporary:
            directory = Path(temporary)
            for row in rows:
                _filename(row["filename"])
                (directory / row["filename"]).write_text(row["document"], encoding="utf-8")
            yield directory

    def export(self, person: str, slot_key: str, directory: Path) -> Path:
        """Export a finalized new run; safe to retry without submitting delivery."""
        current = self.get(person, slot_key)
        if current is None or current.origin != "run" or current.state != "sent":
            raise ValueError("only finalized journal runs may be exported")
        with self._db() as db:
            sources = {row[0] for row in db.execute("SELECT directory FROM imports")}
            document = db.execute(
                "SELECT document FROM runs WHERE person=? AND slot_key=?", (person, slot_key)
            ).fetchone()[0]
        if str(directory.resolve()) in sources or directory.resolve() == self.path.parent:
            raise ValueError("export must be separate from journal and original import directories")
        _filename(current.filename)
        target = directory / current.filename
        atomic_write_text(target, document)
        return target

    def import_markdown(self, person: str, source_copy: Path, *, timezone_name: str = "UTC") -> int:
        """Import a stopped writer's copy atomically; never edit or move originals.

        Repeated identical imports are safe. Changed records, malformed filenames,
        foreign-person records and imports after journal execution fail closed.
        Every legacy document is retained, including multiple records per slot.
        """
        self._require_writer(person)
        if not source_copy.is_dir() or source_copy.is_symlink():
            raise ValueError("history import requires a directory copy")
        rows = []
        for path in sorted(source_copy.glob("*.md")):
            label = _filename(path.name)
            stamp = archive.filename_ts(path)
            if path.is_symlink() or not path.is_file() or stamp is None:
                raise ValueError("legacy filename requires reconciliation before import")
            document = path.read_text(encoding="utf-8")
            post = frontmatter.loads(document)
            if post.metadata.get("person", person) != person:
                raise ValueError("legacy archive belongs to another person")
            state = post.metadata.get("delivery")
            if state not in (None, "sent", "attempting", "possibly_sent"):
                raise ValueError("unsupported legacy delivery state")
            uncertain = state in ("attempting", "possibly_sent") or (
                state is None
                and post.metadata.get("emitted_urls")
                and not post.metadata.get("seed")
            )
            day = stamp.astimezone(ZoneInfo(timezone_name)).date().isoformat()
            slot = post.metadata.get("slot_key") or day + "-" + label
            if not isinstance(slot, str) or not slot or len(slot) > 200:
                raise ValueError("invalid historical slot key")
            rows.append(
                (
                    path.name,
                    document,
                    day,
                    label,
                    slot,
                    "unknown" if uncertain else "sent",
                    post.metadata.get("delivery_key"),
                )
            )
        inserted = 0
        with self._db(write=True) as db:
            if db.execute(
                "SELECT 1 FROM runs WHERE person=? AND origin='run'", (person,)
            ).fetchone():
                raise ValueError("history import must precede journal execution")
            for filename, document, day, label, slot, state, key in rows:
                existing = db.execute(
                    "SELECT document FROM history WHERE person=? AND filename=?", (person, filename)
                ).fetchone()
                if existing:
                    if existing[0] != document:
                        raise ValueError("legacy archive changed since import")
                    continue
                db.execute("INSERT INTO history VALUES(?,?,?)", (person, filename, document))
                prior = db.execute(
                    "SELECT state,day,label FROM runs WHERE person=? AND slot_key=?", (person, slot)
                ).fetchone()
                if prior:
                    if prior["day"] != day or prior["label"] != label:
                        raise ValueError("historical slot key spans different scheduled slots")
                    if state == "unknown":
                        db.execute(
                            "UPDATE runs SET state='unknown' WHERE person=? AND slot_key=?",
                            (person, slot),
                        )
                else:
                    db.execute(
                        "INSERT INTO runs VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            person,
                            slot,
                            day,
                            label,
                            filename,
                            document,
                            None,
                            "",
                            "",
                            key,
                            state,
                            "import",
                        ),
                    )
                inserted += 1
            db.execute(
                "INSERT OR IGNORE INTO imports VALUES(?,?)", (person, str(source_copy.resolve()))
            )
        return inserted

    def backup(self, destination: Path) -> None:
        """Consistent online snapshot to a new private file. Restore to a new path likewise."""
        destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _private(destination.parent)
        descriptor = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        os.close(descriptor)
        try:
            with self._db() as source, closing(sqlite3.connect(destination)) as target:
                source.backup(target)
                self._validate(target)
                if target.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise ValueError("backup integrity check failed")
            _sync_directory(destination.parent)
        except BaseException:
            destination.unlink()
            raise
