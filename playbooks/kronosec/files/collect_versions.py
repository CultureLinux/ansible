#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Collecte en LECTURE SEULE des versions réellement présentes sur un serveur :
java, php (cli/fpm/cgi), mysql/mariadb (serveur), nginx, node (système, nvm...), kernel.

- stdout : un unique document JSON (schema 1). Les messages vont sur stderr.
- stdlib uniquement, compatible Python 3.6+.
- Rien n'est modifié sur le serveur (aucune installation, aucun refresh de cache).
"""
import argparse
import gzip
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time

SCHEMA = 1
COLLECTOR_VERSION = '1.2'

# Types sélectionnables avec --only (mariadb est un alias de mysql : même binaire, la saveur est détectée à la sonde)
KINDS = ('java', 'php', 'mysql', 'nginx', 'node', 'kernel')

DEFAULT_ROOTS = ['/usr', '/opt', '/srv', '/home', '/root', '/var/www', '/var/lib', '/data', '/app']
PRUNE_NAMES = {'proc', 'sys', 'dev', 'run', 'node_modules', '.git', '.cache', 'site-packages',
               'overlay2', '__pycache__', '.npm', '.m2', '.gradle', 'lost+found'}
PRUNE_ABS = {'/var/lib/docker', '/var/lib/containers', '/var/lib/lxcfs', '/var/lib/mysql',
             '/var/lib/mariadb', '/var/lib/postgresql', '/var/lib/mongodb', '/var/lib/elasticsearch',
             '/var/lib/kubelet', '/var/lib/containerd', '/var/lib/clickhouse', '/var/lib/snapd', '/var/lib/machines'}

PHP_RE = re.compile(r'^php(-fpm|-cgi)?[0-9]*(\.[0-9]+)?$')

WARNINGS = []


def warn(msg):
    WARNINGS.append(msg)
    sys.stderr.write('[collect] %s\n' % msg)


def clean_env():
    env = dict(os.environ)
    for k in ('JAVA_TOOL_OPTIONS', '_JAVA_OPTIONS', 'JDK_JAVA_OPTIONS'):
        env.pop(k, None)
    env['LC_ALL'] = 'C'
    env['LANG'] = 'C'
    return env


ENV = clean_env()


def run(cmd, timeout=20):
    """Retourne (rc, sortie stdout+stderr). Ne lève jamais."""
    try:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             encoding='utf-8', errors='replace', env=ENV)
        try:
            out, _ = p.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            p.kill()
            p.communicate()
            return 124, ''
        return p.returncode, out or ''
    except (OSError, ValueError):
        return 127, ''


def read_file(path, limit=65536):
    try:
        with open(path, 'r', encoding='utf-8', errors='replace') as fh:
            return fh.read(limit)
    except OSError:
        return ''


def read_kv(path):
    data = {}
    for line in read_file(path).splitlines():
        if '=' in line and not line.lstrip().startswith('#'):
            k, v = line.split('=', 1)
            data[k.strip()] = v.strip().strip('"').strip("'")
    return data


def vkey(s):
    """Clé de tri naturelle pour comparer des versions de kernel."""
    return [(0, int(x)) if x.isdigit() else (1, x) for x in re.findall(r'\d+|[A-Za-z]+', s)]


# --------------------------------------------------------------------------- système

def pkg_manager():
    if shutil.which('rpm') and (shutil.which('dnf') or shutil.which('yum') or not shutil.which('dpkg')):
        return 'rpm'
    if shutil.which('dpkg'):
        return 'dpkg'
    if shutil.which('rpm'):
        return 'rpm'
    return None


def host_info():
    osr = read_kv('/etc/os-release')
    rc, virt = run(['systemd-detect-virt'], 5)
    virt = virt.strip().splitlines()[0] if virt.strip() else ''
    if rc == 127:
        virt = ''
    try:
        uptime = int(float(read_file('/proc/uptime').split()[0]))
    except (IndexError, ValueError):
        uptime = None
    return {
        'hostname': socket.gethostname(),
        'fqdn': socket.getfqdn(),
        'os_id': osr.get('ID', ''),
        'os_id_like': osr.get('ID_LIKE', ''),
        'os_version': osr.get('VERSION_ID', ''),
        'os_pretty': osr.get('PRETTY_NAME', ''),
        'arch': os.uname().machine,
        'virt': virt,
        'uptime_s': uptime,
    }


def running_exes():
    """realpath de exécutable -> nb de processus ; + exécutables supprimés (binaire mis à jour sans restart)."""
    live, deleted = {}, {}
    try:
        pids = [p for p in os.listdir('/proc') if p.isdigit()]
    except OSError:
        return live, deleted
    for pid in pids:
        try:
            exe = os.readlink('/proc/%s/exe' % pid)
        except OSError:
            continue
        if exe.endswith(' (deleted)'):
            base = exe[:-len(' (deleted)')]
            deleted.setdefault(base, []).append(int(pid))
        else:
            real = os.path.realpath(exe)
            live[real] = live.get(real, 0) + 1
    return live, deleted


# --------------------------------------------------------------------------- paquets

class Pkg(object):
    def __init__(self, pm):
        self.pm = pm
        self._ver = {}

    def owner(self, *paths):
        """(nom, version) du paquet propriétaire du fichier, sinon (None, None)."""
        for path in paths:
            if self.pm == 'rpm':
                rc, out = run(['rpm', '-qf', '--qf', '%{NAME}\t%{VERSION}-%{RELEASE}\n', path], 15)
                if rc == 0 and '\t' in out:
                    name, ver = out.strip().splitlines()[0].split('\t', 1)
                    return name, ver
            elif self.pm == 'dpkg':
                rc, out = run(['dpkg', '-S', path], 15)
                if rc == 0 and ':' in out:
                    name = out.splitlines()[0].split(':', 1)[0].split(',')[0].strip()
                    name = name.split(':')[0]
                    if name not in self._ver:
                        rc2, v = run(['dpkg-query', '-W', '-f', '${Version}', name], 10)
                        self._ver[name] = v.strip() if rc2 == 0 else None
                    return name, self._ver[name]
        return None, None


CVE_RE = re.compile(r'CVE-\d{4}-\d{4,7}')


def pkg_meta(pm, name, cache):
    """Fournisseur du paquet et CVE citées dans son changelog (correctifs rétroportés par la distribution).
    Lecture seule. Retourne {'pkg_vendor': str|None, 'fixed_cves': [CVE-...]}."""
    if name in cache:
        return cache[name]
    vendor, cves = None, set()
    if pm == 'rpm':
        rc, out = run(['rpm', '-q', '--qf', '%{VENDOR}', name], 15)
        if rc == 0 and out.strip() and out.strip() != '(none)':
            vendor = out.strip().splitlines()[0][:120]
        rc, out = run(['rpm', '-q', '--changelog', name], 60)
        if rc == 0:
            cves = set(CVE_RE.findall(out))
    elif pm == 'dpkg':
        rc, out = run(['dpkg-query', '-W', '-f', '${Maintainer}', name], 10)
        if rc == 0 and out.strip():
            vendor = out.strip()[:120]
        for doc in ('/usr/share/doc/%s/changelog.Debian.gz' % name, '/usr/share/doc/%s/changelog.gz' % name):
            try:
                with gzip.open(doc, 'rt', encoding='utf-8', errors='replace') as fh:
                    cves |= set(CVE_RE.findall(fh.read(4 * 1024 * 1024)))
            except (OSError, EOFError):
                continue
    cache[name] = {'pkg_vendor': vendor, 'fixed_cves': sorted(cves)[:3000]}
    return cache[name]


def pending_updates(pm):
    """Mises à jour en attente d'après le cache de paquets LOCAL (aucun refresh)."""
    allp, sec = set(), set()
    method = None
    if pm == 'dpkg' and shutil.which('apt-get'):
        method = 'apt-get -s dist-upgrade'
        rc, out = run(['apt-get', '-s', '-o', 'Debug::NoLocking=1', 'dist-upgrade'], 120)
        for line in out.splitlines():
            m = re.match(r'^Inst (\S+)(?: \[[^\]]*\])? \((\S+) (.*)\)', line)
            if m:
                allp.add(m.group(1))
                if 'security' in m.group(3).lower():
                    sec.add(m.group(1))
    elif pm == 'rpm':
        tool = shutil.which('dnf') and 'dnf' or (shutil.which('yum') and 'yum') or None
        if tool:
            method = tool + ' check-update / updateinfo'
            rc, out = run([tool, '-q', 'check-update'], 180)
            if rc == 100:
                for line in out.splitlines():
                    if line.startswith('Obsoleting'):
                        break
                    t = line.split()
                    if len(t) >= 3 and '.' in t[0]:
                        allp.add(t[0].rsplit('.', 1)[0])
            sec_cmd = [tool, '-q', 'updateinfo', 'list'] + (['--security'] if tool == 'dnf' else ['security'])
            rc, out = run(sec_cmd, 180)
            for line in out.splitlines():
                t = line.split()
                if len(t) >= 3 and ('/Sec.' in t[1] or 'Security' in t[1]):
                    nvra = t[-1]
                    sec.add(re.sub(r'-[^-]+-[^-]+\.[^.]+$', '', nvra))
    return {'method': method, 'all': sorted(allp), 'security': sorted(sec)}


