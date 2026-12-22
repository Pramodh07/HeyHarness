//! One-time setup, uninstall and diagnostics for the Windows sandbox identity.
//!
//! `setup` creates a local standard user (`hx-sandbox` by default) with a
//! random password stored in the current user's Windows Credential Manager,
//! and adds an outbound Windows Firewall block rule scoped to that user.
//! Requires an elevated terminal once. `uninstall` reverses all of it.

#[cfg(windows)]
mod imp {
    use crate::error::{Error, Result};
    use crate::shell::Shell;
    use crate::win;
    use std::path::Path;
    use std::process::Command;

    pub const DEFAULT_USER: &str = "hx-sandbox";
    pub const FIREWALL_RULE: &str = "hxd-sandbox-block";

    fn run_ps(script: &str) -> std::io::Result<std::process::Output> {
        Command::new("powershell")
            .args([
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                script,
            ])
            .output()
    }

    fn ps_ok(script: &str) -> std::result::Result<(), String> {
        match run_ps(script) {
            Ok(o) if o.status.success() => Ok(()),
            Ok(o) => Err(format!(
                "PowerShell command failed: {}",
                String::from_utf8_lossy(&o.stderr).trim()
            )),
            Err(e) => Err(format!("cannot run powershell: {e}")),
        }
    }

    pub fn firewall_rule_present() -> bool {
        let script = format!(
            "if (Get-NetFirewallRule -DisplayName '{FIREWALL_RULE}' -ErrorAction SilentlyContinue) {{ exit 0 }} else {{ exit 1 }}"
        );
        run_ps(&script).map(|o| o.status.success()).unwrap_or(false)
    }

    pub fn creds() -> Option<(String, String)> {
        match win::cred_load() {
            Ok(Some((user, pass))) if !user.is_empty() && !pass.is_empty() => Some((user, pass)),
            _ => None,
        }
    }

    fn require_admin() -> Result<()> {
        if !win::is_elevated() {
            return Err(Error::denied(
                "this command needs an elevated (Administrator) terminal; re-run it from an \
                 elevated prompt",
            ));
        }
        Ok(())
    }

    pub fn grant(path: &str, user: &str, read_only: bool) -> Result<()> {
        let canonical = std::fs::canonicalize(path)
            .map_err(|e| Error::invalid(format!("cannot resolve {path}: {e}")))?;
        let perm = if read_only { "(OI)(CI)RX" } else { "(OI)(CI)M" };
        let spec = format!("{user}:{perm}");
        let status = Command::new("icacls")
            .arg(&canonical)
            .arg("/grant")
            .arg(&spec)
            .arg("/T")
            .arg("/Q")
            .status()
            .map_err(|e| Error::failed(format!("cannot run icacls: {e}")))?;
        if !status.success() {
            return Err(Error::failed(format!(
                "icacls /grant {spec} failed on {}",
                canonical.display()
            )));
        }
        println!(
            "granted {user} {} on {}",
            if read_only { "read+execute" } else { "modify" },
            canonical.display()
        );
        Ok(())
    }

