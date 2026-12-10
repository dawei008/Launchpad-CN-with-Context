"""`AttachmentBodyCap`'s path regex: the chat and invoke entrances take member-sized request
bodies and sit behind the ASGI-level cap; no other route does."""

from app.services.attachment_body import _PATH


def test_path_regex_matches_the_chat_and_invoke_entrances():
    assert _PATH.fullmatch("/api/chat/abc123")
    assert _PATH.fullmatch("/api/agents/abc123/invoke")
    assert _PATH.fullmatch("/api/agents/abc123/invoke-stream")
    assert _PATH.fullmatch("/v1/agents/abc123/invoke")


def test_path_regex_does_not_match_other_routes():
    assert not _PATH.fullmatch("/api/agents")
    assert not _PATH.fullmatch("/api/agents/abc123")
    assert not _PATH.fullmatch("/api/knowledge-bases/KB1A2B3C4D5E/files")
