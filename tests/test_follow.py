"""Exercise group permissions and Pixiv follow requests without AstrBot or credentials."""

import importlib.util
import logging
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, Mock, patch


def load_plugin():
    def stub(name, **attrs):
        module = types.ModuleType(name)
        vars(module).update(attrs)
        return module

    def decorate(*args, **kwargs):
        return lambda fn: fn

    class Star:
        def __init__(self, context):
            self.context = context

    modules = [
        stub("astrbot.api", AstrBotConfig=dict, logger=logging.getLogger("pixiv.test")),
        stub("astrbot.api.event", AstrMessageEvent=object, MessageChain=list, filter=types.SimpleNamespace(
            command=decorate, event_message_type=decorate,
            EventMessageType=types.SimpleNamespace(ALL=None),
        )),
        stub("astrbot.api.message_components", Image=object, Plain=str),
        stub("astrbot.api.star", Star=Star, StarTools=object, Context=object),
        stub("astrbot.core.star.filter.command", GreedyStr=str),
    ]
    spec = importlib.util.spec_from_file_location("pixiv_test_plugin", Path(__file__).parents[1] / "main.py")
    plugin = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {**{module.__name__: module for module in modules}, spec.name: plugin}):
        spec.loader.exec_module(plugin)
    return plugin


plugin = load_plugin()


class FollowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.plugin = plugin.PixivPlugin(None, {"extra_uids": "42"})
        self.plugin.client = types.SimpleNamespace(follow_author=AsyncMock(return_value=None))
        self.follow = self.plugin.client.follow_author

    @staticmethod
    def event(group="123", platform="aiocqhttp", bot_admin=False, role="member"):
        return types.SimpleNamespace(
            get_group_id=lambda: group,
            get_sender_id=lambda: "456",
            get_self_id=lambda: "789",
            get_platform_name=lambda: platform,
            is_admin=lambda: bot_admin,
            bot=types.SimpleNamespace(call_action=AsyncMock(return_value={"role": role})),
            get_group=AsyncMock(return_value=None),
            send=AsyncMock(),
        )

    async def test_rejects_member_and_private_chat_by_default(self):
        member = self.event()
        private = self.event(group="", bot_admin=True)
        await self.plugin.pixiv_follow(member, "100")
        await self.plugin.pixiv_follow(private, "100")
        self.follow.assert_not_awaited()
        self.assertIn("只有", member.send.await_args.args[0][0])
        self.assertIn("群聊", private.send.await_args.args[0][0])

    async def test_onebot_admin_and_owner_can_follow_from_different_groups(self):
        for group_id, role in (("123", "admin"), ("888", "owner")):
            event = self.event(group=group_id, role=role)
            await self.plugin.pixiv_follow(event, "https://www.pixiv.net/en/users/123456?ref=test")
            event.bot.call_action.assert_awaited_once_with(
                "get_group_member_info", group_id=int(group_id), user_id=456, no_cache=True, self_id="789",
            )
            self.assertIn("公开关注作者 123456", event.send.await_args.args[0][0])
        self.assertEqual(self.follow.await_count, 2)
        self.assertEqual(self.plugin.config["extra_uids"], "42")

    async def test_bot_admin_and_disabled_permission_do_not_query_group(self):
        admin = self.event(bot_admin=True)
        await self.plugin.pixiv_follow(admin, "100")
        self.plugin.config["follow_admin_only"] = False
        member = self.event()
        await self.plugin.pixiv_follow(member, "101")
        admin.bot.call_action.assert_not_awaited()
        member.bot.call_action.assert_not_awaited()
        self.assertEqual(self.follow.await_count, 2)

    async def test_group_role_adapter_fallback_and_fail_closed(self):
        event = self.event(platform="telegram")
        event.get_group.return_value = types.SimpleNamespace(group_id="123", group_owner="999", group_admins=[456])
        await self.plugin.pixiv_follow(event, "111")
        event.get_group.return_value.group_id = "999"
        await self.plugin.pixiv_follow(event, "112")
        event.get_group.side_effect = RuntimeError
        await self.plugin.pixiv_follow(event, "113")
        self.follow.assert_awaited_once_with("111")

    async def test_invalid_url_and_pixiv_rejection(self):
        event = self.event(bot_admin=True)
        await self.plugin.pixiv_follow(event, "https://evil.example/users/123")
        self.follow.assert_not_awaited()
        self.follow.return_value = "Pixiv 未确认关注成功"
        await self.plugin.pixiv_follow(event, "456")
        self.assertEqual(event.send.await_args.args[0], ["Pixiv 未确认关注成功"])


class RequestTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def response(status, body):
        response = types.SimpleNamespace(status=status, json=AsyncMock(return_value=body))
        context = MagicMock()
        context.__aenter__.return_value = response
        return context

    async def test_retries_expired_token_and_posts_follow(self):
        session = types.SimpleNamespace(post=Mock(side_effect=[self.response(401, None), self.response(200, {})]))
        client = plugin.PixivClient(session, "", "", "mock-refresh")
        client.access_token = "old-token"
        client._app_token = AsyncMock(side_effect=["old-token", "new-token"])
        self.assertIsNone(await client.follow_author("123"))
        self.assertEqual(client.access_token, "")
        args, kwargs = session.post.call_args
        self.assertEqual(args, ("https://app-api.pixiv.net/v1/user/follow/add",))
        self.assertEqual(kwargs["data"], {"user_id": "123", "restrict": "public"})
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer new-token")
        self.assertFalse(kwargs["allow_redirects"])

    async def test_requires_token_and_checks_response_errors(self):
        session = types.SimpleNamespace(post=Mock(return_value=self.response(200, {"error": {"message": "error"}})))
        client = plugin.PixivClient(session, "PHPSESSID=dummy", "")
        self.assertIn("refresh_token", await client.follow_author("123"))
        session.post.assert_not_called()
        client.refresh_token = "mock-refresh"
        client._app_token = AsyncMock(return_value="mock-access")
        with self.assertLogs("pixiv.test", "WARNING"):
            self.assertIn("未确认", await client.follow_author("123"))


if __name__ == "__main__":
    unittest.main()
