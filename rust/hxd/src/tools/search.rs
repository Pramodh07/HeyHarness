//! `search` and repo map: bounded literal search plus a compact symbol index.
//!
//! Both walk the workspace through the policy gate. Directories are resolved
//! through their own handle before they are entered, so junctions and symlinks
//! that point outside the workspace are skipped; files are opened through
//! `open_checked`, which verifies the opened object itself.

use crate::error::{Error, Result};
use crate::fsguard;
use crate::policy::Policy;
use serde::Serialize;
use std::collections::HashSet;
use std::fs;
use std::io::Read;
use std::path::Path;

pub const DEFAULT_MAX_RESULTS: usize = 100;
pub const MAX_RESULTS_CAP: usize = 500;
pub const DEFAULT_MAX_FILES: usize = 200;
pub const MAX_FILES_CAP: usize = 1_000;
pub const DEFAULT_MAX_SYMBOLS: usize = 400;
pub const MAX_SYMBOLS_CAP: usize = 2_000;

const MAX_SEARCH_FILE_BYTES: u64 = 2 * 1024 * 1024;
const MAX_MAP_FILE_BYTES: u64 = 512 * 1024;
const MAX_SCAN_FILES: usize = 20_000;
const MAX_SCAN_BYTES: u64 = 64 * 1024 * 1024;
const MAX_MATCH_LINE_CHARS: usize = 400;
const MAX_PATTERN_CHARS: usize = 1_000;
const MAX_GLOB_CHARS: usize = 200;
const MAX_SYMBOLS_PER_FILE: usize = 80;

const SKIP_DIRS: &[&str] = &[
    ".git",
    "node_modules",
    "target",
    "dist",
    "build",
    ".venv",
    "venv",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
];

#[derive(Debug, Serialize)]
pub struct SearchMatch {
    pub path: String,
    pub line: u64,
    pub text: String,
}

#[derive(Debug, Serialize)]
pub struct SearchOut {
    pub matches: Vec<SearchMatch>,
    pub files_scanned: u64,
    pub truncated: bool,
}

#[derive(Debug, Serialize)]
pub struct RepoSymbol {
    pub line: u64,
    pub kind: String,
    pub name: String,
}

#[derive(Debug, Serialize)]
pub struct RepoFile {
    pub path: String,
    pub symbols: Vec<RepoSymbol>,
}

#[derive(Debug, Serialize)]
pub struct RepoMapOut {
    pub files: Vec<RepoFile>,
    pub files_scanned: u64,
    pub symbols: u64,
    pub truncated: bool,
}

fn validate_pattern(pattern: &str) -> Result<()> {
    if pattern.is_empty() {
        return Err(Error::invalid("pattern must not be empty"));
    }
    if pattern.contains('\0') {
        return Err(Error::invalid("pattern contains a NUL byte"));
    }
    if pattern.contains('\n') || pattern.contains('\r') {
        return Err(Error::invalid("pattern must be a single line"));
    }
    if pattern.chars().count() > MAX_PATTERN_CHARS {
        return Err(Error::invalid(format!(
            "pattern is longer than {MAX_PATTERN_CHARS} characters"
        )));
    }
    Ok(())
}

fn normalize_glob(glob: Option<&str>) -> Result<Option<String>> {
    let Some(glob) = glob else {
        return Ok(None);
    };
    let glob = glob.trim();
    if glob.is_empty() {
        return Ok(None);
    }
    if glob.contains('\0') {
        return Err(Error::invalid("glob contains a NUL byte"));
    }
    if glob.chars().count() > MAX_GLOB_CHARS {
        return Err(Error::invalid(format!(
            "glob is longer than {MAX_GLOB_CHARS} characters"
        )));
    }
    Ok(Some(glob.replace('\\', "/")))
}

fn resolve_start(policy: &Policy, path: Option<&str>) -> Result<std::path::PathBuf> {
    match path {
        None => Ok(policy.root().to_path_buf()),
        Some(rel) if rel.trim().is_empty() => Ok(policy.root().to_path_buf()),
        Some(rel) => policy.resolve(rel),
    }
}

fn should_skip_dir(name: &str) -> bool {
    SKIP_DIRS.iter().any(|skip| name.eq_ignore_ascii_case(skip))
}

