use super::*;
#[cfg(unix)]
use crate::archive::find_unsafe_archive_paths;
#[cfg(unix)]
use crate::archive::remove_file_if_same;
use crate::archive::{
    archive_path_matches, archive_uncompressed_bytes, create_archive, extract_archive,
    safe_archive_link, safe_archive_path, safe_windows_component, sha256,
    validate_archive_for_verify, write_new_file,
};
use crate::backup::backup_cmd;
use crate::clean::remove_cleanup_target;
use crate::clean::tree_size;
#[cfg(windows)]
use crate::project::git_compatible_path;
use crate::project::{
    github_url, inspect, inspect_bundle_recovery, inspect_recovery, verify_local_tags,
};
use crate::restore::{
    RemoteProbe, estimated_restore_bytes, probe_lfs_batch_for_test, probe_remote, redact_remote,
    restore_cmd, validate_git_restore,
};
#[cfg(unix)]
use crate::restore::{RestoreInterrupted, run_git_with_timeout_opts};
use crate::retention::{apply_retention_plan, plan_retention};
use flate2::{Compression, write::GzEncoder};
use std::sync::atomic::{AtomicU64, Ordering};
use std::{fs::File, process::Command};
use tar::{Builder, EntryType, Header};

static NEXT_TEMP: AtomicU64 = AtomicU64::new(0);

#[test]
fn artifact_matching_uses_cleanup_rules() {
    assert!(is_artifact("node_modules"));
    assert!(is_artifact("bundle.pyc"));
    assert!(is_artifact(".venv"));
    assert!(is_artifact("dist-standalone"));
    assert!(!is_artifact("src"));
    assert!(!is_artifact(".git"));
    assert_eq!(is_artifact("NODE_MODULES"), cfg!(windows));
}

#[test]
fn bundle_eligibility_accepts_clean_local_branch() {
    let temp = TestDir::new();
    let project = temp.0.join("bundle-project");
    fs::create_dir_all(&project).unwrap();
    assert!(local_git(&project, &["init", "-q", "-b", "main"]));
    assert!(local_git(&project, &["config", "user.name", "Test User"]));
    assert!(local_git(
        &project,
        &["config", "user.email", "test@example.invalid"]
    ));
    fs::write(project.join("pyproject.toml"), "[project]\n").unwrap();
    fs::write(project.join("tracked.txt"), "local history\n").unwrap();
    assert!(local_git(&project, &["add", "."]));
    assert!(local_git(&project, &["commit", "-q", "-m", "local-only"]));
    let recovery = inspect_bundle_recovery(&inspect(&project).unwrap())
        .unwrap_or_else(|reason| panic!("bundle should be eligible: {reason}"));
    assert_eq!(recovery.branch, "main");
    assert_eq!(recovery.commit.len(), 40);
}

#[test]
fn retention_keeps_newest_and_only_removes_manifest_referenced_artifacts() {
    let temp = TestDir::new();
    let root = temp.0.join("backups");
    let project = root.join("demo");
    fs::create_dir_all(&project).unwrap();
    let old_archive = project.join("demo-20261101-100000.tar.gz");
    fs::write(&old_archive, b"old backup").unwrap();
    let old_manifest = project.join("manifest-20261101-100000.json");
    fs::write(
        &old_manifest,
        serde_json::to_vec(&serde_json::json!({
            "schema_version": 2,
            "records": [{
                "project": "demo",
                "strategy": "archive",
                "archive": old_archive,
            }],
        }))
        .unwrap(),
    )
    .unwrap();
    let latest_manifest = project.join("manifest-20261101-100000-2.json");
    let latest_bundle = project.join("demo-20261101-100000-2.bundle");
    fs::write(&latest_bundle, b"latest bundle").unwrap();
    fs::write(
        &latest_manifest,
        serde_json::to_vec(&serde_json::json!({
            "schema_version": 2,
            "records": [{
                "project": "demo",
                "strategy": "git_bundle",
                "archive": latest_bundle,
            }],
        }))
        .unwrap(),
    )
    .unwrap();
    let orphan = project.join("orphan.bundle");
    fs::write(&orphan, b"keep unreferenced files").unwrap();

    let plan = plan_retention(&root, 1).unwrap();
    assert_eq!(plan.kept_manifests, 1);
    assert_eq!(plan.manifests.len(), 1);
    assert_eq!(plan.artifacts.len(), 1);

    let result = apply_retention_plan(plan);
    assert!(result.errors.is_empty(), "{:?}", result.errors);
    assert_eq!(result.deleted.len(), 2);
    assert!(!old_manifest.exists());
    assert!(!old_archive.exists());
    assert!(latest_manifest.exists());
    assert!(latest_bundle.exists());
    assert!(orphan.exists());
}

#[test]
fn retention_accepts_encrypted_artifacts() {
    let temp = TestDir::new();
    let root = temp.0.join("backups");
    let project = root.join("demo");
    fs::create_dir_all(&project).unwrap();
    let old_archive = project.join("demo-20261101-100000.tar.gz.enc");
    fs::write(&old_archive, b"old encrypted").unwrap();
    let old_manifest = project.join("manifest-20261101-100000.json");
    fs::write(
        &old_manifest,
        serde_json::to_vec(&serde_json::json!({
            "schema_version": 2,
            "records": [{
                "project": "demo",
                "strategy": "archive",
                "archive": old_archive,
                "encryption": "openssl-aes-256-cbc-pbkdf2",
            }],
        }))
        .unwrap(),
    )
    .unwrap();
    let new_archive = project.join("demo-20261101-110000.tar.gz.enc");
    fs::write(&new_archive, b"new encrypted").unwrap();
    let new_manifest = project.join("manifest-20261101-110000.json");
    fs::write(
        &new_manifest,
        serde_json::to_vec(&serde_json::json!({
            "schema_version": 2,
            "records": [{
                "project": "demo",
                "strategy": "archive",
                "archive": new_archive,
                "encryption": "openssl-aes-256-cbc-pbkdf2",
            }],
        }))
        .unwrap(),
    )
    .unwrap();

    let plan = plan_retention(&root, 1).unwrap();
    assert_eq!(plan.kept_manifests, 1);
    assert_eq!(plan.artifacts.len(), 1);
    let result = apply_retention_plan(plan);
    assert!(result.errors.is_empty(), "{:?}", result.errors);
    assert!(!old_manifest.exists());
    assert!(!old_archive.exists());
    assert!(new_manifest.exists());
    assert!(new_archive.exists());
}

#[test]
fn retention_refuses_unknown_manifest_strategy() {
    let temp = TestDir::new();
    let root = temp.0.join("backups");
    let project = root.join("demo");
    fs::create_dir_all(&project).unwrap();
    fs::write(
        project.join("manifest-20261101-100000.json"),
        serde_json::to_vec(&serde_json::json!({
            "schema_version": 2,
            "records": [{"project": "demo", "strategy": ["unknown"]}],
        }))
        .unwrap(),
    )
    .unwrap();
    assert!(plan_retention(&root, 1).is_err());
}

#[test]
fn retention_refuses_noninteger_manifest_schema_version() {
    let temp = TestDir::new();
    let root = temp.0.join("backups");
    let project = root.join("demo");
    fs::create_dir_all(&project).unwrap();
    fs::write(
        project.join("manifest-20261101-100000.json"),
        br#"{"schema_version":2.0,"records":[{"project":"demo","strategy":"git"}]}"#,
    )
    .unwrap();
    assert!(plan_retention(&root, 1).is_err());
}

#[test]
fn retention_refuses_nonportable_project_name() {
    for name in ["CON", "demo\u{7f}", "CONıN$"] {
        let temp = TestDir::new();
        let root = temp.0.join("backups");
        let project = root.join("demo");
        fs::create_dir_all(&project).unwrap();
        fs::write(
            project.join("manifest-20261101-100000.json"),
            serde_json::to_vec(&serde_json::json!({
                "schema_version": 2,
                "records": [{"project": name, "strategy": "git"}],
            }))
            .unwrap(),
        )
        .unwrap();
        assert!(plan_retention(&root, 1).is_err());
    }
}

#[test]
fn retention_ignores_manifest_suffix_outside_u64_range() {
    let temp = TestDir::new();
    let root = temp.0.join("backups");
    let project = root.join("demo");
    fs::create_dir_all(&project).unwrap();
    let manifest = project.join("manifest-20261101-100000-18446744073709551616.json");
    fs::write(
        &manifest,
        serde_json::to_vec(&serde_json::json!({
            "schema_version": 2,
            "records": [{"project": "demo", "strategy": "git"}],
        }))
        .unwrap(),
    )
    .unwrap();

    let plan = plan_retention(&root, 1).unwrap();
    assert_eq!(plan.kept_manifests, 0);
    assert!(plan.manifests.is_empty());
    assert!(manifest.exists());
}

#[cfg(windows)]
#[test]
fn git_file_arguments_remove_windows_verbatim_path_prefix() {
    assert_eq!(
        git_compatible_path(Path::new(r"\\?\C:\temp\bundle")),
        PathBuf::from(r"C:\temp\bundle")
    );
    assert_eq!(
        git_compatible_path(Path::new(r"\\?\UNC\server\share\bundle")),
        PathBuf::from(r"\\server\share\bundle")
    );
}

#[cfg(not(windows))]
#[test]
fn backup_rejects_windows_reserved_project_names_before_writing() {
    let temp = TestDir::new();
    let project = temp.0.join("CON");
    if !pushed_github_fixture(&project) {
        eprintln!("git unavailable; skipping project-name fixture");
        return;
    }
    let backup_dir = temp.0.join("backups");
    let error = backup_cmd(
        std::slice::from_ref(&project),
        Some(backup_dir.clone()),
        None,
        false,
        false,
        false, // include_unmarked
        false,
        false,
        false,
        &[],
        false,
        false,
        false,
        false,
        false,
        false,
        None,
        false,
    )
    .unwrap_err();
    assert!(error.to_string().contains("unsafe project name: CON"));
    assert!(!backup_dir.exists());
}

#[cfg(target_os = "linux")]
#[test]
fn backup_rejects_non_utf8_project_paths_before_writing() {
    use std::os::unix::ffi::OsStrExt;

    let temp = TestDir::new();
    let project = temp.0.join(std::ffi::OsStr::from_bytes(b"demo\xff"));
    fs::create_dir_all(&project).unwrap();
    fs::write(project.join("Cargo.toml"), b"[package]\nname='demo'\n").unwrap();
    let backup_dir = temp.0.join("backups");
    let error = backup_cmd(
        std::slice::from_ref(&project),
        Some(backup_dir.clone()),
        None,
        false,
        false,
        false, // include_unmarked
        false,
        false,
        false,
        &[],
        false,
        false,
        false,
        false,
        false,
        false,
        None,
        false,
    )
    .unwrap_err();
    assert!(
        error
            .to_string()
            .contains("project path is not valid UTF-8")
    );
    assert!(!backup_dir.exists());
}

