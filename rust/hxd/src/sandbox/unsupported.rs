//! Placeholder backend for non-Windows builds. The blueprint is Windows-first;
//! WSL2 support arrives as a second `Sandbox` implementation.

use super::{Child, Sandbox, SpawnSpec};
use crate::error::{Error, Result};
use std::fs::File;

pub struct OsSandbox;

impl OsSandbox {
    pub fn new(_creds: Option<(String, String)>) -> Self {
        Self
    }
}

impl Sandbox for OsSandbox {
    fn name(&self) -> &'static str {
        "unsupported"
    }

    fn spawn(&self, _spec: &SpawnSpec<'_>) -> Result<Box<dyn Child>> {
        Err(Error::failed("hxd currently supports Windows only"))
    }
}

pub struct UnsupportedChild;

impl Child for UnsupportedChild {
    fn pid(&self) -> u32 {
        0
    }
    fn take_stdout(&mut self) -> Option<File> {
        None
    }
    fn take_stderr(&mut self) -> Option<File> {
        None
    }
    fn wait(&mut self, _timeout_ms: u64) -> (u32, bool) {
        (1, false)
    }
    fn kill_all(&mut self) {}
}
