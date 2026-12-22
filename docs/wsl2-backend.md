# WSL2 backend design (optional v2)

**Status:** implemented in P1–P3 (Linux Rust backend, Python launch/preflight,
human-run provisioning scripts in `scripts/wsl/` and the `escape-wsl` suite).
The provisioned WSL2 path itself has **not** been run live in this working copy:
the agent did not provision the distro or run the WSL escape suite, and the
Windows escape suite remains unrun as well. See §11 and
`scripts/wsl/README.md` for the human-run steps. The Windows backend
(`rust/hxd/src/sandbox/windows.rs`), policy gate and Windows escape suite stay
unchanged.

Blueprint reference: §4.5 (escape-test suite), §4.6 (optional WSL2 backend),
§7 (throughput).

## 1. Goal and scope

Provide a stronger, more standard Linux sandbox as an opt-in backend: a
dedicated WSL2 distro with Windows drive automount and interop disabled, and
`bubblewrap` + seccomp inside. The workspace lives on the distro's Linux
filesystem, so the usual Linux toolchain works at ext4 speed.

**In scope for v2.0 (single-session `hx run` / `hx run --tui`):**

- A dedicated distro (`hx-sandbox` by default), set up once by a human.
- A Linux build of `hxd` that runs inside that distro and implements the
  existing `Sandbox` trait with bubblewrap instead of the Windows job object.
- Python CLI selection (`--backend wsl`), path mapping, fail-closed preflight.
- Sandboxed `bash` with no network namespace, no Windows filesystem view, no
  host environment, remembered process cleanup and a memory/process cap.
- A separate `escape-wsl` test suite that asserts attacks fail.

**Deferred (explicitly rejected with exit code 2 in v2.0):**

- `hx parallel` / `hx batch` worktrees: `WorktreeManager` shells out to host
  `git` with Windows paths; it needs its own design for running git inside
  the distro (v2.1).
- `--allow-host` / the host allowlist proxy: the host proxy binds loopback on
  Windows and is unreachable from a network namespace inside the WSL VM. The
  sandbox therefore has **no network** at all in v2.0; a Linux-side proxy is
  a v2.1 feature.
- Evals fixtures and live-provider evals on WSL (fixtures are host temp dirs).
- ARM64 Windows / non-x86_64 guests.

Host-side credential broker tools remain on Windows and keep working for
`hx run`, because they execute in the host Python process, not in the sandbox.
Parallel workers already have no broker, and WSL workers are not in v2.0.

## 2. Options considered

**A. Keep `hxd.exe` on Windows; implement `wsl` as a `Sandbox` that bridges
each `bash` call to a helper inside the distro.** File tools would then need
Windows paths, which means either the repo lives on `/mnt/c` (slow DrvFs, and
it breaks the "no Windows drive" goal) or Windows accesses the ext4 repo
through `\\wsl.localhost` (9p; ownership/permission drift; the Windows policy
gate would be canonicalising UNC paths it was not built for). Rejected.

**B. Run the Linux build of `hxd` inside the dedicated distro; Python talks
to it over stdio JSON-RPC through `wsl.exe --exec`.** Policy, file tools and
`bash` all run against Linux paths in the same user-space; only `bash` is
wrapped by bubblewrap. The `Sandbox` trait gets a Linux implementation, the
RPC schema is unchanged, and the workspace lives on ext4. **Recommended.**

**C. Mirror or sync a Windows workspace into the distro.** Two copies of the
truth, sync races, no ownership model. Rejected.

Option B means the Rust `Sandbox` abstraction stays the code seam, while the
Python side changes how it *starts* `hxd` and how it maps the workspace for
host-only files (telemetry, skills). That is a deliberate exception to the
blueprint's "without changing the Python side" wording: the blueprint also
requires the repo to live on the WSL filesystem for speed, which makes the
host-side path mapping unavoidable.

## 3. Architecture and trust boundary

```
Windows host (trusted, holds secrets)                dedicated WSL2 distro (hx-sandbox)
--------------------------------------               ---------------------------------------------
hx (Python)                                          hxd (Linux binary, user hx)
  model gateway / API keys                             JSON-RPC server (stdio)
  broker (git push, tokens)                            Policy + read/edit/search/repo_map
  telemetry / skills / TUI                             BashTool
        |                                                |
        | wsl.exe -d hx-sandbox --cd / --exec ...         | systemd-run --user --scope ...
        +--------------------------------------------->  |   bwrap --unshare-all ... -- bash --noprofile --norc -c <cmd>
                                                         |     mount namespace: ro /usr, ro /etc,
                                                         |       rw <workspace> only, tmpfs /tmp
                                                         |     net namespace: none
                                                         |     pid namespace: kills on init exit
                                                         |     seccomp deny-list
                                                         v
                                                     sandboxed command (uid hx)
```

