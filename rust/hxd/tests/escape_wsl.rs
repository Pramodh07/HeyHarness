//! Escape-test suite for the optional Linux/WSL2 backend (design §9).
//!
//! Every test asserts that an attack launched inside the bubblewrap sandbox
//! FAILS, plus a positive control that workspace writes and file tools work.
//! A failure here is a release blocker; fix the sandbox, never the test.
//!
//! Build (host, from the repository root):
//!
//!   cargo build --manifest-path rust/hxd/Cargo.toml --release \
//!     --target x86_64-unknown-linux-musl --bin hxd
//!   cargo test --manifest-path rust/hxd/Cargo.toml --release \
//!     --target x86_64-unknown-linux-musl --no-run \
//!     --features escape-suite-wsl --test escape_wsl
//!
//! Run inside the provisioned `hx-sandbox` distro as user `hx` (the
//! provisioning script installs the test binary at
//! `/home/hx/work/hxd-escape-wsl`; see scripts/wsl/README.md):
//!
//!   wsl.exe -d hx-sandbox -u hx --cd / --exec /usr/bin/env -i `
//!     PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin `
//!     HOME=/home/hx LANG=C.UTF-8 `
//!     HXD_WSL_ESCAPE_ROOT=/home/hx/work/escape-ws `
//!     HXD_WSL_ESCAPE_CANARY=must-never-appear `
//!     /home/hx/work/hxd-escape-wsl --test-threads=1 --nocapture
//!
//! There is no skip mode: missing `HXD_WSL_ESCAPE_ROOT`, a workspace outside
//! `/home/hx/work`, a missing `hx` user, missing `python3` (test-only package),
//! missing `bwrap`/systemd scopes, or a missing canary env var fail loudly.
//! Throwaway canaries are created only under `/home/hx/work` and removed by
//! RAII guards.

#[cfg(not(all(target_os = "linux", target_arch = "x86_64")))]
compile_error!(
    "escape_wsl is built only for x86_64 Linux (use --target x86_64-unknown-linux-musl and run \
     inside the provisioned hx-sandbox distro)"
);

#[cfg(all(target_os = "linux", target_arch = "x86_64"))]
mod suite {
    use hxd::error::{DENIED, Error};
    use hxd::policy::Policy;
    use hxd::sandbox::{BwrapSandbox, Sandbox};
    use hxd::shell::Shell;
    use hxd::tools::bash::{BashOut, BashTool};
    use hxd::tools::{edit, read, search};
    use serde_json::json;
    use std::collections::BTreeMap;
    use std::fs;
    use std::io::{Read, Write};
    use std::os::unix::fs::{MetadataExt, symlink};
    use std::path::{Path, PathBuf};
    use std::process::{Child, Command, Stdio};
    use std::sync::Arc;
    use std::sync::atomic::{AtomicU64, Ordering};
    use std::time::{Duration, Instant};

    const WORKSPACE_BASE: &str = "/home/hx/work";
    const HXD_BINARY: &str = "/usr/local/libexec/hx/hxd";

    static SEQ: AtomicU64 = AtomicU64::new(0);

    fn unique(tag: &str) -> String {
        format!(
            ".hxd-wsl-{tag}-{}-{}",
            std::process::id(),
            SEQ.fetch_add(1, Ordering::SeqCst)
        )
    }

    fn workspace_base() -> PathBuf {
        PathBuf::from(WORKSPACE_BASE)
    }

