use chrono::{Local, Utc};
use sha2::{Digest, Sha256};
use std::{
    collections::{HashMap, HashSet},
    fs,
    io::{self, Read, Write},
    path::{Path, PathBuf},
    process::{Command, Stdio},
    thread,
    time::Instant,
};

use crate::{
    Manifest, Record,
    archive::{
        archive_path_matches, archive_space_insufficient, available_disk_bytes, copy_new_file,
        create_incremental_archive, create_private_dir, create_private_temp_dir,
        estimate_archive_stats, find_unsafe_archive_paths, format_insecure_dest_refusal,
        format_insecure_dest_warning, format_space_refusal, format_unsafe_archive_refusal,
        insecure_dir_mode, portable_path_key, remove_file_if_same, safe_windows_component,
        write_new_file,
    },
    crypto::{
        OPENSSL_AES_256_CBC_PBKDF2, encrypted_sibling, openssl_encrypt_file,
        validate_passphrase_file,
    },
    expand, human,
    project::{
        collect_lfs_objects, collect_submodules, discover, git_compatible_path,
        inspect_bundle_recovery, inspect_recovery,
    },
    resolve_for_creation, retention,
    secrets::{
        find_possible_secret_paths, format_secret_exclusion, format_secret_refusal,
        format_secret_warning,
    },
};

pub(crate) fn warn_git_only_backup(count: usize) {
    if count == 0 {
        return;
    }
    let noun = if count == 1 { "project" } else { "projects" };
    eprintln!(
        "warning: {count} {noun} will use git-only metadata (no local archive); \
         pass --always-archive for a local copy"
    );
}

pub(crate) fn warn_exclude_git_metadata(enabled: bool) {
    if !enabled {
        return;
    }
    eprintln!(
        "warning: --exclude-git-metadata omits .git from archives; \
         restore will have no Git history, branches, tags, or remotes"
    );
}

pub(crate) fn warn_incremental_backup(enabled: bool) {
    if !enabled {
        return;
    }
    eprintln!(
        "warning: --incremental creates delta snapshots that need their base chain \
         to restore; keep the whole chain when pruning"
    );
}

pub(crate) fn warn_include_artifacts_backup(enabled: bool) {
    if !enabled {
        return;
    }
    eprintln!(
        "warning: --include-artifacts archives build caches and dependency trees; \
         backups may be much larger"
    );
}

pub(crate) fn warn_always_archive_backup(enabled: bool) {
    if !enabled {
        return;
    }
    eprintln!(
        "warning: --always-archive forces a local archive for every project \
         (skips git-only metadata); backups may be much larger"
    );
}

pub(crate) fn warn_encrypt_backup(enabled: bool) {
    if !enabled {
        return;
    }
    eprintln!(
        "warning: encrypted backups require the same passphrase for restore/verify; \
         keep the passphrase file available and private"
    );
}

pub(crate) fn warn_exclude_secrets_backup(enabled: bool) {
    if !enabled {
        return;
    }
    eprintln!(
        "warning: --exclude-secrets omits common secret paths from archives; \
         restored projects will not include those files"
    );
}

pub(crate) fn warn_fail_on_secrets_backup(enabled: bool) {
    if !enabled {
        return;
    }
    eprintln!(
        "warning: --fail-on-secrets refuses archive backups that contain \
         common secret paths"
    );
}

pub(crate) fn warn_fail_on_insecure_dest(enabled: bool) {
    if !enabled {
        return;
    }
    eprintln!(
        "warning: --fail-on-insecure-dest refuses destinations with \
         group/other access on Unix"
    );
}

pub(crate) fn warn_check_space_backup(enabled: bool) {
    if !enabled {
        return;
    }
    eprintln!(
        "warning: --check-space refuses archive backups when free disk space \
         is below the uncompressed size estimate"
    );
}

pub(crate) fn warn_check_space_git_bundle(count: usize) {
    if count == 0 {
        return;
    }
    eprintln!(
        "warning: --check-space does not estimate Git bundle size; \
         {count} git_bundle plan(s) unchecked"
    );
}

const VERSION: &str = env!("CARGO_PKG_VERSION");

fn blocked_backup_reason(reason: &str) -> bool {
    [
        "remote URL contains credentials or query data",
        "submodule URL contains credentials or query data",
        "Git config contains HTTP extraHeader",
        "Git config contains credential passwords",
        "Git config contains an inline credential helper",
        "Git config contains sensitive credential helper arguments",
        "Git config contains a custom SSH command",
        "Git config points to a credential file inside the project",
        "Git config contains credentials or query data in a service URL",
        "Git config contains credentials in a URL rewrite",
        "LFS config contains credentials or query data",
        "cannot safely inspect LFS config for credentials",
        "cannot safely inspect .gitmodules for credentials",
        "cannot safely inspect Git config for credentials",
    ]
    .iter()
    .any(|prefix| reason.starts_with(prefix))
}

