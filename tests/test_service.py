from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from telethon import errors, types, utils
from telethon.tl.types import messages

from tgsearch_mcp.config import Config
from tgsearch_mcp.errors import TgSearchError
from tgsearch_mcp.index import MessageIndex
from tgsearch_mcp.telegram import TelegramService


def make_channel(**kwargs):
    defaults = dict(
        id=111,
        title="Quant Channel",
        photo=types.ChatPhotoEmpty(),
        date=datetime(2024, 1, 1, tzinfo=timezone.utc),
        username="quant",
        access_hash=99,
    )
    defaults.update(kwargs)
    return types.Channel(**defaults)


def make_user(**kwargs):
    defaults = dict(id=555, first_name="Bob", access_hash=7)
    defaults.update(kwargs)
    return types.User(**defaults)


def make_message(msg_id, text="hello", **kwargs):
    defaults = dict(
        id=msg_id,
        peer_id=types.PeerChannel(111),
        date=datetime(2025, 1, 1, tzinfo=timezone.utc),
        message=text,
        from_id=types.PeerUser(555),
    )
    defaults.update(kwargs)
    return types.Message(**defaults)


def collection(msg_list, channel=None, user=None):
    return messages.Messages(
        messages=list(msg_list),
        topics=[],
        chats=[channel] if channel else [],
        users=[user] if user else [],
    )


class FakeService(TelegramService):
    """TelegramService with the network layer replaced by canned responses."""

    def __init__(self, index, entity, responses=None):
        super().__init__(Config(api_id=1, api_hash="hash"), index=index)
        self.entity = entity
        self.responses = list(responses or [])
        self.calls = 0

    async def resolve(self, ref, refresh=False):
        return self.entity

    async def _run(self, factory, timeout=None):
        self.calls += 1
        if not self.responses:
            raise AssertionError("unexpected Telegram call")
        item = self.responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


@pytest.fixture
def index(tmp_path):
    idx = MessageIndex(tmp_path / "i.sqlite3")
    yield idx
    idx.close()


async def test_search_messages_maps_entries_and_sender(index):
    channel = make_channel()
    user = make_user()
    response = collection(
        [make_message(2, "sharpe ratio 2"), make_message(1, "sharpe ratio 1")],
        channel=channel,
        user=user,
    )
    service = FakeService(index, channel, [response])

    result = await service.search_messages("@quant", "sharpe", limit=20)

    assert result["ok"] is True
    assert result["query"] == "sharpe"
    assert result["returned"] == 2
    assert result["order"] == "newest_first"
    first = result["messages"][0]
    assert first["id"] == 2
    assert first["sender"] == "Bob"
    assert first["link"] == "https://t.me/quant/2"
    assert "next_offset_id" not in result


async def test_search_messages_requires_query_or_filter(index):
    service = FakeService(index, make_channel(), [])
    with pytest.raises(TgSearchError) as excinfo:
        await service.search_messages("@quant", "")
    assert excinfo.value.code == "invalid_argument"


async def test_search_messages_rejects_unknown_kind(index):
    service = FakeService(index, make_channel(), [])
    with pytest.raises(TgSearchError) as excinfo:
        await service.search_messages("@quant", "x", kind="stickers")
    assert excinfo.value.code == "invalid_argument"


async def test_get_messages_by_ids_keeps_order(index):
    channel = make_channel()
    user = make_user()
    service = FakeService(
        index,
        channel,
        [[make_message(5, "five"), make_message(4, "four")], user],
    )

    result = await service.get_messages("@quant", ids=[4, 5])

    assert result["ok"] is True
    assert [message["id"] for message in result["messages"]] == [4, 5]
    assert result["requested_ids"] == [4, 5]
    assert result["messages"][0]["sender"] == "Bob"


async def test_get_messages_rejects_mixed_cursors(index):
    service = FakeService(index, make_channel(), [])
    with pytest.raises(TgSearchError) as excinfo:
        await service.get_messages("@quant", before_id=1, around_id=2)
    assert excinfo.value.code == "invalid_argument"


async def test_index_chat_then_incremental_update(index):
    channel = make_channel()
    user = make_user()
    first = FakeService(
        index,
        channel,
        [collection([make_message(3, "third"), make_message(2, "second"), make_message(1, "first")], channel, user)],
    )

    result = await first.index_chat("@quant", limit=10)

    assert result["ok"] is True
    assert result["scanned"] == 3
    assert result["upserted"] == 3
    assert result["indexed_total"] == 3
    assert index.last_msg_id(utils.get_peer_id(channel)) == 3
    assert len(index.search("second")) == 1

    second = FakeService(index, channel, [collection([make_message(4, "fourth")], channel, user)])
    result = await second.index_chat("@quant", limit=10)

    assert result["upserted"] == 1
    assert result["since_id"] == 3
    assert result["indexed_total"] == 4


