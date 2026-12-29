# -*- coding: utf-8 -*-
from contextlib import nullcontext
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock
from zipfile import ZipFile

import pytest
from flask.testing import FlaskClient
from pioreactor.config import config
from pioreactor.web.app import HOSTNAME
from pioreactor.web.config_secrets import MASK
from pioreactor.web.config_secrets import redact_config
from pytest import MonkeyPatch

SECRETS = "[mqtt]\npassword = broker-secret\n[local_access_point]\npassphrase: wifi-secret\n"
MASKED = f"[mqtt]\npassword = {MASK}\n[local_access_point]\npassphrase: {MASK}\n"


@pytest.mark.parametrize("filename", ["config.ini", "unit_config.ini"])
def test_system_path_redacts_config(
    client: FlaskClient, monkeypatch: MonkeyPatch, tmp_path: Path, filename: str
) -> None:
    monkeypatch.setenv("DOT_PIOREACTOR", str(tmp_path))
    path = tmp_path / filename
    original = SECRETS + "ssid = lab\n"
    path.write_text(original, encoding="utf-8")
    (tmp_path / "alias").symlink_to(path)

    for name in (filename, "alias"):
        response = client.get(f"/unit_api/system/path/{name}")
        assert response.status_code == 200
        assert response.mimetype == "text/plain"
        assert response.get_data(as_text=True) == MASKED + "ssid = lab\n"
    assert path.read_text(encoding="utf-8") == original


@pytest.mark.parametrize("filename", ["config.ini", "unit_config.ini"])
def test_system_path_redacts_config_from_older_worker(
    client: FlaskClient, monkeypatch: MonkeyPatch, filename: str
) -> None:
    upstream = Mock(
        status=200, headers={"Content-Length": str(len(SECRETS))}, read=BytesIO(SECRETS.encode()).read
    )
    monkeypatch.setattr("pioreactor.web.api.yield_response", Mock(return_value=nullcontext(upstream)))
    monkeypatch.setattr("pioreactor.web.api.resolve_to_address", lambda unit: f"{unit}.local")

    response = client.get(f"/api/units/unit1/system/path/{filename}")
    assert response.status_code == 200
    assert response.data == MASKED.encode()
    assert response.content_length == len(response.data)


def test_config_secrets_round_trip(client: FlaskClient, tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setitem(config["storage"], "persistent_cache", str(tmp_path / "persistent.sqlite"))
    monkeypatch.setenv("DOT_PIOREACTOR", str(tmp_path))
    shared = (
        f"[cluster.topology]\nleader_hostname={HOSTNAME}\nleader_address=leader.local\n"
        + SECRETS.replace("[mqtt]", "[mqtt]\nbroker_address=leader.local\nalias=%(password)s")
    )
    (tmp_path / "config.ini").write_text(shared)
    specific = tmp_path / "unit_config.ini"
    specific.write_text(SECRETS)
    sync = Mock(return_value=Mock(return_value=(True, "")))
    monkeypatch.setattr("pioreactor.web.api.tasks.write_config_and_sync", sync)
    for url in ("/unit_api/config/merged", f"/api/config/units/{HOSTNAME}"):
        response = client.get(url)
        assert response.status_code == 200
        assert b"secret" not in response.data
        assert MASK.encode() in response.data

    for url in ("/api/config/shared", "/unit_api/config/specific", f"/api/config/units/{HOSTNAME}/specific"):
        response = client.get(url)
        assert response.status_code == 200
        text = response.get_data(as_text=True)
        assert "secret" not in text and text.count(MASK) == 2
        assert client.put(url, json={"code": text}).status_code == 200
    assert sync.call_args.args[1] == shared
    assert specific.read_text() == SECRETS
    assert (
        client.put(
            "/unit_api/config/specific", json={"code": redact_config(SECRETS).replace(MASK, "new", 1)}
        ).status_code
        == 200
    )
    assert specific.read_text() == SECRETS.replace("broker-secret", "new")


def test_redact_history_and_archive(client: FlaskClient, monkeypatch: MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("DOT_PIOREACTOR", str(tmp_path))
    (tmp_path / "config.ini").write_text(SECRETS)
    monkeypatch.setattr("pioreactor.web.api.query_app_db", lambda *args: [{"data": SECRETS}])
    for url in ("/api/config/shared/history", "/api/config/units/unit1/specific/history"):
        assert client.get(url).get_json()[0]["data"] == redact_config(SECRETS)
    task = Mock()
    task.get.return_value = {"legacy": {"ok": True, "value": SECRETS.encode()}}
    monkeypatch.setattr("pioreactor.web.api.fanout.broadcast_across_cluster", Mock(return_value=task))
    with ZipFile(BytesIO(client.get("/api/config/zipped").data)) as archive:
        for name in ("config.ini", "legacy/unit_config.ini"):
            assert archive.read(name) == redact_config(SECRETS).encode()


def test_section_like_continuations_do_not_hide_password_keys() -> None:
    text = "[mqtt]\nother=value\n  [other]\npassword=secret\n  more-secret\n# comment\nnext=ok\n"
    assert redact_config(text) == "[mqtt]\nother=value\n  [other]\npassword=<redacted>\n# comment\nnext=ok\n"


def test_masked_save_requires_worker_support(client: FlaskClient, monkeypatch: MonkeyPatch) -> None:
    from pioreactor.web import api

    worker = Mock(headers={}, status_code=200)
    write = Mock(return_value=worker)
    monkeypatch.setattr(api, "get_from_unit", Mock(return_value=worker))
    monkeypatch.setattr(api, "put_into_unit", write)
    url = "/api/config/units/unit1/specific"
    body = {"code": redact_config(SECRETS)}
    assert client.put(url, json=body).status_code == 400
    write.assert_not_called()

    worker.headers = client.get("/unit_api/config/specific").headers
    assert client.put(url, json=body).status_code == 200
    assert write.call_args.kwargs["json"] == body
