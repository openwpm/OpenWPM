import os
import socketserver
import threading
import time
from dataclasses import dataclass
from http.server import SimpleHTTPRequestHandler
from os.path import dirname, realpath
from urllib.parse import parse_qs, urlparse

BASE_TEST_URL_DOMAIN = "localhost"


class TwoArgumentError(Exception):
    """pickle.loads calls it with the one argument that super() got"""

    def __init__(self, message: str, detail: str) -> None:
        super().__init__(message)
        self.detail = detail


@dataclass(frozen=True)
class ServerUrls:
    """URLs for the test HTTP server, computed from the dynamic port."""

    port: int
    domain: str = BASE_TEST_URL_DOMAIN

    @property
    def base_nopath(self) -> str:
        return f"http://{self.domain}:{self.port}"

    @property
    def base(self) -> str:
        return f"{self.base_nopath}/test_pages"

    @property
    def base_noscheme(self) -> str:
        return self.base.split("//")[1]


COOKIES = {
    "same_site": ["http_only=h; HttpOnly; SameSite=Lax", "empty="],
    "cross_site": [
        "third=t; SameSite=None; Secure",
        "chips=c; SameSite=None; Secure; Partitioned",
    ],
    "nested": ["nested=1; SameSite=None; Secure"],
    "domain": ["domain=d; Domain=site.localhost; Max-Age=1000; SameSite=None; Secure"],
}


class MyTCPServer(socketserver.ThreadingTCPServer):
    """Subclass TCPServer to be able to reuse the same port (Errno 98)."""

    allow_reuse_address = True
    daemon_threads = True


class MyHandler(SimpleHTTPRequestHandler):
    """Subclass SimpleHTTPRequestHandler to support custom responses.
    Supported custom responses:

    1. Magic path to that responds with 301 redirects.
    Any request that starts with `/MAGIC_REDIRECT/` will respond with a
    redirect to the path given in the `dst` query string parameter of the
    request URL. All other query strings parameters are preserved.

    If multiple `dst` query string parameters are specified, the
    first parameter value is used and the remaining are appended to the new
    location. E.g.:

    A request to `/MAGIC_REDIRECT/image1.gif?
                  dst=/MAGIC_REDIRECT/image2.gif&
                  dst=/MAGIC_REDIRECT/image3.gif&
                  dst=/shared/test_image.png`
    will lead to the following requests:
        1. `/MAGIC_REDIRECT/image1.gif?
                dst=/MAGIC_REDIRECT/image2.gif&
                dst=/MAGIC_REDIRECT/image3.gif&
                dst=/shared/test_image.png`
        2. `/MAGIC_REDIRECT/image2.gif?
                dst=/MAGIC_REDIRECT/image3.gif&
                dst=/shared/test_image.png`
        3. `/MAGIC_REDIRECT/image3.gif?&dst=/shared/test_image.png`
        4. `/shared/test_image.png`

    If a request is made the to `/MAGIC_REDIRECT/` path without a
    `dst` parameter defined, a `404` response is returned.

    2. `/MAGIC_CSP/<path>?csp=<policy>` serves `/<path>` with `<policy>` as its
    `Content-Security-Policy` header.
    """

    def __init__(self, *args, **kwargs):
        SimpleHTTPRequestHandler.__init__(self, *args, **kwargs)

    def end_headers(self):
        # Malformed requests are answered before `path` is set.
        parsed_path = urlparse(getattr(self, "path", ""))
        if parsed_path.path.startswith("/MAGIC_CSP/"):
            for policy in parse_qs(parsed_path.query).get("csp", []):
                self.send_header("Content-Security-Policy", policy.replace("\n", ""))
        if parsed_path.query.endswith("no_store"):
            self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def translate_path(self, path):
        return super().translate_path(path.replace("/MAGIC_CSP/", "/", 1))

    def do_GET(self, *args, **kwargs):
        # 1. Redirect all requests to `/MAGIC_REDIRECT/`.
        if self.path.startswith("/MAGIC_REDIRECT/"):
            parsed_path = urlparse(self.path)
            qs = parse_qs(parsed_path.query)
            if "dst" not in qs:
                self.send_error(
                    404,
                    "Requests to the path `/MAGIC_REDIRECT/` must specify "
                    "a destination to redirect to via a `dst` query parameter.",
                )
                return
            dst = qs["dst"][0]
            new_qs = list()
            if len(qs["dst"]) > 1:
                new_qs.append("dst=" + "&dst=".join(qs["dst"][1:]))
            for key in qs.keys():
                if key == "dst":
                    continue
                temp = "%s=" + "&%s=".join(qs[key])
                new_qs.append(temp % key)
            if len(new_qs) > 0:
                new_url = "%s?%s" % (dst, "&".join(new_qs))
            else:
                new_url = dst
            self.send_response(301)
            self.send_header("Location", new_url)
            self.end_headers()
            return

        # 2. Abort connection after sending partial response.
        if self.path.startswith("/CONNECTION_ABORT/"):
            self.send_response(200)
            self.send_header("Content-Length", "99999")
            self.end_headers()
            self.wfile.write(b"partial")
            self.wfile.close()
            return

        # 3. Send each `part` as its own network packet, or an empty body.
        if self.path.startswith("/CHUNKED/"):
            query = parse_qs(urlparse(self.path).query)
            parts = query.get("part", [])
            self.send_response(int(query.get("status", ["200"])[0]))
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(sum(map(len, parts))))
            self.end_headers()
            for part in parts:
                try:
                    self.wfile.write(part.encode("ascii"))
                except ConnectionError:  # The browser cancelled the request
                    return
                time.sleep(0.5)
            return

        # 4. Answer `/SET_COOKIE/<name>` with the cookies COOKIES[name], and a
        # document that also writes to localStorage.
        if self.path.startswith("/SET_COOKIE/"):
            body = b"<!doctype html><script>localStorage.beside_cookie = 1</script>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            for cookie in COOKIES[self.path.removeprefix("/SET_COOKIE/")]:
                self.send_header("Set-Cookie", cookie)
            self.end_headers()
            self.wfile.write(body)
            return

        # Otherwise, return file from disk
        return SimpleHTTPRequestHandler.do_GET(self, *args, **kwargs)


def start_server() -> tuple[MyTCPServer, threading.Thread, ServerUrls]:
    """Start a simple HTTP server to run local tests.

    We need this since page-mod events in the extension
    don't fire on `file://*`. Instead, point test code to
    `http://localhost:<port>/test_pages/...`

    Binds to port 0 (OS-assigned free port) to allow parallel test runs.
    """
    print("Starting HTTP Server in a separate thread")
    # switch to test dir, this is where the test files are
    os.chdir(dirname(realpath(__file__)))
    server = MyTCPServer(("0.0.0.0", 0), MyHandler)
    port = server.server_address[1]
    urls = ServerUrls(port=port)
    thread = threading.Thread(target=server.serve_forever)
    thread.daemon = True
    thread.start()
    print("...serving at port", port)
    return server, thread, urls
