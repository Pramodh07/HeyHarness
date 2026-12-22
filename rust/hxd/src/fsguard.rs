//! Handle-based path containment.
//!
//! The workspace root is resolved once. Every path the tools touch is opened
//! first and then verified *from its own handle*, so symlinks, junctions,
//! 8.3 short names, magic links and `..` are all resolved to the real target
//! before the containment check. The check therefore applies to the object
//! actually opened, not to a name that could be swapped in between.
//!
//! - Windows: `CreateFileW` + `GetFinalPathNameByHandleW`.
//! - Linux: `openat2(RESOLVE_BENEATH | RESOLVE_NO_MAGICLINKS)` relative to the
//!   workspace root fd, then `/proc/self/fd/<fd>` for the final path.
//! - Other platforms: canonicalize (no sandbox backend uses them).

use crate::error::{Error, Result};
use std::path::{Path, PathBuf};

/// Strip the Win32 verbatim prefix (`\\?\`, `\\?\UNC\`) for display.
pub fn strip_verbatim(p: &Path) -> PathBuf {
    strip_verbatim_str(&p.to_string_lossy())
}

pub fn strip_verbatim_str(s: &str) -> PathBuf {
    if let Some(rest) = s.strip_prefix(r"\\?\UNC\") {
        PathBuf::from(format!(r"\\{rest}"))
    } else if let Some(rest) = s.strip_prefix(r"\\?\").or_else(|| s.strip_prefix(r"\\.\")) {
        PathBuf::from(rest)
    } else {
        PathBuf::from(s)
    }
}

/// True when `candidate` is `root` or lies beneath it (after normalisation).
#[cfg(windows)]
pub fn inside(root: &Path, candidate: &Path) -> bool {
    let root = strip_verbatim(root).to_string_lossy().to_lowercase();
    let cand = strip_verbatim(candidate).to_string_lossy().to_lowercase();
    let root = root.trim_end_matches(['\\', '/']);
    let cand = cand.trim_end_matches(['\\', '/']);
    if root.is_empty() {
        return false;
    }
    if cand == root {
        return true;
    }
    match cand.strip_prefix(root) {
        Some(rest) => rest.starts_with(['\\', '/']),
        None => false,
    }
}

#[cfg(not(windows))]
pub fn inside(root: &Path, candidate: &Path) -> bool {
    candidate.starts_with(root)
}

#[cfg(windows)]
mod imp {
    use super::*;
    use crate::win::{
        self, CreateFileW, FILE_FLAG_BACKUP_SEMANTICS, FILE_SHARE_DELETE, FILE_SHARE_READ,
        FILE_SHARE_WRITE, GENERIC_READ, GetFinalPathNameByHandleW, OPEN_EXISTING, OwnedHandle,
    };
    use std::fs::File;
    use std::io::{self, Write};
    use std::os::windows::io::FromRawHandle;
    use std::sync::atomic::{AtomicU64, Ordering};

    fn final_path(handle: win::HANDLE) -> Result<PathBuf> {
        let mut buf = vec![0u16; 260];
        loop {
            // SAFETY: `handle` is a live handle owned by the caller and `buf`
            // is valid for writes of `buf.len()` UTF-16 units.
            let n =
                unsafe { GetFinalPathNameByHandleW(handle, buf.as_mut_ptr(), buf.len() as u32, 0) };
            if n == 0 {
                return Err(Error::failed(format!(
                    "GetFinalPathNameByHandleW failed: {}",
                    win::last_error_text()
                )));
            }
            let n = n as usize;
            if n < buf.len() {
                buf.truncate(n);
                let s = String::from_utf16_lossy(&buf);
                return Ok(strip_verbatim_str(&s));
            }
            buf.resize(n + 1, 0);
        }
    }

