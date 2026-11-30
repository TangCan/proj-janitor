from __future__ import annotations

import json
import io
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from proj_janitor.cli import main
from proj_janitor.retention import (
    RetentionError,
    apply_retention_plan,
    build_retention_plan,
    format_backup_keep_deletes_warning,
)


def write_manifest(
    directory: Path,
    stamp: str,
    strategy: str,
    artifact: str | None = None,
    created_at: str | None = None,
    encryption: str | None = None,
) -> Path:
    record = {
        "project": "demo",
        "strategy": strategy,
        "archive": str(directory / artifact) if artifact else None,
        "archive_bytes": 0,
        "source_bytes": 0,
        "sha256": "0" * 64 if artifact else None,
        "encryption": encryption,
    }
    path = directory / f"manifest-{stamp}.json"
    document = {"schema_version": 2, "records": [record]}
    if created_at is not None:
        document["created_at"] = created_at
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


class RetentionTests(unittest.TestCase):
    def test_format_backup_keep_deletes_warning(self) -> None:
        self.assertEqual(
            format_backup_keep_deletes_warning(1),
            "warning: backup --keep will permanently delete 1 file; "
            "raise --keep or omit it to retain more",
        )
        self.assertIn("2 files", format_backup_keep_deletes_warning(2))

    def test_plan_keeps_newest_and_only_deletes_manifest_referenced_files(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = root / "demo"
            directory.mkdir()
            directory = directory.resolve()
            old_archive = "demo-20261101-100000.tar.gz"
            old_manifest = write_manifest(directory, "20261101-100000", "archive", old_archive)
            (directory / old_archive).write_bytes(b"old archive")
            git_manifest = write_manifest(directory, "20261101-110000", "git")
            latest_bundle = "demo-20261101-110000-2.bundle"
            latest_manifest = write_manifest(
                directory, "20261101-110000-2", "git_bundle", latest_bundle
            )
            (directory / latest_bundle).write_bytes(b"latest bundle")
            orphan = directory / "orphan.bundle"
            orphan.write_bytes(b"unreferenced")

            plan = build_retention_plan(root, keep=1)

            self.assertEqual(plan.kept_manifests, 1)
            self.assertEqual(
                {item.path for item in plan.files},
                {old_manifest, git_manifest, directory / old_archive},
            )
            self.assertTrue(old_manifest.exists())
            self.assertTrue((directory / old_archive).exists())
            self.assertTrue(latest_manifest.exists())

            result = apply_retention_plan(plan)

            self.assertEqual(result.errors, ())
            self.assertEqual(
                {item.path for item in result.deleted},
                {old_manifest, git_manifest, directory / old_archive},
            )
            self.assertFalse(old_manifest.exists())
            self.assertFalse(git_manifest.exists())
            self.assertFalse((directory / old_archive).exists())
            self.assertTrue(latest_manifest.exists())
            self.assertTrue((directory / latest_bundle).exists())
            self.assertTrue(orphan.exists())

    def test_same_stamp_reused_suffix_keeps_newest_by_created_at(self) -> None:
        # CR-258: same-second names can be reused after pruning, so filename
        # order is not chronological; retention must use created_at.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = root / "demo"
            directory.mkdir()
            directory = directory.resolve()
            paths = {}
            for suffix, created in (
                ("", "2026-11-01T11:00:05+00:00"),
                ("-2", "2026-11-01T11:00:03+00:00"),
                ("-3", "2026-11-01T11:00:04+00:00"),
                ("-4", "2026-11-01T11:00:02+00:00"),
                ("-5", "2026-11-01T11:00:01+00:00"),
            ):
                archive = f"demo-20261101-110000{suffix}.tar.gz"
                (directory / archive).write_bytes(b"x")
                paths[suffix] = write_manifest(
                    directory,
                    f"20261101-110000{suffix}",
                    "archive",
                    archive,
                    created_at=created,
                )

            plan = build_retention_plan(root, keep=3)
            deleted = {item.path for item in plan.files}
            # Newest three by created_at: base (05), -3 (04), -2 (03).
            self.assertNotIn(paths[""], deleted)
            self.assertNotIn(paths["-3"], deleted)
            self.assertNotIn(paths["-2"], deleted)
            self.assertIn(paths["-4"], deleted)
            self.assertIn(paths["-5"], deleted)

    def test_encrypted_artifacts_are_recognized(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = root / "demo"
            directory.mkdir()
            directory = directory.resolve()
            old_archive = "demo-20261101-100000.tar.gz.enc"
            old_manifest = write_manifest(
                directory,
                "20261101-100000",
                "archive",
                old_archive,
                encryption="openssl-aes-256-cbc-pbkdf2",
            )
            (directory / old_archive).write_bytes(b"old encrypted")
            new_archive = "demo-20261101-110000.tar.gz.enc"
            new_manifest = write_manifest(
                directory,
                "20261101-110000",
                "archive",
                new_archive,
                encryption="openssl-aes-256-cbc-pbkdf2",
            )
            (directory / new_archive).write_bytes(b"new encrypted")

            plan = build_retention_plan(root, keep=1)

            self.assertEqual(plan.kept_manifests, 1)
            self.assertEqual(
                {item.path for item in plan.files},
                {old_manifest, directory / old_archive},
            )
            result = apply_retention_plan(plan)
            self.assertEqual(result.errors, ())
            self.assertFalse(old_manifest.exists())
            self.assertFalse((directory / old_archive).exists())
            self.assertTrue(new_manifest.exists())
            self.assertTrue((directory / new_archive).exists())

    def test_prune_cli_previews_by_default_and_requires_explicit_apply(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = root / "demo"
            directory.mkdir()
            old_archive = "demo-20261101-100000.tar.gz"
            old_manifest = write_manifest(directory, "20261101-100000", "archive", old_archive)
            (directory / old_archive).write_bytes(b"old archive")
            latest = write_manifest(directory, "20261102-090000", "git")

            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
                main(["prune", str(root), "--keep", "0"])
            self.assertEqual(error.exception.code, 2)

            stdout = io.StringIO()
            with redirect_stdout(stdout):
                self.assertEqual(main(["prune", str(root), "--keep", "1", "--json"]), 0)
            preview = json.loads(stdout.getvalue())
            self.assertTrue(preview["dry_run"])
            self.assertEqual(len(preview["files"]), 2)
            self.assertTrue(old_manifest.exists())
            self.assertTrue((directory / old_archive).exists())

            with mock.patch("sys.stdin", io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(
                    main(["prune", str(root), "--keep", "1", "--apply"]), 2
                )
            self.assertTrue(old_manifest.exists())

            stdout = io.StringIO()
            stderr = io.StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                self.assertEqual(
                    main(["prune", str(root), "--keep", "1", "--apply", "--yes", "--json"]),
                    0,
                )
            result = json.loads(stdout.getvalue())
            self.assertFalse(result["dry_run"])
            self.assertEqual(len(result["deleted"]), 2)
            self.assertIn(
                "warning: prune --apply will permanently delete 2 files",
                stderr.getvalue(),
            )
            self.assertIn("omit --apply to preview only", stderr.getvalue())
            self.assertFalse(old_manifest.exists())
            self.assertFalse((directory / old_archive).exists())
            self.assertTrue(latest.exists())

    def test_invalid_manifest_refuses_to_plan_any_deletions(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = root / "demo"
            directory.mkdir()
            write_manifest(directory, "20261101-100000", "git")
            (directory / "manifest-20261102-090000.json").write_text("{bad", encoding="utf-8")

            with self.assertRaisesRegex(RetentionError, "cannot read manifest"):
                build_retention_plan(root, keep=1)

    def test_noninteger_manifest_schema_version_refuses_to_plan(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = root / "demo"
            directory.mkdir()
            manifest = write_manifest(directory, "20261101-100000", "git")
            payload = json.loads(manifest.read_text(encoding="utf-8"))
            payload["schema_version"] = 2.0
            manifest.write_text(json.dumps(payload), encoding="utf-8")

            with self.assertRaisesRegex(RetentionError, "unsupported manifest"):
                build_retention_plan(root, keep=1)

    def test_unsafe_artifact_path_refuses_to_plan_deletion(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = root / "demo"
            directory.mkdir()
            manifest = write_manifest(directory, "20261101-100000", "archive", "demo-20261101-100000.tar.gz")
            record = json.loads(manifest.read_text(encoding="utf-8"))
            record["records"][0]["archive"] = str(root / "outside.tar.gz")
            manifest.write_text(json.dumps(record), encoding="utf-8")

            with self.assertRaisesRegex(RetentionError, "unexpected artifact path"):
                build_retention_plan(root, keep=1)

    def test_unknown_manifest_strategy_refuses_to_plan_deletion(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = root / "demo"
            directory.mkdir()
            manifest = write_manifest(directory, "20261101-100000", "future_strategy")
            payload = json.loads(manifest.read_text(encoding="utf-8"))
            payload["records"][0]["strategy"] = []
            manifest.write_text(json.dumps(payload), encoding="utf-8")

            with self.assertRaisesRegex(RetentionError, "unsupported strategy"):
                build_retention_plan(root, keep=1)

    def test_nonportable_project_name_refuses_to_plan_deletion(self) -> None:
        for project in ("CON", "demo\x7f", "CONıN$"):
            with self.subTest(project=project), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                directory = root / "demo"
                directory.mkdir()
                manifest = write_manifest(directory, "20261101-100000", "git")
                payload = json.loads(manifest.read_text(encoding="utf-8"))
                payload["records"][0]["project"] = project
                manifest.write_text(json.dumps(payload), encoding="utf-8")

                with self.assertRaisesRegex(RetentionError, "invalid project"):
                    build_retention_plan(root, keep=1)

    def test_manifest_suffix_outside_rust_u64_range_is_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = root / "demo"
            directory.mkdir()
            invalid = write_manifest(
                directory, "20261101-100000-18446744073709551616", "git"
            )

            plan = build_retention_plan(root, keep=1)

            self.assertEqual(plan.kept_manifests, 0)
            self.assertEqual(plan.files, ())
            self.assertTrue(invalid.exists())

