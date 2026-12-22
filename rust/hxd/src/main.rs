use hxd::error::{Error, Result};
use hxd::policy::Policy;
use hxd::rpc::{self, Ctx, now_ms};
use hxd::sandbox;
use hxd::setup;
use hxd::shell::Shell;
use hxd::tools::bash::BashTool;
use std::path::{Path, PathBuf};
use std::process::ExitCode;
use std::sync::Arc;
use std::sync::atomic::AtomicBool;

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().skip(1).collect();
    match run(&args) {
        Ok(()) => ExitCode::SUCCESS,
        Err(e) => {
            eprintln!("hxd: {}", e.message);
            ExitCode::from(1)
        }
    }
}

fn usage() -> &'static str {
    "hxd — policy gate, fast file tools and sandbox launcher for the harness

USAGE
  hxd serve [--root DIR] [--backend auto|identity|sandbox]
            [--shell auto|bash|cmd|PATH] [--max-output BYTES] [--timeout-cap MS]
            [--proxy-url http://127.0.0.1:PORT]
  hxd setup [--user NAME] [--grant DIR]...
  hxd uninstall
  hxd grant <path> [--user NAME] [--read]
  hxd doctor [--root DIR]
  hxd version | help

`serve` speaks newline-delimited JSON-RPC 2.0 on stdin/stdout.
Methods: ping, info, read, edit, bash, shutdown."
}

fn opt(args: &[String], name: &str) -> Option<String> {
    let mut it = args.iter();
    while let Some(a) = it.next() {
        if a == name {
            return it.next().cloned();
        }
    }
    None
}

fn opt_all(args: &[String], name: &str) -> Vec<String> {
    let mut out = Vec::new();
    let mut it = args.iter();
    while let Some(a) = it.next() {
        if a == name {
            if let Some(v) = it.next() {
                out.push(v.clone());
            }
        }
    }
    out
}

fn flag(args: &[String], name: &str) -> bool {
    args.iter().any(|a| a == name)
}

fn run(args: &[String]) -> Result<()> {
    let Some(cmd) = args.first().map(String::as_str) else {
        println!("{}", usage());
        return Ok(());
    };
    let rest = &args[1..];
    match cmd {
        "serve" => serve(rest),
        "setup" => {
            let user = opt(rest, "--user").unwrap_or_else(|| setup::DEFAULT_USER.to_string());
            let grants = opt_all(rest, "--grant");
            setup::setup(&user, &grants)
        }
        "uninstall" => setup::uninstall(),
        "grant" => {
            let path = rest
                .iter()
                .find(|a| !a.starts_with("--"))
                .ok_or_else(|| Error::invalid("usage: hxd grant <path> [--read]"))?;
            let user = opt(rest, "--user").unwrap_or_else(|| setup::DEFAULT_USER.to_string());
            setup::grant(path, &user, flag(rest, "--read"))
        }
        "doctor" => {
            let root = opt(rest, "--root").unwrap_or_else(|| ".".to_string());
            setup::doctor(&root)
        }
        "version" | "--version" | "-V" => {
            println!("hxd {}", env!("CARGO_PKG_VERSION"));
            Ok(())
        }
        "help" | "--help" | "-h" => {
            println!("{}", usage());
            Ok(())
        }
        other => Err(Error::invalid(format!(
            "unknown command '{other}' (try `hxd help`)"
        ))),
    }
}

/// Pick the policy root and sandbox backend for `serve`.
///
/// Windows: `identity` (same-user job), `sandbox` (dedicated user; requires
/// stored credentials), `auto` uses the stored credentials when present.
/// Linux: `sandbox` and `auto` both select the bubblewrap backend and fail
/// closed when prerequisites are missing; `identity` is the explicit dev/test
/// backend and is never chosen automatically.
#[cfg(windows)]
fn select_backend(backend: &str, root: &Path) -> Result<(Arc<Policy>, Arc<dyn sandbox::Sandbox>)> {
    let creds = match backend {
        "identity" => None,
        "sandbox" => Some(setup::creds().ok_or_else(|| {
            Error::failed(
                "backend 'sandbox' requested but no sandbox credential is stored; run `hxd setup` \
                 from an elevated prompt",
            )
        })?),
        "auto" => setup::creds(),
        other => {
            return Err(Error::invalid(format!(
                "unknown backend '{other}' (expected auto, identity or sandbox)"
            )));
        }
    };
    let policy = Arc::new(Policy::new(root)?);
    Ok((policy, sandbox::os_sandbox(creds)))
}

#[cfg(target_os = "linux")]
fn select_backend(backend: &str, root: &Path) -> Result<(Arc<Policy>, Arc<dyn sandbox::Sandbox>)> {
    match backend {
        "sandbox" | "auto" => {
            let sb = sandbox::BwrapSandbox::new(root)?;
            let policy = Arc::new(Policy::new(sb.workspace())?);
            let sb: Arc<dyn sandbox::Sandbox> = Arc::new(sb);
            Ok((policy, sb))
        }
        "identity" => {
            let policy = Arc::new(Policy::new(root)?);
            let sb: Arc<dyn sandbox::Sandbox> = Arc::new(sandbox::IdentitySandbox::new());
            Ok((policy, sb))
        }
        other => Err(Error::invalid(format!(
            "unknown backend '{other}' (expected auto, sandbox or identity)"
        ))),
    }
}

#[cfg(not(any(windows, target_os = "linux")))]
fn select_backend(backend: &str, root: &Path) -> Result<(Arc<Policy>, Arc<dyn sandbox::Sandbox>)> {
    match backend {
        "auto" | "identity" | "sandbox" => {
            let policy = Arc::new(Policy::new(root)?);
            Ok((policy, sandbox::os_sandbox(None)))
        }
        other => Err(Error::invalid(format!(
            "unknown backend '{other}' (expected auto, identity or sandbox)"
        ))),
    }
}

fn serve(args: &[String]) -> Result<()> {
    let root = opt(args, "--root").unwrap_or_else(|| ".".to_string());
    let backend = opt(args, "--backend").unwrap_or_else(|| "auto".to_string());
    let shell_opt = opt(args, "--shell").unwrap_or_else(|| "auto".to_string());
    let max_output: usize = opt(args, "--max-output")
        .and_then(|s| s.parse().ok())
        .unwrap_or(24_000)
        .clamp(512, 1_000_000);
    let timeout_cap: u64 = opt(args, "--timeout-cap")
        .and_then(|s| s.parse().ok())
        .unwrap_or(600_000);

    let (policy, sb) = select_backend(&backend, &PathBuf::from(&root))?;
    let shell = Shell::detect(&shell_opt)?;
    let mut bash = BashTool::new(sb, Arc::clone(&policy), shell, max_output, timeout_cap);
    if let Some(proxy) = opt(args, "--proxy-url") {
        bash = bash.with_proxy_url(&proxy)?;
    }
    let ctx = Arc::new(Ctx {
        policy,
        bash,
        max_output,
        started_ms: now_ms(),
        shutdown: AtomicBool::new(false),
    });
    rpc::serve(ctx)
}