fn create_git_bundle(
    project: &Path,
    bundle: &Path,
    progress_label: Option<&str>,
) -> anyhow::Result<(String, u64, same_file::Handle)> {
    let temporary = create_private_temp_dir(
        bundle
            .parent()
            .ok_or_else(|| anyhow::anyhow!("bundle has no parent"))?,
    )?;
    let temporary_bundle = temporary.join("bundle");
    let result = (|| -> anyhow::Result<_> {
        let progress_started = progress_label.map(|_| Instant::now());
        if let Some(name) = progress_label {
            eprintln!("progress: {name}: creating git bundle");
        }
        let mut command = Command::new("git");
        command.arg("-C").arg(project).args(["bundle", "create"]);
        if progress_label.is_some() {
            command.arg("--progress");
        }
        command
            .arg(git_compatible_path(&temporary_bundle))
            .arg("--all")
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::piped())
            .env("GIT_TERMINAL_PROMPT", "0")
            .env("GIT_PAGER", "cat");
        let mut child = command.spawn()?;
        let mut stderr_pipe = child.stderr.take();
        let stream_stderr = progress_label.is_some();
        let reader = thread::spawn(move || {
            let mut output = String::new();
            if let Some(mut handle) = stderr_pipe.take() {
                let mut buf = [0u8; 4096];
                loop {
                    match handle.read(&mut buf) {
                        Ok(0) => break,
                        Ok(n) => {
                            let chunk = String::from_utf8_lossy(&buf[..n]);
                            if stream_stderr {
                                eprint!("{chunk}");
                                let _ = io::stderr().flush();
                            }
                            output.push_str(&chunk);
                        }
                        Err(_) => break,
                    }
                }
            }
            output
        });
        let status = child.wait()?;
        let stderr = reader.join().unwrap_or_default();
        anyhow::ensure!(
            status.success(),
            "git bundle creation failed: {}",
            stderr.trim()
        );
        if let Some(name) = progress_label {
            let elapsed = progress_started
                .map(|started| crate::format_elapsed(started.elapsed()))
                .unwrap_or_else(|| "0s".into());
            eprintln!("progress: {name}: git bundle done ({elapsed})");
        }
        Ok(copy_new_file(&temporary_bundle, bundle)?)
    })();
    let _ = fs::remove_dir_all(&temporary);
    result
}

type PreviousInventory = (Option<String>, Option<HashMap<String, String>>);

fn previous_inventory(dir: &Path) -> anyhow::Result<PreviousInventory> {
    if !dir.is_dir() {
        return Ok((None, None));
    }
    let mut manifests: Vec<PathBuf> = fs::read_dir(dir)?
        .filter_map(|entry| entry.ok())
        .map(|entry| entry.path())
        .filter(|path| {
            path.file_name()
                .and_then(|name| name.to_str())
                .is_some_and(|name| name.starts_with("manifest-") && name.ends_with(".json"))
        })
        .collect();
    // Sort by modification time so the newest manifest is last. Lexicographic
    // ordering is unreliable here: the disambiguated counter suffix ("-1") sorts
    // BEFORE the plain "manifest-{stamp}.json" because '-' < '.', so a naive
    // sort would pick the oldest snapshot as the base.
    manifests.sort_by_key(|path| {
        fs::metadata(path)
            .and_then(|meta| meta.modified())
            .unwrap_or(std::time::UNIX_EPOCH)
    });
    let Some(path) = manifests.pop() else {
        return Ok((None, None));
    };
    let text = fs::read_to_string(&path)?;
    let manifest: crate::Manifest = serde_json::from_str(&text)?;
    let mut map = HashMap::new();
    for entry in manifest
        .records
        .first()
        .and_then(|record| record.inventory.as_ref())
        .into_iter()
        .flatten()
    {
        map.insert(entry.path.clone(), entry.sha256.clone());
    }
    let base = path
        .file_name()
        .and_then(|name| name.to_str())
        .map(str::to_owned);
    Ok((base, Some(map)))
}