async def test_index_search_without_chat_uses_local_index(index):
    channel = make_channel()
    index.upsert_chat(-100111, "Quant Channel", "quant", "channel")
    index.upsert_messages(
        [
            dict(
                chat_id=-100111,
                msg_id=1,
                date=1735689600,
                sender_id=None,
                sender_name=None,
                text="sharpe ratio explained",
                has_media=0,
                topic_id=None,
            )
        ]
    )
    service = FakeService(index, channel, [])

    result = await service.index_search("sharpe")

    assert result["ok"] is True
    assert result["returned"] == 1
    assert result["results"][0]["link"] == "https://t.me/quant/1"
    assert result["index"]["messages"] == 1


class FakeDialogsService(FakeService):
    def __init__(self, index, entity, responses=None, dialogs=None):
        super().__init__(index, entity, responses)
        self._fake_dialogs = dialogs or []

    async def dialogs(self, refresh=False):
        return self._fake_dialogs


class FakeDialog:
    def __init__(self, entity, date=None, unread_count=0):
        self.entity = entity
        self.id = utils.get_peer_id(entity)
        self.date = date or datetime(2025, 1, 1, tzinfo=timezone.utc)
        self.unread_count = unread_count


async def test_find_chats_scope_public_requires_query(index):
    channel = make_channel()
    service = FakeDialogsService(index, channel, [], dialogs=[(FakeDialog(channel), False)])

    result = await service.find_chats("", scope="public")

    assert result["chats"] == []
    assert "non-empty query" in result["note"]


async def test_find_chats_scope_public_adds_non_member_channels(index):
    channel = make_channel()
    found = types.contacts.Found(
        my_results=[],
        results=[channel],
        chats=[channel],
        users=[],
    )
    service = FakeDialogsService(index, channel, [found], dialogs=[])

    result = await service.find_chats("quant", scope="public")

    assert result["count"] == 1
    assert result["chats"][0]["source"] == "public"
    assert result["chats"][0]["is_member"] is False


async def test_find_chats_scope_dialogs_matches_title(index):
    channel = make_channel()
    service = FakeDialogsService(
        index, channel, [], dialogs=[(FakeDialog(channel, unread_count=3), False)]
    )

    result = await service.find_chats("quant", scope="dialogs")

    assert result["count"] == 1
    assert result["chats"][0]["ref"] == "@quant"
    assert result["chats"][0]["unread"] == 3
    assert result["chats"][0]["source"] == "dialogs"


async def test_find_chats_scope_dialogs_filters_out_non_matches(index):
    channel = make_channel()
    service = FakeDialogsService(index, channel, [], dialogs=[(FakeDialog(channel), False)])

    result = await service.find_chats("bitcoin", scope="dialogs")

    assert result["chats"] == []
    assert "No chats matched" in result["note"]


async def test_find_chats_exposes_activity_and_filters_quiet_chats(index):
    channel = make_channel()
    quiet = make_channel(id=222, title="Quiet", username="quiet")
    now = datetime.now(timezone.utc)
    service = FakeDialogsService(
        index,
        channel,
        [],
        dialogs=[
            (FakeDialog(channel, date=now - timedelta(days=1)), False),
            (FakeDialog(quiet, date=now - timedelta(days=120)), False),
        ],
    )

    active = await service.find_chats("", scope="dialogs", active_within_days=30)
    assert [chat["ref"] for chat in active["chats"]] == ["@quant"]
    assert active["chats"][0]["last_message_date"]
    assert active["active_within_days"] == 30

    recent = await service.find_chats("", scope="dialogs", sort="activity")
    assert [chat["ref"] for chat in recent["chats"]] == ["@quant", "@quiet"]
    assert recent["sort"] == "activity"


async def test_find_chats_rejects_unknown_sort(index):
    service = FakeDialogsService(index, make_channel(), [], dialogs=[])
    with pytest.raises(TgSearchError) as excinfo:
        await service.find_chats("", sort="newest")
    assert excinfo.value.code == "invalid_argument"


