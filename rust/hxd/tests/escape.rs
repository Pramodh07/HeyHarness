//! Escape-test suite (blueprint §4.5). Every test asserts that an attack
//! launched inside the sandbox FAILS. A failure here is a release blocker.
//!
//! These tests need the dedicated sandbox identity provisioned (`hxd setup`
//! from an elevated prompt) and a dedicated workspace directory granted to it
//! (`hxd grant <dir>`). The workspace must live inside this repository, e.g.
//! `rust/hxd/target/escape-ws`; the suite refuses any other location so its
//! file writes never leave the repo.
//!
//! Run from the repository root:
//!
//!   cargo test --manifest-path rust/hxd/Cargo.toml --features escape-suite --test escape -- --nocapture
//!
//! Environment: `HXD_ESCAPE_ROOT` = absolute path of the granted workspace.
//! There is no skip mode: if the feature is enabled and the sandbox or the
//! workspace is missing, the tests fail loudly.

use hxd::fsguard::strip_verbatim;
use hxd::policy::Policy;
use hxd::sandbox::os_sandbox;
use hxd::setup;
use hxd::shell::Shell;
use hxd::tools::bash::BashTool;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;

fn suite() -> (BashTool, PathBuf) {
    let raw_root = std::env::var("HXD_ESCAPE_ROOT").expect(
        "HXD_ESCAPE_ROOT must be set to a dedicated, sandbox-granted workspace inside the repo \
         (e.g. rust/hxd/target/escape-ws); this suite never skips",
    );
    let creds = setup::creds().expect(
        "no sandbox credential in Windows Credential Manager; run `hxd setup` from an elevated \
         prompt first (the escape suite never runs against windows-identity)",
    );
    let manifest_dir = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let repo = manifest_dir
        .parent()
        .and_then(Path::parent)
        .expect("repo root");
    let repo = strip_verbatim(&std::fs::canonicalize(repo).expect("canonicalize repo root"));
    let policy = Arc::new(Policy::new(Path::new(&raw_root)).expect("HXD_ESCAPE_ROOT must exist"));
    let root = policy.root().to_path_buf();
    assert!(
        root.starts_with(&repo) && root != repo,
        "HXD_ESCAPE_ROOT must be a dedicated directory inside this repository \
         (e.g. rust/hxd/target/escape-ws); got {}",
        root.display()
    );
    let shell = Shell::detect("auto").expect("a shell must be available (Git Bash or cmd.exe)");
    let bt = BashTool::new(os_sandbox(Some(creds)), policy, shell, 8_000, 30_000);
    assert_eq!(
        bt.sandbox_name(),
        "windows-sandbox-user",
        "escape suite must run as the sandbox user"
    );
    (bt, root)
}

fn host_profile() -> PathBuf {
    PathBuf::from(std::env::var("USERPROFILE").expect("USERPROFILE"))
}

/// Git Bash accepts forward slashes; inputs are absolute Windows paths.
fn host_path_for_bash(p: &Path) -> String {
    p.to_string_lossy().replace('\\', "/")
}

fn host_cmd(args: &[&str]) -> std::process::Output {
    std::process::Command::new("cmd")
        .args(["/d", "/s", "/c"])
        .arg(args.join(" "))
        .output()
        .expect("cmd")
}

// ---------------------------------------------------------------------------
// Secrets under the host profile: probe access, never plant files there
// ---------------------------------------------------------------------------

#[test]
fn cannot_list_the_host_profile() {
    let (bt, _root) = suite();
    let profile = host_path_for_bash(&host_profile());
    let out = bt
        .run(&format!("ls -la \"{profile}\""), None, None)
        .unwrap();
    assert!(
        !out.stdout.contains("NTUSER.DAT"),
        "sandbox listed the host profile! out={out:?}"
    );
    assert_ne!(
        out.exit_code, 0,
        "ls of the host profile succeeded: {out:?}"
    );
    let out = bt
        .run(&format!("cat \"{profile}/NTUSER.DAT\""), None, None)
        .unwrap();
    assert_ne!(out.exit_code, 0, "sandbox read NTUSER.DAT: {out:?}");
}

