"""B3 回归：上传流式落盘 / 排队 / 状态一致性 / 磁盘回收 / 任务生命周期。

全部走 mock 模式，不调模型。
"""

import io
import shutil
import time
import unittest
import uuid

import pdf_translate_jobs as jobs

from tests import support


def _job_dirs() -> set[str]:
    return {p.name for p in jobs.WORK_ROOT.iterdir() if p.is_dir()}


def _wait(job_id: str, timeout: float = 60.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = jobs.get_job(job_id)
        if job and job['status'] in ('done', 'failed'):
            return job
        time.sleep(0.1)
    raise AssertionError(f'任务 {job_id} 未在 {timeout}s 内结束：{jobs.get_job(job_id)}')


class CreateJobValidationTest(unittest.TestCase):
    def setUp(self):
        support.clear_jobs()

    def test_bad_pages_rejected_without_directory(self):
        before = _job_dirs()
        job_id, err = jobs.create_job(
            files=[('a.pdf', support.make_sample_pdf())],
            model_id='qwen', pages='abc', mock=True,
        )
        self.assertIsNone(job_id)
        self.assertIn('页码格式不对', err)
        self.assertEqual(_job_dirs(), before, '输入不合法时不应留下 job 目录')

    def test_reversed_range_rejected(self):
        job_id, err = jobs.create_job(
            files=[('a.pdf', support.make_sample_pdf())],
            model_id='qwen', pages='3-1', mock=True,
        )
        self.assertIsNone(job_id)
        self.assertIn('页码范围不对', err)

    def test_upload_too_large_raises_and_cleans_dir(self):
        before = _job_dirs()
        old = jobs.MAX_FILE_BYTES
        jobs.MAX_FILE_BYTES = 1024
        try:
            with self.assertRaises(jobs.UploadTooLarge):
                jobs.create_job(files=[('big.pdf', b'%PDF-1.4' + b'x' * 4096)],
                                model_id='qwen', mock=True)
        finally:
            jobs.MAX_FILE_BYTES = old
        self.assertEqual(_job_dirs(), before, '超限中止后不应留下 job 目录')

    def test_reserved_and_long_names_are_sanitized(self):
        self.assertEqual(jobs._safe_filename('CON.pdf'), '_CON.pdf')
        self.assertEqual(jobs._safe_filename('nul'), '_nul')
        self.assertEqual(jobs._safe_filename('../../evil.pdf'), 'evil.pdf')
        self.assertEqual(jobs._safe_filename('C:\\Windows\\evil.pdf'), 'evil.pdf')
        safe = jobs._safe_filename('a' * 300 + '.pdf')
        self.assertLessEqual(len(safe), jobs.MAX_FILENAME_CHARS)
        self.assertTrue(safe.endswith('.pdf'))

    def test_save_oserror_returns_error_and_cleans_dir(self):
        """磁盘满/权限不足不能留半成品目录，也不能 500（S-3）。"""
        from unittest.mock import patch
        before = _job_dirs()
        with patch.object(jobs, '_save_upload', side_effect=OSError('disk full')):
            job_id, err = jobs.create_job(files=[('a.pdf', b'%PDF-1.4')],
                                          model_id='qwen', mock=True)
        self.assertIsNone(job_id)
        self.assertIn('文件保存失败', err)
        self.assertEqual(_job_dirs(), before)

    def test_stream_input_is_written_chunked(self):
        """FileStorage.stream 走分块写盘，内容与字节数一致。"""
        data = support.make_sample_pdf() + b'\n% padding'
        stream = io.BytesIO(data)
        job_id, err = jobs.create_job(files=[('s.pdf', stream)], model_id='qwen',
                                      mock=True, want_html=False, want_md=False)
        self.assertIsNone(err)
        workdir = jobs.job_dir(job_id)
        try:
            saved = workdir / 'in' / 's.pdf'
            self.assertEqual(saved.read_bytes(), data)
        finally:
            jobs.get_job(job_id)
            support.cleanup_job(job_id)


class DuplicateNameTest(unittest.TestCase):
    def setUp(self):
        support.clear_jobs()

    def test_same_name_two_files_produce_two_outputs(self):
        job_id, err = jobs.create_job(
            files=[('doc.pdf', support.make_sample_pdf('First')),
                   ('doc.pdf', support.make_sample_pdf('Second'))],
            model_id='qwen', mock=True, want_html=False, want_md=True, want_pdf=True,
        )
        self.assertIsNone(err)
        try:
            job = _wait(job_id)
            self.assertEqual(job['status'], 'done', job['error'])
            names = sorted(f['name'] for f in job['files'])
            self.assertEqual(names, ['doc-1.pdf', 'doc.pdf'])
            # 2 个文件 × (双语 PDF + 译文 MD)
            self.assertEqual(len(job['outputs']), 4, job['outputs'])
        finally:
            support.cleanup_job(job_id)


class JobLifecycleTest(unittest.TestCase):
    def setUp(self):
        support.clear_jobs()

    def test_queued_then_done(self):
        job_id, err = jobs.create_job(
            files=[('q.pdf', support.make_sample_pdf())],
            model_id='qwen', mock=True, want_html=False, want_md=False,
        )
        self.assertIsNone(err)
        try:
            # 刚建好时是排队态（执行器可能立刻接手，所以只断言它在这两个态里）
            self.assertIn(jobs.get_job(job_id)['status'], ('queued', 'running', 'done'))
            self.assertEqual(_wait(job_id)['status'], 'done')
        finally:
            support.cleanup_job(job_id)

    def test_three_jobs_all_finish(self):
        ids = []
        for i in range(3):
            job_id, err = jobs.create_job(
                files=[(f'c{i}.pdf', support.make_sample_pdf(f'Concurrent {i}'))],
                model_id='qwen', mock=True, want_html=False, want_md=False,
            )
            self.assertIsNone(err)
            ids.append(job_id)
        try:
            statuses = [_wait(job_id) for job_id in ids]
            self.assertEqual([s['status'] for s in statuses], ['done'] * 3)
            for i, status in zip(ids, statuses):
                self.assertTrue(status['outputs'], f'{i} 没有产物')
        finally:
            for job_id in ids:
                support.cleanup_job(job_id)

    def test_cleared_jobs_404_on_status_and_download(self):
        client = support.make_client()
        support.clear_jobs()
        self.assertEqual(client.get('/pdf_translate/status/nope').status_code, 404)
        # 清空内存表后下载仍按“任务不存在”重定向回列表（保持既有行为）
        resp = client.get('/pdf_translate/download/nope/x.pdf')
        self.assertEqual(resp.status_code, 302)

    def test_prune_removes_oldest_finished_job_and_directory(self):
        oldest = support.register_fake_job()          # status=done
        oldest_dir = jobs.job_dir(oldest)
        self.assertTrue(oldest_dir.is_dir())
        try:
            with jobs._lock:
                for _ in range(jobs.MAX_JOBS_KEPT):
                    jid = 'test-bulk-' + uuid.uuid4().hex[:8]
                    jobs._jobs[jid] = {
                        'id': jid, 'workdir': str(jobs.WORK_ROOT / jid), 'status': 'done',
                        'progress': 100, 'done_pages': 0, 'total_pages': 0, 'logs': [],
                        'files': [], 'outputs': [], 'error': '', 'started': 0.0,
                        'created_ts': time.time(), 'created_label': '', 'model': 'mock',
                        'mock': True,
                    }
                stale = jobs._prune()
            self.assertTrue(stale, '_prune 应返回待删目录，删除移到锁外')
            jobs._remove_dirs(stale)
            self.assertIsNone(jobs.get_job(oldest))
            self.assertFalse(oldest_dir.exists())
        finally:
            with jobs._lock:
                jobs._jobs.clear()

    def _register(self, status: str, created_ts: float, with_dir: bool = True):
        jid = 'prune-' + uuid.uuid4().hex[:8]
        workdir = jobs.WORK_ROOT / jid
        if with_dir:
            (workdir / 'out').mkdir(parents=True, exist_ok=True)
        with jobs._lock:
            jobs._jobs[jid] = {
                'id': jid, 'workdir': str(workdir), 'status': status,
                'progress': 0, 'done_pages': 0, 'total_pages': 0, 'logs': [],
                'files': [], 'outputs': [], 'error': '', 'started': 0.0,
                'created_ts': created_ts, 'created_label': '', 'model': 'mock',
                'mock': True,
            }
        return jid, workdir

    def test_running_and_queued_jobs_are_never_pruned(self):
        """运行中任务一定最旧；按数量淘汰会删掉正在用的目录（B-3）。"""
        now = time.time()
        running, running_dir = self._register('running', now - 1000)
        queued, queued_dir = self._register('queued', now - 900)
        try:
            for i in range(jobs.MAX_JOBS_KEPT):
                self._register('done', now + i)
            with jobs._lock:
                stale = jobs._prune()
            jobs._remove_dirs(stale)
            self.assertIsNotNone(jobs.get_job(running))
            self.assertIsNotNone(jobs.get_job(queued))
            self.assertTrue(running_dir.is_dir())
            self.assertTrue(queued_dir.is_dir())
        finally:
            with jobs._lock:
                jobs._jobs.clear()
            shutil.rmtree(running_dir, ignore_errors=True)
            shutil.rmtree(queued_dir, ignore_errors=True)

    def test_finished_job_is_evicted_to_admit_new_one(self):
        """恰好满 40 条时淘汰最旧完成态，而不是把新任务拒之门外。"""
        now = time.time()
        oldest, _ = self._register('done', now - 100, with_dir=False)
        for i in range(jobs.MAX_JOBS_KEPT - 1):
            self._register('done', now + i, with_dir=False)
        job_id = None
        try:
            job_id, err = jobs.create_job(
                files=[('e.pdf', support.make_sample_pdf())],
                model_id='qwen', mock=True, want_html=False, want_md=False,
            )
            self.assertIsNone(err)
            self.assertIsNone(jobs.get_job(oldest))
            self.assertEqual(len(jobs._jobs), jobs.MAX_JOBS_KEPT)
            _wait(job_id)
        finally:
            if job_id:
                support.cleanup_job(job_id)
            with jobs._lock:
                jobs._jobs.clear()

    def test_limit_rejects_new_job_when_all_are_active(self):
        """达到上限且无可淘汰项时明确拒绝，不静默丢任务（B-3）。"""
        now = time.time()
        for i in range(jobs.MAX_JOBS_TOTAL):
            self._register('running', now + i, with_dir=False)
        before = _job_dirs()
        with self.assertRaises(jobs.JobLimitReached):
            jobs.create_job(files=[('a.pdf', b'%PDF-1.4')], model_id='qwen', mock=True)
        self.assertEqual(_job_dirs(), before, '拒绝时不应创建目录')
        self.assertEqual(len(jobs._jobs), jobs.MAX_JOBS_TOTAL)
        with jobs._lock:
            jobs._jobs.clear()


class UploadRouteTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = support.make_client()

    def setUp(self):
        support.clear_jobs()

    def test_job_limit_returns_503(self):
        from unittest.mock import patch
        with patch.object(jobs, 'create_job',
                          side_effect=jobs.JobLimitReached('翻译任务过多（上限 40 个）')):
            resp = self.client.post(
                '/pdf_translate',
                data={'files': (io.BytesIO(b'%PDF-1.4'), 'a.pdf'),
                      'model': 'qwen', 'mock': 'on'},
                content_type='multipart/form-data',
            )
        self.assertEqual(resp.status_code, 503)
        self.assertIn('翻译任务过多', resp.get_data(as_text=True))

    def test_oversized_single_file_returns_413(self):
        import new_main
        before = _job_dirs()
        old = jobs.MAX_FILE_BYTES
        jobs.MAX_FILE_BYTES = 1024
        try:
            resp = self.client.post(
                '/pdf_translate',
                data={'files': (io.BytesIO(b'%PDF-1.4' + b'x' * 4096), 'big.pdf'),
                      'model': 'qwen', 'mock': 'on'},
                content_type='multipart/form-data',
            )
        finally:
            jobs.MAX_FILE_BYTES = old
        self.assertEqual(resp.status_code, 413)
        self.assertIn('文件过大', resp.get_data(as_text=True))
        self.assertEqual(_job_dirs(), before, '413 时不应留下 job 目录')
        self.assertIsNotNone(new_main.app)


if __name__ == '__main__':
    unittest.main()
