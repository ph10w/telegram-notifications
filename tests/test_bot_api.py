import unittest
from http.client import HTTPSConnection, RemoteDisconnected
from io import BytesIO
from unittest.mock import Mock, call, patch
from urllib.error import HTTPError

from tg_api.bot_gateway import TelegramBotGateway
from tg_api.errors import TelegramApiError


class BotApiRetryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.gateway = TelegramBotGateway("test-token", -1002)

    async def test_send_message_retries_resets_during_https_setup(self) -> None:
        def reset_then_respond(connection):
            if connect.call_count < 3:
                raise ConnectionResetError("connection reset during TLS setup")
            connection.sock = Mock()
            body = b'{"ok": true, "result": {"message_id": 42}}'
            connection.sock.makefile.return_value = BytesIO(
                b"HTTP/1.1 200 OK\r\n"
                + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
                + body
            )

        with (
            patch.object(HTTPSConnection, "connect", autospec=True) as connect,
            patch("tg_api.bot_api.time.sleep") as sleep,
        ):
            connect.side_effect = reset_then_respond

            self.assertEqual(await self.gateway.send_target_message("Header"), 42)

        self.assertEqual(connect.call_count, 3)
        self.assertEqual(sleep.call_args_list, [call(1), call(2)])

    async def test_copy_message_does_not_replay_after_losing_response(self) -> None:
        with (
            patch.object(
                self.gateway._transport._opener, "open", side_effect=RemoteDisconnected
            ) as open_request,
            patch("tg_api.bot_api.time.sleep") as sleep,
        ):
            with self.assertRaisesRegex(TelegramApiError, "RemoteDisconnected"):
                await self.gateway.copy_relay_message(
                    123, 456, caption=None, entities=None, is_voice=True
                )

        open_request.assert_called_once()
        sleep.assert_not_called()

    async def test_polling_stops_after_two_retries(self) -> None:
        with (
            patch.object(
                self.gateway._transport._opener, "open", side_effect=TimeoutError
            ) as open_request,
            patch("tg_api.bot_api.time.sleep") as sleep,
        ):
            with self.assertRaisesRegex(TelegramApiError, "TimeoutError"):
                await self.gateway.poll_message_updates(123, 10)

        self.assertEqual(open_request.call_count, 3)
        self.assertEqual(sleep.call_args_list, [call(1), call(2)])

    async def test_caption_retry_accepts_already_applied_edit(self) -> None:
        error = HTTPError(
            "https://example.test", 400, "Bad Request", {},
            BytesIO(b'{"ok": false, "description": "Bad Request: message is not modified"}'),
        )
        with (
            patch.object(
                self.gateway._transport._opener, "open",
                side_effect=[RemoteDisconnected(), error],
            ) as open_request,
            patch("tg_api.bot_api.time.sleep") as sleep,
        ):
            await self.gateway.edit_target_caption(42, "Caption", None)

        self.assertEqual(open_request.call_count, 2)
        sleep.assert_called_once_with(1)

    async def test_bot_api_rejection_is_not_retried(self) -> None:
        error = HTTPError(
            "https://example.test", 403, "Forbidden", {},
            BytesIO(b'{"ok": false, "description": "Forbidden: bot was blocked"}'),
        )
        with (
            patch.object(
                self.gateway._transport._opener, "open", side_effect=error
            ) as open_request,
            patch("tg_api.bot_api.time.sleep") as sleep,
        ):
            with self.assertRaisesRegex(TelegramApiError, "Forbidden: bot was blocked"):
                await self.gateway.send_target_message("Header")

        open_request.assert_called_once()
        sleep.assert_not_called()
