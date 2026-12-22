//! Newline-delimited JSON-RPC 2.0 server over stdio. Each request runs on its
//! own thread so independent tool calls (e.g. parallel reads and a `bash`)
//! execute concurrently; responses may therefore arrive out of order and are
//! matched by `id`.

use crate::error::{
    Error, INTERNAL_ERROR, INVALID_PARAMS, INVALID_REQUEST, METHOD_NOT_FOUND, PARSE_ERROR, Result,
};
use crate::policy::Policy;
use crate::tools::bash::BashTool;
use crate::tools::{edit, read, search};
use serde_json::{Value, json};
use std::io::Write;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Condvar, Mutex};

pub struct Ctx {
    pub policy: Arc<Policy>,
    pub bash: BashTool,
    pub max_output: usize,
    pub started_ms: u64,
    pub shutdown: AtomicBool,
}

pub fn now_ms() -> u64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_millis() as u64)
        .unwrap_or(0)
}

impl Ctx {
    pub fn info(&self) -> Value {
        json!({
            "root": self.policy.root().to_string_lossy().replace('\\', "/"),
            "backend": self.bash.sandbox_name(),
            "shell": self.bash.shell_description(),
            "max_output_bytes": self.max_output,
            "started_ms": self.started_ms,
        })
    }
}

fn str_param<'a>(params: &'a Value, key: &str) -> Result<&'a str> {
    params.get(key).and_then(Value::as_str).ok_or_else(|| {
        Error::new(
            INVALID_PARAMS,
            format!("missing or invalid string parameter: {key}"),
        )
    })
}

fn opt_str<'a>(params: &'a Value, key: &str) -> Result<Option<&'a str>> {
    match params.get(key) {
        None | Some(Value::Null) => Ok(None),
        Some(v) => v.as_str().map(Some).ok_or_else(|| {
            Error::new(
                INVALID_PARAMS,
                format!("parameter {key} must be a string when present"),
            )
        }),
    }
}

fn opt_u64(params: &Value, key: &str) -> Result<Option<u64>> {
    match params.get(key) {
        None | Some(Value::Null) => Ok(None),
        Some(v) => v.as_u64().map(Some).ok_or_else(|| {
            Error::new(
                INVALID_PARAMS,
                format!("parameter {key} must be a non-negative integer when present"),
            )
        }),
    }
}

fn opt_bool(params: &Value, key: &str) -> Result<bool> {
    match params.get(key) {
        None | Some(Value::Null) => Ok(false),
        Some(Value::Bool(b)) => Ok(*b),
        Some(_) => Err(Error::new(
            INVALID_PARAMS,
            format!("parameter {key} must be a boolean when present"),
        )),
    }
}

fn to_value<T: serde::Serialize>(v: T) -> Result<Value> {
    serde_json::to_value(v).map_err(|e| Error::new(INTERNAL_ERROR, format!("serialize: {e}")))
}

/// Execute one method call.
pub fn dispatch(ctx: &Ctx, method: &str, params: &Value) -> Result<Value> {
    // Accept `params` absent/null as an empty object for methods without args.
    let empty = json!({});
    let params = if params.is_null() { &empty } else { params };
    if !params.is_object() {
        return Err(Error::new(INVALID_PARAMS, "params must be an object"));
    }
    match method {
        "ping" => Ok(json!({"pong": true})),
        "info" => Ok(ctx.info()),
        "shutdown" => {
            ctx.shutdown.store(true, Ordering::SeqCst);
            Ok(json!({"ok": true}))
        }
        "read" => {
            let path = str_param(params, "path")?;
            let start = opt_u64(params, "start")?;
            let end = opt_u64(params, "end")?;
            to_value(read::read_file(
                &ctx.policy,
                path,
                start,
                end,
                ctx.max_output,
            )?)
        }
        "edit" => {
            let path = str_param(params, "path")?;
            let old = str_param(params, "old")?;
            let new = str_param(params, "new")?;
            let replace_all = opt_bool(params, "replace_all")?;
            to_value(edit::edit_file(&ctx.policy, path, old, new, replace_all)?)
        }
        "bash" => {
            let cmd = str_param(params, "cmd")?;
            let cwd = opt_str(params, "cwd")?;
            let timeout_ms = opt_u64(params, "timeout_ms")?;
            to_value(ctx.bash.run(cmd, cwd, timeout_ms)?)
        }
        "search" => {
            let pattern = str_param(params, "pattern")?;
            let glob = opt_str(params, "glob")?;
            let path = opt_str(params, "path")?;
            let max_results = opt_u64(params, "max_results")?.map(|n| n as usize);
            let case_sensitive = opt_bool(params, "case_sensitive")?;
            to_value(search::search(
                &ctx.policy,
                pattern,
                glob,
                path,
                max_results,
                case_sensitive,
            )?)
        }
        "repo_map" => {
            let glob = opt_str(params, "glob")?;
            let path = opt_str(params, "path")?;
            let max_files = opt_u64(params, "max_files")?.map(|n| n as usize);
            let max_symbols = opt_u64(params, "max_symbols")?.map(|n| n as usize);
            to_value(search::repo_map(
                &ctx.policy,
                glob,
                path,
                max_files,
                max_symbols,
            )?)
        }
        other => Err(Error::new(
            METHOD_NOT_FOUND,
            format!("unknown method: {other}"),
        )),
    }
}

