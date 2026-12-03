//! per-layer perms rule parser and path permission resolver.

use std::fs;
use std::path::Path;

use crate::glob::rule_matches;

pub const DEFAULT_FILE_MODE: u32 = 0o644;
pub const DEFAULT_DIR_MODE: u32 = 0o755;
pub const DEFAULT_OWNER: &str = "root";
pub const DEFAULT_GROUP: &str = "root";
pub const LOGIN_GROUP_TOKEN: &str = "-";
const KEEP_TOKEN: &str = "-";
const HOME_PREFIX: &str = "home";
const MAX_MODE: u32 = 0o7777;

pub struct PermRule {
    pub parts: Vec<String>,
    pub owner: Option<String>,
    pub group: Option<String>,
    pub mode: Option<u32>,
}

pub struct ResolvedPerm {
    pub owner: String,
    pub group: String,
    pub mode: u32,
    pub covered: bool,
}

/// parse a layer perms file into ordered rules.
pub fn parse_perms_file(path: &Path) -> Result<Vec<PermRule>, String> {
    let text =
        fs::read_to_string(path).map_err(|e| format!("cannot read {}: {e}", path.display()))?;
    let mut rules = Vec::new();
    for (idx, raw_line) in text.lines().enumerate() {
        let line = raw_line.trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        rules.push(parse_rule_line(line, path, idx + 1)?);
    }
    Ok(rules)
}

fn parse_rule_line(line: &str, path: &Path, lineno: usize) -> Result<PermRule, String> {
    let fields: Vec<&str> = line.split_whitespace().collect();
    if fields.len() != 4 {
        return Err(format!(
            "{}:{lineno}: expected 'path owner group mode'",
            path.display()
        ));
    }
    let parts = parse_rule_parts(fields[0], path, lineno)?;
    let owner = parse_opt_name(fields[1]);
    let group = parse_opt_name(fields[2]);
    let mode = parse_opt_mode(fields[3], path, lineno)?;
    Ok(PermRule {
        parts,
        owner,
        group,
        mode,
    })
}

fn parse_rule_parts(raw: &str, path: &Path, lineno: usize) -> Result<Vec<String>, String> {
    let trimmed = raw.trim_matches('/');
    if trimmed.is_empty() {
        return Err(format!("{}:{lineno}: empty perms path", path.display()));
    }
    let mut parts = Vec::new();
    for seg in trimmed.split('/') {
        if seg.is_empty() || seg == "." || seg == ".." {
            return Err(format!(
                "{}:{lineno}: invalid perms path '{raw}'",
                path.display()
            ));
        }
        parts.push(seg.to_string());
    }
    Ok(parts)
}

fn parse_opt_name(tok: &str) -> Option<String> {
    if tok == KEEP_TOKEN {
        None
    } else {
        Some(tok.to_string())
    }
}

fn parse_opt_mode(tok: &str, path: &Path, lineno: usize) -> Result<Option<u32>, String> {
    if tok == KEEP_TOKEN {
        return Ok(None);
    }
    let val = u32::from_str_radix(tok, 8)
        .map_err(|_| format!("{}:{lineno}: invalid octal mode '{tok}'", path.display()))?;
    if val > MAX_MODE {
        return Err(format!(
            "{}:{lineno}: mode '{tok}' out of range",
            path.display()
        ));
    }
    Ok(Some(val))
}

/// derive final mode where execute follows read for directories and scripts.
pub fn apply_exec_follows_read(mode: u32, is_dir_or_exec: bool) -> u32 {
    if is_dir_or_exec {
        mode | ((mode & 0o444) >> 2)
    } else {
        mode
    }
}

/// resolve final owner, group, mode, and rule coverage for a staged path.
pub fn resolve_perm(rel: &str, is_dir_or_exec: bool, rules: &[PermRule]) -> ResolvedPerm {
    let parts: Vec<&str> = rel.split('/').collect();
    let (mut owner, mut group) = default_owner_group(&parts);
    let mut base_mode = DEFAULT_FILE_MODE;
    let mut covered = false;

    for rule in rules {
        if rule_matches(&rule.parts, &parts) {
            covered = true;
            if let Some(ref o) = rule.owner {
                owner = o.clone();
            }
            if let Some(ref g) = rule.group {
                group = g.clone();
            }
            if let Some(m) = rule.mode {
                base_mode = m;
            }
        }
    }

    ResolvedPerm {
        owner,
        group,
        mode: apply_exec_follows_read(base_mode, is_dir_or_exec),
        covered,
    }
}

fn default_owner_group(parts: &[&str]) -> (String, String) {
    if parts.len() >= 2 && parts[0] == HOME_PREFIX {
        (parts[1].to_string(), LOGIN_GROUP_TOKEN.to_string())
    } else {
        (DEFAULT_OWNER.to_string(), DEFAULT_GROUP.to_string())
    }
}
