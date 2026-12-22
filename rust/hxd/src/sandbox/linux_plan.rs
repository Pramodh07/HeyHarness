//! Pure planning for the Linux bubblewrap backend: seccomp BPF filter
//! construction, bwrap argv and systemd-run scope argv. No OS calls live here,
//! so the emitted program is unit-tested on every host; `sandbox/linux.rs`
//! performs the syscalls and process management.

use crate::error::{Error, Result};

pub const BWRAP: &str = "/usr/bin/bwrap";
pub const SYSTEMD_RUN: &str = "/usr/bin/systemd-run";
pub const SYSTEMCTL: &str = "/usr/bin/systemctl";

/// Fds at or above this number are used for the inherited seccomp filter, so
/// `Command`'s own stdio pipes cannot be handed the same descriptor.
pub const SECCOMP_FD_MIN: i32 = 9;

// --- seccomp BPF -----------------------------------------------------------

/// x86_64 Linux syscall numbers denied with `EPERM` (design §6.4).
const DENIED_EPERM: &[u32] = &[
    // Namespace / mount / kernel surface.
    165, // mount
    166, // umount2
    155, // pivot_root
    161, // chroot
    272, // unshare
    308, // setns
    246, // kexec_load
    320, // kexec_file_load
    169, // reboot
    167, // swapon
    168, // swapoff
    175, // init_module
    313, // finit_module
    176, // delete_module
    163, // acct
    103, // syslog
    172, // iopl
    173, // ioperm
    153, // vhangup
    179, // quotactl
    443, // quotactl_fd
    212, // lookup_dcookie
    // New mount API: all mount manipulation goes through the legacy syscalls
    // above, so deny these too (defense in depth if capabilities regress).
    428, // open_tree
    429, // move_mount
    430, // fsopen
    431, // fsconfig
    432, // fsmount
    433, // fspick
    442, // mount_setattr
    // Cross-process inspection and kernel attack surface.
    101, // ptrace
    310, // process_vm_readv
    311, // process_vm_writev
    312, // kcmp
    321, // bpf
    298, // perf_event_open
    323, // userfaultfd
    425, // io_uring_setup
    426, // io_uring_enter
    427, // io_uring_register
    304, // open_by_handle_at
    303, // name_to_handle_at
    438, // pidfd_getfd
    250, // keyctl
    248, // add_key
    249, // request_key
];

const SYS_CLONE: u32 = 56;
const SYS_CLONE3: u32 = 435;
const CLONE_NEWUSER: u32 = 0x1000_0000;
/// x32 syscalls use the same `AUDIT_ARCH_X86_64` value as x86_64 and set this
/// bit in `seccomp_data.nr` (Linux `__X32_SYSCALL_BIT`). Without checking it,
/// an x32 syscall number would miss every equality check in a deny-list.
const X32_SYSCALL_BIT: u32 = 0x4000_0000;

const AUDIT_ARCH_X86_64: u32 = 0xC000_003E;
const SECCOMP_DATA_NR_OFFSET: u32 = 0;
const SECCOMP_DATA_ARCH_OFFSET: u32 = 4;
const SECCOMP_DATA_ARGS0_LOW_OFFSET: u32 = 16;

const BPF_LD_W_ABS: u16 = 0x20;
const BPF_JMP_JEQ_K: u16 = 0x15;
const BPF_JMP_JSET_K: u16 = 0x45;
const BPF_RET_K: u16 = 0x06;

const RET_KILL_PROCESS: u32 = 0x8000_0000;
const RET_ALLOW: u32 = 0x7FFF_0000;
const RET_ERRNO_EPERM: u32 = 0x0005_0001;
const RET_ERRNO_ENOSYS: u32 = 0x0005_0026;

/// One `struct sock_filter` instruction.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct Insn {
    code: u16,
    jt: u8,
    jf: u8,
    k: u32,
}

