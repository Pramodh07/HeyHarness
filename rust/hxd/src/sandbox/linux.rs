//! Linux sandbox backend used inside the dedicated WSL2 distro.
//!
//! `IdentitySandbox` is the unconfined same-user backend for dev/tests only.
//! `BwrapSandbox` wraps every command as a transient systemd user scope whose
//! payload is bubblewrap (`--unshare-all`, read-only system binds, only the
//! workspace writable, seccomp deny-list) running `bash`.

use super::linux_plan::{
    BWRAP, BwrapPlan, SYSTEMCTL, SYSTEMD_RUN, ScopePlan, SystemMount, bwrap_args, path_beneath,
    scope_args, scope_unit_name, seccomp_filter, systemctl_kill_args,
};
use super::{Child, Killer, Sandbox, SpawnSpec};
use crate::error::{Error, Result};
use std::fs::File;
use std::io::{self, Seek, SeekFrom, Write};
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd, RawFd};
use std::os::unix::fs::PermissionsExt;
use std::os::unix::process::CommandExt;
use std::path::{Component, Path, PathBuf};
use std::process::{Command, ExitStatus, Stdio};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::time::{Duration, Instant};

/// Parent directory every session workspace must live under (design §4.3).
const WORKSPACE_ROOT: &str = "/home/hx/work";
const POLL_INTERVAL: Duration = Duration::from_millis(10);
const REAP_GRACE: Duration = Duration::from_secs(5);

/// Validate a workspace root for the sandbox backend: absolute, no `.`/`..`
/// components or symlinks on the way down, a real directory, and canonical
/// path strictly below `/home/hx/work` (the base itself is refused).
pub fn validate_workspace(raw: &Path) -> Result<PathBuf> {
    use std::fs::symlink_metadata;

    let base = Path::new(WORKSPACE_ROOT);
    if !raw.is_absolute() {
        return Err(Error::invalid(format!(
            "workspace path must be absolute: {}",
            raw.display()
        )));
    }
    let mut rest: Vec<std::ffi::OsString> = Vec::new();
    for c in raw.components() {
        match c {
            Component::RootDir => {}
            Component::Normal(part) => rest.push(part.to_os_string()),
            _ => {
                return Err(Error::denied(format!(
                    "workspace path must not contain '.' or '..': {}",
                    raw.display()
                )));
            }
        }
    }
    let prefix = ["home", "hx", "work"];
    if rest.len() <= prefix.len()
        || !prefix
            .iter()
            .zip(rest.iter())
            .all(|(want, got)| got.as_os_str() == *want)
    {
        return Err(Error::denied(format!(
            "workspace must be below {WORKSPACE_ROOT}: {}",
            raw.display()
        )));
    }
    // Walk from the base down and refuse symlinks at every component.
    let base_md = symlink_metadata(base)
        .map_err(|e| Error::failed(format!("cannot stat {WORKSPACE_ROOT}: {e}")))?;
    if base_md.file_type().is_symlink() || !base_md.is_dir() {
        return Err(Error::denied(format!(
            "workspace root {WORKSPACE_ROOT} must be a real directory, not a symlink"
        )));
    }
    let mut cur = base.to_path_buf();
    for part in rest.iter().skip(prefix.len()) {
        cur.push(part);
        let md = symlink_metadata(&cur).map_err(|e| {
            Error::invalid(format!("cannot resolve workspace {}: {e}", cur.display()))
        })?;
        if md.file_type().is_symlink() {
            return Err(Error::denied(format!(
                "workspace path must not contain symlinks: {}",
                cur.display()
            )));
        }
    }
    if !cur.is_dir() {
        return Err(Error::invalid(format!(
            "workspace is not a directory: {}",
            cur.display()
        )));
    }
    let real = std::fs::canonicalize(&cur)
        .map_err(|e| Error::invalid(format!("cannot resolve workspace {}: {e}", cur.display())))?;
    let base_real = std::fs::canonicalize(base)
        .map_err(|e| Error::failed(format!("cannot resolve {WORKSPACE_ROOT}: {e}")))?;
    if base_real != base || !real.starts_with(base) || real == base {
        return Err(Error::denied(format!(
            "workspace must be below {WORKSPACE_ROOT} without symlinks: {}",
            real.display()
        )));
    }
    Ok(real)
}

