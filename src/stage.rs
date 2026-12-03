//! stage construction: layer merging, mode normalization, perms, and metadata.

use std::collections::{BTreeMap, HashSet};
use std::env;
use std::fs::{self, DirBuilder, OpenOptions, Permissions};
use std::io::{self, Write};
use std::os::unix::fs::{symlink, DirBuilderExt, MetadataExt, OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};

use crate::config::Config;
use crate::perms::{
    apply_exec_follows_read, parse_perms_file, resolve_perm, PermRule, DEFAULT_DIR_MODE,
    DEFAULT_FILE_MODE, DEFAULT_GROUP, DEFAULT_OWNER,
};
use crate::transport::shell_quote;

const STAGE_DIR_MODE: u32 = 0o700;
const PRIVATE_FILE_MODE: u32 = 0o600;
const HOST_SCRIPT_MODE: u32 = 0o755;
const STAGE_MARKER: &str = ".cinch-stage";
const OVERLAY_DIR: &str = "overlay";
const TOOLBOX_DIR: &str = "toolbox";
const DEPENDS_DIR: &str = "depends";
const PERMS_FILE: &str = "perms";
const HOOKS_FILE: &str = "hooks";
const HOST_SCRIPT_NAME: &str = "cinch-host";
const HOST_SCRIPT: &str = include_str!("cinch-host");
const RESERVED_ENV: &[&str] = &[
    "CINCH_DRYRUN",
    "CINCH_BATCH",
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
    let mut rules = Vec::new();
    let mut hooks = Vec::new();
    let mut seen_hooks = HashSet::new();

    for layer_rel in cfg.layers_for(host) {
        let layer = repo.join(&layer_rel);
        if !layer.is_dir() {
            continue;
        }
        merge_optional_tree(&layer.join(OVERLAY_DIR), &files_dir, &mut file_entries)?;
        merge_optional_tree(&layer.join(TOOLBOX_DIR), &toolbox_dir, &mut tool_entries)?;
        merge_optional_tree(&layer.join(DEPENDS_DIR), &depends_dir, &mut depends_entries)?;
        load_optional_perms(&layer.join(PERMS_FILE), &mut rules)?;
        load_optional_hooks(&layer.join(HOOKS_FILE), &mut hooks, &mut seen_hooks)?;
    }

    normalize_tree(&toolbox_dir, &tool_entries)?;
    normalize_tree(&depends_dir, &depends_entries)?;
    let (owners, dirs) = apply_perms(&files_dir, &file_entries, &rules)?;

    write_lines(&stage_dir.join("hooks"), &hooks, PRIVATE_FILE_MODE)?;
    write_lines(&stage_dir.join("owners"), &owners, PRIVATE_FILE_MODE)?;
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

fn merge_optional_tree(
    src: &Path,
    dst: &Path,
    entries: &mut BTreeMap<String, EntryKind>,
) -> Result<(), String> {
    if src.is_dir() {
        merge_tree(src, dst, "", entries)?;
    }
    Ok(())
}

fn merge_tree(
    src: &Path,
    dst: &Path,
    prefix: &str,
    entries: &mut BTreeMap<String, EntryKind>,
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
        let rel = if prefix.is_empty() {
            name_str.to_string()
        } else {
            format!("{prefix}/{name_str}")
        };
        copy_entry(&child.path(), &dst.join(&name), &rel, entries)?;
    }
    Ok(())
}

fn copy_entry(
    src_path: &Path,
    dst_path: &Path,
    rel: &str,
    entries: &mut BTreeMap<String, EntryKind>,
) -> Result<(), String> {
    let meta = fs::symlink_metadata(src_path)
        .map_err(|e| format!("cannot stat {}: {e}", src_path.display()))?;
    let ftype = meta.file_type();

    if ftype.is_dir() {
        ensure_dir_no_conflict(dst_path, rel)?;
        entries.insert(rel.to_string(), EntryKind::Dir);
        merge_tree(src_path, dst_path, rel, entries)
    } else if ftype.is_symlink() {
        remove_non_dir_or_conflict(dst_path, rel)?;
        let target = fs::read_link(src_path)
            .map_err(|e| format!("cannot readlink {}: {e}", src_path.display()))?;
        symlink(&target, dst_path)
            .map_err(|e| format!("cannot symlink {}: {e}", dst_path.display()))?;
        entries.insert(rel.to_string(), EntryKind::Symlink);
        Ok(())
    } else if ftype.is_file() {
        remove_non_dir_or_conflict(dst_path, rel)?;
        copy_file_private(src_path, dst_path)?;
        let is_exec = (meta.mode() & 0o111) != 0;
        entries.insert(rel.to_string(), EntryKind::File { is_exec });
        Ok(())
    } else {
        Err(format!("unsupported file type at {}", src_path.display()))
    }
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
