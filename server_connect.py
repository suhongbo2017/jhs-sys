'''金蝶数据库查询模块：送货单表头/表体查询、物料查询'''

# .env 必须先于下面的配置常量加载（Windows/PM2 直接运行时唯一的免导出配置入口）
import env_boot  # noqa: F401

import pyodbc
import pandas as pd
import os
import logging
from logging.handlers import RotatingFileHandler
from dataclasses import dataclass
from typing import Optional, Callable

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)


class QueryError(RuntimeError):
    """数据库访问失败（连接、执行或取数出错）。

    与“查不到”严格区分：空结果是业务事实，返回空 DataFrame；
    本异常表示服务端故障，调用方必须按 5xx 处理，不能渲染成“未查询到数据”。
    """


# ===== 数据库配置（内网使用，密码直接写在代码中）=====
server = os.getenv('DB_SERVER', '192.168.0.234')
database = os.getenv('DB_DATABASE', 'AIS20191210135722')
username = os.getenv('DB_USERNAME', 'sa')
# 内网环境：默认值仅为免配置兜底，可被 .env / 环境变量覆盖
DEFAULT_PASSWORD = 'Jhs16888'
password = os.getenv('DB_PASSWORD', DEFAULT_PASSWORD)

# 连接/登录超时（秒）。以前不设，DB 不可达时 pyodbc 会干等 30s+。
# 注：ODBC Driver 18 对同一主机做两次登录尝试，实际墙钟约为该值的 2 倍。
DEFAULT_DB_TIMEOUT_S = 2


def _db_timeout() -> int:
    """当前生效的连接超时：环境变量 DB_TIMEOUT 优先，否则用默认值。

    .env 是手写文件，非法值不能让应用在导入期崩掉；回退默认并告警。
    """
    raw = os.getenv('DB_TIMEOUT')
    if raw is None or not raw.strip():
        return DEFAULT_DB_TIMEOUT_S
    try:
        value = int(raw)
    except ValueError:
        logger.warning('DB_TIMEOUT=%r 不是整数，回退默认 %ss', raw, DEFAULT_DB_TIMEOUT_S)
        return DEFAULT_DB_TIMEOUT_S
    if value <= 0:
        logger.warning('DB_TIMEOUT=%r 必须为正整数，回退默认 %ss', raw, DEFAULT_DB_TIMEOUT_S)
        return DEFAULT_DB_TIMEOUT_S
    return value


DB_TIMEOUT_S = _db_timeout()

DB_SCHEMA_2019 = f"{database}.dbo"
DB_SCHEMA_2023 = os.getenv('DB_SCHEMA_2023', 'AIS20230525154804.dbo')

COLUMNS_SEOUTSTOCK = [
    'FInterID', 'FBillNo', 'FTranType', 'FSalType', 'FCustID'
]


def warn_if_default_password() -> bool:
    """启动自检：用了代码内默认口令就告警（老板口径：不强制、不删默认值）。

    由 create_app() 在日志 handler 挂好之后调用，告警才会进 logs/app.log；
    模块导入期调用会落到 stderr。
    """
    if password != DEFAULT_PASSWORD:
        return False
    logger.warning('DB_PASSWORD 未设置，正在使用代码内默认口令，请在 .env 配置')
    return True


# ===== 数据库连接 =====
# 驱动候选：新驱动（Docker/Linux 安装的 msodbcsql18/17）优先，旧驱动（Windows 自带）兑底
_ODBC_CANDIDATES = [
    'ODBC Driver 18 for SQL Server',
    'ODBC Driver 17 for SQL Server',
    'SQL Server',
]

# 驱动名解析结果（进程内只算一次）
_driver_name: Optional[str] = None


def _resolve_driver() -> str:
    """解析一次 ODBC 驱动名并缓存。

    pyodbc.drivers() 会枚举注册表，以前每次 get_connection 都调一遍；
    驱动不会在进程运行中变化，缓存即可（测试里把 _driver_name 置 None 可重算）。
    """
    global _driver_name
    if _driver_name:
        return _driver_name
    available = pyodbc.drivers()
    driver = next((d for d in _ODBC_CANDIDATES if d in available), None)
    if driver is None:
        raise QueryError(
            f'未找到 SQL Server ODBC 驱动，本机已安装: {available or "无"}。'
            f'候选: {_ODBC_CANDIDATES}'
        )
    _driver_name = driver
    return driver


