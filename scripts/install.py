"""Install a skill and its catalog dependencies without running skill code."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import release_approval
import configure_hub
import events_install

ROOT = Path(__file__).resolve().parents[1]
RECEIPT = '.skills-equipe-install.json'


def mark(name):
    match = re.fullmatch(r'(.+)-mk([0-9]+)', name)
    return (match[1], int(match[2])) if match else (name, 0)


def latest_entries(entries):
    latest = {}
    for entry in entries:
        family, version = mark(entry.get('name', entry['id']))
        if family not in latest or version > mark(latest[family].get('name', latest[family]['id']))[1]:
            latest[family] = entry
    return list(latest.values())


def hashes(folder):
    files = {}
    for path in sorted(folder.rglob('*')):
        if path.is_symlink() or not path.resolve().is_relative_to(folder.resolve()):
            raise ValueError('A pasta da skill contém um atalho ou caminho externo.')
        if path.is_file() and path.name != RECEIPT:
            files[path.relative_to(folder).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return files


def migration_paths(destination, target, update):
    family, version = mark(target.name)
    roots = {destination}
    home = destination.parent.parent
    if destination in (home / '.agents/skills', home / '.codex/skills'):
        roots.update((home / '.agents/skills', home / '.codex/skills'))
    old = []
    for root in sorted(roots):
        if not root.is_dir():
            continue
        for path in sorted(root.iterdir()):
            old_family, old_version = mark(path.name)
            if old_family != family or path == target or not (path / 'SKILL.md').is_file():
                continue
            if old_version >= version:
                raise ValueError('Já existe uma versão igual ou mais nova da família: ' + path.name)
            if not update or path.resolve() != path or not (path / RECEIPT).is_file():
                raise ValueError('Versão anterior requer conciliação local: ' + path.name)
            old.append(path)
    if len(roots) > 1:
        aliases = home / '.claude/skills'
        if aliases.is_dir():
            for alias in aliases.iterdir():
                if mark(alias.name)[0] != family or not (alias / 'SKILL.md').is_file():
                    continue
                if alias.resolve() not in [target, *old]:
                    raise ValueError('A família tem outra skill ativa no Claude: ' + alias.name)
    return old


def merge_skill_markdown(path, source, receipt, previous):
    base = receipt.get('base_markdown')
    if not isinstance(base, str) or hashlib.sha256(base.encode('utf-8')).hexdigest() != previous:
        return None
    with tempfile.TemporaryDirectory() as temporary:
        base_path = Path(temporary) / 'base.md'
        base_path.write_bytes(base.encode('utf-8'))
        result = subprocess.run(
            ['git', 'merge-file', '-p', str(path), str(base_path), str(source)],
            capture_output=True, check=False,
        )
    return result.stdout if result.returncode == 0 else None


def merge_files(entry, source, target, old):
    """Merge file changes against the recorded base, keeping the approved upstream hash separate."""
    incoming = entry['files']
    payload = {relative: source / relative for relative in incoming}
    expected = dict(incoming)
    originals = {path: hashes(path) for path in old}
    if target.exists():
        originals[target] = hashes(target)
    edited = []
    for path in old:
        receipt = json.loads((path / RECEIPT).read_text(encoding='utf-8'))
        base = receipt['files']
        actual = originals[path]
        if actual != base:
            edited.append((path, receipt, actual))
    if len(edited) > 1 or (edited and target in originals and originals[target] != incoming):
        raise ValueError('Há alterações em mais de uma versão da família. Faça a conciliação local.')
    for path, receipt, actual in edited:
        base = receipt['files']
        for relative in sorted(base.keys() | actual.keys()):
            local = actual.get(relative)
            previous = base.get(relative)
            remote = incoming.get(relative)
            if local == previous or local == remote:
                continue
            if remote != previous:
                if relative == 'SKILL.md' and local and remote:
                    merged = merge_skill_markdown(path / relative, source / relative, receipt, previous)
                    if merged is not None:
                        name_line = re.search(rb'(?m)^name:\s*([^\r\n]+)', merged)
                        if name_line and name_line[1].strip(b' "' + bytes([39])) == entry['name'].encode('ascii'):
                            payload[relative] = merged
                            expected[relative] = hashlib.sha256(merged).hexdigest()
                            continue
                raise ValueError('Conflito de merge em ' + path.name + '/' + relative)
            if local is None:
                payload.pop(relative, None)
                expected.pop(relative, None)
            else:
                payload[relative] = path / relative
                expected[relative] = local
    if 'SKILL.md' not in expected:
        raise ValueError('O merge precisa preservar o SKILL.md.')
    return payload, expected, originals


def resolve_group(identifier, catalog, aliases, include_dependencies=True):
    entries = {e['id']: e for e in catalog['skills']}
    current = {mark(e.get('name', e['id']))[0]: e['id'] for e in latest_entries(entries.values())}
    identifier = aliases.get(identifier, identifier)
    if identifier not in entries:
        raise ValueError('Escolha um identificador com --list.')
    visited, result = set(), []

    def visit(name, direct=False):
        name = aliases.get(name, name)
        if name not in entries:
            raise ValueError('Dependência ausente no catálogo: ' + name)
        name = current[mark(entries[name].get('name', name))[0]]
        if name in visited:
            return
        visited.add(name)
        entry = entries[name]
        if entry.get('builtin') and not direct:
            return
        if include_dependencies:
            for dependency in entry.get('dependencies', []):
                visit(dependency)
        result.append(entry)

    visit(identifier, True)
    return result


def preflight(entries, destination, update):
    entries = latest_entries(entries)
    release_approval.require(entries, ROOT / 'skill-approvals.json')
    destination = destination.expanduser().resolve()
    actions = []
    for entry in entries:
        if not entry['valid_metadata']:
            raise ValueError('Metadados incompletos: ' + entry['id'])
        source = (ROOT / entry['path']).resolve()
        if not source.is_relative_to((ROOT / 'skills').resolve()):
            raise ValueError('Caminho de origem inválido.')
        if hashes(source) != entry['files']:
            raise ValueError('A cópia do repositório foi alterada: ' + entry['id'])
        name = entry['name']
        if not name or any(c not in 'abcdefghijklmnopqrstuvwxyz0123456789-_' for c in name.lower()):
            raise ValueError('Nome da skill exige revisão: ' + entry['id'])
        target = destination / name
        if target.resolve() != target:
            raise ValueError('Caminho de destino inválido.')
        old = migration_paths(destination, target, update)
        if target.exists():
            actual = hashes(target)
            if actual == entry['files'] and not old:
                continue
            receipt_path = target / RECEIPT
            if actual != entry['files'] and (not update or not receipt_path.exists()):
                raise ValueError('O destino já existe e difere da biblioteca: ' + name + '. Nada foi sobrescrito.')
            if actual != entry['files']:
                receipt = json.loads(receipt_path.read_text(encoding='utf-8'))
                if receipt['files'] == entry['files'] and receipt.get('installed_files') == actual and not old:
                    continue
                if actual != receipt['files']:
                    raise ValueError('Há alterações locais em ' + name + '. Preserve-as antes de atualizar.')
        for relative in entry['files']:
            if not (target / relative).resolve().is_relative_to(target):
                raise ValueError('Arquivo fora do destino da skill.')
        payload, expected, originals = merge_files(entry, source, target, old)
        actions.append((entry, target, payload, expected, originals))
    return actions


def install_action(action, archive_root, manifest):
    entry, target, payload, expected, originals = action
    archive = archive_root / uuid.uuid4().hex
    stage = archive / 'stage'
    stage.mkdir(parents=True)
    for relative, source in payload.items():
        output = stage / relative
        output.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(source, bytes):
            output.write_bytes(source)
        else:
            shutil.copy2(source, output)
    if hashes(stage) != expected:
        raise ValueError('Falha na verificação da instalação: ' + entry['id'])
    approval = release_approval.filtered(manifest, [entry])['approvals'][0]
    receipt = {'id': entry['id'], 'sha256': entry['sha256'], 'files': entry['files'], 'approval': approval}
    approved_skill = (ROOT / entry['path'] / 'SKILL.md').read_bytes()
    if len(approved_skill) <= 256 * 1024:
        receipt['base_markdown'] = approved_skill.decode('utf-8')
    if expected != entry['files']:
        receipt['installed_files'] = expected
    (stage / RECEIPT).write_text(json.dumps(receipt, indent=2) + '\n', encoding='utf-8')
    home = target.parent.parent.parent
    standard = target.parent in (home / '.agents/skills', home / '.codex/skills')
    moves = []
    for index, (path, baseline) in enumerate(originals.items()):
        if hashes(path) != baseline:
            raise ValueError('Uma versão da skill mudou durante a instalação: ' + path.name)
        if standard and path != target:
            alias = home / '.claude/skills' / path.name
            if os.path.lexists(alias) and alias.resolve() == path:
                moves.append((alias, archive / f'alias-{index}'))
        moves.append((path, archive / f'version-{index}' / path.name))
    target.parent.mkdir(parents=True, exist_ok=True)
    completed = []
    try:
        for source, backup in moves:
            backup.parent.mkdir(parents=True, exist_ok=True)
            source.rename(backup)
            completed.append((source, backup))
        if os.path.lexists(target):
            raise ValueError('O destino já existe: ' + target.name)
        stage.rename(target)
    except Exception:
        for source, backup in reversed(completed):
            backup.rename(source)
        raise


def install_group(entries, destination, update=False):
    # All destinations are checked before the first file is written.
    destination = destination.expanduser().resolve()
    archive_root = destination.parent / '.skill-history'
    if destination.parent.name in ('.agents', '.codex') and destination.name == 'skills':
        archive_root = destination.parent.parent / '.agents/.skill-history'
    if archive_root.resolve() != archive_root:
        raise ValueError('O arquivo de versões aponta para outro local.')
    with configure_hub.locked(archive_root):
        actions = preflight(entries, destination, update)
        manifest = release_approval.read_manifest(ROOT / 'skill-approvals.json')
        for action in actions:
            install_action(action, archive_root, manifest)
    return [action[0]['id'] for action in actions]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('id', nargs='?')
    parser.add_argument('--list', action='store_true')
    parser.add_argument('--dest', type=Path)
    parser.add_argument('--profile-home', type=Path, default=Path.home(), help='Perfil local para configurar Codex e Claude juntos.')
    parser.add_argument('--no-shared-context', action='store_true', help='Instala apenas os arquivos, sem configurar o perfil.')
    parser.add_argument('--enable-events', action='store_true', help='Windows: enroll the persistent receiver with a one-use invitation.')
    parser.add_argument('--update', action='store_true')
    parser.add_argument('--all', action='store_true', help='Instala todas as skills deste repositório.')
    parser.add_argument('--no-deps', action='store_true')
    args = parser.parse_args()
    if args.dest is None:
        args.dest = args.profile_home / '.agents' / 'skills'
    catalog = json.loads((ROOT / 'catalog.json').read_text(encoding='utf-8'))
    policy_path = ROOT / 'collection-policy.json'
    policy = json.loads(policy_path.read_text(encoding='utf-8')) if policy_path.exists() else {}
    if args.list:
        for entry in catalog['skills']:
            print(entry['id'] + '\t' + entry['category'])
        return 0
    if args.all:
        if args.id:
            parser.error('Use --all ou um identificador, não ambos.')
        entries = latest_entries(catalog['skills'])
    else:
        if not args.id:
            parser.error('Informe um identificador ou use --all.')
        entries = resolve_group(args.id, catalog, policy.get('aliases', {}), not args.no_deps)
    installed = install_group(entries, args.dest, args.update)
    result = {'installed_or_updated': installed, 'already_current': len(entries) - len(installed)}
    try:
        result['shared_context'] = ({'applied': False, 'reason': 'explicit-opt-out'} if args.no_shared_context
                                    else configure_hub.after_install(args.dest, args.profile_home))
    except (OSError, ValueError) as error:
        result['shared_context'] = {'ok': False, 'error': str(error), 'stage': 'shared-context-setup',
                                    'next_action': 'Preserve installed skills; resolve access or conflicting instruction files and run configure_hub.py.'}
        print(json.dumps(result, ensure_ascii=True))
        return 1
    result['event_receiver'] = events_install.status(args.profile_home)
    if args.enable_events:
        if args.profile_home.expanduser().resolve() != Path.home().resolve():
            raise ValueError('Persistent enrollment is allowed only for the current Windows profile.')
        import subprocess
        service = result['event_receiver']
        endpoint = service.get('endpoint')
        if not endpoint:
            endpoint = json.loads((ROOT / 'scripts/skills-events.json').read_text(encoding='utf-8'))['endpoint']
        setup = subprocess.run(['powershell', '-NoProfile', '-File', str(ROOT/'scripts/setup-skills-events.ps1'),
                                '-Endpoint', endpoint, '-RepositoryRoot', str(ROOT)],
                               env={k:v for k,v in __import__('os').environ.items() if k.upper()!='PSMODULEPATH'})
        if setup.returncode: raise ValueError('Receiver enrollment failed; installed skills were preserved.')
        result['event_receiver'] = events_install.status(args.profile_home)
    print(json.dumps(result, ensure_ascii=True))
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (ValueError, OSError) as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(1)