async def test_chat_members_lists_supergroup_participants(index):
    channel = make_channel()
    user = make_user()
    creator = make_user(id=777, first_name="Alice", username="alice")
    participants = types.channels.ChannelParticipants(
        count=2,
        participants=[
            types.ChannelParticipant(user_id=555, date=None),
            types.ChannelParticipantCreator(user_id=777, admin_rights=types.ChatAdminRights()),
        ],
        chats=[],
        users=[user, creator],
    )
    service = FakeService(index, channel, [participants])

    result = await service.chat_members("@quant", limit=10)

    assert result["ok"] is True
    assert result["count"] == 2
    assert result["total"] == 2
    assert result["members"][0]["name"] == "Bob"
    assert "role" not in result["members"][0]
    assert result["members"][1]["role"] == "creator"
    assert result["members"][1]["username"] == "alice"
    assert "next_offset" not in result


async def test_chat_members_reports_hidden_list(index):
    service = FailingService(
        index, make_channel(), errors.ChatAdminRequiredError(request=None)
    )

    result = await service.chat_members("@quant")

    assert result["ok"] is True
    assert result["participants_hidden"] is True
    assert result["members"] == []


class FakeFullChat:
    """Minimal stand-in for messages.ChatFull responses."""

    def __init__(self, participants, users=None):
        self.full_chat = SimpleNamespace(participants=participants)
        self.users = users or []
        self.chats = []


class FailingService(FakeService):
    def __init__(self, index, entity, exc):
        super().__init__(index, entity, [])
        self.exc = exc

    async def _run(self, factory, timeout=None):
        raise self.exc


async def test_chat_members_lists_basic_group(index):
    group = types.Chat(
        id=222,
        title="Team",
        photo=types.ChatPhotoEmpty(),
        participants_count=2,
        date=None,
        version=1,
    )
    full = FakeFullChat(
        types.ChatParticipants(
            chat_id=222,
            participants=[
                types.ChatParticipant(user_id=555, inviter_id=777, date=None),
                types.ChatParticipantCreator(user_id=777),
            ],
            version=1,
        ),
        users=[make_user(), make_user(id=777, first_name="Alice")],
    )
    service = FakeService(index, group, [full])

    result = await service.chat_members("222", query="bob")

    assert result["total"] == 1
    assert result["members"] == [{"user_id": 555, "name": "Bob"}]


async def test_list_contacts_filters_and_hides_phones(index):
    user = make_user(phone="+10000000000", username="bobby")

    service = FakeService(
        index,
        make_channel(),
        [
            types.contacts.Contacts(
                contacts=[types.Contact(user_id=555, mutual=False)],
                saved_count=1,
                users=[user],
            )
        ],
    )
    result = await service.list_contacts(query="bob")
    assert result["total"] == 1
    assert result["contacts"][0]["name"] == "Bob"
    assert "phone" not in result["contacts"][0]

    with_phones = FakeService(
        index,
        make_channel(),
        [types.contacts.Contacts(contacts=[], saved_count=1, users=[user])],
    )
    result = await with_phones.list_contacts(include_phones=True)
    assert result["contacts"][0]["phone"] == "+10000000000"


async def test_index_search_relaxes_to_or_and_reports_it(index):
    index.upsert_messages(
        [
            dict(
                chat_id=-100111,
                msg_id=1,
                date=1735689600,
                sender_id=None,
                sender_name=None,
                text="alpha beta",
                has_media=0,
                topic_id=None,
            )
        ]
    )
    service = FakeService(index, make_channel(), [])

    result = await service.index_search("alpha gamma")

    assert result["relaxed"] is True
    assert result["returned"] == 1
    assert "OR-matched" in result["note"]


class OfflineService(FakeService):
    async def resolve(self, ref, refresh=False):
        raise RuntimeError("offline")


async def test_index_search_filters_by_chats_offline(index):
    index.upsert_chat(-100111, "A", "a", "channel")
    index.upsert_chat(-100222, "B", "b", "channel")
    rows = [
        dict(
            chat_id=chat,
            msg_id=1,
            date=1735689600,
            sender_id=None,
            sender_name=None,
            text="needle",
            has_media=0,
            topic_id=None,
        )
        for chat in (-100111, -100222)
    ]
    index.upsert_messages(rows)
    service = OfflineService(index, make_channel(), [])

    result = await service.index_search("needle", chats=["-100222", "missing"])

    assert [item["chat_id"] for item in result["results"]] == [-100222]
    assert result["unresolved_chats"] == ["missing"]
    assert "chat" not in result


async def test_index_search_rejects_unknown_chats(index):
    service = OfflineService(index, make_channel(), [])
    with pytest.raises(TgSearchError) as excinfo:
        await service.index_search("needle", chats=["telegram"])
    assert excinfo.value.code == "chat_not_found"


