# Keeping your admin password out of open-sourced files

## What changed
Your passwords no longer live in ARK.bat. They now live in a separate file,
`secrets.bat`, which is excluded from git by `.gitignore`. ARK.bat just CALLS
secrets.bat at startup. So when you publish/open-source your files, there is
nothing to scrub — the secret file simply isn't included.

## One-time setup on your machine
1. You already have `secrets.bat` (created for you). Open it in Notepad.
2. Replace CHANGE_ME_TO_YOUR_PASSWORD with your real admin password, and
   your-app-password-here with your Gmail app password.
   (No spaces, no % characters.)
3. Save. Start the server via ARK.bat as usual.

If ARK.bat can't find secrets.bat it prints a warning and admin actions stay
disabled (fails safe) — it won't fall back to a default.

## What you publish vs. what you keep
Publish freely (no secrets):  ARK.bat, secrets.bat.example, .gitignore, all code
NEVER publish (git-ignored):  secrets.bat, *.db, *.xlsx, receipts, backups

`secrets.bat.example` is a safe template with placeholders — it shows anyone who
clones your repo what to create, without exposing anything.

## IMPORTANT: your old password is already burned
Someone found your old /admin password from previously open-sourced files in ~30
minutes. That password must be considered public forever. So:
  - Pick a BRAND-NEW password now (not a variation of the old one).
  - Put it in secrets.bat only.
Anyone who saved your old files still has the old password — the only cure is
changing it to something that was never in any published file.

## If you use git: also scrub history
`.gitignore` stops FUTURE commits, but your OLD password is still in your git
HISTORY and on any fork/clone. Changing the password (above) is what actually
protects you. If you also want it gone from history, that's a separate operation
(git filter-repo / BFG) — ask and I can walk you through it. But changing the
password is the essential step; history-scrubbing is cleanup.

## Double-check before your NEXT upload
Run this in the project folder (PowerShell) to make sure no secret is about to
ship:
    findstr /S /I /C:"ARK_ADMIN_PASSWORD=" *.bat
It should only show the line inside secrets.bat (which you won't upload) and the
placeholder in secrets.bat.example — never a real password in ARK.bat.
