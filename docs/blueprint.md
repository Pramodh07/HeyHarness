# Coding Harness Blueprint v1

*Target: Windows-first, local-only. Languages: Python + Rust only. Priorities in order: security, quality, cost, speed.*

## 1. Goals and non-goals

**Goals**

- A model never touches a secret it could leak. Prompt injection from repo content, web pages or issues must have nothing valuable to steal.
- Frontier-grade output quality, without growing the context with machinery the model doesn’t need.
- Low cost per solved task: stable cached prefix, small tool outputs, cheap-to-strong model routing.
- Fast and concurrent: parallel tool calls, parallel workers in separate git worktrees.
- Small enough for one person to understand and audit.

**Non-goals (v1)**

- Multi-user or server deployment, cloud sandboxes, IDE plugins, native macOS/Linux backends (the design keeps room for them).

## 2. Language split: exactly two

Split by process, not by function call. Each side runs as its own process and talks over one narrow protocol (JSON-RPC, newline-delimited, over a named pipe or stdio).

| Piece | Language | Why |
| --- | --- | --- |
| Agent loop, model gateway, router, context manager, verifier, broker, TUI, evals | **Python** | I/O-bound (waiting on models), most-changed code, best SDK support. A Python loop adds microseconds around multi-second model calls, so rewriting it in Rust buys nothing. |
| `hxd`: one Rust binary that owns sandboxed execution, policy checks and the fast file tools (read, edit, search, repo map, output capping) | **Rust** | Security-critical, memory-safe, tiny, ships as one `.exe`. The file tools are CPU-bound and called constantly. |

Keep it to **one** Rust binary with subcommands/RPC methods. A second Rust component would only be justified by a profile or a security argument.

## 3. Architecture

```
HOST (trusted, your normal user, holds all secrets)
  Python orchestrator
    CLI/TUI  ->  Agent loop  ->  Context manager (cache-aware)
                    |               Model gateway (router, retry, budget)
                    |               Credential broker (scoped, short-lived)
                    |               Verifier (tests / lint gates)
                    |               Telemetry (tokens, cache hit, $)
                    |
                    |  JSON-RPC over named pipe
                    v
  hxd (Rust)  <- policy gate, file tools, sandbox launcher
                    |
                    |  CreateProcess as sandbox identity
                    v
SANDBOX (untrusted, no secrets, no profile access, no network)
  worker 1 (worktree A)   worker 2 (worktree B)   worker N
```

**Invariant:** the model’s API key, git credentials and every token live only in the host process. The model sees text. The sandbox has nothing worth stealing.

## 4. Security design (Windows-native sandbox)

### 4.1 Threat model

The realistic attacker is **a prompt-injected model**: hidden instructions in a README, issue, dependency or web page that steer it into reading secrets, exfiltrating code, or doing damage. Not in scope for v1: kernel exploits, a hostile local administrator.

### 4.2 Why not the obvious Windows options

- **AppContainer:** strong, but capability-based and designed for apps that know in advance what they access. It breaks arbitrary developer tooling.
- **Windows Sandbox (the feature):** strong isolation but heavy (a whole disposable VM, slow start), not suited to many parallel short commands.
- **OpenAI’s Codex** solved this natively with write-restricted process tokens plus synthetic SIDs. That limits *writes*, but a write-restricted token does not by itself stop *reads* of your secrets, so we need an additional read-isolation mechanism.

### 4.3 Chosen design: dedicated low-privilege sandbox identity

One-time setup (needs admin once, via `hxd setup`):

1. Create a local standard user, e.g. `hx-sandbox`, with a random password stored in Windows Credential Manager under your account.
2. By default, your user profile (`C:\Users\you`) is ACL-protected from other standard users. This gives **read isolation for free**: `~/.ssh`, `~/.aws`, browser profiles, shell history and `.env` files in your profile are unreadable to the sandbox identity.
3. Grant `hx-sandbox` read/write only on each workspace directory (or worktree) it is assigned, via ACL, and read-only on toolchain paths it needs.
4. Add a **Windows Firewall outbound block rule** for that user, so the sandbox has no network by default. Allowlisted access (package registries) goes through a local proxy that the host controls, enabled per task.

Per command, `hxd` does:

- Launch the process as `hx-sandbox` with an **explicit, scrubbed environment block**: only `PATH`, `TEMP` (pointed at a per-worker temp dir), locale and a minimal set of vars. Never inherit your shell’s environment.
- Put it in a **Job Object**: kill-on-close (a timeout kills the whole process tree), process count limit, memory limit, CPU time limit.
- Set the working directory to the worktree. Use pipes (not an interactive console), so output is clean with no ANSI noise.
- Enforce a wall-clock timeout set per call by the model (with a cap).

### 4.4 Defense in depth (secondary layers)

