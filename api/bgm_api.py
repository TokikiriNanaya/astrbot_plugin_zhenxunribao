"""
BGM (Bangumi) API 处理模块
用于获取今日新番数据，供日报模板使用。

支持在插件配置中自填 API / 图片反代地址（可填多个，按顺序逐个尝试）。
"""
import asyncio
import base64
from datetime import datetime
from typing import List, Dict, Optional
from urllib.parse import urlparse

import aiohttp

from astrbot.api import logger
from .base_api import BaseAPI


DIRECT_API_URL = "https://api.bgm.tv/calendar"


def _normalize_proxies(value) -> List[str]:
    """把配置里的列表/字符串规范化为去尾斜杠的地址列表。"""
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return []
    return [str(item).strip().rstrip("/") for item in value if str(item).strip()]


class BGMAPI(BaseAPI):
    """BGM API 处理类"""

    def __init__(
        self,
        session: Optional[aiohttp.ClientSession] = None,
        api_proxies=None,
        image_proxies=None,
        timeout: int = 25,
    ):
        super().__init__(session)
        self.api_proxies = _normalize_proxies(api_proxies)
        self.image_proxies = _normalize_proxies(image_proxies)
        self.timeout = max(5, int(timeout or 25))
        self.headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        }

    def _api_urls(self) -> List[str]:
        """按顺序构造候选 API 地址；反代全部失败后仍尝试官方直连。"""
        urls = [f"{proxy}/calendar" for proxy in self.api_proxies]
        urls.append(DIRECT_API_URL)
        return list(dict.fromkeys(urls))

    def _image_candidates(self, image_url: str) -> List[str]:
        """按顺序构造候选图片地址；最后补上原地址（http 升级为 https）。"""
        if not image_url:
            return []
        path = urlparse(image_url).path
        if not path:
            return []
        urls = [f"{proxy}{path}" for proxy in self.image_proxies]
        if urlparse(image_url).scheme == "http":
            image_url = "https://" + image_url[len("http://"):]
        urls.append(image_url)
        return list(dict.fromkeys(urls))

    async def get_calendar_async(self) -> Optional[List]:
        """按配置顺序逐个尝试 API 地址，返回第一个成功的结果。"""
        session = await self._get_session()
        for url in self._api_urls():
            try:
                async with session.get(
                    url,
                    headers=self.headers,
                    timeout=aiohttp.ClientTimeout(total=self.timeout),
                ) as response:
                    response.raise_for_status()
                    data = await response.json()
                    if isinstance(data, list):
                        return data
                    logger.warning(f"BGM API 返回格式异常: {url}")
            except asyncio.TimeoutError:
                logger.warning(f"BGM API 超时，尝试下一个: {url}")
            except aiohttp.ClientError as e:
                logger.warning(f"BGM API 请求失败，尝试下一个: {url} ({e})")
            except Exception as e:
                logger.warning(f"BGM API 解析失败，尝试下一个: {url} ({e})")
        logger.error("所有 BGM API 地址均不可用，使用默认新番数据")
        return None

    async def _resolve_image_async(self, image_url: str) -> str:
        """逐个尝试图片反代，把首个可用图片内嵌为 data URI，避免渲染时再依赖外网。"""
        candidates = self._image_candidates(image_url)
        if not candidates:
            return ""
        session = await self._get_session()
        for url in candidates:
            try:
                async with session.get(
                    url,
                    headers=self.headers,
                    timeout=aiohttp.ClientTimeout(total=min(self.timeout, 10)),
                ) as response:
                    if response.status != 200:
                        continue
                    content_type = response.headers.get("Content-Type", "").split(";")[0].strip()
                    if not content_type.startswith("image/"):
                        continue
                    raw = await response.read()
                    if raw:
                        return f"data:{content_type};base64,{base64.b64encode(raw).decode('ascii')}"
            except Exception as e:
                logger.debug(f"BGM 图片尝试失败，切换下一个: {url} ({e})")
        logger.warning(f"所有 BGM 图片地址均不可用: {image_url}")
        return candidates[0]

    def _extract_anime(self, api_data: Optional[List], max_count: int) -> List[Dict]:
        """从 BGM calendar 数据中截取今日新番。"""
        if not api_data or not isinstance(api_data, list):
            return []
        today_weekday = datetime.now().weekday() + 1
        anime_list = []
        for day_data in api_data:
            if not isinstance(day_data, dict):
                continue
            weekday_id = (day_data.get("weekday") or {}).get("id")
            if weekday_id != today_weekday:
                continue
            for item in day_data.get("items", []):
                if not isinstance(item, dict):
                    continue
                title = item.get("name_cn", "") or item.get("name", "")
                images = item.get("images", {}) or {}
                image_url = images.get("medium", "") or images.get("common", "")
                if title and image_url:
                    anime_list.append({"title": title, "image": image_url})
                if len(anime_list) >= max_count:
                    return anime_list
            break
        return anime_list

    def parse_today_anime(self, api_data: Optional[List], max_count: int = 4) -> List[Dict]:
        """同步解析新番数据（保留兼容，图片仅做地址改写）。"""
        anime_list = self._extract_anime(api_data, max_count)
        if not anime_list:
            logger.warning("未找到今日新番数据，使用默认数据")
            return self._get_default_anime()
        for anime in anime_list:
            candidates = self._image_candidates(anime["image"])
            anime["image"] = candidates[0] if candidates else ""
        return anime_list

    async def parse_today_anime_async(self, api_data: Optional[List], max_count: int = 4) -> List[Dict]:
        """异步解析新番数据，并逐个尝试图片反代。"""
        anime_list = self._extract_anime(api_data, max_count)
        if not anime_list:
            logger.warning("未找到今日新番数据，使用默认数据")
            return self._get_default_anime()
        for anime in anime_list:
            anime["image"] = await self._resolve_image_async(anime["image"])
        return anime_list

    def _get_default_anime(self) -> List[Dict]:
        """API 不可用时的默认展示（不引用缺失的本地图片文件）。"""
        return [
            {"title": "葬送的芙莉莲 第二季", "image": ""},
            {"title": "咒术回战 涉谷事变篇", "image": ""},
            {"title": "间谍过家家 第三季", "image": ""},
            {"title": "鬼灭之刃 柱训练篇", "image": ""},
        ]

    async def get_today_anime_async(self, max_count: int = 4) -> List[Dict]:
        api_data = await self.get_calendar_async()
        return await self.parse_today_anime_async(api_data, max_count)