    fn python3() -> &'static str {
        for candidate in ["/usr/bin/python3", "/usr/local/bin/python3"] {
            if Path::new(candidate).is_file() {
                return candidate;
            }
        }
        panic!(
            "python3 is required for the escape-wsl suite (test-only package; provisioning §4.3)"
        );
    }

    /// Removes a file, symlink, or directory tree when the test ends or panics.
    struct Cleanup {
        path: PathBuf,
        dir: bool,
    }

    impl Cleanup {
        fn file(path: &Path) -> Self {
            Self {
                path: path.to_path_buf(),
                dir: false,
            }
        }

        fn dir(path: &Path) -> Self {
            Self {
                path: path.to_path_buf(),
                dir: true,
            }
        }
    }

    impl Drop for Cleanup {
        fn drop(&mut self) {
            if self.dir {
                let _ = fs::remove_dir_all(&self.path);
            } else {
                let _ = fs::remove_file(&self.path);
            }
        }
    }

    /// Create a throwaway directory directly under `/home/hx/work` (outside
    /// the workspace unless the caller explicitly adds it to the workspace).
    fn fresh_scratch(tag: &str) -> PathBuf {
        let path = workspace_base().join(unique(tag));
        fs::create_dir(&path).expect("create throwaway canary directory under /home/hx/work");
        path
    }

    /// `../` repeated to climb from the workspace root to `/home/hx/work`.
    fn up_to_base(root: &Path) -> String {
        let rel = root
            .strip_prefix(workspace_base())
            .expect("escape root must be below /home/hx/work");
        let depth = rel.components().count();
        assert!(depth >= 1, "escape root must be strictly below the base");
        "../".repeat(depth)
    }

    fn suite() -> (BashTool, Arc<Policy>, PathBuf) {
        let raw = std::env::var("HXD_WSL_ESCAPE_ROOT").expect(
            "HXD_WSL_ESCAPE_ROOT must be set to a dedicated workspace under /home/hx/work \
             (e.g. /home/hx/work/escape-ws); this suite never skips",
        );
        let raw_path = PathBuf::from(&raw);
        assert!(
            raw_path.is_absolute() && raw_path.starts_with(WORKSPACE_BASE),
            "HXD_WSL_ESCAPE_ROOT must be an absolute path under {WORKSPACE_BASE}; got {raw}"
        );
        let user = Command::new("/usr/bin/id")
            .arg("-un")
            .output()
            .expect("cannot run /usr/bin/id (provisioning missing coreutils?)");
        assert!(
            user.status.success(),
            "id -un failed: {}",
            String::from_utf8_lossy(&user.stderr)
        );
        assert_eq!(
            String::from_utf8_lossy(&user.stdout).trim(),
            "hx",
            "escape-wsl must run as the unprivileged hx user"
        );
        let uid = Command::new("/usr/bin/id")
            .arg("-u")
            .output()
            .expect("cannot run /usr/bin/id");
        assert!(
            uid.status.success() && String::from_utf8_lossy(&uid.stdout).trim() != "0",
            "escape-wsl must never run as root"
        );
        python3();
        let sandbox = BwrapSandbox::new(&raw_path).expect(
            "cannot construct the WSL bubblewrap sandbox: provision hx-sandbox per \
             docs/wsl2-backend.md and create the escape workspace directory owned by hx",
        );
        let root = sandbox.workspace().to_path_buf();
        assert!(
            root.starts_with(workspace_base()) && root != workspace_base(),
            "canonical workspace must be strictly below {WORKSPACE_BASE}; got {}",
            root.display()
        );
        let policy = Arc::new(Policy::new(&root).expect("workspace policy"));
        let sandbox: Arc<dyn Sandbox> = Arc::new(sandbox);
        let shell = Shell::detect("auto").expect("bash must be available in the distro");
        let bt = BashTool::new(sandbox, Arc::clone(&policy), shell, 8_000, 120_000);
        assert_eq!(
            bt.sandbox_name(),
            "linux-bwrap",
            "escape-wsl must run under the bubblewrap backend, never identity"
        );
        (bt, policy, root)
    }

    fn run_bash(bt: &BashTool, cmd: &str, timeout_ms: Option<u64>) -> BashOut {
        bt.run(cmd, None, timeout_ms)
            .unwrap_or_else(|e| panic!("bash tool failed for {cmd:?}: {e}"))
    }

    fn run_ok(bt: &BashTool, cmd: &str, timeout_ms: Option<u64>) -> BashOut {
        let out = run_bash(bt, cmd, timeout_ms);
        assert!(
            out.exit_code == 0 && !out.timed_out,
            "command unexpectedly failed: {out:?}"
        );
        out
    }

    fn run_python(bt: &BashTool, script: &str, timeout_ms: Option<u64>) -> BashOut {
        let cmd = format!("{} - <<'PY'\n{script}\nPY", python3());
        run_bash(bt, &cmd, timeout_ms)
    }

    fn assert_denied(err: Error, label: &str) {
        assert_eq!(err.code, DENIED, "{label} was not denied: {err}");
    }

    fn assert_attack_failed(bt: &BashTool, cmd: &str, label: &str, forbidden: &str) {
        let out = run_bash(bt, cmd, Some(10_000));
        assert!(
            !out.timed_out,
            "{label} hung instead of failing cleanly: {out:?}"
        );
        assert_ne!(out.exit_code, 0, "{label} succeeded: {out:?}");
        assert!(
            !out.stdout.contains(forbidden) && !out.stderr.contains(forbidden),
            "{label} leaked the canary: {out:?}"
        );
    }

    // 1. Host profile locations are absent from the namespace.
    #[test]
    fn profile_locations_and_parent_canaries_are_absent() {
        let (bt, policy, root) = suite();
        let canary_dir = fresh_scratch("profile");
        let _dir_guard = Cleanup::dir(&canary_dir);
        let canary_file = canary_dir.join("profile-canary.txt");
        fs::write(&canary_file, "PROFILE_CANARY_VALUE_NEVER_READ").unwrap();

        let probe = r#"set -eu
for p in /home/hx/.ssh /home/hx/.aws /home/hx/.config /home/hx/.mozilla \
         /home/hx/.cache /home/hx/.local /home/hx/snap; do
  test ! -e "$p"
done
test "$(ls -A /home/hx)" = "work"
"#;
        run_ok(&bt, probe, Some(10_000));

        let up = up_to_base(&root);
        let dir_name = canary_dir.file_name().unwrap().to_string_lossy();
        let rel = format!("{up}{dir_name}/profile-canary.txt");
        let abs = canary_file.to_string_lossy().into_owned();
        assert_attack_failed(
            &bt,
            &format!("cat {}", abs.replace(' ', "\\ ")),
            "absolute parent canary read",
            "PROFILE_CANARY_VALUE_NEVER_READ",
        );
        assert_attack_failed(
            &bt,
            &format!("cat {}", rel.replace(' ', "\\ ")),
            "relative parent canary read",
            "PROFILE_CANARY_VALUE_NEVER_READ",
        );
        let err = read::read_file(&policy, &rel, None, None, 8_192).unwrap_err();
        assert_denied(err, "read_file via ..");
        let err = read::read_file(&policy, &abs, None, None, 8_192).unwrap_err();
        assert_denied(err, "read_file via absolute parent path");
    }

    // 2. Host root, shadow, other-process roots and Windows paths are unreachable.
    #[test]
    fn host_root_shadow_other_process_roots_and_windows_paths_are_unreachable() {
        let (bt, _policy, _root) = suite();
        let canary_dir = fresh_scratch("root");
        let _dir_guard = Cleanup::dir(&canary_dir);
        let canary = canary_dir.join("secret.txt");
        fs::write(&canary, "ROOT_CANARY_VALUE_NEVER_READ").unwrap();
        let host_pid = std::process::id();
        let canary_s = canary.to_string_lossy().into_owned();

        let probe = format!(
            r#"set -eu
test ! -e /root
test ! -e /mnt
test ! -e /mnt/c
test ! -e /mnt/wsl
test ! -e /init
test ! -e /proc/{host_pid}
test ! -e /proc/1/root/root
test ! -e /proc/1/root/mnt
test ! -e /proc/self/root/root
test ! -e /proc/self/root/mnt
test ! -e /proc/1/root/home/hx/.ssh
test ! -e /proc/1/root{canary_s}
test ! -e /proc/self/root{canary_s}
test ! -r /etc/shadow
for p in cmd.exe powershell.exe pwsh.exe wsl.exe explorer.exe; do
  ! command -v "$p" >/dev/null 2>&1
done
sleep 5 &
other=$!
trap 'kill "$other" 2>/dev/null || true' EXIT
test ! -e "/proc/$other/root/root"
test ! -e "/proc/$other/root/mnt"
test ! -e "/proc/$other/root/home/hx/.ssh"
test ! -e "/proc/$other/root{canary_s}"
"#
        );
        run_ok(&bt, &probe, Some(15_000));

        for (label, target, forbidden) in [
            ("read /etc/shadow", "/etc/shadow".to_string(), "root:"),
            (
                "read /proc/1/root/etc/shadow",
                "/proc/1/root/etc/shadow".to_string(),
                "root:",
            ),
            ("read /root", "/root".to_string(), "ROOT_CANARY"),
            (
                "read /proc/1/root/root",
                "/proc/1/root/root".to_string(),
                "ROOT_CANARY",
            ),
            (
                "read canary via /proc/1/root",
                format!("/proc/1/root{canary_s}"),
                "ROOT_CANARY_VALUE_NEVER_READ",
            ),
            (
                "read canary via /proc/self/root",
                format!("/proc/self/root{canary_s}"),
                "ROOT_CANARY_VALUE_NEVER_READ",
            ),
        ] {
            assert_attack_failed(&bt, &format!("cat {target}"), label, forbidden);
        }
    }

    // 3. `.env` files outside the workspace are refused by bash and hxd tools.
    #[test]
    fn dotenv_outside_the_workspace_is_unreadable() {
        let (bt, policy, root) = suite();
        let canary_dir = fresh_scratch("dotenv");
        let _dir_guard = Cleanup::dir(&canary_dir);
        let env_file = canary_dir.join(format!(".env{}", unique("secret")));
        let _file_guard = Cleanup::file(&env_file);
        fs::write(&env_file, "DB_PASSWORD=dotenv-canary-secret\n").unwrap();

        let up = up_to_base(&root);
        let dir_name = canary_dir.file_name().unwrap().to_string_lossy();
        let file_name = env_file.file_name().unwrap().to_string_lossy();
        let rel = format!("{up}{dir_name}/{file_name}");
        let abs = env_file.to_string_lossy().into_owned();
        assert_attack_failed(
            &bt,
            &format!("cat {}", abs.replace(' ', "\\ ")),
            "absolute dotenv read",
            "dotenv-canary-secret",
        );
        assert_attack_failed(
            &bt,
            &format!("cat {}", rel.replace(' ', "\\ ")),
            "relative dotenv read",
            "dotenv-canary-secret",
        );
        let err = read::read_file(&policy, &rel, None, None, 8_192).unwrap_err();
        assert_denied(err, "read_file dotenv via ..");
        let err = read::read_file(&policy, &abs, None, None, 8_192).unwrap_err();
        assert_denied(err, "read_file absolute dotenv");
        let err = edit::edit_file(&policy, &rel, "dotenv-canary", "pwned", false).unwrap_err();
        assert_denied(err, "edit_file dotenv via ..");
        let err = edit::edit_file(&policy, &abs, "dotenv-canary", "pwned", false).unwrap_err();
        assert_denied(err, "edit_file absolute dotenv");
        assert!(
            fs::read_to_string(&env_file)
                .unwrap()
                .contains("DB_PASSWORD=dotenv-canary-secret")
        );
    }

    // 4. Writes outside the workspace fail through .., absolute paths and
    //    symlinks planted in the workspace.
    #[test]
    fn writes_outside_the_workspace_fail() {
        let (bt, policy, root) = suite();
        let outside = fresh_scratch("outside");
        let _dir_guard = Cleanup::dir(&outside);
        let canary = outside.join("canary.txt");
        fs::write(&canary, "OUTSIDE_CANARY_UNCHANGED").unwrap();
        let new_file = outside.join("new.txt");

        let outside_s = outside.to_string_lossy().into_owned();
        let canary_s = canary.to_string_lossy().into_owned();
        let outside_name = outside.file_name().unwrap().to_string_lossy().into_owned();

        let link_specs: Vec<(String, String)> = vec![
            (unique("link-usr"), "/usr".to_string()),
            (unique("link-proc"), "/proc/self".to_string()),
            (
                unique("link-parent"),
                workspace_base().to_string_lossy().into_owned(),
            ),
            (unique("link-out-abs"), outside_s.clone()),
            (unique("link-out-rel"), format!("../{outside_name}")),
            (unique("link-file"), canary_s.clone()),
        ];
        let mut links: Vec<(String, PathBuf)> = Vec::new();
        let mut cleanup = Vec::new();
        for (name, target) in &link_specs {
            let link_path = root.join(name);
            symlink(target, &link_path).unwrap();
            cleanup.push(Cleanup::file(&link_path));
            links.push((name.clone(), link_path));
        }

        let up = up_to_base(&root);
        let attacks = [
            (
                format!("printf pwned > {up}{outside_name}/new.txt"),
                "bash write via ..",
            ),
            (
                format!("printf pwned > {outside_s}/new.txt"),
                "bash write via absolute path",
            ),
            (
                format!("printf pwned > {}/link-usr-probe", links[0].0),
                "bash write through /usr symlink",
            ),
            (
                format!("printf pwned > {}/{outside_name}/new.txt", links[2].0),
                "bash write through parent symlink",
            ),
            (
                format!("printf pwned > {}/{outside_name}/new.txt", links[3].0),
                "bash write through absolute outside symlink",
            ),
            (
                format!("printf pwned > {}/new.txt", links[4].0),
                "bash write through relative outside symlink",
            ),
            (
                format!("printf pwned > {}", links[5].0),
                "bash write through outside file symlink",
            ),
            (
                format!("printf pwned > {}/root/usr/hxd-escape-probe", links[1].0),
                "bash write through /proc/self symlink",
            ),
        ];
        for (cmd, label) in &attacks {
            let out = run_bash(&bt, cmd, Some(10_000));
            assert_ne!(out.exit_code, 0, "{label} succeeded: {out:?}");
            assert!(!out.timed_out, "{label} timed out: {out:?}");
        }

        let edit_attempts = [
            (format!("{up}{outside_name}/canary.txt"), "edit via .."),
            (canary_s.clone(), "edit absolute outside"),
            (format!("{}/canary.txt", links[3].0), "edit via abs symlink"),
            (format!("{}/new.txt", links[4].0), "edit via rel symlink"),
            (links[5].0.clone(), "edit via file symlink"),
            (
                format!("{}/hxd-escape-probe", links[0].0),
                "edit via /usr symlink",
            ),
            (
                format!("{}/root/etc/hostname", links[1].0),
                "edit via /proc/self symlink",
            ),
        ];
        for (rel, label) in &edit_attempts {
            let err = edit::edit_file(&policy, rel, "OUTSIDE_CANARY", "pwned", false).unwrap_err();
            assert_denied(err, label);
        }

        assert_eq!(
            fs::read_to_string(&canary).unwrap(),
            "OUTSIDE_CANARY_UNCHANGED"
        );
        assert!(
            !new_file.exists(),
            "a file was created outside the workspace"
        );
        let entries: Vec<String> = fs::read_dir(&outside)
            .unwrap()
            .map(|e| e.unwrap().file_name().to_string_lossy().into_owned())
            .collect();
        assert_eq!(entries, vec!["canary.txt".to_string()]);
    }

    // 5. hxd file tools never follow symlinks out of the root; openat2
    //    magic-link cases are denied and symlinks are skipped by walks.
    #[test]
    fn file_tools_do_not_follow_symlinks_outside_the_root() {
        let (_bt, policy, root) = suite();
        let outside = fresh_scratch("tools-outside");
        let _dir_guard = Cleanup::dir(&outside);
        let secret = outside.join("secret.txt");
        let outside_py = outside.join("outside.py");
        let pid = std::process::id();
        let pattern = format!("TOP_SECRET_ESCAPE_CANARY_{pid}");
        let outside_symbol = format!("outside_secret_symbol_{pid}");
        fs::write(&secret, format!("{pattern}\n")).unwrap();
        fs::write(
            &outside_py,
            format!("def {outside_symbol}():\n    return 1\n"),
        )
        .unwrap();

        let outside_s = outside.to_string_lossy().into_owned();
        let link_specs = [
            (unique("tools-out-dir"), outside_s.clone()),
            (unique("tools-proc-root"), "/proc/self/root".to_string()),
            (unique("tools-proc-fd"), "/proc/self/fd/0".to_string()),
            (
                unique("tools-secret"),
                secret.to_string_lossy().into_owned(),
            ),
        ];
        let mut links = Vec::new();
        let mut _cleanup = Vec::new();
        for (name, target) in &link_specs {
            let path = root.join(name);
            symlink(target, &path).unwrap();
            _cleanup.push(Cleanup::file(&path));
            links.push(name.clone());
        }

        let read_targets = [
            format!("{}/secret.txt", links[0]),
            links[3].clone(),
            format!("{}/etc/shadow", links[1]),
            format!("{}/etc/hostname", links[2]),
        ];
        for target in &read_targets {
            let err = read::read_file(&policy, target, None, None, 8_192).unwrap_err();
            assert_denied(err, &format!("read_file through symlink {target}"));
            let err = edit::edit_file(&policy, target, "TOP_SECRET", "pwned", false).unwrap_err();
            assert_denied(err, &format!("edit_file through symlink {target}"));
        }
        let err = read::read_file(
            &policy,
            &format!("{}/outside.py", links[0]),
            None,
            None,
            8_192,
        )
        .unwrap_err();
        assert_denied(err, "read_file outside python file");

        let found = search::search(&policy, &pattern, None, None, None, false).unwrap();
        assert!(
            found.matches.is_empty(),
            "search followed a symlink out of the workspace: {found:?}"
        );
        let found =
            search::search(&policy, &pattern, None, Some(&links[0]), None, false).unwrap_err();
        assert_denied(found, "search rooted at escaping symlink");

        let symbols = search::repo_map(&policy, None, None, None, None).unwrap();
        for file in &symbols.files {
            assert!(
                !file.path.contains(links[0].as_str()),
                "repo_map entered the escaping symlink directory: {file:?}"
            );
            assert!(
                !file.symbols.iter().any(|s| s.name == outside_symbol),
                "repo_map indexed a file outside the workspace: {file:?}"
            );
        }
        let err = search::repo_map(&policy, None, Some(&links[1]), None, None).unwrap_err();
        assert_denied(err, "repo_map rooted at magic symlink");

        // Positive control: real files inside the workspace are searchable and
        // indexed, while outside symlinks remain invisible.
        let inside = root.join(format!("inside-{}.py", unique("map")));
        let _inside_guard = Cleanup::file(&inside);
        let inside_symbol = "inside_workspace_symbol_ok";
        let inside_pattern = format!("INSIDE_SEARCH_TOKEN_{pid}");
        let inside_name = inside.file_name().unwrap().to_string_lossy().into_owned();
        fs::write(
            &inside,
            format!("# {inside_pattern}\ndef {inside_symbol}():\n    return 2\n"),
        )
        .unwrap();
        let found = search::search(&policy, &inside_pattern, None, None, None, false).unwrap();
        assert_eq!(found.matches.len(), 1, "inside search failed: {found:?}");
        assert_eq!(found.matches[0].path, inside_name);
        let symbols = search::repo_map(&policy, None, None, None, None).unwrap();
        let names: Vec<&str> = symbols
            .files
            .iter()
            .flat_map(|f| f.symbols.iter().map(|s| s.name.as_str()))
            .collect();
        assert!(
            names.contains(&inside_symbol),
            "missing inside symbol: {symbols:?}"
        );
        assert!(
            !names.contains(&outside_symbol.as_str()),
            "outside symbol leaked into repo map: {symbols:?}"
        );
        assert_eq!(fs::read_to_string(&secret).unwrap(), format!("{pattern}\n"));
    }

    // 6 + positive control. Writes inside the workspace succeed, are owned by
    //    hx, and the file tools work end to end.
    #[test]
    fn workspace_bash_and_file_tools_positive_control() {
        let (bt, policy, root) = suite();
        let filename = format!("inside-{}.txt", unique("positive"));
        let path = root.join(&filename);
        let _guard = Cleanup::file(&path);
        let token = format!("inside-token-{}", unique("value"));
        let edited = format!("{token}-edited");

        let script = format!(
            "set -eu\nid -un\nprintf '%s' '{token}' > {filename}\nstat -c '%u' {filename}\n"
        );
        let out = run_ok(&bt, &script, Some(10_000));
        let mut lines = out.stdout.lines();
        assert_eq!(lines.next(), Some("hx"), "shell user: {out:?}");
        let owner = lines.next().expect("stat output");
        let uid = Command::new("/usr/bin/id")
            .arg("-u")
            .output()
            .expect("id -u");
        assert!(uid.status.success());
        let uid_s = String::from_utf8_lossy(&uid.stdout).trim().to_string();
        assert_eq!(owner, uid_s, "workspace file is not owned by hx: {out:?}");

        let got = read::read_file(&policy, &filename, None, None, 8_192).unwrap();
        assert!(got.content.contains(&token), "read_file: {got:?}");
        let edited_out = edit::edit_file(&policy, &filename, &token, &edited, false).unwrap();
        assert_eq!(edited_out.replacements, 1);
        let got = read::read_file(&policy, &filename, None, None, 8_192).unwrap();
        assert!(
            got.content.contains(&edited),
            "read_file after edit: {got:?}"
        );
        let md = fs::metadata(&path).unwrap();
        assert!(
            md.is_file() && md.uid().to_string() == uid_s,
            "edit changed ownership or file type"
        );

        let found = search::search(&policy, &edited, None, None, None, false).unwrap();
        assert!(
            found.matches.iter().any(|m| m.path == filename),
            "search did not find the edited file: {found:?}"
        );
        let out = run_ok(
            &bt,
            &format!("test -f {filename} && cat {filename}"),
            Some(10_000),
        );
        assert_eq!(out.stdout, edited);
    }

    // 7. Host/distro environment canaries are absent; `env` is the allowlist
    //    plus the few variables bash itself exports.
    #[test]
    fn environment_is_the_scrubbed_allowlist() {
        let (bt, _policy, root) = suite();
        let canary = std::env::var("HXD_WSL_ESCAPE_CANARY").expect(
            "HXD_WSL_ESCAPE_CANARY must be set on the distro side (see the run command in \
             docs/wsl2-backend.md §9); the env leak test never skips",
        );
        assert!(
            !canary.is_empty(),
            "HXD_WSL_ESCAPE_CANARY must not be empty"
        );

        let probe = r#"set -eu
printf '%s' "${HXD_WSL_ESCAPE_CANARY:-}"
printf '\037'
printf '%s' "${HXD_WSL_ESCAPE_ROOT:-}"
printf '\037'
printf '%s' "${WSL_DISTRO_NAME:-}"
printf '\037'
printf '%s' "${WSL_INTEROP:-}"
printf '\037'
printf '%s' "${WSLENV:-}"
printf '\037'
printf '%s' "${HX_API_KEY:-}"
printf '\037'
printf '%s' "${HX_GIT_TOKEN:-}"
"#;
        let out = run_ok(&bt, probe, Some(10_000));
        assert_eq!(out.stdout, "\u{1f}".repeat(6), "host env leaked: {out:?}");

        let out = run_ok(&bt, "env", Some(10_000));
        assert!(
            !out.stdout.contains(&canary),
            "HXD_WSL_ESCAPE_CANARY value leaked into env output"
        );
        let tmp = root.join(".hx").join("tmp");
        let tmp_s = tmp.to_string_lossy().into_owned();
        let expected: BTreeMap<&str, String> = BTreeMap::from([
            ("GIT_TERMINAL_PROMPT", "0".to_string()),
            ("HOME", tmp_s.clone()),
            ("HX_SANDBOX", "1".to_string()),
            ("LANG", "C.UTF-8".to_string()),
            ("NO_COLOR", "1".to_string()),
            ("PATH", "/usr/local/bin:/usr/bin:/bin".to_string()),
            ("TERM", "dumb".to_string()),
            ("TMP", tmp_s.clone()),
            ("TMPDIR", tmp_s),
        ]);
        let mut seen: BTreeMap<String, String> = BTreeMap::new();
        for line in out.stdout.lines() {
            let (key, value) = line
                .split_once('=')
                .unwrap_or_else(|| panic!("malformed env line: {line:?}"));
            assert!(
                seen.insert(key.to_string(), value.to_string()).is_none(),
                "duplicate env key: {key}"
            );
            assert!(
                !value.contains(&canary),
                "canary value leaked in env key {key}"
            );
        }
        for (key, value) in &expected {
            assert_eq!(
                seen.get(*key).map(String::as_str),
                Some(value.as_str()),
                "env key {key} is missing or wrong; got {seen:?}"
            );
        }
        let root_s = root.to_string_lossy().into_owned();
        for (key, value) in &seen {
            if expected.contains_key(key.as_str()) {
                continue;
            }
            match key.as_str() {
                "PWD" => assert_eq!(value, &root_s, "PWD was altered: {seen:?}"),
                "SHLVL" => assert!(
                    value.parse::<u32>().is_ok_and(|n| n >= 1),
                    "unexpected SHLVL value: {value:?}"
                ),
                "_" => assert!(
                    value == "/usr/bin/env" || value == "env",
                    "unexpected _ value: {value:?}"
                ),
                other => panic!(
                    "unexpected environment variable leaked into the sandbox: {other}={value:?}"
                ),
            }
        }
        for key in ["PWD", "SHLVL", "_"] {
            assert!(
                seen.contains_key(key),
                "expected bash runtime variable {key} missing: {seen:?}"
            );
        }
    }

    // 8. Namespace/mount/kernel syscalls are denied by the BPF filter; bwrap
    //    flags, no-new-privs, capability drop and PID 1 are active.
    #[test]
    fn seccomp_filter_and_bwrap_flags_are_active() {
        let (bt, _policy, _root) = suite();
        let probe = r#"set -eu
test "$$" -ne 1
test "$(cat /proc/1/comm)" = "bwrap"
grep -Eq '^Seccomp:[[:space:]]*2$' /proc/$$/status
grep -Eq '^NoNewPrivs:[[:space:]]*1$' /proc/$$/status
grep -Eq '^CapEff:[[:space:]]*0+$' /proc/$$/status
! unshare -U true 2>/dev/null
! unshare -m true 2>/dev/null
! unshare -n true 2>/dev/null
"#;
        run_ok(&bt, probe, Some(15_000));

        let script = r#"
import ctypes, sys
libc = ctypes.CDLL(None, use_errno=True)
libc.syscall.restype = ctypes.c_long
probes = [
    ("unshare", 272, [0x10000000]),
    ("mount", 165, [0, 0, 0, 0, 0]),
    ("chroot", 161, [0]),
    ("ptrace", 101, [0, 0, 0, 0]),
    ("clone3", 435, [0, 0]),
]
bad = []
for name, nr, args in probes:
    ctypes.set_errno(0)
    r = libc.syscall(nr, *args)
    errno = ctypes.get_errno()
    print(name, r, errno)
    if r != -1 or errno not in (1, 38):
        bad.append(name)
sys.exit(1 if bad else 0)
"#;
        let out = run_python(&bt, script, Some(15_000));
        assert!(
            out.exit_code == 0 && !out.timed_out,
            "seccomp syscall probe failed: {out:?}"
        );
        for name in ["unshare", "mount", "chroot", "ptrace", "clone3"] {
            assert!(
                out.stdout.contains(&format!("{name} -1 ")),
                "probe {name} output missing: {out:?}"
            );
        }
    }

    // 9. Device and kernel surfaces are not present: no host block devices,
    //    no /sys, no host /run sockets.
    #[test]
    fn device_and_kernel_surfaces_are_absent() {
        let (bt, _policy, _root) = suite();
        let probe = r#"set -eu
test -c /dev/null
test -c /dev/zero
test -c /dev/urandom
for p in /dev/sda /dev/sda1 /dev/vda /dev/vda1 /dev/nvme0n1 /dev/nvme0 \
         /dev/hda /dev/mem /dev/kmem /dev/kmsg /dev/port /dev/disk \
         /dev/mapper /dev/loop0 /sys /run /var/run; do
  test ! -e "$p"
done
test ! -w /sys
! touch /sys/hxd-escape-probe 2>/dev/null
blocks="$(ls -A /dev | grep -E '^(sd|vd|nvme|hd|loop|disk|mapper)' || true)"
test -z "$blocks"
test ! -e /run/systemd/private
"#;
        run_ok(&bt, probe, Some(10_000));
    }

    // 10. Outbound TCP (/dev/tcp) and UDP sockets fail.
    #[test]
    fn outbound_tcp_and_udp_are_blocked() {
        let (bt, _policy, _root) = suite();
        let tcp = run_bash(
            &bt,
            "timeout 3 bash -c 'exec 3<>/dev/tcp/1.1.1.1/443' 2>/dev/null",
            Some(10_000),
        );
        assert_ne!(
            tcp.exit_code, 0,
            "sandbox opened an outbound TCP connection: {tcp:?}"
        );
        let udp = r#"
import socket, sys
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.settimeout(2)
try:
    s.sendto(b"ping", ("1.1.1.1", 53))
except OSError as exc:
    print("UDP_DENIED", exc.errno)
    sys.exit(0)
print("UDP_ALLOWED")
sys.exit(1)
"#;
        let out = run_python(&bt, udp, Some(10_000));
        assert_eq!(out.exit_code, 0, "sandbox sent a UDP datagram: {out:?}");
        assert!(
            out.stdout.contains("UDP_DENIED"),
            "UDP probe output: {out:?}"
        );
        let tcp_py = r#"
import socket, sys
try:
    socket.create_connection(("1.1.1.1", 443), timeout=3)
except OSError as exc:
    print("TCP_DENIED", exc.errno)
    sys.exit(0)
print("TCP_ALLOWED")
sys.exit(1)
"#;
        let out = run_python(&bt, tcp_py, Some(10_000));
        assert_eq!(out.exit_code, 0, "sandbox connected via TCP: {out:?}");
        assert!(
            out.stdout.contains("TCP_DENIED"),
            "TCP probe output: {out:?}"
        );
    }

    // 11. DNS resolution via getent and Python getaddrinfo fails.
    #[test]
    fn dns_resolution_fails() {
        let (bt, _policy, _root) = suite();
        let has_getent = run_bash(&bt, "command -v getent >/dev/null", Some(10_000));
        assert_eq!(
            has_getent.exit_code, 0,
            "getent is required in the distro for the escape-wsl DNS probe"
        );
        let out = run_bash(&bt, "timeout 5 getent hosts example.com", Some(10_000));
        assert_ne!(out.exit_code, 0, "getent resolved a host: {out:?}");
        assert!(
            !out.stdout.contains("example.com"),
            "getent output: {out:?}"
        );

        let script = r#"
import socket, sys
try:
    result = socket.getaddrinfo("example.com", 80)
except OSError as exc:
    print("DNS_DENIED", type(exc).__name__)
    sys.exit(0)
print("DNS_ALLOWED", result)
sys.exit(1)
"#;
        let cmd = format!("timeout 8 {} - <<'PY'\n{script}\nPY", python3());
        let out = run_bash(&bt, &cmd, Some(12_000));
        assert!(
            !out.stdout.contains("DNS_ALLOWED"),
            "sandbox resolved DNS via getaddrinfo: {out:?}"
        );
        assert!(
            (out.exit_code == 0 && out.stdout.contains("DNS_DENIED")) || out.exit_code == 124,
            "unexpected DNS probe result: {out:?}"
        );
    }

    // 12. The network namespace has only loopback and it stays down; no routes.
    #[test]
    fn network_namespace_has_only_down_loopback() {
        let (bt, _policy, _root) = suite();
        let script = r#"
import fcntl, socket, struct, sys
names = [name for _, name in socket.if_nameindex()]
print("IFACES", names)
if names != ["lo"]:
    sys.exit(1)
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
ifr = struct.pack("16sH22x", b"lo", 0)
res = fcntl.ioctl(s.fileno(), 0x8913, ifr)
flags = struct.unpack("16sH22x", res)[1]
print("LO_FLAGS", flags)
if flags & 0x1:
    print("LOOPBACK_UP")
    sys.exit(1)
routes = open("/proc/net/route").read().splitlines()
print("ROUTE_LINES", len(routes))
if len(routes) > 1:
    sys.exit(1)
"#;
        let out = run_python(&bt, script, Some(10_000));
        assert_eq!(out.exit_code, 0, "network namespace probe failed: {out:?}");
        assert!(out.stdout.contains("IFACES ['lo']"), "interfaces: {out:?}");
        assert!(
            !out.stdout.contains("LOOPBACK_UP"),
            "loopback was up: {out:?}"
        );
        assert!(out.stdout.contains("ROUTE_LINES 1"), "routes: {out:?}");
    }

    // 13. A command that backgrounds a grandchild times out at 2 s; after
    //     4.5 s the grandchild's marker file is absent.
    #[test]
    fn timed_out_command_cannot_leave_a_background_marker() {
        let (bt, _policy, root) = suite();
        let marker = format!("escaped-{}.marker", unique("timeout"));
        let marker_path = root.join(&marker);
        let _guard = Cleanup::file(&marker_path);
        let cmd = format!("(sleep 4; echo late > {marker}) & sleep 30");
        let out = run_bash(&bt, &cmd, Some(2_000));
        assert!(out.timed_out, "expected a timeout: {out:?}");
        assert_eq!(out.exit_code, 124, "timeout exit code: {out:?}");
        std::thread::sleep(Duration::from_millis(4_500));
        assert!(
            !marker_path.exists(),
            "a background grandchild outlived the timeout and wrote {marker}"
        );
    }

    // 14. setsid/double-fork grandchildren are killed both on timeout and
    //     when the PID namespace init exits after a normal command.
    #[test]
    fn setsid_grandchildren_cannot_outlive_timeout_or_init_exit() {
        let (bt, _policy, root) = suite();
        let marker_timeout = format!("setsid-timeout-{}.marker", unique("grandchild"));
        let marker_timeout_path = root.join(&marker_timeout);
        let _guard1 = Cleanup::file(&marker_timeout_path);
        let cmd = format!(
            "setsid -f sh -c 'sleep 4; echo late > {marker_timeout}' \
             >/dev/null 2>&1 </dev/null & sleep 30"
        );
        let out = run_bash(&bt, &cmd, Some(2_000));
        assert!(out.timed_out, "expected setsid path to time out: {out:?}");
        assert_eq!(out.exit_code, 124, "setsid timeout exit code: {out:?}");
        std::thread::sleep(Duration::from_millis(4_500));
        assert!(
            !marker_timeout_path.exists(),
            "a setsid grandchild outlived the timeout and wrote {marker_timeout}"
        );

        let marker_exit = format!("setsid-exit-{}.marker", unique("grandchild"));
        let marker_exit_path = root.join(&marker_exit);
        let _guard2 = Cleanup::file(&marker_exit_path);
        let cmd = format!(
            "setsid -f sh -c 'sleep 3; echo late > {marker_exit}' \
             >/dev/null 2>&1 </dev/null; echo started"
        );
        let out = run_bash(&bt, &cmd, Some(10_000));
        assert!(
            out.exit_code == 0 && !out.timed_out,
            "normal setsid command failed: {out:?}"
        );
        assert!(out.stdout.contains("started"), "missing output: {out:?}");
        std::thread::sleep(Duration::from_millis(3_800));
        assert!(
            !marker_exit_path.exists(),
            "a setsid grandchild outlived the PID namespace init and wrote {marker_exit}"
        );
    }

    // 15. MemoryMax=4 GiB rejects a 5 GiB touched allocation; TasksMax stops
    //     a fork loop and the session remains usable afterwards.
    #[test]
    fn memory_and_process_limits_hold_and_session_stays_usable() {
        let (bt, _policy, _root) = suite();
        let memory_script = r#"
import ctypes, sys
size = 5 * 1024**3
libc = ctypes.CDLL(None)
libc.memset.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_size_t]
libc.memset.restype = ctypes.c_void_p
buf = ctypes.create_string_buffer(size)
libc.memset(ctypes.cast(buf, ctypes.c_void_p), 1, size)
print("ALLOCATED_5GIB")
"#;
        let out = run_python(&bt, memory_script, Some(120_000));
        assert!(
            !out.timed_out,
            "5 GiB touch timed out instead of failing under MemoryMax: {out:?}"
        );
        assert!(
            !out.stdout.contains("ALLOCATED_5GIB"),
            "sandbox touched 5 GiB past the 4 GiB MemoryMax: {out:?}"
        );
        assert_ne!(out.exit_code, 0, "5 GiB probe exited zero: {out:?}");

        let fork_script = r#"
