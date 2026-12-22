//! Minimal, explicit environment for sandboxed commands. Host environment
//! variables are never inherited: only the entries built here are passed.

use crate::error::{Error, Result};
use std::path::Path;

/// Validate a per-task proxy URL. The host proxy binds loopback only, so only
/// `http://127.0.0.1:<port>` is accepted; anything else is refused rather
/// than injected into the child environment.
pub fn validate_proxy_url(raw: &str) -> Result<String> {
    let url = raw.trim();
    let Some(rest) = url.strip_prefix("http://127.0.0.1:") else {
        return Err(Error::invalid(
            "proxy URL must look like http://127.0.0.1:<port>",
        ));
    };
    let valid_port = !rest.is_empty()
        && rest.len() <= 5
        && rest.chars().all(|c| c.is_ascii_digit())
        && matches!(rest.parse::<u16>(), Ok(1..=65535));
    if !valid_port || url.chars().any(|c| c.is_whitespace() || c == '\0') {
        return Err(Error::invalid(
            "proxy URL must look like http://127.0.0.1:<port>",
        ));
    }
    Ok(url.to_string())
}

/// Build the complete environment for a child process. Temporary directories
/// live inside the workspace (`.hx/tmp`) so nothing outside it is writable.
/// Proxy variables are present only when a proxy was enabled for this task.
#[cfg(windows)]
pub fn scrubbed(root: &Path, proxy_url: Option<&str>) -> Vec<(String, String)> {
    let tmp = root.join(".hx").join("tmp");
    let _ = std::fs::create_dir_all(&tmp);
    let tmp_s = tmp.to_string_lossy().into_owned();
    let host = |k: &str| std::env::var(k).ok();
    let path = host("PATH").unwrap_or_else(|| r"C:\Windows\System32;C:\Windows".to_string());
    let system_root = host("SystemRoot").unwrap_or_else(|| r"C:\Windows".to_string());

    let mut vars: Vec<(String, String)> = vec![
        ("PATH".into(), path),
        ("TEMP".into(), tmp_s.clone()),
        ("TMP".into(), tmp_s.clone()),
        ("TMPDIR".into(), tmp_s.clone()),
        ("HOME".into(), tmp_s.clone()),
        ("USERPROFILE".into(), tmp_s.clone()),
        ("APPDATA".into(), tmp_s.clone()),
        ("LOCALAPPDATA".into(), tmp_s.clone()),
        ("SystemRoot".into(), system_root.clone()),
        ("windir".into(), system_root),
        (
            "ComSpec".into(),
            host("ComSpec").unwrap_or_else(|| r"C:\Windows\System32\cmd.exe".into()),
        ),
        (
            "PATHEXT".into(),
            host("PATHEXT").unwrap_or_else(|| ".COM;.EXE;.BAT;.CMD".into()),
        ),
        ("OS".into(), "Windows_NT".into()),
        (
            "NUMBER_OF_PROCESSORS".into(),
            host("NUMBER_OF_PROCESSORS").unwrap_or_else(|| "1".into()),
        ),
        (
            "PROCESSOR_ARCHITECTURE".into(),
            host("PROCESSOR_ARCHITECTURE").unwrap_or_else(|| "AMD64".into()),
        ),
        ("TERM".into(), "dumb".into()),
        ("NO_COLOR".into(), "1".into()),
        ("GIT_TERMINAL_PROMPT".into(), "0".into()),
        ("HX_SANDBOX".into(), "1".into()),
    ];
    if let Some(url) = proxy_url {
        for key in ["HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"] {
            vars.push((key.into(), url.to_string()));
        }
    }
    vars.sort_by(|a, b| {
        a.0.to_ascii_uppercase()
            .cmp(&b.0.to_ascii_uppercase())
            .then_with(|| a.0.cmp(&b.0))
    });
    // Keep both cases for the proxy variables: bash (Git Bash) treats names
    // case-sensitively even though Windows normally does not.
    vars.dedup_by(|a, b| a.0 == b.0);
    vars
}

/// Linux child environment: nothing is inherited from the host or the
/// distro. Only this explicit allowlist is passed, with temp/home paths
/// inside the workspace. The v2.0 WSL backend has no network at all, so no
/// proxy variables are added even when a proxy URL was supplied.
#[cfg(not(windows))]
pub fn scrubbed(root: &Path, _proxy_url: Option<&str>) -> Vec<(String, String)> {
    let tmp = root.join(".hx").join("tmp");
    let _ = std::fs::create_dir_all(&tmp);
    let tmp_s = tmp.to_string_lossy().into_owned();
    let mut vars: Vec<(String, String)> = vec![
        ("PATH".into(), "/usr/local/bin:/usr/bin:/bin".into()),
        ("HOME".into(), tmp_s.clone()),
        ("TMP".into(), tmp_s.clone()),
        ("TMPDIR".into(), tmp_s),
        ("LANG".into(), "C.UTF-8".into()),
        ("TERM".into(), "dumb".into()),
        ("NO_COLOR".into(), "1".into()),
        ("GIT_TERMINAL_PROMPT".into(), "0".into()),
        ("HX_SANDBOX".into(), "1".into()),
    ];
    vars.sort_by(|a, b| a.0.cmp(&b.0));
    vars
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::PathBuf;

    #[test]
    fn proxy_url_accepts_only_loopback_http() {
        assert_eq!(
            validate_proxy_url("http://127.0.0.1:8080").unwrap(),
            "http://127.0.0.1:8080"
        );
        assert_eq!(
            validate_proxy_url(" http://127.0.0.1:65535 ").unwrap(),
            "http://127.0.0.1:65535"
        );
        for bad in [
            "",
            "http://localhost:8080",
            "http://127.0.0.1",
            "http://127.0.0.1:0",
            "http://127.0.0.1:70000",
            "https://127.0.0.1:8080",
            "http://127.0.0.1:8080/x",
            "http://127.0.0.1:80 80",
            "http://evil.example:8080",
        ] {
            assert!(validate_proxy_url(bad).is_err(), "accepted {bad:?}");
        }
    }

    #[cfg(windows)]
    #[test]
    fn scrubbed_env_has_proxy_only_when_enabled() {
        let root = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
        let plain = scrubbed(&root, None);
        assert!(
            plain
                .iter()
                .all(|(k, _)| !k.to_ascii_uppercase().contains("PROXY"))
        );
        let proxied = scrubbed(&root, Some("http://127.0.0.1:54321"));
        for key in ["HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"] {
            assert!(
                proxied
                    .iter()
                    .any(|(k, v)| k == key && v == "http://127.0.0.1:54321")
            );
        }
    }

    #[cfg(not(windows))]
    #[test]
    fn linux_env_is_exactly_the_allowlist_with_no_proxy() {
        let root = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
        for url in [None, Some("http://127.0.0.1:54321")] {
            let vars = scrubbed(&root, url);
            let keys: Vec<&str> = vars.iter().map(|(k, _)| k.as_str()).collect();
            assert_eq!(
                keys,
                [
                    "GIT_TERMINAL_PROMPT",
                    "HOME",
                    "HX_SANDBOX",
                    "LANG",
                    "NO_COLOR",
                    "PATH",
                    "TERM",
                    "TMP",
                    "TMPDIR"
                ]
            );
            assert!(
                vars.iter()
                    .all(|(k, _)| !k.to_ascii_uppercase().contains("PROXY"))
            );
            let tmp = root.join(".hx").join("tmp").to_string_lossy().into_owned();
            assert!(vars.iter().any(|(k, v)| k == "HOME" && *v == tmp));
        }
    }
}
