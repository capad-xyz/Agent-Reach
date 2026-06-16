# -*- coding: utf-8 -*-
"""Web — any URL via an escalating open-source unlocker.

Ladder (see agent_reach.unlocker): curl_cffi -> Jina Reader -> stealth-browser.
Always available; falls back gracefully when a bot-wall blocks one backend.
"""

from .base import Channel
from .. import unlocker


class WebChannel(Channel):
    name = "web"
    description = "任意网页"
    # Ordered ladder; the base-class failover/override machinery walks this list.
    backends = ["curl_cffi", "Jina Reader", "stealth-browser"]
    tier = 0

    def can_handle(self, url: str) -> bool:
        return True  # Fallback — handles any URL

    def check(self, config=None):
        # 恒可用兜底渠道：不做网络探测，保持零开销。
        self.active_backend = self.backends[0]
        return "ok", "升级式抓取 unlocker：curl_cffi -> Jina Reader -> stealth-browser"

    def read(self, url: str, config=None) -> str:
        """读取网页正文，按 backends 顺序逐级升级直到拿到真实内容。"""
        order = self.ordered_backends(config)
        result = unlocker.fetch(url, backends=order)
        self.active_backend = result.backend
        return result.text