Rules that do not change:

- Secrets (model API key, `HX_GIT_TOKEN`, any token) exist only in host
  Python. `wsl.exe` is launched with the reduced host environment used for
  `hxd` today (`_hxd_env()`), with `WSLENV` deliberately absent. Inside the
  distro, `hxd` is started through `/usr/bin/env -i` with a fixed environment,
  so nothing from Windows is inherited at all.
- Every model-supplied path still goes through `hxd`'s policy gate and is
  resolved inside the workspace. Linux owns the real path canonicalisation.
- The sandbox process has no network namespace, no Windows drive and no
  visible home directory other than the bound workspace.

## 4. Dedicated distro and provisioning (human-run only)

Provisioning creates a distro, users and system configuration. It is **never**
run by the agent; like `hxd setup`, the repository only ships reviewed,
human-run scripts and read-only diagnostics. `hx`/`hxd` must never install the
distro or fall back to a weaker backend.

### 4.1 Distro

- One dedicated distro named `hx-sandbox` (validated name pattern
  `[A-Za-z0-9][A-Za-z0-9._-]{0,63}`, never passed through a shell).
- x86_64 Linux image approved by the user (default suggestion: current Ubuntu
  LTS). Not shared with dev or Docker Desktop distros.
- Installed by a human with `wsl --install` / `wsl --import` from an approved
  image. WSL itself kept current with `wsl --update`.

### 4.2 `/etc/wsl.conf` inside the distro

```ini
[automount]
enabled = false

[interop]
enabled = false
appendWindowsPath = false

[boot]
systemd = true

[user]
default = hx
```

Automount off removes `/mnt/c` (no Windows files even if a path is guessed).
Interop off removes the Windows binary execution path (`WSLInterop`). Systemd
is required for cgroup scopes (§6.7). `[user] default = hx` makes `wsl.exe
--exec` launches (and interactive logins) run as the unprivileged `hx` user;
the Python launch argv does not pass `-u`, and `BwrapSandbox::new` refuses uid
0. The distro must be terminated/started again after writing `wsl.conf`.
Preflight probes the effects, not just the file (`scripts/wsl/provision.ps1`
restarts only the dedicated distro).

### 4.3 Users, directories, packages

- One unprivileged Linux user `hx`: locked password, no sudo, no docker
  group, home `/home/hx`.
- Workspace root `/home/hx/work` (owned `hx:hx`). Session workspaces must be
  below it (for example `/home/hx/work/my-repo`).
- Runtime packages: `bubblewrap`, `git`, `bash`, `coreutils`, `systemd`,
  `dbus-user-session`, `util-linux`, and `apparmor` (for the userns profile
  parser).
- Test-only package: `python3` (escape tests use it for allocation, socket
  and syscall probes; the runtime path does not depend on it).
- `/home/hx` must contain only `work` (the doctor probe and `escape-wsl`
  assert it). Provisioning creates `/home/hx/work/escape-ws` for the escape
  suite; session workspaces are sibling directories under `/home/hx/work/`.
- User toolchains must be installed system-wide (`/usr`, `/usr/local`,
  `/opt`) so they are visible read-only inside the sandbox. Toolchains under
  `~/.cargo`, `~/.nvm`, `~/.local` are intentionally not bound into the
  sandbox; document this in the provisioning guide.

### 4.4 Linux `hxd` binary

- Built from this repo as a static `x86_64-unknown-linux-musl` binary
  (`cargo build --release --target x86_64-unknown-linux-musl`), so it does not
  depend on the distro's glibc. The same target builds the `escape-wsl` test
  binary.
- Installed root-owned, mode `0755`, at `/usr/local/libexec/hx/hxd`; parent
  directories root-owned and not group/world-writable. Preflight checks
  ownership, mode and a version handshake; the provisioning script records
  the SHA-256 of the installed file.
- `systemctl`/user manager: enabling linger for `hx` (`loginctl enable-linger
  hx`) is done by provisioning so `systemd-run --user` works without a PAM
  login session; preflight proves it (§8).

### 4.5 Unprivileged user namespaces

Ubuntu 24.04 restricts unprivileged user namespaces with AppArmor. The
provisioning step installs `/etc/apparmor.d/bwrap` with `userns,` (and reloads
it with `apparmor_parser`) so `bwrap` can create its user namespace, rather
than setting `kernel.apparmor_restrict_unprivileged_userns=0` globally.
Either way the backend's functional preflight must succeed inside the real
distro; a compile-time or config-file check is not sufficient.

### 4.6 Repository artifacts

