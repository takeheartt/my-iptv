# my-iptv

把几个公开的国内 IPTV 列表合并起来，每天逐条测速，生成一个新的「整合测速源」：每个频道只留最快的 3 条线路，失效的剔除。

## 订阅地址（填进 VsTV / 云影空蒙）

**整合测速源（推荐）**
- 代理链接（国内推荐）：https://cdn.jsdelivr.net/gh/takeheartt/my-iptv@main/output/best.m3u
- 原始链接：https://raw.githubusercontent.com/takeheartt/my-iptv/main/output/best.m3u

**只要测速通过的**（同上，但不含「未验证(海外测不通)」分组）
- 代理链接：https://cdn.jsdelivr.net/gh/takeheartt/my-iptv@main/output/ok-only.m3u
- 原始链接：https://raw.githubusercontent.com/takeheartt/my-iptv/main/output/ok-only.m3u

每个列表单独的订阅地址、每个频道的测速结果，看网页：https://takeheartt.github.io/my-iptv/

## 怎么测的

- 合并所有列表，统一频道名（CCTV-1 / CCTV1综合 / CCTV1高清 都算 CCTV1），分组：央视 / 卫视 / 地方 / 其他。
- **测速**：打开播放列表，下载第一段视频（最多 1MB），算下载速度（KB/s）和响应延迟。同一频道按速度从快到慢排，只留前 3 条。
- **未验证(海外测不通)**：超时、403、连接被断开。可能是只限国内网络的源，不删，放在最后一个分组。
- **失效**：404/410、域名不存在、不是有效的播放列表，直接剔除。
- **注意**：测速是在 GitHub 的海外服务器上跑的，排序反映的是海外网速，不代表你家里的网络。实际哪条最快，以你手机/电视上播放为准。

## 添加源

在 GitHub 上打开 `sources.json` 编辑：列表加到 `lists`，单个直播流加到 `own_streams`。保存后会自动重新测速。也可以直接告诉 Muse 帮你加。

## 黑名单（屏蔽广告）

在 GitHub 上打开 `blacklist.json` 编辑，命中的线路不检测、不进任何订阅文件：
- `names`：频道名里包含这些字就屏蔽，比如 `"支持作者"`、`"公众号"`。
- `urls`：播放地址里包含这些就屏蔽，可以写域名，比如 `"ad.example.com"`。
- `groups`：原列表的分组名包含这些就屏蔽。
- 以 `re:` 开头的按正则匹配；`allow` 是白名单，命中就不屏蔽。
- 自动规则：直播频道名（CCTV、卫视等）却指向单个 mp4 视频文件的，当伪装广告自动屏蔽；别人列表里的「更新时间」条目自动去掉。

保存后会自动重新生成。被屏蔽了哪些、为什么，在 `output/status.json` 的 `blocked` 里能看到。也可以直接告诉 Muse 帮你加。

## 更新时间

每天北京时间 06:17 左右自动运行（GitHub 定时任务可能延后几十分钟），也可以在 Actions 页面点 Run workflow 手动运行。
