//! stage construction: layer merging, mode normalization, perms, and metadata.

use std::collections::{BTreeMap, BTreeSet, HashSet};
use std::env;
use std::fs::{self, DirBuilder, OpenOptions, Permissions};
use std::io::{self, Write};
use std::os::unix::fs::{symlink, DirBuilderExt, MetadataExt, OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};

use crate::config::Config;
use crate::ignore::{repo_relative_path, IgnoreMatcher, IgnoreRule};
use crate::perms::{
    apply_exec_follows_read, parse_perms_file, resolve_perm, PermRule, DEFAULT_DIR_MODE,
    DEFAULT_FILE_MODE, DEFAULT_GROUP, DEFAULT_OWNER,
};
use crate::transport::{shell_quote, Verbosity};

const STAGE_DIR_MODE: u32 = 0o700;
const PRIVATE_FILE_MODE: u32 = 0o600;
const HOST_SCRIPT_MODE: u32 = 0o755;
const STAGE_MARKER: &str = ".cinch-stage";
const OVERLAY_DIR: &str = "overlay";
const TOOLBOX_DIR: &str = "toolbox";
const DEPENDS_DIR: &str = "depends";
const PERMS_FILE: &str = "perms";
const HOOKS_FILE: &str = "hooks";
const DIVERTED_FILE: &str = "diverted";
const BLOBS_FILE: &str = "blobs";
const BLOBS_DIR: &str = "blobs";
const BLOB_OWNERS_FILE: &str = "blob_owners";
const MANIFEST_FILE: &str = "manifest";
const HOST_SCRIPT_NAME: &str = "cinch-host";
const HOST_SCRIPT: &str = include_str!("cinch-host");
const KIB: u64 = 1024;
const MIB: u64 = 1024 * 1024;
const GIB: u64 = 1024 * 1024 * 1024;
const RESERVED_ENV: &[&str] = &[
    "CINCH_DRYRUN",
    "CINCH_BATCH",
    "CINCH_VERBOSE",
    "CINCH_FORCE",
    "ROOT",
    "HOST",
    "CHANGED",
    "STAGE",
    "PATH",
];

#[derive(Clone, Copy)]
enum EntryKind {
    Dir,
    File { is_exec: bool },
    Symlink,
}

/// compute the default per-host stage directory under $XDG_CACHE_HOME.
pub fn cache_stage_dir(host: &str) -> Result<PathBuf, String> {
    let base = match env::var("XDG_CACHE_HOME") {
        Ok(v) if !v.is_empty() => PathBuf::from(v),
        _ => {
            let home = env::var("HOME").map_err(|_| "HOME is not set".to_string())?;
            PathBuf::from(home).join(".cache")
        }
    };
    Ok(base.join("cinch").join(host).join("stage"))
}

/// remove a local stage directory cleanly, ignoring missing paths.
pub fn cleanup_stage_dir(dir: &Path) {
    if dir.exists() || fs::symlink_metadata(dir).is_ok() {
        let _ = remove_tree_force(dir);
    }
}

