"""Add Telegram document IDs to an existing forwarder state database."""

import argparse
import os
import sqlite3
from contextlib import closing
from pathlib import Path


def migrate(
    database: Path,
    *,
    backup: Path | None = None,
    documents: tuple[tuple[int, int, int], ...] = (),
) -> None:
    uri = database.resolve().as_uri()
    with closing(sqlite3.connect(uri + "?mode=rw", uri=True)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        columns = {row[1] for row in connection.execute("PRAGMA table_info(forwarding_jobs)")}
        if not columns:
            raise ValueError("The database does not contain forwarding_jobs.")

        if backup is not None:
            os.close(os.open(backup, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            with (
                closing(sqlite3.connect(uri + "?mode=ro", uri=True)) as source,
                closing(sqlite3.connect(backup)) as destination,
            ):
                source.backup(destination)

        if "document_id" not in columns:
            connection.execute("ALTER TABLE forwarding_jobs ADD COLUMN document_id INTEGER")
        if {"target_chat_id", "source_message_at"} <= columns:
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS forwarding_jobs_document_idx
                ON forwarding_jobs(source_id, target_chat_id, source_message_at, document_id)
                WHERE status = 'forwarded'
                """
            )
        for source_id, message_id, document_id in documents:
            result = connection.execute(
                """
                UPDATE forwarding_jobs SET document_id = ?
                WHERE source_id = ? AND message_id = ? AND status = 'forwarded'
                  AND (document_id IS NULL OR document_id = ?)
                """,
                (document_id, source_id, message_id, document_id),
            )
            if result.rowcount != 1:
                raise ValueError(f"Missing forwarded job or conflicting document ID for {message_id}.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path, help="Existing forwarder SQLite database")
    parser.add_argument("--backup", type=Path, help="Path for a new pre-migration SQLite backup")
    parser.add_argument(
        "--document", nargs=3, type=int, action="append", default=[],
        metavar=("SOURCE_ID", "MESSAGE_ID", "DOCUMENT_ID"),
        help="Backfill a forwarded job using a document ID verified against Telegram metadata",
    )
    args = parser.parse_args()
    try:
        migrate(args.database, backup=args.backup, documents=tuple(map(tuple, args.document)))
    except (OSError, sqlite3.Error, ValueError) as exc:
        parser.exit(1, f"Migration failed: {exc}\n")
    print(f"Document ID schema verified. Verified backfills supplied: {len(args.document)}.")


if __name__ == "__main__":
    main()