// --- identity backend (dev/tests only) -------------------------------------

pub struct IdentitySandbox;

impl IdentitySandbox {
    pub fn new() -> Self {
        Self
    }
}

impl Default for IdentitySandbox {
    fn default() -> Self {
        Self::new()
    }
}

impl Sandbox for IdentitySandbox {
    fn name(&self) -> &'static str {
        "linux-identity"
    }

    fn spawn(&self, spec: &SpawnSpec<'_>) -> Result<Box<dyn Child>> {
        // Identity mode still scrubs the environment and starts a new process
        // group so kill_all can reap grandchildren; it provides no filesystem
        // or network isolation and is never selected by the sandbox backend.
        let mut child = spawn_process(spec.program, spec.args, spec.cwd, spec.env, None)?;
        child.unit = None;
        Ok(Box::new(child))
    }
}

// --- bubblewrap sandbox backend --------------------------------------------

pub struct BwrapSandbox {
    workspace: PathBuf,
    disable_userns: bool,
    uid: u32,
    seq: AtomicU64,
}

impl BwrapSandbox {
    pub fn new(raw_workspace: &Path) -> Result<Self> {
        let workspace = validate_workspace(raw_workspace)?;
        require_executable(Path::new(BWRAP))?;
        require_executable(Path::new(SYSTEMD_RUN))?;
        require_executable(Path::new(SYSTEMCTL))?;
        // SAFETY: getuid takes no pointers and cannot fail.
        let uid = unsafe { libc::getuid() };
        if uid == 0 {
            return Err(Error::denied(
                "the Linux sandbox must not run as root; run hxd as the unprivileged hx user",
            ));
        }
        let disable_userns = probe_disable_userns()?;
        Ok(Self {
            workspace,
            disable_userns,
            uid,
            seq: AtomicU64::new(0),
        })
    }

    pub fn workspace(&self) -> &Path {
        &self.workspace
    }
}

impl Sandbox for BwrapSandbox {
    fn name(&self) -> &'static str {
        "linux-bwrap"
    }

    fn spawn(&self, spec: &SpawnSpec<'_>) -> Result<Box<dyn Child>> {
        let workspace = self.workspace.to_string_lossy().into_owned();
        let cwd_buf = spec.cwd.to_path_buf();
        let cwd = cwd_buf.to_string_lossy().into_owned();
        if !path_beneath(&workspace, &cwd) {
            return Err(Error::denied(format!(
                "working directory {} is outside the workspace {}",
                cwd, workspace
            )));
        }
        let program = spec.program.to_string_lossy().into_owned();
        let system_mounts = host_system_mounts()?;
        let filter_fd = make_seccomp_fd(&seccomp_filter())?;
        let seccomp_fd = filter_fd.as_raw_fd();

        let unit = scope_unit_name(std::process::id(), self.seq.fetch_add(1, Ordering::Relaxed));
        let bplan = BwrapPlan {
            workspace: &workspace,
            cwd: &cwd,
            env: spec.env,
            program: &program,
            args: spec.args,
            seccomp_fd,
            disable_userns: self.disable_userns,
            system_mounts: &system_mounts,
        };
        let bargs = bwrap_args(&bplan)?;
        let sargs = scope_args(&ScopePlan {
            unit: &unit,
            memory_max_bytes: spec.limits.job_memory_bytes as u64,
            tasks_max: spec.limits.max_processes,
            payload: &bargs,
        });
        let mut child = spawn_process(
            Path::new(SYSTEMD_RUN),
            &sargs,
            spec.cwd,
            &launch_env(spec.env, self.uid),
            Some(seccomp_fd),
        )?;
        // Parent copies of the filter fd are no longer needed; the child has
        // its copy with CLOEXEC cleared.
        drop(filter_fd);
        child.unit = Some(format!("{unit}.scope"));
        Ok(Box::new(child))
    }
}

