"""v1.52.4 in-page dialogs and model-connection regression tests."""
from __future__ import annotations

from io import BytesIO
import json
import os
from pathlib import Path
import re
import threading
from urllib.request import Request, urlopen
from http.server import ThreadingHTTPServer
from unittest.mock import patch

import pytest

from paper_radar.cloud_api import (
    ModelServiceError, chat_completion, get_api_key_with_source,
    normalize_api_key, test_connection as run_test_connection,
)
from paper_radar.core import DEFAULTS, validate_config

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "paper_radar" / "static"


class FakeKeyring:
    def __init__(self, values=None):
        self.values = values or {}

    def get_password(self, service, user):
        return self.values.get((service, user))

    def set_password(self, service, user, value):
        self.values[(service, user)] = value


def test_saved_credential_manager_key_precedes_stale_environment_override(monkeypatch):
    from paper_radar.cloud_api import SERVICE

    keyring = FakeKeyring({(SERVICE, "DeepSeek"): "Bearer saved-key-123"})
    monkeypatch.setattr("paper_radar.cloud_api._credential_backend", lambda: keyring)
    monkeypatch.setenv("PAPER_RADAR_API_KEY", "stale-env-key")
    key, source = get_api_key_with_source("DeepSeek")
    assert key == "saved-key-123"
    assert source == "credential_manager"


def test_environment_key_is_used_only_when_no_saved_key_exists(monkeypatch):
    keyring = FakeKeyring()
    monkeypatch.setattr("paper_radar.cloud_api._credential_backend", lambda: keyring)
    monkeypatch.setenv("PAPER_RADAR_API_KEY", '"Bearer env-key-456"')
    key, source = get_api_key_with_source("DeepSeek")
    assert key == "env-key-456"
    assert source == "environment"


@pytest.mark.parametrize("raw,expected", [
    ("sk-abc123", "sk-abc123"),
    ("Bearer sk-abc123", "sk-abc123"),
    ('"sk-abc123"', "sk-abc123"),
    ("Bearer \"sk-abc123\"", "sk-abc123"),
    ("'Bearer sk-abc123'", "sk-abc123"),
])
def test_api_key_normalization(raw, expected):
    assert normalize_api_key(raw) == expected


def test_api_key_normalization_rejects_internal_whitespace():
    with pytest.raises(ValueError, match="空白或控制字符"):
        normalize_api_key("sk-ab c")


def test_deepseek_connectivity_probe_disables_thinking_and_limits_output():
    cfg = {**DEFAULTS, "api_provider": "DeepSeek", "api_model": "deepseek-flash"}
    with patch("paper_radar.cloud_api.chat_completion", return_value="连接成功") as call:
        assert run_test_connection(cfg, key="test-key") == "连接成功"
    assert call.call_args.kwargs["thinking"] == "disabled"
    assert call.call_args.kwargs["max_tokens"] == 200
    assert call.call_args.kwargs["key"] == "test-key"


