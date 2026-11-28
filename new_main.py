# 导入所需的库
import logging
from logging.handlers import RotatingFileHandler
from flask import (Flask, render_template, request, flash, send_from_directory,
                   redirect, url_for, jsonify)
from flask_bootstrap import Bootstrap4
from werkzeug.exceptions import HTTPException
import server_connect
import pdf_translate_jobs
import pandas as pd
import os
import re
from functools import wraps
import threading
from typing import Optional, Tuple, List, Any

# 配置日志
log_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'logs')
os.makedirs(log_dir, exist_ok=True)


def _load_env_file(path: str = None) -> None:
    """零依赖加载 .env（不覆盖已存在的环境变量）。替代 python-dotenv。"""
    if path is None:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), '.env')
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


_load_env_file()

# 创建日志处理器
log_file = os.path.join(log_dir, 'app.log')
handler = RotatingFileHandler(log_file, maxBytes=10485760, backupCount=5, encoding='utf-8')
handler.setFormatter(logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s'))

# 配置日志：挂在 root 上，server_connect 等模块的 logger 才会一起落盘
# （以前只挂在 new_main 一个 logger 上，其它模块的 error 只进 stderr）
root_logger = logging.getLogger()
root_logger.setLevel(logging.INFO)
if not any(getattr(h, 'baseFilename', None) == handler.baseFilename for h in root_logger.handlers):
    root_logger.addHandler(handler)

logger = logging.getLogger(__name__)

# ===== 应用工厂 =====
def create_app():
    app = Flask(__name__)
    app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY', os.urandom(16).hex())
    app.config['UPLOAD_FOLDER'] = os.environ.get('UPLOAD_FOLDER', 'uploads')
    app.config['ALLOWED_EXTENSIONS'] = {'txt', 'pdf', 'png', 'jpg', 'jpeg', 'gif'}
    app.config['MAX_CONTENT_LENGTH'] = 100 * 1024 * 1024  # PDF 翻译需要更大上传额度

    Bootstrap4(app)
    os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)

    # 启动自检：用了代码内默认口令就在 app.log 里告警（不强制、不阻断启动）
    server_connect.warn_if_default_password()

    @app.errorhandler(404)
    def not_found(e):
        return render_template('error.html', error='页面未找到 (404)'), 404

    @app.errorhandler(413)
    def payload_too_large(e):
        logger.warning('上传内容超过大小限制')
        return render_template(
            'error.html',
            error='文件过大：单文件上限 80MB，单次合计上限 100MB，请拆分或压缩后重试',
        ), 413

    @app.errorhandler(500)
    def server_error(e):
        logger.error(f"服务器内部错误: {e}", exc_info=True)
        return render_template('error.html', error='服务器内部错误 (500)'), 500

    return app

app = create_app()