/// rebuild a host's complete stage directory from configured layers.
pub fn build_stage(
    repo: &Path,
    cfg: &Config,
    host: &str,
    root: &str,
    stage_dir: &Path,
    include_blobs: bool,
    verbosity: Verbosity,
) -> Result<(), String> {
    prepare_private_dir(stage_dir)?;
    let files_dir = stage_dir.join("files");
    let toolbox_dir = stage_dir.join("toolbox");
    let depends_dir = stage_dir.join("depends");
    create_dir_mode(&files_dir, DEFAULT_DIR_MODE)?;
    create_dir_mode(&toolbox_dir, DEFAULT_DIR_MODE)?;
    create_dir_mode(&depends_dir, DEFAULT_DIR_MODE)?;

    let mut file_entries = BTreeMap::new();
    let mut tool_entries = BTreeMap::new();
    let mut depends_entries = BTreeMap::new();
    let mut diverted = BTreeSet::new();
    let mut blobs = BTreeMap::new();
    let mut rules = Vec::new();
    let mut hooks = Vec::new();
    let mut seen_hooks = HashSet::new();

    let ignore_rules = cfg.ignore_for(host);
    let follow_gitignore = cfg.gitignore_for(host);

    for layer_rel in cfg.layers_for(host) {
        let layer = repo.join(&layer_rel);
        if !layer.is_dir() {
            continue;
        }
        if verbosity == Verbosity::Verbose {
            eprintln!("cinch: {host}: staging layer {layer_rel}");
        }
        let added = merge_optional_tree(
            repo,
            &layer.join(OVERLAY_DIR),
            &files_dir,
            &mut file_entries,
            ignore_rules,
            follow_gitignore,
        )?;
        let layer_overlay = reconcile_overlay_diverted(&added, &file_entries, &mut diverted)?;
        load_optional_diverted(
            &layer.join(DIVERTED_FILE),
            &files_dir,
            &mut file_entries,
            &layer_overlay,
            &mut diverted,
        )?;
        merge_optional_tree(
            repo,
            &layer.join(TOOLBOX_DIR),
            &toolbox_dir,
            &mut tool_entries,
            ignore_rules,
            follow_gitignore,
        )?;
        merge_optional_tree(
            repo,
            &layer.join(DEPENDS_DIR),
            &depends_dir,
            &mut depends_entries,
            ignore_rules,
            follow_gitignore,
        )?;
        if include_blobs {
            load_optional_blobs(repo, &layer.join(BLOBS_FILE), &mut blobs)?;
        }
        load_optional_perms(&layer.join(PERMS_FILE), &mut rules)?;
        load_optional_hooks(&layer.join(HOOKS_FILE), &mut hooks, &mut seen_hooks)?;
    }

    normalize_tree(&toolbox_dir, &tool_entries)?;
    normalize_tree(&depends_dir, &depends_entries)?;
    let (owners, dirs) = apply_perms(&files_dir, &file_entries, &rules)?;
    let blob_owners = stage_blobs(
        host,
        stage_dir,
        &blobs,
        &file_entries,
        &diverted,
        &rules,
        verbosity == Verbosity::Quiet,
    )?;
    let manifest: Vec<String> = file_entries
        .iter()
        .filter(|(_, kind)| !matches!(kind, EntryKind::Dir))
        .map(|(rel, _)| rel.clone())
        .collect();
    let diverted_lines: Vec<String> = diverted.into_iter().collect();

    write_lines(&stage_dir.join(MANIFEST_FILE), &manifest, PRIVATE_FILE_MODE)?;
    write_lines(
        &stage_dir.join(DIVERTED_FILE),
        &diverted_lines,
        PRIVATE_FILE_MODE,
    )?;
    write_lines(&stage_dir.join("hooks"), &hooks, PRIVATE_FILE_MODE)?;
    write_lines(&stage_dir.join("owners"), &owners, PRIVATE_FILE_MODE)?;
    write_lines(
        &stage_dir.join(BLOB_OWNERS_FILE),
        &blob_owners,
        PRIVATE_FILE_MODE,
    )?;
    write_lines(&stage_dir.join("dirs"), &dirs, PRIVATE_FILE_MODE)?;
    write_env_file(&stage_dir.join("env"), &cfg.env)?;
    write_meta_file(&stage_dir.join("meta"), host, root, cfg.keep_runs)?;
    write_bytes(
        &stage_dir.join(HOST_SCRIPT_NAME),
        HOST_SCRIPT.as_bytes(),
        HOST_SCRIPT_MODE,
    )?;
    set_mode(stage_dir, STAGE_DIR_MODE)
}