def pending_state(pkg_name, pend):
    """None | 'normal' | 'security' pour le paquet et sa « famille » (php8.2-*, mariadb-*, ...)."""
    if not pkg_name or not pend:
        return None
    prefix = re.split(r'[-_]', pkg_name)[0]
    def related(name):
        return name == pkg_name or (prefix and name.startswith(prefix + '-')) or (prefix and name.startswith(prefix + '_'))
    if any(related(n) for n in pend['security']):
        return 'security'
    if any(related(n) for n in pend['all']):
        return 'normal'
    return None


# --------------------------------------------------------------------------- découverte

def classify(name):
    if name == 'java':
        return 'java'
    if name in ('mysqld', 'mariadbd'):
        return 'mysql'
    if name in ('node', 'nodejs'):
        return 'node'
    if name == 'nginx':
        return 'nginx'
    if PHP_RE.match(name):
        return 'php'
    return None


def scan(roots, max_depth, only=None):
    found = {}  # (kind, realpath) -> chemin découvert
    seen_roots = set()
    for root in roots:
        root = os.path.realpath(root)
        if root in seen_roots or not os.path.isdir(root):
            continue
        seen_roots.add(root)
        base_depth = root.rstrip('/').count('/')
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            if dirpath.count('/') - base_depth >= max_depth:
                dirnames[:] = []
            dirnames[:] = [d for d in dirnames
                           if d not in PRUNE_NAMES and os.path.join(dirpath, d) not in PRUNE_ABS]
            if os.path.basename(dirpath) not in ('bin', 'sbin'):
                continue
            for fname in filenames:
                kind = classify(fname)
                if not kind or (only and kind not in only):
                    continue
                path = os.path.join(dirpath, fname)
                real = os.path.realpath(path)
                if not (os.path.isfile(real) and os.access(real, os.X_OK)):
                    continue
                if '/jre/bin/' in real and os.path.exists(real.replace('/jre/bin/', '/bin/')):
                    continue  # JDK 8 : jre/bin/java doublonne bin/java
                found.setdefault((kind, real), path)
    return found


