"""Restore the newest portal database export for ARK.bat option 18."""
from pathlib import Path
import os
import socket
import sys
from ark_backups import restore_backup

def main():
    folder=Path(__file__).resolve().parent
    exports=sorted(folder.glob('ark_databases_*.zip'),key=lambda p:p.stat().st_mtime,reverse=True)
    if not exports:
        print('[ERROR] Put the downloaded ark_databases_*.zip into this Arkology folder first.')
        return 1
    # Restore requires offline databases. Never silently overwrite an active server.
    port=int(os.environ.get('ARK_PORT','5000'))
    try:
        with socket.create_connection(('127.0.0.1',port),timeout=1):
            print('[ERROR] Stop the Registry server with Ctrl+C in its window, then run option 18 again.')
            return 1
    except OSError:
        pass
    try:
        print('Importing:',exports[0].name)
        names,previous=restore_backup(folder,exports[0])
        for name in names: print('  Restored:',name)
        print('Previous files saved in:',previous)
        print('Import complete. Start the server to load the restored databases and apply any schema updates.')
        return 0
    except Exception as exc:
        print('[ERROR] Import did not complete:',exc)
        return 1

if __name__=='__main__':
    sys.exit(main())
