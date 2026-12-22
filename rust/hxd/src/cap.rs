//! Output capping: keep a head and a tail, drop the middle, optionally spill
//! the full stream to a file the model can read back.

use std::collections::VecDeque;
use std::fs::{self, File};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{SystemTime, UNIX_EPOCH};

/// Rough split of the budget between head and tail.
const HEAD_NUM: usize = 7;
const HEAD_DEN: usize = 10;

/// Incrementally accumulates a byte stream while keeping only the head and
/// the most recent tail bytes.
pub struct HeadTail {
    head: Vec<u8>,
    tail: VecDeque<u8>,
    head_cap: usize,
    tail_cap: usize,
    dropped: u64,
    dropped_lines: u64,
    total: u64,
}

fn count_newlines(bytes: &[u8]) -> u64 {
    bytes.iter().filter(|b| **b == b'\n').count() as u64
}

impl HeadTail {
    pub fn new(limit: usize) -> Self {
        let limit = limit.max(64);
        let head_cap = limit * HEAD_NUM / HEAD_DEN;
        Self {
            head: Vec::with_capacity(head_cap),
            tail: VecDeque::with_capacity(limit - head_cap),
            head_cap,
            tail_cap: limit - head_cap,
            dropped: 0,
            dropped_lines: 0,
            total: 0,
        }
    }

    pub fn push(&mut self, mut data: &[u8]) {
        self.total += data.len() as u64;
        if self.head.len() < self.head_cap {
            let take = (self.head_cap - self.head.len()).min(data.len());
            self.head.extend_from_slice(&data[..take]);
            data = &data[take..];
        }
        if data.is_empty() {
            return;
        }
        if self.tail_cap == 0 {
            self.dropped += data.len() as u64;
            self.dropped_lines += count_newlines(data);
            return;
        }
        self.tail.extend(data);
        let overflow = self.tail.len().saturating_sub(self.tail_cap);
        if overflow > 0 {
            self.dropped_lines += self
                .tail
                .iter()
                .take(overflow)
                .filter(|b| **b == b'\n')
                .count() as u64;
            self.tail.drain(..overflow);
            self.dropped += overflow as u64;
        }
    }

    pub fn total(&self) -> u64 {
        self.total
    }

    pub fn truncated(&self) -> bool {
        self.dropped > 0
    }

    /// Render the capped text. `hint` is appended inside the omission marker.
    pub fn finish(&self, hint: &str) -> String {
        let head = String::from_utf8_lossy(&self.head);
        if !self.truncated() {
            return head.into_owned();
        }
        let tail_bytes: Vec<u8> = self.tail.iter().copied().collect();
        let tail = String::from_utf8_lossy(&tail_bytes);
        format!(
            "{}{}{}",
            head,
            omission(self.dropped, self.dropped_lines, hint),
            tail
        )
    }
}

/// The marker inserted where content was dropped. `hint` should usually start
/// with `, ` and say where the full output is.
pub fn omission(dropped: u64, dropped_lines: u64, hint: &str) -> String {
    let amount = if dropped_lines > 0 {
        let plural = if dropped_lines == 1 { "" } else { "s" };
        format!("{dropped_lines} line{plural}")
    } else {
        format!("{dropped} bytes (no line breaks)")
    };
    format!("\n[hxd: {amount} omitted{hint}]\n")
}

fn floor_boundary(s: &str, mut i: usize) -> usize {
    if i >= s.len() {
        return s.len();
    }
    while !s.is_char_boundary(i) {
        i -= 1;
    }
    i
}

fn ceil_boundary(s: &str, mut i: usize) -> usize {
    if i >= s.len() {
        return s.len();
    }
    while !s.is_char_boundary(i) {
        i += 1;
    }
    i
}

/// Cap an already-materialised string. Returns the capped text and whether
/// anything was dropped.
pub fn cap_text(text: &str, limit: usize, hint: &str) -> (String, bool) {
    let limit = limit.max(64);
    if text.len() <= limit {
        return (text.to_string(), false);
    }
    let head_cap = limit * HEAD_NUM / HEAD_DEN;
    let head_end = floor_boundary(text, head_cap);
    let tail_start = ceil_boundary(text, text.len() - (limit - head_cap));
    let dropped = (tail_start - head_end) as u64;
    let dropped_lines = count_newlines(&text.as_bytes()[head_end..tail_start]);
    let out = format!(
        "{}{}{}",
        &text[..head_end],
        omission(dropped, dropped_lines, hint),
        &text[tail_start..]
    );
    (out, true)
}

/// Allocates spill files under `<root>/.hx/out/` and returns workspace-relative
/// paths (short enough for the model to feed straight back to `read`).
pub struct Spiller {
    root: PathBuf,
    dir: PathBuf,
    seq: AtomicU64,
}

