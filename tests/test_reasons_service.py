"""Tests for reasons_service — HTTP client for reasons-service push/pull."""

from io import BytesIO
from unittest.mock import MagicMock, patch

import pytest

from reasonsforge import reasons_service
from reasonsforge.reasons_service import _request


def _mock_response(body: bytes):
    resp = MagicMock()
    resp.read.return_value = body
    resp.__enter__ = lambda s: s
    resp.__exit__ = MagicMock(return_value=False)
    return resp


class TestRequest:
    @patch("reasonsforge.reasons_service.urlopen")
    def test_valid_json_body(self, mock_urlopen):
        mock_urlopen.return_value = _mock_response(b'{"ok": true}')
        result = _request("http://localhost/api", "key")
        assert result == {"ok": True}

    @patch("reasonsforge.reasons_service.urlopen")
    def test_invalid_json_raises_runtime_error(self, mock_urlopen):
        mock_urlopen.return_value = _mock_response(b"<html>not json</html>")
        with pytest.raises(RuntimeError, match="Invalid response"):
            _request("http://localhost/api", "key")

    @patch("reasonsforge.reasons_service.urlopen")
    def test_invalid_utf8_raises_runtime_error(self, mock_urlopen):
        mock_urlopen.return_value = _mock_response(b'{"k": "\xff\xfe"}')
        with pytest.raises(RuntimeError, match="Invalid response"):
            _request("http://localhost/api", "key")

    @patch("reasonsforge.reasons_service.urlopen")
    def test_invalid_json_error_is_chained(self, mock_urlopen):
        import json

        mock_urlopen.return_value = _mock_response(b"{oops")
        with pytest.raises(RuntimeError) as excinfo:
            _request("http://localhost/api", "key")
        assert isinstance(excinfo.value.__cause__, json.JSONDecodeError)

    @patch("reasonsforge.reasons_service.urlopen")
    def test_401_raises_runtime_error(self, mock_urlopen):
        from urllib.error import HTTPError

        mock_urlopen.side_effect = HTTPError(
            "url", 401, "Unauthorized", {}, BytesIO(b"")
        )
        with pytest.raises(RuntimeError, match="Authentication failed"):
            _request("http://localhost/api", "key")

    @patch("reasonsforge.reasons_service.urlopen")
    def test_404_raises_runtime_error(self, mock_urlopen):
        from urllib.error import HTTPError

        mock_urlopen.side_effect = HTTPError(
            "url", 404, "Not Found", {}, BytesIO(b"")
        )
        with pytest.raises(RuntimeError, match="Not found"):
            _request("http://localhost/api", "key")

    @patch("reasonsforge.reasons_service.urlopen")
    def test_other_http_error_raises_runtime_error(self, mock_urlopen):
        from urllib.error import HTTPError

        mock_urlopen.side_effect = HTTPError(
            "url", 500, "Server Error", {}, BytesIO(b"boom")
        )
        with pytest.raises(RuntimeError, match="HTTP 500"):
            _request("http://localhost/api", "key")

    @patch("reasonsforge.reasons_service.urlopen")
    def test_connection_failure_raises_runtime_error(self, mock_urlopen):
        from urllib.error import URLError

        mock_urlopen.side_effect = URLError("refused")
        with pytest.raises(RuntimeError, match="Connection failed"):
            _request("http://localhost/api", "key")

    @patch("reasonsforge.reasons_service.urlopen")
    def test_bearer_auth_header(self, mock_urlopen):
        mock_urlopen.return_value = _mock_response(b"{}")
        _request("http://localhost/api", "my-key")
        req = mock_urlopen.call_args[0][0]
        assert req.get_header("Authorization") == "Bearer my-key"


class TestPushNetwork:
    @patch("reasonsforge.reasons_service.urlopen")
    def test_invalid_json_response_raises_runtime_error(self, mock_urlopen, tmp_path):
        path = tmp_path / "network.json"
        path.write_text("{}", encoding="utf-8")
        mock_urlopen.return_value = _mock_response(b"not json")
        with pytest.raises(RuntimeError, match="Invalid response"):
            reasons_service.push_network(
                "http://localhost", "key", "domain-1", str(path)
            )


class TestChunkedPush:
    @patch("reasonsforge.reasons_service.urlopen")
    def test_invalid_json_response_raises_runtime_error(self, mock_urlopen):
        mock_urlopen.return_value = _mock_response(b"not json")
        items = [{"id": "a"}]
        with pytest.raises(RuntimeError, match="Invalid response"):
            reasons_service.push_sources("http://localhost", "key", "domain-1", items)