impl Insn {
    fn stmt(code: u16, k: u32) -> Self {
        Self {
            code,
            jt: 0,
            jf: 0,
            k,
        }
    }

    fn jump(code: u16, k: u32, jt: u8, jf: u8) -> Self {
        Self { code, jt, jf, k }
    }

    fn encode(self, out: &mut Vec<u8>) {
        out.extend_from_slice(&self.code.to_le_bytes());
        out.push(self.jt);
        out.push(self.jf);
        out.extend_from_slice(&self.k.to_le_bytes());
    }
}

fn filter_insns() -> Vec<Insn> {
    // Reject non-x86_64 ABIs outright, then reject the x32 ABI (same audit
    // arch, syscall number with X32_SYSCALL_BIT set). This must happen before
    // any equality check against a deny-list entry.
    let mut p = vec![
        Insn::stmt(BPF_LD_W_ABS, SECCOMP_DATA_ARCH_OFFSET),
        Insn::jump(BPF_JMP_JEQ_K, AUDIT_ARCH_X86_64, 1, 0),
        Insn::stmt(BPF_RET_K, RET_KILL_PROCESS),
        Insn::stmt(BPF_LD_W_ABS, SECCOMP_DATA_NR_OFFSET),
        Insn::jump(BPF_JMP_JSET_K, X32_SYSCALL_BIT, 0, 1),
        Insn::stmt(BPF_RET_K, RET_ERRNO_EPERM),
    ];
    for &nr in DENIED_EPERM {
        p.push(Insn::jump(BPF_JMP_JEQ_K, nr, 0, 1));
        p.push(Insn::stmt(BPF_RET_K, RET_ERRNO_EPERM));
    }
    // clone3 returns ENOSYS so libc falls back to clone, which we can inspect.
    p.push(Insn::jump(BPF_JMP_JEQ_K, SYS_CLONE3, 0, 1));
    p.push(Insn::stmt(BPF_RET_K, RET_ERRNO_ENOSYS));
    // clone is allowed except when it would create a user namespace.
    p.push(Insn::jump(BPF_JMP_JEQ_K, SYS_CLONE, 0, 3));
    p.push(Insn::stmt(BPF_LD_W_ABS, SECCOMP_DATA_ARGS0_LOW_OFFSET));
    p.push(Insn::jump(BPF_JMP_JSET_K, CLONE_NEWUSER, 0, 1));
    p.push(Insn::stmt(BPF_RET_K, RET_ERRNO_EPERM));
    p.push(Insn::stmt(BPF_RET_K, RET_ALLOW));
    p
}

/// Encode the deny-list filter as the little-endian `struct sock_filter`
/// byte stream bubblewrap reads from `--seccomp FD`.
pub fn seccomp_filter() -> Vec<u8> {
    let insns = filter_insns();
    let mut out = Vec::with_capacity(insns.len() * 8);
    for insn in insns {
        insn.encode(&mut out);
    }
    out
}

// --- bubblewrap argv -------------------------------------------------------

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum SystemMount {
    /// Recreate a merged-usr symlink such as `/bin -> usr/bin`.
    Symlink { target: String, path: String },
    /// Bind an existing read-only system directory at the same path.
    RoBind { path: String },
}

pub struct BwrapPlan<'a> {
    pub workspace: &'a str,
    pub cwd: &'a str,
    pub env: &'a [(String, String)],
    pub program: &'a str,
    pub args: &'a [String],
    pub seccomp_fd: i32,
    pub disable_userns: bool,
    pub system_mounts: &'a [SystemMount],
}

/// True when `candidate` is `base` or lexically beneath it. Both must be
/// canonical absolute POSIX paths: no empty, `.` or `..` components.
pub fn path_beneath(base: &str, candidate: &str) -> bool {
    fn canonical_abs(p: &str) -> bool {
        p.starts_with('/')
            && !p.contains("//")
            && p.split('/')
                .skip(1)
                .all(|c| !c.is_empty() && c != "." && c != "..")
    }
    if !canonical_abs(base) || !canonical_abs(candidate) {
        return false;
    }
    if candidate == base {
        return true;
    }
    match candidate.strip_prefix(base) {
        Some(rest) => rest.starts_with('/'),
        None => false,
    }
}