struct TestDir(PathBuf);
impl TestDir {
    fn new() -> Self {
        let path = env::temp_dir().join(format!(
            "projjan-test-{}-{}",
            std::process::id(),
            NEXT_TEMP.fetch_add(1, Ordering::Relaxed)
        ));
        fs::create_dir_all(&path).unwrap();
        Self(path)
    }
}
impl Drop for TestDir {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn local_git(path: &Path, args: &[&str]) -> bool {
    Command::new("git")
        .arg("-C")
        .arg(path)
        .args(args)
        .env("GIT_CONFIG_NOSYSTEM", "1")
        .env("GIT_TERMINAL_PROMPT", "0")
        .output()
        .is_ok_and(|output| output.status.success())
}

fn pushed_github_fixture(path: &Path) -> bool {
    if !Command::new("git")
        .arg("--version")
        .output()
        .is_ok_and(|o| o.status.success())
    {
        return false;
    }
    fs::create_dir_all(path).unwrap();
    assert!(
        Command::new("git")
            .args(["init", "-b", "main"])
            .arg(path)
            .output()
            .is_ok_and(|s| s.status.success())
    );
    let configured = local_git(path, &["config", "user.name", "Test User"])
        && local_git(path, &["config", "user.email", "test@example.invalid"]);
    assert!(configured, "could not configure local Git fixture");
    fs::write(path.join("pyproject.toml"), "[project]\nname='demo'\n").unwrap();
    fs::write(path.join("tracked.txt"), "clean\n").unwrap();
    assert!(
        local_git(path, &["add", "."]),
        "could not stage Git fixture"
    );
    assert!(
        local_git(path, &["commit", "-m", "fixture"]),
        "could not commit Git fixture"
    );
    let ready = local_git(
        path,
        &[
            "config",
            "remote.origin.url",
            "https://user:token@github.com/team/demo.git",
        ],
    ) && local_git(path, &["config", "branch.main.remote", "origin"])
        && local_git(
            path,
            &[
                "config",
                "remote.origin.fetch",
                "+refs/heads/*:refs/remotes/origin/*",
            ],
        )
        && local_git(path, &["config", "branch.main.merge", "refs/heads/main"])
        && local_git(path, &["update-ref", "refs/remotes/origin/main", "HEAD"]);
    assert!(ready, "could not configure pushed Git fixture");
    true
}

fn git_ok(path: &Path, args: &[&str]) -> bool {
    Command::new("git")
        .args(args)
        .arg(path)
        .env("GIT_CONFIG_NOSYSTEM", "1")
        .output()
        .is_ok_and(|output| output.status.success())
}

fn raw_test_archive(
    temp: &TestDir,
    archive_name: &str,
    member_name: &str,
    link_target: Option<&str>,
) -> PathBuf {
    let archive_path = temp.0.join(archive_name);
    let mut header = Header::new_gnu();
    header.set_entry_type(if link_target.is_some() {
        EntryType::Symlink
    } else {
        EntryType::Regular
    });
    header.set_mode(0o644);
    header.set_size(if link_target.is_some() { 0 } else { 4 });
    header.set_path("demo/safe-entry").unwrap();
    if let Some(target) = link_target {
        header.set_link_name_literal(target.as_bytes()).unwrap();
    }
    let name = member_name.as_bytes();
    assert!(name.len() < 100);
    let raw = header.as_mut_bytes();
    raw[..100].fill(0);
    raw[..name.len()].copy_from_slice(name);
    header.set_cksum();

    let encoder = GzEncoder::new(File::create(&archive_path).unwrap(), Compression::default());
    let mut tar = Builder::new(encoder);
    let data: &[u8] = if link_target.is_some() { b"" } else { b"evil" };
    tar.append(&header, data).unwrap();
    tar.into_inner().unwrap().finish().unwrap();
    archive_path
}

fn raw_hardlink_archive(temp: &TestDir) -> PathBuf {
    let archive_path = temp.0.join("hardlink.tar.gz");
    let encoder = GzEncoder::new(File::create(&archive_path).unwrap(), Compression::default());
    let mut tar = Builder::new(encoder);
    let mut file = Header::new_gnu();
    file.set_entry_type(EntryType::Regular);
    file.set_mode(0o644);
    file.set_size(4);
    file.set_path("demo/file.txt").unwrap();
    file.set_cksum();
    tar.append(&file, &b"data"[..]).unwrap();

    let mut hardlink = Header::new_gnu();
    hardlink.set_entry_type(EntryType::Link);
    hardlink.set_mode(0o644);
    hardlink.set_size(0);
    hardlink.set_link_name("demo/file.txt").unwrap();
    hardlink.set_cksum();
    tar.append_link(&mut hardlink, "demo/hardlink.txt", "demo/file.txt")
        .unwrap();
    tar.into_inner().unwrap().finish().unwrap();
    archive_path
}

fn raw_case_collision_archive(temp: &TestDir) -> PathBuf {
    let archive_path = temp.0.join("case-collision.tar.gz");
    let encoder = GzEncoder::new(File::create(&archive_path).unwrap(), Compression::default());
    let mut tar = Builder::new(encoder);
    for name in ["demo/Dir/one.txt", "demo/dir/two.txt"] {
        let mut file = Header::new_gnu();
        file.set_entry_type(EntryType::Regular);
        file.set_mode(0o644);
        file.set_size(1);
        file.set_path(name).unwrap();
        file.set_cksum();
        tar.append(&file, &b"x"[..]).unwrap();
    }
    tar.into_inner().unwrap().finish().unwrap();
    archive_path
}

fn raw_windows_traversal_archive(temp: &TestDir) -> PathBuf {
    raw_test_archive(
        temp,
        "windows-traversal.tar.gz",
        r"demo/src\..\..\escape.txt",
        None,
    )
}

fn raw_special_archive(
    temp: &TestDir,
    archive_name: &str,
    member_name: &str,
    entry_type: EntryType,
) -> PathBuf {
    let archive_path = temp.0.join(archive_name);
    let encoder = GzEncoder::new(File::create(&archive_path).unwrap(), Compression::default());
    let mut tar = Builder::new(encoder);
    let mut header = Header::new_gnu();
    header.set_entry_type(entry_type);
    header.set_mode(0o644);
    header.set_size(0);
    header.set_path(member_name).unwrap();
    header.set_cksum();
    tar.append(&header, &[][..]).unwrap();
    tar.into_inner().unwrap().finish().unwrap();
    archive_path
}

#[test]
fn github_remote_validation_accepts_supported_forms_and_redacts_https_tokens() {
    assert_eq!(
        github_url("https://alice:secret@github.com/team/project.git").as_deref(),
        Some("https://github.com/team/project.git")
    );
    assert_eq!(
        github_url("git@github.com:team/project.git").as_deref(),
        Some("git@github.com:team/project.git")
    );
    assert_eq!(
        github_url("ssh://git@github.com/team/project").as_deref(),
        Some("ssh://git@github.com/team/project")
    );
    assert!(github_url("https://github.com.attacker.invalid/team/project").is_none());
    assert!(github_url("https://github.com/team/project/extra").is_none());
    assert_eq!(
        redact_remote("https://alice:secret@github.com/team/project"),
        "https://github.com/team/project"
    );
}

#[test]
fn restore_rejects_git_options_and_malformed_commit_ids() {
    assert!(validate_git_restore("https://github.com/team/project.git", &"a".repeat(40)).is_ok());
    assert!(validate_git_restore("--upload-pack=evil", &"a".repeat(40)).is_err());
    assert!(validate_git_restore("https://github.com/team/project.git", "--help").is_err());
    assert!(validate_git_restore("https://github.com/team/project.git", "abc").is_err());
}

#[test]
fn archive_paths_and_links_cannot_escape_project_root() {
    assert!(safe_archive_path(
        Path::new("project/src/main.rs"),
        "project"
    ));
    assert!(!safe_archive_path(
        Path::new("project/../../outside"),
        "project"
    ));
    assert!(!safe_archive_path(
        Path::new(r"project/src\..\..\outside"),
        "project"
    ));
    assert!(!safe_archive_path(Path::new("/project/file"), "project"));
    assert!(safe_archive_link(
        Path::new("project/src/link"),
        Path::new("../pyproject.toml"),
        "project"
    ));
    assert!(!safe_archive_link(
        Path::new("project/link"),
        Path::new("../../outside"),
        "project"
    ));
    assert!(!safe_archive_link(
        Path::new("project/link"),
        Path::new("/etc/passwd"),
        "project"
    ));
}

#[cfg(unix)]
#[test]
fn archive_paths_reject_non_utf8_components() {
    use std::os::unix::ffi::OsStrExt;

    let path = Path::new(std::ffi::OsStr::from_bytes(b"project/main\xff.py"));
    assert!(!safe_archive_path(path, "project"));
}

#[test]
fn manifest_v2_accepts_python_style_null_record_fields() {
    let json = r#"{
            "schema_version":2,
            "created_at":"2026-10-24T00:00:00+00:00",
            "tool":"proj-janitor",
            "version":"0.1.0",
            "include_artifacts":false,
            "always_archive":false,
            "records":[{
                "project":"demo","source":"/tmp/demo","archive":null,
                "archive_bytes":0,"source_bytes":1,"sha256":null,"strategy":"git",
                "remote":"origin","remote_url":"https://github.com/team/demo",
                "branch":"main","commit":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                "upstream":"origin/main","verified":"local-ref","fallback_reason":null
            }]
        }"#;
    let manifest: Manifest = serde_json::from_str(json).unwrap();
    assert_eq!(manifest.records[0].strategy, "git");
    assert!(manifest.records[0].archive.is_none());
}

#[test]
fn archive_round_trip_keeps_files_executable_and_internal_symlinks() {
    let temp = TestDir::new();
    let project = temp.0.join("demo");
    fs::create_dir_all(project.join("src/subdir")).unwrap();
    fs::create_dir_all(project.join("target/cache")).unwrap();
    fs::write(project.join("pyproject.toml"), "[project]\n").unwrap();
    fs::write(project.join("src/main.sh"), "#!/bin/sh\necho ok\n").unwrap();
    fs::write(project.join("src/subdir/data.txt"), "directory target\n").unwrap();
    fs::write(project.join("target/cache/blob"), "regenerable").unwrap();
    #[cfg(unix)]
    {
        use std::os::unix::fs::{PermissionsExt, symlink};
        fs::set_permissions(
            project.join("src/main.sh"),
            fs::Permissions::from_mode(0o755),
        )
        .unwrap();
        symlink("main.sh", project.join("src/current")).unwrap();
        symlink("subdir", project.join("src/current-dir")).unwrap();
    }
    #[cfg(windows)]
    {
        use std::os::windows::fs::{symlink_dir, symlink_file};
        // shortcut: skip Windows link round-trip when the test runner lacks symlink privilege.
        if let Err(error) = symlink_file("main.sh", project.join("src/current")) {
            eprintln!("Windows symlink privilege unavailable; skipping link round-trip: {error}");
            return;
        }
        if let Err(error) = symlink_dir("subdir", project.join("src/current-dir")) {
            eprintln!("Windows symlink privilege unavailable; skipping link round-trip: {error}");
            return;
        }
    }

    let archive = temp.0.join("demo.tar.gz");
    create_archive(&project, &archive, false, false, &[], false).unwrap();
    let restored = temp.0.join("restored/demo");
    extract_archive(&archive, &restored, "demo").unwrap();

    assert_eq!(
        fs::read_to_string(restored.join("pyproject.toml")).unwrap(),
        "[project]\n"
    );
    assert!(!restored.join("target").exists());
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        assert_eq!(
            fs::metadata(restored.join("src/main.sh"))
                .unwrap()
                .permissions()
                .mode()
                & 0o777,
            0o755
        );
        assert_eq!(
            fs::read_link(restored.join("src/current")).unwrap(),
            PathBuf::from("main.sh")
        );
        assert_eq!(
            fs::read_link(restored.join("src/current-dir")).unwrap(),
            PathBuf::from("subdir")
        );
    }
    #[cfg(windows)]
    {
        use std::os::windows::fs::FileTypeExt;
        assert!(
            fs::symlink_metadata(restored.join("src/current"))
                .unwrap()
                .file_type()
                .is_symlink_file()
        );
        assert!(
            fs::symlink_metadata(restored.join("src/current-dir"))
                .unwrap()
                .file_type()
                .is_symlink_dir()
        );
        assert_eq!(
            fs::read_link(restored.join("src/current")).unwrap(),
            PathBuf::from("main.sh")
        );
        assert_eq!(
            fs::read_link(restored.join("src/current-dir")).unwrap(),
            PathBuf::from("subdir")
        );
        println!("Windows file and directory symlink round-trip verified");
    }
}

#[test]
fn restore_extracts_gnu_sparse_members_from_existing_archives() {
    use flate2::read::GzDecoder;
    use tar::Archive;

    // Portable fixture (GNU tar -S): do not rely on OS hole detection via
    // Builder::sparse, which skips GNU sparse headers on APFS/NTFS.
    const FIXTURE: &[u8] = include_bytes!("../tests/fixtures/gnu-sparse-demo.tar.gz");

    let temp = TestDir::new();
    let archive = temp.0.join("demo-sparse.tar.gz");
    fs::write(&archive, FIXTURE).unwrap();

    {
        let file = File::open(&archive).unwrap();
        let mut ar = Archive::new(GzDecoder::new(file));
        let mut saw_sparse = false;
        for entry in ar.entries().unwrap() {
            let entry = entry.unwrap();
            if entry.path().unwrap().ends_with("kernel.elf") {
                assert!(
                    entry.header().entry_type().is_gnu_sparse(),
                    "fixture must use GNU sparse, got {:?}",
                    entry.header().entry_type()
                );
                saw_sparse = true;
            }
        }
        assert!(saw_sparse);
    }

    let restored = temp.0.join("restored/demo");
    extract_archive(&archive, &restored, "demo").unwrap();
    let got = fs::read(restored.join("assets/kernel.elf")).unwrap();
    assert_eq!(&got[..3], b"HDR");
    assert_eq!(&got[got.len() - 4..], b"TAIL");
    assert_eq!(got.len(), 256 * 1024 + 4);
}

#[cfg(unix)]
#[test]
fn archive_round_trip_keeps_symlink_targets_longer_than_ustar_limit() {
    use std::os::unix::fs::symlink;

    // ustar linkname is 100 bytes; TxPlane-style relative toolchain paths exceed it.
    // Keep the resolved target inside the project so safe_archive_link accepts it.
    let target = PathBuf::from(
        "../../../sdk-and-tools/crates/txplane-build/config/targets/rv32im-ilp32/riscv32im-unknown-linux-musl.json",
    );
    assert!(
        target.to_string_lossy().len() > 100,
        "fixture must exceed ustar linkname limit"
    );

    let temp = TestDir::new();
    let project = temp.0.join("demo");
    let link_dir = project.join("contract-examples/example/.platform");
    let real = project.join(
        "sdk-and-tools/crates/txplane-build/config/targets/rv32im-ilp32/riscv32im-unknown-linux-musl.json",
    );
    fs::create_dir_all(&link_dir).unwrap();
    fs::create_dir_all(real.parent().unwrap()).unwrap();
    fs::write(project.join("pyproject.toml"), "[project]\n").unwrap();
    fs::write(&real, "{}\n").unwrap();
    symlink(&target, link_dir.join("riscv32im-unknown-linux-musl.json")).unwrap();

    let archive = temp.0.join("demo.tar.gz");
    create_archive(&project, &archive, true, false, &[], false).unwrap();
    let restored = temp.0.join("restored/demo");
    extract_archive(&archive, &restored, "demo").unwrap();
    assert_eq!(
        fs::read_link(
            restored.join("contract-examples/example/.platform/riscv32im-unknown-linux-musl.json")
        )
        .unwrap(),
        target
    );
}

#[cfg(unix)]
#[test]
fn backup_rejects_symlink_targets_outside_project() {
    use std::os::unix::fs::symlink;

    let temp = TestDir::new();
    let project = temp.0.join("demo");
    fs::create_dir_all(project.join("src")).unwrap();
    fs::write(project.join("pyproject.toml"), "[project]\n").unwrap();
    let outside = temp.0.join("outside.txt");
    fs::write(&outside, "outside\n").unwrap();
    symlink(&outside, project.join("src/outside-link")).unwrap();

    let archive = temp.0.join("demo.tar.gz");
    let error = create_archive(&project, &archive, false, false, &[], false).unwrap_err();

    assert!(
        error
            .to_string()
            .contains("archive symlink escapes project")
    );
}

#[cfg(unix)]
#[test]
fn backup_rejects_windows_traversal_member_names() {
    let temp = TestDir::new();
    let project = temp.0.join("demo");
    fs::create_dir_all(&project).unwrap();
    fs::write(project.join("pyproject.toml"), "[project]\n").unwrap();
    fs::write(project.join(r"src\..\..\escape.txt"), "bad\n").unwrap();
    let archive = temp.0.join("demo.tar.gz");

    let error = create_archive(&project, &archive, false, false, &[], false).unwrap_err();

    assert!(error.to_string().contains("unsafe archive path"));
    assert!(!archive.exists());
}

#[cfg(unix)]
#[test]
fn backup_rejects_colon_in_filename_with_hint() {
    let temp = TestDir::new();
    let project = temp.0.join("demo");
    let nested = project.join("src/core/prelink");
    fs::create_dir_all(&nested).unwrap();
    fs::write(project.join("pyproject.toml"), "[project]\n").unwrap();
    // Accidental editor/LSP artifact: "file.rs:line:col" as a literal filename.
    fs::write(nested.join("link.rs:25:5"), "").unwrap();
    let archive = temp.0.join("demo.tar.gz");

    let error = create_archive(&project, &archive, false, false, &[], false).unwrap_err();
    let msg = error.to_string();

    assert!(msg.contains("unsafe archive path"));
    assert!(msg.contains("contains ':'"));
    assert!(msg.contains("link.rs:25:5"));
    assert!(!archive.exists());
}

