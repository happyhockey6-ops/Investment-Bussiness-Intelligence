"""Outbound-only Telegram transport. Errors crossing this boundary contain categories only."""

import json
import time
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener


class SendError(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class Sender:
    def __init__(self, token, *, open_request=None, clock=time.monotonic, sleep=time.sleep):
        self.token = token
        self.open = open_request or build_opener(NoRedirect()).open
        self.clock = clock
        self.sleep = sleep
        self.last = clock()

    def send(self, chat, message):
        payload = json.dumps(
            {
                "chat_id": chat,
                "text": message,
                "parse_mode": "HTML",
                "link_preview_options": {"is_disabled": True},
            }
        ).encode()
        request = Request(
            f"https://api.telegram.org/bot{self.token.get_secret_value()}/sendMessage",
            data=payload,
            headers={"Content-Type": "application/json"},
        )
        for attempt in range(3):
            delay = self.last + 1.1 - self.clock()
            if delay > 0:
                self.sleep(delay)
            self.last = self.clock()
            backoff = 2**attempt
            retry = False
            try:
                with self.open(request, timeout=15) as response:
                    if json.load(response).get("ok") is True:
                        return
                category = "invalid_response"
            except HTTPError as exc:
                category = f"http_{exc.code}"
                retry = exc.code == 429 or 500 <= exc.code < 600
                with exc:
                    if exc.code == 429:
                        try:
                            seconds = json.load(exc)["parameters"]["retry_after"]
                            backoff = max(backoff, min(60, int(seconds)))
                        except (ValueError, KeyError, TypeError, OSError):
                            pass
            except (OSError, HTTPException):
                category = "network"
                retry = True
            except (ValueError, TypeError, AttributeError):
                category = "invalid_response"
            if not retry or attempt == 2:
                raise SendError(category)
            self.sleep(backoff)
