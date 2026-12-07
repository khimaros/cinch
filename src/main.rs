//! cinch cli: stage, push, rollback, and list host config runs.

mod config;
mod glob;
mod ignore;
mod perms;
mod stage;
mod transport;

use std::env;
use std::path::{Path, PathBuf};
use std::process;

use clap::{Parser, Subcommand};

use config::{validate_host, validate_tool, Config, Operation};
use stage::{build_stage, cache_stage_dir, cleanup_stage_dir};
use transport::{
    host_shell_cmd, run_shell_on_host, runs_shell_cmd, send_stage, shell_quote, PREVIEW_SUBDIR,
    STAGE_SUBDIR,
};

const DEFAULT_REPO: &str = ".";
const DRYRUN_ENV: &str = "CINCH_DRYRUN";
const BATCH_ENV: &str = "CINCH_BATCH";
const NO_BLOBS_ENV: &str = "CINCH_NO_BLOBS";

#[derive(Parser)]
#[command(
    name = "cinch",
    version,
    about = "install per-host trees of plain files from a control machine"
)]
struct Cli {
    /// config repository containing cinch.toml
    #[arg(short = 'C', long = "repo", default_value = DEFAULT_REPO, global = true)]
    repo: PathBuf,

    /// override target root and state prefix
    #[arg(long, global = true)]
    root: Option<String>,

    /// preview changes and hook dry runs without modifying the host
    #[arg(short = 'n', long = "dry-run", global = true)]
    dry_run: bool,

    /// assume yes for prompts and run in non-interactive batch mode
    #[arg(short = 'y', long = "yes", global = true)]
    yes: bool,

    /// skip per-layer blobs manifests (for pushing configs without local build artifacts)
    #[arg(long = "no-blobs", global = true)]
    no_blobs: bool,

    /// target hosts (comma-separated or repeatable; defaults to hosts in cinch.toml)
    #[arg(short = 'H', long = "hosts", value_delimiter = ',', global = true)]
    hosts: Vec<String>,

    #[command(subcommand)]
    command: Option<Command>,
}

#[derive(Subcommand)]
enum Command {
    /// stage and install merged layers on target hosts
    Push,
    /// run a tool from each host's merged toolbox/ directory
    Run {
        /// tool name followed by optional tool arguments
        #[arg(
            required = true,
            num_args = 1..,
            trailing_var_arg = true,
            allow_hyphen_values = true,
            value_name = "TOOL [ARG...]"
        )]
        args: Vec<String>,
    },
    /// build a host's merged stage into a local directory
    Stage { host: String, dir: PathBuf },
    /// roll back a previous push run on target hosts
    Rollback { run: Option<String> },
    /// list recorded push runs on target hosts
    Runs,
}

struct ExecCtx<'a> {
    repo: &'a Path,
    cfg: &'a Config,
    cli_root: Option<&'a str>,
    dry_run: bool,
    batch: bool,
    no_blobs: bool,
}

fn main() {
    if let Err(err) = run() {
        eprintln!("cinch: {err}");
        process::exit(1);
    }
}

fn run() -> Result<(), String> {
    let cli = Cli::parse();
    let cfg = Config::load(&cli.repo)?;
    let ctx = ExecCtx {
        repo: &cli.repo,
        cfg: &cfg,
        cli_root: cli.root.as_deref(),
        dry_run: cli.dry_run || env::var(DRYRUN_ENV).ok().as_deref() == Some("1"),
        batch: cli.yes || env::var(BATCH_ENV).ok().as_deref() == Some("1"),
        no_blobs: cli.no_blobs || env::var(NO_BLOBS_ENV).ok().as_deref() == Some("1"),
    };

    match cli.command {
        None => cmd_default(&ctx, &cli.hosts),
        Some(Command::Push) => {
            for host in resolve_hosts(&cfg, &cli.hosts)? {
                exec_host_ops(&ctx, &host, &[Operation::Push], false)?;
            }
            Ok(())
        }
        Some(Command::Run { args }) => {
            let hosts = resolve_hosts(&cfg, &cli.hosts)?;
            let op = Operation::Run {
                tool: args[0].clone(),
                args: args[1..].to_vec(),
            };
            validate_tool(&args[0])?;
            for host in &hosts {
                exec_host_ops(&ctx, host, std::slice::from_ref(&op), false)?;
            }
            Ok(())
        }
        Some(Command::Stage { host, dir }) => {
            validate_host(&host)?;
            let root = cfg.root_for(&host, ctx.cli_root)?;
            eprintln!("cinch: {host}: staging");
            build_stage(ctx.repo, &cfg, &host, &root, &dir, !ctx.no_blobs)
        }
        Some(Command::Rollback { run }) => {
            let hosts = resolve_hosts(&cfg, &cli.hosts)?;
            if run.is_some() && hosts.len() > 1 {
                return Err("cannot specify a run id with multiple hosts".to_string());
            }
            let op = Operation::Rollback { run };
            for host in &hosts {
                exec_host_ops(&ctx, host, std::slice::from_ref(&op), false)?;
            }
            Ok(())
        }
        Some(Command::Runs) => {
            let hosts = resolve_hosts(&cfg, &cli.hosts)?;
            let show_host = hosts.len() > 1;
            for host in &hosts {
                exec_host_ops(&ctx, host, &[Operation::Runs], show_host)?;
            }
            Ok(())
        }
    }
}

