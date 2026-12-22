//! `read`: return numbered lines of a file inside the workspace.

use crate::cap::cap_text;
use crate::error::{Error, Result};
use crate::policy::Policy;
use serde::Serialize;
use std::io::Read;

/// Files larger than this are refused outright (the model should use `search`,
/// or a narrower tool, rather than pull a huge file into `hxd`).
pub const MAX_READ_FILE_BYTES: u64 = 8 * 1024 * 1024;

#[derive(Debug, Serialize)]
pub struct ReadOut {
    pub path: String,
    pub content: String,
    pub start_line: u64,
    pub end_line: u64,
    pub total_lines: u64,
    pub bytes: usize,
    pub truncated: bool,
}

pub fn read_file(
    policy: &Policy,
    rel: &str,
    start: Option<u64>,
    end: Option<u64>,
    limit: usize,
) -> Result<ReadOut> {
    let (mut file, final_path) = policy.open(rel)?;
    let md = file.metadata()?;
    if !md.is_file() {
        return Err(Error::invalid(format!("not a regular file: {rel}")));
    }
    if md.len() > MAX_READ_FILE_BYTES {
        return Err(Error::failed(format!(
            "file too large to read ({} bytes; limit {MAX_READ_FILE_BYTES})",
            md.len()
        )));
    }
    let mut buf = Vec::with_capacity(md.len() as usize);
    file.read_to_end(&mut buf)?;
    let text = String::from_utf8(buf)
        .map_err(|_| Error::failed(format!("file is not valid UTF-8: {rel}")))?;
    let display = policy.display(&final_path);
    let lines: Vec<&str> = text.lines().collect();
    let total = lines.len() as u64;
    if total == 0 {
        return Ok(ReadOut {
            path: display,
            content: String::new(),
            start_line: 0,
            end_line: 0,
            total_lines: 0,
            bytes: 0,
            truncated: false,
        });
    }
    let start = start.unwrap_or(1);
    if start == 0 {
        return Err(Error::invalid("start line is 1-based"));
    }
    if start > total {
        return Err(Error::invalid(format!(
            "start line {start} is past the end of the file ({total} lines)"
        )));
    }
    let end = match end {
        Some(e) if e < start => {
            return Err(Error::invalid("end line is before start line"));
        }
        Some(e) => e.min(total),
        None => total,
    };

    let mut out = String::new();
    for (i, line) in lines
        .iter()
        .enumerate()
        .skip((start as usize) - 1)
        .take((end - start + 1) as usize)
    {
        out.push_str(&format!("{:>6}| {}\n", i + 1, line));
    }
    let raw_len = out.len();
    let hint = format!(
        ", full output at {display}; showing lines {start}-{end} of {total}; use start/end to read more"
    );
    let (content, truncated) = cap_text(&out, limit, &hint);
    Ok(ReadOut {
        path: display,
        content,
        start_line: start,
        end_line: end,
        total_lines: total,
        bytes: raw_len,
        truncated,
    })
}
