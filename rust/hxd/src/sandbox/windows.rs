//! Windows sandbox backend: creates the process suspended, puts it in a job
//! object (kill-on-close, process/memory/CPU limits), optionally under a
//! dedicated low-privilege user via `CreateProcessWithLogonW`, then resumes it.

use super::{Child, Killer, Limits, Sandbox, SpawnSpec};
use crate::error::{Error, Result};
use crate::win::{self, OwnedHandle};
use std::ffi::c_void;
use std::fs::File;
use std::os::windows::io::{FromRawHandle, RawHandle};
use std::ptr::{null, null_mut};
use std::sync::Arc;

use windows_sys::Win32::Foundation::{HANDLE, TRUE, WAIT_OBJECT_0, WAIT_TIMEOUT};
use windows_sys::Win32::Security::SECURITY_ATTRIBUTES;
use windows_sys::Win32::System::JobObjects::{
    AssignProcessToJobObject, CreateJobObjectW, JOB_OBJECT_LIMIT_ACTIVE_PROCESS,
    JOB_OBJECT_LIMIT_JOB_MEMORY, JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE, JOB_OBJECT_LIMIT_PROCESS_TIME,
    JOBOBJECT_EXTENDED_LIMIT_INFORMATION, JobObjectExtendedLimitInformation,
    SetInformationJobObject, TerminateJobObject,
};
use windows_sys::Win32::System::Pipes::CreatePipe;
use windows_sys::Win32::System::Threading::{
    CREATE_NEW_PROCESS_GROUP, CREATE_NO_WINDOW, CREATE_SUSPENDED, CREATE_UNICODE_ENVIRONMENT,
    CreateProcessW, CreateProcessWithLogonW, GetExitCodeProcess, PROCESS_INFORMATION, ResumeThread,
    STARTF_USESHOWWINDOW, STARTF_USESTDHANDLES, STARTUPINFOW, TerminateProcess,
    WaitForSingleObject,
};

pub struct OsSandbox {
    creds: Option<(String, String)>,
}

impl OsSandbox {
    pub fn new(creds: Option<(String, String)>) -> Self {
        Self { creds }
    }
}

