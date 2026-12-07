"""B1 回归：故障可见性。

- 数据库故障（QueryError）→ 500，页面文案通用、不泄露异常细节；
- 404 / 413 不被兜成 500；
- 故障 traceback 进 logs/app.log（含单号），而不是只在 stderr。
"""

import io
import logging
import os
import unittest
from unittest.mock import patch

from tests import support
import new_main
import server_connect


class DbFailureVisibilityTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = support.make_client()

    def test_print_route_500_and_no_leak(self):
        with support.patch_connection(), \
             patch.object(server_connect, 'query_SEord',
                          side_effect=server_connect.QueryError('secret-dsn JHS0001234')):
            resp = self.client.post('/yunHaiPrint', data={'inputEntry': 'JHS0001234'})
        self.assertEqual(resp.status_code, 500)
        body = resp.get_data(as_text=True)
        self.assertIn('数据库连接失败', body)
        self.assertIn('JHS0001234', body)       # 输入保留
        self.assertNotIn('secret-dsn', body)    # 异常细节不外泄

    def test_material_route_500_uses_danger_block(self):
        with patch.object(server_connect, 'LSMqueryMaterial',
                          side_effect=server_connect.QueryError('10.0.0.1 unreachable')):
            resp = self.client.post('/LSMqueryMaterial', data={'material': '硬盘'})
        self.assertEqual(resp.status_code, 500)
        body = resp.get_data(as_text=True)
        self.assertIn('数据库连接失败', body)
        self.assertIn('alert-danger', body)     # 与“未查询到数据”的 warning 区分
        self.assertIn('硬盘', body)
        self.assertNotIn('10.0.0.1', body)

    def test_failure_written_to_app_log(self):
        """traceback 要落盘（单号+异常），但不碰生产目录 logs/app.log。"""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            log_path = os.path.join(tmp, 'app.log')
            root = logging.getLogger()
            old_handlers = root.handlers[:]
            file_handler = logging.FileHandler(log_path, encoding='utf-8')
            file_handler.setFormatter(logging.Formatter(
                '%(asctime)s - %(name)s - %(levelname)s - %(message)s'))
            root.handlers = [file_handler]
            logging.disable(logging.NOTSET)  # support.py 默认静音，这里要真的落盘
            try:
                with support.patch_connection(), \
                     patch.object(server_connect, 'query_SEord',
                                  side_effect=server_connect.QueryError('JHS9876543 库不可达')):
                    self.client.post('/yunHaiPrint', data={'inputEntry': 'JHS9876543'})
            finally:
                logging.disable(logging.CRITICAL)
                root.handlers = old_handlers
                file_handler.close()
            self.assertTrue(os.path.isfile(log_path), f'未生成日志文件: {log_path}')
            with open(log_path, encoding='utf-8', errors='replace') as f:
                tail = f.read()[-20000:]
        self.assertIn('JHS9876543', tail)
        self.assertIn('QueryError', tail)

    def test_unknown_page_stays_404(self):
        self.assertEqual(self.client.get('/definitely-not-a-route').status_code, 404)

    def test_oversized_upload_stays_413(self):
        limit = new_main.app.config['MAX_CONTENT_LENGTH']
        new_main.app.config['MAX_CONTENT_LENGTH'] = 1024
        try:
            resp = self.client.post(
                '/pdf_translate',
                data={'files': (io.BytesIO(b'%PDF-1.4' + b'x' * 4096), 'big.pdf')},
                content_type='multipart/form-data',
            )
        finally:
            new_main.app.config['MAX_CONTENT_LENGTH'] = limit
        self.assertEqual(resp.status_code, 413)


if __name__ == '__main__':
    unittest.main()
