//! Shell selection and argv-safe command line construction.

use crate::error::{Error, Result};
#[cfg(windows)]
use std::path::Path;
use std::path::PathBuf;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ShellKind {
    Bash,
    Cmd,
}

#[derive(Debug, Clone)]
pub struct Shell {
    pub kind: ShellKind,
    pub program: PathBuf,
}

/// Quote one argument using the MSVC command-line rules so the child's argv
/// parser reproduces it byte for byte.
pub fn quote_arg(arg: &str) -> String {
    let needs_quotes = arg.is_empty()
        || arg
            .chars()
            .any(|c| matches!(c, ' ' | '\t' | '\n' | '\x0b' | '"'));
    if !needs_quotes {
        return arg.to_string();
    }
    let mut out = String::with_capacity(arg.len() + 2);
    out.push('"');
    let mut backslashes = 0usize;
    for ch in arg.chars() {
        match ch {
            '\\' => backslashes += 1,
            '"' => {
                out.extend(std::iter::repeat_n('\\', backslashes * 2 + 1));
                out.push('"');
                backslashes = 0;
            }
            _ => {
                out.extend(std::iter::repeat_n('\\', backslashes));
                out.push(ch);
                backslashes = 0;
            }
        }
    }
    out.extend(std::iter::repeat_n('\\', backslashes * 2));
    out.push('"');
    out
}

impl Shell {
    /// Detect a shell. On Windows `choice` is `auto`, `bash`, `cmd`, or an
    /// explicit path. On Linux only bash is supported (`auto`, `bash`, or a
    /// bash executable path); `cmd` and non-bash paths are refused.
    pub fn detect(choice: &str) -> Result<Self> {
        #[cfg(windows)]
        {
            match choice {
                "bash" => Ok(Self {
                    kind: ShellKind::Bash,
                    program: find_bash().ok_or_else(no_bash)?,
                }),
                "cmd" => Ok(Self {
                    kind: ShellKind::Cmd,
                    program: find_cmd(),
                }),
                "auto" | "" => match find_bash() {
                    Some(p) => Ok(Self {
                        kind: ShellKind::Bash,
                        program: p,
                    }),
                    None => Ok(Self {
                        kind: ShellKind::Cmd,
                        program: find_cmd(),
                    }),
                },
                path => {
                    let p = PathBuf::from(path);
                    if !p.is_file() {
                        return Err(Error::invalid(format!("shell not found: {path}")));
                    }
                    let kind = if p
                        .file_stem()
                        .map(|s| s.to_string_lossy().to_lowercase().contains("bash"))
                        .unwrap_or(false)
                    {
                        ShellKind::Bash
                    } else {
                        ShellKind::Cmd
                    };
                    Ok(Self { kind, program: p })
                }
            }
        }
        #[cfg(not(windows))]
        {
            match choice {
                "auto" | "" | "bash" => {
                    let p = PathBuf::from("/bin/bash");
                    if !p.is_file() {
                        return Err(Error::invalid("bash not found at /bin/bash"));
                    }
                    Ok(Self {
                        kind: ShellKind::Bash,
                        program: p,
                    })
                }
                "cmd" => Err(Error::invalid(
                    "cmd shell is only available on Windows; use bash",
                )),
                path => {
                    let p = PathBuf::from(path);
                    if !p.is_file() {
                        return Err(Error::invalid(format!("shell not found: {path}")));
                    }
                    let is_bash = p
                        .file_stem()
                        .map(|s| s.to_string_lossy().to_lowercase().contains("bash"))
                        .unwrap_or(false);
                    if !is_bash {
                        return Err(Error::invalid(format!(
                            "only bash is supported on this platform: {path}"
                        )));
                    }
                    Ok(Self {
                        kind: ShellKind::Bash,
                        program: p,
                    })
                }
            }
        }
    }

