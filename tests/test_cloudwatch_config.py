"""The CloudWatch pieces agree with each other and with the lines the service really prints.
(Whether AWS accepts them is checked live; see the Phase 6 logging plan.)"""
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
AGENT = json.loads((ROOT / "deploy" / "cloudwatch-agent.json").read_text())
FILES = AGENT["logs"]["logs_collected"]["files"]["collect_list"]
SERVER_SETUP = (ROOT / "deploy" / "server_setup.sh").read_text()
AWS_SETUP = (ROOT / "deploy" / "aws_logging_setup.sh").read_text()

# As they appear in /var/log/cra/cra.log, one per kind (from a local gunicorn run)
STARTS = [
    "2026-12-10T05:58:21Z INFO artifact_pipeline: prd-88 v1.5-jenkins SBOM: RETRIEVED from fixtures",
    "2026-12-10T05:58:53Z ERROR app: Exception on /bundles [POST]",
    "[2026-12-10 05:58:21 +0000] [25228] [INFO] Booting worker with pid: 25233",
    '203.0.113.7 "GET /system/bundles/abc" 200 1753 1ms',
    '- "POST /system/bundles" 429 98 0ms',
]
CONTINUATIONS = [
    "Traceback (most recent call last):",
    '  File "/home/ubuntu/cra/current/app.py", line 144, in start_bundle',
    "    if not isinstance(data.get(\"product_id\"), str) or not data[\"product_id\"].strip():",
    "                      ^^^^^^^^",
    "AttributeError: 'list' object has no attribute 'get'",
]


def test_the_agent_reads_the_file_rsyslog_writes():
    assert [f["file_path"] for f in FILES] == ["/var/log/cra/cra.log"]
    assert 'file="/var/log/cra/cra.log"' in SERVER_SETUP
    assert "SyslogIdentifier=cra" in SERVER_SETUP and "$programname == 'cra'" in SERVER_SETUP


def test_the_agent_writes_to_the_log_group_the_aws_script_creates_and_permits():
    assert FILES[0]["log_group_name"] == "team22-cra"
    assert 'NAME="${NAME:-team22-cra}"' in AWS_SETUP and 'GROUP="$NAME"' in AWS_SETUP


def test_each_entry_starts_at_a_real_line_and_tracebacks_stay_with_their_error():
    start = re.compile(FILES[0]["multi_line_start_pattern"])
    assert all(start.match(line) for line in STARTS)
    assert not any(start.match(line) for line in CONTINUATIONS)


def test_the_agent_install_is_pinned_to_a_version_and_checksum():
    version = re.search(r"^CW_VERSION=(\S+)$", SERVER_SETUP, re.M)
    digest = re.search(r"^CW_SHA256=([0-9a-f]{64})$", SERVER_SETUP, re.M)
    assert version and digest and "latest" not in SERVER_SETUP.split("CW_URL=")[1].splitlines()[0]
    assert "sha256sum -c" in SERVER_SETUP


def test_a_logging_failure_never_fails_the_deploy():
    # server_setup.sh runs on every deploy under `set -e`; the CloudWatch block must only warn
    assert "if setup_cloudwatch; then" in SERVER_SETUP
    body = SERVER_SETUP.split("setup_cloudwatch() {")[1].split("\n}\n")[0]
    risky = [line for line in body.splitlines()
             if re.match(r"\s*(install|systemctl|usermod|\"\$CW_CTL\"|command -v)", line)]
    assert risky and all("|| return 1" in line for line in risky)