fn require_executable(path: &Path) -> Result<()> {
    let md = std::fs::metadata(path).map_err(|e| {
        Error::failed(format!(
            "{} is not available ({e}); is the hx-sandbox distro provisioned?",
            path.display()
        ))
    })?;
    if !md.is_file() || md.permissions().mode() & 0o111 == 0 {
        return Err(Error::failed(format!(
            "{} is not an executable file",
            path.display()
        )));
    }
    Ok(())
}

/// `--disable-userns` exists in bubblewrap 0.6+. When absent the seccomp
/// filter still denies user-namespace creation on its own.
fn probe_disable_userns() -> Result<bool> {
    let out = Command::new(BWRAP)
        .arg("--help")
        .env_clear()
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .output()
        .map_err(|e| Error::failed(format!("cannot run {BWRAP}: {e}")))?;
    let mut text = String::from_utf8_lossy(&out.stdout).into_owned();
    text.push_str(&String::from_utf8_lossy(&out.stderr));
    Ok(text.contains("--disable-userns"))
}

/// Host directories mounted read-only into the sandbox at the same path.
/// `/usr` and `/etc` are always bound; merged-usr symlinks (`/bin -> usr/bin`
/// etc.) are recreated, and real directories are bound read-only.
fn host_system_mounts() -> Result<Vec<SystemMount>> {
    for required in ["/usr", "/etc"] {
        if !Path::new(required).is_dir() {
            return Err(Error::failed(format!(
                "required system directory missing on host: {required}"
            )));
        }
    }
    let mut mounts = Vec::new();
    for path in ["/bin", "/sbin", "/lib", "/lib64", "/lib32", "/opt"] {
        let p = Path::new(path);
        let Ok(md) = std::fs::symlink_metadata(p) else {
            continue;
        };
        if md.file_type().is_symlink() {
            if let Ok(target) = std::fs::read_link(p) {
                mounts.push(SystemMount::Symlink {
                    target: target.to_string_lossy().into_owned(),
                    path: path.to_string(),
                });
            }
        } else if md.is_dir() {
            mounts.push(SystemMount::RoBind {
                path: path.to_string(),
            });
        }
    }
    Ok(mounts)
}

/// Write the BPF filter into an in-memory file and duplicate it to a high fd
/// (>= `SECCOMP_FD_MIN`, CLOEXEC) so std's own pipes cannot collide with it.
/// The child clears CLOEXEC just before exec.
fn make_seccomp_fd(bytes: &[u8]) -> Result<OwnedFd> {
    // SAFETY: the name is a valid NUL-terminated string and memfd_create takes
    // no pointers; it returns a new fd or -1.
    let raw = unsafe {
        libc::syscall(
            libc::SYS_memfd_create,
            c"hx-seccomp".as_ptr(),
            libc::MFD_CLOEXEC,
        )
    };
    if raw < 0 {
        return Err(Error::failed(format!(
            "memfd_create for seccomp filter failed: {}",
            io::Error::last_os_error()
        )));
    }
    // SAFETY: `raw` is a freshly returned, owned fd.
    let memfd = unsafe { OwnedFd::from_raw_fd(raw as RawFd) };
    // SAFETY: `memfd` is live; F_DUPFD_CLOEXEC returns a new owned fd or -1.
    let dup = unsafe {
        libc::fcntl(
            memfd.as_raw_fd(),
            libc::F_DUPFD_CLOEXEC,
            super::linux_plan::SECCOMP_FD_MIN,
        )
    };
    if dup < 0 {
        return Err(Error::failed(format!(
            "fcntl(F_DUPFD_CLOEXEC) for seccomp filter failed: {}",
            io::Error::last_os_error()
        )));
    }
    // SAFETY: `dup` is a freshly returned, owned fd.
    let dup = unsafe { OwnedFd::from_raw_fd(dup) };
    let mut file = File::from(memfd);
    file.write_all(bytes)
        .map_err(|e| Error::failed(format!("cannot write seccomp filter: {e}")))?;
    file.seek(SeekFrom::Start(0))
        .map_err(|e| Error::failed(format!("cannot rewind seccomp filter: {e}")))?;
    Ok(dup)
}

