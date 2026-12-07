//! local and remote (ssh + rsync) host transport.

use std::env;
use std::fs;
use std::io::{self, IsTerminal};
use std::os::unix::fs::MetadataExt;
use std::path::Path;
use std::process::Command;

const SSH_ENV: &str = "CINCH_SSH";
const DEFAULT_SSH: &str = "ssh";
const PROC_HOSTNAME: &str = "/proc/sys/kernel/hostname";
const PROC_SELF: &str = "/proc/self";
const HOST_SCRIPT_NAME: &str = "cinch-host";
pub const STAGE_SUBDIR: &str = "stage";
pub const PREVIEW_SUBDIR: &str = "preview";

/// single-quote a string for safe interpolation in POSIX sh commands.
pub fn shell_quote(s: &str) -> String {
    let mut out = String::with_capacity(s.len() + 2);
    out.push('\'');
    for ch in s.chars() {
        if ch == '\'' {
            out.push_str("'\\''");
        } else {
            out.push(ch);
        }
    }
    out.push('\'');
    out
}

/// normalize root by removing redundant trailing slashes while preserving `/`.
pub fn normalize_root(root: &str) -> Result<String, String> {
    if root.is_empty() {
        return Err("root directory cannot be empty".to_string());
    }
    let trimmed = root.trim_end_matches('/');
    if trimmed.is_empty() {
        Ok("/".to_string())
    } else {
        Ok(trimmed.to_string())
    }
}

/// compute host state directory and stage directory from root, state, and subdir.
pub fn remote_state_paths(root: &str, state: &str, subdir: &str) -> (String, String) {
    let state_dir = if root == "/" {
        format!("/{state}")
    } else {
        format!("{root}/{state}")
    };
    let stage_dir = format!("{state_dir}/{subdir}");
    (state_dir, stage_dir)
}

/// sync the built stage directory to the target host under `subdir`.
pub fn send_stage(
    host: &str,
    local_stage: &Path,
    root: &str,
    state: &str,
    subdir: &str,
) -> Result<(), String> {
    let (state_dir, stage_dir) = remote_state_paths(root, state, subdir);
    let src = format!("{}/", local_stage.display());
    let lock_dir = format!("{state_dir}/lock");
    let blob_ref = format!("{state_dir}/blob-ref");
    let blob_link = format!("{blob_ref}/blobs");
    let compare_dest = format!("--compare-dest={blob_ref}");
    let prep = format!(
        "if [ -e {} ]; then printf 'cinch: %s: host is locked (%s)\\n' {} {} >&2; exit 1; fi; \
         mkdir -p -m 0700 {} && chmod 0700 {} && mkdir -p -m 0700 {} && \
         mkdir -p -m 0700 {} && ln -sfn {} {}",
        shell_quote(&lock_dir),
        shell_quote(host),
        shell_quote(&lock_dir),
        shell_quote(&state_dir),
        shell_quote(&state_dir),
        shell_quote(&stage_dir),
        shell_quote(&blob_ref),
        shell_quote(root),
        shell_quote(&blob_link)
    );

    if is_local_host(host)? {
        run_local(&["sh", "-c", &prep])?;
        let dst = format!("{stage_dir}/");
        run_local(&[
            "rsync",
            "-rlp",
            "--checksum",
            "--delete",
            &compare_dest,
            &src,
            &dst,
        ])
    } else {
        let ssh_cmd = ssh_command_string();
        let rsync_path = format!("{prep} && rsync");
        let dst = format!("{host}:{stage_dir}/");
        let status = Command::new("rsync")
            .args([
                "-rlp",
                "--checksum",
                "--delete",
                &compare_dest,
                "-e",
                &ssh_cmd,
                "--rsync-path",
                &rsync_path,
                &src,
                &dst,
            ])
            .status()
            .map_err(|e| format!("cannot run rsync: {e}"))?;
        check_status("rsync", status.code())
    }
}

