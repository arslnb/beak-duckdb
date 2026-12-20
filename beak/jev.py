"""TypeSafe Jev choice batches. Only validated decisions leave this module."""

import json
import math
import os
import threading
from datetime import UTC, datetime
from http.client import HTTPException, HTTPSConnection
from io import BytesIO
from time import monotonic, sleep
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, build_opener, getproxies

MODEL = "jev-1.16.0"
ENDPOINT = "https://api.typesafe.ai/v1/systemone"
# https://typesafe.ai/pricing — 50% off this release through Dec 31 UTC.
PROMO_END = datetime(2027, 1, 1, tzinfo=UTC)


def price_per_million(now: datetime) -> float:
    return 0.021 if now < PROMO_END else 0.042


class JevError(RuntimeError):
    """Safe to display to the caller, without headers or provider response bodies."""


def _probability(value):
    return type(value) in (int, float) and 0 <= value <= 1


def _valid_choice(answer, options):
    if not isinstance(answer, dict) or answer.get("type") != "choice":
        return False
    probs = answer.get("probabilities")
    choice = answer.get("choice")
    return (
        isinstance(probs, dict)
        and probs.keys() == options.keys()
        and isinstance(choice, str)
        and choice in options
        and all(_probability(p) for p in probs.values())
        and math.isclose(sum(probs.values()), 1, abs_tol=0.005)
        and probs[choice] == max(probs.values())
        and _probability(answer.get("confidence"))
    )


class _Session:
    """One fixed-origin TLS connection per worker. No state or answers are shared."""

    def __init__(self):
        self.connection = None
        self.last_used = 0

    def close(self):
        if self.connection is not None:
            self.connection.close()
            self.connection = None

    def __del__(self):
        self.close()

    def open(self, req, timeout):
        if req.full_url != ENDPOINT:
            raise ValueError("Unexpected Jev endpoint")
        url = urlsplit(ENDPOINT)
        if self.connection is None or monotonic() - self.last_used > 10:
            self.close()
            self.connection = HTTPSConnection(url.hostname, timeout=timeout)
        try:
            self.connection.request("POST", url.path, req.data, dict(req.header_items()))
            with self.connection.getresponse() as response:
                body = response.read()
                if response.status != 200:
                    raise HTTPError(ENDPOINT, response.status, "Jev", response.headers, None)
                self.last_used = monotonic()
                return BytesIO(body)
        except Exception:
            self.close()
            raise


_worker = threading.local()


def _opener():
    if not hasattr(_worker, "session"):
        _worker.session = _Session()
    return _worker.session


class JevClient:
    batch_planning = True

    def __init__(self, api_key: str | None = None, *, capacity_retries: int = 3):
        self.capacity_retries = capacity_retries
        self._key = (os.getenv("TYPESAFE_API_KEY") if api_key is None else api_key) or ""
        self._proxy = build_opener() if getproxies().get("https") else None
        self._calls = self._input = self._output = 0
        self._cost = 0.0

    @property
    def _opener(self):
        # A planner may be constructed in the server thread and used by a worker.
        return self._proxy or _opener()

    @property
    def configured(self):
        return bool(self._key.strip())

    @property
    def usage(self):
        return {
            "model": MODEL,
            "calls": self._calls,
            "input_tokens": self._input,
            "output_tokens": self._output,
            "cost_usd": round(self._cost, 12),
        }

    def decide(self, state: str, questions: dict[str, tuple[str, dict[str, str]]]) -> dict:
        if not self.configured:
            raise JevError("Set TYPESAFE_API_KEY and restart Beak to use Jev.")
        payload = {
            "model": MODEL,
            "state": state,
            "questions": {
                name: {"type": "choice", "instructions": prompt, "criteria": options}
                for name, (prompt, options) in questions.items()
            },
        }
        req = Request(ENDPOINT, json.dumps(payload).encode(), {"Content-Type": "application/json"})
        req.add_unredirected_header("Authorization", f"Bearer {self._key.strip()}")
        data = self._request(req)

        if not isinstance(data, dict) or data.get("model") != MODEL:
            raise JevError(f"Expected a response from {MODEL}.")
        usage = data.get("usage")
        if not isinstance(usage, dict) or not all(
            type(usage.get(k)) is int and usage[k] >= 0 for k in ("input_tokens", "output_tokens")
        ):
            raise JevError("Jev did not return valid token counts.")
        self._calls += 1
        self._input += usage["input_tokens"]
        self._output += usage["output_tokens"]
        self._cost += usage["input_tokens"] * price_per_million(datetime.now(UTC)) / 1_000_000
        answers = data.get("answers")
        if not (
            isinstance(answers, dict)
            and answers.keys() == questions.keys()
            and all(_valid_choice(answers[k], options) for k, (_, options) in questions.items())
        ):
            raise JevError("Jev returned incomplete or invalid choices.")
        return answers

    def _request(self, req):
        # Only retry explicit capacity rejections. A timed-out request could be billed.
        for attempt in range(self.capacity_retries + 1):
            try:
                with self._opener.open(req, timeout=15) as response:
                    return json.load(response)
            except HTTPError as e:
                e.close()
                if e.code == 402:
                    raise JevError(
                        "TypeSafe requires payment (HTTP 402). Check the account balance and spending limits."
                    ) from None
                if e.code in (401, 403):
                    raise JevError("Jev denied access. Check TYPESAFE_API_KEY.") from None
                if e.code in (429, 503, 529):
                    delay = e.headers.get("Retry-After", str(min(60, 2**attempt)))
                    if attempt < self.capacity_retries and delay.isdecimal() and int(delay) <= 60:
                        sleep(int(delay))
                        continue
                    raise JevError("Jev is busy. Try again shortly.") from None
                raise JevError(f"Jev request failed (HTTP {e.code}).") from None
            except (OSError, HTTPException):
                raise JevError("Could not reach Jev. Check the connection and retry.") from None
            except ValueError:
                raise JevError("Invalid Jev request or response.") from None
