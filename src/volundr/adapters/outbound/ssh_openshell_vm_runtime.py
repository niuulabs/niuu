"""Run Skuld in an OpenShell sandbox hosted on an SSH-controlled VM."""

from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import re
import shlex
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

from niuu.ports.credentials import CredentialStorePort
from volundr.adapters.outbound.local_process import FORGE_MCP_GRANTS_ENV
from volundr.adapters.outbound.openshell_contract import check_network_endpoint_modes
from volundr.adapters.outbound.ssh_vm_runtime import (
    _LAUNCH,
    _PREPARE,
    _REMOTE_DATA,
    _SESSION_FILES,
    _START,
    _STOP,
    SshContainerVmRuntime,
)
from volundr.domain.compute import AllocationRef, ComputeLease, MachineBootstrap, SlotLease
from volundr.domain.guest_credentials import GuestCredentialPlan
from volundr.domain.models import Session, SessionSpec
from volundr.domain.session_runtimes import SessionRuntimeKind

_OPEN_SHELL_ERROR_PREFIX = "NIIU_OPEN_SHELL_STAGE:"
_OPEN_SHELL_DETAIL_PREFIX = "NIIU_OPEN_SHELL_DETAIL:"
_OPEN_SHELL_HOME = "/sandbox/home"
_OPEN_SHELL_WORKSPACE = "/sandbox/workspace"
_OPEN_SHELL_CODEX_HOME = f"{_OPEN_SHELL_HOME}/.codex"
_OPEN_SHELL_CLAUDE_HOME = f"{_OPEN_SHELL_HOME}/.claude"
#: The OpenShell release this runtime installs on a guest, and the SHA-256 of
#: that release's install.sh (raw.githubusercontent.com/NVIDIA/OpenShell/<tag>).
#: A tagged release: install.sh fetches prerelease packages only through an
#: authenticated GitHub CLI, which a guest does not have.
DEFAULT_OPENSHELL_VERSION = "v0.1.7"
DEFAULT_OPENSHELL_INSTALL_SHA256 = (
    "04c1a437d4a4fc11930d75a336fc4f52bf0c95251e8469c306e407e203769ae7"
)
#: ``openshell sandbox list --page-size`` while confirming a deletion; the
#: gateway coerces anything above 1000 down to 1000.
DEFAULT_SANDBOX_INVENTORY_PAGE_SIZE = 1000
_DIGEST = re.compile(r"@sha256:[a-f0-9]{64}$")


def _credential_mappings(values: dict[str, Any]) -> list[dict[str, Any]]:
    openshell = values.get("openshell")
    if not isinstance(openshell, dict):
        return []
    mappings = openshell.get("credentialMappings") or openshell.get("credential_mappings")
    if not isinstance(mappings, list):
        return []
    return [dict(item) for item in mappings if isinstance(item, dict)]


def _native_provider_target(env_name: str, configured: object) -> dict[str, Any]:
    if isinstance(configured, dict):
        endpoints = configured.get("endpoints")
        binaries = configured.get("binaries")
        if not isinstance(endpoints, list) or not endpoints:
            raise ValueError("OpenShell credential provider requires endpoints")
        if not isinstance(binaries, list) or not binaries:
            raise ValueError("OpenShell credential provider requires binaries")
        for endpoint in endpoints:
            if isinstance(endpoint, dict):
                check_network_endpoint_modes(endpoint)
        return {
            "auth_style": str(
                configured.get("authStyle") or configured.get("auth_style") or "bearer"
            ),
            "header_name": str(
                configured.get("headerName") or configured.get("header_name") or "Authorization"
            ),
            "endpoints": [dict(item) for item in endpoints if isinstance(item, dict)],
            "binaries": [
                str(item.get("path") if isinstance(item, dict) else item) for item in binaries
            ],
        }
    known = {
        "CLAUDE_CODE_OAUTH_TOKEN": (
            "bearer",
            "Authorization",
            ("api.anthropic.com",),
            ("/opt/niuu/**", "/usr/bin/node", "/usr/local/bin/node", "/usr/local/bin/claude"),
        ),
        "ANTHROPIC_API_KEY": (
            "header",
            "x-api-key",
            ("api.anthropic.com",),
            ("/opt/niuu/**", "/usr/bin/node", "/usr/local/bin/node", "/usr/local/bin/claude"),
        ),
        "CLAUDE_API_KEY": (
            "header",
            "x-api-key",
            ("api.anthropic.com",),
            ("/opt/niuu/**", "/usr/bin/node", "/usr/local/bin/node", "/usr/local/bin/claude"),
        ),
        "OPENAI_API_KEY": (
            "bearer",
            "Authorization",
            ("api.openai.com",),
            ("/opt/niuu/**", "/usr/bin/node", "/usr/local/bin/node", "/usr/local/bin/codex"),
        ),
        "GITLAB_TOKEN": (
            "bearer",
            "Authorization",
            ("gitlab.com",),
            (
                "/opt/niuu/**",
                "/usr/bin/glab",
                "/usr/bin/git",
                "/usr/lib/git-core/git-remote-http",
                "/usr/lib/git-core/git-remote-https",
                "/usr/bin/curl",
            ),
        ),
    }
    if env_name not in known:
        raise ValueError(f"OpenShell has no native provider target for {env_name!r}")
    auth_style, header_name, hosts, binaries = known[env_name]
    return {
        "auth_style": auth_style,
        "header_name": header_name,
        "endpoints": [
            {
                "host": host,
                "port": 443,
                "protocol": "rest",
                "enforcement": "enforce",
                "access": "full",
            }
            for host in hosts
        ],
        "binaries": list(binaries),
    }


