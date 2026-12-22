//! Thin, auditable wrappers over the Win32 APIs `hxd` uses. Everything that
//! touches FFI lives in this file or `sandbox/windows.rs`.

#![cfg(windows)]

use std::ffi::{OsStr, c_void};
use std::os::windows::ffi::OsStrExt;
use std::ptr::{null, null_mut};

pub use windows_sys::Win32::Foundation::{
    CloseHandle, FILETIME, GENERIC_READ, GENERIC_WRITE, GetLastError, HANDLE, HANDLE_FLAG_INHERIT,
    INVALID_HANDLE_VALUE, SetHandleInformation, TRUE, WAIT_OBJECT_0, WAIT_TIMEOUT,
};
pub use windows_sys::Win32::Storage::FileSystem::{
    CREATE_NEW, CreateFileW, FILE_ATTRIBUTE_NORMAL, FILE_FLAG_BACKUP_SEMANTICS, FILE_SHARE_DELETE,
    FILE_SHARE_READ, FILE_SHARE_WRITE, GetFinalPathNameByHandleW, MOVEFILE_REPLACE_EXISTING,
    MoveFileExW, OPEN_EXISTING,
};

use windows_sys::Win32::NetworkManagement::NetManagement::{
    NetApiBufferFree, NetUserAdd, NetUserDel, NetUserGetInfo, UF_DONT_EXPIRE_PASSWD, UF_SCRIPT,
    USER_INFO_1, USER_PRIV_USER,
};
use windows_sys::Win32::Security::Credentials::{
    CRED_PERSIST_LOCAL_MACHINE, CRED_TYPE_GENERIC, CREDENTIALW, CredDeleteW, CredFree, CredReadW,
    CredWriteW,
};
use windows_sys::Win32::Security::Cryptography::{
    BCRYPT_USE_SYSTEM_PREFERRED_RNG, BCryptGenRandom,
};
use windows_sys::Win32::Security::{
    GetTokenInformation, TOKEN_ELEVATION, TOKEN_QUERY, TokenElevation,
};
use windows_sys::Win32::System::Threading::{GetCurrentProcess, OpenProcessToken};

/// Credential Manager target under which the sandbox identity is stored.
pub const CRED_TARGET: &str = "hxd/sandbox";

const NERR_SUCCESS: u32 = 0;
const NERR_USER_NOT_FOUND: u32 = 2221;
const NERR_USER_EXISTS: u32 = 2224;

/// Null-terminated UTF-16.
pub fn wide(s: &str) -> Vec<u16> {
    OsStr::new(s)
        .encode_wide()
        .chain(std::iter::once(0))
        .collect()
}

pub fn last_error() -> u32 {
    // SAFETY: `GetLastError` has no preconditions.
    unsafe { GetLastError() }
}

pub fn last_error_text() -> String {
    let e = last_error();
    format!(
        "win32 error {e}: {}",
        std::io::Error::from_raw_os_error(e as i32)
    )
}

/// Owned Win32 handle. `INVALID_HANDLE_VALUE` is treated as empty because some
/// APIs return it instead of NULL on failure.
pub struct OwnedHandle(HANDLE);

// SAFETY: a kernel handle is an opaque process-owned value; moving ownership
// to another thread does not alias any Rust memory.
unsafe impl Send for OwnedHandle {}

// SAFETY: the handle value is immutable and Win32 handle operations
// (`TerminateJobObject`, `WaitForSingleObject`, ...) may be called from any
// thread; `CloseHandle` only runs in `Drop` once the last `Arc` is gone.
unsafe impl Sync for OwnedHandle {}

impl OwnedHandle {
    pub fn new(h: HANDLE) -> Self {
        Self(h)
    }
    pub fn raw(&self) -> HANDLE {
        self.0
    }
    pub fn into_raw(self) -> HANDLE {
        let h = self.0;
        std::mem::forget(self);
        h
    }
}

impl Drop for OwnedHandle {
    fn drop(&mut self) {
        if !self.0.is_null() && self.0 != INVALID_HANDLE_VALUE {
            // SAFETY: `self.0` is a live, owned handle and is closed exactly once.
            unsafe {
                CloseHandle(self.0);
            }
        }
    }
}

