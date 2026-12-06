import { describe, expect, it } from 'vitest';
import { existsSync, readFileSync } from 'node:fs';

const read = (relativePath) => readFileSync(new URL(relativePath, import.meta.url), 'utf8')
  .replace(/\r\n/g, '\n');

const guide = read('../../docs/GETTING_STARTED.md');
const readme = read('../../README.md');
const deploymentReadme = read('../../infra/azure/README.md');
const apps = read('../../infra/azure/apps.bicep');
const examplePassword = JSON.parse(read('../../infra/azure/parameters.example.json'))
  .parameters.broadcasterPassword.value;

describe('getting-started guide', () => {
  it('is linked from the README and the deployment README', () => {
    expect(readme).toContain('[docs/GETTING_STARTED.md](docs/GETTING_STARTED.md)');
    expect(deploymentReadme).toContain('(../../docs/GETTING_STARTED.md#8-change-the-broadcaster-password)');
  });

  it('requires a unique password before deploying and pins the install guide to the release', () => {
    expect(examplePassword).toBe('');
    expect(guide).toContain('unique broadcaster password you set in step 3.4');
    expect(guide).toContain('git clone --branch v2.0.0');
    expect(guide).toContain('-EnvironmentResourceGroup barnaba-oss-rg -EnvironmentName barnaba-env');
    expect(guide).toContain('## 10. Upgrade and rollback');
  });

  it('states the minimum password length that the template enforces', () => {
    const minimum = Number(/@minLength\((\d+)\)\nparam broadcasterPassword string/.exec(apps)?.[1]);

    expect(minimum).toBe(13);
    expect(guide).toContain(`of at least ${minimum} characters`);
    expect(deploymentReadme).toContain(`a broadcaster password shorter than\n${minimum} characters`);
  });

  it('shows only screenshots that exist in the repository', () => {
    const images = [...guide.matchAll(/(?:\]\(|src=")(images\/getting-started\/[^")]+\.png)/g)]
      .map((match) => match[1]);

    expect(images).toHaveLength(11);
    for (const image of images) {
      expect(existsSync(new URL(`../../docs/${image}`, import.meta.url)), image).toBe(true);
    }
  });

  it('quotes the control-panel messages that the panel actually shows', () => {
    const panel = read('../public-control/admin.html');
    const controlPlane = read('../control-plane.js');

    expect(guide).toContain('`Control login failed: Invalid password`');
    expect(guide).toContain('`Control login failed: Too many requests. Please try again later.`');
    expect(panel).toContain("showToast('Control login failed: ' + error.message, 'error', 7000);");
    expect(controlPlane).toContain("error: 'Too many requests. Please try again later.',");
    expect(controlPlane).toContain('maxRequests: 10, windowMs: 60000');
    expect(guide).toContain('at most 10 requests per minute');

    expect(guide).toContain('model warm-up timed out after 720s');
    expect(panel).toContain('const WHISPER_STARTUP_WAIT_MS = 720000;');
  });
});
