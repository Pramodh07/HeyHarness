//! Workspace policy: every model-supplied path is resolved relative to the
//! workspace root and must land inside it.

use crate::error::{Error, Result};
use crate::fsguard;
use std::path::{Path, PathBuf};

#[derive(Debug, Clone)]
pub struct Policy {
    root: PathBuf,
}

impl Policy {
    pub fn new(root: &Path) -> Result<Self> {
        let root = fsguard::canonical_root(root)?;
        if !root.is_dir() {
            return Err(Error::invalid(format!(
                "workspace is not a directory: {}",
                root.display()
            )));
        }
        Ok(Self { root })
    }

    pub fn root(&self) -> &Path {
        &self.root
    }

    fn joined(&self, rel: &str) -> Result<PathBuf> {
        if rel.is_empty() {
            return Err(Error::invalid("path must not be empty"));
        }
        if rel.contains('\0') {
            return Err(Error::invalid("path contains a NUL byte"));
        }
        // Only workspace-relative paths are accepted. Absolute paths, UNC
        // shares (`\\server\share`), drive-relative forms (`C:foo`), device
        // paths and NTFS alternate data streams (`file:stream`) are refused
        // before any syscall, so hxd (which runs as the host user) can never
        // be steered into SMB/UNC or stream access by model text.
        if rel.starts_with('/') || rel.starts_with('\\') || (cfg!(windows) && rel.contains(':')) {
            return Err(Error::denied(format!(
                "path must be workspace-relative (no drive, UNC, ':' or leading slash): {rel}"
            )));
        }
        // `..` can never name a file inside the workspace; refuse it outright
        // so containment does not rely on normalisation alone.
        if rel.split(['/', '\\']).any(|c| c == "..") {
            return Err(Error::denied(format!("path must not contain '..': {rel}")));
        }
        Ok(self.root.join(rel))
    }

    /// Resolve an existing file or directory and require it to be inside root.
    pub fn resolve(&self, rel: &str) -> Result<PathBuf> {
        let joined = self.joined(rel)?;
        fsguard::resolve_checked(&self.root, &joined)
    }

    /// Open a file for reading and return the opened handle plus its verified
    /// final path.
    pub fn open(&self, rel: &str) -> Result<(std::fs::File, PathBuf)> {
        let joined = self.joined(rel)?;
        fsguard::open_checked(&self.root, &joined)
    }

    /// Resolve a directory (used as a `bash` working directory).
    pub fn resolve_dir(&self, rel: &str) -> Result<PathBuf> {
        let p = self.resolve(rel)?;
        let md = std::fs::metadata(&p)?;
        if !md.is_dir() {
            return Err(Error::invalid(format!("not a directory: {rel}")));
        }
        Ok(p)
    }

