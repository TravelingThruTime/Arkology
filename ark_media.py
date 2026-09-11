"""Keep uploaded media in Bulk Data, preserving files from older installations."""
from pathlib import Path
import shutil

def media_folder(base,name):
    base=Path(base).resolve()
    target=base/'Bulk Data'/name
    target.mkdir(parents=True,exist_ok=True)
    legacy=base/name
    if legacy.is_dir():
        for source in legacy.rglob('*'):
            if source.is_file() and not source.is_symlink():
                destination=target/source.relative_to(legacy)
                if not destination.exists():
                    destination.parent.mkdir(parents=True,exist_ok=True)
                    shutil.copy2(source,destination)
    return target
