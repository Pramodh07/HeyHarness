#!/usr/bin/env bash
# Human-run, root-only provisioning for the dedicated hx-sandbox WSL2 distro.
# Invoked by scripts/wsl/provision.ps1 (or manually as root inside the distro);
# never run by hx, hxd, tests, evals or an agent.
#
# Stage "prepare" runs before the distro restart triggered by wsl.conf:
#   packages, the locked hx user, /home/hx/work, wsl.conf, the AppArmor userns
#   profile, and the root-owned hxd + escape-wsl test binary.
# Stage "finalize" runs after the restart, once systemd is PID 1:
#   checks the provisioning effects, enables linger for hx, waits for the user
#   bus and cgroup controllers, verifies file ownership/modes and the hash.
set -euo pipefail

STAGE=""
HXD_SRC=""
ESCAPE_SRC=""
WSL_CONF="/etc/wsl.conf"
STAGING="/tmp/hx-provision"

usage() {
  cat >&2 <<'EOF'
usage: provision-distro.sh --stage prepare --hxd PATH --escape-test PATH
       provision-distro.sh --stage finalize
EOF
  exit 2
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --stage)
      [ "$#" -ge 2 ] || usage
      STAGE="$2"
      shift 2
      ;;
    --hxd)
      [ "$#" -ge 2 ] || usage
      HXD_SRC="$2"
      shift 2
      ;;
    --escape-test)
      [ "$#" -ge 2 ] || usage
      ESCAPE_SRC="$2"
      shift 2
      ;;
    *) usage ;;
  esac
done

fail() {
  echo "provision-distro: ERROR: $*" >&2
  exit 1
}

require_root() {
  [ "$(id -u)" -eq 0 ] || fail "this script must run as root inside the dedicated hx-sandbox distro"
}

is_elf_x86_64() {
  local path="$1" magic="" machine=""
  [ -f "$path" ] && [ ! -L "$path" ] || return 1
  magic="$(head -c 4 "$path" | od -An -tx1 | tr -d ' \n')"
  [ "$magic" = "7f454c46" ] || return 1
  # ELF header: EI_CLASS (byte 5, 2 = 64-bit) and e_machine (bytes 19-20,
  # little-endian 0x3e = x86-64).
  local class=""
  class="$(dd if="$path" bs=1 skip=4 count=1 status=none | od -An -tx1 | tr -d ' \n')"
  [ "$class" = "02" ] || return 1
  machine="$(dd if="$path" bs=1 skip=18 count=2 status=none | od -An -tx1 | tr -d ' \n')"
  [ "$machine" = "3e00" ]
}

write_wsl_conf() {
  if [ -f "$WSL_CONF" ] && ! grep -q '^# hx-sandbox managed' "$WSL_CONF"; then
    cp -a "$WSL_CONF" "${WSL_CONF}.hx-backup.$(date +%s)"
  fi
  cat > "${WSL_CONF}.hx-new" <<'EOF'
# hx-sandbox managed: see docs/wsl2-backend.md and scripts/wsl/README.md
[boot]
systemd = true

[automount]
enabled = false

[interop]
enabled = false
appendWindowsPath = false

[user]
default = hx
EOF
  chmod 0644 "${WSL_CONF}.hx-new"
  mv "${WSL_CONF}.hx-new" "$WSL_CONF"
}

install_apparmor_userns_profile() {
  command -v apparmor_parser >/dev/null 2>&1 || \
    fail "apparmor_parser is missing; install the apparmor package before provisioning"
  [ -d /etc/apparmor.d ] || fail "/etc/apparmor.d is missing; Ubuntu AppArmor is required"
  if [ -f /etc/apparmor.d/bwrap ] && ! grep -q '^# hx-sandbox managed' /etc/apparmor.d/bwrap; then
    cp -a /etc/apparmor.d/bwrap "/etc/apparmor.d/bwrap.hx-backup.$(date +%s)"
  fi
  cat > "${STAGING}/bwrap.apparmor" <<'EOF'
# hx-sandbox managed: allow bubblewrap to create its user namespace (design §4.5).
abi <abi/4.0>,
include <tunables/global>

profile bwrap /usr/bin/bwrap flags=(unconfined) {
  userns,
  include if exists <local/bwrap>
}
EOF
  install -m 0644 -o root -g root "${STAGING}/bwrap.apparmor" /etc/apparmor.d/bwrap
  apparmor_parser -r /etc/apparmor.d/bwrap
}

