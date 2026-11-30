from __future__ import annotations

import io
import json
import os
import re
import shutil
import tarfile
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from proj_janitor import __version__
from proj_janitor import backup as backup_module
from proj_janitor.cleaner import build_cleanup_plan
from proj_janitor.cli import build_parser, main
from tests.support import GIT_AVAILABLE, git, make_pushed_repo


def make_project(root: Path) -> Path:
    project = root / "app"
    project.mkdir()
    (project / "pyproject.toml").write_text("", encoding="utf-8")
    (project / "node_modules" / "pkg").mkdir(parents=True)
    (project / "node_modules" / "pkg" / "index.js").write_text(
        "x" * 8,
        encoding="utf-8",
    )
    (project / "main.py").write_text("print('hi')\n", encoding="utf-8")
    return project


def run_cli(*argv: str) -> tuple[int, str, str]:
    stdout = io.StringIO()
    stderr = io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        code = main(list(argv))
    return code, stdout.getvalue(), stderr.getvalue()


def write_git_manifest(
    root: Path, project: Path, remote: object, commit: str
) -> Path:
    record = {
        "project": project.name,
        "source": str(project),
        "archive": None,
        "archive_bytes": 0,
        "source_bytes": 1,
        "sha256": None,
        "strategy": "git",
        "remote": "origin",
        "remote_url": str(remote),
        "branch": "main",
        "commit": commit,
        "upstream": "origin/main",
        "verified": "local-ref",
        "fallback_reason": None,
    }
    path = root / "manifest.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "created_at": "2026-11-04T00:00:00+00:00",
                "tool": "proj-janitor",
                "version": "0.1.0",
                "include_artifacts": False,
                "always_archive": False,
                "records": [record],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return path


class Tty(io.StringIO):
    def isatty(self) -> bool:
        return True