    pub fn setup(user: &str, grants: &[String]) -> Result<()> {
        require_admin()?;
        if user.eq_ignore_ascii_case("Administrator") {
            return Err(Error::invalid(
                "refusing to use the built-in Administrator account",
            ));
        }

        let exists = win::user_exists(user).map_err(Error::failed)?;
        if exists {
            match creds() {
                Some((stored_user, _)) if stored_user.eq_ignore_ascii_case(user) => {
                    println!("sandbox user '{user}' already exists; reusing stored credential");
                }
                _ => {
                    return Err(Error::failed(format!(
                        "local user '{user}' exists but no matching credential is stored; run \
                         `hxd uninstall` first, then `hxd setup` again"
                    )));
                }
            }
        } else {
            let password = win::random_password(40).map_err(Error::failed)?;
            win::user_add(user, &password).map_err(Error::failed)?;
            if !win::user_exists(user).map_err(Error::failed)? {
                return Err(Error::failed(format!("user '{user}' was not created")));
            }
            win::cred_store(user, &password).map_err(Error::failed)?;
            println!("created local user '{user}' and stored its credential in Credential Manager");
        }

        let rule_script = format!(
            "Remove-NetFirewallRule -DisplayName '{FIREWALL_RULE}' -ErrorAction SilentlyContinue | Out-Null; \
             New-NetFirewallRule -DisplayName '{FIREWALL_RULE}' -Direction Outbound -LocalUser '{user}' \
             -Action Block -Profile Any | Out-Null"
        );
        ps_ok(&rule_script).map_err(Error::failed)?;
        if !firewall_rule_present() {
            return Err(Error::failed(
                "firewall rule was created but could not be read back; per-user firewall rules may \
                 be unsupported on this Windows build",
            ));
        }
        println!("added outbound firewall block rule '{FIREWALL_RULE}' for '{user}'");

        for g in grants {
            grant(g, user, false)?;
        }
        println!();
        println!("Sandbox identity ready. Next:");
        println!("  1. Grant workspace access:  hxd grant <workspace-dir>");
        println!("  2. For sandboxed builds, grant read access to toolchains that live under your");
        println!("     profile:                  hxd grant <toolchain-dir> --read");
        println!("  3. Check everything:        hxd doctor");
        Ok(())
    }

    pub fn uninstall() -> Result<()> {
        require_admin()?;
        let (stored_user, _) = match win::cred_load() {
            Ok(Some((u, p))) => (u, p),
            _ => (DEFAULT_USER.to_string(), String::new()),
        };
        let user = if stored_user.is_empty() {
            DEFAULT_USER.to_string()
        } else {
            stored_user
        };

        let _ = run_ps(&format!(
            "Remove-NetFirewallRule -DisplayName '{FIREWALL_RULE}' -ErrorAction SilentlyContinue | Out-Null"
        ));
        win::cred_delete().map_err(Error::failed)?;
        win::user_del(&user).map_err(Error::failed)?;
        println!("removed firewall rule, stored credential and user '{user}' (if present)");
        println!(
            "note: workspace ACL entries for that SID are left in place; they grant nothing once the user is gone"
        );
        Ok(())
    }

    pub fn doctor(root: &str) -> Result<()> {
        let line = |name: &str, ok: bool, detail: &str| {
            println!(
                "{:<18} {}  {}",
                format!("{name}:"),
                if ok { "ok  " } else { "MISS" },
                detail
            );
        };
        println!("hxd doctor");
        println!(
            "  windows          {}",
            if cfg!(windows) { "yes" } else { "no" }
        );

        let elevated = win::is_elevated();
        line(
            "admin",
            elevated,
            if elevated {
                "elevated"
            } else {
                "not elevated (only setup/uninstall/grant need this)"
            },
        );

        let user = match creds() {
            Some((u, _)) => u,
            None => DEFAULT_USER.to_string(),
        };
        let user_ok = win::user_exists(&user).unwrap_or(false);
        line("sandbox user", user_ok, &user);
        let cred_ok = creds().is_some();
        line(
            "credential",
            cred_ok,
            if cred_ok {
                "stored in Credential Manager"
            } else {
                "run `hxd setup` from an elevated prompt"
            },
        );
        let fw = firewall_rule_present();
        line("firewall rule", fw, FIREWALL_RULE);
        let backend = if user_ok && cred_ok && fw {
            "windows-sandbox-user"
        } else {
            "windows-identity (no read isolation!)"
        };
        line("effective backend", user_ok && cred_ok && fw, backend);

        match Shell::detect("auto") {
            Ok(sh) => line("shell", true, &sh.describe()),
            Err(e) => line("shell", false, &e.message),
        }
        let root_ok = Path::new(root).is_dir();
        line("workspace", root_ok, root);

        if !(user_ok && cred_ok && fw) {
            println!();
            println!(
                "Sandbox identity is not fully provisioned. Commands will run with scrubbed env"
            );
            println!("and job limits, but WITHOUT filesystem isolation from your profile.");
        }
        Ok(())
    }
}

