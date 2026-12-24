"""Unit tests for core.llm.url_safety and SSRF protections in provider_catalog/providers."""
from __future__ import annotations

import socket
import unittest
from unittest.mock import MagicMock, patch

from core.llm.provider_catalog import fetch_provider_models
from core.llm.providers import execute_provider_call
from core.llm.url_safety import (
    UnsafeURLError,
    is_builtin_catalog_url,
    safe_request,
    validate_custom_base_url,
)


def _fake_resolver(*ips: str):
    """Build a fake DNS resolver returning socket.getaddrinfo-shaped tuples."""
    def _resolve(host, port, type=0):
        out = []
        for ip in ips:
            family = socket.AF_INET6 if ":" in ip else socket.AF_INET
            out.append((family, socket.SOCK_STREAM, 6, "", (ip, port)))
        return out
    return _resolve


def _mock_response(status_code: int = 200, json_data=None, text: str = "") -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = text
    if json_data is not None:
        resp.json.return_value = json_data
    return resp


class TestURLSafety(unittest.TestCase):
    def test_valid_public_https_passes(self) -> None:
        resolver = _fake_resolver("93.184.216.34")
        result = validate_custom_base_url("https://api.my-llm.example/v1", resolver=resolver)
        self.assertEqual(result, "https://api.my-llm.example/v1")

    def test_rejects_non_https_and_malformed_urls(self) -> None:
        bad_urls = [
            "",
            "   ",
            "http://93.184.216.34/v1",
            "http://api.my-llm.example/v1",
            "file:///etc/passwd",
            "ftp://93.184.216.34/v1",
            "javascript:alert(1)",
            "https:///no-host",
            "https://api.my-llm.example/v1\r\nX-Evil: 1",
            "https://evil.example\\@api.openai.com/v1",
            "https://93.184.216.34:99999/v1",
        ]
        for url in bad_urls:
            with self.subTest(url=url):
                with self.assertRaises(UnsafeURLError):
                    validate_custom_base_url(url, resolver=_fake_resolver("93.184.216.34"))

    def test_rejects_embedded_credentials(self) -> None:
        cred_urls = [
            "https://user:secretpass@api.my-llm.example/v1",
            "https://user@api.my-llm.example/v1",
            "https://:secretpass@api.my-llm.example/v1",
            "https://@api.my-llm.example/v1",
        ]
        for url in cred_urls:
            with self.subTest(url=url):
                with self.assertRaises(UnsafeURLError) as ctx:
                    validate_custom_base_url(url, resolver=_fake_resolver("93.184.216.34"))
                self.assertNotIn("secretpass", str(ctx.exception))

    def test_rejects_metadata_and_localhost_hostnames(self) -> None:
        hostnames = [
            "https://metadata.google.internal/computeMetadata/v1/",
            "https://metadata.goog/",
            "https://metadata/",
            "https://localhost/v1",
            "https://localhost./v1",
            "https://localhost.localdomain/v1",
            "https://foo.localhost/v1",
        ]
        for url in hostnames:
            with self.subTest(url=url):
                with self.assertRaises(UnsafeURLError):
                    validate_custom_base_url(url, resolver=_fake_resolver("93.184.216.34"))

    def test_rejects_private_loopback_cgnat_metadata_and_mapped_ips(self) -> None:
        blocked_ips = [
            "127.0.0.1",
            "10.0.0.1",
            "172.16.0.1",
            "192.168.1.1",
            "169.254.169.254",
            "100.64.0.1",
            "100.127.255.254",
            "0.0.0.0",
            "224.0.0.1",
            "240.0.0.1",
            "::1",
            "::",
            "fe80::1",
            "fc00::1",
            "fd00:ec2::254",
            "::ffff:127.0.0.1",
            "::ffff:169.254.169.254",
            "::ffff:10.0.0.1",
        ]
        for ip in blocked_ips:
            host = f"[{ip}]" if ":" in ip else ip
            with self.subTest(ip=ip):
                with self.assertRaises(UnsafeURLError):
                    validate_custom_base_url(f"https://{host}/v1", resolver=_fake_resolver(ip))

    def test_rejects_dns_resolving_to_private_or_empty_or_error(self) -> None:
        # Single private IP via DNS
        with self.assertRaises(UnsafeURLError):
            validate_custom_base_url("https://rebind.example/v1", resolver=_fake_resolver("10.0.0.5"))

        # Mixed public + private IP -> must reject!
        with self.assertRaises(UnsafeURLError):
            validate_custom_base_url(
                "https://mixed.example/v1",
                resolver=_fake_resolver("93.184.216.34", "192.168.0.10"),
            )

        # IPv4-mapped IPv6 via DNS
        with self.assertRaises(UnsafeURLError):
            validate_custom_base_url(
                "https://mapped.example/v1",
                resolver=_fake_resolver("::ffff:127.0.0.1"),
            )

        # Empty DNS result
        with self.assertRaises(UnsafeURLError):
            validate_custom_base_url("https://empty.example/v1", resolver=lambda h, p, type=0: [])

        # DNS resolution failure
        def _gaierror(h, p, type=0):
            raise socket.gaierror("not found")

        with self.assertRaises(UnsafeURLError):
            validate_custom_base_url("https://nx.example/v1", resolver=_gaierror)

    def test_error_messages_never_leak_api_keys(self) -> None:
        secret = "sk-super-secret-api-key-1234567890"
        with self.assertRaises(UnsafeURLError) as ctx:
            validate_custom_base_url(
                f"http://127.0.0.1/v1?api_key={secret}",
                resolver=_fake_resolver("127.0.0.1"),
            )
        self.assertNotIn(secret, str(ctx.exception))

        with self.assertRaises(UnsafeURLError) as ctx2:
            validate_custom_base_url(
                f"https://api.example.com/v1?token={secret}",
                resolver=_fake_resolver("10.1.2.3"),
            )
        self.assertNotIn(secret, str(ctx2.exception))

    def test_safe_request_blocks_redirects_and_caps_timeout(self) -> None:
        resolver = _fake_resolver("93.184.216.34")
        for status in (301, 302, 307, 308):
            with self.subTest(status=status):
                with patch(
                    "core.llm.url_safety.requests.request",
                    return_value=_mock_response(status_code=status),
                ) as mock_req:
                    with self.assertRaises(UnsafeURLError) as ctx:
                        safe_request(
                            "GET",
                            "https://public.example/v1/models",
                            resolver=resolver,
                            timeout=60,
                            allow_redirects=True,
                        )
                    self.assertIn("Redirect", str(ctx.exception))
                    self.assertFalse(mock_req.call_args.kwargs["allow_redirects"])
                    self.assertEqual(mock_req.call_args.kwargs["timeout"], 15.0)

        ok = _mock_response(status_code=200, json_data={"ok": True})
        with patch("core.llm.url_safety.requests.request", return_value=ok) as mock_req:
            resp = safe_request(
                "GET",
                "https://public.example/v1/models",
                resolver=resolver,
                timeout=(30, 45),
            )
        self.assertIs(resp, ok)
        self.assertFalse(mock_req.call_args.kwargs["allow_redirects"])
        self.assertEqual(mock_req.call_args.kwargs["timeout"], (15.0, 15.0))

    def test_is_builtin_catalog_url(self) -> None:
        self.assertTrue(is_builtin_catalog_url("https://api.openai.com/v1"))
        self.assertTrue(is_builtin_catalog_url("https://api.deepseek.com/v1"))
        self.assertTrue(is_builtin_catalog_url("https://api.groq.com/openai/v1"))
        self.assertTrue(is_builtin_catalog_url("https://api.anthropic.com/v1/"))
        self.assertTrue(is_builtin_catalog_url("https://openrouter.ai/api/v1"))
        self.assertTrue(is_builtin_catalog_url("https://generativelanguage.googleapis.com"))

        self.assertFalse(is_builtin_catalog_url("http://api.openai.com/v1"))
        self.assertFalse(is_builtin_catalog_url("https://api.openai.com:8443/v1"))
        self.assertFalse(is_builtin_catalog_url("https://user@api.openai.com/v1"))
        self.assertFalse(is_builtin_catalog_url("https://evil.example/?ref=api.openai.com"))
        self.assertFalse(is_builtin_catalog_url("https://custom.example/v1"))

    def test_provider_catalog_enforces_url_safety_on_custom(self) -> None:
        # Unsafe private IP blocked before requests.get is ever called
        with patch("core.llm.provider_catalog.requests.get") as mock_get:
            with self.assertRaises(UnsafeURLError):
                fetch_provider_models("custom", "sk-test-1234", base_url="https://127.0.0.1/v1")
            mock_get.assert_not_called()

        # Non-catalog base_url passed to built-in provider also validated
        with patch("core.llm.provider_catalog.requests.get") as mock_get:
            with self.assertRaises(UnsafeURLError):
                fetch_provider_models("openai", "sk-test-1234", base_url="http://169.254.169.254/latest")
            mock_get.assert_not_called()

        # Custom redirect blocked and timeout capped at 15s
        with patch("core.llm.url_safety.socket.getaddrinfo", side_effect=_fake_resolver("93.184.216.34")):
            with patch(
                "core.llm.provider_catalog.requests.get",
                return_value=_mock_response(status_code=302),
            ) as mock_get:
                with self.assertRaises(UnsafeURLError):
                    fetch_provider_models(
                        "custom",
                        "sk-test-1234",
                        base_url="https://custom.example/v1",
                        timeout_s=60,
                    )
                self.assertFalse(mock_get.call_args.kwargs["allow_redirects"])
                self.assertEqual(mock_get.call_args.kwargs["timeout"], 15)

    def test_providers_enforces_url_safety_and_blocks_anthropic_spoof(self) -> None:
        with patch("core.llm.providers.requests.post") as mock_post:
            with self.assertRaises(UnsafeURLError):
                execute_provider_call(
                    provider="openai_compat",
                    model="my-model",
                    agent="content",
                    messages=[{"role": "user", "content": "hi"}],
                    base_url="http://127.0.0.1:11434/v1",
                    api_key="sk-test-1234",
                )
            mock_post.assert_not_called()

        # Query-string api.anthropic.com spoof must not bypass validation
        with patch("core.llm.providers.requests.post") as mock_post:
            with self.assertRaises(UnsafeURLError):
                execute_provider_call(
                    provider="openai_compat",
                    model="my-model",
                    agent="content",
                    messages=[{"role": "user", "content": "hi"}],
                    base_url="http://169.254.169.254/?x=api.anthropic.com",
                    api_key="sk-test-1234",
                )
            mock_post.assert_not_called()

        # Redirect rejected on custom provider URL
        with patch("core.llm.url_safety.socket.getaddrinfo", side_effect=_fake_resolver("93.184.216.34")):
            with patch(
                "core.llm.providers.requests.post",
                return_value=_mock_response(status_code=301),
            ) as mock_post:
                with self.assertRaises(UnsafeURLError):
                    execute_provider_call(
                        provider="custom",
                        model="my-model",
                        agent="content",
                        messages=[{"role": "user", "content": "hi"}],
                        base_url="https://custom.example/v1",
                        api_key="sk-test-1234",
                    )
                self.assertFalse(mock_post.call_args.kwargs["allow_redirects"])


if __name__ == "__main__":
    unittest.main()
