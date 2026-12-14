"""Photo (contentType 7) handling for the Status adapter.

Photos used to be dropped silently (only contentType 1 was deliverable), caption included.
The gateway boundary (build_source / handle_message / observe) and the download are faked;
no backend, gateway or ~/.hermes state is touched. Run with the Hermes python (see README
"Tests").
"""
import asyncio
import os
import pathlib
import re
import sys
import types

sys.path.insert(0, os.path.expanduser(os.environ.get("HERMES_AGENT_DIR", "~/.hermes/hermes-agent")))
import hermes_bootstrap  # noqa: E402,F401  activates Hermes' isolated runtime (core deps)

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import status.adapter as ad  # noqa: E402
from gateway.platforms.base import MessageType  # noqa: E402

BOT = "0x04" + "c" * 128
USER = "0x04" + "a" * 128
GROUP = "11111111-2222-4333-8444-555555555555-" + USER
NOTE = "[A photo was attached but could not be downloaded.]"
URL1 = "https://localhost:39799/messages/images?messageId=0x1"
URL2 = "https://localhost:39799/messages/images?messageId=0x2"


async def _must_not_fetch(msg):
    raise AssertionError("an unaddressed photo must not be downloaded")


def make_adapter(fetch=_must_not_fetch):
    a = object.__new__(ad.StatusAdapter)
    a._bot_pubkey, a.assistant_name, a.media_port = BOT, "Jelly", 21406
    a._wake_re = re.compile(r"(?<!\w)@Jelly\b", re.IGNORECASE)
    a.events, a.observed = [], []
    a.build_source = lambda **fields: types.SimpleNamespace(profile=None, **fields)

    async def handle_message(event):
        a.events.append(event)

    a.handle_message = handle_message
    a._observe_group_message = (
        lambda chat_id, chat_name, profile, sender, sender_name, text, msg: a.observed.append(text))
    a._fetch_images = fetch
    return a


def photo(text="", *, mentioned=False, album="", url=URL1, msg_id="0x1"):
    return {"id": msg_id, "from": USER, "alias": "alice", "contentType": 7, "text": text,
            "mentioned": mentioned, "image": url, "albumId": album, "timestamp": 1797229326807}


def dispatch(a, msg, *, is_group=True):
    chat = {"id": GROUP if is_group else USER, "name": "Example group"}
    original = ad.group_agents.resolve_profile_name  # keep the test off status_agents.json
    ad.group_agents.resolve_profile_name = lambda *args, **kw: None
    try:
        asyncio.run(a._dispatch(chat, chat["id"], msg, is_group))
    finally:
        ad.group_agents.resolve_profile_name = original


def test_image_message_is_deliverable_even_without_caption():
    a = make_adapter()
    assert a._is_deliverable({"contentType": 7, "text": "", "from": USER})
    assert not a._is_deliverable({"contentType": 1, "text": "", "from": USER})
    assert not a._is_deliverable({"contentType": 2, "text": "sticker", "from": USER})
    assert not a._is_deliverable({"contentType": 7, "text": "", "from": BOT})


def test_media_url_is_rewritten_to_published_port():
    assert ad._media_fetch_url("https://localhost:39799/messages/images?messageId=0xab", 21406) == (
        "https://127.0.0.1:21406/messages/images?messageId=0xab")


def test_album_messages_merge_into_one():
    out = ad._group_albums([
        photo("", album="A", url=URL1, msg_id="0x1"),
        photo("hi", mentioned=True, album="A", url=URL2, msg_id="0x2"),
        {"id": "0x3", "from": USER, "contentType": 1, "text": "plain"},
    ])
    assert len(out) == 2
    assert out[0]["image"] == [URL1, URL2]
    assert out[0]["text"] == "hi" and out[0]["mentioned"] is True
    assert out[1]["id"] == "0x3"


def test_triggered_group_photo_dispatches_photo_event():
    # Regression: a captioned photo addressed to the bot never reached the agent.
    async def fetch(msg):
        return ["/c/a.jpg"], ["image/jpeg"], 0

    a = make_adapter(fetch)
    dispatch(a, photo(f"@{BOT} ", mentioned=True))  # caption is only the mention
    [event] = a.events
    assert event.message_type == MessageType.PHOTO
    assert event.media_urls == ["/c/a.jpg"] and event.media_types == ["image/jpeg"]


def test_failed_download_still_dispatches_caption_with_note():
    async def fetch(msg):
        return [], [], 1

    a = make_adapter(fetch)
    dispatch(a, photo(f"@{BOT} read this", mentioned=True))
    [event] = a.events
    assert event.message_type == MessageType.TEXT
    assert "read this" in event.text and event.text.endswith(NOTE)


def test_untriggered_group_photo_is_observed_not_fetched():
    a = make_adapter()
    dispatch(a, photo("look"))
    assert a.observed == ["[photo] look"] and a.events == []


def test_dm_photo_dispatches_photo_event():
    async def fetch(msg):
        return ["/c/b.png"], ["image/png"], 0

    a = make_adapter(fetch)
    dispatch(a, photo("what is this?"), is_group=False)
    [event] = a.events
    assert event.message_type == MessageType.PHOTO and event.text == "what is this?"
    assert event.media_urls == ["/c/b.png"]


def test_unreachable_media_server_counts_as_failure_without_raising():
    a = object.__new__(ad.StatusAdapter)
    a.media_port = 9  # discard port: nothing listens, the connection is refused
    paths, types_, failures = asyncio.run(ad.StatusAdapter._fetch_images(a, photo(url=URL1)))
    assert (paths, types_, failures) == ([], [], 1)


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("PASS", name)