fn truncate_chars(text: &str, limit: usize) -> String {
    if text.chars().count() <= limit {
        return text.to_string();
    }
    let mut out: String = text.chars().take(limit).collect();
    out.push_str("...");
    out
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum GlobTok {
    Lit(char),
    Any,
    Star,
    DoubleStar,
    DoubleStarSlash,
}

/// Match a simple glob against a path-like string.
///
/// `*` and `?` do not cross `/`; `**` does. Matching is ASCII
/// case-insensitive so Windows file names behave predictably.
pub fn glob_match(pattern: &str, text: &str) -> bool {
    let p: Vec<char> = pattern
        .replace('\\', "/")
        .chars()
        .flat_map(|c| c.to_lowercase())
        .collect();
    let t: Vec<char> = text
        .replace('\\', "/")
        .chars()
        .flat_map(|c| c.to_lowercase())
        .collect();
    let mut tokens: Vec<GlobTok> = Vec::new();
    let mut i = 0;
    while i < p.len() {
        match p[i] {
            '*' if p.get(i + 1) == Some(&'*') => {
                if p.get(i + 2) == Some(&'/') {
                    tokens.push(GlobTok::DoubleStarSlash);
                    i += 3;
                } else {
                    tokens.push(GlobTok::DoubleStar);
                    i += 2;
                }
            }
            '*' => {
                tokens.push(GlobTok::Star);
                i += 1;
            }
            '?' => {
                tokens.push(GlobTok::Any);
                i += 1;
            }
            c => {
                tokens.push(GlobTok::Lit(c));
                i += 1;
            }
        }
    }
    let n = tokens.len();
    let m = t.len();
    let mut dp = vec![vec![false; m + 1]; n + 1];
    dp[0][0] = true;
    for row in 1..=n {
        match tokens[row - 1] {
            GlobTok::DoubleStar => {
                dp[row][0] = dp[row - 1][0];
                for col in 1..=m {
                    dp[row][col] = dp[row - 1][col] || dp[row][col - 1];
                }
            }
            GlobTok::DoubleStarSlash => {
                // `**/` matches zero or more directory segments, including
                // the empty prefix, so `src/**/*.rs` also matches `src/a.rs`.
                let mut earlier = false;
                for col in 0..=m {
                    if dp[row - 1][col] {
                        dp[row][col] = true;
                    }
                    if col > 0 && t[col - 1] == '/' && earlier {
                        dp[row][col] = true;
                    }
                    earlier = earlier || dp[row - 1][col];
                }
            }
            GlobTok::Star => {
                dp[row][0] = dp[row - 1][0];
                for col in 1..=m {
                    dp[row][col] = dp[row - 1][col] || (dp[row][col - 1] && t[col - 1] != '/');
                }
            }
            GlobTok::Any => {
                for col in 1..=m {
                    dp[row][col] = dp[row - 1][col - 1] && t[col - 1] != '/';
                }
            }
            GlobTok::Lit(c) => {
                for col in 1..=m {
                    dp[row][col] = dp[row - 1][col - 1] && t[col - 1] == c;
                }
            }
        }
    }
    dp[n][m]
}

fn glob_matches(glob: Option<&str>, rel: &str, name: &str) -> bool {
    match glob {
        None => true,
        Some(glob) => {
            let target = if glob.contains('/') { rel } else { name };
            glob_match(glob, target)
        }
    }
}

fn walk_files<F>(policy: &Policy, start: &Path, glob: Option<&str>, visit: &mut F) -> Result<()>
where
    F: FnMut(&Path, &str) -> bool,
{
    if start.is_file() {
        let name = start.file_name().and_then(|n| n.to_str()).unwrap_or("");
        let rel = policy.display(start);
        if glob_matches(glob, &rel, name) {
            visit(start, &rel);
        }
        return Ok(());
    }
    let mut visited = HashSet::new();
    visited.insert(start.to_string_lossy().to_lowercase());
    walk_dir(policy, start, glob, visit, &mut visited)?;
    Ok(())
}

/// Returns `true` when walking should continue.
fn walk_dir<F>(
    policy: &Policy,
    dir: &Path,
    glob: Option<&str>,
    visit: &mut F,
    visited: &mut HashSet<String>,
) -> Result<bool>
where
    F: FnMut(&Path, &str) -> bool,
{
    let entries = match fs::read_dir(dir) {
        Ok(entries) => entries,
        Err(_) => return Ok(true),
    };
    let mut entries: Vec<_> = entries.filter_map(|entry| entry.ok()).collect();
    entries.sort_by_key(|entry| entry.file_name());
    for entry in entries {
        let file_type = match entry.file_type() {
            Ok(file_type) => file_type,
            Err(_) => continue,
        };
        let name = entry.file_name();
        let name_str = name.to_string_lossy();
        if file_type.is_dir() {
            if should_skip_dir(&name_str) {
                continue;
            }
            // Resolve the directory through its own handle before entering it.
            // A junction or symlink that leaves the workspace is skipped.
            let Ok(real) = fsguard::resolve_checked(policy.root(), &entry.path()) else {
                continue;
            };
            let key = real.to_string_lossy().to_lowercase();
            if !visited.insert(key) {
                continue;
            }
            if !walk_dir(policy, &real, glob, visit, visited)? {
                return Ok(false);
            }
        } else if file_type.is_file() {
            let rel = policy.display(&entry.path());
            if glob_matches(glob, &rel, &name_str) && !visit(&entry.path(), &rel) {
                return Ok(false);
            }
        }
        // Symlinks are skipped here; `open_checked`/`resolve_checked` handle
        // the remaining reparse-point cases above.
    }
    Ok(true)
}

struct SearchState<'a> {
    root: &'a Path,
    pattern: &'a str,
    case_sensitive: bool,
    max_results: usize,
    matches: Vec<SearchMatch>,
    files_scanned: u64,
    bytes_scanned: u64,
    truncated: bool,
}