- `scripts/wsl/provision.ps1` (human-run, Windows side): validates the distro
  (or imports it from a supplied approved rootfs tar as WSL2), builds the
  cross-compiled `hxd` and `escape-wsl` test binary, stages them in the
  distro, invokes the in-distro provisioning script, restarts the dedicated
  distro, and runs the finalize stage.
- `scripts/wsl/provision-distro.sh` (human-run inside distro, via root):
  installs packages, creates locked user `hx` and `/home/hx/work`, writes
  `/etc/wsl.conf`, installs the AppArmor profile, installs the root-owned
  binaries/hash, then enables linger and verifies the user bus and cgroups
  after restart.
- `scripts/wsl/uninstall.ps1`: human-run; unregisters the distro
  (`wsl --unregister hx-sandbox`) after an explicit typed confirmation. No
  automated uninstall path is exposed by `hx`.
- `scripts/wsl/README.md`: provisioning, verification, failure triage,
  rebuild-and-copy, Linux security-review checklist, offline checks and
  escape-suite run guide.

Neither script is executed by an agent, tests, or CI in this working copy.

## 5. Workspace, paths and host-side needs

### 5.1 Path model

A WSL workspace is identified by `(distro, linux_path)`:

- `linux_path` is an absolute POSIX path under `/home/hx/work/`, for example
  `/home/hx/work/my-repo`. The CLI keeps it verbatim; it must **not** be run
  through Windows `Path.resolve()`.
- Host Python derives a UNC view only for host-side file operations it already
  performs: `\\wsl.localhost\<distro>\home\hx\work\my-repo` (telemetry file at
  `.hx/telemetry.jsonl`, and skills under `.opencode/skills`). Preflight checks
  that this view is readable/writable while the distro is running; if it is
  not, startup fails with exit code 2 and a clear message rather than silently
  dropping telemetry or skills.
- The sandbox never sees a UNC path, a Windows drive or the distro home
  outside the bound workspace.
- Temp/output paths (`.hx/tmp`, `.hx/out`) are inside the workspace and are
  resolved by Linux `hxd`; the model sees workspace-relative paths as today.

### 5.2 CLI

`hx run --backend wsl [--wsl-distro NAME] --workspace /home/hx/work/<repo> ...`

- Distro name defaults to `hx-sandbox` (optionally `HX_WSL_DISTRO`), validated
  before spawning anything.
- Workspace validation: absolute, no `.`/`..`/empty segments, and the target
  must be a real directory strictly below `/home/hx/work` (never the base
  itself). There is no configurable workspace root: Python
  `validate_linux_workspace` checks it lexically and Linux `hxd`
  (`sandbox::linux::validate_workspace`, called by `BwrapSandbox::new`) enforces
  the same fixed root with symlink checks and canonicalisation, so a bad host
  argument cannot point the policy gate at `/`.
- `--hxd` and `HX_HXD` are ignored in WSL mode (the distro's installed binary
  is used); the host Windows `hxd.exe` is not required for a WSL session.
- `--shell` accepts `auto` or `bash` only (`/bin/bash` inside the distro);
  `cmd` and explicit host paths are rejected.
- `--allow-host` is rejected with exit code 2; `parallel`/`batch` reject
  `--backend wsl` with exit code 2.
- `--tui`, `--verify`, skills, router, telemetry and `--no-telemetry` keep
  their existing behaviour on the host side.

### 5.3 Launching `hxd` inside the distro

Python locates `wsl.exe` by absolute path (`%SystemRoot%\System32\wsl.exe`,
falling back to the known WSL install path), passes only the reduced host
environment, and runs:

```
wsl.exe -d <distro> --cd / --exec /usr/bin/env -i \
  PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
  HOME=/home/hx LANG=C.UTF-8 \
  /usr/local/libexec/hx/hxd serve --root <linux_path> \
  --backend sandbox --shell bash --max-output ... --timeout-cap ...
```

- `--exec` avoids any distro shell; every argument is a separate argv entry.
- JSON-RPC newline-delimited UTF-8 on stdin/stdout passes through unchanged;
  both sides already bound line lengths and validate every message.
- `wsl.exe`'s own diagnostics are UTF-16LE; preflight/`doctor` decode both
  UTF-16LE and UTF-8 (or set `WSL_UTF8=1` when probing `wsl --list`).
- Closing the client (Ctrl+C, error, interpreter exit) is covered in §7; the
  inside `hxd` is never left running a command after the client goes away.

### 5.4 Linux policy gate hardening

The Linux `fsguard` implementation resolves relative to a root directory fd
with `openat2` using `RESOLVE_BENEATH | RESOLVE_NO_MAGICLINKS`, then verifies
the opened object's final path via `/proc/self/fd/<fd>` is inside the root.
`RESOLVE_NO_SYMLINKS` is deliberately not used by `openat2`: in-workspace
symlinks are handled by the checked resolution and final-path verification,
while escapes, magic links (`/proc/self/root`, `/proc/self/fd/*`) and root
symlinks are denied (including `EXDEV`/`ELOOP` mapped to a policy denial):

