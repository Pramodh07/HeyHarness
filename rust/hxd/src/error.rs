//! JSON-RPC error type shared by every layer of `hxd`.

use std::fmt;

pub const PARSE_ERROR: i32 = -32700;
pub const INVALID_REQUEST: i32 = -32600;
pub const METHOD_NOT_FOUND: i32 = -32601;
pub const INVALID_PARAMS: i32 = -32602;
pub const INTERNAL_ERROR: i32 = -32603;
/// Refused by policy (path outside the workspace, blocked command, ...).
pub const DENIED: i32 = -32001;
/// The tool ran but failed (no match, non-zero exit of a helper, I/O, ...).
pub const TOOL_FAILED: i32 = -32000;

#[derive(Debug, Clone)]
pub struct Error {
    pub code: i32,
    pub message: String,
}

pub type Result<T> = std::result::Result<T, Error>;

impl Error {
    pub fn new(code: i32, message: impl Into<String>) -> Self {
        Self {
            code,
            message: message.into(),
        }
    }
    pub fn invalid(message: impl Into<String>) -> Self {
        Self::new(INVALID_PARAMS, message)
    }
    pub fn denied(message: impl Into<String>) -> Self {
        Self::new(DENIED, message)
    }
    pub fn failed(message: impl Into<String>) -> Self {
        Self::new(TOOL_FAILED, message)
    }
}

impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.message)
    }
}

impl std::error::Error for Error {}

impl From<std::io::Error> for Error {
    fn from(e: std::io::Error) -> Self {
        Self::failed(e.to_string())
    }
}