impl SearchState<'_> {
    fn search_file(&mut self, abs: &Path, rel: &str) -> Result<bool> {
        if self.truncated {
            return Ok(false);
        }
        let (mut file, _final_path) = match fsguard::open_checked(self.root, abs) {
            Ok(value) => value,
            Err(_) => return Ok(true),
        };
        let metadata = match file.metadata() {
            Ok(metadata) => metadata,
            Err(_) => return Ok(true),
        };
        if !metadata.is_file() || metadata.len() > MAX_SEARCH_FILE_BYTES {
            return Ok(true);
        }
        self.files_scanned += 1;
        self.bytes_scanned = self.bytes_scanned.saturating_add(metadata.len());
        if self.bytes_scanned > MAX_SCAN_BYTES || self.files_scanned as usize > MAX_SCAN_FILES {
            self.truncated = true;
            return Ok(false);
        }
        let mut bytes = Vec::with_capacity(metadata.len() as usize);
        if file.read_to_end(&mut bytes).is_err() {
            return Ok(true);
        }
        if bytes.contains(&0) {
            return Ok(true);
        }
        let Ok(content) = String::from_utf8(bytes) else {
            return Ok(true);
        };
        let needle = if self.case_sensitive {
            self.pattern.to_string()
        } else {
            self.pattern.to_lowercase()
        };
        for (index, line) in content.lines().enumerate() {
            let hit = if self.case_sensitive {
                line.contains(needle.as_str())
            } else {
                line.to_lowercase().contains(needle.as_str())
            };
            if hit {
                self.matches.push(SearchMatch {
                    path: rel.to_string(),
                    line: index as u64 + 1,
                    text: truncate_chars(line, MAX_MATCH_LINE_CHARS),
                });
                if self.matches.len() >= self.max_results {
                    self.truncated = true;
                    return Ok(false);
                }
            }
        }
        Ok(true)
    }
}

/// Search workspace files for a literal string.
pub fn search(
    policy: &Policy,
    pattern: &str,
    glob: Option<&str>,
    path: Option<&str>,
    max_results: Option<usize>,
    case_sensitive: bool,
) -> Result<SearchOut> {
    validate_pattern(pattern)?;
    let glob = normalize_glob(glob)?;
    let max_results = max_results
        .unwrap_or(DEFAULT_MAX_RESULTS)
        .clamp(1, MAX_RESULTS_CAP);
    let start = resolve_start(policy, path)?;
    let mut state = SearchState {
        root: policy.root(),
        pattern,
        case_sensitive,
        max_results,
        matches: Vec::new(),
        files_scanned: 0,
        bytes_scanned: 0,
        truncated: false,
    };
    walk_files(policy, &start, glob.as_deref(), &mut |abs, rel| {
        state.search_file(abs, rel).unwrap_or(true)
    })?;
    Ok(SearchOut {
        matches: state.matches,
        files_scanned: state.files_scanned,
        truncated: state.truncated,
    })
}

