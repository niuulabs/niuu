"""Programs the darwin host runtime runs on a Mac, as root, over its pinned SSH connection.

Each is passed as a fixed program; whatever a session controls arrives as JSON on stdin or
in an argument. ``INSTALL`` runs under the Mac's own ``python3`` (Apple's 3.9 from the
Command Line Tools), because it is what brings the bundle's Python; every other program
runs under the bundle's own Python.

The layout matches the darwin audit (``host_checks.DARWIN_AUDIT_SH``): user and group
``niuu-slot-0`` with uid ``uid_base``, the session's storage in ``/var/lib/niuu/slots/0``,
what root writes for it in ``/var/run/niuu/slots/0``, and the session's launchd job
``world.niuu.slot.0`` in the system domain.
"""

from __future__ import annotations

from volundr.adapters.outbound.host_session_programs import SLOT_STORAGE
from volundr.adapters.outbound.vm_slot_supervisor import (
    DETAIL_PREFIX,
    DIAGNOSTIC_LIMIT,
    STAGE_PREFIX,
)

#: Fetch the session bundle by digest from its OCI registry and unpack it once per digest.
#: argv: the digest-pinned reference, the bundle root, the layer media type. Anonymous
#: registry pulls only: the bundle is public.
INSTALL = r"""
import hashlib, json, os, pathlib, re, shutil, subprocess, sys, tempfile
reference, cache, media_type = sys.argv[1], pathlib.Path(sys.argv[2]), sys.argv[3]
match = re.match(r'^([^/]+)/(.+)@sha256:([a-f0-9]{64})$', reference)
if not match:
    raise RuntimeError('The session bundle must be pinned by digest: ' + reference)
registry, repository, digest = match.groups()
# A pin may name its tag too (repo:dev-<sha>@sha256:...); the digest is what is fetched.
repository = repository.rsplit(':', 1)[0] if ':' in repository.rsplit('/', 1)[-1] else repository
root = cache / digest
if (root / 'bundle.json').exists():
    sys.exit(0)
cache.mkdir(parents=True, exist_ok=True)
os.chmod(str(cache), 0o755)
work = pathlib.Path(tempfile.mkdtemp(dir=str(cache), prefix='.fetch-'))
def curl(url, token, accept, output):
    headers = ['-H', 'Accept: ' + accept] if accept else []
    if token:
        headers += ['-H', 'Authorization: Bearer ' + token]
    return subprocess.run(['curl', '--silent', '--show-error', '--location', '--retry', '3',
        '--output', str(output), '--write-out', '%{http_code}', '--dump-header',
        str(output) + '.headers', *headers, url], check=True, capture_output=True,
        text=True).stdout.strip()
def token_for(headers):
    # The registry's Bearer challenge names where an anonymous pull token comes from.
    challenge = ''
    for line in headers.read_text().splitlines():
        if line.lower().startswith('www-authenticate:'):
            challenge = line.split(':', 1)[1].strip()
    if not challenge.lower().startswith('bearer '):
        raise RuntimeError('The registry ' + registry + ' asks for no bearer token: ' + challenge)
    fields = dict(re.findall(r'(\w+)="([^"]*)"', challenge))
    query = '&'.join(k + '=' + fields[k] for k in ('service', 'scope') if k in fields)
    out = work / 'token.json'
    status = curl(fields['realm'] + ('?' + query if query else ''), '', '', out)
    if status != '200':
        raise RuntimeError('The registry ' + registry + ' refused an anonymous pull token '
            '(HTTP ' + status + '); the session bundle must be public')
    answer = json.loads(out.read_text())
    return answer.get('token') or answer['access_token']
def fetch(path, accept, expected):
    url = 'https://' + registry + '/v2/' + repository + '/' + path
    out = work / ('blob-' + expected)
    status = curl(url, '', accept, out)
    if status == '401':
        status = curl(url, token_for(pathlib.Path(str(out) + '.headers')), accept, out)
    if status != '200':
        raise RuntimeError('Fetching ' + url + ' answered HTTP ' + status)
    sha = hashlib.sha256()
    with out.open('rb') as data:
        for chunk in iter(lambda: data.read(1 << 20), b''):
            sha.update(chunk)
    if sha.hexdigest() != expected:
        raise RuntimeError('The registry served ' + url + ' with digest ' + sha.hexdigest()
            + ', not ' + expected)
    return out
try:
    manifest = json.loads(fetch('manifests/sha256:' + digest,
        'application/vnd.oci.image.manifest.v1+json', digest).read_text())
    layers = [l for l in manifest.get('layers', []) if l.get('mediaType') == media_type]
    if len(layers) != 1:
        raise RuntimeError(reference + ' holds ' + str(len(layers)) + ' layers of type '
            + media_type + '; a session bundle has exactly one')
    layer = layers[0]['digest'].split(':', 1)[1]
    archive = fetch('blobs/sha256:' + layer, '', layer)
    unpacked = work / 'bundle'
    unpacked.mkdir()
    subprocess.run(['tar', '-xzf', str(archive), '-C', str(unpacked)], check=True)
    os.unlink(str(archive))
    description = json.loads((unpacked / 'bundle.json').read_text())
    platform = 'darwin-' + os.uname().machine
    if description.get('format') != 1 or description.get('platform') != platform:
        raise RuntimeError(reference + ' is a bundle for ' + str(description.get('platform'))
            + ', not ' + platform)
    # Readable by the slot user, writable by root alone.
    subprocess.run(['chown', '-R', '-h', '0:0', str(unpacked)], check=True)
    subprocess.run(['chmod', '-R', 'go-w', str(unpacked)], check=True)
    os.chmod(str(unpacked), 0o755)
    os.rename(str(unpacked), str(root))
except OSError:
    # A concurrent install of the same digest finished first.
    if not (root / 'bundle.json').exists():
        raise
finally:
    shutil.rmtree(str(work), ignore_errors=True)
"""

