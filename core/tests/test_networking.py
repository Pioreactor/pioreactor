# -*- coding: utf-8 -*-
import socket
import subprocess
import sys
from queue import Queue
from threading import Thread
from typing import Iterator

import pytest
from pioreactor.utils import networking


@pytest.mark.parametrize(("connect_error", "expected"), [(None, True), (socket.timeout(), False)])
def test_is_address_on_network_closes_socket(
    monkeypatch: pytest.MonkeyPatch, connect_error: OSError | None, expected: bool
) -> None:
    class FakeSocket(socket.socket):
        address: tuple[str, int] | None = None

        def connect(self, address: tuple[str, int]) -> None:
            self.address = address
            if connect_error is not None:
                raise connect_error

    fake_socket = FakeSocket(socket.AF_INET, socket.SOCK_STREAM)
    monkeypatch.setattr(socket, "socket", lambda *args: fake_socket)

    try:
        assert networking.is_address_on_network("worker.local", timeout=2.5) is expected
        assert fake_socket.gettimeout() == 2.5
        assert fake_socket.address == ("worker.local", 22)
        assert fake_socket.fileno() == -1
    finally:
        fake_socket.close()


@pytest.mark.parametrize(
    ("hostname", "expected"),
    [
        ("worker.local ", "worker.local"),
        (" localhost ", "localhost"),
        (" 192.168.1.2 ", "192.168.1.2"),
        (" worker ", "worker.local"),
    ],
)
def test_add_local_normalizes_whitespace(hostname: str, expected: str) -> None:
    assert networking.add_local(hostname) == expected


def test_cluster_copy_preserves_failure_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    error = networking.RsyncError("Permission denied")

    def fail_rsync(*args: str) -> None:
        raise error

    monkeypatch.setattr(networking, "rsync", fail_rsync)
    with pytest.raises(networking.RsyncError, match="Permission denied") as caught:
        networking.cp_file_across_cluster("worker", "/source", "/target")

    assert "/source" in str(caught.value)
    assert "worker:/target" in str(caught.value)
    assert caught.value.__cause__ is error


@pytest.mark.parametrize(("returncode", "expected"), [(0, True), (1, False)])
def test_is_reachable_uses_ping_returncode(monkeypatch, returncode: int, expected: bool) -> None:
    def fake_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        assert args == (["ping", "-c1", "-W3", "worker.local"],)
        assert kwargs == {
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "check": False,
        }
        return subprocess.CompletedProcess(args=args[0], returncode=returncode)

    monkeypatch.setattr(networking.subprocess, "run", fake_run)

    assert networking.is_reachable("worker.local") is expected


def test_get_ip_returns_comma_separated_stdout_addresses(monkeypatch) -> None:
    def fake_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert args == (["hostname", "-I"],)
        assert kwargs == {"capture_output": True, "text": True, "check": False}
        return subprocess.CompletedProcess(
            args=["hostname", "-I"], returncode=0, stdout="192.168.1.5 10.0.0.2\n"
        )

    monkeypatch.setattr(networking.subprocess, "run", fake_run)

    assert networking.get_ip() == "192.168.1.5,10.0.0.2"


def test_get_ip_filters_out_ipv6_addresses(monkeypatch) -> None:
    def fake_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=["hostname", "-I"],
            returncode=0,
            stdout="192.168.1.5 fe80::1234:5678:9abc:def0 10.0.0.2\n",
        )

    monkeypatch.setattr(networking.subprocess, "run", fake_run)

    assert networking.get_ip() == "192.168.1.5,10.0.0.2"


def test_get_ip_returns_empty_string_when_hostname_has_no_stdout(monkeypatch) -> None:
    def fake_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=["hostname", "-I"], returncode=0, stdout="")

    monkeypatch.setattr(networking.subprocess, "run", fake_run)

    assert networking.get_ip() == ""


def test_get_ip_returns_empty_string_when_hostname_fails_without_stdout(monkeypatch) -> None:
    def fake_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=["hostname", "-I"], returncode=1, stdout="")

    monkeypatch.setattr(networking.subprocess, "run", fake_run)

    assert networking.get_ip() == ""