struct MapState<'a> {
    root: &'a Path,
    max_files: usize,
    max_symbols: usize,
    files: Vec<RepoFile>,
    files_scanned: u64,
    entries: u64,
    bytes_scanned: u64,
    symbols: u64,
    truncated: bool,
}

impl MapState<'_> {
    fn map_file(&mut self, abs: &Path, rel: &str) -> bool {
        if self.truncated || self.files.len() >= self.max_files {
            self.truncated = true;
            return false;
        }
        self.entries += 1;
        if self.entries as usize > MAX_SCAN_FILES {
            self.truncated = true;
            return false;
        }
        let extension = abs
            .extension()
            .and_then(|ext| ext.to_str())
            .unwrap_or("")
            .to_ascii_lowercase();
        if !is_code_extension(&extension) {
            return true;
        }
        let (mut file, _final_path) = match fsguard::open_checked(self.root, abs) {
            Ok(value) => value,
            Err(_) => return true,
        };
        let metadata = match file.metadata() {
            Ok(metadata) => metadata,
            Err(_) => return true,
        };
        if !metadata.is_file() || metadata.len() > MAX_MAP_FILE_BYTES {
            return true;
        }
        self.files_scanned += 1;
        self.bytes_scanned = self.bytes_scanned.saturating_add(metadata.len());
        if self.bytes_scanned > MAX_SCAN_BYTES {
            self.truncated = true;
            return false;
        }
        let mut bytes = Vec::with_capacity(metadata.len() as usize);
        if file.read_to_end(&mut bytes).is_err() || bytes.contains(&0) {
            return true;
        }
        let Ok(content) = String::from_utf8(bytes) else {
            return true;
        };
        let mut symbols = symbols_in(&extension, &content);
        if symbols.len() > MAX_SYMBOLS_PER_FILE {
            symbols.truncate(MAX_SYMBOLS_PER_FILE);
            self.truncated = true;
        }
        let remaining = self.max_symbols.saturating_sub(self.symbols as usize);
        if symbols.len() > remaining {
            symbols.truncate(remaining);
            self.truncated = true;
        }
        if symbols.is_empty() {
            return !self.truncated;
        }
        self.symbols += symbols.len() as u64;
        self.files.push(RepoFile {
            path: rel.to_string(),
            symbols,
        });
        !self.truncated
    }
}

/// Build a compact symbol map of the workspace.
pub fn repo_map(
    policy: &Policy,
    glob: Option<&str>,
    path: Option<&str>,
    max_files: Option<usize>,
    max_symbols: Option<usize>,
) -> Result<RepoMapOut> {
    let glob = normalize_glob(glob)?;
    let max_files = max_files
        .unwrap_or(DEFAULT_MAX_FILES)
        .clamp(1, MAX_FILES_CAP);
    let max_symbols = max_symbols
        .unwrap_or(DEFAULT_MAX_SYMBOLS)
        .clamp(1, MAX_SYMBOLS_CAP);
    let start = resolve_start(policy, path)?;
    let mut state = MapState {
        root: policy.root(),
        max_files,
        max_symbols,
        files: Vec::new(),
        files_scanned: 0,
        entries: 0,
        bytes_scanned: 0,
        symbols: 0,
        truncated: false,
    };
    walk_files(policy, &start, glob.as_deref(), &mut |abs, rel| {
        state.map_file(abs, rel)
    })?;
    Ok(RepoMapOut {
        files: state.files,
        files_scanned: state.files_scanned,
        symbols: state.symbols,
        truncated: state.truncated,
    })
}

fn is_code_extension(ext: &str) -> bool {
    matches!(
        ext,
        "py" | "pyi"
            | "rs"
            | "js"
            | "jsx"
            | "ts"
            | "tsx"
            | "mjs"
            | "cjs"
            | "go"
            | "rb"
            | "sh"
            | "bash"
            | "zsh"
            | "md"
            | "markdown"
            | "java"
            | "kt"
            | "cs"
            | "c"
            | "h"
            | "cc"
            | "cpp"
            | "hpp"
    )
}

fn ident_until(rest: &str, stops: &[char]) -> String {
    let end = rest
        .find(|c: char| c.is_whitespace() || stops.contains(&c))
        .unwrap_or(rest.len());
    rest[..end].trim().to_string()
}