#[cfg(unix)]
#[test]
fn find_unsafe_archive_paths_lists_colon_artifacts() {
    let temp = TestDir::new();
    let project = temp.0.join("demo");
    let nested = project.join("src/core/prelink");
    fs::create_dir_all(&nested).unwrap();
    fs::write(project.join("ok.rs"), "fn main() {}\n").unwrap();
    fs::write(nested.join("link.rs:25:5"), "").unwrap();
    fs::write(nested.join("mod.rs:1:1"), "").unwrap();

    let hits = find_unsafe_archive_paths(&project, false, false, &[], false).unwrap();
    assert_eq!(
        hits,
        vec![
            "src/core/prelink/link.rs:25:5".to_owned(),
            "src/core/prelink/mod.rs:1:1".to_owned(),
        ]
    );
}

#[test]
fn backup_output_creation_never_overwrites_existing_files() {
    let temp = TestDir::new();
    let project = temp.0.join("demo");
    fs::create_dir_all(&project).unwrap();
    fs::write(project.join("pyproject.toml"), "[project]\n").unwrap();
    let archive = temp.0.join("demo.tar.gz");
    fs::write(&archive, "keep existing archive").unwrap();
    assert!(create_archive(&project, &archive, false, false, &[], false).is_err());
    assert_eq!(
        fs::read_to_string(&archive).unwrap(),
        "keep existing archive"
    );

    let manifest = temp.0.join("manifest.json");
    let identity = write_new_file(&manifest, b"manifest contents").unwrap();
    assert!(archive_path_matches(&manifest, &identity));
    fs::remove_file(&manifest).unwrap();
    fs::write(&manifest, "keep existing manifest").unwrap();
    assert!(write_new_file(&manifest, b"replacement").is_err());
    assert_eq!(
        fs::read_to_string(manifest).unwrap(),
        "keep existing manifest"
    );
}

#[cfg(unix)]
#[test]
fn failed_output_cleanup_preserves_a_replacement_file() {
    let temp = TestDir::new();
    let output = temp.0.join("manifest.json");
    fs::write(&output, "original").unwrap();
    let identity = same_file::Handle::from_path(&output).unwrap();
    fs::rename(&output, temp.0.join("original.json")).unwrap();
    fs::write(&output, "replacement").unwrap();

    remove_file_if_same(&output, identity);

    assert_eq!(fs::read_to_string(output).unwrap(), "replacement");
}

#[cfg(unix)]
#[test]
fn backup_outputs_are_private_to_the_current_user() {
    use std::os::unix::fs::PermissionsExt;

    let temp = TestDir::new();
    let project = temp.0.join("demo");
    fs::create_dir_all(&project).unwrap();
    fs::write(project.join("pyproject.toml"), "[project]\n").unwrap();
    let backup_dir = temp.0.join("backups");

    backup_cmd(
        std::slice::from_ref(&project),
        Some(backup_dir.clone()),
        None,
        false,
        false,
        false, // include_unmarked
        false,
        true,
        false,
        &[],
        false,
        false,
        false,
        false,
        false,
        false,
        None,
        false,
    )
    .unwrap();

    for path in [&backup_dir, &backup_dir.join("demo")] {
        let mode = fs::metadata(path).unwrap().permissions().mode();
        assert_eq!(mode & 0o077, 0);
        assert_eq!(mode & 0o700, 0o700);
    }
    for entry in fs::read_dir(backup_dir.join("demo")).unwrap() {
        let mode = entry.unwrap().metadata().unwrap().permissions().mode();
        assert_eq!(mode & 0o077, 0);
        assert_eq!(mode & 0o600, 0o600);
    }
}

#[test]
fn backup_uses_url_only_when_safe_and_archives_dirty_git_projects() {
    let temp = TestDir::new();
    let project = temp.0.join("demo");
    if !pushed_github_fixture(&project) {
        eprintln!("git unavailable; skipping Git recovery fixture");
        return;
    }
    let project_info = inspect(&project).unwrap();
    assert!(
        inspect_recovery(&project_info).is_ok(),
        "{:?}",
        inspect_recovery(&project_info).err()
    );
    let backup_dir = temp.0.join("backups");
    backup_cmd(
        std::slice::from_ref(&project),
        Some(backup_dir.clone()),
        None,
        false,
        false,
        false, // include_unmarked
        false,
        false,
        false,
        &[],
        false,
        false,
        false,
        false,
        false,
        false,
        None,
        false,
    )
    .unwrap();

    let project_backup = backup_dir.join("demo");
    let manifest_path = fs::read_dir(project_backup)
        .unwrap()
        .map(|entry| entry.unwrap().path())
        .find(|path| {
            path.extension()
                .is_some_and(|extension| extension == "json")
        })
        .unwrap();
    let manifest: Manifest = serde_json::from_slice(&fs::read(&manifest_path).unwrap()).unwrap();
    let record = &manifest.records[0];
    assert_eq!(record.strategy, "git");
    assert!(record.archive.is_none());
    assert_eq!(
        record.remote_url.as_deref(),
        Some("https://github.com/team/demo.git")
    );
    assert!(!serde_json::to_string(&manifest).unwrap().contains("token"));

    assert!(local_git(
        &project,
        &[
            "remote",
            "set-url",
            "origin",
            "https://github.com/team/demo.git"
        ]
    ));
    fs::write(project.join("tracked.txt"), "modified\n").unwrap();
    backup_cmd(
        &[project],
        Some(backup_dir.clone()),
        None,
        false,
        false,
        false, // include_unmarked
        false,
        false,
        false,
        &[],
        false,
        false,
        false,
        false,
        false,
        false,
        None,
        false,
    )
    .unwrap();
    let archive_manifest_path = fs::read_dir(backup_dir.join("demo"))
        .unwrap()
        .map(|entry| entry.unwrap().path())
        .find(|path| {
            path.extension()
                .is_some_and(|extension| extension == "json")
                && path != &manifest_path
        })
        .unwrap();
    let archive_manifest: Manifest =
        serde_json::from_slice(&fs::read(archive_manifest_path).unwrap()).unwrap();
    let archive_record = &archive_manifest.records[0];
    assert_eq!(archive_record.strategy, "archive");
    assert_eq!(
        archive_record.fallback_reason.as_deref(),
        Some("working tree is not clean")
    );
    assert!(Path::new(archive_record.archive.as_deref().unwrap()).is_file());
}

#[test]
fn git_recovery_rejects_credentials_in_submodule_urls() {
    let temp = TestDir::new();
    let project = temp.0.join("demo");
    if !pushed_github_fixture(&project) {
        eprintln!("git unavailable; skipping Git submodule URL fixture");
        return;
    }
    assert!(local_git(
        &project,
        &[
            "remote",
            "set-url",
            "origin",
            "https://github.com/team/demo.git"
        ]
    ));
    fs::write(
        project.join(".gitmodules"),
        "[submodule \"private\"]\n\tpath = vendor/private\n\turl = https://alice:submodule-secret@github.com/team/private.git\n",
    )
    .unwrap();
    assert!(local_git(&project, &["add", ".gitmodules"]));
    assert!(local_git(
        &project,
        &["commit", "-m", "configure submodule"]
    ));
    assert!(local_git(
        &project,
        &["update-ref", "refs/remotes/origin/main", "HEAD"]
    ));

    let configured = crate::project::submodule_config(&project).unwrap();
    assert_eq!(
        configured[0].url,
        "https://alice:submodule-secret@github.com/team/private.git"
    );
    assert!(crate::project::url_has_sensitive_data(&configured[0].url));
    assert!(crate::project::url_has_sensitive_data(
        "https://github.com/team/private.git?token=secret"
    ));
    assert!(crate::project::url_has_sensitive_data(
        "ssh://git:secret@github.com/team/private.git"
    ));
    assert!(crate::project::url_has_sensitive_data(
        "http://token@github.com/team/private.git"
    ));
    assert!(crate::project::url_has_sensitive_data(
        "ssh://git@github.com:bad/team/private.git"
    ));
    assert!(!crate::project::url_has_sensitive_data(
        "ssh://git@github.com/team/private.git"
    ));
    let project_info = inspect(&project).unwrap();
    let reason = match inspect_recovery(&project_info) {
        Ok(_) => panic!("credentialed submodule URL was accepted"),
        Err(reason) => reason,
    };
    assert_eq!(reason, "submodule URL contains credentials or query data");
    assert!(!reason.contains("submodule-secret"));
}

#[test]
fn backup_rejects_sensitive_unsupported_remote_without_archiving() {
    let temp = TestDir::new();
    let project = temp.0.join("demo");
    if !pushed_github_fixture(&project) {
        eprintln!("git unavailable; skipping sensitive remote fixture");
        return;
    }
    assert!(local_git(
        &project,
        &[
            "remote",
            "set-url",
            "origin",
            "https://github.com/team/demo.git?token=remote-secret"
        ]
    ));
    let backup_dir = temp.0.join("backups");
    let error = crate::backup::backup_cmd(
        std::slice::from_ref(&project),
        Some(backup_dir.clone()),
        None,
        false,
        false,
        false, // include_unmarked
        false,
        false,
        false,
        &[],
        false,
        false,
        false,
        false,
        false,
        false,
        None,
        false,
    )
    .unwrap_err();
    assert!(!error.to_string().contains("remote-secret"));
    assert!(!backup_dir.join("demo").exists());
}

#[test]
fn backup_rejects_archiving_with_a_sensitive_secondary_remote_url() {
    let temp = TestDir::new();
    let project = temp.0.join("demo");
    if !pushed_github_fixture(&project) {
        eprintln!("git unavailable; skipping credentialed dirty remote fixture");
        return;
    }
    assert!(local_git(
        &project,
        &[
            "remote",
            "set-url",
            "origin",
            "https://github.com/team/demo.git"
        ]
    ));
    assert!(local_git(
        &project,
        &[
            "config",
            "--add",
            "remote.origin.url",
            "https://user:token@github.com/team/demo.git"
        ]
    ));
    fs::write(project.join("tracked.txt"), "dirty\n").unwrap();
    let backup_dir = temp.0.join("backups");
    let error = crate::backup::backup_cmd(
        std::slice::from_ref(&project),
        Some(backup_dir.clone()),
        None,
        false,
        false,
        false, // include_unmarked
        false,
        false,
        false,
        &[],
        false,
        false,
        false,
        false,
        false,
        false,
        None,
        false,
    )
    .unwrap_err();
    assert!(
        error
            .to_string()
            .contains("one or more backup operations failed")
    );
    assert!(!error.to_string().contains("token"));
    assert!(!backup_dir.join("demo").exists());
}

#[test]
fn backup_rejects_archiving_with_a_credentialed_push_url() {
    let temp = TestDir::new();
    let project = temp.0.join("demo");
    if !pushed_github_fixture(&project) {
        eprintln!("git unavailable; skipping credentialed push URL fixture");
        return;
    }
    assert!(local_git(
        &project,
        &[
            "remote",
            "set-url",
            "origin",
            "https://github.com/team/demo.git"
        ]
    ));
    assert!(local_git(
        &project,
        &[
            "remote",
            "set-url",
            "--push",
            "origin",
            "https://token:push-secret@github.com/team/demo.git"
        ]
    ));
    fs::write(project.join("tracked.txt"), "dirty\n").unwrap();
    let backup_dir = temp.0.join("backups");
    let error = crate::backup::backup_cmd(
        std::slice::from_ref(&project),
        Some(backup_dir.clone()),
        None,
        false,
        false,
        false, // include_unmarked
        false,
        false,
        false,
        &[],
        false,
        false,
        false,
        false,
        false,
        false,
        None,
        false,
    )
    .unwrap_err();
    assert!(
        error
            .to_string()
            .contains("one or more backup operations failed")
    );
    assert!(!error.to_string().contains("push-secret"));
    assert!(!backup_dir.join("demo").exists());
}

