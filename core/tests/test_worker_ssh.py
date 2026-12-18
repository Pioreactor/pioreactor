# -*- coding: utf-8 -*-
from unittest.mock import Mock

import pytest
from pioreactor import worker_ssh
from pioreactor.exc import SSHError


@pytest.mark.parametrize("failure", [0, 1, 2, None])
def test_only_apply_after_key_login_and_confirm_with_fresh_connection(
    monkeypatch: pytest.MonkeyPatch, failure: int | None
) -> None:
    run = Mock(side_effect=[Mock(returncode=int(i == failure), stderr="denied") for i in range(3)])
    monkeypatch.setattr(worker_ssh.subprocess, "run", run)
    if failure is None:
        worker_ssh.secure_worker_ssh("worker", "worker.local", "leader")
    else:
        with pytest.raises(SSHError, match="denied"):
            worker_ssh.secure_worker_ssh("worker", "worker.local", "leader")
    assert run.call_count == (3 if failure is None else failure + 1)
    for call in run.call_args_list:
        args = call.args[0]
        assert args[:3] == ["ssh", "-S", "none"]
        assert "PreferredAuthentications=publickey" in args
        assert "IdentityAgent=none" in args
        assert "StrictHostKeyChecking=yes" in args
        assert "BatchMode=yes" in args
        assert args[-2] == "pioreactor@worker.local"
        assert "hostname" in args[-1] and "leader_hostname" in args[-1]
    assert "PasswordAuthentication" not in run.call_args_list[0].kwargs["input"]
    if run.call_count > 1:
        assert "PasswordAuthentication no" in run.call_args_list[1].kwargs["input"]
