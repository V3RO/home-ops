#!/usr/bin/env python3
"""Offline synthetic checks for migrate.py. Creates only disposable podman containers."""

from __future__ import annotations

import tempfile
from pathlib import Path

import migrate


def expect_failure(label, func) -> None:
    try:
        func()
    except migrate.MigrationError:
        print(f"PASS {label}")
        return
    raise AssertionError(f"{label} did not fail")


def main() -> int:
    cid = None
    try:
        cid = migrate.start_disposable_postgres()
        prefix = ["podman", "exec", "-i", "--user", "postgres", cid]
        migrate.run(prefix + ["createuser", "testapp"], "create test role")
        migrate.run(prefix + ["createdb", "-O", "testapp", "testdb"], "create test database")
        migrate.psql(
            prefix,
            "testdb",
            r"""SET ROLE testapp;
CREATE TABLE public."Weird Table"(id serial primary key, "select" text);
INSERT INTO public."Weird Table"("select") VALUES (NULL),('duplicate'),('duplicate');
CREATE VIEW public."Odd View" AS SELECT * FROM public."Weird Table";
CREATE FUNCTION public.plpgsql_probe() RETURNS integer LANGUAGE plpgsql AS $$ BEGIN RETURN 1; END $$;""",
            "create synthetic fixture",
        )

        with tempfile.TemporaryDirectory(prefix="migrate-test-") as temporary:
            root = Path(temporary)
            exported = migrate.capture_snapshot(prefix, "testdb", root / "testdb")
            if "Weird Table" not in exported["tables"]:
                raise AssertionError("quoted table missing from fingerprint")
            print("PASS snapshot export and quoted/NULL/duplicate fixture fingerprint")

            migrate.run(prefix + ["createdb", "-O", "testapp", "restored"], "create restore database")
            migrate.restore_archive(prefix, root / "testdb.dump", "restored", "testapp")
            restored = migrate.capture_snapshot(prefix, "restored")
            if not migrate.fingerprints_equal(restored, exported):
                raise AssertionError("restored fingerprint differs")
            print("PASS restore fingerprint equality")

            migrate.psql(prefix, "testdb", "UPDATE public.\"Weird Table\" SET \"select\"='changed' WHERE id=2", "change row")
            changed = migrate.capture_snapshot(prefix, "testdb")
            if migrate.fingerprints_equal(changed, exported):
                raise AssertionError("same-count row change was not detected")
            print("PASS same-count row change detection")

            migrate.psql(prefix, "testdb", "SELECT nextval('\"Weird Table_id_seq\"')", "advance sequence")
            drifted = migrate.capture_snapshot(prefix, "testdb")
            if drifted["sequences"] == changed["sequences"]:
                raise AssertionError("sequence drift was not detected")
            print("PASS sequence drift detection")

            system_id = migrate.psql(prefix, "restored", "SELECT system_identifier::text FROM pg_control_system()", "read synthetic system id")
            expect_failure(
                "nonempty restore target rejection",
                lambda: migrate.target_empty(prefix, "restored", "testapp", system_id),
            )

            archive = root / "testdb.dump"
            archive.write_bytes(archive.read_bytes() + b"tamper")
            manifest = {"databases": {"testdb": {"archive": "testdb.dump", "schema": "testdb.schema.sql", "fingerprint": exported}}}
            expect_failure(
                "tampered archive rejection",
                lambda: migrate.verify_archives(root, manifest),
            )

        print("PASS all offline synthetic checks")
        return 0
    finally:
        if cid:
            migrate.stop_disposable_postgres(cid)


if __name__ == "__main__":
    raise SystemExit(main())