# --------------------------------------------------------------------------- sondes

def java_vendor(text):
    t = text.lower()
    if 'temurin' in t or 'adoptium' in t:
        return 'temurin'
    if 'corretto' in t:
        return 'corretto'
    if 'red_hat' in t or 'red hat' in t:
        return 'redhat'
    if 'zulu' in t or 'azul' in t:
        return 'zulu'
    if 'semeru' in t or 'ibm' in t:
        return 'ibm'
    if 'liberica' in t or 'bellsoft' in t:
        return 'liberica'
    if 'microsoft' in t:
        return 'microsoft'
    if 'java(tm)' in t or 'hotspot(tm)' in t:
        return 'oracle'
    if 'oracle' in t:
        return 'oracle-openjdk'
    if any(d in t for d in ('debian', 'ubuntu', 'almalinux', 'rocky', 'centos', 'fedora', 'suse')):
        return 'distro'
    return 'openjdk'


def probe_java(path, real):
    rc, out = run([real, '-version'], 25)
    m = re.search(r'version "([^"]+)"', out)
    if not m:
        return None
    home = os.path.dirname(os.path.dirname(real))
    rel = read_kv(os.path.join(home, 'release')) or read_kv(os.path.join(os.path.dirname(home), 'release'))
    runtime = ''
    for line in out.splitlines():
        if 'Runtime Environment' in line:
            runtime = line.strip()
    implementor = rel.get('IMPLEMENTOR', '')
    return {
        'type': 'java',
        'version': m.group(1),
        'version_full': runtime or out.strip().splitlines()[0],
        'vendor': java_vendor(out + ' ' + implementor),
        'extra': {
            'java_home': home,
            'kind': 'jdk' if os.path.exists(os.path.join(home, 'bin', 'javac')) else 'jre',
            'implementor': implementor,
        },
    }


