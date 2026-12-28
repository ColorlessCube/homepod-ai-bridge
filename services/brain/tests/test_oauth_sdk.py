"""通过项目固定版本的 Pi SDK 做离线集成测试，不碰用户的 Pi 目录或真实账号。"""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

MOCK = Path(__file__).resolve().with_name("mock_oauth.mjs")
LOGIN = MOCK.parents[1] / "src" / "homepod_brain" / "assistant" / "oauth.mjs"
LOGIN_EVENTS = ["start", "pending", "approved", "authorization_code"]
RESOLVE = """
import assert from 'node:assert/strict';
import { join } from 'node:path';
import { ModelRuntime } from '@earendil-works/pi-coding-agent';
const authPath = join(process.env.PI_CODING_AGENT_DIR, 'auth.json');
const open = () => ModelRuntime.create({authPath, modelsPath: null, refreshOnCreate: false});
const readers = await Promise.all(Array.from({length: process.env.FAIL_GRANT ? 1 : 3}, open));
try {
  const requests = readers.map(rt => rt.getAuth('openai-codex'));
  if (process.env.FAIL_GRANT) {
    await assert.rejects(requests[0], /OAuth refresh failed/);
  } else {
    const keys = (await Promise.all(requests)).map(result => result.auth.apiKey);
    assert.ok(keys.every(key => key === keys[0]));
    assert.equal(JSON.parse(Buffer.from(keys[0].split('.')[1], 'base64')).version, 2);
  }
} finally {
  await Promise.all(readers.map(rt => rt.dispose()));
}
"""


@pytest.fixture
def sdk(tmp_path):
    node, pi = shutil.which("node"), shutil.which("pi")
    if not node or not pi:
        pytest.skip("需要 Node.js 和 npm 安装的 Pi 1.11.0")
    home = tmp_path / "pi"
    home.mkdir(mode=0o700)
    env = {"PATH": os.environ["PATH"], "HOME": str(home), "PI_CODING_AGENT_DIR": str(home), "PI_OFFLINE": "1"}

    def run(script, fail_grant=""):
        result = subprocess.run(
            [node, "--import", MOCK.as_uri(), "--input-type=module", "-e", script],
            cwd=Path(pi).resolve().parent,
            env={**env, "FAIL_GRANT": fail_grant},
            capture_output=True,
            text=True,
            timeout=30,
        )
        for secret in ("private-test-", "test-refresh-", ".signature"):
            assert secret not in result.stdout + result.stderr
        if fail_grant == "authorization_code":
            assert result.returncode != 0
        else:
            assert result.returncode == 0, result.stderr
        return result.stdout

    data = json.loads(run(LOGIN.read_text(encoding="utf-8")))
    assert data == {
        "user_code": "ABCD-1234",
        "verification_uri": "https://auth.openai.com/codex/device",
        "expires_in": 900,
    }
    auth = home / "auth.json"
    assert auth.stat().st_mode & 0o777 == 0o600
    saved = json.loads(auth.read_text())["openai-codex"]
    assert saved["type"] == "oauth"
    assert saved["accountId"] == "test-account"
    assert saved["refresh"] == "test-refresh-1"
    return run, auth, home / "events"


def test_codex_refresh_serializes_and_persists(sdk):
    run, auth, events = sdk
    before = json.loads(auth.read_text())["openai-codex"]
    run(RESOLVE)
    after = json.loads(auth.read_text())["openai-codex"]
    assert after["refresh"] == "test-refresh-2"
    assert after["access"] != before["access"]
    assert after["expires"] > before["expires"]
    assert auth.stat().st_mode & 0o777 == 0o600
    run(RESOLVE)  # 新进程读到上次刷新的凭据，不应再次刷新。
    assert events.read_text().splitlines() == LOGIN_EVENTS + ["refresh_token"]


def test_failed_reauthorization_and_refresh_preserve_credentials(sdk):
    run, auth, events = sdk
    before = auth.read_bytes()
    run(LOGIN.read_text(encoding="utf-8"), "authorization_code")
    assert auth.read_bytes() == before
    run(RESOLVE, "refresh_token")
    assert auth.read_bytes() == before
    assert events.read_text().splitlines() == LOGIN_EVENTS * 2 + ["refresh_token"]
