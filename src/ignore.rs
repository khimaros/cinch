//! gitignore-style path ignore rule parsing and matching.

use std::fs;
use std::path::{Component, Path};

use crate::glob::match_component;

pub const GITIGNORE_FILE: &str = ".gitignore";
const DOUBLE_STAR: &str = "**";

#[derive(Clone, Debug)]
pub struct IgnoreRule {
    base_rel: String,
    segments: Vec<String>,
    anchored: bool,
    dir_only: bool,
    negated: bool,
}

impl IgnoreRule {
    /// return true when this rule matches a relative slash-separated path.
    pub fn matches(&self, rel: &str, is_dir: bool) -> bool {
        if self.dir_only && !is_dir {
            return false;
        }
        let sub = if self.base_rel.is_empty() {
            rel
        } else {
            let Some(rest) = rel.strip_prefix(&self.base_rel) else {
                return false;
            };
            let Some(rest) = rest.strip_prefix('/') else {
                return false;
            };
            rest
        };
        let path_segs: Vec<&str> = sub.split('/').collect();
        if !self.anchored {
            let pat = &self.segments[0];
            if pat == DOUBLE_STAR {
                return true;
            }
            return path_segs
                .last()
                .is_some_and(|name| match_component(pat, name));
        }
        match_segments(&self.segments, &path_segs)
    }
}

/// active ignore state combining optional `.gitignore` stack and `cinch.toml` ignore rules.
pub struct IgnoreMatcher {
    gitignore_enabled: bool,
    gitignore_rules: Vec<IgnoreRule>,
    config_rules: Vec<IgnoreRule>,
}

impl IgnoreMatcher {
    /// build a matcher for a layer tree, loading ancestor `.gitignore` files when enabled.
    pub fn for_tree(
        repo: &Path,
        tree_repo_rel: Option<&str>,
        gitignore_enabled: bool,
        config_rules: Vec<IgnoreRule>,
    ) -> Result<Self, String> {
        let mut matcher = Self {
            gitignore_enabled,
            gitignore_rules: Vec::new(),
            config_rules,
        };
        if gitignore_enabled {
            if let Some(rel) = tree_repo_rel {
                matcher.load_ancestor_gitignores(repo, rel)?;
            }
        }
        Ok(matcher)
    }

    /// return current `.gitignore` rule count so callers can unwind after leaving a subdir.
    pub fn checkpoint(&self) -> usize {
        self.gitignore_rules.len()
    }

    /// restore `.gitignore` rule stack to a previous checkpoint.
    pub fn rewind(&mut self, len: usize) {
        self.gitignore_rules.truncate(len);
    }

    /// load an optional `.gitignore` inside `dir` anchored at `base_rel`.
    pub fn push_dir_gitignore(&mut self, dir: &Path, base_rel: &str) -> Result<(), String> {
        if !self.gitignore_enabled {
            return Ok(());
        }
        let path = dir.join(GITIGNORE_FILE);
        if !path.is_file() {
            return Ok(());
        }
        let text = fs::read_to_string(&path)
            .map_err(|e| format!("cannot read {}: {e}", path.display()))?;
        for line in text.lines() {
            if let Some(rule) = parse_gitignore_line(line, base_rel) {
                self.gitignore_rules.push(rule);
            }
        }
        Ok(())
    }

    /// evaluate gitignore rules then config rules; last match determines whether entry is ignored.
    pub fn is_ignored(&self, repo_rel: Option<&str>, tree_rel: &str, is_dir: bool) -> bool {
        let mut ignored = false;
        if let Some(r_rel) = repo_rel {
            for rule in &self.gitignore_rules {
                if rule.matches(r_rel, is_dir) {
                    ignored = !rule.negated;
                }
            }
        }
        for rule in &self.config_rules {
            if rule.matches(tree_rel, is_dir) {
                ignored = !rule.negated;
            }
        }
        ignored
    }

    fn load_ancestor_gitignores(&mut self, repo: &Path, tree_repo_rel: &str) -> Result<(), String> {
        self.push_dir_gitignore(repo, "")?;
        let mut cur_path = repo.to_path_buf();
        let mut cur_rel = String::new();
        for seg in tree_repo_rel.split('/').filter(|s| !s.is_empty()) {
            cur_path.push(seg);
            if !cur_rel.is_empty() {
                cur_rel.push('/');
            }
            cur_rel.push_str(seg);
            self.push_dir_gitignore(&cur_path, &cur_rel)?;
        }
        Ok(())
    }
}