class CliTests(unittest.TestCase):
    def test_help_and_version(self) -> None:
        for argv, expected in (
            (["--help"], "usage: projjan"),
            (["--version"], f"projjan {__version__}"),
        ):
            stdout = io.StringIO()
            stderr = io.StringIO()
            with (
                redirect_stdout(stdout),
                redirect_stderr(stderr),
                self.assertRaises(SystemExit) as raised,
            ):
                build_parser().parse_args(argv)

            self.assertEqual(raised.exception.code, 0)
            self.assertIn(expected, stdout.getvalue())
            self.assertEqual(stderr.getvalue(), "")

    def test_backup_help_describes_options(self) -> None:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            redirect_stdout(stdout),
            redirect_stderr(stderr),
            self.assertRaises(SystemExit) as raised,
        ):
            build_parser().parse_args(["backup", "--help"])

        self.assertEqual(raised.exception.code, 0)
        help_text = stdout.getvalue()
        self.assertIn("backup root directory", help_text)
        self.assertIn("print per-project and archive packing progress", help_text)
        self.assertIn("encrypt archive/bundle payloads", help_text)
        self.assertIn("unmarked root directory", help_text)
        self.assertEqual(stderr.getvalue(), "")

    def test_package_version_matches_pyproject(self) -> None:
        from pathlib import Path

        try:
            import tomllib as toml_mod
        except ModuleNotFoundError:  # Python 3.10
            import tomli as toml_mod  # type: ignore[no-redef]

        manifest = toml_mod.loads(
            Path(__file__).resolve().parents[1].joinpath("pyproject.toml").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(__version__, manifest["project"]["version"])

    def test_verify_archive_manifest_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            backup_dest = root / "backups"
            code, _, err = run_cli(
                "backup",
                str(project),
                "--backup-dest",
                str(backup_dest),
                "--always-archive",
            )
            self.assertEqual(code, 0, err)
            manifest = next((backup_dest / "app").glob("manifest-*.json"))

            code, out, err = run_cli("verify", str(manifest), "--json")

            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)["projects"][0]["status"], "verified")
            self.assertTrue(project.exists())

    def test_scan_progress_reports_per_project(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("alpha", "beta"):
                project = root / name
                project.mkdir()
                (project / "pyproject.toml").write_text("", encoding="utf-8")
                (project / "main.py").write_text("print(1)\n", encoding="utf-8")

            code, out, err = run_cli("scan", str(root), "--progress")
            self.assertEqual(code, 0, out + err)
            self.assertIn("progress: scanning 2 project(s)", err)
            self.assertIn("progress: scanning 1/2:", err)
            self.assertIn("progress: scanning 2/2:", err)
            self.assertRegex(err, r"progress: done, scanned 2 \(\d+s\)")

            cfg = root / ".proj-janitor.toml"
            cfg.write_text("[scan]\nprogress = true\n", encoding="utf-8")
            code, out, err = run_cli("scan", str(root), "--config", str(cfg))
            self.assertEqual(code, 0, out + err)
            self.assertIn("progress: scanning 2 project(s)", err)
            code, out, err = run_cli(
                "scan", str(root), "--config", str(cfg), "--no-progress"
            )
            self.assertEqual(code, 0, out + err)
            self.assertNotIn("progress:", err)

    def test_scan_json_and_text_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = make_project(Path(tmp))

            code, out, _ = run_cli("scan", tmp, str(project), "--json")

            self.assertEqual(code, 0)
            payload = json.loads(out)
            self.assertEqual(len(payload), 1)
            record = payload[0]
            self.assertEqual(
                set(record),
                {"name", "path", "size_bytes", "last_modified", "markers", "git"},
            )
            self.assertEqual(record["name"], "app")
            self.assertEqual(record["path"], str(project.resolve()))
            self.assertGreater(record["size_bytes"], 0)
            self.assertIsInstance(record["last_modified"], str)
            self.assertEqual(record["markers"], ["pyproject.toml"])
            self.assertIsNone(record["git"])

            (project / ".git").mkdir()
            code, out, err = run_cli("scan", str(project), "--json")

            self.assertEqual(code, 0, err)
            git_record = json.loads(out)[0]
            self.assertEqual(git_record["markers"], [".git", "pyproject.toml"])
            self.assertIsNone(git_record["git"]["branch"])
            self.assertIsNone(git_record["git"]["dirty"])
            self.assertIn("detail", git_record["git"])
            self.assertIn("git ", git_record["git"]["detail"])
            self.assertIn("warning: app: git state unknown", err)

            code, out, err = run_cli("scan", tmp, str(project))

            self.assertEqual(code, 0, err)
            for column in ("PROJECT", "SIZE", "BRANCH", "STATE", "MARKERS", "MODIFIED"):
                self.assertIn(column, out)
            self.assertIn("app", out)
            self.assertIn("warning: app: git state unknown", err)
            self.assertIn("unknown", out)

    def test_backup_include_unmarked_treats_parent_as_project(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parent = root / "twinvm"
            child = parent / "gr-cvm"
            child.mkdir(parents=True)
            (child / "Cargo.toml").write_text("[package]\nname='x'\n", encoding="utf-8")
            (child / "src").mkdir()
            (child / "src" / "main.rs").write_text("fn main() {}\n", encoding="utf-8")
            dest = root / "backups"

            code, out, err = run_cli(
                "backup",
                str(parent),
                "--backup-dest",
                str(dest),
                "--dry-run",
            )
            self.assertEqual(code, 0, err)
            self.assertIn("gr-cvm", out)
            self.assertNotIn("/twinvm/", out.replace(str(dest), ""))
            self.assertIn(
                "warning: twinvm has no project markers; discovered 1 marked child project",
                err,
            )
            self.assertIn("Pass --include-unmarked", err)

            code, out, err = run_cli(
                "backup",
                str(parent),
                "--backup-dest",
                str(dest),
                "--include-unmarked",
                "--always-archive",
                "--dry-run",
            )
            self.assertEqual(code, 0, err)
            self.assertIn("twinvm", out)
            self.assertIn("[archive]", out)
            self.assertNotIn("has no project markers", err)
            self.assertIn(
                "warning: --include-unmarked treats unmarked ROOT directories as projects",
                err,
            )

            code, out, err = run_cli("scan", str(parent), "--json")
            self.assertEqual(code, 0, err)
            self.assertIn(
                "warning: twinvm has no project markers; discovered 1 marked child project",
                err,
            )
            self.assertNotIn(
                "--include-unmarked treats unmarked ROOT directories as projects",
                err,
            )
            payload = json.loads(out)
            self.assertEqual(len(payload), 1)
            self.assertEqual(payload[0]["name"], "gr-cvm")

            code, out, err = run_cli(
                "scan",
                str(parent),
                "--include-unmarked",
                "--json",
            )
            self.assertEqual(code, 0, err)
            self.assertNotIn("has no project markers", err)
            self.assertIn(
                "warning: --include-unmarked treats unmarked ROOT directories as projects",
                err,
            )
            payload = json.loads(out)
            self.assertEqual(len(payload), 1)
            self.assertEqual(payload[0]["name"], "twinvm")

    def test_backup_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            make_project(Path(tmp))
            dest = Path(tmp) / "backups"

            code, out, _ = run_cli(
                "backup",
                tmp,
                "--backup-dest",
                str(dest),
                "--dry-run",
            )

            self.assertEqual(code, 0)
            self.assertIn("Dry run", out)
            self.assertFalse(dest.exists())

    def test_backup_deduplicates_overlapping_roots(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            backup_dest = root / "backups"

            code, out, err = run_cli(
                "backup",
                str(root),
                str(project),
                "--backup-dest",
                str(backup_dest),
                "--always-archive",
            )

            self.assertEqual(code, 0, err)
            self.assertIn("Backed up 1 project(s).", out)
            self.assertEqual(len(list((backup_dest / "app").glob("manifest-*.json"))), 1)

    def test_backup_keep_yes_retains_only_latest_manifests(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            backup_dest = root / "backups"

            for _ in range(3):
                code, out, err = run_cli(
                    "backup", str(project), "--backup-dest", str(backup_dest)
                )
                self.assertEqual(code, 0, err)
            self.assertEqual(
                len(list((backup_dest / "app").glob("manifest-*.json"))), 3
            )

            code, out, err = run_cli(
                "backup",
                str(project),
                "--backup-dest",
                str(backup_dest),
                "--keep",
                "2",
                "--yes",
            )
            self.assertEqual(code, 0, err)
            self.assertIn("Deleted ", out)
            self.assertIn(
                "warning: backup --keep will permanently delete",
                err,
            )
            self.assertIn("raise --keep or omit it to retain more", err)
            self.assertEqual(
                len(list((backup_dest / "app").glob("manifest-*.json"))), 2
            )

    def test_backup_keep_without_yes_skips_retention_noninteractively(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            backup_dest = root / "backups"

            for _ in range(3):
                code, out, err = run_cli(
                    "backup", str(project), "--backup-dest", str(backup_dest)
                )
                self.assertEqual(code, 0, err)

            with mock.patch("sys.stdin", io.StringIO()):
                code, out, err = run_cli(
                    "backup",
                    str(project),
                    "--backup-dest",
                    str(backup_dest),
                    "--keep",
                    "2",
                )
            self.assertEqual(code, 0, err)
            self.assertIn("Non-interactive; skipping retention", out)
            self.assertNotIn("will permanently delete", err)
            self.assertEqual(
                len(list((backup_dest / "app").glob("manifest-*.json"))), 4
            )

    def test_backup_rejects_destination_inside_project(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = make_project(Path(tmp))
            backup_dest = project / "backups"

            code, out, err = run_cli(
                "backup", str(project), "--backup-dest", str(backup_dest)
            )

            self.assertEqual(code, 1)
            self.assertEqual(out, "")
            self.assertIn("backup destination is inside project", err)
            self.assertNotIn("Traceback", err)
            self.assertFalse(backup_dest.exists())

    def test_backup_uses_backup_dest_environment_variable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            backup_dest = root / "env-backups"

            with mock.patch.dict(
                "os.environ", {"BACKUP_DEST": str(backup_dest)}
            ):
                code, out, err = run_cli("backup", str(project))

            self.assertEqual(code, 0)
            self.assertEqual(err, "")
            self.assertTrue(list((backup_dest / "app").glob("manifest-*.json")))

    def test_backup_dest_option_overrides_environment_variable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            env_dest = root / "env-backups"
            cli_dest = root / "cli-backups"

            with mock.patch.dict(
                "os.environ", {"BACKUP_DEST": str(env_dest)}
            ):
                code, out, err = run_cli(
                    "backup", str(project), "--backup-dest", str(cli_dest)
                )

            self.assertEqual(code, 0)
            self.assertEqual(err, "")
            self.assertTrue(list((cli_dest / "app").glob("manifest-*.json")))
            self.assertFalse(env_dest.exists())

    def test_backup_destination_is_required_without_environment_variable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = make_project(Path(tmp))
            with mock.patch.dict("os.environ", {}, clear=True):
                code, out, err = run_cli("backup", str(project))
        self.assertEqual(code, 1)
        self.assertIn("configure [backup].dest", err)

    def test_backup_treats_empty_backup_dest_environment_as_unset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = make_project(Path(tmp))
            with mock.patch.dict("os.environ", {"BACKUP_DEST": ""}):
                code, out, err = run_cli("backup", str(project), "--dry-run")

            self.assertEqual(code, 1)
            self.assertIn("configure [backup].dest", err)

    def test_backup_dest_option_rejects_legacy_dest(self) -> None:
        with mock.patch.dict("os.environ", {}, clear=True):
            with redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as exc:
                    build_parser().parse_args(
                        ["backup", ".", "--dest", "/tmp/backups"]
                    )

        self.assertEqual(exc.exception.code, 2)

    def test_backup_project_failure_reports_and_continues(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            good = root / "good"
            bad = root / "bad"
            for project in (good, bad):
                project.mkdir()
                (project / "pyproject.toml").write_text("", encoding="utf-8")
                (project / "main.py").write_text("x\n", encoding="utf-8")
            dest = root / "backups"
            real_backup_project = backup_module._backup_project_with_identity

            def fail_bad_project(
                project,
                archive_dir,
                patterns=(),
                archive_name=None,
                fallback_reason=None,
                exclude_git_metadata=False,
                exclude_patterns=(),
                incremental=False,
                base_name=None,
                previous=None,
                exclude_secrets=False,
                progress=False,
                encrypt_passphrase_file=None,
            ):
                if project.name == "bad":
                    raise PermissionError("access denied")
                return real_backup_project(
                    project,
                    archive_dir,
                    patterns=patterns,
                    archive_name=archive_name,
                    fallback_reason=fallback_reason,
                    exclude_git_metadata=exclude_git_metadata,
                    exclude_patterns=exclude_patterns,
                    incremental=incremental,
                    base_name=base_name,
                    previous=previous,
                    exclude_secrets=exclude_secrets,
                    progress=progress,
                    encrypt_passphrase_file=encrypt_passphrase_file,
                )

            with mock.patch(
                "proj_janitor.backup._backup_project_with_identity",
                side_effect=fail_bad_project,
            ):
                code, out, err = run_cli(
                    "backup", str(root), "--backup-dest", str(dest)
                )

            self.assertEqual(code, 1)
            self.assertIn("Backed up 1 project(s).", out)
            self.assertIn("error: bad: access denied", err)
            self.assertNotIn("Traceback", err)
            self.assertTrue(list((dest / "good").glob("manifest-*.json")))
            self.assertFalse(list((dest / "bad").glob("manifest-*.json")))
            self.assertFalse(list((dest / "bad").glob("*.tar.gz")))

    def test_restore_archive_from_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            backups = root / "backups"

            code, _, _ = run_cli(
                "backup",
                tmp,
                "--backup-dest",
                str(backups),
            )
            self.assertEqual(code, 0)
            manifest = next(backups.glob("*/manifest-*.json"))
            shutil.rmtree(project)

            restored = root / "restored"
            code, out, _ = run_cli(
                "restore",
                str(manifest),
                "--dest",
                str(restored),
            )

            self.assertEqual(code, 0)
            self.assertIn("Restored 1 project(s)", out)
            self.assertEqual(
                (restored / "app" / "main.py").read_text(encoding="utf-8"),
                "print('hi')\n",
            )
            self.assertFalse((restored / "app" / "node_modules").exists())

    def test_restore_check_space_config_and_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            backups = root / "backups"
            code, _, _ = run_cli(
                "backup", str(project), "--backup-dest", str(backups)
            )
            self.assertEqual(code, 0)
            manifest = next(backups.glob("*/manifest-*.json"))
            config = root / "config.toml"
            config.write_text("[restore]\ncheck_space = true\n", encoding="utf-8")

            with mock.patch(
                "proj_janitor.cli.execute_restore", return_value=[]
            ) as execute:
                code, _, _ = run_cli(
                    "restore",
                    str(manifest),
                    "--dest",
                    str(root / "with-config"),
                    "--config",
                    str(config),
                )
                self.assertEqual(code, 0)
                self.assertTrue(execute.call_args.kwargs["check_space"])

                code, _, _ = run_cli(
                    "restore",
                    str(manifest),
                    "--dest",
                    str(root / "overridden"),
                    "--config",
                    str(config),
                    "--no-check-space",
                )
                self.assertEqual(code, 0)
                self.assertFalse(execute.call_args.kwargs["check_space"])

                code, _, _ = run_cli(
                    "restore",
                    str(manifest),
                    "--dest",
                    str(root / "default"),
                )
                self.assertEqual(code, 0)
                self.assertFalse(execute.call_args.kwargs["check_space"])

    def test_restore_dry_run_json_is_pure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_project(root)
            backups = root / "backups"
            run_cli("backup", tmp, "--backup-dest", str(backups))
            manifest = next(backups.glob("*/manifest-*.json"))
            restored = root / "restored"

            code, out, _ = run_cli(
                "restore",
                str(manifest),
                "--dest",
                str(restored),
                "--dry-run",
                "--json",
            )

            self.assertEqual(code, 0)
            payload = json.loads(out)
            self.assertTrue(payload["dry_run"])
            self.assertEqual(payload["projects"][0]["strategy"], "archive")
            self.assertFalse(restored.exists())

    def test_restore_original_requires_yes_when_not_tty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            backups = root / "backups"
            run_cli("backup", tmp, "--backup-dest", str(backups))
            manifest = next(backups.glob("*/manifest-*.json"))
            original = project.resolve()
            shutil.rmtree(project)

            code, _, err = run_cli("restore", str(manifest))

            self.assertEqual(code, 2)
            self.assertIn("--yes", err)
            self.assertFalse(original.exists())

    def test_restore_original_with_yes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            backups = root / "backups"
            run_cli("backup", tmp, "--backup-dest", str(backups))
            manifest = next(backups.glob("*/manifest-*.json"))
            original = project.resolve()
            shutil.rmtree(project)

            code, out, _ = run_cli("restore", str(manifest), "--yes")

            self.assertEqual(code, 0)
            self.assertIn("Restored 1 project(s)", out)
            self.assertEqual(
                (original / "main.py").read_text(encoding="utf-8"),
                "print('hi')\n",
            )
            self.assertFalse((original / "node_modules").exists())

    def test_verify_progress_reports_per_project(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            (project / "ok.txt").write_text("data\n", encoding="utf-8")
            dest = root / "backups"
            code, _out, err = run_cli(
                "backup",
                str(project),
                "--backup-dest",
                str(dest),
                "--always-archive",
            )
            self.assertEqual(code, 0, err)
            manifest = next((dest / project.name).glob("manifest-*.json"))

            code, out, err = run_cli("verify", str(manifest), "--progress")
            self.assertEqual(code, 0, out + err)
            self.assertIn("progress: verifying 1/1:", err)
            self.assertIn(f"progress: {project.name}: hashing sha256", err)
            self.assertRegex(
                err,
                rf"progress: {re.escape(project.name)}: sha256 done \([^,]+, \d+s\)",
            )
            self.assertRegex(err, r"progress: done, verified 1 \(\d+s\)")

    def test_restore_progress_reports_per_project(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            dest = root / "backups"
            code, _out, err = run_cli(
                "backup",
                str(project),
                "--backup-dest",
                str(dest),
                "--always-archive",
            )
            self.assertEqual(code, 0, err)
            manifest = next((dest / project.name).glob("manifest-*.json"))
            restored = root / "restored"

            code, out, err = run_cli(
                "restore",
                str(manifest),
                "--dest",
                str(restored),
                "--progress",
            )
            self.assertEqual(code, 0, out + err)
            self.assertIn("progress: restoring 1/1:", err)
            self.assertIn(f"progress: {project.name}: hashing sha256", err)
            self.assertRegex(
                err,
                rf"progress: {re.escape(project.name)}: sha256 done \([^,]+, \d+s\)",
            )
            self.assertRegex(
                err,
                rf"progress: {re.escape(project.name)}: extracted 1 members \(\d+s\)",
            )
            self.assertRegex(
                err,
                rf"progress: {re.escape(project.name)}: extracted \d+ members "
                r"\(done, \d+s\)",
            )
            self.assertRegex(
                err, r"progress: done, restored 1, skipped 0, failed 0 \(\d+s\)"
            )

            code, out, err = run_cli(
                "restore",
                str(manifest),
                "--dest",
                str(root / "dry"),
                "--dry-run",
                "--progress",
            )
            self.assertEqual(code, 0, out + err)
            self.assertIn("progress: would restore 1 project(s)", err)

    @unittest.skipUnless(GIT_AVAILABLE, "git is required")
    def test_restore_progress_reports_remote_probe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_pushed_repo(root)
            remote = root / "app-remote.git"
            head = git(project, "rev-parse", "HEAD")
            manifest = write_git_manifest(root, project, remote, head)
            restored = root / "restored"

            code, out, err = run_cli(
                "restore",
                str(manifest),
                "--dest",
                str(restored),
                "--check-remote",
                "--progress",
                "--yes",
            )
            self.assertEqual(code, 0, out + err)
            self.assertIn("progress: probing remote 1/1:", err)
            self.assertIn("progress: restoring 1/1:", err)

    @unittest.skipUnless(GIT_AVAILABLE, "git is required")
    def test_restore_progress_reports_git_fetch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_pushed_repo(root)
            remote = root / "app-remote.git"
            head = git(project, "rev-parse", "HEAD")
            manifest = write_git_manifest(root, project, remote, head)
            restored = root / "restored"

            code, out, err = run_cli(
                "restore",
                str(manifest),
                "--dest",
                str(restored),
                "--progress",
                "--yes",
            )
            self.assertEqual(code, 0, out + err)
            self.assertIn("progress: restoring 1/1:", err)
            self.assertIn(f"progress: {project.name}: fetching git objects", err)
            self.assertRegex(
                err,
                rf"progress: {re.escape(project.name)}: fetch done \(\d+s\)",
            )
            self.assertRegex(
                err, r"progress: done, restored 1, skipped 0, failed 0 \(\d+s\)"
            )
            self.assertTrue((restored / project.name / "main.py").is_file())

    def test_restore_skip_existing_leaves_target_and_restores_others(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            from tests.test_restore import archive_backup, write_manifest

            _, _, first_record = archive_backup(root / "a", "first")
            _, _, second_record = archive_backup(root / "b", "second")
            manifest = write_manifest(
                root / "manifest.json", [first_record, second_record]
            )
            restored = root / "restored"
            existing = restored / "first"
            existing.mkdir(parents=True)
            (existing / "keep.txt").write_text("keep\n", encoding="utf-8")

            code, out, err = run_cli(
                "restore",
                str(manifest),
                "--dest",
                str(restored),
                "--skip-existing",
                "--json",
            )
            self.assertEqual(code, 0, out + err)
            payload = json.loads(out)
            by_name = {p["project"]: p for p in payload["projects"]}
            self.assertTrue(by_name["first"]["skipped"])
            self.assertFalse(by_name["second"]["skipped"])
            self.assertIn(
                "warning: 1 existing target will be left unchanged (--skip-existing)",
                err,
            )
            self.assertEqual(
                (existing / "keep.txt").read_text(encoding="utf-8"), "keep\n"
            )
            self.assertTrue((restored / "second").exists())

            code, out, err = run_cli(
                "restore",
                str(manifest),
                "--dest",
                str(restored),
                "--force",
                "--skip-existing",
            )
            self.assertEqual(code, 1, out + err)
            self.assertIn("cannot be combined", err)

    def test_restore_warns_when_no_verify(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            from tests.test_restore import archive_backup, write_manifest

            _, _, record = archive_backup(root / "a", "app")
            manifest = write_manifest(root / "manifest.json", [record])
            restored = root / "restored"

            code, out, err = run_cli(
                "restore",
                str(manifest),
                "--dest",
                str(restored),
                "--no-verify",
                "--dry-run",
            )
            self.assertEqual(code, 0, out + err)
            self.assertIn(
                "warning: --no-verify skips archive/bundle SHA-256 checks",
                err,
            )
            self.assertIn("trusted manifests and archives", err)
            self.assertFalse(restored.exists())

            code, out, err = run_cli(
                "restore",
                str(manifest),
                "--dest",
                str(restored),
                "--dry-run",
            )
            self.assertEqual(code, 0, out + err)
            self.assertNotIn("--no-verify skips archive/bundle SHA-256", err)

    def test_restore_warns_when_decrypting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            from tests.test_restore import archive_backup, write_manifest

            _, _, record = archive_backup(root / "a", "app")
            manifest = write_manifest(root / "manifest.json", [record])
            restored = root / "restored"
            passphrase = root / "pass.txt"
            passphrase.write_text("test-passphrase\n", encoding="utf-8")
            if os.name == "posix":
                passphrase.chmod(0o600)

            code, out, err = run_cli(
                "restore",
                str(manifest),
                "--dest",
                str(restored),
                "--decrypt-passphrase-file",
                str(passphrase),
                "--dry-run",
            )
            self.assertEqual(code, 0, out + err)
            self.assertIn(
                "warning: decrypting archives requires the matching backup passphrase",
                err,
            )
            self.assertIn("keep the passphrase file private", err)
            self.assertFalse(restored.exists())

            code, out, err = run_cli(
                "restore",
                str(manifest),
                "--dest",
                str(restored),
                "--dry-run",
            )
            self.assertEqual(code, 0, out + err)
            self.assertNotIn(
                "decrypting archives requires the matching backup passphrase",
                err,
            )

    def test_restore_continue_on_error_restores_remaining_projects(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            from tests.test_restore import archive_backup, write_manifest

            _, _, first_record = archive_backup(root / "a", "first")
            _, _, second_record = archive_backup(root / "b", "second")
            _, _, third_record = archive_backup(root / "c", "third")
            Path(second_record["archive"]).write_bytes(b"not a gzip archive")
            second_record["sha256"] = backup_module.sha256_file(
                Path(second_record["archive"])
            )
            manifest = write_manifest(
                root / "manifest.json",
                [first_record, second_record, third_record],
            )
            restored = root / "restored"

            code, out, err = run_cli(
                "restore",
                str(manifest),
                "--dest",
                str(restored),
                "--continue-on-error",
                "--progress",
                "--json",
            )
            self.assertEqual(code, 1, out + err)
            payload = json.loads(out)
            self.assertEqual(
                [p["project"] for p in payload["projects"]],
                ["first", "third"],
            )
            self.assertEqual(
                [f["project"] for f in payload["failures"]],
                ["second"],
            )
            self.assertIn("error: second:", err)
            self.assertIn("progress: failed 2/3: second", err)
            self.assertIn(
                "warning: --continue-on-error will leave successful restores",
                err,
            )
            self.assertIn("pass --rollback-on-error", err)
            self.assertRegex(
                err, r"progress: done, restored 2, skipped 0, failed 1 \(\d+s\)"
            )
            self.assertEqual(err.count("error: second:"), 1)
            self.assertTrue((restored / "first").exists())
            self.assertFalse((restored / "second").exists())
            self.assertTrue((restored / "third").exists())

    def test_restore_continue_with_rollback_skips_continue_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            from tests.test_restore import archive_backup, write_manifest

            _, _, first_record = archive_backup(root / "a", "first")
            manifest = write_manifest(root / "manifest.json", [first_record])
            restored = root / "restored"

            code, _out, err = run_cli(
                "restore",
                str(manifest),
                "--dest",
                str(restored),
                "--continue-on-error",
                "--rollback-on-error",
                "--dry-run",
            )
            self.assertEqual(code, 0, err)
            self.assertNotIn("will leave successful restores", err)
            self.assertIn(
                "warning: --rollback-on-error will undo successful restores",
                err,
            )
            self.assertIn("omit it to keep partial successes", err)

            code, _out, err = run_cli(
                "restore",
                str(manifest),
                "--dest",
                str(restored),
                "--continue-on-error",
                "--dry-run",
            )
            self.assertEqual(code, 0, err)
            self.assertIn(
                "warning: --continue-on-error will leave successful restores",
                err,
            )
            self.assertNotIn("will undo successful restores", err)

    def test_restore_warns_when_rollback_on_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            from tests.test_restore import archive_backup, write_manifest

            _, _, record = archive_backup(root / "a", "app")
            manifest = write_manifest(root / "manifest.json", [record])
            restored = root / "restored"

            code, _out, err = run_cli(
                "restore",
                str(manifest),
                "--dest",
                str(restored),
                "--rollback-on-error",
                "--dry-run",
            )
            self.assertEqual(code, 0, err)
            self.assertIn(
                "warning: --rollback-on-error will undo successful restores",
                err,
            )
            self.assertFalse(restored.exists())

            code, _out, err = run_cli(
                "restore",
                str(manifest),
                "--dest",
                str(restored),
                "--dry-run",
            )
            self.assertEqual(code, 0, err)
            self.assertNotIn("will undo successful restores", err)

    def test_restore_rollback_on_error_removes_partial_successes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            from tests.test_restore import archive_backup, write_manifest

            _, _, first_record = archive_backup(root / "a", "first")
            _, _, second_record = archive_backup(root / "b", "second")
            _, _, third_record = archive_backup(root / "c", "third")
            Path(second_record["archive"]).write_bytes(b"not a gzip archive")
            second_record["sha256"] = backup_module.sha256_file(
                Path(second_record["archive"])
            )
            manifest = write_manifest(
                root / "manifest.json",
                [first_record, second_record, third_record],
            )
            restored = root / "restored"

            code, out, err = run_cli(
                "restore",
                str(manifest),
                "--dest",
                str(restored),
                "--continue-on-error",
                "--rollback-on-error",
                "--json",
            )
            self.assertEqual(code, 1, out + err)
            payload = json.loads(out)
            self.assertEqual(payload["projects"], [])
            self.assertEqual(
                [f["project"] for f in payload["failures"]],
                ["second"],
            )
            self.assertEqual(
                [item["project"] for item in payload["rolled_back"]],
                ["third", "first"],
            )
            self.assertIn("rolled back:", err)
            self.assertNotIn("will leave successful restores", err)
            self.assertFalse((restored / "first").exists())
            self.assertFalse((restored / "second").exists())
            self.assertFalse((restored / "third").exists())

    def test_restore_force_overwrites_existing_target(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            dest = root / "backups"
            code, _out, err = run_cli(
                "backup",
                str(project),
                "--backup-dest",
                str(dest),
                "--always-archive",
            )
            self.assertEqual(code, 0, err)
            manifests = sorted((dest / project.name).glob("manifest-*.json"))
            self.assertEqual(len(manifests), 1)

            out = root / "restored"
            first = out / project.name
            first.mkdir(parents=True)
            (first / "stale.txt").write_text("old\n", encoding="utf-8")

            code, _out, err = run_cli(
                "restore",
                str(manifests[0]),
                "--dest",
                str(out),
                "--force",
            )
            self.assertEqual(code, 2, err)
            self.assertIn("--yes", err)
            self.assertTrue((first / "stale.txt").is_file())

            code, out_text, err = run_cli(
                "restore",
                str(manifests[0]),
                "--dest",
                str(out),
                "--force",
                "--yes",
                "--dry-run",
                "--json",
            )
            self.assertEqual(code, 0, err)
            payload = json.loads(out_text)
            self.assertTrue(payload["projects"][0]["overwrite"])
            self.assertIn(
                "warning: --force will permanently delete 1 existing target",
                err,
            )
            self.assertIn("pass --keep-replaced", err)

            code, _out, err = run_cli(
                "restore",
                str(manifests[0]),
                "--dest",
                str(out),
                "--force",
                "--yes",
            )
            self.assertEqual(code, 0, err)
            self.assertIn(
                "warning: --force will permanently delete 1 existing target",
                err,
            )
            self.assertFalse((first / "stale.txt").exists())
            self.assertTrue((first / "main.py").is_file() or (first / "src" / "main.py").is_file())

    def test_restore_force_keep_replaced_skips_delete_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            dest = root / "backups"
            code, _out, err = run_cli(
                "backup",
                str(project),
                "--backup-dest",
                str(dest),
                "--always-archive",
            )
            self.assertEqual(code, 0, err)
            manifests = sorted((dest / project.name).glob("manifest-*.json"))
            self.assertEqual(len(manifests), 1)

            out = root / "restored"
            first = out / project.name
            first.mkdir(parents=True)
            (first / "stale.txt").write_text("old\n", encoding="utf-8")

            code, _out, err = run_cli(
                "restore",
                str(manifests[0]),
                "--dest",
                str(out),
                "--force",
                "--keep-replaced",
                "--yes",
                "--dry-run",
            )
            self.assertEqual(code, 0, err)
            self.assertNotIn("will permanently delete", err)
            self.assertIn(
                "warning: --keep-replaced will rename 1 existing target aside",
                err,
            )
            self.assertIn(".replaced-* copies are unneeded", err)

    def test_restore_keep_replaced_renames_old_target_aside(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            dest = root / "backups"
            code, _out, err = run_cli(
                "backup",
                str(project),
                "--backup-dest",
                str(dest),
                "--always-archive",
            )
            self.assertEqual(code, 0, err)
            manifests = sorted((dest / project.name).glob("manifest-*.json"))
            self.assertEqual(len(manifests), 1)

            out = root / "restored"
            first = out / project.name
            first.mkdir(parents=True)
            (first / "stale.txt").write_text("old\n", encoding="utf-8")

            code, out_text, err = run_cli(
                "restore",
                str(manifests[0]),
                "--dest",
                str(out),
                "--force",
                "--keep-replaced",
                "--yes",
                "--json",
            )
            self.assertEqual(code, 0, err)
            self.assertIn("replaced previous target aside:", err)
            payload = json.loads(out_text)
            aside = Path(payload["projects"][0]["replaced_aside"])
            self.assertTrue(aside.is_dir())
            self.assertTrue((aside / "stale.txt").is_file())
            self.assertFalse((first / "stale.txt").exists())
            self.assertTrue(
                (first / "main.py").is_file() or (first / "src" / "main.py").is_file()
            )

    def test_restore_warns_when_require_dest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            from tests.test_restore import archive_backup, write_manifest

            _, _, record = archive_backup(root / "a", "app")
            manifest = write_manifest(root / "manifest.json", [record])
            restored = root / "restored"

            code, out, err = run_cli(
                "restore",
                str(manifest),
                "--dest",
                str(restored),
                "--require-dest",
                "--dry-run",
            )
            self.assertEqual(code, 0, out + err)
            self.assertIn(
                "warning: --require-dest refuses restore without an explicit --dest",
                err,
            )
            self.assertIn("no in-place restore to manifest source", err)
            self.assertFalse(restored.exists())

            code, out, err = run_cli(
                "restore",
                str(manifest),
                "--dest",
                str(restored),
                "--dry-run",
            )
            self.assertEqual(code, 0, out + err)
            self.assertNotIn("refuses restore without an explicit --dest", err)

    def test_restore_require_dest_blocks_original_location(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            backups = root / "backups"
            run_cli("backup", tmp, "--backup-dest", str(backups))
            manifest = next(backups.glob("*/manifest-*.json"))
            original = project.resolve()
            shutil.rmtree(project)
            config = root / "cfg.toml"
            config.write_text("[restore]\nrequire_dest = true\n", encoding="utf-8")

            code, out, err = run_cli(
                "restore",
                str(manifest),
                "--yes",
                "--config",
                str(config),
            )
            self.assertEqual(code, 1, out + err)
            self.assertIn(
                "warning: --require-dest refuses restore without an explicit --dest",
                err,
            )
            self.assertIn("--dest is required", err)
            self.assertFalse(original.exists())

            dest = root / "restored"
            code, out, err = run_cli(
                "restore",
                str(manifest),
                "--dest",
                str(dest),
                "--config",
                str(config),
            )
            self.assertEqual(code, 0, err)
            self.assertIn(
                "warning: --require-dest refuses restore without an explicit --dest",
                err,
            )
            self.assertTrue((dest / "app" / "main.py").exists())

            code, out, err = run_cli(
                "restore",
                str(manifest),
                "--yes",
                "--config",
                str(config),
                "--no-require-dest",
            )
            self.assertEqual(code, 0, err)
            self.assertIn("original manifest source", err)
            self.assertIn("--dest", err)
            self.assertTrue((original / "main.py").exists())

    def test_restore_warns_on_original_location_without_dest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            backups = root / "backups"
            run_cli("backup", tmp, "--backup-dest", str(backups))
            manifest = next(backups.glob("*/manifest-*.json"))
            shutil.rmtree(project)

            code, out, err = run_cli("restore", str(manifest), "--dry-run")
            self.assertEqual(code, 0, out + err)
            self.assertIn("original manifest source", err)
            self.assertIn("--require-dest", err)

            dest = root / "copy"
            code, out, err = run_cli(
                "restore", str(manifest), "--dest", str(dest), "--dry-run"
            )
            self.assertEqual(code, 0, out + err)
            self.assertNotIn("original manifest source", err)

    def test_restore_original_dry_run_shows_target(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            backups = root / "backups"
            run_cli("backup", tmp, "--backup-dest", str(backups))
            manifest = next(backups.glob("*/manifest-*.json"))
            original = project.resolve()
            shutil.rmtree(project)

            code, out, err = run_cli("restore", str(manifest), "--dry-run")

            self.assertEqual(code, 0)
            self.assertIn("original backup locations", out)
            self.assertIn(str(original), out)
            self.assertIn("original manifest source", err)
            self.assertFalse(original.exists())

    def test_restore_original_json_requires_yes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            backups = root / "backups"
            run_cli("backup", tmp, "--backup-dest", str(backups))
            manifest = next(backups.glob("*/manifest-*.json"))
            original = project.resolve()
            shutil.rmtree(project)

            code, out, err = run_cli("restore", str(manifest), "--json")

            self.assertEqual(code, 2)
            self.assertEqual(out, "")
            self.assertIn("--yes", err)
            self.assertFalse(original.exists())

    def test_restore_original_json_with_yes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            backups = root / "backups"
            run_cli("backup", tmp, "--backup-dest", str(backups))
            manifest = next(backups.glob("*/manifest-*.json"))
            original = project.resolve()
            shutil.rmtree(project)

            code, out, _ = run_cli(
                "restore",
                str(manifest),
                "--yes",
                "--json",
            )

            self.assertEqual(code, 0)
            payload = json.loads(out)
            self.assertFalse(payload["dry_run"])
            self.assertEqual(payload["mode"], "original")
            self.assertEqual(payload["projects"][0]["target"], str(original))
            self.assertTrue((original / "main.py").is_file())

    def test_restore_original_confirmation_accepts_yes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            backups = root / "backups"
            run_cli("backup", tmp, "--backup-dest", str(backups))
            manifest = next(backups.glob("*/manifest-*.json"))
            original = project.resolve()
            shutil.rmtree(project)

            with mock.patch("sys.stdin", Tty()), mock.patch(
                "builtins.input",
                return_value="y",
            ):
                code, out, _ = run_cli("restore", str(manifest))

            self.assertEqual(code, 0)
            self.assertIn("About to restore to original locations", out)
            self.assertTrue((original / "main.py").is_file())

    def test_restore_original_confirmation_aborts_on_no(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            backups = root / "backups"
            run_cli("backup", tmp, "--backup-dest", str(backups))
            manifest = next(backups.glob("*/manifest-*.json"))
            original = project.resolve()
            shutil.rmtree(project)

            with mock.patch("sys.stdin", Tty()), mock.patch(
                "builtins.input",
                return_value="n",
            ):
                code, out, _ = run_cli("restore", str(manifest))

            self.assertEqual(code, 2)
            self.assertIn("Aborted.", out)
            self.assertFalse(original.exists())

    def test_restore_missing_manifest_reports_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            code, _, err = run_cli(
                "restore",
                str(root / "missing.json"),
                "--dest",
                str(root / "restored"),
            )

            self.assertEqual(code, 1)
            self.assertIn("manifest does not exist", err)

    def test_clean_requires_confirmation_when_not_tty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = make_project(Path(tmp))

            code, _, err = run_cli("clean", tmp, "--apply")

            self.assertEqual(code, 2)
            self.assertIn("--yes", err)
            self.assertTrue((project / "node_modules").exists())

    def test_clean_apply_with_yes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = make_project(Path(tmp))

            code, out, err = run_cli("clean", tmp, "--apply", "--yes")

            self.assertEqual(code, 0)
            self.assertIn("Removed 1 item", out)
            self.assertIn(
                "warning: clean --apply will permanently delete 1 item",
                err,
            )
            self.assertIn("omit --apply to preview only", err)
            self.assertFalse((project / "node_modules").exists())
            self.assertTrue((project / "main.py").exists())

            code, out, err = run_cli("clean", tmp)
            self.assertEqual(code, 0)
            self.assertNotIn("permanently delete", err)

    def test_clean_progress_reports_planning_and_deletion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            code, out, err = run_cli("clean", str(root), "--progress")
            self.assertEqual(code, 0, out + err)
            self.assertIn("progress: cleaning 1 project(s)", err)
            self.assertIn("progress: planning 1/1:", err)
            self.assertRegex(err, r"progress: done, planned \d+ item\(s\) \(\d+s\)")
            self.assertTrue((project / "node_modules").exists())

            code, out, err = run_cli(
                "clean", str(root), "--apply", "--yes", "--progress"
            )
            self.assertEqual(code, 0, out + err)
            self.assertIn("progress: deleting 1/", err)
            self.assertRegex(err, r"progress: done, deleted \d+ \(\d+s\)")
            self.assertFalse((project / "node_modules").exists())

    def test_clean_does_not_apply_partial_plan_when_root_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            missing = root / "missing"

            code, _, err = run_cli(
                "clean", str(project), str(missing), "--apply", "--yes"
            )

            self.assertEqual(code, 1)
            self.assertIn("root does not exist", err)
            self.assertTrue((project / "node_modules").exists())

    def test_clean_does_not_apply_partial_plan_when_project_walk_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            good = root / "a-good"
            bad = root / "z-bad"
            for project in (good, bad):
                (project / "node_modules" / "pkg").mkdir(parents=True)
                (project / "pyproject.toml").write_text("", encoding="utf-8")
            real_plan = build_cleanup_plan

            def fail_for_bad_project(project, rule_names=None):
                if project.name == "z-bad":
                    raise PermissionError("walk denied")
                return real_plan(project, rule_names)

            with mock.patch(
                "proj_janitor.cli.build_cleanup_plan",
                side_effect=fail_for_bad_project,
            ):
                code, _, err = run_cli("clean", str(root), "--apply", "--yes")

            self.assertEqual(code, 1)
            self.assertIn("z-bad: walk denied", err)
            self.assertTrue((good / "node_modules").exists())

    def test_clean_defaults_to_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = make_project(Path(tmp))

            code, out, _ = run_cli("clean", tmp)

            self.assertEqual(code, 0)
            self.assertIn("Dry run", out)
            self.assertTrue((project / "node_modules").exists())

    def test_clean_rules_selection_and_unknown_rules(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = make_project(Path(tmp))
            (project / "dist").mkdir()
            (project / "dist" / "bundle.js").write_text("x", encoding="utf-8")

            code, out, err = run_cli(
                "clean", str(project), "--rules", "node,build", "--json"
            )

            self.assertEqual(code, 0, err)
            payload = json.loads(out)
            self.assertEqual({item["rule"] for item in payload}, {"node", "build"})
            self.assertTrue((project / "node_modules").exists())
            self.assertTrue((project / "dist").exists())

            code, out, err = run_cli(
                "clean", str(project), "--rules", "unknown", "--json"
            )

            self.assertEqual(code, 1)
            self.assertEqual(json.loads(out), [])
            self.assertIn("unknown rule", err)
            self.assertTrue((project / "node_modules").exists())
            self.assertTrue((project / "dist").exists())

            code, _, err = run_cli(
                "clean",
                str(project),
                "--rules",
                "node",
                "--apply",
                "--yes",
            )

            self.assertEqual(code, 0, err)
            self.assertFalse((project / "node_modules").exists())
            self.assertTrue((project / "dist").exists())

    def test_list_rules(self) -> None:
        code, out, _ = run_cli("clean", ".", "--list-rules")

        self.assertEqual(code, 0)
        self.assertIn("node:", out)
        self.assertIn("build:", out)

    def test_list_rules_does_not_require_root(self) -> None:
        code, out, err = run_cli("clean", "--list-rules")

        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertIn("node:", out)

    def test_clean_without_root_reports_error(self) -> None:
        code, out, err = run_cli("clean")

        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("root", err)

    def test_clean_json_is_pure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = make_project(Path(tmp))

            code, out, err = run_cli("clean", tmp, str(project), "--json")

            self.assertEqual(code, 0)
            payload = json.loads(out)
            self.assertEqual(len(payload), 1)
            self.assertNotIn("Dry run", out)
            self.assertEqual(err, "")

    def test_clean_json_apply_is_pure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = make_project(Path(tmp))

            code, out, err = run_cli(
                "clean", tmp, "--json", "--apply", "--yes"
            )

            self.assertEqual(code, 0)
            payload = json.loads(out)
            self.assertEqual(len(payload), 1)
            self.assertIn("Removed 1 item", err)
            self.assertFalse((project / "node_modules").exists())

    def test_clean_json_apply_requires_yes_when_not_tty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = make_project(Path(tmp))

            code, out, err = run_cli("clean", tmp, "--json", "--apply")

            self.assertEqual(code, 2)
            json.loads(out)
            self.assertIn("--yes", err)
            self.assertTrue((project / "node_modules").exists())

    def test_missing_root_reports_error(self) -> None:
        code, _, err = run_cli("scan", "/path/that/does/not/exist")

        self.assertEqual(code, 1)
        self.assertIn("error:", err)

    def test_backup_uses_dest_from_config_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            config = root / "cfg.toml"
            dest = root / "config-backups"
            config.write_text(
                f'[backup]\ndest = "{dest.as_posix()}"\n', encoding="utf-8"
            )

            with mock.patch.dict("os.environ", {}, clear=True):
                code, out, err = run_cli(
                    "backup", str(project), "--config", str(config)
                )

            self.assertEqual(code, 0, err)
            self.assertEqual(err, "")
            self.assertTrue(list((dest / "app").glob("manifest-*.json")))

    def test_archive_backup_warns_about_possible_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            (project / ".env").write_text("TOKEN=secret\n", encoding="utf-8")
            dest = root / "backups"

            code, out, err = run_cli(
                "backup",
                str(project),
                "--backup-dest",
                str(dest),
                "--always-archive",
            )

            self.assertEqual(code, 0, err)
            self.assertIn("archive may include secrets", err)
            self.assertIn(".env", err)
            self.assertIn("not encrypted", err)
            self.assertIn("--encrypt-passphrase-file", err)
            self.assertIn("--exclude-secrets", err)
            self.assertIn("--fail-on-secrets", err)
            self.assertTrue(list((dest / "app").glob("manifest-*.json")))

    @unittest.skipUnless(os.name == "posix", "Unix permission check")
    def test_backup_fail_on_insecure_dest_refuses_open_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            (project / "ok.txt").write_text("hello\n", encoding="utf-8")
            dest = root / "backups"
            dest.mkdir(mode=0o755)
            dest.chmod(0o755)

            code, _out, err = run_cli(
                "backup",
                str(project),
                "--backup-dest",
                str(dest),
                "--always-archive",
                "--dry-run",
                "--fail-on-insecure-dest",
            )

            self.assertNotEqual(code, 0, err)
            self.assertIn("insecure permissions", err)
            self.assertIn("0755", err)

            code, _out, err = run_cli(
                "backup",
                str(project),
                "--backup-dest",
                str(dest),
                "--always-archive",
                "--dry-run",
            )
            self.assertEqual(code, 0, err)
            self.assertIn("warning:", err)
            self.assertIn("insecure permissions", err)
            self.assertIn("--fail-on-insecure-dest", err)

    def test_restore_warns_when_allowed_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            from tests.test_restore import archive_backup, write_manifest

            _, _, record = archive_backup(root / "a", "app")
            manifest = write_manifest(root / "manifest.json", [record])
            restored = root / "restored"
            allowed = root / "allowed"
            allowed.mkdir()

            code, out, err = run_cli(
                "restore",
                str(manifest),
                "--dest",
                str(allowed),
                "--allowed-root",
                str(allowed),
                "--dry-run",
            )
            self.assertEqual(code, 0, out + err)
            self.assertIn(
                "warning: --allowed-root restricts restore targets to the given root(s)",
                err,
            )
            self.assertIn("paths outside them are refused", err)
            self.assertFalse(restored.exists())

            code, out, err = run_cli(
                "restore",
                str(manifest),
                "--dest",
                str(allowed),
                "--dry-run",
            )
            self.assertEqual(code, 0, out + err)
            self.assertNotIn("restricts restore targets to the given root", err)

    def test_restore_allowed_root_refuses_outside_target(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            (project / "ok.txt").write_text("hello\n", encoding="utf-8")
            backups = root / "backups"
            code, _out, err = run_cli(
                "backup",
                str(project),
                "--backup-dest",
                str(backups),
                "--always-archive",
            )
            self.assertEqual(code, 0, err)
            manifests = list((backups / "app").glob("manifest-*.json"))
            self.assertTrue(manifests)
            restored = root / "restored"
            allowed = root / "allowed-only"
            allowed.mkdir()

            code, out, err = run_cli(
                "restore",
                str(manifests[0]),
                "--dest",
                str(restored),
                "--dry-run",
                "--allowed-root",
                str(allowed),
            )
            self.assertNotEqual(code, 0, err)
            self.assertIn(
                "warning: --allowed-root restricts restore targets to the given root(s)",
                err,
            )
            self.assertIn("outside allowed roots", err)
            self.assertEqual(out, "")

            code, _out, err = run_cli(
                "restore",
                str(manifests[0]),
                "--dest",
                str(allowed),
                "--dry-run",
                "--allowed-root",
                str(allowed),
            )
            self.assertEqual(code, 0, err)
            self.assertIn(
                "warning: --allowed-root restricts restore targets to the given root(s)",
                err,
            )

    @unittest.skipUnless(os.name == "posix", "Unix permission check")
    def test_restore_creates_private_destination_directories(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            (project / "ok.txt").write_text("hello\n", encoding="utf-8")
            backups = root / "backups"
            code, _out, err = run_cli(
                "backup",
                str(project),
                "--backup-dest",
                str(backups),
                "--always-archive",
            )
            self.assertEqual(code, 0, err)
            manifests = list((backups / "app").glob("manifest-*.json"))
            self.assertTrue(manifests)
            restored = root / "private-restore" / "nested"

            code, out, err = run_cli(
                "restore",
                str(manifests[0]),
                "--dest",
                str(restored),
            )
            self.assertEqual(code, 0, err)
            self.assertTrue((restored / "app").is_dir())
            for path in (root / "private-restore", restored):
                mode = path.stat().st_mode & 0o777
                self.assertEqual(mode & 0o077, 0, f"{path} mode={mode:04o}")
                self.assertEqual(mode & 0o700, 0o700, f"{path} mode={mode:04o}")

    @unittest.skipUnless(os.name == "posix", "Unix permission check")
    def test_restore_fail_on_insecure_dest_refuses_open_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            (project / "ok.txt").write_text("hello\n", encoding="utf-8")
            backups = root / "backups"
            code, _out, err = run_cli(
                "backup",
                str(project),
                "--backup-dest",
                str(backups),
                "--always-archive",
            )
            self.assertEqual(code, 0, err)
            manifests = list((backups / "app").glob("manifest-*.json"))
            self.assertTrue(manifests)
            restored = root / "restored"
            restored.mkdir(mode=0o755)
            restored.chmod(0o755)

            code, out, err = run_cli(
                "restore",
                str(manifests[0]),
                "--dest",
                str(restored),
                "--dry-run",
                "--fail-on-insecure-dest",
            )
            self.assertNotEqual(code, 0, err)
            self.assertIn("insecure permissions", err)
            self.assertIn("0755", err)
            self.assertIn("restore path", err)
            self.assertEqual(out, "")

            code, _out, err = run_cli(
                "restore",
                str(manifests[0]),
                "--dest",
                str(restored),
                "--dry-run",
            )
            self.assertEqual(code, 0, err)
            self.assertIn("warning:", err)
            self.assertIn("insecure permissions", err)
            self.assertIn("--fail-on-insecure-dest", err)

    @unittest.skipUnless(shutil.which("openssl"), "openssl is not available")
    def test_archive_backup_encrypt_and_restore_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            (project / "secret.txt").write_text("payload\n", encoding="utf-8")
            dest = root / "backups"
            out = root / "restored"
            passphrase = root / "pass.txt"
            passphrase.write_text("test-passphrase\n", encoding="utf-8")
            passphrase.chmod(0o600)

            code, _stdout, err = run_cli(
                "backup",
                str(project),
                "--backup-dest",
                str(dest),
                "--always-archive",
                "--encrypt-passphrase-file",
                str(passphrase),
            )
            self.assertEqual(code, 0, err)
            archives = list(dest.rglob("*.tar.gz.enc"))
            self.assertEqual(len(archives), 1, archives)
            self.assertFalse(list(dest.rglob("*.tar.gz")))

            manifests = list(dest.rglob("manifest-*.json"))
            self.assertEqual(len(manifests), 1)
            self.assertIn(
                "openssl-aes-256-cbc-pbkdf2",
                manifests[0].read_text(encoding="utf-8"),
            )

            code, _stdout, err = run_cli(
                "restore",
                str(manifests[0]),
                "--dest",
                str(out),
                "--yes",
                "--decrypt-passphrase-file",
                str(passphrase),
            )
            self.assertEqual(code, 0, err)
            restored = out / project.name / "secret.txt"
            self.assertTrue(restored.is_file())
            self.assertEqual(restored.read_text(encoding="utf-8"), "payload\n")

    @unittest.skipUnless(shutil.which("openssl"), "openssl is not available")
    @unittest.skipUnless(os.name == "posix", "passphrase mode checks are Unix-only")
    def test_encrypt_refuses_insecure_passphrase_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            dest = root / "backups"
            passphrase = root / "pass.txt"
            passphrase.write_text("test-passphrase\n", encoding="utf-8")
            passphrase.chmod(0o644)

            code, _stdout, err = run_cli(
                "backup",
                str(project),
                "--backup-dest",
                str(dest),
                "--always-archive",
                "--encrypt-passphrase-file",
                str(passphrase),
            )
            self.assertNotEqual(code, 0, err)
            self.assertIn("insecure permissions", err)
            self.assertIn("chmod 600", err)

    @unittest.skipUnless(os.name == "posix", "passphrase mode checks are Unix-only")
    def test_encrypt_dry_run_refuses_insecure_passphrase_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            dest = root / "backups"
            passphrase = root / "pass.txt"
            passphrase.write_text("test-passphrase\n", encoding="utf-8")
            passphrase.chmod(0o644)

            code, _stdout, err = run_cli(
                "backup",
                str(project),
                "--backup-dest",
                str(dest),
                "--always-archive",
                "--dry-run",
                "--encrypt-passphrase-file",
                str(passphrase),
            )
            self.assertNotEqual(code, 0, err)
            self.assertIn("insecure permissions", err)
            self.assertIn("chmod 600", err)

    @unittest.skipUnless(shutil.which("openssl"), "openssl is not available")
    def test_encrypt_decrypt_progress_reports_openssl(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            (project / "secret.txt").write_text("payload\n", encoding="utf-8")
            dest = root / "backups"
            out = root / "restored"
            passphrase = root / "pass.txt"
            passphrase.write_text("test-passphrase\n", encoding="utf-8")
            passphrase.chmod(0o600)

            code, _stdout, err = run_cli(
                "backup",
                str(project),
                "--backup-dest",
                str(dest),
                "--always-archive",
                "--encrypt-passphrase-file",
                str(passphrase),
                "--progress",
            )
            self.assertEqual(code, 0, err)
            self.assertIn(
                f"progress: {project.name}: encrypting with openssl", err
            )
            self.assertRegex(
                err,
                rf"progress: {re.escape(project.name)}: openssl encrypt done \(\d+s\)",
            )
            manifests = list(dest.rglob("manifest-*.json"))
            self.assertEqual(len(manifests), 1)

            code, _stdout, err = run_cli(
                "restore",
                str(manifests[0]),
                "--dest",
                str(out),
                "--yes",
                "--decrypt-passphrase-file",
                str(passphrase),
                "--progress",
            )
            self.assertEqual(code, 0, err)
            self.assertIn(
                f"progress: {project.name}: decrypting with openssl", err
            )
            self.assertRegex(
                err,
                rf"progress: {re.escape(project.name)}: openssl decrypt done \(\d+s\)",
            )

    def test_backup_refuses_while_destination_lock_is_held(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            dest = root / "backups"
            dest.mkdir()
            lock = dest / ".projjan-backup.lock"
            lock.write_text("123\n", encoding="utf-8")
            code, _out, err = run_cli(
                "backup", str(project), "--backup-dest", str(dest), "--always-archive"
            )
            self.assertEqual(code, 1)
            self.assertIn("another backup is running", err)
            self.assertFalse(list((dest / "app").glob("manifest-*.json")))

            lock.unlink()
            code, _out, err = run_cli(
                "backup", str(project), "--backup-dest", str(dest), "--always-archive"
            )
            self.assertEqual(code, 0, err)
            self.assertEqual(len(list((dest / "app").glob("manifest-*.json"))), 1)

    def test_backup_replaces_stale_destination_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            dest = root / "backups"
            dest.mkdir()
            lock = dest / ".projjan-backup.lock"
            lock.write_text("123\n", encoding="utf-8")
            old = time.time() - 3 * 60 * 60
            os.utime(lock, (old, old))
            code, _out, err = run_cli(
                "backup", str(project), "--backup-dest", str(dest), "--always-archive"
            )
            self.assertEqual(code, 0, err)
            self.assertFalse(lock.exists())

    def test_prune_refuses_while_destination_lock_is_held(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            dest = root / "backups"
            run_cli(
                "backup", str(project), "--backup-dest", str(dest), "--always-archive"
            )
            lock = dest / ".projjan-backup.lock"
            lock.write_text("123\n", encoding="utf-8")
            code, _out, err = run_cli(
                "prune", str(dest), "--keep", "1", "--apply", "--yes"
            )
            self.assertEqual(code, 1)
            self.assertIn("another backup is running", err)

    def test_backup_json_outputs_records_and_manifests(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            backup_dest = root / "backups"
            code, out, err = run_cli(
                "backup",
                str(project),
                "--backup-dest",
                str(backup_dest),
                "--always-archive",
                "--json",
            )
            self.assertEqual(code, 0, err)
            payload = json.loads(out)
            self.assertFalse(payload["dry_run"])
            self.assertEqual(len(payload["records"]), 1)
            record = payload["records"][0]
            self.assertEqual(record["project"], "app")
            self.assertEqual(record["strategy"], "archive")
            self.assertTrue(record["archive"])
            self.assertEqual(len(payload["manifests"]), 1)

    def test_backup_json_rejects_keep(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            code, out, err = run_cli(
                "backup",
                str(project),
                "--backup-dest",
                str(root / "backups"),
                "--keep",
                "1",
                "--json",
            )
            self.assertEqual(code, 1)
            self.assertIn("--json cannot be combined with --keep", err)
            self.assertEqual(out, "")

    def test_backup_dry_run_json_outputs_plans(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            code, out, err = run_cli(
                "backup",
                str(project),
                "--backup-dest",
                str(root / "backups"),
                "--always-archive",
                "--dry-run",
                "--json",
            )
            self.assertEqual(code, 0, err)
            payload = json.loads(out)
            self.assertTrue(payload["dry_run"])
            self.assertEqual(len(payload["plans"]), 1)
            plan = payload["plans"][0]
            self.assertEqual(plan["project"], "app")
            self.assertEqual(plan["strategy"], "archive")
            self.assertTrue(plan["archive"])
            self.assertFalse(plan["refused"])
            self.assertEqual(len(payload["manifests"]), 1)

    def test_backup_dry_run_json_marks_refused_plans(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            (project / "ok.txt").write_text("hello\n", encoding="utf-8")

            with mock.patch(
                "proj_janitor.cli.available_disk_bytes",
                return_value=0,
            ):
                code, out, err = run_cli(
                    "backup",
                    str(project),
                    "--backup-dest",
                    str(root / "backups"),
                    "--always-archive",
                    "--dry-run",
                    "--json",
                    "--check-space",
                )

            self.assertNotEqual(code, 0, err)
            payload = json.loads(out)
            plan = payload["plans"][0]
            self.assertTrue(plan["refused"])
            self.assertIn("not enough free space", err)

    def test_backup_check_space_dry_run_refuses_when_disk_full(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            (project / "ok.txt").write_text("hello\n", encoding="utf-8")
            dest = root / "backups"

            with mock.patch(
                "proj_janitor.cli.available_disk_bytes",
                return_value=0,
            ):
                code, _out, err = run_cli(
                    "backup",
                    str(project),
                    "--backup-dest",
                    str(dest),
                    "--always-archive",
                    "--dry-run",
                    "--check-space",
                )

            self.assertNotEqual(code, 0, err)
            self.assertIn(
                "warning: --check-space refuses archive backups when free disk space "
                "is below the uncompressed size estimate",
                err,
            )
            self.assertIn("not enough free space", err)
            self.assertFalse(dest.exists())

    def test_backup_warns_when_check_space(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_pushed_repo(root)
            dest = root / "backups"

            code, out, err = run_cli(
                "backup",
                str(root),
                "--backup-dest",
                str(dest),
                "--always-archive",
                "--check-space",
                "--dry-run",
            )
            self.assertEqual(code, 0, err)
            self.assertIn("[archive] app:", out)
            self.assertIn(
                "warning: --check-space refuses archive backups when free disk space "
                "is below the uncompressed size estimate",
                err,
            )
            self.assertFalse(dest.exists())

            code, out, err = run_cli(
                "backup",
                str(root),
                "--backup-dest",
                str(dest),
                "--always-archive",
                "--dry-run",
            )
            self.assertEqual(code, 0, err)
            self.assertNotIn("refuses archive backups when free disk space", err)

    def test_backup_progress_dry_run_estimates_pack_size(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            (project / "ok.txt").write_text("hello\n", encoding="utf-8")
            dest = root / "backups"

            code, out, err = run_cli(
                "backup",
                str(project),
                "--backup-dest",
                str(dest),
                "--always-archive",
                "--dry-run",
                "--progress",
            )

            self.assertEqual(code, 0, err)
            self.assertIn("progress: would backup 1 project(s)", err)
            self.assertIn("would pack", err)
            self.assertIn("files", err)
            self.assertIn("after excludes", err)
            self.assertFalse(dest.exists())

    @unittest.skipUnless(GIT_AVAILABLE, "git is required")
    def test_backup_progress_reports_git_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_pushed_repo(root)
            git(project, "switch", "-c", "feature/local")
            (project / "feature.py").write_text("local history\n", encoding="utf-8")
            git(project, "add", "feature.py")
            git(project, "commit", "-m", "local-only commit")
            dest = root / "backups"

            code, out, err = run_cli(
                "backup",
                str(project),
                "--backup-dest",
                str(dest),
                "--progress",
            )
            self.assertEqual(code, 0, out + err)
            self.assertIn("[git-bundle]", out)
            self.assertIn(f"progress: {project.name}: creating git bundle", err)
            self.assertRegex(
                err, rf"progress: {re.escape(project.name)}: git bundle done \(\d+s\)"
            )

    def test_backup_progress_reports_per_project(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = make_project(root)
            (first / "ok.txt").write_text("a\n", encoding="utf-8")
            second = root / "other"
            second.mkdir()
            (second / "Cargo.toml").write_text("", encoding="utf-8")
            (second / "ok.txt").write_text("b\n", encoding="utf-8")
            dest = root / "backups"

            code, out, err = run_cli(
                "backup",
                str(first),
                str(second),
                "--backup-dest",
                str(dest),
                "--always-archive",
                "--progress",
            )
            self.assertEqual(code, 0, out + err)
            self.assertIn("progress: backing up 1/2:", err)
            self.assertIn("progress: backing up 2/2:", err)
            self.assertRegex(
                err, r"progress: done, backed up 2, failed 0 \(\d+s\)"
            )

    def test_init_json_outputs_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            code, out, err = run_cli("init", "--dir", str(directory), "--json")
            self.assertEqual(code, 0, err)
            payload = json.loads(out)
            self.assertEqual(payload["written"], True)
            self.assertEqual(
                Path(payload["path"]), directory / ".proj-janitor.toml"
            )
            self.assertTrue((directory / ".proj-janitor.toml").is_file())

    def test_init_writes_starter_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            code, out, err = run_cli("init", "--dir", str(root))
            self.assertEqual(code, 0, err)
            config_path = root / ".proj-janitor.toml"
            self.assertIn(f"Wrote {config_path}", out)
            text = config_path.read_text(encoding="utf-8")
            self.assertIn("[backup]", text)
            self.assertIn("[clean]", text)
            self.assertIn("[scan]", text)
            self.assertIn("[restore]", text)
            self.assertIn("Generated by `projjan init`", text)
            self.assertIn("Security recommendations", text)
            self.assertIn("check_remote = true", text)
            self.assertIn(
                "--fail-on-remote-moved hard-fails when check-remote finds no matching",
                text,
            )
            self.assertIn(
                "--fail-on-remote-skipped hard-fails when check-remote skips credentialed",
                text,
            )
            self.assertIn("require_dest = true", text)
            self.assertIn(
                "--require-dest refuses restore without an explicit --dest",
                text,
            )
            self.assertIn(
                "--allowed-root restricts targets to whitelist roots",
                text,
            )
            self.assertIn("fail_on_insecure_dest = true", text)
            self.assertIn(
                "--fail-on-insecure-dest refuses group/other-accessible dest dirs",
                text,
            )
            self.assertIn("checkout_branch = true", text)
            self.assertIn(
                "--checkout-branch creates/resets the local branch via checkout -B",
                text,
            )
            self.assertIn("check_space = false", text)
            self.assertIn("[restore].check_space = true", text)
            self.assertIn("keep_replaced = true", text)
            self.assertIn("rollback_on_error = true", text)
            self.assertIn("--skip-existing", text)
            self.assertIn("--no-verify", text)
            self.assertIn("--include-unmarked", text)
            self.assertIn(
                "--include-unmarked treats unmarked ROOT dirs as projects themselves",
                text,
            )
            self.assertIn("--always-archive", text)
            self.assertIn(
                "--always-archive forces a local archive for every project",
                text,
            )
            self.assertIn("--exclude-git-metadata", text)
            self.assertIn("--incremental", text)
            self.assertIn("--include-artifacts", text)
            self.assertIn("encrypted archives need the same passphrase", text)
            self.assertIn("--keep permanently deletes older manifests", text)
            self.assertIn(
                "--exclude-secrets omits secret paths from archives", text
            )
            self.assertIn(
                "--fail-on-secrets refuses archives that contain", text
            )
            self.assertIn(
                "--check-space refuses archives when free disk is below", text
            )
            self.assertIn(
                "decrypting archives needs the matching backup passphrase", text
            )
            self.assertIn("--keep-replaced renames replaced targets aside", text)
            self.assertIn(
                "--rollback-on-error undoes successful restores", text
            )
            self.assertIn("clean/prune", text)

            code, out, err = run_cli("init", "--dir", str(root))
            self.assertEqual(code, 1, out)
            self.assertIn("config already exists", err)
            self.assertIn("--force", err)

            code, out, err = run_cli("init", "--dir", str(root), "--force")
            self.assertEqual(code, 0, err)
            self.assertIn(f"Wrote {config_path}", out)

    def test_archive_backup_exclude_secrets_omits_secret_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            (project / ".env").write_text("TOKEN=secret\n", encoding="utf-8")
            (project / "ok.txt").write_text("ok\n", encoding="utf-8")
            dest = root / "backups"

            code, out, err = run_cli(
                "backup",
                str(project),
                "--backup-dest",
                str(dest),
                "--always-archive",
                "--exclude-secrets",
            )

            self.assertEqual(code, 0, err)
            self.assertIn(
                "warning: --exclude-secrets omits common secret paths from archives",
                err,
            )
            self.assertIn("excluding secret paths", err)
            self.assertIn(".env", err)
            manifests = list((dest / "app").glob("manifest-*.json"))
            self.assertTrue(manifests)

            archive = next((dest / "app").glob("*.tar.gz"))
            with tarfile.open(archive, "r:gz") as tf:
                names = tf.getnames()
            self.assertTrue(any(n.endswith("ok.txt") for n in names), names)
            self.assertFalse(any(n.endswith(".env") for n in names), names)

    def test_backup_warns_when_excluding_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_pushed_repo(root)
            dest = root / "backups"

            code, out, err = run_cli(
                "backup",
                str(root),
                "--backup-dest",
                str(dest),
                "--always-archive",
                "--exclude-secrets",
                "--dry-run",
            )
            self.assertEqual(code, 0, err)
            self.assertIn("[archive] app:", out)
            self.assertIn(
                "warning: --exclude-secrets omits common secret paths from archives",
                err,
            )
            self.assertIn("restored projects will not include those files", err)
            self.assertFalse(dest.exists())

            code, out, err = run_cli(
                "backup",
                str(root),
                "--backup-dest",
                str(dest),
                "--always-archive",
                "--dry-run",
            )
            self.assertEqual(code, 0, err)
            self.assertNotIn("omits common secret paths from archives", err)

    def test_backup_warns_when_fail_on_insecure_dest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_pushed_repo(root)
            dest = root / "backups"

            code, out, err = run_cli(
                "backup",
                str(root),
                "--backup-dest",
                str(dest),
                "--always-archive",
                "--fail-on-insecure-dest",
                "--dry-run",
            )
            self.assertEqual(code, 0, err)
            self.assertIn("[archive] app:", out)
            self.assertIn(
                "warning: --fail-on-insecure-dest refuses destinations with "
                "group/other access on Unix",
                err,
            )
            self.assertFalse(dest.exists())

            code, out, err = run_cli(
                "backup",
                str(root),
                "--backup-dest",
                str(dest),
                "--always-archive",
                "--dry-run",
            )
            self.assertEqual(code, 0, err)
            self.assertNotIn("refuses destinations with group/other access", err)

    def test_restore_warns_when_fail_on_remote_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            from tests.test_restore import archive_backup, write_manifest

            _, _, record = archive_backup(root / "a", "app")
            manifest = write_manifest(root / "manifest.json", [record])
            restored = root / "restored"

            code, out, err = run_cli(
                "restore",
                str(manifest),
                "--dest",
                str(restored),
                "--fail-on-remote-skipped",
                "--dry-run",
            )
            self.assertEqual(code, 0, out + err)
            self.assertIn(
                "warning: --fail-on-remote-skipped hard-fails when --check-remote skips "
                "a remote due to credentials/query/fragment in the URL",
                err,
            )
            self.assertFalse(restored.exists())

            code, out, err = run_cli(
                "restore",
                str(manifest),
                "--dest",
                str(restored),
                "--dry-run",
            )
            self.assertEqual(code, 0, out + err)
            self.assertNotIn("hard-fails when --check-remote skips", err)

    def test_verify_warns_when_fail_on_remote_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            from tests.test_restore import archive_backup, write_manifest

            _, _, record = archive_backup(root / "a", "app")
            manifest = write_manifest(root / "manifest.json", [record])

            code, out, err = run_cli(
                "verify",
                str(manifest),
                "--fail-on-remote-skipped",
            )
            self.assertEqual(code, 0, out + err)
            self.assertIn(
                "warning: --fail-on-remote-skipped hard-fails when --check-remote skips "
                "a remote due to credentials/query/fragment in the URL",
                err,
            )

            code, out, err = run_cli("verify", str(manifest))
            self.assertEqual(code, 0, out + err)
            self.assertNotIn("hard-fails when --check-remote skips", err)

    def test_restore_warns_when_fail_on_remote_moved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            from tests.test_restore import archive_backup, write_manifest

            _, _, record = archive_backup(root / "a", "app")
            manifest = write_manifest(root / "manifest.json", [record])
            restored = root / "restored"

            code, out, err = run_cli(
                "restore",
                str(manifest),
                "--dest",
                str(restored),
                "--fail-on-remote-moved",
                "--dry-run",
            )
            self.assertEqual(code, 0, out + err)
            self.assertIn(
                "warning: --fail-on-remote-moved hard-fails when --check-remote finds "
                "no remote ref for the recorded commit",
                err,
            )
            self.assertFalse(restored.exists())

            code, out, err = run_cli(
                "restore",
                str(manifest),
                "--dest",
                str(restored),
                "--dry-run",
            )
            self.assertEqual(code, 0, out + err)
            self.assertNotIn("hard-fails when --check-remote finds", err)

    def test_verify_warns_when_fail_on_remote_moved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            from tests.test_restore import archive_backup, write_manifest

            _, _, record = archive_backup(root / "a", "app")
            manifest = write_manifest(root / "manifest.json", [record])

            code, out, err = run_cli(
                "verify",
                str(manifest),
                "--fail-on-remote-moved",
            )
            self.assertEqual(code, 0, out + err)
            self.assertIn(
                "warning: --fail-on-remote-moved hard-fails when --check-remote finds "
                "no remote ref for the recorded commit",
                err,
            )

            code, out, err = run_cli("verify", str(manifest))
            self.assertEqual(code, 0, out + err)
            self.assertNotIn("hard-fails when --check-remote finds", err)

    def test_restore_warns_when_fail_on_insecure_dest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            if os.name == "posix":
                root.chmod(0o700)
            from tests.test_restore import archive_backup, write_manifest

            _, _, record = archive_backup(root / "a", "app")
            manifest = write_manifest(root / "manifest.json", [record])
            restored = root / "restored"

            code, out, err = run_cli(
                "restore",
                str(manifest),
                "--dest",
                str(restored),
                "--fail-on-insecure-dest",
                "--dry-run",
            )
            self.assertEqual(code, 0, out + err)
            self.assertIn(
                "warning: --fail-on-insecure-dest refuses destinations with "
                "group/other access on Unix",
                err,
            )
            self.assertFalse(restored.exists())

            code, out, err = run_cli(
                "restore",
                str(manifest),
                "--dest",
                str(restored),
                "--dry-run",
            )
            self.assertEqual(code, 0, out + err)
            self.assertNotIn("refuses destinations with group/other access", err)

    def test_backup_warns_when_fail_on_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_pushed_repo(root)
            dest = root / "backups"

            code, out, err = run_cli(
                "backup",
                str(root),
                "--backup-dest",
                str(dest),
                "--always-archive",
                "--fail-on-secrets",
                "--dry-run",
            )
            self.assertEqual(code, 0, err)
            self.assertIn("[archive] app:", out)
            self.assertIn(
                "warning: --fail-on-secrets refuses archive backups that contain "
                "common secret paths",
                err,
            )
            self.assertFalse(dest.exists())

            code, out, err = run_cli(
                "backup",
                str(root),
                "--backup-dest",
                str(dest),
                "--always-archive",
                "--fail-on-secrets",
                "--exclude-secrets",
                "--dry-run",
            )
            self.assertEqual(code, 0, err)
            self.assertNotIn("refuses archive backups that contain", err)
            self.assertIn(
                "warning: --exclude-secrets omits common secret paths from archives",
                err,
            )

            code, out, err = run_cli(
                "backup",
                str(root),
                "--backup-dest",
                str(dest),
                "--always-archive",
                "--dry-run",
            )
            self.assertEqual(code, 0, err)
            self.assertNotIn("refuses archive backups that contain", err)

    def test_archive_backup_fail_on_secrets_refuses_and_writes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            (project / ".env").write_text("TOKEN=secret\n", encoding="utf-8")
            dest = root / "backups"

            code, out, err = run_cli(
                "backup",
                str(project),
                "--backup-dest",
                str(dest),
                "--always-archive",
                "--fail-on-secrets",
            )

            self.assertEqual(code, 1, out + err)
            self.assertIn(
                "warning: --fail-on-secrets refuses archive backups that contain "
                "common secret paths",
                err,
            )
            self.assertIn("refusing backup", err)
            self.assertIn(".env", err)
            self.assertFalse((dest / "app").exists())

    @unittest.skipUnless(os.name != "nt", "colon filenames are not creatable on Windows")
    def test_archive_backup_preflight_lists_unsafe_colon_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            nested = project / "src" / "core" / "prelink"
            nested.mkdir(parents=True)
            (nested / "link.rs:25:5").write_text("", encoding="utf-8")
            (nested / "mod.rs:1:1").write_text("", encoding="utf-8")
            dest = root / "backups"

            code, out, err = run_cli(
                "backup",
                str(project),
                "--backup-dest",
                str(dest),
                "--always-archive",
            )

            self.assertEqual(code, 1, out + err)
            self.assertIn("unsafe paths", err)
            self.assertIn("link.rs:25:5", err)
            self.assertIn("mod.rs:1:1", err)
            self.assertIn("remove or rename", err)
            self.assertFalse((dest / "app").exists())

            dry_code, dry_out, dry_err = run_cli(
                "backup",
                str(project),
                "--backup-dest",
                str(dest),
                "--always-archive",
                "--dry-run",
            )
            self.assertEqual(dry_code, 1, dry_out + dry_err)
            self.assertIn("unsafe paths", dry_err)
            self.assertIn("link.rs:25:5", dry_err)

    def test_archive_backup_fail_on_secrets_defaults_from_config_and_cli_overrides(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            (project / ".env").write_text("TOKEN=secret\n", encoding="utf-8")
            dest = root / "backups"
            config = root / "cfg.toml"
            config.write_text("[backup]\nfail_on_secrets = true\n", encoding="utf-8")

            code, out, err = run_cli(
                "backup",
                str(project),
                "--backup-dest",
                str(dest),
                "--always-archive",
                "--config",
                str(config),
            )
            self.assertEqual(code, 1, out + err)
            self.assertIn("refusing backup", err)
            self.assertFalse((dest / "app").exists())

            code, out, err = run_cli(
                "backup",
                str(project),
                "--backup-dest",
                str(dest),
                "--always-archive",
                "--config",
                str(config),
                "--no-fail-on-secrets",
            )
            self.assertEqual(code, 0, err)
            self.assertIn("archive may include secrets", err)
            self.assertTrue(list((dest / "app").glob("manifest-*.json")))

    def test_backup_dest_option_overrides_config_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            config = root / "cfg.toml"
            config_dest = root / "config-backups"
            cli_dest = root / "cli-backups"
            config.write_text(
                f'[backup]\ndest = "{config_dest.as_posix()}"\n', encoding="utf-8"
            )

            with mock.patch.dict("os.environ", {}, clear=True):
                code, out, err = run_cli(
                    "backup",
                    str(project),
                    "--config",
                    str(config),
                    "--backup-dest",
                    str(cli_dest),
                )

            self.assertEqual(code, 0, err)
            self.assertTrue(list((cli_dest / "app").glob("manifest-*.json")))
            self.assertFalse(config_dest.exists())

    def test_backup_excludes_patterns_from_config_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            config = root / "cfg.toml"
            dest = root / "config-backups"
            config.write_text(
                f'[backup]\ndest = "{dest.as_posix()}"\n'
                'exclude = ["node_modules"]\n',
                encoding="utf-8",
            )

            with mock.patch.dict("os.environ", {}, clear=True):
                code, out, err = run_cli(
                    "backup", str(project), "--config", str(config)
                )

            self.assertEqual(code, 0, err)
            archives = list((dest / "app").glob("app-*.tar.gz"))
            self.assertEqual(len(archives), 1)
            with tarfile.open(archives[0], "r:gz") as tf:
                names = tf.getnames()
            self.assertTrue(any(n.endswith("main.py") for n in names))
            self.assertTrue(any(n.endswith("pyproject.toml") for n in names))
            self.assertFalse(any("node_modules" in n for n in names))

    def test_backup_incremental_creates_delta_and_restore_reconstructs_tree(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            backup_dest = root / "backups"

            code, out, err = run_cli(
                "backup", str(project), "--backup-dest", str(backup_dest)
            )
            self.assertEqual(code, 0, err)
            manifests = list((backup_dest / "app").glob("manifest-*.json"))
            self.assertEqual(len(manifests), 1)

            (project / "main.py").write_text("print('bye')\n", encoding="utf-8")
            (project / "new.txt").write_text("new content", encoding="utf-8")
            (project / "node_modules" / "pkg" / "index.js").unlink()

            code, out, err = run_cli(
                "backup",
                str(project),
                "--backup-dest",
                str(backup_dest),
                "--incremental",
            )
            self.assertEqual(code, 0, err)
            manifests = list((backup_dest / "app").glob("manifest-*.json"))
            self.assertEqual(len(manifests), 2)
            # Select the newest by modification time (the delta), not by name:
            # a same-second backup gets a "-N" counter suffix that sorts
            # lexicographically before the plain "manifest-{stamp}.json".
            delta_manifest = max(manifests, key=lambda p: p.stat().st_mtime)
            document = json.loads(delta_manifest.read_text(encoding="utf-8"))
            record = document["records"][0]
            self.assertIn("incremental", record)
            self.assertIsInstance(record["incremental"]["base"], str)
            self.assertIn("inventory", record)
            inventory_paths = {item["path"] for item in record["inventory"]}
            self.assertIn("new.txt", inventory_paths)
            # Incremental inventories are full snapshots, not just the delta.
            self.assertIn("main.py", inventory_paths)

            restored = root / "restored"
            code, out, err = run_cli(
                "restore", str(delta_manifest), "--dest", str(restored)
            )
            self.assertEqual(code, 0, err)
            restored_project = restored / "app"
            self.assertEqual(
                (restored_project / "main.py").read_text(encoding="utf-8"),
                "print('bye')\n",
            )
            self.assertEqual(
                (restored_project / "new.txt").read_text(encoding="utf-8"),
                "new content",
            )
            self.assertFalse(
                (restored_project / "node_modules" / "pkg" / "index.js").exists()
            )
            self.assertTrue((restored_project / "pyproject.toml").exists())

    def test_retention_keeps_whole_incremental_chain_together(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            backup_dest = root / "backups"

            code, out, err = run_cli(
                "backup", str(project), "--backup-dest", str(backup_dest)
            )
            self.assertEqual(code, 0, err)
            for _ in range(3):
                code, out, err = run_cli(
                    "backup",
                    str(project),
                    "--backup-dest",
                    str(backup_dest),
                    "--incremental",
                )
                self.assertEqual(code, 0, err)
            self.assertEqual(
                len(list((backup_dest / "app").glob("manifest-*.json"))), 4
            )

            code, out, err = run_cli(
                "backup",
                str(project),
                "--backup-dest",
                str(backup_dest),
                "--incremental",
                "--keep",
                "1",
                "--yes",
            )
            self.assertEqual(code, 0, err)
            self.assertEqual(
                len(list((backup_dest / "app").glob("manifest-*.json"))), 5
            )

    def test_prune_uses_keep_from_config_file_and_cli_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            backup_dest = root / "backups"
            project_backup = backup_dest / "app"
            project_backup.mkdir(parents=True)
            manifest = project_backup / "manifest-20261101-100000.json"
            archive = project_backup / "app-20261101-100000.tar.gz"
            archive.write_bytes(b"old backup")
            manifest.write_text(
                json.dumps(
                    {
                        "schema_version": 2,
                        "records": [
                            {
                                "project": "app",
                                "strategy": "archive",
                                "archive": str(archive),
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            config = root / "cfg.toml"
            config.write_text("[prune]\nkeep = 1\n", encoding="utf-8")

            code, out, err = run_cli(
                "prune", str(backup_dest), "--config", str(config), "--json"
            )
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)["keep"], 1)

            code, out, err = run_cli(
                "prune",
                str(backup_dest),
                "--config",
                str(config),
                "--keep",
                "5",
                "--json",
            )
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)["keep"], 5)

    def test_prune_progress_reports_deletion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            backup_dest = root / "backups"
            project_backup = backup_dest / "app"
            project_backup.mkdir(parents=True)
            for stamp in ("20261101-100000", "20261102-100000"):
                archive = project_backup / f"app-{stamp}.tar.gz"
                archive.write_bytes(b"backup")
                (project_backup / f"manifest-{stamp}.json").write_text(
                    json.dumps(
                        {
                            "schema_version": 2,
                            "records": [
                                {
                                    "project": "app",
                                    "strategy": "archive",
                                    "archive": str(archive),
                                }
                            ],
                        }
                    ),
                    encoding="utf-8",
                )
            code, out, err = run_cli(
                "prune",
                str(backup_dest),
                "--keep",
                "1",
                "--apply",
                "--yes",
                "--progress",
            )
            self.assertEqual(code, 0, out + err)
            self.assertIn("progress: pruning ", err)
            self.assertIn("progress: deleting 1/", err)
            self.assertRegex(err, r"progress: done, deleted \d+ \(\d+s\)")

    def test_prune_requires_keep_without_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            backup_dest = root / "backups"
            (backup_dest / "app").mkdir(parents=True)

            code, out, err = run_cli("prune", str(backup_dest))
            self.assertEqual(code, 1)
            self.assertIn("configure [prune].keep", err)


@unittest.skipUnless(GIT_AVAILABLE, "git is not available")
class GitCliTests(unittest.TestCase):
    def test_credentialed_submodule_url_blocks_automatic_archive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_pushed_repo(root)
            (project / ".gitmodules").write_text(
                '[submodule "private"]\n'
                "\tpath = vendor/private\n"
                "\turl = https://alice:submodule-secret@github.com/acme/private.git\n",
                encoding="utf-8",
            )
            git(project, "add", ".gitmodules")
            git(project, "commit", "-m", "configure submodule")
            git(project, "update-ref", "refs/remotes/origin/main", "HEAD")

            dry_dest = root / "dry-backups"
            code, out, err = run_cli(
                "backup",
                str(project),
                "--backup-dest",
                str(dry_dest),
                "--dry-run",
            )
            self.assertEqual(code, 1)
            self.assertIn(
                "[error] app: submodule URL contains credentials or query data",
                out,
            )
            self.assertNotIn("submodule-secret", out + err)
            self.assertNotIn(".tar.gz", out)
            self.assertNotIn("Manifests would be", out)
            self.assertFalse(dry_dest.exists())

            backup_dest = root / "backups"
            code, out, err = run_cli(
                "backup",
                str(project),
                "--backup-dest",
                str(backup_dest),
            )
            self.assertEqual(code, 1)
            self.assertIn("submodule URL contains credentials or query data", err)
            self.assertNotIn("submodule-secret", out + err)
            self.assertFalse((backup_dest / "app").exists())

    def test_backup_dry_run_shows_git_strategy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_pushed_repo(root)
            dest = root / "backups"

            code, out, err = run_cli(
                "backup",
                str(root),
                "--backup-dest",
                str(dest),
                "--dry-run",
            )

            self.assertEqual(code, 0)
            self.assertIn("Dry run", out)
            self.assertIn("[git] app:", out)
            self.assertIn("https://github.com/acme/app.git", out)
            self.assertIn(
                "warning: 1 project will use git-only metadata (no local archive)",
                err,
            )
            self.assertIn("pass --always-archive", err)
            self.assertFalse(dest.exists())

    def test_backup_dry_run_redacts_credentials(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_pushed_repo(root)
            git(
                project,
                "remote",
                "set-url",
                "origin",
                "https://user:secret-token@github.com/acme/app.git",
            )
            dest = root / "backups"

            code, out, _ = run_cli(
                "backup",
                str(root),
                "--backup-dest",
                str(dest),
                "--dry-run",
            )

            self.assertEqual(code, 0)
            self.assertIn("[git] app:", out)
            self.assertIn("https://github.com/acme/app.git", out)
            self.assertNotIn("secret-token", out)

    def test_backup_records_git_strategy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_pushed_repo(root)
            dest = root / "backups"
            head = git(project, "rev-parse", "HEAD")

            code, out, err = run_cli(
                "backup",
                str(root),
                "--backup-dest",
                str(dest),
            )

            self.assertEqual(code, 0)
            self.assertIn("[git] app:", out)
            self.assertNotIn("[archive]", out)
            self.assertIn(
                "warning: 1 project will use git-only metadata (no local archive)",
                err,
            )

            manifest_path = next(dest.glob("*/manifest-*.json"))
            manifest = json.loads(
                manifest_path.read_text(encoding="utf-8"),
            )
            entry = manifest["records"][0]
            self.assertEqual(entry["strategy"], "git")
            self.assertEqual(entry["commit"], head)
            self.assertEqual(
                entry["remote_url"],
                "https://github.com/acme/app.git",
            )

    def test_always_archive_flag_forces_archive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_pushed_repo(root)
            dest = root / "backups"

            code, out, err = run_cli(
                "backup",
                str(root),
                "--backup-dest",
                str(dest),
                "--always-archive",
            )

            self.assertEqual(code, 0)
            self.assertIn("[archive] app:", out)
            self.assertNotIn("will use git-only metadata", err)

            manifest_path = next(dest.glob("*/manifest-*.json"))
            manifest = json.loads(
                manifest_path.read_text(encoding="utf-8"),
            )
            self.assertTrue(manifest["always_archive"])
            self.assertEqual(
                manifest["records"][0]["fallback_reason"],
                "always_archive",
            )

    def test_backup_warns_when_excluding_git_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_pushed_repo(root)
            dest = root / "backups"

            code, out, err = run_cli(
                "backup",
                str(root),
                "--backup-dest",
                str(dest),
                "--always-archive",
                "--exclude-git-metadata",
                "--dry-run",
            )

            self.assertEqual(code, 0, err)
            self.assertIn("[archive] app:", out)
            self.assertIn(
                "warning: --exclude-git-metadata omits .git from archives",
                err,
            )
            self.assertIn(
                "restore will have no Git history, branches, tags, or remotes",
                err,
            )
            self.assertFalse(dest.exists())

            code, out, err = run_cli(
                "backup",
                str(root),
                "--backup-dest",
                str(dest),
                "--always-archive",
                "--dry-run",
            )
            self.assertEqual(code, 0, err)
            self.assertNotIn("--exclude-git-metadata omits .git", err)

    def test_backup_warns_when_using_incremental(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_pushed_repo(root)
            dest = root / "backups"

            code, out, err = run_cli(
                "backup",
                str(root),
                "--backup-dest",
                str(dest),
                "--always-archive",
                "--incremental",
                "--dry-run",
            )

            self.assertEqual(code, 0, err)
            self.assertIn("[archive] app:", out)
            self.assertIn(
                "warning: --incremental creates delta snapshots that need their base chain",
                err,
            )
            self.assertIn("keep the whole chain when pruning", err)
            self.assertFalse(dest.exists())

            code, out, err = run_cli(
                "backup",
                str(root),
                "--backup-dest",
                str(dest),
                "--always-archive",
                "--dry-run",
            )
            self.assertEqual(code, 0, err)
            self.assertNotIn("--incremental creates delta snapshots", err)

    def test_backup_warns_when_including_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_pushed_repo(root)
            dest = root / "backups"

            code, out, err = run_cli(
                "backup",
                str(root),
                "--backup-dest",
                str(dest),
                "--include-artifacts",
                "--dry-run",
            )

            self.assertEqual(code, 0, err)
            self.assertIn("[archive] app:", out)
            self.assertIn(
                "warning: --include-artifacts archives build caches and dependency trees",
                err,
            )
            self.assertIn("backups may be much larger", err)
            self.assertFalse(dest.exists())

            code, out, err = run_cli(
                "backup",
                str(root),
                "--backup-dest",
                str(dest),
                "--always-archive",
                "--dry-run",
            )
            self.assertEqual(code, 0, err)
            self.assertNotIn("--include-artifacts archives build caches", err)
            self.assertIn(
                "warning: --always-archive forces a local archive for every project",
                err,
            )

    def test_backup_warns_when_always_archive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_pushed_repo(root)
            dest = root / "backups"

            code, out, err = run_cli(
                "backup",
                str(root),
                "--backup-dest",
                str(dest),
                "--always-archive",
                "--dry-run",
            )
            self.assertEqual(code, 0, err)
            self.assertIn("[archive] app:", out)
            self.assertIn(
                "warning: --always-archive forces a local archive for every project",
                err,
            )
            self.assertIn("skips git-only metadata", err)
            self.assertFalse(dest.exists())

            code, out, err = run_cli(
                "backup",
                str(root),
                "--backup-dest",
                str(dest),
                "--dry-run",
            )
            self.assertEqual(code, 0, err)
            self.assertNotIn(
                "--always-archive forces a local archive for every project", err
            )

    @unittest.skipUnless(shutil.which("openssl"), "openssl is not available")
    def test_backup_warns_when_encrypting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_pushed_repo(root)
            dest = root / "backups"
            passphrase = root / "pass.txt"
            passphrase.write_text("test-passphrase\n", encoding="utf-8")
            if os.name == "posix":
                passphrase.chmod(0o600)

            code, out, err = run_cli(
                "backup",
                str(root),
                "--backup-dest",
                str(dest),
                "--always-archive",
                "--encrypt-passphrase-file",
                str(passphrase),
                "--dry-run",
            )
            self.assertEqual(code, 0, err)
            self.assertIn("[archive] app:", out)
            self.assertIn(
                "warning: encrypted backups require the same passphrase for restore/verify",
                err,
            )
            self.assertIn("keep the passphrase file available and private", err)
            self.assertFalse(dest.exists())

            code, out, err = run_cli(
                "backup",
                str(root),
                "--backup-dest",
                str(dest),
                "--always-archive",
                "--dry-run",
            )
            self.assertEqual(code, 0, err)
            self.assertNotIn(
                "encrypted backups require the same passphrase",
                err,
            )

    def test_verify_check_remote_reports_refs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_pushed_repo(root)
            remote = root / "app-remote.git"
            head = git(project, "rev-parse", "HEAD")
            manifest = write_git_manifest(root, project, remote, head)

            code, out, err = run_cli("verify", str(manifest), "--check-remote")

            self.assertEqual(code, 0, err)
            self.assertIn(
                f"commit {head[:12]} is at refs/heads/main on {remote}", out
            )

            code, out, err = run_cli(
                "verify", str(manifest), "--check-remote", "--json"
            )

            self.assertEqual(code, 0, err)
            result = json.loads(out)["projects"][0]
            self.assertEqual(result["status"], "remote-verified")
            self.assertEqual(result["remote"]["refs"], ["refs/heads/main"])

    def test_verify_check_remote_defaults_from_config_and_cli_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_pushed_repo(root)
            remote = root / "app-remote.git"
            head = git(project, "rev-parse", "HEAD")
            manifest = write_git_manifest(root, project, remote, head)
            config = root / "proj.toml"
            config.write_text("[verify]\ncheck_remote = true\n", encoding="utf-8")

            code, out, err = run_cli(
                "verify", str(manifest), "--config", str(config), "--json"
            )
            self.assertEqual(code, 0, err)
            self.assertEqual(
                json.loads(out)["projects"][0]["status"], "remote-verified"
            )

            code, out, err = run_cli(
                "verify",
                str(manifest),
                "--config",
                str(config),
                "--no-check-remote",
                "--json",
            )
            self.assertEqual(code, 0, err)
            self.assertEqual(
                json.loads(out)["projects"][0]["status"], "metadata-only"
            )
            self.assertIn("was not remote-checked", err)
            self.assertIn("--check-remote", err)

    def test_restore_warns_when_git_records_keep_detached_head(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_pushed_repo(root)
            remote = root / "app-remote.git"
            head = git(project, "rev-parse", "HEAD")
            manifest = write_git_manifest(root, project, remote, head)
            restored = root / "restored"

            code, _out, err = run_cli(
                "restore",
                str(manifest),
                "--dest",
                str(restored),
                "--dry-run",
            )
            self.assertEqual(code, 0, err)
            self.assertIn(
                "warning: 1 git-only record will restore as detached HEAD",
                err,
            )
            self.assertIn("pass --checkout-branch", err)

            code, _out, err = run_cli(
                "restore",
                str(manifest),
                "--dest",
                str(restored),
                "--dry-run",
                "--checkout-branch",
            )
            self.assertEqual(code, 0, err)
            self.assertNotIn("will restore as detached HEAD", err)
            self.assertIn(
                "warning: 1 git-only record will restore via checkout -B",
                err,
            )
            self.assertIn("creates/resets the local branch", err)

    def test_restore_warns_when_checkout_branch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_pushed_repo(root)
            remote = root / "app-remote.git"
            head = git(project, "rev-parse", "HEAD")
            manifest = write_git_manifest(root, project, remote, head)
            restored = root / "restored"

            code, _out, err = run_cli(
                "restore",
                str(manifest),
                "--dest",
                str(restored),
                "--dry-run",
                "--checkout-branch",
            )
            self.assertEqual(code, 0, err)
            self.assertIn(
                "warning: 1 git-only record will restore via checkout -B",
                err,
            )
            self.assertIn("omit --checkout-branch for detached HEAD", err)

            code, _out, err = run_cli(
                "restore",
                str(manifest),
                "--dest",
                str(restored),
                "--dry-run",
            )
            self.assertEqual(code, 0, err)
            self.assertNotIn("will restore via checkout -B", err)
            self.assertIn("will restore as detached HEAD", err)

    def test_verify_and_restore_warn_when_git_records_skip_remote_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_pushed_repo(root)
            remote = root / "app-remote.git"
            head = git(project, "rev-parse", "HEAD")
            manifest = write_git_manifest(root, project, remote, head)
            restored = root / "restored"

            code, out, err = run_cli("verify", str(manifest), "--json")
            self.assertEqual(code, 0, err)
            self.assertEqual(
                json.loads(out)["projects"][0]["status"], "metadata-only"
            )
            self.assertIn(
                "warning: 1 git-only record was not remote-checked", err
            )

            code, out, err = run_cli(
                "restore",
                str(manifest),
                "--dest",
                str(restored),
                "--dry-run",
            )
            self.assertEqual(code, 0, err)
            self.assertIn(
                "warning: 1 git-only record was not remote-checked", err
            )

            code, _out, err = run_cli(
                "restore",
                str(manifest),
                "--dest",
                str(restored),
                "--dry-run",
                "--check-remote",
            )
            self.assertEqual(code, 0, err)
            self.assertNotIn("were not remote-checked", err)

    def test_verify_check_remote_exits_one_for_unreachable_remote(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_pushed_repo(root)
            head = git(project, "rev-parse", "HEAD")
            manifest = write_git_manifest(
                root, project, root / "gone.git", head
            )

            code, out, err = run_cli("verify", str(manifest), "--check-remote")

            self.assertEqual(code, 1)
            self.assertIn(f"remote ls-remote-failed for {root / 'gone.git'}", out)
            self.assertIn(
                "error: one or more remotes or LFS objects could not be verified",
                err,
            )

            code, out, err = run_cli(
                "verify", str(manifest), "--check-remote", "--json"
            )

            self.assertEqual(code, 1)
            self.assertEqual(
                json.loads(out)["projects"][0]["status"], "remote-unreachable"
            )
            self.assertIn(
                "one or more remotes or LFS objects could not be verified", err
            )

    def test_restore_check_remote_blocks_unreachable_remote(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_pushed_repo(root)
            head = git(project, "rev-parse", "HEAD")
            manifest = write_git_manifest(
                root, project, root / "gone.git", head
            )
            restored = root / "restored"

            code, out, err = run_cli(
                "restore",
                str(manifest),
                "--dest",
                str(restored),
                "--check-remote",
            )

            self.assertEqual(code, 1)
            self.assertIn(
                f"cannot restore {project.name}: remote {root / 'gone.git'} "
                "is unreachable",
                err,
            )
            self.assertFalse((restored / "app").exists())
            self.assertEqual(out, "")

    def test_restore_check_remote_proceeds_when_remote_reachable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_pushed_repo(root)
            head = git(project, "rev-parse", "HEAD")
            manifest = write_git_manifest(
                root, project, root / "app-remote.git", head
            )
            restored = root / "restored"

            code, out, err = run_cli(
                "restore",
                str(manifest),
                "--dest",
                str(restored),
                "--check-remote",
            )

            self.assertEqual(code, 0)
            self.assertIn("Restored 1 project(s)", out)
            self.assertIn(
                "warning: 1 git-only record will restore as detached HEAD",
                err,
            )
            self.assertNotIn("was not remote-checked", err)
            self.assertEqual(
                git(restored / "app", "rev-parse", "HEAD"), head
            )

    def test_verify_fail_on_remote_moved_exits_one(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_pushed_repo(root)
            remote = root / "app-remote.git"
            head = git(project, "rev-parse", "HEAD")
            (project / "later.py").write_text("print('later')\n", encoding="utf-8")
            git(project, "add", ".")
            git(project, "commit", "-q", "-m", "later")
            git(project, "push", "-q", str(remote), "main")
            manifest = write_git_manifest(root, project, remote, head)

            code, out, err = run_cli(
                "verify",
                str(manifest),
                "--check-remote",
                "--fail-on-remote-moved",
            )

            self.assertEqual(code, 1, err)
            self.assertIn(
                "warning: --fail-on-remote-moved hard-fails when --check-remote finds",
                err,
            )
            self.assertIn("no remote ref points at", out)
            self.assertIn(
                "error: one or more remotes have no ref matching the recorded commit",
                err,
            )

            code, _out, err = run_cli(
                "verify", str(manifest), "--check-remote"
            )
            self.assertEqual(code, 0, err)

    def test_restore_fail_on_remote_moved_blocks_before_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_pushed_repo(root)
            remote = root / "app-remote.git"
            head = git(project, "rev-parse", "HEAD")
            (project / "later.py").write_text("print('later')\n", encoding="utf-8")
            git(project, "add", ".")
            git(project, "commit", "-q", "-m", "later")
            git(project, "push", "-q", str(remote), "main")
            manifest = write_git_manifest(root, project, remote, head)
            restored = root / "restored"

            code, out, err = run_cli(
                "restore",
                str(manifest),
                "--dest",
                str(restored),
                "--check-remote",
                "--fail-on-remote-moved",
            )

            self.assertEqual(code, 1, err)
            self.assertIn(
                "warning: --fail-on-remote-moved hard-fails when --check-remote finds",
                err,
            )
            self.assertIn("has no ref matching commit", err)
            self.assertFalse((restored / "app").exists())
            self.assertEqual(out, "")

            code, out, err = run_cli(
                "restore",
                str(manifest),
                "--dest",
                str(restored),
                "--check-remote",
            )
            self.assertEqual(code, 0, err)
            self.assertIn("Restored 1 project(s)", out)

    def test_verify_fail_on_remote_skipped_exits_one(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_pushed_repo(root)
            head = git(project, "rev-parse", "HEAD")
            manifest = write_git_manifest(
                root,
                project,
                "https://user:token@github.com/acme/app.git",
                head,
            )

            code, out, err = run_cli(
                "verify",
                str(manifest),
                "--check-remote",
                "--fail-on-remote-skipped",
            )
            self.assertEqual(code, 1, err)
            self.assertIn(
                "warning: --fail-on-remote-skipped hard-fails when --check-remote skips",
                err,
            )
            self.assertIn("not contacted", out)
            self.assertIn(
                "error: one or more remotes were not checked "
                "(credentials/query/fragment in URL)",
                err,
            )
            self.assertNotIn("token", out + err)

            code, _out, err = run_cli(
                "verify", str(manifest), "--check-remote"
            )
            self.assertEqual(code, 0, err)

    def test_restore_fail_on_remote_skipped_blocks_before_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_pushed_repo(root)
            head = git(project, "rev-parse", "HEAD")
            manifest = write_git_manifest(
                root,
                project,
                "https://user:token@github.com/acme/app.git",
                head,
            )
            restored = root / "restored"

            code, out, err = run_cli(
                "restore",
                str(manifest),
                "--dest",
                str(restored),
                "--check-remote",
                "--fail-on-remote-skipped",
            )
            self.assertEqual(code, 1, err)
            self.assertIn(
                "warning: --fail-on-remote-skipped hard-fails when --check-remote skips",
                err,
            )
            self.assertIn("was not checked", err)
            self.assertNotIn("token", out + err)
            self.assertFalse((restored / "app").exists())
            self.assertEqual(out, "")


class VerifyFormattingTests(unittest.TestCase):
    commit = "a" * 40
    url = "https://github.com/acme/app.git"

    def test_verify_remote_line_without_remote(self) -> None:
        from proj_janitor.cli import _verify_remote_line

        line = _verify_remote_line(
            {"project": "app", "commit": self.commit, "status": "git-only"}
        )
        self.assertEqual(
            line,
            "[git] app: manifest metadata valid (commit aaaaaaaaaaaa)",
        )

    def test_verify_remote_line_statuses_and_overflow(self) -> None:
        from proj_janitor.cli import _verify_remote_line

        verified = _verify_remote_line(
            {
                "project": "app",
                "commit": self.commit,
                "status": "remote-verified",
                "remote": {
                    "url": self.url,
                    "refs": [
                        "refs/heads/main",
                        "refs/tags/v1",
                        "refs/heads/dev",
                        "refs/tags/v2",
                    ],
                },
            }
        )
        self.assertIn("(+1 more)", verified)
        self.assertIn("refs/heads/main", verified)

        moved = _verify_remote_line(
            {
                "project": "app",
                "commit": self.commit,
                "status": "remote-moved",
                "remote": {"url": self.url},
            }
        )
        self.assertIn("no remote ref points at commit", moved)

        unreachable = _verify_remote_line(
            {
                "project": "app",
                "commit": self.commit,
                "status": "remote-unreachable",
                "remote": {"url": self.url, "reason": "timed out"},
            }
        )
        self.assertIn("remote timed out for", unreachable)

        lfs_unavailable = _verify_remote_line(
            {
                "project": "app",
                "commit": self.commit,
                "status": "lfs-unavailable",
                "remote": {"url": self.url},
            }
        )
        self.assertIn("LFS objects unavailable", lfs_unavailable)

        skipped = _verify_remote_line(
            {
                "project": "app",
                "commit": self.commit,
                "status": "remote-skipped",
                "remote": {"url": self.url, "reason": "credentials"},
            }
        )
        self.assertIn("remote credentials; not contacted", skipped)

    def test_verify_remote_line_renders_submodules_and_lfs(self) -> None:
        from proj_janitor.cli import _verify_remote_line

        line = _verify_remote_line(
            {
                "project": "app",
                "commit": self.commit,
                "status": "remote-verified",
                "remote": {"url": self.url, "refs": ["refs/heads/main"]},
                "submodules": [
                    {
                        "path": "sub",
                        "status": "remote-moved",
                        "url": self.url,
                    },
                    "ignored",
                ],
                "lfs": [
                    {"oid": "b" * 40, "status": "lfs-verified"},
                    {"oid": "c" * 40, "status": "lfs-missing"},
                    {
                        "oid": "d" * 40,
                        "status": "lfs-unreachable",
                        "reason": "timeout",
                    },
                    {"oid": "e" * 40, "status": "lfs-skipped"},
                    "ignored",
                ],
            }
        )
        self.assertIn("submodule sub: remote-moved", line)
        self.assertIn("lfs available (bbbbbbbbbbbb)", line)
        self.assertIn("lfs missing (cccccccccccc; object-not-found)", line)
        self.assertIn("lfs unreachable (dddddddddddd; timeout)", line)
        self.assertIn("lfs skipped (eeeeeeeeeeee; not-probed)", line)

    def test_verify_result_has_status_checks_submodules(self) -> None:
        from proj_janitor.cli import _verify_result_has_status

        self.assertTrue(_verify_result_has_status({"status": "remote-moved"}, "remote-moved"))
        self.assertTrue(
            _verify_result_has_status(
                {"status": "ok", "submodules": [{"status": "remote-moved"}]},
                "remote-moved",
            )
        )
        self.assertFalse(
            _verify_result_has_status(
                {"status": "ok", "submodules": ["ignored"]},
                "remote-moved",
            )
        )

    def test_print_restore_plan_variants(self) -> None:
        from proj_janitor.cli import _print_restore_plan
        from proj_janitor.models import RestorePlan

        target = Path("/dst/app")
        bundle = Path("/src/app.bundle")
        archive = Path("/src/app.tar.gz")
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            _print_restore_plan(
                RestorePlan(
                    project="app",
                    strategy="git",
                    target=target,
                    remote_url="https://token@github.com/acme/app.git",
                    commit=self.commit,
                    skip=True,
                )
            )
            _print_restore_plan(
                RestorePlan(
                    project="app",
                    strategy="git_bundle",
                    target=target,
                    archive=bundle,
                    commit=self.commit,
                )
            )
            _print_restore_plan(
                RestorePlan(
                    project="app",
                    strategy="archive",
                    target=target,
                    archive=archive,
                    hash_verified=True,
                    overwrite=True,
                )
            )
        output = buffer.getvalue()
        self.assertIn(
            f"https://github.com/acme/app.git @ aaaaaaaaaaaa -> {target}",
            output,
        )
        self.assertIn("(skip existing)", output)
        self.assertIn(f"[git-bundle] app: aaaaaaaaaaaa {bundle}", output)
        self.assertIn("(sha256 unchecked)", output)
        self.assertIn(f"[archive] app: {archive} (sha256 verified)", output)
        self.assertIn("(overwrite)", output)


class CommandErrorPathTests(unittest.TestCase):
    def _make_backups(self, root: Path) -> Path:
        backups = root / "backups"
        directory = backups / "demo"
        directory.mkdir(parents=True)
        for stamp in ("20261101-100000", "20261102-100000"):
            archive = directory / f"demo-{stamp}.tar.gz"
            archive.write_bytes(b"x" * 16)
            manifest = directory / f"manifest-{stamp}.json"
            manifest.write_text(
                json.dumps(
                    {
                        "schema_version": 2,
                        "records": [
                            {
                                "project": "demo",
                                "strategy": "archive",
                                "archive": str(archive),
                                "archive_bytes": 16,
                                "source_bytes": 16,
                                "sha256": "0" * 64,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
        return backups

    def test_prune_dry_run_lists_plan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            backups = self._make_backups(Path(tmp))
            code, out, err = run_cli("prune", str(backups), "--keep", "1")
        self.assertEqual(code, 0, err)
        self.assertIn("Prune plan for", out)
        self.assertIn("Dry run.", out)
        self.assertIn("artifact(s)", out)

    def test_prune_apply_json_requires_yes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            backups = self._make_backups(Path(tmp))
            code, _, err = run_cli(
                "prune", str(backups), "--keep", "1", "--apply", "--json"
            )
        self.assertEqual(code, 2)
        self.assertIn("--yes", err)

    def test_prune_apply_interactive_abort(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            backups = self._make_backups(Path(tmp))
            with (
                mock.patch("sys.stdin.isatty", return_value=True),
                mock.patch("builtins.input", return_value="n"),
            ):
                code, out, _ = run_cli(
                    "prune", str(backups), "--keep", "1", "--apply"
                )
        self.assertEqual(code, 2)
        self.assertIn("Aborted.", out)

    def test_prune_config_and_missing_root_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            backups = self._make_backups(root)
            code, _, err = run_cli(
                "prune",
                str(backups),
                "--keep",
                "1",
                "--config",
                str(root / "missing.toml"),
            )
            self.assertEqual(code, 1)
            self.assertIn("error:", err)

            code, _, err = run_cli(
                "prune", str(root / "missing"), "--keep", "1"
            )
            self.assertEqual(code, 1)
            self.assertIn("error:", err)

    def test_clean_config_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_project(root)
            code, _, err = run_cli(
                "clean",
                str(project),
                "--config",
                str(root / "missing.toml"),
            )
        self.assertEqual(code, 1)
        self.assertIn("error:", err)

    def test_clean_json_apply_interactive_abort(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = make_project(Path(tmp))
            with (
                mock.patch("sys.stdin.isatty", return_value=True),
                mock.patch("builtins.input", return_value="n"),
            ):
                code, out, err = run_cli(
                    "clean", str(project), "--json", "--apply"
                )
        self.assertEqual(code, 2)
        self.assertIn("Aborted.", err)
        json.loads(out)

    def test_backup_no_projects_and_config_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            empty = root / "empty"
            empty.mkdir()
            code, _, err = run_cli(
                "backup", str(empty), "--backup-dest", str(root / "dest")
            )
            self.assertEqual(code, 1)
            self.assertIn("No projects found.", err)

            project = make_project(root)
            code, _, err = run_cli(
                "backup",
                str(project),
                "--backup-dest",
                str(root / "dest"),
                "--config",
                str(root / "missing.toml"),
            )
            self.assertEqual(code, 1)
            self.assertIn("error:", err)

    def test_retain_after_backup_abort_and_error(self) -> None:
        from proj_janitor.cli import _retain_after_backup

        with tempfile.TemporaryDirectory() as tmp:
            backups = self._make_backups(Path(tmp))
            buffer = io.StringIO()
            with (
                redirect_stdout(buffer),
                mock.patch("sys.stdin.isatty", return_value=True),
                mock.patch("builtins.input", return_value="n"),
            ):
                code = _retain_after_backup(backups, 1, False)
            self.assertEqual(code, 0)
            self.assertIn("Retention skipped.", buffer.getvalue())

            code = _retain_after_backup(Path(tmp) / "missing", 1, True)
            self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main()


