"""The job form shows why a job was refused (runs web/static/app.js in Node.js)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from refiner.runtime import job_policy as jp

APP = Path(__file__).resolve().parents[1] / "web" / "static" / "app.js"
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="Node.js is not installed")

HARNESS = """
const shown = [];
const answer = JSON.parse(process.argv[1]);
const window = { location: {} };
const buildPayload = () => ({ workflow: 'project_solver' });
const getSelectedSource = () => 'text';
const showJobStatus = (text, isError = false) => shown.push([text, isError]);
const apiFetch = async () => ({
  status: answer.status,
  ok: false,
  json: async () => { if (answer.body === null) throw new Error('not JSON'); return answer.body; },
});
"""


def _shown(status, body):
    source = re.search(r"^async function submitJob\(event\) \{\n.*?^\}\n", APP.read_text(encoding="utf-8"), re.M | re.S)
    assert source, "submitJob not found in app.js"
    script = HARNESS + source.group(0) + (
        "submitJob({ preventDefault() {} }).then(() => console.log(JSON.stringify(shown)));\n"
    )
    done = subprocess.run(
        [NODE, "-e", script, json.dumps({"status": status, "body": body})], capture_output=True, text=True, timeout=30, check=True
    )
    first, last = json.loads(done.stdout)
    assert first == ["Submitting job...", False]
    return last


def test_the_form_shows_the_reason_of_a_refused_argument():
    with pytest.raises(jp.JobPolicyError) as refused:
        jp.validate_user_extra_args("--project-run")
    text = "Submission failed: --project-run is not allowed for this account"
    assert _shown(400, refused.value.to_response()) == [text, True]


@pytest.mark.parametrize(
    "status, body, text",
    [
        (400, {"error": "bad_request"}, "Submission failed (status 400)."),
        (502, None, "Submission failed (status 502)."),
        (402, {"error": "insufficient_tokens", "estimate": 9, "available": 2}, "Insufficient tokens: need 9, available 2."),
    ],
    ids=["no reason given", "no JSON", "tokens"],
)
def test_the_other_messages_stay(status, body, text):
    assert _shown(status, body) == [text, True]
