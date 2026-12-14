// @vitest-environment jsdom
import { createPinia } from 'pinia';
import { createApp, nextTick } from 'vue';
import { describe, expect, it, vi } from 'vitest';
import { useDocumentStore } from '@/stores/documents';
import type { UploadJob } from '@/types/document';
import UploadSection from './UploadSection.vue';

vi.mock('@/utils/api', () => ({ default: {} }));

describe('UploadSection', () => {
  it('shows live counts while collapsed and stops estimating outside encoding', async ({
    onTestFinished,
  }) => {
    const root = document.createElement('div');
    const app = createApp(UploadSection);
    app.use(createPinia());
    app.mount(root);
    const store = useDocumentStore();

    onTestFinished(() => app.unmount());

    const job: UploadJob = {
      job_id: 'upload',
      status: 'running',
      current_step: 'vector_store',
      message: '正在计算向量',
      total_chunks: 238,
      encoded_chunks: 4,
      processed_chunks: 0,
      steps: store.createUploadSteps(),
    };
    const render = async (patch: Partial<UploadJob>) => {
      store.syncUploadJob({ ...job, ...patch });
      await nextTick();
      return root.querySelector('.upload-progress-header')!.textContent;
    };
    store.isUploading = true;
    store.selectedFile = new File(['pdf'], '民法典.pdf');
    store.uploadProgressCollapsed = true;
    expect(await render({})).toContain('估算中');
    expect(root.textContent).not.toContain('等待上传');
    expect(root.querySelector<HTMLButtonElement>('.upload-dropzone')?.disabled).toBe(true);

    const sample = {
      encoded_chunks: 56,
      processed_chunks: 50,
      chunks_per_second: 1.75,
      eta_seconds: 104,
    };
    const progress = await render(sample);
    expect(progress).toContain('已计算 56 / 238');
    expect(progress).toContain('已写入 50 / 238');
    expect(progress).toContain('1.75 片段/秒');
    expect(progress).toContain('预计剩余 1 分 44 秒');
    expect(await render({ ...sample, encoded_chunks: 238 })).not.toContain('预计剩余');

    for (const status of [
      'retry_wait',
      'failed',
      'dead_letter',
      'cancelled',
      'completed',
    ] as const) {
      const text = await render({ ...sample, status });
      expect(text).not.toMatch(/片段\/秒|估算中|预计剩余/);
    }
    expect(store.vectorProgress).toBeNull();

    const message = '入库失败，单个片段的向量计算超时（EMBEDDING_TIMEOUT）';
    const steps = store.createUploadSteps();
    steps[4] = { ...steps[4], status: 'failed', message };
    store.uploadProgressCollapsed = false;
    await render({ status: 'failed', message, steps });
    expect(root.textContent?.match(/EMBEDDING_TIMEOUT/g)).toHaveLength(1);
    expect(root.querySelector('.upload-step-failed')).not.toBeNull();
    expect(root.querySelector('.upload-error')?.textContent).toBe(message);
  });
});
