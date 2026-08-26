from __future__ import annotations

import asyncio
import random
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import httpx


class ProviderContractError(ValueError):
    pass


def _retry_delay(response: httpx.Response | None, attempt: int) -> float:
    if response is not None:
        retry_after = response.headers.get("Retry-After")
        if retry_after:
            try:
                return min(float(retry_after), 10.0)
            except ValueError:
                try:
                    retry_at = parsedate_to_datetime(retry_after)
                    return max(
                        0.0,
                        min((retry_at - datetime.now(timezone.utc)).total_seconds(), 10.0),
                    )
                except (TypeError, ValueError):
                    pass
    return min(0.25 * (2 ** attempt) + random.uniform(0, 0.1), 2.0)


async def request_with_retry(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    attempts: int = 3,
    **kwargs,
) -> httpx.Response:
    last_error: Exception | None = None
    for attempt in range(attempts):
        response: httpx.Response | None = None
        try:
            response = await client.request(method, url, **kwargs)
            if response.status_code not in {429, 500, 502, 503, 504}:
                response.raise_for_status()
                return response
            last_error = httpx.HTTPStatusError(
                f"retryable provider response {response.status_code}",
                request=response.request,
                response=response,
            )
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            last_error = exc
        if attempt + 1 < attempts:
            await asyncio.sleep(_retry_delay(response, attempt))
    assert last_error is not None
    raise last_error