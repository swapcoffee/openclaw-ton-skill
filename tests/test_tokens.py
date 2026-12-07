"""
Unit tests for scripts/tokens.py query-parameter serialization and CLI parsing.

Run with: pytest tests/test_tokens.py -v
"""

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests

# Add scripts directory to path for imports
sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))

import tokens  # noqa: E402


class TestVerificationQueryEncoding:
    """Ensure multi-value verification filters serialize as repeated query params."""

    def test_list_jettons_passes_verification_as_list(self):
        with patch.object(
            tokens, "tokens_api_request", return_value={"success": True, "data": []}
        ) as mock_req:
            res = tokens.list_jettons(
                search="USDT",
                verification=["WHITELISTED", "COMMUNITY"],
                page=1,
                size=10,
            )

        assert res["success"] is True
        mock_req.assert_called_once()
        endpoint, kwargs = mock_req.call_args[0][0], mock_req.call_args[1]
        assert endpoint == "/api/v3/jettons"
        assert kwargs["params"]["verification"] == ["WHITELISTED", "COMMUNITY"]

        prepared = requests.Request(
            "GET", "https://tokens.swap.coffee/api/v3/jettons", params=kwargs["params"]
        ).prepare()
        assert "verification=WHITELISTED&verification=COMMUNITY" in prepared.url
        assert "WHITELISTED%2CCOMMUNITY" not in prepared.url

    def test_hybrid_search_passes_verification_as_list(self):
        with patch.object(
            tokens, "tokens_api_request", return_value={"success": True, "data": []}
        ) as mock_req:
            res = tokens.hybrid_search(
                search="TON",
                verification=["whitelisted", " community ", ""],
                kind="DEXES",
                size=5,
            )

        assert res["success"] is True
        mock_req.assert_called_once()
        endpoint, kwargs = mock_req.call_args[0][0], mock_req.call_args[1]
        assert endpoint == "/api/v3/hybrid-search"
        assert kwargs["params"]["verification"] == ["WHITELISTED", "COMMUNITY"]

        prepared = requests.Request(
            "GET",
            "https://tokens.swap.coffee/api/v3/hybrid-search",
            params=kwargs["params"],
        ).prepare()
        assert "verification=WHITELISTED&verification=COMMUNITY" in prepared.url
        assert "WHITELISTED%2CCOMMUNITY" not in prepared.url

    def test_cli_list_ignores_empty_comma_segments(self):
        fake_res = {"success": True, "count": 0, "page": 1, "size": 5, "jettons": []}
        with (
            patch.object(
                sys,
                "argv",
                ["tokens.py", "list", "--verification", "WHITELISTED, ,COMMUNITY,", "--size", "5"],
            ),
            patch.object(tokens, "list_jettons", return_value=fake_res) as mock_list,
            patch("builtins.print", MagicMock()),
        ):
            tokens.main()

        mock_list.assert_called_once_with(
            search=None,
            verification=["WHITELISTED", "COMMUNITY"],
            label_id=None,
            page=1,
            size=5,
        )