/// Convert a NUL-terminated UTF-16 buffer (as returned by the shell APIs) into
/// a String, without reading past the terminator.
///
/// # Safety
///
/// `ptr` must be null or point to a NUL-terminated UTF-16 buffer that stays
/// valid for the duration of the call.
pub unsafe fn from_wide_ptr(ptr: *const u16) -> String {
    if ptr.is_null() {
        return String::new();
    }
    let mut len = 0usize;
    // SAFETY: the caller guarantees a terminated buffer; we stop at the first NUL.
    unsafe {
        while *ptr.add(len) != 0 {
            len += 1;
        }
        String::from_utf16_lossy(std::slice::from_raw_parts(ptr, len))
    }
}

/// True when the current process runs with an elevated token.
pub fn is_elevated() -> bool {
    // SAFETY: buffers are valid locals; `token` is closed before returning.
    unsafe {
        let mut token: HANDLE = null_mut();
        if OpenProcessToken(GetCurrentProcess(), TOKEN_QUERY, &mut token) == 0 {
            return false;
        }
        let mut elev = TOKEN_ELEVATION { TokenIsElevated: 0 };
        let mut len = 0u32;
        let ok = GetTokenInformation(
            token,
            TokenElevation,
            &mut elev as *mut TOKEN_ELEVATION as *mut c_void,
            std::mem::size_of::<TOKEN_ELEVATION>() as u32,
            &mut len,
        );
        CloseHandle(token);
        ok != 0 && elev.TokenIsElevated != 0
    }
}

/// Cryptographically random ASCII string (for the generated sandbox password).
pub fn random_password(len: usize) -> Result<String, String> {
    const ALPHABET: &[u8] = b"ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789-_";
    let mut bytes = vec![0u8; len];
    // SAFETY: `bytes` is valid for writes of its own length; no algorithm
    // handle is supplied with BCRYPT_USE_SYSTEM_PREFERRED_RNG.
    let ok = unsafe {
        BCryptGenRandom(
            null_mut(),
            bytes.as_mut_ptr(),
            bytes.len() as u32,
            BCRYPT_USE_SYSTEM_PREFERRED_RNG,
        )
    };
    if ok < 0 {
        return Err(format!("BCryptGenRandom failed: {ok}"));
    }
    Ok(bytes
        .iter()
        .map(|b| ALPHABET[*b as usize % ALPHABET.len()] as char)
        .collect())
}

// ---------------------------------------------------------------------------
// Credential Manager
// ---------------------------------------------------------------------------

pub fn cred_store(username: &str, secret: &str) -> Result<(), String> {
    let mut target = wide(CRED_TARGET);
    let mut user = wide(username);
    let mut blob = secret.as_bytes().to_vec();
    let cred = CREDENTIALW {
        Flags: 0,
        Type: CRED_TYPE_GENERIC,
        TargetName: target.as_mut_ptr(),
        Comment: null_mut(),
        LastWritten: FILETIME {
            dwLowDateTime: 0,
            dwHighDateTime: 0,
        },
        CredentialBlobSize: blob.len() as u32,
        CredentialBlob: blob.as_mut_ptr(),
        Persist: CRED_PERSIST_LOCAL_MACHINE,
        AttributeCount: 0,
        Attributes: null_mut(),
        TargetAlias: null_mut(),
        UserName: user.as_mut_ptr(),
    };
    // SAFETY: every pointer in `cred` refers to a live local buffer that
    // outlives the call.
    if unsafe { CredWriteW(&cred, 0) } == 0 {
        return Err(format!("CredWriteW failed ({})", last_error_text()));
    }
    Ok(())
}