def _native_provider_specs(
    session_id: str,
    values: dict[str, Any],
    *,
    reject_files: bool = True,
    resolve_targets: bool = True,
) -> list[dict[str, Any]]:
    specs: list[dict[str, Any]] = []
    seen: set[str] = set()
    for mapping in _credential_mappings(values):
        credential_name = str(
            mapping.get("credentialName") or mapping.get("credential_name") or ""
        ).strip()
        env_mappings = mapping.get("envMappings") or mapping.get("env_mappings") or {}
        file_mappings = mapping.get("fileMappings") or mapping.get("file_mappings") or {}
        if file_mappings:
            if reject_files:
                raise ValueError("SSH OpenShell credentials must use native providers, not files")
            continue
        if not credential_name or not isinstance(env_mappings, dict):
            continue
        for env_name, field_name in env_mappings.items():
            env_name, field_name = str(env_name), str(field_name)
            if not env_name or not field_name:
                raise ValueError("OpenShell credential mappings must name an environment and field")
            digest = hashlib.sha256(
                f"{session_id}:{credential_name}:{field_name}:{env_name}".encode()
            ).hexdigest()[:14]
            provider_name = f"niuu-{digest}"
            if provider_name in seen:
                continue
            seen.add(provider_name)
            if not resolve_targets:
                specs.append({"name": provider_name})
                continue
            target = _native_provider_target(env_name, mapping.get("provider"))
            profile = {
                "id": provider_name,
                "display_name": f"Niuu {env_name}",
                "description": "Niuu session credential mediated by OpenShell",
                "category": "agent",
                "credentials": [
                    {
                        "name": env_name,
                        "description": f"Niuu-managed {env_name}",
                        "env_vars": [env_name],
                        "required": True,
                        "auth_style": target["auth_style"],
                        "header_name": target["header_name"],
                    }
                ],
                "endpoints": target["endpoints"],
                "binaries": target["binaries"],
                "inference_capable": True,
            }
            specs.append(
                {
                    "name": provider_name,
                    "credential_name": credential_name,
                    "credential_field": field_name,
                    "credential_env": env_name,
                    "profile": yaml.safe_dump(profile, sort_keys=False),
                    "network_policy": {
                        "name": provider_name,
                        "endpoints": target["endpoints"],
                        "binaries": [{"path": path} for path in target["binaries"]],
                    },
                }
            )
    return specs


def _policy_with_native_providers(configured_policy: str, specs: list[dict[str, Any]]) -> str:
    policy = yaml.safe_load(configured_policy)
    if not isinstance(policy, dict):
        raise ValueError("OpenShell policy must be a YAML object")
    network_policies = policy.setdefault("network_policies", {})
    if not isinstance(network_policies, dict):
        raise ValueError("OpenShell network_policies must be a YAML object")
    for spec in specs:
        network_policy = spec.get("network_policy")
        if not isinstance(network_policy, dict):
            raise ValueError("OpenShell native provider has no network policy")
        network_policies[spec["name"]] = network_policy
    return yaml.safe_dump(policy, sort_keys=False)


def _policy_with_mounts(configured_policy: str, mounts: list[dict[str, Any]]) -> str:
    """Let the sandbox reach the guest directories it mounts.

    Landlock denies every path its policy does not name, so a mounted directory
    the operator's policy does not cover would be invisible to Skuld.
    """
    if not mounts:
        return configured_policy
    policy = yaml.safe_load(configured_policy)
    if not isinstance(policy, dict):
        raise ValueError("OpenShell policy must be a YAML object")
    filesystem = policy.setdefault("filesystem_policy", {})
    if not isinstance(filesystem, dict):
        raise ValueError("OpenShell filesystem_policy must be a YAML object")
    for key in ("read_only", "read_write"):
        if not isinstance(filesystem.setdefault(key, []), list):
            raise ValueError(f"OpenShell filesystem_policy.{key} must be a list")
    for mount in mounts:
        target = PurePosixPath(mount["target"])
        # read_write grants reading as well; read_only covers only read-only mounts.
        covering = [
            *filesystem["read_write"],
            *(filesystem["read_only"] if mount["readonly"] else []),
        ]
        if any(
            target == PurePosixPath(path) or PurePosixPath(path) in target.parents
            for path in covering
        ):
            continue
        filesystem["read_only" if mount["readonly"] else "read_write"].append(str(target))
    return yaml.safe_dump(policy, sort_keys=False)


_OPENSHELL_VERSION_CHECK = r"""
def installed_openshell_version():
    if shutil.which('openshell') is None:
        return ''
    banner=subprocess.run(['openshell','--version'],capture_output=True,text=True).stdout
    match=re.search(r'v?(\d+\.\d+\.\d+(?:[-+~][A-Za-z0-9.+~-]+)?)',
                    (banner.splitlines() or [''])[0])
    return match.group(1).replace('~','-') if match else ''
pinned_version=sys.argv[1]
wanted_version=pinned_version.lstrip('v')
def gateway_ready():
    # `openshell status` exits 0 while no gateway is registered; listing
    # sandboxes needs a registered, reachable and authenticated gateway.
    return subprocess.run(['openshell','sandbox','list'],stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL).returncode == 0
"""

