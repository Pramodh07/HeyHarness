//! Sandbox abstraction. A `Sandbox` launches a process with its scrubbed
//! environment; `exec` drives it, reads its pipes through the capper and
//! returns an `ExecResult`.
//!
//! Two backends exist behind the same trait: the Windows job-object/user
//! backend (`sandbox/windows.rs`) and the Linux bubblewrap backend used
//! inside a dedicated WSL2 distro (`sandbox/linux.rs`).

use crate::cap::{HeadTail, Spiller};
use crate::error::Result;
use std::collections::HashMap;
use std::fs::File;
use std::io::Read;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Instant;

#[cfg(target_os = "linux")]
mod linux;
#[cfg(any(target_os = "linux", test))]
#[cfg_attr(not(target_os = "linux"), allow(dead_code))]
pub mod linux_plan;
#[cfg(not(any(windows, target_os = "linux")))]
mod unsupported;
#[cfg(windows)]
mod windows;

#[cfg(windows)]
pub use windows::OsSandbox;

#[cfg(target_os = "linux")]
pub use linux::{BwrapSandbox, IdentitySandbox, validate_workspace};

#[cfg(not(any(windows, target_os = "linux")))]
pub use unsupported::OsSandbox;

/// Resource limits applied to every spawned process tree.
#[derive(Debug, Clone)]
pub struct Limits {
    /// Max processes alive in the job at once.
    pub max_processes: u32,
    /// Max committed memory for the whole job.
    pub job_memory_bytes: usize,
    /// CPU time limit per process (user time), milliseconds.
    pub process_cpu_ms: u64,
}

impl Default for Limits {
    fn default() -> Self {
        Self {
            max_processes: 128,
            job_memory_bytes: 4 * 1024 * 1024 * 1024,
            process_cpu_ms: 10 * 60 * 1000,
        }
    }
}

pub struct SpawnSpec<'a> {
    pub program: &'a Path,
    /// Windows command line (one string, quoted for the MSVC parser).
    pub cmdline: &'a str,
    /// Unix argv (without argv[0]); the Windows backend ignores it.
    pub args: &'a [String],
    pub cwd: &'a Path,
    pub env: &'a [(String, String)],
    pub limits: &'a Limits,
}

/// A thread-safe way to terminate a spawned process tree from another thread.
pub type Killer = Arc<dyn Fn() + Send + Sync>;

/// A spawned process tree. Implementations must make `kill_all` reap survivors.
pub trait Child: Send {
    fn pid(&self) -> u32;
    fn take_stdout(&mut self) -> Option<File>;
    fn take_stderr(&mut self) -> Option<File>;
    /// Wait for the main process. On timeout the whole tree is terminated and
    /// `timed_out` is true.
    fn wait(&mut self, timeout_ms: u64) -> (u32, bool);
    /// Terminate anything still alive in the process tree.
    fn kill_all(&mut self);
    /// A handle that kills the tree while `wait` is blocked in another thread.
    fn killer(&self) -> Option<Killer> {
        None
    }
}

pub trait Sandbox: Send + Sync {
    fn name(&self) -> &'static str;
    fn spawn(&self, spec: &SpawnSpec<'_>) -> Result<Box<dyn Child>>;
}

/// Kills registered children when the server shuts down or its stdin closes.
#[derive(Default)]
pub struct ActiveChildren {
    next_id: AtomicU64,
    killers: Mutex<HashMap<u64, Killer>>,
}

impl ActiveChildren {
    pub fn new() -> Self {
        Self::default()
    }

    fn register(&self, killer: Killer) -> ActiveGuard<'_> {
        let id = self.next_id.fetch_add(1, Ordering::Relaxed);
        self.killers
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .insert(id, killer);
        ActiveGuard { registry: self, id }
    }

    fn remove(&self, id: u64) {
        self.killers
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .remove(&id);
    }

    /// Invoke every registered killer without holding the registry lock.
    pub fn kill_all(&self) {
        let killers: Vec<Killer> = self
            .killers
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .values()
            .cloned()
            .collect();
        for killer in killers {
            killer();
        }
    }
}

struct ActiveGuard<'a> {
    registry: &'a ActiveChildren,
    id: u64,
}

impl Drop for ActiveGuard<'_> {
    fn drop(&mut self) {
        self.registry.remove(self.id);
    }
}

/// Launch configuration for one command.
pub struct ExecRequest<'a> {
    pub program: &'a Path,
    /// Windows command line (one string, quoted for the MSVC parser).
    pub cmdline: &'a str,
    /// Unix argv (without argv[0]); the Windows backend ignores it.
    pub args: &'a [String],
    pub cwd: &'a Path,
    pub env: &'a [(String, String)],
    pub timeout_ms: u64,
    /// Byte budget for each captured stream.
    pub limit: usize,
    /// When set, streams that had to be capped keep their full copy here.
    pub spill: Option<&'a Spiller>,
}