/// validate and parse a `cinch.toml` ignore pattern anchored to a layer tree root.
pub fn parse_config_rule(raw: &str) -> Result<IgnoreRule, String> {
    if raw.trim().is_empty() || raw.starts_with('#') {
        return Err(format!("invalid ignore pattern '{raw}'"));
    }
    let (negated, rest) = match raw.strip_prefix('!') {
        Some(r) => (true, r),
        None => (false, raw),
    };
    let (dir_only, rest) = match rest.strip_suffix('/') {
        Some(r) => (true, r),
        None => (false, rest),
    };
    let (explicit_anchor, rest) = match rest.strip_prefix('/') {
        Some(r) => (true, r),
        None => (false, rest),
    };
    if rest.is_empty() {
        return Err(format!("invalid ignore pattern '{raw}'"));
    }
    let mut segments = Vec::new();
    for seg in rest.split('/') {
        if seg.is_empty() || seg == "." || seg == ".." {
            return Err(format!("invalid ignore pattern '{raw}'"));
        }
        push_collapsed_segment(&mut segments, seg.to_string());
    }
    let anchored = explicit_anchor || segments.len() > 1;
    Ok(IgnoreRule {
        base_rel: String::new(),
        segments,
        anchored,
        dir_only,
        negated,
    })
}

/// parse a single line from a `.gitignore` file, returning `None` for blanks and comments.
pub fn parse_gitignore_line(raw: &str, base_rel: &str) -> Option<IgnoreRule> {
    let line = strip_trailing_unescaped_spaces(raw.strip_suffix('\r').unwrap_or(raw));
    if line.is_empty() || line.starts_with('#') {
        return None;
    }
    let (negated, rest) = if line.starts_with("\\#") || line.starts_with("\\!") {
        (false, &line[1..])
    } else if let Some(r) = line.strip_prefix('!') {
        (true, r)
    } else {
        (false, line.as_str())
    };
    let (dir_only, rest) = match rest.strip_suffix('/') {
        Some(r) => (true, r),
        None => (false, rest),
    };
    let (explicit_anchor, rest) = match rest.strip_prefix('/') {
        Some(r) => (true, r),
        None => (false, rest),
    };
    if rest.is_empty() {
        return None;
    }
    let mut segments = Vec::new();
    for seg in rest.split('/') {
        if seg.is_empty() {
            return None;
        }
        push_collapsed_segment(&mut segments, unescape_spaces(seg));
    }
    let anchored = explicit_anchor || segments.len() > 1;
    Some(IgnoreRule {
        base_rel: base_rel.to_string(),
        segments,
        anchored,
        dir_only,
        negated,
    })
}

/// return slash-separated relative path from `repo` to `target`, or `None` if outside `repo`.
pub fn repo_relative_path(repo: &Path, target: &Path) -> Option<String> {
    let rel = target.strip_prefix(repo).ok()?;
    let mut parts = Vec::new();
    for comp in rel.components() {
        match comp {
            Component::CurDir => {}
            Component::Normal(os) => parts.push(os.to_str()?),
            _ => return None,
        }
    }
    Some(parts.join("/"))
}

fn push_collapsed_segment(segments: &mut Vec<String>, seg: String) {
    if seg == DOUBLE_STAR && segments.last().is_some_and(|prev| prev == DOUBLE_STAR) {
        return;
    }
    segments.push(seg);
}

fn strip_trailing_unescaped_spaces(s: &str) -> String {
    let bytes = s.as_bytes();
    let mut end = bytes.len();
    while end > 0 && bytes[end - 1] == b' ' {
        let mut slashes = 0usize;
        let mut idx = end - 1;
        while idx > 0 && bytes[idx - 1] == b'\\' {
            slashes += 1;
            idx -= 1;
        }
        if slashes % 2 == 1 {
            break;
        }
        end -= 1;
    }
    s[..end].to_string()
}

fn unescape_spaces(s: &str) -> String {
    s.replace("\\ ", " ")
}

fn match_segments(pat: &[String], path: &[&str]) -> bool {
    let Some((first, rest)) = pat.split_first() else {
        return path.is_empty();
    };
    if first == DOUBLE_STAR {
        if rest.is_empty() {
            return !path.is_empty();
        }
        return (0..=path.len()).any(|i| match_segments(rest, &path[i..]));
    }
    let Some((seg, path_rest)) = path.split_first() else {
        return false;
    };
    match_component(first, seg) && match_segments(rest, path_rest)
}