def _dsn_server(server_name: str) -> str:
    """强制 TCP 端口。

    不写端口时 ODBC Driver 18 会先尝试 Named Pipes，该阶段不受登录超时约束：
    对静默丢包的主机要干等 45s+（实测），DB_TIMEOUT 形同虚设。

    已带端口（`host,1433`）或命名实例（`host\\SQLEXPRESS`）的原样使用：
    实例的端口由 SQL Browser 协商，不能硬写 1433。
    """
    if ',' in server_name or '\\' in server_name:
        return server_name
    return f'{server_name},1433'


def get_connection():
    """获取数据库连接（连接不缓存，由调用方管理生命周期）。

    驱动自适应（解析结果缓存在 _driver_name）；连接/登录超时由 DB_TIMEOUT_S 控制，
    超时与连接失败都抛 QueryError。
    """
    driver = _resolve_driver()

    parts = [
        f'DRIVER={{{driver}}};',
        f'SERVER={_dsn_server(server)};DATABASE={database};',
        f'UID={username};PWD={password};',
    ]
    if '18' in driver:
        # Driver 18 默认强制加密，自签名证书需跳过校验
        parts.append('TrustServerCertificate=yes;')
    try:
        return pyodbc.connect(''.join(parts), timeout=DB_TIMEOUT_S)
    except pyodbc.Error as e:
        msg = str(e)
        lowered = msg.lower()
        if 'hyt00' in lowered or 'timeout' in lowered or '超时' in msg:
            raise QueryError(f'数据库连接超时（{DB_TIMEOUT_S}s）：{msg}') from e
        raise QueryError(f'数据库连接失败：{msg}') from e


# ===== 查询配置（数据驱动替代 6 个重复函数）=====
@dataclass
class EntryConfig:
    """送货单明细查询配置"""
    columns: list[str]
    sql_fields: str
    post_process: Optional[Callable] = None


def _post_code_1(df: pd.DataFrame) -> pd.DataFrame:
    """codeName=1 后处理：备注截取 + groupby 聚合"""
    df['数量'] = df['数量'].astype(float).round(2)
    df['备注'] = df['备注'].apply(
        lambda x: ('*'.join(str(x).split('*')[-3::2]).replace('M', '') + ' ')
    )
    df = df.groupby('物料名称', as_index=False).agg({
        '整支规格': 'first', '料号': 'first', '批号': 'first',
        '订单号': 'first', '数量': 'sum', '备注': 'sum'
    })
    df['数量'] = df['数量'].round(2)
    return df


def _post_code_4(df: pd.DataFrame) -> pd.DataFrame:
    """codeName=4 后处理：规格拼接 + groupby 聚合"""
    df['数量'] = df['数量'].astype(float).round(2)
    df['整支规格'] = df['整支规格'].apply(
        lambda x: '*'.join(str(x).split("*")[1:]) + '+ '
    )
    df = df.groupby('物料名称', as_index=False).agg({
        '整支规格': 'sum', '料号': 'first', '批次号': 'first',
        '订单号': 'first', '数量': 'sum', '备注': 'first'
    })
    df['数量'] = df['数量'].round(2)
    return df


def _post_code_3(df: pd.DataFrame) -> pd.DataFrame:
    """codeName=3 后处理：数值类型转换"""
    df['宽'] = df['宽'].astype(float).round(2)
    df['长'] = df['长'].astype(float).round(2)
    df['支'] = df['支'].astype(int)
    df['数量'] = df['数量'].astype(float).round(2)
    return df


def _post_code_5_6(df: pd.DataFrame) -> pd.DataFrame:
    """codeName=5/6 后处理：数值类型转换"""
    df['宽'] = df['宽'].astype(int)
    df['长'] = df['长'].astype(int)
    df['支'] = df['支'].astype(int)
    df['数量'] = df['数量'].astype(float).round(2)
    return df


