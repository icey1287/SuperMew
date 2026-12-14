import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, afterEach, describe, expect, it, vi } from 'vitest';
import { useDocumentStore } from './documents';
import api from '@/utils/api';
import type { DeleteJob, UploadJob } from '@/types/document';

vi.mock('@/utils/api', () => ({
  default: {
    get: vi.fn(),
    post: vi.fn(),
    delete: vi.fn(),
  },
}));

const flushPromises = async () => {
  await Promise.resolve();
  await Promise.resolve();
};

const createUploadJob = (overrides: Partial<UploadJob> = {}): UploadJob => ({
  job_id: 'job_upload_1',
  total_chunks: 0,
  processed_chunks: 0,
  encoded_chunks: 0,
  status: 'running',
  message: '正在写入向量：450 / 770',
  steps: [
    {
      key: 'upload',
      label: '文档上传',
      percent: 100,
      status: 'completed',
      message: '文档上传完成',
    },
    {
      key: 'reserve',
      label: '准备文件',
      percent: 100,
      status: 'completed',
      message: '文件已保存',
    },
    {
      key: 'parse',
      label: '解析与分块',
      percent: 100,
      status: 'completed',
      message: '解析完成',
    },
    {
      key: 'parent_store',
      label: '写入父级分块',
      percent: 100,
      status: 'completed',
      message: '写入父级分块完成',
    },
    {
      key: 'vector_store',
      label: '向量计算与写入',
      percent: 58,
      status: 'running',
      message: '450 / 770',
    },
    { key: 'verify', label: '索引一致性核验', percent: 0, status: 'pending', message: '' },
    { key: 'publish', label: '发布文档', percent: 0, status: 'pending', message: '' },
  ],
  ...overrides,
});

const createDeleteJob = (overrides: Partial<DeleteJob> = {}): DeleteJob => ({
  job_id: 'delete-job-1',
  filename: 'guide.pdf',
  document_id: 'doc-1',
  document_version_id: 'version-1',
  status: 'running',
  message: '文档已停止检索，正在清理文件和索引',
  created_at: '2026-07-16T01:00:00Z',
  updated_at: '2026-07-16T01:01:00Z',
  steps: [
    { key: 'prepare', label: '停止检索文档', percent: 100, status: 'completed', message: '' },
    { key: 'milvus', label: '清理向量索引', percent: 20, status: 'running', message: '正在清理' },
    {
      key: 'parent_store',
      label: '清理父级分块与缓存',
      percent: 0,
      status: 'pending',
      message: '',
    },
    { key: 'object_store', label: '删除文件', percent: 0, status: 'pending', message: '' },
    { key: 'finalize', label: '确认清理状态', percent: 0, status: 'pending', message: '' },
  ],
  ...overrides,
});

