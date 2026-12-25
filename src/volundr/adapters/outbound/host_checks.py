"""Facts and the leftover audit of a registered host, run over its pinned SSH connection.

Every program is POSIX ``sh`` run as root (``sudo -n sh -s``), so a host needs nothing but
what a stock systemd Linux or a stock macOS has. Each prints lines ``fact <key> <value>``
or ``finding <text>``; anything else is ignored. A finding is something an operator must
fix before the host takes sessions again; the audit never fixes anything itself except the
allocation markers it is told to clear. The platform the host joined as picks the pair.

On Linux the slot layout matches ``volundr.adapters.outbound.vm_slot_supervisor``: user and
group ``niuu-slot-<n>`` with uid ``uid_base + n``, directories ``/var/lib/niuu/slots/<n>``
and ``/run/niuu/slots/<n>``, netns ``niuu-slot-<n>``, link ``niuuslot<n>`` and slice
``niuu_slot_<n>.slice``.

On macOS nothing but its user keeps a session apart: user and group ``niuu-slot-<n>``
with uid ``uid_base + n``, directories ``/var/lib/niuu/slots/<n>`` and
``/var/run/niuu/slots/<n>``, and the session's launchd job ``world.niuu.slot.<n>`` in the
system domain (``/Library/LaunchDaemons/world.niuu.slot.<n>.plist``). A Mac has one slot
unless the Forge runs shared slots (``darwin_shared_slots``).
"""

from __future__ import annotations

import math
import shlex
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from uuid import UUID

from pydantic import JsonValue

from volundr.domain.compute import Machine, MachineBootstrap, MachineState
from volundr.domain.compute_hosts import (
    HostConnector,
    HostInspector,
    HostPlatform,
    RegisteredHost,
)
from volundr.domain.guest_access import GuestAccess
from volundr.domain.vm_runtime import VmRuntime

#: Installed by join.sh; removes Forge's key, the sshd drop-in, the host key and the host's
#: Forge configuration.
LEAVE_PATH = "/usr/local/sbin/niuu-host-leave"
#: Connector hooks niuu-host-leave runs before it removes the files join set up; each is a
#: setup file of its connector, so leave removes it too.
LEAVE_HOOKS_DIR = "/etc/niuu/leave.d"

#: Goes before every program Forge runs as a check; its argument, in seconds, comes before the
#: program's own. Killing Forge's ssh client does not end what it started: without a terminal
#: the host gets no signal, and a scan would run on beside the next check's. So the host ends
#: the check itself when Forge has stopped waiting for it: sshd starts each command in a
#: process group of its own, and the whole group is ended. A quick check stops its timer while
#: the timer is still starting, so the trap takes the sleep from ``$!``, which is set the moment
#: it exists, and ends it with KILL, which it cannot miss.
BOUND_SH = r"""
bound=$1; shift
(
  trap 'kill -KILL "$!"; exit 0' TERM
  sleep "$bound" &
  wait "$!" && kill -TERM 0
) </dev/null >/dev/null 2>&1 &
watchdog=$!
trap 'kill "$watchdog" 2>/dev/null' EXIT
"""

#: Reads what the capacity step and the host list show. Shared with join.sh, which sends the
#: same facts at join.
FACTS_SH = r"""
set -u
echo "fact platform $(uname -s | tr '[:upper:]' '[:lower:]')"
echo "fact cpus $(getconf _NPROCESSORS_ONLN 2>/dev/null || nproc)"
echo "fact memory_mib $(awk '/^MemTotal:/ {print int($2/1024)}' /proc/meminfo)"
echo "fact disk_free_mib $(df -Pm / | awk 'NR==2 {print $4}')"
echo "fact kernel $(uname -r)"
echo "fact arch $(uname -m)"
if [ "$(stat -fc %T /sys/fs/cgroup 2>/dev/null)" = cgroup2fs ]; then
  echo "fact cgroup_v2 true"
else
  echo "fact cgroup_v2 false"
fi
gpus=0
for device in /dev/nvidia[0-9]*; do
  [ -e "$device" ] && gpus=$((gpus + 1))
done
echo "fact gpus $gpus"
if [ -r /etc/os-release ]; then
  # shellcheck source=/dev/null
  . /etc/os-release
  echo "fact os ${PRETTY_NAME:-${NAME:-unknown}}"
fi
"""

