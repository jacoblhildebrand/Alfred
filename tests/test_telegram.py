"""Telegram channel tests, against a throwaway local server that imitates the Bot API."""
import asyncio
import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from alfred.channels.telegram import (
    MAX_MESSAGE_CHARS,
    TelegramChannel,
    TelegramConfig,
    TelegramError,
    _chunks,
)
from alfred.core.interfaces import ApprovalRequest, ToolCall, Urgency

OWNER = 1000
STRANGER = 2000
TOKEN = "123456:SECRET-TOKEN"


class FakeTelegram:
    def __init__(self):
        self.token = TOKEN
        self.updates = []
        self.calls = []            # (method, params | raw bytes)
        self.errors = {}           # method -> [(status, body), ...] returned once each
        self.files = {}
        self._update_id = 100
        self._message_id = 500
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def _send(self, status, payload):
                data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                prefix = f"/file/bot{outer.token}/"
                if self.path.startswith(prefix) and self.path[len(prefix):] in outer.files:
                    self._send(200, outer.files[self.path[len(prefix):]])
                else:
                    self._send(404, {"ok": False, "description": "not found"})

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                parts = self.path.strip("/").split("/", 1)
                if len(parts) != 2 or parts[0] != f"bot{outer.token}":
                    return self._send(401, {"ok": False, "error_code": 401, "description": "Unauthorized"})
                method = parts[1]
                is_json = "json" in self.headers.get("Content-Type", "")
                params = json.loads(body) if is_json else body
                outer.calls.append((method, params))
                queued = outer.errors.get(method)
                if queued:
                    status, payload = queued.pop(0)
                    return self._send(status, payload)
                self._send(200, {"ok": True, "result": outer.result_for(method, params)})

            def log_message(self, *args):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def result_for(self, method, params):
        if method == "getMe":
            return {"id": 1, "username": "alfred_test_bot"}
        if method == "sendMessage":
            self._message_id += 1
            return {"message_id": self._message_id}
        if method == "getFile":
            return {"file_path": f"voice/{params['file_id']}.oga"}
        if method == "getUpdates":
            offset = params.get("offset")
            if offset == -1:
                return self.updates[-1:]
            if offset is not None:
                self.updates = [u for u in self.updates if u["update_id"] >= offset]
            if not self.updates:
                time.sleep(0.01)
            return list(self.updates)
        return True

    def __enter__(self):
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()

    # -- helpers for tests ------------------------------------------------
    def calls_to(self, method):
        return [p for m, p in self.calls if m == method]

    def _push(self, update):
        self._update_id += 1
        self.updates.append({"update_id": self._update_id, **update})

    def push_message(self, text=None, user=OWNER, chat_type="private", **extra):
        msg = {"message_id": 1, "from": {"id": user, "first_name": "Jacob"},
               "chat": {"id": user, "type": chat_type}, **extra}
        if text is not None:
            msg["text"] = text
        self._push({"message": msg})

    def push_callback(self, data, user=OWNER, chat=OWNER, cb_id="cb1", message_id=501, text="Approval needed"):
        self._push({"callback_query": {"id": cb_id, "from": {"id": user}, "data": data,
                                      "message": {"message_id": message_id, "chat": {"id": chat}, "text": text}}})


