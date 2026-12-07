"""B-2 回归：`.env` 必须早于 server_connect 的导入期配置读取生效。

用子进程按应用的导入顺序启动（先 new_main，再 server_connect），
避免 pytest/unittest 进程里已经被导入过的模块常量掩盖问题。
"""

import os
import subprocess
import sys
import tempfile
import unittest

from tests import support

ROOT = support.ROOT


def _run_app_import(code: str, env_path: str | None) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    for key in ('DB_PASSWORD', 'DB_TIMEOUT', 'DB_SERVER', 'DB_DATABASE',
                'DB_SCHEMA_2023', 'JHS_ENV_FILE'):
        env.pop(key, None)
    env['PYTHONPATH'] = ROOT + os.pathsep + env.get('PYTHONPATH', '')
    if env_path is not None:
        env['JHS_ENV_FILE'] = env_path
    return subprocess.run(
        [sys.executable, '-c', code], cwd=ROOT, env=env,
        capture_output=True, text=True, timeout=120,
    )


class DotEnvBootTest(unittest.TestCase):
    def test_dotenv_values_reach_data_layer(self):
        code = (
            'import new_main\n'
            'import server_connect\n'
            'print(server_connect.password)\n'
            'print(server_connect._db_timeout())\n'
            'print(server_connect.server)\n'
            'print(server_connect.warn_if_default_password())\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            env_path = os.path.join(tmp, '.env')
            with open(env_path, 'w', encoding='utf-8') as f:
                f.write('DB_PASSWORD=from-dotenv\n'
                        'DB_TIMEOUT=7\n'
                        'DB_SERVER=dotenv-host\n')
            proc = _run_app_import(code, env_path)

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.splitlines(), ['from-dotenv', '7', 'dotenv-host', 'False'])

    def test_default_password_warns_without_dotenv(self):
        code = (
            'import new_main\n'
            'import server_connect\n'
            'print(server_connect.password)\n'
            'print(server_connect.warn_if_default_password())\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            proc = _run_app_import(code, os.path.join(tmp, 'missing.env'))

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.splitlines(),
                         [support.server_connect.DEFAULT_PASSWORD, 'True'])


if __name__ == '__main__':
    unittest.main()