#: Arguments: uid_base, slot count, live slot indexes (comma-separated, may be empty),
#: free-disk floor in MiB, "clean" to clear the allocation's bootstrap markers first, and
#: optionally one slot index: then only that slot is audited (every other slot counts as
#: live), which is how a runtime proves a slot clean before reusing it in place.
AUDIT_SH = r"""
set -u
uid_base=$1; slots=$2; live=",$3,"; floor_mib=$4; mode=$5; only=${6:-}
if [ "$mode" = clean ]; then
  rm -f /var/lib/niuu/bootstrap.sha256 /var/lib/niuu/bootstrap-state.json
fi
is_live() {
  [ -n "$only" ] && [ "$1" != "$only" ] && return 0
  case "$live" in *",$1,"*) return 0 ;; esac; return 1
}
# Every slot user, in or beyond the configured count: a leftover user is a finding.
for user in $(getent passwd | awk -F: '/^niuu-slot-[0-9]+:/ {print $1}'); do
  n=${user#niuu-slot-}
  is_live "$n" && continue
  echo "finding user $user still exists"
done
n=0
while [ "$n" -lt "$slots" ]; do
  if ! is_live "$n"; then
    uid=$((uid_base + n))
    for pid in $(pgrep -u "$uid" 2>/dev/null); do
      echo "finding process $(ps -o comm= -p "$pid" 2>/dev/null) (pid $pid) still runs as uid $uid"
    done
    for dir in /tmp /var/tmp /dev/shm /run/user /var/lib/niuu/slots /run/niuu/slots; do
      [ -d "$dir" ] || continue
      find "$dir" -xdev -uid "$uid" 2>/dev/null | while read -r path; do
        echo "finding $path is owned by uid $uid"
      done
    done
    [ -e "/var/lib/niuu/slots/$n" ] && echo "finding /var/lib/niuu/slots/$n still exists"
    [ -e "/run/niuu/slots/$n" ] && echo "finding /run/niuu/slots/$n still exists"
    ip netns list 2>/dev/null | grep -q "^niuu-slot-$n\b" && \
      echo "finding network namespace niuu-slot-$n still exists"
    ip link show "niuuslot$n" >/dev/null 2>&1 && echo "finding link niuuslot$n still exists"
    systemctl list-units --all --plain --no-legend "niuu_slot_$n.slice" 2>/dev/null | \
      grep -q . && echo "finding slice niuu_slot_$n.slice still exists"
    ipcs -c 2>/dev/null | awk -v u="$uid" '$3 == u || $4 == u {f=1} END {exit !f}' && \
      echo "finding IPC objects created by uid $uid still exist"
    [ -e "/var/spool/cron/crontabs/niuu-slot-$n" ] && \
      echo "finding a crontab for niuu-slot-$n still exists"
    [ -e "/var/lib/systemd/linger/niuu-slot-$n" ] && \
      echo "finding linger is enabled for niuu-slot-$n"
  fi
  n=$((n + 1))
done
for group in sudo wheel docker adm; do
  members=$(getent group "$group" | awk -F: '{print $4}')
  for member in $(echo "$members" | tr ',' ' '); do
    case "$member" in niuu-slot-*) echo "finding $member is in group $group" ;; esac
  done
done
if [ -r /etc/nix/nix.conf ]; then
  trusted=$(awk -F= '/^[[:space:]]*trusted-users[[:space:]]*=/ {print $2}' /etc/nix/nix.conf)
  for user in $trusted; do
    case "$user" in root) ;; *) echo "finding nix trusted-users includes $user" ;; esac
  done
fi
free_mib=$(df -Pm / | awk 'NR==2 {print $4}')
if [ "$free_mib" -lt "$floor_mib" ]; then
  echo "finding only ${free_mib} MiB free on /, below the floor of ${floor_mib} MiB"
fi
"""


#: The facts of a Mac, as ``FACTS_SH`` reads them on Linux. Apple's GPU is not offered to
#: sessions, so ``gpus`` is 0, and there are no cgroups.
DARWIN_FACTS_SH = r"""
set -u
echo "fact platform $(uname -s | tr '[:upper:]' '[:lower:]')"
echo "fact cpus $(sysctl -n hw.ncpu)"
echo "fact memory_mib $(($(sysctl -n hw.memsize) / 1048576))"
echo "fact disk_free_mib $(df -Pm / | awk 'NR==2 {print $4}')"
echo "fact kernel $(uname -r)"
echo "fact arch $(uname -m)"
echo "fact cgroup_v2 false"
echo "fact gpus 0"
echo "fact os $(sw_vers -productName) $(sw_vers -productVersion)"
"""

