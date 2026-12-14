// @vitest-environment jsdom

import { afterEach, describe, expect, it } from 'vitest';
import { createApp, nextTick, type App } from 'vue';
import { createPinia, setActivePinia } from 'pinia';
import KnowledgeContextPanel from './KnowledgeContextPanel.vue';
import { useChatStore } from '@/stores/chat';
import { useRunsStore } from '@/stores/runs';
import type { RunEventType } from '@/types/chat';

describe('KnowledgeContextPanel', () => {
  let app: App<Element> | null = null;
  let root: HTMLDivElement | null = null;

  afterEach(() => {
    app?.unmount();
    root?.remove();
    app = null;
    root = null;
  });

  function mount() {
    const pinia = createPinia();
    setActivePinia(pinia);
    const chat = useChatStore();
    const runs = useRunsStore();
    const runId = 'run-1';
    const threadId = 'thread-1';
    chat.setViewedThread(threadId, []);
    root = document.createElement('div');
    document.body.appendChild(root);
    app = createApp(KnowledgeContextPanel);
    app.use(pinia);
    app.mount(root);

    const badge = root.querySelector('.context-status')!;
    let sequence = 0;
    async function emit(type: RunEventType, data: Record<string, unknown> = {}) {
      const state = runs.apply({
        schema_version: 1,
        run_id: runId,
        thread_id: threadId,
        type,
        data,
        sequence: ++sequence,
        event_id: 'event-' + sequence,
        timestamp: new Date().toISOString(),
      });
      chat.projectRunState(state);
      await nextTick();
    }
    function load(status: string) {
      chat.setViewedThread(
        threadId,
        chat.mapServerMessages([
          {
            id: 12,
            sequence: 2,
            run_id: runId,
            role: 'assistant',
            status,
            content: '原文',
            timestamp: new Date().toISOString(),
            rag_trace: null,
          },
        ])
      );
    }
    return { chat, badge, emit, load };
  }

  it.each([
    ['failed', '已失败', 'fa-circle-xmark'],
    ['incomplete', '已中断', 'fa-triangle-exclamation'],
    ['cancelled', '已取消', 'fa-ban'],
    ['waiting_input', '等待补充', 'fa-circle-question'],
    ['completed', '已完成', 'fa-circle-check'],
  ])('reads the %s state from history before replay', async (status, label, icon) => {
    const { badge, load } = mount();
    expect(badge.textContent?.trim()).toBe('待命');
    load(status);
    await nextTick();
    expect(badge.textContent?.trim()).toBe(label);
    expect(badge.querySelector('i')?.classList.contains(icon)).toBe(true);
  });

  it.each([
    ['MODEL_RATE_LIMITED', 'failed', '已失败'],
    ['PROVIDER_TIMEOUT', 'failed', '已失败'],
    ['PROVIDER_TIMEOUT', 'incomplete', '已中断'],
  ])('reports %s with a %s message', async (error_code, status, label) => {
    const { badge, emit, load } = mount();
    load('queued');
    await emit('run.started');
    expect(badge.textContent?.trim()).toBe('运行中');
    if (status === 'incomplete') await emit('message.delta', { delta: '部分回答' });
    await emit('message.completed', { status, content: '保留的正文' });
    await emit('run.failed', { error_code });
    expect(badge.textContent?.trim()).toBe(label);
    expect(badge.querySelector('.fa-circle-check')).toBeNull();
  });

  it('shows cancellation even when the saved answer is partial', async () => {
    const { badge, emit, load } = mount();
    load('queued');
    await emit('run.started');
    await emit('message.delta', { delta: '已经生成' });
    await emit('warning.created', { code: 'CANCEL_REQUESTED' });
    expect(badge.textContent?.trim()).toBe('终止中');
    await emit('message.completed', { status: 'incomplete' });
    await emit('run.cancelled');
    expect(badge.textContent?.trim()).toBe('已取消');
    expect(badge.querySelector('.fa-ban')).not.toBeNull();
  });

  it('waits for the Run result through clarification, resumption and a recoverable tool failure', async () => {
    const { badge, emit, load } = mount();
    load('queued');
    await emit('run.started');
    await emit('run.waiting_input');
    await emit('hitl.required', { prompt: '哪个馆？', hitl_token: 'token' });
    expect(badge.textContent?.trim()).toBe('等待补充');
    await emit('hitl.resumed', { answer: '本馆' });
    expect(badge.textContent?.trim()).toBe('运行中');
    await emit('tool.failed', { tool_name: 'web_search', error_code: 'WEB_SEARCH_UNAVAILABLE' });
    await emit('message.completed', { status: 'completed', content: '已有证据足够回答' });
    expect(badge.textContent?.trim()).toBe('运行中');
    await emit('run.completed');
    expect(badge.textContent?.trim()).toBe('已完成');
    expect(badge.querySelector('.fa-circle-check')).not.toBeNull();
  });

  it('keeps the terminal Run visible after a stream ends without a final message', async () => {
    const { badge, emit, load } = mount();
    load('streaming');
    await emit('message.delta', { delta: '部分回答' });
    await emit('run.failed', { error_code: 'PROVIDER_TIMEOUT' });
    expect(badge.textContent?.trim()).toBe('已失败');
  });

  it('shows total active Run time across HITL execution phases', async () => {
    const { chat: chatStore } = mount();
    chatStore.messages = [
      {
        text: '',
        isUser: false,
        isThinking: false,
        runActiveDurationMs: 35_000,
        runActiveStartedAt: null,
        ragSteps: [
          { label: '首次检索完成', elapsed_ms: 19_700 },
          { label: 'HITL 恢复检索完成', elapsed_ms: 4_700 },
        ],
      },
    ];
    await nextTick();

    expect(root!.querySelector('.context-card-heading > span')?.textContent).toBe('35.0s');
    expect(root!.querySelectorAll('.execution-item')).toHaveLength(0);
  });
});