/// build a POSIX sh command invoking the host stage's embedded cinch-host runner.
pub fn host_shell_cmd(root: &str, state: &str, subdir: &str, args: &[&str]) -> String {
    let (_, stage_dir) = remote_state_paths(root, state, subdir);
    let script = format!("{stage_dir}/{HOST_SCRIPT_NAME}");
    let mut parts = vec![
        "sh".to_string(),
        shell_quote(&script),
        "--root".to_string(),
        shell_quote(root),
    ];
    for arg in args {
        parts.push(shell_quote(arg));
    }
    parts.join(" ")
}

/// build a POSIX sh command listing recorded runs on the host.
pub fn runs_shell_cmd(host: &str, root: &str, state: &str, show_host: bool) -> String {
    let (_, stage_dir) = remote_state_paths(root, state, STAGE_SUBDIR);
    let script = format!("{stage_dir}/{HOST_SCRIPT_NAME}");
    let run_cmd = host_shell_cmd(root, state, STAGE_SUBDIR, &["runs"]);
    let body = if show_host {
        format!(
            "{run_cmd} | while IFS= read -r _l; do printf '%s: %s\\n' {} \"$_l\"; done",
            shell_quote(host)
        )
    } else {
        run_cmd
    };
    format!("{{ if [ -f {} ]; then {body}; fi; }}", shell_quote(&script))
}

/// execute a POSIX sh command on the target host (locally via sudo or remotely via ssh).
pub fn run_shell_on_host(host: &str, shell_cmd: &str, interactive: bool) -> Result<(), String> {
    if is_local_host(host)? {
        run_local(&["sh", "-c", shell_cmd])
    } else {
        run_remote_shell(host, shell_cmd, interactive)
    }
}

fn is_local_host(host: &str) -> Result<bool, String> {
    Ok(host == local_hostname()?)
}

fn local_hostname() -> Result<String, String> {
    if let Ok(raw) = fs::read_to_string(PROC_HOSTNAME) {
        if let Some(short) = raw.trim().split('.').next() {
            if !short.is_empty() {
                return Ok(short.to_string());
            }
        }
    }
    let out = Command::new("uname")
        .arg("-n")
        .output()
        .map_err(|e| format!("cannot determine local hostname: {e}"))?;
    let raw = String::from_utf8_lossy(&out.stdout);
    Ok(raw.trim().split('.').next().unwrap_or("").to_string())
}

fn is_root() -> bool {
    if let Ok(meta) = fs::metadata(PROC_SELF) {
        return meta.uid() == 0;
    }
    Command::new("id")
        .arg("-u")
        .output()
        .ok()
        .is_some_and(|o| String::from_utf8_lossy(&o.stdout).trim() == "0")
}

fn run_local(argv: &[&str]) -> Result<(), String> {
    let (prog, args): (&str, Vec<&str>) = if is_root() {
        (argv[0], argv[1..].to_vec())
    } else {
        ("sudo", argv.to_vec())
    };
    let status = Command::new(prog)
        .args(&args)
        .status()
        .map_err(|e| format!("cannot run {prog}: {e}"))?;
    check_status(prog, status.code())
}

fn run_remote_shell(host: &str, shell_cmd: &str, interactive: bool) -> Result<(), String> {
    let (ssh_cmd, custom) = ssh_command();
    let parts: Vec<&str> = ssh_cmd.split_whitespace().collect();
    if parts.is_empty() {
        return Err(format!("{SSH_ENV} cannot be empty"));
    }
    let mut cmd = Command::new(parts[0]);
    cmd.args(&parts[1..]);
    if interactive && !custom && io::stdin().is_terminal() {
        cmd.arg("-t");
    }
    let status = cmd
        .arg(host)
        .arg(shell_cmd)
        .status()
        .map_err(|e| format!("cannot run {}: {e}", parts[0]))?;
    check_status(parts[0], status.code())
}

fn ssh_command() -> (String, bool) {
    match env::var(SSH_ENV) {
        Ok(v) if !v.trim().is_empty() => (v, true),
        _ => (DEFAULT_SSH.to_string(), false),
    }
}

fn ssh_command_string() -> String {
    ssh_command().0
}

fn check_status(prog: &str, code: Option<i32>) -> Result<(), String> {
    match code {
        Some(0) => Ok(()),
        Some(c) => Err(format!("{prog} exited with status {c}")),
        None => Err(format!("{prog} terminated by signal")),
    }
}