fn runtime_dir(uid: u32) -> String {
    format!("/run/user/{uid}")
}

/// Environment for `systemd-run`/`systemctl` themselves: the scrubbed child
/// environment plus the user runtime dir needed to reach the user manager's
/// bus. bwrap runs with `--clearenv` and only sets the scrubbed variables, so
/// `XDG_RUNTIME_DIR` never reaches the sandboxed command.
fn launch_env(env: &[(String, String)], uid: u32) -> Vec<(String, String)> {
    let mut out = env.to_vec();
    out.push(("XDG_RUNTIME_DIR".into(), runtime_dir(uid)));
    out
}

fn spawn_process(
    program: &Path,
    args: &[String],
    cwd: &Path,
    env: &[(String, String)],
    seccomp_fd: Option<RawFd>,
) -> Result<LinuxChild> {
    let mut cmd = Command::new(program);
    cmd.args(args)
        .current_dir(cwd)
        .env_clear()
        .envs(env.iter().map(|(k, v)| (k.as_str(), v.as_str())))
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    // SAFETY: the pre_exec closure only calls async-signal-safe libc functions
    // (fcntl, setpgid), allocates nothing and touches no locks.
    unsafe {
        cmd.pre_exec(move || {
            if let Some(fd) = seccomp_fd {
                if libc::fcntl(fd, libc::F_SETFD, 0) < 0 {
                    return Err(io::Error::last_os_error());
                }
            }
            // Own process group so kill(-pid) reaches the whole tree.
            if libc::setpgid(0, 0) < 0 {
                return Err(io::Error::last_os_error());
            }
            Ok(())
        });
    }
    let mut child = cmd
        .spawn()
        .map_err(|e| Error::failed(format!("cannot start {}: {e}", program.display())))?;
    let pid = child.id();
    let stdout = child.stdout.take().map(|s| File::from(OwnedFd::from(s)));
    let stderr = child.stderr.take().map(|s| File::from(OwnedFd::from(s)));
    Ok(LinuxChild {
        child,
        pid,
        stdout,
        stderr,
        unit: None,
        reaped: Arc::new(AtomicBool::new(false)),
    })
}

struct LinuxChild {
    child: std::process::Child,
    pid: u32,
    stdout: Option<File>,
    stderr: Option<File>,
    /// Full transient scope unit name (`hx-cmd-...scope`) when launched
    /// through systemd-run.
    unit: Option<String>,
    /// Set once `try_wait` has reaped the main child. After that its PID (and
    /// process-group id) may be reused, so we must not signal it blindly.
    reaped: Arc<AtomicBool>,
}

/// SIGKILL every process still in the group created for this child in
/// `pre_exec` (the group id equals the leader's PID). The negative-PID form
/// only reaches group members: an unrelated process that later reused the PID
/// in another group is left alone, and once the group is empty `kill` is a
/// harmless ESRCH. The positive `kill(pid)` is deliberately never sent, since
/// after reaping that PID can name an unrelated process.
fn kill_process_group(pid: u32) {
    if pid <= 1 {
        return;
    }
    let pgid = pid as i32;
    // SAFETY: kill(2) takes scalar arguments; negative pid targets the
    // process group created in pre_exec.
    unsafe {
        libc::kill(-pgid, libc::SIGKILL);
    }
}

