"""全局默认配置、目录定义与预设开源订阅源."""

from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
APP_DIR = BASE_DIR / "app"
STATIC_DIR = APP_DIR / "static"
DATA_DIR = BASE_DIR / "data"
OUTPUT_DIR = BASE_DIR / "output"

DATA_DIR.mkdir(parents=True, exist_ok=True)
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

DB_PATH = DATA_DIR / "iptv_hub.db"
EPG_CACHE_PATH = DATA_DIR / "epg_cache.xml"

DEFAULT_SETTINGS = {
    # 双栈策略: ipv6_first | ipv4_first | ipv6_only | ipv4_only | auto
    "ip_preference": "ipv6_first",
    # 分辨率最低高度门槛: 0(不限) | 576 | 720 | 1080 | 2160
    "min_height": "0",
    # 最大允许响应延迟 (ms)
    "max_latency_ms": "5000",
    # 最低要求下载速率 (KB/s, 0表示连通即可)
    "min_speed_kbps": "40",
    # 每个标准频道最多保留几条优选线路
    "max_lines_per_channel": "4",
    # 严格模式: true=仅输出已测速通过的在线源; false=自动剔除已判定失效源,未测速源可作为候选兜底
    "strict_tested_only": "false",
    # 仅保留标准字典频道(过滤杂乱未知台): true | false
    "standard_channels_only": "false",
    # 并发测速协程数
    "concurrency": "24",
    # 单流测速超时时间 (秒)
    "probe_timeout_sec": "6.5",
    # 真实流分片采样字节上限 (320KB 兼顾速度计算与 H.264/H.265 分辨率解析)
    "sample_bytes": "327680",
    # 自动过滤疑似挂机/版权受限的短循环静态切片
    "reject_static_loops": "true",
    # 定时自动同步与测速间隔 (小时, 0=关闭定时任务)
    "auto_sync_hours": "12",
    # 高清台标模板 (支持 {name} 占位符, 默认采用 fanmingming 国内直连台标库)
    "logo_template": "https://live.fanmingming.cn/tv/{name}.png",
    # 备用台标模板
    "logo_fallback_template": "https://fastly.jsdelivr.net/gh/fanmingming/live@main/tv/{name}.png",
    # EPG 电子节目单上游 XMLTV 地址 (多个用英文逗号分隔)
    "epg_urls": "https://live.fanmingming.cn/e.xml",
    # 频道与流 URL 黑名单关键词 (逗号分隔)
    "blacklist_keywords": "购物,理财,宣传,导视,挂机,测试台,广告",
    # 自定义频道别名规则 (每行格式: 标准频道名=别名1,别名2)
    "custom_aliases": "",
    # 频道分类导出顺序
    "group_order": "央视频道,卫视频道,体育赛事,地方频道,数字频道,港澳台与国际,其他频道",
    # 订阅接口访问密码 Token (留空表示局域网免密直接订阅；云服务器部署强烈建议设置)
    "sub_token": "",
    # Web 管理后台登录密码 (也可通过环境变量 IPTV_ADMIN_PASSWORD 注入；留空表示本地免密)
    "admin_password": "",
    # ==================== 咪咕视频永久会员 (VIP) 部分采用配置 ====================
    # 是否启用咪咕视频源融合: true | false
    "migu_enabled": "false",
    # 引擎模式: builtin (内置Python原生直连解析) | sidecar (对接 develop202/migu_video 容器)
    "migu_mode": "builtin",
    # 咪咕会员凭证 (支持从网页端 Cookie 的 UserInfo 字段提取 userId|userToken)
    "migu_user_id": "",
    "migu_user_token": "",
    # 目标最高画质档位 (自动向下兼容): 9(4K超高清) | 7(原画50帧) | 4(1080P蓝光VIP) | 3(720P高清)
    "migu_rate_type": "7",
    # 线路融合角色:
    #   vip_primary  - 选定频道由咪咕 VIP 排第 1 主力顺位，公开源作备选
    #   vip_backup   - 公开高清源优先排第 1（零账号请求压力），咪咕 VIP 排第 2 作黄金兜底
    #   fill_missing - 仅当某选定频道没有任何公开在线源时，才注入咪咕 VIP 补盲
    "migu_role": "vip_primary",
    # 部分采用频道范围 (逗号分隔): cctv_core, cctv_all, sat_top, sat_all, sports, movies_doc, whitelist_only
    "migu_scopes": "cctv_core,sat_top,sports",
    # 额外指定采用咪咕源的频道白名单 (逗号或换行分隔，如: CCTV-5,CCTV-4K,湖南卫视)
    "migu_channel_whitelist": "",
    # 排除不采用咪咕源的频道名单
    "migu_channel_blacklist": "",
    # 流分发方式: redirect (302重定向至移动CDN直连,极速省带宽) | proxy (本机代理解析M3U8,防跨域/Referer限制)
    "migu_stream_mode": "redirect",
    # 当 migu_mode=sidecar 时，外部 migu_video 服务地址
    "migu_sidecar_url": "http://127.0.0.1:1234",
}

# 融合 GitHub 主流开源 IPTV 仓库预设源（可在 Web 面板随时增删启停或粘贴本地组播/酒店源）
PRESET_SOURCES = [
    {
        "name": "Fanmingming IPv6 精选源",
        "url": "https://live.fanmingming.cn/tv/m3u/ipv6.m3u",
        "source_type": "url",
        "enabled": 1,
        "priority": 100,
        "note": "源自 GitHub fanmingming/live，国内直连高速 IPv6 央视/卫视高清源",
    },
    {
        "name": "ZBDS IPv4/IPv6 自动巡检源 (IPv4)",
        "url": "https://live.zbds.top/tv/iptv4.m3u",
        "source_type": "url",
        "enabled": 1,
        "priority": 90,
        "note": "源自 GitHub vbskycn/iptv，定时扫描维护的国内 IPv4 直播源",
    },
    {
        "name": "ZBDS IPv4/IPv6 自动巡检源 (IPv6)",
        "url": "https://live.zbds.top/tv/iptv6.m3u",
        "source_type": "url",
        "enabled": 1,
        "priority": 95,
        "note": "源自 GitHub vbskycn/iptv，高码率 IPv6 央视/卫视/地方台源",
    },
    {
        "name": "Guovin iptv-api 公开构建源",
        "url": "https://fastly.jsdelivr.net/gh/Guovin/iptv-api@gd/output/result.m3u",
        "source_type": "url",
        "enabled": 1,
        "priority": 85,
        "note": "源自 GitHub Guovin/iptv-api 自动聚合测速仓库镜像",
    },
    {
        "name": "Yuanzl77 双栈聚合源",
        "url": "https://fastly.jsdelivr.net/gh/yuanzl77/IPTV@main/live.m3u",
        "source_type": "url",
        "enabled": 1,
        "priority": 80,
        "note": "源自 GitHub yuanzl77/IPTV 每日更新综合源镜像",
    },
    {
        "name": "本地自定义源 / 家庭宽带组播源",
        "url": "local://custom",
        "source_type": "manual",
        "enabled": 1,
        "priority": 120,
        "content": (
            "# 在此粘贴你自己的 M3U 或 TXT 直播源（例如光猫 udpxy 组播源、酒店源或私人源）\n"
            "# 支持标准 #EXTINF M3U 格式，也支持「频道名,URL」TXT 格式\n"
        ),
        "note": "最高优先级自定义源，可直接粘贴 M3U 或 TXT 文本内容",
    },
]