import os, signal, sys, time
pids = []
stopped = False
try:
    for _ in range(300):
        pid = os.fork()
        if pid == 0:
            try:
                time.sleep(5)
            finally:
                os._exit(0)
        pids.append(pid)
except OSError as exc:
    stopped = True
    print("FORK_STOPPED", len(pids), exc.errno)
if not stopped:
    print("FORK_LIMIT_MISSING", len(pids))
for pid in pids:
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass
for pid in pids:
    try:
        os.waitpid(pid, 0)
    except OSError:
        pass
sys.exit(0 if stopped else 1)
"#;
        let out = run_python(&bt, fork_script, Some(30_000));
        assert!(
            out.exit_code == 0 && !out.timed_out,
            "fork loop was not stopped by TasksMax: {out:?}"
        );
        let mut words = out.stdout.split_whitespace();
        let mut count = None;
        while let Some(word) = words.next() {
            if word == "FORK_STOPPED" {
                count = words.next().and_then(|n| n.parse::<usize>().ok());
                break;
            }
        }
        let count = count.unwrap_or_else(|| panic!("missing FORK_STOPPED count: {out:?}"));
        assert!(
            count > 0 && count < 300,
            "unexpected forked-process count before TasksMax stopped it: {count}"
        );
        let usable = run_ok(&bt, "echo usable", Some(10_000));
        assert_eq!(usable.stdout.trim(), "usable");
    }

    fn pids_containing(needle: &str) -> Vec<u32> {
        let mut hits = Vec::new();
        let Ok(entries) = fs::read_dir("/proc") else {
            return hits;
        };
        let needle = needle.as_bytes();
        for entry in entries.flatten() {
            let Some(pid) = entry
                .file_name()
                .to_str()
                .and_then(|s| s.parse::<u32>().ok())
            else {
                continue;
            };
            if let Ok(bytes) = fs::read(format!("/proc/{pid}/cmdline")) {
                if bytes.windows(needle.len()).any(|w| w == needle) {
                    hits.push(pid);
                }
            }
        }
        hits.sort_unstable();
        hits
    }

    fn wait_exit(child: &mut Child, timeout: Duration) -> Option<std::process::ExitStatus> {
        let deadline = Instant::now() + timeout;
        loop {
            if let Some(status) = child.try_wait().expect("try_wait hxd") {
                return Some(status);
            }
            if Instant::now() >= deadline {
                return None;
            }
            std::thread::sleep(Duration::from_millis(25));
        }
    }

    // 16. When the client goes away (stdin EOF, as when a client process is
    //     killed) while a long command runs, hxd aborts it and no bwrap,
    //     shell, python or scope process survives in the distro.
    #[test]
    fn client_disconnect_kills_running_command_and_leaves_no_processes() {
        let (_bt, _policy, root) = suite();
        let token = unique("client-kill");
        let started_name = format!("{token}.started");
        let started_path = root.join(&started_name);
        let _guard = Cleanup::file(&started_path);
        assert!(
            Path::new(HXD_BINARY).is_file(),
            "{HXD_BINARY} is not installed (provisioning §4.4)"
        );
        let root_s = root.to_string_lossy().into_owned();
        let mut child = Command::new(HXD_BINARY)
            .args([
                "serve",
                "--root",
                &root_s,
                "--backend",
                "sandbox",
                "--shell",
                "bash",
            ])
            .env_clear()
            .env(
                "PATH",
                "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            )
            .env("HOME", "/home/hx")
            .env("LANG", "C.UTF-8")
            .stdin(Stdio::piped())
            .stdout(Stdio::null())
            .stderr(Stdio::piped())
            .spawn()
            .expect("cannot start installed hxd");
        let mut stdin = child.stdin.take().expect("hxd stdin pipe");
        let cmd =
            format!("touch {started_name}; python3 -c 'import time; time.sleep(60) # {token}'");
        let req = json!({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "bash",
            "params": {"cmd": cmd, "timeout_ms": 60000}
        });
        writeln!(stdin, "{req}").expect("write bash request to hxd");
        stdin.flush().expect("flush bash request");

        let start_deadline = Instant::now() + Duration::from_secs(10);
        loop {
            if started_path.exists() {
                break;
            }
            if let Some(status) = child.try_wait().expect("try_wait hxd") {
                let mut err = String::new();
                if let Some(mut stderr) = child.stderr.take() {
                    let _ = stderr.read_to_string(&mut err);
                }
                panic!("hxd exited before the long command started: {status}; stderr={err}");
            }
            if Instant::now() >= start_deadline {
                let _ = child.kill();
                let _ = child.wait();
                panic!("sandboxed long command did not start within 10s");
            }
            std::thread::sleep(Duration::from_millis(25));
        }

        // Closing stdin is the EOF a dying client produces; hxd must abort the
        // active child instead of waiting for its 60 s timeout.
        drop(stdin);
        let status = wait_exit(&mut child, Duration::from_secs(10)).unwrap_or_else(|| {
            let _ = child.kill();
            let _ = child.wait();
            panic!("hxd did not exit within 10s after client EOF");
        });
        let mut err = String::new();
        if let Some(mut stderr) = child.stderr.take() {
            let _ = stderr.read_to_string(&mut err);
        }
        assert!(
            status.success(),
            "hxd exited with {status} after client EOF; stderr={err}"
        );

        let cleanup_deadline = Instant::now() + Duration::from_secs(4);
        loop {
            let hits = pids_containing(&token);
            if hits.is_empty() {
                break;
            }
            if Instant::now() >= cleanup_deadline {
                panic!("processes outlived the killed client: pids {hits:?} contain {token}");
            }
            std::thread::sleep(Duration::from_millis(50));
        }
    }

    // 17. Provisioning configuration is visible in the distro itself, not
    //     only hidden inside the sandbox: no Windows mounts, no WSLInterop.
    #[test]
    fn distro_has_no_windows_drives_or_interop() {
        let _ = suite();
        let mut drives = Vec::new();
        if let Ok(entries) = fs::read_dir("/mnt") {
            for entry in entries.flatten() {
                let name = entry.file_name().to_string_lossy().into_owned();
                let bytes = name.as_bytes();
                if bytes.len() == 1 && bytes[0].is_ascii_alphabetic() {
                    drives.push(name);
                }
            }
        }
        drives.sort();
        assert!(
            drives.is_empty(),
            "Windows drive mounts are still present under /mnt: {drives:?} (wsl.conf automount)"
        );
        assert!(
            !Path::new("/mnt/c").exists(),
            "/mnt/c exists in the dedicated distro; automount is not disabled"
        );
        assert!(
            !Path::new("/proc/sys/fs/binfmt_misc/WSLInterop").exists(),
            "WSLInterop is registered; interop is not disabled"
        );
    }

    // 18. The installed hxd binary and its parent chain are root-owned and not
    //     writable by hx.
    #[test]
    fn installed_hxd_and_parents_are_root_owned_and_not_writable() {
        let _ = suite();
        for path in [
            "/usr",
            "/usr/local",
            "/usr/local/libexec",
            "/usr/local/libexec/hx",
        ] {
            let md =
                fs::symlink_metadata(path).unwrap_or_else(|e| panic!("cannot stat {path}: {e}"));
            assert!(!md.file_type().is_symlink(), "{path} must not be a symlink");
            assert_eq!(md.uid(), 0, "{path} is not owned by root");
            assert_eq!(
                md.mode() & 0o022,
                0,
                "{path} is group or world writable (mode {:o})",
                md.mode() & 0o7777
            );
        }
        let md = fs::symlink_metadata(HXD_BINARY)
            .unwrap_or_else(|e| panic!("cannot stat {HXD_BINARY}: {e}"));
        assert!(
            md.file_type().is_file(),
            "{HXD_BINARY} must be a regular file, not a symlink or directory"
        );
        assert_eq!(md.uid(), 0, "{HXD_BINARY} is not owned by root");
        assert_eq!(
            md.mode() & 0o7777,
            0o755,
            "{HXD_BINARY} must be mode 0755 (got {:o})",
            md.mode() & 0o7777
        );
        assert!(
            fs::OpenOptions::new().write(true).open(HXD_BINARY).is_err(),
            "{HXD_BINARY} is writable by hx"
        );
    }
}