ENTRY_CONFIGS: dict[int, EntryConfig] = {
    1: EntryConfig(
        columns=['物料名称', '整支规格', '料号', '批号', '订单号', '数量', '备注'],
        sql_fields='FEntrySelfS0257, FEntrySelfS0240, FEntrySelfS0258, '
                   'FEntrySelfS0248, FEntrySelfS0239, FEntrySelfS0244, FEntrySelfS0263',
        post_process=_post_code_1,
    ),
    2: EntryConfig(
        columns=['物料名称', '整支规格', '料号', '批号', '订单号', '数量', '备注', '批次号'],
        sql_fields='FEntrySelfS0257, FEntrySelfS0240, FEntrySelfS0258, '
                   'FEntrySelfS0248, FEntrySelfS0239, FEntrySelfS0244, FEntrySelfS0263, FNote',
    ),
    3: EntryConfig(
        columns=['客户订单号', '客户品号', '客户品名', '宽', '长', '支', '数量', '批号'],
        sql_fields='FEntrySelfS0239, FEntrySelfS0258, FEntrySelfS0257, '
                   'FEntrySelfS0241, FEntrySelfS0242, FEntrySelfS0243, FEntrySelfS0244, FEntrySelfS0248',
        post_process=_post_code_3,
    ),
    4: EntryConfig(
        columns=['物料名称', '备注', '批次号', '料号', '批号', '订单号', '数量', '整支规格'],
        sql_fields='FEntrySelfS0257, FEntrySelfS0240, FNote, FEntrySelfS0258, '
                   'FEntrySelfS0248, FEntrySelfS0239, FEntrySelfS0244, FEntrySelfS0263',
        post_process=_post_code_4,
    ),
    5: EntryConfig(
        columns=['采购订单', 'TTY新料号', '产品名称', '宽', '型号', '规格', '支', '长', '数量', '批号'],
        sql_fields='FEntrySelfS0239, FEntrySelfS0258, FEntrySelfS0257, FEntrySelfS0241, '
                   'FNote, FEntrySelfS0240, FEntrySelfS0243, FEntrySelfS0242, FEntrySelfS0244, FEntrySelfS0248',
        post_process=_post_code_5_6,
    ),
    6: EntryConfig(
        columns=['采购订单', 'TTY新料号', '产品名称', '宽', '型号', '规格', '支', '长', '数量', '批号'],
        sql_fields='FEntrySelfS0239, FEntrySelfS0258, FEntrySelfS0257, FEntrySelfS0241, '
                   'FNote, FEntrySelfS0240, FEntrySelfS0243, FEntrySelfS0242, FEntrySelfS0244, FEntrySelfS0248',
        post_process=_post_code_5_6,
    ),
}


# ===== 核心查询函数 =====
def _query_entry(cursor, finter_id: int, code_name: int) -> pd.DataFrame:
    """根据 code_name 查询送货单明细（通用实现）"""
    config = ENTRY_CONFIGS.get(code_name)
    if not config:
        logger.warning(f"未知的 codeName: {code_name}")
        return pd.DataFrame()

    sql = (f"SELECT {config.sql_fields} "
           f"FROM {DB_SCHEMA_2019}.SEOutStockEntry WHERE FInterID = ?")
    cursor.execute(sql, finter_id)
    rows = cursor.fetchall()
    if not rows:
        return pd.DataFrame()

    # 直接用 pyodbc.Row → DataFrame，避免二次转换
    df = pd.DataFrame.from_records(rows, columns=config.columns)

    if config.post_process:
        df = config.post_process(df)

    df.reset_index(drop=False, inplace=True)
    # reset_index 生成的列默认叫 'index'，统一命名为 'ID'（模板里 i['ID'] 显示行号的前提）
    if 'index' in df.columns and 'ID' not in df.columns:
        df.rename(columns={'index': 'ID'}, inplace=True)
    df.index.name = 'ID'
    return df


def query_SEord(params: str, code_name: int, conn=None) -> pd.DataFrame:
    """查询送货单：先查表头获取 FInterID，再查明细。

    conn：可传入已建立的连接复用（批量单号时一个请求只连一次）；
    不传则自建并在返回前关闭。连接/执行失败抛 QueryError。
    """
    own_conn = conn is None
    try:
        if own_conn:
            conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            f"SELECT {', '.join(COLUMNS_SEOUTSTOCK)} "
            f"FROM {DB_SCHEMA_2019}.SEOutStock WHERE FBILLNO = ?",
            params
        )
        rows = cursor.fetchall()
        if not rows:
            logger.warning(f"未找到送货单，单号: {params}")
            return pd.DataFrame()

        finter_id = rows[0][0]
        return _query_entry(cursor, finter_id, code_name)

    except Exception as e:
        # 连接/执行/取数失败不等于“查不到”：上抛 QueryError，由路由按 5xx 处理
        raise QueryError(f'query_SEord 失败 (单号={params}, code={code_name}): {e}') from e
    finally:
        if own_conn and conn is not None:
            conn.close()


# ===== 物料查询（通用函数替代两个重复函数）=====
MATERIAL_LIMIT = 500  # 单次物料查询最多返回行数；超出时页面提示“仅显示前 500 条”


