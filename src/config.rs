//! TOML cinch.toml configuration loader and validator.

use std::collections::BTreeMap;
use std::fs;
use std::path::Path;

use serde::Deserialize;

use crate::ignore::{parse_config_rule, IgnoreRule};
use crate::transport::normalize_root;

const CONF_FILE: &str = "cinch.toml";
const DEFAULT_LAYERS: &[&str] = &["common", "hosts/{host}"];
const DEFAULT_ROOT: &str = "/";
const DEFAULT_STATE: &str = "var/lib/cinch";
const DEFAULT_KEEP_RUNS: usize = 10;
const HOST_PLACEHOLDER: &str = "{host}";

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Operation {
    Push,
    Run { tool: String, args: Vec<String> },
    Rollback { run: Option<String> },
    Runs,
}

pub struct Config {
    pub hosts: Vec<String>,
    pub default: Option<Vec<Operation>>,
    pub host_defaults: BTreeMap<String, Vec<Operation>>,
    pub layers: Vec<String>,
    pub host_layers: BTreeMap<String, Vec<String>>,
    pub env: Vec<String>,
    pub root: String,
    pub host_roots: BTreeMap<String, String>,
    pub state: String,
    pub host_states: BTreeMap<String, String>,
    pub keep_runs: usize,
    pub ignore: Vec<IgnoreRule>,
    pub host_ignores: BTreeMap<String, Vec<IgnoreRule>>,
    pub gitignore: bool,
    pub host_gitignores: BTreeMap<String, bool>,
    pub shell: Vec<String>,
    pub host_shells: BTreeMap<String, Vec<String>>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RawConfig {
    #[serde(default)]
    hosts: Vec<String>,
    default: Option<Vec<RawOperation>>,
    layers: Option<Vec<String>>,
    #[serde(default)]
    env: Vec<String>,
    root: Option<String>,
    state: Option<String>,
    keep_runs: Option<usize>,
    #[serde(default)]
    ignore: Vec<String>,
    #[serde(default)]
    gitignore: bool,
    shell: Option<RawOperation>,
    #[serde(default)]
    host: BTreeMap<String, RawHostConfig>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RawHostConfig {
    default: Option<Vec<RawOperation>>,
    layers: Option<Vec<String>>,
    root: Option<String>,
    state: Option<String>,
    ignore: Option<Vec<String>>,
    gitignore: Option<bool>,
    shell: Option<RawOperation>,
}

#[derive(Deserialize)]
#[serde(untagged)]
enum RawOperation {
    Command(String),
    Argv(Vec<String>),
}

impl Config {
    /// load and validate cinch.toml from the repository root.
    pub fn load(repo: &Path) -> Result<Self, String> {
        let path = repo.join(CONF_FILE);
        let text = fs::read_to_string(&path)
            .map_err(|e| format!("cannot read {}: {e}", path.display()))?;
        parse_config(&text, &path)
    }

    /// resolve ordered layer directories for a given host.
    pub fn layers_for(&self, host: &str) -> Vec<String> {
        let raw = self.host_layers.get(host).unwrap_or(&self.layers);
        raw.iter()
            .map(|entry| entry.replace(HOST_PLACEHOLDER, host))
            .collect()
    }

    /// resolve target root for a host, letting CLI --root override config.
    pub fn root_for(&self, host: &str, cli_root: Option<&str>) -> Result<String, String> {
        let raw = cli_root
            .or_else(|| self.host_roots.get(host).map(String::as_str))
            .unwrap_or(&self.root);
        normalize_root(raw)
    }

    /// resolve relative state directory for a host.
    pub fn state_for(&self, host: &str) -> &str {
        self.host_states
            .get(host)
            .map(String::as_str)
            .unwrap_or(&self.state)
    }

    /// resolve default operations for a host, falling back to global default.
    pub fn default_for(&self, host: &str) -> Option<&[Operation]> {
        self.host_defaults
            .get(host)
            .or(self.default.as_ref())
            .map(Vec::as_slice)
    }

    /// resolve configured ignore rules for a host.
    pub fn ignore_for(&self, host: &str) -> &[IgnoreRule] {
        self.host_ignores
            .get(host)
            .map(Vec::as_slice)
            .unwrap_or(&self.ignore)
    }

    /// resolve whether `.gitignore` following is enabled for a host.
    pub fn gitignore_for(&self, host: &str) -> bool {
        self.host_gitignores
            .get(host)
            .copied()
            .unwrap_or(self.gitignore)
    }

    /// resolve configured interactive shell command for a host (empty means login shell).
    pub fn shell_for(&self, host: &str) -> &[String] {
        self.host_shells
            .get(host)
            .map(Vec::as_slice)
            .unwrap_or(&self.shell)
    }
}

fn parse_config(text: &str, path: &Path) -> Result<Config, String> {
    let raw: RawConfig = toml::from_str(text).map_err(|e| format!("{}: {e}", path.display()))?;
    for host in &raw.hosts {
        validate_host(host).map_err(|e| format!("{}: {e}", path.display()))?;
    }
    for name in &raw.env {
        if !is_valid_env_name(name) {
            return Err(format!("{}: invalid env var name '{name}'", path.display()));
        }
    }
    let default = raw
        .default
        .map(|ops| parse_operations_list(ops, path))
        .transpose()?;
    let root = match raw.root {
        Some(r) => normalize_root(&r).map_err(|e| format!("{}: {e}", path.display()))?,
        None => DEFAULT_ROOT.to_string(),
    };
    let state = match raw.state {
        Some(s) => parse_state_path(&s, path)?,
        None => DEFAULT_STATE.to_string(),
    };
    let ignore = parse_ignore_list(&raw.ignore, path)?;
    let shell = raw.shell.map(parse_command_tokens).unwrap_or_default();
    let mut cfg = Config {
        hosts: raw.hosts,
        default,
        host_defaults: BTreeMap::new(),
        layers: raw
            .layers
            .unwrap_or_else(|| DEFAULT_LAYERS.iter().map(|s| (*s).to_string()).collect()),
        host_layers: BTreeMap::new(),
        env: raw.env,
        root,
        host_roots: BTreeMap::new(),
        state,
        host_states: BTreeMap::new(),
        keep_runs: raw.keep_runs.unwrap_or(DEFAULT_KEEP_RUNS),
        ignore,
        host_ignores: BTreeMap::new(),
        gitignore: raw.gitignore,
        host_gitignores: BTreeMap::new(),
        shell,
        host_shells: BTreeMap::new(),
    };
    for (host, hc) in raw.host {
        apply_host_config(&mut cfg, host, hc, path)?;
    }
    Ok(cfg)
}

fn apply_host_config(
    cfg: &mut Config,
    host: String,
    hc: RawHostConfig,
    path: &Path,
) -> Result<(), String> {
    validate_host(&host).map_err(|e| format!("{}: {e}", path.display()))?;
    if let Some(ops) = hc.default {
        cfg.host_defaults
            .insert(host.clone(), parse_operations_list(ops, path)?);
    }
    if let Some(layers) = hc.layers {
        cfg.host_layers.insert(host.clone(), layers);
    }
    if let Some(root) = hc.root {
        let norm = normalize_root(&root).map_err(|e| format!("{}: {e}", path.display()))?;
        cfg.host_roots.insert(host.clone(), norm);
    }
    if let Some(state) = hc.state {
        cfg.host_states
            .insert(host.clone(), parse_state_path(&state, path)?);
    }
    if let Some(ignore) = hc.ignore {
        cfg.host_ignores
            .insert(host.clone(), parse_ignore_list(&ignore, path)?);
    }
    if let Some(gitignore) = hc.gitignore {
        cfg.host_gitignores.insert(host.clone(), gitignore);
    }
    if let Some(shell) = hc.shell {
        cfg.host_shells.insert(host, parse_command_tokens(shell));
    }
    Ok(())
}

fn parse_command_tokens(raw: RawOperation) -> Vec<String> {
    match raw {
        RawOperation::Command(s) => s.split_whitespace().map(str::to_string).collect(),
        RawOperation::Argv(v) => v,
    }
}

fn parse_ignore_list(patterns: &[String], path: &Path) -> Result<Vec<IgnoreRule>, String> {
    patterns
        .iter()
        .map(|pat| parse_config_rule(pat).map_err(|e| format!("{}: {e}", path.display())))
        .collect()
}

fn parse_state_path(val: &str, path: &Path) -> Result<String, String> {
    let trimmed = val.trim_matches('/');
    if trimmed.is_empty()
        || trimmed
            .split('/')
            .any(|s| s.is_empty() || s == "." || s == "..")
    {
        return Err(format!("{}: invalid state path '{val}'", path.display()));
    }
    Ok(trimmed.to_string())
}

fn is_valid_env_name(name: &str) -> bool {
    let mut chars = name.chars();
    match chars.next() {
        Some(c) if c.is_ascii_alphabetic() || c == '_' => {}
        _ => return false,
    }
    chars.all(|c| c.is_ascii_alphanumeric() || c == '_')
}

/// reject host names that could escape paths or break shell quoting.
pub fn validate_host(host: &str) -> Result<(), String> {
    if host.is_empty()
        || host == "."
        || host == ".."
        || host.contains('/')
        || host.chars().any(|c| c.is_whitespace() || c.is_control())
    {
        return Err(format!("invalid host name '{host}'"));
    }
    Ok(())
}

/// reject tool names that could escape the toolbox directory.
pub fn validate_tool(tool: &str) -> Result<(), String> {
    if tool.is_empty() || tool == "." || tool == ".." || tool.contains('/') {
        return Err(format!("invalid tool name '{tool}'"));
    }
    Ok(())
}

fn parse_operations_list(
    raw_ops: Vec<RawOperation>,
    path: &Path,
) -> Result<Vec<Operation>, String> {
    if raw_ops.is_empty() {
        return Err(format!("{}: default cannot be empty", path.display()));
    }
    let mut ops = Vec::with_capacity(raw_ops.len());
    for raw in raw_ops {
        let tokens = parse_command_tokens(raw);
        ops.push(parse_operation(&tokens, path)?);
    }
    Ok(ops)
}

fn parse_operation(tokens: &[String], path: &Path) -> Result<Operation, String> {
    let Some((cmd, rest)) = tokens.split_first() else {
        return Err(format!("{}: empty default operation", path.display()));
    };
    match cmd.as_str() {
        "push" => {
            if !rest.is_empty() {
                return Err(format!("{}: push takes no arguments", path.display()));
            }
            Ok(Operation::Push)
        }
        "run" => {
            let Some((tool, args)) = rest.split_first() else {
                return Err(format!("{}: run requires a tool name", path.display()));
            };
            validate_tool(tool).map_err(|e| format!("{}: {e}", path.display()))?;
            Ok(Operation::Run {
                tool: tool.clone(),
                args: args.to_vec(),
            })
        }
        "rollback" => {
            if rest.len() > 1 {
                return Err(format!(
                    "{}: rollback takes at most one run id",
                    path.display()
                ));
            }
            if let Some(id) = rest.first() {
                if id.is_empty() {
                    return Err(format!(
                        "{}: rollback run id cannot be empty",
                        path.display()
                    ));
                }
            }
            Ok(Operation::Rollback {
                run: rest.first().cloned(),
            })
        }
        "runs" => {
            if !rest.is_empty() {
                return Err(format!("{}: runs takes no arguments", path.display()));
            }
            Ok(Operation::Runs)
        }
        _ => Err(format!(
            "{}: unknown default operation '{cmd}'",
            path.display()
        )),
    }
}
