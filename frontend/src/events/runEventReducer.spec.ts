import { describe, expect, it } from 'vitest';
import { applyRunEvent, initialRunEventState, type RuntimeRunEvent } from './runEventReducer';

function event(
  sequence: number,
  type: RuntimeRunEvent['type'],
  data: Record<string, unknown> = {},
  overrides: Partial<RuntimeRunEvent> = {}
): RuntimeRunEvent {
  return {
    schema_version: 1,
    event_id: `evt_${sequence}`,
    sequence,
    run_id: 'run_1',
    thread_id: 'thread-1',
    type,
    timestamp: '2026-07-14T00:00:00Z',
    data,
    ...overrides,
  };
}

describe('run event reducer', () => {
  it('keeps a Web failure visible while waiting for the authoritative final answer', () => {
    let state = applyRunEvent(initialRunEventState('run_1', 'thread-1'), event(1, 'run.started'));
    state = applyRunEvent(
      state,
      event(2, 'tool.failed', {
        tool_name: 'web_search',
        tool_call_id: 'search-failed',
        error_code: 'WEB_SEARCH_UNAVAILABLE',
        retryable: false,
        duration_ms: 241,
      })
    );
    expect(state.status).toBe('running');
    expect(state.timeline.at(-1)).toMatchObject({
      error: {
        code: 'WEB_SEARCH_UNAVAILABLE',
        message: '网络搜索请求失败，未能获取本次搜索结果',
        retryable: false,
      },
    });
    state = applyRunEvent(
      state,
      event(3, 'message.completed', {
        content: '基于已有来源回答，并说明搜索失败。',
        status: 'completed',
      })
    );
    expect(state.status).toBe('running');
    state = applyRunEvent(state, event(4, 'run.completed', { status: 'succeeded' }));
    expect(state.status).toBe('completed');
    expect(state.messageText).toBe('基于已有来源回答，并说明搜索失败。');
    expect(
      state.timeline.find((item) => item.toolCallId === 'search-failed')?.error?.retryable
    ).toBe(false);
  });

  it('deduplicates sequence and lets message.completed replace deltas and hydrate trace', () => {
    let state = initialRunEventState('run_1', 'thread-1');
    state = applyRunEvent(
      state,
      event(1, 'run.created', {
        status: 'pending',
        user_message_id: 11,
        assistant_message_id: 12,
      })
    );
    state = applyRunEvent(state, event(2, 'message.delta', { content: 'hel' }));
    const duplicate = applyRunEvent(state, event(2, 'message.delta', { content: 'duplicate' }));
    expect(duplicate).toBe(state);

    state = applyRunEvent(
      state,
      event(3, 'message.completed', {
        content: 'hello',
        status: 'completed',
        rag_trace: { retrieval_outcome: 'ANSWERABLE' },
      })
    );

    expect(state).toMatchObject({
      userMessageId: 11,
      assistantMessageId: 12,
      messageText: 'hello',
      messageStatus: 'completed',
      ragTrace: { retrieval_outcome: 'ANSWERABLE' },
      lastSequence: 3,
    });
  });

  it('marks a sequence gap without advancing the cursor or applying the event', () => {
    let state = applyRunEvent(initialRunEventState('run_1', 'thread-1'), event(1, 'run.started'));
    state = applyRunEvent(state, event(3, 'message.delta', { content: 'must-not-apply' }));

    expect(state.hasGap).toBe(true);
    expect(state.lastSequence).toBe(1);
    expect(state.messageText).toBe('');

    state = applyRunEvent(state, event(2, 'message.delta', { content: 'recovered' }));
    expect(state.lastSequence).toBe(2);
    expect(state.messageText).toBe('recovered');
  });

  it('rejects events belonging to another Run or Thread', () => {
    const initial = initialRunEventState('run_1', 'thread-1');

    expect(applyRunEvent(initial, event(1, 'run.started', {}, { run_id: 'run_2' }))).toBe(initial);
    expect(applyRunEvent(initial, event(1, 'run.started', {}, { thread_id: 'thread-2' }))).toBe(
      initial
    );
  });

  it('keeps the first terminal event sticky', () => {
    let state = applyRunEvent(
      initialRunEventState('run_1', 'thread-1'),
      event(1, 'run.cancelled', {
        error: {
          code: 'RUN_CANCELLED',
          message: '运行已由用户取消。',
          retryable: false,
        },
      })
    );
    const cancelled = state;
    state = applyRunEvent(state, event(2, 'run.completed'));

    expect(state).toBe(cancelled);
    expect(state.status).toBe('cancelled');
    expect(state.terminalSequence).toBe(1);
    expect(state.error?.code).toBe('RUN_CANCELLED');
  });

  it.each([
    ['run.completed', 'completed'],
    ['run.failed', 'failed'],
    ['run.cancelled', 'failed'],
  ] as const)('settles running timeline items when %s arrives', (terminalType, expectedStatus) => {
    let state = initialRunEventState('run_1', 'thread-1');
    state = applyRunEvent(state, event(1, 'run.started'));
    state = applyRunEvent(
      state,
      event(2, 'tool.started', {
        tool_name: 'search_knowledge_base',
        tool_call_id: 'call_1',
      })
    );
    expect(state.timeline[1].title).toBe('正在调用工具');
    state = applyRunEvent(state, event(3, terminalType));
    expect(state.timeline[1].title).toBe('已发起工具调用');

    expect(state.timeline.filter((item) => item.status === 'running')).toEqual([]);
    expect(state.timeline.slice(0, 2).map((item) => item.status)).toEqual([
      expectedStatus,
      expectedStatus,
    ]);
  });

  it('stops active timeline spinners while waiting for HITL input', () => {
    let state = initialRunEventState('run_1', 'thread-1');
    state = applyRunEvent(state, event(1, 'run.started'));
    state = applyRunEvent(state, event(2, 'run.waiting_input'));

    expect(state.timeline[0]).toMatchObject({ title: '开始执行', status: 'completed' });
  });

  it('projects same-Run HITL pause and resume state', () => {
    let state = initialRunEventState('run_1', 'thread-1');
    state = applyRunEvent(state, event(1, 'run.waiting_input'));
    state = applyRunEvent(
      state,
      event(2, 'hitl.required', {
        hitl_token: 'hitl_1',
        checkpoint_id: 'checkpoint_1',
        prompt: '请补充角色名',
        options: ['丹瑾', '丹恒'],
        route: 'clarify',
      })
    );

    expect(state.status).toBe('waiting_input');
    expect(state.pendingHitl).toEqual({
      hitlToken: 'hitl_1',
      checkpointId: 'checkpoint_1',
      prompt: '请补充角色名',
      options: ['丹瑾', '丹恒'],
      route: 'clarify',
      retrievalStatus: null,
      originalQuestion: null,
    });

    state = applyRunEvent(state, event(3, 'hitl.resumed', { answer: '丹瑾' }));
    expect(state.status).toBe('running');
    expect(state.pendingHitl).toBeNull();
    expect(state.lastResumeAnswer).toBe('丹瑾');
  });

  it('keeps the latest retrieval step after the Run phase that emitted it', () => {
    const tool = { tool_name: 'search_knowledge_base', tool_call_id: 'search-1' };
    const progress = (sequence: number, label: string) =>
      event(sequence, 'tool.progress', { tool_name: tool.tool_name, step: { label } });
    const paused = [
      event(1, 'run.started'),
      event(2, 'tool.started', tool),
      progress(3, '需要补充型号'),
      event(4, 'tool.completed', tool),
      event(5, 'run.waiting_input'),
      event(6, 'hitl.required', { prompt: '哪个型号？' }),
    ].reduce(applyRunEvent, initialRunEventState('run_1', 'thread-1'));
    expect(paused.timeline.map((item) => item.sequence)).toEqual([1, 3, 4]);

    const resumed = [
      event(7, 'hitl.resumed', { answer: 'P2' }),
      event(8, 'run.started', { resume_checkpoint_id: 'checkpoint-1' }),
      progress(9, '定向检索'),
      progress(10, '证据足够'),
      event(11, 'run.completed'),
    ].reduce(applyRunEvent, paused);
    expect(resumed.timeline.map((item) => item.sequence)).toEqual([1, 4, 8, 10, 11]);
    expect(resumed.timeline[2].title).toBe('根据补充继续检索');
    expect(resumed.toolProgress.map((item) => item.step.label)).toEqual([
      '需要补充型号',
      '定向检索',
      '证据足够',
    ]);
  });

  it('adds active execution intervals across HITL without counting human wait time', () => {
    let state = initialRunEventState('run_1', 'thread-1');
    state = applyRunEvent(
      state,
      event(1, 'run.created', {}, { timestamp: '2026-07-14T00:00:00Z' })
    );
    state = applyRunEvent(
      state,
      event(2, 'run.started', {}, { timestamp: '2026-07-14T00:00:01Z' })
    );
    state = applyRunEvent(
      state,
      event(3, 'run.waiting_input', {}, { timestamp: '2026-07-14T00:00:21Z' })
    );

    expect(state.activeDurationMs).toBe(20_000);
    expect(state.activeStartedAt).toBeNull();

    state = applyRunEvent(
      state,
      event(4, 'hitl.required', { prompt: '请补充角色名' }, { timestamp: '2026-07-14T00:00:21Z' })
    );
    state = applyRunEvent(
      state,
      event(5, 'hitl.resumed', { answer: '丹瑾' }, { timestamp: '2026-07-14T00:00:51Z' })
    );
    state = applyRunEvent(
      state,
      event(6, 'run.started', {}, { timestamp: '2026-07-14T00:00:52Z' })
    );
    state = applyRunEvent(
      state,
      event(7, 'run.completed', {}, { timestamp: '2026-07-14T00:01:02Z' })
    );

    expect(state.activeDurationMs).toBe(30_000);
    expect(state.activeStartedAt).toBeNull();
  });

  it('records progress, cancellation requests, tool failures and warnings', () => {
    let state = initialRunEventState('run_1', 'thread-1');
    state = applyRunEvent(
      state,
      event(1, 'tool.progress', {
        tool_name: 'search_knowledge_base',
        step: { label: '检索中' },
      })
    );
    state = applyRunEvent(
      state,
      event(2, 'tool.failed', {
        tool_name: 'rerank',
        fallback_applied: true,
        error: { code: 'RERANK_TIMEOUT', retryable: true },
      })
    );
    state = applyRunEvent(
      state,
      event(3, 'warning.created', {
        code: 'CANCEL_REQUESTED',
        message: '用户已请求停止运行',
      })
    );

    expect(state.timeline[0]).toMatchObject({
      title: '检索中',
      detail: null,
      toolName: 'search_knowledge_base',
    });
    expect(state.toolProgress).toEqual([
      { toolName: 'search_knowledge_base', step: { label: '检索中' } },
    ]);
    expect(state.toolFailures[0]).toMatchObject({
      toolName: 'rerank',
      fallbackApplied: true,
      error: { code: 'RERANK_TIMEOUT', retryable: true },
    });
    expect(state.status).toBe('cancelling');
    expect(state.warnings[0].code).toBe('CANCEL_REQUESTED');
  });

  it('describes a rerank provider fallback as a quality degradation', () => {
    const state = applyRunEvent(
      initialRunEventState('run_1', 'thread-1'),
      event(1, 'warning.created', {
        code: 'PROVIDER_AUTHENTICATION_FAILED',
        stage: 'rerank',
        retryable: false,
        fallback_applied: true,
      })
    );

    expect(state.warnings[0]).toMatchObject({
      code: 'PROVIDER_AUTHENTICATION_FAILED',
      message: '相关性排序服务暂时不可用，已使用原始排序',
    });
    expect(state.timeline[0]).toMatchObject({
      title: '相关性排序已降级',
      status: 'warning',
    });
  });

  it('describes automatic context trimming without reporting a service outage', () => {
    const state = applyRunEvent(
      initialRunEventState('run_1', 'thread-1'),
      event(1, 'warning.created', {
        code: 'CONTEXT_TRIMMED',
        stage: 'context.trimmed',
        retryable: false,
        removed_count: 2,
        truncated_count: 0,
      })
    );

    expect(state.warnings[0]).toMatchObject({
      code: 'CONTEXT_TRIMMED',
      message: '已自动整理较早上下文以继续运行',
      retryable: false,
    });
    expect(state.timeline[0]).toMatchObject({
      title: '上下文已整理',
      status: 'warning',
    });
  });

  it('projects tool lifecycle, public guardrail fields and Artifact identities', () => {
    let state = initialRunEventState('run_1', 'thread-1');
    state = applyRunEvent(
      state,
      event(1, 'tool.started', {
        tool_name: 'export_report',
        tool_call_id: 'call_1',
      })
    );
    state = applyRunEvent(
      state,
      event(2, 'tool.completed', {
        tool_name: 'export_report',
        tool_call_id: 'call_1',
        duration_ms: 245,
        result_size: 512,
        guardrail_decision: 'ALLOW',
        reason_code: 'ALLOWED',
      })
    );
    state = applyRunEvent(
      state,
      event(3, 'artifact.created', {
        artifact_id: 'art_result_1',
        name: 'result.json',
        media_type: 'application/json',
        uri: '/api/artifacts/art_result_1',
        size_bytes: 512,
        sha256: 'a'.repeat(64),
        tool_name: 'export_report',
        tool_call_id: 'call_1',
      })
    );

    expect(state.timeline[0]).toMatchObject({
      id: 'tool:call_1',
      title: '工具执行完成',
      status: 'completed',
      toolName: 'export_report',
      durationMs: 245,
      resultSize: 512,
      guardrailDecision: 'ALLOW',
      guardrailReasonCode: 'ALLOWED',
    });
    expect(state.artifacts).toEqual([
      expect.objectContaining({
        artifactId: 'art_result_1',
        name: 'result.json',
        mediaType: 'application/json',
        uri: '/api/artifacts/art_result_1',
      }),
    ]);
    expect(state.timeline.at(-1)).toMatchObject({
      kind: 'artifact',
      title: '生成 Artifact：result.json',
    });
  });

  it('captures typed provider failures and safely records unknown events', () => {
    let state = applyRunEvent(
      initialRunEventState('run_1', 'thread-1'),
      event(1, 'future.event', { future: true })
    );
    expect(state.unknownEventTypes).toEqual(['future.event']);

    state = applyRunEvent(
      state,
      event(2, 'run.failed', {
        error: {
          code: 'MODEL_RATE_LIMITED',
          message: 'raw provider message',
          retryable: true,
          category: 'provider',
          retry_after_seconds: 3,
        },
      })
    );
    expect(state.error).toMatchObject({
      code: 'MODEL_RATE_LIMITED',
      message: '上游模型服务当前繁忙，请稍后重试',
      retryable: true,
      retryAfterSeconds: 3,
    });
  });
});