#: Remove every unpacked bundle but the current one, while no slot's session job is
#: loaded (another slot may run an older bundle). argv: the bundle root, the current digest,
#: the session jobs' label prefix (``world.niuu.slot``).
PRUNE = r"""
import pathlib, shutil, subprocess, sys
cache, current, prefix = pathlib.Path(sys.argv[1]), sys.argv[2], sys.argv[3]
listed = subprocess.run(['launchctl', 'list'], check=True, capture_output=True,
    text=True).stdout.splitlines()[1:]
loaded = [line.split()[-1] for line in listed if line.split()]
if any(label.startswith(prefix + '.') for label in loaded) or not cache.is_dir():
    sys.exit(0)
for entry in cache.iterdir():
    if entry.name != current:
        shutil.rmtree(str(entry))
"""

#: Shared by the slot programs: the slot's processes, launchd jobs and leftovers.
_SLOT_COMMON = (
    "STAGE, DETAIL = "
    + repr(STAGE_PREFIX)
    + ", "
    + repr(DETAIL_PREFIX)
    + "\n"
    + "LIMIT = "
    + repr(DIAGNOSTIC_LIMIT)
    + "\n"
    + r"""
import base64, json, os, pathlib, plistlib, signal, subprocess, sys, time
def report(stage, detail):
    # One printable line, base64 as SshGuestAccess reads it; a longer one says it was cut.
    line = ' '.join(''.join(c if ' ' <= c <= '~' else ' ' for c in detail).split())
    if len(line) > LIMIT:
        line = line[:LIMIT - len(' [truncated]')] + ' [truncated]'
    print(STAGE + stage, file=sys.stderr)
    print(DETAIL + base64.b64encode(line.encode()).decode(), file=sys.stderr)
def fail(stage, detail):
    report(stage, detail)
    sys.exit(1)
def loaded(label):
    return subprocess.run(['launchctl', 'print', 'system/' + label],
        capture_output=True).returncode == 0
def bootout(label, timeout, poll):
    # launchd sends SIGTERM, then SIGKILL after the job's ExitTimeOut.
    if loaded(label):
        subprocess.run(['launchctl', 'bootout', 'system/' + label], capture_output=True)
    deadline = time.monotonic() + timeout
    while loaded(label) and time.monotonic() < deadline:
        time.sleep(poll)
    if loaded(label):
        raise RuntimeError('launchd job ' + label + ' is still loaded after bootout')
def jobs(label):
    # The slot's session job and its agents' jobs (label.<name>), loaded or only on disk,
    # found on the Mac itself: what a lost launch file no longer names still stops.
    listed = subprocess.run(['launchctl', 'list'], check=True, capture_output=True,
        text=True).stdout.splitlines()[1:]
    found = {line.split()[-1] for line in listed if line.split()}
    found = {name for name in found if name == label or name.startswith(label + '.')}
    for plist in pathlib.Path('/Library/LaunchDaemons').glob(label + '*.plist'):
        name = plist.name[:-len('.plist')]
        if name == label or name.startswith(label + '.'):
            found.add(name)
    # The session first, so Skuld can still flush through its agents.
    return sorted(found, key=lambda name: (name != label, name))
def stop_jobs(label, timeout, poll):
    for job in jobs(label):
        bootout(job, timeout, poll)
        pathlib.Path('/Library/LaunchDaemons/' + job + '.plist').unlink(missing_ok=True)
def processes(uid):
    out = subprocess.run(['ps', '-axo', 'uid=,pid='], check=True, capture_output=True,
        text=True).stdout.split()
    return [int(pid) for owner, pid in zip(out[::2], out[1::2]) if int(owner) == uid]
#: What find says of a directory root may not read: TCC keeps some per-user caches from
#: root over SSH unless sshd has Full Disk Access. The slot user cannot write there either.
UNREADABLE = ('Operation not permitted', 'Permission denied')
def find_owned(base, uid, doing, *action):
    # Run action on what uid owns under base (the topmost paths), but not on the folder
    # skeleton macOS keeps for every user (flagged sunlnk: not even root may remove it);
    # what is in the skeleton counts. A directory root may not read is no failure: the
    # darwin audit that follows a slot's end lists anything uid still owns. Any other is.
    r = subprocess.run(['find', base, '-xdev', '-uid', str(uid), '!', '-flags', '+sunlnk',
        '-prune', *action], capture_output=True)
    if r.returncode == 0:
        return r.stdout
    errors = [line for line in r.stderr.decode(errors='replace').splitlines() if line.strip()]
    other = [line for line in errors if not line.rstrip().endswith(UNREADABLE)]
    if other or not errors:
        fail('slot-down', doing + ' what uid ' + str(uid) + ' owns in ' + base + ' failed: '
            + ('; '.join(other) or 'find exited ' + str(r.returncode)))
    return r.stdout
def remove_owned(base, uid):
    find_owned(base, uid, 'removing', '-exec', 'rm', '-rf', '{}', '+')
def shared_files(base, uid):
    # What uid keeps where every user of the Mac may: no archive holds it, so no stop may
    # remove it.
    if not os.path.isdir(base):
        return []
    found = find_owned(base, uid, 'listing', '-print0')
    return sorted(path.decode(errors='replace') for path in found.split(b'\0') if path)
def write_plist(path, job):
    path = pathlib.Path(path)
    temporary = path.with_name('.' + path.name)
    with temporary.open('wb') as out:
        plistlib.dump(job, out)
    os.chmod(str(temporary), 0o644)
    os.chown(str(temporary), 0, 0)
    os.replace(str(temporary), str(path))
"""
)

