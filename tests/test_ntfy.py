"""ntfy provider tests, against a throwaway local server that imitates ntfy's HTTP API."""
import inspect
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from alfred.alerts import PagerError
from alfred.alerts.ntfy import MAX_MESSAGE_CHARS, NtfyConfig, NtfyPager

TOPIC = "alfred-" + "x" * 22
TOKEN = "tk_s3cret_access_token"


class FakeNtfy:
    def __init__(self, required_token=None):
        self.requests = []          # (method, path, headers, body)
        self.errors = []            # (status, body) returned once each, in order
        self.required_token = required_token
        self._count = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def _respond(self, status, payload):
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _handle(self, method):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                outer.requests.append((method, self.path, dict(self.headers), body))
                if outer.required_token and self.headers.get("Authorization") != f"Bearer {outer.required_token}":
                    return self._respond(401, {"code": 40101, "error": "unauthorized"})
                if outer.errors:
                    status, payload = outer.errors.pop(0)
                    return self._respond(status, payload)
                if method == "POST":
                    outer._count += 1
                    return self._respond(200, {"id": f"msg{outer._count}", "event": "message"})
                self._respond(200, {"id": self.path.rsplit("/", 1)[-1], "event": "message_delete"})

            def do_POST(self):
                self._handle("POST")

            def do_DELETE(self):
                self._handle("DELETE")

            def log_message(self, *a):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def __enter__(self):
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()


class NtfyCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.server = FakeNtfy()
        self.server.__enter__()
        self.addCleanup(self.server.__exit__)

    def pager(self, **kw):
        cfg = dict(topic=TOPIC, server=self.server.url)
        cfg.update(kw)
        return NtfyPager(NtfyConfig(**cfg))


class Paging(NtfyCase):
    async def test_the_alarm_is_published_at_maximum_priority(self):
        handle = await self.pager().page("Alfred: you have an urgent message. Open Telegram.")
        self.assertEqual(handle, "msg1")
        method, path, headers, body = self.server.requests[0]
        self.assertEqual((method, path), ("POST", f"/{TOPIC}"))
        self.assertEqual((headers["Priority"], headers["Title"]), ("5", "Alfred"))
        self.assertEqual(body.decode(), "Alfred: you have an urgent message. Open Telegram.")
        self.assertNotIn("Authorization", headers)

    async def test_non_ascii_messages_travel_in_the_body_not_the_headers(self):
        await self.pager().page("Jacob, c'est urgent \u2713")
        self.assertEqual(self.server.requests[0][3].decode(), "Jacob, c'est urgent \u2713")

    async def test_control_characters_are_removed_and_length_is_capped(self):
        await self.pager().page("a\x00b\r\nc" + "x" * 500)
        body = self.server.requests[0][3].decode()
        self.assertLessEqual(len(body), MAX_MESSAGE_CHARS)
        self.assertNotIn("\x00", body)
        self.assertNotIn("\n", body)

    async def test_an_empty_message_is_refused_before_any_request(self):
        for message in ("", "   ", "\x00\x01"):
            with self.subTest(message=message), self.assertRaises(PagerError):
                await self.pager().page(message)
        self.assertEqual(self.server.requests, [])

    async def test_an_access_token_is_sent_when_configured(self):
        self.server.required_token = TOKEN
        await self.pager(token=TOKEN).page("hi")
        self.assertEqual(self.server.requests[0][2]["Authorization"], f"Bearer {TOKEN}")

    async def test_a_missing_or_wrong_token_is_explained(self):
        self.server.required_token = TOKEN
        for token in (None, "wrong"):
            with self.subTest(token=token), self.assertRaises(PagerError) as cm:
                await self.pager(token=token).page("hi")
            self.assertIn("refused the request", str(cm.exception))
            self.assertNotIn("wrong", str(cm.exception))

    async def test_a_reply_without_a_usable_id_is_an_error(self):
        for reply in ({"event": "message"}, {"id": "../../x"}, {"id": 5}):
            with self.subTest(reply=reply):
                self.server.errors.append((200, reply))
                with self.assertRaises(PagerError):
                    await self.pager().page("hi")

    async def test_the_destination_cannot_be_chosen_by_the_caller_of_the_api(self):
        self.assertEqual(list(inspect.signature(NtfyPager.page).parameters), ["self", "message"])