pub fn bwrap_args(plan: &BwrapPlan<'_>) -> Result<Vec<String>> {
    if plan.workspace == "/"
        || !plan.workspace.starts_with('/')
        || plan.workspace.contains("//")
        || plan.workspace.ends_with('/')
    {
        return Err(Error::denied(format!(
            "sandbox workspace must be a canonical absolute path: {}",
            plan.workspace
        )));
    }
    if !path_beneath(plan.workspace, plan.cwd) {
        return Err(Error::denied(format!(
            "working directory {} is outside the workspace {}",
            plan.cwd, plan.workspace
        )));
    }
    // --unshare-all: user, mount, PID, network, IPC, UTS and cgroup namespaces.
    let mut a: Vec<String> = vec![
        BWRAP.to_string(),
        "--unshare-all".into(),
        "--die-with-parent".into(),
        "--new-session".into(),
        "--cap-drop".into(),
        "ALL".into(),
    ];
    if plan.disable_userns {
        a.push("--disable-userns".into());
    }
    a.push("--seccomp".into());
    a.push(plan.seccomp_fd.to_string());
    a.push("--clearenv".into());

    // Read-only host system view. Nothing from the host home, /run, /mnt or
    // /sys is mounted, and /tmp is a fresh tmpfs.
    for path in ["/usr", "/etc"] {
        a.push("--ro-bind".into());
        a.push(path.into());
        a.push(path.into());
    }
    for m in plan.system_mounts {
        match m {
            SystemMount::Symlink { target, path } => {
                a.push("--symlink".into());
                a.push(target.clone());
                a.push(path.clone());
            }
            SystemMount::RoBind { path } => {
                a.push("--ro-bind".into());
                a.push(path.clone());
                a.push(path.clone());
            }
        }
    }
    a.push("--bind".into());
    a.push(plan.workspace.into());
    a.push(plan.workspace.into());
    a.push("--proc".into());
    a.push("/proc".into());
    a.push("--dev".into());
    a.push("/dev".into());
    a.push("--tmpfs".into());
    a.push("/tmp".into());
    a.push("--chdir".into());
    a.push(plan.cwd.into());
    for (k, v) in plan.env {
        a.push("--setenv".into());
        a.push(k.clone());
        a.push(v.clone());
    }
    a.push("--".into());
    a.push(plan.program.into());
    for arg in plan.args {
        a.push(arg.clone());
    }
    Ok(a)
}

// --- systemd-run scope argv ------------------------------------------------

pub fn scope_unit_name(pid: u32, seq: u64) -> String {
    format!("hx-cmd-{pid}-{seq}")
}

pub struct ScopePlan<'a> {
    /// Unit base name without the `.scope` suffix.
    pub unit: &'a str,
    pub memory_max_bytes: u64,
    pub tasks_max: u32,
    pub payload: &'a [String],
}

pub fn scope_args(plan: &ScopePlan<'_>) -> Vec<String> {
    let mut a: Vec<String> = vec![
        SYSTEMD_RUN.to_string(),
        "--user".into(),
        "--scope".into(),
        "--quiet".into(),
        "--collect".into(),
        format!("--unit={}", plan.unit),
        "-p".into(),
        format!("MemoryMax={}", plan.memory_max_bytes),
        "-p".into(),
        "MemorySwapMax=0".into(),
        "-p".into(),
        format!("TasksMax={}", plan.tasks_max),
        "-p".into(),
        "KillMode=control-group".into(),
        "--".into(),
    ];
    a.extend(plan.payload.iter().cloned());
    a
}