#[allow(clippy::too_many_arguments)]
pub(crate) fn backup_cmd(
    roots: &[PathBuf],
    dest: Option<PathBuf>,
    keep: Option<usize>,
    yes: bool,
    dry: bool,
    include_unmarked: bool,
    include_artifacts: bool,
    always: bool,
    exclude_git_metadata: bool,
    exclude: &[String],
    incremental: bool,
    fail_on_secrets: bool,
    exclude_secrets: bool,
    progress: bool,
    check_space: bool,
    fail_on_insecure_dest: bool,
    encrypt_passphrase_file: Option<PathBuf>,
    json: bool,
) -> anyhow::Result<()> {
    let dest = dest
        .filter(|path| !path.as_os_str().is_empty())
        .ok_or_else(|| {
            anyhow::anyhow!("set BACKUP_DEST, pass --backup-dest, or configure [backup].dest")
        })?;
    anyhow::ensure!(
        !(json && keep.is_some()),
        "--json cannot be combined with --keep"
    );
    let dest = resolve_for_creation(&expand(&dest))?;
    if dest.exists() && !dest.is_dir() {
        anyhow::bail!("destination is not a directory: {}", dest.display())
    }
    if let Some(mode) = insecure_dir_mode(&dest)? {
        if fail_on_insecure_dest {
            anyhow::bail!("{}", format_insecure_dest_refusal(&dest, mode));
        }
        eprintln!("{}", format_insecure_dest_warning(&dest, mode));
    }
    let encrypt_passphrase_file = encrypt_passphrase_file
        .filter(|path| !path.as_os_str().is_empty())
        .map(|path| expand(&path));
    if let Some(pass_file) = &encrypt_passphrase_file {
        validate_passphrase_file(pass_file)?;
    }
    crate::project::warn_include_unmarked(include_unmarked);
    let mut projects = Vec::new();
    let mut seen = HashSet::new();
    let mut failed = false;
    for root in roots {
        match discover(root, include_unmarked) {
            Ok(ps) => {
                let expanded = crate::expand(root);
                if !include_unmarked
                    && !ps.is_empty()
                    && expanded.is_dir()
                    && !crate::project::is_project(&expanded)
                {
                    crate::project::warn_unmarked_root_child_discovery(&expanded, ps.len());
                }
                for p in ps {
                    if seen.insert(p.path.clone()) {
                        projects.push(p)
                    }
                }
            }
            Err(e) => {
                eprintln!("error: {e}");
                failed = true
            }
        }
    }
    if projects.is_empty() {
        anyhow::bail!("No projects found")
    }
    for project in &projects {
        anyhow::ensure!(
            project.path.to_str().is_some(),
            "project path is not valid UTF-8: {}",
            project.path.display()
        );
        anyhow::ensure!(
            safe_windows_component(&project.name),
            "unsafe project name: {}",
            project.name
        );
    }
    let mut name_counts = HashMap::new();
    for project in &projects {
        *name_counts
            .entry(portable_path_key(&project.name))
            .or_insert(0) += 1;
    }
    let project_dirs: Vec<_> = projects
        .iter()
        .map(|project| {
            if name_counts[&portable_path_key(&project.name)] > 1 {
                let path_hash = format!(
                    "{:x}",
                    Sha256::digest(project.path.to_string_lossy().as_bytes())
                );
                format!("{}-{}", project.name, &path_hash[..8])
            } else {
                project.name.clone()
            }
        })
        .collect();
    for (project, dir_name) in projects.iter().zip(&project_dirs) {
        let output_dir = resolve_for_creation(&dest.join(dir_name))?;
        anyhow::ensure!(
            !output_dir.starts_with(&project.path),
            "backup destination is inside project: {} -> {}",
            output_dir.display(),
            project.path.display()
        );
    }
    // Serialize real backups per destination after the inside-project check;
    // dry runs create nothing.
    let _dest_lock = if dry {
        None
    } else {
        create_private_dir(&dest)?;
        Some(DestLock::acquire(&dest)?)
    };
    let timestamp = Local::now().format("%Y%m%d-%H%M%S").to_string();
    let total = projects.len();
    let progress_started = progress.then(std::time::Instant::now);
    if !always && !include_artifacts {
        let git_only = projects
            .iter()
            .filter(|project| inspect_recovery(project).is_ok())
            .count();
        warn_git_only_backup(git_only);
    }
    warn_exclude_git_metadata(exclude_git_metadata);
    warn_incremental_backup(incremental);
    warn_include_artifacts_backup(include_artifacts);
    warn_always_archive_backup(always);
    warn_encrypt_backup(encrypt_passphrase_file.is_some());
    warn_exclude_secrets_backup(exclude_secrets);
    warn_fail_on_secrets_backup(fail_on_secrets && !exclude_secrets);
    warn_fail_on_insecure_dest(fail_on_insecure_dest);
    warn_check_space_backup(check_space);
    if progress && dry {
        eprintln!("progress: would backup {total} project(s)");
    }
    let mut backed_up = 0usize;
    let mut failed_count = 0usize;
    let mut completed: Vec<(PathBuf, Record)> = Vec::new();
    let mut dry_plans: Vec<serde_json::Value> = Vec::new();
    let mut dry_manifests: Vec<String> = Vec::new();
    let mut check_space_bundle_plans = 0usize;
    for (index, (p, dir_name)) in projects.iter().zip(&project_dirs).enumerate() {
        if progress && !dry {
            eprintln!("progress: backing up {}/{total}: {}", index + 1, p.name);
        }
        let dir = dest.join(dir_name);
        let mut run_stamp = timestamp.clone();
        let mut suffix = 2;
        while dir.join(format!("manifest-{run_stamp}.json")).exists()
            || dir.join(format!("{}-{run_stamp}.tar.gz", p.name)).exists()
            || dir.join(format!("{}-{run_stamp}.bundle", p.name)).exists()
        {
            run_stamp = format!("{timestamp}-{suffix}");
            suffix += 1;
        }
        let manifest_path = dir.join(format!("manifest-{run_stamp}.json"));
        let mut archive_path = dir.join(format!("{}-{run_stamp}.tar.gz", p.name));
        let bundle_path = dir.join(format!("{}-{run_stamp}.bundle", p.name));
        let (recovery, bundle_recovery, fallback_reason) = if include_artifacts {
            (None, None, Some("include_artifacts".to_owned()))
        } else if always {
            (None, None, Some("always_archive".to_owned()))
        } else {
            match inspect_recovery(p) {
                Ok(recovery) => (Some(recovery), None, None),
                Err(reason) => {
                    if exclude_git_metadata || blocked_backup_reason(&reason) {
                        (None, None, Some(reason))
                    } else {
                        match inspect_bundle_recovery(p) {
                            Ok(bundle) => (None, Some(bundle), Some(reason)),
                            Err(_) => (None, None, Some(reason)),
                        }
                    }
                }
            }
        };
        let blocked = !include_artifacts
            && !always
            && bundle_recovery.is_none()
            && fallback_reason
                .as_deref()
                .is_some_and(blocked_backup_reason);
        if blocked {
            let reason = fallback_reason.as_deref().unwrap_or_default();
            if dry {
                if json {
                    dry_plans.push(serde_json::json!({
                        "project": p.name,
                        "strategy": "blocked",
                        "archive": serde_json::Value::Null,
                        "reason": reason,
                    }));
                } else {
                    println!("[error] {}: {reason}", p.name);
                }
            } else {
                eprintln!("error: {}: {reason}", p.name);
            }
            failed = true;
            failed_count += 1;
            continue;
        }
        if check_space && bundle_recovery.is_some() {
            check_space_bundle_plans += 1;
        }
        if dry {
            dry_manifests.push(manifest_path.to_string_lossy().into_owned());
            if let Some(git) = &recovery {
                if !json {
                    println!(
                        "[git] {}: {} @ {}",
                        p.name,
                        git.remote_url,
                        &git.commit[..12.min(git.commit.len())]
                    );
                }
                dry_plans.push(serde_json::json!({
                    "project": p.name,
                    "strategy": "git",
                    "archive": serde_json::Value::Null,
                    "remote_url": git.remote_url,
                    "commit": &git.commit[..12.min(git.commit.len())],
                    "reason": fallback_reason,
                }));
            } else if let Some(bundle) = &bundle_recovery {
                let reason = fallback_reason
                    .as_deref()
                    .map(|reason| format!(" ({reason})"))
                    .unwrap_or_default();
                let enc_note = if encrypt_passphrase_file.is_some() {
                    " [would encrypt with openssl]"
                } else {
                    ""
                };
                if !json {
                    println!(
                        "[git-bundle] {}: {} -> {}{}{}",
                        p.name,
                        &bundle.commit[..12.min(bundle.commit.len())],
                        bundle_path.display(),
                        reason,
                        enc_note
                    );
                }
                dry_plans.push(serde_json::json!({
                    "project": p.name,
                    "strategy": "git_bundle",
                    "archive": bundle_path.to_string_lossy(),
                    "commit": &bundle.commit[..12.min(bundle.commit.len())],
                    "reason": fallback_reason,
                }));
            } else {
                let reason = fallback_reason
                    .as_deref()
                    .map(|reason| format!(" ({reason})"))
                    .unwrap_or_default();
                let enc_note = if encrypt_passphrase_file.is_some() {
                    " [would encrypt with openssl]"
                } else {
                    ""
                };
                if !json {
                    println!(
                        "[archive] {}: {} -> {}{}{}{}",
                        p.name,
                        human(p.size_bytes),
                        archive_path.display(),
                        reason,
                        if exclude_git_metadata {
                            " [Git metadata exclusion enabled; restored archive has no Git metadata]"
                        } else {
                            ""
                        },
                        enc_note
                    );
                }
                let stats = if progress || check_space {
                    estimate_archive_stats(
                        &p.path,
                        include_artifacts,
                        exclude_git_metadata,
                        exclude,
                        exclude_secrets,
                    )
                    .ok()
                } else {
                    None
                };
                if progress && let Some((files, bytes)) = stats {
                    eprintln!(
                        "progress: {}: would pack {files} files, {} after excludes",
                        p.name,
                        human(bytes)
                    );
                }
                let mut refused = false;
                if check_space && let Some((_, bytes)) = stats {
                    match available_disk_bytes(&dest) {
                        Ok(available) if archive_space_insufficient(bytes, available) => {
                            eprintln!("{}", format_space_refusal(&p.name, bytes, available));
                            failed = true;
                            refused = true;
                        }
                        Err(error) => {
                            eprintln!("error: {}: {error:#}", p.name);
                            failed = true;
                            refused = true;
                        }
                        _ => {}
                    }
                }
                if let Ok(secrets) = find_possible_secret_paths(
                    &p.path,
                    include_artifacts,
                    exclude_git_metadata,
                    exclude,
                    false,
                ) && !secrets.is_empty()
                {
                    if exclude_secrets {
                        eprintln!("{}", format_secret_exclusion(&p.name, &secrets));
                    } else if fail_on_secrets {
                        eprintln!("{}", format_secret_refusal(&p.name, &secrets));
                        failed = true;
                        refused = true;
                    } else {
                        eprintln!(
                            "{}",
                            format_secret_warning(
                                &p.name,
                                &secrets,
                                encrypt_passphrase_file.is_some(),
                            )
                        );
                    }
                }
                if let Ok(unsafe_paths) = find_unsafe_archive_paths(
                    &p.path,
                    include_artifacts,
                    exclude_git_metadata,
                    exclude,
                    exclude_secrets,
                ) && !unsafe_paths.is_empty()
                {
                    eprintln!("{}", format_unsafe_archive_refusal(&p.name, &unsafe_paths));
                    failed = true;
                    refused = true;
                }
                let mut entry = serde_json::json!({
                    "project": p.name,
                    "strategy": "archive",
                    "archive": archive_path.to_string_lossy(),
                    "reason": fallback_reason,
                    "size_bytes": p.size_bytes,
                    "refused": refused,
                });
                if let Some((files, bytes)) = stats {
                    entry["estimated_files"] = serde_json::json!(files);
                    entry["estimated_bytes"] = serde_json::json!(bytes);
                }
                dry_plans.push(entry);
            }
            continue;
        }
        // Refuse non-portable archive member names before creating outputs.
        if recovery.is_none() && bundle_recovery.is_none() {
            let unsafe_paths = find_unsafe_archive_paths(
                &p.path,
                include_artifacts,
                exclude_git_metadata,
                exclude,
                exclude_secrets,
            )?;
            if !unsafe_paths.is_empty() {
                eprintln!("{}", format_unsafe_archive_refusal(&p.name, &unsafe_paths));
                failed = true;
                failed_count += 1;
                continue;
            }
        }
        // Refuse archive backups before creating the project backup directory.
        // When --exclude-secrets is set, secrets are omitted from the archive instead.
        if recovery.is_none() && bundle_recovery.is_none() && fail_on_secrets && !exclude_secrets {
            let secrets = find_possible_secret_paths(
                &p.path,
                include_artifacts,
                exclude_git_metadata,
                exclude,
                false,
            )?;
            if !secrets.is_empty() {
                eprintln!("{}", format_secret_refusal(&p.name, &secrets));
                failed = true;
                failed_count += 1;
                continue;
            }
        }
        if recovery.is_none() && bundle_recovery.is_none() && check_space {
            let (_, bytes) = estimate_archive_stats(
                &p.path,
                include_artifacts,
                exclude_git_metadata,
                exclude,
                exclude_secrets,
            )?;
            match available_disk_bytes(&dest) {
                Ok(available) if archive_space_insufficient(bytes, available) => {
                    eprintln!("{}", format_space_refusal(&p.name, bytes, available));
                    failed = true;
                    failed_count += 1;
                    continue;
                }
                Err(error) => {
                    eprintln!("error: {}: {error:#}", p.name);
                    failed = true;
                    failed_count += 1;
                    continue;
                }
                _ => {}
            }
        }
        let mut archive_identity = None;
        let mut manifest_identity = None;
        let result = (|| -> anyhow::Result<Record> {
            create_private_dir(&dir)?;
            if let Some(git) = &recovery {
                return Ok(Record {
                    project: p.name.clone(),
                    source: p.path.to_string_lossy().into(),
                    archive: None,
                    archive_bytes: 0,
                    source_bytes: p.size_bytes,
                    sha256: None,
                    strategy: "git".into(),
                    remote: Some(git.remote.clone()),
                    remote_url: Some(git.remote_url.clone()),
                    branch: Some(git.branch.clone()),
                    commit: Some(git.commit.clone()),
                    upstream: Some(git.upstream.clone()),
                    verified: Some("local-ref".into()),
                    fallback_reason: None,
                    inventory: None,
                    incremental: None,
                    submodules: Some(
                        collect_submodules(&p.path, &git.commit).map_err(anyhow::Error::msg)?,
                    ),
                    lfs_objects: collect_lfs_objects(&p.path),
                    encryption: None,
                });
            }
            if let Some(bundle) = &bundle_recovery {
                let (hash, bytes, identity) =
                    create_git_bundle(&p.path, &bundle_path, progress.then_some(p.name.as_str()))?;
                archive_identity = Some(identity);
                archive_path.clone_from(&bundle_path);
                let (hash, bytes, encryption) = maybe_encrypt_payload(
                    &mut archive_path,
                    &mut archive_identity,
                    hash,
                    bytes,
                    encrypt_passphrase_file.as_deref(),
                    progress.then_some(p.name.as_str()),
                )?;
                Ok(Record {
                    project: p.name.clone(),
                    source: p.path.to_string_lossy().into(),
                    archive: Some(archive_path.to_string_lossy().into()),
                    archive_bytes: bytes,
                    source_bytes: p.size_bytes,
                    sha256: Some(hash),
                    strategy: "git_bundle".into(),
                    remote: None,
                    remote_url: None,
                    branch: Some(bundle.branch.clone()),
                    commit: Some(bundle.commit.clone()),
                    upstream: None,
                    verified: Some("local-bundle".into()),
                    fallback_reason: fallback_reason.clone(),
                    inventory: None,
                    incremental: None,
                    submodules: None,
                    lfs_objects: None,
                    encryption,
                })
            } else {
                let secrets = find_possible_secret_paths(
                    &p.path,
                    include_artifacts,
                    exclude_git_metadata,
                    exclude,
                    false,
                )?;
                if !secrets.is_empty() {
                    if exclude_secrets {
                        eprintln!("{}", format_secret_exclusion(&p.name, &secrets));
                    } else {
                        eprintln!(
                            "{}",
                            format_secret_warning(
                                &p.name,
                                &secrets,
                                encrypt_passphrase_file.is_some(),
                            )
                        );
                    }
                }
                let (hash, bytes, identity, inventory, incremental) = {
                    let (prev_name, prev_inventory) = if incremental {
                        previous_inventory(&dir)?
                    } else {
                        (None, None)
                    };
                    let (hash, bytes, identity, inv, deleted) = create_incremental_archive(
                        &p.path,
                        &archive_path,
                        include_artifacts,
                        exclude_git_metadata,
                        exclude,
                        prev_inventory.as_ref(),
                        incremental,
                        exclude_secrets,
                        progress.then_some(p.name.as_str()),
                    )?;
                    let info = if incremental {
                        prev_name.map(|base| crate::IncrementalInfo { base, deleted })
                    } else {
                        None
                    };
                    (hash, bytes, identity, Some(inv), info)
                };
                archive_identity = Some(identity);
                let (hash, bytes, encryption) = maybe_encrypt_payload(
                    &mut archive_path,
                    &mut archive_identity,
                    hash,
                    bytes,
                    encrypt_passphrase_file.as_deref(),
                    progress.then_some(p.name.as_str()),
                )?;
                Ok(Record {
                    project: p.name.clone(),
                    source: p.path.to_string_lossy().into(),
                    archive: Some(archive_path.to_string_lossy().into()),
                    archive_bytes: bytes,
                    source_bytes: p.size_bytes,
                    sha256: Some(hash),
                    strategy: "archive".into(),
                    remote: None,
                    remote_url: None,
                    branch: None,
                    commit: None,
                    upstream: None,
                    verified: None,
                    fallback_reason: fallback_reason.clone(),
                    inventory,
                    incremental,
                    submodules: None,
                    lfs_objects: None,
                    encryption,
                })
            }
        })();
        match result {
            Ok(record) => {
                let manifest = Manifest {
                    schema_version: 2,
                    created_at: Utc::now().to_rfc3339(),
                    tool: "proj-janitor".into(),
                    version: VERSION.into(),
                    include_artifacts,
                    always_archive: always,
                    exclude_git_metadata: exclude_git_metadata && record.strategy == "archive",
                    records: vec![record.clone()],
                };
                let write_result = (|| -> anyhow::Result<()> {
                    if let Some(identity) = &archive_identity {
                        anyhow::ensure!(
                            archive_path_matches(&archive_path, identity),
                            "archive path changed before manifest write: {}",
                            archive_path.display()
                        );
                    }
                    let mut bytes = serde_json::to_vec_pretty(&manifest)?;
                    bytes.push(b'\n');
                    manifest_identity = Some(write_new_file(&manifest_path, &bytes)?);
                    if let Some(identity) = &archive_identity {
                        anyhow::ensure!(
                            archive_path_matches(&archive_path, identity),
                            "archive path changed while manifest was written: {}",
                            archive_path.display()
                        );
                    }
                    Ok(())
                })();
                if let Err(e) = write_result {
                    if let Some(identity) = manifest_identity.take() {
                        remove_file_if_same(&manifest_path, identity);
                    }
                    if let Some(identity) = archive_identity.take() {
                        remove_file_if_same(&archive_path, identity);
                    }
                    eprintln!(
                        "error: {}: cannot write manifest: {}",
                        p.name,
                        describe_backup_write_error(&e, &manifest_path)
                    );
                    failed = true;
                    failed_count += 1;
                    continue;
                }
                drop(manifest_identity.take());
                backed_up += 1;
                if !json {
                    if record.strategy == "git" {
                        println!(
                            "[git] {}: {} @ {}",
                            record.project,
                            record.remote_url.as_deref().unwrap_or("-"),
                            &record.commit.as_deref().unwrap_or_default()
                                [..12.min(record.commit.as_deref().unwrap_or_default().len())]
                        );
                    } else if record.strategy == "git_bundle" {
                        let reason = record
                            .fallback_reason
                            .as_deref()
                            .map(|reason| format!(" ({reason})"))
                            .unwrap_or_default();
                        println!(
                            "[git-bundle] {}: {} {} sha256:{} {}{}",
                            record.project,
                            &record.commit.as_deref().unwrap_or_default()
                                [..12.min(record.commit.as_deref().unwrap_or_default().len())],
                            human(record.archive_bytes),
                            &record.sha256.as_deref().unwrap_or_default()[..12],
                            record.archive.as_deref().unwrap_or_default(),
                            reason
                        );
                    } else {
                        let reason = record
                            .fallback_reason
                            .as_deref()
                            .map(|reason| format!(" ({reason})"))
                            .unwrap_or_default();
                        println!(
                            "[archive] {}: {} sha256:{}{}{}",
                            record.project,
                            human(record.archive_bytes),
                            &record.sha256.as_deref().unwrap_or_default()[..12],
                            reason,
                            if exclude_git_metadata {
                                " [Git metadata exclusion enabled; restored archive has no Git metadata]"
                            } else {
                                ""
                            }
                        );
                    }
                    println!("Manifest: {}", manifest_path.display());
                }
                completed.push((manifest_path.clone(), record.clone()));
            }
            Err(e) => {
                if let Some(identity) = archive_identity.take() {
                    remove_file_if_same(&archive_path, identity);
                }
                eprintln!("error: {}: {e}", p.name);
                failed = true;
                failed_count += 1;
            }
        }
    }
    if progress && !dry {
        let elapsed = progress_started
            .map(|started| crate::format_elapsed(started.elapsed()))
            .unwrap_or_else(|| "0s".into());
        eprintln!("progress: done, backed up {backed_up}, failed {failed_count} ({elapsed})");
    }
    warn_check_space_git_bundle(check_space_bundle_plans);
    if json && dry {
        println!(
            "{}",
            serde_json::to_string_pretty(&serde_json::json!({
                "dry_run": true,
                "manifests": dry_manifests,
                "plans": dry_plans,
            }))?
        );
    }
    if failed {
        anyhow::bail!("one or more backup operations failed")
    }
    if json && !dry {
        let manifests: Vec<String> = completed
            .iter()
            .map(|(path, _)| path.to_string_lossy().into_owned())
            .collect();
        let records: Vec<serde_json::Value> = completed
            .iter()
            .map(|(_, record)| {
                serde_json::json!({
                    "project": record.project,
                    "source": record.source,
                    "strategy": record.strategy,
                    "archive": record.archive,
                    "archive_bytes": record.archive_bytes,
                    "source_bytes": record.source_bytes,
                    "sha256": record.sha256,
                    "commit": record.commit,
                    "remote_url": record.remote_url,
                    "branch": record.branch,
                    "fallback_reason": record.fallback_reason,
                    "encryption": record.encryption,
                })
            })
            .collect();
        println!(
            "{}",
            serde_json::to_string_pretty(&serde_json::json!({
                "dry_run": false,
                "manifests": manifests,
                "records": records,
            }))?
        );
    }
    if let Some(keep) = keep.filter(|_| !dry) {
        retention::retain_after_backup(&dest, keep, yes)?;
    }
    Ok(())
}

