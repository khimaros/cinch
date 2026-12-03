//! cinch cli: stage, push, rollback, and list host config runs.

mod config;
mod glob;
mod perms;
mod stage;
mod transport;

use std::env;
use std::path::{Path, PathBuf};
use std::process;

use clap::{Parser, Subcommand};

use config::{validate_host, validate_tool, Config, Operation};
use stage::{build_stage, cache_stage_dir, cleanup_stage_dir};
use transport::{run_host, run_runs, send_stage, PREVIEW_SUBDIR, STAGE_SUBDIR};

const DEFAULT_REPO: &str = ".";
const DRYRUN_ENV: &str = "CINCH_DRYRUN";
const BATCH_ENV: &str = "CINCH_BATCH";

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
    };

    match cli.command {
        None => cmd_default(&ctx, &cli.hosts),
        Some(Command::Push) => {
            for host in resolve_hosts(&cfg, &cli.hosts)? {
                push_host(&ctx, &host)?;
            }
            Ok(())
        }
        Some(Command::Run { args }) => {
            let hosts = resolve_hosts(&cfg, &cli.hosts)?;
            let tool = &args[0];
            let tool_args = &args[1..];
            validate_tool(tool)?;
            for host in &hosts {
                run_tool_host(&ctx, host, tool, tool_args)?;
            }
            Ok(())
        }
        Some(Command::Stage { host, dir }) => {
            validate_host(&host)?;
            let root = cfg.root_for(&host, ctx.cli_root)?;
            eprintln!("cinch: {host}: staging");
            build_stage(ctx.repo, &cfg, &host, &root, &dir)
        }
        Some(Command::Rollback { run }) => {
            let hosts = resolve_hosts(&cfg, &cli.hosts)?;
            if run.is_some() && hosts.len() > 1 {
                return Err("cannot specify a run id with multiple hosts".to_string());
            }
            for host in &hosts {
                rollback_host(&ctx, host, run.as_deref())?;
            }
            Ok(())
        }
        Some(Command::Runs) => {
            let hosts = resolve_hosts(&cfg, &cli.hosts)?;
            let show_host = hosts.len() > 1;
            for host in &hosts {
                runs_host(&ctx, host, show_host)?;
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
        for op in ctx.cfg.default_for(host).unwrap() {
            exec_operation(ctx, host, op, show_host)?;
        }
    }
    Ok(())
}

fn exec_operation(
    ctx: &ExecCtx,
    host: &str,
    op: &Operation,
    show_host: bool,
) -> Result<(), String> {
    match op {
        Operation::Push => push_host(ctx, host),
        Operation::Run { tool, args } => run_tool_host(ctx, host, tool, args),
        Operation::Rollback { run } => rollback_host(ctx, host, run.as_deref()),
        Operation::Runs => runs_host(ctx, host, show_host),
    }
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

fn push_host(ctx: &ExecCtx, host: &str) -> Result<(), String> {
    validate_host(host)?;
    let subdir = if ctx.dry_run || !ctx.batch {
        PREVIEW_SUBDIR
    } else {
        STAGE_SUBDIR
    };
    let mut args = Vec::with_capacity(3);
    if ctx.dry_run {
        args.push("-n");
    }
    if ctx.batch {
        args.push("-y");
    }
    args.push("push");
    let interactive = !ctx.dry_run && !ctx.batch;
    let phase = if ctx.dry_run { "previewing" } else { "pushing" };
    let root = ctx.cfg.root_for(host, ctx.cli_root)?;
    let state = ctx.cfg.state_for(host);
    let local_stage = cache_stage_dir(host)?;
    eprintln!("cinch: {host}: staging");
    build_stage(ctx.repo, ctx.cfg, host, &root, &local_stage)?;
    eprintln!("cinch: {host}: syncing");
    let send_res = send_stage(host, &local_stage, &root, state, subdir);
    cleanup_stage_dir(&local_stage);
    send_res?;
    eprintln!("cinch: {host}: {phase}");
    run_host(host, &root, state, subdir, &args, interactive)
}

fn run_tool_host(
    ctx: &ExecCtx,
    host: &str,
    tool: &str,
    tool_args: &[String],
) -> Result<(), String> {
    validate_host(host)?;
    validate_tool(tool)?;
    let mut args = Vec::with_capacity(4 + tool_args.len());
    if ctx.dry_run {
        args.push("-n");
    }
    if ctx.batch {
        args.push("-y");
    }
    args.push("run");
    args.push(tool);
    for arg in tool_args {
        args.push(arg.as_str());
    }
    let interactive = !ctx.dry_run && !ctx.batch;
    let verb = if ctx.dry_run { "previewing" } else { "running" };
    let root = ctx.cfg.root_for(host, ctx.cli_root)?;
    let state = ctx.cfg.state_for(host);
    let local_stage = cache_stage_dir(host)?;
    eprintln!("cinch: {host}: staging");
    build_stage(ctx.repo, ctx.cfg, host, &root, &local_stage)?;
    eprintln!("cinch: {host}: syncing");
    let send_res = send_stage(host, &local_stage, &root, state, PREVIEW_SUBDIR);
    cleanup_stage_dir(&local_stage);
    send_res?;
    eprintln!("cinch: {host}: {verb} {tool}");
    run_host(host, &root, state, PREVIEW_SUBDIR, &args, interactive)
}

fn rollback_host(ctx: &ExecCtx, host: &str, run: Option<&str>) -> Result<(), String> {
    let mut args = Vec::with_capacity(4);
    if ctx.dry_run {
        args.push("-n");
    }
    if ctx.batch {
        args.push("-y");
    }
    args.push("rollback");
    if let Some(id) = run {
        args.push(id);
    }
    let phase = if ctx.dry_run {
        "previewing rollback"
    } else {
        "rolling back"
    };
    let root = ctx.cfg.root_for(host, ctx.cli_root)?;
    let state = ctx.cfg.state_for(host);
    eprintln!("cinch: {host}: {phase}");
    run_host(
        host,
        &root,
        state,
        STAGE_SUBDIR,
        &args,
        !ctx.dry_run && !ctx.batch,
    )
}

fn runs_host(ctx: &ExecCtx, host: &str, show_host: bool) -> Result<(), String> {
    let root = ctx.cfg.root_for(host, ctx.cli_root)?;
    let state = ctx.cfg.state_for(host);
    run_runs(host, &root, state, show_host)
}
