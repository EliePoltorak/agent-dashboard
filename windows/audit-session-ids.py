"""Count shared desktop session IDs in an explicit, offline index snapshot (#33).

No profile discovery, transcript scan, repair or report file. Only counts leave the
process. Do not include exception messages: they can contain paths or record data.
"""
import argparse
from collections import defaultdict
import json
from pathlib import Path
import re
import stat

SID = re.compile(r'local_[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}', re.I | re.ASCII)


def kind(path):
    """Reject links, including Windows junctions, before listing or opening an entry."""
    st = path.lstat()
    if stat.S_ISLNK(st.st_mode) or getattr(st, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError('linked entry')
    return st.st_mode


def metadata(path):
    if not stat.S_ISREG(kind(path)):
        raise ValueError('not a regular file')
    return json.loads(path.read_bytes())


def mentions(obj):
    """Exact JSON keys or string values only. A mention is not proof of a lease."""
    if isinstance(obj, str):
        yield obj.lower()
    elif isinstance(obj, dict):
        for key, value in obj.items():
            yield key.lower()
            yield from mentions(value)
    elif isinstance(obj, list):
        for value in obj:
            yield from mentions(value)


def audit(root):
    errors = 0
    without_cli = 0
    names, ids, clis = defaultdict(set), defaultdict(set), defaultdict(set)
    parents, roots = [], []
    accounts, indexed = set(), set()

    def dirs(path):
        nonlocal errors
        try:
            if not stat.S_ISDIR(kind(path)):
                raise ValueError('not a directory')
            for entry in path.iterdir():
                try:
                    if stat.S_ISDIR(kind(entry)):
                        yield entry
                except (OSError, ValueError):
                    errors += 1
        except (OSError, ValueError):
            errors += 1

    # Count filenames independently. A damaged file still matters, and an ID
    # inside a mismatched file can still be shared with another account.
    for account in dirs(root / 'claude-code-sessions'):
        acct = account.name.lower()
        accounts.add(acct)
        for workspace in dirs(account):
            try:
                for path in workspace.iterdir():
                    if path.suffix.lower() != '.json' or not path.name.lower().startswith('local_'):
                        continue
                    name = path.stem.lower()
                    if not SID.fullmatch(name):
                        errors += 1
                        continue
                    names[name].add(acct)
                    try:
                        row = metadata(path)
                        sid = row.get('sessionId') if isinstance(row, dict) else None
                        if not isinstance(sid, str) or not SID.fullmatch(sid):
                            raise ValueError('no valid session id')
                        sid = sid.lower()
                        ids[sid].add(acct)
                        indexed.add(acct)
                        cli = row.get('cliSessionId')
                        if cli is None or (isinstance(cli, str) and not cli.strip()):
                            without_cli += 1
                            cli = None
                        elif isinstance(cli, str):
                            cli = cli.lower()
                        else:
                            # An unexpected type is malformed, not merely an absent CLI ID.
                            errors += 1
                            cli = None
                        clis[sid].add(cli)
                        if name != sid:
                            errors += 1
                        for obj, key, dest in (('spawnedFrom', 'sessionId', parents), ('startChain', 'firstSessionId', roots)):
                            ref = row.get(obj)
                            if isinstance(ref, dict) and isinstance(ref.get(key), str):
                                dest.append(ref[key].lower())
                    except (OSError, ValueError, RecursionError):
                        errors += 1
            except OSError:
                errors += 1

    shared = {sid for sid, seats in ids.items() if len(seats) > 1}
    notes = worktrees = None
    # Optional inputs: missing is "unknown", never a measured zero. Never open notes.
    try:
        note_dir = root / 'side-session-notes'
        kind(note_dir)
        notes = len(shared.intersection(p.name.lower() for p in dirs(note_dir)))
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        errors += 1
    try:
        obj = metadata(root / 'git-worktrees.json')
        if not isinstance(obj, (dict, list)):
            raise ValueError('unknown worktree metadata')
        worktrees = len(shared.intersection(mentions(obj)))
    except FileNotFoundError:
        pass
    except (OSError, ValueError, RecursionError):
        errors += 1

    return {
        'account_folders': len(accounts),
        'accounts_with_records': len(indexed),
        'records_without_cli_id': without_cli,
        'cross_account_filenames': sum(len(seats) > 1 for seats in names.values()),
        'shared_session_ids': len(shared),
        'shared_with_one_cli_id': sum(len(clis[s]) == 1 and None not in clis[s] for s in shared),
        'shared_with_notes_directory': notes,
        'shared_mentioned_in_worktrees': worktrees,
        'spawned_from_references_to_shared': sum(s in shared for s in parents),
        'start_chain_references_to_shared': sum(s in shared for s in roots),
        'anomalies': errors,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--snapshot', required=True, type=Path, help='offline folder containing claude-code-sessions')
    root = parser.parse_args().snapshot
    try:
        if not stat.S_ISDIR(kind(root)):
            raise ValueError('missing snapshot')
        result = audit(root)
    except (OSError, ValueError):
        print('Snapshot unavailable: supply a regular offline directory.')
        return 2
    print(json.dumps(result, sort_keys=True))
    if result['shared_session_ids']:
        print('Review shared references and backups before any repair. No IDs were changed.')
    if result['anomalies']:
        print('Incomplete: check the snapshot for unreadable, inconsistent or linked entries. Do not re-key.')
    if result['accounts_with_records'] < 2:
        print('Incomplete: include records from at least two accounts. Do not re-key.')
    if result['anomalies'] or result['accounts_with_records'] < 2:
        return 2
    return 1 if result['shared_session_ids'] else 0


if __name__ == '__main__':
    raise SystemExit(main())
