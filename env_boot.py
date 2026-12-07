"""最先导入的配置引导模块：在读取任何环境变量之前加载 .env。

Windows/PM2 直接运行时没有 Docker 的 env_file，`.env` 是唯一的免导出配置入口；
`server_connect` 在导入期就固化 DB 配置，所以加载必须发生在其导入之前。
`new_main` 与 `server_connect` 都在文件顶部导入本模块，保证真实导入顺序成立。

路径优先级：显式参数 > JHS_ENV_FILE（测试/部署覆盖）> 仓库根目录 .env。
已存在的进程环境变量优先，`.env` 不覆盖（与旧 `_load_env_file` 语义一致）。
"""

import os

DEFAULT_ENV_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), '.env')


def load_env_file(path: str = None) -> None:
    """零依赖加载 .env（UTF-8 BOM 容忍）。路径不存在时静默返回。"""
    if path is None:
        path = os.environ.get('JHS_ENV_FILE') or DEFAULT_ENV_PATH
    if not os.path.isfile(path):
        return
    with open(path, encoding='utf-8-sig') as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            key, _, value = line.partition('=')
            key, value = key.strip(), value.strip().strip("'\"")
            if key and key not in os.environ:
                os.environ[key] = value


load_env_file()