def probe_php(path, real):
    rc, out = run([real, '-n', '-v'], 20)
    m = re.search(r'PHP\s+(\d+\.\d+\.\d+)\S*\s+\(([^)]+)\)', out)
    if not m:
        return None
    return {
        'type': 'php',
        'version': m.group(1),
        'version_full': next((l.strip() for l in out.splitlines() if l.startswith('PHP ')), out.strip()[:200]),
        'vendor': 'php',
        'extra': {'sapi': m.group(2), 'binary': os.path.basename(real)},
    }


def probe_mysql(path, real):
    rc, out = run([real, '--version'], 20)
    m = re.search(r'Ver\s+(\d+\.\d+\.\d+)(\S*)', out)
    if not m:
        return None
    low = out.lower()
    flavour = 'mariadb' if 'mariadb' in low else 'mysql'
    vendor = 'percona' if 'percona' in low else ('mariadb' if flavour == 'mariadb' else 'oracle')
    return {
        'type': flavour,
        'version': m.group(1),
        'version_full': out.strip().splitlines()[-1][:200],
        'vendor': vendor,
        'extra': {'binary': os.path.basename(real)},
    }


def probe_node(path, real):
    rc, out = run([real, '-v'], 20)
    m = re.search(r'v?(\d+\.\d+\.\d+)', out)
    if not m:
        return None
    extra = {}
    origin = None
    if '/.nvm/versions/node/' in real:
        origin = 'nvm'
        nvm_dir = real.split('/versions/node/')[0]
        extra['nvm_dir'] = nvm_dir
        extra['nvm_user_home'] = os.path.dirname(nvm_dir)
        extra['nvm_default_alias'] = read_file(os.path.join(nvm_dir, 'alias', 'default'), 200).strip()
    elif '/.fnm/' in real or '/fnm/' in real:
        origin = 'fnm'
    return {
        'type': 'node',
        'version': m.group(1),
        'version_full': out.strip()[:100],
        'vendor': 'nodejs',
        'origin': origin,
        'extra': extra,
    }


def probe_nginx(path, real):
    # `nginx -v` écrit sur stderr (fusionné par run()) : "nginx version: nginx/1.26.3"
    rc, out = run([real, '-v'], 20)
    m = re.search(r'nginx/(\d+\.\d+\.\d+)', out)
    if not m:
        return None
    return {
        'type': 'nginx',
        'version': m.group(1),
        'version_full': out.strip().splitlines()[0][:200],
        'vendor': 'nginx',
        'extra': {'binary': os.path.basename(real)},
    }


PROBES = {'java': probe_java, 'php': probe_php, 'mysql': probe_mysql, 'nginx': probe_nginx, 'node': probe_node}


def collect_binaries(pkg, live, roots, max_depth, only=None):
    components = []
    meta_cache = {}
    for (kind, real), path in sorted(scan(roots, max_depth, only).items(), key=lambda kv: kv[0]):
        comp = PROBES[kind](path, real)
        if not comp:
            warn('version illisible : %s' % real)
            continue
        origin = comp.pop('origin', None)
        pname, pver = (None, None)
        if not origin:
            pname, pver = pkg.owner(real, path)
            origin = 'package' if pname else ('snap' if real.startswith('/snap/') else 'manual')
        comp.update({
            'path': path,
            'realpath': real,
            'running': real in live,
            'process_count': live.get(real, 0),
            'origin': origin,
            'package': pname,
            'package_version': pver,
        })
        if pname and comp['type'] != 'kernel':
            comp['extra'].update(pkg_meta(pkg.pm, pname, meta_cache))
        components.append(comp)
    return components