_INSTALL_OPENSHELL = (
    r"""
import base64, hashlib, os, pathlib, re, shutil, subprocess, sys, time
"""
    + _OPENSHELL_VERSION_CHECK
    + r"""
install_sha256=sys.argv[2]
sandbox_uid,sandbox_gid=int(sys.argv[3]),int(sys.argv[4])
stage='host-install'
def report_stage(exc_type,exc_value,traceback):
    print('NIIU_OPEN_SHELL_STAGE:'+stage,file=sys.stderr)
    diagnostic=f'{exc_type.__name__}: {exc_value}'
    diagnostic=re.sub(r'[A-Za-z0-9_+/=-]{32,}','<redacted>',diagnostic)
    diagnostic=' '.join(diagnostic.split())[:800]
    diagnostic=''.join(char if 32 <= ord(char) <= 126 else '?' for char in diagnostic)
    if diagnostic:
        encoded=base64.b64encode(diagnostic.encode()).decode()
        print('NIIU_OPEN_SHELL_DETAIL:'+encoded,file=sys.stderr)
    sys.__excepthook__(exc_type,exc_value,traceback)
sys.excepthook=report_stage

def run(*args, **kwargs):
    return subprocess.run(args, check=True, stdout=subprocess.DEVNULL, **kwargs)

user=os.environ['USER']
run('sudo','-n','loginctl','enable-linger',user)
if installed_openshell_version() != wanted_version or shutil.which('openshell-gateway') is None:
    installer=pathlib.Path('/tmp/niuu-openshell-install.sh')
    run('curl','-LsSf',
        f'https://raw.githubusercontent.com/NVIDIA/OpenShell/{pinned_version}/install.sh',
        '-o',str(installer))
    digest=hashlib.sha256(installer.read_bytes()).hexdigest()
    if digest!=install_sha256:
        installer.unlink(missing_ok=True)
        raise RuntimeError(f'OpenShell {pinned_version} install.sh has sha256 {digest}, '
                           f'not the pinned {install_sha256}; set openshell_install_sha256')
    # The package installer starts the gateway immediately using its auto-detected
    # driver.  On an unconfigured VM that service start can fail before Niuu has
    # written the requested driver configuration below, even though installation
    # itself completed successfully.  Validate the installed artifacts instead;
    # the configured gateway readiness check remains the final success condition.
    subprocess.run(['sh',str(installer)],check=False,stdout=subprocess.DEVNULL,
                   env={**os.environ,'OPENSHELL_VERSION':pinned_version})
    installer.unlink(missing_ok=True)
    missing=[name for name in ('openshell','openshell-gateway') if shutil.which(name) is None]
    if missing:
        raise RuntimeError('OpenShell installer did not install: '+', '.join(missing))
    installed=installed_openshell_version()
    if installed != wanted_version:
        raise RuntimeError(f'OpenShell installer left {installed or "an unknown version"}; '
                           f'Niuu requires {pinned_version}')
# OpenShell gives its Podman sandbox explicit CPU limits.  Some guest images
# restrict user@.service to the memory/pids controllers, which makes rootless
# crun reject that sandbox even though ordinary Podman containers work.  This
# is a dedicated session VM, so delegate its controllers to this user manager.
stage='host-cgroup'
uid=os.getuid()
delegate=pathlib.Path(f'/etc/systemd/system/user@{uid}.service.d/90-niuu-openshell.conf')
delegate_text='[Service]\nDelegate=yes\n'
if not delegate.exists() or delegate.read_text()!=delegate_text:
    temporary=pathlib.Path('/tmp/niuu-openshell-user-delegate.conf')
    temporary.write_text(delegate_text)
    run('sudo','-n','install','-D','-m','0644',str(temporary),str(delegate))
    temporary.unlink(missing_ok=True)
    run('sudo','-n','systemctl','daemon-reload')
def delegated_controllers():
    manager_group=subprocess.check_output(
        ['systemctl','show',f'user@{uid}.service','-p','ControlGroup','--value'],text=True
    ).strip()
    return (pathlib.Path('/sys/fs/cgroup')/manager_group.lstrip('/')/
            'cgroup.controllers').read_text().split()
controllers=delegated_controllers()
if 'cpu' not in controllers:
    # Reload alone does not alter an already-running manager's delegation.
    # The SSH session is in its own logind scope, so restarting user@ keeps
    # this setup process alive while recreating the manager with the drop-in.
    run('sudo','-n','systemctl','restart',f'user@{uid}.service')
    for _ in range(10):
        time.sleep(1)
        controllers=delegated_controllers()
        if 'cpu' in controllers:
            break
if 'cpu' not in controllers:
    raise RuntimeError('OpenShell requires delegated CPU cgroup control')
stage='gateway-config'
config=pathlib.Path.home()/'.config/openshell/gateway.toml'
config.parent.mkdir(parents=True,exist_ok=True)
# The sandbox mounts the guest's workspace and home as host binds through its
# driver config; OpenShell cannot label host paths, so admission is off here.
# keep-id maps this host user to the sandbox user, so files the guest writes as
# this user (and secrets readable by its group) belong to the sandbox user.
desired=f'''[openshell]
version = 2

[openshell.gateway]
bind_address = "0.0.0.0:17670"
compute_driver = "podman"

[openshell.drivers.podman]
socket_path = "/run/user/{os.getuid()}/podman/podman.sock"
grpc_endpoint = "https://host.containers.internal:17670"
enable_bind_mounts = true
allow_driver_config = true
userns = "keep-id:uid={sandbox_uid},gid={sandbox_gid}"

[openshell.drivers.podman.resource_admission]
enabled = false
'''
if not config.exists() or config.read_text()!=desired:
    temporary=config.with_name(config.name+'.niuu-tmp')
    temporary.write_text(desired)
    os.chmod(temporary,0o600)
    os.replace(temporary,config)
tls_dir=pathlib.Path.home()/'.local/state/openshell/tls'
server_san='host.containers.internal'
san_marker=tls_dir/'.niuu-server-san'
if not san_marker.exists() or san_marker.read_text()!=server_san:
    subprocess.run(['systemctl','--user','stop','openshell-gateway'],check=False,
                   stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    shutil.rmtree(tls_dir,ignore_errors=True)
    run('openshell-gateway','generate-certs','--output-dir',str(tls_dir),
        '--server-san',server_san)
    san_marker.write_text(server_san)
    os.chmod(san_marker,0o600)
version=subprocess.check_output(['podman','version','--format','{{.Client.Version}}'],text=True).strip()
if int(version.split('.',1)[0]) < 5:
    raise RuntimeError('OpenShell requires Podman 5 or newer')
run('systemctl','--user','enable','--now','podman.socket')
podman_socket=pathlib.Path(f'/run/user/{os.getuid()}/podman/podman.sock')
if not podman_socket.exists():
    raise RuntimeError('OpenShell Podman socket is unavailable')
stage='gateway-start'
run('systemctl','--user','restart','openshell-gateway')
stage='gateway-register'
# Register the CLI with the gateway's current client certificates; a previous
# registration holds copies of certificates regenerated above.
cli_config=pathlib.Path.home()/'.config/openshell'
shutil.rmtree(cli_config/'gateways'/'openshell',ignore_errors=True)
active=cli_config/'active_gateway'
if active.exists() and active.read_text().strip()=='openshell':
    active.unlink()
run('openshell','gateway','add','https://127.0.0.1:17670','--local','--name','openshell')
stage='gateway-ready'
for _ in range(30):
    if gateway_ready():
        break
    time.sleep(1)
else:
    raise RuntimeError('OpenShell gateway did not become ready')
"""
)