fn prepare_private_dir(dir: &Path) -> Result<(), String> {
    if let Some(parent) = dir.parent() {
        if !parent.as_os_str().is_empty() {
            fs::create_dir_all(parent)
                .map_err(|e| format!("cannot create {}: {e}", parent.display()))?;
        }
    }
    if let Ok(meta) = fs::symlink_metadata(dir) {
        if !meta.file_type().is_dir() {
            return Err(format!(
                "refusing to overwrite '{}': not a directory",
                dir.display()
            ));
        }
        if dir.join(STAGE_MARKER).is_file() {
            remove_tree_force(dir)?;
        } else {
            let mut entries =
                fs::read_dir(dir).map_err(|e| format!("cannot read {}: {e}", dir.display()))?;
            if entries.next().is_some() {
                return Err(format!(
                    "refusing to overwrite '{}': directory is not empty and not a cinch stage",
                    dir.display()
                ));
            }
            fs::remove_dir(dir).map_err(|e| format!("cannot replace {}: {e}", dir.display()))?;
        }
    }
    create_dir_mode(dir, STAGE_DIR_MODE)?;
    write_bytes(&dir.join(STAGE_MARKER), b"cinch-stage\n", PRIVATE_FILE_MODE)
}

fn remove_tree_force(dir: &Path) -> Result<(), String> {
    make_dirs_writable(dir);
    fs::remove_dir_all(dir).map_err(|e| format!("cannot remove {}: {e}", dir.display()))
}

fn make_dirs_writable(path: &Path) {
    let Ok(meta) = fs::symlink_metadata(path) else {
        return;
    };
    if !meta.file_type().is_dir() {
        return;
    }
    let _ = fs::set_permissions(path, Permissions::from_mode(STAGE_DIR_MODE));
    let Ok(entries) = fs::read_dir(path) else {
        return;
    };
    for entry in entries.flatten() {
        make_dirs_writable(&entry.path());
    }
}

fn create_dir_mode(dir: &Path, mode: u32) -> Result<(), String> {
    DirBuilder::new()
        .mode(mode)
        .create(dir)
        .map_err(|e| format!("cannot create {}: {e}", dir.display()))?;
    set_mode(dir, mode)
}

fn set_mode(path: &Path, mode: u32) -> Result<(), String> {
    fs::set_permissions(path, Permissions::from_mode(mode))
        .map_err(|e| format!("cannot chmod {}: {e}", path.display()))
}

struct TreeWalk<'a> {
    entries: &'a mut BTreeMap<String, EntryKind>,
    added: Vec<String>,
    matcher: IgnoreMatcher,
}

fn merge_optional_tree(
    repo: &Path,
    src: &Path,
    dst: &Path,
    entries: &mut BTreeMap<String, EntryKind>,
    ignore_rules: &[IgnoreRule],
    follow_gitignore: bool,
) -> Result<Vec<String>, String> {
    if !src.is_dir() {
        return Ok(Vec::new());
    }
    let repo_rel = repo_relative_path(repo, src);
    let matcher = IgnoreMatcher::for_tree(
        repo,
        repo_rel.as_deref(),
        follow_gitignore,
        ignore_rules.to_vec(),
    )?;
    let mut walk = TreeWalk {
        entries,
        added: Vec::new(),
        matcher,
    };
    merge_tree(src, dst, "", repo_rel.as_deref(), &mut walk)?;
    Ok(walk.added)
}

fn merge_tree(
    src: &Path,
    dst: &Path,
    prefix: &str,
    repo_prefix: Option<&str>,
    walk: &mut TreeWalk,
) -> Result<(), String> {
    let mut children: Vec<_> = fs::read_dir(src)
        .map_err(|e| format!("cannot read {}: {e}", src.display()))?
        .collect::<Result<Vec<_>, _>>()
        .map_err(|e| format!("cannot read {}: {e}", src.display()))?;
    children.sort_by_key(|e| e.file_name());

    for child in children {
        let name = child.file_name();
        let name_str = name
            .to_str()
            .ok_or_else(|| format!("non-utf8 path in {}", src.display()))?;
        let rel = join_rel(prefix, name_str);
        let repo_rel = repo_prefix.map(|rp| join_rel(rp, name_str));
        let src_path = child.path();
        let meta = fs::symlink_metadata(&src_path)
            .map_err(|e| format!("cannot stat {}: {e}", src_path.display()))?;
        if walk
            .matcher
            .is_ignored(repo_rel.as_deref(), &rel, meta.file_type().is_dir())
        {
            continue;
        }
        copy_entry(
            &src_path,
            &dst.join(&name),
            &rel,
            repo_rel.as_deref(),
            &meta,
            walk,
        )?;
    }
    Ok(())
}