    fn open_raw(path: &Path, access: u32, flags: u32) -> Result<OwnedHandle> {
        let wide = win::wide(&path.to_string_lossy());
        // SAFETY: `wide` is NUL-terminated and stays alive for the call; all
        // other pointer arguments are null, which CreateFileW accepts.
        let h = unsafe {
            CreateFileW(
                wide.as_ptr(),
                access,
                FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                std::ptr::null(),
                OPEN_EXISTING,
                flags,
                std::ptr::null_mut(),
            )
        };
        if h == win::INVALID_HANDLE_VALUE || h.is_null() {
            return Err(Error::failed(format!(
                "cannot open {}: {}",
                path.display(),
                win::last_error_text()
            )));
        }
        Ok(OwnedHandle::new(h))
    }

    /// Resolve an existing path to its real, verbatim-free location and require
    /// it to be inside `root`. Accepts files and directories.
    pub fn resolve_checked(root: &Path, joined: &Path) -> Result<PathBuf> {
        // Access 0 + FILE_FLAG_BACKUP_SEMANTICS opens files and directories
        // alike; we only need a handle to ask for its final name.
        let h = open_raw(joined, 0, FILE_FLAG_BACKUP_SEMANTICS)?;
        let final_path = final_path(h.raw())?;
        if !inside(root, &final_path) {
            return Err(Error::denied(format!(
                "path resolves outside the workspace: {}",
                joined.display()
            )));
        }
        Ok(final_path)
    }

    /// Open a regular file for reading and verify the opened object itself is
    /// inside `root`.
    pub fn open_checked(root: &Path, joined: &Path) -> Result<(File, PathBuf)> {
        let h = open_raw(joined, GENERIC_READ, 0)?;
        let final_path = final_path(h.raw())?;
        if !inside(root, &final_path) {
            // Drop the handle; the caller never sees the File.
            return Err(Error::denied(format!(
                "path resolves outside the workspace: {}",
                joined.display()
            )));
        }
        // SAFETY: `h` is a live handle whose ownership is moved into the File
        // exactly once; `OwnedHandle` forgets itself in `into_raw`.
        let file = unsafe { File::from_raw_handle(h.into_raw()) };
        Ok((file, final_path))
    }

    /// Canonicalise the workspace root through a directory handle.
    pub fn canonical_root(root: &Path) -> Result<PathBuf> {
        let h = open_raw(root, 0, FILE_FLAG_BACKUP_SEMANTICS)?;
        final_path(h.raw())
    }

    /// Atomically replace `target` with `temp` (same directory).
    ///
    /// Windows returns a transient access/sharing error when another process
    /// (indexer, antivirus, a concurrent reader) holds the destination open
    /// at the instant of the rename, so retry those briefly.
    fn rename_replace(temp: &Path, target: &Path) -> Result<()> {
        const ERROR_ACCESS_DENIED: u32 = 5;
        const ERROR_SHARING_VIOLATION: u32 = 32;
        const ERROR_LOCK_VIOLATION: u32 = 33;
        const ATTEMPTS: u32 = 40;

        let wt = win::wide(&temp.to_string_lossy());
        let wg = win::wide(&target.to_string_lossy());
        let mut last_err = 0u32;
        for attempt in 0..ATTEMPTS {
            // SAFETY: both buffers are NUL-terminated and outlive the call.
            let ok = unsafe {
                win::MoveFileExW(wt.as_ptr(), wg.as_ptr(), win::MOVEFILE_REPLACE_EXISTING)
            };
            if ok != 0 {
                return Ok(());
            }
            last_err = win::last_error();
            if !matches!(
                last_err,
                ERROR_ACCESS_DENIED | ERROR_SHARING_VIOLATION | ERROR_LOCK_VIOLATION
            ) {
                break;
            }
            std::thread::sleep(std::time::Duration::from_millis(
                5 + (attempt as u64 % 8) * 5,
            ));
        }
        Err(Error::failed(format!(
            "rename {} -> {} failed after retries: {}",
            temp.display(),
            target.display(),
            std::io::Error::from_raw_os_error(last_err as i32)
        )))
    }