#[cfg(windows)]
pub use imp::{DEFAULT_USER, FIREWALL_RULE, creds, doctor, grant, setup, uninstall};

#[cfg(not(windows))]
mod imp {
    use crate::error::{Error, Result};

    pub const DEFAULT_USER: &str = "hx-sandbox";
    pub const FIREWALL_RULE: &str = "hxd-sandbox-block";

    pub fn creds() -> Option<(String, String)> {
        None
    }
    pub fn setup(_user: &str, _grants: &[String]) -> Result<()> {
        Err(Error::failed(
            "`hxd setup` is Windows-only; WSL2 provisioning is human-run via scripts/wsl/",
        ))
    }
    pub fn uninstall() -> Result<()> {
        Err(Error::failed(
            "`hxd uninstall` is Windows-only; see scripts/wsl/uninstall.ps1 to remove the distro",
        ))
    }
    pub fn grant(_path: &str, _user: &str, _read_only: bool) -> Result<()> {
        Err(Error::failed("`hxd grant` is Windows-only"))
    }
    #[cfg(not(target_os = "linux"))]
    pub fn doctor(_root: &str) -> Result<()> {
        Err(Error::failed(
            "hxd doctor is not implemented on this platform",
        ))
    }
}

#[cfg(not(windows))]
pub use imp::{DEFAULT_USER, FIREWALL_RULE, creds, grant, setup, uninstall};

#[cfg(not(any(windows, target_os = "linux")))]
pub use imp::doctor;

/// Read-only Linux diagnostics / fail-closed preflight. Never creates users,
/// changes ownership/ACLs or edits distro configuration; provisioning is
/// human-run (design §4, §8). Exits non-zero when any check fails.
#[cfg(target_os = "linux")]
mod linux_imp {
    use crate::error::{Error, Result};
    use crate::policy::Policy;
    use crate::sandbox::BwrapSandbox;
    use crate::shell::Shell;
    use crate::tools::bash::BashTool;
    use std::fs;
    use std::os::unix::fs::MetadataExt;
    use std::path::Path;
    use std::sync::Arc;

    /// Root-owned, mode 0755 installed Linux `hxd` (design §4.4).
    pub const LINUX_HXD_BINARY: &str = "/usr/local/libexec/hx/hxd";

    struct Report {
        failures: usize,
    }

    impl Report {
        fn new() -> Self {
            Self { failures: 0 }
        }

        fn line(&mut self, name: &str, ok: bool, detail: &str) {
            if !ok {
                self.failures += 1;
            }
            println!(
                "{:<18} {}  {}",
                format!("{name}:"),
                if ok { "ok  " } else { "MISS" },
                detail
            );
        }
    }

    /// Resolve a uid to its `/etc/passwd` entry without NSS side effects that
    /// might reach the network; returns `(name, home)`.
    fn passwd_entry(uid: u32) -> Option<(String, String)> {
        let text = fs::read_to_string("/etc/passwd").ok()?;
        for line in text.lines() {
            let mut fields = line.split(':');
            let name = fields.next()?;
            let _password = fields.next()?;
            let id = fields.next()?;
            let _gid = fields.next()?;
            let _gecos = fields.next()?;
            let home = fields.next()?;
            if id.parse::<u32>().ok() == Some(uid) {
                return Some((name.to_string(), home.to_string()));
            }
        }
        None
    }

    /// Require `path` to be a root-owned, non-symlink with no group/world
    /// write bits.
    fn root_owned_clean(path: &Path) -> std::result::Result<fs::Metadata, String> {
        let md = fs::symlink_metadata(path)
            .map_err(|e| format!("cannot stat {}: {e}", path.display()))?;
        if md.file_type().is_symlink() {
            return Err(format!("{} is a symlink", path.display()));
        }
        if md.uid() != 0 {
            return Err(format!(
                "{} is owned by uid {}, not root",
                path.display(),
                md.uid()
            ));
        }
        if md.mode() & 0o022 != 0 {
            return Err(format!(
                "{} is group/world writable (mode {:o})",
                path.display(),
                md.mode() & 0o7777
            ));
        }
        Ok(md)
    }