/// Belt-and-braces scope kill: SIGKILL every process in the scope cgroup.
fn kill_scope(unit: &str, uid: u32) {
    let _ = Command::new(SYSTEMCTL)
        .args(systemctl_kill_args(unit))
        .env_clear()
        .env("XDG_RUNTIME_DIR", runtime_dir(uid))
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status();
}

fn exit_code(status: &ExitStatus) -> u32 {
    use std::os::unix::process::ExitStatusExt;
    if let Some(code) = status.code() {
        code as u32
    } else if let Some(signal) = status.signal() {
        128 + signal as u32
    } else {
        1
    }
}

impl LinuxChild {
    fn uid_from_runtime(&self) -> u32 {
        // SAFETY: getuid takes no pointers and cannot fail.
        unsafe { libc::getuid() }
    }

    fn terminate(&self, include_scope: bool) {
        let reaped = self.reaped.load(Ordering::SeqCst);
        // With a systemd scope, reaping the main child means bwrap exited; the
        // PID namespace is gone and the scope is empty, so avoid touching a
        // possibly-reused PID. The identity backend has no PID namespace or
        // scope, so it still needs the group kill for leftover children.
        if !reaped || self.unit.is_none() {
            kill_process_group(self.pid);
        }
        if include_scope {
            if let Some(unit) = &self.unit {
                kill_scope(unit, self.uid_from_runtime());
            }
        }
    }
}

impl Child for LinuxChild {
    fn pid(&self) -> u32 {
        self.pid
    }

    fn take_stdout(&mut self) -> Option<File> {
        self.stdout.take()
    }

    fn take_stderr(&mut self) -> Option<File> {
        self.stderr.take()
    }

    fn wait(&mut self, timeout_ms: u64) -> (u32, bool) {
        let deadline = Instant::now() + Duration::from_millis(timeout_ms);
        let mut status: Option<ExitStatus> = None;
        let mut timed_out = false;
        loop {
            match self.child.try_wait() {
                Ok(Some(st)) => {
                    self.reaped.store(true, Ordering::SeqCst);
                    status = Some(st);
                    break;
                }
                Ok(None) => {
                    if Instant::now() >= deadline {
                        timed_out = true;
                        break;
                    }
                    std::thread::sleep(POLL_INTERVAL);
                }
                Err(_) => break,
            }
        }
        if timed_out || status.is_none() {
            self.terminate(true);
            let grace = Instant::now() + REAP_GRACE;
            while Instant::now() < grace {
                match self.child.try_wait() {
                    Ok(Some(st)) => {
                        self.reaped.store(true, Ordering::SeqCst);
                        status = Some(st);
                        break;
                    }
                    Ok(None) => std::thread::sleep(POLL_INTERVAL),
                    Err(_) => break,
                }
            }
        }
        let code = match &status {
            Some(st) => exit_code(st),
            None => 137,
        };
        (if timed_out { 124 } else { code }, timed_out)
    }

    fn kill_all(&mut self) {
        self.terminate(false);
    }

    fn killer(&self) -> Option<Killer> {
        let pid = self.pid;
        let unit = self.unit.clone();
        let reaped = Arc::clone(&self.reaped);
        Some(Arc::new(move || {
            // The scope kill is always safe and idempotent (systemctl reports
            // a missing/finished unit as an ignored error). The group kill is
            // skipped once the main child has been reaped.
            if !reaped.load(Ordering::SeqCst) {
                kill_process_group(pid);
            }
            if let Some(unit) = &unit {
                // SAFETY: getuid takes no pointers and cannot fail.
                let uid = unsafe { libc::getuid() };
                kill_scope(unit, uid);
            }
        }))
    }
}

impl Drop for LinuxChild {
    fn drop(&mut self) {
        self.terminate(false);
    }
}