    /// Write `bytes` to a uniquely named temp file next to `target` and
    /// replace the target atomically.
    pub fn write_atomic(root: &Path, target: &Path, bytes: &[u8]) -> Result<()> {
        let parent = target
            .parent()
            .ok_or_else(|| Error::failed("target has no parent directory"))?;
        // Re-verify the destination directory through its own handle.
        let parent_final = resolve_checked(root, parent)?;
        let name = target
            .file_name()
            .ok_or_else(|| Error::failed("target has no file name"))?;
        let target = parent_final.join(name);

        static SEQ: AtomicU64 = AtomicU64::new(0);
        let tmp = parent_final.join(format!(
            ".hx-edit-{}-{}.tmp",
            std::process::id(),
            SEQ.fetch_add(1, Ordering::Relaxed)
        ));

        let written: io::Result<()> = (|| {
            let mut f = std::fs::OpenOptions::new()
                .write(true)
                .create_new(true)
                .open(&tmp)?;
            f.write_all(bytes)?;
            Ok(())
        })();
        if let Err(e) = written {
            let _ = std::fs::remove_file(&tmp);
            return Err(Error::failed(format!("cannot write temp file: {e}")));
        }
        if let Err(e) = rename_replace(&tmp, &target) {
            let _ = std::fs::remove_file(&tmp);
            return Err(e);
        }
        Ok(())
    }
}

#[cfg(target_os = "linux")]
mod imp {
    use super::*;
    use std::ffi::CString;
    use std::fs::File;
    use std::io::{self, Write};
    use std::os::fd::{AsRawFd, FromRawFd, OwnedFd, RawFd};
    use std::os::unix::ffi::OsStrExt;
    use std::os::unix::fs::PermissionsExt;
    use std::sync::atomic::{AtomicU64, Ordering};

    const SYS_OPENAT2: libc::c_long = 437;
    const RESOLVE_NO_MAGICLINKS: u64 = 0x02;
    const RESOLVE_BENEATH: u64 = 0x08;

    #[repr(C)]
    struct OpenHow {
        flags: u64,
        mode: u64,
        resolve: u64,
    }

    fn open_error(e: &io::Error, label: &Path) -> Error {
        match e.raw_os_error() {
            // RESOLVE_BENEATH reports EXDEV when a path or symlink tries to
            // leave the root; NO_MAGICLINKS / symlink loops report ELOOP.
            Some(libc::EXDEV) | Some(libc::ELOOP) => Error::denied(format!(
                "path resolves outside the workspace: {}",
                label.display()
            )),
            _ => Error::failed(format!("cannot open {}: {e}", label.display())),
        }
    }

    fn validate_rel(rel: &Path) -> Result<CString> {
        if rel.is_absolute() {
            return Err(Error::denied("path must be relative to the workspace root"));
        }
        for c in rel.components() {
            match c {
                std::path::Component::Normal(_) | std::path::Component::CurDir => {}
                _ => {
                    return Err(Error::denied(format!(
                        "path must not contain '..' or a root: {}",
                        rel.display()
                    )));
                }
            }
        }
        let bytes: &[u8] = if rel.as_os_str().is_empty() {
            b"."
        } else {
            rel.as_os_str().as_bytes()
        };
        CString::new(bytes).map_err(|_| Error::denied("path contains a NUL byte"))
    }

    fn open_root(root: &Path) -> Result<OwnedFd> {
        let c = CString::new(root.as_os_str().as_bytes())
            .map_err(|_| Error::invalid("workspace root contains a NUL byte"))?;
        // SAFETY: `c` is NUL-terminated and lives for the call; open takes no
        // other pointer arguments.
        let fd = unsafe {
            libc::open(
                c.as_ptr(),
                libc::O_PATH | libc::O_DIRECTORY | libc::O_CLOEXEC,
            )
        };
        if fd < 0 {
            return Err(Error::failed(format!(
                "cannot open workspace root {}: {}",
                root.display(),
                io::Error::last_os_error()
            )));
        }
        // SAFETY: `fd` is freshly returned and owned by us.
        Ok(unsafe { OwnedFd::from_raw_fd(fd) })
    }

