import { expect, test, type Page } from '@playwright/test';

type ModelRole = 'answer' | 'fast' | 'grader';

const roles: ModelRole[] = ['answer', 'fast', 'grader'];

function profile(role: ModelRole, overrides: Record<string, unknown> = {}) {
  return {
    id: `model_${{ answer: 'a', fast: 'b', grader: 'c' }[role].repeat(32)}`,
    display_name: `${role[0].toUpperCase()}${role.slice(1)} Profile`,
    provider: 'openai',
    model_name: `${role}-model-v1`,
    base_url: 'https://models.example.test/v1',
    timeout_seconds: 30,
    supports_stream: true,
    supports_structured_output: true,
    structured_output_method: 'json_schema',
    enabled: true,
    source: 'user',
    version: 1,
    created_at: '2026-07-17T00:00:00Z',
    updated_at: '2026-07-17T00:00:00Z',
    ...overrides,
  };
}

function initialControlPlane() {
  const profiles = roles.map((role) => profile(role));
  return {
    schema_version: 1,
    catalog_hash: 'a'.repeat(64),
    api_key_configured: true,
    profiles,
    assignments: Object.fromEntries(roles.map((role) => [role, profile(role)])),
    requirements: {
      answer: { supports_stream: true, supports_structured_output: false, temperature: 0.3 },
      fast: { supports_stream: false, supports_structured_output: true, temperature: 0.2 },
      grader: { supports_stream: false, supports_structured_output: true, temperature: 0 },
    },
  };
}

async function mockAdminShell(page: Page) {
  await page.route('**/auth/refresh', async (route) => {
    await route.fulfill({ status: 401, json: { detail: 'no refresh session' } });
  });
  await page.route('**/auth/login', async (route) => {
    await route.fulfill({
      json: { access_token: 'admin-control-token', username: 'admin-tester', role: 'admin' },
    });
  });
  await page.route('**/v1/capabilities', async (route) => {
    await route.fulfill({
      json: { schema_version: 1, catalog_hash: 'f'.repeat(64), skills: [], tools: [] },
    });
  });
  await page.route('**/v1/threads', async (route) => {
    await route.fulfill({ json: { threads: [] } });
  });
}

async function login(page: Page) {
  await page.goto('/');
  await page.getByLabel('用户名').fill('admin-tester');
  await page.getByLabel('密码').fill('safe-password');
  await page.getByRole('button', { name: '进入工作台' }).click();
  await expect(page.getByRole('button', { name: '模型中心' })).toBeVisible();
}

test('creates a Secret-free Model Profile and assigns it to the Grader role', async ({ page }) => {
  await mockAdminShell(page);
  const controlPlane = initialControlPlane();
  let createdRequest: Record<string, unknown> | null = null;
  let assignmentRequest: Record<string, unknown> | null = null;
  let updatedRequest: Record<string, unknown> | null = null;

  await page.route(/\/v1\/models(?:\/.*)?(?:\?.*)?$/, async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname;
    if (request.method() === 'GET' && path === '/v1/models') {
      await route.fulfill({ json: controlPlane });
      return;
    }
    if (request.method() === 'POST' && path === '/v1/models') {
      createdRequest = request.postDataJSON();
      const created = profile('grader', {
        id: `model_${'e'.repeat(32)}`,
        display_name: String(createdRequest?.display_name || ''),
        model_name: String(createdRequest?.model_name || ''),
        base_url: String(createdRequest?.base_url || ''),
        structured_output_method: createdRequest?.structured_output_method,
        version: 1,
      });
      controlPlane.profiles.push(created);
      controlPlane.catalog_hash = 'e'.repeat(64);
      await route.fulfill({ status: 201, json: controlPlane });
      return;
    }
    if (request.method() === 'PUT' && path === `/v1/models/model_${'e'.repeat(32)}`) {
      updatedRequest = request.postDataJSON();
      const selected = controlPlane.profiles.find((item) => item.id === `model_${'e'.repeat(32)}`);
      Object.assign(selected!, updatedRequest, { version: 2 });
      await route.fulfill({ json: controlPlane });
      return;
    }
    if (request.method() === 'PUT' && path === '/v1/models/assignments/grader') {
      assignmentRequest = request.postDataJSON();
      const selected = controlPlane.profiles.find(
        (item) => item.id === assignmentRequest?.profile_id
      );
      controlPlane.assignments.grader = selected || null;
      controlPlane.catalog_hash = '9'.repeat(64);
      await route.fulfill({ json: controlPlane });
      return;
    }
    await route.fulfill({
      status: 404,
      json: { detail: `unexpected ${request.method()} ${path}` },
    });
  });

  await login(page);
  await page.getByRole('button', { name: '模型中心' }).click();

  await expect(page.getByRole('heading', { name: '模型中心' })).toBeVisible();
  await expect(page.getByText('服务端已配置')).toBeVisible();
  await expect(page.getByText(/仅从 ARK_API_KEY 读取/)).toBeVisible();
  await expect(page.getByLabel(/api key/i)).toHaveCount(0);

  await page.getByRole('button', { name: '新建 Model Profile' }).click();
  const dialog = page.getByRole('dialog', { name: '新建 Model Profile' });
  await dialog.getByLabel('显示名称').fill('Grader Profile v2');
  await dialog.getByLabel('模型标识').fill('grader-model-v2');
  await dialog.getByLabel('Base URL').fill('https://models.example.test/v1');
  await expect(dialog.getByLabel('结构化输出模式')).toHaveValue('json_schema');
  await dialog.getByLabel('结构化输出模式').selectOption('function_calling');
  await dialog.getByRole('button', { name: '创建 Profile' }).click();

  await expect(page.getByText('Grader Profile v2', { exact: true })).toBeVisible();
  expect(createdRequest).toMatchObject({
    display_name: 'Grader Profile v2',
    model_name: 'grader-model-v2',
    base_url: 'https://models.example.test/v1',
    supports_structured_output: true,
    structured_output_method: 'function_calling',
  });
  expect(
    Object.keys(createdRequest || {}).some((key) => key.toLocaleLowerCase().includes('key'))
  ).toBe(false);

  const createdRow = page.getByRole('row').filter({ hasText: 'Grader Profile v2' });
  await expect(createdRow.getByText('Function Calling', { exact: true })).toBeVisible();
  await createdRow.getByRole('button', { name: /编辑/ }).click();
  const editDialog = page.getByRole('dialog');
  await expect(editDialog.getByLabel('结构化输出模式')).toHaveValue('function_calling');
  await editDialog.getByLabel('结构化输出模式').selectOption('json_schema');
  await editDialog.getByRole('button', { name: '保存修改' }).click();
  await expect(createdRow.getByText('JSON Schema', { exact: true })).toBeVisible();
  expect(updatedRequest).toMatchObject({ structured_output_method: 'json_schema' });

  await page.getByLabel('Grader 模型').selectOption(`model_${'e'.repeat(32)}`);

  await expect(page.getByText(/已更新 grader 模型/)).toBeVisible();
  expect(assignmentRequest).toEqual({ profile_id: `model_${'e'.repeat(32)}` });
});
