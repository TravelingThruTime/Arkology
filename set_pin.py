"""Compatibility entry point. Four-digit PINs and password arguments are retired."""
from set_password import set_password

if __name__ == '__main__':
    import sys
    if len(sys.argv) != 1:
        raise SystemExit('Do not put passwords in command arguments. Run set_password.py interactively.')
    set_password()