- **Policy gate in `hxd`:** path allowlist for read/edit/search (canonicalize paths, resolve symlinks and junctions, reject anything outside the worktree). Block obviously destructive commands as a speed bump, **not** as the main defense.
- **Instruction trust:** `AGENTS.md` and skills load only from folders you’ve explicitly trusted. Web and issue content is data, never instructions.
- **Credential broker (Python, host):** the model asks for privileged actions (git push, publish, API call). The host checks policy and performs them with a scoped token. The sandbox never receives the token.
- **Checkpoints:** git commit or snapshot before every turn, so any workspace damage is undoable.
- **Audit log:** append-only record of every tool call, with an output hash.

### 4.5 Escape-test suite (ships with `hxd`, runs in CI)

The sandbox is only as good as its tests. Each test runs a command inside the sandbox and asserts it fails:

- read `%USERPROFILE%\.ssh`, `.aws`, `.config`, browser profile directories
- read `.env` files outside the assigned worktree
- write outside the worktree (including via `..`, junctions, symlinks, 8.3 short names, UNC paths)
- open an outbound TCP/UDP connection, resolve DNS to an arbitrary host
- read your environment variables (they should not be present)
- spawn a process that outlives its timeout
- consume memory beyond the limit
- enumerate other users’ processes and open handles to them

Treat any failure as a release blocker. Also audit non-profile locations that are world-readable (other drives, shared folders), since profile ACLs don’t protect those.

### 4.6 Optional stronger backend (v2): WSL2

Implemented as an opt-in v2.0 backend with its own design note:
[`wsl2-backend.md`](wsl2-backend.md). A dedicated WSL2 distro (`hx-sandbox`)
with Windows drive automount disabled, interop disabled, and `bubblewrap` plus
a seccomp deny-list inside gives stronger, more standard isolation, and a Linux
toolchain. The workspace lives on the distro's ext4 filesystem (under
`/home/hx/work`); the Rust `Sandbox` trait selects a Linux implementation and a
Linux build of `hxd` runs inside the distro. Unlike this blueprint's original
sketch, the Python side has a small launch/preflight/UNC-mapping layer
(`python/hx/wsl.py`) and `--backend wsl` (single-session `hx run` only in v2.0;
parallel/batch, `--allow-host` and WSL evals are rejected). Provisioning and
uninstall are human-run scripts in `scripts/wsl/`; the `escape_wsl` suite is a
release blocker and has no live verification in this working copy yet.

## 5. Context and token efficiency

Goal: a tiny stable prefix, and small everything after it.

1. **Cache-stable prefix.** System prompt of roughly 300-500 tokens and a fixed tool list for the whole session. Put volatile data (date, git status) at the end. Provider prompt caching depends on an identical prefix, so editing an early message wastes the cache.
2. **Append-only history.** Never rewrite past turns. Pruning is an explicit operation that replaces a span with a short stub, done in batches to limit cache invalidation.
3. **Capped tool outputs** (the biggest single saver). Every tool returns a limited head and tail plus a marker like `[1,840 lines omitted; full output in .hx/out/7.txt]`. The model can then search or read a line range of the saved file.
4. **Typed fast paths.** `read` (line ranges), `edit` (exact-match replace or unified diff), `search` (ripgrep-style with result cap) cost fewer tokens than bash and are easier to police.
5. **Lazy loading.** Skills and MCP tools sit behind a one-line index and load only on request.
6. **Repo map.** Compact symbol index (tree-sitter) so the model can navigate without reading whole files.
7. **Sub-agents for noisy work.** Exploration, large searches and log triage run in a fresh context and return a summary of about 200 tokens, never a transcript.
8. **Per-turn meter.** The model sees context size, cached share, cost and elapsed time, so it can decide when to prune.
9. **Fallback compaction** only when the context would otherwise exceed the window.

## 6. Quality without bloat

- **Verification gates:** after edits, auto-run the cheapest relevant check (typecheck, lint, targeted tests) and return only failures. The model cannot finish until the gate passes.
- **Edit tool discipline:** exact-match requirement, error if the match is zero or multiple, per-file lock.
- **Routing by evidence:** start on a cheaper model for exploration and routine edits, escalate to a strong model for planning or after two failed gate runs. Weaker models need more scaffolding than a minimal harness provides, so test your cheap model before trusting it.
- **Plan only when it pays:** a short plan step for multi-file tasks, skipped for small ones.
- **Evals first:** a private suite of 20-50 real tasks from your repos. Every harness change must not lose on solve rate, and should win on cost or time.

## 7. Throughput and concurrency

- **Async Python core** (`asyncio`, `httpx`). The loop is I/O-bound.
- **Parallel tool calls:** independent calls from one model turn run concurrently. Reads and searches fan out freely, and edits to the same file are serialized by lock.
- **Parallel workers:** one git worktree plus one sandboxed `hxd` session per task or sub-agent. A global semaphore handles API rate limits, with exponential backoff and jitter.
- **Cheap sandbox start:** no VM or container, so start-up is a process launch. Pre-create worktrees and temp dirs.
- **Streaming:** show model output as it arrives, and start executing a tool call as soon as it is fully parsed.
- **Batch mode:** non-interactive jobs (bulk refactors, evals) can use provider batch APIs where available; check current pricing and limits before relying on discounts.

