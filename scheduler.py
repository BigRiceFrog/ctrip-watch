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
from notify import Notifier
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
            # 按用户周期：now - last_poll >= interval*60 + jitter*60 才执行
            due_at = s["last_poll"] + s["interval_minutes"] * 60 \
                     + random.uniform(0, max(1, s["jitter_minutes"]) * 60)
            if now < due_at:
                continue
            if self.relay.running():
                LOG.info("有登录进行中，本轮跳过用户 %s", u["username"])
                continue
            notifier = Notifier({"notify": {
                "webhook": s["webhook"],
                "min_change": s["min_change"],
                "mock": s["mock"]}})
            for w in watches:
                try:
                    self.check_watch(w, uid, notifier)
                except Exception as e:
                    LOG.warning("用户 %s 关注 %d 查询异常：%s",
                                u["username"], w["id"], e)
                time.sleep(random.uniform(3, 8))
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
        low = store.save_results(wid, flights)
        st = store.get_push_state(wid)
        last_push = st["last_push_low"] if st else None
        pushed = False
        if last_push is None:
            pushed = notifier.send(
                notifier.price_change(watch, None, low, flights))
        elif force or (low != last_push
                       and abs(low - last_push) >= notifier.min_change):
            pushed = notifier.send(
                notifier.price_change(watch, last_push, low, flights))
        if pushed:
            store.set_push_state(wid, low)
        return {"ok": True, "low": low, "count": len(flights),
                "pushed": pushed}
