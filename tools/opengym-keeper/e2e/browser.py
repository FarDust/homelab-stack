"""A person at the browser: signs in through Keycloak's form and uses openGym's API with the session cookie."""

import html
import http.cookiejar
import json
import re
import urllib.error
import urllib.parse
import urllib.request


class Person:
    def __init__(self, origin: str) -> None:
        self.origin = origin
        self.jar = http.cookiejar.CookieJar(http.cookiejar.DefaultCookiePolicy(rfc2965=False, strict_ns_domain=0))
        self._open = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar), urllib.request.ProxyHandler({})
        ).open

    def sign_in(self, user: str, password: str) -> str:
        """The address the browser ends on; openGym puts `oidc-error=...` there when it refuses."""
        with self._open(f"{self.origin}/api/oidc/start", timeout=20) as page:
            text = page.read().decode()
        form = re.search(r'<form[^>]+id="kc-form-login"[^>]+action="([^"]+)"', text)
        if form is None:
            raise RuntimeError("Keycloak did not show its sign-in form")
        body = urllib.parse.urlencode({"username": user, "password": password, "credentialId": ""}).encode()
        with self._open(html.unescape(form[1]), body, timeout=20) as landed:
            return landed.geturl()

    def call(self, method: str, path: str, body: object = None) -> tuple[int, dict]:
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(f"{self.origin}{path}", data, method=method)
        request.add_header("Origin", self.origin)
        if data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with self._open(request, timeout=20) as answer:
                return answer.status, json.loads(answer.read() or b"{}")
        except urllib.error.HTTPError as error:
            text = error.read()
            return error.code, json.loads(text) if text.startswith(b"{") else {}