pub(crate) const DEST_LOCK_NAME: &str = ".projjan-backup.lock";
const DEST_LOCK_STALE_SECS: u64 = 2 * 60 * 60;

/// Exclusive destination lock (CR-272); removed on drop. Stale locks older
/// than two hours are replaced so a crashed run does not block forever.
pub(crate) struct DestLock {
    path: PathBuf,
}

impl DestLock {
    pub(crate) fn acquire(dest: &Path) -> anyhow::Result<Self> {
        fs::create_dir_all(dest)?;
        let path = dest.join(DEST_LOCK_NAME);
        for _ in 0..2 {
            match fs::OpenOptions::new()
                .write(true)
                .create_new(true)
                .open(&path)
            {
                Ok(mut file) => {
                    use std::io::Write;
                    let _ = writeln!(file, "{}", std::process::id());
                    return Ok(Self { path });
                }
                Err(error) if error.kind() == std::io::ErrorKind::AlreadyExists => {
                    let stale = fs::metadata(&path)
                        .and_then(|metadata| metadata.modified())
                        .ok()
                        .and_then(|modified| modified.elapsed().ok())
                        .is_some_and(|age| age.as_secs() > DEST_LOCK_STALE_SECS);
                    if stale {
                        let _ = fs::remove_file(&path);
                        continue;
                    }
                    anyhow::bail!(
                        "another backup is running for {}; remove {} if the previous run crashed",
                        dest.display(),
                        path.display()
                    );
                }
                Err(error) => return Err(error.into()),
            }
        }
        anyhow::bail!(
            "another backup is running for {}; remove {} if the previous run crashed",
            dest.display(),
            dest.join(DEST_LOCK_NAME).display()
        )
    }
}

