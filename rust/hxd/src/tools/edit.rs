//! `edit`: exact-match replacement, required to match exactly once unless
//! `replace_all` is set. Concurrent edits to one file are serialized by a
//! per-file lock, and writes are atomic (temp file + rename in the same
//! directory).

use crate::error::{Error, Result};
use crate::fsguard;
use crate::policy::Policy;
use serde::Serialize;
use std::collections::HashMap;
use std::io::Read;
use std::path::Path;
use std::sync::{Arc, Mutex, OnceLock};

/// Files larger than this are refused (keeps one edit from pinning memory).
pub const MAX_EDIT_FILE_BYTES: u64 = 4 * 1024 * 1024;

#[derive(Debug, Serialize)]
pub struct EditOut {
    pub path: String,
    pub replacements: usize,
    pub bytes: u64,
}

fn lock_table() -> &'static Mutex<HashMap<String, Arc<Mutex<()>>>> {
    static TABLE: OnceLock<Mutex<HashMap<String, Arc<Mutex<()>>>>> = OnceLock::new();
    TABLE.get_or_init(|| Mutex::new(HashMap::new()))
}

fn lock_for(path: &Path) -> Arc<Mutex<()>> {
    // Normalise case so different spellings of the same file share a lock.
    let key = path.to_string_lossy().to_lowercase();
    let mut table = lock_table().lock().unwrap_or_else(|e| e.into_inner());
    table
        .entry(key)
        .or_insert_with(|| Arc::new(Mutex::new(())))
        .clone()
}

pub fn edit_file(
    policy: &Policy,
    rel: &str,
    old: &str,
    new: &str,
    replace_all: bool,
) -> Result<EditOut> {
    if old.is_empty() {
        return Err(Error::invalid("old must not be empty"));
    }
    if old == new {
        return Err(Error::invalid("old and new are identical"));
    }

    // Resolve first so concurrent spellings of the same file serialize on the
    // same lock key, then re-open under the lock.
    let resolved = policy.resolve(rel)?;
    let lock = lock_for(&resolved);
    let _guard = lock.lock().unwrap_or_else(|e| e.into_inner());

    let (mut file, final_path) = policy.open(rel)?;
    let md = file.metadata()?;
    if !md.is_file() {
        return Err(Error::invalid(format!("not a regular file: {rel}")));
    }
    if md.len() > MAX_EDIT_FILE_BYTES {
        return Err(Error::failed(format!(
            "file too large to edit ({} bytes; limit {MAX_EDIT_FILE_BYTES})",
            md.len()
        )));
    }
    let mut buf = Vec::with_capacity(md.len() as usize);
    file.read_to_end(&mut buf)?;
    drop(file);
    let content = String::from_utf8(buf)
        .map_err(|_| Error::failed(format!("file is not valid UTF-8: {rel}")))?;

    // A model that read a CRLF file sees lines without `\r`, so its `old`
    // text will use bare `\n`. If the literal text does not match at all and
    // the file is CRLF, retry once with both strings converted to CRLF.
    let mut old_text = old.to_string();
    let mut new_text = new.to_string();
    let mut count = content.matches(old_text.as_str()).count();
    if count == 0 && content.contains("\r\n") && old_text.contains('\n') && !old_text.contains('\r')
    {
        let crlf_old = old_text.replace('\n', "\r\n");
        let crlf_count = content.matches(crlf_old.as_str()).count();
        if crlf_count > 0 {
            new_text = new_text.replace("\r\n", "\n").replace('\n', "\r\n");
            old_text = crlf_old;
            count = crlf_count;
        }
    }
    if count == 0 {
        return Err(Error::failed(format!("old text not found in {rel}")));
    }
    if count > 1 && !replace_all {
        return Err(Error::failed(format!(
            "old text matches {count} times in {rel}; include more surrounding context so it \
             matches exactly once, or pass replace_all=true"
        )));
    }

    let updated = if replace_all {
        content.replace(old_text.as_str(), new_text.as_str())
    } else {
        content.replacen(old_text.as_str(), new_text.as_str(), 1)
    };
    fsguard::write_atomic(policy.root(), &final_path, updated.as_bytes())?;

    Ok(EditOut {
        path: policy.display(&final_path),
        replacements: if replace_all { count } else { 1 },
        bytes: updated.len() as u64,
    })
}
