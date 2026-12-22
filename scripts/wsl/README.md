# WSL2 backend provisioning (human-run only)

`hx`/`hxd` never install, provision or unregister the WSL distro, and agents must
not run these scripts. Like `hxd setup`, provisioning creates users and changes
system configuration; it is a one-time, human-run step for the dedicated
`hx-sandbox` distro. The design is [docs/wsl2-backend.md](../../docs/wsl2-backend.md).

## Files

- `provision.ps1` — Windows-side entry point: builds the static Linux `hxd`
  and `escape_wsl` binaries, stages them in the distro, runs the prepare and
  finalize stages, and restarts only the dedicated distro.
- `provision-distro.sh` — root-only in-distro script invoked by `provision.ps1`.
- `uninstall.ps1` — unregisters the dedicated distro after typed confirmation.

## Prerequisites

- x86_64 Windows with WSL2 installed/current (`wsl --update`), and a current
  Rust toolchain with the musl target:
  `rustup target add x86_64-unknown-linux-musl`.
- An approved Ubuntu 24.04 LTS WSL image, registered as a **dedicated** distro
  named `hx-sandbox` (do not reuse a dev or Docker Desktop distro).
  - If your installed WSL supports `--name`:
    `wsl.exe --install -d Ubuntu-24.04 --name hx-sandbox --no-launch`
  - Or download the official Ubuntu WSL rootfs tar and let `provision.ps1`
    import it as WSL2:
    ```powershell
    .\scripts\wsl\provision.ps1 -Distro hx-sandbox -RootfsTar <path-to-ubuntu-wsl-rootfs.tar.gz>
    ```
- Network access during provisioning (inside the distro for `apt-get`); the
  sandboxed commands at runtime have **no network** in v2.0.
- Roughly a few GB of disk for the distro and packages.

## Provision

From the repository root in PowerShell:

```powershell
.\scripts\wsl\provision.ps1
```

The script refuses non-x86_64 hosts, invalid distro names, non-WSL2 distros,
and an existing non-empty import directory. It affects only the named distro
(`wsl.exe --terminate <distro>`, never `wsl --shutdown`).

What provisioning does:

1. Builds `hxd` and the `escape_wsl` test binary for
   `x86_64-unknown-linux-musl` (release) and copies them into the distro.
2. **Prepare stage** (as root): installs runtime packages (`bubblewrap`, `git`,
   `bash`, `coreutils`, `systemd`, `dbus-user-session`, `util-linux`, `libc-bin`
   for `getent`), the test-only `python3`, and `apparmor`; creates locked
   unprivileged user `hx`
   with no sudo/docker groups; creates `/home/hx/work` and
   `/home/hx/work/escape-ws`; writes `/etc/wsl.conf` with:
   ```ini
   [boot]
   systemd = true

   [automount]
   enabled = false

   [interop]
   enabled = false
   appendWindowsPath = false

   [user]
   default = hx
   ```
   installs the AppArmor profile allowing `/usr/bin/bwrap` to create its user
   namespace; installs root-owned `0755` `/usr/local/libexec/hx/hxd` (recording
   its SHA-256 in `/usr/local/libexec/hx/hxd.sha256`) and root-owned `0755`
   `/home/hx/work/hxd-escape-wsl`; removes hx from any privileged group.
3. Restarts only the dedicated distro.
4. **Finalize stage** (as root): requires systemd as PID 1; checks that no
   `/mnt/<drive>` mount or `WSLInterop` is present; checks cgroup v2 `memory`
   and `pids` controllers; verifies root ownership/modes and the recorded hash;
   enables linger for `hx`; waits for `/run/user/<uid>/bus`.

### Toolchains and home contents

The sandbox only binds `/usr`, `/etc`, `/opt` and the workspace. Install
compilers/toolchains **system-wide** (`/usr`, `/usr/local`, `/opt`).
Per-user toolchains in `~/.cargo`, `~/.nvm`, `~/.local`, etc. are not visible
inside the sandbox. Do not put dotfiles or profiles in `/home/hx`: the
provisioning script, the doctor probe and the escape suite require `/home/hx`
to contain only `work`.

## Verify

As `hx` (the default distro user):

```powershell
wsl.exe -d hx-sandbox --exec id -un
# -> hx

wsl.exe -d hx-sandbox -u hx --cd / --exec /usr/bin/env -i `
  PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin `
  HOME=/home/hx LANG=C.UTF-8 `
  /usr/local/libexec/hx/hxd doctor --root /home/hx/work/escape-ws