/// Load `(username, password)` from Credential Manager. `Ok(None)` when absent.
pub fn cred_load() -> Result<Option<(String, String)>, String> {
    let target = wide(CRED_TARGET);
    let mut pcred: *mut CREDENTIALW = null_mut();
    // SAFETY: `target` is NUL-terminated and `pcred` is a valid out-pointer.
    if unsafe { CredReadW(target.as_ptr(), CRED_TYPE_GENERIC, 0, &mut pcred) } == 0 {
        let err = last_error();
        if err == windows_sys::Win32::Foundation::ERROR_NOT_FOUND {
            return Ok(None);
        }
        return Err(format!("CredReadW failed (win32 error {err})"));
    }
    // SAFETY: on success CredReadW returned an owned, valid CREDENTIALW.
    let cred = unsafe { &*pcred };
    let secret = if cred.CredentialBlob.is_null() || cred.CredentialBlobSize == 0 {
        String::new()
    } else {
        // SAFETY: CredReadW guarantees `CredentialBlobSize` readable bytes.
        let bytes = unsafe {
            std::slice::from_raw_parts(cred.CredentialBlob, cred.CredentialBlobSize as usize)
        };
        String::from_utf8_lossy(bytes).into_owned()
    };
    // SAFETY: `cred.UserName` is a NUL-terminated string owned by the credential.
    let username = unsafe { from_wide_ptr(cred.UserName) };
    // SAFETY: `cred` was allocated by CredReadW and is freed exactly once.
    unsafe {
        CredFree(pcred as *const c_void);
    }
    Ok(Some((username, secret)))
}

pub fn cred_delete() -> Result<(), String> {
    let target = wide(CRED_TARGET);
    // SAFETY: `target` is a NUL-terminated UTF-16 string.
    if unsafe { CredDeleteW(target.as_ptr(), CRED_TYPE_GENERIC, 0) } == 0 {
        let err = last_error();
        if err != windows_sys::Win32::Foundation::ERROR_NOT_FOUND {
            return Err(format!("CredDeleteW failed (win32 error {err})"));
        }
    }
    Ok(())
}

// ---------------------------------------------------------------------------
// Local user accounts
// ---------------------------------------------------------------------------

pub fn user_exists(name: &str) -> Result<bool, String> {
    let mut wname = wide(name);
    let mut buf: *mut u8 = null_mut();
    // SAFETY: `wname` is NUL-terminated and `buf` is a valid out-pointer.
    let rc = unsafe { NetUserGetInfo(null(), wname.as_mut_ptr(), 0, &mut buf) };
    if !buf.is_null() {
        // SAFETY: the buffer was allocated by NetUserGetInfo and is freed once.
        unsafe {
            NetApiBufferFree(buf as *const c_void);
        }
    }
    match rc {
        NERR_SUCCESS => Ok(true),
        NERR_USER_NOT_FOUND => Ok(false),
        other => Err(format!("NetUserGetInfo failed (error {other})")),
    }
}

pub fn user_add(name: &str, password: &str) -> Result<(), String> {
    let mut wname = wide(name);
    let mut wpass = wide(password);
    let mut info = USER_INFO_1 {
        usri1_name: wname.as_mut_ptr(),
        usri1_password: wpass.as_mut_ptr(),
        usri1_password_age: 0,
        usri1_priv: USER_PRIV_USER,
        usri1_home_dir: null_mut(),
        usri1_comment: null_mut(),
        usri1_flags: UF_SCRIPT | UF_DONT_EXPIRE_PASSWD,
        usri1_script_path: null_mut(),
    };
    let mut parm_err = 0u32;
    // SAFETY: `info` and its string pointers reference live locals for the call.
    let rc = unsafe {
        NetUserAdd(
            null(),
            1,
            &mut info as *mut USER_INFO_1 as *const u8,
            &mut parm_err,
        )
    };
    match rc {
        NERR_SUCCESS => Ok(()),
        NERR_USER_EXISTS => Ok(()),
        other => Err(format!(
            "NetUserAdd('{name}') failed (error {other}, bad field {parm_err})"
        )),
    }
}

pub fn user_del(name: &str) -> Result<(), String> {
    let mut wname = wide(name);
    // SAFETY: `wname` is a NUL-terminated UTF-16 string.
    let rc = unsafe { NetUserDel(null(), wname.as_mut_ptr()) };
    match rc {
        NERR_SUCCESS | NERR_USER_NOT_FOUND => Ok(()),
        other => Err(format!("NetUserDel('{name}') failed (error {other})")),
    }
}