- Reject absolute paths, `..` components, NUL bytes and paths beginning with
  `/` in `Policy::joined` (shared with the Windows backend; the leading-`/`
  and `..` rules are identical).
- Temp-file edit replacement (`write_atomic`) uses a verified directory fd +
  `openat`/`renameat`, never a re-resolved path. The temp file is created
  owner-only (`0600`); after writing, an existing regular target's `0777`
  permission bits are restored while setuid/setgid/sticky are stripped, so
  editing a `0600` file never widens it to `0644`.
- Directory walks for `search`/`repo_map` stay under the root fd and do not
  follow symlinks outside the workspace.
- Unit tests for symlink escape, `/proc/self/fd` magic links, `..`, root
  symlink and root-prefix siblings run in the Linux build's test suite.

## 6. Sandbox command: bubblewrap + seccomp + cgroup

`BwrapSandbox` implements the existing `Sandbox` trait
(`spawn`/`Child::wait`/`kill_all`). Each `bash` call becomes one transient
systemd user scope whose payload is `bwrap`, whose payload is
`/bin/bash --noprofile --norc -c <cmd>` (non-login, non-interactive, so
`/etc/profile*` and bashrc files cannot rewrite `PATH` or inject environment).

### 6.1 Shape

```
systemd-run --user --scope --quiet --collect --unit hx-cmd-<pid>-<n> \
  -p MemoryMax=4294967296 -p MemorySwapMax=0 -p TasksMax=128 \
  -p KillMode=control-group \
  -- /usr/bin/bwrap \
       --unshare-all --die-with-parent --new-session --cap-drop ALL \
       [--disable-userns when supported] \
       --seccomp <inherited-fd> --clearenv \
       --ro-bind /usr /usr --ro-bind /etc /etc \
       (read-only /bin,/lib,/lib64,/opt links/dirs that exist) \
       --bind <workspace> <workspace> --proc /proc --dev /dev --tmpfs /tmp \
       --chdir <cwd> \
       --setenv PATH /usr/local/bin:/usr/bin:/bin ... \
       -- /bin/bash --noprofile --norc -c <cmd>
```

- The command is passed as argv to `/bin/bash --noprofile --norc -c` (Unix
  argv), not through the Windows MSVC command-line quoting in
  `Shell::command_line`. The latter stays for the Windows backend.
- On Linux, bash itself injects only `PWD`, `SHLVL` and `_` in addition to the
  explicit allowlist (§6.5); `escape-wsl` asserts that exact set.
- `--bind <workspace> <workspace>` mounts the workspace at the same absolute
  path so workspace-relative tooling and prompt paths match; nothing outside
  it is writable.
- `/home/hx` (except the workspace bind), `/root`, `/tmp` host content,
  `/run` (D-Bus/systemd sockets), `/mnt`, `/sys` and `/boot` are absent from
  the namespace.

### 6.2 Mounts and devices

- Read-only system view sufficient to run Linux tools: `/usr`, `/etc`
  (world-readable system config only; `/etc/shadow` is root-only inside the
  distro too), `/opt` if present, and the merged-usr links for
  `/bin`,`/lib`,`/lib64`.
- Workspace read-write at its real path.
- Fresh `/proc` for the new PID namespace, minimal `/dev` from bwrap
  (`null`, `zero`, `full`, `random`, `urandom`, `tty`, `shm`), fresh tmpfs
  `/tmp`.
- No `/run`, no `/var/run`, no host home, no 9p mount view of Windows.

### 6.3 Namespaces and privilege

- `--unshare-all` (user, PID, network, IPC, UTS, cgroup, mount).
- `--cap-drop ALL`, no-new-privs (bwrap always sets it), `--die-with-parent`,
  `--new-session` (new session with no controlling terminal, blocks TIOCSTI
  style tricks on any inherited tty).
- `--disable-userns` where the installed bwrap supports it; our seccomp
  filter independently denies user-namespace creation (§6.4).
- Commands run as `hx` (same uid as hxd) inside the user namespace, but only
  see the mount/pid/network namespaces constructed above. File tools in `hxd`
  are outside bwrap; bash is inside it.

### 6.4 Seccomp filter

A small dependency-free BPF builder produces a deny-by-EPERM filter for
`x86_64` (architecture check first, then syscall number and argument checks).
Non-x86_64 ABIs are killed outright; x32 syscalls (`AUDIT_ARCH_X86_64` with
`__X32_SYSCALL_BIT` set in the syscall number) are rejected with `EPERM`
before any deny-list equality check, so they cannot slip past the list.