# 错误处理装饰器
def handle_errors(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        try:
            return f(*args, **kwargs)
        except HTTPException:
            # 413/404 等交给 Flask 的 errorhandler 处理（保留状态码与友好文案），
            # 否则会被当成普通异常渲染成 500 的通用错误页
            raise
        except server_connect.QueryError as e:
            logger.error(f"数据库错误 in {f.__name__}: {e}", exc_info=True)
            return render_template('error.html', error='数据库连接失败，请稍后重试'), 500
        except Exception as e:
            logger.error(f"Error in {f.__name__}: {str(e)}", exc_info=True)
            flash('操作出错，详情请查看服务日志', "error")
            return render_template('error.html', error='操作出错，详情请查看服务日志'), 500
    return decorated_function

# 文件类型验证
def allowed_file(filename: str) -> bool:
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in app.config['ALLOWED_EXTENSIONS']

# 数据处理函数
def process_delivery_data(data: str, code_name: int) -> Tuple[Optional[pd.DataFrame], Optional[str]]:
    if not data:
        return None, None
    
    data = data.upper()
    # 容忍用户从文档粘贴带来的空格/换行/多斜杠：“ JHS1 / JHS2 ” → ['JHS1','JHS2']
    data_list = [p.strip() for p in data.split('/') if p.strip()]
    if not data_list:
        return None, None
    seout_id = '/'.join(data_list)   # 回显给打印模板的是清洗后的单号
    logger.info(f"格式化输入单号：{data_list}")
    
    try:
        # 一个请求只建一条连接：多单号共用同一条，异常路径也保证关闭
        conn = server_connect.get_connection()
        try:
            results = [server_connect.query_SEord(ds, code_name, conn=conn)
                       for ds in data_list]
        finally:
            conn.close()

        # 过滤掉空的 DataFrame（全部未命中时避免 concat([]) 抛 ValueError）
        non_empty = [df for df in results if not df.empty]
        if not non_empty:
            return None, None

        datas = pd.concat(non_empty)
        
        if datas.empty:
            return None, None

        logger.info(f'合并后的内容: {datas.shape[0]} rows')
        return datas, seout_id
    except Exception as e:
        logger.error(f"数据处理错误: {str(e)}", exc_info=True)
        raise

# 通用打印请求处理
def handle_print_request(request, code_name: int, template_name: str):
    try:
        data = request.form.get("inputEntry")
        if not data:
            # 仅 POST 时提示，GET 直接访问保持页面干净
            if request.method == 'POST':
                flash('请输入查询内容', 'warning')
            return render_template(template_name)
            
        datas, seout_id = process_delivery_data(data, code_name)
        if datas is None or datas.empty:
            flash('未查询到数据', 'warning')
            return render_template(template_name)
            
        # 将 DataFrame 转换为字典列表
        return render_template(template_name, table=datas.to_dict(orient='records'), data=seout_id)
    except server_connect.QueryError as e:
        logger.error(f"数据库错误 in handle_print_request: {e}", exc_info=True)
        flash('数据库连接失败，请稍后重试', "error")
        return render_template(template_name, data=request.form.get('inputEntry', '')), 500
    except Exception as e:
        logger.error(f"Error in handle_print_request: {str(e)}", exc_info=True)
        flash('操作出错，详情请查看服务日志', "error")
        return render_template(template_name, data=request.form.get('inputEntry', '')), 500

# ===== 路由定义 =====
@app.route('/')
def index():
    return render_template('index.html')

@app.route('/qrcode')
def show_qrcode():
    return render_template('qrcode.html')

@app.route('/date_tag/')
def date_tag():
    return send_from_directory('date_tag', 'index.html')

@app.route('/date_tag_view')
def date_tag_view():
    return render_template('date_tag_view.html')

@app.route('/date_tag/<path:path>')
def date_tag_static(path):
    return send_from_directory('date_tag', path)

@app.route('/bartender_tag/')
def bartender_tag():
    return render_template('tag_code2026.html')

# 打印路由：动态注册（7 个路由合并为 1 个列表）
_PRINT_ROUTES = [
    ('yunHaiPrint', 1, 'yunHaiPrint.html'),
    ('jinLiPrint', 2, 'jinLiPrint.html'),
    ('jiuMaoPrint', 3, 'jiuMaoPrint.html'),
    ('qianJi', 4, 'qianJi.html'),
    ('tongtaiying', 5, 'tongtaiying.html'),
    ('fengzhenchang', 6, 'fengzhenchang.html'),
    ('fengzhenchang_copy', 6, 'fengzhenchang_copy.html'),
]

for _route_name, _code, _template in _PRINT_ROUTES:
    def _make_handler(cn=_code, tmpl=_template, name=_route_name):
        @handle_errors
        def handler():
            return handle_print_request(request, cn, tmpl)
        handler.__name__ = name
        return handler
    app.add_url_rule(f'/{_route_name}', _route_name, _make_handler(), methods=['GET', 'POST'])
# 智动力数据处理函数
def process_zhidongli_data(datas: pd.DataFrame) -> pd.DataFrame:
    try:
        # 假设 codeName=2 返回的列名为：['物料名称', '整支规格', '料号', '批号', '订单号', '数量', '备注', '批次号']
        # 根据实际需求选择和重命名列
        newdatas = datas[['订单号', '料号', '物料名称', '数量', '整支规格', '备注', '批号']].copy()
        
        # 解析 '整支规格' 列，并添加健壮性检查
        newdatas[['厚', '宽', '长', '支']] = pd.DataFrame([
            _parse_spec_string(spec) for spec in newdatas['整支规格']
        ], index=newdatas.index)
        
        newdatas.drop('整支规格', axis=1, inplace=True) # 删除原始整支规格列
        
        # 数据映射和重命名
        column_mapping = {
            '订单号': '订单号',
            '料号': '智动力编码',   # 客户物料编码在“料号”（FEntrySelfS0258）；“批次号”通常为空
            '物料名称': '品名',
            '数量': '数量',
            '批号': '批号',
            '备注': '备注',
        }
        newdatas.rename(columns=column_mapping, inplace=True)
        
        newdatas['数量'] = newdatas['数量'].apply(lambda x: round(float(x), 2))

        # 生产日期暂无可靠取值规则（待业务确认），打印时由模板手工填写；
        # 此处留空列，保持模板/调用方字段稳定
        newdatas['生产日期'] = ''
        
        # 重新排列顺序
        return newdatas.loc[:, ['订单号', '智动力编码', '品名', '宽', '长', '厚', '支',
                               '数量', '批号', '生产日期', '备注']]
    except Exception as e:
        logger.error(f"智动力数据处理错误: {str(e)}", exc_info=True)
        raise

# 辅助函数：解析规格字符串
def _parse_spec_string(spec_string: str) -> List[Any]:
    # 示例解析逻辑，需要根据实际的规格字符串格式进行调整
    # 假设格式为 "厚*宽*长*支" 或类似
    parts = re.findall(r'(\d+\.?\d*)[URM]*', str(spec_string))
    # 确保返回固定数量的元素，不足时填充 None 或默认值
    parsed_values = [float(p) if p else None for p in parts]
    return (parsed_values + [None] * 4)[:4] # 确保返回4个元素

@app.route('/zhidongli', methods=['GET', 'POST'])
@handle_errors
def zhidongli():
    try:
        data = request.form.get("inputEntry")
        if not data:
            if request.method == 'POST':
                flash('请输入查询内容', 'warning')
            return render_template('zhidongli.html')
            
        datas, seout_id = process_delivery_data(data, 2)
        if datas is None or datas.empty:
            flash('未查询到数据', 'warning')
            return render_template('zhidongli.html')
            
        processed_data = process_zhidongli_data(datas)
        logger.info(f'处理后的数据: {processed_data.shape[0]} rows')
        
        return render_template('zhidongli.html',
                             tables=processed_data.to_dict(orient='records'),
                             data=seout_id,
                             names=processed_data.columns)
    except server_connect.QueryError as e:
        logger.error(f"数据库错误 in zhidongli route: {e}", exc_info=True)
        flash('数据库连接失败，请稍后重试', "error")
        return render_template('zhidongli.html', data=request.form.get('inputEntry', '')), 500
    except Exception as e:
        logger.error(f"Error in zhidongli route: {str(e)}", exc_info=True)
        flash('操作出错，详情请查看服务日志', "error")
        return render_template('zhidongli.html', data=request.form.get('inputEntry', '')), 500

# 物料查询处理函数
def process_material_query(q_data: str, query_func) -> Tuple[Optional[pd.DataFrame], str]:
    q_data = (q_data or '').strip()
    if '/' in q_data:
        conditions = [c.strip() for c in q_data.split('/')]
        if len(conditions) != 2 or not all(conditions):
            raise ValueError("查询格式错误：请使用'/'分隔两个查询条件")
            
        datas = query_func(conditions[0])
        if datas.empty:
            return pd.DataFrame(), "多条件查询" # 返回空 DataFrame
        
        # regex=False：用户输入按字面量匹配，避免 "20*"、"(" 之类被当正则（误匹配或抛错）
        # 第二个条件与页面文案对齐：名称 / 规格 / 代码（旧代码只比名称与规格，搜代码会查不到）
        pattern = conditions[1]
        mask = pd.Series(False, index=datas.index)
        for col in ('物料名称', '规格型号', '物料代码', '短代码'):
            if col in datas.columns:
                mask |= datas[col].astype(str).str.contains(pattern, na=False, regex=False)
        result = datas.loc[mask]
        return result, "多条件查询"
    else:
        return query_func(q_data), "单条件查询"

@app.route('/queryMaterial', methods=['GET', 'POST'])
@handle_errors
def queryMaterial():
    try:
        q_data = request.form.get('material')
        if not q_data:
            return render_template('queryMaterial.html')
            
        logger.info(f"查询输入: {q_data}")
        result, query_type = process_material_query(q_data, server_connect.queryMaterial)
        
        if result.empty:
            logger.warning(f"未查询到数据: {q_data}")
            # 提示显示在下方查询结果区域内（不再用顶部 flash）
            return render_template('queryMaterial.html',
                                   message='未查询到数据，请检查输入', q=q_data)
            
        logger.info(f"{query_type}成功: {result.shape[0]} 条记录")
        truncated = bool(getattr(result, 'attrs', {}).get('truncated'))
        if truncated:
            logger.info(f"结果被截断到前 {server_connect.MATERIAL_LIMIT} 条: {q_data}")
        return render_template('queryMaterial.html', datas=result.iterrows(), q=q_data,
                               truncated=truncated)
    except ValueError as ve:
        # 用户输入格式问题：不是服务端故障，保持 200
        logger.warning(f"查询格式错误: {str(ve)}")
        return render_template('queryMaterial.html', message=str(ve),
                               q=request.form.get('material', ''))
    except server_connect.QueryError as e:
        logger.error(f"数据库错误 in queryMaterial: {e}", exc_info=True)
        return render_template('queryMaterial.html', message='数据库连接失败，请稍后重试',
                               message_category='error',
                               q=request.form.get('material', '')), 500
    except Exception as e:
        logger.error(f"Error in queryMaterial: {str(e)}", exc_info=True)
        return render_template('queryMaterial.html', message='查询出错，详情请查看服务日志',
                               message_category='error',
                               q=request.form.get('material', '')), 500

@app.route('/LSMqueryMaterial', methods=['GET', 'POST'])
@handle_errors
def LSMqueryMaterial():
    try:
        q_data = request.form.get('material')
        if not q_data:
            return render_template('LSMqueryMaterial.html')
            
        logger.info(f"LSM查询输入: {q_data}")
        result, query_type = process_material_query(q_data, server_connect.LSMqueryMaterial)
        
        if result.empty:
            logger.warning(f"LSM未查询到数据: {q_data}")
            # 提示显示在下方查询结果区域内（不再用顶部 flash）
            return render_template('LSMqueryMaterial.html',
                                   message='未查询到数据，请检查输入', q=q_data)
            
        logger.info(f"LSM{query_type}成功: {result.shape[0]} 条记录")
        truncated = bool(getattr(result, 'attrs', {}).get('truncated'))
        if truncated:
            logger.info(f"LSM 结果被截断到前 {server_connect.MATERIAL_LIMIT} 条: {q_data}")
        return render_template('LSMqueryMaterial.html', datas=result.iterrows(), q=q_data,
                               truncated=truncated)
    except ValueError as ve:
        # 用户输入格式问题：不是服务端故障，保持 200
        logger.warning(f"LSM查询格式错误: {str(ve)}")
        return render_template('LSMqueryMaterial.html', message=str(ve),
                               q=request.form.get('material', ''))
    except server_connect.QueryError as e:
        logger.error(f"数据库错误 in LSMqueryMaterial: {e}", exc_info=True)
        return render_template('LSMqueryMaterial.html', message='数据库连接失败，请稍后重试',
                               message_category='error',
                               q=request.form.get('material', '')), 500
    except Exception as e:
        logger.error(f"Error in LSMqueryMaterial: {str(e)}", exc_info=True)
        return render_template('LSMqueryMaterial.html', message='查询出错，详情请查看服务日志',
                               message_category='error',
                               q=request.form.get('material', '')), 500

if __name__ == '__main__':
    app.run(debug=True, host='0.0.0.0')

# ============================================================
# PDF / 扫描件 翻译（复用 vendored pdftranslate 流水线）
# ============================================================
@app.route('/pdf_translate', methods=['GET', 'POST'])
@handle_errors
def pdf_translate():
    if request.method == 'POST':
        uploads = request.files.getlist('files')
        files: List[Tuple[str, Any]] = []
        for f in uploads:
            if not f or not f.filename:
                continue
            # 传 FileStorage 本身：落盘时才分块读取，不再整包 f.read() 进内存
            files.append((f.filename, f))

        model_id = request.form.get('model') or pdf_translate_jobs.default_model()
        pages = request.form.get('pages', '')
        try:
            dpi = int(request.form.get('dpi') or 250)
        except ValueError:
            dpi = 250
        want_pdf = request.form.get('want_pdf') == 'on'
        want_html = request.form.get('want_html') == 'on'
        want_md = request.form.get('want_md') == 'on'
        if not (want_pdf or want_html or want_md):
            want_pdf = want_html = want_md = True
        mock = request.form.get('mock') == 'on'

        try:
            job_id, err = pdf_translate_jobs.create_job(
                files=files, model_id=model_id, pages=pages, dpi=dpi,
                want_pdf=want_pdf, want_html=want_html, want_md=want_md,
                text_layer=request.form.get('text_layer', 'auto'), mock=mock,
            )
        except pdf_translate_jobs.UploadTooLarge as e:
            logger.warning(f'上传超限，已中止: {e}')
            return render_template('error.html', error=str(e)), 413
        if err:
            flash(err, 'warning')
            return render_template('pdf_translate.html',
                                   models=pdf_translate_jobs.available_models(),
                                   default_model=pdf_translate_jobs.default_model(),
                                   jobs=pdf_translate_jobs.list_jobs())
        logger.info(f"PDF 翻译任务已创建: {job_id}")
        return redirect(url_for('pdf_translate', job=job_id))

    return render_template('pdf_translate.html',
                           models=pdf_translate_jobs.available_models(),
                           default_model=pdf_translate_jobs.default_model(),
                           jobs=pdf_translate_jobs.list_jobs(),
                           job=request.args.get('job', ''))


@app.route('/pdf_translate/status/<job_id>')
def pdf_translate_status(job_id: str):
    job = pdf_translate_jobs.get_job(job_id)
    if not job:
        return jsonify({'error': '任务不存在或已过期'}), 404
    return jsonify(job)


@app.route('/pdf_translate/download/<job_id>/<path:name>')
def pdf_translate_download(job_id: str, name: str):
    workdir = pdf_translate_jobs.job_dir(job_id)
    if not workdir:
        flash('任务不存在或已过期', 'warning')
        return redirect(url_for('pdf_translate'))
    out_dir = (workdir / 'out').resolve()
    target = (out_dir / name).resolve()
    if not str(target).startswith(str(out_dir)) or not target.is_file():
        flash('文件不存在', 'warning')
        return redirect(url_for('pdf_translate'))
    return send_from_directory(out_dir, name, as_attachment=True)