class FakeResponse(BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def test_provider_error_body_on_http_200_is_not_misreported_as_empty_text():
    cfg = {**DEFAULTS, "api_provider": "DeepSeek", "api_model": "deepseek-flash"}
    body = json.dumps({
        "error": {"type": "invalid_request_error", "code": "invalid_api_key", "message": "credential rejected"}
    }).encode()
    with patch("paper_radar.cloud_api.request.urlopen", return_value=FakeResponse(body)):
        with pytest.raises(ModelServiceError) as error:
            chat_completion(cfg, "ping", key="test-key")
    assert error.value.code == "MODEL_AUTH"


def test_legacy_deepseek_model_ids_are_migrated_to_current_flash_model():
    cfg = validate_config({**DEFAULTS, "api_model": "deepseek-chat"})
    assert cfg["api_model"] == "deepseek-flash"
    cfg = validate_config({**DEFAULTS, "api_model": "deepseek-reasoner"})
    assert cfg["api_model"] == "deepseek-flash"


def test_403_diagnosis_is_separate_from_invalid_api_key():
    from paper_radar.model_governance import describe_failure
    assert describe_failure("API Key 未通过认证（HTTP 401）")["code"] == "key"
    assert describe_failure("服务商拒绝当前访问（HTTP 403）")["code"] == "permission"


def test_native_smoke_probe_retries_transient_local_http_timeouts(monkeypatch):
    from tools import v131_native_smoke

    calls = []

    def flaky_get(url, *, timeout=2):
        calls.append((url, timeout))
        if len(calls) == 1:
            raise TimeoutError("simulated cold-start SQLite delay")
        return 200, b'{"papers":[]}'

    monkeypatch.setattr(v131_native_smoke, "_get", flaky_get)
    monkeypatch.setattr(v131_native_smoke.time, "sleep", lambda _seconds: None)
    result = v131_native_smoke._get_with_retry(
        "http://127.0.0.1:8765/api/papers?limit=2", timeout=15, attempts=2)
    assert result == (200, b'{"papers":[]}')
    assert len(calls) == 2
    assert all(timeout == 15 for _, timeout in calls)


def test_native_smoke_probe_reports_endpoint_after_bounded_retries(monkeypatch):
    from tools import v131_native_smoke

    monkeypatch.setattr(
        v131_native_smoke, "_get",
        lambda _url, **_kwargs: (_ for _ in ()).throw(TimeoutError("still slow")),
    )
    monkeypatch.setattr(v131_native_smoke.time, "sleep", lambda _seconds: None)
    with pytest.raises(TimeoutError, match=r"/api/papers.*2 attempt"):
        v131_native_smoke._get_with_retry(
            "http://127.0.0.1:8765/api/papers?limit=2", timeout=15, attempts=2)


def test_all_frontend_pages_use_shared_in_page_dialog_assets():
    pages = ("index.html", "portal.html", "review.html")
    for name in pages:
        body = (STATIC / name).read_text("utf-8")
        assert "/dialogs.js" in body
        assert "/dialogs.css" in body
    web = (ROOT / "paper_radar" / "webapp.py").read_text("utf-8")
    portal = (ROOT / "paper_radar" / "public_portal.py").read_text("utf-8")
    review = (ROOT / "paper_radar" / "review_webapp.py").read_text("utf-8")
    assert "'/dialogs.js'" in web and "'/dialogs.css'" in web
    assert "'/dialogs.js'" in portal and "'/dialogs.css'" in portal
    assert "'/dialogs.js':'dialogs.js'" in review
    assert "'/dialogs.css':'dialogs.css'" in review


def test_frontend_scripts_do_not_call_native_browser_prompts():
    scripts = (
        "app.js", "portal.js", "reading_links.js", "review.js",
        "trace_workbench.js",
    )
    native = re.compile(r"\bwindow\.(?:alert|confirm|prompt)\s*\(|(?<![.\w])(?:alert|confirm|prompt)\s*\(")
    for name in scripts:
        body = (STATIC / name).read_text("utf-8")
        assert not native.search(body), name
    dialogs = (STATIC / "dialogs.js").read_text("utf-8")
    assert not re.search(r"\bwindow\.(?:alert|confirm|prompt)\s*\(", dialogs)
    for api in ("confirm:", "alert:", "prompt:", "copyText:"):
        assert api in dialogs


def _post_model_test(monkeypatch, *, test_side_effect=None):
    from paper_radar import webapp

    class Diagnostics:
        def record(self, event, **kwargs):
            return "a1b2c3d4e5f6"

    server = ThreadingHTTPServer(("127.0.0.1", 0), webapp.Handler)
    server.token = "local-test-token"
    server.desktop_supervision_key = "unused"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_port
    cfg = {
        **DEFAULTS,
        "api_provider": "DeepSeek",
        "api_base_url": "https://api.deepseek.com",
        "api_model": "deepseek-flash",
    }
    monkeypatch.setattr(webapp, "read_config", lambda: cfg)
    monkeypatch.setattr(webapp, "config_health", lambda _path: {"read_only": False})
    monkeypatch.setattr(webapp, "get_api_key_with_source", lambda _provider: ("secret-never-return", "credential_manager"))
    monkeypatch.setattr(webapp, "test_connection", lambda _cfg, key=None: (
        (_ for _ in ()).throw(test_side_effect) if test_side_effect else "连接成功"
    ))
    monkeypatch.setattr(webapp, "DIAGNOSTICS", Diagnostics())
    payload = json.dumps({"confirm_remote_test": True}).encode()
    request = Request(
        f"http://127.0.0.1:{port}/api/model/test",
        data=payload,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Origin": f"http://127.0.0.1:{port}",
            "X-Local-Token": server.token,
        },
    )
    try:
        try:
            with urlopen(request, timeout=3) as response:
                return response.status, json.loads(response.read())
        except Exception as exc:
            if hasattr(exc, "code") and hasattr(exc, "read"):
                return exc.code, json.loads(exc.read())
            raise
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_model_test_endpoint_returns_provider_model_host_and_credential_source(monkeypatch):
    status, data = _post_model_test(monkeypatch)
    assert status == 200
    assert data["ok"] is True
    assert data["provider"] == "DeepSeek"
    assert data["model"] == "deepseek-flash"
    assert data["destination_host"] == "api.deepseek.com"
    assert data["credential_source"] == "credential_manager"
    assert "secret-never-return" not in json.dumps(data)


def test_model_test_endpoint_returns_actionable_auth_error(monkeypatch):
    status, data = _post_model_test(
        monkeypatch,
        test_side_effect=ModelServiceError("MODEL_AUTH", "API Key 未通过认证（HTTP 401）。"),
    )
    assert status == 424
    assert data["code"] == "MODEL_AUTH"
    assert data["credential_source"] == "credential_manager"
    assert data["request_id"] == "a1b2c3d4e5f6"
