"""后台任务调度中心：多源并发拉取、频道归一入库、批量深度测速与定时巡检."""

import asyncio
import ssl
import threading
import time
import urllib.request
from typing import Any, Dict, List, Optional

from app.core.epg import epg_manager
from app.core.exporter import write_static_outputs
from app.core.migu import MIGU_SOURCE_NAME, migu_service
from app.core.normalizer import ChannelNormalizer
from app.core.parser import parse_playlist
from app.core.prober import probe_single_stream
from app.db import _db_lock, add_task_log, get_conn, get_settings, list_sources


def _fetch_text_with_fallback(url: str, timeout: float = 15.0) -> str:
    """拉取远程直播源文本，针对 GitHub Raw 链接内置国内镜像自动回退."""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE

    candidates = [url]
    if "raw.githubusercontent.com/" in url:
        candidates.append(f"https://gh-proxy.com/{url}")
        candidates.append(f"https://ghproxy.net/{url}")
        # 转换为 jsdelivr 格式作为二级备份
        tail = url.split("raw.githubusercontent.com/", 1)[1]
        parts = tail.split("/")
        if len(parts) >= 4:
            user, repo, branch = parts[0], parts[1], parts[2]
            rest = "/".join(parts[3:])
            candidates.append(f"https://fastly.jsdelivr.net/gh/{user}/{repo}@{branch}/{rest}")

    last_err: Optional[Exception] = None
    for target in candidates:
        try:
            req = urllib.request.Request(
                target,
                headers={
                    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) IPTV-Hub/1.0",
                    "Accept": "*/*",
                },
            )
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                raw_bytes = resp.read()
                for enc in ("utf-8-sig", "utf-8", "gb18030", "iso-8859-1"):
                    try:
                        return raw_bytes.decode(enc)
                    except UnicodeDecodeError:
                        continue
                return raw_bytes.decode("utf-8", errors="ignore")
        except Exception as exc:
            last_err = exc
            continue
    raise RuntimeError(str(last_err) if last_err else "拉取订阅失败")


