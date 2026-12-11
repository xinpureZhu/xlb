import importlib.util
import io
import json
import os
import unittest
import urllib.error
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))

spec = importlib.util.spec_from_file_location(
    "acr_exact_copy", os.path.join(HERE, "acr_exact_copy.py"))
acr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(acr)

MANIFEST_TYPE = "application/vnd.docker.distribution.manifest.v2+json"


class FakeResponse:
    def __init__(self, body=b"{}", content_type=MANIFEST_TYPE):
        self._body = body
        self.status = 200
        self.headers = {"Content-Type": content_type}

    def read(self, *args):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def unauthorized():
    return urllib.error.HTTPError("https://r.example/v2/a/b", 401, "Unauthorized", {}, io.BytesIO(b""))


class TokenRefreshTest(unittest.TestCase):
    def setUp(self):
        self.auth_calls = 0
        self.auth_headers = []
        self.registry_calls = 0

    def fake_urlopen(self, registry_failures):
        def handler(request, timeout=None):
            url = request.full_url
            if "/auth" in url:
                self.auth_calls += 1
                return FakeResponse(json.dumps({"token": "tok-%d" % self.auth_calls}).encode())
            self.registry_calls += 1
            self.auth_headers.append(request.get_header("Authorization"))
            if self.registry_calls <= registry_failures:
                raise unauthorized()
            return FakeResponse(b'{"schemaVersion":2}')
        return handler

    def test_refreshes_token_and_retries_once_on_401(self):
        reg = acr.Registry("r.example", "https://auth.example/auth", "svc", "u", "p")
        with mock.patch("urllib.request.urlopen", self.fake_urlopen(1)):
            body, _ = reg.get_manifest("a/b", "t")
        self.assertEqual(body, b'{"schemaVersion":2}')
        self.assertEqual(self.registry_calls, 2)
        self.assertEqual(self.auth_calls, 2)
        self.assertNotEqual(self.auth_headers[0], self.auth_headers[1])

    def test_second_401_propagates(self):
        reg = acr.Registry("r.example", "https://auth.example/auth", "svc", "u", "p")
        with mock.patch("urllib.request.urlopen", self.fake_urlopen(2)):
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                reg.get_manifest("a/b", "t")
        self.assertEqual(ctx.exception.code, 401)
        self.assertEqual(self.registry_calls, 2)

    def test_other_errors_are_not_retried(self):
        def handler(request, timeout=None):
            if "/auth" in request.full_url:
                return FakeResponse(json.dumps({"token": "t"}).encode())
            self.registry_calls += 1
            raise urllib.error.HTTPError("https://r.example", 500, "boom", {}, io.BytesIO(b""))
        reg = acr.Registry("r.example", "https://auth.example/auth", "svc", "u", "p")
        with mock.patch("urllib.request.urlopen", handler):
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                reg.get_manifest("a/b", "t")
        self.assertEqual(ctx.exception.code, 500)
        self.assertEqual(self.registry_calls, 1)


if __name__ == "__main__":
    unittest.main()