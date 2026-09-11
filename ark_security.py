"""Shared security controls. No app startup, wallet access, or network requests."""
import hashlib
import hmac
import ipaddress
import json
import math
import os
import re
import secrets
import sqlite3
import time
from urllib.parse import urlsplit

from flask import abort, current_app, g, has_request_context, jsonify, request
from werkzeug.security import check_password_hash, generate_password_hash

SESSION_MARKER = '__ARK_SESSION__'
COOKIE = 'ark_session'
WRAPPED = 'ark-sha256-scrypt$'


def hash_password(raw):
    if not isinstance(raw, str) or not raw or raw == SESSION_MARKER or len(raw) > 1024:
        raise ValueError('A real password of 1–1024 characters is required.')
    return generate_password_hash(raw, method='scrypt:32768:8:1')


def wrap_legacy_hash(value):
    """Slow-hash the existing digest; migration requires no plaintext password."""
    if isinstance(value, str) and re.fullmatch(r'[0-9a-fA-F]{64}', value):
        return WRAPPED + hash_password(value.lower())
    return value


def verify_password(stored, raw):
    if not isinstance(stored, str) or not isinstance(raw, str):
        return False
    if not raw or raw == SESSION_MARKER or len(raw) > 1024:
        return False
    try:
        if stored.startswith(WRAPPED):
            digest = hashlib.sha256(raw.encode()).hexdigest()
            return check_password_hash(stored[len(WRAPPED):], digest)
        if stored.startswith(('scrypt:', 'pbkdf2:')):
            return check_password_hash(stored, raw)
        # Fast legacy hashes must be migrated before accounts can be used.
        return False
    except (ValueError, TypeError):
        return False


def credential_version(stored):
    return hashlib.sha256(str(stored or '').encode()).hexdigest()


def resident_auth(get_resident, active, resident_id, raw):
    try:
        rid = int(resident_id)
    except (ValueError, TypeError):
        return None
    record = get_resident(rid)
    if not record or not active(record.get('alive')):
        return None
    raw = str(raw or '').strip()
    if raw != SESSION_MARKER and has_request_context():
        checked = getattr(g, 'ark_checked_residents', set())
        if rid not in checked:
            store = current_app.extensions.get('ark_security')
            if store and not store.allow('resident:' + str(rid), 30):
                abort(429, description='Too many authentication attempts. Try again later.')
            checked.add(rid)
            g.ark_checked_residents = checked
    if raw == SESSION_MARKER:
        session = getattr(g, 'ark_session', None) if has_request_context() else None
        if not session or session['rid'] != rid:
            return None
        if not hmac.compare_digest(session['version'], credential_version(record.get('password'))):
            return None
    elif not verify_password(record.get('password'), raw):
        return None
    elif has_request_context():
        g.ark_authenticated = (rid, credential_version(record.get('password')))
    return record


def payment_unavailable():
    return jsonify(success=False, verified=False, error=(
        'Payments are paused in this hardened release. No payment or asset transfer '
        'has been recorded. A server-verified invoice and settlement service is required.'
    ), code='SETTLEMENT_UNAVAILABLE'), 503


def retired_endpoint():
    return jsonify(success=False, error='This obsolete endpoint has been retired.'), 410


def positive_number(value):
    try:
        result = float(value)
    except (ValueError, TypeError, OverflowError):
        raise ValueError('A positive finite number is required.')
    if not math.isfinite(result) or result <= 0:
        raise ValueError('A positive finite number is required.')
    return result


def safe_web_url(value):
    value = str(value or '').strip()
    if not value:
        return ''
    if len(value) > 2048 or any(ord(c) < 32 for c in value):
        raise ValueError('Invalid website URL.')
    parsed = urlsplit(value)
    if parsed.scheme.lower() not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError('Website links must use http or https.')
    return value


