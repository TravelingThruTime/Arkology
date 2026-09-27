"""Start the Arkology app for Caddy plus optional private-LAN access."""
import os
import importlib
import subprocess
import sys


def prepare_image_uploads():
    """Use the server's Python for setup; missing image support cannot stop the site."""
    try:
        from PIL import Image
        return True
    except ImportError:
        print('Setting up image uploads: installing Pillow for this Python...', flush=True)
    try:
        subprocess.run([sys.executable, '-m', 'pip', 'install', '--disable-pip-version-check',
                        '--only-binary=:all:', 'Pillow>=11.3,<13'], check=True, timeout=45)
        importlib.invalidate_caches()
        from PIL import Image
        return True
    except (ImportError, OSError, subprocess.SubprocessError) as exc:
        print(f'Image upload setup could not finish ({type(exc).__name__}). '
              'Starting the website anyway; image uploads can be retried after setup succeeds.', flush=True)
        return False

if __name__ == '__main__':
    os.environ.setdefault('ARK_PUBLIC_ORIGIN', 'https://arkology.org')
    os.environ.setdefault('ARK_ALLOW_INSECURE_LOCAL', '1')
    os.environ.setdefault('ARK_BIND_HOST', '0.0.0.0')
    prepare_image_uploads()
    from server import app
    app.extensions["tribes"].start_scheduler()
    host=os.environ['ARK_BIND_HOST']
    try:
        from waitress import serve
        print(f'Arkology server listening on {host}:5000; public origin {os.environ["ARK_PUBLIC_ORIGIN"]}', flush=True)
        serve(app, host=host, port=5000, threads=8, max_request_body_size=25 * 1024 * 1024,
              trusted_proxy='127.0.0.1', trusted_proxy_count=1,
              trusted_proxy_headers={'x-forwarded-for', 'x-forwarded-proto', 'x-forwarded-host'},
              clear_untrusted_proxy_headers=True)
    except ImportError:
        print('Waitress is not installed; using Flask development server for this staging run.', flush=True)
        app.run(host=host, port=5000, debug=False, threaded=True)
