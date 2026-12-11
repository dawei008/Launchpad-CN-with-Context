"""The operator's command for the chat channel (`scripts/feishu-channel.sh`,
`docs/cn/interfaces/deploy.md` §16.5) on a stand-in host: what it writes where, and that
the channel key is never shown.

The ledger's side is a stub `uv` that answers what `backend/scripts/feishu_channel.py`
answers (that script is tested with the real ledger in `backend/tests/channels/`); `id`,
`install`, `chown`, `systemctl` and the installer are stubs that record their calls.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import textwrap
from pathlib import Path

import pytest

LAUNCHPAD = Path(__file__).resolve().parents[2]
COMMAND = LAUNCHPAD / "scripts" / "feishu-channel.sh"
KEY = "lpch_" + "k" * 43


@pytest.fixture
def host(tmp_path: Path):
    root = tmp_path / "launchpad"
    (root / "backend").mkdir(parents=True)
    (root / "scripts").mkdir()
    (root / "scripts" / "feishu-channel.sh").write_text(COMMAND.read_text(encoding="utf-8"))
    log = tmp_path / "calls.log"
    (root / "scripts" / "install_feishu_channel.sh").write_text(
        f'#!/usr/bin/env bash\necho "installer $*" >>"{log}"\n')
    etc = tmp_path / "etc-feishu"
    env_file = tmp_path / "env"
    env_file.write_text("LAUNCHPAD_ENV_NAME=t2\nAWS_REGION=cn-northwest-1\n")
    answers = tmp_path / "answers"
    answers.mkdir()
    (answers / "register").write_text(json.dumps({
        "channel_id": "ch-1", "agent_id": "agent-1", "workspace_id": "default",
        "app_id": "cli_a1b2", "tenant_key": None, "name": "数据助手", "key": KEY}))
    (answers / "set-tenant").write_text(json.dumps({"channel_id": "ch-1", "tenant_key": "t9"}))
    (answers / "end").write_text(json.dumps({"channel_id": "ch-1", "ended_credentials": 2}))
    (answers / "list").write_text(json.dumps({"channels": []}))
    (answers / "bindings").write_text(json.dumps({"events": []}))
    stubs = tmp_path / "bin"
    stubs.mkdir()

    def stub(name: str, body: str) -> None:
        path = stubs / name
        path.write_text("#!/usr/bin/env bash\n" + textwrap.dedent(body))
        path.chmod(0o755)

    owner = subprocess.run(["id", "-un"], capture_output=True, text=True, check=True).stdout.strip()
    stub("id", 'case "$1" in -u) echo 0 ;; -un) echo ' + owner
         + ' ;; *) exec /usr/bin/id "$@" ;; esac\n')
    # `uv run --frozen python scripts/feishu_channel.py <action> …`
    stub("uv", f'''
        shift 4
        echo "ledger $*" >>"{log}"
        cat "{answers}/$1"
        [ ! -e "{answers}/$1.fails" ]
    ''')
    stub("install", 'for last; do :; done; mkdir -p "$last"\n')
    stub("chown", "exit 0\n")
    stub("systemctl", f'echo "systemctl $*" >>"{log}"\n')

    def run(*args: str) -> subprocess.CompletedProcess:
        env = {"PATH": f"{stubs}:{os.environ['PATH']}", "HOME": str(tmp_path),
               "LAUNCHPAD_ENV_FILE": str(env_file), "LAUNCHPAD_FEISHU_ETC": str(etc),
               "LAUNCHPAD_OWNER_HOME": str(tmp_path), "UV": str(stubs / "uv"),
               "LAUNCHPAD_FEISHU_STATE": str(tmp_path / "state" / "launchpad-feishu"),
               "LAUNCHPAD_FEISHU_RUN": str(tmp_path / "run")}
        return subprocess.run(["bash", str(root / "scripts" / "feishu-channel.sh"), *args],
                              env=env, capture_output=True, text=True, check=False)

    return {"run": run, "etc": etc, "log": log, "answers": answers}


def calls(host) -> list[str]:
    return host["log"].read_text().splitlines() if host["log"].exists() else []


def test_register_stores_the_key_for_root_alone_and_never_shows_it(host):
    done = host["run"]("register", "--agent", "agent-1", "--name", "数据助手", "--app-id",
                       "cli_a1b2")
    assert done.returncode == 0, done.stderr
    assert KEY not in done.stdout + done.stderr and "lpch_" not in done.stdout + done.stderr
    key_file = host["etc"] / "channel-key"
    assert key_file.read_text() == KEY + "\n"
    assert stat.S_IMODE(key_file.stat().st_mode) == 0o600
    # the settings: seven names, none of them a secret, the parameter of THIS environment
    settings = dict(line.split("=", 1) for line in (host["etc"] / "channel.env").read_text()
                    .splitlines() if "=" in line and not line.startswith("#"))
    assert settings == {
        "LAUNCHPAD_CHANNEL_ID": "ch-1", "LAUNCHPAD_AGENT_ID": "agent-1",
        "FEISHU_APP_ID": "cli_a1b2", "FEISHU_TENANT_KEY": "",
        "LAUNCHPAD_URL": "http://127.0.0.1:8000",
        "FEISHU_SECRET_PARAMETER": "launchpad-feishu-t2-app-secret",
        "AWS_REGION": "cn-northwest-1"}
    assert KEY not in (host["etc"] / "channel.env").read_text()
    # the ledger was asked once, with --emit-key into a pipe; then the installer ran
    assert calls(host) == [
        "ledger register --emit-key --agent agent-1 --name 数据助手 --app-id cli_a1b2",
        f"installer --root {host['etc'].parent / 'launchpad'}"]
    # no organization yet: the operator is told how to find it
    assert "set-tenant" in done.stdout


def test_one_channel_per_host(host):
    registered = host["run"]("register", "--agent", "a", "--name", "n", "--app-id", "cli_x")
    assert registered.returncode == 0
    again = host["run"]("register", "--agent", "a", "--name", "n", "--app-id", "cli_x")
    assert again.returncode == 1 and "already has a channel" in again.stderr
    assert len([c for c in calls(host) if c.startswith("ledger register")]) == 1


def test_a_registration_the_ledger_refuses_leaves_no_file(host):
    (host["answers"] / "register").write_text(json.dumps({"error": "channel.app_in_use",
                                                          "message": "in use"}))
    (host["answers"] / "register.fails").write_text("")
    done = host["run"]("register", "--agent", "a", "--name", "n", "--app-id", "cli_x")
    assert done.returncode == 1 and "in use" in done.stderr
    assert not (host["etc"] / "channel-key").exists()
    assert not (host["etc"] / "channel.env").exists()
    assert not [c for c in calls(host) if c.startswith("installer")]


def test_setting_the_organization_rewrites_the_settings_and_restarts_the_process(host):
    host["run"]("register", "--agent", "agent-1", "--name", "n", "--app-id", "cli_a1b2")
    done = host["run"]("set-tenant", "--tenant-key", "t9")
    assert done.returncode == 0, done.stderr
    assert "FEISHU_TENANT_KEY=t9\n" in (host["etc"] / "channel.env").read_text()
    assert calls(host)[-2:] == ["ledger set-tenant --channel ch-1 --tenant-key t9",
                                "systemctl restart launchpad-feishu.service"]
    assert (host["etc"] / "channel-key").read_text() == KEY + "\n"      # untouched


def test_ending_stops_the_process_ends_the_channel_and_removes_the_key(host):
    host["run"]("register", "--agent", "agent-1", "--name", "n", "--app-id", "cli_a1b2")
    done = host["run"]("end")
    assert done.returncode == 0, done.stderr
    after = calls(host)
    stopped = after.index("systemctl disable --now launchpad-feishu.service "
                          "launchpad-feishu-secret.service")
    assert stopped < after.index("ledger end --channel ch-1")       # the process first
    assert not (host["etc"] / "channel-key").exists()
    assert not (host["etc"] / "channel.env").exists()
    assert (host["etc"] / "channel.env.ended").exists()               # what it was, for the record
    assert "reset the application secret" in done.stdout
    # and the host can take a new channel
    registered = host["run"]("register", "--agent", "a", "--name", "n", "--app-id", "cli_x")
    assert registered.returncode == 0


def test_the_record_is_read_through_the_same_command(host):
    done = host["run"]("bindings", "--account", "ada", "--limit", "5")
    assert done.returncode == 0 and json.loads(done.stdout) == {"events": []}
    assert calls(host) == ["ledger bindings --account ada --limit 5"]


def test_an_action_that_is_not_one_is_refused(host):
    done = host["run"]("rotate")
    assert done.returncode == 1 and "unknown action" in done.stderr and calls(host) == []