#[test]
fn backup_rejects_archiving_with_sensitive_git_auth_config() {
    let settings = [
        (
            "include.path",
            "credentials.inc",
            "Git config contains HTTP extraHeader",
            "extra-secret",
        ),
        (
            "credential.password",
            "config-secret",
            "Git config contains credential passwords",
            "config-secret",
        ),
        (
            "credential.helper",
            "!echo helper-secret",
            "Git config contains an inline credential helper",
            "helper-secret",
        ),
        (
            "credential.https://github.com.helper",
            "!echo url-helper-secret",
            "Git config contains an inline credential helper",
            "url-helper-secret",
        ),
        (
            "credential.helper",
            "manager --oauth-token=argument-secret",
            "Git config contains sensitive credential helper arguments",
            "argument-secret",
        ),
        (
            "credential.helper",
            "manager --config=ZXhhbXBsZQ==",
            "Git config contains sensitive credential helper arguments",
            "ZXhhbXBsZQ==",
        ),
        (
            "core.sshCommand",
            "sshpass -p ssh-password-secret ssh",
            "Git config contains a custom SSH command",
            "ssh-password-secret",
        ),
        (
            "core.sshCommand",
            "ssh -i .ssh/id_ed25519",
            "Git config contains a custom SSH command",
            "private-key",
        ),
        (
            "core.sshCommand",
            "sh -c 'echo helper-secret'",
            "Git config contains a custom SSH command",
            "helper-secret",
        ),
        (
            "credential.helper",
            "store --file=.git-credentials",
            "Git config points to a credential file inside the project",
            "store-secret",
        ),
        (
            "credential.helper",
            "store --file='.git-credentials'",
            "Git config contains sensitive credential helper arguments",
            "quoted-store-secret",
        ),
        (
            "credential.helper",
            "store --file $HOME/.git-credentials",
            "Git config contains sensitive credential helper arguments",
            "expanded-store-secret",
        ),
        (
            "credential.helper",
            "store --file ~otheruser/.git-credentials",
            "Git config contains sensitive credential helper arguments",
            "named-home-secret",
        ),
        (
            "http.proxy",
            "http://proxy-user:proxy-secret@proxy.example:8080",
            "Git config contains credentials or query data in a service URL",
            "proxy-secret",
        ),
        (
            "remote.origin.proxy",
            "http://remote-proxy-user:remote-proxy-secret@proxy.example:8080",
            "Git config contains credentials or query data in a service URL",
            "remote-proxy-secret",
        ),
        (
            "lfs.url",
            "https://lfs-user:lfs-secret@lfs.example/objects",
            "Git config contains credentials or query data in a service URL",
            "lfs-secret",
        ),
        (
            "url.https://rewrite-secret@github.com/.insteadOf",
            "https://public.example/",
            "Git config contains credentials in a URL rewrite",
            "rewrite-secret",
        ),
        (
            "url.https://github.com/.insteadOf",
            "https://token:rewrite-value-secret@public.example/",
            "Git config contains credentials in a URL rewrite",
            "rewrite-value-secret",
        ),
        (
            ".lfsconfig",
            "https://lfs-user:file-secret@lfs.example/objects",
            "LFS config contains credentials or query data",
            "file-secret",
        ),
        (
            ".lfsconfig.proxy",
            "http://proxy-user:lfs-proxy-secret@proxy.example:8080",
            "LFS config contains credentials or query data",
            "lfs-proxy-secret",
        ),
    ];
    for (key, value, expected_reason, secret) in settings {
        let temp = TestDir::new();
        let project = temp.0.join("demo");
        if !pushed_github_fixture(&project) {
            eprintln!("git unavailable; skipping Git authentication config fixture");
            return;
        }
        assert!(local_git(
            &project,
            &[
                "remote",
                "set-url",
                "origin",
                "https://github.com/team/demo.git"
            ]
        ));
        if key == "include.path" {
            fs::write(
                project.join(".git/credentials.inc"),
                "[http]\n\textraHeader = Authorization: Basic extra-secret\n",
            )
            .unwrap();
        }
        if key == ".lfsconfig" {
            fs::write(project.join(key), format!("[lfs]\n\turl = {value}\n")).unwrap();
        } else if key == ".lfsconfig.proxy" {
            fs::write(
                project.join(".lfsconfig"),
                format!("[http]\n\tproxy = {value}\n"),
            )
            .unwrap();
        }
        if value.starts_with("store --file") {
            fs::write(
                project.join(".git-credentials"),
                format!("https://user:{secret}@github.com\n"),
            )
            .unwrap();
        }
        if !key.starts_with(".lfsconfig") {
            assert!(local_git(&project, &["config", key, value]));
        }
        fs::write(project.join("tracked.txt"), "dirty\n").unwrap();
        let project_info = inspect(&project).unwrap();
        let reason = match crate::project::inspect_recovery(&project_info) {
            Ok(_) => panic!("sensitive Git authentication config was accepted"),
            Err(reason) => reason,
        };
        assert_eq!(reason, expected_reason);
        let backup_dir = temp.0.join("backups");
        let error = crate::backup::backup_cmd(
            std::slice::from_ref(&project),
            Some(backup_dir.clone()),
            None,
            false,
            false,
            false, // include_unmarked
            false,
            false,
            false,
            &[],
            false,
            false,
            false,
            false,
            false,
            false,
            None,
            false,
        )
        .unwrap_err();
        assert!(!error.to_string().contains(secret));
        assert!(!backup_dir.join("demo").exists());
    }
}

#[test]
fn credential_store_expands_tilde_to_home_before_project_check() {
    let temp = TestDir::new();
    let project = temp.0.join("project");
    fs::create_dir_all(&project).unwrap();
    let resolved = crate::project::credential_store_path(
        &project,
        "~/.git-credentials",
        true,
        Some(project.as_os_str()),
    )
    .unwrap();

    assert_eq!(resolved, project.join(".git-credentials"));
    assert!(resolved.starts_with(&project));
}

#[test]
fn backup_rejects_archiving_a_dirty_project_with_submodule_credentials() {
    let temp = TestDir::new();
    let project = temp.0.join("demo");
    if !pushed_github_fixture(&project) {
        eprintln!("git unavailable; skipping credentialed submodule fixture");
        return;
    }
    assert!(local_git(
        &project,
        &[
            "remote",
            "set-url",
            "origin",
            "https://github.com/team/demo.git"
        ]
    ));
    fs::write(
        project.join(".gitmodules"),
        "[submodule \"private\"]\n\tpath = vendor/private\n\turl = https://github.com/team/private.git\n\turl = https://token:module-secret@github.com/team/private.git\n",
    )
    .unwrap();
    let backup_dir = temp.0.join("backups");
    let error = crate::backup::backup_cmd(
        std::slice::from_ref(&project),
        Some(backup_dir.clone()),
        None,
        false,
        false,
        false, // include_unmarked
        false,
        false,
        false,
        &[],
        false,
        false,
        false,
        false,
        false,
        false,
        None,
        false,
    )
    .unwrap_err();
    assert!(
        error
            .to_string()
            .contains("one or more backup operations failed")
    );
    assert!(!error.to_string().contains("module-secret"));
    assert!(!backup_dir.join("demo").exists());
}

#[test]
fn backup_rejects_non_git_projects_with_submodule_credentials() {
    let temp = TestDir::new();
    let project = temp.0.join("demo");
    fs::create_dir_all(&project).unwrap();
    fs::write(project.join("pyproject.toml"), "[project]\n").unwrap();
    fs::write(
        project.join(".gitmodules"),
        "malformed config line with token: https://token:module-secret@github.com/team/private.git\n",
    )
    .unwrap();
    let backup_dir = temp.0.join("backups");
    let error = crate::backup::backup_cmd(
        std::slice::from_ref(&project),
        Some(backup_dir.clone()),
        None,
        false,
        false,
        false, // include_unmarked
        false,
        false,
        false,
        &[],
        false,
        false,
        false,
        false,
        false,
        false,
        None,
        false,
    )
    .unwrap_err();
    assert!(
        error
            .to_string()
            .contains("one or more backup operations failed")
    );
    assert!(!error.to_string().contains("module-secret"));
    assert!(!backup_dir.join("demo").exists());
}

#[test]
fn backup_rejects_destination_inside_source_project_before_writing() {
    let temp = TestDir::new();
    let project = temp.0.join("demo");
    fs::create_dir_all(&project).unwrap();
    fs::write(project.join("pyproject.toml"), "[project]\n").unwrap();
    let backup_dest = project.join("backups");

    let error = backup_cmd(
        std::slice::from_ref(&project),
        Some(backup_dest.clone()),
        None,
        false,
        false,
        false, // include_unmarked
        true,
        false,
        false,
        &[],
        false,
        false,
        false,
        false,
        false,
        false,
        None,
        false,
    )
    .unwrap_err();

    assert!(
        error
            .to_string()
            .contains("backup destination is inside project")
    );
    assert!(!backup_dest.exists());
}

#[test]
fn create_archive_returns_digest_and_size_for_its_open_file() {
    let temp = TestDir::new();
    let project = temp.0.join("demo");
    fs::create_dir_all(&project).unwrap();
    fs::write(project.join("pyproject.toml"), "[project]\n").unwrap();
    fs::write(project.join("file.txt"), "archive data\n").unwrap();
    let archive = temp.0.join("demo.tar.gz");

    let (digest, size, identity) =
        create_archive(&project, &archive, true, false, &[], false).unwrap();

    assert_eq!(size, fs::metadata(&archive).unwrap().len());
    assert_eq!(digest, sha256(&archive).unwrap());
    assert!(archive_path_matches(&archive, &identity));
}

#[cfg(unix)]
#[test]
fn path_resolution_follows_symlinks_before_parent_components() {
    use std::os::unix::fs::symlink;

    let temp = TestDir::new();
    let real_directory = temp.0.join("project/nested");
    fs::create_dir_all(&real_directory).unwrap();
    symlink(&real_directory, temp.0.join("alias")).unwrap();
    let path = temp.0.join("alias/../backups/demo");
    let expected = fs::canonicalize(temp.0.join("project"))
        .unwrap()
        .join("backups/demo");

    assert_eq!(resolve_for_creation(&path).unwrap(), expected);
}

#[cfg(windows)]
#[test]
fn path_resolution_follows_windows_symlinks_before_parent_components() {
    use std::os::windows::fs::symlink_dir;

    let temp = TestDir::new();
    let real_directory = temp.0.join("project/nested");
    fs::create_dir_all(&real_directory).unwrap();
    let alias = temp.0.join("alias");
    // shortcut: skip this assertion when the runner lacks Windows symlink privilege.
    if let Err(error) = symlink_dir(&real_directory, &alias) {
        eprintln!("Windows symlink privilege unavailable; skipping path-resolution check: {error}");
        return;
    }
    let path = alias.join("../backups/demo");
    let expected = fs::canonicalize(temp.0.join("project"))
        .unwrap()
        .join("backups/demo");

    assert_eq!(resolve_for_creation(&path).unwrap(), expected);
}

#[test]
fn backup_disambiguates_project_names_that_differ_only_by_case() {
    let temp = TestDir::new();
    let first = temp.0.join("one/App");
    let second = temp.0.join("two/app");
    fs::create_dir_all(&first).unwrap();
    fs::create_dir_all(&second).unwrap();
    fs::write(first.join("pyproject.toml"), "[project]\n").unwrap();
    fs::write(second.join("pyproject.toml"), "[project]\n").unwrap();
    let backup_dest = temp.0.join("backups");

    backup_cmd(
        &[first, second],
        Some(backup_dest.clone()),
        None,
        false,
        false,
        false, // include_unmarked
        true,
        false,
        false,
        &[],
        false,
        false,
        false,
        false,
        false,
        false,
        None,
        false,
    )
    .unwrap();

    let names: Vec<_> = fs::read_dir(backup_dest)
        .unwrap()
        .map(|entry| entry.unwrap().file_name().to_string_lossy().into_owned())
        .collect();
    assert_eq!(names.len(), 2);
    assert!(names.iter().any(|name| name.starts_with("App-")));
    assert!(names.iter().any(|name| name.starts_with("app-")));
    assert!(names.iter().all(|name| {
        name.rsplit_once('-')
            .is_some_and(|(_, hash)| hash.len() == 8 && hash.bytes().all(|b| b.is_ascii_hexdigit()))
    }));
}

#[test]
fn backup_continues_after_one_project_directory_creation_fails() {
    let temp = TestDir::new();
    let first = temp.0.join("first");
    let second = temp.0.join("second");
    fs::create_dir_all(&first).unwrap();
    fs::create_dir_all(&second).unwrap();
    fs::write(first.join("pyproject.toml"), "[project]\n").unwrap();
    fs::write(second.join("pyproject.toml"), "[project]\n").unwrap();
    let backup_dest = temp.0.join("backups");
    fs::create_dir_all(&backup_dest).unwrap();
    fs::write(backup_dest.join("first"), "blocks directory\n").unwrap();

    assert!(
        backup_cmd(
            &[first, second],
            Some(backup_dest.clone()),
            None,
            false,
            false,
            false, // include_unmarked
            true,
            false,
            false,
            &[],
            false,
            false,
            false,
            false,
            false,
            false,
            None,
            false,
        )
        .is_err()
    );
    assert_eq!(
        fs::read_dir(backup_dest.join("second"))
            .unwrap()
            .filter_map(Result::ok)
            .filter(|entry| entry.path().extension().is_some_and(|ext| ext == "json"))
            .count(),
        1
    );
}