async def until(condition, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if condition():
            return True
        await asyncio.sleep(0.01)
    return False


class TelegramTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.server = FakeTelegram()
        self.server.__enter__()
        self.addCleanup(self.server.__exit__)

    def channel(self, **overrides):
        # Tests push messages before the channel starts, so keep the backlog by default;
        # the dedicated test below turns dropping back on.
        cfg = dict(token=TOKEN, chat_id=OWNER, api_base=self.server.url, poll_timeout_s=0,
                   retry_base_s=0.01, drop_backlog_on_start=False)
        cfg.update(overrides)
        ch = TelegramChannel(TelegramConfig(**cfg))
        self.addAsyncCleanup(ch.close)
        return ch

    def request(self, req_id="abc12345", options=("Approve", "Deny", "Edit")):
        return ApprovalRequest(req_id, "email.send({...}) | needs approval", ToolCall("email.send", {}), tuple(options))

    def approval_messages(self):
        return [p for p in self.server.calls_to("sendMessage") if "reply_markup" in p]

    async def start_approval(self, ch, **kw):
        before = len(self.approval_messages())
        task = asyncio.create_task(ch.request_approval(self.request(**kw)))
        self.assertTrue(await until(lambda: len(self.approval_messages()) > before))
        return task


class Sending(TelegramTestCase):
    async def test_send_text_is_plain_silent_when_low_and_has_no_previews(self):
        ch = self.channel()
        await ch.send_text("hello", Urgency.NORMAL)
        await ch.send_text("digest", Urgency.LOW)
        first, second = self.server.calls_to("sendMessage")
        self.assertEqual((first["chat_id"], first["text"], first["disable_notification"]), (OWNER, "hello", False))
        self.assertTrue(second["disable_notification"])
        self.assertNotIn("parse_mode", first)
        self.assertEqual(first["link_preview_options"], {"is_disabled": True})

    async def test_long_text_is_split_without_losing_anything(self):
        text = "\n".join(f"line {i} " + "x" * 200 for i in range(100)) + "\n" + "y" * 9000
        chunks = _chunks(text)
        self.assertTrue(all(len(c) <= MAX_MESSAGE_CHARS for c in chunks))
        self.assertEqual("".join(chunks), text)
        ch = self.channel()
        await ch.send_text(text)
        self.assertEqual(len(self.server.calls_to("sendMessage")), len(chunks))

    async def test_empty_text_sends_nothing(self):
        await self.channel().send_text("  \n ")
        self.assertEqual(self.server.calls_to("sendMessage"), [])

    async def test_voice_routes_by_mime_type(self):
        ch = self.channel()
        cases = [("audio/ogg", "sendVoice", b'name="voice"; filename="voice.ogg"'),
                 ("audio/ogg; codecs=opus", "sendVoice", b'filename="voice.ogg"'),
                 ("audio/mpeg", "sendAudio", b'name="audio"; filename="audio.mp3"'),
                 ("audio/wav", "sendDocument", b'name="document"; filename="audio.wav"')]
        for mime, method, marker in cases:
            with self.subTest(mime=mime):
                await ch.send_voice(b"AUDIOBYTES", mime)
                raw = self.server.calls_to(method)[-1]
                self.assertIn(marker, raw)
                self.assertIn(b"AUDIOBYTES", raw)
                self.assertIn(str(OWNER).encode(), raw)


class Errors(TelegramTestCase):
    async def test_api_errors_raise_without_leaking_the_token(self):
        self.server.errors["sendMessage"] = [(400, {"ok": False, "error_code": 400, "description": "chat not found"})]
        with self.assertRaises(TelegramError) as cm:
            await self.channel().send_text("hi")
        self.assertIn("chat not found", str(cm.exception))
        self.assertEqual(cm.exception.status, 400)

    async def test_rate_limit_is_retried_once(self):
        self.server.errors["sendMessage"] = [(429, {"ok": False, "error_code": 429, "description": "slow down",
                                                    "parameters": {"retry_after": 0}})]
        await self.channel().send_text("hi")
        self.assertEqual(len(self.server.calls_to("sendMessage")), 2)

    async def test_network_errors_never_contain_the_token(self):
        ch = self.channel(api_base="http://127.0.0.1:1")
        with self.assertRaises(TelegramError) as cm:
            await ch.send_text("hi")
        self.assertNotIn("SECRET-TOKEN", str(cm.exception))
        self.assertNotIn("SECRET-TOKEN", repr(TelegramConfig(token=TOKEN, chat_id=1)))

    async def test_verify_returns_the_bot_name_and_rejects_bad_tokens(self):
        self.assertEqual(await self.channel().verify(), "alfred_test_bot")
        with self.assertRaises(TelegramError) as cm:
            await self.channel(token="999:WRONG").verify()
        self.assertEqual(cm.exception.status, 401)


class Incoming(TelegramTestCase):
    async def next_inbound(self, ch, timeout=2.0):
        return await asyncio.wait_for(ch.incoming().__anext__(), timeout)

    async def test_owner_text_arrives(self):
        ch = self.channel()
        self.server.push_message("what's urgent?")
        got = await self.next_inbound(ch)
        self.assertEqual(got.text, "what's urgent?")

    async def test_other_people_and_group_chats_are_ignored(self):
        ch = self.channel()
        self.server.push_message("hello from a stranger", user=STRANGER)
        self.server.push_message("hello from a group", chat_type="group")
        self.server.push_message("mine")
        got = await self.next_inbound(ch)
        self.assertEqual(got.text, "mine")          # the first two never surfaced
        self.assertEqual(self.server.calls_to("sendMessage"), [])   # and nobody got a reply

    async def test_voice_notes_are_downloaded(self):
        ch = self.channel()
        self.server.files["voice/f1.oga"] = b"OGGDATA"
        self.server.push_message(voice={"file_id": "f1", "mime_type": "audio/ogg", "file_size": 7})
        got = await self.next_inbound(ch)
        self.assertEqual((got.audio, got.audio_mime, got.text), (b"OGGDATA", "audio/ogg", None))

    async def test_failed_voice_download_tells_the_user(self):
        ch = self.channel()
        self.server.push_message(voice={"file_id": "missing", "file_size": 5})
        self.server.push_message("next")
        got = await self.next_inbound(ch)
        self.assertEqual(got.text, "next")
        self.assertTrue(await until(lambda: self.server.calls_to("sendMessage")))
        self.assertIn("couldn't download", self.server.calls_to("sendMessage")[0]["text"])

    async def test_unsupported_message_types_are_ignored(self):
        ch = self.channel()
        self.server.push_message(photo=[{"file_id": "p"}])
        self.server.push_message("after the photo")
        self.assertEqual((await self.next_inbound(ch)).text, "after the photo")

    async def test_offline_backlog_is_dropped_on_start(self):
        for i in range(3):
            self.server.push_message(f"old {i}")
        ch = self.channel(drop_backlog_on_start=True)
        task = asyncio.create_task(self.next_inbound(ch))
        await until(lambda: self.server.calls_to("getUpdates"))
        await asyncio.sleep(0.1)
        self.server.push_message("fresh")
        self.assertEqual((await task).text, "fresh")

    async def test_backlog_is_kept_when_configured(self):
        self.server.push_message("old message")
        ch = self.channel(drop_backlog_on_start=False)
        self.assertEqual((await self.next_inbound(ch)).text, "old message")

    async def test_updates_are_not_delivered_twice(self):
        ch = self.channel()
        self.server.push_message("once")
        it = ch.incoming()
        self.assertEqual((await asyncio.wait_for(it.__anext__(), 2)).text, "once")
        await asyncio.sleep(0.2)
        self.assertTrue(ch._inbox.empty())

    async def test_polling_survives_network_errors(self):
        ch = self.channel()
        self.server.errors["getUpdates"] = [(500, {"ok": False, "description": "oops"})] * 2
        self.server.push_message("still works")
        self.assertEqual((await self.next_inbound(ch)).text, "still works")

    async def test_rejected_token_stops_polling_and_ends_incoming(self):
        ch = self.channel(token="999:WRONG")
        result = [x async for x in ch.incoming()]       # ends instead of hanging
        self.assertEqual(result, [])

    async def test_close_ends_incoming(self):
        ch = self.channel()
        it = ch.incoming()
        task = asyncio.create_task(it.__anext__())
        await asyncio.sleep(0.05)
        await ch.close()
        with self.assertRaises(StopAsyncIteration):
            await asyncio.wait_for(task, 1)


class Approvals(TelegramTestCase):
    async def test_approve_returns_the_option_and_cleans_up_the_message(self):
        ch = self.channel()
        task = await self.start_approval(ch)
        sent = [p for p in self.server.calls_to("sendMessage") if "reply_markup" in p][0]
        buttons = sent["reply_markup"]["inline_keyboard"][0]
        self.assertEqual([b["text"] for b in buttons], ["Approve", "Deny", "Edit"])
        self.assertEqual(buttons[0]["callback_data"], "abc12345:0")
        self.server.push_callback("abc12345:0")
        self.assertEqual(await asyncio.wait_for(task, 2), "Approve")
        self.assertTrue(await until(lambda: self.server.calls_to("editMessageText")))
        edit = self.server.calls_to("editMessageText")[0]
        self.assertIn("Decision: Approve", edit["text"])
        self.assertNotIn("reply_markup", edit)             # keyboard removed
        self.assertTrue(self.server.calls_to("answerCallbackQuery"))

    async def test_each_button_maps_to_its_option(self):
        ch = self.channel()          # ONE channel: two pollers on one bot would steal each other's updates
        for index, expected in enumerate(["Approve", "Deny", "Edit"]):
            with self.subTest(option=expected):
                task = await self.start_approval(ch, req_id=f"r{index}")
                self.server.push_callback(f"r{index}:{index}", cb_id=f"cb{index}")
                self.assertEqual(await asyncio.wait_for(task, 2), expected)

    async def test_a_strangers_button_press_is_ignored(self):
        ch = self.channel()
        task = await self.start_approval(ch)
        self.server.push_callback("abc12345:0", user=STRANGER, chat=STRANGER, cb_id="evil")
        await asyncio.sleep(0.2)
        self.assertFalse(task.done())
        self.assertEqual(self.server.calls_to("answerCallbackQuery"), [])
        self.server.push_callback("abc12345:1")
        self.assertEqual(await asyncio.wait_for(task, 2), "Deny")

    async def test_timeout_closes_the_message_and_late_taps_do_nothing(self):
        ch = self.channel()
        task = await self.start_approval(ch)
        with self.assertRaises(asyncio.TimeoutError):
            await asyncio.wait_for(task, 0.1)
        self.assertTrue(await until(lambda: self.server.calls_to("editMessageText")))
        self.assertIn("NOT taken", self.server.calls_to("editMessageText")[0]["text"])
        self.server.push_callback("abc12345:0", cb_id="late")
        self.assertTrue(await until(lambda: any(
            p.get("callback_query_id") == "late" for p in self.server.calls_to("answerCallbackQuery"))))
        late = [p for p in self.server.calls_to("answerCallbackQuery") if p["callback_query_id"] == "late"][0]
        self.assertIn("expired", late["text"])

    async def test_garbage_callback_data_is_answered_as_expired(self):
        ch = self.channel()
        task = await self.start_approval(ch)
        for data in ["", "nonsense", "abc12345:9", "abc12345:-1", "other:0"]:
            self.server.push_callback(data, cb_id=f"g-{data or 'empty'}")
        await asyncio.sleep(0.3)
        self.assertFalse(task.done())                       # none of them resolved it
        self.server.push_callback("abc12345:0")
        self.assertEqual(await asyncio.wait_for(task, 2), "Approve")

    async def test_two_requests_are_independent(self):
        ch = self.channel()
        first = asyncio.create_task(ch.request_approval(self.request("r1")))
        second = asyncio.create_task(ch.request_approval(self.request("r2")))
        await until(lambda: len(self.approval_messages()) == 2)
        self.server.push_callback("r2:1", cb_id="b")
        self.server.push_callback("r1:0", cb_id="a")
        self.assertEqual((await asyncio.wait_for(first, 2), await asyncio.wait_for(second, 2)), ("Approve", "Deny"))

    async def test_a_second_tap_on_a_decided_request_is_expired(self):
        ch = self.channel()
        task = await self.start_approval(ch)
        self.server.push_callback("abc12345:0", cb_id="one")
        await asyncio.wait_for(task, 2)
        self.server.push_callback("abc12345:1", cb_id="two")
        self.assertTrue(await until(lambda: any(
            p.get("callback_query_id") == "two" for p in self.server.calls_to("answerCallbackQuery"))))


class Discovery(TelegramTestCase):
    async def test_discover_chat_reports_who_messaged_the_bot(self):
        ch = self.channel()
        self.server.push_message("hi", user=777)
        found = await ch.discover_chat(timeout_s=3)
        self.assertEqual((found["chat_id"], found["first_name"]), (777, "Jacob"))

    async def test_discover_chat_gives_up_after_the_timeout(self):
        self.assertIsNone(await self.channel().discover_chat(timeout_s=0.1))


class Config(unittest.TestCase):
    def test_from_env(self):
        cfg = TelegramConfig.from_env({"ALFRED_TELEGRAM_TOKEN": "t", "ALFRED_TELEGRAM_CHAT_ID": "42"})
        self.assertEqual((cfg.token, cfg.chat_id), ("t", 42))

    def test_from_env_errors_are_specific(self):
        with self.assertRaises(ValueError) as cm:
            TelegramConfig.from_env({})
        self.assertIn("ALFRED_TELEGRAM_TOKEN", str(cm.exception))
        self.assertIn("ALFRED_TELEGRAM_CHAT_ID", str(cm.exception))
        with self.assertRaises(ValueError) as cm:
            TelegramConfig.from_env({"ALFRED_TELEGRAM_TOKEN": "t", "ALFRED_TELEGRAM_CHAT_ID": "me"})
        self.assertIn("number", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