#: The slot's user, group and directories. argv: ``up`` or ``down``. Stdin: the slot spec.
#: ``down`` ends everything the user ran, removes everything it owned and the user itself,
#: then runs the darwin audit for the slot and fails naming whatever is left. It removes
#: nothing while the user owns files in ``shared_root``: they are in no archive.
SLOT = (
    _SLOT_COMMON
    + r"""
action, s = sys.argv[1], json.load(sys.stdin)
def unforeseen(kind, value, trace):
    # What these commands say names slot paths, users and ids, never a credential.
    report('slot-' + action, kind.__name__ + ': ' + str(value))
sys.excepthook = unforeseen
user, uid = s['name'], s['uid']
def ds(*args, check=True):
    return subprocess.run(['dscl', '.', *args], check=check, capture_output=True, text=True)
def record(kind, name):
    r = ds('-read', '/' + kind + '/' + name, 'UniqueID' if kind == 'Users' else 'PrimaryGroupID',
        check=False)
    if r.returncode:
        return None
    return int(r.stdout.split()[-1])
def directory(path, owner, group, mode):
    path = pathlib.Path(path)
    if path.is_symlink():
        raise RuntimeError(str(path) + ' is a link')
    path.mkdir(parents=True, exist_ok=True)
    os.chown(str(path), owner, group)
    os.chmod(str(path), mode)
if action == 'up':
    for kind in ('Groups', 'Users'):
        existing = record(kind, user)
        if existing is not None and existing != uid:
            fail('slot-up', kind[:-1].lower() + ' ' + user + ' exists with id ' + str(existing)
                + ', not ' + str(uid) + '; remove it or move uid_base')
    taken = ds('-search', '/Users', 'UniqueID', str(uid), check=False).stdout.split()
    if taken and taken[0] != user:
        fail('slot-up', 'uid ' + str(uid) + ' belongs to ' + taken[0] + '; move uid_base')
    if record('Groups', user) is None:
        ds('-create', '/Groups/' + user)
        ds('-create', '/Groups/' + user, 'PrimaryGroupID', str(uid))
        ds('-create', '/Groups/' + user, 'RealName', 'Niuu session slot ' + str(s['slot']))
        ds('-create', '/Groups/' + user, 'Password', '*')
    directory(s['data_root'], 0, 0, 0o755)
    directory(s['session_data'], 0, 0, 0o755)
    directory(s['home'], uid, uid, 0o700)
    if record('Users', user) is None:
        ds('-create', '/Users/' + user)
        for key, value in (('UniqueID', str(uid)), ('PrimaryGroupID', str(uid)),
                ('UserShell', '/bin/zsh'), ('NFSHomeDirectory', s['home']),
                ('RealName', 'Niuu session slot ' + str(s['slot'])), ('Password', '*'),
                ('IsHidden', '1')):
            ds('-create', '/Users/' + user, key, value)
    directory(s['run_root'], 0, uid, 0o750)
    directory(s['tmp'], uid, uid, 0o700)
    subprocess.run(['dscacheutil', '-flushcache'], check=True)
    sys.exit(0)
if action != 'down':
    raise RuntimeError('Unknown slot action ' + action)
timeout, poll = s['stop_timeout'], s['poll']
stop_jobs(s['label'], timeout, poll)
for domain in ('gui/', 'user/'):
    # launchd keeps a user's domain after its last process.
    subprocess.run(['launchctl', 'bootout', domain + str(uid)], capture_output=True)
deadline = time.monotonic() + timeout
while processes(uid) and time.monotonic() < deadline:
    for pid in processes(uid):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    time.sleep(poll)
left = processes(uid)
if left:
    fail('slot-down', 'processes ' + ', '.join(map(str, left)) + ' of uid ' + str(uid)
        + ' survived SIGKILL')
kept = shared_files(s['shared_root'], uid)
if kept:
    fail('slot-down', 'uid ' + str(uid) + ' owns files no archive holds, so the slot was not '
        'removed: ' + ', '.join(kept))
ipcs = subprocess.run(['ipcs', '-a'], check=True, capture_output=True, text=True).stdout
for line in ipcs.splitlines():
    fields = line.split()
    if len(fields) >= 8 and fields[0] in ('m', 'q', 's') and (
            user in fields[4:8] or str(uid) in fields[4:8]):
        subprocess.run(['ipcrm', '-' + fields[0], fields[1]], check=True)
pathlib.Path('/private/var/at/tabs/' + user).unlink(missing_ok=True)
for path in ('/nix/var/nix/profiles/per-user/' + user, '/nix/var/nix/gcroots/per-user/' + user):
    subprocess.run(['rm', '-rf', path], check=True)
for link in s['links']:
    path = pathlib.Path(link)
    if path.is_symlink():
        path.unlink()
for base in ('/private/tmp', '/private/var/tmp', '/private/var/folders'):
    # Per-user temporary directories and caches outlive the user.
    if os.path.isdir(base):
        remove_owned(base, uid)
for path in (s['data_root'], s['run_root'], s['state_root']):
    subprocess.run(['rm', '-rf', path], check=True)
if s['metadata_address']:
    shown = subprocess.run(['ifconfig', 'lo0', 'inet'], check=True, capture_output=True,
        text=True).stdout
    if ' ' + s['metadata_address'] + ' ' in shown:
        subprocess.run(['ifconfig', 'lo0', '-alias', s['metadata_address']], check=True)
if record('Users', user) is not None:
    ds('-delete', '/Users/' + user)
if record('Groups', user) is not None:
    ds('-delete', '/Groups/' + user)
subprocess.run(['dscacheutil', '-flushcache'], check=True)
audit = subprocess.run(['sh', '-s', '--', str(s['uid_base']), str(s['slot'] + 1), '', '0',
    'check', str(s['slot'])],
    input=s['audit'], check=True, capture_output=True, text=True).stdout
findings = [line[len('finding '):] for line in audit.splitlines() if line.startswith('finding ')]
if findings:
    fail('slot-down', '; '.join(findings))
"""
)