#[test]
fn restore_reads_a_schema_v2_archive_manifest_and_checks_its_hash() {
    let temp = TestDir::new();
    let source = temp.0.join("demo");
    fs::create_dir_all(&source).unwrap();
    fs::write(source.join("pyproject.toml"), "[project]\n").unwrap();
    fs::write(source.join("data.txt"), "restore me\n").unwrap();
    let backup_dir = temp.0.join("backups/demo");
    fs::create_dir_all(&backup_dir).unwrap();
    let archive = backup_dir.join("demo.tar.gz");
    create_archive(&source, &archive, true, false, &[], false).unwrap();
    let record = Record {
        project: "demo".into(),
        source: source.to_string_lossy().into_owned(),
        archive: Some(archive.to_string_lossy().into_owned()),
        archive_bytes: fs::metadata(&archive).unwrap().len(),
        source_bytes: tree_size(&source).unwrap(),
        sha256: Some(sha256(&archive).unwrap()),
        strategy: "archive".into(),
        remote: None,
        remote_url: None,
        branch: None,
        commit: None,
        upstream: None,
        verified: None,
        inventory: None,
        incremental: None,
        submodules: None,
        lfs_objects: None,
        encryption: None,
        fallback_reason: Some("fixture".into()),
    };
    let second_source = temp.0.join("second");
    fs::create_dir_all(&second_source).unwrap();
    fs::write(second_source.join("data.txt"), "second project\n").unwrap();
    let second_archive = backup_dir.join("second.tar.gz");
    create_archive(&second_source, &second_archive, true, false, &[], false).unwrap();
    let mut second_record = record.clone();
    second_record.project = "second".into();
    second_record.source = second_source.to_string_lossy().into_owned();
    second_record.archive = Some(second_archive.to_string_lossy().into_owned());
    second_record.archive_bytes = fs::metadata(&second_archive).unwrap().len();
    second_record.source_bytes = tree_size(&second_source).unwrap();
    second_record.sha256 = Some(sha256(&second_archive).unwrap());
    let mut manifest = Manifest {
        schema_version: 2,
        created_at: "2026-10-24T00:00:00+00:00".into(),
        tool: "proj-janitor".into(),
        version: "0.1.0".into(),
        include_artifacts: false,
        always_archive: false,
        exclude_git_metadata: false,
        records: vec![record, second_record],
    };
    let manifest_path = backup_dir.join("manifest.json");
    fs::write(
        &manifest_path,
        serde_json::to_vec_pretty(&manifest).unwrap(),
    )
    .unwrap();
    let restore_root = temp.0.join("restored");
    restore_cmd(
        &manifest_path,
        Some(restore_root.clone()),
        &[],
        false,
        false,
        false,
        false,
        false,
        false,
        false,
        false,
        false, // fail_on_insecure_dest
        &[],
        false,
        false,
        false,
        false,
        false,
        false, // checkout_branch
        false,
        None,
        false,
    )
    .unwrap();
    assert_eq!(
        fs::read_to_string(restore_root.join("demo/data.txt")).unwrap(),
        "restore me\n"
    );

    fs::write(&second_archive, b"not a gzip archive").unwrap();
    let failed_restore_root = temp.0.join("failed-restore");
    let error = restore_cmd(
        &manifest_path,
        Some(failed_restore_root.clone()),
        &[],
        false,
        false,
        false,
        false,
        false,
        false,
        false,
        false,
        false, // fail_on_insecure_dest
        &[],
        false,
        false,
        false,
        false,
        false,
        false, // checkout_branch
        false,
        None,
        false,
    )
    .unwrap_err();
    assert!(error.to_string().contains("sha256 mismatch"));
    assert!(!failed_restore_root.exists());

    manifest.records[1].sha256 = Some(sha256(&second_archive).unwrap());
    fs::write(
        &manifest_path,
        serde_json::to_vec_pretty(&manifest).unwrap(),
    )
    .unwrap();
    let error = restore_cmd(
        &manifest_path,
        Some(failed_restore_root.clone()),
        &[],
        false,
        false,
        false,
        false,
        false,
        false,
        false,
        false,
        false, // fail_on_insecure_dest
        &[],
        false,
        false,
        false,
        false,
        false,
        false, // checkout_branch
        false,
        None,
        false,
    )
    .unwrap_err();
    assert!(error.to_string().contains("already restored: demo ->"));
    assert_eq!(
        fs::read_to_string(failed_restore_root.join("demo/data.txt")).unwrap(),
        "restore me\n"
    );
    assert!(!failed_restore_root.join("second").exists());

    let third_source = temp.0.join("third");
    fs::create_dir_all(&third_source).unwrap();
    fs::write(third_source.join("data.txt"), "third project\n").unwrap();
    let third_archive = backup_dir.join("third.tar.gz");
    create_archive(&third_source, &third_archive, true, false, &[], false).unwrap();
    let mut third_record = manifest.records[0].clone();
    third_record.project = "third".into();
    third_record.source = third_source.to_string_lossy().into_owned();
    third_record.archive = Some(third_archive.to_string_lossy().into_owned());
    third_record.archive_bytes = fs::metadata(&third_archive).unwrap().len();
    third_record.source_bytes = tree_size(&third_source).unwrap();
    third_record.sha256 = Some(sha256(&third_archive).unwrap());
    manifest.records.push(third_record);
    fs::write(
        &manifest_path,
        serde_json::to_vec_pretty(&manifest).unwrap(),
    )
    .unwrap();
    let continued = temp.0.join("continued-restore");
    let error = restore_cmd(
        &manifest_path,
        Some(continued.clone()),
        &[],
        false,
        true,
        false, // --no-verify: second archive bytes no longer match gzip
        false,
        false,
        false,
        false,
        false,
        false, // fail_on_insecure_dest
        &[],
        false,
        false,
        false,
        true, // --continue-on-error
        false,
        false, // checkout_branch
        false,
        None,
        false,
    )
    .unwrap_err();
    assert!(
        error
            .to_string()
            .contains("one or more restore operations failed"),
        "{error}"
    );
    assert_eq!(
        fs::read_to_string(continued.join("demo/data.txt")).unwrap(),
        "restore me\n"
    );
    assert!(!continued.join("second").exists());
    assert_eq!(
        fs::read_to_string(continued.join("third/data.txt")).unwrap(),
        "third project\n"
    );
}

#[test]
fn restore_rechecks_archive_after_plan_before_extraction() {
    let temp = TestDir::new();
    let source = temp.0.join("demo");
    fs::create_dir_all(&source).unwrap();
    fs::write(source.join("pyproject.toml"), "[project]\n").unwrap();
    fs::write(source.join("data.txt"), "verified content\n").unwrap();
    let archive = temp.0.join("demo.tar.gz");
    create_archive(&source, &archive, true, false, &[], false).unwrap();
    let expected = sha256(&archive).unwrap();
    fs::write(&archive, b"replaced after restore planning").unwrap();
    let target = temp.0.join("restored/demo");

    let error = crate::archive::extract_archive_with_hash(
        &archive,
        &target,
        "demo",
        Some(&expected),
        false,
        false,
        None,
    )
    .unwrap_err();

    assert!(error.to_string().contains("sha256 mismatch"));
    assert!(!target.exists());
}

#[test]
fn restore_accepts_archive_containing_only_project_directory() {
    let temp = TestDir::new();
    let source = temp.0.join("demo");
    fs::create_dir_all(source.join(".git")).unwrap();
    fs::create_dir_all(source.join("target/cache")).unwrap();
    let archive = temp.0.join("demo.tar.gz");
    create_archive(&source, &archive, false, false, &[], false).unwrap();

    let target = temp.0.join("restored/demo");
    extract_archive(&archive, &target, "demo").unwrap();

    assert!(target.is_dir());
    assert!(target.join(".git").is_dir());
    assert!(!target.join("target").exists());
}

#[test]
fn git_restore_fetches_commit_without_persisting_fetch_url() {
    let temp = TestDir::new();
    let project = temp.0.join("source");
    if !pushed_github_fixture(&project) {
        eprintln!("git unavailable; skipping Git restore fixture");
        return;
    }
    let remote = temp.0.join("remote.git");
    assert!(git_ok(&remote, &["init", "--bare"]));
    let remote_arg = remote.to_string_lossy().into_owned();
    assert!(local_git(&project, &["push", &remote_arg, "main"]));
    let head = Command::new("git")
        .arg("-C")
        .arg(&project)
        .args(["rev-parse", "HEAD"])
        .output()
        .unwrap();
    assert!(head.status.success());
    let commit = String::from_utf8(head.stdout).unwrap().trim().to_owned();
    let manifest = Manifest {
        schema_version: 2,
        created_at: "2026-10-27T00:00:00+00:00".into(),
        tool: "proj-janitor".into(),
        version: env!("CARGO_PKG_VERSION").into(),
        include_artifacts: false,
        always_archive: false,
        exclude_git_metadata: false,
        records: vec![Record {
            project: "demo".into(),
            source: project.to_string_lossy().into_owned(),
            archive: None,
            archive_bytes: 0,
            source_bytes: 0,
            sha256: None,
            strategy: "git".into(),
            remote: Some("origin".into()),
            remote_url: Some(remote_arg.clone()),
            branch: Some("main".into()),
            commit: Some(commit.clone()),
            upstream: Some("origin/main".into()),
            verified: Some("local-ref".into()),
            inventory: None,
            incremental: None,
            submodules: None,
            lfs_objects: None,
            encryption: None,
            fallback_reason: None,
        }],
    };
    let manifest_path = temp.0.join("manifest.json");
    fs::write(&manifest_path, serde_json::to_vec(&manifest).unwrap()).unwrap();
    let dest = temp.0.join("restored");

    restore_cmd(
        &manifest_path,
        Some(dest.clone()),
        &[],
        false,
        false,
        false,
        true,
        false,
        false,
        false,
        false,
        false, // fail_on_insecure_dest
        &[],
        false,
        false,
        false,
        false,
        false,
        false, // checkout_branch
        false,
        None,
        false,
    )
    .unwrap();

    let restored = dest.join("demo");
    assert_eq!(
        fs::read_to_string(restored.join("tracked.txt"))
            .unwrap()
            .replace("\r\n", "\n"),
        "clean\n"
    );
    assert!(!restored.join(".git/FETCH_HEAD").exists());
    let origin = Command::new("git")
        .arg("-C")
        .arg(&restored)
        .args(["config", "--get", "remote.origin.url"])
        .output()
        .unwrap();
    assert!(origin.status.success());
    assert_eq!(String::from_utf8(origin.stdout).unwrap().trim(), remote_arg);
    let actual_head = Command::new("git")
        .arg("-C")
        .arg(&restored)
        .args(["rev-parse", "HEAD"])
        .output()
        .unwrap();
    assert!(actual_head.status.success());
    assert_eq!(
        String::from_utf8(actual_head.stdout).unwrap().trim(),
        commit
    );
}