```

The doctor command is read-only and must print `ok` on every check (identity,
user manager bus, no Windows drives, interop off, no `/init`, root-owned `hxd`,
workspace under `/home/hx/work`, bwrap probe, scope exit code `42`).

From the repository root on Windows:

```powershell
uv run hx doctor --wsl --distro hx-sandbox --workspace /home/hx/work/escape-ws
```

## Use the backend

Single-session `hx run` only; the workspace is a Linux path under
`/home/hx/work/` (kept verbatim, never a Windows path):

```powershell
uv run hx run "Fix the failing test" `
  --backend wsl --workspace /home/hx/work/my-repo --verify "pytest -q"

# Optional:
#   --wsl-distro <name>   (default hx-sandbox, or HX_WSL_DISTRO)
#   --tui                 streaming terminal UI
#   --model/--strong-model/--no-telemetry etc. stay host-side
```

- `--shell` accepts `auto` or `bash` only; `cmd` and path values exit 2.
- `--allow-host` and `parallel`/`batch` with `--backend wsl` are rejected with
  exit 2 in v2.0 (no network/proxy inside the WSL sandbox; worktrees are
  host-git only).
- The model API key, broker token and host environment stay in Windows Python;
  telemetry and `.opencode/skills` use the `\\wsl.localhost\<distro>\...` view
  of the workspace (preflight checks it when those features are enabled).
- Model tool calls (`read`/`edit`/`search`/`repo_map` and `bash`) all run in
  Linux `hxd`; only `bash` is wrapped by `bwrap` + seccomp + the systemd scope.

## Escape suite (release blocker)

The WSL escape suite has no skip mode. Run it as `hx` inside the provisioned
distro, with an explicit Linux environment and canary value:

```powershell
wsl.exe -d hx-sandbox -u hx --cd / --exec /usr/bin/env -i `
  PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin `
  HOME=/home/hx LANG=C.UTF-8 `
  HXD_WSL_ESCAPE_ROOT=/home/hx/work/escape-ws `
  HXD_WSL_ESCAPE_CANARY=must-never-appear `
  /home/hx/work/hxd-escape-wsl --test-threads=1 --nocapture
