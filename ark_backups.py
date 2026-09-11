"""Database snapshots and offline restoration used by the portal and ARK.bat."""
from contextlib import closing
import datetime
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import shutil
import sqlite3
import tempfile
import zipfile

def allowed(name):
    p=PurePosixPath(name)
    return len(p.parts)==1 and not p.is_absolute() and '\\' not in name and ':' not in name and p.suffix.lower()=='.db'

def create_backup(base):
    base=Path(base)
    output=io.BytesIO()
    with tempfile.TemporaryDirectory() as tmp, zipfile.ZipFile(output,'w',zipfile.ZIP_DEFLATED) as archive:
        paths=sorted(p for p in base.iterdir() if p.is_file() and p.suffix.lower()=='.db')
        for path in paths:
            name=path.relative_to(base).as_posix()
            source=path
            if len(PurePosixPath(name).parts)==1 and path.suffix.lower() in ('.db','.sqlite','.sqlite3'):
                source=Path(tmp)/path.name
                with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True)) as live, closing(sqlite3.connect(source)) as snapshot:
                    live.backup(snapshot)
                    if snapshot.execute('PRAGMA quick_check').fetchone()[0]!='ok': raise ValueError('Database check failed: '+name)
            data=source.read_bytes()
            archive.writestr(name,data)

    output.seek(0)
    return output

def restore_backup(base,archive_path):
    """Caller must stop the application first. Validate all files before replacing any."""
    base=Path(base).resolve()
    with tempfile.TemporaryDirectory(dir=base,prefix='.ark-restore-') as tmp:
        stage=Path(tmp)
        with zipfile.ZipFile(archive_path) as archive:
            names=[n for n in archive.namelist() if not n.endswith('/') and n!='backup_manifest.json']
            if not names or any(not allowed(n) for n in names): raise ValueError('This is not a database export ZIP.')
            if len({n.casefold() for n in names})!=len(names): raise ValueError('Duplicate files in backup.')
            manifest=json.loads(archive.read('backup_manifest.json')) if 'backup_manifest.json' in archive.namelist() else None
            if manifest and set(manifest['files'])!=set(names): raise ValueError('Backup manifest does not match its files.')
            for name in names:
                data=archive.read(name)
                if manifest and hashlib.sha256(data).hexdigest()!=manifest['files'][name]: raise ValueError('Backup file is damaged: '+name)
                path=stage/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(data)
                target=(base/name).resolve()
                if not target.is_relative_to(base): raise ValueError('Restore destination leaves the Arkology folder.')
                if path.suffix.lower() in ('.db','.sqlite','.sqlite3') and len(PurePosixPath(name).parts)==1:
                    with closing(sqlite3.connect(path)) as conn:
                        if conn.execute('PRAGMA quick_check').fetchone()[0]!='ok': raise ValueError('Database check failed: '+name)
            stamp=datetime.datetime.now().strftime('%Y%m%d-%H%M%S-%f')
            previous=base/'backups'/('before-import-'+stamp)
            previous.mkdir(parents=True)
            # Checkpoint existing databases before saving rollback copies, so WAL data is retained.
            for name in names:
                target=base/name
                if target.is_file():
                    if target.suffix.lower() in ('.db','.sqlite','.sqlite3') and len(PurePosixPath(name).parts)==1:
                        with closing(sqlite3.connect(target,timeout=1)) as conn:
                            if conn.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0]!=0: raise ValueError('Database is in use. Stop the server and retry.')
                        if any(Path(str(target)+suffix).exists() for suffix in ('-wal','-shm')): raise ValueError('Database is still open. Stop the server and retry.')
                    saved=previous/name;saved.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(target,saved)
            replaced=[]
            try:
                for name in names:
                    target=base/name;target.parent.mkdir(parents=True,exist_ok=True)
                    (stage/name).replace(target);replaced.append(name)
            except Exception:
                for name in reversed(replaced):
                    saved=previous/name
                    if saved.exists(): shutil.copy2(saved,base/name)
                    else: (base/name).unlink()
                raise
    return names,previous