#[test]
fn restore_rejects_parent_traversal_and_escaping_symlink_archives() {
    let temp = TestDir::new();
    let traversal = raw_test_archive(&temp, "traversal.tar.gz", "demo/../../escape", None);
    let traversal_target = temp.0.join("restored-traversal/demo");
    assert!(extract_archive(&traversal, &traversal_target, "demo").is_err());
    assert!(!traversal_target.exists());
    assert!(!temp.0.join("restored-traversal/escape").exists());

    let escaping_link = raw_test_archive(
        &temp,
        "escaping-link.tar.gz",
        "demo/link",
        Some("../../escape"),
    );
    let link_target = temp.0.join("restored-link/demo");
    assert!(extract_archive(&escaping_link, &link_target, "demo").is_err());
    assert!(!link_target.exists());
    assert!(!temp.0.join("restored-link/escape").exists());

    let hardlink = raw_hardlink_archive(&temp);
    let hardlink_target = temp.0.join("restored-hardlink/demo");
    let error = extract_archive(&hardlink, &hardlink_target, "demo").unwrap_err();
    assert!(
        error.to_string().contains("unsupported hard link"),
        "unexpected hard-link error: {error}"
    );
    assert!(!hardlink_target.exists());

    let case_collision = raw_case_collision_archive(&temp);
    let case_target = temp.0.join("restored-case/demo");
    let error = extract_archive(&case_collision, &case_target, "demo").unwrap_err();
    assert!(error.to_string().contains("case-insensitive filesystems"));
    assert!(!case_target.exists());

    let windows_traversal = raw_windows_traversal_archive(&temp);
    let windows_target = temp.0.join("restored-windows-traversal/demo");
    assert!(extract_archive(&windows_traversal, &windows_target, "demo").is_err());
    assert!(!windows_target.exists());

    let backslash_member =
        raw_test_archive(&temp, "backslash-member.tar.gz", r"demo/src\file.txt", None);
    let backslash_target = temp.0.join("restored-backslash/demo");
    assert!(extract_archive(&backslash_member, &backslash_target, "demo").is_err());
    assert!(!backslash_target.exists());

    // V-03: special files, absolute members, and absolute symlinks.
    for (name, entry_type) in [
        ("fifo.tar.gz", EntryType::Fifo),
        ("char.tar.gz", EntryType::Char),
        ("block.tar.gz", EntryType::Block),
    ] {
        let special = raw_special_archive(&temp, name, "demo/special", entry_type);
        let target = temp.0.join(format!("restored-{name}/demo"));
        let error = extract_archive(&special, &target, "demo").unwrap_err();
        assert!(
            error.to_string().contains("special file"),
            "unexpected special-file error for {name}: {error}"
        );
        assert!(!target.exists());
    }

    let absolute_member = raw_test_archive(&temp, "absolute-member.tar.gz", "/etc/passwd", None);
    let absolute_target = temp.0.join("restored-absolute/demo");
    assert!(extract_archive(&absolute_member, &absolute_target, "demo").is_err());
    assert!(!absolute_target.exists());

    let absolute_link = raw_test_archive(
        &temp,
        "absolute-symlink.tar.gz",
        "demo/link",
        Some("/tmp/evil"),
    );
    let absolute_link_target = temp.0.join("restored-absolute-link/demo");
    let error = extract_archive(&absolute_link, &absolute_link_target, "demo").unwrap_err();
    assert!(
        error.to_string().contains("symlink escapes project"),
        "unexpected absolute-symlink error: {error}"
    );
    assert!(!absolute_link_target.exists());

    // V-03: relative symlink escape, Windows-reserved names, trailing-dot components.
    let relative_escape = raw_test_archive(
        &temp,
        "relative-symlink-escape.tar.gz",
        "demo/nested/link",
        Some("../../evil"),
    );
    let relative_target = temp.0.join("restored-relative-escape/demo");
    let error = extract_archive(&relative_escape, &relative_target, "demo").unwrap_err();
    assert!(
        error.to_string().contains("symlink escapes project"),
        "unexpected relative-symlink error: {error}"
    );
    assert!(!relative_target.exists());
    assert!(!temp.0.join("restored-relative-escape/evil").exists());

    for (name, member) in [
        ("reserved-con.tar.gz", "demo/CON.txt"),
        ("trailing-dot.tar.gz", "demo/file."),
        ("trailing-space.tar.gz", "demo/file "),
        ("reserved-com1.tar.gz", "demo/COM1.txt"),
        ("reserved-lpt1.tar.gz", "demo/LPT1.txt"),
        ("reserved-aux.tar.gz", "demo/AUX.txt"),
        ("reserved-prn.tar.gz", "demo/PRN.txt"),
        ("reserved-nul.tar.gz", "demo/NUL.txt"),
        ("reserved-com2.tar.gz", "demo/COM2.txt"),
        ("reserved-lpt2.tar.gz", "demo/LPT2.txt"),
        ("reserved-conin.tar.gz", "demo/CONIN$.txt"),
        ("reserved-conout.tar.gz", "demo/CONOUT$.txt"),
        ("reserved-com3.tar.gz", "demo/COM3.txt"),
        ("reserved-lpt3.tar.gz", "demo/LPT3.txt"),
        ("reserved-com4.tar.gz", "demo/COM4.txt"),
        ("reserved-lpt4.tar.gz", "demo/LPT4.txt"),
        ("reserved-com5.tar.gz", "demo/COM5.txt"),
        ("reserved-lpt5.tar.gz", "demo/LPT5.txt"),
        ("reserved-com6.tar.gz", "demo/COM6.txt"),
        ("reserved-lpt6.tar.gz", "demo/LPT6.txt"),
        ("reserved-com7.tar.gz", "demo/COM7.txt"),
        ("reserved-lpt7.tar.gz", "demo/LPT7.txt"),
        ("reserved-com8.tar.gz", "demo/COM8.txt"),
        ("reserved-lpt8.tar.gz", "demo/LPT8.txt"),
        ("reserved-com9.tar.gz", "demo/COM9.txt"),
        ("reserved-lpt9.tar.gz", "demo/LPT9.txt"),
        ("reserved-com1-sup.tar.gz", "demo/COM¹.txt"),
        ("reserved-lpt1-sup.tar.gz", "demo/LPT¹.txt"),
        ("reserved-com2-sup.tar.gz", "demo/COM².txt"),
        ("reserved-lpt2-sup.tar.gz", "demo/LPT².txt"),
        ("reserved-com3-sup.tar.gz", "demo/COM³.txt"),
        ("reserved-lpt3-sup.tar.gz", "demo/LPT³.txt"),
        ("reserved-com4-sup.tar.gz", "demo/COM⁴.txt"),
        ("reserved-lpt4-sup.tar.gz", "demo/LPT⁴.txt"),
        ("reserved-com5-sup.tar.gz", "demo/COM⁵.txt"),
        ("reserved-lpt5-sup.tar.gz", "demo/LPT⁵.txt"),
        ("reserved-com6-sup.tar.gz", "demo/COM⁶.txt"),
        ("reserved-lpt6-sup.tar.gz", "demo/LPT⁶.txt"),
        ("reserved-com7-sup.tar.gz", "demo/COM⁷.txt"),
        ("reserved-lpt7-sup.tar.gz", "demo/LPT⁷.txt"),
        ("reserved-com8-sup.tar.gz", "demo/COM⁸.txt"),
        ("reserved-lpt8-sup.tar.gz", "demo/LPT⁸.txt"),
        ("reserved-com9-sup.tar.gz", "demo/COM⁹.txt"),
        ("reserved-lpt9-sup.tar.gz", "demo/LPT⁹.txt"),
        ("reserved-com1-fw.tar.gz", "demo/COM１.txt"),
        ("reserved-lpt1-fw.tar.gz", "demo/LPT１.txt"),
        ("reserved-com2-fw.tar.gz", "demo/COM２.txt"),
        ("reserved-lpt2-fw.tar.gz", "demo/LPT２.txt"),
        ("reserved-com3-fw.tar.gz", "demo/COM３.txt"),
        ("reserved-lpt3-fw.tar.gz", "demo/LPT３.txt"),
        ("reserved-com4-fw.tar.gz", "demo/COM４.txt"),
        ("reserved-lpt4-fw.tar.gz", "demo/LPT４.txt"),
        ("reserved-com5-fw.tar.gz", "demo/COM５.txt"),
        ("reserved-lpt5-fw.tar.gz", "demo/LPT５.txt"),
        ("reserved-com6-fw.tar.gz", "demo/COM６.txt"),
        ("reserved-lpt6-fw.tar.gz", "demo/LPT６.txt"),
        ("reserved-com7-fw.tar.gz", "demo/COM７.txt"),
        ("reserved-lpt7-fw.tar.gz", "demo/LPT７.txt"),
        ("reserved-com8-fw.tar.gz", "demo/COM８.txt"),
        ("reserved-lpt8-fw.tar.gz", "demo/LPT８.txt"),
        ("reserved-com9-fw.tar.gz", "demo/COM９.txt"),
        ("reserved-lpt9-fw.tar.gz", "demo/LPT９.txt"),
        ("reserved-com1-circ.tar.gz", "demo/COM①.txt"),
        ("reserved-lpt1-circ.tar.gz", "demo/LPT①.txt"),
        ("reserved-com2-circ.tar.gz", "demo/COM②.txt"),
        ("reserved-lpt2-circ.tar.gz", "demo/LPT②.txt"),
        ("reserved-com3-circ.tar.gz", "demo/COM③.txt"),
        ("reserved-lpt3-circ.tar.gz", "demo/LPT③.txt"),
        ("reserved-com4-circ.tar.gz", "demo/COM④.txt"),
        ("reserved-lpt4-circ.tar.gz", "demo/LPT④.txt"),
        ("reserved-com5-circ.tar.gz", "demo/COM⑤.txt"),
        ("reserved-lpt5-circ.tar.gz", "demo/LPT⑤.txt"),
        ("reserved-com6-circ.tar.gz", "demo/COM⑥.txt"),
        ("reserved-lpt6-circ.tar.gz", "demo/LPT⑥.txt"),
        ("reserved-com7-circ.tar.gz", "demo/COM⑦.txt"),
        ("reserved-lpt7-circ.tar.gz", "demo/LPT⑦.txt"),
        ("reserved-com8-circ.tar.gz", "demo/COM⑧.txt"),
        ("reserved-lpt8-circ.tar.gz", "demo/LPT⑧.txt"),
        ("reserved-com9-circ.tar.gz", "demo/COM⑨.txt"),
        ("reserved-lpt9-circ.tar.gz", "demo/LPT⑨.txt"),
        ("reserved-com1-ar.tar.gz", "demo/COM١.txt"),
        ("reserved-lpt1-ar.tar.gz", "demo/LPT١.txt"),
        ("reserved-com2-ar.tar.gz", "demo/COM٢.txt"),
        ("reserved-lpt2-ar.tar.gz", "demo/LPT٢.txt"),
        ("reserved-com3-ar.tar.gz", "demo/COM٣.txt"),
        ("reserved-lpt3-ar.tar.gz", "demo/LPT٣.txt"),
        ("reserved-com4-ar.tar.gz", "demo/COM٤.txt"),
        ("reserved-lpt4-ar.tar.gz", "demo/LPT٤.txt"),
        ("reserved-com5-ar.tar.gz", "demo/COM٥.txt"),
        ("reserved-lpt5-ar.tar.gz", "demo/LPT٥.txt"),
        ("reserved-com6-ar.tar.gz", "demo/COM٦.txt"),
        ("reserved-lpt6-ar.tar.gz", "demo/LPT٦.txt"),
        ("reserved-com7-ar.tar.gz", "demo/COM٧.txt"),
        ("reserved-lpt7-ar.tar.gz", "demo/LPT٧.txt"),
        ("reserved-com8-ar.tar.gz", "demo/COM٨.txt"),
        ("reserved-lpt8-ar.tar.gz", "demo/LPT٨.txt"),
        ("reserved-com9-ar.tar.gz", "demo/COM٩.txt"),
        ("reserved-lpt9-ar.tar.gz", "demo/LPT٩.txt"),
        ("reserved-com1-fa.tar.gz", "demo/COM۱.txt"),
        ("reserved-lpt1-fa.tar.gz", "demo/LPT۱.txt"),
        ("reserved-com2-fa.tar.gz", "demo/COM۲.txt"),
        ("reserved-lpt2-fa.tar.gz", "demo/LPT۲.txt"),
        ("reserved-com3-fa.tar.gz", "demo/COM۳.txt"),
        ("reserved-lpt3-fa.tar.gz", "demo/LPT۳.txt"),
        ("reserved-com4-fa.tar.gz", "demo/COM۴.txt"),
        ("reserved-lpt4-fa.tar.gz", "demo/LPT۴.txt"),
        ("reserved-com5-fa.tar.gz", "demo/COM۵.txt"),
        ("reserved-lpt5-fa.tar.gz", "demo/LPT۵.txt"),
        ("reserved-com6-fa.tar.gz", "demo/COM۶.txt"),
        ("reserved-lpt6-fa.tar.gz", "demo/LPT۶.txt"),
        ("reserved-com7-fa.tar.gz", "demo/COM۷.txt"),
        ("reserved-lpt7-fa.tar.gz", "demo/LPT۷.txt"),
        ("reserved-com8-fa.tar.gz", "demo/COM۸.txt"),
        ("reserved-lpt8-fa.tar.gz", "demo/LPT۸.txt"),
        ("reserved-com9-fa.tar.gz", "demo/COM۹.txt"),
        ("reserved-lpt9-fa.tar.gz", "demo/LPT۹.txt"),
    ] {
        let archive = raw_test_archive(&temp, name, member, None);
        let target = temp.0.join(format!("restored-{name}/demo"));
        let error = extract_archive(&archive, &target, "demo").unwrap_err();
        assert!(
            error.to_string().contains("unsafe archive path"),
            "unexpected reserved/trailing component error for {name}: {error}"
        );
        assert!(!target.exists());
    }
}

#[test]
fn restore_dest_rejects_project_names_that_differ_only_by_case() {
    let temp = TestDir::new();
    let manifest_path = temp.0.join("manifest.json");
    let original = temp.0.join("original");
    let record = |project: &str| Record {
        project: project.into(),
        source: original.join(project).to_string_lossy().into_owned(),
        archive: None,
        archive_bytes: 0,
        source_bytes: 0,
        sha256: None,
        strategy: "git".into(),
        remote: None,
        remote_url: Some("https://github.com/team/demo.git".into()),
        branch: None,
        commit: Some("a".repeat(40)),
        upstream: None,
        verified: None,
        inventory: None,
        incremental: None,
        submodules: None,
        lfs_objects: None,
        encryption: None,
        fallback_reason: None,
    };
    let manifest = Manifest {
        schema_version: 2,
        created_at: "2026-10-26T00:00:00+00:00".into(),
        tool: "proj-janitor".into(),
        version: "0.2.2".into(),
        include_artifacts: false,
        always_archive: false,
        exclude_git_metadata: false,
        records: vec![record("App"), record("app")],
    };
    fs::write(&manifest_path, serde_json::to_vec(&manifest).unwrap()).unwrap();
    let dest = temp.0.join("restored");

    for destination in [Some(dest.clone()), None] {
        let error = restore_cmd(
            &manifest_path,
            destination,
            &[],
            true,
            false,
            false,
            true,
            false,
            false,
            false,
            false,
            false, // fail_on_insecure_dest
            &[],
            false,
            false,
            false,
            false,
            false,
            false, // checkout_branch
            false,
            None,
            false,
        )
        .unwrap_err();
        let error = error.to_string();
        assert!(
            error.contains("case-insensitive filesystems")
                || error.contains("duplicate restore target"),
            "unexpected restore error: {error}"
        );
    }
    assert!(!dest.exists());
}

#[test]
fn restore_git_rejects_windows_invalid_project_names() {
    let temp = TestDir::new();
    let original = temp.0.join("original");
    for (index, project) in ["CON", "CONIN$", "CONOUT$", "bad:name", "trailing."]
        .into_iter()
        .enumerate()
    {
        let manifest_path = temp.0.join(format!("manifest-{index}.json"));
        let manifest = Manifest {
            schema_version: 2,
            created_at: "2026-10-26T00:00:00+00:00".into(),
            tool: "proj-janitor".into(),
            version: "0.2.3".into(),
            include_artifacts: false,
            always_archive: false,
            exclude_git_metadata: false,
            records: vec![Record {
                project: project.into(),
                source: original.join(project).to_string_lossy().into_owned(),
                archive: None,
                archive_bytes: 0,
                source_bytes: 0,
                sha256: None,
                strategy: "git".into(),
                remote: None,
                remote_url: Some("https://github.com/team/demo.git".into()),
                branch: None,
                commit: Some("a".repeat(40)),
                upstream: None,
                verified: None,
                inventory: None,
                incremental: None,
                submodules: None,
                lfs_objects: None,
                encryption: None,
                fallback_reason: None,
            }],
        };
        fs::write(&manifest_path, serde_json::to_vec(&manifest).unwrap()).unwrap();
        let dest = temp.0.join(format!("restored-{index}"));

        let error = restore_cmd(
            &manifest_path,
            Some(dest.clone()),
            &[],
            true,
            false,
            false,
            true,
            false,
            false,
            false,
            false,
            false, // fail_on_insecure_dest
            &[],
            false,
            false,
            false,
            false,
            false,
            false, // checkout_branch
            false,
            None,
            false,
        )
        .unwrap_err();

        assert!(error.to_string().contains("unsafe project name"));
        assert!(!dest.exists());
    }
}

#[test]
fn backup_allows_safe_credential_helper_arguments_for_archive_fallback() {
    let temp = TestDir::new();
    let project = temp.0.join("demo");
    if !pushed_github_fixture(&project) {
        eprintln!("git unavailable; skipping credential helper fixture");
        return;
    }
    assert!(local_git(
        &project,
        &[
            "remote",
            "set-url",
            "origin",
            "https://github.com/team/demo.git"
        ]
    ));
    assert!(local_git(
        &project,
        &["config", "credential.helper", "cache --timeout=3600"]
    ));
    fs::write(project.join("tracked.txt"), "dirty\n").unwrap();
    let backup_dir = temp.0.join("backups");

    backup_cmd(
        std::slice::from_ref(&project),
        Some(backup_dir.clone()),
        None,
        false,
        false,
        false, // include_unmarked
        false,
        false,
        false,
        &[],
        false,
        false,
        false,
        false,
        false,
        false,
        None,
        false,
    )
    .unwrap();

    let manifest_path = fs::read_dir(backup_dir.join("demo"))
        .unwrap()
        .map(|entry| entry.unwrap().path())
        .find(|path| {
            path.extension()
                .is_some_and(|extension| extension == "json")
        })
        .unwrap();
    let manifest: Manifest = serde_json::from_slice(&fs::read(manifest_path).unwrap()).unwrap();
    assert_eq!(manifest.records[0].strategy, "archive");
}

#[test]
fn clean_apply_removes_only_artifacts_and_preserves_project_files() {
    let temp = TestDir::new();
    let project = temp.0.join("demo");
    fs::create_dir_all(project.join("target/debug")).unwrap();
    fs::write(project.join("pyproject.toml"), "[project]\n").unwrap();
    fs::write(project.join("src.txt"), "keep\n").unwrap();
    fs::write(project.join("target/debug/cache"), "remove\n").unwrap();

    clean_cmd(
        std::slice::from_ref(&project),
        &[],
        true,
        true,
        false,
        true,
        false,
    )
    .unwrap();

    assert!(!project.join("target").exists());
    assert_eq!(
        fs::read_to_string(project.join("src.txt")).unwrap(),
        "keep\n"
    );
    assert!(project.join("pyproject.toml").is_file());
}

#[cfg(unix)]
#[test]
fn clean_rejects_project_root_replaced_by_symlink() {
    let temp = TestDir::new();
    let project = temp.0.join("demo");
    fs::create_dir_all(project.join("node_modules")).unwrap();
    fs::write(project.join("pyproject.toml"), "[project]\n").unwrap();
    fs::write(project.join("node_modules/cache"), "remove\n").unwrap();
    let planned_project = inspect(&project).unwrap().path;
    let project_dir =
        cap_std::fs::Dir::open_ambient_dir(&planned_project, cap_std::ambient_authority()).unwrap();
    let target_identity =
        same_file::Handle::from_path(planned_project.join("node_modules")).unwrap();
    let outside = temp.0.join("outside");
    fs::create_dir_all(outside.join("node_modules")).unwrap();
    fs::write(outside.join("node_modules/keep"), "keep\n").unwrap();
    fs::rename(&project, temp.0.join("demo-original")).unwrap();
    std::os::unix::fs::symlink(&outside, &project).unwrap();

    remove_cleanup_target(
        &project_dir,
        &planned_project,
        &planned_project.join("node_modules"),
        target_identity,
    )
    .unwrap();
    assert!(!temp.0.join("demo-original/node_modules").exists());
    assert!(outside.join("node_modules/keep").is_file());
}