```

`HXD_WSL_ESCAPE_CANARY` can be any non-empty throwaway string; the suite asserts
it never appears in the sandbox. Requirements inside the distro: user `hx`,
`python3`, `bwrap`, `systemd-run`, `setsid`, `timeout`, `getent`, the installed
`/usr/local/libexec/hx/hxd`, and `/home/hx/work/escape-ws` owned by `hx`.
Throwaway canaries/symlinks are created only under `/home/hx/work` (inside the
workspace or its scratch siblings) and removed by RAII cleanup.

If any test fails, treat it as a release blocker and fix the sandbox, not the
test. `provision.ps1` rebuilds the test binary from this repo; re-run it (or
rebuild and copy the binary) after sandbox changes.

## Failure triage

Run this table against
`hx doctor --wsl --distro hx-sandbox --workspace /home/hx/work/escape-ws`,
the in-distro `hxd doctor`, or an `escape_wsl` run.
Never make a check pass by weakening the sandbox, the probes or the escape
tests; fix the distro or the sandbox code. `hx doctor --wsl` prints
`[ok]`/`[FAIL] <check>: <detail>`; in-distro `hxd doctor` prints
`<check>: ok|MISS <detail>` and exits non-zero on any `MISS`.

| Symptom | Likely cause | Action |
| --- | --- | --- |
| `[FAIL] wsl.exe: wsl.exe not found; looked in: ...` | WSL is not installed, old, or only in an unexpected store path | Install/update WSL2 (`wsl.exe --update`) so `%SystemRoot%\System32\wsl.exe` (or the WSL store path) exists; re-run `hx doctor --wsl`. No distro is created by this. |
| `[FAIL] distro: 'hx-sandbox' is not a registered WSL distro` | Dedicated distro was never registered, was renamed, or registration failed | Register the approved Ubuntu 24.04 distro as WSL2 as described under Prerequisites; never point the backend at a dev or Docker Desktop distro. |
| `[FAIL] distro: ... is WSL version 1; WSL2 is required` | Existing dedicated distro is WSL1 | Convert only that distro (`wsl.exe --set-version hx-sandbox 2`), then re-run provisioning/finalize; no v1 fallback exists. |
| `[FAIL] hxd version: expected ... got ...` or `hxd exited (code ...)` | Installed binary is missing/stale, or `wsl.exe --exec` cannot reach `/usr/local/libexec/hx/hxd` | Rebuild and copy `hxd` using the rebuild section below so it matches the host `hx` version; confirm `/usr/local/libexec/hx/hxd version` prints the same `hxd <version>`. |
| `hxd doctor` MISS on `uid`, `user`, or `user manager` | Doctor was not run as `hx`, the uid is 0 or not `hx`, systemd is not PID 1, linger is off, or `/run/user/<uid>/bus` did not start | Use `-u hx` (default user from `wsl.conf`), confirm `[boot] systemd=true`, restart only the dedicated distro (`wsl.exe --terminate hx-sandbox`, then start it), and re-run `finalize` / check `loginctl enable-linger hx`. |
| `hxd doctor` MISS on `no windows drives`, `interop off`, or `no /init` | `/etc/wsl.conf` is not the managed file or the distro was not restarted after writing it | Restore the managed `/etc/wsl.conf` (`automount.enabled=false`, `interop.enabled=false`), terminate and start only the dedicated distro, and re-run the finalize stage. Never use `wsl --shutdown` here. |
| `hxd doctor` MISS on `hxd binary`, or `finalize` reports a hash/permission failure | Installed binary is not root-owned mode `0755`, the recorded SHA-256 is stale, or a parent directory is writable/symlinked | Reinstall via the rebuild section as root, refresh `/usr/local/libexec/hx/hxd.sha256` with the first 64 hex characters of `sha256sum`, and confirm `/usr`, `/usr/local`, `/usr/local/libexec`, `/usr/local/libexec/hx` are root-owned and not group/world writable. |
| `hxd doctor` MISS on `workspace` (or `bwrap probe` fails on `/home/hx` entries) | Workspace is not a canonical real directory strictly below `/home/hx/work`, the base is a symlink, or `/home/hx` contains entries other than `work` | Create a real directory under `/home/hx/work/` owned by `hx` and pass that absolute path with no `.`/`..`/trailing slash; move dotfiles and per-user toolchains out of `/home/hx` (install toolchains system-wide). |
| `[FAIL] in-distro preflight` with `bwrap`/`sandbox`/`bwrap probe` failures around `--disable-userns`, `/proc/1/comm`, `unshare -U`, or missing `HXD_PROBE_OK` | `bubblewrap`/runtime packages missing, AppArmor denies bwrap's user namespace, or bwrap/seccomp setup fails | Reinstall the runtime packages via provisioning, confirm `/etc/apparmor.d/bwrap` contains `userns,` and was loaded (`apparmor_parser -r /etc/apparmor.d/bwrap`), then restart the dedicated distro. Do not disable probes or drop `--seccomp`/namespace flags. |
| `[FAIL] in-distro preflight` around `systemd-run --scope`, `MemoryMax`, `TasksMax`, or exit code `42` propagation | User manager/lingering or cgroup v2 `memory`/`pids` controllers are unavailable in the distro | Verify `[boot] systemd=true`, a working user bus for `hx`, and `/sys/fs/cgroup/cgroup.controllers` containing `memory` and `pids`; restart only the dedicated distro and re-run finalize. There is no rlimit-only fallback. |
| `[FAIL] unc view: ...` | `\\wsl.localhost\<distro>\...` is unreachable or `.hx` / `.opencode\skills` is not readable/writable for `hx` | Keep the distro running, confirm the workspace path exists and is owned/writable by `hx`, and retry. If the session intentionally does not need telemetry or skills, pass `--no-telemetry` / `--no-skills` (the UNC check only runs for enabled host-side features). Do not enable Windows automount as a workaround. |
| `escape_wsl` refuses to start (missing `HXD_WSL_ESCAPE_*`, `python3`, not user `hx`, uid 0, wrong backend, workspace guard) | Invocation or environment differs from the release-blocker command | Run it exactly as shown under "Escape suite" as `-u hx`, with `/usr/bin/env -i` and both `HXD_WSL_ESCAPE_ROOT` and non-empty `HXD_WSL_ESCAPE_CANARY` after `env -i`. Install `python3` if the suite reports it missing. |
| One or more `escape_wsl` tests fail (filesystem, env, network, processes/limits, EOF, provisioning config) | A real sandbox/policy/config regression, or only one of the two binaries was refreshed | Treat as a release blocker. First rebuild and copy **both** `hxd` and `hxd-escape-wsl` (below), then re-run doctor + suite. Never edit, skip, weaken or `#[ignore]` the test; report the failing test plus `hxd doctor` output for security review. For tests 13–16 check scope/cgroup cleanup and `hxd` stdin-EOF handling; for test 17–18 re-run prepare + restart + finalize. |