fn error_response(id: Value, err: &Error) -> Value {
    json!({"jsonrpc": "2.0", "id": id, "error": {"code": err.code, "message": err.message}})
}

/// Handle one parsed request. Returns `None` for notifications (no `id`).
pub fn handle_request(ctx: &Ctx, req: Value) -> Option<Value> {
    if !req.is_object() {
        return Some(error_response(
            Value::Null,
            &Error::new(INVALID_REQUEST, "request must be a JSON object"),
        ));
    }
    let has_id = req.get("id").is_some();
    let id = req.get("id").cloned().unwrap_or(Value::Null);
    let Some(method) = req.get("method").and_then(Value::as_str) else {
        let e = Error::new(INVALID_REQUEST, "missing string field: method");
        return has_id
            .then(|| error_response(id, &e))
            .or(Some(error_response(Value::Null, &e)));
    };
    let params = req.get("params").cloned().unwrap_or(Value::Null);
    let response = match dispatch(ctx, method, &params) {
        Ok(result) => json!({"jsonrpc": "2.0", "id": id, "result": result}),
        Err(e) => error_response(id, &e),
    };
    has_id.then_some(response)
}

fn write_line(out: &Mutex<std::io::Stdout>, value: &Value) {
    if let Ok(mut o) = out.lock() {
        let _ = writeln!(o, "{value}");
        let _ = o.flush();
    }
}

/// Serve stdio until stdin closes or a `shutdown` request is handled.
pub fn serve(ctx: Arc<Ctx>) -> Result<()> {
    use std::io::BufRead;
    let out = Arc::new(Mutex::new(std::io::stdout()));
    let inflight: Arc<(Mutex<usize>, Condvar)> = Arc::new((Mutex::new(0), Condvar::new()));
    write_line(
        &out,
        &json!({"jsonrpc": "2.0", "method": "ready", "params": ctx.info()}),
    );

    let stdin = std::io::stdin();
    let mut reader = std::io::BufReader::new(stdin.lock());
    let mut line = String::new();
    loop {
        line.clear();
        match reader.read_line(&mut line) {
            Ok(0) => break,
            Ok(_) => {}
            Err(e) => {
                eprintln!("hxd: stdin read error: {e}");
                break;
            }
        }
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        let req: Value = match serde_json::from_str(trimmed) {
            Ok(v) => v,
            Err(e) => {
                write_line(
                    &out,
                    &error_response(
                        Value::Null,
                        &Error::new(PARSE_ERROR, format!("parse error: {e}")),
                    ),
                );
                continue;
            }
        };
        if req.get("method").and_then(Value::as_str) == Some("shutdown") {
            if let Some(resp) = handle_request(&ctx, req) {
                write_line(&out, &resp);
            }
            break;
        }
        let ctx2 = Arc::clone(&ctx);
        let out2 = Arc::clone(&out);
        let flight = Arc::clone(&inflight);
        *flight.0.lock().unwrap_or_else(|e| e.into_inner()) += 1;
        std::thread::spawn(move || {
            if let Some(resp) = handle_request(&ctx2, req) {
                write_line(&out2, &resp);
            }
            let mut n = flight.0.lock().unwrap_or_else(|e| e.into_inner());
            *n -= 1;
            if *n == 0 {
                flight.1.notify_all();
            }
        });
    }

    // Wait for workers so no response is lost on shutdown/EOF. Abort any
    // in-flight sandboxed commands first: killing the client (or closing its
    // stdin) must not leave a command running in the sandbox.
    ctx.bash.kill_active();
    let (lock, cvar) = &*inflight;
    let mut n = lock.lock().unwrap_or_else(|e| e.into_inner());
    while *n > 0 {
        n = cvar.wait(n).unwrap_or_else(|e| e.into_inner());
    }
    Ok(())
}