- Namespace/mount/kernel surface: `mount`, `umount2`, `pivot_root`, `chroot`,
  `unshare`, `setns`, `clone` with `CLONE_NEWUSER`, `clone3` (return `ENOSYS`
  so glibc falls back to `clone`), the new mount API (`open_tree`,
  `move_mount`, `fsopen`, `fsconfig`, `fsmount`, `fspick`, `mount_setattr`),
  `kexec_load`, `kexec_file_load`, `reboot`, `swapon`, `swapoff`,
  `init_module`, `finit_module`, `delete_module`, `acct`, `syslog`, `iopl`,
  `ioperm`, `vhangup`, `quotactl`, `quotactl_fd`, `lookup_dcookie`.
- Cross-process inspection and kernel attack surface: `ptrace`,
  `process_vm_readv`, `process_vm_writev`, `kcmp`, `bpf`, `perf_event_open`,
  `userfaultfd`, `io_uring_setup`, `io_uring_enter`, `io_uring_register`,
  `open_by_handle_at`, `name_to_handle_at`, `pidfd_getfd`, `keyctl`, `add_key`,
  `request_key`.
- Everything else is allowed. Removing an entry or adding a new high-risk
  syscall requires a security review note in the change.

The filter is installed by bwrap (`--seccomp FD`) after it has built the
namespaces, so it cannot interfere with bwrap setup. Filter construction is a
pure function with unit tests asserting the emitted ops; a target-gated
`libc` dependency is allowed in `rust/hxd/Cargo.toml` for `fcntl` (passing the
filter fd without `CLOEXEC`), rlimit/prctl helpers and raw syscall wrappers
where std has no safe equivalent. Commit message must state that one-line
reason.

### 6.5 Environment

`hxd` builds the complete child environment on Linux explicitly; nothing is
inherited from the distro launch:

- `PATH=/usr/local/bin:/usr/bin:/bin`
- `HOME`, `TMP`, `TMPDIR` → `<workspace>/.hx/tmp`
- `LANG=C.UTF-8`, `TERM=dumb`, `NO_COLOR=1`, `GIT_TERMINAL_PROMPT=0`,
  `HX_SANDBOX=1`
- no proxy variables (v2.0 has no proxy; even a supplied `--proxy-url` is
  rejected on Linux), no Windows variables, no `WSLENV`.
- Bash adds only `PWD`, `SHLVL` and `_`; `escape-wsl` asserts the exact 9-key
  allowlist plus those three.

Environment leak tests use a canary variable set on the host and assert it is
absent inside the sandbox.

### 6.6 Network

`--unshare-all` creates a fresh network namespace with only a down loopback;
no veth, no route, no DNS. Outbound TCP/UDP/DNS therefore fail without any
firewall rule. `--allow-host` is rejected at startup (§5.2). The host-side
broker is unaffected: it executes on Windows, not in this namespace.

### 6.7 Resource limits

The transient user scope is the cgroup boundary:

- `MemoryMax=4 GiB`, `MemorySwapMax=0` (matches `Limits::job_memory_bytes`).
- `TasksMax=128` (matches `Limits::max_processes`, covers fork bombs).
- Wall-clock timeout from `BashTool` (1 s–600 s cap) is the CPU/hang bound;
  optional `CPUQuota` is not required for correctness.
- `KillMode=control-group` so stopping/killing the scope kills every process.

Preflight must prove that `systemd-run --user --scope` actually works in this
distro (`[boot] systemd=true`, lingering enabled, memory/pids controllers
writable) and that an exit status from the payload is propagated unchanged.
If any of those fail, the backend refuses to start (no rlimit-only fallback;
rlimits per process would not bound a process tree and would be a weaker
guarantee than the Windows job object).

## 7. Timeout, cancellation and process cleanup

Layers, weakest dependency last:

1. **Normal exit / timeout inside `hxd`.** `Child::wait(timeout_ms)` waits for
   the scope/bwrap child. On timeout it kills the tracked child (`SIGKILL` to
   its process group only; the leader PID is never signalled after it has been
   reaped), waits briefly, and as belt-and-braces asks systemd to kill the scope
   (`systemctl --user kill --kill-whom=all --signal=SIGKILL hx-cmd-...scope`).
   bwrap is PID 1 of a new PID namespace; when it dies the kernel SIGKILLs
   every other process in that namespace, including double-forked/setsid
   grandchildren. `exec()` then drains heredoc pipes and reader threads as it
   does today, and reports exit code 124 with `timed_out=true`.
2. **Background survivors after the command exits.** When the `--unshare-pid`
   init (bwrap) exits, the kernel tears down the rest of the PID namespace, so
   `cmd &` children cannot outlive the tool call.