_VERIFY_OPENSHELL = (
    r"""
import os, pathlib, re, shutil, subprocess, sys, tomllib
"""
    + _OPENSHELL_VERSION_CHECK
    + r"""
sandbox_uid,sandbox_gid=int(sys.argv[3]),int(sys.argv[4])
for command in ('openshell','openshell-gateway','podman'):
    if shutil.which(command) is None:
        raise RuntimeError('Prepared OpenShell host is missing required software')
installed=installed_openshell_version()
if installed != wanted_version:
    raise RuntimeError(f'Prepared OpenShell host runs {installed or "an unknown version"}; '
                       f'Niuu requires {pinned_version} (set openshell_version to match)')
version=subprocess.check_output(['podman','version','--format','{{.Client.Version}}'],text=True).strip()
if int(version.split('.',1)[0]) < 5:
    raise RuntimeError('Prepared OpenShell host requires Podman 5 or newer')
socket=pathlib.Path(f'/run/user/{os.getuid()}/podman/podman.sock')
if not socket.exists():
    raise RuntimeError('Prepared OpenShell host Podman socket is unavailable')
# The start program relies on these driver settings: host bind mounts through
# driver config, and the host user mapped to the sandbox user.
gateway=tomllib.loads((pathlib.Path.home()/'.config/openshell/gateway.toml').read_text())
podman=gateway.get('openshell',{}).get('drivers',{}).get('podman',{})
required={'enable_bind_mounts':True,'allow_driver_config':True,
          'userns':f'keep-id:uid={sandbox_uid},gid={sandbox_gid}'}
for key,value in required.items():
    if podman.get(key)!=value:
        raise RuntimeError(f'Prepared OpenShell gateway must set [openshell.drivers.podman] '
                           f'{key} = {value!r}')
if podman.get('resource_admission',{}).get('enabled',True):
    raise RuntimeError('Prepared OpenShell gateway must set '
                       '[openshell.drivers.podman.resource_admission] enabled = false')
if not gateway_ready():
    raise RuntimeError('Prepared OpenShell gateway is not registered or not reachable; '
                       'run `openshell gateway add https://127.0.0.1:17670 --local '
                       '--name openshell` as the access principal')
"""
)

_CONFIGURE_PROVIDERS = r"""
import json, os, pathlib, subprocess, sys

providers=json.load(sys.stdin)
for provider in providers:
    name=provider['name']
    existing=subprocess.run(
        ['openshell','provider','get',name],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL
    )
    if existing.returncode == 0:
        continue
    profile=pathlib.Path('/tmp')/(name+'.yaml')
    profile.write_text(provider['profile'])
    os.chmod(profile,0o600)
    try:
        known=subprocess.run(
            ['openshell','provider','profile','export',name],
            stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
        )
        if known.returncode:
            subprocess.run(
                ['openshell','provider','profile','import','--file',str(profile)],
                check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
            )
        environment={**os.environ,provider['credential_env']:provider['credential_value']}
        provider['credential_value']=''
        subprocess.run(
            ['openshell','provider','create','--name',name,'--type',name,
             '--credential',provider['credential_env']],
            check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,env=environment,
        )
        environment[provider['credential_env']]=''
    finally:
        profile.unlink(missing_ok=True)
"""

_START_OPENSHELL = r"""
import base64, json, os, pathlib, re, subprocess, sys
p=json.load(sys.stdin)
name=p['sandbox_name']
stage='lookup'
def report_stage(exc_type,exc_value,traceback):
    print('NIIU_OPEN_SHELL_STAGE:'+stage,file=sys.stderr)
    sys.__excepthook__(exc_type,exc_value,traceback)
sys.excepthook=report_stage
def run(*args, **kwargs):
    return subprocess.run(args,check=True,stdout=subprocess.DEVNULL,**kwargs)
unit=p['workload_unit']
subprocess.run(['systemctl','--user','stop',unit],stdout=subprocess.DEVNULL,
               stderr=subprocess.DEVNULL)
subprocess.run(['systemctl','--user','reset-failed',unit],stdout=subprocess.DEVNULL,
               stderr=subprocess.DEVNULL)
stage='workspace'
root=pathlib.Path('/var/lib/niuu/session')
workspace=root/'workspace'
home=root/'home'
run('sudo','-n','mkdir','-p',str(workspace),str(home))
stage='ownership'
# The gateway maps this user to the sandbox user (userns keep-id). Restore and
# retry paths can replace the ownership while the sandbox record remains, so
# hand the writable mounts back to this user before both create and start.
run('sudo','-n','chown','-R',f'{os.getuid()}:{os.getgid()}',
    str(workspace),str(home))
stage='clone'
# As the Docker runtime does: the session's repository, cloned on the host.
if p['repo'] and not (workspace/'.git').exists():
    args=['git','clone']
    if p['branch']:
        args.extend(['--branch',p['branch']])
    run(*args,'--',p['repo'],str(workspace))
existing=subprocess.run(['openshell','sandbox','get',name],stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL)
if existing.returncode:
    mounts=[
        {'type':'bind','source':str(workspace),
         'target':p['workspace_target'],'read_only':False},
        {'type':'bind','source':str(home),
         'target':p['home_target'],'read_only':False},
    ]
    # The session's guest directories (rendered secrets, ServiceAccount tokens,
    # the Forge session credential), kept fresh by its credential agents.
    for mount in p.get('volume_mounts',[]):
        mounts.append({'type':'bind','source':mount['source'],
                       'target':mount['target'],'read_only':mount['readonly']})
    stage='secret-staging'
    # On tmpfs, outside the session directory that stop archives.
    secret_root=pathlib.Path('/run/niuu/openshell-secrets')
    run('sudo','-n','install','-d','-m','0700','-o',str(os.getuid()),
        '-g',str(os.getgid()),str(secret_root))
    for index,mount in enumerate(p.get('secret_mounts',[])):
        staged=secret_root/str(index)
        # Owned by this user, which the sandbox user is through keep-id.
        run('sudo','-n','install','-m','0640','-o',str(os.getuid()),
            '-g',str(os.getgid()),'--',mount['source'],str(staged))
        mounts.append({'type':'bind','source':str(staged),
                       'target':mount['target'],'read_only':True})
    args=['openshell','sandbox','create','--name',name,
          '--from',p['image'],'--no-tty','--no-auto-providers','--detach']
    for provider in p.get('providers',[]):
        args.extend(['--provider',provider])
    args.extend(['--driver-config-json',json.dumps({'podman':{'mounts':mounts}})])
    for key,value in p['environment'].items():
        args.extend(['--env',key+'='+value])
    runtime_policy=None
    if p.get('policy_content'):
        runtime_policy=pathlib.Path('/tmp')/(name+'-policy.yaml')
        runtime_policy.write_text(p['policy_content'])
        os.chmod(runtime_policy,0o600)
        args.extend(['--policy',str(runtime_policy)])
    elif p.get('policy_file'):
        args.extend(['--policy',p['policy_file']])
    # OpenShell treats the create command as the sandbox's canonical process;
    # it must remain alive while Skuld is launched separately through exec.
    args.extend(['--','sleep','infinity'])
    stage='sandbox-create'
    created=subprocess.run(args,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,text=True)
    if runtime_policy is not None:
        runtime_policy.unlink(missing_ok=True)
    if created.returncode:
        message=created.stderr.lower()
        classifications=(
            ('cli',('unexpected argument','unknown argument','unrecognized option')),
            ('image-pull',('imagepullfailed','manifest unknown','pull image','unauthorized')),
            ('mount',('mount','bind source')),
            ('permissions',('permission denied','operation not permitted')),
            ('callback',('connection refused','deadline exceeded','health check','callback')),
            ('supervisor',('supervisor',)),
            ('podman',('podman',)),
        )
        category=next((label for label,needles in classifications
                       if any(needle in message for needle in needles)),'unknown')
        stage+='-'+category
        diagnostic=created.stderr
        for value in p.get('environment',{}).values():
            if value:
                diagnostic=diagnostic.replace(str(value),'<redacted>')
        diagnostic=re.sub(
            r'(?i)(authorization|bearer|api[_-]?key|token|password|secret)'
            r'(\s*[:=]\s*)\S+',r'\1\2<redacted>',diagnostic
        )
        diagnostic=re.sub(r'[A-Za-z0-9_+/=-]{32,}','<redacted>',diagnostic)
        diagnostic=' '.join(diagnostic.split())[:800]
        diagnostic=''.join(char if 32 <= ord(char) <= 126 else '?' for char in diagnostic)
        if diagnostic:
            encoded=base64.b64encode(diagnostic.encode()).decode()
            print('NIIU_OPEN_SHELL_DETAIL:'+encoded,file=sys.stderr)
        raise RuntimeError('OpenShell sandbox creation failed')
else:
    stage='sandbox-start'
    run('openshell','sandbox','start',name)
stage='workload-start'
run('systemd-run','--user','--unit',unit,'--collect',
    '--property','Restart=on-failure','--property','RestartSec=2s',
    'openshell','sandbox','exec','--name',name,'--no-tty','--',
    *p['sandbox_command'])
stage='forward'
subprocess.run(['openshell','forward','stop',str(p['broker_port'])],
               stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
subprocess.run(['openshell','forward','start',str(p['broker_port']),name,'-d'],
               check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
"""