    fn openat2(
        dirfd: RawFd,
        rel: &CString,
        flags: i32,
        mode: libc::mode_t,
        resolve: u64,
        label: &Path,
    ) -> Result<OwnedFd> {
        let how = OpenHow {
            flags: (flags as u32 | libc::O_CLOEXEC as u32) as u64,
            mode: mode as u64,
            resolve,
        };
        loop {
            // SAFETY: `dirfd` is a live directory fd, `rel` is NUL-terminated,
            // `how` is a valid `struct open_how` of the size passed, and no
            // pointer outlives the syscall.
            let r = unsafe {
                libc::syscall(
                    SYS_OPENAT2,
                    dirfd,
                    rel.as_ptr(),
                    &how as *const OpenHow,
                    std::mem::size_of::<OpenHow>(),
                )
            };
            if r >= 0 {
                // SAFETY: the kernel returned a new fd owned by us.
                return Ok(unsafe { OwnedFd::from_raw_fd(r as RawFd) });
            }
            let err = io::Error::last_os_error();
            if err.kind() == io::ErrorKind::Interrupted {
                continue;
            }
            return Err(open_error(&err, label));
        }
    }

    /// Verify the opened object's real path through `/proc/self/fd/<fd>`.
    fn verify_inside(root: &Path, fd: RawFd, label: &Path) -> Result<PathBuf> {
        let link = format!("/proc/self/fd/{fd}");
        let target = std::fs::read_link(&link)
            .map_err(|e| Error::failed(format!("cannot verify opened path via {link}: {e}")))?;
        if !inside(root, &target) {
            return Err(Error::denied(format!(
                "path resolves outside the workspace: {}",
                label.display()
            )));
        }
        Ok(target)
    }