def collect_kernels(pm, pkg):
    rc, release = run(['uname', '-r'], 5)
    running = release.strip() or os.uname().release
    installed = []
    if pm == 'rpm':
        rc, out = run(['rpm', '-q', '--qf', '%{NAME}\t%{VERSION}-%{RELEASE}.%{ARCH}\n', 'kernel-core', 'kernel'], 15)
        for line in out.splitlines():
            parts = line.split('\t')
            if len(parts) == 2:
                installed.append((parts[0], parts[1]))
    elif pm == 'dpkg':
        rc, out = run(['dpkg-query', '-W', '-f', '${Package}\t${db:Status-Abbrev}\n', 'linux-image-[0-9]*'], 15)
        for line in out.splitlines():
            parts = line.split('\t')
            if len(parts) == 2 and parts[1].strip().startswith('ii'):
                installed.append((parts[0], parts[0][len('linux-image-'):]))
    comps = []
    versions = {v for _, v in installed}
    seen = set()
    for name, ver in installed:
        if ver in seen:  # kernel-core et le méta-paquet kernel : même version, une seule entrée
            continue
        seen.add(ver)
        comps.append({'type': 'kernel', 'version': ver, 'version_full': ver, 'vendor': 'distro',
                      'path': None, 'realpath': None, 'running': ver == running, 'process_count': 0,
                      'origin': 'package', 'package': name, 'package_version': ver, 'extra': {}})
    if running not in versions:
        comps.append({'type': 'kernel', 'version': running, 'version_full': running, 'vendor': 'custom',
                      'path': None, 'realpath': None, 'running': True, 'process_count': 0,
                      'origin': 'manual', 'package': None, 'package_version': None, 'extra': {}})
    newest = max((v for _, v in installed), key=vkey) if installed else None
    if os.path.exists('/var/run/reboot-required') or os.path.exists('/run/reboot-required'):
        reboot = True
    else:
        reboot = bool(newest and newest != running and vkey(newest) > vkey(running))
    return running, comps, reboot


# --------------------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--max-depth', type=int, default=7, help='profondeur max du scan (défaut 7)')
    ap.add_argument('--extra-root', action='append', default=[], help='racine supplémentaire à scanner')
    ap.add_argument('--only', default='', help='limiter aux types (séparés par des virgules) : %s ; mariadb = mysql' % ', '.join(KINDS))
    ap.add_argument('--no-updates', action='store_true', help='ne pas interroger apt/dnf (mises à jour en attente)')
    args = ap.parse_args()
    only = {k.strip().lower().replace('mariadb', 'mysql') for k in args.only.split(',') if k.strip()}
    unknown = only - set(KINDS)
    if unknown:
        ap.error('type(s) inconnu(s) pour --only : %s' % ', '.join(sorted(unknown)))

    t0 = time.time()
    if os.geteuid() != 0:
        warn('exécuté sans root : la découverte sera partielle')

    pm = pkg_manager()
    pkg = Pkg(pm)
    live, deleted = running_exes()

    host = host_info()
    components = collect_binaries(pkg, live, DEFAULT_ROOTS + args.extra_root, args.max_depth, only)
    kernel_running, kernels, reboot = collect_kernels(pm, pkg)
    if not only or 'kernel' in only:
        components.extend(kernels)

    pend = {'method': None, 'all': [], 'security': []} if args.no_updates else pending_updates(pm)
    for comp in components:
        comp['update_pending'] = pending_state(comp.get('package'), pend)

    restart = []
    for exe, pids in sorted(deleted.items()):
        kind = classify(os.path.basename(exe))
        if kind and (not only or kind in only):
            restart.append({'kind': kind, 'exe': exe, 'pids': sorted(pids)[:20], 'count': len(pids)})

    host.update({'kernel_running': kernel_running, 'reboot_required': reboot, 'pkg_manager': pm})
    doc = {
        'schema': SCHEMA,
        'collected_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
        'collector': {'version': COLLECTOR_VERSION, 'duration_s': round(time.time() - t0, 1)},
        'host': host,
        'components': components,
        'pending_updates': {'method': pend['method'], 'count_all': len(pend['all']),
                            'count_security': len(pend['security']), 'security': pend['security'][:200]},
        'restart_needed': restart,
        'warnings': WARNINGS,
    }
    sys.stdout.write(json.dumps(doc, sort_keys=True, ensure_ascii=False))
    sys.stdout.write('\n')


if __name__ == '__main__':
    main()