#[test]
fn clean_refuses_target_replaced_after_plan() {
    let temp = TestDir::new();
    let project = temp.0.join("demo");
    fs::create_dir_all(project.join("node_modules")).unwrap();
    fs::write(project.join("pyproject.toml"), "[project]\n").unwrap();
    let path = project.join("node_modules");
    let identity = same_file::Handle::from_path(&path).unwrap();
    fs::rename(&path, project.join("node_modules-original")).unwrap();
    fs::create_dir(&path).unwrap();
    fs::write(path.join("keep.txt"), "keep\n").unwrap();
    let project_dir =
        cap_std::fs::Dir::open_ambient_dir(&project, cap_std::ambient_authority()).unwrap();

    assert!(remove_cleanup_target(&project_dir, &project, &path, identity).is_err());
    assert!(path.join("keep.txt").is_file());
}

#[test]
fn clean_refuses_file_replaced_after_plan() {
    let temp = TestDir::new();
    let project = temp.0.join("demo");
    fs::create_dir_all(&project).unwrap();
    fs::write(project.join("pyproject.toml"), "[project]\n").unwrap();
    let path = project.join("cache.pyc");
    fs::write(&path, "old cache").unwrap();
    let identity = same_file::Handle::from_path(&path).unwrap();
    fs::rename(&path, project.join("cache-original.pyc")).unwrap();
    fs::write(&path, "keep").unwrap();
    let project_dir =
        cap_std::fs::Dir::open_ambient_dir(&project, cap_std::ambient_authority()).unwrap();

    assert!(remove_cleanup_target(&project_dir, &project, &path, identity).is_err());
    assert_eq!(fs::read_to_string(path).unwrap(), "keep");
}

#[test]
fn clean_refuses_project_root_replaced_while_opening_capability() {
    let temp = TestDir::new();
    let project = temp.0.join("demo");
    fs::create_dir_all(project.join("target")).unwrap();
    fs::write(project.join("pyproject.toml"), "[project]\n").unwrap();
    let identity = same_file::Handle::from_path(&project).unwrap();
    fs::rename(&project, temp.0.join("demo-original")).unwrap();
    fs::create_dir(&project).unwrap();
    fs::write(project.join("pyproject.toml"), "[project]\n").unwrap();

    assert!(crate::clean::open_cleanup_project(&project, &identity).is_err());
    assert!(project.join("pyproject.toml").is_file());
}

#[test]
fn tree_size_reports_traversal_errors() {
    let temp = TestDir::new();
    assert!(tree_size(&temp.0.join("missing")).is_err());
}

#[test]
fn metadata_if_present_ignores_disappeared_files() {
    let temp = TestDir::new();
    assert!(
        crate::project::metadata_if_present(&temp.0.join("missing"))
            .unwrap()
            .is_none()
    );
    let file = temp.0.join("present");
    fs::write(&file, "present").unwrap();
    assert!(
        crate::project::metadata_if_present(&file)
            .unwrap()
            .is_some()
    );
}

#[test]
fn clean_does_not_apply_partial_plan_when_a_root_fails() {
    let temp = TestDir::new();
    let project = temp.0.join("demo");
    fs::create_dir_all(project.join("target")).unwrap();
    fs::write(project.join("pyproject.toml"), "[project]\n").unwrap();
    fs::write(project.join("target/cache"), "remove me\n").unwrap();

    assert!(
        clean_cmd(
            &[project.clone(), temp.0.join("missing-root")],
            &[],
            true,
            true,
            false,
            true,
            false,
        )
        .is_err()
    );
    assert!(project.join("target/cache").is_file());
}

#[test]
fn remote_tag_check_uses_remote_refs_and_rejects_a_mismatched_tag() {
    let temp = TestDir::new();
    let project = temp.0.join("demo");
    if !pushed_github_fixture(&project) {
        eprintln!("git unavailable; skipping Git recovery fixture");
        return;
    }
    let remote = temp.0.join("remote.git");
    assert!(
        git_ok(&remote, &["init", "--bare"]),
        "could not create bare remote"
    );
    assert!(local_git(
        &project,
        &["tag", "-a", "v1", "-m", "fixture tag"]
    ));
    let remote_arg = remote.to_string_lossy().into_owned();
    assert!(local_git(
        &project,
        &["push", &remote_arg, "main", "--tags"]
    ));
    assert!(verify_local_tags(&project, &remote_arg).is_ok());

    fs::write(project.join("tracked.txt"), "second commit\n").unwrap();
    assert!(local_git(&project, &["add", "tracked.txt"]));
    assert!(local_git(
        &project,
        &["commit", "-m", "second fixture commit"]
    ));
    assert!(local_git(&project, &["push", &remote_arg, "main"]));
    assert!(local_git(&project, &["tag", "-f", "v1", "HEAD"]));

    match verify_local_tags(&project, &remote_arg) {
        Err(reason) => assert_eq!(reason, "local tag differs from remote: v1"),
        Ok(_) => panic!("mismatched remote tag was accepted"),
    }
}

fn pushed_remote_fixture(temp: &TestDir) -> Option<(PathBuf, PathBuf, String)> {
    let project = temp.0.join("probe-source");
    if !pushed_github_fixture(&project) {
        return None;
    }
    let remote = temp.0.join("probe-remote.git");
    assert!(git_ok(&remote, &["init", "--bare"]));
    let remote_arg = remote.to_string_lossy().into_owned();
    assert!(
        local_git(&project, &["push", &remote_arg, "main"]),
        "could not seed remote for probe fixture"
    );
    let head = Command::new("git")
        .arg("-C")
        .arg(&project)
        .args(["rev-parse", "HEAD"])
        .output()
        .unwrap();
    assert!(head.status.success());
    let commit = String::from_utf8(head.stdout).unwrap().trim().to_owned();
    Some((project, remote, commit))
}

#[test]
fn remote_probe_lists_refs_at_recorded_commit() {
    let temp = TestDir::new();
    let Some((project, remote, commit)) = pushed_remote_fixture(&temp) else {
        eprintln!("git unavailable; skipping remote probe fixture");
        return;
    };
    let remote_arg = remote.to_string_lossy().into_owned();
    assert!(local_git(&project, &["tag", "-a", "-m", "release", "v1.0"]));
    assert!(local_git(
        &project,
        &["push", &remote_arg, "refs/tags/v1.0"]
    ));

    match probe_remote(&remote_arg, &commit).unwrap() {
        RemoteProbe::Verified(refs) => assert_eq!(
            refs,
            vec!["refs/heads/main".to_owned(), "refs/tags/v1.0".to_owned()]
        ),
        other => panic!("reachable remote reported {other:?}"),
    }
}

#[test]
fn remote_probe_reports_moved_branch() {
    let temp = TestDir::new();
    let Some((project, remote, commit)) = pushed_remote_fixture(&temp) else {
        eprintln!("git unavailable; skipping remote probe fixture");
        return;
    };
    let remote_arg = remote.to_string_lossy().into_owned();
    fs::write(project.join("tracked.txt"), "second commit\n").unwrap();
    assert!(local_git(&project, &["add", "tracked.txt"]));
    assert!(local_git(
        &project,
        &["commit", "-m", "second probe commit"]
    ));
    assert!(local_git(&project, &["push", &remote_arg, "main"]));

    match probe_remote(&remote_arg, &commit).unwrap() {
        RemoteProbe::Moved => {}
        other => panic!("moved branch reported {other:?}"),
    }
}

#[test]
fn remote_probe_reports_unreachable_remote() {
    let temp = TestDir::new();
    if pushed_remote_fixture(&temp).is_none() {
        eprintln!("git unavailable; skipping remote probe fixture");
        return;
    }
    let missing = temp.0.join("removed-remote.git");

    match probe_remote(&missing.to_string_lossy(), &"a".repeat(40)).unwrap() {
        RemoteProbe::Unreachable(reason) => assert_eq!(reason, "ls-remote-failed"),
        other => panic!("missing remote reported {other:?}"),
    }
}

#[test]
fn remote_probe_never_passes_credentials_to_git() {
    let probe = probe_remote(
        "https://user:token@github.com/team/demo.git",
        &"a".repeat(40),
    );

    assert!(matches!(probe.unwrap(), RemoteProbe::Skipped));
}

#[test]
fn restore_check_remote_blocks_unreachable_remote() {
    let temp = TestDir::new();
    let manifest_path = temp.0.join("manifest.json");
    let manifest = Manifest {
        schema_version: 2,
        created_at: "2026-11-05T00:00:00+00:00".into(),
        tool: "proj-janitor".into(),
        version: "0.4.0".into(),
        include_artifacts: false,
        always_archive: false,
        exclude_git_metadata: false,
        records: vec![Record {
            project: "demo".into(),
            source: temp.0.join("original/demo").to_string_lossy().into_owned(),
            archive: None,
            archive_bytes: 0,
            source_bytes: 0,
            sha256: None,
            strategy: "git".into(),
            remote: Some("origin".into()),
            remote_url: Some(
                temp.0
                    .join("removed-remote.git")
                    .to_string_lossy()
                    .into_owned(),
            ),
            branch: Some("main".into()),
            commit: Some("a".repeat(40)),
            upstream: Some("origin/main".into()),
            verified: Some("local-ref".into()),
            inventory: None,
            incremental: None,
            submodules: None,
            lfs_objects: None,
            encryption: None,
            fallback_reason: None,
        }],
    };
    fs::write(&manifest_path, serde_json::to_vec(&manifest).unwrap()).unwrap();
    let dest = temp.0.join("restored");

    let error = restore_cmd(
        &manifest_path,
        Some(dest.clone()),
        &[],
        false,
        false,
        false,
        true,
        true,
        false,
        false,
        false,
        false, // fail_on_insecure_dest
        &[],
        false,
        false,
        false,
        false,
        false,
        false, // checkout_branch
        false,
        None,
        false,
    )
    .unwrap_err();

    assert!(error.to_string().contains("is unreachable"));
    assert!(error.to_string().contains("removed-remote.git"));
    assert!(!dest.exists());
}

#[test]
fn restore_check_remote_proceeds_when_remote_verified() {
    let temp = TestDir::new();
    let Some((project, remote, commit)) = pushed_remote_fixture(&temp) else {
        eprintln!("git unavailable; skipping restore check-remote fixture");
        return;
    };
    let manifest_path = temp.0.join("manifest.json");
    let manifest = Manifest {
        schema_version: 2,
        created_at: "2026-11-05T00:00:00+00:00".into(),
        tool: "proj-janitor".into(),
        version: "0.4.0".into(),
        include_artifacts: false,
        always_archive: false,
        exclude_git_metadata: false,
        records: vec![Record {
            project: "demo".into(),
            source: project.to_string_lossy().into_owned(),
            archive: None,
            archive_bytes: 0,
            source_bytes: 0,
            sha256: None,
            strategy: "git".into(),
            remote: Some("origin".into()),
            remote_url: Some(remote.to_string_lossy().into_owned()),
            branch: Some("main".into()),
            commit: Some(commit.clone()),
            upstream: Some("origin/main".into()),
            verified: Some("local-ref".into()),
            inventory: None,
            incremental: None,
            submodules: None,
            lfs_objects: None,
            encryption: None,
            fallback_reason: None,
        }],
    };
    fs::write(&manifest_path, serde_json::to_vec(&manifest).unwrap()).unwrap();
    let dest = temp.0.join("restored");

    restore_cmd(
        &manifest_path,
        Some(dest.clone()),
        &[],
        false,
        false,
        false,
        true,
        true,
        false,
        false,
        false,
        false, // fail_on_insecure_dest
        &[],
        false,
        false,
        false,
        false,
        false,
        false, // checkout_branch
        false,
        None,
        false,
    )
    .unwrap();

    let head = Command::new("git")
        .arg("-C")
        .arg(dest.join("demo"))
        .args(["rev-parse", "HEAD"])
        .output()
        .unwrap();
    assert!(head.status.success());
    assert_eq!(String::from_utf8(head.stdout).unwrap().trim(), commit);
}

#[test]
fn restore_git_checkout_branch_creates_named_branch() {
    let temp = TestDir::new();
    let Some((project, remote, commit)) = pushed_remote_fixture(&temp) else {
        eprintln!("git unavailable; skipping restore checkout-branch fixture");
        return;
    };
    let manifest_path = temp.0.join("manifest.json");
    let manifest = Manifest {
        schema_version: 2,
        created_at: "2026-11-17T00:00:00+00:00".into(),
        tool: "proj-janitor".into(),
        version: "0.7.53".into(),
        include_artifacts: false,
        always_archive: false,
        exclude_git_metadata: false,
        records: vec![Record {
            project: "demo".into(),
            source: project.to_string_lossy().into_owned(),
            archive: None,
            archive_bytes: 0,
            source_bytes: 0,
            sha256: None,
            strategy: "git".into(),
            remote: Some("origin".into()),
            remote_url: Some(remote.to_string_lossy().into_owned()),
            branch: Some("main".into()),
            commit: Some(commit.clone()),
            upstream: Some("origin/main".into()),
            verified: Some("local-ref".into()),
            inventory: None,
            incremental: None,
            submodules: None,
            lfs_objects: None,
            encryption: None,
            fallback_reason: None,
        }],
    };
    fs::write(&manifest_path, serde_json::to_vec(&manifest).unwrap()).unwrap();
    let dest = temp.0.join("restored");

    restore_cmd(
        &manifest_path,
        Some(dest.clone()),
        &[],
        false,
        false,
        false,
        true,
        false,
        false,
        false,
        false,
        false,
        &[],
        false,
        false,
        false,
        false,
        false,
        true, // checkout_branch
        false,
        None,
        false,
    )
    .unwrap();

    let head = Command::new("git")
        .arg("-C")
        .arg(dest.join("demo"))
        .args(["rev-parse", "HEAD"])
        .output()
        .unwrap();
    assert!(head.status.success());
    assert_eq!(String::from_utf8(head.stdout).unwrap().trim(), commit);
    let branch = Command::new("git")
        .arg("-C")
        .arg(dest.join("demo"))
        .args(["rev-parse", "--abbrev-ref", "HEAD"])
        .output()
        .unwrap();
    assert!(branch.status.success());
    assert_eq!(String::from_utf8(branch.stdout).unwrap().trim(), "main");
}