def messages_desc(*ids, prefix="m"):
    return [make_message(msg_id, f"{prefix}{msg_id}") for msg_id in ids]


async def test_index_chat_backfills_history_across_calls(index):
    channel = make_channel()
    first = FakeService(
        index,
        channel,
        [
            collection(messages_desc(*range(250, 150, -1)), channel),
            collection(messages_desc(*range(150, 130, -1)), channel),
        ],
    )

    result = await first.index_chat("@quant", limit=120)

    assert result["backfill"]["done"] is False
    assert result["indexed_total"] == 120
    assert result["state"]["backfill_offset_id"] == 131

    second = FakeService(
        index,
        channel,
        [
            collection(messages_desc(*range(130, 30, -1)), channel),
            collection(messages_desc(*range(30, 0, -1)), channel),
        ],
    )
    result = await second.index_chat("@quant", limit=200, direction="older")

    assert result["backfill"]["done"] is True
    assert result["indexed_total"] == 250
    assert index.count_chat(utils.get_peer_id(channel)) == 250
    assert index.search("m250")
    assert index.search("m1")


async def test_index_chat_resumes_after_flood_wait_without_gaps(index):
    channel = make_channel()
    peer_id = utils.get_peer_id(channel)
    first = FakeService(
        index, channel, [collection(messages_desc(*range(10, 5, -1)), channel)]
    )
    result = await first.index_chat("@quant", limit=5)
    assert result["scanned"] == 5
    assert result["state"]["backfill_offset_id"] == 6
    assert result["backfill"]["done"] is False

    waiting = FakeService(
        index,
        channel,
        [errors.FloodWaitError(request=None, capture=30)],
    )
    result = await waiting.index_chat("@quant", limit=10)
    assert result["stopped"] == {"reason": "flood_wait", "retry_after": 30}
    assert result["state"]["backfill_offset_id"] == 6
    assert index.count_chat(peer_id) == 5

    resumed = FakeService(
        index, channel, [collection(messages_desc(*range(5, 0, -1)), channel)]
    )
    result = await resumed.index_chat("@quant", limit=10, direction="older")
    assert result["backfill"]["done"] is True
    assert result["indexed_total"] == 10
    assert index.count_chat(peer_id) == 10
    for msg_id in range(1, 11):
        assert index.search(f"m{msg_id}", chat_id=peer_id)


async def test_index_chat_forward_backlog_pages_without_skipping(index):
    channel = make_channel()
    peer_id = utils.get_peer_id(channel)
    initial = FakeService(
        index, channel, [collection(messages_desc(*range(10, 0, -1)), channel)]
    )
    result = await initial.index_chat("@quant", limit=20)
    assert result["backfill"]["done"] is True

    first = FakeService(
        index, channel, [collection(messages_desc(*range(35, 25, -1)), channel)]
    )
    result = await first.index_chat("@quant", limit=10, direction="new")
    assert result["state"]["newest_msg_id"] == 35
    assert result["backfill"]["done"] is True
    assert result["state"]["forward_offset_id"] == 26

    second = FakeService(
        index, channel, [collection(messages_desc(*range(25, 15, -1)), channel)]
    )
    result = await second.index_chat("@quant", limit=10, direction="new")
    assert result["state"]["forward_offset_id"] == 16

    third = FakeService(
        index, channel, [collection(messages_desc(*range(15, 10, -1)), channel)]
    )
    result = await third.index_chat("@quant", limit=10, direction="new")
    assert result["state"]["forward_offset_id"] == 0
    assert result["indexed_total"] == 35
    assert index.count_chat(peer_id) == 35
    assert index.search("m15", chat_id=peer_id)
    assert index.search("m11", chat_id=peer_id)


async def test_index_search_warns_about_partial_backfill(index):
    channel = make_channel()
    peer_id = utils.get_peer_id(channel)
    partial = FakeService(
        index,
        channel,
        [
            collection(messages_desc(5, 4, prefix="needle"), channel),
            collection(messages_desc(3, 2, prefix="needle"), channel),
            collection(messages_desc(1, prefix="needle"), channel),
        ],
    )
    await partial.index_chat("@quant", limit=2)
    result = await partial.index_search("needle")
    assert result["partial_index"] is True
    assert result["partial_chats"][0]["chat_id"] == peer_id

    await partial.index_chat("@quant", limit=2, direction="older")
    result = await partial.index_search("needle")
    assert result["partial_index"] is True

    await partial.index_chat("@quant", limit=2, direction="older")
    result = await partial.index_search("needle")
    assert "partial_index" not in result
    assert result["returned"] == 5