pub fn systemctl_kill_args(unit_scope: &str) -> Vec<String> {
    vec![
        "kill".into(),
        "--kill-whom=all".into(),
        "--signal=SIGKILL".into(),
        unit_scope.into(),
    ]
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn path_beneath_respects_component_boundaries() {
        assert!(path_beneath("/home/hx/work/repo", "/home/hx/work/repo"));
        assert!(path_beneath("/home/hx/work/repo", "/home/hx/work/repo/sub"));
        assert!(!path_beneath(
            "/home/hx/work/repo",
            "/home/hx/work/repo-evil"
        ));
        assert!(!path_beneath("/home/hx/work/repo", "/home/hx/work"));
        assert!(!path_beneath("/", "/anything"));
        assert!(!path_beneath("/home/hx/work", "relative"));
        assert!(!path_beneath(
            "/home/hx/work/repo",
            "/home/hx/work/repo/../outside"
        ));
        assert!(!path_beneath(
            "/home/hx/work/repo",
            "/home/hx/work/repo/./sub"
        ));
        assert!(!path_beneath(
            "/home/hx/work/repo",
            "/home/hx/work/repo//sub"
        ));
        assert!(!path_beneath("/home/hx/work/repo", "/home/hx/work/repo/"));
    }

    /// Tiny classic-BPF interpreter covering only the opcodes we emit.
    fn run_filter(bytes: &[u8], arch: u32, nr: u32, args: &[u64; 6]) -> u32 {
        assert_eq!(bytes.len() % 8, 0, "filter must be whole instructions");
        let insns: Vec<(u16, u8, u8, u32)> = bytes
            .chunks_exact(8)
            .map(|c| {
                (
                    u16::from_le_bytes([c[0], c[1]]),
                    c[2],
                    c[3],
                    u32::from_le_bytes([c[4], c[5], c[6], c[7]]),
                )
            })
            .collect();
        let mut a: u32 = 0;
        let mut pc: usize = 0;
        loop {
            let (code, jt, jf, k) = insns[pc];
            match code {
                BPF_LD_W_ABS => {
                    a = match k {
                        SECCOMP_DATA_NR_OFFSET => nr,
                        SECCOMP_DATA_ARCH_OFFSET => arch,
                        SECCOMP_DATA_ARGS0_LOW_OFFSET => args[0] as u32,
                        20 => (args[0] >> 32) as u32,
                        other => panic!("unexpected load offset {other}"),
                    };
                    pc += 1;
                }
                BPF_JMP_JEQ_K => {
                    pc += 1 + if a == k { jt as usize } else { jf as usize };
                }
                BPF_JMP_JSET_K => {
                    pc += 1 + if (a & k) != 0 {
                        jt as usize
                    } else {
                        jf as usize
                    };
                }
                BPF_RET_K => return k,
                other => panic!("unexpected opcode {other:#x}"),
            }
        }
    }

    fn decide(nr: u32, args: &[u64; 6]) -> u32 {
        run_filter(&seccomp_filter(), AUDIT_ARCH_X86_64, nr, args)
    }

    #[test]
    fn seccomp_filter_is_multiple_of_eight_bytes() {
        let f = seccomp_filter();
        assert!(!f.is_empty());
        assert_eq!(f.len() % 8, 0);
    }

    #[test]
    fn seccomp_allows_normal_syscalls_and_rejects_other_architectures() {
        let zero = [0u64; 6];
        for nr in [0, 1, 39, 59, 231, 257] {
            assert_eq!(decide(nr, &zero), RET_ALLOW, "syscall {nr}");
        }
        let filtered = seccomp_filter();
        assert_eq!(
            run_filter(&filtered, 0x4000_0003, 39, &zero),
            RET_KILL_PROCESS
        );
        assert_eq!(
            run_filter(&filtered, 0xC000_00B7, 39, &zero),
            RET_KILL_PROCESS
        );
    }

    #[test]
    fn seccomp_denies_every_listed_syscall_with_eperm() {
        let zero = [0u64; 6];
        for &nr in DENIED_EPERM {
            assert_eq!(decide(nr, &zero), RET_ERRNO_EPERM, "syscall {nr}");
        }
    }

    #[test]
    fn seccomp_rejects_x32_abi_syscalls_without_bypassing_the_denylist() {
        // x32 syscalls share AUDIT_ARCH_X86_64 and set __X32_SYSCALL_BIT in
        // the syscall number, so a deny-list that only compares raw numbers
        // would let x32 mount/ptrace/etc. through on kernels with x32 enabled.
        let zero = [0u64; 6];
        for nr in [165, 39, 1, 0] {
            assert_eq!(
                decide(0x4000_0000 | nr, &zero),
                RET_ERRNO_EPERM,
                "x32 syscall {nr} must not be allowed"
            );
        }
        // Plain x86_64 syscalls outside the deny-list still pass.
        assert_eq!(decide(39, &zero), RET_ALLOW);
    }

    #[test]
    fn seccomp_denies_user_namespace_clone_and_neuters_clone3() {
        let zero = [0u64; 6];
        assert_eq!(decide(SYS_CLONE, &zero), RET_ALLOW);
        assert_eq!(
            decide(SYS_CLONE, &[0x0000_0000_0000_0011, 0, 0, 0, 0, 0]),
            RET_ALLOW
        );
        assert_eq!(
            decide(SYS_CLONE, &[CLONE_NEWUSER as u64, 0, 0, 0, 0, 0]),
            RET_ERRNO_EPERM
        );
        assert_eq!(
            decide(SYS_CLONE, &[(CLONE_NEWUSER | 0x10) as u64, 0, 0, 0, 0, 0]),
            RET_ERRNO_EPERM
        );
        assert_eq!(decide(SYS_CLONE3, &zero), RET_ERRNO_ENOSYS);
    }

    fn sample_bwrap_args() -> Vec<String> {
        let env = vec![
            ("HOME".to_string(), "/home/hx/work/repo/.hx/tmp".to_string()),
            (
                "PATH".to_string(),
                "/usr/local/bin:/usr/bin:/bin".to_string(),
            ),
        ];
        let args = vec!["-lc".to_string(), "echo hi".to_string()];
        let system_mounts = vec![
            SystemMount::Symlink {
                target: "usr/bin".into(),
                path: "/bin".into(),
            },
            SystemMount::RoBind {
                path: "/opt".into(),
            },
        ];
        let plan = BwrapPlan {
            workspace: "/home/hx/work/repo",
            cwd: "/home/hx/work/repo/sub",
            env: &env,
            program: "/bin/bash",
            args: &args,
            seccomp_fd: 9,
            disable_userns: true,
            system_mounts: &system_mounts,
        };
        bwrap_args(&plan).unwrap()
    }

    #[test]
    fn bwrap_args_isolate_namespaces_network_and_host_paths() {
        let a = sample_bwrap_args();
        for flag in [
            "--unshare-all",
            "--die-with-parent",
            "--new-session",
            "--disable-userns",
            "--clearenv",
        ] {
            assert!(a.iter().any(|x| x == flag), "missing {flag}");
        }
        assert!(!a.iter().any(|x| x == "--share-net"));
        let seccomp = a.iter().position(|x| x == "--seccomp").unwrap();
        assert_eq!(a[seccomp + 1], "9");
        let bind = a.windows(3).position(|w| w[0] == "--bind").unwrap();
        assert_eq!(
            &a[bind..bind + 3],
            ["--bind", "/home/hx/work/repo", "/home/hx/work/repo"]
        );
        // Only the workspace is mounted writable; host home/run/mnt are absent.
        let binds: Vec<usize> = a
            .iter()
            .enumerate()
            .filter(|(_, x)| x.as_str() == "--bind")
            .map(|(i, _)| i)
            .collect();
        assert_eq!(binds.len(), 1, "only the workspace may be writable");
        assert_eq!(
            &a[binds[0]..binds[0] + 3],
            ["--bind", "/home/hx/work/repo", "/home/hx/work/repo"]
        );
        for absent in ["/home/hx", "/run", "/mnt", "/sys", "/root", "/var"] {
            assert!(!a.iter().any(|x| x == absent), "unexpected mount {absent}");
        }
    }

    #[test]
    fn bwrap_args_set_only_the_explicit_environment_and_command() {
        let a = sample_bwrap_args();
        let clear = a.iter().position(|x| x == "--clearenv").unwrap();
        let first_setenv = a.iter().position(|x| x == "--setenv").unwrap();
        assert!(clear < first_setenv);
        assert!(
            a.windows(3)
                .any(|w| w == ["--setenv", "HOME", "/home/hx/work/repo/.hx/tmp"])
        );
        let sep = a.iter().position(|x| x == "--").unwrap();
        assert_eq!(&a[sep + 1..], ["/bin/bash", "-lc", "echo hi"]);
        let chdir = a.iter().position(|x| x == "--chdir").unwrap();
        assert_eq!(a[chdir + 1], "/home/hx/work/repo/sub");
    }

    #[test]
    fn bwrap_args_refuse_cwd_outside_workspace_or_bad_workspace() {
        let env = Vec::new();
        let args: Vec<String> = Vec::new();
        let mounts: Vec<SystemMount> = Vec::new();
        let plan = BwrapPlan {
            workspace: "/home/hx/work/repo",
            cwd: "/home/hx/work/repo-evil",
            env: &env,
            program: "/bin/bash",
            args: &args,
            seccomp_fd: 9,
            disable_userns: false,
            system_mounts: &mounts,
        };
        assert_eq!(bwrap_args(&plan).unwrap_err().code, crate::error::DENIED);

        let plan = BwrapPlan {
            workspace: "/home/hx/work/repo",
            cwd: "/home/hx/work/repo/../outside",
            ..plan
        };
        assert_eq!(bwrap_args(&plan).unwrap_err().code, crate::error::DENIED);

        let plan = BwrapPlan {
            workspace: "/",
            cwd: "/",
            ..plan
        };
        assert_eq!(bwrap_args(&plan).unwrap_err().code, crate::error::DENIED);
    }

    #[test]
    fn scope_args_carry_cgroup_limits_and_collect() {
        let payload = sample_bwrap_args();
        let unit = scope_unit_name(4321, 7);
        assert_eq!(unit, "hx-cmd-4321-7");
        let a = scope_args(&ScopePlan {
            unit: &unit,
            memory_max_bytes: 4 * 1024 * 1024 * 1024,
            tasks_max: 128,
            payload: &payload,
        });
        assert_eq!(
            &a[..5],
            [
                "/usr/bin/systemd-run",
                "--user",
                "--scope",
                "--quiet",
                "--collect"
            ]
        );
        assert!(a.contains(&"--unit=hx-cmd-4321-7".to_string()));
        for prop in [
            "MemoryMax=4294967296",
            "MemorySwapMax=0",
            "TasksMax=128",
            "KillMode=control-group",
        ] {
            let idx = a.iter().position(|x| x == prop).expect("missing property");
            assert_eq!(a[idx - 1], "-p");
        }
        let sep = a.iter().position(|x| x == "--").unwrap();
        assert_eq!(&a[sep + 1..], payload.as_slice());
    }

    #[test]
    fn systemctl_kill_targets_the_whole_scope() {
        assert_eq!(
            systemctl_kill_args("hx-cmd-4321-7.scope"),
            [
                "kill",
                "--kill-whom=all",
                "--signal=SIGKILL",
                "hx-cmd-4321-7.scope"
            ]
        );
    }
}