describe('document upload polling', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    vi.useFakeTimers();
    vi.clearAllMocks();
  });

  afterEach(() => {
    const store = useDocumentStore();
    store.stopUploadJobPolling();
    store.stopAllDeleteJobPolling();
    vi.unstubAllGlobals();
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it('loads documents and both durable job feeds during workspace initialization', async () => {
    const store = useDocumentStore();
    vi.mocked(api.get).mockImplementation((url: string) => {
      if (url === '/documents') {
        return Promise.resolve({ data: { documents: [] } });
      }
      if (url === '/documents/upload/jobs' || url === '/documents/delete/jobs') {
        return Promise.resolve({ data: [] });
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });

    await store.initializeDocumentWorkspace();

    expect(api.get).toHaveBeenCalledWith('/documents');
    expect(api.get).toHaveBeenCalledWith('/documents/upload/jobs');
    expect(api.get).toHaveBeenCalledWith('/documents/delete/jobs');
  });

  it('restores the newest durable active upload job and resumes polling', async () => {
    const store = useDocumentStore();
    const older = createUploadJob({
      job_id: 'job-upload-old',
      filename: 'guide.pdf',
      status: 'running',
      created_at: '2026-07-16T00:01:00Z',
      updated_at: '2026-07-16T00:05:00Z',
    });
    const newest = createUploadJob({
      job_id: 'job-upload-new',
      filename: 'guide.pdf',
      status: 'retry_wait',
      message: '等待重试',
      created_at: '2026-07-16T00:02:00Z',
      updated_at: '2026-07-16T00:02:00Z',
    });

    vi.mocked(api.get).mockImplementation((url: string) => {
      if (url === '/documents/upload/jobs') {
        return Promise.resolve({ data: [older, newest] });
      }
      if (url === '/documents/upload/jobs/job-upload-new') {
        return Promise.resolve({ data: newest });
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });

    await store.restoreDurableUploadJob();
    await flushPromises();

    expect(store.activeUploadJobId).toBe('job-upload-new');
    expect(store.isUploading).toBe(true);
    expect(store.selectedFile).toBeNull();
    expect(store.uploadProgress).toBe('等待重试');
    expect(store.uploadPollTimer).not.toBeNull();
    expect(api.get).toHaveBeenCalledWith('/documents/upload/jobs');
    expect(api.get).toHaveBeenCalledWith('/documents/upload/jobs/job-upload-new');
  });

  it('restores the last failure with confirmed counts without polling or estimating', async () => {
    const store = useDocumentStore();
    const failed = createUploadJob({
      filename: '民法典.pdf',
      status: 'failed',
      current_step: 'vector_store',
      encoded_chunks: 108,
      processed_chunks: 100,
      total_chunks: 238,
      message: '入库失败，向量计算超时（PROVIDER_TIMEOUT）',
    });
    vi.mocked(api.get).mockResolvedValueOnce({ data: [failed] });
    await store.restoreDurableUploadJob();

    expect(store.uploadProgress).toContain('PROVIDER_TIMEOUT');
    expect(store.uploadFilename).toBe('民法典.pdf');
    expect(store.vectorProgress).toMatchObject({
      encoded: 108,
      written: 100,
      total: 238,
      measuring: false,
    });
    expect(store.isUploading).toBe(false);
    expect(store.uploadPollTimer).toBeNull();
  });

  it('lets a newer terminal upload job fence an older active job for the same document', async () => {
    const store = useDocumentStore();
    vi.mocked(api.get).mockResolvedValue({
      data: [
        createUploadJob({
          job_id: 'job-upload-completed',
          filename: 'guide.pdf',
          status: 'completed',
          updated_at: '2026-07-16T00:03:00Z',
        }),
        createUploadJob({
          job_id: 'job-upload-stale',
          filename: 'guide.pdf',
          status: 'running',
          updated_at: '2026-07-16T00:02:00Z',
        }),
      ],
    });

    await store.restoreDurableUploadJob();

    expect(store.activeUploadJobId).toBe('');
    expect(store.isUploading).toBe(false);
    expect(store.uploadPollTimer).toBeNull();
    expect(api.get).toHaveBeenCalledTimes(1);
  });

  it('restores a running retirement job with a placeholder and resumes polling', async () => {
    const store = useDocumentStore();
    const running = createDeleteJob();
    vi.mocked(api.get).mockImplementation((url: string) => {
      if (url === '/documents/delete/jobs') {
        return Promise.resolve({ data: [running] });
      }
      if (url === '/documents/delete/jobs/delete-job-1') {
        return Promise.resolve({ data: running });
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });

    await store.restoreDurableDeleteJobs();
    await flushPromises();

    expect(store.deleteJobs['guide.pdf']).toMatchObject({
      jobId: 'delete-job-1',
      documentId: 'doc-1',
      status: 'running',
    });
    expect(store.documents).toContainEqual(
      expect.objectContaining({
        filename: 'guide.pdf',
        document_id: 'doc-1',
        status: 'deleted',
      })
    );
    expect(store.deletePollTimers['guide.pdf']).toBeDefined();
    expect(api.get).toHaveBeenCalledWith('/documents/delete/jobs/delete-job-1');
  });

  it('restores physical cleanup failure metadata without polling', async () => {
    const store = useDocumentStore();
    const cleanupPending = createDeleteJob({
      status: 'cleanup_failed',
      message: '文档已停止检索，清理失败，请联系管理员重试',
      dead_letter_job_ids: ['cleanup-1', 'cleanup-2'],
    });
    vi.mocked(api.get).mockResolvedValue({ data: [cleanupPending] });

    await store.restoreDurableDeleteJobs();

    expect(store.deleteJobs['guide.pdf']).toMatchObject({
      status: 'cleanup_failed',
      deadLetterJobIds: ['cleanup-1', 'cleanup-2'],
    });
    expect(store.deletePollTimers['guide.pdf']).toBeUndefined();
    expect(store.documents.some((document) => document.filename === 'guide.pdf')).toBe(true);
    expect(api.get).toHaveBeenCalledTimes(1);
  });

  it('locks duplicate document deletion as soon as the first request starts', async () => {
    const store = useDocumentStore();
    const confirmSpy = vi.fn(() => true);
    vi.stubGlobal('confirm', confirmSpy);
    let resolveDelete: ((value: any) => void) | undefined;
    vi.mocked(api.delete).mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveDelete = resolve;
        })
    );

    const first = store.deleteDocument('guide.pdf');
    const duplicate = store.deleteDocument('guide.pdf');

    expect(store.deleteJobs['guide.pdf']).toMatchObject({
      status: 'running',
      message: '正在提交删除任务...',
    });
    expect(confirmSpy).toHaveBeenCalledTimes(1);
    expect(api.delete).toHaveBeenCalledTimes(1);

    resolveDelete?.({
      data: {
        job_id: 'delete-job-1',
        message: '文档已停止检索，等待清理文件和索引',
      },
    });
    await first;
    await duplicate;
    expect(api.delete).toHaveBeenCalledTimes(1);
  });

  it('does not restore an old retirement over a newer reupload', async () => {
    const store = useDocumentStore();
    store.documents = [
      {
        filename: 'guide.pdf',
        file_type: 'PDF',
        chunk_count: 1,
        uploaded_at: '2026-07-16T02:00:00Z',
      },
    ];
    vi.mocked(api.get).mockResolvedValue({
      data: [createDeleteJob({ created_at: '2026-07-16T01:00:00Z' })],
    });

    await store.restoreDurableDeleteJobs();

    expect(store.deleteJobs['guide.pdf']).toBeUndefined();
    expect(store.deletePollTimers['guide.pdf']).toBeUndefined();
    expect(store.documents).toHaveLength(1);
  });

  it('does not let a completed old retirement remove a newer reupload', async () => {
    const store = useDocumentStore();
    store.documents = [
      {
        filename: 'guide.pdf',
        file_type: 'PDF',
        chunk_count: 1,
        uploaded_at: '2026-07-16T02:00:00Z',
      },
    ];
    store.setDeleteJob('guide.pdf', {
      jobId: 'delete-job-1',
      status: 'running',
      message: '旧删除任务',
      collapsed: false,
      steps: store.createDeleteSteps(),
    });
    vi.mocked(api.get).mockResolvedValue({
      data: [
        createDeleteJob({
          status: 'completed',
          created_at: '2026-07-16T01:00:00Z',
          updated_at: '2026-07-16T03:00:00Z',
        }),
      ],
    });

    await store.restoreDurableDeleteJobs();
    await flushPromises();

    expect(store.deleteJobs['guide.pdf']).toBeUndefined();
    expect(store.documents).toHaveLength(1);
    expect(store.documents[0].uploaded_at).toBe('2026-07-16T02:00:00Z');
  });

  it('continues polling upload progress until the active job completes', async () => {
    const store = useDocumentStore();
    const runningJob = createUploadJob();
    const completedJob = createUploadJob({
      status: 'completed',
      message: '文档处理完成',
      steps: [
        ...runningJob.steps.slice(0, 4),
        {
          key: 'vector_store',
          label: '向量计算与写入',
          percent: 100,
          status: 'completed',
          message: '770 / 770',
        },
        {
          key: 'verify',
          label: '索引一致性核验',
          percent: 100,
          status: 'completed',
          message: '存储内容一致',
        },
        {
          key: 'publish',
          label: '发布文档',
          percent: 100,
          status: 'completed',
          message: '新版本已发布',
        },
      ],
    });
    const jobResponses = [runningJob, completedJob];

    vi.mocked(api.get).mockImplementation((url: string) => {
      if (url === '/documents') {
        return Promise.resolve({
          data: {
            documents: [{ filename: 'wuthering-waves.pdf', file_type: 'PDF', chunk_count: 770 }],
          },
        });
      }
      if (url === '/documents/upload/jobs/job_upload_1') {
        return Promise.resolve({ data: jobResponses.shift() || completedJob });
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });

    store.isUploading = true;
    store.selectedFile = { name: 'wuthering-waves.pdf' } as File;

    store.startUploadJobPolling('job_upload_1');
    await flushPromises();

    expect(store.activeUploadJobId).toBe('job_upload_1');
    expect(store.uploadProgress).toBe('正在写入向量：450 / 770');
    expect(store.uploadSteps.find((step) => step.key === 'vector_store')).toMatchObject({
      percent: 58,
      status: 'running',
    });
    expect(store.uploadPollTimer).not.toBeNull();

    await vi.advanceTimersByTimeAsync(1000);
    await flushPromises();

    expect(store.uploadProgress).toBe('文档处理完成');
    expect(store.uploadSteps.find((step) => step.key === 'vector_store')).toMatchObject({
      percent: 100,
      status: 'completed',
    });
    expect(store.isUploading).toBe(false);
    expect(store.selectedFile).toBeNull();
    expect(store.uploadPollTimer).toBeNull();
    expect(store.documents).toEqual([
      { filename: 'wuthering-waves.pdf', file_type: 'PDF', chunk_count: 770 },
    ]);
  });

  it('keeps polling while a durable job waits to retry', async () => {
    const store = useDocumentStore();
    const retryingJob = createUploadJob({
      status: 'retry_wait',
      message: '向量计算与写入暂时失败，等待重试',
      next_retry_at: '2026-07-17T10:30:00Z',
    });
    const stagedJob = createUploadJob({
      status: 'staged',
      message: '索引已核验，等待发布',
    });
    const responses = [retryingJob, stagedJob];

    vi.mocked(api.get).mockImplementation((url: string) => {
      if (url === '/documents/upload/jobs/job_upload_1') {
        return Promise.resolve({ data: responses.shift() || stagedJob });
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });

    store.isUploading = true;
    store.startUploadJobPolling('job_upload_1');
    await flushPromises();

    expect(store.uploadProgress).toContain('向量计算与写入暂时失败，等待重试');
    expect(store.uploadProgress).toContain('下次重试');
    expect(store.uploadPollTimer).not.toBeNull();
    expect(store.isUploading).toBe(true);

    await vi.advanceTimersByTimeAsync(1000);
    await flushPromises();

    expect(store.uploadProgress).toBe('索引已核验，等待发布');
    expect(store.uploadPollTimer).not.toBeNull();
    expect(store.isUploading).toBe(true);
  });

  it('stops polling after a replaced upload has been cleaned up', async () => {
    const store = useDocumentStore();
    vi.mocked(api.get)
      .mockRejectedValueOnce({ response: { status: 404 } })
      .mockResolvedValueOnce({ data: { documents: [{ filename: 'updated.pdf' }] } });
    store.isUploading = true;
    store.startUploadJobPolling('removed');
    await vi.advanceTimersByTimeAsync(2000);
    expect(api.get).toHaveBeenCalledTimes(2);
    expect(store.isUploading).toBe(false);
    expect(store.uploadPollTimer).toBeNull();
    expect(store.vectorProgress).toBeNull();
    expect(store.workspaceNotice).toContain('任务已结束');
    expect(store.uploadSteps).toHaveLength(0);
    expect(store.documents[0].filename).toBe('updated.pdf');
  });

  it('keeps tracking an upload when only progress transport fails', async () => {
    const store = useDocumentStore();
    vi.mocked(api.get).mockRejectedValue(new TypeError('offline'));

    store.syncUploadJob(
      createUploadJob({
        current_step: 'vector_store',
        total_chunks: 238,
        encoded_chunks: 8,
        chunks_per_second: 2,
        eta_seconds: 115,
      })
    );
    expect(store.vectorProgress?.measuring).toBe(true);
    store.isUploading = true;
    store.startUploadJobPolling('job_upload_1');
    await flushPromises();

    expect(store.isUploading).toBe(true);
    expect(store.uploadPollTimer).not.toBeNull();
    expect(store.uploadProgress).toContain('后台任务仍在继续');
    expect(store.uploadProgress).toContain('自动重试');
    expect(store.vectorProgress).toBeNull();
  });

  it('keeps tracking a deletion when only progress transport fails', async () => {
    const store = useDocumentStore();
    store.setDeleteJob('guide.pdf', {
      jobId: 'delete-job-1',
      status: 'running',
      message: '正在清理',
      collapsed: false,
      steps: store.createDeleteSteps(),
    });
    vi.mocked(api.get).mockRejectedValue(new TypeError('offline'));

    store.startDeleteJobPolling('guide.pdf', 'delete-job-1');
    await flushPromises();

    expect(store.deleteJobs['guide.pdf']).toMatchObject({ status: 'running' });
    expect(store.deleteJobs['guide.pdf'].message).toContain('后台清理仍在继续');
    expect(store.deleteJobs['guide.pdf'].message).toContain('自动重试');
    expect(store.deletePollTimers['guide.pdf']).toBeDefined();
  });

  it.each(['failed', 'cancelled', 'dead_letter'] as const)(
    'stops polling when a durable job reaches %s',
    async (status) => {
      const store = useDocumentStore();
      vi.mocked(api.get).mockResolvedValue({
        data: createUploadJob({ status, message: `任务状态：${status}` }),
      });

      store.isUploading = true;
      store.selectedFile = { name: 'wuthering-waves.pdf' } as File;
      store.startUploadJobPolling('job_upload_1');
      await flushPromises();

      expect(store.uploadProgress).toBe(`任务状态：${status}`);
      expect(store.uploadPollTimer).toBeNull();
      expect(store.isUploading).toBe(false);
      expect(store.selectedFile).not.toBeNull();

      await vi.advanceTimersByTimeAsync(1000);
      expect(api.get).toHaveBeenCalledTimes(1);
    }
  );

  it('keeps the completed upload terminal state when document refresh fails', async () => {
    const store = useDocumentStore();
    const completedJob = createUploadJob({
      status: 'completed',
      message: '文档已发布',
    });
    vi.mocked(api.get).mockImplementation((url: string) => {
      if (url === '/documents/upload/jobs/job_upload_1') {
        return Promise.resolve({ data: completedJob });
      }
      if (url === '/documents') {
        return Promise.reject(new Error('catalog temporarily unavailable'));
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });

    store.isUploading = true;
    store.selectedFile = { name: 'guide.pdf' } as File;
    store.startUploadJobPolling('job_upload_1');
    await flushPromises();
    await flushPromises();
    await vi.runAllTimersAsync();
    await flushPromises();

    expect(store.isUploading).toBe(false);
    expect(store.selectedFile).toBeNull();
    expect(store.uploadPollTimer).toBeNull();
    expect(store.uploadProgress).toContain('文档已发布');
    expect(store.uploadProgress).toContain('目录刷新失败');
    expect(store.uploadProgress).not.toContain('进度查询失败');
  });

  it('shows a physical cleanup failure immediately and stops polling', async () => {
    const store = useDocumentStore();
    store.setDeleteJob('guide.pdf', {
      jobId: 'delete-job-1',
      status: 'running',
      message: '正在删除',
      collapsed: false,
      steps: store.createDeleteSteps(),
    });
    vi.mocked(api.get).mockResolvedValue({
      data: {
        job_id: 'delete-job-1',
        status: 'cleanup_failed',
        message: '文档已撤销，但物理索引清理失败，需要管理员受控重试',
        steps: store.createDeleteSteps(),
      },
    });

    store.startDeleteJobPolling('guide.pdf', 'delete-job-1');
    await flushPromises();

    expect(store.deleteJobs['guide.pdf'].status).toBe('cleanup_failed');
    expect(store.deletePollTimers['guide.pdf']).toBeUndefined();
    expect(store.isDeleteActionLocked('guide.pdf')).toBe(true);
  });

  it('serializes delete polls and ignores an older job response', async () => {
    const store = useDocumentStore();
    let resolveFirst: ((value: any) => void) | undefined;
    vi.mocked(api.get).mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveFirst = resolve;
        })
    );
    store.setDeleteJob('guide.pdf', {
      jobId: 'delete-job-1',
      status: 'running',
      message: '旧任务',
      collapsed: false,
      steps: store.createDeleteSteps(),
    });

    store.startDeleteJobPolling('guide.pdf', 'delete-job-1');
    await vi.advanceTimersByTimeAsync(1000);
    expect(api.get).toHaveBeenCalledTimes(1);

    store.setDeleteJob('guide.pdf', {
      jobId: 'delete-job-2',
      status: 'running',
      message: '新任务',
    });
    resolveFirst?.({
      data: {
        job_id: 'delete-job-1',
        status: 'completed',
        message: '旧任务完成',
        steps: store.createDeleteSteps(),
      },
    });
    await flushPromises();

    expect(store.deleteJobs['guide.pdf'].jobId).toBe('delete-job-2');
    expect(store.deleteJobs['guide.pdf'].message).toBe('新任务');
  });
});