fn strip_rust_prefixes(mut text: &str) -> &str {
    loop {
        let before = text;
        for prefix in [
            "pub(crate) ",
            "pub(super) ",
            "pub ",
            "async ",
            "unsafe ",
            "const ",
            "extern \"C\" ",
        ] {
            if let Some(rest) = text.strip_prefix(prefix) {
                text = rest;
            }
        }
        if text == before {
            return text;
        }
    }
}

fn python_symbol(line: &str) -> Option<(&'static str, String)> {
    if let Some(rest) = line.strip_prefix("async def ") {
        Some(("def", ident_until(rest, &['(', ':'])))
    } else if let Some(rest) = line.strip_prefix("def ") {
        Some(("def", ident_until(rest, &['(', ':'])))
    } else if let Some(rest) = line.strip_prefix("class ") {
        Some(("class", ident_until(rest, &['(', ':'])))
    } else {
        None
    }
}

fn rust_symbol(line: &str) -> Option<(&'static str, String)> {
    let text = strip_rust_prefixes(line);
    for (prefix, kind) in [
        ("fn ", "fn"),
        ("struct ", "struct"),
        ("enum ", "enum"),
        ("trait ", "trait"),
        ("mod ", "mod"),
        ("type ", "type"),
        ("static ", "static"),
        ("const ", "const"),
        ("impl ", "impl"),
    ] {
        if let Some(rest) = text.strip_prefix(prefix) {
            let stops: &[char] = if prefix == "impl " {
                &['{', 'w']
            } else {
                &['<', '(', '{', ':', '=', ';']
            };
            return Some((kind, ident_until(rest, stops)));
        }
    }
    None
}

fn strip_js_prefixes(mut text: &str) -> &str {
    loop {
        let before = text;
        for prefix in [
            "export default ",
            "export ",
            "async ",
            "abstract ",
            "public ",
            "private ",
            "protected ",
            "static ",
            "readonly ",
        ] {
            if let Some(rest) = text.strip_prefix(prefix) {
                text = rest;
            }
        }
        if text == before {
            return text;
        }
    }
}

fn js_symbol(line: &str) -> Option<(&'static str, String)> {
    let text = strip_js_prefixes(line);
    for (prefix, kind) in [
        ("function ", "function"),
        ("class ", "class"),
        ("interface ", "interface"),
        ("type ", "type"),
        ("enum ", "enum"),
        ("const ", "const"),
        ("let ", "let"),
        ("var ", "var"),
        ("namespace ", "namespace"),
    ] {
        if let Some(rest) = text.strip_prefix(prefix) {
            return Some((kind, ident_until(rest, &['<', '(', '{', ':', '='])));
        }
    }
    None
}

fn go_symbol(line: &str) -> Option<(&'static str, String)> {
    if let Some(rest) = line.strip_prefix("func ") {
        let rest = rest.trim_start();
        let rest = if rest.starts_with('(') {
            rest.find(')')
                .map(|index| rest[index + 1..].trim_start())
                .unwrap_or(rest)
        } else {
            rest
        };
        return Some(("func", ident_until(rest, &['(', '<', '{'])));
    }
    if let Some(rest) = line.strip_prefix("type ") {
        return Some(("type", ident_until(rest, &['<', '{', ' ', '='])));
    }
    None
}

fn ruby_symbol(line: &str) -> Option<(&'static str, String)> {
    for (prefix, kind) in [("def ", "def"), ("class ", "class"), ("module ", "module")] {
        if let Some(rest) = line.strip_prefix(prefix) {
            return Some((kind, ident_until(rest, &['(', ';', ' '])));
        }
    }
    None
}

fn shell_symbol(line: &str) -> Option<(&'static str, String)> {
    if let Some(rest) = line.strip_prefix("function ") {
        return Some(("function", ident_until(rest, &['(', '{', ' '])));
    }
    let open = line.find('(')?;
    let close = line[open..].find(')')? + open;
    let after = line[close + 1..].trim_start();
    if after.starts_with('{') && open > 0 {
        let name = line[..open].trim();
        if !name.is_empty() && !name.contains(char::is_whitespace) {
            return Some(("function", name.to_string()));
        }
    }
    None
}