    fn rel_beneath<'a>(root: &Path, joined: &'a Path) -> Result<&'a Path> {
        joined.strip_prefix(root).map_err(|_| {
            Error::denied(format!(
                "path is outside the workspace: {}",
                joined.display()
            ))
        })
    }

    /// Existing regular target's mode, without special bits. Symlinks are not
    /// followed: `renameat` replaces the link itself, so its mode is irrelevant.
    fn existing_regular_mode(dir_fd: RawFd, name: &CString) -> Option<u32> {
        // SAFETY: `libc::stat` is plain-old-data; zeroing is a valid initial
        // value before `fstatat` fills it.
        let mut st: libc::stat = unsafe { std::mem::zeroed() };
        // SAFETY: `dir_fd` is a live directory fd, `name` is NUL-terminated
        // and `st` is valid for writes for the duration of the call.
        let rc =
            unsafe { libc::fstatat(dir_fd, name.as_ptr(), &mut st, libc::AT_SYMLINK_NOFOLLOW) };
        if rc == 0 && (st.st_mode & libc::S_IFMT) == libc::S_IFREG {
            Some(st.st_mode & 0o777)
        } else {
            None
        }
    }

    pub fn resolve_checked(root: &Path, joined: &Path) -> Result<PathBuf> {
        let rel = rel_beneath(root, joined)?;
        let rel_c = validate_rel(rel)?;
        let root_fd = open_root(root)?;
        let fd = openat2(
            root_fd.as_raw_fd(),
            &rel_c,
            libc::O_PATH,
            0,
            RESOLVE_BENEATH | RESOLVE_NO_MAGICLINKS,
            joined,
        )?;
        verify_inside(root, fd.as_raw_fd(), joined)
    }

    pub fn open_checked(root: &Path, joined: &Path) -> Result<(File, PathBuf)> {
        let rel = rel_beneath(root, joined)?;
        let rel_c = validate_rel(rel)?;
        let root_fd = open_root(root)?;
        let fd = openat2(
            root_fd.as_raw_fd(),
            &rel_c,
            libc::O_RDONLY,
            0,
            RESOLVE_BENEATH | RESOLVE_NO_MAGICLINKS,
            joined,
        )?;
        let target = verify_inside(root, fd.as_raw_fd(), joined)?;
        Ok((File::from(fd), target))
    }

    pub fn canonical_root(root: &Path) -> Result<PathBuf> {
        std::fs::canonicalize(root)
            .map_err(|e| Error::failed(format!("cannot resolve workspace {}: {e}", root.display())))
    }

    /// Write `bytes` to an exclusive temp file created relative to a verified
    /// destination-directory fd, then `renameat` it over the target name in
    /// the same fd. No path is re-resolved between verification and rename.
    pub fn write_atomic(root: &Path, target: &Path, bytes: &[u8]) -> Result<()> {
        let parent = target
            .parent()
            .ok_or_else(|| Error::failed("target has no parent directory"))?;
        let name = target
            .file_name()
            .ok_or_else(|| Error::failed("target has no file name"))?;
        let rel_parent = rel_beneath(root, parent)?;
        let rel_c = validate_rel(rel_parent)?;
        let root_fd = open_root(root)?;
        let dir_fd = openat2(
            root_fd.as_raw_fd(),
            &rel_c,
            libc::O_RDONLY | libc::O_DIRECTORY,
            0,
            RESOLVE_BENEATH | RESOLVE_NO_MAGICLINKS,
            parent,
        )?;
        let _ = verify_inside(root, dir_fd.as_raw_fd(), parent)?;

        static SEQ: AtomicU64 = AtomicU64::new(0);
        let tmp_name = format!(
            ".hx-edit-{}-{}.tmp",
            std::process::id(),
            SEQ.fetch_add(1, Ordering::Relaxed)
        );
        let tmp_c = CString::new(tmp_name.as_str())
            .map_err(|_| Error::invalid("temp file name contains a NUL byte"))?;
        let target_c = CString::new(name.as_bytes())
            .map_err(|_| Error::denied("file name contains a NUL byte"))?;
        let target_mode = existing_regular_mode(dir_fd.as_raw_fd(), &target_c);

        // Create the temp file owner-only: the replacement never becomes
        // readable by other local users while it is being written. The
        // existing target's mode (minus setuid/setgid/sticky) is restored
        // below, so editing a 0600 file does not widen it to 0644.
        // SAFETY: `dir_fd` is a live directory fd, `tmp_c` is NUL-terminated,
        // and the mode is only read when O_CREAT creates the file.
        let raw = unsafe {
            libc::openat(
                dir_fd.as_raw_fd(),
                tmp_c.as_ptr(),
                libc::O_WRONLY | libc::O_CREAT | libc::O_EXCL | libc::O_CLOEXEC,
                0o600 as libc::mode_t,
            )
        };
        if raw < 0 {
            return Err(Error::failed(format!(
                "cannot write temp file: {}",
                io::Error::last_os_error()
            )));
        }
        // SAFETY: `raw` is freshly returned and owned by us.
        let mut tmp_file = unsafe { File::from_raw_fd(raw) };
        let prepared = tmp_file
            .write_all(bytes)
            .map_err(|e| Error::failed(format!("cannot write temp file: {e}")))
            .and_then(|()| match target_mode {
                Some(mode) => tmp_file
                    .set_permissions(std::fs::Permissions::from_mode(mode))
                    .map_err(|e| Error::failed(format!("cannot set temp file mode: {e}"))),
                None => Ok(()),
            });
        drop(tmp_file);
        if let Err(e) = prepared {
            // SAFETY: `dir_fd` is live and `tmp_c` is NUL-terminated.
            unsafe {
                libc::unlinkat(dir_fd.as_raw_fd(), tmp_c.as_ptr(), 0);
            }
            return Err(e);
        }
        // SAFETY: both descriptors are live directory fds and both names are
        // NUL-terminated; renameat replaces atomically inside the same dir.
        let renamed = unsafe {
            libc::renameat(
                dir_fd.as_raw_fd(),
                tmp_c.as_ptr(),
                dir_fd.as_raw_fd(),
                target_c.as_ptr(),
            )
        };
        if renamed != 0 {
            let err = io::Error::last_os_error();
            // SAFETY: `dir_fd` is live and `tmp_c` is NUL-terminated.
            unsafe {
                libc::unlinkat(dir_fd.as_raw_fd(), tmp_c.as_ptr(), 0);
            }
            return Err(Error::failed(format!(
                "rename {} -> {} failed: {err}",
                tmp_name,
                target.display()
            )));
        }
        Ok(())
    }
}

#[cfg(not(any(windows, target_os = "linux")))]
mod imp {
    use super::*;
    use std::io::Write;
    use std::sync::atomic::{AtomicU64, Ordering};