impl Drop for DestLock {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.path);
    }
}

pub(crate) fn describe_backup_write_error(error: &anyhow::Error, path: &Path) -> String {
    if let Some(io_error) = error.downcast_ref::<std::io::Error>()
        && io_error.kind() == std::io::ErrorKind::AlreadyExists
    {
        return format!(
            "backup destination is being written by another process ({}); retry after it finishes",
            path.display()
        );
    }
    format!("{error:#}")
}

fn maybe_encrypt_payload(
    archive_path: &mut PathBuf,
    archive_identity: &mut Option<same_file::Handle>,
    hash: String,
    bytes: u64,
    passphrase_file: Option<&Path>,
    progress_label: Option<&str>,
) -> anyhow::Result<(String, u64, Option<String>)> {
    let Some(pass_file) = passphrase_file else {
        return Ok((hash, bytes, None));
    };
    let plain_path = archive_path.clone();
    let plain_identity = archive_identity
        .take()
        .ok_or_else(|| anyhow::anyhow!("missing archive identity before encryption"))?;
    let enc_path = encrypted_sibling(&plain_path);
    let (enc_hash, enc_bytes) =
        match openssl_encrypt_file(&plain_path, &enc_path, pass_file, progress_label) {
            Ok(result) => result,
            Err(error) => {
                *archive_identity = Some(plain_identity);
                return Err(error);
            }
        };
    remove_file_if_same(&plain_path, plain_identity);
    let enc_identity = same_file::Handle::from_path(&enc_path)?;
    *archive_path = enc_path;
    *archive_identity = Some(enc_identity);
    Ok((
        enc_hash,
        enc_bytes,
        Some(OPENSSL_AES_256_CBC_PBKDF2.to_owned()),
    ))
}