class TaskCoordinator:
    """管理全局同步、测速与定时自动更新状态."""

    def __init__(self) -> None:
        self._state_lock = threading.RLock()
        self._stop_flag = False
        self._running = False
        self._task_type = ""
        self._phase = "空闲就绪"
        self._total = 0
        self._completed = 0
        self._online = 0
        self._offline = 0
        self._started_at = 0
        self._last_auto_run = 0
        self._daemon_started = False

    def get_status(self) -> Dict[str, Any]:
        with self._state_lock:
            pct = int(self._completed * 100 / self._total) if self._total > 0 else 0
            return {
                "running": self._running,
                "task_type": self._task_type,
                "phase": self._phase,
                "total": self._total,
                "completed": self._completed,
                "progress": min(100, pct),
                "online": self._online,
                "offline": self._offline,
                "started_at": self._started_at,
                "stop_requested": self._stop_flag,
            }

    def request_stop(self) -> bool:
        with self._state_lock:
            if not self._running:
                return False
            self._stop_flag = True
            self._phase = "正在安全停止任务..."
            return True

    def _begin(self, task_type: str, phase: str) -> bool:
        with self._state_lock:
            if self._running:
                return False
            self._running = True
            self._stop_flag = False
            self._task_type = task_type
            self._phase = phase
            self._total = 0
            self._completed = 0
            self._online = 0
            self._offline = 0
            self._started_at = int(time.time())
            return True

    def _finish(self, phase: str = "已完成") -> None:
        with self._state_lock:
            self._running = False
            self._stop_flag = False
            self._phase = phase

    def reapply_normalization(self) -> int:
        """当用户修改台标模板、黑名单或自定义别名后，对已有数据库流重新对齐."""
        settings = get_settings()
        normalizer = ChannelNormalizer(
            logo_template=settings.get("logo_template", ""),
            custom_aliases_raw=settings.get("custom_aliases", ""),
            blacklist_raw=settings.get("blacklist_keywords", ""),
        )
        now = int(time.time())
        updated_cnt = 0
        with _db_lock:
            conn = get_conn()
            try:
                rows = conn.execute(
                    "SELECT id, raw_name, raw_group, tvg_name, logo_url, url FROM streams"
                ).fetchall()
                to_delete = []
                to_update = []
                for r in rows:
                    if normalizer.is_blacklisted(r["raw_name"], r["raw_group"], r["url"]):
                        to_delete.append((r["id"],))
                        continue
                    std_name, cat, tvg_n, logo_u, rank, _ = normalizer.normalize(
                        raw_name=r["raw_name"],
                        raw_group=r["raw_group"],
                        raw_tvg_name="",
                        raw_logo="",
                    )
                    to_update.append((std_name, cat, tvg_n, logo_u, rank, now, r["id"]))
                if to_delete:
                    conn.executemany("DELETE FROM streams WHERE id = ?", to_delete)
                if to_update:
                    conn.executemany(
                        """
                        UPDATE streams
                        SET std_name=?, category=?, tvg_name=?, logo_url=?, sort_order=?, updated_at=?
                        WHERE id=?
                        """,
                        to_update,
                    )
                    updated_cnt = len(to_update)
                conn.commit()
            finally:
                conn.close()
        write_static_outputs()
        return updated_cnt

    def sync_migu_vip_sync(self, standalone: bool = False) -> Dict[str, Any]:
        """按「部分采用」规则同步咪咕视频 VIP 频道入库（内置防风控懒加载代理标识）."""
        if standalone and not self._begin("migu", "正在按部分采用策略同步咪咕视频 VIP 频道..."):
            return {"ok": False, "error": "当前已有后台任务正在运行"}

        t_start = int(time.time())
        try:
            settings = get_settings()
            enabled = settings.get("migu_enabled", "false").lower() == "true"
            now = int(time.time())

            with _db_lock:
                conn = get_conn()
                try:
                    row = conn.execute(
                        "SELECT id FROM sources WHERE source_type='migu' OR url='migu://vip' LIMIT 1"
                    ).fetchone()
                    if row:
                        sid = int(row["id"])
                        conn.execute(
                            "UPDATE sources SET enabled=?, priority=180, name=? WHERE id=?",
                            (1 if enabled else 0, MIGU_SOURCE_NAME, sid),
                        )
                    else:
                        if not enabled:
                            conn.commit()
                            write_static_outputs()
                            if standalone:
                                self._finish("咪咕视频 VIP 源已关闭")
                            return {"ok": True, "adopted": 0, "summary": "咪咕视频 VIP 源已关闭"}
                        cur = conn.execute(
                            """
                            INSERT INTO sources (name, url, source_type, content, enabled, priority, note, created_at)
                            VALUES (?, 'migu://vip', 'migu', '', 1, 180, '按需实时鉴权取流 · 部分采用防风控保护', ?)
                            """,
                            (MIGU_SOURCE_NAME, now),
                        )
                        sid = int(cur.lastrowid)
                    conn.commit()
                finally:
                    conn.close()

            if not enabled:
                write_static_outputs()
                if standalone:
                    self._finish("咪咕视频 VIP 源已停用")
                return {"ok": True, "adopted": 0, "summary": "咪咕视频 VIP 源已停用"}

            migu_rows = migu_service.build_adopted_stream_rows(settings, sid)
            with _db_lock:
                conn = get_conn()
                try:
                    if migu_rows:
                        conn.executemany(
                            """
                            INSERT INTO streams (
                                source_id, raw_name, raw_group, std_name, category,
                                tvg_id, tvg_name, logo_url, url, url_hash,
                                ip_version, protocol, status, latency_ms, speed_kbps,
                                width, height, resolution, codec, probe_method,
                                quality_score, sort_order, last_checked_at, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(source_id, url_hash) DO UPDATE SET
                                raw_name=excluded.raw_name,
                                raw_group=excluded.raw_group,
                                std_name=excluded.std_name,
                                category=excluded.category,
                                tvg_name=excluded.tvg_name,
                                logo_url=excluded.logo_url,
                                status='online',
                                width=excluded.width,
                                height=excluded.height,
                                resolution=excluded.resolution,
                                codec=excluded.codec,
                                probe_method=excluded.probe_method,
                                quality_score=excluded.quality_score,
                                sort_order=excluded.sort_order,
                                updated_at=excluded.updated_at
                            """,
                            migu_rows,
                        )
                        keep_hashes = {r[9] for r in migu_rows}
                        existing = conn.execute(
                            "SELECT id, url_hash, pinned FROM streams WHERE source_id=?", (sid,)
                        ).fetchall()
                        stale = [(er["id"],) for er in existing if er["url_hash"] not in keep_hashes and not er["pinned"]]
                        if stale:
                            conn.executemany("DELETE FROM streams WHERE id=?", stale)
                    else:
                        conn.execute("DELETE FROM streams WHERE source_id=? AND pinned=0", (sid,))

                    conn.execute(
                        "UPDATE sources SET stream_count=?, last_sync_at=?, last_status='ok', last_error='' WHERE id=?",
                        (len(migu_rows), now, sid),
                    )
                    conn.commit()
                finally:
                    conn.close()

            write_static_outputs()
            summary = f"咪咕 VIP 部分采用已同步：精选注入 {len(migu_rows)} 个高画质频道"
            add_task_log("migu", "ok", summary, t_start, int(time.time()))
            if standalone:
                self._finish(summary)
            return {"ok": True, "adopted": len(migu_rows), "summary": summary}
        except Exception as exc:
            err = f"咪咕源同步失败: {exc}"
            add_task_log("migu", "error", err, t_start, int(time.time()))
            if standalone:
                self._finish(err)
            return {"ok": False, "error": err}

    def sync_sources_sync(self, source_id: Optional[int] = None, standalone: bool = True) -> Dict[str, Any]:
        """拉取并解析启用中的直播源（保留已有 URL 的历史测速与置顶信息）."""
        if standalone and not self._begin("sync", "正在同步上游直播源..."):
            return {"ok": False, "error": "当前已有后台任务正在运行"}

        t_start = int(time.time())
        try:
            settings = get_settings()
            normalizer = ChannelNormalizer(
                logo_template=settings.get("logo_template", ""),
                custom_aliases_raw=settings.get("custom_aliases", ""),
                blacklist_raw=settings.get("blacklist_keywords", ""),
            )
            sources = list_sources()
            if source_id is not None:
                target_only = [s for s in sources if s["id"] == source_id]
                if target_only and target_only[0].get("source_type") == "migu":
                    res_m = self.sync_migu_vip_sync(standalone=False)
                    if standalone:
                        self._finish(res_m.get("summary") or res_m.get("error") or "完成")
                    return res_m
                sources = [s for s in target_only if s.get("source_type") != "migu"]
            else:
                sources = [s for s in sources if s["enabled"] == 1 and s.get("source_type") != "migu"]

            with self._state_lock:
                self._total = len(sources)
                self._completed = 0

            total_imported = 0
            ok_sources = 0

            for idx, src in enumerate(sources):
                with self._state_lock:
                    if self._stop_flag:
                        break
                    self._phase = f"正在拉取解析: {src['name']} ({idx + 1}/{len(sources)})"

                sid = src["id"]
                now = int(time.time())
                try:
                    if src["source_type"] == "manual" or src["url"].startswith("local://"):
                        raw_text = src.get("content") or ""
                    else:
                        raw_text = _fetch_text_with_fallback(src["url"], timeout=18.0)

                    parsed_items = parse_playlist(raw_text)
                    valid_rows = []
                    seen_in_source = set()

                    for item in parsed_items:
                        uh = item["url_hash"]
                        if uh in seen_in_source:
                            continue
                        if normalizer.is_blacklisted(item["raw_name"], item["raw_group"], item["url"]):
                            continue
                        seen_in_source.add(uh)
                        std_name, cat, tvg_n, logo_u, rank, _ = normalizer.normalize(
                            raw_name=item["raw_name"],
                            raw_group=item["raw_group"],
                            raw_tvg_name=item["tvg_name"],
                            raw_logo=item["logo_url"],
                        )
                        valid_rows.append(
                            (
                                sid,
                                item["raw_name"],
                                item["raw_group"],
                                std_name,
                                cat,
                                item["tvg_id"] or tvg_n,
                                tvg_n,
                                logo_u,
                                item["url"],
                                uh,
                                item["ip_version"],
                                item["protocol"],
                                rank,
                                now,
                            )
                        )

                    with _db_lock:
                        conn = get_conn()
                        try:
                            if valid_rows:
                                conn.executemany(
                                    """
                                    INSERT INTO streams (
                                        source_id, raw_name, raw_group, std_name, category,
                                        tvg_id, tvg_name, logo_url, url, url_hash,
                                        ip_version, protocol, sort_order, updated_at
                                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                    ON CONFLICT(source_id, url_hash) DO UPDATE SET
                                        raw_name=excluded.raw_name,
                                        raw_group=excluded.raw_group,
                                        std_name=excluded.std_name,
                                        category=excluded.category,
                                        tvg_name=excluded.tvg_name,
                                        logo_url=excluded.logo_url,
                                        sort_order=excluded.sort_order,
                                        updated_at=excluded.updated_at
                                    """,
                                    valid_rows,
                                )
                                # 清理该源中已下架且未手动置顶的旧流
                                current_hashes = [r[9] for r in valid_rows]
                                existing = conn.execute(
                                    "SELECT id, url_hash, pinned FROM streams WHERE source_id = ?", (sid,)
                                ).fetchall()
                                keep_set = set(current_hashes)
                                stale_ids = [
                                    (er["id"],)
                                    for er in existing
                                    if er["url_hash"] not in keep_set and not er["pinned"]
                                ]
                                if stale_ids:
                                    conn.executemany("DELETE FROM streams WHERE id = ?", stale_ids)
                            elif src["source_type"] == "manual":
                                conn.execute("DELETE FROM streams WHERE source_id = ? AND pinned = 0", (sid,))

                            conn.execute(
                                """
                                UPDATE sources
                                SET stream_count=?, last_sync_at=?, last_status='ok', last_error=''
                                WHERE id=?
                                """,
                                (len(valid_rows), now, sid),
                            )
                            conn.commit()
                        finally:
                            conn.close()

                    total_imported += len(valid_rows)
                    ok_sources += 1
                except Exception as exc:
                    with _db_lock:
                        conn = get_conn()
                        try:
                            conn.execute(
                                "UPDATE sources SET last_sync_at=?, last_status='error', last_error=? WHERE id=?",
                                (now, str(exc)[:180], sid),
                            )
                            conn.commit()
                        finally:
                            conn.close()

                with self._state_lock:
                    self._completed = idx + 1

            # 若开启了咪咕 VIP 部分采用，一并刷新咪咕精选频道
            if source_id is None and settings.get("migu_enabled", "false").lower() == "true":
                m_res = self.sync_migu_vip_sync(standalone=False)
                total_imported += int(m_res.get("adopted") or 0)

            write_static_outputs()
            summary = f"成功同步 {ok_sources}/{len(sources)} 个源，入库对齐 {total_imported} 条候选流"
            add_task_log("sync", "ok", summary, t_start, int(time.time()))
            if standalone:
                self._finish(summary)
            return {"ok": True, "summary": summary, "imported": total_imported}
        except Exception as exc:
            err = f"同步异常: {exc}"
            add_task_log("sync", "error", err, t_start, int(time.time()))
            if standalone:
                self._finish(err)
            return {"ok": False, "error": err}

    def run_probe_sync(
        self,
        scope: str = "all",
        category: str = "",
        std_name: str = "",
        stream_ids: Optional[List[int]] = None,
        limit: int = 0,
        standalone: bool = True,
    ) -> Dict[str, Any]:
        """在独立事件循环中执行高并发真实流深度测速."""
        if standalone and not self._begin("probe", "正在准备并发深度测速队列..."):
            return {"ok": False, "error": "当前已有后台任务正在运行"}

        t_start = int(time.time())
        try:
            settings = get_settings()
            concurrency = max(2, min(64, int(settings.get("concurrency") or 24)))
            timeout = max(2.5, float(settings.get("probe_timeout_sec") or 6.5))
            sample_bytes = max(65536, int(settings.get("sample_bytes") or 327680))
            ip_pref = settings.get("ip_preference", "ipv6_first")
            reject_loops = settings.get("reject_static_loops", "true").lower() == "true"

            sql = """
                SELECT st.id, st.std_name, st.url, st.ip_version, st.fail_streak, s.priority AS source_priority
                FROM streams st
                JOIN sources s ON st.source_id = s.id
                WHERE s.enabled = 1 AND st.disabled = 0
            """
            params: List[Any] = []
            if stream_ids:
                placeholders = ",".join("?" for _ in stream_ids)
                sql += f" AND st.id IN ({placeholders})"
                params.extend(stream_ids)
            else:
                # 防风控保护：批量并发测速默认跳过咪咕懒加载动态流，避免瞬间高频请求触发会员账号风控
                sql += " AND st.protocol != 'migu-vip'"
                if scope == "untested":
                    sql += " AND st.status = 'untested'"
                elif scope == "online":
                    sql += " AND st.status = 'online'"
                elif scope == "standard":
                    sql += " AND st.sort_order < 9000"
                if category:
                    sql += " AND st.category = ?"
                    params.append(category)
                if std_name:
                    sql += " AND st.std_name = ?"
                    params.append(std_name)

            sql += " ORDER BY st.pinned DESC, st.sort_order ASC, s.priority DESC"
            if limit > 0:
                sql += f" LIMIT {int(limit)}"

            with _db_lock:
                conn = get_conn()
                try:
                    targets = [dict(r) for r in conn.execute(sql, params).fetchall()]
                finally:
                    conn.close()

            total = len(targets)
            with self._state_lock:
                self._total = total
                self._completed = 0
                self._online = 0
                self._offline = 0

            if total == 0:
                msg = "没有符合筛选条件的待测速直播流"
                if standalone:
                    self._finish(msg)
                return {"ok": True, "summary": msg, "tested": 0, "online": 0}

            async def _batch_runner() -> None:
                sem = asyncio.Semaphore(concurrency)
                pending_updates: List[tuple] = []
                flush_lock = asyncio.Lock()

                async def _flush_db() -> None:
                    nonlocal pending_updates
                    if not pending_updates:
                        return
                    batch = pending_updates
                    pending_updates = []
                    now_ts = int(time.time())
                    with _db_lock:
                        conn = get_conn()
                        try:
                            conn.executemany(
                                """
                                UPDATE streams
                                SET status=?, latency_ms=?, speed_kbps=?, width=?, height=?,
                                    resolution=?, codec=?, fps=?, resolved_ip_version=?,
                                    probe_method=?, fail_reason=?, fail_streak=?,
                                    quality_score=?, last_checked_at=?, updated_at=?
                                WHERE id=?
                                """,
                                [row + (now_ts, now_ts, sid) for (sid, *row) in batch],
                            )
                            conn.commit()
                        finally:
                            conn.close()

                async def _worker(item: Dict[str, Any]) -> None:
                    async with sem:
                        with self._state_lock:
                            if self._stop_flag:
                                return
                        res = await probe_single_stream(
                            url=item["url"],
                            timeout=timeout,
                            sample_bytes=sample_bytes,
                            ip_preference=ip_pref,
                            reject_static_loops=reject_loops,
                            source_priority=int(item.get("source_priority") or 80),
                            literal_ip_version=item.get("ip_version", "domain"),
                        )
                        is_ok = res["status"] == "online"
                        new_streak = 0 if is_ok else int(item.get("fail_streak") or 0) + 1

                        record = (
                            item["id"],
                            res["status"],
                            res["latency_ms"],
                            res["speed_kbps"],
                            res["width"],
                            res["height"],
                            res["resolution"],
                            res["codec"],
                            res["fps"],
                            res["resolved_ip_version"],
                            res["probe_method"],
                            res["fail_reason"],
                            new_streak,
                            res["quality_score"],
                        )

                        async with flush_lock:
                            pending_updates.append(record)
                            with self._state_lock:
                                self._completed += 1
                                if is_ok:
                                    self._online += 1
                                else:
                                    self._offline += 1
                                self._phase = (
                                    f"测速中 [{self._completed}/{total}] {item['std_name']} "
                                    f"(在线 {self._online} / 淘汰 {self._offline})"
                                )
                            if len(pending_updates) >= 16:
                                await _flush_db()

                await asyncio.gather(*(_worker(t) for t in targets))
                async with flush_lock:
                    await _flush_db()

            asyncio.run(_batch_runner())
            write_static_outputs()

            with self._state_lock:
                done_cnt = self._completed
                ok_cnt = self._online
                bad_cnt = self._offline

            summary = f"完成 {done_cnt} 条流真实测速：可用高清流 {ok_cnt} 条，剔除失效/假源 {bad_cnt} 条"
            add_task_log("probe", "ok", summary, t_start, int(time.time()))
            if standalone:
                self._finish(summary)
            return {"ok": True, "summary": summary, "tested": done_cnt, "online": ok_cnt, "offline": bad_cnt}
        except Exception as exc:
            err = f"测速任务异常: {exc}"
            add_task_log("probe", "error", err, t_start, int(time.time()))
            if standalone:
                self._finish(err)
            return {"ok": False, "error": err}

    def sync_epg_sync(self, standalone: bool = True) -> Dict[str, Any]:
        if standalone and not self._begin("epg", "正在同步并解析 XMLTV EPG 电子节目单..."):
            return {"ok": False, "error": "当前已有后台任务正在运行"}
        t_start = int(time.time())
        try:
            settings = get_settings()
            res = epg_manager.sync_from_urls(settings.get("epg_urls", ""))
            if res.get("ok"):
                summary = f"EPG 节目单已同步：{res['channels']} 个频道，{res['programmes']} 条节目预告"
                add_task_log("epg", "ok", summary, t_start, int(time.time()))
                if standalone:
                    self._finish(summary)
                return {"ok": True, "summary": summary, **res}
            else:
                err = str(res.get("error") or "EPG 同步失败")
                add_task_log("epg", "error", err, t_start, int(time.time()))
                if standalone:
                    self._finish(err)
                return {"ok": False, "error": err}
        finally:
            if standalone and self._running:
                self._finish("EPG 同步结束")

    def run_full_pipeline_async(self, probe_scope: str = "standard") -> bool:
        """异步后台一键执行：同步订阅源 -> 同步 EPG -> 深度测速优选 -> 生成订阅."""
        if not self._begin("pipeline", "正在启动全流程更新流水线..."):
            return False

        def _job() -> None:
            t0 = int(time.time())
            try:
                self.sync_sources_sync(standalone=False)
                with self._state_lock:
                    if not self._stop_flag:
                        self._phase = "正在同步 XMLTV EPG 节目单..."
                if not self._stop_flag:
                    self.sync_epg_sync(standalone=False)
                if not self._stop_flag:
                    self.run_probe_sync(scope=probe_scope, standalone=False)
                summary = f"一键全流程更新完成（在线流 {self._online} 条）"
                add_task_log("pipeline", "ok", summary, t0, int(time.time()))
                self._finish(summary)
            except Exception as exc:
                self._finish(f"流水线异常: {exc}")

        threading.Thread(target=_job, daemon=True).start()
        return True

    def launch_in_background(self, fn, *args, **kwargs) -> None:
        threading.Thread(target=fn, args=args, kwargs=kwargs, daemon=True).start()

    def start_auto_scheduler(self) -> None:
        """常驻后台定时巡检线程（适配 Mac / NAS / 软路由 / VPS 24h 运行）."""
        if self._daemon_started:
            return
        self._daemon_started = True
        self._last_auto_run = int(time.time())

        def _loop() -> None:
            while True:
                time.sleep(60)
                try:
                    settings = get_settings()
                    hours = float(settings.get("auto_sync_hours") or 0)
                    if hours <= 0:
                        continue
                    now = int(time.time())
                    if now - self._last_auto_run >= int(hours * 3600):
                        self._last_auto_run = now
                        if not self._running:
                            self.run_full_pipeline_async(probe_scope="all")
                except Exception:
                    pass

        threading.Thread(target=_loop, daemon=True).start()


coordinator = TaskCoordinator()