#: The audit of a Mac; the same arguments as ``AUDIT_SH`` (``only`` is always slot 0). A
#: Mac has one slot, so the user is the whole boundary: what the audit proves is that
#: nothing of a finished session's user is left (account, processes, launchd jobs, files,
#: IPC, cron, Nix profile) and that no slot user holds a group that reaches past it.
#:
#: Files are found in one walk of each directory for all the audited slots, which skips the
#: storage of live slots: it holds millions of files, is theirs alone, and goes with them.
DARWIN_AUDIT_SH = r"""
set -u
uid_base=$1; slots=$2; live=",$3,"; floor_mib=$4; mode=$5; only=${6:-}
if [ "$(uname -s)" != Darwin ]; then
  echo "finding this host is not macOS (uname -s says $(uname -s)); remove it and join it again"
  exit 0
fi
if [ "$mode" = clean ]; then
  rm -f /var/lib/niuu/bootstrap.sha256 /var/lib/niuu/bootstrap-state.json
fi
# With a slot given, that slot alone: the others may be running sessions.
is_live() {
  [ -n "$only" ] && [ "$1" != "$only" ] && return 0
  case "$live" in *",$1,"*) return 0 ;; esac; return 1
}
slot_users=$(dscl . -list /Users | awk '/^niuu-slot-[0-9]+$/')
for user in $slot_users; do
  is_live "${user#niuu-slot-}" && continue
  echo "finding user $user still exists"
done
for group in $(dscl . -list /Groups | awk '/^niuu-slot-[0-9]+$/'); do
  is_live "${group#niuu-slot-}" && continue
  echo "finding group $group still exists"
done
# What find looks for: past the storage of live slots, anything an audited slot's uid owns.
set --
for dir in /var/lib/niuu/slots/*; do
  n=${dir##*/}
  case "$n" in *[!0-9]*) continue ;; esac
  is_live "$n" && set -- "$@" -path "$dir" -prune -o
done
audited=0
n=0
while [ "$n" -lt "$slots" ]; do
  if ! is_live "$n"; then
    uid=$((uid_base + n))
    [ "$audited" -gt 0 ] && set -- "$@" -o
    audited=$((audited + 1))
    # macOS keeps each user's folder skeleton in /private/var/folders flagged sunlnk:
    # not even root may remove it, and no user can set the flag. What is in it counts.
    set -- "$@" -uid "$uid" ! -flags +sunlnk -prune \
      -exec printf "finding %s is owned by uid $uid\n" {} +
    ps -axo uid=,pid=,comm= | awk -v u="$uid" '$1 == u {
      pid = $2; $1 = ""; $2 = ""; sub(/^ +/, "")
      print "finding process " $0 " (pid " pid ") still runs as uid " u }'
    [ -e "/var/lib/niuu/slots/$n" ] && echo "finding /var/lib/niuu/slots/$n still exists"
    [ -e "/var/run/niuu/slots/$n" ] && echo "finding /var/run/niuu/slots/$n still exists"
    [ -e "/var/run/niuu/host-sessions/$n" ] && \
      echo "finding /var/run/niuu/host-sessions/$n still exists"
    # The session's job and its agents' root jobs (world.niuu.slot.<n>.<name>).
    launchctl list 2>/dev/null | awk -v n="$n" 'NR > 1 {
      label = $NF; prefix = "world.niuu.slot." n
      if (label == prefix || index(label, prefix ".") == 1)
        print "finding launchd job " label " is still loaded" }'
    for plist in /Library/LaunchDaemons/world.niuu.slot."$n".plist \
        /Library/LaunchDaemons/world.niuu.slot."$n".*.plist; do
      [ -e "$plist" ] && echo "finding $plist still exists"
    done
    # launchd keeps a user's domain after its last process; only Apple's own jobs may be in it.
    for domain in "user/$uid" "gui/$uid"; do
      launchctl print "$domain" 2>/dev/null | awk -v d="$domain" '
        /^\tservices = \{/ {s = 1; next}
        s && /^\t\}/ {exit}
        s && $NF !~ /^com\.apple\./ {print "finding launchd job " $NF " is still loaded in " d}'
    done
    ipcs -c 2>/dev/null | awk -v u="$uid" '$1 ~ /^[mqs]$/ && NF >= 8 {
      for (i = 5; i <= 8; i++) if ($i == u) f = 1 } END {exit !f}' && \
      echo "finding IPC objects created by uid $uid still exist"
    [ -e "/private/var/at/tabs/niuu-slot-$n" ] && \
      echo "finding a crontab for niuu-slot-$n still exists"
    for path in "/nix/var/nix/profiles/per-user/niuu-slot-$n" \
        "/nix/var/nix/gcroots/per-user/niuu-slot-$n"; do
      [ -e "$path" ] && echo "finding $path still exists"
    done
  fi
  n=$((n + 1))
done
if [ "$audited" -gt 0 ]; then
  for dir in /private/tmp /private/var/tmp /private/var/folders /Users/Shared \
      /var/lib/niuu/slots /var/run/niuu/slots; do
    [ -d "$dir" ] && find "$dir" -xdev "$@" 2>/dev/null
  done
fi
for user in $slot_users; do
  for group in admin wheel _developer com.apple.access_ssh com.apple.access_screensharing; do
    dseditgroup -o checkmember -m "$user" "$group" >/dev/null 2>&1 && \
      echo "finding $user is in group $group"
  done
done
for file in /etc/sudoers /etc/sudoers.d/*; do
  [ -f "$file" ] && grep -q 'niuu-slot-' "$file" && echo "finding $file names a slot user"
done
if [ -r /etc/nix/nix.conf ]; then
  trusted=$(awk -F= '/^[[:space:]]*trusted-users[[:space:]]*=/ {print $2}' /etc/nix/nix.conf)
  for user in $trusted; do
    case "$user" in root) ;; *) echo "finding nix trusted-users includes $user" ;; esac
  done
fi
free_mib=$(df -Pm / | awk 'NR==2 {print $4}')
if [ "$free_mib" -lt "$floor_mib" ]; then
  echo "finding only ${free_mib} MiB free on /, below the floor of ${floor_mib} MiB"
fi
"""

