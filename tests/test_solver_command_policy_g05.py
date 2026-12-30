"""Solver commands cannot reach live systems, private networks or other jobs' files (REFINER-G05)."""

import ipaddress
import os
import socket
import subprocess
import sys
import time

import pytest

from refiner.workflows.solver import command_policy
from refiner.solver_command_policy import evaluate_command_policy, set_confinement_roots

REAL_LISTENERS = command_policy._loopback_listeners
LINUX = sys.platform.startswith("linux")


@pytest.fixture(autouse=True)
def offline_dns(monkeypatch):
    table = {
        "example.com": ["93.184.216.34"],
        "rebind.example": ["10.1.2.3"],
        "mixed.example": ["93.184.216.34", "192.168.1.5"],
    }
    monkeypatch.setattr(
        command_policy,
        "_resolve",
        lambda host: [ipaddress.ip_address(a) for a in table.get(host, [])],
    )


@pytest.mark.parametrize("mode", ["standard", "strict"])
@pytest.mark.parametrize(
    "command",
    [
        "psql -h db -U app",
        "ansible-playbook -i inventory site.yml",
        "ansible all -m shell -a uptime",
        "systemctl restart app",
        "journalctl -u app",
        "kubectl get secrets -A",
        "k3s kubectl get pods",
        "ssh host uptime",
        "nc -z db 5432",
        "socat - TCP:db:5432",
        "redis-cli -h cache",
    ],
)
def test_live_system_clients_are_blocked_in_every_mode(monkeypatch, mode, command):
    monkeypatch.setenv("REFINER_SOLVER_COMMAND_POLICY_MODE", mode)
    decision = evaluate_command_policy(command)
    assert decision.allowed is False
    assert decision.category in {"live_system", "general"}
    if mode == "standard":
        assert decision.category == "live_system"


def test_ansible_syntax_check_stays_repository_work():
    decision = evaluate_command_policy("ansible-playbook --syntax-check -i localhost, site.yml")
    assert decision.allowed is True
    assert decision.category == "verification"


@pytest.mark.parametrize(
    "target",
    [
        "http://10.0.0.5/",
        "http://172.16.4.2:8080/",
        "http://192.168.1.1/",
        "http://169.254.169.254/latest/meta-data/",
        "http://100.64.0.10/",
        "http://[fd00::1]/",
        "http://[::ffff:10.1.2.3]/",
        "http://0.0.0.0:9090/",
        "postgres.postgres.svc.cluster.local:5432",
        "http://ollama.ollama.svc:11434/api/tags",
        "http://metrics.internal/",
        "http://rebind.example/",
        "https://mixed.example/",
        "gateway:8080",
    ],
)
def test_network_clients_cannot_reach_private_or_cluster_addresses(target):
    for client in ("curl -fsS", "wget -q -O-"):
        decision = evaluate_command_policy(f"{client} {target}")
        assert decision.allowed is False, (client, target)
        assert decision.category == "private_network"


def test_public_destinations_stay_allowed():
    for command in ("curl -fsS https://example.com/", "curl -H 'Accept: x' -o out.json https://example.com/a"):
        assert evaluate_command_policy(command).allowed is True, command


def test_legacy_ipv4_spellings_of_loopback_are_recognised(monkeypatch):
    monkeypatch.setattr(command_policy, "_loopback_listeners", lambda: {5001: {"99"}})
    monkeypatch.setattr(command_policy, "_socket_owners", lambda inodes: {})
    for host in ("127.0.0.1", "127.1", "0x7f.1", "2130706433", "localhost", "[::1]"):
        decision = evaluate_command_policy(f"curl http://{host}:5001/api/health")
        assert decision.allowed is False, host
        assert "loopback port 5001" in decision.reason


def test_destination_choosing_options_and_proxy_variables_are_blocked():
    for command in (
        "curl --resolve example.com:443:10.0.0.5 https://example.com/",
        "curl --connect-to ::10.0.0.5: https://example.com/",
        "curl --unix-socket /run/x.sock http://x/",
        "curl -x http://10.0.0.5:3128 https://example.com/",
        "curl -K urls.txt",
        "wget -i urls.txt",
        "HTTPS_PROXY=http://10.0.0.5:3128 curl https://example.com/",
        "https_proxy=http://10.0.0.5:3128 python -m pip download x",
    ):
        assert evaluate_command_policy(command).allowed is False, command