@pytest.fixture
def short_quiet_period(monkeypatch: pytest.MonkeyPatch) -> None:
    """Shorten the wait for further workers. The fake announces them all at once."""

    class ShortWaitQueue(Queue[networking.DiscoveredWorker]):
        def get(self, block: bool = True, timeout: float | None = None) -> networking.DiscoveredWorker:
            return super().get(block, timeout and min(timeout, 0.2))

    monkeypatch.setattr(networking, "Queue", ShortWaitQueue)


@pytest.mark.usefixtures("short_quiet_period")
def test_discover_workers_on_network_includes_hostname_and_ipv4(monkeypatch) -> None:
    class FakePopen:
        stdout: Iterator[str] = iter(
            [
                "=;eth0;IPv4;Pioreactor worker;_pio-worker._tcp;local;unit1.local;192.168.1.10;4999;",
                "=;lo;IPv4;Pioreactor worker;_pio-worker._tcp;local;ignored.local;127.0.0.1;4999;",
                "=;eth0;IPv6;Pioreactor worker;_pio-worker._tcp;local;ignored.local;fe80::1;4999;",
                "=;eth0;IPv4;Pioreactor worker;_pio-worker._tcp;local;unit2.local;192.168.1.11;4999;",
            ]
        )

        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        def __enter__(self) -> "FakePopen":
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def terminate(self) -> None:
            pass

    monkeypatch.setattr(networking.subprocess, "Popen", FakePopen)

    assert list(networking.discover_workers_on_network(terminate=True)) == [
        networking.DiscoveredWorker(hostname="unit1", ipv4_address="192.168.1.10"),
        networking.DiscoveredWorker(hostname="unit2", ipv4_address="192.168.1.11"),
    ]


@pytest.mark.parametrize("terminate", [True, False])
def test_discovery_cleans_up_process_and_thread(terminate: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    popen = subprocess.Popen
    processes: list[subprocess.Popen[str]] = []
    threads: list[Thread] = []

    def start_process(*args: object, **kwargs: object) -> subprocess.Popen[str]:
        process = popen(
            [
                sys.executable,
                "-u",
                "-c",
                "import time; "
                "print('=;eth0;IPv4;Pioreactor worker;_pio-worker._tcp;local;unit1.local;192.168.1.10;4999;'); "
                "time.sleep(30)",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        processes.append(process)
        return process

    def start_thread(*args: object, **kwargs: object) -> Thread:
        thread = Thread(*args, **kwargs)
        threads.append(thread)
        return thread

    monkeypatch.setattr(networking.subprocess, "Popen", start_process)
    monkeypatch.setattr(networking, "Thread", start_thread)
    discovery = networking.discover_workers_on_network(terminate=terminate)
    try:
        assert next(discovery) == networking.DiscoveredWorker("unit1", "192.168.1.10")
        assert processes[0].poll() is None
        if terminate:
            assert list(discovery) == []
        else:
            discovery.close()
        assert processes[0].poll() is not None
        assert not threads[0].is_alive()
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
            process.wait()
        discovery.close()
        for thread in threads:
            thread.join(timeout=2)


@pytest.mark.parametrize(
    ("detach", "expected_command"),
    [(True, "nohup pio version > /dev/null 2>&1 &"), (False, "pio version")],
)
def test_ssh_detaches_only_when_asked(monkeypatch, detach: bool, expected_command: str) -> None:
    def fail_run(args: list[str], **_kwargs: object) -> None:
        assert args[-1] == expected_command
        raise subprocess.CalledProcessError(1, args, stderr="Error: boom\n")

    monkeypatch.setattr(networking.subprocess, "run", fail_run)

    with pytest.raises(networking.SSHError, match="^Error: boom$"):
        networking.ssh("worker.local", "pio version", detach=detach)


def test_ssh_reports_exit_status_when_stderr_is_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_run(args: list[str], **_kwargs: object) -> None:
        raise subprocess.CalledProcessError(1, args, stderr="")

    monkeypatch.setattr(networking.subprocess, "run", fail_run)

    with pytest.raises(networking.SSHError, match=r"^SSH exited with status 1\.$"):
        networking.ssh("worker.local", "false", detach=False)