class Withdrawing(NtfyCase):
    async def test_an_alarm_is_cleared_by_its_id(self):
        pager = self.pager()
        handle = await pager.page("hi")
        await pager.withdraw(handle)
        method, path, *_ = self.server.requests[1]
        self.assertEqual((method, path), ("DELETE", f"/{TOPIC}/{handle}"))

    async def test_a_malformed_handle_never_reaches_the_network(self):
        for bad in ["", "../x", "a/b", "x" * 80, "a b"]:
            with self.subTest(bad=bad), self.assertRaises(PagerError):
                await self.pager().withdraw(bad)
        self.assertEqual(self.server.requests, [])

    async def test_a_server_that_cannot_clear_alarms_is_a_clean_error(self):
        self.server.errors.append((404, {"error": "not found"}))
        with self.assertRaises(PagerError) as cm:
            await self.pager().withdraw("msg1")
        self.assertIn("HTTP 404", str(cm.exception))


class Errors(NtfyCase):
    async def test_rate_limits_suggest_self_hosting(self):
        self.server.errors.append((429, {"code": 42908}))
        with self.assertRaises(PagerError) as cm:
            await self.pager().page("hi")
        self.assertIn("rate limit", str(cm.exception))
        self.assertIn("yourself", str(cm.exception))

    async def test_server_errors_include_the_status(self):
        self.server.errors.append((500, {"error": "boom"}))
        with self.assertRaises(PagerError) as cm:
            await self.pager().page("hi")
        self.assertIn("HTTP 500", str(cm.exception))

    async def test_network_failures_are_clean_errors_that_never_contain_the_token(self):
        with self.assertRaises(PagerError) as cm:
            await self.pager(server="http://127.0.0.1:1", token=TOKEN).page("hi")
        self.assertIn("couldn't reach the ntfy server", str(cm.exception))
        self.assertNotIn(TOKEN, str(cm.exception))

    def test_the_token_is_not_in_repr(self):
        self.assertNotIn(TOKEN, repr(NtfyConfig(topic=TOPIC, token=TOKEN)))


class Config(unittest.TestCase):
    def env(self, **kw):
        return {"ALFRED_NTFY_TOPIC": TOPIC, **kw}

    def test_defaults_use_the_public_server_with_no_token(self):
        cfg = NtfyConfig.from_env(self.env())
        self.assertEqual((cfg.topic, cfg.server, cfg.token), (TOPIC, "https://ntfy.sh", None))

    def test_a_self_hosted_server_and_token(self):
        cfg = NtfyConfig.from_env(self.env(ALFRED_NTFY_SERVER="https://ntfy.example.com/", ALFRED_NTFY_TOKEN=TOKEN))
        self.assertEqual((cfg.server, cfg.token), ("https://ntfy.example.com", TOKEN))

    def test_the_topic_is_required_and_must_be_plain(self):
        with self.assertRaises(ValueError) as cm:
            NtfyConfig.from_env({})
        self.assertIn("ALFRED_NTFY_TOPIC", str(cm.exception))
        for bad in ["has space-" + "x" * 20, "slash/" + "x" * 20, "x" * 65, "emoji\u2713" + "x" * 20]:
            with self.subTest(topic=bad), self.assertRaises(ValueError):
                NtfyConfig.from_env({"ALFRED_NTFY_TOPIC": bad})

    def test_a_short_topic_is_refused_on_the_public_server_only(self):
        with self.assertRaises(ValueError) as cm:
            NtfyConfig.from_env({"ALFRED_NTFY_TOPIC": "alerts"})
        self.assertIn("guessable", str(cm.exception))
        cfg = NtfyConfig.from_env({"ALFRED_NTFY_TOPIC": "alerts", "ALFRED_NTFY_SERVER": "https://ntfy.example.com"})
        self.assertEqual(cfg.topic, "alerts")

    def test_plain_http_is_only_allowed_on_your_own_network(self):
        for host in ("http://localhost:8080", "http://127.0.0.1", "http://192.168.1.20:2586", "http://10.0.0.5",
                     "http://nas.local"):
            with self.subTest(host=host):
                NtfyConfig.from_env(self.env(ALFRED_NTFY_SERVER=host))
        for host in ("http://ntfy.example.com", "http://8.8.8.8"):
            with self.subTest(host=host), self.assertRaises(ValueError) as cm:
                NtfyConfig.from_env(self.env(ALFRED_NTFY_SERVER=host))
            self.assertIn("https://", str(cm.exception))

    def test_malformed_server_addresses_are_refused(self):
        for server in ("ntfy.example.com", "ftp://ntfy.example.com", "https://ntfy.example.com/some/path", "https://"):
            with self.subTest(server=server), self.assertRaises(ValueError):
                NtfyConfig.from_env(self.env(ALFRED_NTFY_SERVER=server))


if __name__ == "__main__":
    unittest.main()
