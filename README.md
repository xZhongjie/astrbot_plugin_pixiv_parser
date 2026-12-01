# astrbot_plugin_pixiv_parser

Pixiv 解析与关注新作自动推送。

## 功能

- `/pixiv 12345678`：按 pid 解析作品
- `/pixiv https://www.pixiv.net/artworks/12345678`：按链接解析
- 群消息里直接发 Pixiv 链接也会自动解析
- `/pixiv_push`：开启/关闭当前会话的新作推送
- `/pixiv_status`：查看 Cookie、推送会话、已记录作品数

## 在群里关注作者

```text
/pixiv_follow 12345678
/pixiv_follow https://www.pixiv.net/users/12345678
```

命令会使用插件配置的 `refresh_token`，在对应 Pixiv 账号上公开关注该作者。仅群聊可用；所有群操作的是同一个 Pixiv 账号，不会建立群专属订阅，也不会改动 `extra_uids` 或推送目标。

- **默认只允许 AstrBot 管理员、当前群群主或管理员使用**。群角色由平台适配器提供；平台无法确认角色时，只允许 AstrBot 管理员操作。
- 把 `follow_admin_only` 关掉，普通群成员也能修改该账号的关注列表；仅建议在信任的群里关闭。
- 只填网页 Cookie 不够，账号关注命令需要 `refresh_token`。是否推送仍取决于现有推送配置。

## 两种登录方式

1. **refresh_token（推荐）**：使用 `app-api.pixiv.net`，可拉关注流 `/v2/illust/follow`，不受网页风控影响。
   获取方式：用 `gppt`（Get PixivPy Token）或 `pixivpy` 的登录流程获取 `refresh_token`，填到配置。
2. **PHPSESSID**：网页 Cookie，走 `www.pixiv.net/ajax`，容易被风控/403 拦截。

填了 `refresh_token` 时优先走 app-api，忽略 cookie。

## 新作推送原理

使用 Pixiv 的 `follow_latest` 接口拉取**当前登录账号关注列表**的最新作品：

1. 首次轮询只记录已有作品作为基线，不推送历史
2. 之后每次发现新 pid 就推送
3. 已推送记录保存在插件数据目录 `state.json`

## 配置

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `refresh_token` | 空 | 推荐，走 app-api，拉关注流最稳 |
| `cookie` | 空 | 网页 PHPSESSID，未填 refresh_token 时使用 |
| `proxy` | 空 | HTTP 代理 |
| `push_enabled` | false | 启用自动推送 |
| `poll_interval_minutes` | 30 | 轮询间隔 |
| `push_limit` | 3 | 单次最多推送数量 |
| `max_images` | 4 | 每个作品最多发几张图 |

## 使用步骤

1. 浏览器登录 pixiv.net，F12 → Application → Cookies → 复制 `PHPSESSID`
2. 填到插件配置 `cookie`
3. 打开 `push_enabled`
4. 在要接收推送的群里发 `/pixiv_push`
5. 重载插件

## 注意

- 解析和推送都依赖登录 Cookie，Cookie 失效会解析失败
- 访问 Pixiv 需要代理时，把 `proxy` 填上
- Pixiv 有访问频率限制，轮询间隔不建议低于 10 分钟
