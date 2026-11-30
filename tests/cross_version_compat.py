from __future__ import annotations

import json
import hashlib
import random
import io
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from proj_janitor.config import PROJECT_MARKERS

RUST_CLI = Path(sys.argv[1]).resolve()


def run(command: list[str]) -> str:
    result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True)
    if result.returncode:
        raise SystemExit(f"{command!r} failed:\n{result.stderr}")
    return result.stdout


def run_rejected(command: list[str], reason: str) -> None:
    run_rejected_any(command, (reason,))


def run_rejected_any(command: list[str], reasons: tuple[str, ...]) -> None:
    result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True)
    if result.returncode == 0 or not any(reason in result.stderr for reason in reasons):
        raise SystemExit(
            f"{command!r} should fail with one of {reasons!r}:\n{result.stderr}"
        )


def git(path: Path, *args: str) -> str:
    return run(["git", "-C", str(path), *args]).strip()


def assert_restored(path: Path) -> None:
    assert (path / "src/main.py").read_text(encoding="utf-8") == "print('interop')\n"
    assert (path / "src/current.py").is_symlink()
    assert (path / "src/current.py").read_text(encoding="utf-8") == "print('interop')\n"
    config_link = path / "src/project-config"
    assert config_link.is_symlink()
    assert config_link.readlink() == Path("../pyproject.toml")
    assert not (path / "node_modules").exists()
    assert not (path / "coverage").exists()
    assert (path / "src/coverage/keep.txt").is_file()