    pub fn resolve_checked(root: &Path, joined: &Path) -> Result<PathBuf> {
        let real = std::fs::canonicalize(joined)
            .map_err(|e| Error::failed(format!("cannot resolve {}: {e}", joined.display())))?;
        if !inside(root, &real) {
            return Err(Error::denied(format!(
                "path resolves outside the workspace: {}",
                joined.display()
            )));
        }
        Ok(real)
    }

    pub fn open_checked(root: &Path, joined: &Path) -> Result<(std::fs::File, PathBuf)> {
        let real = resolve_checked(root, joined)?;
        let file = std::fs::File::open(&real)?;
        Ok((file, real))
    }

    pub fn canonical_root(root: &Path) -> Result<PathBuf> {
        std::fs::canonicalize(root)
            .map_err(|e| Error::failed(format!("cannot resolve workspace {}: {e}", root.display())))
    }

    pub fn write_atomic(root: &Path, target: &Path, bytes: &[u8]) -> Result<()> {
        let parent = target
            .parent()
            .ok_or_else(|| Error::failed("target has no parent directory"))?;
        let parent_final = resolve_checked(root, parent)?;
        let name = target
            .file_name()
            .ok_or_else(|| Error::failed("target has no file name"))?;
        let target = parent_final.join(name);
        static SEQ: AtomicU64 = AtomicU64::new(0);
        let tmp = parent_final.join(format!(
            ".hx-edit-{}-{}.tmp",
            std::process::id(),
            SEQ.fetch_add(1, Ordering::Relaxed)
        ));
        let written: std::io::Result<()> = (|| {
            let mut f = std::fs::OpenOptions::new()
                .write(true)
                .create_new(true)
                .open(&tmp)?;
            f.write_all(bytes)?;
            Ok(())
        })();
        if let Err(e) = written {
            let _ = std::fs::remove_file(&tmp);
            return Err(Error::failed(format!("cannot write temp file: {e}")));
        }
        if let Err(e) = std::fs::rename(&tmp, &target) {
            let _ = std::fs::remove_file(&tmp);
            return Err(Error::from(e));
        }
        Ok(())
    }
}

pub use imp::{canonical_root, open_checked, resolve_checked, write_atomic};

