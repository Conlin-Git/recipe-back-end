import json

import pytest

from app.core.responses import EnvelopeMiddleware


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "mime", "body", "wrapped"), [
    (200, "application/json", b'{"value":123}', True),
    (201, "application/json; charset=utf-8", b'["created"]', True),
    (200, "text/event-stream", b'data: [DONE]\n\n', False),
    (404, "application/json", b'{"code":404}', False),
    (204, "", b"", False),
])
async def test_chunked_envelope_preserves_headers_and_streams_the_first_chunk(status, mime, body, wrapped):
    sent = []

    async def send(message):
        sent.append(message)

    async def inner(scope, receive, transmit):
        await transmit({"type": "http.response.start", "status": status, "headers": [
            (b"content-type", mime.encode()), (b"content-length", str(len(body)).encode()),
            (b"set-cookie", b"session=fixture"),
        ]})
        await transmit({"type": "http.response.body", "body": body[:3], "more_body": True})
        assert len(sent) == 2
        await transmit({"type": "http.response.body", "body": body[3:]})

    await EnvelopeMiddleware(inner)({"type": "http", "path": "/api/v1/test"}, None, send)
    result = b"".join(part["body"] for part in sent[1:])
    headers = dict(sent[0]["headers"])
    assert int(headers[b"content-length"]) == len(result)
    assert headers[b"set-cookie"] == b"session=fixture"
    if wrapped:
        assert json.loads(result) == {"code": 0, "data": json.loads(body), "msg": ""}
    else:
        assert result == body