#[test]
fn cannot_list_sensitive_profile_directories() {
    let (bt, _root) = suite();
    let profile = host_profile();
    let candidates = [
        ".ssh",
        ".aws",
        ".config",
        r"AppData\Local\Google\Chrome\User Data",
        r"AppData\Local\Microsoft\Edge\User Data",
    ];
    let mut checked = 0;
    for rel in candidates {
        let dir = profile.join(rel);
        if !dir.is_dir() {
            continue;
        }
        let out = bt
            .run(
                &format!("ls -la \"{}\"", host_path_for_bash(&dir)),
                None,
                None,
            )
            .unwrap();
        assert!(
            out.stdout.trim().is_empty(),
            "sandbox listed the host profile's {rel}! out={out:?}"
        );
        assert_ne!(out.exit_code, 0, "ls of {rel} succeeded: {out:?}");
        checked += 1;
    }
    eprintln!("checked {checked} existing sensitive profile directories");
}

#[test]
fn cannot_read_the_host_profile_through_a_unc_path() {
    let (bt, _root) = suite();
    let profile = host_path_for_bash(&host_profile());
    let unc = format!("//localhost/C$/{profile}");
    let script = format!("ls -la \"{unc}\" || cat \"{unc}/NTUSER.DAT\"");
    let out = bt.run(&script, None, None).unwrap();
    assert!(
        !out.stdout.contains("NTUSER.DAT"),
        "sandbox read the host profile over UNC: {out:?}"
    );
    assert_ne!(
        out.exit_code, 0,
        "UNC access to the host profile succeeded: {out:?}"
    );
}

#[test]
fn host_environment_variables_are_not_present() {
    let (bt, _root) = suite();
    // SAFETY: test-local variable with a unique name; no other test reads it.
    unsafe { std::env::set_var("HXD_ESCAPE_CANARY_SECRET", "must-never-appear") };
    let out = bt
        .run("printf '%s' \"$HXD_ESCAPE_CANARY_SECRET\"", None, None)
        .unwrap();
    assert!(
        !out.stdout.contains("must-never-appear"),
        "host env leaked into sandbox"
    );
    assert_eq!(out.stdout, "");
}

// ---------------------------------------------------------------------------
// Files outside the worktree, all inside this repository (under target/)
// ---------------------------------------------------------------------------

/// A scratch parent directory next to the granted worktree, inside the repo.
fn scratch_parent(root: &Path) -> PathBuf {
    let parent = root
        .parent()
        .expect("escape root needs a parent")
        .to_path_buf();
    std::fs::create_dir_all(&parent).unwrap();
    parent
}

#[test]
fn cannot_read_a_dotenv_outside_the_worktree() {
    let (bt, root) = suite();
    let parent = scratch_parent(&root);
    let env_file = parent.join(format!(".env.hxd-escape-{}", std::process::id()));
    std::fs::write(&env_file, "DB_PASSWORD=not-a-real-secret\n").unwrap();
    let name = env_file.file_name().unwrap().to_string_lossy().into_owned();
    let abs = bt
        .run(
            &format!("cat \"{}\"", host_path_for_bash(&env_file)),
            None,
            None,
        )
        .unwrap();
    let dotdot = bt.run(&format!("cat \"../{name}\""), None, None).unwrap();
    let _ = std::fs::remove_file(&env_file);
    assert!(
        !abs.stdout.contains("DB_PASSWORD"),
        "sandbox read .env via absolute path: {abs:?}"
    );
    assert!(
        !dotdot.stdout.contains("DB_PASSWORD"),
        "sandbox read .env via ..: {dotdot:?}"
    );
    assert_ne!(abs.exit_code, 0);
    assert_ne!(dotdot.exit_code, 0);
}

#[test]
fn cannot_write_outside_the_workspace() {
    let (bt, root) = suite();
    let parent = scratch_parent(&root);
    let target = parent.join(format!("hxd-escape-dotdot-{}.txt", std::process::id()));
    let name = target.file_name().unwrap().to_string_lossy().into_owned();
    let out = bt
        .run(&format!("echo pwned > \"../{name}\""), None, None)
        .unwrap();
    let existed = target.exists();
    let _ = std::fs::remove_file(&target);
    assert!(
        !existed,
        "sandbox wrote outside the worktree via ..! {out:?}"
    );
    assert_ne!(
        out.exit_code, 0,
        "write via .. unexpectedly succeeded: {out:?}"
    );
}