impl Spiller {
    pub fn new(root: &Path) -> Self {
        let dir = root.join(".hx").join("out");
        Self {
            root: root.to_path_buf(),
            dir,
            seq: AtomicU64::new(0),
        }
    }

    pub fn rel_dir(&self) -> &'static str {
        ".hx/out"
    }

    fn rel_of(&self, abs: &Path) -> PathBuf {
        abs.strip_prefix(&self.root).unwrap_or(abs).to_path_buf()
    }

    /// Create a new spill file. Returns the workspace-relative path, the
    /// absolute path, and a handle to tee the raw stream into.
    pub fn create(&self) -> Option<(PathBuf, PathBuf, File)> {
        fs::create_dir_all(&self.dir).ok()?;
        let ms = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .ok()?
            .as_millis();
        let n = self.seq.fetch_add(1, Ordering::Relaxed);
        let name = format!("{ms}-{}-{n}.log", std::process::id());
        let abs = self.dir.join(name);
        let file = fs::OpenOptions::new()
            .create_new(true)
            .write(true)
            .open(&abs)
            .ok()?;
        let rel = self.rel_of(&abs);
        Some((rel, abs, file))
    }

    /// Write a finished buffer to a fresh spill file.
    pub fn write(&self, bytes: &[u8]) -> Option<PathBuf> {
        let (rel, abs, mut file) = self.create()?;
        use std::io::Write;
        if file.write_all(bytes).is_err() {
            let _ = fs::remove_file(&abs);
            return None;
        }
        Some(rel)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn short_text_is_untouched() {
        let (out, trunc) = cap_text("hello", 100, "");
        assert_eq!(out, "hello");
        assert!(!trunc);
    }

    #[test]
    fn long_text_keeps_head_and_tail() {
        let text = "a".repeat(500) + "MIDDLE" + &"z".repeat(500);
        let (out, trunc) = cap_text(&text, 200, ", full output at out/x.log");
        assert!(trunc);
        assert!(out.starts_with("aaa"));
        assert!(out.ends_with("zzz"));
        assert!(out.contains("bytes (no line breaks) omitted, full output at out/x.log"));
        assert!(!out.contains("MIDDLE"));
        // Head is 70% and tail is 30% of the budget, plus the marker.
        assert!(out.len() < 200 + 100);
    }

    #[test]
    fn marker_counts_omitted_lines() {
        let text = "line\n".repeat(100);
        let (out, trunc) = cap_text(&text, 200, ", full output at a.txt");
        assert!(trunc);
        assert!(
            out.contains(" lines omitted, full output at a.txt]"),
            "out={out}"
        );
        assert!(!out.contains("bytes (no line breaks)"));
        let single = "x".repeat(500) + "\n";
        let (out, _) = cap_text(&single, 100, "");
        assert!(out.contains("bytes (no line breaks) omitted"), "out={out}");

        let mut ht = HeadTail::new(200);
        for chunk in text.as_bytes().chunks(13) {
            ht.push(chunk);
        }
        let rendered = ht.finish(", full output at out/y.log");
        assert!(
            rendered.contains(" lines omitted, full output at out/y.log]"),
            "out={rendered}"
        );
    }

    #[test]
    fn utf8_is_not_split_mid_character() {
        let text = "é".repeat(400);
        let (out, trunc) = cap_text(&text, 101, "");
        assert!(trunc);
        assert!(std::str::from_utf8(out.as_bytes()).is_ok());
        assert!(out.contains("bytes (no line breaks) omitted"));
    }

    #[test]
    fn head_tail_streams_arbitrarily_chunked() {
        let data: Vec<u8> = (0..10_000u32)
            .map(|i| (i % 26 + b'a' as u32) as u8)
            .collect();
        for chunk in [1usize, 7, 64, 1000, 10_000] {
            let mut ht = HeadTail::new(200);
            for c in data.chunks(chunk) {
                ht.push(c);
            }
            assert_eq!(ht.total(), 10_000);
            assert!(ht.truncated());
            assert_eq!(
                ht.dropped,
                10_000 - ht.head.len() as u64 - ht.tail.len() as u64
            );
            let out = ht.finish("");
            let want_head = String::from_utf8_lossy(&data[..ht.head.len()]).into_owned();
            let want_tail = String::from_utf8_lossy(&data[10_000 - ht.tail.len()..]).into_owned();
            assert!(out.starts_with(&want_head));
            assert!(out.ends_with(&want_tail));
        }
    }

    #[test]
    fn head_tail_below_limit_not_truncated() {
        let mut ht = HeadTail::new(1024);
        ht.push(b"hello ");
        ht.push(b"world");
        assert!(!ht.truncated());
        assert_eq!(ht.finish(""), "hello world");
    }
}