impl Sandbox for OsSandbox {
    fn name(&self) -> &'static str {
        if self.creds.is_some() {
            "windows-sandbox-user"
        } else {
            "windows-identity"
        }
    }

    fn spawn(&self, spec: &SpawnSpec<'_>) -> Result<Box<dyn Child>> {
        let sa = SECURITY_ATTRIBUTES {
            nLength: std::mem::size_of::<SECURITY_ATTRIBUTES>() as u32,
            lpSecurityDescriptor: null_mut(),
            bInheritHandle: TRUE,
        };
        let (out_r, out_w) = make_pipe(&sa)?;
        let (err_r, err_w) = make_pipe(&sa)?;

        // stdin: NUL device, inheritable.
        let nul_path = win::wide("NUL");
        // SAFETY: `nul_path` is NUL-terminated, `sa` is a live local, and the
        // remaining pointer arguments are null as CreateFileW expects.
        let nul = unsafe {
            win::CreateFileW(
                nul_path.as_ptr(),
                win::GENERIC_READ | win::GENERIC_WRITE,
                win::FILE_SHARE_READ | win::FILE_SHARE_WRITE,
                &sa,
                win::OPEN_EXISTING,
                win::FILE_ATTRIBUTE_NORMAL,
                null_mut(),
            )
        };
        if nul == win::INVALID_HANDLE_VALUE || nul.is_null() {
            return Err(Error::failed(format!(
                "cannot open NUL device: {}",
                win::last_error_text()
            )));
        }
        let nul = OwnedHandle::new(nul);

        // SAFETY: STARTUPINFOW is a plain-old-data struct; zeroed is valid
        // before the required fields below are filled in.
        let mut si: STARTUPINFOW = unsafe { std::mem::zeroed() };
        si.cb = std::mem::size_of::<STARTUPINFOW>() as u32;
        si.dwFlags = STARTF_USESTDHANDLES | STARTF_USESHOWWINDOW;
        si.wShowWindow = 0; // SW_HIDE
        si.hStdInput = nul.raw();
        si.hStdOutput = out_w.raw();
        si.hStdError = err_w.raw();

        let mut block = env_block(spec.env);
        let mut cmdline = win::wide(spec.cmdline);
        let app = win::wide(&spec.program.to_string_lossy());
        let cwd = win::wide(&spec.cwd.to_string_lossy());
        let flags = CREATE_SUSPENDED
            | CREATE_NO_WINDOW
            | CREATE_UNICODE_ENVIRONMENT
            | CREATE_NEW_PROCESS_GROUP;

        // SAFETY: PROCESS_INFORMATION is a plain-old-data struct and a valid
        // out-parameter for both CreateProcess variants.
        let mut pi: PROCESS_INFORMATION = unsafe { std::mem::zeroed() };
        // SAFETY: all strings and the environment block are NUL-terminated /
        // double-NUL-terminated and outlive the call; `si` references live
        // inheritable handles; `pi` is a valid out-pointer. The password buffer
        // is passed only to the OS and is never logged.
        let ok = unsafe {
            match &self.creds {
                Some((user, password)) => {
                    let wuser = win::wide(user);
                    let wpass = win::wide(password);
                    CreateProcessWithLogonW(
                        wuser.as_ptr(),
                        null(),
                        wpass.as_ptr(),
                        0, // no profile load; HOME/USERPROFILE come from our env block
                        app.as_ptr(),
                        cmdline.as_mut_ptr(),
                        flags,
                        block.as_mut_ptr() as *const c_void,
                        cwd.as_ptr(),
                        &si,
                        &mut pi,
                    )
                }
                None => CreateProcessW(
                    app.as_ptr(),
                    cmdline.as_mut_ptr(),
                    null(),
                    null(),
                    TRUE,
                    flags,
                    block.as_mut_ptr() as *const c_void,
                    cwd.as_ptr(),
                    &si,
                    &mut pi,
                ),
            }
        };
        // Capture the error before any handle is closed (closing resets it).
        let spawn_err = win::last_error_text();
        // Parent copies of the child's ends are no longer needed.
        drop(out_w);
        drop(err_w);
        drop(nul);
        if ok == 0 {
            return Err(Error::failed(format!(
                "failed to start process as {}: {spawn_err}",
                self.name()
            )));
        }

        let process = OwnedHandle::new(pi.hProcess);
        let thread = OwnedHandle::new(pi.hThread);

        // Put the suspended process in its own job before it runs any code.
        // SAFETY: both arguments are null, which asks for an unnamed job with
        // default security.
        let job_raw = unsafe { CreateJobObjectW(null(), null()) };
        if job_raw.is_null() {
            let e = win::last_error_text();
            // SAFETY: `process.raw()` is a live handle to the suspended child.
            unsafe {
                TerminateProcess(process.raw(), 1);
            }
            return Err(Error::failed(format!("CreateJobObjectW failed: {e}")));
        }
        let job = Arc::new(OwnedHandle::new(job_raw));
        if let Err(e) = apply_limits(job.raw(), spec.limits) {
            // SAFETY: `process.raw()` is a live handle to the suspended child.
            unsafe {
                TerminateProcess(process.raw(), 1);
            }
            return Err(e);
        }
        // SAFETY: both `job` and `process` are live handles owned by this
        // function; the child is suspended so it cannot race the assignment.
        if unsafe { AssignProcessToJobObject(job.raw(), process.raw()) } == 0 {
            let e = win::last_error_text();
            // SAFETY: `process.raw()` is a live handle to the suspended child.
            unsafe {
                TerminateProcess(process.raw(), 1);
            }
            return Err(Error::failed(format!(
                "AssignProcessToJobObject failed: {e} (is hxd already inside a non-nestable job?)"
            )));
        }
        // SAFETY: `thread` is the live primary thread of the suspended child.
        if unsafe { ResumeThread(thread.raw()) } == u32::MAX {
            let e = win::last_error_text();
            // SAFETY: `process.raw()` is a live handle to the suspended child.
            unsafe {
                TerminateProcess(process.raw(), 1);
            }
            return Err(Error::failed(format!("ResumeThread failed: {e}")));
        }

        Ok(Box::new(WinChild {
            process,
            thread: Some(thread),
            job,
            stdout: Some(out_r),
            stderr: Some(err_r),
            pid: pi.dwProcessId,
        }))
    }
}

fn make_pipe(sa: &SECURITY_ATTRIBUTES) -> Result<(OwnedHandle, OwnedHandle)> {
    let mut r: HANDLE = null_mut();
    let mut w: HANDLE = null_mut();
    // SAFETY: both out-pointers are valid locals; `sa` makes the handles inheritable.
    if unsafe { CreatePipe(&mut r, &mut w, sa, 0) } == 0 {
        return Err(Error::failed(format!(
            "CreatePipe failed: {}",
            win::last_error_text()
        )));
    }
    // The read end stays in hxd; only the write end is inherited by the child.
    // SAFETY: `r` is a live pipe handle just returned by CreatePipe.
    unsafe {
        win::SetHandleInformation(r, win::HANDLE_FLAG_INHERIT, 0);
    }
    Ok((OwnedHandle::new(r), OwnedHandle::new(w)))
}