prepare() {
  [ -n "$HXD_SRC" ] && [ -n "$ESCAPE_SRC" ] || usage
  is_elf_x86_64 "$HXD_SRC" || fail "--hxd must be a regular x86_64 Linux ELF binary: $HXD_SRC"
  is_elf_x86_64 "$ESCAPE_SRC" || fail "--escape-test must be a regular x86_64 Linux ELF binary: $ESCAPE_SRC"
  command -v apt-get >/dev/null 2>&1 || fail "apt-get is required inside the Ubuntu-based hx-sandbox distro"
  mkdir -p "$STAGING"

  export DEBIAN_FRONTEND=noninteractive
  apt-get update
  # Runtime packages per design §4.3; apparmor provides the parser for the
  # userns profile. python3 is test-only (escape-wsl probes) and is not
  # required for hx run.
  apt-get install -y --no-install-recommends \
    bubblewrap git bash coreutils systemd dbus-user-session util-linux python3 \
    apparmor libc-bin

  # One locked, unprivileged user. No sudo/docker/admin groups.
  if ! id -u hx >/dev/null 2>&1; then
    useradd --no-create-home --home-dir /home/hx --shell /bin/bash --user-group hx
  fi
  passwd -l hx >/dev/null 2>&1 || true
  install -d -m 0755 -o hx -g hx /home/hx
  install -d -m 0755 -o hx -g hx /home/hx/work
  install -d -m 0755 -o hx -g hx /home/hx/work/escape-ws
  for group in sudo admin docker lxd; do
    if getent group "$group" >/dev/null 2>&1; then
      gpasswd -d hx "$group" >/dev/null 2>&1 || true
    fi
  done
  # The sandboxed doctor/escape tests require /home/hx to contain only work.
  if [ -n "$(find /home/hx -mindepth 1 -maxdepth 1 ! -name work -print -quit)" ]; then
    fail "/home/hx has entries other than work; remove dotfiles/profiles (toolchains must be system-wide)"
  fi

  write_wsl_conf
  install_apparmor_userns_profile

  install -d -m 0755 -o root -g root /usr/local/libexec
  install -d -m 0755 -o root -g root /usr/local/libexec/hx
  install -m 0755 -o root -g root "$HXD_SRC" /usr/local/libexec/hx/hxd
  sha256sum /usr/local/libexec/hx/hxd | awk '{print $1}' > /usr/local/libexec/hx/hxd.sha256
  chown root:root /usr/local/libexec/hx/hxd.sha256
  chmod 0644 /usr/local/libexec/hx/hxd.sha256
  install -m 0755 -o root -g root "$ESCAPE_SRC" /home/hx/work/hxd-escape-wsl

  echo "prepare complete: packages, user hx, wsl.conf, AppArmor profile and binaries installed."
  echo "Restart the dedicated distro from Windows so /etc/wsl.conf takes effect, then run the finalize stage."
}

finalize() {
  [ "$(cat /proc/1/comm)" = "systemd" ] || \
    fail "systemd is not PID 1; terminate the dedicated distro from Windows and start it again"
  [ -f "$WSL_CONF" ] && grep -q '^# hx-sandbox managed' "$WSL_CONF" || \
    fail "$WSL_CONF is not the hx-sandbox managed file; run the prepare stage first"
  id -u hx >/dev/null 2>&1 || fail "user hx does not exist; run the prepare stage first"

  # Provisioning effects, not merely configuration text.
  if compgen -G '/mnt/[A-Za-z]' >/dev/null; then
    fail "Windows drive mount present under /mnt; automount is not disabled (restart the distro)"
  fi
  [ ! -e /proc/sys/fs/binfmt_misc/WSLInterop ] || \
    fail "WSLInterop is registered; interop is not disabled (restart the distro)"
  if [ -n "$(find /home/hx -mindepth 1 -maxdepth 1 ! -name work -print -quit)" ]; then
    fail "/home/hx has entries other than work"
  fi

  controllers=" $(cat /sys/fs/cgroup/cgroup.controllers) "
  case "$controllers" in
    *" memory "*) ;;
    *) fail "cgroup v2 memory controller is unavailable in this WSL2 kernel" ;;
  esac
  case "$controllers" in
    *" pids "*) ;;
    *) fail "cgroup v2 pids controller is unavailable in this WSL2 kernel" ;;
  esac

  for exe in /usr/bin/bwrap /usr/bin/systemd-run /usr/bin/systemctl /bin/bash /usr/bin/env; do
    [ -x "$exe" ] || fail "required executable missing: $exe"
  done
  for tool in setsid timeout getent python3; do
    command -v "$tool" >/dev/null 2>&1 || fail "required tool missing: $tool"
  done

  for dir in /usr /usr/local /usr/local/libexec /usr/local/libexec/hx; do
    [ ! -L "$dir" ] || fail "$dir must not be a symlink"
    owner="$(stat -c '%u' "$dir")"
    mode="$(stat -c '%a' "$dir")"
    [ "$owner" = "0" ] || fail "$dir is not owned by root"
    if (( (8#$mode & 022) != 0 )); then
      fail "$dir is group/world writable (mode $mode)"
    fi
  done
  hxd_meta="$(stat -c '%u %a' /usr/local/libexec/hx/hxd)" || fail "cannot stat /usr/local/libexec/hx/hxd"
  [ "$hxd_meta" = "0 755" ] || fail "/usr/local/libexec/hx/hxd must be root-owned mode 755 (got '$hxd_meta')"
  recorded="$(cat /usr/local/libexec/hx/hxd.sha256)"
  actual="$(sha256sum /usr/local/libexec/hx/hxd | awk '{print $1}')"
  [ "$recorded" = "$actual" ] || fail "installed hxd SHA-256 does not match the recorded hash"
  [ -x /home/hx/work/hxd-escape-wsl ] || fail "escape-wsl test binary is missing or not executable"

  loginctl enable-linger hx
  uid="$(id -u hx)"
  systemctl start "user@${uid}.service" >/dev/null 2>&1 || true
  bus="/run/user/${uid}/bus"
  i=0
  while [ ! -S "$bus" ] && [ "$i" -lt 30 ]; do
    sleep 1
    i=$((i + 1))
  done
  [ -S "$bus" ] || fail "user bus $bus did not appear; check systemd --user for hx after restarting the distro"

  # Staged binaries are no longer needed; provision.ps1 removes the directory.
  rm -f "${STAGING}/hxd" "${STAGING}/hxd-escape-wsl" "${STAGING}/bwrap.apparmor"

  echo "finalize complete: systemd, user bus ${bus}, linger, cgroups and installed files verified."
  echo "Next (human-run verification):"
  echo "  wsl.exe -d hx-sandbox -u hx --cd / --exec /usr/bin/env -i PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin HOME=/home/hx LANG=C.UTF-8 /usr/local/libexec/hx/hxd doctor --root /home/hx/work/escape-ws"
}

require_root
case "$STAGE" in
  prepare) prepare ;;
  finalize) finalize ;;
  *) usage ;;
esac