def test_inline_python_and_node_http_are_checked():
    python = evaluate_command_policy(["python3", "-c", "import urllib.request as u; u.urlopen('http://10.0.0.5:9090/api')"])
    node = evaluate_command_policy(["node", "-e", "fetch('http://169.254.169.254/')"])
    public = evaluate_command_policy(["python3", "-c", "print('https://example.com/docs')"])
    assert python.allowed is False and python.category == "private_network"
    assert node.allowed is False and node.category == "private_network"
    assert public.allowed is True


def test_a_free_loopback_port_is_allowed_for_the_jobs_own_server():
    assert evaluate_command_policy("curl -fsS http://localhost:3000/").allowed is True


@pytest.mark.skipif(not LINUX, reason="reads /proc")
def test_loopback_port_of_a_process_this_job_started_is_allowed(monkeypatch):
    monkeypatch.setattr(command_policy, "_loopback_listeners", REAL_LISTENERS)
    child = subprocess.Popen(
        [sys.executable, "-c", "import socket,time\ns=socket.socket();s.bind(('127.0.0.1',0));s.listen();print(s.getsockname()[1],flush=True);time.sleep(30)"],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        port = int(child.stdout.readline())
        decision = evaluate_command_policy(f"curl -fsS http://127.0.0.1:{port}/")
        assert decision.allowed is True, decision.reason
    finally:
        child.kill()
        child.wait()


@pytest.mark.skipif(not LINUX, reason="reads /proc")
def test_loopback_port_of_a_process_outside_the_job_is_blocked(monkeypatch, tmp_path):
    """A daemon that left this job's process tree is not the job's."""
    monkeypatch.setattr(command_policy, "_loopback_listeners", REAL_LISTENERS)
    port_file = tmp_path / "port"
    code = (
        "import os,socket,sys,time\n"
        "if os.fork(): sys.exit(0)\n"
        "os.setsid()\n"
        "s=socket.socket();s.bind(('127.0.0.1',0));s.listen()\n"
        f"open({str(port_file)!r},'w').write(str(s.getsockname()[1]))\n"
        "time.sleep(30)\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True)
    deadline = time.time() + 10
    while not port_file.exists() or not port_file.read_text():
        assert time.time() < deadline
        time.sleep(0.05)
    port = int(port_file.read_text())
    try:
        decision = evaluate_command_policy(f"curl -fsS http://127.0.0.1:{port}/")
        assert decision.allowed is False
        assert "did not start" in decision.reason
    finally:
        owners = command_policy._socket_owners(REAL_LISTENERS().get(port, set()))
        for pid in owners.values():
            try:
                os.kill(pid, 9)
            except OSError:
                pass


def test_paths_outside_the_job_are_refused(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    (project / "README.md").write_text("hi\n", encoding="utf-8")
    outside = tmp_path / "other-tenant"
    outside.mkdir()
    (outside / "job.json").write_text("{}", encoding="utf-8")
    (project / "escape").symlink_to(outside)
    set_confinement_roots([str(project)])
    workdir = str(project)

    for command in (
        "cat /proc/self/environ",
        "cat /var/run/secrets/kubernetes.io/serviceaccount/token",
        f"cat {outside / 'job.json'}",
        "cat ../other-tenant/job.json",
        "cat escape/job.json",
        "python -m pytest --rootdir=/etc",
        "head ~/.ssh/id_rsa",
    ):
        decision = evaluate_command_policy(command, workdir=workdir)
        assert decision.allowed is False, command
        assert decision.category == "path_outside_job"

    for command in (
        "cat README.md",
        f"cat {project / 'README.md'}",
        "cc -I/usr/include -fsyntax-only main.c",
        f"{sys.executable} -m pytest",
        "python -m pytest -q > /dev/null",
    ):
        if ">" in command:
            continue
        decision = evaluate_command_policy(command, workdir=workdir)
        assert decision.allowed is True, (command, decision.reason)


def test_job_home_is_inside_the_job(tmp_path, monkeypatch):
    home = tmp_path / "job-home"
    home.mkdir()
    monkeypatch.setenv("REFINER_JOB_HOME", str(home))
    decision = evaluate_command_policy("cat ~/.npmrc", workdir=str(tmp_path / "project"))
    assert decision.allowed is True, decision.reason


def test_without_known_roots_paths_are_not_judged():
    """CLI and library use without a job keep their earlier behaviour."""
    assert evaluate_command_policy("cat /etc/hostname").allowed is True
