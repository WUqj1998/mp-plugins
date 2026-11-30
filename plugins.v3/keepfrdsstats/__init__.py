import re
import urllib.request
from datetime import datetime
from threading import Thread
from typing import Any, Dict, List, Optional, Tuple

from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from app.core.event import eventmanager, Event
from app.db.site_oper import SiteOper
from app.log import logger
from app.plugins import _PluginBase
from app.schemas.types import EventType

# ---------------------------------------------------------------- 站点解析
# 朋友（PT@KEEPFRDS）是 NexusPHP 魔改：做种数在 userbar 里是**裸数字**，
#   分享率： 3.611 上传量： 3.612 TiB 下载量： 1.000 TiB | 456 0 可连接： 未知
# `456` = 做种、`0` = 下载中，前面没有任何「做种」标签 ⇒ MP 自带的解析器取不到，
# siteuserdata.seeding 长期是 0（不是真没做种）。本插件只负责把这个洞补上。
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36")

RE_USER = re.compile(r"欢迎回来,\s*(\S+)")
RE_LEVEL = re.compile(r"欢迎回来,\s*\S+\s*\(\s*([^)\n]{1,40}?)\s*\)")
RE_RATIO = re.compile(r"分享率\s*[:：]\s*([\d.]+)")
RE_UP = re.compile(r"上传量\s*[:：]\s*([\d.]+\s*[KMGT]i?B)")
RE_DOWN = re.compile(r"下载量\s*[:：]\s*([\d.]+\s*[KMGT]i?B)")
RE_SEEDING = re.compile(r"下载量\s*[:：]\s*[\d.]+\s*[KMGT]i?B\s*[|｜]\s*(\d+)\s+(\d+)")
RE_BONUS = re.compile(r"魔力值\s*\[\s*使用\s*\]\s*[:：]\s*([\d,]+(?:\.\d+)?)")
RE_SEED_RATE = re.compile(r"做种率（魔力值/下载量）\s*[:：]\s*([\d.]+)")
RE_SEED_TIME = re.compile(r"做种时间\s*[:：]\s*([^\n]{0,24})")
RE_JOIN = re.compile(r"加入日期\s*[\n\s]*(\d{4}-\d{2}-\d{2})")
RE_UID = re.compile(r"userdetails\.php\?id=(\d+)")

_UNIT = {"K": 1024, "M": 1024 ** 2, "G": 1024 ** 3, "T": 1024 ** 4}


def _html_to_text(raw: str) -> str:
    """去脚本/样式/标签，压缩空白；保留换行以便按行取字段。"""
    txt = re.sub(r"<script.*?</script>", " ", raw, flags=re.S | re.I)
    txt = re.sub(r"<style.*?</style>", " ", txt, flags=re.S | re.I)
    txt = re.sub(r"<br\s*/?>|</tr>|</div>|</td>", "\n", txt, flags=re.I)
    txt = re.sub(r"<[^>]+>", " ", txt)
    txt = txt.replace("&nbsp;", " ").replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
    return re.sub(r"[ \t\u00a0]+", " ", txt)


def _size_to_bytes(text: Optional[str]) -> Optional[int]:
    """把「3.612 TB」这类文本换成整数字节；必须取整，double 小数会让 MP 的
    SiteUserData 校验（upload/download 声明为 int）失败，进而整页 500。"""
    if not text:
        return None
    m = re.match(r"\s*([\d.]+)\s*([KMGT])i?B", text, re.I)
    if not m:
        return None
    try:
        return round(float(m.group(1)) * _UNIT[m.group(2).upper()])
    except (KeyError, ValueError):
        return None


