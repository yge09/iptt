# 📺 IPTV-Hub：自建直播源多源聚合、真实流深度测速与可视化分发系统

本项目融合了 GitHub 主流 IPTV 开源项目的核心设计思想，专为 **本地 Mac、群晖/威联通 NAS、软路由（OpenWrt / iStoreOS）与云服务器（VPS）** 常驻运行打造：

- **多源聚合与归一化引擎**（借鉴 `Guovin/iptv-api`）：支持同时拉取远程 M3U / TXT 订阅源与粘贴本地私有/宽带组播源；内置央视、全国卫视、各省地方台、数字频道与港澳台标准词典，自动剔除画质噪声后缀、繁简归一并过滤购物/广告台。
- **高清台标与 EPG 自动对齐**（集成 `fanmingming/live` 生态）：自动绑定高清台标库与 XMLTV 电子节目单（支持 `.xml` 与 `.xml.gz`），本地高速缓存并在管理台展示各频道**「正在播出」**实时节目表。
- **真实流深度测速与防假源引擎**（借鉴 `IPTV-CHECK` & `iptv-tool`）：
  - 绝非仅检测 HTTP 200 状态码，而是真实下载 HLS 媒体分片（`.ts` / `.m4s`）或直连流数据，计算精确首包延迟（TTFB ms）与真实下载吞吐速率（KB/s）。
  - **纯 Python 视频码流 SPS 解析器**：无需安装臃肿依赖，直接从 MPEG-TS / fMP4 视频流中解析 H.264 (AVC)、H.265 (HEVC)、MPEG-2 序列参数集（SPS），识别真实 `4K (3840x2160)`、`1080P (1920x1080)`、`720P` 分辨率（若环境或 Docker 中装有 `ffprobe` 则自动协同增强）。
  - **防挂机循环假源**：自动识别短时长 `#EXT-X-ENDLIST` 静态提示片（如“信号中断/版权受限”循环视频）并予以拦截。
- **IPv4 / IPv6 双栈识别与调度**：支持 `IPv6 优先`、`IPv4 优先`、`纯 IPv6`、`纯 IPv4` 等五种策略，实时探测域名源的真实解析协议栈。
- **👑 咪咕视频永久会员（VIP）按需「部分采用」融合引擎**（借鉴 `develop202/migu_video`）：
  - **内置原生 Python 鉴权引擎 + 容器双模支持**：支持一键粘贴网页端 `UserInfo` Cookie（`userId|userToken`），无需额外装 Node/Docker 即可在 Mac 本地实时换取 `4K / 1080P 原画50帧 / 蓝光` 高码率流；同时支持对接 `migu_video` 独立容器。
  - **精准「部分采用」与三种融合角色**：可仅勾选「央视核心精选」、「一线卫视」或「体育实时赛事」使用咪咕 VIP，并提供 **主力优先 (`vip_primary`)**、**黄金第 2 顺位兜底 (`vip_backup`，日常走免费公开源零账号消耗)**、**缺台补盲 (`fill_missing`)** 三种主备融合策略。
  - **永久会员防风控保护**：采用 `/migu/live/<pID>.m3u8` **按需懒加载 + 180 秒签名缓存 + 请求间隔锁**，且在批量并发测速时自动豁免咪咕流，彻底避免高频刷接口触发账号风控。
- **现代化 Web 管理面板 & 内置跨域播放器**（借鉴 `iptv-m3u-manager`）：内置 HLS 跨域代理（`/api/proxy/stream`），直接在浏览器一键试看候选线路、手动置顶心仪源、一键转换光猫 `rtp://` 组播为 `UDPxy` 代理地址。

---

## 🚀 快速启动指南

### 方式一：Mac / Linux / 软路由 直接运行（零外部依赖，开箱即用）

只需系统自带 `Python 3.9+` 即可直接启动：

```bash
cd iptv-hub
python3 run.py
```

