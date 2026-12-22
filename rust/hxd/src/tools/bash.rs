//! `bash`: run one shell command inside the sandbox, with a timeout, capping
//! and full-output spill.

use crate::cap::Spiller;
use crate::command;
use crate::env;
use crate::error::{Error, Result};
use crate::policy::Policy;
use crate::sandbox::{self, ActiveChildren, ExecRequest, Sandbox};
use crate::shell::Shell;
use serde::Serialize;
use std::sync::Arc;

pub const DEFAULT_TIMEOUT_MS: u64 = 120_000;
pub const MIN_TIMEOUT_MS: u64 = 1_000;
pub const MAX_TIMEOUT_MS: u64 = 600_000;

#[derive(Debug, Serialize)]
pub struct BashOut {
    pub exit_code: u32,
    pub timed_out: bool,
    pub duration_ms: u64,
    pub stdout: String,
    pub stderr: String,
    pub truncated: bool,
    pub output_files: Vec<String>,
}

pub struct BashTool {
    sandbox: Arc<dyn Sandbox>,
    policy: Arc<Policy>,
    shell: Shell,
    limit: usize,
    spiller: Spiller,
    max_timeout_ms: u64,
    env: Vec<(String, String)>,
    active: Arc<ActiveChildren>,
}

impl BashTool {
    pub fn new(
        sandbox: Arc<dyn Sandbox>,
        policy: Arc<Policy>,
        shell: Shell,
        limit: usize,
        max_timeout_ms: u64,
    ) -> Self {
        let env = env::scrubbed(policy.root(), None);
        let spiller = Spiller::new(policy.root());
        Self {
            sandbox,
            policy,
            shell,
            limit: limit.max(256),
            spiller,
            max_timeout_ms: max_timeout_ms.clamp(MIN_TIMEOUT_MS, MAX_TIMEOUT_MS),
            env,
            active: Arc::new(ActiveChildren::new()),
        }
    }

    /// Kill every command currently running through this tool. Called when
    /// the RPC server shuts down or its stdin closes.
    pub fn kill_active(&self) {
        self.active.kill_all();
    }

    /// Enable the host-controlled allowlist proxy for this session's commands.
    /// Windows-only: the v2.0 WSL backend has no network or proxy.
    #[cfg(windows)]
    pub fn with_proxy_url(mut self, proxy_url: &str) -> Result<Self> {
        let validated = env::validate_proxy_url(proxy_url)?;
        self.env = env::scrubbed(self.policy.root(), Some(&validated));
        Ok(self)
    }

    #[cfg(not(windows))]
    pub fn with_proxy_url(self, _proxy_url: &str) -> Result<Self> {
        Err(Error::invalid(
            "--proxy-url is not supported on the Linux sandbox backend",
        ))
    }

    pub fn sandbox_name(&self) -> &'static str {
        self.sandbox.name()
    }

    pub fn shell_description(&self) -> String {
        self.shell.describe()
    }

    pub fn run(&self, cmd: &str, cwd: Option<&str>, timeout_ms: Option<u64>) -> Result<BashOut> {
        let cmd = cmd.trim();
        if cmd.is_empty() {
            return Err(Error::invalid("cmd must not be empty"));
        }
        if cmd.contains('\0') {
            return Err(Error::invalid("cmd contains a NUL byte"));
        }
        command::check(cmd)?;
        let cwd_path = match cwd {
            Some(rel) if !rel.is_empty() => self.policy.resolve_dir(rel)?,
            _ => self.policy.root().to_path_buf(),
        };
        let timeout = timeout_ms
            .unwrap_or(DEFAULT_TIMEOUT_MS)
            .clamp(MIN_TIMEOUT_MS, self.max_timeout_ms);
        let cmdline = self.shell.command_line(cmd);
        let args = self.shell.command_args(cmd);

        let req = ExecRequest {
            program: &self.shell.program,
            cmdline: &cmdline,
            args: &args,
            cwd: &cwd_path,
            env: &self.env,
            timeout_ms: timeout,
            limit: self.limit,
            spill: Some(&self.spiller),
        };
        let r = sandbox::exec(self.sandbox.as_ref(), &req, Some(&self.active))?;
        Ok(BashOut {
            exit_code: r.exit_code,
            timed_out: r.timed_out,
            duration_ms: r.duration_ms,
            stdout: r.stdout,
            stderr: r.stderr,
            truncated: r.stdout_truncated || r.stderr_truncated,
            output_files: r
                .output_files
                .iter()
                .map(|p| p.to_string_lossy().replace('\\', "/"))
                .collect(),
        })
    }
}
