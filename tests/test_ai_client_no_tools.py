"""F-45: a request without tools carries no `tools` key, providers refuse an empty list."""

import json

from app.ai.client import AIClient
from tests.test_ai_client import (  # noqa: F401 - pytest fixtures
    GROQ_URL,
    MESSAGES,
    Provider,
    client,
    clock,
    provider,
)


async def test_empty_tool_list_is_not_sent(
    client: AIClient,  # noqa: F811
    provider: Provider,  # noqa: F811
) -> None:
    await client.complete(MESSAGES, [])

    [request] = provider.to(GROQ_URL)
    assert "tools" not in json.loads(request.content)