#: The facts and audit programs of each platform a host can join as.
PROGRAMS: dict[HostPlatform, tuple[str, str]] = {
    HostPlatform.LINUX: (FACTS_SH, AUDIT_SH),
    HostPlatform.DARWIN: (DARWIN_FACTS_SH, DARWIN_AUDIT_SH),
}


@dataclass(frozen=True)
class CheckOutput:
    facts: dict[str, JsonValue]
    findings: tuple[str, ...]


def slot_audit_arguments(*, uid_base: int, slot: int) -> tuple[str, ...]:
    """The audit's arguments for slot ``slot`` alone, with no disk floor and no clean-up.

    The disk floor is the host's, which the registered-host checks keep; reuse is about
    what the slot's session left.
    """
    if slot < 0:
        raise ValueError("A slot index is never negative")
    return (str(uid_base), str(slot + 1), "", "0", "check", str(slot))


def parse_check_output(output: str) -> CheckOutput:
    facts: dict[str, JsonValue] = {}
    findings: list[str] = []
    for line in output.splitlines():
        kind, _, rest = line.partition(" ")
        if kind == "finding" and rest.strip():
            findings.append(rest.strip())
        elif kind == "fact":
            key, _, value = rest.partition(" ")
            if key:
                facts[key] = _fact_value(value.strip())
    return CheckOutput(facts, tuple(findings))


#: ``Machine.status_detail`` is a 512-character column; the host row keeps every finding.
_STATUS_DETAIL_LIMIT = 512


def summarize_findings(findings: tuple[str, ...]) -> str | None:
    """Findings for the machine record: whole findings that fit, and how many did not."""
    if not findings:
        return None
    kept: list[str] = []
    for index, finding in enumerate(findings):
        more = len(findings) - index - 1
        suffix = f"; and {more} more on the host list" if more else ""
        candidate = "; ".join([*kept, finding]) + suffix
        if len(candidate) > _STATUS_DETAIL_LIMIT:
            break
        kept.append(finding)
    omitted = len(findings) - len(kept)
    text = "; ".join(kept)
    if omitted:
        tail = f"{omitted} finding(s) on the host list"
        text = f"{text}; and {tail}" if text else tail
    return text[:_STATUS_DETAIL_LIMIT]


