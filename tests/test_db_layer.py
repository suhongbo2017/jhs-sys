"""B2 回归：DB 访问层（驱动缓存 / 连接超时 / TOP 500 截断 / 连接复用）。

全部打桩，不连真库。
"""

import logging
import os
import unittest
from unittest.mock import MagicMock, patch

import pyodbc

from tests import support
import new_main
import server_connect

DRIVER = 'ODBC Driver 18 for SQL Server'


class GetConnectionTest(unittest.TestCase):
    def setUp(self):
        server_connect._driver_name = None  # 清缓存，保证断言可重复
        server_connect.password = os.getenv('DB_PASSWORD', server_connect.DEFAULT_PASSWORD)

    def tearDown(self):
        server_connect._driver_name = None

    def test_connect_passes_timeout_and_driver_is_cached(self):
        with patch.object(server_connect.pyodbc, 'drivers',
                          return_value=[DRIVER]) as drivers, \
             patch.object(server_connect.pyodbc, 'connect',
                          return_value=MagicMock()) as connect:
            server_connect.get_connection()
            server_connect.get_connection()

        self.assertEqual(drivers.call_count, 1, '驱动枚举应只发生一次')
        self.assertEqual(connect.call_count, 2)
        dsn = connect.call_args[0][0]
        self.assertIn(f'DRIVER={{{DRIVER}}}', dsn)
        self.assertEqual(connect.call_args[1].get('timeout'), server_connect.DB_TIMEOUT_S)

    def test_timeout_raises_query_error(self):
        with patch.object(server_connect.pyodbc, 'drivers', return_value=[DRIVER]), \
             patch.object(server_connect.pyodbc, 'connect',
                          side_effect=pyodbc.OperationalError('HYT00', 'Login timeout expired')):
            with self.assertRaises(server_connect.QueryError) as ctx:
                server_connect.get_connection()
        self.assertIn('连接超时', str(ctx.exception))

    def test_missing_password_only_warns(self):
        conn = MagicMock()
        with patch.dict(os.environ, {'DB_PASSWORD': ''}), \
             patch.object(server_connect.pyodbc, 'drivers', return_value=[DRIVER]), \
             patch.object(server_connect.pyodbc, 'connect', return_value=conn):
            logging.disable(logging.NOTSET)
            try:
                with self.assertLogs(server_connect.logger, level='WARNING') as logs:
                    server_connect.warn_if_default_password()
            finally:
                logging.disable(logging.CRITICAL)
            # 仍然能连（老板口径：不强制、不删默认值）
            self.assertIs(server_connect.get_connection(), conn)
        self.assertIn('DB_PASSWORD', logs.output[0])


class TimeoutDefaultTest(unittest.TestCase):
    def test_default_is_two_seconds(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('DB_TIMEOUT', None)
            self.assertEqual(server_connect.DEFAULT_DB_TIMEOUT_S, 2)
            self.assertEqual(server_connect._db_timeout(), 2)

    def test_env_overrides_default(self):
        with patch.dict(os.environ, {'DB_TIMEOUT': '7'}):
            self.assertEqual(server_connect._db_timeout(), 7)


def _entry_rows():
    return [('物料A', '1*2*3*4', 'L1', 'P1', 'O1', 3.0, '备注', '批次1')]


class ConnectionReuseTest(unittest.TestCase):
    def test_multi_bill_numbers_share_one_connection(self):
        conn = MagicMock()
        cursor = conn.cursor.return_value
        cursor.fetchall.side_effect = [
            [(11,)], _entry_rows(),
            [(12,)], _entry_rows(),
            [(13,)], _entry_rows(),
        ]
        with patch.object(server_connect, 'get_connection', return_value=conn) as get_conn:
            df, seout_id = new_main.process_delivery_data('A/B/C', 2)

        self.assertEqual(get_conn.call_count, 1, '三个单号应共用一条连接')
        self.assertEqual(conn.close.call_count, 1)
        self.assertEqual(seout_id, 'A/B/C')
        self.assertEqual(len(df), 3)

    def test_connection_closed_when_query_fails(self):
        conn = MagicMock()
        conn.cursor.return_value.fetchall.side_effect = RuntimeError('boom')
        with patch.object(server_connect, 'get_connection', return_value=conn):
            with self.assertRaises(server_connect.QueryError):
                new_main.process_delivery_data('A/B', 2)
        self.assertEqual(conn.close.call_count, 1)

    def test_unknown_bill_number_still_returns_empty(self):
        conn = MagicMock()
        conn.cursor.return_value.fetchall.return_value = []   # 表头查不到
        with patch.object(server_connect, 'get_connection', return_value=conn):
            self.assertEqual(new_main.process_delivery_data('JHS0000', 1), (None, None))
            self.assertTrue(server_connect.query_SEord('JHS0000', 1, conn=conn).empty)


class MaterialLimitTest(unittest.TestCase):
    def _query(self, rows, total=None):
        conn = MagicMock()
        cursor = conn.cursor.return_value
        cursor.fetchall.return_value = rows
        cursor.fetchone.return_value = (total,) if total is not None else None
        with patch.object(server_connect, 'get_connection', return_value=conn):
            return server_connect.queryMaterial('PET'), cursor

    def test_sql_contains_top_500(self):
        _, cursor = self._query([('料', '10*20', 'M1', 'S1', 1, 'PCS')])
        sql = cursor.execute.call_args_list[0][0][0]
        self.assertIn('TOP 500', sql)
        self.assertIn('LIKE ?', sql)

    def test_exactly_500_rows_is_not_truncated(self):
        rows = [('料', '10*20', 'M1', 'S1', i, 'PCS') for i in range(500)]
        df, cursor = self._query(rows, total=500)
        self.assertEqual(len(df), 500)
        self.assertFalse(df.attrs['truncated'])
        self.assertEqual(cursor.execute.call_count, 2, '拿满 500 行才补 COUNT')

    def test_over_limit_marks_truncated(self):
        rows = [('料', '10*20', 'M1', 'S1', i, 'PCS') for i in range(500)]
        df, cursor = self._query(rows, total=1234)
        self.assertEqual(len(df), 500)
        self.assertTrue(df.attrs['truncated'])
        self.assertIn('COUNT(*)', cursor.execute.call_args_list[1][0][0])

    def test_short_result_skips_count(self):
        df, cursor = self._query([('料', '10*20', 'M1', 'S1', 1, 'PCS')])
        self.assertFalse(df.attrs['truncated'])
        self.assertEqual(cursor.execute.call_count, 1)


class MaterialPageHintTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = support.make_client()

    def test_hint_shown_when_truncated(self):
        df = support.sample_material_df()
        df.attrs['truncated'] = True
        with patch.object(server_connect, 'queryMaterial', return_value=df):
            resp = self.client.post('/queryMaterial', data={'material': 'PET'})
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        self.assertIn('仅显示前 500 条', body)
        self.assertIn('PET', body)

    def test_no_hint_for_normal_result(self):
        with patch.object(server_connect, 'queryMaterial',
                          return_value=support.sample_material_df()):
            resp = self.client.post('/queryMaterial', data={'material': 'PET'})
        self.assertNotIn('仅显示前 500 条', resp.get_data(as_text=True))


if __name__ == '__main__':
    unittest.main()