默认监听 `16888` 端口（避开常见 8080/8888 面板冲突），启动后浏览器打开：
- **管理控制台**：`http://127.0.0.1:16888`（或使用终端打印的局域网/服务器公网 IP 访问）
- 自定义任意端口：`python3 run.py --port 23580`（或在服务器执行 `./deploy.sh -p 23580`）
- 后台常驻运行（macOS / Linux）：
  ```bash
  nohup python3 run.py > data/server.log 2>&1 &
  ```

### 方式二：NAS / 软路由 / 云服务器 Docker 部署（内置 FFmpeg）

```bash
cd iptv-hub
docker compose up -d --build
```

> **💡 IPv6 测速重要提示**：如果你的 NAS、软路由或云服务器拥有原生 IPv6 地址，建议编辑 `docker-compose.yml` 开启 `network_mode: host`，这样容器可以直接使用宿主机 IPv6 网络对高码率 IPv6 直播源进行真实测速与代理试看。

---

## 🔗 播放器订阅接入地址

假设你的运行设备局域网 IP 为 `192.168.1.100`（管理面板首页会自动识别并支持一键复制）：

| 订阅用途 | 订阅地址 | 适用客户端 |
| :--- | :--- | :--- |
| **主力全功能订阅 (推荐)** | `http://192.168.1.100:8765/sub/live.m3u` | Apple TV (APTV)、TiviMate、VLC、PotPlayer、Kodi |
| **国内盒子专用 TXT 源** | `http://192.168.1.100:8765/sub/live.txt` | TVBox、影视仓、DIYP、百川、超级直播 |
| **纯 IPv6 高清源** | `http://192.168.1.100:8765/sub/ipv6.m3u` | 支持 IPv6 的家庭宽带 / 手机流量环境 |
| **纯 IPv4 兼容源** | `http://192.168.1.100:8765/sub/ipv4.m3u` | 仅支持 IPv4 的网络环境 |
| **本地缓存 EPG 节目单** | `http://192.168.1.100:8765/sub/epg.xml` | 任意支持 XMLTV 的播放器（M3U 头已自动注入此地址） |

### 高级按需订阅参数
你还可以在订阅 URL 后自由组合查询参数，为家里不同设备定制不同频道单：
- 客厅电视只看 1080P 以上的央视和卫视：`http://192.168.1.100:8765/sub/live.m3u?group=央视频道,卫视频道&min_height=1080`
- 卧室旧盒子强制 IPv4 优先且每台只留 2 条线：`http://192.168.1.100:8765/sub/live.txt?ip=ipv4_first&limit=2`

---

## 📂 目录结构

```text
iptv-hub/
├── run.py                  # 一键启动与 CLI 入口
├── Dockerfile              # Alpine + Python + FFmpeg 多架构容器镜像
├── docker-compose.yml      # Docker Compose 部署编排
├── app/
│   ├── config.py           # 默认策略与开源上游源配置
│   ├── db.py               # SQLite WAL 高并发持久化层
│   ├── server.py           # 多线程 HTTP API、订阅服务与跨域 HLS 代理
│   ├── core/
│   │   ├── channel_dict.py # 央视/卫视/地方台/数字台标准词典
│   │   ├── normalizer.py   # 繁简转换、正则去噪与频道台标对齐引擎
│   │   ├── parser.py       # M3U / TXT 解析器与协议/双栈特征识别
│   │   ├── bitstream.py    # 纯 Python H.264/HEVC SPS 分辨率解析与防假源检验
│   │   ├── prober.py       # 异步并发双栈真实流深度测速与评分器
│   │   ├── epg.py          # XMLTV 电子节目单同步缓存与当前节目检索
│   │   ├── exporter.py     # 多策略排序去重与 M3U/TXT 导出引擎
│   │   └── scheduler.py    # 后台任务流水线与常驻定时巡检调度器
│   └── static/             # 现代化响应式 Web 管理面板与 HLS 在线试看器
├── data/                   # SQLite 数据库与 EPG 缓存文件 (自动生成)
└── output/                 # 实时生成的静态订阅文件 live.m3u / live.txt / ipv6.m3u / ipv4.m3u
```