_STOP_OPENSHELL = r"""
import base64, json, pathlib, subprocess, sys, time
stage='preflight'
def report_stage(exc_type,exc_value,traceback):
    print('NIIU_OPEN_SHELL_STAGE:'+stage,file=sys.stderr)
    sys.__excepthook__(exc_type,exc_value,traceback)
sys.excepthook=report_stage
def classify_failure(stderr):
    diagnostic=(stderr or '').lower()
    categories=(
        ('deadline-exceeded',('deadline exceeded','deadlineexceeded','timed out','timeout')),
        ('transport',('transport error','connection error','connection refused',
                      'connection reset','connection closed','broken pipe','unavailable')),
        ('permission',('permission denied','permissiondenied','unauthenticated','forbidden')),
        ('conflict',('conflict','aborted','failed precondition','failedprecondition')),
    )
    return next((code for code,needles in categories
                 if any(needle in diagnostic for needle in needles)),'unknown')
def report_failure(code,message):
    encoded=base64.b64encode(code.encode()).decode()
    print('NIIU_OPEN_SHELL_DETAIL:'+encoded,file=sys.stderr)
    raise RuntimeError(message)
def bounded_run(argv,**kwargs):
    remaining=deadline-time.monotonic()
    if remaining <= 0:
        raise subprocess.TimeoutExpired(argv,0)
    return subprocess.run(argv,timeout=min(command_timeout,remaining),**kwargs)
def sandbox_absent(name):
    # Pages are bounded by the deletion deadline (bounded_run), not a count.
    page_token=''
    seen_tokens=set()
    while True:
        token_args=['--page-token',page_token] if page_token else []
        inventory=bounded_run(
            ['openshell','sandbox','list','--page-size',str(inventory_page_size),
             *token_args,'--output','json'],capture_output=True,text=True)
        if inventory.returncode != 0:
            return None,classify_failure(inventory.stderr)
        try:
            page=json.loads(inventory.stdout)
        except (TypeError,json.JSONDecodeError):
            return None,'invalid-inventory'
        entries=page.get('sandboxes') if isinstance(page,dict) else None
        next_token=page.get('next_page_token') if isinstance(page,dict) else None
        if not isinstance(entries,list) or not isinstance(next_token,str) or any(
            not isinstance(item,dict) or not isinstance(item.get('name'),str)
            or not item['name'] for item in entries
        ):
            return None,'invalid-inventory'
        if any(item.get('name') == name for item in entries):
            return False,None
        if not next_token:
            return True,None
        if next_token in seen_tokens:
            return None,'invalid-inventory'
        seen_tokens.add(next_token)
        page_token=next_token
allocation=sys.argv[1]
name=sys.argv[2]
unit=sys.argv[4]
marker=pathlib.Path('/var/lib/niuu/session/.allocation')
stage='allocation-marker'
if not marker.exists():
    sys.exit(42)
if marker.read_text()!=allocation:
    raise RuntimeError('Workspace allocation mismatch')
stage='forward-stop'
subprocess.run(['openshell','forward','stop',sys.argv[3]],stdout=subprocess.DEVNULL,
               stderr=subprocess.DEVNULL)
stage='workload-stop'
subprocess.run(['systemctl','--user','stop',unit],stdout=subprocess.DEVNULL,
               stderr=subprocess.DEVNULL)
stage='sandbox-delete'
timeout,poll_interval,command_timeout=map(float,sys.argv[6:9])
inventory_page_size=int(sys.argv[9])
deadline=time.monotonic()+timeout
delete_exit='timeout'
delete_reason='deadline-exceeded'
try:
    deleted=bounded_run(['openshell','sandbox','delete',name],stdout=subprocess.DEVNULL,
                        stderr=subprocess.PIPE,text=True)
    delete_exit=str(deleted.returncode)
    delete_reason=classify_failure(deleted.stderr) if deleted.returncode else 'accepted'
except subprocess.TimeoutExpired:
    # The gateway owns its delete worker even if the CLI times out.
    pass
stage='sandbox-delete-verify'
checks=0
observation='not-checked'
presence='unknown'
while time.monotonic() < deadline:
    checks+=1
    try:
        absent,verify_failure=sandbox_absent(name)
    except subprocess.TimeoutExpired:
        absent,verify_failure=None,'deadline-exceeded'
    if absent is True:
        break
    if absent is False:
        presence='present'
    # Keep the last completed observation when the remaining deadline expires.
    # The separate deadline_exceeded field still reports the timeout.
    if verify_failure != 'deadline-exceeded' or observation == 'not-checked':
        observation=verify_failure or 'present'
    if verify_failure in ('permission','invalid-inventory'):
        break
    remaining=deadline-time.monotonic()
    if remaining > 0:
        time.sleep(min(poll_interval,remaining))
else:
    absent=False
if absent is not True:
    # Only controlled categories and numbers cross the guest diagnostic boundary.
    detail=(f'deletion-unconfirmed; delete_exit={delete_exit}; delete={delete_reason}; '
            f'inventory={observation}; last_presence={presence}; checks={checks}; '
            f'deadline_exceeded={time.monotonic() >= deadline}')
    report_failure(detail,'OpenShell sandbox deletion could not be verified before cleanup')
stage='secret-staging-delete'
subprocess.run(['sudo','-n','rm','-rf','--','/run/niuu/openshell-secrets'],check=True)
for provider in json.loads(sys.argv[5]):
    stage='provider-delete'
    subprocess.run(['openshell','provider','delete',provider],
                   stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    stage='provider-delete-verify'
    remaining=subprocess.run(['openshell','provider','get',provider],
                              stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    if remaining.returncode == 0:
        raise RuntimeError('OpenShell provider credential deletion failed')
    stage='provider-profile-delete'
    subprocess.run(['openshell','provider','profile','delete',provider],
                   stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
"""