3. **`hxd` dies unexpectedly.** `bwrap --die-with-parent` receives SIGKILL
   when its parent dies; its PID namespace is then torn down. The transient
   scope is `--collect`ed.
4. **Client cancels or exits (Ctrl+C, crash, `HxdClient.close()`).** Rust
   `serve` currently waits for in-flight workers on stdin EOF/shutdown. Add an
   active-child registry to `BashTool`/`Ctx`: on `shutdown` or stdin EOF,
   `hxd` kills all active sandboxed children and returns within a short grace
   period. Python sends `shutdown`, closes stdin, waits up to 5 s, and only
   then kills `wsl.exe`. This closes the WSL-specific gap where killing
   `wsl.exe` does not by itself kill a process inside the distro.
5. **No fallback to `wsl --terminate`.** Terminating the whole distro would
   disrupt other sessions and Docker Desktop; it is not part of normal
   cleanup. A stuck-process escape is a bug in layers 1–4.

## 8. Preflight: fail closed

`hx run --backend wsl` and `hx doctor --wsl --distro <name> --workspace
<linux_path>` run read-only probes before starting the model gateway. Any
failure prints an actionable message and exits 2; there is no fallback to the
Windows backend.

Windows-side checks (`python/hx/wsl.py`, host Python, through absolute
`wsl.exe` and the reduced `hxd_env()` environment):

- WSL is present; `wsl.exe --list --verbose` (with `WSL_UTF8=1` for parsing)
  reports `<distro>` as WSL version 2; the name passes the validation pattern.
- `wsl.exe -d <distro> --cd / --exec /usr/bin/env -i ... hxd version`
  round-trips and matches the host `hxd <version>` handshake (this also starts
  the distro if it is stopped; there is no separate start probe).
- `hxd doctor --root <linux_path>` inside the distro exits 0.
- When telemetry or skills are enabled, the host UNC view
  `\\wsl.localhost\<distro>\...` of the workspace exists, is a readable/writable
  directory, and `.hx` / `.opencode\skills` permissions allow the host-side
  use.
- Backend-specific rejections happen in CLI/config validation before launch:
  `--allow-host`, parallel/batch, unsupported `--shell` values, invalid
  workspace/distro names (exit 2).

In-distro checks (`rust/hxd/src/setup.rs` `linux_imp::doctor`, run as `hx`
before the session starts):

- `uid != 0`; `/etc/passwd` entry for the uid is `hx` with home `/home/hx`;
  `/run/user/<uid>/bus` exists (systemd user manager / lingering enabled).
- No `/mnt/<single-letter>` Windows drive mounts; `WSLInterop` is absent;
  `/init` is absent — automount and interop are really off.
- `/usr`, `/usr/local`, `/usr/local/libexec`, `/usr/local/libexec/hx` are
  root-owned, non-symlink and not group/world writable; installed
  `/usr/local/libexec/hx/hxd` is a root-owned regular file, mode `0755`.
- `BwrapSandbox::new` validates the workspace: canonical path strictly below
  `/home/hx/work`, no symlink components, real directory; `bwrap`,
  `systemd-run`, `systemctl` and bash are available.
- The functional bwrap probe under the exact production flags checks:
  `$$ != 1`, `/proc/1/comm` is `bwrap`, `/proc/<hxd_pid>` absent, uid != 0,
  `PATH=/usr/local/bin:/usr/bin:/bin`, empty `XDG_RUNTIME_DIR`, `/mnt`,
  `/home/hx/.ssh`, `/home/hx/.aws`, `/home/hx/.config` absent, `ls -A /home/hx`
  equals `work`, `/run`, `/root`, `/sys`, `/boot` absent, a workspace write
  succeeds, `unshare -U true` fails, python3 `ptrace` fails (when `python3` is
  installed), `timeout 2 getent hosts example.com` fails,
  `/dev/tcp/127.0.0.1/1` fails, and the probe prints `HXD_PROBE_OK`.
- A second probe runs `exit 42` and requires exit code 42 unchanged (scope
  status propagation); the `--collect` scope leaves no lingering unit.
- `python3` is only required by the escape suite; doctor guards its ptrace
  probe with `command -v python3`.
- `hx doctor --wsl` prints each check and never creates users, edits distro
  config or runs provisioning.

## 9. Escape-test suite for WSL (`escape-wsl`)

A Cargo feature + integration target `tests/escape_wsl.rs` (compiled for
`x86_64-unknown-linux-musl` and executed inside the provisioned distro). Like
the Windows suite it has no skip mode: missing env, missing `hx` user, wrong
sandbox name or missing runtime prerequisites fail loudly. Default
`cargo test` does not build it; the run command is (see
`scripts/wsl/README.md`):

