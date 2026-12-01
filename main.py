"""Pixiv 解析插件：pid 解析 + 关注列表新作自动推送。

依赖配置里的 PHPSESSID Cookie（Pixiv 登录态）。推送使用 follow_latest 接口，
只拉取当前账号关注的人的最新作品，本地去重后推送到已绑定的会话。
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import aiohttp

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import Image, Plain
from astrbot.api.star import Context, Star, StarTools
from astrbot.core.star.filter.command import GreedyStr

PLUGIN_NAME = "astrbot_plugin_pixiv_parser"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
PID_RE = re.compile(r"(?:artworks/|illust_id=|pid[=: ]*|^)(\d{5,12})\b", re.I)
PIXIV_URL_RE = re.compile(r"https?://(?:www\.)?pixiv\.net/(?:artworks/|i/)?(\d{5,12})")
URL_RE = re.compile(r"https?://[^\s，,]+")
USER_UID_RE = re.compile(r"[1-9][0-9]{0,19}")
USER_PROFILE_RE = re.compile(
    r"https?://(?:www\.)?pixiv\.net/(?:[a-z]{2}(?:-[a-z]{2})?/)?users/"
    r"([1-9][0-9]{0,19})/?(?:[?#]\S*)?", re.IGNORECASE,
)


@dataclass
class Illust:
    pid: str
    title: str
    user: str
    uid: str
    tags: list[str] = field(default_factory=list)
    pages: list[str] = field(default_factory=list)

    @property
    def url(self) -> str:
        return f"https://www.pixiv.net/artworks/{self.pid}"


def normalize_cookie(value: str) -> str:
    value = str(value or "").strip().strip('"').strip("'")
    if not value:
        return ""
    if "=" not in value:
        return "PHPSESSID=" + value
    return value


APP_HEADERS = {
    "App-OS": "ios",
    "App-OS-Version": "16.6",
    "App-Version": "7.16.0",
    "User-Agent": "PixivIOS/7.16.0 (iOS 16.6; iPhone14,2)",
    "Accept-Language": "zh-cn",
}
APP_CLIENT_ID = "MOBrBDS8blbauoSck0ZfDbtuzpyT"
APP_CLIENT_SECRET = "lsACyCD94FhDUtGTXi3QzcFE2uU1hqtDaKeqrdwj"


class PixivClient:
    def __init__(
        self,
        session: aiohttp.ClientSession,
        cookie: str,
        proxy: str,
        refresh_token: str = "",
    ) -> None:
        self.session = session
        self.cookie = normalize_cookie(cookie)
        self.proxy = proxy or None
        self.refresh_token = str(refresh_token or "").strip()
        self.access_token = ""
        self.token_expiry = 0.0
        self.last_error = ""
        self.user_id = ""

    def headers(self) -> dict:
        return {
            "User-Agent": UA,
            "Referer": "https://www.pixiv.net/",
            "Accept": "application/json, text/plain, */*",
            "Cookie": self.cookie,
        }

    async def _app_token(self) -> str:
        if self.access_token and time.time() < self.token_expiry:
            return self.access_token
        if not self.refresh_token:
            return ""
        data = {
            "client_id": APP_CLIENT_ID,
            "client_secret": APP_CLIENT_SECRET,
            "grant_type": "refresh_token",
            "refresh_token": self.refresh_token,
            "include_policy": "true",
        }
        try:
            async with self.session.post(
                "https://oauth.secure.pixiv.net/auth/token",
                data=data,
                headers={**APP_HEADERS, "Content-Type": "application/x-www-form-urlencoded"},
                proxy=self.proxy,
            ) as resp:
                payload = await resp.json(content_type=None)
        except Exception as exc:
            self.last_error = f"oauth 请求失败：{exc}"
            logger.warning("[pixiv] 刷新 access_token 失败：%s", exc)
            return ""
        token = (payload or {}).get("access_token")
        if not token:
            self.last_error = f"refresh_token 无效：{str(payload)[:200]}"
            logger.warning("[pixiv] refresh_token 无效：%s", str(payload)[:200])
            return ""
        self.access_token = token
        self.user_id = str(((payload or {}).get("user") or {}).get("id") or "")
        self.token_expiry = time.time() + int((payload or {}).get("expires_in") or 3600) - 60
        logger.info("[pixiv] access_token 刷新成功")
        return token

    async def app_get(self, path: str, params: dict | None = None) -> Any:
        token = await self._app_token()
        if not token:
            return None
        try:
            async with self.session.get(
                "https://app-api.pixiv.net" + path,
                params=params,
                headers={**APP_HEADERS, "Authorization": f"Bearer {token}"},
                proxy=self.proxy,
            ) as resp:
                if resp.status == 401:
                    self.access_token = ""
                    token = await self._app_token()
                    if not token:
                        return None
                    async with self.session.get(
                        "https://app-api.pixiv.net" + path,
                        params=params,
                        headers={**APP_HEADERS, "Authorization": f"Bearer {token}"},
                        proxy=self.proxy,
                    ) as retry:
                        return await retry.json(content_type=None)
                return await resp.json(content_type=None)
        except Exception as exc:
            logger.warning("[pixiv] app API 失败：%s", exc)
            return None

    async def follow_author(self, uid: str) -> str | None:
        """Return a safe error message on failure, or None on Pixiv success."""
        if not self.refresh_token:
            return "请先在插件配置中填写 Pixiv refresh_token，网页 Cookie 不能用于这条命令。"

        for attempt in range(2):
            token = await self._app_token()
            if not token:
                return "Pixiv 登录失败，请检查 refresh_token 和网络。"
            retry_auth = False
            try:
                async with self.session.post(
                    "https://app-api.pixiv.net/v1/user/follow/add",
                    data={"user_id": uid, "restrict": "public"},
                    headers={**APP_HEADERS, "Authorization": f"Bearer {token}"},
                    proxy=self.proxy,
                    allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as response:
                    status = response.status
                    payload = None
                    if 200 <= status < 300 or status == 400:
                        try:
                            payload = await response.json(content_type=None)
                        except ValueError:
                            pass
                    error = payload.get("error") if isinstance(payload, dict) else None
                    if status == 400 and isinstance(error, dict):
                        message = " ".join(str(error.get(key, "")) for key in ("message", "reason"))
                        retry_auth = bool(re.search(r"\binvalid_(?:grant|token)\b", message, re.I))
                    if status == 204 or (200 <= status < 300 and isinstance(payload, dict) and not error):
                        return None
                if attempt == 0 and (status == 401 or retry_auth):
                    if self.access_token == token:
                        self.access_token = ""
                    continue
                logger.warning("[pixiv] 关注作者 %s 失败（HTTP %s）", uid, status)
                if status == 429:
                    return "Pixiv 请求过于频繁，请稍后再试。"
                if status == 401 or retry_auth:
                    return "Pixiv 登录已失效，请检查 refresh_token。"
                return f"Pixiv 未确认关注成功（HTTP {status}），请检查作者 UID 或稍后再试。"
            except (aiohttp.ClientError, TimeoutError) as exc:
                logger.warning("[pixiv] 关注作者 %s 请求异常：%s", uid, type(exc).__name__)
                return "未收到 Pixiv 的关注确认，请检查关注列表后再试。"
        return "Pixiv 登录已失效，请检查 refresh_token。"

    async def ajax(self, path: str, params: dict | None = None) -> Any:
        url = path if path.startswith("http") else f"https://www.pixiv.net{path}"
        async with self.session.get(
            url, params=params, headers=self.headers(), proxy=self.proxy
        ) as resp:
            if resp.status != 200:
                logger.warning("[pixiv] %s -> HTTP %s", path, resp.status)
                return None
            try:
                return await resp.json(content_type=None)
            except Exception:
                return None

    async def illust(self, pid: str) -> Illust | None:
        if self.refresh_token:
            return await self.app_illust(pid)
        data = await self.ajax(f"/ajax/illust/{pid}")
        body = (data or {}).get("body")
        if not isinstance(body, dict):
            return None
        pages_data = await self.ajax(f"/ajax/illust/{pid}/pages")
        pages = []
        for item in (pages_data or {}).get("body") or []:
            url = ((item or {}).get("urls") or {}).get("original")
            if url:
                pages.append(url)
        if not pages:
            urls = body.get("urls") or {}
            original = urls.get("original") or urls.get("large")
            if original:
                pages = [original]
        return Illust(
            pid=str(body.get("illustId") or pid),
            title=str(body.get("title") or ""),
            user=str(body.get("userName") or ""),
            uid=str(body.get("userId") or ""),
            tags=[t for t in (body.get("tags") or {}).get("tags", []) if isinstance(t, str)],
            pages=pages,
        )

    async def app_illust(self, pid: str) -> Illust | None:
        data = await self.app_get("/v1/illust/detail", {"illust_id": pid})
        body = (data or {}).get("illust") or {}
        if not body:
            return None
        pages = []
        for page in body.get("meta_pages") or []:
            url = (page.get("image_urls") or {}).get("original")
            if url:
                pages.append(url)
        if not pages:
            single = (body.get("meta_single_page") or {}).get("original_image_url")
            if single:
                pages.append(str(single))
        if not pages:
            urls = body.get("image_urls") or {}
            url = urls.get("original")
            if not url:
                logger.warning("[pixiv] 没有 original_image_url，回退压缩图")
                url = urls.get("large")
            if url:
                pages.append(url)
        tags = []
        for tag in body.get("tags") or []:
            if isinstance(tag, str):
                tags.append(tag)
            elif isinstance(tag, dict) and tag.get("name"):
                tags.append(str(tag["name"]))
        user = body.get("userName") or (body.get("user") or {}).get("name") or ""
        uid = body.get("userId") or (body.get("user") or {}).get("id") or ""
        logger.info("[pixiv] illust detail keys=%s user=%s", list(body.keys())[:12], bool(user))
        return Illust(
            pid=str(body.get("id") or pid),
            title=str(body.get("title") or ""),
            user=str(user),
            uid=str(uid),
            tags=tags,
            pages=pages,
        )

    async def follow_latest(self, page: int = 1) -> list[dict]:
        if self.refresh_token:
            data = await self.app_get("/v2/illust/follow", {"restrict": "all"})
            body = (data or {}).get("body") if isinstance(data, dict) and "body" in data else (data or {})
            works = (body or {}).get("illusts") or []
            logger.info("[pixiv] app follow: count=%d", len(works))
            return [w for w in works if isinstance(w, dict) and (w.get("id") or w.get("illustId"))]

        data = await self.ajax(
            "/ajax/follow_latest/illust", {"p": page, "mode": "all"}
        )
        body = (data or {}).get("body") or {}
        works = list(body.get("illusts") or [])
        if not works:
            for thumb in body.get("thumbnails") or []:
                if isinstance(thumb, dict) and isinstance(thumb.get("illust"), dict):
                    works.append(thumb["illust"])
                elif isinstance(thumb, dict) and thumb.get("illustId"):
                    works.append(thumb)
        thumbs = body.get("thumbnails") or []
        first_keys = list(thumbs[0].keys())[:8] if thumbs and isinstance(thumbs[0], dict) else []
        logger.info(
            "[pixiv] follow_latest: error=%s keys=%s count=%d thumbs=%d first=%s",
            (data or {}).get("error"),
            list(body.keys())[:6] if isinstance(body, dict) else type(body).__name__,
            len(works),
            len(thumbs),
            first_keys,
        )
        return [w for w in works if isinstance(w, dict) and w.get("illustId")]

    async def image_bytes(self, url: str) -> bytes | None:
        try:
            async with self.session.get(
                url,
                headers={**self.headers(), "Referer": "https://www.pixiv.net/"},
                proxy=self.proxy,
            ) as resp:
                if resp.status != 200:
                    return None
                data = await resp.read()
                return data if len(data) > 512 else None
        except Exception as exc:
            logger.info("[pixiv] 图片下载失败：%s", exc)
            return None


class PixivPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig) -> None:
        super().__init__(context)
        self.config = config
        self.session: aiohttp.ClientSession | None = None
        self.client: PixivClient | None = None
        self.data_dir: Path | None = None
        self.seen: set[str] = set()
        self.sessions: list[str] = []
        self._push_task: asyncio.Task | None = None
        self._baseline_done = False
        self.baselined_authors: set[str] = set()
        self.author_offset = 0

    async def initialize(self) -> None:
        self.data_dir = StarTools.get_data_dir(PLUGIN_NAME)
        connector = None
        try:
            import socket

            connector = aiohttp.TCPConnector(family=socket.AF_INET)
        except Exception:
            connector = None
        self.session = aiohttp.ClientSession(
            connector=connector, timeout=aiohttp.ClientTimeout(total=60)
        )
        self.client = PixivClient(
            self.session,
            str(self.config.get("cookie") or ""),
            str(self.config.get("proxy") or ""),
            str(self.config.get("refresh_token") or ""),
        )
        self._load_state()
        logger.info(
            "[pixiv] 插件已加载：cookie=%s，推送会话=%d",
            "已配置" if self.config.get("cookie") else "未配置",
            len(self.sessions),
        )
        if self.config.get("push_enabled", False) and self.sessions:
            self._push_task = asyncio.create_task(self._push_loop())

    async def terminate(self) -> None:
        if self._push_task is not None:
            self._push_task.cancel()
        if self.session is not None:
            await self.session.close()

    # -- 状态 ---------------------------------------------------------------
    def _state_file(self) -> Path:
        assert self.data_dir is not None
        return self.data_dir / "state.json"

    def _load_state(self) -> None:
        path = self._state_file()
        if not path.is_file():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            self.seen = set(str(x) for x in data.get("seen", []))
            self.sessions = [str(x) for x in data.get("sessions", [])]
            if self.seen:
                self._baseline_done = True
            self.baselined_authors = set(str(x) for x in data.get("baselined_authors", []))
            self.author_offset = int(data.get("author_offset") or 0)
        except Exception:
            logger.warning("[pixiv] 读取 state.json 失败")

    def _save_state(self) -> None:
        if self.data_dir is None:
            return
        try:
            payload = {
                "seen": list(self.seen)[-5000:],
                "sessions": self.sessions,
                "baselined_authors": list(self.baselined_authors),
                "author_offset": self.author_offset,
            }
            self._state_file().write_text(
                json.dumps(payload, ensure_ascii=False), encoding="utf-8"
            )
        except Exception as exc:
            logger.warning("[pixiv] 保存 state.json 失败：%s", exc)

    # -- 发送 ---------------------------------------------------------------
    async def build_chain(self, illust: Illust, limit: int | None = None) -> list[Any]:
        if illust.pages:
            logger.info("[pixiv] 发送图源：%s", illust.pages[0][:120])
        chain: list[Any] = [
            Plain(
                f"【Pixiv】{illust.title}\n"
                f"作者：{illust.user}（{illust.uid}）\n"
                f"标签：{'、'.join(illust.tags[:8])}\n{illust.url}"
            )
        ]
        if self.client is None:
            return chain
        if limit is None:
            limit = int(self.config.get("max_images") or 4)
        for url in illust.pages[: max(1, limit)]:
            data = await self.client.image_bytes(url)
            if not data:
                continue
            chain.append(Image(file="base64://" + base64.b64encode(data).decode()))
        return chain

    async def send_to(self, session: str, chain: list[Any]) -> None:
        try:
            await self.context.send_message(session, MessageChain(chain))
        except Exception as exc:
            logger.warning("[pixiv] 推送到 %s 失败：%s", session[:30], exc)

    @staticmethod
    def _work_id(work: dict) -> str:
        return str(work.get("id") or work.get("illustId") or "")

    # -- 自动推送 -----------------------------------------------------------
    async def _push_loop(self) -> None:
        interval = max(1, int(self.config.get("poll_interval_minutes") or 30)) * 60
        while True:
            try:
                await self._poll_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("[pixiv] 推送轮询异常：%s", exc)
            await asyncio.sleep(interval)

    async def _following_uids(self) -> list[str]:
        uid = str(self.config.get("pixiv_uid") or "").strip()
        if not uid.isdigit():
            uid = str(getattr(self.client, "user_id", "") or "")
        if not uid.isdigit() or self.client is None:
            return []
        logger.info("[pixiv] 使用 UID=%s 查询关注列表", uid)
        for restrict in ("all", "public"):
            data = await self.client.app_get(
                "/v1/user/following",
                {"user_id": uid, "restrict": restrict},
            )
            body = (data or {}).get("body") if isinstance(data, dict) and "body" in data else (data or {})
            users = (body or {}).get("users") or []
            uids = [str(u.get("user_id")) for u in users if isinstance(u, dict) and u.get("user_id")]
            logger.info("[pixiv] following restrict=%s -> %d 人", restrict, len(uids))
            if uids:
                return uids
        # 网页接口兜底
        if self.client.cookie:
            data = await self.client.ajax(
                f"/ajax/user/{uid}/following",
                {"offset": 0, "limit": 100, "rest": "show"},
            )
            body = (data or {}).get("body") or {}
            users = body.get("users") or []
            uids = [str(u.get("userId")) for u in users if isinstance(u, dict) and u.get("userId")]
            logger.info("[pixiv] web following -> %d 人", len(uids))
            return uids
        return []

    async def _poll_authors(self) -> None:
        if self.client is None:
            return
        uids = [x for x in re.split(r"[,\\s]+", str(self.config.get("extra_uids") or "")) if x.isdigit()]
        if not uids:
            uids = await self._following_uids()
        if not uids:
            return
        limit = max(1, int(self.config.get("push_limit") or 3))
        pushed = 0
        checked = 0
        start = self.author_offset % len(uids)
        ordered = uids[start:] + uids[:start]
        for uid in ordered:
            checked += 1
            data = await self.client.app_get(
                "/v1/user/illusts",
                {"user_id": uid, "type": "illust", "filter": "for_ios"},
            )
            body = (data or {}).get("body") if isinstance(data, dict) and "body" in data else (data or {})
            works = (body or {}).get("illusts") or []
            logger.info("[pixiv] 作者 %s: %d 条作品", uid, len(works))
            if uid not in self.baselined_authors:
                for work in works[:5]:
                    wid = self._work_id(work)
                    if wid:
                        self.seen.add(wid)
                self.baselined_authors.add(uid)
                logger.info("[pixiv] 作者 %s 首次检查，已记录 %d 条", uid, len(works[:5]))
                if (
                    bool(self.config.get("push_on_first_check"))
                    and works
                    and pushed < limit
                    and self.sessions
                ):
                    first_pid = self._work_id(works[0])
                    illust = await self.client.illust(first_pid) if first_pid else None
                    if illust is not None:
                        chain = await self.build_chain(illust)
                        for session in list(self.sessions):
                            await self.send_to(session, chain)
                        pushed += 1
                        logger.info("[pixiv] 首次检查推送最新作 %s", first_pid)
                continue
            for work in works[:3]:
                if pushed >= limit:
                    continue
                pid = self._work_id(work)
                if not pid or pid in self.seen:
                    continue
                illust = await self.client.illust(pid)
                if illust is None:
                    continue
                chain = await self.build_chain(illust)
                for session in list(self.sessions):
                    await self.send_to(session, chain)
                self.seen.add(pid)
                pushed += 1
                logger.info("[pixiv] 已推送作者新作 %s", pid)
        self.author_offset = (start + checked) % max(1, len(uids))
        self._save_state()


    async def _poll_once(self) -> None:
        if self.client is None:
            return
        works = await self.client.follow_latest(1)
        if not works:
            return
        if not self._baseline_done:
            for work in works:
                self.seen.add(self._work_id(work))
            self._baseline_done = True
            self._save_state()
            logger.info("[pixiv] 已建立基线，记录 %d 个作品", len(works))
            await self._poll_authors()
            return
        await self._poll_authors()
        new_works = [w for w in works if self._work_id(w) not in self.seen]
        if not new_works:
            return
        limit = max(1, int(self.config.get("push_limit") or 3))
        for work in reversed(new_works[:limit]):
            pid = self._work_id(work)
            illust = await self.client.illust(pid)
            if illust is None:
                self.seen.add(pid)
                continue
            chain = await self.build_chain(illust)
            for session in list(self.sessions):
                await self.send_to(session, chain)
            self.seen.add(pid)
            logger.info("[pixiv] 已推送新作 %s", pid)
        self._save_state()

    # -- 指令 ---------------------------------------------------------------
    @filter.command("pixiv", alias={"p站", "pixiv解析"})
    async def pixiv(self, event: AstrMessageEvent, args: GreedyStr):
        text = str(args or "").strip()
        pid = text if text.isdigit() else self._extract_pid(text)
        if not pid:
            await event.send(MessageChain([Plain("用法：/pixiv 12345678 或 pixiv.net/artworks/12345678")]))
            return
        if self.client is None:
            await event.send(MessageChain([Plain("插件尚未初始化")]))
            return
        illust = await self.client.illust(pid)
        if illust is None:
            await event.send(MessageChain([Plain(f"解析失败：{pid} 不存在或 Cookie 失效")]))
            return
        await event.send(MessageChain(await self.build_chain(illust)))

    @filter.command("pixiv_test")
    async def pixiv_test(self, event: AstrMessageEvent):
        if self.client is None:
            await event.send(MessageChain([Plain("插件尚未初始化")]))
            return
        works = await self.client.follow_latest(1)
        if not works:
            if self.client.refresh_token:
                reason = self.client.last_error or "关注列表为空，或 token 无法换取 access_token"
                await event.send(MessageChain([Plain(f"检查结果：{reason}")]))
            else:
                await event.send(MessageChain([Plain("检查结果：Cookie 无效或关注列表为空。请检查 PHPSESSID 和代理。")]))
            return
        lines = [
            "检查结果：",
            f"Cookie：有效（follow_latest 返回 {len(works)} 条）",
            f"推送会话：{len(self.sessions)} 个",
            f"已记录作品：{len(self.seen)} 个",
            f"轮询间隔：{self.config.get('poll_interval_minutes') or 30} 分钟",
            "示例：",
        ]
        for work in works[:3]:
            lines.append(f"- {work.get('illustId')} {work.get('title') or ''}")
        if not self.sessions:
            lines.append("还没有绑定会话，发送 /pixiv_push")
        await event.send(MessageChain([Plain("\n".join(lines))]))

    @filter.command("pixiv_force")
    async def pixiv_force(self, event: AstrMessageEvent):
        logger.info("[pixiv] force 指令触发")
        if self.client is None:
            await event.send(MessageChain([Plain("插件尚未初始化")]))
            return
        try:
            works = await self.client.follow_latest(1)
        except Exception as exc:
            logger.warning("[pixiv] force 拉取异常：%s", exc)
            works = []
        logger.info("[pixiv] force 拉取到 %d 条，会话 %d 个", len(works or []), len(self.sessions))
        if not works:
            await event.send(MessageChain([Plain("拉取失败：Cookie 无效或网络异常")]))
            return
        if not self.sessions:
            await event.send(MessageChain([Plain("还没有绑定会话，先发 /pixiv_push")]))
            return
        limit = max(1, int(self.config.get("push_limit") or 3))
        sent = 0
        for work in works[:limit]:
            pid = self._work_id(work)
            illust = await self.client.illust(pid)
            if illust is None:
                continue
            chain = await self.build_chain(illust)
            for session in list(self.sessions):
                await self.send_to(session, chain)
            self.seen.add(pid)
            sent += 1
        self._save_state()
        await event.send(MessageChain([Plain(f"已强制推送 {sent} 个作品到 {len(self.sessions)} 个会话")]))

    @filter.command("pixiv_uid")
    async def pixiv_uid(self, event: AstrMessageEvent, args: GreedyStr):
        uid = str(args or "").strip()
        if not uid.isdigit():
            await event.send(MessageChain([Plain("用法：/pixiv_uid <你的pixiv数字UID>")]))
            return
        self.config["pixiv_uid"] = uid
        try:
            self.config.save_config()
        except Exception as exc:
            logger.warning("[pixiv] 保存 pixiv_uid 失败：%s", exc)
        await event.send(MessageChain([Plain(f"已设置你的 Pixiv UID：{uid}，下轮将按关注列表轮询")]))

    @filter.command("pixiv_reset")
    async def pixiv_reset(self, event: AstrMessageEvent, args: GreedyStr):
        arg = str(args or "").strip()
        if not arg or arg.lower() == "all":
            self.seen.clear()
            self.baselined_authors.clear()
            self.author_offset = 0
            self._baseline_done = False
            self._save_state()
            await event.send(MessageChain([Plain("已清空全部已记录作品和作者基线，下一轮会重新建立基线（不会推送旧作）")]))
            return
        uid = arg
        if not uid.isdigit():
            await event.send(MessageChain([Plain("用法：/pixiv_reset all 或 /pixiv_reset <作者uid>")]))
            return
        removed = 0
        if self.client is not None:
            data = await self.client.app_get(
                "/v1/user/illusts",
                {"user_id": uid, "type": "illust", "filter": "for_ios"},
            )
            body = (data or {}).get("body") if isinstance(data, dict) and "body" in data else (data or {})
            for work in (body or {}).get("illusts") or []:
                wid = self._work_id(work)
                if wid and wid in self.seen:
                    self.seen.discard(wid)
                    removed += 1
        self.baselined_authors.discard(uid)
        self._save_state()
        await event.send(MessageChain([Plain(f"已清除作者 {uid} 的记录（{removed} 条），下轮重新检查")]))

    @staticmethod
    async def _can_follow_in_group(event: AstrMessageEvent, group_id: str) -> bool:
        if event.is_admin():
            return True
        sender_id = str(event.get_sender_id() or "")
        if not sender_id:
            return False
        # OneBot 优先查当前发送者，避免为每次命令拉一整份群成员列表。
        if (
            event.get_platform_name() == "aiocqhttp"
            and re.fullmatch(r"[0-9]+", group_id)
            and re.fullmatch(r"[0-9]+", sender_id)
        ):
            call_action = getattr(getattr(event, "bot", None), "call_action", None)
            if callable(call_action):
                params = {"group_id": int(group_id), "user_id": int(sender_id), "no_cache": True}
                self_id = event.get_self_id()
                if self_id:
                    params["self_id"] = self_id
                try:
                    member = await asyncio.wait_for(call_action("get_group_member_info", **params), 5)
                    if isinstance(member, dict) and member.get("role") in ("owner", "admin", "member"):
                        return member["role"] in ("owner", "admin")
                except Exception as exc:
                    logger.debug("[pixiv] OneBot 群角色查询失败：%s", type(exc).__name__)
        get_group = getattr(event, "get_group", None)
        if not callable(get_group):
            return False
        try:
            group = await asyncio.wait_for(get_group(), 5)
        except Exception as exc:
            logger.debug("[pixiv] 群权限查询失败：%s", type(exc).__name__)
            return False
        if group is None or str(getattr(group, "group_id", "")) != group_id:
            return False
        owner = str(getattr(group, "group_owner", "") or "")
        admins = getattr(group, "group_admins", None) or []
        return sender_id == owner or sender_id in {str(uid) for uid in admins}

    @filter.command("pixiv_follow")
    async def pixiv_follow(self, event: AstrMessageEvent, args: GreedyStr):
        group_id = str(event.get_group_id() or "")
        if not group_id:
            await event.send(MessageChain([Plain("请在群聊中使用 /pixiv_follow。")]))
            return
        if self.config.get("follow_admin_only", True) and not await self._can_follow_in_group(event, group_id):
            await event.send(MessageChain([Plain("只有 Bot 管理员、该群群主或群管理员可以关注作者。")]))
            return
        text = str(args or "").strip()
        profile = USER_PROFILE_RE.fullmatch(text)
        uid = profile[1] if profile else text
        if not USER_UID_RE.fullmatch(uid):
            await event.send(MessageChain([Plain("用法：/pixiv_follow <画师 UID 或 Pixiv 作者主页链接>")]))
            return
        if self.client is None:
            await event.send(MessageChain([Plain("插件尚未初始化。")]))
            return
        error = await self.client.follow_author(uid)
        if error is not None:
            await event.send(MessageChain([Plain(error)]))
            return
        await event.send(MessageChain([Plain(
            f"已用 Bot 配置的 Pixiv 账号公开关注作者 {uid}。\nhttps://www.pixiv.net/users/{uid}"
        )]))

    @filter.command("pixiv_push")
    async def pixiv_push(self, event: AstrMessageEvent):
        umo = event.unified_msg_origin
        if umo in self.sessions:
            self.sessions.remove(umo)
            state = "已关闭"
        else:
            self.sessions.append(umo)
            state = "已开启"
        self._save_state()
        await event.send(MessageChain([Plain(f"Pixiv 新作推送{state}（当前 {len(self.sessions)} 个会话）")]))

    @filter.command("pixiv_status")
    async def pixiv_status(self, event: AstrMessageEvent):
        lines = [
            f"Cookie：{'已配置' if self.config.get('cookie') else '未配置'}",
            f"推送会话：{len(self.sessions)} 个",
            f"已记录作品：{len(self.seen)} 个",
            f"轮询间隔：{self.config.get('poll_interval_minutes') or 30} 分钟",
        ]
        await event.send(MessageChain([Plain("\n".join(lines))]))

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def auto_parse(self, event: AstrMessageEvent):
        text = getattr(event, "message_str", "") or ""
        match = PIXIV_URL_RE.search(text)
        if not match:
            return
        try:
            event.call_llm = True
        except Exception:
            pass
        if self.client is None:
            return
        illust = await self.client.illust(match.group(1))
        if illust is None:
            return
        await event.send(MessageChain(await self.build_chain(illust)))

    @staticmethod
    def _extract_pid(text: str) -> str:
        match = PIXIV_URL_RE.search(text)
        if match:
            return match.group(1)
        match = PID_RE.search(text)
        return match.group(1) if match else ""