    fn check_root_chain(paths: &[&str]) -> std::result::Result<(), String> {
        for path in paths {
            root_owned_clean(Path::new(path))?;
        }
        Ok(())
    }

    /// No Windows drive mounts under `/mnt` (automount disabled).
    fn windows_drive_mounts() -> Vec<String> {
        let mut found = Vec::new();
        let Ok(entries) = fs::read_dir("/mnt") else {
            return found;
        };
        for entry in entries.flatten() {
            let name = entry.file_name().to_string_lossy().into_owned();
            let bytes = name.as_bytes();
            if bytes.len() == 1 && bytes[0].is_ascii_alphabetic() {
                found.push(format!("/mnt/{name}"));
            }
        }
        found.sort();
        found
    }

    fn excerpt(text: &str) -> String {
        let line = text.lines().next().unwrap_or("").trim();
        if line.chars().count() > 120 {
            let short: String = line.chars().take(120).collect();
            format!("{short}...")
        } else {
            line.to_string()
        }
    }

    pub fn doctor(root: &str) -> Result<()> {
        let mut report = Report::new();
        println!("hxd doctor (linux / WSL2 backend)");

        // SAFETY: getuid takes no pointers and cannot fail.
        let uid = unsafe { libc::getuid() };
        report.line("uid", uid != 0, &format!("{uid} (must not be 0)"));
        let (user_name, home) = passwd_entry(uid).unwrap_or_default();
        let user_detail = if user_name.is_empty() {
            "uid is not in /etc/passwd".to_string()
        } else {
            format!("{user_name} (home {home}; expected hx at /home/hx)")
        };
        report.line(
            "user",
            user_name == "hx" && home == "/home/hx",
            &user_detail,
        );

        let bus = format!("/run/user/{uid}/bus");
        let bus_ok = Path::new(&bus).exists();
        report.line(
            "user manager",
            bus_ok,
            if bus_ok {
                &bus
            } else {
                "user systemd bus missing (lingering disabled or systemd not running)"
            },
        );

        // Provisioning effects, not just wsl.conf contents.
        let drives = windows_drive_mounts();
        let drive_detail = if drives.is_empty() {
            "no /mnt/<drive> mounts".to_string()
        } else {
            format!("unexpected Windows drive mount(s): {}", drives.join(", "))
        };
        report.line("no windows drives", drives.is_empty(), &drive_detail);
        let interop = Path::new("/proc/sys/fs/binfmt_misc/WSLInterop");
        report.line(
            "interop off",
            !interop.exists(),
            if interop.exists() {
                "WSLInterop is registered"
            } else {
                "WSLInterop absent"
            },
        );
        let init = Path::new("/init");
        report.line(
            "no /init",
            !init.exists(),
            if init.exists() {
                "/init exists"
            } else {
                "/init absent"
            },
        );

        // Installed binary and its parent directories are root-owned and not
        // group/world writable.
        let chain = [
            "/usr",
            "/usr/local",
            "/usr/local/libexec",
            "/usr/local/libexec/hx",
        ];
        match check_root_chain(&chain).and_then(|_| root_owned_clean(Path::new(LINUX_HXD_BINARY))) {
            Ok(md) => {
                let mode = md.mode() & 0o7777;
                let ok = md.is_file() && mode == 0o755;
                report.line(
                    "hxd binary",
                    ok,
                    &format!("{LINUX_HXD_BINARY} root-owned mode {mode:o}"),
                );
            }
            Err(e) => report.line("hxd binary", false, &e),
        }

        // Sandbox prerequisites and functional probes.
        match BwrapSandbox::new(Path::new(root)) {
            Ok(sb) => {
                let workspace = sb.workspace().to_path_buf();
                report.line(
                    "workspace",
                    true,
                    &format!("canonical under /home/hx/work: {}", workspace.display()),
                );
                report.line("sandbox", true, "bwrap + systemd-run + systemctl available");
                match Shell::detect("bash") {
                    Ok(shell) => {
                        report.line("shell", true, &shell.describe());
                        match Policy::new(&workspace) {
                            Ok(policy) => {
                                let bash = BashTool::new(
                                    Arc::new(sb),
                                    Arc::new(policy),
                                    shell,
                                    8_192,
                                    20_000,
                                );
                                run_sandbox_probes(&mut report, &bash);
                            }
                            Err(e) => report.line("policy", false, &e.message),
                        }
                    }
                    Err(e) => report.line("shell", false, &e.message),
                }
            }
            Err(e) => {
                let msg = e.message;
                report.line("workspace", false, &msg);
                report.line("sandbox", false, "not probed (prerequisites missing)");
            }
        }

        if report.failures == 0 {
            Ok(())
        } else {
            Err(Error::failed(format!(
                "{} Linux preflight check(s) failed",
                report.failures
            )))
        }
    }

