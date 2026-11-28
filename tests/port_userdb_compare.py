#!/usr/bin/env python3
"""Compare the three merge-userdb regtest results as one semantic unit.

Arguments: original regtest ref directory, and actual cases directory (15-17).
"""
import sys
from pathlib import Path


def records(path, fields):
    rows = {}
    for line in path.read_text(encoding='utf-8').splitlines():
        if not line:
            continue
        parts = line.split(':')
        if len(parts) != fields or not parts[0] or parts[0] in rows:
            raise ValueError('malformed or duplicate row in %s' % path)
        int(parts[2])
        if fields == 7:
            int(parts[3])
        rows[parts[0]] = parts
    if not rows:
        raise ValueError('empty file: %s' % path)
    return rows


def maps(path):
    lines = path.read_text(encoding='utf-8').splitlines()
    if len(lines) != 2:
        raise ValueError('expected two mapping lines in %s' % path)
    result = []
    for line in lines:
        mapping = {}
        if line:
            for pair in line.split(':'):
                old, new = pair.split(',')
                old, new = int(old), int(new)
                if old in mapping:
                    raise ValueError('duplicate mapping in %s' % path)
                mapping[old] = new
        result.append(mapping)
    if not all(result):
        raise ValueError('empty mapping in %s' % path)
    return result


def compare(ref, actual):
    results = ref / 'results'
    expected_users = records(results / '15:merged-passwd:mergeuserdb_passwd', 7)
    expected_groups = records(results / '16:merged-group:mergeuserdb_group', 4)
    expected_maps = maps(results / '17:merge-maps:mergeuserdb_output_maps')
    users = records(actual / '15', 7)
    groups = records(actual / '16', 4)
    actual_maps = maps(actual / '17')
    new_users = records(ref / 'new-passwd', 7)
    new_groups = records(ref / 'new-group', 4)
    if set(users) != set(expected_users) or set(groups) != set(expected_groups):
        raise ValueError('merged account names differ')

    # IDs belonging to the destination are fixed. Only IDs newly allocated to
    # source-only entries can be permuted, and only within the expected set.
    def id_mapping(expected, current, destination):
        fixed = {int(row[2]) for row in destination.values()}
        mapping = {}
        for name, row in expected.items():
            old, new = int(row[2]), int(current[name][2])
            if old in mapping and mapping[old] != new:
                raise ValueError('inconsistent alias IDs')
            mapping[old] = new
            if name in destination and new != int(destination[name][2]):
                raise ValueError('destination ID changed: %s' % name)
        if any(mapping.get(value, value) != value for value in fixed):
            raise ValueError('destination ID changed')
        if set(mapping) != set(mapping.values()) or len(set(mapping.values())) != len(mapping):
            raise ValueError('allocated IDs differ or collide')
        return mapping

    uid = id_mapping(expected_users, users, new_users)
    gid = id_mapping(expected_groups, groups, new_groups)
    for name, expected in expected_groups.items():
        actual_row = groups[name]
        if expected[:2] + expected[3:] != actual_row[:2] + actual_row[3:]:
            raise ValueError('group fields differ: %s' % name)
    for name, expected in expected_users.items():
        row = users[name]
        if expected[:2] + expected[4:] != row[:2] + row[4:]:
            raise ValueError('passwd fields differ: %s' % name)
        if int(row[3]) != gid.get(int(expected[3]), int(expected[3])):
            raise ValueError('passwd primary GID differs: %s' % name)
    for expected, observed, transform in zip(expected_maps, actual_maps, (uid, gid)):
        if {old: transform.get(new, new) for old, new in expected.items()} != observed:
            raise ValueError('remapping dictionary differs')


def main():
    if len(sys.argv) != 3:
        raise SystemExit('usage: port_userdb_compare.py REF_DIR CASES_DIR')
    try:
        compare(Path(sys.argv[1]), Path(sys.argv[2]))
    except (OSError, ValueError, IndexError) as e:
        raise SystemExit('merge-userdb comparator: %s' % e)
    print('merge-userdb passwd, group and mappings match')


if __name__ == '__main__':
    main()
