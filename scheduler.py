"""APScheduler 轮询：每 5 分钟 tick 一次，按各用户自己的周期执行其关注。

每个用户有独立的 webhook / min_change / mock / interval / jitter，
调度器从 user_settings 表读取并在 tick 时按各自周期决定是否轮询。
"""
import logging
import random
import time

from apscheduler.schedulers.background import BackgroundScheduler

import ctrip
import fliggy
import session
import store
from notify import Notifier, old_price, prev_index
from session import LoginRelay

LOG = logging.getLogger("scheduler")

TICK_MINUTES = 5

# 平台 → 爬虫模块（都提供 search_flights(from,to,date,user_data_dir)）
CRAWLERS = {"ctrip": ctrip, "fliggy": fliggy}


class Poller:
    def __init__(self, cfg: dict, relay: LoginRelay):
        self.relay = relay
        self._sched = BackgroundScheduler()

    def start(self):
        self._sched.add_job(self.tick, "interval",
                            minutes=TICK_MINUTES,
                            id="poll", max_instances=1, coalesce=True)
        self._sched.start()
        LOG.info("定时轮询已启动：每 %d 分钟 tick 一次，按用户周期执行",
                 TICK_MINUTES)

    def shutdown(self):
        try:
            self._sched.shutdown(wait=False)
        except Exception:
            pass

    def tick(self):
        now = time.time()
        for u in store.list_users():
            uid = u["id"]
            s = store.get_settings(uid)
            watches = store.list_watches(uid)
            if not watches:
                continue
            # 按用户周期：now - last_poll >= interval + jitter 才执行。
            # 抖动必须由 last_poll 派生（而不是每 tick 重新随机），
            # 否则每次 tick 的到点时间都在漂移，实际执行会被无限推迟。
            jit = random.Random(f"{uid}:{int(s['last_poll'])}").uniform(
                0, max(0, s["jitter_minutes"]) * 60)
            due_at = s["last_poll"] + s["interval_minutes"] * 60 + jit
            if now < due_at:
                LOG.debug("用户 %s 未到轮询时间，还剩 %.0f 秒",
                          u["username"], due_at - now)
                continue
            if self.relay.running():
                LOG.info("有登录进行中，本轮跳过用户 %s", u["username"])
                continue
            LOG.info("开始轮询用户 %s：%d 条关注，间隔 %d±%d 分钟",
                     u["username"], len(watches), s["interval_minutes"],
                     s["jitter_minutes"])
            notifier = Notifier({"notify": {
                "webhook": s["webhook"],
                "corp_id": s["corp_id"],
                "agent_id": s["agent_id"],
                "app_secret": s["app_secret"],
                "touser": s["touser"],
                "msg_type": s["msg_type"],
                "min_change": s["min_change"],
                "mock": s["mock"]}})
            for i, w in enumerate(watches):
                try:
                    self.check_watch(w, uid, notifier)
                except Exception as e:
                    LOG.warning("用户 %s 关注 %d 查询异常：%s",
                                u["username"], w["id"], e)
                # 同一轮内多条关注顺序查询（不并发），但每条之间要留足
                # 真人级间隔：3-8 秒连续查同账号同航线容易被风控判成脚本，
                # 拉动空列表。携程比飞猪敏感，间隔再拉长一档。
                if i < len(watches) - 1:
                    lo, hi = ((30, 60) if w.get("platform") == "ctrip"
                              else (20, 45))
                    gap = random.uniform(lo, hi)
                    LOG.info("下一条关注 %d 秒后查询", int(gap))
                    time.sleep(gap)
            store.touch_poll(uid)

    def check_watch(self, watch: dict, uid: int, notifier: Notifier,
                    force: bool = False) -> dict:
        """查一条航线：按平台选爬虫，落库 + 变化检测推送。force=True 必推。"""
        wid = watch["id"]
        platform = watch.get("platform", "ctrip")
        crawler = CRAWLERS.get(platform, ctrip)
        label = session.PLATFORMS.get(platform, {}).get("label", platform)
        try:
            flights = crawler.search_flights(
                watch["from_code"], watch["to_code"],
                watch["dep_date"], session.profile_dir(platform, uid))
        except (ctrip.LoginRequired, fliggy.LoginRequired) as e:
            store.mark_check(wid, str(e))
            notifier.send(f"⚠️ {label}登录失效：{e}\n"
                          f"请打开监控页面重新扫码（{watch['from_code']}"
                          f"→{watch['to_code']} {watch['dep_date']}）")
            return {"ok": False, "error": "login"}
        except Exception as e:
            store.mark_check(wid, str(e)[:200])
            LOG.warning("查询失败 w%d：%s", wid, e)
            return {"ok": False, "error": str(e)[:200]}
        if not flights:
            store.mark_check(wid, "无航班数据")
            return {"ok": False, "error": "empty"}
        # 先取上一次快照（save 之后就被新批次覆盖了）
        prev = store.latest_snapshot(wid)
        low = store.save_results(wid, flights)
        # 按航班比对：同一实际航班（起降时刻 + 机场 + 航班号）价格较上次
        # 查询变化达到阈值即推送。共享航班会共用「时刻+机场」，所以键里
        # 必须带航班号，否则组内最低价会被当成每班的上次价，造成假涨跌。
        exact, bycode, bygroup = prev_index(prev)
        th = max(0.0, notifier.min_change)
        matched = changed = 0
        for f in flights:
            old = old_price(f, exact, bycode, bygroup)
            if old is None:
                continue
            matched += 1
            # 阈值 0 时 abs(0) >= 0 恒真，必须额外要求价格真变了，
            # 否则每次轮询（价格完全没变）都会误判成有变化并推送。
            if f["price"] != old and abs(f["price"] - old) >= th:
                changed += 1
        pushed = False
        if not prev:
            # 首次监控：推基线
            pushed = notifier.push_price_change(watch, None, low,
                                                flights, prev)
        elif force or changed:
            # force=手动点「推送」；changed>0 才说明确有价格变化
            prev_low = min(p["price"] for p in prev)
            pushed = notifier.push_price_change(watch, prev_low, low,
                                                flights, prev)
        elif matched == 0:
            LOG.warning("w%d 旧快照与本次结果无法匹配（可比对 0/%d 班），"
                        "本轮不推送", wid, len(flights))
        else:
            LOG.info("w%d 价格无变化（可比对 %d/%d 班），不推送",
                     wid, matched, len(flights))
        if pushed:
            store.set_push_state(wid, low)
        return {"ok": True, "low": low, "count": len(flights),
                "pushed": pushed}
