//! local and remote (ssh + rsync) host transport.

use std::env;
use std::fs;
use std::io::{self, BufRead, BufReader, IsTerminal, Write};
use std::os::unix::fs::MetadataExt;
use std::path::Path;
use std::process::{Command, Stdio};

use crate::stage::format_size;

const SSH_ENV: &str = "CINCH_SSH";
const DEFAULT_SSH: &str = "ssh";
const PROC_HOSTNAME: &str = "/proc/sys/kernel/hostname";
const PROC_SELF: &str = "/proc/self";
const HOST_SCRIPT_NAME: &str = "cinch-host";
const RSYNC_OUT_FORMAT: &str = "--out-format=%i %l %n";
const BLOBS_PREFIX: &str = "blobs/";
pub const STAGE_SUBDIR: &str = "stage";
pub const PREVIEW_SUBDIR: &str = "preview";

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Verbosity {
    Quiet,
    Normal,
    Verbose,
}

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
    verbosity: Verbosity,
) -> Result<(), String> {
    let (state_dir, stage_dir) = remote_state_paths(root, state, subdir);
    let src = format!("{}/", local_stage.display());
    let lock_dir = format!("{state_dir}/lock");
    let blob_ref = format!("{state_dir}/blob-ref");
    let blob_link = format!("{blob_ref}/blobs");
    let compare_dest = format!("--compare-dest={blob_ref}");
    let lock_pid = format!("{lock_dir}/pid");
    let prep = format!(
        "if [ -e {} ]; then \
         _lp=''; [ -f {} ] && IFS= read -r _lp < {} || true; \
         if [ -n \"$_lp\" ]; then printf 'cinch: %s: host is locked (%s, pid %s)\\n' {} {} \"$_lp\" >&2; \
         else printf 'cinch: %s: host is locked (%s)\\n' {} {} >&2; fi; exit 1; fi; \
         mkdir -p -m 0700 {} && chmod 0700 {} && mkdir -p -m 0700 {} && \
         mkdir -p -m 0700 {} && ln -sfn {} {}",
        shell_quote(&lock_dir),
        shell_quote(&lock_pid),
        shell_quote(&lock_pid),
        shell_quote(host),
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

    let mut args = vec!["-rlp", "--checksum", "--delete", &compare_dest];
    match verbosity {
        Verbosity::Verbose => {
            args.push("-v");
            args.push("--progress");
        }
        Verbosity::Normal => {
            args.push(RSYNC_OUT_FORMAT);
        }
        Verbosity::Quiet => {}
    }

    if is_local_host(host)? {
        run_local(&["sh", "-c", &prep])?;
        let dst = format!("{stage_dir}/");
        args.extend([src.as_str(), dst.as_str()]);
        let mut local_argv = Vec::with_capacity(args.len() + 1);
        local_argv.push("rsync");
        local_argv.extend_from_slice(&args);
        match verbosity {
            Verbosity::Verbose => run_local(&local_argv),
            Verbosity::Quiet => {
                if is_root() {
                    run_command_quiet("rsync", &args)
                } else {
                    run_command_quiet("sudo", &local_argv)
                }
            }
            Verbosity::Normal => {
                if is_root() {
                    run_rsync_with_blob_progress(host, "rsync", &args)
                } else {
                    run_rsync_with_blob_progress(host, "sudo", &local_argv)
                }
            }
        }
    } else {
        let ssh_cmd = ssh_command_string();
        let rsync_path = format!("{prep} && rsync");
        let dst = format!("{host}:{stage_dir}/");
        args.extend([
            "-e",
            ssh_cmd.as_str(),
            "--rsync-path",
            rsync_path.as_str(),
            src.as_str(),
            dst.as_str(),
        ]);
        match verbosity {
            Verbosity::Verbose => run_command_status("rsync", &args),
            Verbosity::Quiet => run_command_quiet("rsync", &args),
            Verbosity::Normal => run_rsync_with_blob_progress(host, "rsync", &args),
        }
    }
}

fn run_command_status(prog: &str, args: &[&str]) -> Result<(), String> {
    let status = Command::new(prog)
        .args(args)
        .status()
        .map_err(|e| format!("cannot run {prog}: {e}"))?;
    check_status(prog, status.code())
}

fn run_command_quiet(prog: &str, args: &[&str]) -> Result<(), String> {
    // inherit stdin so sudo/ssh prompts on /dev/tty still work while capturing stdout/stderr.
    let output = Command::new(prog)
        .args(args)
        .stdin(Stdio::inherit())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .output()
        .map_err(|e| format!("cannot run {prog}: {e}"))?;
    if !output.status.success() {
        let mut stderr = io::stderr().lock();
        let _ = stderr.write_all(&output.stdout);
        let _ = stderr.write_all(&output.stderr);
    }
    check_status(prog, output.status.code())
}

fn parse_blob_sync_line(line: &str) -> Option<(&str, u64)> {
    let mut parts = line.trim_end_matches(['\r', '\n']).splitn(3, ' ');
    let code = parts.next()?;
    let size: u64 = parts.next()?.parse().ok()?;
    let path = parts.next()?;
    if !(code.starts_with("<f") || code.starts_with(">f")) {
        return None;
    }
    let rel = path.strip_prefix(BLOBS_PREFIX)?;
    if rel.is_empty() || rel.ends_with('/') {
        return None;
    }
    Some((rel, size))
}

fn run_rsync_with_blob_progress(host: &str, prog: &str, args: &[&str]) -> Result<(), String> {
    let mut child = Command::new(prog)
        .args(args)
        .stdout(Stdio::piped())
        .spawn()
        .map_err(|e| format!("cannot run {prog}: {e}"))?;
    if let Some(stdout) = child.stdout.take() {
        let mut reader = BufReader::new(stdout);
        let mut buf = Vec::new();
        while reader
            .read_until(b'\n', &mut buf)
            .map_err(|e| format!("cannot read {prog} output: {e}"))?
            > 0
        {
            let line = String::from_utf8_lossy(&buf);
            if let Some((rel, size)) = parse_blob_sync_line(&line) {
                eprintln!("cinch: {host}: syncing blob {rel} ({})", format_size(size));
            }
            buf.clear();
        }
    }
    let status = child
        .wait()
        .map_err(|e| format!("cannot wait for {prog}: {e}"))?;
    check_status(prog, status.code())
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
pub fn run_shell_on_host(
    host: &str,
    shell_cmd: &str,
    interactive: bool,
    quiet: bool,
) -> Result<(), String> {
    if is_local_host(host)? {
        run_local(&["sh", "-c", shell_cmd])
    } else {
        run_remote_shell(host, shell_cmd, interactive, quiet)
    }
}

/// open an interactive shell on the target host (local via sudo -i, remote via ssh -t).
pub fn run_interactive_shell(host: &str, argv: &[String], dry_run: bool) -> Result<(), String> {
    let (prog, args) = interactive_shell_command(host, argv)?;
    if dry_run {
        let mut line = prog;
        for arg in &args {
            line.push(' ');
            line.push_str(arg);
        }
        println!("{line}");
        return Ok(());
    }
    let status = Command::new(&prog)
        .args(&args)
        .status()
        .map_err(|e| format!("cannot run {prog}: {e}"))?;
    check_status(&prog, status.code())
}

fn interactive_shell_command(host: &str, argv: &[String]) -> Result<(String, Vec<String>), String> {
    if is_local_host(host)? {
        if is_root() {
            return match argv.split_first() {
                Some((prog, rest)) => Ok((prog.clone(), rest.to_vec())),
                None => {
                    let sh = env::var("SHELL").unwrap_or_else(|_| "/bin/sh".to_string());
                    Ok((sh, vec!["-l".to_string()]))
                }
            };
        }
        let mut args = vec!["-i".to_string()];
        if !argv.is_empty() {
            args.push("--".to_string());
            args.extend(argv.iter().cloned());
        }
        return Ok(("sudo".to_string(), args));
    }

    let (ssh_cmd, custom) = ssh_command();
    let parts: Vec<&str> = ssh_cmd.split_whitespace().collect();
    if parts.is_empty() {
        return Err(format!("{SSH_ENV} cannot be empty"));
    }
    let mut args: Vec<String> = parts[1..].iter().map(|s| (*s).to_string()).collect();
    if !custom {
        args.push("-t".to_string());
    }
    args.push(host.to_string());
    if !argv.is_empty() {
        let quoted: Vec<String> = argv.iter().map(|a| shell_quote(a)).collect();
        if !custom {
            args.push("--".to_string());
        }
        args.push(quoted.join(" "));
    }
    Ok((parts[0].to_string(), args))
}

fn is_local_host(host: &str) -> Result<bool, String> {
    Ok(host == local_hostname()?)
}

pub fn local_hostname() -> Result<String, String> {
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

fn run_remote_shell(
    host: &str,
    shell_cmd: &str,
    interactive: bool,
    quiet: bool,
) -> Result<(), String> {
    let (ssh_cmd, custom) = ssh_command();
    let parts: Vec<&str> = ssh_cmd.split_whitespace().collect();
    if parts.is_empty() {
        return Err(format!("{SSH_ENV} cannot be empty"));
    }
    let mut cmd = Command::new(parts[0]);
    cmd.args(&parts[1..]);
    if !quiet && !custom && io::stdin().is_terminal() && (interactive || io::stdout().is_terminal())
    {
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