fn markdown_symbol(line: &str) -> Option<(&'static str, String)> {
    let hashes = line.chars().take_while(|c| *c == '#').count();
    if !(1..=3).contains(&hashes) {
        return None;
    }
    let rest = line[hashes..].trim_start();
    if rest.is_empty() {
        return None;
    }
    let kind = match hashes {
        1 => "h1",
        2 => "h2",
        _ => "h3",
    };
    Some((kind, rest.to_string()))
}

fn c_symbol(line: &str) -> Option<(&'static str, String)> {
    for (prefix, kind) in [
        ("class ", "class"),
        ("struct ", "struct"),
        ("enum ", "enum"),
        ("interface ", "interface"),
        ("namespace ", "namespace"),
        ("union ", "union"),
    ] {
        if let Some(rest) = line.strip_prefix(prefix) {
            return Some((kind, ident_until(rest, &['<', '{', ':', ';', '='])));
        }
    }
    None
}

fn symbols_in(extension: &str, content: &str) -> Vec<RepoSymbol> {
    let mut symbols = Vec::new();
    for (index, line) in content.lines().enumerate() {
        let text = line.trim_start();
        let symbol = match extension {
            "py" | "pyi" => python_symbol(text),
            "rs" => rust_symbol(text),
            "js" | "jsx" | "ts" | "tsx" | "mjs" | "cjs" => js_symbol(text),
            "go" => go_symbol(text),
            "rb" => ruby_symbol(text),
            "sh" | "bash" | "zsh" => shell_symbol(text),
            "md" | "markdown" => markdown_symbol(text),
            "java" | "kt" | "cs" | "c" | "h" | "cc" | "cpp" | "hpp" => c_symbol(text),
            _ => None,
        };
        if let Some((kind, name)) = symbol {
            if !name.is_empty() {
                symbols.push(RepoSymbol {
                    line: index as u64 + 1,
                    kind: kind.to_string(),
                    name,
                });
            }
        }
        if symbols.len() >= MAX_SYMBOLS_PER_FILE {
            break;
        }
    }
    symbols
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn glob_matches_file_names_and_paths() {
        assert!(glob_match("*.py", "a.py"));
        assert!(glob_match("*.py", "A.PY"));
        assert!(!glob_match("*.py", "src/a.py"));
        assert!(glob_match("src/*.rs", "src/a.rs"));
        assert!(!glob_match("src/*.rs", "src/x/a.rs"));
        assert!(glob_match("**/*.rs", "src/x/a.rs"));
        assert!(glob_match("?at", "cat"));
        assert!(!glob_match("?at", "coat"));
        assert!(glob_match("src/**/test_*.py", "src/a/b/test_x.py"));
        assert!(glob_match("src/**/*.rs", "src/a.rs"));
        assert!(glob_match("src/**/*.rs", "src/a/b.rs"));
        assert!(glob_match("**/*.rs", "a.rs"));
        assert!(!glob_match("src/**/*.rs", "other/a.rs"));
    }

    #[test]
    fn extracts_symbols_for_common_languages() {
        let python = symbols_in("py", "class Greeter:\n    def greet(self):\n        pass\n");
        assert_eq!(
            python
                .iter()
                .map(|s| (s.kind.as_str(), s.name.as_str()))
                .collect::<Vec<_>>(),
            vec![("class", "Greeter"), ("def", "greet")]
        );

        let rust = symbols_in(
            "rs",
            "pub struct Config;\npub(crate) async fn load() {}\nimpl Config {}\n",
        );
        assert_eq!(
            rust.iter()
                .map(|s| (s.kind.as_str(), s.name.as_str()))
                .collect::<Vec<_>>(),
            vec![("struct", "Config"), ("fn", "load"), ("impl", "Config")]
        );

        let js = symbols_in(
            "ts",
            "export class Store {}\nexport async function load() {}\nconst x = 1;\n",
        );
        assert_eq!(
            js.iter()
                .map(|s| (s.kind.as_str(), s.name.as_str()))
                .collect::<Vec<_>>(),
            vec![("class", "Store"), ("function", "load"), ("const", "x")]
        );

        let markdown = symbols_in("md", "# Title\n## Section\n");
        assert_eq!(
            markdown
                .iter()
                .map(|s| (s.kind.as_str(), s.name.as_str()))
                .collect::<Vec<_>>(),
            vec![("h1", "Title"), ("h2", "Section")]
        );
    }
}