#: Start (or keep) the slot's session. Stdin: the placed launch payload with its ``darwin``
#: section. Runs the native init containers, loads the sidecars and the session as launchd
#: jobs, and exits 0 once the session's process runs.
START = (
    _SLOT_COMMON
    + SLOT_STORAGE
    + r"""
import shutil
# A failure names its step and a reason this program wrote: a failed command's exit
# code, never its output or arguments. Anything unforeseen names its step and type.
stage = ['payload']
def unforeseen(kind, value, trace):
    report('host-' + stage[0], kind.__name__ + ' while starting the session; its details '
        'stay on the Mac')
sys.excepthook = unforeseen
p = json.load(sys.stdin)
s, d = p['slot'], p['darwin']
uid, label = s['uid'], d['label']
def running():
    shown = subprocess.run(['launchctl', 'print', 'system/' + label], capture_output=True,
        text=True)
    if shown.returncode:
        return None
    for line in shown.stdout.splitlines():
        key, _, value = line.strip().partition(' = ')
        if key == 'pid' and value.isdigit():
            return int(value)
    return None
if loaded(label):
    if not p.get('relaunch') and running():
        sys.exit(0)
    # A new launch replaced the Forge session credential the running broker read.
    bootout(label, d['stop_timeout'], d['poll'])
stage[0] = 'mounts'
for item in p.get('directories', []):
    # Written by root and the Forge's agents, read by the session (its group); a volume the
    # session writes to is its group's too.
    path = pathlib.Path(item['path'])
    if path.is_symlink():
        fail('host-mounts', str(path) + ' is a link')
    path.mkdir(parents=True, exist_ok=True)
    os.chown(str(path), 0, uid)
    os.chmod(str(path), int(item['mode'], 8))
if d['nix']:
    stage[0] = 'nix'
    try:
        require_nix('Mac')
    except RuntimeError as exc:
        fail('host-nix', str(exc))
stage[0] = 'mounts'
address = p.get('metadata_address')
if address:
    shown = subprocess.run(['ifconfig', 'lo0', 'inet'], check=True, capture_output=True,
        text=True).stdout
    if ' ' + address + ' ' not in shown:
        subprocess.run(['ifconfig', 'lo0', 'alias', address, 'netmask', '255.255.255.255'],
            check=True)
for item in d['links']:
    # Paths the session's tools read at fixed places outside its storage (a workload token
    # under /var/run/secrets): a link of root's to what the session would see mounted.
    link = pathlib.Path(item['target'])
    if link.is_symlink() and os.readlink(str(link)) == item['source']:
        continue
    if os.path.lexists(str(link)):
        fail('host-mounts', str(link) + ' exists on this Mac; the session expects its own there')
    link.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(item['source'], str(link))
state = pathlib.Path(d['state_root'])
state.mkdir(parents=True, exist_ok=True)
os.chmod(str(state), 0o700)
logs = pathlib.Path(d['log_root'])
logs.mkdir(parents=True, exist_ok=True)
os.chmod(str(logs), 0o700)
stage[0] = 'agents'
def native(c):
    environment = {'PATH': d['native_path'], 'HOME': d['agent_home'], 'TMPDIR': d['agent_tmp'],
        **c['environment']}
    command = c['command'] + c['args']
    # launchd runs ProgramArguments[0] as given, never searching the job's own PATH (a
    # bare name exits 78, EX_CONFIG, on every relaunch): name the program by its path.
    program = command[0] if '/' in command[0] else shutil.which(command[0],
        path=environment['PATH'])
    if not program or not os.access(program, os.X_OK):
        fail('host-agents', 'Agent ' + c['name'] + ' runs ' + command[0] + ', which is not an '
            'executable on its PATH (' + environment['PATH'] + ') on this Mac')
    return [program, *command[1:]], environment
def job(name):
    # launchd's view of a loaded job: its pid while it runs, and its last exit code.
    shown = subprocess.run(['launchctl', 'print', 'system/' + name], capture_output=True,
        text=True)
    pid, code = None, None
    for line in shown.stdout.splitlines():
        key, _, value = line.strip().partition(' = ')
        if key == 'pid' and value.isdigit():
            pid = int(value)
        elif key == 'last exit code':
            code = value
    return pid, code
pathlib.Path(d['agent_home']).mkdir(parents=True, exist_ok=True)
pathlib.Path(d['agent_tmp']).mkdir(parents=True, exist_ok=True)
for c in p.get('init_containers', []):
    command, environment = native(c)
    with open(str(logs / (c['name'] + '.log')), 'ab') as log:
        result = subprocess.run(command, env=environment, cwd='/', stdout=log, stderr=log)
    if result.returncode:
        fail('host-agents', 'Init container ' + c['name'] + ' exited with status '
            + str(result.returncode) + '; see ' + str(logs / (c['name'] + '.log')) + ' on the Mac')
for c in p.get('sidecars', []):
    sidecar = label + '.' + c['name']
    if loaded(sidecar):
        if job(sidecar)[0]:
            continue
        # Loaded but not running (an earlier start's job that could not run): replace it.
        bootout(sidecar, d['stop_timeout'], d['poll'])
    command, environment = native(c)
    plist = '/Library/LaunchDaemons/' + sidecar + '.plist'
    write_plist(plist, {
        'Label': sidecar, 'ProgramArguments': command, 'EnvironmentVariables': environment,
        'WorkingDirectory': '/', 'RunAtLoad': True, 'KeepAlive': True,
        'ExitTimeOut': d['stop_timeout'],
        'StandardOutPath': str(logs / (c['name'] + '.log')),
        'StandardErrorPath': str(logs / (c['name'] + '.log')),
    })
    subprocess.run(['launchctl', 'bootstrap', 'system', plist], check=True)
    # A job launchd cannot run is relaunched forever without a word; the session would
    # start without it (the credential agent: its tokens would never be refreshed).
    deadline = time.monotonic() + d['start_timeout']
    while not job(sidecar)[0] and time.monotonic() < deadline:
        time.sleep(d['poll'])
    pid, code = job(sidecar)
    if not pid:
        fail('host-agents', 'Agent ' + c['name'] + ' is not running ' + str(d['start_timeout'])
            + 's after it was loaded (launchd last exit code: ' + str(code) + '); see '
            + str(logs / (c['name'] + '.log')) + ' on the Mac, or raise '
            'compute.runtime.kwargs.session_start_timeout_seconds')
# After the agents, as on Linux: the init containers render the session's secrets,
# the integration's Git token among them, which the clone reads.
stage[0] = 'workspace'
root = pathlib.Path(s['data_root'])
g, git = p.get('git'), None
try:
    if g and p['repo']:
        # Forge placed the token's rendered file and the session's view of it on the Mac.
        git = integration_git(g, p['repo'], pathlib.Path(g['token_source']), g['token_file'])
    workspace, home = prepare_storage(root, s['marker'], uid, p['repo'], p['branch'], (), git)
except subprocess.CalledProcessError as exc:
    if exc.cmd[0] != 'git':
        step = 'giving the slot its storage (' + exc.cmd[0] + ')'
    elif 'clone' in exc.cmd:
        step = "git clone of the session's repository"
    else:
        step = "configuring the cloned repository's Git credential"
    fail('host-workspace', step + ' exited ' + str(exc.returncode))
except (RuntimeError, OSError) as exc:
    fail('host-workspace', str(exc))
stage[0] = 'launch'
spec = state / 'session.json'
fd = os.open(str(spec), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, 'w') as out:
    json.dump({'uid': uid, 'workdir': str(workspace), 'boot': d['boot'],
        'environment': p['environment'], 'log': str(logs / 'skuld.log')}, out)
init = state / 'init.py'
init.write_text(d['init'])
os.chmod(str(init), 0o600)
plist = '/Library/LaunchDaemons/' + label + '.plist'
write_plist(plist, {
    'Label': label, 'ProgramArguments': [d['python'], '-I', str(init), str(spec)],
    'WorkingDirectory': '/', 'RunAtLoad': True, 'KeepAlive': False,
    'ExitTimeOut': d['stop_timeout'], 'ProcessType': 'Interactive',
})
subprocess.run(['launchctl', 'bootstrap', 'system', plist], check=True)
deadline = time.monotonic() + d['start_timeout']
while not running() and time.monotonic() < deadline:
    time.sleep(d['poll'])
if not running():
    fail('host-launch', 'The session did not start within %gs; raise '
        'compute.runtime.kwargs.session_start_timeout_seconds or see %s on the Mac'
        % (d['start_timeout'], logs / 'skuld.log'))
"""
)