#[test]
fn archive_space_insufficient_accounts_for_slack() {
    use crate::archive::{ARCHIVE_SPACE_SLACK, archive_space_insufficient, available_disk_bytes};
    assert!(archive_space_insufficient(10, 10));
    assert!(archive_space_insufficient(
        ARCHIVE_SPACE_SLACK,
        ARCHIVE_SPACE_SLACK
    ));
    assert!(!archive_space_insufficient(10, ARCHIVE_SPACE_SLACK + 10));
    let temp = TestDir::new();
    let free = available_disk_bytes(&temp.0).unwrap();
    assert!(free > 0);
}

#[cfg(unix)]
#[test]
fn insecure_dir_mode_detects_group_or_other_bits() {
    use crate::archive::insecure_dir_mode;
    use std::os::unix::fs::PermissionsExt;

    let temp = TestDir::new();
    let dir = temp.0.join("open");
    fs::create_dir_all(&dir).unwrap();
    let mut perms = fs::metadata(&dir).unwrap().permissions();
    perms.set_mode(0o755);
    fs::set_permissions(&dir, perms).unwrap();
    assert_eq!(insecure_dir_mode(&dir).unwrap(), Some(0o755));

    let mut perms = fs::metadata(&dir).unwrap().permissions();
    perms.set_mode(0o700);
    fs::set_permissions(&dir, perms).unwrap();
    assert_eq!(insecure_dir_mode(&dir).unwrap(), None);
}

#[test]
fn windows_component_rejects_unicode_decimal_device_digits() {
    for name in [
        "COM1",
        "LPT9",
        "COM١",
        "COM۱",
        "COM१",
        "LPT१",
        "COM๑",
        "COM১",
        "COM５",
        "COM⑤",
        "COM⁵",
        "COM𝟙",
        "ＣＯＮ",
        "ｐｒｎ",
        "𝐂𝐎𝐍",
        "ℂ𝕆ℕ",
        "ⒸⓄⓃ",
        "ＣＯＭ１",
        "safe\u{202E}gnp.exe",
        "a\u{2066}b",
        "a\u{061C}b",
        "a\u{0085}b",
        "a\u{009F}b",
        "a\u{007F}b",
        "a\u{E0041}b",
        "tag\u{E007F}",
        "a\u{00AD}b",
        "a\u{200B}b",
        "a\u{FEFF}b",
        "a\u{2060}b",
        "a\u{2028}b",
        "a\u{2029}b",
    ] {
        assert!(!safe_windows_component(name), "expected unsafe: {name}");
    }
    for name in [
        "COM0",
        "LPT0",
        "COM10",
        "COM四",
        "COMⅨ",
        "COM½",
        "COM⑩",
        "COM０",
        "COM",
        "СОН",
        "ΟΝ",
        "文件名.txt",
        "emoji-😀.txt",
        "a\u{00A0}b",
        "normal.txt",
        "👨\u{200D}👩\u{200D}👧.txt",
        "می\u{200C}خانه.txt",
        "❤\u{FE0F}.txt",
        "👍🏽.txt",
        "e\u{0301}.txt",
    ] {
        assert!(safe_windows_component(name), "expected safe: {name}");
    }
}

fn serve_lfs_once(status: &str, body: &str) -> (String, std::thread::JoinHandle<()>) {
    let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
    let address = listener.local_addr().unwrap();
    let status = status.to_owned();
    let body = body.to_owned();
    let handle = std::thread::spawn(move || {
        let (mut stream, _) = listener.accept().unwrap();
        let _ = stream.set_read_timeout(Some(std::time::Duration::from_secs(5)));
        let mut request = Vec::new();
        let mut chunk = [0u8; 1024];
        loop {
            let read = match std::io::Read::read(&mut stream, &mut chunk) {
                Ok(0) | Err(_) => break,
                Ok(read) => read,
            };
            request.extend_from_slice(&chunk[..read]);
            if let Some(position) = request.windows(4).position(|window| window == b"\r\n\r\n") {
                let headers = String::from_utf8_lossy(&request[..position]);
                let length = headers
                    .lines()
                    .find_map(|line| {
                        let (name, value) = line.split_once(':')?;
                        if name.eq_ignore_ascii_case("content-length") {
                            value.trim().parse::<usize>().ok()
                        } else {
                            None
                        }
                    })
                    .unwrap_or(0);
                if request.len() >= position + 4 + length {
                    break;
                }
            }
            if request.len() > 1 << 20 {
                break;
            }
        }
        let response = format!(
            "HTTP/1.1 {status}\r\nContent-Type: application/vnd.git-lfs+json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
            body.len()
        );
        let _ = std::io::Write::write_all(&mut stream, response.as_bytes());
    });
    (format!("http://{address}/repo"), handle)
}

#[test]
fn lfs_batch_probe_maps_statuses() {
    let sized = vec![crate::LfsObjectRef::Object {
        oid: "o1".into(),
        size: 10,
    }];
    let mixed = vec![
        crate::LfsObjectRef::Object {
            oid: "o1".into(),
            size: 10,
        },
        crate::LfsObjectRef::Oid("o5".into()),
    ];

    let (url, handle) = serve_lfs_once(
        "200 OK",
        r#"{"objects":[{"oid":"o1","size":10,"actions":{"download":{"href":"x"}}}]}"#,
    );
    let checks = probe_lfs_batch_for_test(&url, &mixed).unwrap();
    handle.join().unwrap();
    assert_eq!(
        checks,
        vec![
            ("o1".into(), Some(10), "lfs-verified", None),
            ("o5".into(), None, "lfs-skipped", Some("oid-only-no-size")),
        ]
    );

    let (url, handle) = serve_lfs_once("404 Not Found", "");
    let checks = probe_lfs_batch_for_test(&url, &sized).unwrap();
    handle.join().unwrap();
    assert_eq!(checks[0].2, "lfs-missing");
    assert_eq!(checks[0].3, Some("lfs-batch-not-found"));

    let (url, handle) = serve_lfs_once("401 Unauthorized", "");
    let checks = probe_lfs_batch_for_test(&url, &sized).unwrap();
    handle.join().unwrap();
    assert_eq!(checks[0].3, Some("lfs-auth-required"));

    let (url, handle) = serve_lfs_once("200 OK", "{");
    let checks = probe_lfs_batch_for_test(&url, &sized).unwrap();
    handle.join().unwrap();
    assert_eq!(checks[0].3, Some("lfs-batch-invalid-json"));
}

#[test]
fn archive_uncompressed_bytes_stops_at_limit() {
    let temp = TestDir::new();
    let archive = temp.0.join("size.tar.gz");
    let encoder = GzEncoder::new(File::create(&archive).unwrap(), Compression::default());
    let mut tar = Builder::new(encoder);
    let mut header = Header::new_gnu();
    header.set_entry_type(EntryType::Regular);
    header.set_mode(0o644);
    header.set_size(7);
    header.set_path("demo/a.txt").unwrap();
    header.set_cksum();
    tar.append(&header, &b"1234567"[..]).unwrap();
    tar.into_inner().unwrap().finish().unwrap();

    assert_eq!(archive_uncompressed_bytes(&archive, 100).unwrap(), 7);
    assert_eq!(archive_uncompressed_bytes(&archive, 3).unwrap(), 7);
}

fn base_record_value() -> serde_json::Value {
    serde_json::json!({
        "project": "app",
        "source": "/tmp/app",
        "archive": "/tmp/app.tar.gz",
        "archive_bytes": 10,
        "source_bytes": 1000,
        "sha256": "abcd",
        "strategy": "archive",
        "remote": null,
        "remote_url": null,
        "branch": null,
        "commit": null,
        "upstream": null,
        "verified": null,
        "fallback_reason": null,
    })
}

#[test]
fn estimated_restore_bytes_prefers_inventory() {
    let mut value = base_record_value();
    value["inventory"] = serde_json::json!([
        {"path": "app/a", "sha256": "x", "size": 60}
    ]);
    let record: Record = serde_json::from_value(value).unwrap();
    assert_eq!(estimated_restore_bytes(&record), Some(60));
}

#[test]
fn estimated_restore_bytes_falls_back_for_incremental_and_encrypted() {
    let mut incremental = base_record_value();
    incremental["incremental"] = serde_json::json!({"base": "previous.json", "deleted": []});
    let record: Record = serde_json::from_value(incremental).unwrap();
    assert_eq!(estimated_restore_bytes(&record), Some(1000));

    let mut encrypted = base_record_value();
    encrypted["encryption"] = serde_json::json!("openssl-aes-256-cbc-pbkdf2");
    let record: Record = serde_json::from_value(encrypted).unwrap();
    assert_eq!(estimated_restore_bytes(&record), Some(1000));
}

#[test]
fn estimated_restore_bytes_needs_metadata_for_plain_archive() {
    let record: Record = serde_json::from_value(base_record_value()).unwrap();
    assert_eq!(estimated_restore_bytes(&record), None);
}

#[test]
fn validate_archive_for_verify_rejects_traversal() {
    let temp = TestDir::new();
    let archive_path = temp.0.join("evil.tar.gz");
    let encoder = GzEncoder::new(File::create(&archive_path).unwrap(), Compression::default());
    let mut tar = Builder::new(encoder);
    let mut header = Header::new_gnu();
    header.set_entry_type(EntryType::Regular);
    header.set_mode(0o644);
    header.set_size(4);
    header.set_path("demo/safe-entry").unwrap();
    let name = b"demo/../evil.txt";
    let raw = header.as_mut_bytes();
    raw[..100].fill(0);
    raw[..name.len()].copy_from_slice(name);
    header.set_cksum();
    tar.append(&header, &b"evil"[..]).unwrap();
    tar.into_inner().unwrap().finish().unwrap();

    let error = validate_archive_for_verify(&archive_path, "demo", &archive_path)
        .expect_err("traversal must be rejected");
    assert!(error.to_string().contains("unsafe archive path"), "{error}");
}

#[test]
fn concurrent_manifest_collision_message_is_actionable() {
    use crate::backup::describe_backup_write_error;

    let path = Path::new("/tmp/backups/app/manifest-20260101-000000.json");
    let exists = anyhow::Error::from(std::io::Error::from(std::io::ErrorKind::AlreadyExists));
    let message = describe_backup_write_error(&exists, path);
    assert!(message.contains("another process"), "{message}");
    assert!(message.contains("retry after it finishes"), "{message}");

    let other = anyhow::Error::from(std::io::Error::from(std::io::ErrorKind::PermissionDenied));
    let message = describe_backup_write_error(&other, path);
    assert!(!message.contains("another process"), "{message}");
}

#[cfg(unix)]
fn fake_git_path(bin_dir: &Path) -> String {
    let original = std::env::var_os("PATH").unwrap_or_default();
    let mut paths: Vec<PathBuf> = vec![bin_dir.to_path_buf()];
    paths.extend(std::env::split_paths(&original).filter(|p| p != bin_dir));
    std::env::join_paths(paths)
        .unwrap()
        .to_string_lossy()
        .into_owned()
}

#[cfg(unix)]
fn write_hanging_fake_git(bin_dir: &Path, marker: &Path) {
    use std::os::unix::fs::PermissionsExt;
    let script = format!(
        "#!/bin/sh\n\"$SOAK_PYTHON\" -c \"import time\nwhile True:\n open(r'{}', 'a').write('x')\n time.sleep(0.01)\" &\nwait\n",
        marker.display(),
    );
    let path = bin_dir.join("git");
    fs::write(&path, script).unwrap();
    let mut perms = fs::metadata(&path).unwrap().permissions();
    perms.set_mode(0o755);
    fs::set_permissions(&path, perms).unwrap();
}

#[test]
#[cfg(unix)]
fn git_timeout_and_interrupt_handling() {
    // One sequential test for both process-wide signal paths: a parallel
    // SIGTERM in this process would race the other phases.
    use crate::restore::set_git_timeout_override;
    use std::time::{Duration, Instant};

    let temp = TestDir::new();
    let bin_dir = temp.0.join("bin");
    let marker = temp.0.join("child-output");
    fs::create_dir_all(&bin_dir).unwrap();
    write_hanging_fake_git(&bin_dir, &marker);
    let python = "python3".to_owned();

    // Phase 1: the shortened deadline fires and the process group dies.
    set_git_timeout_override(1);
    let mut command = Command::new("git");
    command
        .arg("status")
        .env("PATH", fake_git_path(&bin_dir))
        .env("SOAK_PYTHON", &python);
    let started = Instant::now();
    let error = run_git_with_timeout_opts(&mut command, "demo", "status", false)
        .expect_err("hanging git must time out");
    set_git_timeout_override(0);
    let text = format!("{error:#}");
    assert!(text.contains("timed out after 1 seconds"), "{text}");
    assert!(
        started.elapsed() < Duration::from_secs(10),
        "1s override did not shorten the deadline"
    );
    assert!(marker.is_file(), "fake git child never ran");
    let size = fs::metadata(&marker).unwrap().len();
    std::thread::sleep(Duration::from_millis(300));
    let after = fs::metadata(&marker).unwrap().len();
    assert_eq!(size, after, "process group was not killed");

    // Phase 2: SIGTERM while git runs reports RestoreInterrupted.
    fs::remove_file(&marker).unwrap();
    set_git_timeout_override(0);
    let signal_thread = std::thread::spawn(|| {
        std::thread::sleep(Duration::from_millis(400));
        unsafe {
            libc::kill(libc::getpid(), libc::SIGTERM);
        }
    });
    let mut command = Command::new("git");
    command
        .arg("status")
        .env("PATH", fake_git_path(&bin_dir))
        .env("SOAK_PYTHON", &python);
    let result = run_git_with_timeout_opts(&mut command, "demo", "status", false);
    signal_thread.join().unwrap();
    let error = result.expect_err("interrupted git must fail");
    let interrupted = error
        .downcast_ref::<RestoreInterrupted>()
        .expect("expected RestoreInterrupted");
    assert_eq!(interrupted.0, libc::SIGTERM);
    let size = fs::metadata(&marker).unwrap().len();
    std::thread::sleep(Duration::from_millis(300));
    let after = fs::metadata(&marker).unwrap().len();
    assert_eq!(size, after, "interrupted process group was not killed");
}