fn cmd_default(ctx: &ExecCtx, cli_hosts: &[String]) -> Result<(), String> {
    if ctx.cfg.default.is_none() && ctx.cfg.host_defaults.is_empty() {
        return Err(
            "no subcommand given (pass a subcommand or set 'default = [...]' in cinch.toml)"
                .to_string(),
        );
    }
    let hosts = resolve_hosts(ctx.cfg, cli_hosts)?;
    for host in &hosts {
        let Some(ops) = ctx.cfg.default_for(host) else {
            return Err(format!(
                "no default operations configured for host '{host}' \
                 (set 'default' or '[host.{host}].default' in cinch.toml)"
            ));
        };
        if hosts.len() > 1
            && !ctx.cfg.host_defaults.contains_key(host)
            && ops
                .iter()
                .any(|op| matches!(op, Operation::Rollback { run: Some(_) }))
        {
            return Err("cannot specify a run id with multiple hosts".to_string());
        }
    }
    let show_host = hosts.len() > 1;
    for host in &hosts {
        let ops = ctx.cfg.default_for(host).unwrap();
        exec_host_ops(ctx, host, ops, show_host)?;
    }
    Ok(())
}

/// execute one or more operations on a single host with at most one stage/sync and one shell session.
fn exec_host_ops(
    ctx: &ExecCtx,
    host: &str,
    ops: &[Operation],
    show_host: bool,
) -> Result<(), String> {
    validate_host(host)?;
    for op in ops {
        if let Operation::Run { tool, .. } = op {
            validate_tool(tool)?;
        }
    }
    let root = ctx.cfg.root_for(host, ctx.cli_root)?;
    let state = ctx.cfg.state_for(host);
    let needs_stage = ops
        .iter()
        .any(|op| matches!(op, Operation::Push | Operation::Run { .. }));
    let include_blobs = !ctx.no_blobs && ops.iter().any(|op| matches!(op, Operation::Push));
    if needs_stage {
        let local_stage = cache_stage_dir(host)?;
        eprintln!("cinch: {host}: staging");
        build_stage(ctx.repo, ctx.cfg, host, &root, &local_stage, include_blobs)?;
        eprintln!("cinch: {host}: syncing");
        if local_stage.join("blobs").is_dir() {
            eprintln!("cinch: {host}: syncing blobs");
        }
        let send_res = send_stage(host, &local_stage, &root, state, PREVIEW_SUBDIR);
        cleanup_stage_dir(&local_stage);
        send_res?;
    }

    let mut steps = Vec::with_capacity(ops.len());
    let mut interactive = false;
    for op in ops {
        let (step, op_interactive) = op_shell_step(ctx, host, &root, state, op, show_host);
        steps.push(step);
        interactive |= op_interactive;
    }
    run_shell_on_host(host, &steps.join(" && "), interactive)
}

fn op_shell_step(
    ctx: &ExecCtx,
    host: &str,
    root: &str,
    state: &str,
    op: &Operation,
    show_host: bool,
) -> (String, bool) {
    let interactive = !ctx.dry_run && !ctx.batch;
    let mut flags = Vec::with_capacity(4);
    if ctx.dry_run {
        flags.push("-n");
    }
    if ctx.batch {
        flags.push("-y");
    }
    match op {
        Operation::Push => {
            flags.push("push");
            let phase = if ctx.dry_run { "previewing" } else { "pushing" };
            let cmd = host_shell_cmd(root, state, PREVIEW_SUBDIR, &flags);
            (with_phase(host, phase, &cmd), interactive)
        }
        Operation::Run { tool, args } => {
            flags.push("run");
            flags.push(tool.as_str());
            for arg in args {
                flags.push(arg.as_str());
            }
            let verb = if ctx.dry_run { "previewing" } else { "running" };
            let phase = format!("{verb} {tool}");
            let cmd = host_shell_cmd(root, state, PREVIEW_SUBDIR, &flags);
            (with_phase(host, &phase, &cmd), interactive)
        }
        Operation::Rollback { run } => {
            flags.push("rollback");
            if let Some(id) = run {
                flags.push(id.as_str());
            }
            let phase = if ctx.dry_run {
                "previewing rollback"
            } else {
                "rolling back"
            };
            let cmd = host_shell_cmd(root, state, STAGE_SUBDIR, &flags);
            (with_phase(host, phase, &cmd), interactive)
        }
        Operation::Runs => (runs_shell_cmd(host, root, state, show_host), false),
    }
}

fn with_phase(host: &str, phase: &str, cmd: &str) -> String {
    format!(
        "printf 'cinch: %s: %s\\n' {} {} >&2 && {cmd}",
        shell_quote(host),
        shell_quote(phase)
    )
}

fn resolve_hosts(cfg: &Config, cli_hosts: &[String]) -> Result<Vec<String>, String> {
    let hosts = if !cli_hosts.is_empty() {
        cli_hosts.to_vec()
    } else if !cfg.hosts.is_empty() {
        cfg.hosts.clone()
    } else {
        return Err(
            "no hosts configured (set 'hosts = [...]' in cinch.toml or pass --hosts)".to_string(),
        );
    };
    for host in &hosts {
        validate_host(host)?;
    }
    Ok(hosts)
}