class SecurityStore:
    def __init__(self, path):
        self.path = str(path)
        with self.connect() as conn:
            conn.executescript('''
                CREATE TABLE IF NOT EXISTS sessions (
                    token_hash TEXT PRIMARY KEY, rid INTEGER NOT NULL,
                    version TEXT NOT NULL, expires REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS limits (
                    bucket TEXT PRIMARY KEY, window INTEGER NOT NULL, count INTEGER NOT NULL);
            ''')

    def connect(self):
        # Explicitly close connections even when the application monkeypatches sqlite.
        return _Connection(self.path)

    def issue(self, rid, version):
        token = secrets.token_urlsafe(32)
        with self.connect() as conn:
            conn.execute('DELETE FROM sessions WHERE expires < ?', (time.time(),))
            conn.execute('INSERT INTO sessions VALUES (?,?,?,?)',
                         (hashlib.sha256(token.encode()).hexdigest(), rid, version, time.time() + 8 * 3600))
        return token

    def get(self, token):
        if not token or len(token) > 100:
            return None
        with self.connect() as conn:
            row = conn.execute('SELECT rid,version,expires FROM sessions WHERE token_hash=?',
                               (hashlib.sha256(token.encode()).hexdigest(),)).fetchone()
        return dict(rid=row[0], version=row[1]) if row and row[2] > time.time() else None

    def revoke(self, token):
        with self.connect() as conn:
            conn.execute('DELETE FROM sessions WHERE token_hash=?', (hashlib.sha256(token.encode()).hexdigest(),))

    def allow(self, bucket, limit, seconds=900):
        window = int(time.time() // seconds)
        with self.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            conn.execute('DELETE FROM limits WHERE window < ?', (window - 1,))
            conn.execute('''INSERT INTO limits VALUES (?,?,1)
                ON CONFLICT(bucket) DO UPDATE SET
                count=CASE WHEN limits.window=excluded.window THEN limits.count+1 ELSE 1 END,
                window=excluded.window''', (bucket, window))
            count = conn.execute('SELECT count FROM limits WHERE bucket=?', (bucket,)).fetchone()[0]
        return count <= limit


class _Connection:
    def __init__(self, path):
        self.conn = sqlite3.connect(path, timeout=15)
    def __enter__(self):
        return self.conn
    def __exit__(self, typ, value, tb):
        try:
            self.conn.rollback() if typ else self.conn.commit()
        finally:
            self.conn.close()


def install_security(app, namespace):
    """Install once, after route definitions; guards precede legacy request hooks."""
    origin = os.environ.get('ARK_PUBLIC_ORIGIN', 'https://localhost').rstrip('/')
    parsed = urlsplit(origin)
    insecure_local = os.environ.get('ARK_ALLOW_INSECURE_LOCAL') == '1'
    if (parsed.scheme != 'https' and not (insecure_local and parsed.scheme == 'http')) or not parsed.netloc or parsed.path or parsed.query or parsed.fragment or parsed.username:
        raise RuntimeError('ARK_PUBLIC_ORIGIN must be an HTTPS origin, or an explicitly enabled local HTTP origin.')
    store = SecurityStore(os.path.join(namespace['BASE_DIR'], 'security.db'))
    app.extensions['ark_security'] = store
    app.config['MAX_CONTENT_LENGTH'] = 25 * 1024 * 1024
    # Flask's built-in check runs before our request guard. In explicit local
    # mode let the guard evaluate private LAN hosts itself; public mode stays
    # restricted to the configured domain.
    app.config['TRUSTED_HOSTS'] = None if insecure_local else [parsed.netloc.split(':')[0]]
    def lan_host(host):
        try: return insecure_local and ipaddress.ip_address(host.split(':',1)[0]).is_private
        except ValueError: return False

    def guard():
        # Arena advertises six 5 MB images plus one 50 MB video.
        if request.method=='POST' and re.fullmatch(r'/arena/api/events/\d+/companies',request.path):
            request.max_content_length=82*1024*1024
        g.ark_session = store.get(request.cookies.get(COOKIE, ''))
        if request.host.lower() != parsed.netloc.lower() and not lan_host(request.host):
            return jsonify(error='Unexpected host.'), 400
        supplied_origin = request.headers.get('Origin')
        if supplied_origin and supplied_origin != origin and not (lan_host(urlsplit(supplied_origin).netloc) and urlsplit(supplied_origin).scheme == 'http'):
            return jsonify(error='Cross-origin requests are not permitted.'), 403
        if any(k.lower() in ('password', 'pin', 'corp_password', 'token') for k in request.args):
            return jsonify(error='Credentials must not be sent in URLs.'), 400
        if request.method not in ('GET', 'HEAD', 'OPTIONS'):
            if request.headers.get('X-Ark-Request') != '1':
                return jsonify(error='Reload this page before submitting.'), 403
        payload = request.get_json(silent=True) if request.is_json else request.form
        if payload is not None and not isinstance(payload, dict) and not hasattr(payload, 'getlist'):
            return jsonify(error='A JSON object is required.'), 400
        payload = payload or {}
        if request.path in ('/register', '/reset-password', '/arena/api/register') and request.method == 'POST':
            password = payload.get('password', '')
            if not isinstance(password, str) or len(password) < 12 or len(password) > 1024 or password == SESSION_MARKER:
                return jsonify(error='Use a password of 12–1024 characters.'), 400
        if any(isinstance(v, float) and not math.isfinite(v) for v in _values(payload)):
            return jsonify(error='Non-finite numbers are not accepted.'), 400
        raw_credentials = [v for k, v in payload.items() if k.lower() in ('password', 'pin', 'corppassword', 'corp_password')
                           and v and v != SESSION_MARKER]
        if request.headers.get('x-admin-password'):
            raw_credentials.append(request.headers['x-admin-password'])
        if raw_credentials or request.path in ('/forgot-password', '/reset-password') and request.method == 'POST':
            if any(not isinstance(v, str) or len(v) > 1024 for v in raw_credentials):
                return jsonify(error='Invalid credentials.'), 400
            remote = request.remote_addr or 'unknown'
            # Only the bundled loopback proxy is trusted; Caddy overwrites inbound XFF.
            if remote in ('127.0.0.1', '::1'):
                forwarded = request.headers.get('X-Forwarded-For', '').split(',')[-1].strip()
                try:
                    remote = str(ipaddress.ip_address(forwarded))
                except ValueError:
                    pass
            if not store.allow('ip:' + remote, 120):
                return jsonify(error='Too many authentication attempts. Try again later.'), 429
            identity = next((str(payload[k]).lower() for k in ('residentId', 'resident_id', 'resId', 'email', 'username') if payload.get(k)), None)
            # Email/ID aliases are additionally unified inside the resident auth gate below.
            if identity and not store.allow('login:' + identity, 30):
                return jsonify(error='Too many authentication attempts. Try again later.'), 429
        if request.path.startswith('/api/music/') and request.method not in ('GET', 'HEAD', 'OPTIONS'):
            admin = namespace.get('ADMIN_PASSWORD', '')
            admin_ok = bool(admin) and hmac.compare_digest(str(request.headers.get('x-admin-password', '')), admin)
            session = g.ark_session
            official_ok = bool(session) and namespace['_is_hexarchy_only'](session['rid'], SESSION_MARKER)
            if not admin_ok and not official_ok:
                return jsonify(error='Media changes require the administrator.'), 403
            if not store.allow('music-changes', 30):
                return jsonify(error='Too many media changes. Try again later.'), 429
            if request.path == '/api/music/upload':
                folder = namespace.get('MUSIC_DIR', '')
                if folder and os.path.isdir(folder):
                    total = sum(entry.stat().st_size for entry in os.scandir(folder) if entry.is_file())
                    if total + (request.content_length or 0) > 250 * 1024 * 1024:
                        return jsonify(error='Shared music storage quota reached.'), 413
        # Map contact fields are validated before either create or edit persists them.
        if request.path.startswith('/api/ark') and request.method not in ('GET', 'HEAD', 'OPTIONS'):
            try:
                if 'website' in payload:
                    safe_web_url(payload['website'])
            except ValueError as exc:
                return jsonify(error=str(exc)), 400

    app.before_request(guard)
    app.before_request_funcs[None].remove(guard)
    app.before_request_funcs[None].insert(0, guard)

    @app.after_request
    def security_headers(response):
        identity = getattr(g, 'ark_authenticated', None)
        if identity and 200 <= response.status_code < 300:
            current = getattr(g, 'ark_session', None)
            if not current or current['rid'] != identity[0] or current['version'] != identity[1]:
                old = request.cookies.get(COOKIE, '')
                if old:
                    store.revoke(old)
                token = store.issue(*identity)
                response.set_cookie(COOKIE, token, max_age=8 * 3600, secure=not lan_host(request.host), httponly=True, samesite='Strict', path='/')
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['Referrer-Policy'] = 'no-referrer'
        response.headers['X-Frame-Options'] = 'DENY'
        response.headers['Content-Security-Policy'] = "object-src 'none'; base-uri 'self'; frame-ancestors 'none'; form-action 'self'"
        # This legacy UI uses inline scripts. Do not claim the above CSP prevents script injection.
        response.headers['Cache-Control'] = 'no-store'
        response.headers['Vary'] = 'Cookie, Accept-Encoding'
        if response.content_type.startswith('text/html') and not response.direct_passthrough:
            html = response.get_data(as_text=True)
            if '/static/ark-security.js' not in html and re.search(r'<head(?:\s[^>]*)?>', html, re.I):
                html = re.sub(r'(<head(?:\s[^>]*)?>)', r'\1<script src="/static/ark-security.js"></script>', html, count=1, flags=re.I)
                response.set_data(html)
        return response

    @app.route('/api/security/logout', methods=['POST'])
    def security_logout():
        store.revoke(request.cookies.get(COOKIE, ''))
        response = jsonify(success=True)
        response.delete_cookie(COOKIE, secure=True, httponly=True, samesite='Strict')
        return response

    @app.route('/api/security/status')
    def security_status():
        return jsonify(release='2026-09-hardening-1', payments='paused',
                       voting='authenticated-online-records', production_certified=False)


def _values(obj):
    if isinstance(obj, dict):
        for value in obj.values():
            yield from _values(value)
    elif isinstance(obj, (list, tuple)):
        for value in obj:
            yield from _values(value)
    else:
        yield obj
