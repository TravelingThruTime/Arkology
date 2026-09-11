"""Offline, repeatable credential migration. Stop the website and close Excel first.

Writes backups beside each changed file. Keep those backups encrypted/offline.
Run without --apply to inventory; with --apply to migrate. No plaintext needed.
"""
import argparse
from contextlib import closing
import datetime
from pathlib import Path
import re
import shutil
import sqlite3

from ark_security import wrap_legacy_hash


def is_legacy(value):
    return isinstance(value, str) and re.fullmatch('[0-9a-fA-F]{64}', value) is not None


def migrate(root, apply=False):
    root = Path(root).resolve()
    stamp = datetime.datetime.now().strftime('%Y%m%d-%H%M%S-%f')
    total = 0
    memo = {}
    def upgraded(value):
        # Consistent values between the mirrored workbook and SQLite resident records.
        if value not in memo:
            memo[value] = wrap_legacy_hash(value)
        return memo[value]
    for path in sorted(root.glob('*.db')):
        if path.name == 'security.db':
            continue
        conn = sqlite3.connect(path)
        try:
            plans = []
            tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
            for table in tables:
                if not re.fullmatch('[A-Za-z_][A-Za-z_0-9]*', table):
                    continue
                columns = [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')]
                credential_columns = [c for c in columns if c.lower() in ('password', 'pin', 'password_hash', 'pin_hash')]
                if table == 'arena_users' and 'hash' in columns:
                    credential_columns.append('hash')
                for column in credential_columns:
                    for rowid, value in conn.execute(f'SELECT rowid,"{column}" FROM "{table}"'):
                        if is_legacy(value):
                            plans.append((table,column,rowid,value))
            print(f'{path.name}: {len(plans)} legacy credential values')
            total += len(plans)
            if apply and plans:
                backup = path.with_name(path.name + '.' + stamp + '.pre-hardening.bak')
                with closing(sqlite3.connect(backup)) as dest:
                    conn.backup(dest)
                conn.execute('BEGIN IMMEDIATE')
                for table,column,rowid,value in plans:
                    conn.execute(f'UPDATE "{table}" SET "{column}"=? WHERE rowid=?', (upgraded(value),rowid))
                # All legacy Arena bearer sessions are revoked at credential migration.
                if 'arena_sessions' in tables:
                    conn.execute('DELETE FROM arena_sessions')
                conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    workbook = root / 'Ark_Database_v6-1.xlsx'
    if workbook.exists():
        import openpyxl
        book = openpyxl.load_workbook(workbook)
        cells = []
        if 'Res' in book.sheetnames:
            for row in book['Res'].iter_rows(min_row=2):
                for index in (2, 91):
                    if len(row) > index and is_legacy(row[index].value):
                        cells.append(row[index])
        # Some legacy workbooks also contain organization credentials under a named header.
        for sheet in book:
            if sheet.title == 'Res':
                continue
            indices = [c.column for c in sheet[1] if str(c.value or '').strip().lower() in ('password', 'password hash', 'pin', 'pin hash')]
            for row in sheet.iter_rows(min_row=2):
                for index in indices:
                    if is_legacy(row[index-1].value):
                        cells.append(row[index-1])
        print(f'{workbook.name}: {len(cells)} legacy credential values')
        total += len(cells)
        if apply and cells:
            shutil.copy2(workbook, workbook.with_name(workbook.name + '.' + stamp + '.pre-hardening.bak'))
            for cell in cells:
                cell.value = upgraded(cell.value)
            temporary = workbook.with_name('.password-upgrade.xlsx')
            book.save(temporary)
            book.close()
            temporary.replace(workbook)
        else:
            book.close()
    print(('Migrated' if apply else 'Found'), total, 'credential values.')
    return total


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--directory', type=Path, default=Path(__file__).parent)
    args = parser.parse_args()
    migrate(args.directory, args.apply)