class SshOpenShellVmRuntime(SshContainerVmRuntime):
    """Run Skuld in an OpenShell sandbox on the allocated host instead of raw Docker.

    The session's credential delivery and pod sidecars (OpenBao's agent, the
    guest agent) still run in the host's Docker, exactly as for
    ``SshContainerVmRuntime``; Skuld alone runs in the sandbox, which mounts the
    directories they keep fresh at the targets the launch payload names.
    ``host_image`` is the digest-pinned Skuld image those host containers run.

    ``native_credential_providers`` turns ``openshell.credentialMappings`` into
    OpenShell providers, so the sandbox never sees the credential. Turn it off
    when sessions use the VM contributor contract, whose credentials arrive as
    rendered files and whose values carry the same mappings.
    """

    # Each session is an OpenShell sandbox, whose policy is its boundary.
    _separates_slots = False
    # The OpenShell gateway authenticates the clone with its own credential provider.
    _clones_with_integration_token = False

    @property
    def session_runtime(self) -> SessionRuntimeKind | None:
        return SessionRuntimeKind.OPENSHELL

    def __init__(
        self,
        *,
        sandbox_platform_url: str = "",
        policy: str = "",
        host_image: str = "",
        native_credential_providers: bool = True,
        sandbox_delete_timeout_seconds: float = 120,
        sandbox_delete_poll_interval_seconds: float = 2,
        sandbox_delete_command_timeout_seconds: float = 30,
        sandbox_inventory_page_size: int = DEFAULT_SANDBOX_INVENTORY_PAGE_SIZE,
        openshell_version: str = DEFAULT_OPENSHELL_VERSION,
        openshell_install_sha256: str = DEFAULT_OPENSHELL_INSTALL_SHA256,
        sandbox_uid: int = 998,
        sandbox_gid: int = 998,
        sandbox_command: list[str] | tuple[str, ...] = (
            "/usr/local/bin/openshell-run-installed-skuld",
        ),
        **kwargs,
    ):
        super().__init__(**kwargs)
        if min(sandbox_uid, sandbox_gid) < 1 or not sandbox_command:
            raise ValueError("OpenShell sandbox identity and command must be configured")
        if not policy.strip():
            # A sandbox created without a policy never leaves Provisioning
            # (ConfigurationInvalid), so refuse at composition instead.
            raise ValueError("OpenShell sandboxes need a policy: set the runtime's policy YAML")
        if host_image and self._host_prepared and not _DIGEST.search(host_image):
            raise ValueError("Prepared-host runtime requires a digest-pinned host_image")
        deletion_timing = (
            sandbox_delete_timeout_seconds,
            sandbox_delete_poll_interval_seconds,
            sandbox_delete_command_timeout_seconds,
        )
        if any(not math.isfinite(value) or value <= 0 for value in deletion_timing):
            raise ValueError("OpenShell deletion timing must be finite and positive")
        self._sandbox_delete_timing = deletion_timing
        if sandbox_inventory_page_size < 1:
            raise ValueError("sandbox_inventory_page_size must be positive")
        self._sandbox_inventory_page_size = sandbox_inventory_page_size
        if not openshell_version or not openshell_install_sha256:
            raise ValueError(
                "Pin the guest's OpenShell: set openshell_version and "
                "openshell_install_sha256 (the SHA-256 of that release's install.sh)"
            )
        self._openshell_version = openshell_version
        self._openshell_install_sha256 = openshell_install_sha256
        self._sandbox_platform_url = sandbox_platform_url.rstrip("/")
        self._policy = policy
        self._host_image = host_image
        self._native_credential_providers = native_credential_providers
        self._sandbox_uid = sandbox_uid
        self._sandbox_gid = sandbox_gid
        self._sandbox_command = tuple(sandbox_command)
        self._credential_store: CredentialStorePort | None = None

    def configure_credentials(self, credential_store: CredentialStorePort) -> None:
        self._credential_store = credential_store

    def _delivery_image(self) -> str:
        # The sandbox image is not a host image: its default Python is not Niuu's.
        if not self._host_image:
            raise ValueError(
                "This OpenShell VM session needs credential agents on the host; set the "
                "runtime's host_image to the digest-pinned Skuld image"
            )
        return self._host_image

    async def _execute_remote(
        self,
        lease: AllocationRef,
        bootstrap: MachineBootstrap,
        command: str,
        **kwargs,
    ) -> int:
        """Use the injected guest-access port; retain a narrow private-test seam."""
        if not hasattr(self, "_guest_access"):
            return await self._run([*self._ssh(lease, bootstrap), command], **kwargs)
        result = await self._guest_access.execute(
            lease,
            bootstrap,
            command,
            **kwargs,
        )
        return result.exit_code

    @staticmethod
    def _user_python(program: str, *args: str) -> str:
        encoded = base64.b64encode(program.encode()).decode()
        code = f"import base64;exec(base64.b64decode({encoded!r}))"
        return shlex.join(["python3", "-c", code, *args])

    def session_bootstrap(
        self, session: Session, spec: SessionSpec, machine: MachineBootstrap
    ) -> MachineBootstrap:
        bootstrap = super().session_bootstrap(session, spec, machine)
        files = list(bootstrap.files)
        launch_index = next(index for index, item in enumerate(files) if item.path == _LAUNCH)
        payload = json.loads(files[launch_index].content)
        payload["environment"].update(
            {
                "SESSION_ID": str(session.id),
                "WORKSPACE_DIR": _OPEN_SHELL_WORKSPACE,
                "SKULD__SESSION__WORKSPACE_DIR": _OPEN_SHELL_WORKSPACE,
                "SKULD__PERSISTENCE_MOUNT_PATH": _OPEN_SHELL_HOME,
                "HOME": _OPEN_SHELL_HOME,
                "CODEX_HOME": _OPEN_SHELL_CODEX_HOME,
                "CLAUDE_CONFIG_DIR": _OPEN_SHELL_CLAUDE_HOME,
                "SKULD_BOOTSTRAP_FOREGROUND": "true",
            }
        )
        if self._sandbox_platform_url:
            payload["environment"]["SKULD__VOLUNDR_API_URL"] = self._sandbox_platform_url
        payload["openshell_credential_mappings"] = (
            _credential_mappings(spec.values) if self._native_credential_providers else []
        )
        # The sandbox lifecycle runs as the access principal, while session
        # bootstrap files live below a root-owned /etc/niuu.  Carry the
        # policy through the protected launch payload so _START_OPENSHELL
        # can create its short-lived, principal-owned policy file.
        payload["policy_content"] = self._policy
        files[launch_index] = files[launch_index].model_copy(
            update={"content": json.dumps(payload)}
        )
        return bootstrap.model_copy(update={"files": tuple(files)})

    async def _ensure_openshell(self, lease: AllocationRef, bootstrap: MachineBootstrap) -> None:
        program = (
            _VERIFY_OPENSHELL if getattr(self, "_host_prepared", False) else _INSTALL_OPENSHELL
        )
        await self._execute_remote(
            lease,
            bootstrap,
            self._user_python(
                program,
                self._openshell_version,
                self._openshell_install_sha256,
                str(self._sandbox_uid),
                str(self._sandbox_gid),
            ),
            safe_error_prefix=_OPEN_SHELL_ERROR_PREFIX,
            safe_detail_prefix=_OPEN_SHELL_DETAIL_PREFIX,
        )

    async def _prime_sandbox_image(self, lease: AllocationRef, bootstrap: MachineBootstrap) -> None:
        """Pull the sandbox image and build its copy owned by the sandbox user.

        Podman builds that copy the first time an image runs under the gateway's
        keep-id mapping (about a minute for the OpenShell image), and OpenShell's
        sandbox create gives up before it is done; afterwards it is instant.
        """
        if isinstance(lease, SlotLease):
            # A warm spare has no session to report to.
            self._step(lease, "guest_image", "Pulling the sandbox image")
        await self._execute_remote(
            lease, bootstrap, shlex.join(["podman", "pull", "-q", self._image])
        )
        await self._execute_remote(
            lease,
            bootstrap,
            shlex.join(
                [
                    "podman",
                    "run",
                    "--rm",
                    "--userns",
                    f"keep-id:uid={self._sandbox_uid},gid={self._sandbox_gid}",
                    "--entrypoint",
                    "true",
                    self._image,
                ]
            ),
        )

    async def warm(self, lease: ComputeLease, bootstrap: MachineBootstrap) -> None:
        await self.prepare(lease, bootstrap)
        if self._host_image:
            await self._execute_remote(
                lease,
                bootstrap,
                shlex.join(["sudo", "-n", "docker", "pull", self._host_image]),
            )

    async def prepare(self, lease: AllocationRef, bootstrap: MachineBootstrap) -> None:
        await super().prepare(lease, bootstrap)
        await self._ensure_openshell(lease, bootstrap)
        await self._prime_sandbox_image(lease, bootstrap)

    @staticmethod
    def _sandbox_name(lease: AllocationRef) -> str:
        # OpenShell routes sandbox names through a field capped at 19 characters.
        # Keep the allocation-derived name deterministic without sending the full
        # UUID (the previous ``niuu-<uuid>`` form was 41 characters).
        return "niuu-" + lease.id.hex[:14]

    @staticmethod
    def _workload_unit(lease: AllocationRef) -> str:
        return "niuu-skuld-" + str(lease.id)

    async def _configure_native_providers(
        self,
        lease: SlotLease,
        bootstrap: MachineBootstrap,
        payload: dict[str, Any],
    ) -> list[str]:
        mappings = payload.pop("openshell_credential_mappings", [])
        specs = _native_provider_specs(
            str(lease.session_id), {"openshell": {"credentialMappings": mappings}}
        )
        if not specs:
            return []
        if self._policy:
            payload["policy_content"] = _policy_with_native_providers(self._policy, specs)
        if self._credential_store is None:
            raise RuntimeError("SSH OpenShell native providers require a credential store")
        resolved: dict[str, dict[str, str]] = {}
        for spec in specs:
            credential_name = spec["credential_name"]
            if credential_name not in resolved:
                values = await self._credential_store.get_value(
                    "user", lease.owner_id, credential_name
                )
                if values is None:
                    raise RuntimeError(
                        f"Credential {credential_name!r} is unavailable for OpenShell"
                    )
                resolved[credential_name] = values
            value = resolved[credential_name].get(spec["credential_field"])
            if not value:
                raise RuntimeError(
                    f"Credential {credential_name!r} lacks field {spec['credential_field']!r}"
                )
            spec["credential_value"] = value
        try:
            await self._execute_remote(
                lease,
                bootstrap,
                self._user_python(_CONFIGURE_PROVIDERS),
                data=json.dumps(specs).encode(),
            )
        finally:
            for spec in specs:
                spec.pop("credential_value", None)
        return [spec["name"] for spec in specs]

    def _sandbox_mounts(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        """The guest directories the sandbox mounts, at their paths inside the image."""
        return [
            {
                "source": mount["source"],
                "target": str(self._in_image(mount["target"])),
                "readonly": bool(mount.get("readonly", True)),
            }
            for mount in payload.get("volume_mounts", [])
        ]

    async def start(self, lease: SlotLease, bootstrap: MachineBootstrap) -> None:
        session_directory = self._data / str(lease.session_id)
        session_directory.mkdir(mode=0o700, exist_ok=True, parents=True)
        files = [
            item.model_dump()
            for item in bootstrap.files
            if item.path == _LAUNCH
            or item.path == "/etc/niuu/openshell-policy.yaml"
            or item.path.startswith("/etc/niuu/session-secrets/")
        ]
        self._step(lease, "guest_files", "Delivering session files")
        await self._execute_remote(
            lease,
            bootstrap,
            self._python(_SESSION_FILES),
            data=json.dumps(files).encode(),
        )
        archive = session_directory / "session.tar"
        if archive.exists():
            self._step(lease, "guest_restore", "Restoring the workspace")
            with archive.open("rb") as source:
                await self._execute_remote(
                    lease,
                    bootstrap,
                    self._python(
                        _PREPARE, str(lease.id), "restore", json.dumps(self._archive_excludes)
                    ),
                    stdin=source,
                )
        else:
            await self._execute_remote(
                lease,
                bootstrap,
                self._python(_PREPARE, str(lease.id), "empty", json.dumps(self._archive_excludes)),
            )
        self._step(lease, "guest_tunnel", "Opening the tunnel to Forge")
        await self.target(lease, bootstrap)
        payload = json.loads(next(item.content for item in bootstrap.files if item.path == _LAUNCH))
        payload["allocation_id"] = str(lease.id)
        plan = GuestCredentialPlan.from_launch(payload)
        if not plan.empty:
            if self._credential_delivery is None:
                raise ValueError(
                    "This VM session needs delivered credentials; configure "
                    "compute.credential_delivery"
                )
            self._step(lease, "guest_credentials", "Delivering credentials")
            await self._credential_delivery.start(lease, bootstrap, plan, payload, self)
            grants = payload.pop("forge_session_grants", None)
            if grants is not None:
                payload["environment"][FORGE_MCP_GRANTS_ENV] = ",".join(grants)
        if any(
            payload.get(key) for key in ("init_containers", "sidecars", "directories")
        ) or payload.get("metadata_address"):
            self._step(lease, "guest_agents", "Starting the session's credential agents")
            await self._execute_remote(
                lease,
                bootstrap,
                self._python(_START),
                data=json.dumps({**payload, "containers_only": True}).encode(),
            )
        payload["providers"] = await self._configure_native_providers(lease, bootstrap, payload)
        mounts = self._sandbox_mounts(payload)
        payload["policy_content"] = _policy_with_mounts(
            payload["policy_content"],
            [
                *mounts,
                *(
                    {"target": str(self._in_image(item["target"])), "readonly": True}
                    for item in payload.get("secret_mounts", [])
                ),
            ],
        )
        payload.update(
            {
                "sandbox_name": self._sandbox_name(lease),
                "broker_port": self._broker_port,
                "sandbox_command": self._sandbox_command,
                "workload_unit": self._workload_unit(lease),
                "workspace_target": _OPEN_SHELL_WORKSPACE,
                "home_target": _OPEN_SHELL_HOME,
                "volume_mounts": mounts,
            }
        )
        self._step(lease, "guest_skuld", "Starting Skuld in its OpenShell sandbox")
        await self._execute_remote(
            lease,
            bootstrap,
            self._user_python(_START_OPENSHELL),
            data=json.dumps(payload).encode(),
            safe_error_prefix=_OPEN_SHELL_ERROR_PREFIX,
            safe_detail_prefix=_OPEN_SHELL_DETAIL_PREFIX,
        )

    async def stop(self, lease: SlotLease, bootstrap: MachineBootstrap) -> None:
        payload = json.loads(next(item.content for item in bootstrap.files if item.path == _LAUNCH))
        providers = [
            spec["name"]
            for spec in _native_provider_specs(
                str(lease.session_id),
                {
                    "openshell": {
                        "credentialMappings": payload.get("openshell_credential_mappings", [])
                    }
                },
                reject_files=False,
                resolve_targets=False,
            )
        ]
        result = await self._execute_remote(
            lease,
            bootstrap,
            self._user_python(
                _STOP_OPENSHELL,
                str(lease.id),
                self._sandbox_name(lease),
                str(self._broker_port),
                self._workload_unit(lease),
                json.dumps(providers),
                *(str(value) for value in self._sandbox_delete_timing),
                str(self._sandbox_inventory_page_size),
            ),
            expected_exit_codes=(0, 42),
            safe_error_prefix=_OPEN_SHELL_ERROR_PREFIX,
            safe_detail_prefix=_OPEN_SHELL_DETAIL_PREFIX,
        )
        if result != 42 and (payload.get("init_containers") or payload.get("sidecars")):
            # The credential agents outlive Skuld so it can still flush; stop them now.
            await self._execute_remote(
                lease,
                bootstrap,
                self._python(_STOP, str(lease.id), str(self._stop_timeout)),
                expected_exit_codes=(0, 42),
            )
        if self._credential_delivery is not None and lease.session_id is not None:
            await self._credential_delivery.stop(lease, bootstrap)
        if result == 42:
            await self._close_tunnel(str(lease.id))
            return
        if not lease.discard:
            await self._archive_data(lease, bootstrap)
        await self._close_tunnel(str(lease.id))

    async def _archive_data(self, lease: SlotLease, bootstrap: MachineBootstrap) -> None:
        directory = self._data / str(lease.session_id or lease.id)
        directory.mkdir(mode=0o700, exist_ok=True, parents=True)
        descriptor, temporary = tempfile.mkstemp(prefix="session-", suffix=".tar", dir=directory)
        try:
            with os.fdopen(descriptor, "wb") as destination:
                await self._execute_remote(
                    lease,
                    bootstrap,
                    shlex.join(
                        [
                            "sudo",
                            "-n",
                            "tar",
                            "--one-file-system",
                            "--exclude=./.allocation",
                            *[f"--exclude=./{p}" for p in self._archive_excludes],
                            "-C",
                            _REMOTE_DATA,
                            "-cf",
                            "-",
                            ".",
                        ]
                    ),
                    stdout=destination,
                )
                destination.flush()
                os.fsync(destination.fileno())
            os.replace(temporary, directory / "session.tar")
        finally:
            Path(temporary).unlink(missing_ok=True)