async def test_index_status_reports_partial_and_complete_chats(index):
    channel = make_channel()
    partial = FakeService(
        index, channel, [collection(messages_desc(5, 4), channel)]
    )
    await partial.index_chat("@quant", limit=2)

    channel2 = make_channel(id=222, username="done", title="Done Channel")
    complete = FakeService(
        index, channel2, [collection(messages_desc(2, 1), channel2)]
    )
    await complete.index_chat("@done", limit=10)

    service = OfflineService(index, make_channel(), [])
    status = await service.index_status()
    assert status["summary"] == {"chats": 2, "complete": 1, "partial": 1, "stale": 0}
    by_chat = {item["chat_id"]: item for item in status["chats"]}
    assert by_chat[utils.get_peer_id(channel)]["partial"] is True
    assert by_chat[utils.get_peer_id(channel2)]["backfill_done"] is True

    incomplete = await service.index_status(only_incomplete=True)
    assert [item["chat_id"] for item in incomplete["chats"]] == [
        utils.get_peer_id(channel)
    ]
    single = await service.index_status(chat="@quant")
    assert single["returned"] == 1
    assert single["chats"][0]["username"] == "quant"


async def test_index_dialogs_bulk_backfill_and_filters(index):
    channel = make_channel()
    channel2 = make_channel(id=222, username="quant2", title="Second")
    archived = make_channel(id=333, username="arch", title="Archived")
    dialogs = [
        (FakeDialog(channel), False),
        (FakeDialog(channel2), False),
        (FakeDialog(archived), True),
    ]
    service = FakeDialogsService(
        index,
        channel,
        [
            collection(messages_desc(3, 2), channel),
            collection(messages_desc(3, 2), channel2),
        ],
        dialogs=dialogs,
    )
    result = await service.index_dialogs(
        exclude_archived=True, per_chat_limit=2, total_limit=10
    )
    assert result["chats_considered"] == 2
    assert result["chats_touched"] == 2
    assert result["scanned"] == 4
    assert {item["chat_id"] for item in result["partial_chats"]} == {
        utils.get_peer_id(channel),
        utils.get_peer_id(channel2),
    }
    assert index.count_chat(utils.get_peer_id(archived)) == 0

    resume = FakeDialogsService(
        index,
        channel,
        [
            collection(messages_desc(1), channel),
            collection(messages_desc(1), channel2),
        ],
        dialogs=dialogs,
    )
    result = await resume.index_dialogs(
        kinds=["supergroup"],
        exclude_archived=True,
        per_chat_limit=2,
        total_limit=10,
        direction="older",
    )
    assert result["partial_chats"] == []
    assert result["summary"]["complete"] == 2
    assert result["summary"]["partial"] == 0
    assert index.count_chat(utils.get_peer_id(channel)) == 3
    assert index.count_chat(utils.get_peer_id(channel2)) == 3


async def test_index_dialogs_stops_on_flood_wait(index):
    channel = make_channel()
    channel2 = make_channel(id=222, username="quant2", title="Second")
    dialogs = [(FakeDialog(channel), False), (FakeDialog(channel2), False)]
    service = FakeDialogsService(
        index,
        channel,
        [
            collection(messages_desc(3, 2), channel),
            errors.FloodWaitError(request=None, capture=45),
        ],
        dialogs=dialogs,
    )
    result = await service.index_dialogs(per_chat_limit=2, total_limit=10, direction="older")
    assert result["stopped"] == {"reason": "flood_wait", "retry_after": 45}
    assert result["chats_touched"] == 2
    assert index.count_chat(utils.get_peer_id(channel)) == 2
    assert index.count_chat(utils.get_peer_id(channel2)) == 0

    resumed = FakeDialogsService(
        index,
        channel,
        [
            collection(messages_desc(1), channel),
            collection(messages_desc(3, 2), channel2),
        ],
        dialogs=dialogs,
    )
    result = await resumed.index_dialogs(
        per_chat_limit=2, total_limit=10, direction="older"
    )
    assert "stopped" not in result
    assert index.count_chat(utils.get_peer_id(channel)) == 3
    assert index.count_chat(utils.get_peer_id(channel2)) == 2


async def test_index_chat_rejects_unknown_direction(index):
    service = FakeService(index, make_channel(), [])
    with pytest.raises(TgSearchError) as excinfo:
        await service.index_chat("@quant", direction="sideways")
    assert excinfo.value.code == "invalid_argument"