## Rebuild and copy binaries without reprovisioning

Use this after sandbox/CLI changes when the distro itself is already
provisioned (no packages, users, `wsl.conf`, or AppArmor changes):

```powershell
# From the repo root. Builds the same two release artifacts as provision.ps1.
cargo build --manifest-path rust/hxd/Cargo.toml --release `
  --target x86_64-unknown-linux-musl --bin hxd
cargo test --manifest-path rust/hxd/Cargo.toml --release `
  --target x86_64-unknown-linux-musl --no-run `
  --features escape-suite-wsl --test escape_wsl --message-format=json-render-diagnostics

# The escape test binary is the newest executable matching
# rust\hxd\target\x86_64-unknown-linux-musl\release\deps\escape_wsl-*
# (not *.d or *.pdb); provision.ps1 -SkipBuild picks it the same way.
$escapeExe = Get-ChildItem rust\hxd\target\x86_64-unknown-linux-musl\release\deps\escape_wsl-* -File |
  Where-Object { $_.Name -notlike "*.d" -and $_.Name -notlike "*.pdb" } |
  Sort-Object LastWriteTimeUtc -Descending | Select-Object -First 1 -ExpandProperty FullName

wsl.exe -d hx-sandbox -u root --cd / --exec /bin/mkdir -p /tmp/hx-rebuild
Copy-Item rust\hxd\target\x86_64-unknown-linux-musl\release\hxd `
  \\wsl.localhost\hx-sandbox\tmp\hx-rebuild\hxd -Force
Copy-Item $escapeExe \\wsl.localhost\hx-sandbox\tmp\hx-rebuild\hxd-escape-wsl -Force

# Root-owned install + matching recorded hash; cleans the staging dir.
wsl.exe -d hx-sandbox -u root --cd / --exec /bin/bash -c 'install -m 0755 -o root -g root /tmp/hx-rebuild/hxd /usr/local/libexec/hx/hxd && sha256sum /usr/local/libexec/hx/hxd | cut -c1-64 > /usr/local/libexec/hx/hxd.sha256 && chown root:root /usr/local/libexec/hx/hxd.sha256 && chmod 0644 /usr/local/libexec/hx/hxd.sha256 && install -m 0755 -o root -g root /tmp/hx-rebuild/hxd-escape-wsl /home/hx/work/hxd-escape-wsl && rm -rf /tmp/hx-rebuild'
```

No provisioning or package install runs in this path. Re-run the `hxd doctor`
and `escape_wsl` commands from Verify/Usage above afterwards; a rebuild does
not replace those release checks.

## Linux sandbox security review checklist

Use this when a diff touches the Linux/WSL path (and include the checklist
outcome in the PR/summary):

- `rust/hxd/src/sandbox/linux_plan.rs`: architecture check rejects non-x86_64
  and x32 (`__X32_SYSCALL_BIT`) before the deny-list; any syscall added to or
  removed from `DENIED_EPERM` has a one-line reason and tests; `clone` still
  denies `CLONE_NEWUSER`; bwrap flags retain `--unshare-all`,
  `--die-with-parent`, `--new-session`, `--cap-drop ALL`, `--disable-userns`
  (when supported), `--seccomp`, `--clearenv`; the workspace is the only
  read-write bind; no `/run`, `/mnt`, `/sys`, `/root`, host home or 9p mount;
  scope args keep `MemoryMax`, `MemorySwapMax=0`, `TasksMax`,
  `KillMode=control-group`, `--collect`.
- `rust/hxd/src/sandbox/linux.rs`: workspace validation stays strictly below
  `/home/hx/work` with component/symlink checks and non-root enforcement;
  cwd is checked beneath the workspace; seccomp fd stays high/`CLOEXEC` until
  the child clears it in `pre_exec`; `launch_env` adds `XDG_RUNTIME_DIR` only
  for `systemd-run` (bwrap clears env before the command); process cleanup
  kills only the process group (`kill(-pgid)`, never a stale leader PID),
  skips PID kills after reaping a scope child, kills the scope on timeout and
  on shutdown/EOF, and `hxd` exits cleanly on stdin EOF.