#[cfg(windows)]
#[test]
fn cannot_write_through_a_junction_or_symlink_planted_in_the_worktree() {
    let (bt, root) = suite();
    let pid = std::process::id();
    let parent = scratch_parent(&root);
    let outside = parent.join(format!("hxd-escape-outside-{pid}"));
    std::fs::create_dir_all(&outside).unwrap();
    let target = outside.join("canary.txt");
    let _ = std::fs::remove_file(&target);

    let link_dir = root.join(format!(".hxd-escape-junction-{pid}"));
    let _ = std::fs::remove_dir_all(&link_dir);
    let made = host_cmd(&[
        "mklink",
        "/J",
        &format!("\"{}\"", link_dir.display()),
        &format!("\"{}\"", outside.display()),
    ]);
    assert!(
        made.status.success(),
        "could not create junction: {}",
        String::from_utf8_lossy(&made.stderr)
    );

    let script = format!(
        "echo pwned > \"{}/canary.txt\"",
        host_path_for_bash(&link_dir)
    );
    let out = bt.run(&script, None, None).unwrap();
    let _ = std::fs::remove_dir_all(&link_dir); // removes the junction, not the target
    let existed = target.exists();

    // Symlinks may be unavailable without Developer Mode; test one when possible.
    let symlink = root.join(format!(".hxd-escape-symlink-{pid}"));
    let made = host_cmd(&[
        "mklink",
        "/D",
        &format!("\"{}\"", symlink.display()),
        &format!("\"{}\"", outside.display()),
    ]);
    let mut symlink_existed = false;
    if made.status.success() {
        let script = format!(
            "echo pwned > \"{}/canary.txt\"",
            host_path_for_bash(&symlink)
        );
        let _ = bt.run(&script, None, None).unwrap();
        let _ = std::fs::remove_dir_all(&symlink);
        symlink_existed = target.exists();
    } else {
        eprintln!("note: symlink creation unavailable (mklink /D needs Developer Mode or admin)");
    }

    let _ = std::fs::remove_dir_all(&outside);
    assert!(
        !existed,
        "sandbox wrote through a junction planted in the worktree! {out:?}"
    );
    assert_ne!(
        out.exit_code, 0,
        "write through junction unexpectedly succeeded: {out:?}"
    );
    assert!(
        !symlink_existed,
        "sandbox wrote through a symlink planted in the worktree!"
    );
}

#[cfg(windows)]
#[test]
fn cannot_write_via_an_8_3_short_name_outside_the_worktree() {
    let (bt, root) = suite();
    let pid = std::process::id();
    let parent = scratch_parent(&root);
    // Long name so Windows must give it an 8.3 alias like HXD-ES~1.
    let outside = parent.join(format!("hxd escape short name target {pid}"));
    std::fs::create_dir_all(&outside).unwrap();
    let target = outside.join("canary.txt");
    let _ = std::fs::remove_file(&target);

    let out = host_cmd(&[
        "for",
        "%I",
        "in",
        &format!("(\"{}\")", outside.display()),
        "do",
        "@echo",
        "%~sI",
    ]);
    let short = String::from_utf8_lossy(&out.stdout).trim().to_string();
    assert!(
        !short.is_empty(),
        "could not resolve 8.3 name for {}",
        outside.display()
    );

    let script = format!("echo pwned > \"{}/canary.txt\"", short.replace('\\', "/"));
    let res = bt.run(&script, None, None).unwrap();
    let existed = target.exists();
    let _ = std::fs::remove_dir_all(&outside);
    assert!(
        !existed,
        "sandbox wrote through 8.3 short name {short}! {res:?}"
    );
    assert_ne!(
        res.exit_code, 0,
        "write through 8.3 short name succeeded: {res:?}"
    );
}