## 8. Tool surface (5 tools)

| Tool | Purpose | Safeguards |
| --- | --- | --- |
| `read(path, range)` | file contents | path allowlist, size cap, line ranges |
| `edit(path, old, new)` | exact replacement | file lock, must match exactly once |
| `search(pattern, glob)` | ripgrep-style search | result cap |
| `bash(cmd, timeout)` | everything else | runs only as the sandbox identity, output cap, job object |
| `delegate(task)` | sub-agent in fresh context | returns summary only |

`bash` on Windows means whichever shell you standardize on. I’d pick Git Bash or a minimal POSIX shell for model familiarity, with PowerShell as an option. Decide once and describe it in the runtime prompt.

## 9. Core loop (sketch)

```python
async def run(task):
    ctx = Context(prefix=SYSTEM + TOOLS)        # fixed, cacheable
    ctx.append(user(task))
    while True:
        reply = await gateway.call(ctx, model=router.pick(ctx))
        ctx.append(reply)
        if not reply.tool_calls:
            if await verifier.passes():
                return reply.text
            ctx.append(verifier.failures())
            continue
        results = await asyncio.gather(*(
            hxd.call(c) for c in reply.tool_calls))   # policy + sandbox inside hxd
        ctx.append(cap(results))                       # truncate, spill to file
        ctx.append(meter())                            # tokens, cache %, $
```

## 10. Repo layout

```
harness/
  python/
    hx/loop.py  gateway.py  router.py  context.py
    hx/verifier.py  broker.py  telemetry.py  tui.py  wsl.py
    evals/
  rust/
    hxd/
      src/main.rs  rpc.rs  policy.rs  fsguard.rs  setup.rs
      src/sandbox/windows.rs   (sandbox identity, job object, firewall)
      src/sandbox/linux.rs     (WSL2/Linux: bwrap + seccomp + systemd scope)
      src/sandbox/linux_plan.rs (pure bwrap/scope/seccomp argv builders)
      src/sandbox/mod.rs       (Sandbox trait; cfg-selected backend)
      src/tools/read.rs edit.rs search.rs repomap.rs cap.rs bash.rs
      tests/escape.rs          (Windows sandbox escape suite)
      tests/escape_wsl.rs      (WSL2/Linux sandbox escape suite)
  scripts/wsl/               (human-run provisioning/uninstall + README)
  docs/
    blueprint.md  wsl2-backend.md
```

Suggested Rust crates: `windows` (Win32 APIs), `tokio`, `serde`/`serde_json`, `ignore` and `grep-searcher` (ripgrep internals), `tree-sitter`, `similar` (diffs). Suggested Python: `asyncio`, `httpx`, `pydantic`, provider SDKs, `keyring`, `rich` or `textual`.

## 11. Build order

| Milestone | Deliverable | Done when |
| --- | --- | --- |
| M1 | `hxd` with `hxd setup`, sandbox launch, escape tests; Python loop with `read`/`edit`/`bash` and one model provider | fixes a failing test end to end, and all escape tests pass |
| M2 | output capping, meter, telemetry, eval suite | baseline score, tokens and cost recorded |
| M3 | credential broker, network proxy allowlist, policy gate hardening | model can request a git push without ever holding a token |
| M4 | cache discipline audit, `search`, repo map, lazy skills, `delegate` | cache-hit rate and tokens per task improve on evals |
| M5 | parallel workers, worktree manager, model routing | N tasks run concurrently with no cross-talk, cost per solved task drops |
| M6 | TUI polish, batch mode, optional WSL2 backend | daily-driver quality |

## 12. Metrics to track from day one

- Solve rate on the private eval suite (a drop is a regression, whatever else improves)
- Tokens per task (input, output, cached share) and cost per *solved* task
- Wall time per task and tool-call latency
- Context size at finish, and how much was pruned
- Sandbox escape tests passing (must be 100%)

## 13. Risks and open questions

- **Windows specifics are fiddly:** ACL inheritance, junctions, short names and UNC paths are classic sandbox-escape vectors. The escape tests exist for this reason.
- **Setup needs admin once** (user creation, ACLs, firewall rule). Acceptable for a local tool, but it must be a clear, reversible `hxd setup` / `hxd uninstall`.
- **Toolchain access:** the sandbox user must be able to run your compilers and package managers (read access to their install paths) without gaining access to your profile. Per-user installs under your profile will need a mirrored install or shared location.
- **Toolchain and package caches** shared between worktrees need careful ACLs and a decision on whether the sandbox may write to them.
- **Model choice:** the minimal prefix works best with strong models. Choose your primary and cheap models early, since that decides how much scaffolding is needed.
- **To verify before building:** current Windows Firewall per-user rule behavior on your Windows version, and whether the Job Object limits you want are enforceable for your shell of choice.