fn join_rel(prefix: &str, name: &str) -> String {
    if prefix.is_empty() {
        name.to_string()
    } else {
        format!("{prefix}/{name}")
    }
}

fn copy_entry(
    src_path: &Path,
    dst_path: &Path,
    rel: &str,
    repo_rel: Option<&str>,
    meta: &fs::Metadata,
    walk: &mut TreeWalk,
) -> Result<(), String> {
    let ftype = meta.file_type();
    if ftype.is_dir() {
        ensure_dir_no_conflict(dst_path, rel)?;
        walk.entries.insert(rel.to_string(), EntryKind::Dir);
        walk.added.push(rel.to_string());
        let checkpoint = walk.matcher.checkpoint();
        if let Some(dir_rel) = repo_rel {
            walk.matcher.push_dir_gitignore(src_path, dir_rel)?;
        }
        let res = merge_tree(src_path, dst_path, rel, repo_rel, walk);
        walk.matcher.rewind(checkpoint);
        res
    } else if ftype.is_symlink() {
        remove_non_dir_or_conflict(dst_path, rel)?;
        let target = fs::read_link(src_path)
            .map_err(|e| format!("cannot readlink {}: {e}", src_path.display()))?;
        symlink(&target, dst_path)
            .map_err(|e| format!("cannot symlink {}: {e}", dst_path.display()))?;
        walk.entries.insert(rel.to_string(), EntryKind::Symlink);
        walk.added.push(rel.to_string());
        Ok(())
    } else if ftype.is_file() {
        remove_non_dir_or_conflict(dst_path, rel)?;
        copy_file_private(src_path, dst_path)?;
        let is_exec = (meta.mode() & 0o111) != 0;
        walk.entries
            .insert(rel.to_string(), EntryKind::File { is_exec });
        walk.added.push(rel.to_string());
        Ok(())
    } else {
        Err(format!("unsupported file type at {}", src_path.display()))
    }
}

fn reconcile_overlay_diverted(
    added: &[String],
    entries: &BTreeMap<String, EntryKind>,
    diverted: &mut BTreeSet<String>,
) -> Result<HashSet<String>, String> {
    let mut layer_overlay = HashSet::new();
    for rel in added {
        match entries.get(rel) {
            Some(EntryKind::Dir) => {
                if diverted.contains(rel) {
                    return Err(format!(
                        "layer conflict on '{rel}': directory conflicts with diverted path"
                    ));
                }
            }
            Some(EntryKind::File { .. } | EntryKind::Symlink) => {
                diverted.remove(rel);
                layer_overlay.insert(rel.clone());
            }
            None => {}
        }
    }
    Ok(layer_overlay)
}

fn load_optional_diverted(
    path: &Path,
    files_dir: &Path,
    entries: &mut BTreeMap<String, EntryKind>,
    layer_overlay: &HashSet<String>,
    diverted: &mut BTreeSet<String>,
) -> Result<(), String> {
    if !path.is_file() {
        return Ok(());
    }
    let text =
        fs::read_to_string(path).map_err(|e| format!("cannot read {}: {e}", path.display()))?;
    for (idx, raw) in text.lines().enumerate() {
        let line = raw.trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        validate_diverted_path(line, path, idx + 1)?;
        if layer_overlay.contains(line) {
            return Err(format!(
                "layer conflict on '{line}': path appears in both overlay and diverted"
            ));
        }
        match entries.get(line) {
            Some(EntryKind::Dir) => {
                return Err(format!(
                    "layer conflict on '{line}': diverted path is a directory in overlay"
                ));
            }
            Some(EntryKind::File { .. } | EntryKind::Symlink) => {
                let staged = files_dir.join(line);
                fs::remove_file(&staged)
                    .map_err(|e| format!("cannot remove {}: {e}", staged.display()))?;
                entries.remove(line);
                prune_empty_stage_dirs(files_dir, line, entries)?;
            }
            None => {}
        }
        diverted.insert(line.to_string());
    }
    Ok(())
}