def _fact_value(value: str) -> JsonValue:
    if value in {"true", "false"}:
        return value == "true"
    if value.isdigit():
        return int(value)
    return value


@dataclass(frozen=True)
class _HostRef:
    """The allocation-shaped view guest access needs, for a host outside any allocation."""

    id: UUID
    pool_id: str
    profile: str
    machine: Machine


class SshHostInspector(HostInspector):
    """Runs the facts read and the audit through the guest access of the host's execution."""

    def __init__(
        self,
        *,
        access_for: Callable[[RegisteredHost], GuestAccess],
        runtime_for: Callable[[RegisteredHost], VmRuntime],
        uid_base_for: Callable[[RegisteredHost], int | None],
        connectors: Mapping[str, HostConnector],
        min_free_disk_mib: int,
        command_timeout_seconds: float,
    ) -> None:
        if min_free_disk_mib < 0 or command_timeout_seconds <= 0:
            raise ValueError(
                "min_free_disk_mib must not be negative and command_timeout_seconds positive"
            )
        self._access_for = access_for
        self._runtime_for = runtime_for
        self._uid_base_for = uid_base_for
        self._connectors = connectors
        self._floor = min_free_disk_mib
        self._timeout = command_timeout_seconds

    async def facts(self, host: RegisteredHost) -> dict[str, JsonValue]:
        return (await self._run(host, PROGRAMS[host.platform][0], ())).facts

    async def audit(
        self, host: RegisteredHost, *, live_slots: Iterable[int], clean: bool
    ) -> tuple[str, ...]:
        live = sorted(set(live_slots))
        if clean and live:
            raise ValueError("A host with live slots is audited, never cleaned")
        # A runtime without separated slots has no slot uids; leftover slot users are still
        # found by name.
        uid_base = self._uid_base_for(host)
        args = (
            str(uid_base or 0),
            str(host.slots or 0) if uid_base is not None else "0",
            ",".join(str(index) for index in live),
            str(self._floor),
            "clean" if clean else "check",
        )
        return (await self._run(host, PROGRAMS[host.platform][1], args)).findings

    async def prune(self, host: RegisteredHost) -> None:
        """The runtime of the host's execution and platform prunes what it keeps there."""
        await self._connectors[host.connector].require_connection(host)
        runtime = self._runtime_for(host).for_platform(host.platform)
        await runtime.prune_host(self._ref(host), MachineBootstrap())

    def machine(self, host: RegisteredHost, allocation_id: UUID | None = None) -> Machine:
        """The machine record guest access dials: the connector decides how to reach it."""
        dial = self._connectors[host.connector].dial(host)
        return Machine(
            allocation_id=allocation_id or host.id,
            resource_id=str(host.id),
            state=MachineState.RUNNING,
            addresses=(dial.address,),
            ssh_port=dial.port,
            ssh_proxy_command=dial.proxy_command,
            host_public_key=host.host_public_key,
            platform=host.platform,
            slots=host.slots,
            tags=host.tags,
            accepting=host.accepting,
            phase=host.name,
            status_detail=summarize_findings(host.findings),
        )

    async def leave(self, host: RegisteredHost) -> None:
        await self._connectors[host.connector].require_connection(host)
        await self._access_for(host).execute(
            self._ref(host),
            MachineBootstrap(),
            shlex.join(["sudo", "-n", LEAVE_PATH]),
            timeout_seconds=self._timeout,
        )

    def _ref(self, host: RegisteredHost) -> _HostRef:
        return _HostRef(
            id=host.id, pool_id=host.pool_id, profile=host.profile, machine=self.machine(host)
        )

    async def _run(self, host: RegisteredHost, program: str, args: tuple[str, ...]) -> CheckOutput:
        await self._connectors[host.connector].require_connection(host)
        ref = self._ref(host)
        bound = str(math.ceil(self._timeout))
        command = shlex.join(["sudo", "-n", "sh", "-s", "--", bound, *args])
        try:
            result = await self._access_for(host).execute(
                ref,
                MachineBootstrap(),
                command,
                data=(BOUND_SH + program).encode(),
                capture_stdout=True,
                timeout_seconds=self._timeout,
            )
        except TimeoutError as exc:
            raise TimeoutError(
                f"no result within {self._timeout:g} s (compute.hosts.command_timeout_seconds)"
            ) from exc
        return parse_check_output(result.stdout.decode(errors="replace"))