#: The session job's program, run by launchd as root: opens Skuld's log as root, then becomes
#: the slot's user and runs the boot script. argv: the spec root wrote for it.
INIT = r"""
import json, os, sys
spec = json.load(open(sys.argv[1]))
log = os.open(spec['log'], os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
os.dup2(log, 1)
os.dup2(log, 2)
os.close(log)
uid = spec['uid']
os.setgroups([uid])
os.setgid(uid)
os.setuid(uid)
os.umask(0o022)
os.chdir(spec['workdir'])
os.execve('/bin/sh', ['/bin/sh', '-c', spec['boot']], spec['environment'])
"""

#: Print, as a JSON list, what the slot's user owns in the Mac's shared folder. argv: the
#: folder, the uid.
SHARED_FILES = (
    _SLOT_COMMON
    + r"""
print(json.dumps(shared_files(sys.argv[1], int(sys.argv[2]))))
"""
)

#: Print ``true`` when the Mac lost what ``START`` launched the slot's session from while its
#: storage is still there. macOS clears /var/run at every boot, and with it the session job's
#: spec and program: launchd then runs the job once and it fails. Only ``STOP`` removes the
#: spec otherwise. argv: the slot's state root, its storage, its marker.
LAUNCH_LOST = r"""
import json, pathlib, sys
state, data, marker = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2]), sys.argv[3]
found = data / '.allocation'
if not found.exists():
    raise RuntimeError('Session storage was not prepared')
if found.read_text() != marker:
    raise RuntimeError('Workspace allocation mismatch')
print(json.dumps(not (state / 'session.json').exists()))
"""