fn apply_limits(job: HANDLE, limits: &Limits) -> Result<()> {
    let base = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        | JOB_OBJECT_LIMIT_ACTIVE_PROCESS
        | JOB_OBJECT_LIMIT_JOB_MEMORY;
    let cpu_ticks = (limits.process_cpu_ms as i64).saturating_mul(10_000);
    // SAFETY: JOBOBJECT_EXTENDED_LIMIT_INFORMATION is plain-old-data; zeroed
    // is a valid base before fields are set.
    let mut info: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = unsafe { std::mem::zeroed() };
    info.BasicLimitInformation.LimitFlags = base | JOB_OBJECT_LIMIT_PROCESS_TIME;
    info.BasicLimitInformation.ActiveProcessLimit = limits.max_processes;
    info.BasicLimitInformation.PerProcessUserTimeLimit = cpu_ticks;
    info.JobMemoryLimit = limits.job_memory_bytes;
    let size = std::mem::size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32;
    // SAFETY: `job` is a live job handle and `info` is valid for `size` bytes.
    let ok = unsafe {
        SetInformationJobObject(
            job,
            JobObjectExtendedLimitInformation,
            &info as *const _ as *const c_void,
            size,
        )
    };
    if ok != 0 {
        return Ok(());
    }
    // CPU-time limits are unsupported on some SKUs; everything else is mandatory.
    info.BasicLimitInformation.LimitFlags = base;
    // SAFETY: `job` is a live job handle and `info` is valid for `size` bytes.
    let ok = unsafe {
        SetInformationJobObject(
            job,
            JobObjectExtendedLimitInformation,
            &info as *const _ as *const c_void,
            size,
        )
    };
    if ok == 0 {
        return Err(Error::failed(format!(
            "SetInformationJobObject failed: {}",
            win::last_error_text()
        )));
    }
    Ok(())
}

fn env_block(vars: &[(String, String)]) -> Vec<u16> {
    let mut sorted: Vec<&(String, String)> = vars.iter().collect();
    sorted.sort_by_key(|(k, _)| k.to_ascii_uppercase());
    let mut out: Vec<u16> = Vec::new();
    for (k, v) in sorted {
        out.extend(k.encode_utf16());
        out.push(b'=' as u16);
        out.extend(v.encode_utf16());
        out.push(0);
    }
    out.push(0);
    out
}

struct WinChild {
    process: OwnedHandle,
    thread: Option<OwnedHandle>,
    job: Arc<OwnedHandle>,
    stdout: Option<OwnedHandle>,
    stderr: Option<OwnedHandle>,
    pid: u32,
}

fn to_file(h: OwnedHandle) -> File {
    let raw = h.into_raw();
    // SAFETY: `h` was a live owned handle and `into_raw` transfers ownership
    // to the File exactly once.
    unsafe { File::from_raw_handle(raw as RawHandle) }
}

impl Child for WinChild {
    fn pid(&self) -> u32 {
        self.pid
    }

    fn take_stdout(&mut self) -> Option<File> {
        self.stdout.take().map(to_file)
    }

    fn take_stderr(&mut self) -> Option<File> {
        self.stderr.take().map(to_file)
    }

    fn wait(&mut self, timeout_ms: u64) -> (u32, bool) {
        let ms = timeout_ms.min(u32::MAX as u64 - 1) as u32;
        // SAFETY: `self.process` is a live process handle owned by this child.
        let w = unsafe { WaitForSingleObject(self.process.raw(), ms) };
        let mut timed_out = false;
        if w == WAIT_TIMEOUT {
            timed_out = true;
            // Killing the job also kills grandchildren.
            // SAFETY: `self.job` and `self.process` are live owned handles.
            unsafe {
                TerminateJobObject(self.job.raw(), 124);
                WaitForSingleObject(self.process.raw(), 10_000);
            }
        } else if w != WAIT_OBJECT_0 {
            // Unexpected wait failure: do not leave the process running.
            // SAFETY: `self.job` and `self.process` are live owned handles.
            unsafe {
                TerminateJobObject(self.job.raw(), 125);
                WaitForSingleObject(self.process.raw(), 5_000);
            }
        }
        let mut code: u32 = 1;
        // SAFETY: `self.process` is a live process handle and `code` is valid.
        unsafe {
            GetExitCodeProcess(self.process.raw(), &mut code);
        }
        (code, timed_out)
    }

    fn kill_all(&mut self) {
        // SAFETY: `self.job` is a live job handle owned by this child.
        unsafe {
            TerminateJobObject(self.job.raw(), 137);
        }
    }

    fn killer(&self) -> Option<Killer> {
        let job = Arc::clone(&self.job);
        Some(Arc::new(move || {
            // SAFETY: `job` is a live job handle kept alive by this closure.
            unsafe {
                TerminateJobObject(job.raw(), 137);
            }
        }))
    }
}

impl Drop for WinChild {
    fn drop(&mut self) {
        // SAFETY: `self.job` is a live job handle; kill-on-close also handles
        // anything still alive when the job handle is closed right after.
        unsafe {
            TerminateJobObject(self.job.raw(), 137);
        }
        self.thread.take();
    }
}