    /// Workspace-relative display form using forward slashes.
    pub fn display(&self, abs: &Path) -> String {
        let abs = fsguard::strip_verbatim(abs);
        let rel = abs.strip_prefix(&self.root).unwrap_or(&abs);
        rel.to_string_lossy().replace('\\', "/")
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    use std::path::PathBuf;

    pub struct TempDir(pub PathBuf);

    impl TempDir {
        pub fn new(tag: &str) -> Self {
            let p = std::env::temp_dir().join(format!(
                "hxd-test-{tag}-{}-{}",
                std::process::id(),
                std::time::SystemTime::now()
                    .duration_since(std::time::UNIX_EPOCH)
                    .unwrap()
                    .as_nanos()
            ));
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
    fn resolves_file_inside_root() {
        let tmp = TempDir::new("resolve");
        let root = tmp.0.join("ws");
        fs::create_dir_all(root.join("src")).unwrap();
        fs::write(root.join("src/a.txt"), "hi").unwrap();
        let policy = Policy::new(&root).unwrap();
        let got = policy.resolve("src/a.txt").unwrap();
        assert_eq!(policy.display(&got), "src/a.txt");
    }

    #[test]
    fn denies_parent_escape() {
        let tmp = TempDir::new("dotdot");
        let root = tmp.0.join("ws");
        fs::create_dir_all(&root).unwrap();
        fs::write(tmp.0.join("secret.txt"), "s3cret").unwrap();
        let policy = Policy::new(&root).unwrap();
        let e = policy.resolve("../secret.txt").unwrap_err();
        assert_eq!(e.code, crate::error::DENIED);
    }

    #[test]
    fn denies_absolute_path_outside_root() {
        let tmp = TempDir::new("abs");
        let root = tmp.0.join("ws");
        fs::create_dir_all(&root).unwrap();
        let outside = tmp.0.join("outside.txt");
        fs::write(&outside, "x").unwrap();
        let policy = Policy::new(&root).unwrap();
        let outside_s = outside.to_string_lossy().into_owned();
        let e = policy.resolve(&outside_s).unwrap_err();
        assert_eq!(e.code, crate::error::DENIED);
    }

    #[test]
    fn denies_sibling_with_shared_prefix() {
        let tmp = TempDir::new("prefix");
        let root = tmp.0.join("ws");
        let sibling = tmp.0.join("ws-evil");
        fs::create_dir_all(&root).unwrap();
        fs::create_dir_all(&sibling).unwrap();
        fs::write(sibling.join("x.txt"), "x").unwrap();
        let policy = Policy::new(&root).unwrap();
        let e = policy.resolve("../ws-evil/x.txt").unwrap_err();
        assert_eq!(e.code, crate::error::DENIED);
    }

    #[test]
    fn denies_unc_device_and_stream_paths() {
        let tmp = TempDir::new("unc");
        let root = tmp.0.join("ws");
        fs::create_dir_all(&root).unwrap();
        fs::write(root.join("a.txt"), "x").unwrap();
        let policy = Policy::new(&root).unwrap();
        let cases = [
            r"\\server\share\file.txt",
            "//server/share/file.txt",
            r"\\?\C:\Windows\win.ini",
            r"\\.\PhysicalDrive0",
            "C:a.txt",
            r"C:\Windows\win.ini",
            "a.txt:secret",
            "sub/../a.txt",
            r"sub\..\a.txt",
        ];
        for rel in cases {
            let e = policy.resolve(rel).unwrap_err();
            assert_eq!(e.code, crate::error::DENIED, "path {rel:?} was not denied");
        }
        // The plain relative path still works.
        assert!(policy.resolve("a.txt").is_ok());
    }

    #[cfg(windows)]
    #[test]
    fn denies_junction_escape() {
        let tmp = TempDir::new("junction");
        let root = tmp.0.join("ws");
        let outside = tmp.0.join("outside");
        fs::create_dir_all(&root).unwrap();
        fs::create_dir_all(&outside).unwrap();
        fs::write(outside.join("secret.txt"), "top secret").unwrap();
        let link = root.join("link");
        let status = std::process::Command::new("cmd")
            .args(["/c", "mklink", "/J"])
            .arg(&link)
            .arg(&outside)
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .status()
            .unwrap();
        assert!(status.success(), "could not create junction");
        let policy = Policy::new(&root).unwrap();
        // Direct access through the junction resolves to the outside dir.
        let e = policy.resolve("link/secret.txt").unwrap_err();
        assert_eq!(e.code, crate::error::DENIED);
        // Writing through the junction is refused too.
        let e = policy.open("link/secret.txt").unwrap_err();
        assert_eq!(e.code, crate::error::DENIED);
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn denies_symlink_escape_and_magic_links_on_linux() {
        use std::os::unix::fs::symlink;
        let tmp = TempDir::new("symlink");
        let root = tmp.0.join("ws");
        let outside = tmp.0.join("outside");
        fs::create_dir_all(&root).unwrap();
        fs::create_dir_all(&outside).unwrap();
        fs::write(outside.join("secret.txt"), "top secret").unwrap();
        let policy = Policy::new(&root).unwrap();

        // Symlink inside the workspace pointing at a directory outside it.
        symlink(&outside, root.join("link")).unwrap();
        let e = policy.resolve("link/secret.txt").unwrap_err();
        assert_eq!(e.code, crate::error::DENIED);
        let e = policy.open("link/secret.txt").unwrap_err();
        assert_eq!(e.code, crate::error::DENIED);

        // Relative symlink climbing out of the workspace.
        symlink("../outside/secret.txt", root.join("rel")).unwrap();
        let e = policy.resolve("rel").unwrap_err();
        assert_eq!(e.code, crate::error::DENIED);
        let e = policy.open("rel").unwrap_err();
        assert_eq!(e.code, crate::error::DENIED);

        // Magic links are never followed.
        symlink("/proc/self/root", root.join("magic")).unwrap();
        let e = policy.resolve("magic").unwrap_err();
        assert_eq!(e.code, crate::error::DENIED);

        // An in-workspace symlink remains usable.
        fs::write(root.join("inside.txt"), "ok").unwrap();
        symlink("inside.txt", root.join("alias.txt")).unwrap();
        let (mut f, _) = policy.open("alias.txt").unwrap();
        let mut s = String::new();
        std::io::Read::read_to_string(&mut f, &mut s).unwrap();
        assert_eq!(s, "ok");

        // Editing through a directory swapped to a symlink outside must fail.
        symlink(&outside, root.join("outdir")).unwrap();
        let e = crate::tools::edit::edit_file(&policy, "outdir/new.txt", "a", "b", false);
        assert!(e.is_err());
        assert!(!outside.join("new.txt").exists());
        assert!(
            !std::fs::read_to_string(outside.join("secret.txt"))
                .unwrap()
                .contains('b')
        );
    }
}