with tempfile.TemporaryDirectory(prefix="projjan-interop-") as temporary:
    root = Path(temporary)
    python_rules = run([sys.executable, "-m", "proj_janitor", "clean", "--list-rules"])
    rust_rules = run([str(RUST_CLI), "clean", "--list-rules"])
    assert python_rules == rust_rules, "Python and Rust cleanup rules differ"

    project = root / "demo"
    (project / "src").mkdir(parents=True)
    (project / ".git").mkdir()
    (project / ".git/config").write_text("private git metadata\n", encoding="utf-8")
    for marker in PROJECT_MARKERS:
        if marker != ".git":
            (project / marker).write_text("", encoding="utf-8")
    (project / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    (project / "src/main.py").write_text("print('interop')\n", encoding="utf-8")
    (project / "src/current.py").symlink_to("main.py")
    (project / "src/project-config").symlink_to("../pyproject.toml")
    (project / "node_modules/pkg").mkdir(parents=True)
    (project / "node_modules/pkg/cache.js").write_text("artifact\n", encoding="utf-8")
    (project / "coverage").mkdir()
    (project / "coverage/lcov.info").write_text("coverage artifact\n", encoding="utf-8")
    (project / "src/coverage").mkdir()
    (project / "src/coverage/keep.txt").write_text("keep\n", encoding="utf-8")

    python_scan = json.loads(
        run([sys.executable, "-m", "proj_janitor", "scan", str(project), "--json"])
    )[0]
    rust_scan = json.loads(run([str(RUST_CLI), "scan", str(project), "--json"]))[0]
    expected_markers = list(PROJECT_MARKERS)
    assert python_scan["markers"] == expected_markers, "Python project markers differ"
    assert rust_scan["markers"] == expected_markers, "Rust project markers differ"
    assert python_scan["size_bytes"] == rust_scan["size_bytes"], "project sizes differ"

    python_backups = root / "python-backups"
    run([
        sys.executable, "-m", "proj_janitor", "backup", str(project),
        "--backup-dest", str(python_backups), "--always-archive",
    ])
    python_manifest = next((python_backups / "demo").glob("manifest-*.json"))
    python_verified = json.loads(
        run([sys.executable, "-m", "proj_janitor", "verify", str(python_manifest), "--json"])
    )
    rust_verified = json.loads(
        run([str(RUST_CLI), "verify", str(python_manifest), "--json"])
    )
    assert python_verified == rust_verified, "Python and Rust verify results differ"
    rust_destination = root / "rust-restored"
    run([str(RUST_CLI), "restore", str(python_manifest), "--dest", str(rust_destination)])
    assert_restored(rust_destination / "demo")
    assert (rust_destination / "demo/.git/config").is_file()

    rust_backups = root / "rust-backups"
    run([
        str(RUST_CLI), "backup", str(project), "--backup-dest", str(rust_backups),
        "--always-archive",
    ])
    rust_manifest = next((rust_backups / "demo").glob("manifest-*.json"))
    python_verified = json.loads(
        run([sys.executable, "-m", "proj_janitor", "verify", str(rust_manifest), "--json"])
    )
    rust_verified = json.loads(
        run([str(RUST_CLI), "verify", str(rust_manifest), "--json"])
    )
    assert python_verified == rust_verified, "Python and Rust verify results differ"
    python_destination = root / "python-restored"
    run([
        sys.executable, "-m", "proj_janitor", "restore", str(rust_manifest),
        "--dest", str(python_destination),
    ])
    assert_restored(python_destination / "demo")
    assert (python_destination / "demo/.git/config").is_file()

    for producer, consumer, suffix in (
        ([sys.executable, "-m", "proj_janitor"], [str(RUST_CLI)], "python-to-rust"),
        ([str(RUST_CLI)], [sys.executable, "-m", "proj_janitor"], "rust-to-python"),
    ):
        backup_dest = root / f"without-git-{suffix}-backups"
        run([
            *producer, "backup", str(project), "--backup-dest", str(backup_dest),
            "--always-archive", "--exclude-git-metadata",
        ])
        manifest = next((backup_dest / "demo").glob("manifest-*.json"))
        payload = json.loads(manifest.read_text(encoding="utf-8"))
        assert payload["exclude_git_metadata"] is True
        verified = json.loads(run([*consumer, "verify", str(manifest), "--json"]))
        assert verified["projects"][0]["status"] == "verified"
        destination = root / f"without-git-{suffix}-restored"
        run([*consumer, "restore", str(manifest), "--dest", str(destination)])
        restored = destination / "demo"
        assert_restored(restored)
        assert not (restored / ".git").exists()
    assert (project / ".git/config").is_file()

    for producer, pruner, suffix in (
        ([sys.executable, "-m", "proj_janitor"], [str(RUST_CLI)], "python-to-rust"),
        ([str(RUST_CLI)], [sys.executable, "-m", "proj_janitor"], "rust-to-python"),
    ):
        backup_dest = root / f"prune-{suffix}"
        for _ in range(2):
            run([
                *producer,
                "backup",
                str(project),
                "--backup-dest",
                str(backup_dest),
                "--always-archive",
            ])
        manifests = list((backup_dest / "demo").glob("manifest-*.json"))
        manifests.sort(key=lambda path: json.loads(path.read_text(encoding="utf-8"))["created_at"])
        assert len(manifests) == 2
        old_manifest, latest_manifest = manifests
        old_record = json.loads(old_manifest.read_text(encoding="utf-8"))["records"][0]
        old_archive = Path(old_record["archive"])
        orphan = backup_dest / "demo" / "orphan.bundle"
        orphan.write_text("keep", encoding="utf-8")
        preview = json.loads(
            run([*pruner, "prune", str(backup_dest), "--keep", "1", "--json"])
        )
        assert preview["dry_run"] and len(preview["files"]) == 2
        python_preview = json.loads(
            run([sys.executable, "-m", "proj_janitor", "prune", str(backup_dest), "--keep", "1", "--json"])
        )
        rust_preview = json.loads(
            run([str(RUST_CLI), "prune", str(backup_dest), "--keep", "1", "--json"])
        )
        assert python_preview == rust_preview, "Python and Rust retention plans differ"
        assert old_manifest.is_file() and old_archive.is_file()
        run([
            *pruner,
            "prune",
            str(backup_dest),
            "--keep",
            "1",
            "--apply",
            "--yes",
            "--json",
        ])
        assert not old_manifest.exists() and not old_archive.exists()
        assert latest_manifest.is_file() and orphan.is_file()

    invalid_git_record = {"project": "demo", "strategy": "git"}
    malformed_manifests = (
        ("float-schema", "manifest-20261101-100000.json", 2.0, "demo", False),
        ("bool-schema", "manifest-20261101-100000.json", True, "demo", False),
        ("reserved-name", "manifest-20261101-100000.json", 2, "CON", False),
        ("del-control", "manifest-20261101-100000.json", 2, "demo\x7f", False),
        ("unicode-reserved-name", "manifest-20261101-100000.json", 2, "CONıN$", False),
        (
            "oversized-suffix",
            "manifest-20261101-100000-18446744073709551616.json",
            2,
            "demo",
            True,
        ),
    )
    for name, filename, schema_version, project_name, accepted in malformed_manifests:
        backup_dest = root / f"prune-invalid-{name}"
        project_dir = backup_dest / "demo"
        project_dir.mkdir(parents=True)
        record = {**invalid_git_record, "project": project_name}
        (project_dir / filename).write_text(
            json.dumps({"schema_version": schema_version, "records": [record]}),
            encoding="utf-8",
        )
        plans = []
        for command in ([sys.executable, "-m", "proj_janitor"], [str(RUST_CLI)]):
            result = subprocess.run(
                [*command, "prune", str(backup_dest), "--keep", "1", "--json"],
                cwd=ROOT,
                capture_output=True,
                text=True,
            )
            assert (result.returncode == 0) is accepted, (
                f"{name}: Python/Rust retention acceptance differed: "
                f"exit={result.returncode}, stderr={result.stderr}"
            )
            if accepted:
                plans.append(json.loads(result.stdout))
        if accepted:
            assert plans[0] == plans[1], f"Python and Rust differ for {name}"

    non_utf8_project = root / "non-utf8-project"
    non_utf8_project.mkdir()
    (non_utf8_project / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    non_utf8_member = os.fsencode(non_utf8_project) + b"/main\xff.py"
    with open(non_utf8_member, "wb") as source:
        source.write(b"non-UTF-8 filename\n")
    for name, command in (("python", [sys.executable, "-m", "proj_janitor"]), ("rust", [str(RUST_CLI)])):
        backup_dest = root / f"non-utf8-{name}-backups"
        result = subprocess.run(
            [*command, "backup", str(non_utf8_project), "--backup-dest", str(backup_dest), "--always-archive"],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        assert result.returncode != 0, f"{name} accepted an archive with a non-UTF-8 member"
        assert not list(backup_dest.rglob("manifest-*.json"))
        assert not list(backup_dest.rglob("*.tar.gz"))

    probe_project = root / "probe-project"
    probe_project.mkdir()
    (probe_project / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    (probe_project / "main.py").write_text("probe history\n", encoding="utf-8")
    git(probe_project, "init", "-q", "-b", "main")
    git(probe_project, "config", "user.name", "Test User")
    git(probe_project, "config", "user.email", "test@example.invalid")
    git(probe_project, "add", ".")
    git(probe_project, "commit", "-q", "-m", "probe")
    probe_head = git(probe_project, "rev-parse", "HEAD")
    probe_remote = root / "probe-remote.git"
    run(["git", "init", "-q", "--bare", str(probe_remote)])
    git(probe_project, "push", "-q", str(probe_remote), "main")
    git(probe_project, "tag", "-a", "-m", "release", "v1.0")
    git(probe_project, "push", "-q", str(probe_remote), "refs/tags/v1.0")

    def probe_record(name: str, remote_url: str, commit: str) -> dict:
        return {
            "project": name,
            "source": str(probe_project),
            "archive": None,
            "archive_bytes": 0,
            "source_bytes": 1,
            "sha256": None,
            "strategy": "git",
            "remote": "origin",
            "remote_url": remote_url,
            "branch": "main",
            "commit": commit,
            "upstream": "origin/main",
            "verified": "local-ref",
            "fallback_reason": None,
        }

    probe_dir = root / "remote-probe"
    probe_dir.mkdir()
    probe_manifest = probe_dir / "manifest.json"
    probe_manifest.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "created_at": "2026-11-04T00:00:00+00:00",
                "tool": "proj-janitor",
                "version": "0.4.0",
                "include_artifacts": False,
                "always_archive": False,
                "records": [
                    probe_record("demo", str(probe_remote), probe_head),
                    probe_record("second", str(root / "absent-remote.git"), probe_head),
                ],
            }
        ),
        encoding="utf-8",
    )
    plain = json.loads(
        run([sys.executable, "-m", "proj_janitor", "verify", str(probe_manifest), "--json"])
    )
    assert [record["status"] for record in plain["projects"]] == [
        "metadata-only",
        "metadata-only",
    ], "verify without --check-remote must stay offline"
    probe_results = []
    for command in ([sys.executable, "-m", "proj_janitor"], [str(RUST_CLI)]):
        result = subprocess.run(
            [
                *command,
                "verify",
                str(probe_manifest),
                "--check-remote",
                "--json",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 1, (
            f"unreachable remote should exit non-zero: exit={result.returncode}, "
            f"stderr={result.stderr}"
        )
        assert (
            "one or more remotes or LFS objects could not be verified"
            in result.stderr
        )
        probe_results.append(json.loads(result.stdout))
    assert probe_results[0] == probe_results[1], (
        "Python and Rust remote probe results differ"
    )
    assert probe_results[0]["projects"][0]["status"] == "remote-verified"
    assert probe_results[0]["projects"][0]["remote"]["refs"] == [
        "refs/heads/main",
        "refs/tags/v1.0",
    ]
    assert probe_results[0]["projects"][1]["status"] == "remote-unreachable"
    assert probe_results[0]["projects"][1]["remote"]["reason"] == "ls-remote-failed"

    text_reports = []
    for command in ([sys.executable, "-m", "proj_janitor"], [str(RUST_CLI)]):
        result = subprocess.run(
            [*command, "verify", str(probe_manifest), "--check-remote"],
            cwd=ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        assert result.returncode == 1, (
            f"unreachable remote should exit non-zero: exit={result.returncode}"
        )
        text_reports.append(result.stdout)
    assert text_reports[0] == text_reports[1], (
        "Python and Rust --check-remote text reports differ:\n"
        f"{text_reports[0]}\n---\n{text_reports[1]}"
    )
    assert (
        "one or more remotes or LFS objects could not be verified" in text_reports[0]
    )

    bundle_project = root / "bundle-project"
    bundle_project.mkdir()
    (bundle_project / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    (bundle_project / "main.py").write_text("main history\n", encoding="utf-8")
    git(bundle_project, "init", "-q", "-b", "main")
    git(bundle_project, "config", "user.name", "Test User")
    git(bundle_project, "config", "user.email", "test@example.invalid")
    git(bundle_project, "add", ".")
    git(bundle_project, "commit", "-q", "-m", "main")
    git(bundle_project, "switch", "-q", "-c", "feature/local")
    (bundle_project / "feature.py").write_text("local branch\n", encoding="utf-8")
    git(bundle_project, "add", ".")
    git(bundle_project, "commit", "-q", "-m", "local-only")
    bundle_head = git(bundle_project, "rev-parse", "HEAD")
    for producer, consumer, suffix in (
        ([sys.executable, "-m", "proj_janitor"], [str(RUST_CLI)], "python-to-rust"),
        ([str(RUST_CLI)], [sys.executable, "-m", "proj_janitor"], "rust-to-python"),
    ):
        backup_dest = root / f"git-bundle-{suffix}-backups"
        run([*producer, "backup", str(bundle_project), "--backup-dest", str(backup_dest)])
        manifest = next((backup_dest / "bundle-project").glob("manifest-*.json"))
        payload = json.loads(manifest.read_text(encoding="utf-8"))
        record = payload["records"][0]
        assert record["strategy"] == "git_bundle"
        assert record["commit"] == bundle_head
        producer_verify = json.loads(run([*producer, "verify", str(manifest), "--json"]))
        consumer_verify = json.loads(run([*consumer, "verify", str(manifest), "--json"]))
        assert producer_verify == consumer_verify, "Git bundle verification differs"
        destination = root / f"git-bundle-{suffix}-restored"
        run([*consumer, "restore", str(manifest), "--dest", str(destination)])
        restored = destination / "bundle-project"
        assert git(restored, "rev-parse", "HEAD") == bundle_head
        assert git(restored, "branch", "--show-current") == "feature/local"
        assert "main" in git(restored, "branch", "--list")
        assert not git(restored, "remote")
        assert (restored / "feature.py").read_text(encoding="utf-8") == "local branch\n"

    directory_only_project = root / "directory-only"
    (directory_only_project / ".git").mkdir(parents=True)
    for producer, consumer, suffix in (
        ([sys.executable, "-m", "proj_janitor"], [str(RUST_CLI)], "python-to-rust"),
        ([str(RUST_CLI)], [sys.executable, "-m", "proj_janitor"], "rust-to-python"),
    ):
        backup_dest = root / f"{suffix}-backups"
        run([
            *producer, "backup", str(directory_only_project),
            "--backup-dest", str(backup_dest), "--always-archive",
        ])
        manifest = next((backup_dest / "directory-only").glob("manifest-*.json"))
        destination = root / f"{suffix}-restored"
        run([*consumer, "restore", str(manifest), "--dest", str(destination)])
        restored_project = destination / "directory-only"
        assert (restored_project / ".git").is_dir()
        assert not any(path.is_file() for path in restored_project.rglob("*"))

    malicious_archive = root / "windows-traversal.tar.gz"
    with tarfile.open(malicious_archive, "w:gz") as archive:
        member = tarfile.TarInfo(r"demo/src\..\..\escape.txt")
        member.size = 1
        archive.addfile(member, io.BytesIO(b"x"))
    digest = hashlib.sha256(malicious_archive.read_bytes()).hexdigest()
    malicious_manifest = root / "malicious.json"
    malicious_manifest.write_text(
        json.dumps({
            "schema_version": 2,
            "created_at": "2026-10-26T00:00:00+00:00",
            "tool": "proj-janitor",
            "version": "0.2.2",
            "include_artifacts": False,
            "always_archive": True,
            "records": [{
                "project": "demo",
                "source": str(project),
                "archive": str(malicious_archive),
                "archive_bytes": malicious_archive.stat().st_size,
                "source_bytes": 0,
                "sha256": digest,
                "strategy": "archive",
            }],
        }),
        encoding="utf-8",
    )
    for tool, command in (
        ("Python", [sys.executable, "-m", "proj_janitor"]),
        ("Rust", [str(RUST_CLI)]),
    ):
        destination = root / f"{tool.lower()}-malicious-restore"
        run_rejected(
            [*command, "restore", str(malicious_manifest), "--dest", str(destination)],
            "path",
        )
        assert not (destination / "demo").exists()
    assert not (root / "escape.txt").exists()

    # V-03 matrix extras: FIFO, absolute/relative symlink escape, reserved names.
    def build_fifo(archive: tarfile.TarFile) -> None:
        info = tarfile.TarInfo("demo/pipe")
        info.type = tarfile.FIFOTYPE
        archive.addfile(info)

    def build_absolute_symlink(archive: tarfile.TarFile) -> None:
        info = tarfile.TarInfo("demo/link")
        info.type = tarfile.SYMTYPE
        info.linkname = "/tmp/evil"
        archive.addfile(info)

    def build_relative_symlink(archive: tarfile.TarFile) -> None:
        info = tarfile.TarInfo("demo/nested/link")
        info.type = tarfile.SYMTYPE
        info.linkname = "../../evil"
        archive.addfile(info)

    def build_reserved_con(archive: tarfile.TarFile) -> None:
        payload = b"x"
        info = tarfile.TarInfo("demo/CON.txt")
        info.size = len(payload)
        archive.addfile(info, io.BytesIO(payload))

    def build_trailing_dot(archive: tarfile.TarFile) -> None:
        payload = b"x"
        info = tarfile.TarInfo("demo/file.")
        info.size = len(payload)
        archive.addfile(info, io.BytesIO(payload))

    def build_trailing_space(archive: tarfile.TarFile) -> None:
        payload = b"x"
        info = tarfile.TarInfo("demo/file ")
        info.size = len(payload)
        archive.addfile(info, io.BytesIO(payload))

    def build_reserved_com1(archive: tarfile.TarFile) -> None:
        payload = b"x"
        info = tarfile.TarInfo("demo/COM1.txt")
        info.size = len(payload)
        archive.addfile(info, io.BytesIO(payload))

    def build_reserved_lpt1(archive: tarfile.TarFile) -> None:
        payload = b"x"
        info = tarfile.TarInfo("demo/LPT1.txt")
        info.size = len(payload)
        archive.addfile(info, io.BytesIO(payload))

    def _build_reserved_file(member: str):
        def build(archive: tarfile.TarFile) -> None:
            payload = b"x"
            info = tarfile.TarInfo(member)
            info.size = len(payload)
            archive.addfile(info, io.BytesIO(payload))

        return build

    def _build_gnu_longlink(override_type: str, payload: bytes):
        def build(archive: tarfile.TarFile) -> None:
            content = payload + b"\0"
            header = tarfile.TarInfo("././@LongLink")
            header.type = override_type
            header.mtime = 0
            header.size = len(content)
            archive.addfile(header, io.BytesIO(content))
            member = tarfile.TarInfo("demo/innocent.txt")
            member.size = 4
            member.mtime = 0
            archive.addfile(member, io.BytesIO(b"evil"))

        return build

    def build_gnu_longlink_symlink(archive: tarfile.TarFile) -> None:
        content = b"demo/../../escape.txt\0"
        header = tarfile.TarInfo("././@LongLink")
        header.type = tarfile.GNUTYPE_LONGLINK
        header.mtime = 0
        header.size = len(content)
        archive.addfile(header, io.BytesIO(content))
        link = tarfile.TarInfo("demo/link")
        link.type = tarfile.SYMTYPE
        link.linkname = "safe.txt"
        link.mtime = 0
        link.size = 0
        archive.addfile(link, io.BytesIO(b""))

    def pax_record(content: str) -> bytes:
        # "<len> <keyword>=<value>\n" where <len> counts the whole record.
        length = len(content) + 1
        while len(str(length)) + 1 + len(content) != length:
            length += 1
        return f"{length} {content}".encode()

    def build_pax_path_override(archive: tarfile.TarFile) -> None:
        # A PAX extended header overrides the *next* entry's path; the raw
        # header still says "demo/innocent.txt". Validation must see the
        # PAX-resolved path or the traversal would be extracted (V-03).
        record = pax_record("path=demo/../outside.txt\n")
        header = tarfile.TarInfo("PaxHeaders.0/innocent")
        header.type = tarfile.XHDTYPE
        header.mtime = 0
        header.size = len(record)
        archive.addfile(header, io.BytesIO(record))
        payload = b"evil"
        member = tarfile.TarInfo("demo/innocent.txt")
        member.size = len(payload)
        member.mtime = 0
        archive.addfile(member, io.BytesIO(payload))

    def build_pax_linkpath_override(archive: tarfile.TarFile) -> None:
        # POSIX PAX uses the "linkpath" keyword: the raw ustar header says
        # "safe.txt" but the resolved link target escapes (V-03).
        record = pax_record("linkpath=../../escape.txt\n")
        header = tarfile.TarInfo("PaxHeaders.0/link")
        header.type = tarfile.XHDTYPE
        header.mtime = 0
        header.size = len(record)
        archive.addfile(header, io.BytesIO(record))
        link = tarfile.TarInfo("demo/link")
        link.type = tarfile.SYMTYPE
        link.linkname = "safe.txt"
        link.mtime = 0
        link.size = 0
        archive.addfile(link, io.BytesIO(b""))

    def build_pax_path_and_linkpath_override(archive: tarfile.TarFile) -> None:
        # Both overrides in one extended header: the member resolves to a
        # renamed symlink whose target escapes (V-03).
        records = (
            pax_record("path=demo/innocent-link\n")
            + pax_record("linkpath=../../escape.txt\n")
        )
        header = tarfile.TarInfo("PaxHeaders.0/link")
        header.type = tarfile.XHDTYPE
        header.mtime = 0
        header.size = len(records)
        archive.addfile(header, io.BytesIO(records))
        link = tarfile.TarInfo("demo/raw-name")
        link.type = tarfile.SYMTYPE
        link.linkname = "safe.txt"
        link.mtime = 0
        link.size = 0
        archive.addfile(link, io.BytesIO(b""))

    def build_pax_longpath_override(archive: tarfile.TarFile) -> None:
        # Traversal path longer than the 100-byte ustar field, so it can only
        # arrive via the PAX record (V-03).
        long = "demo/" + "a" * 120 + "/../escape.txt"
        record = pax_record(f"path={long}\n")
        header = tarfile.TarInfo("PaxHeaders.0/long")
        header.type = tarfile.XHDTYPE
        header.mtime = 0
        header.size = len(record)
        archive.addfile(header, io.BytesIO(record))
        member = tarfile.TarInfo("demo/placeholder.txt")
        member.size = 4
        member.mtime = 0
        archive.addfile(member, io.BytesIO(b"evil"))

    def build_sparse_pax_override(archive: tarfile.TarFile) -> None:
        # GNU sparse entry whose PAX header redirects the path out of the
        # project; sparse handling must not bypass path validation (V-03).
        record = pax_record("path=demo/../escape.txt\n")
        header = tarfile.TarInfo("PaxHeaders.0/sparse")
        header.type = tarfile.XHDTYPE
        header.mtime = 0
        header.size = len(record)
        archive.addfile(header, io.BytesIO(record))
        member = tarfile.TarInfo("demo/innocent.bin")
        member.type = tarfile.GNUTYPE_SPARSE
        member.size = 8
        member.mtime = 0
        archive.addfile(member, io.BytesIO(b"12345678"))

    for kind, build, reasons in (
        ("fifo", build_fifo, ("unsupported entry type", "special file")),
        ("absolute-symlink", build_absolute_symlink, ("symlink escapes project",)),
        ("relative-symlink", build_relative_symlink, ("symlink escapes project",)),
        ("reserved-con", build_reserved_con, ("unsafe archive path", "not Windows-portable")),
        ("trailing-dot", build_trailing_dot, ("unsafe archive path", "not Windows-portable")),
        ("trailing-space", build_trailing_space, ("unsafe archive path", "not Windows-portable")),
        ("reserved-com1", build_reserved_com1, ("unsafe archive path", "not Windows-portable")),
        ("reserved-lpt1", build_reserved_lpt1, ("unsafe archive path", "not Windows-portable")),
        ("reserved-aux", _build_reserved_file("demo/AUX.txt"), ("unsafe archive path", "not Windows-portable")),
        ("reserved-prn", _build_reserved_file("demo/PRN.txt"), ("unsafe archive path", "not Windows-portable")),
        ("reserved-nul", _build_reserved_file("demo/NUL.txt"), ("unsafe archive path", "not Windows-portable")),
        ("reserved-com2", _build_reserved_file("demo/COM2.txt"), ("unsafe archive path", "not Windows-portable")),
        ("reserved-lpt2", _build_reserved_file("demo/LPT2.txt"), ("unsafe archive path", "not Windows-portable")),
        ("reserved-conin", _build_reserved_file("demo/CONIN$.txt"), ("unsafe archive path", "not Windows-portable")),
        ("reserved-conout", _build_reserved_file("demo/CONOUT$.txt"), ("unsafe archive path", "not Windows-portable")),
        ("reserved-com3", _build_reserved_file("demo/COM3.txt"), ("unsafe archive path", "not Windows-portable")),
        ("reserved-lpt3", _build_reserved_file("demo/LPT3.txt"), ("unsafe archive path", "not Windows-portable")),
        ("reserved-com4", _build_reserved_file("demo/COM4.txt"), ("unsafe archive path", "not Windows-portable")),
        ("reserved-lpt4", _build_reserved_file("demo/LPT4.txt"), ("unsafe archive path", "not Windows-portable")),
        *(
            case
            for n in range(5, 10)
            for case in (
                (
                    f"reserved-com{n}",
                    _build_reserved_file(f"demo/COM{n}.txt"),
                    ("unsafe archive path", "not Windows-portable"),
                ),
                (
                    f"reserved-lpt{n}",
                    _build_reserved_file(f"demo/LPT{n}.txt"),
                    ("unsafe archive path", "not Windows-portable"),
                ),
            )
        ),
        *(
            case
            for digit, mark in (
                ("1", "¹"),
                ("2", "²"),
                ("3", "³"),
                ("4", "⁴"),
                ("5", "⁵"),
                ("6", "⁶"),
                ("7", "⁷"),
                ("8", "⁸"),
                ("9", "⁹"),
            )
            for case in (
                (
                    f"reserved-com{digit}-sup",
                    _build_reserved_file(f"demo/COM{mark}.txt"),
                    ("unsafe archive path", "not Windows-portable"),
                ),
                (
                    f"reserved-lpt{digit}-sup",
                    _build_reserved_file(f"demo/LPT{mark}.txt"),
                    ("unsafe archive path", "not Windows-portable"),
                ),
            )
        ),
        *(
            case
            for digit, mark in (
                ("1", "１"),
                ("2", "２"),
                ("3", "３"),
                ("4", "４"),
                ("5", "５"),
                ("6", "６"),
                ("7", "７"),
                ("8", "８"),
                ("9", "９"),
            )
            for case in (
                (
                    f"reserved-com{digit}-fw",
                    _build_reserved_file(f"demo/COM{mark}.txt"),
                    ("unsafe archive path", "not Windows-portable"),
                ),
                (
                    f"reserved-lpt{digit}-fw",
                    _build_reserved_file(f"demo/LPT{mark}.txt"),
                    ("unsafe archive path", "not Windows-portable"),
                ),
            )
        ),
        *(
            case
            for digit, mark in (
                ("1", "①"),
                ("2", "②"),
                ("3", "③"),
                ("4", "④"),
                ("5", "⑤"),
                ("6", "⑥"),
                ("7", "⑦"),
                ("8", "⑧"),
                ("9", "⑨"),
            )
            for case in (
                (
                    f"reserved-com{digit}-circ",
                    _build_reserved_file(f"demo/COM{mark}.txt"),
                    ("unsafe archive path", "not Windows-portable"),
                ),
                (
                    f"reserved-lpt{digit}-circ",
                    _build_reserved_file(f"demo/LPT{mark}.txt"),
                    ("unsafe archive path", "not Windows-portable"),
                ),
            )
        ),
        *(
            case
            for digit, mark in (
                ("1", "١"),
                ("2", "٢"),
                ("3", "٣"),
                ("4", "٤"),
                ("5", "٥"),
                ("6", "٦"),
                ("7", "٧"),
                ("8", "٨"),
                ("9", "٩"),
            )
            for case in (
                (
                    f"reserved-com{digit}-ar",
                    _build_reserved_file(f"demo/COM{mark}.txt"),
                    ("unsafe archive path", "not Windows-portable"),
                ),
                (
                    f"reserved-lpt{digit}-ar",
                    _build_reserved_file(f"demo/LPT{mark}.txt"),
                    ("unsafe archive path", "not Windows-portable"),
                ),
            )
        ),
        *(
            case
            for digit, mark in (
                ("1", "۱"),
                ("2", "۲"),
                ("3", "۳"),
                ("4", "۴"),
                ("5", "۵"),
                ("6", "۶"),
                ("7", "۷"),
                ("8", "۸"),
                ("9", "۹"),
            )
            for case in (
                (
                    f"reserved-com{digit}-fa",
                    _build_reserved_file(f"demo/COM{mark}.txt"),
                    ("unsafe archive path", "not Windows-portable"),
                ),
                (
                    f"reserved-lpt{digit}-fa",
                    _build_reserved_file(f"demo/LPT{mark}.txt"),
                    ("unsafe archive path", "not Windows-portable"),
                ),
            )
        ),
        (
            "reserved-com-deva",
            _build_reserved_file("demo/COM१.txt"),
            ("unsafe archive path", "not Windows-portable"),
        ),
        (
            "reserved-lpt-thai",
            _build_reserved_file("demo/LPT๑.txt"),
            ("unsafe archive path", "not Windows-portable"),
        ),
        (
            "reserved-com-bengali",
            _build_reserved_file("demo/COM১.txt"),
            ("unsafe archive path", "not Windows-portable"),
        ),
        (
            "reserved-com-math",
            _build_reserved_file("demo/COM𝟙.txt"),
            ("unsafe archive path", "not Windows-portable"),
        ),
        (
            "reserved-con-fullwidth",
            _build_reserved_file("demo/ＣＯＮ.txt"),
            ("unsafe archive path", "not Windows-portable"),
        ),
        (
            "reserved-con-math",
            _build_reserved_file("demo/𝐂𝐎𝐍.txt"),
            ("unsafe archive path", "not Windows-portable"),
        ),
        (
            "reserved-con-circled",
            _build_reserved_file("demo/ⒸⓄⓃ.txt"),
            ("unsafe archive path", "not Windows-portable"),
        ),
        (
            "reserved-com1-fullwidth",
            _build_reserved_file("demo/ＣＯＭ１.txt"),
            ("unsafe archive path", "not Windows-portable"),
        ),
        (
            "reserved-con-nested",
            _build_reserved_file("demo/a/CON/b.txt"),
            ("unsafe archive path", "not Windows-portable"),
        ),
        (
            "reserved-com1-dir-dot",
            _build_reserved_file("demo/COM1./file.txt"),
            ("unsafe archive path", "not Windows-portable"),
        ),
        (
            "reserved-con-dir-fullwidth",
            _build_reserved_file("demo/ＣＯＮ/x.txt"),
            ("unsafe archive path", "not Windows-portable"),
        ),
        (
            "reserved-com1-dir-space",
            _build_reserved_file("demo/COM1 /x.txt"),
            ("unsafe archive path", "not Windows-portable"),
        ),
        (
            "bidi-control-name",
            _build_reserved_file("demo/safe\u202Egnp.exe"),
            ("unsafe archive path", "not Windows-portable"),
        ),
        (
            "c1-control-name",
            _build_reserved_file("demo/a\u0085b.txt"),
            ("unsafe archive path", "not Windows-portable"),
        ),
        (
            "tag-character-name",
            _build_reserved_file("demo/a\U000E0041b.txt"),
            ("unsafe archive path", "not Windows-portable"),
        ),
        (
            "soft-hyphen-name",
            _build_reserved_file("demo/a\u00ADb.txt"),
            ("unsafe archive path", "not Windows-portable"),
        ),
        (
            "line-separator-name",
            _build_reserved_file("demo/a\u2028b.txt"),
            ("unsafe archive path", "not Windows-portable"),
        ),
        (
            "pax-path-override",
            build_pax_path_override,
            ("unsafe archive path", "not Windows-portable"),
        ),
        (
            "gnu-longname-override",
            _build_gnu_longlink(tarfile.GNUTYPE_LONGNAME, b"demo/../outside.txt"),
            ("unsafe archive path", "not Windows-portable"),
        ),
        (
            "gnu-longlink-symlink-override",
            build_gnu_longlink_symlink,
            ("symlink escapes project",),
        ),
        (
            "pax-linkpath-override",
            build_pax_linkpath_override,
            ("symlink escapes project",),
        ),
        (
            "pax-path-and-linkpath-override",
            build_pax_path_and_linkpath_override,
            ("symlink escapes project",),
        ),
        (
            "pax-longpath-override",
            build_pax_longpath_override,
            ("unsafe archive path", "not Windows-portable"),
        ),
        (
            "sparse-pax-override",
            build_sparse_pax_override,
            ("unsafe archive path", "not Windows-portable", "sparse entry"),
        ),
    ):
        archive_path = root / f"{kind}.tar.gz"
        with tarfile.open(archive_path, "w:gz") as archive:
            build(archive)
        digest = hashlib.sha256(archive_path.read_bytes()).hexdigest()
        kind_manifest = root / f"{kind}.json"
        kind_manifest.write_text(
            json.dumps({
                "schema_version": 2,
                "created_at": "2026-11-09T00:00:00+00:00",
                "tool": "proj-janitor",
                "version": "0.7.42",
                "include_artifacts": False,
                "always_archive": True,
                "records": [{
                    "project": "demo",
                    "source": str(project),
                    "archive": str(archive_path),
                    "archive_bytes": archive_path.stat().st_size,
                    "source_bytes": 0,
                    "sha256": digest,
                    "strategy": "archive",
                }],
            }),
            encoding="utf-8",
        )
        for tool, command in (
            ("Python", [sys.executable, "-m", "proj_janitor"]),
            ("Rust", [str(RUST_CLI)]),
        ):
            destination = root / f"{tool.lower()}-{kind}-restore"
            run_rejected_any(
                [*command, "restore", str(kind_manifest), "--dest", str(destination)],
                reasons,
            )
            assert not (destination / "demo").exists()
        assert not (root / "evil").exists()

    git_manifest = root / "git-manifest.json"
    git_manifest.write_text(
        json.dumps({
            "schema_version": 2,
            "created_at": "2026-10-27T00:00:00+00:00",
            "tool": "proj-janitor",
            "version": "0.2.4",
            "include_artifacts": False,
            "always_archive": False,
            "records": [{
                "project": "git-demo",
                "source": str(root / "git-demo"),
                "archive": None,
                "archive_bytes": 0,
                "source_bytes": 0,
                "sha256": None,
                "strategy": "git",
                "remote_url": "https://github.com/team/demo.git",
                "commit": "a" * 40,
            }],
        }),
        encoding="utf-8",
    )
    git_verify_results = []
    for command in ([sys.executable, "-m", "proj_janitor"], [str(RUST_CLI)]):
        git_verify_results.append(json.loads(run([
            *command, "verify", str(git_manifest), "--project", "git-demo", "--json",
        ])))
        run_rejected(
            [*command, "verify", str(git_manifest), "--project", "missing"],
            "project not found in manifest",
        )
    assert git_verify_results[0] == git_verify_results[1]
    assert git_verify_results[0]["projects"][0]["status"] == "metadata-only"

    # backup JSON schema parity: real backup and dry-run plans (CR-254).
    json_project = root / "json-project"
    json_project.mkdir()
    (json_project / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    (json_project / "data.txt").write_text("payload\n", encoding="utf-8")

    real_payloads = []
    for tool, command in (
        ("python", [sys.executable, "-m", "proj_janitor"]),
        ("rust", [str(RUST_CLI)]),
    ):
        dest = root / f"json-{tool}-backups"
        payload = json.loads(
            run([
                *command, "backup", str(json_project),
                "--backup-dest", str(dest),
                "--always-archive", "--json",
            ])
        )
        assert set(payload) == {"dry_run", "manifests", "records"}, payload
        assert payload["dry_run"] is False
        assert len(payload["records"]) == 1, payload
        record = payload["records"][0]
        assert set(record) == {
            "project", "source", "strategy", "archive", "archive_bytes",
            "source_bytes", "sha256", "commit", "remote_url", "branch",
            "fallback_reason", "encryption",
        }, record
        assert isinstance(record["archive_bytes"], int) and record["archive_bytes"] > 0
        assert isinstance(record["source_bytes"], int) and record["source_bytes"] > 0
        assert len(record["sha256"]) == 64
        assert len(payload["manifests"]) == 1
        real_payloads.append(record)
    for key in ("project", "source", "strategy", "fallback_reason", "encryption",
                "commit", "remote_url", "branch"):
        assert real_payloads[0][key] == real_payloads[1][key], (key, real_payloads)

    plan_payloads = []
    for command in ([sys.executable, "-m", "proj_janitor"], [str(RUST_CLI)]):
        payload = json.loads(
            run([
                *command, "backup", str(json_project),
                "--backup-dest", str(root / "json-dry-dest"),
                "--always-archive", "--dry-run", "--json",
            ])
        )
        assert set(payload) == {"dry_run", "manifests", "plans"}, payload
        assert payload["dry_run"] is True
        assert len(payload["plans"]) == 1
        plan = payload["plans"][0]
        assert set(plan) == {
            "project", "strategy", "archive", "reason", "size_bytes", "refused",
        }, plan
        assert plan["archive"].endswith(".tar.gz")
        assert isinstance(plan["size_bytes"], int)
        assert plan["refused"] is False
        plan_payloads.append(plan)
    for key in ("project", "strategy", "reason", "size_bytes", "refused"):
        assert plan_payloads[0][key] == plan_payloads[1][key], (key, plan_payloads)

    # Encrypted incremental chain parity: backup -> restore -> verify (CR-255).
    if shutil.which("openssl"):
        chain_roots = []
        for tool, command in (
            ("python", [sys.executable, "-m", "proj_janitor"]),
            ("rust", [str(RUST_CLI)]),
        ):
            work = root / f"enc-inc-{tool}"
            project = work / "app"
            project.mkdir(parents=True)
            (project / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
            (project / "keep.txt").write_text("one\n", encoding="utf-8")
            (project / "gone.txt").write_text("bye\n", encoding="utf-8")
            passphrase = work / "pass.txt"
            passphrase.write_text("pw\n", encoding="utf-8")
            os.chmod(passphrase, 0o600)
            dest = work / "backups"
            run([
                *command, "backup", str(project),
                "--backup-dest", str(dest),
                "--always-archive", "--encrypt-passphrase-file", str(passphrase),
            ])
            time.sleep(1.05)
            (project / "keep.txt").write_text("two\n", encoding="utf-8")
            (project / "gone.txt").unlink()
            (project / "new.txt").write_text("new\n", encoding="utf-8")
            run([
                *command, "backup", str(project),
                "--backup-dest", str(dest),
                "--always-archive", "--incremental",
                "--encrypt-passphrase-file", str(passphrase),
            ])
            manifests = sorted(
                (dest / "app").glob("manifest-*.json"),
                key=lambda path: path.stat().st_mtime,
            )
            assert len(manifests) == 2, manifests
            manifest = manifests[-1]
            record = json.loads(manifest.read_text(encoding="utf-8"))["records"][0]
            assert record["incremental"]["base"] == manifests[0].name, record

            verified = json.loads(run([
                *command, "verify", str(manifest),
                "--decrypt-passphrase-file", str(passphrase), "--json",
            ]))
            assert verified["projects"][0]["inner_checked"] is True, verified

            out = work / "restored"
            run([
                *command, "restore", str(manifest),
                "--dest", str(out), "--yes",
                "--decrypt-passphrase-file", str(passphrase),
            ])
            assert (out / "app" / "keep.txt").read_text(encoding="utf-8") == "two\n"
            assert not (out / "app" / "gone.txt").exists()
            assert (out / "app" / "new.txt").read_text(encoding="utf-8") == "new\n"
            chain_roots.append(out / "app")
        assert sorted(path.name for path in chain_roots[0].iterdir()) == sorted(
            path.name for path in chain_roots[1].iterdir()
        )

    # scan/clean/prune/init JSON contracts on identical inputs (CR-271).
    contract_root = root / "contract"
    contract_root.mkdir()
    contract_project = contract_root / "app"
    contract_project.mkdir()
    (contract_project / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    (contract_project / "data.txt").write_text("payload\n", encoding="utf-8")
    artifact_dir = contract_project / "node_modules" / "pkg"
    artifact_dir.mkdir(parents=True)
    (artifact_dir / "index.js").write_text("module.exports = 1\n", encoding="utf-8")

    scan_results = []
    clean_results = []
    for tool, command in (
        ("python", [sys.executable, "-m", "proj_janitor"]),
        ("rust", [str(RUST_CLI)]),
    ):
        scan_results.append(json.loads(run([*command, "scan", str(contract_root), "--json"])))
        clean_results.append(json.loads(run([*command, "clean", str(contract_root), "--json"])))
    # `last_modified` may serialize with microsecond (Python) or nanosecond
    # (Rust) precision for the same mtime; the contract is ISO 8601, so drop
    # that one volatile field and require the rest to match exactly.
    def without_timestamp(items):
        stripped = []
        for item in items:
            item = dict(item)
            item.pop("last_modified", None)
            stripped.append(item)
        return stripped

    assert without_timestamp(scan_results[0]) == without_timestamp(scan_results[1]), (
        "scan JSON differs",
        scan_results,
    )
    assert clean_results[0] == clean_results[1], ("clean JSON differs", clean_results)

    contract_dest = root / "contract-backups"
    run([
        sys.executable, "-m", "proj_janitor", "backup", str(contract_project),
        "--backup-dest", str(contract_dest), "--always-archive",
    ])
    prune_results = []
    for command in ([sys.executable, "-m", "proj_janitor"], [str(RUST_CLI)]):
        prune_results.append(json.loads(run([
            *command, "prune", str(contract_dest), "--keep", "1", "--json",
        ])))
    assert prune_results[0] == prune_results[1], ("prune JSON differs", prune_results)

    init_results = []
    for tool, command in (
        ("python", [sys.executable, "-m", "proj_janitor"]),
        ("rust", [str(RUST_CLI)]),
    ):
        init_dir = root / f"init-{tool}"
        init_dir.mkdir()
        payload = json.loads(run([*command, "init", "--dir", str(init_dir), "--json"]))
        assert set(payload) == {"path", "written"}, payload
        assert payload["written"] is True
        assert Path(payload["path"]).name == ".proj-janitor.toml"
        assert Path(payload["path"]).is_file()
        init_results.append(payload)
    assert len(init_results) == 2

    # Bounded differential fuzz: random boundary/hostile archives must get the
    # same accept/reject verdict from both restores, and equal trees when
    # accepted (CR-275). Deterministic seed keeps failures reproducible.
    fuzz_names = [
        "demo/file{n}.txt",
        "demo/../escape{n}.txt",
        "/abs/escape{n}.txt",
        "demo/CON.txt",
        "demo/LPT1.txt",
        "demo/file{n}.",
        "demo/a\u2028b{n}",
        "demo/soft\u00adhyphen{n}",
        "demo/" + "x" * 120 + "/f{n}.txt",
        "demo\\..\\escape{n}.txt",
    ]

    def build_fuzz_archive(path, rng):
        with tarfile.open(path, "w:gz") as tar:
            kind = rng.randrange(4)
            name = rng.choice(fuzz_names).format(n=rng.randrange(10))
            if kind == 0:
                payload = bytes(rng.randrange(256) for _ in range(rng.randrange(0, 32)))
                info = tarfile.TarInfo(name)
                info.size = len(payload)
                info.mode = rng.choice([0o644, 0o755, 0o600])
                tar.addfile(info, io.BytesIO(payload))
            elif kind == 1:
                info = tarfile.TarInfo(name)
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            elif kind == 2:
                info = tarfile.TarInfo(name)
                info.type = tarfile.SYMTYPE
                info.linkname = rng.choice(
                    ["file.txt", "../escape.txt", "/etc/passwd", "demo/inner"]
                )
                tar.addfile(info)
            else:
                info = tarfile.TarInfo(name)
                info.type = tarfile.FIFOTYPE
                tar.addfile(info)

    def fuzz_snapshot(root):
        if not root.exists():
            return None
        result = {}
        for path in sorted(root.rglob("*")):
            rel = str(path.relative_to(root))
            if path.is_symlink():
                result[rel] = ("link", os.readlink(path))
            elif path.is_file():
                result[rel] = ("file", hashlib.sha256(path.read_bytes()).hexdigest())
            elif path.is_dir():
                result[rel] = ("dir", "")
        return result

    fuzz_rng = random.Random(20261130)
    for index in range(30):
        archive = root / f"fuzz-{index}.tar.gz"
        build_fuzz_archive(archive, fuzz_rng)
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        manifest = root / f"fuzz-{index}.json"
        manifest.write_text(json.dumps({
            "schema_version": 2,
            "created_at": "2026-11-30T00:00:00+00:00",
            "tool": "proj-janitor",
            "version": "0.1.122",
            "include_artifacts": False,
            "always_archive": True,
            "records": [{
                "project": "demo",
                "source": str(root / "demo"),
                "strategy": "archive",
                "archive": str(archive),
                "sha256": digest,
                "archive_bytes": archive.stat().st_size,
                "source_bytes": 0,
            }],
        }), encoding="utf-8")
        outcomes = []
        for tool, command in (
            ("python", [sys.executable, "-m", "proj_janitor"]),
            ("rust", [str(RUST_CLI)]),
        ):
            destination = root / f"fuzz-{index}-{tool}"
            result = subprocess.run(
                [*command, "restore", str(manifest), "--dest", str(destination), "--yes"],
                cwd=ROOT,
                capture_output=True,
                text=True,
            )
            outcomes.append((result.returncode, destination))
        py_ok = outcomes[0][0] == 0
        rs_ok = outcomes[1][0] == 0
        assert py_ok == rs_ok, (
            f"fuzz case {index}: verdict differs py={outcomes[0][0]} rust={outcomes[1][0]}"
        )
        if py_ok:
            assert fuzz_snapshot(outcomes[0][1]) == fuzz_snapshot(outcomes[1][1]), (
                f"fuzz case {index}: extracted trees differ"
            )

print("Python and Rust schema v2 archive/Git bundle/retention compatibility passed.")
