//! Command policy: a narrow speed bump for obvious destructive commands and
//! for direct `git push` (the host broker performs authenticated pushes).
//!
//! This is deliberately a small token scan, not a shell parser. The real
//! boundary is the sandbox identity, job object, path policy and firewall.

use crate::error::{Error, Result};

const GIT_PUSH_DENIED: &str = "git push is blocked in bash; use the broker tool with \
     action='git_push' so the host can push with its own credentials";

/// Refuse a small set of commands before they are launched.
pub fn check(cmd: &str) -> Result<()> {
    for segment in segments(cmd) {
        let Some((program, index)) = program_of(&segment) else {
            continue;
        };
        match program.as_str() {
            "git" => check_git(&segment, index)?,
            "rm" => check_rm(&segment, index)?,
            "format" => check_format(&segment, index)?,
            "diskpart" | "shutdown" | "restart-computer" | "stop-computer" | "bcdedit" => {
                return Err(destructive(&program));
            }
            "mkfs" => return Err(destructive(&program)),
            name if name.starts_with("mkfs.") => return Err(destructive(name)),
            "reg" => check_reg(&segment, index)?,
            "vssadmin" => check_vssadmin(&segment, index)?,
            "cipher" => check_cipher(&segment, index)?,
            _ => {}
        }
    }
    Ok(())
}

fn destructive(name: &str) -> Error {
    Error::denied(format!(
        "command '{name}' is blocked by command policy (speed bump)"
    ))
}

/// Split a shell command into simple-command segments of words. Quotes group
/// words; separators (`;`, `|`, `&`, newlines, parentheses, backticks) start a
/// new segment. Redirects split words but stay in the same segment.
fn segments(cmd: &str) -> Vec<Vec<String>> {
    let mut result: Vec<Vec<String>> = Vec::new();
    let mut current: Vec<String> = Vec::new();
    let mut word = String::new();
    let mut quote: Option<char> = None;

    let flush_word = |word: &mut String, current: &mut Vec<String>| {
        if !word.is_empty() {
            current.push(std::mem::take(word));
        }
    };
    let flush_segment = |current: &mut Vec<String>, result: &mut Vec<Vec<String>>| {
        if !current.is_empty() {
            result.push(std::mem::take(current));
        }
    };

    for ch in cmd.chars() {
        if let Some(q) = quote {
            if ch == q {
                quote = None;
            } else {
                word.push(ch);
            }
            continue;
        }
        match ch {
            '\'' | '"' => {
                quote = Some(ch);
            }
            c if c.is_whitespace() || matches!(c, '<' | '>') => {
                flush_word(&mut word, &mut current);
            }
            ';' | '|' | '&' | '(' | ')' | '`' => {
                flush_word(&mut word, &mut current);
                flush_segment(&mut current, &mut result);
            }
            c => word.push(c),
        }
    }
    flush_word(&mut word, &mut current);
    flush_segment(&mut current, &mut result);
    result
}

fn basename_lower(token: &str) -> String {
    let base = token.rsplit(['/', '\\']).next().unwrap_or(token);
    let lower = base.to_ascii_lowercase();
    lower.strip_suffix(".exe").unwrap_or(&lower).to_string()
}

fn is_env_assignment(token: &str) -> bool {
    let Some((name, _)) = token.split_once('=') else {
        return false;
    };
    !name.is_empty()
        && name.chars().all(|c| c.is_ascii_alphanumeric() || c == '_')
        && !name.chars().next().is_some_and(|c| c.is_ascii_digit())
}

/// Find the command word of a segment, skipping leading `NAME=value` env
/// assignments.
fn program_of(segment: &[String]) -> Option<(String, usize)> {
    let mut i = 0;
    while i < segment.len() {
        if is_env_assignment(&segment[i]) {
            i += 1;
            continue;
        }
        return Some((basename_lower(&segment[i]), i));
    }
    None
}

fn check_git(segment: &[String], index: usize) -> Result<()> {
    let mut i = index + 1;
    while i < segment.len() {
        let arg = &segment[i];
        if arg == "--" {
            i += 1;
            break;
        }
        if matches!(
            arg.as_str(),
            "-C" | "-c"
                | "--git-dir"
                | "--work-tree"
                | "--namespace"
                | "--super-prefix"
                | "--config-env"
        ) {
            i += 2;
            continue;
        }
        if arg.starts_with('-') {
            i += 1;
            continue;
        }
        break;
    }
    if segment
        .get(i)
        .is_some_and(|arg| arg.eq_ignore_ascii_case("push"))
    {
        return Err(Error::denied(GIT_PUSH_DENIED));
    }
    Ok(())
}