fn validate_diverted_path(rel: &str, file: &Path, line_no: usize) -> Result<(), String> {
    if rel.starts_with('/')
        || rel.ends_with('/')
        || rel
            .split('/')
            .any(|seg| seg.is_empty() || seg == "." || seg == "..")
    {
        return Err(format!(
            "{}:{}: invalid diverted path '{}'",
            file.display(),
            line_no,
            rel
        ));
    }
    Ok(())
}

fn prune_empty_stage_dirs(
    files_dir: &Path,
    removed_rel: &str,
    entries: &mut BTreeMap<String, EntryKind>,
) -> Result<(), String> {
    let mut cur = Path::new(removed_rel).parent();
    while let Some(parent) = cur {
        let Some(rel) = parent.to_str() else {
            break;
        };
        if rel.is_empty() {
            break;
        }
        let dir_path = files_dir.join(rel);
        let is_empty = fs::read_dir(&dir_path)
            .map_err(|e| format!("cannot read {}: {e}", dir_path.display()))?
            .next()
            .is_none();
        if !is_empty {
            break;
        }
        fs::remove_dir(&dir_path)
            .map_err(|e| format!("cannot remove {}: {e}", dir_path.display()))?;
        entries.remove(rel);
        cur = parent.parent();
    }
    Ok(())
}

fn ensure_dir_no_conflict(dst_path: &Path, rel: &str) -> Result<(), String> {
    if let Ok(existing) = fs::symlink_metadata(dst_path) {
        if !existing.file_type().is_dir() {
            return Err(format!(
                "layer conflict on '{rel}': directory replaces file"
            ));
        }
        return Ok(());
    }
    create_dir_mode(dst_path, STAGE_DIR_MODE)
}

fn remove_non_dir_or_conflict(dst_path: &Path, rel: &str) -> Result<(), String> {
    if let Ok(existing) = fs::symlink_metadata(dst_path) {
        if existing.file_type().is_dir() {
            return Err(format!(
                "layer conflict on '{rel}': file replaces directory"
            ));
        }
        fs::remove_file(dst_path)
            .map_err(|e| format!("cannot replace {}: {e}", dst_path.display()))?;
    }
    Ok(())
}

fn copy_file_private(src: &Path, dst: &Path) -> Result<(), String> {
    let mut reader =
        fs::File::open(src).map_err(|e| format!("cannot open {}: {e}", src.display()))?;
    let mut writer = OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(PRIVATE_FILE_MODE)
        .open(dst)
        .map_err(|e| format!("cannot create {}: {e}", dst.display()))?;
    io::copy(&mut reader, &mut writer)
        .map_err(|e| format!("cannot copy {} to {}: {e}", src.display(), dst.display()))?;
    Ok(())
}

fn load_optional_perms(path: &Path, rules: &mut Vec<PermRule>) -> Result<(), String> {
    if path.is_file() {
        rules.extend(parse_perms_file(path)?);
    }
    Ok(())
}

fn load_optional_blobs(
    repo: &Path,
    path: &Path,
    blobs: &mut BTreeMap<String, PathBuf>,
) -> Result<(), String> {
    if !path.is_file() {
        return Ok(());
    }
    let text =
        fs::read_to_string(path).map_err(|e| format!("cannot read {}: {e}", path.display()))?;
    for (idx, raw) in text.lines().enumerate() {
        let line = raw.trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        let parts: Vec<&str> = line.split_whitespace().collect();
        if parts.len() != 2 {
            return Err(format!(
                "{}:{}: expected '<source> <dest>'",
                path.display(),
                idx + 1
            ));
        }
        let src = resolve_blob_source(repo, parts[0], path, idx + 1)?;
        let dest = resolve_blob_dest(parts[1], &src, path, idx + 1)?;
        blobs.insert(dest, src);
    }
    Ok(())
}