    /// One functional probe under the exact production flags (bwrap + seccomp
    /// + cgroup scope), plus an exit-status propagation probe (design §6.7, §8).
    fn run_sandbox_probes(report: &mut Report, bash: &BashTool) {
        let hxd_pid = std::process::id();
        // bwrap is PID 1 of the new PID namespace, so the shell itself must
        // not be PID 1. The workspace bind creates the parent directories
        // `/home/hx/work`, but no host home contents may be visible.
        let probe = format!(
            r#"set -eu
test "$$" -ne 1
test "$(cat /proc/1/comm)" = "bwrap"
test ! -e /proc/{hxd_pid}
test "$(id -u)" -ne 0
test "$PATH" = "/usr/local/bin:/usr/bin:/bin"
test -z "${{XDG_RUNTIME_DIR:-}}"
test ! -e /mnt
test ! -e /home/hx/.ssh
test ! -e /home/hx/.aws
test ! -e /home/hx/.config
test "$(ls -A /home/hx)" = "work"
test ! -e /run
test ! -e /root
test ! -e /sys
test ! -e /boot
tmp=".hx-doctor-$$"
trap 'rm -f "$tmp"' EXIT
printf ok > "$tmp"
rm -f "$tmp"
! unshare -U true 2>/dev/null
if command -v python3 >/dev/null 2>&1; then
  ! python3 -c 'import ctypes,sys; l=ctypes.CDLL(None,use_errno=True); r=l.ptrace(0,0,0,0); sys.exit(0 if r==-1 and ctypes.get_errno()==1 else 1)' 2>/dev/null
fi
! timeout 2 getent hosts example.com >/dev/null 2>&1
! (exec 3<>/dev/tcp/127.0.0.1/1) 2>/dev/null
printf 'HXD_PROBE_OK\n'
"#
        );
        match bash.run(&probe, None, Some(20_000)) {
            Ok(out) => {
                let ok =
                    out.exit_code == 0 && !out.timed_out && out.stdout.contains("HXD_PROBE_OK");
                if ok {
                    report.line(
                        "bwrap probe",
                        true,
                        "namespaces/env/fs/seccomp/network checks passed",
                    );
                } else {
                    let detail = if out.timed_out {
                        "timed out".to_string()
                    } else {
                        let stderr = excerpt(&out.stderr);
                        if stderr.is_empty() {
                            format!("exit {} (no stderr)", out.exit_code)
                        } else {
                            format!("exit {}: {stderr}", out.exit_code)
                        }
                    };
                    report.line("bwrap probe", false, &detail);
                }
            }
            Err(e) => report.line("bwrap probe", false, &e.message),
        }
        match bash.run("exit 42", None, Some(10_000)) {
            Ok(out) => {
                let ok = out.exit_code == 42 && !out.timed_out;
                report.line(
                    "scope exit code",
                    ok,
                    &format!("expected 42, got {}", out.exit_code),
                );
            }
            Err(e) => report.line("scope exit code", false, &e.message),
        }
    }
}

#[cfg(target_os = "linux")]
pub use linux_imp::doctor;
