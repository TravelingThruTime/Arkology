"""Exercise the real export handler with synthetic files, without starting the server."""
import ast
import io
from pathlib import Path
import tempfile
import sqlite3
import sys
import unittest
import zipfile
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))

class ExportTests(unittest.TestCase):
    def setUp(self):
        tree = ast.parse((Path(__file__).resolve().parents[1] / 'server.py').read_text(encoding='utf-8'))
        selected = [n for n in tree.body if
                    isinstance(n, ast.Import) and any(a.name == 'os' for a in n.names)
                    or isinstance(n, ast.ImportFrom) and n.module == 'flask']
        self.ns = {}
        exec(compile(ast.Module(body=selected, type_ignores=[]), 'server.py', 'exec'), self.ns)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ns.update(BASE_DIR=self.tmp.name, ADMIN_PASSWORD='test-only-password')
        app = self.ns['Flask'](__name__)
        app.config['TESTING'] = True
        self.ns['app'] = app
        functions = [n for n in tree.body if isinstance(n, ast.FunctionDef)
                     and n.name in ('require_admin', 'admin_export_databases')]
        exec(compile(ast.Module(body=functions, type_ignores=[]), 'server.py', 'exec'), self.ns)
        self.client = app.test_client()
        self.host = patch.object(self.ns['socket'], 'gethostbyname_ex', return_value=('host', [], ['192.168.1.97']))
        self.host.start()
        self.addCleanup(self.host.stop)

    def test_host_download_is_readable_zip(self):
        root = Path(self.tmp.name)
        for name in ('residents.db','security.db'):
            conn=sqlite3.connect(root/name);conn.execute('CREATE TABLE sample(value)');conn.commit();conn.close()
        response = self.client.get('/api/admin/export-databases', headers={'x-admin-password':'test-only-password'})
        self.assertEqual(response.status_code, 200)
        self.assertIn('attachment;', response.headers['Content-Disposition'])
        with zipfile.ZipFile(io.BytesIO(response.data)) as archive:
            self.assertEqual(set(archive.namelist()), {'residents.db','security.db'})
            self.assertTrue(archive.read('residents.db').startswith(b'SQLite format 3'))
        self.assertRegex(response.headers['Content-Disposition'],r'ark_databases_\d{8}-\d{6}\.zip')

    def test_wrong_password_denied(self):
        response = self.client.get('/api/admin/export-databases', headers={'x-admin-password':'wrong'})
        self.assertEqual(response.status_code, 401)

    def test_other_lan_pc_denied(self):
        response = self.client.get('/api/admin/export-databases', headers={'x-admin-password':'test-only-password'}, environ_base={'REMOTE_ADDR':'192.168.1.98'})
        self.assertEqual(response.status_code, 403)

    def test_public_proxy_client_denied(self):
        response = self.client.get('/api/admin/export-databases', headers={'x-admin-password':'test-only-password', 'X-Forwarded-For':'203.0.113.5'})
        self.assertEqual(response.status_code, 403)

if __name__ == '__main__':
    unittest.main()