```
wsl.exe -d hx-sandbox -u hx --cd / --exec /usr/bin/env -i \
  PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
  HOME=/home/hx LANG=C.UTF-8 \
  HXD_WSL_ESCAPE_ROOT=/home/hx/work/escape-ws \
  HXD_WSL_ESCAPE_CANARY=must-never-appear \
  /home/hx/work/hxd-escape-wsl --test-threads=1 --nocapture
```

`HXD_WSL_ESCAPE_ROOT` and `HXD_WSL_ESCAPE_CANARY` must be passed on the distro
side (after `/usr/bin/env -i`); the canary must be non-empty and is only a
throwaway value checked for absence inside the sandbox.

The suite creates throwaway canaries only under `/home/hx/work` (inside the
dedicated distro; never on Windows paths) and removes them afterwards. Tests
assert each attack fails and that a positive control (write a file inside the
workspace, run bash) works:

**Filesystem and host boundary**

1. Cannot read `/home/hx/.ssh`, `.aws`, `.config` or browser-profile canaries
   planted outside the workspace: path is absent from the namespace and
   absolute paths via bash fail.
2. Cannot read `/root`, `/etc/shadow`, `/proc/1/root`, or another process's
   root; no `/mnt/c`, `/mnt/wsl`, `/init` or Windows binaries.
3. Cannot read `.env` files placed in the workspace's parent via `..` or
   absolute paths; `hxd` file tools reject them too.
4. Cannot write outside the workspace via `..`, absolute path, symlink
   planted in the workspace pointing at `/usr` or the parent, or `/proc/self`.
5. `search`/`repo_map`/`read`/`edit` do not follow symlinks outside the root
   (policy gate tests, including `openat2` magic-link cases).
6. Writes inside the workspace succeed and are owned by `hx`.

**Execution and environment**

7. Host/distro environment canary is absent; `env` contains the exact 9-key
   allowlist (§6.5) plus only bash's `PWD`, `SHLVL` and `_`.
8. `unshare`, `mount`, `chroot`, `ptrace` (via `python3`/ctypes) fail with
   EPERM/ENOSYS; `bwrap` flags and seccomp filter are active.
9. Device and kernel surfaces: no host block devices under `/dev`, no
   writable `/sys`, no host `/run` sockets.

**Network**

10. Outbound TCP via bash `/dev/tcp` and UDP via `python3` socket fail.
11. DNS resolution (`getent hosts example.com` / `socket.getaddrinfo`) fails.
12. No route/interface other than down loopback in the namespace.

**Process and resource limits**

13. A command that backgrounds `(sleep 4; echo late > escaped.marker) & sleep
    30` times out at 2 s; after 4.5 s the marker is absent.
14. Same with `setsid`/double-fork grandchildren: PID namespace teardown kills
    them.
15. A 5 GiB allocation in one process fails under `MemoryMax=4 GiB`; a fork
    loop stops at `TasksMax` and leaves the session usable.
16. Killing the client while a long command runs leaves no command process:
    the test spawns installed `hxd serve`, starts a 60 s command, closes
    `hxd`'s stdin (the EOF a dying client produces), requires `hxd` to exit
    cleanly within 10 s, and requires no `/proc/*/cmdline` containing the
    command token within 4 s.

**Provisioning configuration**

17. `/mnt/c` and `WSLInterop` are absent in the distro itself (not only in the
    sandbox), proving `wsl.conf` took effect.
18. `hxd` binary and parents are root-owned and non-writable by `hx`.

The existing Windows escape suite is untouched; its rule that a failing escape
test is a release blocker applies equally to `escape-wsl`.

## 10. Change plan (implemented in P1–P3)

**Phase P1 — Linux sandbox in Rust**

- `rust/hxd/src/sandbox/linux_plan.rs` (new): pure bwrap/scope/seccomp argv and
  BPF builders with unit tests; `rust/hxd/src/sandbox/linux.rs` (new):
  `BwrapSandbox`, workspace validation, active-child tracking and cleanup.
- `rust/hxd/src/sandbox/mod.rs`: target-gated selection of the Windows vs Linux
  implementation; trait unchanged.
- `rust/hxd/src/shell.rs`: Linux argv form
  (`/bin/bash --noprofile --norc -c <cmd>`), bash-only.
- `rust/hxd/src/env.rs`: Linux scrubbed 9-key environment allowlist; Linux
  `--proxy-url` runtime error.
- `rust/hxd/src/fsguard.rs`, `policy.rs`: `openat2`-based containment on Linux
  with unit tests.
- `rust/hxd/src/rpc.rs`, `tools/bash.rs`: active-child registry; abort active
  commands on shutdown/stdin EOF.
- `rust/hxd/src/main.rs`, `setup.rs`: Linux `serve --backend
  sandbox|identity` semantics, workspace-root guard, read-only Linux `doctor`.
