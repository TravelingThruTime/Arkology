"""LAN staging launcher for the direct http://<private-ip>:5000 workflow."""
import os
import socket


def local_ip():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(('192.168.1.1', 9))
        return sock.getsockname()[0]
    except OSError:
        return '127.0.0.1'
    finally:
        sock.close()


if __name__ == '__main__':
    ip = os.environ.get('ARK_LAN_IP') or local_ip()
    os.environ.setdefault('ARK_PUBLIC_ORIGIN', f'http://{ip}:5000')
    os.environ['ARK_ALLOW_INSECURE_LOCAL'] = '1'
    from server import app
    app.extensions['tribes'].start_scheduler()
    print(f'Arkology LAN staging server: http://{ip}:5000')
    try:
        from waitress import serve
        serve(app, host='0.0.0.0', port=5000, threads=8, max_request_body_size=25 * 1024 * 1024)
    except ImportError:
        print('Waitress is not installed; using Flask development server for this staging run.', flush=True)
        app.run(host='0.0.0.0', port=5000, debug=False, threaded=True)