def _http_get(url: str, cookie: str, timeout: int = 20) -> str:
    req = urllib.request.Request(url, headers={
        "Cookie": cookie or "",
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    for enc in ("utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def parse_keepfrds(text: str) -> Dict[str, Any]:
    """从朋友站的页面文本里取账号数据（只认页面原文，取不到就留空）。"""
    out: Dict[str, Any] = {}
    m = RE_USER.search(text)
    if m:
        out["username"] = m.group(1)
    m = RE_LEVEL.search(text)
    if m:
        out["user_level"] = m.group(1)
    m = RE_RATIO.search(text)
    if m:
        out["ratio"] = float(m.group(1))
    for key, rx in (("upload", RE_UP), ("download", RE_DOWN)):
        m = rx.search(text)
        if m:
            val = _size_to_bytes(m.group(1))
            if val is not None:
                out[key] = val
    m = RE_SEEDING.search(text)
    if m:
        out["seeding"] = int(m.group(1))
        out["leeching"] = int(m.group(2))
    m = RE_BONUS.search(text)
    if m:
        try:
            out["bonus"] = float(m.group(1).replace(",", ""))
        except ValueError:
            pass
    m = RE_SEED_RATE.search(text)
    if m:
        out["seed_rate"] = m.group(1)
    m = RE_SEED_TIME.search(text)
    if m:
        out["seed_time"] = m.group(1).strip()
    m = RE_JOIN.search(text)
    if m:
        out["join_at"] = m.group(1)
    return out


class keepfrdsstats(_PluginBase):
    """朋友（PT@KEEPFRDS）站点数据：抓个人页补齐 MP 缺失的做种数等字段。"""

    # 插件元数据
    plugin_name = "朋友站点数据"
    plugin_desc = "抓取 PT@KEEPFRDS 个人页（含做种数裸数字），补齐 MP 站点数据里缺失/为 0 的字段"
    plugin_icon = "mdi-account-sync"
    plugin_version = "1.0.2"
    plugin_author = "local"
    plugin_config_prefix = "keepfrdsstats_"
    plugin_order = 40
    auth_level = 1

    # 配置
    _enabled: bool = False
    _domain: str = "keepfrds.com"          # MP 里的 site.domain（朋友站是 keepfrds.com，不带 pt.）
    _base_url: str = "https://pt.keepfrds.com"   # 实际抓取的站点地址
    _site_name: str = "朋友"
    _uid: str = ""
    _hour: int = 8            # 每天几点抓一次（抓取/外部请求一天只这一次）
    _write_mp: bool = True
    _notify: bool = False

    # 运行时
    _siteoper: Optional[SiteOper] = None
    _last: Dict[str, Any] = {}

    def init_plugin(self, config: dict = None) -> None:
        self._siteoper = SiteOper()
        if config:
            self._enabled = bool(config.get("enabled", False))
            self._domain = (config.get("domain") or "keepfrds.com").strip()
            self._base_url = (config.get("base_url") or "https://pt.keepfrds.com").strip().rstrip("/")
            self._site_name = (config.get("site_name") or "朋友").strip()
            self._uid = str(config.get("uid") or "").strip()
            try:
                self._hour = min(23, max(0, int(config.get("hour", 8))))
            except (TypeError, ValueError):
                self._hour = 8
            self._write_mp = bool(config.get("write_mp", True))
            self._notify = bool(config.get("notify", False))
        self._last = self.get_data("latest") or {}
        if self._enabled:
            # 启动即确认一次配置可用（失败只记日志，不阻塞启用）
            logger.info(f"【{self.plugin_name}】已启用：{self._domain}，每天 {self._hour}:00 抓取一次，"
                        f"写回 MP={'开' if self._write_mp else '关'}（MP 刷新后按缓存补写）")

    def get_state(self) -> bool:
        return self._enabled

    # ------------------------------------------------------------ 抓取
    def _site(self):
        """MP 里的站点记录。先按 domain 查，查不到按站名兜底
        （朋友站 site.domain=keepfrds.com，而抓取要用 pt.keepfrds.com）。"""
        if not self._siteoper:
            return None
        site = self._siteoper.get_by_domain(self._domain)
        if site:
            return site
        try:
            for s in self._siteoper.list():
                if (s.name or "").strip() == self._site_name:
                    return s
        except Exception as e:  # noqa: BLE001
            logger.warning(f"【{self.plugin_name}】按站名查站点失败：{e}")
        return None

    def _cookie(self) -> str:
        site = self._site()
        return (site.cookie or "") if site else ""

    def _base(self) -> str:
        site = self._site()
        if self._base_url:
            return self._base_url
        if site and site.url:
            return site.url.rstrip("/")
        return f"https://pt.{self._domain}"

    def _resolve_uid(self, home_html: str) -> str:
        if self._uid:
            return self._uid
        m = RE_UID.search(home_html or "")
        return m.group(1) if m else ""

    def fetch(self) -> Dict[str, Any]:
        """抓首页拿 uid → 抓个人详情页 → 解析。返回结构化结果（含 ok/error）。"""
        cookie = self._cookie()
        if not cookie:
            return {"ok": False, "error": f"MP 站点 {self._domain}/{self._site_name} 没有 cookie"}
        base = self._base()
        try:
            home = _http_get(base + "/", cookie)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": f"首页请求失败：{type(e).__name__}: {e}"}
        if "login.php" in home and "欢迎回来" not in home:
            return {"ok": False, "error": "首页落到登录页（cookie 失效）"}
        uid = self._resolve_uid(home)
        if not uid:
            return {"ok": False, "error": "没能从首页取到 uid（userdetails.php?id=）"}
        url = f"{base}/userdetails.php?id={uid}"
        try:
            page = _http_get(url, cookie)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": f"个人页请求失败：{type(e).__name__}: {e}"}
        data = parse_keepfrds(_html_to_text(page))
        if not data.get("username"):
            return {"ok": False, "error": "个人页没解析出用户名（页面结构变了或未登录）"}
        data.update({
            "ok": True, "uid": uid, "url": url,
            "fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        })
        return data

    # ------------------------------------------------------------ 写回 MP
    def _write_userdata(self, data: Dict[str, Any]) -> str:
        """把抓到的数据写进 siteuserdata 当日行（存在则更新第一行，不存在则插入）。"""
        payload: Dict[str, Any] = {"err_msg": ""}
        for key in ("username", "user_level", "join_at", "ratio", "upload", "download", "seeding"):
            if data.get(key) is not None:
                payload[key] = data[key]
        if len(payload) <= 1:
            return "无有效字段，未写回"
        site = self._site()
        domain = (site.domain if site and site.domain else self._domain)
        name = (site.name if site and site.name else self._site_name)
        try:
            self._siteoper.update_userdata(domain=domain, name=name, payload=payload)
        except Exception as e:  # noqa: BLE001
            logger.error(f"【{self.plugin_name}】写回 MP 失败：{type(e).__name__}: {e}")
            return f"写回失败：{e}"
        return "已写回 MP"

    # ------------------------------------------------------------ 刷新
    def refresh(self) -> Dict[str, Any]:
        data = self.fetch()
        if not data.get("ok"):
            logger.warning(f"【{self.plugin_name}】抓取失败：{data.get('error')}")
            self.save_data("latest", {**self._last, "last_error": data.get("error"),
                                      "checked_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")})
            self._last = self.get_data("latest") or {}
            return data
        mp_msg = self._write_userdata(data) if self._write_mp else "未开启写回"
        data["mp_msg"] = mp_msg
        data.pop("ok", None)
        self.save_data("latest", data)
        self._last = data
        logger.info(f"【{self.plugin_name}】{data.get('username')} 分享率 {data.get('ratio')} "
                    f"做种 {data.get('seeding')} / 下载中 {data.get('leeching')}；{mp_msg}")
        return {"ok": True, **data}

    def _bg_refresh(self) -> None:
        Thread(target=self.refresh, daemon=True).start()

    # ------------------------------------------------------------ 事件：MP 刷新后补写
    @eventmanager.register(EventType.SiteRefreshed)
    def on_site_refreshed(self, event: Event):
        """
        MP 每次站点数据刷新都会把朋友站的 seeding 覆写成 0 —— 刷新一结束就用**上次抓到的数据**补写。
        这里**不发外部请求**（抓取频率是每天一次），只把缓存值写回；没有缓存才退化成抓一次。
        只处理批量刷新（site_id == '*'），单站刷新与我们无关。
        """
        if not self._enabled or not self._write_mp:
            return
        data = event.event_data or {}
        if data.get("site_id") != "*":
            return
        last = self._last or {}
        if not last.get("username"):
            logger.info(f"【{self.plugin_name}】暂无抓取缓存，补写时改为现场抓一次")
            self._bg_refresh()
            return
        msg = self._write_userdata(last)
        logger.info(f"【{self.plugin_name}】站点数据刷新完成，用缓存补写做种数 "
                    f"{last.get('seeding')}：{msg}")

    # ------------------------------------------------------------ 定时服务
    def get_service(self) -> List[Dict[str, Any]]:
        """每天抓一次（用户 2026-11-29 要求：做种数一天一次足够，不必高频抓站点）。"""
        if not self._enabled:
            return []
        return [{
            "id": f"{self.__class__.__name__}Daily",
            "name": f"{self.plugin_name}每日抓取",
            "trigger": CronTrigger.from_crontab(f"0 {self._hour} * * *"),
            "func": self.refresh,
            "kwargs": {},
        }]

    def stop_service(self) -> None:
        pass

    # ------------------------------------------------------------ API
    def get_api(self) -> List[Dict[str, Any]]:
        return [{
            "path": "/refresh",
            "endpoint": self.refresh,
            "methods": ["POST", "GET"],
            "auth": "bear",
            "summary": "立即抓取并写回",
        }, {
            "path": "/status",
            "endpoint": self.get_status,
            "methods": ["GET"],
            "auth": "bear",
            "summary": "最近一次抓取结果",
        }]

    def get_status(self) -> Dict[str, Any]:
        return {"last": self._last, "enabled": self._enabled, "domain": self._domain,
                "base_url": self._base_url, "hour": self._hour,
                "write_mp": self._write_mp}

    # ------------------------------------------------------------ 表单
    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        return [{
            "component": "VForm",
            "content": [
                {"component": "VRow", "content": [
                    {"component": "VCol", "props": {"cols": 12, "md": 3}, "content": [
                        {"component": "VSwitch", "props": {"model": "enabled", "label": "启用插件"}}]},
                    {"component": "VCol", "props": {"cols": 12, "md": 3}, "content": [
                        {"component": "VSwitch", "props": {"model": "write_mp", "label": "写回 MP 站点数据"}}]},
                    {"component": "VCol", "props": {"cols": 12, "md": 3}, "content": [
                        {"component": "VTextField", "props": {"model": "hour", "label": "每天几点抓取（0-23）",
                                                              "type": "number", "min": 0, "max": 23}}]},
                    {"component": "VCol", "props": {"cols": 12, "md": 3}, "content": [
                        {"component": "VTextField", "props": {"model": "uid", "label": "UID（可留空自动识别）"}}]},
                ]},
                {"component": "VRow", "content": [
                    {"component": "VCol", "props": {"cols": 12, "md": 3}, "content": [
                        {"component": "VTextField", "props": {"model": "domain", "label": "MP 站点 domain",
                                                             "placeholder": "keepfrds.com"}}]},
                    {"component": "VCol", "props": {"cols": 12, "md": 3}, "content": [
                        {"component": "VTextField", "props": {"model": "site_name", "label": "MP 站点名",
                                                             "placeholder": "朋友"}}]},
                    {"component": "VCol", "props": {"cols": 12, "md": 6}, "content": [
                        {"component": "VTextField", "props": {"model": "base_url", "label": "抓取地址",
                                                             "placeholder": "https://pt.keepfrds.com"}}]},
                ]},
                {"component": "VRow", "content": [
                    {"component": "VCol", "props": {"cols": 12}, "content": [
                        {"component": "VAlert", "props": {
                            "type": "info", "variant": "tonal", "density": "compact",
                            "text": "做种数在站点 userbar 里是裸数字（下载量：… | 456 0），MP 自带解析器取不到，"
                                    "所以本插件抓个人页补齐；cookie 直接用 MP 里该站点的配置。"}}]},
                ]},
            ],
        }], {
            "enabled": False,
            "domain": "keepfrds.com",
            "base_url": "https://pt.keepfrds.com",
            "site_name": "朋友",
            "uid": "",
            "hour": 8,
            "write_mp": True,
        }

    # ------------------------------------------------------------ 详情页
    def get_page(self) -> Optional[List[dict]]:
        d = self._last or {}
        if not d:
            return [{"component": "VAlert", "props": {
                "type": "info", "variant": "tonal",
                "text": "还没有数据。启用插件后点「立即刷新」，或等定时任务。"}}]
        rows = [
            ("用户名", d.get("username") or "-"),
            ("等级", d.get("user_level") or "-"),
            ("分享率", d.get("ratio") if d.get("ratio") is not None else "-"),
            ("上传", self._fmt(d.get("upload"))),
            ("下载", self._fmt(d.get("download"))),
            ("做种 / 下载中", f"{d.get('seeding', '-')} / {d.get('leeching', '-')}"),
            ("魔力值", d.get("bonus") if d.get("bonus") is not None else "-"),
            ("做种率", d.get("seed_rate") or "-"),
            ("做种时间", d.get("seed_time") or "-"),
            ("加入日期", d.get("join_at") or "-"),
            ("个人页", d.get("url") or "-"),
            ("抓取时间", d.get("fetched_at") or "-"),
            ("写回状态", d.get("mp_msg") or "-"),
        ]
        if d.get("last_error"):
            rows.append(("最近错误", d.get("last_error")))
        return [{
            "component": "VTable",
            "props": {"density": "compact", "hover": True},
            "content": [{
                "component": "tbody",
                "content": [{"component": "tr", "content": [
                    {"component": "td", "props": {"class": "text-caption"}, "text": k},
                    {"component": "td", "text": str(v)},
                ]} for k, v in rows],
            }],
        }]

    @staticmethod
    def _fmt(v) -> str:
        try:
            v = float(v or 0)
        except (TypeError, ValueError):
            return "-"
        if v >= 1024 ** 4:
            return f"{v / 1024 ** 4:.2f} TiB"
        if v >= 1024 ** 3:
            return f"{v / 1024 ** 3:.2f} GiB"
        if v >= 1024 ** 2:
            return f"{v / 1024 ** 2:.2f} MiB"
        return f"{v:.0f} B"