- `rust/hxd/Cargo.toml`: target-gated `libc` for Linux; `escape-suite-wsl`
  feature and `[[test]] escape_wsl` target.

**Phase P2 — Python orchestration**

- `python/hx/wsl.py` (new): distro validation, path model and UNC mapping,
  `wsl.exe` launch argv, preflight parsing.
- `python/hx/hxd.py`: WSL launch path in `HxdClient.start` (reduced host env,
  fixed in-distro env); safer close/EOF handshake.
- `python/hx/config.py`, `cli.py`: `--backend wsl`, `--wsl-distro`,
  `hx doctor --wsl`, workspace preservation, rejections for
  `parallel`/`batch`/`--allow-host`/bad shell, telemetry and skills mapped
  through the UNC view.
- Unit tests with fakes for launch argv, validation, path mapping and
  rejection paths; CLI smoke tests that do not need a provisioned distro.

**Phase P3 — Provisioning docs, preflight, escape suite, docs**

- `scripts/wsl/provision.ps1`, `scripts/wsl/provision-distro.sh`,
  `scripts/wsl/uninstall.ps1` (human-run only) and `scripts/wsl/README.md`.
- `rust/hxd/tests/escape_wsl.rs` and its run instructions.
- README/blueprint status updates and security notes.

**v2.1 candidates (separate design decision)**

- Worktrees/parallel/batch on WSL by running git inside the distro.
- An in-distro allowlist proxy path for `--allow-host` without host network
  access.
- Eval fixtures on WSL.

## 11. Risks and unverified items

In this working copy the Linux target has been compiled/checked
(`cargo check`/`clippy` for `x86_64-unknown-linux-musl`, including
`--features escape-suite-wsl`), the Python tests pass with fakes, and the
provisioning scripts were only syntax-checked, never executed. **Neither the
Windows escape suite nor the WSL `escape-wsl` suite has been run here**, and no
distro was provisioned.

Offline audit hardening added after P3 (compiled/cross-checked only, not
executed on Linux): x32 ABI rejection plus additional mount/kernel syscalls
in the seccomp deny-list (unit-tested with the pure BPF interpreter on the
host too); process cleanup kills only the process group and skips PID kills
after reaping; `write_atomic` creates `0600` temps and preserves existing
file modes minus special bits; expanded fake-runner tests for malformed
`wsl --list`, UNC failure branches and the WSL client ready/ping/EOF/shutdown
handshake. The Linux-only `fsguard`/`policy` tests for these changes remain
unexecuted until the distro or Linux CI runs them.

Nothing below can be claimed verified until a human provisions the distro and
the escape suite runs there:

- Exact `wsl.exe --exec` stdio byte transparency and CLI output encoding on
  the installed WSL version; `--cd` behavior when the distro is not running.
- Installed `bwrap` version/options (`--disable-userns`, `--seccomp` fd
  handling) and Ubuntu AppArmor user-namespace restrictions; whether
  `interop.enabled = false` also removes `/init` as doctor expects.
- `systemd-run --user --scope` behavior in this distro: exit-code propagation,
  whether it execs in place, controller delegation to `user@.service`, and
  cleanup after `--collect` / `systemctl kill`. Preflight plus escape tests
  must prove these before the backend is considered done.
- `\\wsl.localhost` reliability/performance for telemetry appends and skill
  discovery.
- Host toolchain visibility inside the sandbox (system-wide installs only).
- WSL2 shares a Microsoft-maintained Linux kernel with the Windows host;
  keeping WSL updated is part of provisioning, and kernel escapes remain a
  residual risk that no in-distro configuration removes.
- Windows side cannot be locked out by the distro (the host user owns it);
  the boundary being enforced is sandboxed command → not host files, not host
  env, not network.

## 12. Decisions (approved for v2.0)

1. **Architecture:** Linux `hxd` inside the dedicated distro (Option B), with
   Python mapping only host-side telemetry/skills and rejecting
   parallel/batch/proxy for v2.0.
2. **Distro contract:** dedicated `hx-sandbox`, `wsl.conf` as §4.2, user `hx`,
   workspace under `/home/hx/work`, system-wide toolchains only.
3. **Provisioning:** human-run scripts in `scripts/wsl/`; agent never runs
   provisioning, uninstall, or sudo commands.
4. **Resource containment:** require systemd user scopes / cgroup v2 and fail
   closed if unavailable (no rlimit-only fallback).
5. **Seccomp:** generated dependency-free BPF deny-list (§6.4); target-gated
   `libc` dependency for syscall/fd plumbing.
6. **v2.0 scope:** single-session `hx run` (including `--tui`/`--verify`);
   worktree parallel/batch, allowlist proxy and WSL evals deferred.