fn is_root_target(token: &str) -> bool {
    let t = token.trim().to_ascii_lowercase();
    if matches!(
        t.as_str(),
        "/" | "/*"
            | "//"
            | "~"
            | "~/*"
            | "$home"
            | "$home/*"
            | "${home}"
            | "${home}/*"
            | "%userprofile%"
            | "%userprofile%/*"
            | "%homepath%"
            | "%homepath%/*"
    ) {
        return true;
    }
    let bytes = t.as_bytes();
    // Drive roots: `c:`, `c:\`, `c:/`, `c:\*`, `c:/*`, `c:\\`.
    if bytes.len() >= 2 && bytes[0].is_ascii_alphabetic() && bytes[1] == b':' {
        let rest = &t[2..];
        return rest.is_empty() || rest.chars().all(|c| matches!(c, '\\' | '/' | '*'));
    }
    false
}

fn check_rm(segment: &[String], index: usize) -> Result<()> {
    let recursive = segment[index + 1..].iter().any(|arg| {
        arg == "--recursive"
            || (arg.starts_with('-')
                && !arg.starts_with("--")
                && arg.chars().any(|c| c == 'r' || c == 'R'))
    });
    if recursive && segment[index + 1..].iter().any(|arg| is_root_target(arg)) {
        return Err(destructive("rm -r on a root/home target"));
    }
    Ok(())
}

fn check_format(segment: &[String], index: usize) -> Result<()> {
    let drive_target = segment[index + 1..].iter().any(|arg| {
        let bytes = arg.trim().as_bytes();
        bytes.len() == 2 && bytes[0].is_ascii_alphabetic() && bytes[1] == b':'
    });
    if drive_target {
        return Err(destructive("format on a drive"));
    }
    Ok(())
}

fn check_reg(segment: &[String], index: usize) -> Result<()> {
    let Some(sub) = segment.get(index + 1) else {
        return Ok(());
    };
    if !sub.eq_ignore_ascii_case("delete") {
        return Ok(());
    }
    Err(destructive("reg delete"))
}

fn check_vssadmin(segment: &[String], index: usize) -> Result<()> {
    if segment
        .get(index + 1)
        .is_some_and(|arg| arg.eq_ignore_ascii_case("delete"))
    {
        return Err(destructive("vssadmin delete"));
    }
    Ok(())
}

fn check_cipher(segment: &[String], index: usize) -> Result<()> {
    let wipe = segment[index + 1..].iter().any(|arg| {
        let lower = arg.to_ascii_lowercase();
        lower == "/w" || lower.starts_with("/w:")
    });
    if wipe {
        return Err(destructive("cipher /w"));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::error::DENIED;

    #[test]
    fn allows_ordinary_commands() {
        for cmd in [
            "pytest -q",
            "cargo test --all-targets",
            "git status",
            "git commit -m \"fix git push message\"",
            "git log --oneline",
            "rm -rf build",
            "rm -f notes.txt",
            "echo git push",
            "FOO=bar cargo build",
            "cargo run && echo done",
            "powershell -NoProfile -Command \"Get-Process\"",
        ] {
            assert!(check(cmd).is_ok(), "unexpectedly denied: {cmd}");
        }
    }

    #[test]
    fn denies_direct_git_push_in_any_form() {
        for cmd in [
            "git push",
            "git push origin main",
            "git -C . push origin main",
            "git --no-pager push",
            "git -c push.default=current push",
            "FOO=1 git push",
            "cd sub && git push",
            "echo hi; git push --force",
            "echo hi | git push",
            "GIT_TRACE=1 /usr/bin/git push origin HEAD",
        ] {
            let e = check(cmd).unwrap_err();
            assert_eq!(e.code, DENIED, "not denied: {cmd}");
            assert!(e.message.contains("broker"), "message: {}", e.message);
        }
    }

    #[test]
    fn denies_catastrophic_commands_as_a_speed_bump() {
        for cmd in [
            "rm -rf /",
            "rm -fr /*",
            "rm -r ~",
            "rm -rf C:/",
            "rm -rf \"C:\\\\\"",
            "format C:",
            "diskpart",
            "shutdown /s /t 0",
            "Restart-Computer",
            "Stop-Computer",
            "bcdedit /set",
            "reg delete HKLM\\Software\\Foo /f",
            "reg delete HKCU\\Software\\Foo /f; echo ok",
            "vssadmin delete shadows /all",
            "cipher /w:C:",
            "mkfs.ext4 /dev/sda",
        ] {
            let e = check(cmd).unwrap_err();
            assert_eq!(e.code, DENIED, "not denied: {cmd}");
        }
        // A harmless use of the word `format` is allowed.
        assert!(check("echo format C:").is_ok());
    }
}