#[cfg(target_os = "linux")]
#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    use std::os::unix::fs::symlink;
    use std::sync::atomic::{AtomicU64, Ordering};

    static SEQ: AtomicU64 = AtomicU64::new(0);

    struct TempDir(PathBuf);

    impl TempDir {
        fn new(tag: &str) -> Self {
            let p = std::env::temp_dir().join(format!(
                "hxd-fsguard-{tag}-{}-{}",
                std::process::id(),
                SEQ.fetch_add(1, Ordering::SeqCst)
            ));
            let _ = fs::remove_dir_all(&p);
            fs::create_dir_all(&p).unwrap();
            Self(p)
        }
    }

    impl Drop for TempDir {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }

    #[test]
    fn open_checked_denies_symlink_and_magic_link_escapes() {
        let tmp = TempDir::new("escape");
        let root = tmp.0.join("ws");
        let outside = tmp.0.join("outside");
        fs::create_dir_all(&root).unwrap();
        fs::create_dir_all(&outside).unwrap();
        fs::write(outside.join("secret.txt"), "secret").unwrap();
        let root = fs::canonicalize(&root).unwrap();

        symlink(&outside, root.join("out")).unwrap();
        let e = open_checked(&root, &root.join("out/secret.txt")).unwrap_err();
        assert_eq!(e.code, crate::error::DENIED);

        symlink("/proc/self/root", root.join("procroot")).unwrap();
        let e = resolve_checked(&root, &root.join("procroot")).unwrap_err();
        assert_eq!(e.code, crate::error::DENIED);

        symlink("/proc/self/fd/0", root.join("magic")).unwrap();
        let e = resolve_checked(&root, &root.join("magic")).unwrap_err();
        assert_eq!(e.code, crate::error::DENIED);

        // A relative symlink that stays inside the workspace is allowed.
        fs::write(root.join("real.txt"), "inside").unwrap();
        symlink("real.txt", root.join("alias.txt")).unwrap();
        let (mut f, real) = open_checked(&root, &root.join("alias.txt")).unwrap();
        let mut s = String::new();
        std::io::Read::read_to_string(&mut f, &mut s).unwrap();
        assert_eq!(s, "inside");
        assert_eq!(real, root.join("real.txt"));
    }

    #[test]
    fn legacy_entry_points_reject_parent_components_and_prefix_siblings() {
        let tmp = TempDir::new("dots");
        let root = tmp.0.join("ws");
        let sibling = tmp.0.join("ws-evil");
        fs::create_dir_all(&root).unwrap();
        fs::create_dir_all(&sibling).unwrap();
        fs::write(tmp.0.join("outside.txt"), "x").unwrap();
        fs::write(sibling.join("x.txt"), "x").unwrap();
        let root = fs::canonicalize(&root).unwrap();

        let e = resolve_checked(&root, &root.join("../outside.txt")).unwrap_err();
        assert_eq!(e.code, crate::error::DENIED);
        let e = open_checked(&root, &root.join("../outside.txt")).unwrap_err();
        assert_eq!(e.code, crate::error::DENIED);
        assert!(!inside(&root, &sibling.join("x.txt")));

        let nul = root.join("a\0b");
        let e = open_checked(&root, &nul).unwrap_err();
        assert_eq!(e.code, crate::error::DENIED);
    }

    #[test]
    fn write_atomic_stays_inside_verified_directory() {
        let tmp = TempDir::new("write");
        let root = tmp.0.join("ws");
        let outside = tmp.0.join("outside");
        fs::create_dir_all(&root).unwrap();
        fs::create_dir_all(&outside).unwrap();
        let root = fs::canonicalize(&root).unwrap();
        fs::write(root.join("a.txt"), "old").unwrap();

        write_atomic(&root, &root.join("a.txt"), b"new").unwrap();
        assert_eq!(fs::read_to_string(root.join("a.txt")).unwrap(), "new");
        let leftovers: Vec<_> = fs::read_dir(&root)
            .unwrap()
            .filter_map(|e| e.ok())
            .filter(|e| e.file_name().to_string_lossy().ends_with(".tmp"))
            .collect();
        assert!(leftovers.is_empty(), "temp file left behind");

        // A symlinked directory pointing outside the root is refused before
        // any temp file can be created in it.
        symlink(&outside, root.join("out")).unwrap();
        let e = write_atomic(&root, &root.join("out/a.txt"), b"x").unwrap_err();
        assert_eq!(e.code, crate::error::DENIED);
        assert!(!outside.join("a.txt").exists());

        // A target outside the root is refused outright.
        let e = write_atomic(&root, &outside.join("a.txt"), b"x").unwrap_err();
        assert_eq!(e.code, crate::error::DENIED);
        assert!(!outside.join("a.txt").exists());
    }

    #[test]
    fn write_atomic_preserves_mode_without_special_bits() {
        use std::os::unix::fs::PermissionsExt;
        let tmp = TempDir::new("mode");
        let root = tmp.0.join("ws");
        fs::create_dir_all(&root).unwrap();
        let root = fs::canonicalize(&root).unwrap();
        let path = root.join("secret.txt");
        fs::write(&path, "old").unwrap();
        fs::set_permissions(&path, fs::Permissions::from_mode(0o600)).unwrap();

        write_atomic(&root, &path, b"new").unwrap();
        assert_eq!(fs::read_to_string(&path).unwrap(), "new");
        let mode = fs::metadata(&path).unwrap().permissions().mode();
        assert_eq!(
            mode & 0o7777,
            0o600,
            "editing must not widen or keep special bits"
        );

        // setuid/setgid/sticky are never carried over to the new file.
        fs::set_permissions(&path, fs::Permissions::from_mode(0o4755)).unwrap();
        write_atomic(&root, &path, b"v2").unwrap();
        let mode = fs::metadata(&path).unwrap().permissions().mode();
        assert_eq!(mode & 0o7777, 0o755);
    }
}