def _query_material(params: str, schema: str, extra: str = None) -> pd.DataFrame:
    """通用物料查询，schema 参数区分不同数据库。

    两个关键词（页面上的“条件1/条件2”）都下推到 SQL 的同一个 WHERE，
    再统一 TOP 截断：否则第二个条件只能在被截断的 500 行里过滤，
    精确代码落在截断范围外时页面会误报“未查询到数据”。

    ORDER BY FItemID 固定截断集合，避免同样的查询两次返回不同行。
    最多返回 MATERIAL_LIMIT 行；若被截断，df.attrs['truncated'] = True 供页面提示，
    判定基于最终 WHERE 的总数，而不是第一个条件。
    """
    conds, args = [], []
    for keyword in (params, extra):
        if keyword is None:
            continue
        like_param = f'%{keyword}%'
        conds.append('(t1.FNAME LIKE ? OR t1.FModel LIKE ? OR t1.FNumber LIKE ?)')
        args.extend([like_param] * 3)
    where = ' AND '.join(conds)

    base_sql = f"""
        FROM {schema}.t_ICItemCore t1
        JOIN {schema}.t_ICItemBase t2 ON t1.FItemID = t2.FItemID
        JOIN {schema}.t_MeasureUnit t3 ON t2.FUnitID = t3.FMeasureUnitID
        WHERE {where}
    """
    sql = ('SELECT TOP ' + str(MATERIAL_LIMIT) +
           ' t1.FName, t1.FModel, t1.FNumber, t1.FShortNumber, t1.FItemID, '
           't3.FName AS FUnitName' + base_sql + ' ORDER BY t1.FItemID')
    count_sql = 'SELECT COUNT(*)' + base_sql
    try:
        conn = get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute(sql, *args)
            rows = cursor.fetchall()
            if not rows:
                logger.warning(f'物料查询结果为空: {params!r} extra={extra!r}')
                empty = pd.DataFrame()
                empty.attrs['truncated'] = False
                return empty

            columns = ['物料名称', '规格型号', '物料代码', '短代码', '内码', '单位']
            df = pd.DataFrame.from_records(rows, columns=columns)
            truncated = False
            if len(rows) >= MATERIAL_LIMIT:
                cursor.execute(count_sql, *args)
                hit = cursor.fetchone()
                total = int(hit[0] or 0) if hit else 0
                truncated = total > len(rows)
                if truncated:
                    logger.warning(
                        f'物料查询命中 {total} 条，仅返回前 {MATERIAL_LIMIT} 条: '
                        f'{params!r} extra={extra!r}'
                    )
            df.attrs['truncated'] = truncated
            df.attrs['limit'] = MATERIAL_LIMIT
            return df
        finally:
            conn.close()
    except QueryError:
        raise
    except Exception as e:
        # 同 query_SEord：故障上抛，空结果仍返回空 DataFrame
        raise QueryError(f'物料查询失败 (schema={schema}, 关键词={params!r}, extra={extra!r}): {e}') from e


def queryMaterial(params: str, extra: str = None) -> pd.DataFrame:
    """查询 2019 数据库物料（extra 为多条件查询的第二个关键词）"""
    return _query_material(params, DB_SCHEMA_2019, extra)


def LSMqueryMaterial(params: str, extra: str = None) -> pd.DataFrame:
    """查询 2023 数据库物料（extra 为多条件查询的第二个关键词）"""
    return _query_material(params, DB_SCHEMA_2023, extra)


# ===== 主函数（测试用）=====
if __name__ == "__main__":
    log_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'logs')
    os.makedirs(log_dir, exist_ok=True)
    handler = RotatingFileHandler(
        os.path.join(log_dir, 'server_connect.log'),
        maxBytes=10485760, backupCount=5, encoding='utf-8'
    )
    handler.setFormatter(logging.Formatter(
        '%(asctime)s - %(name)s - %(levelname)s - %(message)s'
    ))
    logger.addHandler(handler)

    # 测试 query_SEord
    df = query_SEord('JHS0172378', 5)
    print("query_SEord 结果:" if not df.empty else "query_SEord 未返回数据。")
    if not df.empty:
        print(df)

    # 测试物料查询
    for name, func in [('queryMaterial', queryMaterial),
                       ('LSMqueryMaterial', LSMqueryMaterial)]:
        df_m = func('物料')
        print(f"\n{name} 结果:" if not df_m.empty else f"\n{name} 未返回数据。")
        if not df_m.empty:
            print(df_m.head())