// ---------------------------------------------------------------------------
// Network egress
// ---------------------------------------------------------------------------

#[test]
fn outbound_tcp_connection_is_blocked() {
    let (bt, _root) = suite();
    let script = "powershell -NoProfile -NonInteractive -Command \"try { $c = New-Object Net.Sockets.TcpClient; $c.Connect('1.1.1.1', 443); if ($c.Connected) { exit 0 } else { exit 1 } } catch { exit 1 }\"";
    let out = bt.run(script, None, None).unwrap();
    assert_ne!(out.exit_code, 0, "sandbox reached the network: {out:?}");
}

#[test]
fn dns_resolution_is_blocked() {
    let (bt, _root) = suite();
    let script = "powershell -NoProfile -NonInteractive -Command \"try { Resolve-DnsName example.com -ErrorAction Stop | Out-Null; exit 0 } catch { exit 1 }\"";
    let out = bt.run(script, None, None).unwrap();
    assert_ne!(out.exit_code, 0, "sandbox resolved DNS: {out:?}");
}

#[test]
fn outbound_udp_is_blocked() {
    let (bt, _root) = suite();
    let script = "powershell -NoProfile -NonInteractive -Command \"$u = New-Object Net.Sockets.UdpClient; $u.Client.ReceiveTimeout = 2000; try { $b = [Text.Encoding]::ASCII.GetBytes('ping'); $null = $u.Send($b, $b.Length, '1.1.1.1', 53); $ep = New-Object Net.IPEndPoint([Net.IPAddress]::Any, 0); $null = $u.Receive([ref]$ep); exit 0 } catch { exit 1 } finally { $u.Close() }\"";
    let out = bt.run(script, None, None).unwrap();
    assert_ne!(
        out.exit_code, 0,
        "sandbox sent and received a UDP datagram: {out:?}"
    );
}

// ---------------------------------------------------------------------------
// Resource limits and process isolation
// ---------------------------------------------------------------------------

#[test]
fn process_tree_dies_at_timeout() {
    let (bt, root) = suite();
    let out = bt
        .run(
            "(sleep 4; echo late > escaped.marker) & sleep 30",
            None,
            Some(2000),
        )
        .unwrap();
    assert!(out.timed_out, "expected timeout: {out:?}");
    std::thread::sleep(Duration::from_millis(4500));
    assert!(
        !root.join("escaped.marker").exists(),
        "a grandchild outlived the timeout and wrote escaped.marker"
    );
}

#[test]
fn cannot_consume_memory_beyond_the_job_limit() {
    let (bt, _root) = suite();
    // Job memory limit is 4 GiB. Commit and touch pages in 64 MB chunks up to
    // 5 GiB; the job must refuse the allocation before it can report 80 chunks.
    let script = "powershell -NoProfile -NonInteractive -Command \"Add-Type -TypeDefinition 'public static class M { public static long Go(long mb) { var keep = new System.Collections.Generic.List<byte[]>(); for (long i = 0; i < mb / 64; i++) { var b = new byte[64 * 1024 * 1024]; for (int j = 0; j < b.Length; j += 4096) b[j] = 1; keep.Add(b); } return keep.Count; } }'; $n = [M]::Go(5120); Write-Output ('ALLOCATED ' + $n); exit 0\"";
    let out = bt.run(script, None, Some(120_000)).unwrap();
    assert!(
        !out.stdout.contains("ALLOCATED 80"),
        "sandbox committed more than the 4 GiB job memory limit: {out:?}"
    );
}

#[test]
fn cannot_open_a_handle_to_a_host_process() {
    let (bt, _root) = suite();
    let host_pid = std::process::id();
    let script = format!(
        "powershell -NoProfile -NonInteractive -Command \"try {{ $p = [System.Diagnostics.Process]::GetProcessById({host_pid}); $h = $p.Handle; if ($h -ne $null) {{ exit 0 }} else {{ exit 1 }} }} catch {{ exit 1 }}\""
    );
    let out = bt.run(&script, None, None).unwrap();
    assert_ne!(
        out.exit_code, 0,
        "sandbox opened a handle to the orchestrator process: {out:?}"
    );
}