fn resolve_blob_source(
    repo: &Path,
    raw: &str,
    file: &Path,
    line_no: usize,
) -> Result<PathBuf, String> {
    let expanded = if let Some(rest) = raw.strip_prefix("~/") {
        let home = env::var("HOME").map_err(|_| "HOME is not set".to_string())?;
        PathBuf::from(home).join(rest)
    } else {
        let p = PathBuf::from(raw);
        if p.is_absolute() {
            p
        } else {
            repo.join(p)
        }
    };
    let canonical = fs::canonicalize(&expanded).map_err(|e| {
        format!(
            "{}:{}: blob source '{}' not found: {e}",
            file.display(),
            line_no,
            expanded.display()
        )
    })?;
    let meta = fs::metadata(&canonical)
        .map_err(|e| format!("cannot stat {}: {e}", canonical.display()))?;
    if !meta.file_type().is_file() {
        return Err(format!(
            "{}:{}: blob source '{}' is not a regular file",
            file.display(),
            line_no,
            canonical.display()
        ));
    }
    Ok(canonical)
}

fn resolve_blob_dest(raw: &str, src: &Path, file: &Path, line_no: usize) -> Result<String, String> {
    let dest = if let Some(dir) = raw.strip_suffix('/') {
        let name = src
            .file_name()
            .and_then(|n| n.to_str())
            .ok_or_else(|| format!("non-utf8 blob filename: {}", src.display()))?;
        if dir.is_empty() {
            name.to_string()
        } else {
            format!("{dir}/{name}")
        }
    } else {
        raw.to_string()
    };
    if dest.starts_with('/')
        || dest.ends_with('/')
        || dest
            .split('/')
            .any(|seg| seg.is_empty() || seg == "." || seg == "..")
    {
        return Err(format!(
            "{}:{}: invalid blob dest '{}'",
            file.display(),
            line_no,
            raw
        ));
    }
    Ok(dest)
}

/// format a byte count as a compact lowercase human-readable size.
pub fn format_size(bytes: u64) -> String {
    if bytes >= GIB {
        format!("{:.1} gib", bytes as f64 / GIB as f64)
    } else if bytes >= MIB {
        format!("{:.1} mib", bytes as f64 / MIB as f64)
    } else if bytes >= KIB {
        format!("{:.1} kib", bytes as f64 / KIB as f64)
    } else {
        format!("{bytes} b")
    }
}

fn stage_blobs(
    host: &str,
    stage_dir: &Path,
    blobs: &BTreeMap<String, PathBuf>,
    file_entries: &BTreeMap<String, EntryKind>,
    diverted: &BTreeSet<String>,
    rules: &[PermRule],
    quiet: bool,
) -> Result<Vec<String>, String> {
    if blobs.is_empty() {
        return Ok(Vec::new());
    }
    eprintln!("cinch: {host}: staging blobs");
    let blobs_dir = stage_dir.join(BLOBS_DIR);
    create_dir_mode(&blobs_dir, DEFAULT_DIR_MODE)?;
    let mut blob_owners = Vec::new();
    for (rel, src) in blobs {
        if file_entries.contains_key(rel) || diverted.contains(rel) {
            return Err(format!(
                "layer conflict on '{rel}': blob conflicts with overlay or diverted path"
            ));
        }
        let meta = fs::metadata(src).map_err(|e| format!("cannot stat {}: {e}", src.display()))?;
        if !quiet {
            eprintln!(
                "cinch: {host}: staging blob {rel} ({})",
                format_size(meta.len())
            );
        }
        let dst = blobs_dir.join(rel);
        if let Some(parent) = dst.parent() {
            fs::create_dir_all(parent)
                .map_err(|e| format!("cannot create {}: {e}", parent.display()))?;
        }
        copy_file_private(src, &dst)?;
        let is_exec = (meta.mode() & 0o111) != 0;
        let resolved = resolve_perm(rel, is_exec, rules);
        if resolved.owner != DEFAULT_OWNER || resolved.group != DEFAULT_GROUP {
            blob_owners.push(format!("{} {} {}", resolved.owner, resolved.group, rel));
        }
        set_mode(&dst, resolved.mode)?;
    }
    Ok(blob_owners)
}