#: Stop the slot's session and its sidecars. argv: the stop spec (JSON). Exit 42: the
#: session was cancelled before its storage was prepared.
STOP = (
    _SLOT_COMMON
    + r"""
def unforeseen(kind, value, trace):
    report('host-stop', kind.__name__ + ' while stopping the session: ' + str(value))
sys.excepthook = unforeseen
h = json.loads(sys.argv[1])
stop_jobs(h['label'], h['stop_timeout'], h['poll'])
pathlib.Path(h['state_root'], 'session.json').unlink(missing_ok=True)
marker = pathlib.Path(h['data_root']) / '.allocation'
if not marker.exists():
    sys.exit(42)
if marker.read_text() != h['marker']:
    raise RuntimeError('Workspace allocation mismatch')
"""
)

#: Exit status of ``ARCHIVE`` when it left out files root may not read; ``report`` names them.
ARCHIVE_SKIPPED = 43

#: Archive the slot's storage as root, to stdout. argv: the archive spec (JSON): ``root``,
#: ``excludes`` (paths relative to it) and ``report`` (a root-only file). macOS keeps some
#: per-user files from root itself: TCC-guarded app containers and data vaults that root
#: over SSH may not open (bsdtar fails the whole archive on them). Those are left out and
#: listed in ``report``, and the program exits ``ARCHIVE_SKIPPED`` so the runtime reports
#: them; anything else tar cannot archive fails the stop with tar's own words.
#: With ``measure`` set it archives nothing and prints ``{"bytes": n}``: at least how
#: large the archive is (a 512-byte header per entry, contents in 512-byte blocks).
ARCHIVE = (
    _SLOT_COMMON
    + "SKIPPED = "
    + repr(ARCHIVE_SKIPPED)
    + "\n"
    + r"""
import stat, tempfile
def unforeseen(kind, value, trace):
    report('host-archive', kind.__name__ + ' while archiving the session: ' + str(value))
sys.excepthook = unforeseen
a = json.loads(sys.argv[1])
root = a['root']
excluded = {'./' + p for p in a['excludes']}
device = os.lstat(root).st_dev
names, unreadable = ['.'], []
pending = ['.']
# tar's own layout: a header block per entry, contents in whole blocks, two end blocks.
size = 512 + 1024
while pending:
    relative = pending.pop()
    try:
        entries = sorted(os.listdir(os.path.join(root, relative)))
    except PermissionError:
        unreadable.append(relative)
        names.remove(relative)
        continue
    for entry in entries:
        child = relative + '/' + entry
        if child in excluded:
            continue
        path = os.path.join(root, child)
        info = os.lstat(path)
        if stat.S_ISREG(info.st_mode):
            try:
                os.close(os.open(path, os.O_RDONLY | os.O_NONBLOCK))
            except PermissionError:
                unreadable.append(child)
                continue
            size += -(-info.st_size // 512) * 512
        size += 512
        names.append(child)
        # tar --one-file-system: a mount point is archived, not what is mounted on it.
        if stat.S_ISDIR(info.st_mode) and info.st_dev == device:
            pending.append(child)
if a.get('measure'):
    print(json.dumps({'bytes': size}))
    sys.exit(0)
with tempfile.NamedTemporaryFile(prefix='niuu-archive-') as listed:
    listed.write(b''.join(name.encode('utf-8', 'surrogateescape') + b'\0' for name in names))
    listed.flush()
    sys.stdout.flush()
    result = subprocess.run(['tar', '-c', '-f', '-', '--no-recursion', '--null', '-T', listed.name],
        cwd=root, stdout=sys.stdout.buffer, stderr=subprocess.PIPE)
if result.returncode:
    errors = [line for line in result.stderr.decode(errors='replace').splitlines()
        if line.strip() and 'Error exit delayed' not in line]
    fail('host-archive', 'tar exited with status ' + str(result.returncode) + ' archiving '
        + root + ': ' + '; '.join(errors))
if unreadable:
    report_path = pathlib.Path(a['report'])
    report_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(report_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as out:
        json.dump(sorted(unreadable), out)
    sys.exit(SKIPPED)
"""
)

#: Print the report ``ARCHIVE`` left (argv: its path) and remove it.
ARCHIVE_REPORT = r"""
import pathlib, sys
path = pathlib.Path(sys.argv[1])
sys.stdout.write(path.read_text())
path.unlink()
"""