- `rust/hxd/src/fsguard.rs` (Linux), `policy.rs`: `openat2` uses
  `RESOLVE_BENEATH | RESOLVE_NO_MAGICLINKS` from a root fd and verifies
  `/proc/self/fd/<fd>`; relative paths reject absolute/`..`/NUL; `write_atomic`
  uses a verified directory fd + `openat`/`renameat`, creates `0600` temps,
  preserves a regular target's `0777` mode, and strips setuid/setgid/sticky.
  Linux-only tests in `fsguard.rs`/`policy.rs` must run on Linux (distro or
  Linux CI), not just cross-check on Windows.
- `rust/hxd/src/env.rs`, `shell.rs`, `tools/bash.rs`, `rpc.rs`: Linux child env
  is exactly the 9-key allowlist (no proxy vars; `--proxy-url` rejected on
  Linux); shell is non-login `/bin/bash --noprofile --norc -c`; the active
  child registry kills commands on shutdown and stdin EOF.
- `rust/hxd/src/setup.rs`, `main.rs` (Linux): doctor is read-only; probes fail
  closed; no Linux `setup`/`grant`/`uninstall` path creates users or changes
  ACLs; `--backend sandbox` uses `BwrapSandbox::new` and never the identity
  backend. `BwrapSandbox::new` must fail closed on any validation error.
- `python/hx/wsl.py`, `hxd.py`, `config.py`, `cli.py`: distro/workspace
  validation before spawning; `wsl.exe --exec /usr/bin/env -i` fixed launch
  argv; reduced `hxd_env()` with no secrets/`WSLENV`; fail-closed preflight
  (including malformed `wsl --list` output); WSL restricted to single-session
  `hx run`; UNC view only for host-side telemetry/skills/broker operations.
- `rust/hxd/tests/escape_wsl.rs`, `rust/hxd/tests/escape.rs` and hard rules:
  escape tests are never weakened, skipped, deleted or `#[ignore]`d; every
  `unsafe` block has a `// SAFETY:` invariant; no `unwrap()`/`expect()` outside
  tests; `libc` remains target-gated with a one-line reason for any new
  dependency; secrets never appear in logs, fixtures or args.
- Summary discipline: state exactly what was and was not verified, including
  explicitly that both escape suites were **not** run when no provisioned
  distro is available.

## Offline checks (CI-friendly, no distro needed)

From the repository root (Windows host; `rustfmt`/`clippy`/`check` also work
for the Linux target without executing Linux-only tests):

```powershell
cargo fmt --manifest-path rust/hxd/Cargo.toml --check
cargo test --manifest-path rust/hxd/Cargo.toml
cargo test --manifest-path rust/hxd/Cargo.toml --lib sandbox::linux_plan   # pure seccomp/bwrap/scope tests run on the host too
cargo check --manifest-path rust/hxd/Cargo.toml --target x86_64-unknown-linux-musl --all-targets
cargo clippy --manifest-path rust/hxd/Cargo.toml --target x86_64-unknown-linux-musl --all-targets -- -D warnings
cargo check --manifest-path rust/hxd/Cargo.toml --target x86_64-unknown-linux-musl --tests --features escape-suite-wsl
cargo clippy --manifest-path rust/hxd/Cargo.toml --target x86_64-unknown-linux-musl --all-targets --features escape-suite-wsl -- -D warnings

uv run ruff format --check python
uv run ruff check python
uv run mypy python/hx python/evals
uv run pytest python -q
```

Windows cannot execute the `x86_64-unknown-linux-musl` test binaries. The
Linux-only unit tests (`fsguard`/`policy`/Linux `setup`) and both escape
suites still require the provisioned distro or a Linux x86_64 CI runner; the
cross-checks above only prove they compile and lint cleanly.

## Uninstall

```powershell
.\scripts\wsl\uninstall.ps1
```

The script lists the distro, requires you to type `hx-sandbox` exactly, and
then runs `wsl.exe --unregister hx-sandbox`. This permanently deletes the
distro's Linux filesystem (including workspaces under `/home/hx/work`); Windows
files outside the distro are untouched. If `provision.ps1` imported the distro,
the unused directory `%LOCALAPPDATA%\hx\wsl\hx-sandbox` is left in place and
reported for manual cleanup.

## Verification status

The scripts and the escape suite are provided for a human to run. In this
working copy the agent has **not** provisioned the distro or run either escape
suite; live verification is pending. See `docs/wsl2-backend.md` §11 for the
unverified items (real `wsl.exe --exec` stdio/encoding behaviour, bwrap version
and AppArmor interaction, systemd user scopes/cgroups, UNC reliability, live
broker/telemetry egress against the WSL workspace).
