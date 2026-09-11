"""Offline administrator password reset; close Excel and stop the server first."""
from pathlib import Path
import datetime
import getpass
import shutil
import sqlite3
from contextlib import closing
import openpyxl
from ark_security import hash_password


def set_password():
    root=Path(__file__).parent
    print('Stop the website and close Excel before continuing. This updates both account stores.')
    rid=int(input('Resident number: ').strip())
    password=getpass.getpass('New password (12 or more characters): ')
    if len(password)<12 or len(password)>1024:
        raise SystemExit('Use 12–1024 characters.')
    if password!=getpass.getpass('Confirm password: '):
        raise SystemExit('Passwords do not match.')
    hashed=hash_password(password)
    db=root/'residents.db'; workbook=root/'Ark_Database_v6-1.xlsx'
    stamp=datetime.datetime.now().strftime('%Y%m%d-%H%M%S-%f')
    book=None; row=None; found=False
    if workbook.exists():
        book=openpyxl.load_workbook(workbook)
        if 'Res' in book.sheetnames:
            row=next((r for r in book['Res'].iter_rows(min_row=2) if r[1].value==rid),None)
            found=row is not None
    if db.exists():
        with closing(sqlite3.connect(db)) as conn:
            found=found or conn.execute('SELECT 1 FROM residents WHERE res_num=?',(rid,)).fetchone() is not None
    if not found:
        if book: book.close()
        raise SystemExit('Resident was not found. No changes made.')
    if row:
        shutil.copy2(workbook,workbook.with_name(workbook.name+'.'+stamp+'.password-reset.bak'))
        row[2].value=hashed
        temp=workbook.with_name('.password-reset.xlsx');book.save(temp);book.close();temp.replace(workbook)
    elif book:
        book.close()
    if db.exists():
        with closing(sqlite3.connect(db)) as conn:
            with closing(sqlite3.connect(db.with_name(db.name+'.'+stamp+'.password-reset.bak'))) as backup:
                conn.backup(backup)
            conn.execute('UPDATE residents SET password=? WHERE res_num=?',(hashed,rid));conn.commit()
    print('Password updated. Previous sessions are invalid. Protect the offline backups.')


if __name__=='__main__':
    set_password()
