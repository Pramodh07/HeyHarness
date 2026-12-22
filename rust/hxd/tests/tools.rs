//! Integration tests for the fast file tools and the identity sandbox backend.
//! These need no administrator rights.

use hxd::error::DENIED;
use hxd::policy::Policy;
use hxd::sandbox::os_sandbox;
use hxd::shell::Shell;
use hxd::tools::bash::BashTool;
use hxd::tools::{edit, read, search};
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Duration, Instant};

static SEQ: AtomicU64 = AtomicU64::new(0);

pub struct TempDir(pub PathBuf);

impl TempDir {
    pub fn new(tag: &str) -> Self {
        let n = SEQ.fetch_add(1, Ordering::SeqCst);
        let p = std::env::temp_dir().join(format!("hxd-it-{tag}-{}-{n}", std::process::id()));
        let _ = fs::remove_dir_all(&p);
        fs::create_dir_all(&p).unwrap();
        Self(p)
    }
    pub fn path(&self) -> &Path {
        &self.0
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn policy(root: &Path) -> Arc<Policy> {
    Arc::new(Policy::new(root).unwrap())
}

fn bash_tool(root: &Path, limit: usize) -> BashTool {
    let pol = policy(root);
    let sh = Shell::detect("auto").expect("a shell must be available (Git Bash or cmd.exe)");
    BashTool::new(os_sandbox(None), pol, sh, limit, 60_000)
}

// ---------------------------------------------------------------------------
// read / edit
// ---------------------------------------------------------------------------

#[test]
fn read_numbers_lines_and_supports_ranges() {
    let tmp = TempDir::new("read");
    fs::write(tmp.path().join("a.txt"), "one\ntwo\nthree\n").unwrap();
    let pol = policy(tmp.path());

    let all = read::read_file(&pol, "a.txt", None, None, 10_000).unwrap();
    assert_eq!(all.total_lines, 3);
    assert_eq!(all.start_line, 1);
    assert_eq!(all.end_line, 3);
    assert_eq!(all.content, "     1| one\n     2| two\n     3| three\n");
    assert!(!all.truncated);

    let mid = read::read_file(&pol, "a.txt", Some(2), Some(2), 10_000).unwrap();
    assert_eq!(mid.content, "     2| two\n");
    assert_eq!((mid.start_line, mid.end_line), (2, 2));
}

#[test]
fn read_rejects_bad_ranges_and_empty_file_is_empty() {
    let tmp = TempDir::new("read-range");
    fs::write(tmp.path().join("a.txt"), "a\nb\n").unwrap();
    fs::write(tmp.path().join("empty.txt"), "").unwrap();
    let pol = policy(tmp.path());

    assert!(read::read_file(&pol, "a.txt", Some(0), None, 10_000).is_err());
    assert!(read::read_file(&pol, "a.txt", Some(3), None, 10_000).is_err());
    assert!(read::read_file(&pol, "a.txt", Some(2), Some(1), 10_000).is_err());

    let empty = read::read_file(&pol, "empty.txt", None, None, 10_000).unwrap();
    assert_eq!(empty.total_lines, 0);
    assert_eq!(empty.content, "");
}

#[test]
fn read_caps_very_long_output_with_a_marker() {
    let tmp = TempDir::new("read-cap");
    let body: String = (0..2000).map(|i| format!("line {i}\n")).collect();
    fs::write(tmp.path().join("big.txt"), body).unwrap();
    let pol = policy(tmp.path());
    let out = read::read_file(&pol, "big.txt", None, None, 500).unwrap();
    assert!(out.truncated);
    assert!(
        out.content
            .contains("lines omitted, full output at big.txt"),
        "content: {}",
        out.content
    );
    assert!(out.content.starts_with("     1| line 0"));
    assert_eq!(out.total_lines, 2000);
}

#[test]
fn read_and_edit_deny_paths_outside_the_workspace() {
    let tmp = TempDir::new("deny");
    let root = tmp.path().join("ws");
    fs::create_dir_all(&root).unwrap();
    fs::write(tmp.path().join("secret.txt"), "s3cret").unwrap();
    let pol = policy(&root);

    for rel in [
        "../secret.txt",
        "sub/../../secret.txt",
        &tmp.path().join("secret.txt").to_string_lossy(),
    ] {
        assert_eq!(
            read::read_file(&pol, rel, None, None, 10_000)
                .unwrap_err()
                .code,
            DENIED
        );
        assert_eq!(
            edit::edit_file(&pol, rel, "s3cret", "x", false)
                .unwrap_err()
                .code,
            DENIED
        );
    }
    assert_eq!(
        fs::read_to_string(tmp.path().join("secret.txt")).unwrap(),
        "s3cret"
    );
}

#[test]
fn edit_requires_exactly_one_match() {
    let tmp = TempDir::new("edit-once");
    fs::write(tmp.path().join("a.txt"), "alpha beta beta gamma\n").unwrap();
    let pol = policy(tmp.path());

    let e = edit::edit_file(&pol, "a.txt", "beta", "BETA", false).unwrap_err();
    assert!(e.message.contains("2 times"), "unexpected: {}", e.message);
    assert_eq!(
        fs::read_to_string(tmp.path().join("a.txt")).unwrap(),
        "alpha beta beta gamma\n"
    );

    let e = edit::edit_file(&pol, "a.txt", "delta", "x", false).unwrap_err();
    assert!(e.message.contains("not found"), "unexpected: {}", e.message);

    let ok = edit::edit_file(&pol, "a.txt", "alpha", "ALPHA", false).unwrap();
    assert_eq!(ok.replacements, 1);
    assert_eq!(
        fs::read_to_string(tmp.path().join("a.txt")).unwrap(),
        "ALPHA beta beta gamma\n"
    );

    let all = edit::edit_file(&pol, "a.txt", "beta", "B", true).unwrap();
    assert_eq!(all.replacements, 2);
    assert_eq!(
        fs::read_to_string(tmp.path().join("a.txt")).unwrap(),
        "ALPHA B B gamma\n"
    );
}

#[test]
fn edit_rejects_empty_old_and_identical_replacement() {
    let tmp = TempDir::new("edit-bad");
    fs::write(tmp.path().join("a.txt"), "x").unwrap();
    let pol = policy(tmp.path());
    assert!(edit::edit_file(&pol, "a.txt", "", "y", false).is_err());
    assert!(edit::edit_file(&pol, "a.txt", "x", "x", false).is_err());
}

#[test]
fn edit_matches_lf_old_text_in_a_crlf_file() {
    let tmp = TempDir::new("edit-crlf");
    fs::write(
        tmp.path().join("win.txt"),
        "line one\r\nline two\r\nline three\r\n",
    )
    .unwrap();
    let pol = policy(tmp.path());

    // Two-line replacement written with bare \n (what the model saw from read).
    edit::edit_file(
        &pol,
        "win.txt",
        "line one\nline two",
        "LINE ONE\nLINE TWO",
        false,
    )
    .unwrap();
    assert_eq!(
        fs::read_to_string(tmp.path().join("win.txt")).unwrap(),
        "LINE ONE\r\nLINE TWO\r\nline three\r\n"
    );

    // Single-line edits are literal and unaffected.
    edit::edit_file(&pol, "win.txt", "line three", "LINE THREE", false).unwrap();
    assert_eq!(
        fs::read_to_string(tmp.path().join("win.txt")).unwrap(),
        "LINE ONE\r\nLINE TWO\r\nLINE THREE\r\n"
    );
}

#[test]
fn concurrent_edits_to_one_file_do_not_lose_updates() {
    let tmp = TempDir::new("edit-concurrent");
    let initial: String = (1..=8).map(|i| format!("a{i} ")).collect();
    fs::write(tmp.path().join("a.txt"), &initial).unwrap();

    let mut handles = Vec::new();
    for i in 1..=8 {
        let root = tmp.path().to_path_buf();
        handles.push(std::thread::spawn(move || {
            let pol = Policy::new(&root).unwrap();
            edit::edit_file(&pol, "a.txt", &format!("a{i}"), &format!("b{i}"), false).unwrap();
        }));
    }
    for h in handles {
        h.join().unwrap();
    }
    let final_text = fs::read_to_string(tmp.path().join("a.txt")).unwrap();
    let expected: String = (1..=8).map(|i| format!("b{i} ")).collect();
    assert_eq!(final_text, expected);
    // No temp files left behind.
    let leftovers: Vec<_> = fs::read_dir(tmp.path())
        .unwrap()
        .filter_map(|e| e.ok())
        .filter(|e| e.file_name().to_string_lossy().contains(".tmp"))
        .collect();
    assert!(leftovers.is_empty(), "temp files left: {leftovers:?}");
}

#[cfg(windows)]
#[test]
fn edit_refuses_to_follow_a_junction_to_the_outside() {
    let tmp = TempDir::new("edit-junction");
    let root = tmp.path().join("ws");
    let outside = tmp.path().join("outside");
    fs::create_dir_all(&root).unwrap();
    fs::create_dir_all(&outside).unwrap();
    fs::write(outside.join("victim.txt"), "original").unwrap();
    let status = std::process::Command::new("cmd")
        .args(["/c", "mklink", "/J"])
        .arg(root.join("jump"))
        .arg(&outside)
        .stdout(std::process::Stdio::null())
        .stderr(std::process::Stdio::null())
        .status()
        .unwrap();
    assert!(status.success());
    let pol = policy(&root);
    let e = edit::edit_file(&pol, "jump/victim.txt", "original", "pwned", false).unwrap_err();
    assert_eq!(e.code, DENIED);
    assert_eq!(
        fs::read_to_string(outside.join("victim.txt")).unwrap(),
        "original"
    );
}

// ---------------------------------------------------------------------------
// bash (identity backend: scrubbed env + job object, no filesystem isolation)
// ---------------------------------------------------------------------------

#[test]
fn bash_runs_echo_and_reports_exit_codes() {
    let tmp = TempDir::new("bash-echo");
    let bt = bash_tool(tmp.path(), 8_000);

    let out = bt.run("echo hello", None, None).unwrap();
    assert_eq!(out.exit_code, 0);
    assert_eq!(out.stdout.trim(), "hello");
    assert!(!out.timed_out);

    let out = bt.run("exit 3", None, None).unwrap();
    assert_eq!(out.exit_code, 3);
}

#[test]
fn bash_never_inherits_host_environment() {
    // SAFETY: test-local; no other test reads this variable concurrently.
    unsafe { std::env::set_var("HXD_TEST_SECRET_TOKEN", "must-not-leak") };
    let tmp = TempDir::new("bash-env");
    let bt = bash_tool(tmp.path(), 8_000);
    let out = bt
        .run("printf '%s' \"$HXD_TEST_SECRET_TOKEN\"", None, None)
        .unwrap();
    assert_eq!(out.exit_code, 0);
    assert_eq!(out.stdout, "");
    let out = bt.run("printf '%s' \"$HX_SANDBOX\"", None, None).unwrap();
    assert_eq!(out.stdout, "1");
}

#[test]
fn bash_blocks_direct_git_push_and_points_to_the_broker() {
    let tmp = TempDir::new("bash-command-policy");
    let bt = bash_tool(tmp.path(), 8_000);

    for cmd in [
        "git push",
        "git -C . push origin main",
        "echo hi && git push",
    ] {
        let e = bt.run(cmd, None, None).unwrap_err();
        assert_eq!(e.code, DENIED, "cmd was not denied: {cmd}");
        assert!(e.message.contains("broker"), "message: {}", e.message);
    }
    let e = bt.run("rm -rf /", None, None).unwrap_err();
    assert_eq!(e.code, DENIED);

    // Ordinary commands still run.
    let out = bt
        .run("git status --short 2>&1 || true", None, None)
        .unwrap();
    assert_eq!(out.exit_code, 0);
    let out = bt.run("rm -rf build; echo cleaned", None, None).unwrap();
    assert_eq!(out.exit_code, 0);
    assert_eq!(out.stdout.trim(), "cleaned");
}

#[test]
fn bash_proxy_env_is_opt_in_and_restricted_to_loopback() {
    let tmp = TempDir::new("bash-proxy");
    let plain = bash_tool(tmp.path(), 8_000);
    let out = plain
        .run(
            "printf '%s|%s' \"$HTTP_PROXY\" \"$HTTPS_PROXY\"",
            None,
            None,
        )
        .unwrap();
    assert_eq!(out.stdout, "|");

    let pol = policy(tmp.path());
    let sh = Shell::detect("auto").expect("a shell must be available");
    let proxied = BashTool::new(os_sandbox(None), pol, sh, 8_000, 60_000)
        .with_proxy_url("http://127.0.0.1:54321");
    #[cfg(windows)]
    {
        let proxied = proxied.unwrap();
        let out = proxied
            .run(
                "printf '%s|%s|%s' \"$HTTP_PROXY\" \"$HTTPS_PROXY\" \"$https_proxy\"",
                None,
                None,
            )
            .unwrap();
        assert_eq!(
            out.stdout,
            "http://127.0.0.1:54321|http://127.0.0.1:54321|http://127.0.0.1:54321"
        );

        let pol = policy(tmp.path());
        let sh = Shell::detect("auto").expect("a shell must be available");
        let bad = BashTool::new(os_sandbox(None), pol, sh, 8_000, 60_000)
            .with_proxy_url("http://evil.example:8080");
        assert!(bad.is_err());
    }
    #[cfg(not(windows))]
    {
        // v2.0 WSL has no network and no proxy path; the flag is refused.
        let err = proxied.err().expect("proxy must be refused on Linux");
        assert!(err.message.contains("--proxy-url"));
    }
}

#[test]
fn bash_working_directory_must_stay_inside_workspace() {
    let tmp = TempDir::new("bash-cwd");
    let root = tmp.path().join("ws");
    fs::create_dir_all(root.join("sub")).unwrap();
    let bt = bash_tool(&root, 8_000);

    let out = bt.run("basename \"$PWD\"", Some("sub"), None).unwrap();
    assert_eq!(out.exit_code, 0);
    assert_eq!(out.stdout.trim(), "sub");

    let e = bt.run("echo hi", Some(".."), None).unwrap_err();
    assert_eq!(e.code, DENIED);
}

#[test]
fn bash_output_is_capped_and_spilled_to_a_readable_file() {
    let tmp = TempDir::new("bash-cap");
    let bt = bash_tool(tmp.path(), 400);
    let out = bt.run("seq 1 3000", None, None).unwrap();
    assert_eq!(out.exit_code, 0);
    assert!(out.truncated, "stdout should have been capped");
    assert!(
        out.stdout
            .contains("lines omitted, full output at .hx/out/"),
        "stdout: {}",
        out.stdout
    );
    assert_eq!(out.output_files.len(), 1, "files: {:?}", out.output_files);
    assert!(out.output_files[0].starts_with(".hx/out/"));

    let pol = policy(tmp.path());
    let full = read::read_file(&pol, &out.output_files[0], None, None, 1_000_000).unwrap();
    assert_eq!(full.total_lines, 3000);
    assert!(full.content.starts_with("     1| 1\n"));
    assert!(full.content.ends_with("  3000| 3000\n"));
}

#[test]
fn bash_drains_large_output_without_deadlocking() {
    let tmp = TempDir::new("bash-drain");
    let bt = bash_tool(tmp.path(), 256);
    let out = bt.run("seq 1 300000", None, None).unwrap();
    assert_eq!(out.exit_code, 0);
    assert!(out.truncated);
    assert!(out.stdout.len() < 1000);
}

#[test]
fn search_finds_literal_matches_and_respects_globs_and_caps() {
    let tmp = TempDir::new("search");
    fs::create_dir_all(tmp.path().join("src")).unwrap();
    fs::write(
        tmp.path().join("src/a.py"),
        "needle\nNeedle again\nnothing\n",
    )
    .unwrap();
    fs::write(tmp.path().join("src/b.txt"), "needle in text\n").unwrap();
    fs::write(tmp.path().join("README.md"), "needle docs\n").unwrap();
    let pol = policy(tmp.path());

    let py = search::search(&pol, "needle", Some("*.py"), None, Some(10), false).unwrap();
    assert_eq!(py.matches.len(), 2);
    assert_eq!(py.matches[0].path, "src/a.py");
    assert_eq!(py.matches[0].line, 1);
    assert_eq!(py.matches[1].line, 2);
    assert!(!py.truncated);

    let capped = search::search(&pol, "needle", None, None, Some(1), false).unwrap();
    assert_eq!(capped.matches.len(), 1);
    assert!(capped.truncated);

    let case = search::search(&pol, "Needle", Some("*.py"), None, None, true).unwrap();
    assert_eq!(case.matches.len(), 1);
    assert_eq!(case.matches[0].line, 2);

    let none = search::search(&pol, "needle", Some("*.rs"), None, None, false).unwrap();
    assert!(none.matches.is_empty());
}

#[test]
fn search_and_repo_map_deny_paths_outside_the_workspace() {
    let tmp = TempDir::new("search-deny");
    let root = tmp.path().join("ws");
    fs::create_dir_all(&root).unwrap();
    fs::write(tmp.path().join("secret.txt"), "top secret\n").unwrap();
    let pol = policy(&root);

    let e = search::search(&pol, "secret", None, Some("../secret.txt"), None, false).unwrap_err();
    assert_eq!(e.code, DENIED);
    let e = search::repo_map(&pol, None, Some("../"), None, None).unwrap_err();
    assert_eq!(e.code, DENIED);
}

#[cfg(windows)]
#[test]
fn search_skips_a_junction_that_leaves_the_workspace() {
    let tmp = TempDir::new("search-junction");
    let root = tmp.path().join("ws");
    let outside = tmp.path().join("outside");
    fs::create_dir_all(&root).unwrap();
    fs::create_dir_all(&outside).unwrap();
    fs::write(outside.join("secret.txt"), "top secret\n").unwrap();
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
    let pol = policy(&root);

    let found = search::search(&pol, "top secret", None, None, None, false).unwrap();
    assert!(found.matches.is_empty(), "junction escaped: {found:?}");
    let e = search::search(&pol, "top secret", None, Some("link"), None, false).unwrap_err();
    assert_eq!(e.code, DENIED);
}

#[test]
fn repo_map_extracts_compact_symbols() {
    let tmp = TempDir::new("repomap");
    fs::create_dir_all(tmp.path().join("src")).unwrap();
    fs::write(
        tmp.path().join("src/app.py"),
        "class Greeter:\n    def greet(self):\n        return 'hi'\n",
    )
    .unwrap();
    fs::write(
        tmp.path().join("src/lib.rs"),
        "pub struct Config;\npub fn load() {}\n",
    )
    .unwrap();
    fs::write(tmp.path().join("README.md"), "# Guide\n## Setup\n").unwrap();
    let pol = policy(tmp.path());

    let map = search::repo_map(&pol, None, None, None, None).unwrap();
    let paths: Vec<&str> = map.files.iter().map(|file| file.path.as_str()).collect();
    assert_eq!(paths, vec!["README.md", "src/app.py", "src/lib.rs"]);
    let python = map.files.iter().find(|f| f.path.ends_with(".py")).unwrap();
    assert_eq!(
        python
            .symbols
            .iter()
            .map(|s| (s.kind.as_str(), s.name.as_str()))
            .collect::<Vec<_>>(),
        vec![("class", "Greeter"), ("def", "greet")]
    );
    assert_eq!(map.symbols, 6);
}

#[test]
fn bash_timeout_kills_the_whole_process_tree() {
    let tmp = TempDir::new("bash-timeout");
    let bt = bash_tool(tmp.path(), 8_000);
    let started = Instant::now();
    let out = bt
        .run(
            "(sleep 3; echo late > marker.txt) & sleep 30",
            None,
            Some(1000),
        )
        .unwrap();
    assert!(out.timed_out, "expected timeout, got {out:?}");
    assert_eq!(out.exit_code, 124);
    assert!(
        started.elapsed() < Duration::from_secs(8),
        "took {:?}",
        started.elapsed()
    );
    std::thread::sleep(Duration::from_millis(3500));
    assert!(
        !tmp.path().join("marker.txt").exists(),
        "grandchild survived timeout and wrote marker.txt"
    );
}