pub struct ExecResult {
    pub exit_code: u32,
    pub timed_out: bool,
    pub duration_ms: u64,
    pub pid: u32,
    pub stdout: String,
    pub stderr: String,
    pub stdout_truncated: bool,
    pub stderr_truncated: bool,
    pub output_files: Vec<PathBuf>,
    pub total_bytes: u64,
}

struct StreamResult {
    text: String,
    truncated: bool,
    rel: Option<PathBuf>,
    total: u64,
}

fn drain(mut f: File, limit: usize, spill: Option<&Spiller>) -> StreamResult {
    let mut ht = HeadTail::new(limit);
    let mut sink = spill.and_then(|s| s.create());
    let mut buf = [0u8; 64 * 1024];
    loop {
        match f.read(&mut buf) {
            Ok(0) => break,
            Ok(n) => {
                ht.push(&buf[..n]);
                if let Some((_, _, sf)) = sink.as_mut() {
                    use std::io::Write;
                    let _ = sf.write_all(&buf[..n]);
                }
            }
            Err(e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
            Err(_) => break,
        }
    }
    let truncated = ht.truncated();
    let total = ht.total();
    let mut rel = None;
    if let Some((r, abs, sf)) = sink {
        drop(sf);
        if truncated {
            rel = Some(r);
        } else {
            let _ = std::fs::remove_file(&abs);
        }
    }
    let hint = match &rel {
        Some(r) => format!(
            ", full output at {}",
            r.display().to_string().replace('\\', "/")
        ),
        None if truncated => ", full output was not saved".to_string(),
        None => String::new(),
    };
    StreamResult {
        text: ht.finish(&hint),
        truncated,
        rel,
        total,
    }
}

fn join_reader(h: Option<std::thread::ScopedJoinHandle<'_, StreamResult>>) -> StreamResult {
    match h {
        Some(h) => h.join().unwrap_or_else(|_| StreamResult {
            text: "[hxd: output reader panicked]".into(),
            truncated: false,
            rel: None,
            total: 0,
        }),
        None => StreamResult {
            text: String::new(),
            truncated: false,
            rel: None,
            total: 0,
        },
    }
}

/// Spawn and drain one command to completion. When `active` is given, the
/// child is registered so a shutdown/EOF on another thread can kill it.
pub fn exec(
    sandbox: &dyn Sandbox,
    req: &ExecRequest<'_>,
    active: Option<&ActiveChildren>,
) -> Result<ExecResult> {
    let started = Instant::now();
    let limits = Limits::default();
    let spec = SpawnSpec {
        program: req.program,
        cmdline: req.cmdline,
        args: req.args,
        cwd: req.cwd,
        env: req.env,
        limits: &limits,
    };
    let mut child = sandbox.spawn(&spec)?;
    let _guard = active.and_then(|registry| child.killer().map(|killer| registry.register(killer)));
    let pid = child.pid();
    let stdout = child.take_stdout();
    let stderr = child.take_stderr();
    let limit = req.limit;
    let spill = req.spill;

    let (out_res, err_res, exit_code, timed_out) = std::thread::scope(|scope| {
        let out_t = stdout.map(|f| scope.spawn(move || drain(f, limit, spill)));
        let err_t = stderr.map(|f| scope.spawn(move || drain(f, limit, spill)));
        let (exit_code, timed_out) = child.wait(req.timeout_ms);
        // Reap anything the command left behind, then close the job so any
        // surviving pipe holders disappear and the readers can finish.
        child.kill_all();
        drop(child);
        (join_reader(out_t), join_reader(err_t), exit_code, timed_out)
    });

    let mut output_files = Vec::new();
    if let Some(rel) = &out_res.rel {
        output_files.push(rel.clone());
    }
    if let Some(rel) = &err_res.rel {
        if !output_files.contains(rel) {
            output_files.push(rel.clone());
        }
    }

    Ok(ExecResult {
        exit_code: if timed_out { 124 } else { exit_code },
        timed_out,
        duration_ms: started.elapsed().as_millis() as u64,
        pid,
        stdout: out_res.text,
        stderr: err_res.text,
        stdout_truncated: out_res.truncated,
        stderr_truncated: err_res.truncated,
        output_files,
        total_bytes: out_res.total + err_res.total,
    })
}

/// Select the Windows sandbox backend: `Some((user, password))` launches as
/// the dedicated user; `None` is the same-user identity backend for dev/tests.
/// On Linux this returns the unconfined identity backend (dev/tests only);
/// the sandboxed bubblewrap backend is constructed by `main` explicitly.
#[cfg(windows)]
pub fn os_sandbox(creds: Option<(String, String)>) -> Arc<dyn Sandbox> {
    Arc::new(OsSandbox::new(creds))
}

#[cfg(target_os = "linux")]
pub fn os_sandbox(_creds: Option<(String, String)>) -> Arc<dyn Sandbox> {
    Arc::new(IdentitySandbox::new())
}

#[cfg(not(any(windows, target_os = "linux")))]
pub fn os_sandbox(creds: Option<(String, String)>) -> Arc<dyn Sandbox> {
    Arc::new(OsSandbox::new(creds))
}
