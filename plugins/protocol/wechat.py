# Copyright (c) 2024-2026 Macast contributors.
#
# WeChat Video Channel (视频号) casting support for Macast.
# WeChat uses standard DLNA, but CDN URLs require media-player /
# MicroMessenger style HTTP headers; otherwise mpv gets HTTP 403.
#
# Macast Metadata
# <macast.title>WeChat Protocol</macast.title>
# <macast.protocol>WeChatProtocol</macast.protocol>
# <macast.platform>darwin,win32,linux</macast.platform>
# <macast.version>0.1</macast.version>
# <macast.host_version>0.7</macast.host_version>
# <macast.author>Macast</macast.author>
# <macast.desc>Advertise as a smart TV and inject WeChat CDN headers so 视频号 / 微信 cast URLs can play in mpv.</macast.desc>

import logging
import re
from urllib.parse import urlparse

import cherrypy

from macast.protocol import DLNAProtocol, DLNAHandler
from macast.utils import Setting, load_xml, XMLPath

logger = logging.getLogger("WeChatProtocol")
logger.setLevel(logging.DEBUG)

WECHAT_USER_AGENT = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148 "
    "MicroMessenger/8.0.79"
)

WECHAT_REFERER = "https://mp.weixin.qq.com/"

WECHAT_HOST_PATTERNS = (
    r"(^|\.)finder\.video\.qq\.com$",
    r"(^|\.)wxlivecdn\.com$",
    r"(^|\.)wxapp\.tc\.qq\.com$",
    r"(^|\.)v\.qq\.com$",
    r"(^|\.)video\.qq\.com$",
    r"(^|\.)snsvideo\.",
    r"(^|\.)findermp\.video\.qq\.com$",
)


def is_wechat_media_url(url: str) -> bool:
    if not url:
        return False
    lowered = url.lower()
    if "x-snsvideoflag" in lowered or "svrbypass=" in lowered:
        return True
    try:
        host = urlparse(url).hostname or ""
    except Exception:
        return False
    host = host.lower()
    return any(re.search(pat, host) for pat in WECHAT_HOST_PATTERNS)


@cherrypy.expose
class WeChatHandler(DLNAHandler):
    """DLNA device description that looks like a living-room TV."""

    def build_description(self):
        name = Setting.get_friendly_name()
        if "Macast" in name:
            name = name.replace("Macast", "客厅电视")
        self.description = load_xml(XMLPath.DESCRIPTION.value).format(
            friendly_name=name,
            manufacturer="Xiaomi",
            manufacturer_url="https://www.mi.com/",
            model_description="Smart TV Media Renderer",
            model_name="Mi TV",
            model_url="https://www.mi.com/",
            model_number="1.0",
            uuid=Setting.get_usn(),
            serial_num=1024,
            header_extra="<dlna:X_DLNACAP xmlns:dlna=\"urn:schemas-dlna-org:device-1-0\">"
                         "playcontainer-0-0</dlna:X_DLNACAP>",
            service_extra="",
        ).encode()


class WeChatProtocol(DLNAProtocol):
    """Standard DLNA + WeChat CDN HTTP header injection for mpv."""

    @property
    def handler(self):
        if self._handler is None:
            self._handler = WeChatHandler()
        return self._handler

    def set_render_http_headers(self, url: str):
        renderer = self.renderer
        if not hasattr(renderer, "send_command"):
            logger.warning("renderer has no send_command; skip WeChat headers")
            return

        if is_wechat_media_url(url):
            ua = WECHAT_USER_AGENT
            header_fields = "Referer: {},Origin: https://mp.weixin.qq.com".format(
                WECHAT_REFERER)
            logger.info("apply WeChat CDN headers for url host=%s",
                        urlparse(url).hostname)
        else:
            # Keep a mobile browser UA for other Chinese video apps
            ua = ("Mozilla/5.0 (Linux; Android 12; Mi 10 Pro) "
                  "AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/120.0.0.0 Mobile Safari/537.36")
            header_fields = "Referer: https://www.qq.com/"

        renderer.send_command(["set_property", "user-agent", ua])
        renderer.send_command(["set_property", "http-header-fields", header_fields])

    def AVTransport_SetAVTransportURI(self, data):
        uri = data["CurrentURI"].value
        logger.info("WeChatProtocol SetAVTransportURI: %s", uri)
        try:
            self.set_render_http_headers(uri)
        except Exception as e:
            logger.error("set WeChat headers failed: %s", e)
        return super(WeChatProtocol, self).AVTransport_SetAVTransportURI(data)
