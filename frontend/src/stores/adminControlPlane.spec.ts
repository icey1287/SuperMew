import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { assignModelRole, getModelControlPlane } from '@/models/modelClient';
import type { ModelControlPlane, ModelProfile, ModelRole } from '@/types/models';
import { useModelStore } from './models';

vi.mock('@/models/modelClient', () => ({
  assignModelRole: vi.fn(),
  createModelProfile: vi.fn(),
  deleteModelProfile: vi.fn(),
  getModelControlPlane: vi.fn(),
  updateModelProfile: vi.fn(),
}));

const roles: ModelRole[] = ['answer', 'fast', 'grader'];

function profile(role: ModelRole, overrides: Partial<ModelProfile> = {}): ModelProfile {
  return {
    id: `model_${role.padEnd(32, '0')}`,
    display_name: `${role} profile`,
    provider: 'openai',
    model_name: `${role}-model`,
    base_url: 'https://models.example.test/v1',
    timeout_seconds: 30,
    supports_stream: true,
    supports_structured_output: true,
    structured_output_method: 'json_schema' as const,
    enabled: true,
    source: 'user',
    version: 1,
    created_at: '2026-07-17T00:00:00Z',
    updated_at: '2026-07-17T00:00:00Z',
    ...overrides,
  };
}

function controlPlane(overrides: Partial<ModelControlPlane> = {}): ModelControlPlane {
  const assignments = Object.fromEntries(roles.map((role) => [role, profile(role)])) as Record<
    ModelRole,
    ModelProfile
  >;
  return {
    schema_version: 1,
    catalog_hash: 'a'.repeat(64),
    api_key_configured: true,
    profiles: Object.values(assignments),
    assignments,
    requirements: {
      answer: { supports_stream: true, supports_structured_output: false, temperature: 0.3 },
      fast: { supports_stream: false, supports_structured_output: true, temperature: 0.2 },
      grader: { supports_stream: false, supports_structured_output: true, temperature: 0 },
    },
    ...overrides,
  };
}

describe('admin control-plane stores', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    vi.clearAllMocks();
  });

  it('hydrates the Model Profile catalog and requires Secret plus all three Assignments', async () => {
    vi.mocked(getModelControlPlane).mockResolvedValue(controlPlane());
    const store = useModelStore();

    await store.fetchControlPlane();

    expect(store.profiles).toHaveLength(3);
    expect(store.apiKeyConfigured).toBe(true);

    store.controlPlane = controlPlane({ api_key_configured: false });
    expect(store.apiKeyConfigured).toBe(false);
  });

  it('updates role Assignments through one mutation interface and never handles an API Key', async () => {
    const next = controlPlane();
    const replacement = profile('grader', {
      id: `model_${'f'.repeat(32)}`,
      display_name: 'grader v2',
    });
    next.profiles.push(replacement);
    next.assignments.grader = replacement;
    vi.mocked(assignModelRole).mockResolvedValue(next);
    const store = useModelStore();
    store.controlPlane = controlPlane();

    await store.assignRole('grader', replacement.id);

    expect(assignModelRole).toHaveBeenCalledWith('grader', { profile_id: replacement.id });
    expect(store.assignments?.grader?.display_name).toBe('grader v2');
    expect(store.controlPlane?.api_key_configured).toBe(true);
    expect(store.controlPlane).not.toHaveProperty('api_key');
    expect(JSON.stringify(store.controlPlane).toLocaleLowerCase()).not.toContain('secret_value');
  });
});
