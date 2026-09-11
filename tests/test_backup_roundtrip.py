from contextlib import closing
import io
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import zipfile

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from ark_backups import create_backup,restore_backup

class BackupTests(unittest.TestCase):
    def test_live_wal_export_and_option18_import(self):
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/'source';target=Path(tmp)/'target';source.mkdir();target.mkdir()
            live=[]
            try:
                for name in ('residents.db','tribes.db','arena.db','security.db','Calendar.db'):
                    conn=sqlite3.connect(source/name);live.append(conn)
                    conn.execute('PRAGMA journal_mode=WAL');conn.execute('PRAGMA wal_autocheckpoint=0')
                    conn.execute('CREATE TABLE records(value)');conn.execute('INSERT INTO records VALUES (?)',('latest '+name,));conn.commit()
                for name in ('tribe_media/cover.png','arena_media/event.mp4'):
                    path=source/name;path.parent.mkdir();path.write_bytes(b'test media')
                # Workbook must not be re-synced over newer resident database records.
                (source/'Ark_Database_v6-1.xlsx').write_bytes(b'older workbook fixture')
                backup=create_backup(source)
            finally:
                for conn in live:conn.close()
            with closing(sqlite3.connect(target/'tribes.db')) as conn:
                conn.execute('CREATE TABLE old(value)');conn.commit()
            (target/'ark_databases_20260909-120000.zip').write_bytes(backup.getvalue())
            with zipfile.ZipFile(backup) as archive:
                self.assertTrue(all(name.endswith('.db') for name in archive.namelist()))
            for name in ('import_databases.py','ark_backups.py'):shutil.copy2(ROOT/name,target/name)
            result=subprocess.run([sys.executable,str(target/'import_databases.py')],env={**os.environ,'ARK_PORT':'0'},capture_output=True,text=True)
            self.assertEqual(result.returncode,0,result.stdout+result.stderr)
            for name in ('residents.db','tribes.db','arena.db','security.db','Calendar.db'):
                with closing(sqlite3.connect(target/name)) as conn:
                    self.assertEqual(conn.execute('SELECT value FROM records').fetchone()[0],'latest '+name)
            self.assertFalse((target/'tribe_media').exists())
            self.assertFalse((target/'arena_media').exists())
            self.assertFalse((target/'Ark_Database_v6-1.xlsx').exists())
            self.assertEqual(len(list((target/'backups').glob('before-import-*/tribes.db'))),1)

    def test_invalid_archive_does_not_replace_existing_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);(root/'residents.db').write_bytes(b'keep this file')
            with zipfile.ZipFile(root/'bad.zip','w') as z:z.writestr('tribes.db',b'invalid database')
            with self.assertRaises(sqlite3.DatabaseError):restore_backup(root,root/'bad.zip')
            self.assertEqual((root/'residents.db').read_bytes(),b'keep this file')

if __name__=='__main__':unittest.main()