    pub fn name(&self) -> &'static str {
        match self.kind {
            ShellKind::Bash => "bash",
            ShellKind::Cmd => "cmd",
        }
    }

    /// Windows command line: argv[0] (quoted) followed by shell flags and the
    /// command as one argument, for the MSVC command-line parser.
    pub fn command_line(&self, cmd: &str) -> String {
        let exe = quote_arg(&self.program.to_string_lossy());
        match self.kind {
            ShellKind::Bash => format!("{exe} -lc {}", quote_arg(cmd)),
            ShellKind::Cmd => format!("{exe} /d /s /c {}", quote_arg(cmd)),
        }
    }

    /// Unix argv (without argv[0]) that runs `cmd` through this shell.
    ///
    /// On Linux (`non(windows)` builds), bash runs without login/interactive
    /// startup files so `/etc/profile` and `/etc/profile.d/*` cannot rewrite
    /// `PATH` or inject variables into the scrubbed sandbox environment.
    pub fn command_args(&self, cmd: &str) -> Vec<String> {
        match self.kind {
            #[cfg(windows)]
            ShellKind::Bash => vec!["-lc".to_string(), cmd.to_string()],
            #[cfg(not(windows))]
            ShellKind::Bash => vec![
                "--noprofile".to_string(),
                "--norc".to_string(),
                "-c".to_string(),
                cmd.to_string(),
            ],
            ShellKind::Cmd => {
                vec![
                    "/d".to_string(),
                    "/s".to_string(),
                    "/c".to_string(),
                    cmd.to_string(),
                ]
            }
        }
    }

    /// One-line description used in diagnostics and the runtime prompt.
    pub fn describe(&self) -> String {
        match self.kind {
            #[cfg(windows)]
            ShellKind::Bash => format!("Git Bash ({})", self.program.display()),
            #[cfg(not(windows))]
            ShellKind::Bash => format!("bash ({})", self.program.display()),
            ShellKind::Cmd => format!("cmd.exe ({})", self.program.display()),
        }
    }
}

#[cfg(windows)]
fn no_bash() -> Error {
    Error::invalid("bash.exe not found; install Git for Windows or pass --shell cmd")
}

#[cfg(windows)]
fn is_file(p: &Path) -> bool {
    p.is_file()
}

#[cfg(windows)]
fn find_bash() -> Option<PathBuf> {
    let mut candidates: Vec<PathBuf> = Vec::new();
    for var in ["ProgramFiles", "ProgramFiles(x86)"] {
        if let Some(base) = std::env::var_os(var) {
            let base = PathBuf::from(base);
            candidates.push(base.join(r"Git\bin\bash.exe"));
            candidates.push(base.join(r"Git\usr\bin\bash.exe"));
        }
    }
    if let Some(local) = std::env::var_os("LOCALAPPDATA") {
        candidates.push(PathBuf::from(local).join(r"Programs\Git\bin\bash.exe"));
    }
    for c in &candidates {
        if is_file(c) {
            return Some(c.clone());
        }
    }
    if let Some(path) = std::env::var_os("PATH") {
        for dir in std::env::split_paths(&path) {
            let c = dir.join("bash.exe");
            if is_file(&c) {
                return Some(c);
            }
        }
    }
    None
}

#[cfg(windows)]
fn find_cmd() -> PathBuf {
    if let Some(comspec) = std::env::var_os("ComSpec") {
        let p = PathBuf::from(comspec);
        if is_file(&p) {
            return p;
        }
    }
    let sys = std::env::var_os("SystemRoot")
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from(r"C:\Windows"));
    sys.join(r"System32\cmd.exe")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn quotes_plain_arguments_without_touching_them() {
        assert_eq!(quote_arg("echo hi"), "\"echo hi\"");
        assert_eq!(quote_arg("simple"), "simple");
    }

    #[test]
    fn quotes_embedded_quotes_and_trailing_backslashes() {
        assert_eq!(quote_arg(r#"say "hi""#), r#""say \"hi\"""#);
        assert_eq!(quote_arg(r"C:\Program Files\"), r#""C:\Program Files\\""#);
    }

    #[test]
    fn command_line_puts_command_in_one_argument() {
        let sh = Shell {
            kind: ShellKind::Bash,
            program: PathBuf::from(r"C:\Git\bin\bash.exe"),
        };
        let line = sh.command_line("echo \"a b\"");
        assert!(line.starts_with(r#"C:\Git\bin\bash.exe -lc ""#));
        assert!(line.contains(r#"\"a b\""#));
    }

    #[test]
    fn command_args_keep_the_command_as_one_argument() {
        let sh = Shell {
            kind: ShellKind::Bash,
            program: PathBuf::from("/bin/bash"),
        };
        #[cfg(windows)]
        assert_eq!(sh.command_args("echo \"a b\""), vec!["-lc", "echo \"a b\""]);
        #[cfg(not(windows))]
        assert_eq!(
            sh.command_args("echo \"a b\""),
            vec!["--noprofile", "--norc", "-c", "echo \"a b\""]
        );
    }
}