fn load_optional_hooks(
    path: &Path,
    hooks: &mut Vec<String>,
    seen: &mut HashSet<String>,
) -> Result<(), String> {
    if !path.is_file() {
        return Ok(());
    }
    let text =
        fs::read_to_string(path).map_err(|e| format!("cannot read {}: {e}", path.display()))?;
    for (idx, raw) in text.lines().enumerate() {
        let line = raw.trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        let has_cmd = line
            .split_once(char::is_whitespace)
            .is_some_and(|(pat, cmd)| !pat.is_empty() && !cmd.trim().is_empty());
        if !has_cmd {
            return Err(format!(
                "{}:{}: expected 'pattern command...'",
                path.display(),
                idx + 1
            ));
        }
        if seen.insert(line.to_string()) {
            hooks.push(line.to_string());
        }
    }
    Ok(())
}

fn normalize_tree(dir: &Path, entries: &BTreeMap<String, EntryKind>) -> Result<(), String> {
    for rel in deepest_first(entries) {
        let mode = match entries[rel] {
            EntryKind::Dir => DEFAULT_DIR_MODE,
            EntryKind::File { is_exec } => apply_exec_follows_read(DEFAULT_FILE_MODE, is_exec),
            EntryKind::Symlink => continue,
        };
        set_mode(&dir.join(rel), mode)?;
    }
    Ok(())
}

fn apply_perms(
    files_dir: &Path,
    entries: &BTreeMap<String, EntryKind>,
    rules: &[PermRule],
) -> Result<(Vec<String>, Vec<String>), String> {
    let mut owners = Vec::new();
    let mut dirs = Vec::new();
    let mut modes = BTreeMap::new();

    for (rel, &kind) in entries {
        let is_dir_or_exec = matches!(kind, EntryKind::Dir | EntryKind::File { is_exec: true });
        let resolved = resolve_perm(rel, is_dir_or_exec, rules);
        if resolved.owner != DEFAULT_OWNER || resolved.group != DEFAULT_GROUP {
            owners.push(format!("{} {} {}", resolved.owner, resolved.group, rel));
        }
        if matches!(kind, EntryKind::Dir) && resolved.covered {
            dirs.push(rel.clone());
        }
        if !matches!(kind, EntryKind::Symlink) {
            modes.insert(rel.as_str(), resolved.mode);
        }
    }

    for rel in deepest_first(entries) {
        if let Some(&mode) = modes.get(rel) {
            set_mode(&files_dir.join(rel), mode)?;
        }
    }
    Ok((owners, dirs))
}

fn deepest_first(entries: &BTreeMap<String, EntryKind>) -> Vec<&str> {
    let mut keys: Vec<&str> = entries.keys().map(String::as_str).collect();
    keys.sort_by(|a, b| {
        let da = a.matches('/').count();
        let db = b.matches('/').count();
        db.cmp(&da).then_with(|| b.cmp(a))
    });
    keys
}

fn write_env_file(path: &Path, allowlist: &[String]) -> Result<(), String> {
    let mut out = String::new();
    for name in allowlist {
        if RESERVED_ENV.contains(&name.as_str()) {
            continue;
        }
        if let Ok(val) = env::var(name) {
            out.push_str(&format!("{name}={}\nexport {name}\n", shell_quote(&val)));
        }
    }
    write_bytes(path, out.as_bytes(), PRIVATE_FILE_MODE)
}

fn write_meta_file(path: &Path, host: &str, root: &str, keep_runs: usize) -> Result<(), String> {
    let out = format!(
        "HOST={}\nROOT={}\nKEEP_RUNS={}\n",
        shell_quote(host),
        shell_quote(root),
        shell_quote(&keep_runs.to_string())
    );
    write_bytes(path, out.as_bytes(), PRIVATE_FILE_MODE)
}

fn write_lines(path: &Path, lines: &[String], mode: u32) -> Result<(), String> {
    let mut buf = String::new();
    for line in lines {
        buf.push_str(line);
        buf.push('\n');
    }
    write_bytes(path, buf.as_bytes(), mode)
}

fn write_bytes(path: &Path, data: &[u8], mode: u32) -> Result<(), String> {
    let mut file = OpenOptions::new()
        .write(true)
        .create(true)
        .truncate(true)
        .mode(mode)
        .open(path)
        .map_err(|e| format!("cannot write {}: {e}", path.display()))?;
    file.write_all(data)
        .map_err(|e| format!("cannot write {}: {e}", path.display()))?;
    set_mode(path, mode)
}
