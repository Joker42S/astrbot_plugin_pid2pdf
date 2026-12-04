from datetime import datetime, date, timedelta
from typing import Any, List
from pathlib import Path
import aiohttp
import aiofiles
import asyncio
import contextlib
import os
import re
import random
import threading
import time

from astrbot.api.event import filter, AstrMessageEvent, MessageChain
from astrbot.api.star import Context, Star, register, StarTools
from astrbot.api import logger
from astrbot.api.message_components import *

# 引入所需的第三方库
from pixivpy3 import AppPixivAPI
import img2pdf

from .subscription import SubscriptionCenter, SubscriptionData
from .ranking_schedule import RankingTask, cron_matches, parse_ranking_tasks

# 排行榜模式白名单，与 README / /pid_help 保持一致。
# 注意 pixivpy3 的 _MODE 类型别名已过时（不含 day_ai 系列），
# 但 App API 实际接受下面这些模式，mode 是原样透传给接口的。
# 字典同时作为模式的中文说明，/pid_help 直接从它生成，避免两边脱节。
RANKING_MODE_LABELS = {
    "day": "日榜（默认）",
    "week": "周榜",
    "month": "月榜",
    "day_male": "男性向日榜",
    "day_female": "女性向日榜",
    "week_original": "原创周榜",
    "week_rookie": "新人周榜",
    "day_manga": "漫画日榜",
    "day_r18": "R18 日榜",
    "day_male_r18": "R18 男性向日榜",
    "day_female_r18": "R18 女性向日榜",
    "week_r18": "R18 周榜",
    "week_r18g": "R18G 周榜",
    "day_ai": "AI 作品日榜",
    "day_r18_ai": "R18 AI 作品日榜",
    "week_r18_ai": "R18 AI 作品周榜",
}

RANKING_MODES = tuple(RANKING_MODE_LABELS)

# 属于 R18 的排行榜模式：这些才需要走 PDF 通道，其它模式不应该被 R18 设置改写
R18_RANKING_MODES = frozenset(
    {
        "day_r18",
        "day_male_r18",
        "day_female_r18",
        "week_r18",
        "week_r18g",
        "day_r18_ai",
        "week_r18_ai",
    }
)


def _as_bool(value: Any, default: bool = False) -> bool:
    """把配置项转成 bool。

    _conf_schema.json 里曾经把 bool 类型的 default 写成字符串 "false"，
    而 AstrBot 是把 default 原样写进配置的，所以老用户的配置里可能存着
    字符串 "false" —— 它是真值，不能直接 if。
    """
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def _as_int(value: Any, default: int) -> int:
    """把配置项转成 int，无法转换时回退到 default。

    同样是为了兼容历史配置：schema 里 int 类型的 default 曾写成字符串 "90"。
    """
    try:
        return int(value)
    except (TypeError, ValueError):
        logger.warning(f"配置项 {value!r} 不是合法整数，回退为 {default}")
        return default


def _as_float(value: Any, default: float, low: float, high: float) -> float:
    """把配置项转成限定在 [low, high] 内的浮点数，非法值回退到 default。"""
    try:
        result = float(value)
    except (TypeError, ValueError):
        logger.warning(f"配置项 {value!r} 不是合法数字，回退为 {default}")
        return default
    if result != result or result in (float("inf"), float("-inf")):
        logger.warning(f"配置项 {value!r} 不是有限数字，回退为 {default}")
        return default
    return min(high, max(low, result))


def _image_sort_key(path: Path) -> tuple:
    """按文件名里的数字排序，保证 image_2.jpg 排在 image_10.jpg 前面。"""
    match = re.search(r"(\d+)", path.stem)
    return (int(match.group(1)) if match else 0, path.name)


def _sorted_images(directory: Path) -> List[Path]:
    """列出目录里的图片文件并按页码排序。

    直接用 iterdir() 拿到的是文件系统顺序，多图作品的发送顺序和预览图
    都会错乱，所以这里统一排一次序。带 _blur 后缀的模糊预览图不是原图，
    不能混进发送列表或 PDF 打包列表。
    """
    if not directory or not directory.exists():
        return []
    return sorted(
        (
            p for p in directory.iterdir()
            if p.is_file() and not p.stem.endswith("_blur")
        ),
        key=_image_sort_key,
    )


def _blur_radius(size: tuple, intensity: float) -> float:
    """按图片短边等比计算模糊半径。

    基准：短边 500px 时半径 5px；图片越大半径越大，保证不同分辨率下
    的视觉效果一致。再乘以管理员配置的模糊倍率。
    """
    width, height = size[:2]
    short_side = min(width, height) if width > 0 and height > 0 else BLUR_BASE_SIZE
    return max(
        0.01,
        BLUR_BASE_RADIUS * (short_side / BLUR_BASE_SIZE) * intensity,
    )


def _blur_signature(size: tuple, intensity: float) -> bytes:
    """写进模糊图 JPEG 注释的参数标记，用于判断缓存是否需要重建。"""
    return f"pid2pdf-blur:{_blur_radius(size, intensity):.3f}".encode("ascii")


def _blur_image_sync(src: Path, dst: Path, intensity: float) -> int:
    """生成轻度高斯模糊预览图（同步 CPU 操作，调用方需放到线程里）。"""
    from PIL import Image as ImageP, ImageFilter

    with ImageP.open(src) as img:
        radius = _blur_radius(img.size, intensity)
        blurred = img.convert("RGB").filter(ImageFilter.GaussianBlur(radius=radius))
        blurred.save(
            dst,
            format="JPEG",
            quality=90,
            comment=_blur_signature(img.size, intensity),
        )
    return dst.stat().st_size


def _is_ai_illust(illust: Any) -> bool:
    """判断作品是否是 AI 生成。

    pixivpy3 的 JsonDict 对不存在的键返回 None 而不是抛 AttributeError，
    所以这里直接比较即可（字段缺失时结果是 False）。
    """
    return getattr(illust, "illust_ai_type", None) == 2


# 群里直接发这几个词就能触发的简易命令 -> 对应的排行榜模式
SIMPLE_COMMAND_MODES = {
    "今日色图": "day_r18",
    "今日ai色图": "day_r18_ai",
    "今日排行榜": "day_male",
    "今日ai图": "day_ai",
}

# Pixiv 链接识别。允许省略协议头，也允许带语言前缀（/en/、/zh-tw/）。
_PIXIV_LANG_PREFIX = r"(?:[a-z]{2}(?:-[a-z]{2})?/)?"
PIXIV_ARTWORK_PATTERNS = (
    re.compile(rf"pixiv\.net/{_PIXIV_LANG_PREFIX}artworks/(\d+)", re.IGNORECASE),
    re.compile(rf"pixiv\.net/{_PIXIV_LANG_PREFIX}i/(\d+)", re.IGNORECASE),
    re.compile(
        r"pixiv\.net/member_illust\.php\?[^\s]*?illust_id=(\d+)", re.IGNORECASE
    ),
)
PIXIV_USER_RE = re.compile(rf"pixiv\.net/{_PIXIV_LANG_PREFIX}users/(\d+)", re.IGNORECASE)

# 标签太多会刷屏，超过就截断
MAX_TAGS_IN_INFO = 15


def _extract_pixiv_artwork_id(text: str) -> str:
    """从文本里找出 Pixiv 作品 ID，找不到返回 None。"""
    for pattern in PIXIV_ARTWORK_PATTERNS:
        match = pattern.search(text)
        if match:
            return match.group(1)
    return None


def _extract_pixiv_user_id(text: str) -> str:
    """从文本里找出 Pixiv 画师 UID，找不到返回 None。"""
    match = PIXIV_USER_RE.search(text)
    return match.group(1) if match else None


# 本插件注册的指令名。AstrBot 的 waking 阶段会把 wake_prefix（默认 "/"）从
# event.message_str 里剥掉再交给 handler，所以这里比较的是剥掉前缀后的第一个 token。
PLUGIN_COMMAND_NAMES = frozenset(
    {
        "pid2pdf",
        "pid",
        "pixiv_ranking",
        "puid",
        "订阅画师",
        "删除订阅",
        "刷新订阅",
        "pid_help",
        "pid_config",
        "pid_rank_task",
    }
)


def _looks_like_plugin_command(text: str) -> bool:
    """这条消息是不是本插件的指令调用。

    用于让链接识别跳过指令消息，避免 /pid2pdf <链接> 这类写法既被指令处理、
    又被链接识别处理，导致重复发送。
    """
    if not text:
        return False
    return text.split(maxsplit=1)[0] in PLUGIN_COMMAND_NAMES


def _parse_pid_arg(raw: str) -> str:
    """指令参数可以是纯数字 PID，也可以是 Pixiv 作品链接。"""
    raw = (raw or "").strip()
    if raw.isdigit():
        return raw
    return _extract_pixiv_artwork_id(raw)


def _parse_uid_arg(raw: str) -> str:
    """指令参数可以是纯数字 UID，也可以是 Pixiv 画师链接。"""
    raw = (raw or "").strip()
    if raw.isdigit():
        return raw
    return _extract_pixiv_user_id(raw)


def _is_r18_artwork(tags: Any) -> bool:
    """作品是否带 R-18 / R-18G 标签。

    这里用 tag 的原始 name 判断，不用 translated_name，避免翻译改写标签名；
    同时兼容 tag 是字符串的极端情况。
    """
    for tag in tags or []:
        name = tag if isinstance(tag, str) else getattr(tag, "name", None)
        if name in ("R-18", "R-18G"):
            return True
    return False


def _format_tags(tags: Any, limit: int = MAX_TAGS_IN_INFO) -> str:
    """把 Pixiv 的标签列表拼成一行文本，优先用翻译后的名字。"""
    names: List[str] = []
    for tag in tags or []:
        if isinstance(tag, str):
            name = tag
        else:
            name = getattr(tag, "translated_name", None) or getattr(tag, "name", None)
        if name and name not in names:
            names.append(str(name))
    if not names:
        return ""
    if len(names) > limit:
        names = names[:limit] + ["…"]
    return "、".join(names)


def _format_artwork_info(
    artwork: dict,
    index: int = None,
    include_tags: bool = False,
    include_r18: bool = False,
    include_author: bool = True,
) -> str:
    """拼装作品信息文本。

    /pid、/pid2pdf、排行榜、画师作品列表共用这一份格式，避免各处各写一遍
    导致显示不一致。index 不为空时输出 "#1 PID: xxx"，否则输出 "#PID: xxx"；
    画师作品列表里作者是冗余的，用 include_author=False 去掉。
    """
    prefix = f"#{index} " if index is not None else "#"
    lines = [f"{prefix}PID: {artwork.get('id')}", f"标题: {artwork.get('title')}"]

    if include_author:
        user = artwork.get("user") or {}
        lines.append(f"作者: {user.get('name')}({user.get('id')})")

    flags: List[str] = []
    pages = artwork.get("meta_pages")
    if pages:
        flags.append(f"多图作品，共{len(pages)}张")
    if artwork.get("is_ai", False):
        flags.append("AI作品")
    if include_r18 and _is_r18_artwork(artwork.get("tags")):
        flags.append("R18/R18G作品")
    if flags:
        lines.append(" | ".join(flags))

    if include_tags:
        tag_line = _format_tags(artwork.get("tags"))
        if tag_line:
            lines.append(f"标签: {tag_line}")

    return "\n".join(lines)


def _total_pages(artwork: dict) -> int:
    """作品总页数。单图作品记 1 页，拿不到信息记 0。"""
    pages = artwork.get("meta_pages") or []
    if pages:
        return len(pages)
    return 1 if artwork.get("meta_single_page") else 0


def _is_partial(artwork: dict, image_paths: list) -> bool:
    """实际拿到的图片是否少于作品总页数（即只能当预览用）。"""
    total = _total_pages(artwork)
    return bool(total) and len(image_paths) < total


# ---------------------------------------------------------------------------
# 缓存清理
# ---------------------------------------------------------------------------
# 缓存 = temp/ 下按 PID 分的图片目录 + persistent/ 下的 PDF。
# persistent/ 里的 subscriptions.json、egg_trigger_record.txt 是插件状态而不是
# 缓存，永远不会被清理，所以下面按后缀白名单删除，不做整体删除。

# 清理到预算的这个比例为止，留出余量，避免刚清完又被下一次下载顶上去
CACHE_LOW_WATER = 0.9
# 写入这么多字节的缓存后，主动唤醒一次清理检查
CACHE_TRIGGER_BYTES = 64 * 1024 * 1024
# 即使没有写入，也至少隔这么久检查一次
CACHE_CHECK_INTERVAL_SECONDS = 300
# 比这更新的文件/目录不参与清理：正在下载的图片、刚打包好还没发出去的 PDF
# 都落在窗口内，避免删掉正在使用的文件
CACHE_MIN_AGE_SECONDS = 600

# R18 走 PDF 通道时的首图模糊预览。基准：短边 500px 时半径 5px，
# 图片更大时按短边等比例放大半径；blur_intensity 再乘一个倍率。
BLUR_BASE_SIZE = 500
BLUR_BASE_RADIUS = 5.0
BLUR_INTENSITY_MIN = 0.1
BLUR_INTENSITY_MAX = 10.0
BLUR_INTENSITY_DEFAULT = 3.0
BLUR_SUFFIX = "_blur"

# 排行榜定时推送：每 30 秒检查一次 cron；同一会话相邻两条消息之间的间隔（秒）
RANKING_SCHEDULE_TICK_SECONDS = 30
RANKING_SCHEDULE_PUSH_INTERVAL = 1
# 事件循环被同步 API 卡住后，最多补扫这么久之前的漏触发分钟，避免停机几小时后刷屏
RANKING_SCHEDULE_MAX_MISFIRE_MINUTES = 60


def _file_size(path: Path) -> int:
    """单个文件的字节数，取不到就当 0。"""
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _touch(path: Path) -> None:
    """把 mtime 刷成当前时间。

    缓存清理只动「至少 CACHE_MIN_AGE_SECONDS 没被碰过」的文件/目录，所以
    但凡刚用过（正在发给平台）的缓存都刷一下 mtime，等价于 LRU：越常用的
    越不会被清掉。
    """
    try:
        os.utime(path, None)
    except OSError:
        pass


def _dir_size(directory: Path) -> int:
    """目录（递归）占用字节数，读不到的条目跳过。"""
    total = 0
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                try:
                    if entry.is_file(follow_symlinks=False):
                        total += entry.stat(follow_symlinks=False).st_size
                    elif entry.is_dir(follow_symlinks=False):
                        total += _dir_size(Path(entry.path))
                except OSError:
                    continue
    except OSError:
        return total
    return total


def _collect_cache_entries(
    temp_dir: Path,
    persistent_dir: Path,
    busy: set,
    min_age_seconds: int,
) -> tuple:
    """列出可清理的缓存条目。

    返回 (pdfs, temp_dirs, cache_bytes)：
      pdfs      - [(mtime, 路径, 大小)]，persistent/ 下除状态文件外的 PDF
      temp_dirs - [(mtime, 路径, 大小)]，temp/ 下的作品图片目录
      cache_bytes - 两者合计占用
    """
    now = time.time()
    busy = busy or set()

    pdfs = []
    if persistent_dir and persistent_dir.is_dir():
        for entry in persistent_dir.glob("*.pdf"):
            try:
                stat = entry.stat()
            except OSError:
                continue
            if entry.stem in busy:
                continue
            if now - stat.st_mtime < min_age_seconds:
                continue
            pdfs.append((stat.st_mtime, entry, stat.st_size))

    temp_dirs = []
    if temp_dir and temp_dir.is_dir():
        try:
            entries = list(os.scandir(temp_dir))
        except OSError:
            entries = []
        for entry in entries:
            try:
                if not entry.is_dir(follow_symlinks=False):
                    continue
                if entry.name in busy:
                    continue
                mtime = entry.stat(follow_symlinks=False).st_mtime
            except OSError:
                continue
            if now - mtime < min_age_seconds:
                continue
            temp_dirs.append((mtime, Path(entry.path), _dir_size(Path(entry.path))))

    # 按最旧的优先清理
    pdfs.sort(key=lambda item: item[0])
    temp_dirs.sort(key=lambda item: item[0])
    cache_bytes = sum(item[2] for item in pdfs) + sum(item[2] for item in temp_dirs)
    return pdfs, temp_dirs, cache_bytes


def _cleanup_cache_sync(
    temp_dir: Path,
    persistent_dir: Path,
    max_bytes: int,
    busy: set,
    min_age_seconds: int = CACHE_MIN_AGE_SECONDS,
) -> dict:
    """按策略清理缓存。同步阻塞，必须放到线程里调用。

    顺序遵循「PDF 优先」：PDF 是由 temp/ 里的图片打包出来的，删掉之后
    本地图片还在，下次 /pid2pdf 只要重新打包即可，不用重新下载。
    只有在 PDF 全删完仍然超标时，才会去删 temp/ 里的图片目录。
    """
    stats = {
        "checked": 0,
        "freed": 0,
        "deleted_pdfs": 0,
        "deleted_dirs": 0,
        "skipped_busy": len(busy or ()),
    }
    if max_bytes <= 0:
        return stats

    pdfs, temp_dirs, cache_bytes = _collect_cache_entries(
        temp_dir, persistent_dir, busy, min_age_seconds
    )
    stats["checked"] = cache_bytes
    if cache_bytes <= max_bytes:
        return stats

    target = int(max_bytes * CACHE_LOW_WATER)
    remaining = cache_bytes

    def _delete_pdf(path: Path, size: int) -> None:
        nonlocal remaining
        try:
            path.unlink()
        except OSError as e:
            logger.warning(f"删除缓存 PDF 失败 {path.name}: {e}")
            return
        remaining -= size
        stats["freed"] += size
        stats["deleted_pdfs"] += 1

    def _delete_dir(path: Path, size: int) -> None:
        nonlocal remaining
        try:
            for child in path.iterdir():
                if child.is_file():
                    child.unlink(missing_ok=True)
            path.rmdir()
        except OSError as e:
            logger.warning(f"删除缓存图片目录失败 {path.name}: {e}")
            return
        remaining -= size
        stats["freed"] += size
        stats["deleted_dirs"] += 1

    # 第一轮：删 PDF
    for _mtime, path, size in pdfs:
        if remaining <= target:
            break
        _delete_pdf(path, size)

    # 第二轮：PDF 删完还不够，才动 temp/ 的图片
    for _mtime, path, size in temp_dirs:
        if remaining <= target:
            break
        _delete_dir(path, size)

    return stats


@register("pid2pdf", "Joker42S", "根据Pixiv ID下载图片并保存为PDF发送", "1.1.0")
class Pid2PdfPlugin(Star):
    def __init__(self, context: Context, config : dict):
        super().__init__(context)
        self.config = config
        self.context = context
        self.papi = None
        # 这些属性在 initialize() 里才会被真正赋值。先在构造函数里给一份
        # 安全默认值，这样 initialize() 半路失败时 terminate() 之类的地方
        # 不会因为属性不存在而抛 AttributeError。
        self.plugin_name = "pid2pdf"
        self.base_dir = None
        self.temp_dir = None
        self.persistent_dir = None
        self.sub_center = None
        self.refresh_token = None
        self.proxy = None
        self.reverse_proxy = None
        self.use_reverse_proxy = False
        self.refresh_interval = 90
        self.easter_egg = False
        self.easter_egg_list = []
        self.enable_subscription = False
        # 排行榜定时推送。配置在启动时读一次：改配置必然重启插件，
        # 所以不需要每轮再读 config。
        self.enable_ranking_schedule = False
        self._ranking_tasks: list = []
        self._ranking_schedule_task = None
        self._ranking_active_tasks: set = set()
        self._ranking_fired: dict = {}          # fingerprint -> "YYYY-MM-DD HH:MM"
        # 上次检查到的分钟，用于发现事件循环被占用期间的漏触发（misfire）
        self._ranking_last_check_minute = None
        self._ranking_push_lock = asyncio.Lock()
        self._papi_lock = asyncio.Lock()  # 同步 Pixiv API 调用的串行锁
        self.max_update_limit = 10
        self.egg_trigger_time = 0
        self.egg_trigger_record_file = None
        # 缓存清理相关。max_cache_size 单位 MB，<=0 表示不限制。
        self.max_cache_size = 1024
        # R18 模糊预览倍率：1 倍 = 短边 500px 时半径 5px，默认 3 倍，范围 0.1-10
        self.blur_intensity = BLUR_INTENSITY_DEFAULT
        # R18 模糊预览总开关，默认关闭
        self.enable_blur_preview = False
        self._cache_task = None
        self._cache_wakeup = asyncio.Event()
        self._cache_bytes_since_check = 0
        # 正在被处理、不能清理的标识（temp/ 下按 PID 命名的目录名，
        # 以及 persistent/ 下 PDF 的文件名主干）。会从事件循环线程写入、
        # 从清理线程读取，所以用 threading.Lock 保护。
        self._busy_keys: set = set()
        self._busy_lock = threading.Lock()

    async def initialize(self):
        """插件初始化方法"""
        try:
            # 从配置中获取refresh_token和代理设置
            self.refresh_token = self.config.get("refresh_token", "") or ""
            self.proxy = self.config.get("proxy", "") or ""
            self.use_reverse_proxy = _as_bool(self.config.get("use_reverse_proxy", False))
            self.reverse_proxy = self.config.get("reverse_proxy", "") or ""
            # refresh_interval 的单位是分钟，SubscriptionCenter 需要秒
            self.refresh_interval = max(1, _as_int(self.config.get("refresh_interval", 90), 90))
            self.easter_egg = _as_bool(self.config.get("easter_egg", False))
            self.easter_egg_list = self.config.get("easter_egg_list") or []
            self.enable_subscription = _as_bool(self.config.get("enable_subscription", False))
            self.enable_ranking_schedule = _as_bool(
                self.config.get("enable_ranking_schedule", False)
            )
            if self.enable_ranking_schedule:
                self._ranking_tasks, ranking_warnings = parse_ranking_tasks(
                    self.config.get("ranking_schedule_tasks"), RANKING_MODES
                )
                for warning in ranking_warnings:
                    logger.warning(f"排行榜定时任务配置告警: {warning}")
            # 注意：schema 里的键名是 max_update_limit，不是 update_limit
            self.max_update_limit = max(1, _as_int(self.config.get("max_update_limit", 10), 10))
            # 缓存上限，单位 MB，0 表示不限制
            self.max_cache_size = max(0, _as_int(self.config.get("max_cache_size", 1024), 1024))
            # R18 模糊预览开关，默认关闭
            self.enable_blur_preview = _as_bool(
                self.config.get("enable_blur_preview", False)
            )
            # R18 模糊强度倍率，0.1 - 10
            self.blur_intensity = _as_float(
                self.config.get("blur_intensity", BLUR_INTENSITY_DEFAULT),
                BLUR_INTENSITY_DEFAULT,
                BLUR_INTENSITY_MIN,
                BLUR_INTENSITY_MAX,
            )

            # 设置代理（如果配置了）
            _REQUESTS_KWARGS: dict[str, Any] = {
                'proxies': {
                    'https': self.proxy,
                    'http': self.proxy,
                },
                # 'verify': False,       # PAPI use https, an easy way is disable requests SSL verify
            }
            # 初始化Pixiv API
            self.papi = AppPixivAPI(**_REQUESTS_KWARGS)
            # self.papi.set_api_proxy('https://i.pixiv.cat')
            
            # 使用refresh_token登录
            if self.refresh_token:
                try:
                    self.papi.auth(refresh_token=self.refresh_token)
                    logger.info("Pixiv API登录成功")
                except Exception as e:
                    logger.error(f"Pixiv API登录失败: {e}")
                    logger.warning("请检查refresh_token是否正确")
            else:
                logger.warning("未配置Pixiv refresh_token，部分功能可能无法使用")
            
            self.base_dir = StarTools.get_data_dir(self.plugin_name)
            # 创建临时目录用于存储下载的图片
            self.temp_dir = self.base_dir / "temp"
            if not self.temp_dir.exists():
                self.temp_dir.mkdir(parents=True, exist_ok=True)
            # 创建持久化目录
            self.persistent_dir = self.base_dir / "persistent"
            if not self.persistent_dir.exists():
                self.persistent_dir.mkdir(parents=True, exist_ok=True)
            #读本地文件记录
            self.egg_trigger_record_file = self.persistent_dir / "egg_trigger_record.txt"
            if self.egg_trigger_record_file.exists():
                async with aiofiles.open(str(self.egg_trigger_record_file), 'r') as f:
                    self.egg_trigger_time = await f.read()
                if self.egg_trigger_time.isdigit():
                    self.egg_trigger_time = int(self.egg_trigger_time)
                else:
                    self.egg_trigger_time = 0
            self.sub_center = SubscriptionCenter(str(self.persistent_dir / "subscriptions.json"), self.refresh_interval * 60)
            await self.sub_center.initilize()
            if self.enable_subscription:
                self.sub_center.set_callback(self._handle_sub_update)
                self.sub_center.start_timer()

            # 启动后台缓存清理。AstrBot 官方建议后台任务在 initialize() 里起，
            # Context.register_task 已弃用。这里不 await，避免拖慢插件加载。
            self._start_cache_cleanup()
            self._start_ranking_schedule()
            logger.info(
                f"Pid2Pdf插件初始化完成，临时目录: {self.temp_dir}，"
                f"缓存上限: {'不限制' if self.max_cache_size <= 0 else f'{self.max_cache_size}MB'}"
            )
            
        except Exception as e:
            logger.error(f"Pid2Pdf插件初始化失败: {e}", exc_info=True)

    # ------------------------------------------------------------------
    # 缓存清理
    # ------------------------------------------------------------------
    def _start_cache_cleanup(self) -> None:
        """启动后台清理循环。重复调用是安全的。"""
        if self.max_cache_size <= 0:
            logger.info("未设置缓存上限，跳过缓存清理任务")
            return
        if self._cache_task is not None and not self._cache_task.done():
            return
        self._cache_wakeup.set()  # 启动后立刻检查一次，可能上次退出时就已经超标
        self._cache_task = asyncio.create_task(self._cache_cleanup_loop())
        logger.info(f"缓存清理任务已启动，上限 {self.max_cache_size}MB")

    @contextlib.contextmanager
    def _busy(self, *keys: str):
        """把这些标识标记为「正在使用」，清理时跳过。

        同步上下文管理器：事件循环线程和清理线程都会碰 _busy_keys，用锁保护。
        """
        keys = tuple(k for k in keys if k)
        with self._busy_lock:
            self._busy_keys.update(keys)
        try:
            yield
        finally:
            with self._busy_lock:
                self._busy_keys.difference_update(keys)

    def _busy_snapshot(self) -> set:
        with self._busy_lock:
            return set(self._busy_keys)

    def _note_cache_growth(self, num_bytes: int) -> None:
        """记录新写入的缓存字节数。

        只做累加和 set()，不碰磁盘，所以可以从消息处理路径里直接调用，
        不会阻塞处理消息。
        """
        if self.max_cache_size <= 0 or not num_bytes or num_bytes <= 0:
            return
        self._cache_bytes_since_check += num_bytes
        if self._cache_bytes_since_check >= CACHE_TRIGGER_BYTES:
            self._cache_bytes_since_check = 0
            self._cache_wakeup.set()

    async def _cache_cleanup_if_needed(self) -> dict:
        """检查并按需清理一次缓存。磁盘操作全部在线程里，不阻塞事件循环。"""
        if self.max_cache_size <= 0 or not self.temp_dir or not self.persistent_dir:
            return {}
        return await asyncio.to_thread(
            _cleanup_cache_sync,
            self.temp_dir,
            self.persistent_dir,
            self.max_cache_size * 1024 * 1024,
            self._busy_snapshot(),
            CACHE_MIN_AGE_SECONDS,
        )

    async def _cache_cleanup_loop(self) -> None:
        """后台循环：被 _note_cache_growth 唤醒，或每 CACHE_CHECK_INTERVAL_SECONDS 兜底一次。"""
        logger.info("缓存清理循环开始运行")
        try:
            while True:
                try:
                    await asyncio.wait_for(
                        self._cache_wakeup.wait(), timeout=CACHE_CHECK_INTERVAL_SECONDS
                    )
                except asyncio.TimeoutError:
                    pass

                # 清掉 Event 时可能又有新的写入请求，所以先 clear，再检查，
                # 检查期间新来的 set() 会留到下一轮，不会丢。
                self._cache_wakeup.clear()
                try:
                    stats = await self._cache_cleanup_if_needed()
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.error(f"缓存清理执行失败: {e}", exc_info=True)
                    continue

                if stats and stats.get("freed"):
                    logger.info(
                        f"缓存清理完成：原有 {stats['checked'] / 1024 / 1024:.1f}MB，"
                        f"释放 {stats['freed'] / 1024 / 1024:.1f}MB，"
                        f"删除 PDF {stats['deleted_pdfs']} 个、图片目录 {stats['deleted_dirs']} 个"
                    )
        except asyncio.CancelledError:
            logger.info("缓存清理循环已停止")
            raise

    @filter.command("pid2pdf")
    async def pid_to_pdf(self, event: AstrMessageEvent):
        """根据Pixiv ID下载图片并生成PDF"""
        # 解析用户输入的PID（也接受 Pixiv 作品链接）
        message_parts = event.message_str.strip().split()
        if len(message_parts) < 2:
            yield event.plain_result("请提供Pixiv ID，格式: /pid2pdf <PID>")
            return
        pid = _parse_pid_arg(message_parts[1])
        if not pid:
            yield event.plain_result(
                "Pixiv ID必须是数字，也可以直接把 Pixiv 作品链接发出来"
            )
            return
        async for result in self._send_artwork_pdf(event, pid):
            yield result

    async def _send_artwork_pdf(self, event: AstrMessageEvent, pid: str):
        """获取作品并发送完整版 PDF（命中缓存则直接发缓存）"""
        try:
            # 只有完整版才会存成 pixiv_<pid>.pdf，预览版另带 _preview 后缀，
            # 所以这里命中缓存就一定是完整的
            pdf_path = self.persistent_dir / f"pixiv_{pid}.pdf"
            if pdf_path.exists():
                # logger.info(f"本地已存在该PID的PDF文件: {pdf_path}")
                # 命中缓存也要先把作品信息发出来，取不到信息就只发文件
                artwork_info = await self._get_artwork_info(pid)
                if artwork_info:
                    yield event.plain_result(
                        _format_artwork_info(
                            artwork_info, include_tags=True, include_r18=True
                        )
                    )
                else:
                    yield event.plain_result(f"#PID: {pid}\n（本次使用本地缓存）")
                # R18 作品走 PDF 通道：先发一张轻度模糊的首图预览
                if artwork_info and _is_r18_artwork(artwork_info.get("tags")):
                    async for result in self._yield_blur_preview(event, artwork_info, pid):
                        yield result
                async for result in self._send_pdf(event, pdf_path, pid):
                    yield result
                return

            yield event.plain_result(f"开始获取 Pixiv 作品: {pid}，请稍候...")

            # 获取作品详情
            artwork_info = await self._get_artwork_info(pid)
            if not artwork_info:
                yield event.plain_result(f"无法获取PID {pid} 的作品信息")
                return

            # 下载图片
            image_paths = await self._download_images(artwork_info, pid)
            if not image_paths:
                yield event.plain_result(f"下载PID {pid} 的图片失败")
                return

            # 发送作品信息
            pid = str(artwork_info["id"])
            yield event.plain_result(
                _format_artwork_info(artwork_info, include_tags=True, include_r18=True)
            )

            # 生成PDF。万一没下全（个别图失败），也按预览命名，
            # 免得半份 PDF 被当成完整缓存
            preview = _is_partial(artwork_info, image_paths)
            if preview:
                logger.warning(
                    f"PID {pid} 只拿到 {len(image_paths)}/{_total_pages(artwork_info)} 张，"
                    f"按预览版命名"
                )
            pdf_path = await self._create_pdf(image_paths, pid, preview=preview)
            if not pdf_path:
                yield event.plain_result(f"生成PDF失败")
                return

            # R18 作品走 PDF 通道：先发一张轻度模糊的首图预览
            if _is_r18_artwork(artwork_info.get("tags")):
                async for result in self._yield_blur_preview(event, artwork_info, pid):
                    yield result

            # 发送PDF文件
            async for result in self._send_pdf(event, pdf_path, pid):
                 yield result

        except Exception as e:
            logger.error(f"处理PID转PDF时出错: {e}")
            yield event.plain_result(f"处理过程中出现错误: {str(e)}")

    @filter.command("pid")
    async def pid(self, event: AstrMessageEvent):
        """根据Pixiv ID下载图片并发送"""
        # 解析用户输入的PID（也接受 Pixiv 作品链接）
        message_parts = event.message_str.strip().split()
        if len(message_parts) < 2:
            yield event.plain_result("请提供Pixiv ID，格式: /pid <PID>")
            return
        pid = _parse_pid_arg(message_parts[1])
        if not pid:
            yield event.plain_result(
                "Pixiv ID必须是数字，也可以直接把 Pixiv 作品链接发出来"
            )
            return
        async for result in self._send_artwork_images(event, pid):
            yield result

    async def _send_artwork_images(self, event: AstrMessageEvent, pid: str):
        """获取作品并直接发送图片。也供 Pixiv 链接识别复用。"""
        try:
            img_path = self.temp_dir / f"{pid}"
            yield event.plain_result(f"开始获取 Pixiv 作品: {pid}，请稍候...")
            # 获取作品详情
            artwork_info = await self._get_artwork_info(pid)
            if not artwork_info:
                yield event.plain_result(f"无法获取PID {pid} 的作品信息")
                return

            # 下载图片
            image_paths = await self._download_images(artwork_info, pid)
            if not image_paths:
                yield event.plain_result(f"下载PID {pid} 的图片失败")
                return

            # 发送作品信息（含标签）
            pid = str(artwork_info["id"])
            yield event.plain_result(
                _format_artwork_info(artwork_info, include_tags=True, include_r18=True)
            )
            # 发送图片
            async for result in self._send_img(event, img_path, pid):
                yield result

        except Exception as e:
            logger.error(f"处理PID出错: {e}")
            yield event.plain_result(f"处理过程中出现错误: {str(e)}")

    async def _get_artwork_info(self, pid: str) -> dict:
        """获取Pixiv作品信息"""
        try:
            if not self.papi:
                logger.error("Pixiv API未初始化")
                return None

            # 获取作品详情
            error_info = ''
            for i in range(3):
                try:
                    result = self.papi.illust_detail(pid)
                except Exception as e:
                    logger.error(f"获取作品详情失败: {e}")
                    error_info = e
                    result = None
                if result and result.illust:
                    artwork = result.illust
                    return {
                        "id": artwork.id,
                        "title": artwork.title,
                        "user": {
                            "id": artwork.user.id,
                            "name": artwork.user.name
                        },
                        "meta_single_page": artwork.meta_single_page,
                        "meta_pages": artwork.meta_pages,
                        "total_view": artwork.total_view,
                        "total_bookmarks": artwork.total_bookmarks,
                        "sanity_level": artwork.sanity_level,
                        "tags": artwork.tags,
                        # /pid 和 /pid2pdf 的信息里也要能显示 AI 标记
                        "is_ai": _is_ai_illust(artwork)
                    }
                else:
                    logger.info("尝试重新登录Pixiv")
                    self.papi.auth(refresh_token=self.refresh_token)
                    await asyncio.sleep(1)
        except Exception as e:
            logger.error(f"获取作品信息失败: {e}")
        logger.info(f"未找到PID {pid} 的作品,错误信息{error_info}")
        return None

    async def _download_images(self, artwork_info: dict, pid, max_num = 0) -> List[Path]:
        """下载Pixiv图片"""
        try:
            image_paths = []
            temp_download_dir = self.temp_dir / f"{pid}"
            if not temp_download_dir.exists():
                temp_download_dir.mkdir(parents=True, exist_ok=True)
            # 整个下载期间把这件作品标记为「正在使用」，
            # 避免缓存清理把它所在的 temp 目录删掉
            with self._busy(str(pid)):
                if artwork_info.get("meta_single_page"):
                    # 单图作品
                    url = artwork_info["meta_single_page"]["original_image_url"]
                    path = await self._download_single_image(url, 0, pid)
                    if path:
                        image_paths.append(path)
                elif artwork_info.get("meta_pages"):
                    # 多图作品
                    download_num = 0
                    for i, page in enumerate(artwork_info["meta_pages"]):
                        url = page["image_urls"]["original"]
                        path = await self._download_single_image(url, i, pid)
                        if path:
                            image_paths.append(path)
                            download_num += 1
                        if max_num > 0 and download_num >= max_num:
                            break
            # 刚用过这件作品的图片，刷新目录 mtime，清理时优先保留
            _touch(self.temp_dir / str(pid))
            # logger.info(f"下载了 {len(image_paths)} 张图片")
            return image_paths
            
        except Exception as e:
            logger.error(f"下载图片失败: {e}")
            return []

    async def _download_single_image(self, url: str, index: int, pid, modify_hash = True) -> Path:
        """下载单张图片"""
        for file_extension in ['jpg', 'png', 'gif']:
            file_path = self.temp_dir / f"{pid}/image_{index}.{file_extension}"
            if file_path.exists():
                ## 图片已存在，无需重复下载
                return file_path
        try:
            # 设置请求头
            headers = {
                'Referer': 'https://www.pixiv.net/',
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36'
            }
            
            # 使用国内反代
            proxy = self.proxy
            if self.use_reverse_proxy and self.reverse_proxy:
                url = url.replace('i.pximg.net', 'i.pixiv.re')
                proxy = None
            # 下载图片
            async with aiohttp.ClientSession() as session:
                async with session.get(url, headers=headers, timeout=30, proxy=proxy) as response:
                    if response.status == 200:
                        # # Determine file extension from content type
                        # content_type = response.headers.get('content-type', '')
                        # if 'jpeg' in content_type or 'jpg' in content_type:
                        #     file_extension = 'jpg'
                        # elif 'png' in content_type:
                        #     file_extension = 'png'
                        # elif 'gif' in content_type:
                        #     file_extension = 'gif'
                        # else:
                        #     # Get extension from URL
                        #     file_extension = url.split('.')[-1].split('?')[0]
                        #     if file_extension not in ['jpg', 'jpeg', 'png', 'gif']:
                        #         file_extension = 'jpg'  # Default to jpg
                        
                        # file_path = self.temp_dir / f"{pid}/image_{index}.{file_extension}"
                        file_path = self.temp_dir / f"{pid}/image_{index}.jpg"
                        
                        img_data = await response.read()
                        if modify_hash:
                            img_data = await asyncio.to_thread(_image_obfus, img_data)
                        async with aiofiles.open(file_path, 'wb') as f:
                            await f.write(img_data)
                        # 新增的缓存字节数；累计够了才唤醒后台清理
                        self._note_cache_growth(len(img_data))
                        
                        # logger.info(f"下载图片 {index}: {file_path}")
                        return file_path
                    else:
                        logger.error(f"下载图片失败，状态码: {response.status}")
                        return None
            
        except Exception as e:
            logger.error(f"下载单张图片失败: {e}")
            return None

    async def _create_pdf(self, image_paths: List[Path], pdf_name: str, preview: bool = False) -> Path:
        """将图片转换为PDF

        preview=True 表示这只是部分页数的预览版，文件名会带 _preview 后缀，
        这样 /pid2pdf 的完整版缓存不会误命中一个只有前 10 张的 PDF。
        """
        try:
            if not image_paths:
                return None
            suffix = "_preview" if preview else ""
            pdf_path = self.persistent_dir / f"pixiv_{pdf_name}{suffix}.pdf"

            # img2pdf.convert 和写盘都是同步阻塞操作，多图作品会卡住整个
            # AstrBot 事件循环，这里丢到线程里执行。
            def _write_pdf() -> int:
                data = img2pdf.convert(image_paths)
                with open(pdf_path, 'wb') as f:
                    f.write(data)
                return len(data)

            # 打包期间把这些图片所在的 temp 目录标记为「正在使用」。
            # 注意要按图片路径的父目录名标记：排行榜汇总 PDF 会同时读多个
            # 不同 PID 的目录，只标记 pdf_name 是不够的。
            # image_paths 里可能是 Path 也可能是 str（排行榜传的是字符串），
            # 统一用 Path() 包一层。
            busy_keys = {Path(p).parent.name for p in image_paths} | {pdf_path.stem}
            with self._busy(*busy_keys):
                written = await asyncio.to_thread(_write_pdf)
            self._note_cache_growth(written or 0)
            # logger.info(f"生成PDF: {pdf_path}")
            return pdf_path
            
        except Exception as e:
            logger.error(f"生成PDF失败: {e}")
            return None

    async def _get_blur_preview(self, image_path: Path) -> Path | None:
        """生成（或复用）首图的模糊预览，文件名带 _blur 后缀用于缓存。"""
        if not self.enable_blur_preview or not image_path:
            return None
        blur_path = image_path.with_name(f"{image_path.stem}{BLUR_SUFFIX}.jpg")
        if blur_path.exists():
            # 缓存里的模糊半径是按当时图片尺寸和倍率算出来的。配置改过、
            # 原图被替换（尺寸不同）或旧版本没有参数标记时都要重建。
            try:
                from PIL import Image as ImageP

                with ImageP.open(image_path) as src_img:
                    expected = _blur_signature(src_img.size, self.blur_intensity)
                with ImageP.open(blur_path) as blur_img:
                    actual = blur_img.info.get("comment")
                if actual == expected:
                    _touch(image_path.parent)
                    return blur_path
            except Exception as e:
                logger.debug(f"模糊预览缓存校验失败，将重新生成: {e}")
        try:
            with self._busy(image_path.parent.name, blur_path.stem):
                size = await asyncio.to_thread(
                    _blur_image_sync, image_path, blur_path, self.blur_intensity
                )
            _touch(image_path.parent)
            self._note_cache_growth(size or 0)
            return blur_path
        except Exception as e:
            logger.error(f"生成模糊预览图失败: {e}")
            return None

    async def _yield_blur_preview(self, event, artwork_info: dict, pid: str):
        """/pid2pdf 发送 R18 PDF 前，先发一张轻度模糊的首图预览。"""
        if not self.enable_blur_preview:
            return
        try:
            img_dir = self.temp_dir / pid if self.temp_dir else None
            images = _sorted_images(img_dir) if img_dir else []
            if not images and artwork_info:
                images = await self._download_images(artwork_info, pid, 1)
            if not images:
                return
            blur_path = await self._get_blur_preview(images[0])
            if blur_path:
                yield event.chain_result(
                    [Image.fromFileSystem(str(blur_path.absolute()))]
                )
        except Exception as e:
            logger.error(f"发送模糊预览图失败: {e}")

    async def _send_pdf(self, event: AstrMessageEvent, pdf_path: Path, pid: str):
        """发送PDF文件给用户"""
        try:
            if pdf_path.exists():
                # 发送文件。
                # 平台是在 handler 返回之后才真正去读这个文件的，所以除了
                # _busy（覆盖本函数执行期间）之外，还要把 mtime 刷成现在，
                # 让清理的 CACHE_MIN_AGE_SECONDS 窗口把这次发送也罩住。
                with self._busy(pdf_path.stem):
                    yield event.chain_result([File(file=str(pdf_path),name=f"{pid}.pdf")])
                _touch(pdf_path)
                # logger.info(f"PDF文件已生成并发送: {pid}.pdf")
            else:
                yield event.plain_result("PDF文发送失败")
            
        except Exception as e:
            logger.error(f"发送PDF失败: {e}")
            yield event.plain_result(f"发送PDF文件失败: {str(e)}")

    async def _send_img(self, event: AstrMessageEvent, img_path: Path, pid: str, fake_record = False):
        """发送图片文件给用户"""
        try:
            # 排序后再发送，否则 image_10 会排在 image_2 前面
            imgs = _sorted_images(img_path)
            if not imgs:
                yield event.plain_result("图片发送失败")
                return

            # 发送期间标记为「正在使用」，避免清理把正在读的图片删掉
            with self._busy(img_path.name):
                # 每条消息链最多 10 个组件，超出就分页发送
                chains: List[list] = []
                chain: list = [Plain(f'PID：{pid}')]
                for img in imgs:
                    if len(chain) >= 10:
                        chains.append(chain)
                        chain = []
                    chain.append(Image.fromFileSystem(str(img.absolute())))
                if chain:
                    chains.append(chain)

                if fake_record:
                    for one_chain in chains:
                        node = Node(
                                uin=event.get_self_id(),
                                name="AstrBot",
                                content=one_chain
                            )
                        yield event.chain_result([node])
                else:
                    for one_chain in chains:
                        yield event.chain_result(one_chain)
            # 同上：平台稍后才读这些图片，刷新 mtime 让清理窗口罩住这次发送
            _touch(img_path)
            # logger.info(f"图片已送: {pid}")
            yield event.plain_result("图片已发送，如果看不到，就是被企鹅的大手截胡了，改用/pid2pdf发送吧！")
            
        except Exception as e:
            logger.error(f"发送图片失败: {e}")
            yield event.plain_result(f"发送图片失败: {str(e)}")


    def _cache_usage_bytes(self) -> int:
        """当前缓存占用（temp 图片 + persistent PDF）。同步，需在线程里调用。"""
        return _dir_size(self.temp_dir) + _dir_size(self.persistent_dir)

    @filter.command("清理缓存")
    async def clean_cache(self, event: AstrMessageEvent):
        """立即按策略清理一次缓存，并报告释放了多少空间

        主要用于不想等后台任务、想手动腾地方的情况。
        """
        if self.max_cache_size <= 0:
            yield event.plain_result("未设置缓存上限（max_cache_size=0），不会自动清理。")
            return
        if not self.temp_dir or not self.persistent_dir:
            yield event.plain_result("插件尚未初始化完成，暂时无法清理缓存。")
            return

        before = await asyncio.to_thread(self._cache_usage_bytes)
        stats = await self._cache_cleanup_if_needed()
        after = await asyncio.to_thread(self._cache_usage_bytes)
        limit_mb = self.max_cache_size
        if stats.get("freed"):
            yield event.plain_result(
                f"缓存清理完成\n"
                f"清理前: {before / 1024 / 1024:.1f}MB\n"
                f"清理后: {after / 1024 / 1024:.1f}MB（上限 {limit_mb}MB）\n"
                f"删除 PDF {stats['deleted_pdfs']} 个、图片目录 {stats['deleted_dirs']} 个"
            )
        else:
            yield event.plain_result(
                f"当前缓存 {before / 1024 / 1024:.1f}MB，未超过上限 {limit_mb}MB，无需清理。"
            )

    @filter.command("pixiv_ranking")
    async def pixiv_ranking(self, event: AstrMessageEvent):
        """获取Pixiv排行榜作品并发送"""
        try:
            # 解析用户输入的参数
            message_parts = event.message_str.strip().split()
            
            # 设置默认参数
            mode = "day"  # 默认日榜
            date = None  # 默认当前日期
            count = 5  # 默认获取5个作品
            
            # 解析参数
            if len(message_parts) >= 2:
                # 第一个参数是排行榜类型
                mode_input = message_parts[1].lower()
                if mode_input in RANKING_MODES:
                    mode = mode_input
                elif mode_input.isdigit():
                    count = max(1, min(int(mode_input), 10))  # 最多10个作品
            
            if len(message_parts) >= 3:
                # 第二个参数可能是数量
                if message_parts[2].isdigit():
                    count = max(1, min(int(message_parts[2]), 10))

            # 应用R18过滤设置：只有 R18 榜才需要被降级，
            # 以前的写法会把 day_male / week_rookie 这类正常榜单也改写成日榜。
            r18_mode = self.config.get("r18_mode", "过滤 R18")
            if r18_mode == "过滤 R18" and mode in R18_RANKING_MODES:
                mode = "day"  # 强制使用日榜

            # 注意：_process_ranking_request 是异步生成器，必须用 async for，
            # 用普通 for 会抛 TypeError: 'async_generator' object is not iterable
            async for result in self._process_ranking_request(event, mode, date, count):
                yield result

        except Exception as e:
            logger.error(f"获取Pixiv排行榜时出错: {e}")
            yield event.plain_result(f"获取排行榜时出现错误: {str(e)}")

    async def _process_ranking_request(self, event: AstrMessageEvent, mode: str, date: str, count: int):
        """Process and send Pixiv ranking request"""
        yield event.plain_result(f"正在获取Pixiv {mode} 排行榜前 {count} 个作品，请稍候...")
        
        # Get ranking data
        ranking_data = await self._get_ranking(mode, date, count)
        if not ranking_data:
            yield event.plain_result("获取排行榜失败，请检查网络连接或稍后重试")
            return
        
        # Send artwork info and images
        async for result in self._send_ranking_results(event, ranking_data, count, mode):
            yield result
    
    async def _get_ranking(self, mode: str = "day", date: str = None, count: int = 5) -> list:
        """获取Pixiv排行榜数据"""
        try:
            if not self.papi:
                logger.error("Pixiv API未初始化")
                return None
            
            # 获取排行榜。pixivpy3 是同步库，直接调用会阻塞事件循环，
            # 让 cron 检查循环卡住（misfire）；这里丢到线程里并用锁串行化。
            error_info = ''
            result = None
            async with self._papi_lock:
                for i in range(3):
                    try:
                        result = await asyncio.to_thread(
                            self.papi.illust_ranking, mode=mode, date=date
                        )
                    except Exception as e:
                        logger.error(f"获取排行榜数据失败: {e}")
                        error_info = e
                        result = None
                    if result and result.illusts:
                        break
                    logger.info("尝试重新登录Pixiv")
                    try:
                        await asyncio.to_thread(
                            self.papi.auth, refresh_token=self.refresh_token
                        )
                    except Exception as e:
                        logger.error(f"重新登录Pixiv失败: {e}")
                        error_info = e
                    await asyncio.sleep(1)
            if result and result.illusts:
                # 应用AI过滤设置
                ai_filter_mode = self.config.get("ai_filter_mode", "显示 AI 作品")
                filtered_illusts = []
                
                for illust in result.illusts[:count * 2]:  # 获取更多以便过滤
                    # AI作品过滤
                    is_ai = _is_ai_illust(illust)
                    
                    if ai_filter_mode == "过滤 AI 作品" and is_ai:
                        continue
                    elif ai_filter_mode == "仅 AI 作品" and not is_ai:
                        continue
                    
                    filtered_illusts.append({
                        "id": illust.id,
                        "title": illust.title,
                        "user": {
                            "id": illust.user.id,
                            "name": illust.user.name
                        },
                        "meta_single_page": illust.meta_single_page,
                        "meta_pages": illust.meta_pages,
                        "total_view": illust.total_view,
                        "total_bookmarks": illust.total_bookmarks,
                        "sanity_level": illust.sanity_level,
                        "tags": illust.tags,
                        "is_ai": is_ai
                    })
                    
                    if len(filtered_illusts) >= count:
                        break
                
                return filtered_illusts[:count]
            else:
                logger.error(f"排行榜数据为空,错误信息：{error_info}")
                return None
                
        except Exception as e:
            logger.error(f"获取排行榜数据失败: {e}")
            return None
    
    async def _send_ranking_results(self, event: AstrMessageEvent, ranking_data: list, count: int, mode: str):
        """发送排行榜结果"""
        try:
            pdf_img_paths = []
            blur_img_paths = []  # R18 汇总 PDF 用的首图模糊预览
            combined_infos = ["作品信息：\n"]
            is_r18 = mode in R18_RANKING_MODES
            for i, artwork in enumerate(ranking_data, 1):
                pid = str(artwork["id"])
                is_r18 = mode in R18_RANKING_MODES
                # 构建作品信息
                info_text = _format_artwork_info(artwork, index=i)
                if is_r18:
                    combined_infos.append(info_text + "\n\n")
                else:
                    yield event.plain_result(info_text)
                
                # 下载并发送第一张图片作为预览
                try:
                    # 检查本地是否已有图片
                    img_dir = self.temp_dir / f"{pid}"
                    existing_imgs = _sorted_images(img_dir)
                    if existing_imgs:
                        # 发送已有的第一页（排序过，image_0 才是第一页）
                        first_img = existing_imgs[0]
                        if is_r18:
                            pdf_img_paths.append(first_img.absolute())
                            blur_img_paths.append(first_img.absolute())
                        else:
                            yield event.chain_result([Image.fromFileSystem(str(first_img.absolute()))])
                    else:
                        # 下载第一张图片
                        image_paths = await self._download_images(artwork, pid, 1)
                        if image_paths:
                            if is_r18:
                                pdf_img_paths.append(image_paths[0].absolute())
                                blur_img_paths.append(image_paths[0].absolute())
                            else:
                                yield event.chain_result([Image.fromFileSystem(str(image_paths[0].absolute()))])
                        else:
                            yield event.plain_result("图片下载失败")
                except Exception as e:
                    logger.error(f"发送排行榜图片失败: {e}")
                    yield event.plain_result(f"图片发送失败: {str(e)}")
                
                # 添加分隔
                # if i < len(ranking_data):
                #     yield event.plain_result("---")
            # R18 排行榜：所有作品的首图模糊预览合成一个转发消息，先发再发 PDF
            if is_r18 and blur_img_paths:
                blur_components = []
                for img_path in blur_img_paths:
                    blur_path = await self._get_blur_preview(img_path)
                    if blur_path:
                        blur_components.append(
                            Image.fromFileSystem(str(blur_path.absolute()))
                        )
                if blur_components:
                    yield event.chain_result(
                        [
                            Node(
                                uin=event.get_self_id(),
                                name="AstrBot",
                                content=blur_components,
                            )
                        ]
                    )
            if len(pdf_img_paths) > 0:
                pdf_name = f"{mode}_{date.today()}"
                # 排行榜每个作品只取第一张，天然是预览集合，按预览命名
                pdf_path = await self._create_pdf(pdf_img_paths, pdf_name, preview=True)
                if not pdf_path:
                    yield event.plain_result(f"生成PDF失败")
                    return
                yield event.chain_result([File(file=str(pdf_path),name=pdf_path.name)])
                chain = []
                for info in combined_infos:
                    chain.append(Plain(info))
                node = Node(
                            uin=event.get_self_id(),
                            name="AstrBot",
                            content=chain
                        )
                yield event.chain_result([node])
        except Exception as e:
            logger.error(f"发送排行榜结果失败: {e}")
            yield event.plain_result(f"发送结果时出现错误: {str(e)}")

    # ------------------------------------------------------------------
    # 排行榜定时推送
    # ------------------------------------------------------------------
    def _start_ranking_schedule(self) -> None:
        """启动后台 cron 检查循环。重复调用是安全的。"""
        if not self.enable_ranking_schedule or not self._ranking_tasks:
            logger.info("排行榜定时推送未启用或没有有效任务，跳过启动")
            return
        if self._ranking_schedule_task is not None and not self._ranking_schedule_task.done():
            return
        # 从启动分钟开始对齐，不回放插件启动前的内容
        self._ranking_last_check_minute = datetime.now().replace(second=0, microsecond=0)
        self._ranking_schedule_task = asyncio.create_task(self._ranking_schedule_loop())
        logger.info(
            f"排行榜定时推送已启动，共 {len(self._ranking_tasks)} 条任务，"
            f"每 {RANKING_SCHEDULE_TICK_SECONDS} 秒检查一次"
        )

    async def _ranking_schedule_loop(self) -> None:
        """轮询 cron；事件循环被占用导致漏触发时按分钟补扫一次。"""
        try:
            while True:
                await asyncio.sleep(RANKING_SCHEDULE_TICK_SECONDS)
                now = datetime.now().replace(second=0, microsecond=0)
                last = self._ranking_last_check_minute
                if last is None:
                    self._ranking_last_check_minute = now
                    continue
                if now <= last:
                    continue  # 同一分钟内的重复 tick

                # 事件循环被同步调用卡住时 last 可能落后很多分钟。
                # 只补扫最近 N 分钟，且每条任务最多补一次（取最近一次命中），
                # 避免机器人停机很久后一次性刷屏。
                gap = int((now - last).total_seconds() // 60)
                if gap > RANKING_SCHEDULE_MAX_MISFIRE_MINUTES:
                    logger.warning(
                        f"排行榜定时推送落后 {gap} 分钟，只补扫最近 "
                        f"{RANKING_SCHEDULE_MAX_MISFIRE_MINUTES} 分钟"
                    )
                start = max(
                    last + timedelta(minutes=1),
                    now - timedelta(minutes=RANKING_SCHEDULE_MAX_MISFIRE_MINUTES - 1),
                )
                minutes = []
                cursor = start
                while cursor <= now:
                    minutes.append(cursor)
                    cursor += timedelta(minutes=1)

                # 先推进检查点，推送失败也不反复补同一批
                self._ranking_last_check_minute = now
                cutoff = (
                    now - timedelta(minutes=RANKING_SCHEDULE_MAX_MISFIRE_MINUTES + 1)
                ).strftime("%Y-%m-%d %H:%M")
                self._ranking_fired = {
                    key: value
                    for key, value in self._ranking_fired.items()
                    if value >= cutoff
                }

                for task in self._ranking_tasks:
                    if not task.enabled or not task.sessions:
                        continue
                    matched = None
                    for minute in reversed(minutes):
                        try:
                            if cron_matches(task.cron, minute):
                                matched = minute
                                break
                        except Exception as e:
                            logger.warning(f"任务 #{task.index} cron 匹配失败: {e}")
                            break
                    if matched is None:
                        continue

                    stamp = matched.strftime("%Y-%m-%d %H:%M")
                    if matched != now:
                        logger.warning(
                            f"任务 #{task.index} 发生漏触发，补发 {stamp} 的推送"
                        )
                    if self._ranking_fired.get(task.fingerprint) == stamp:
                        continue
                    self._ranking_fired[task.fingerprint] = stamp

                    push_task = asyncio.create_task(
                        self._run_ranking_schedule_task(task)
                    )
                    self._ranking_active_tasks.add(push_task)
                    push_task.add_done_callback(self._ranking_active_tasks.discard)

        except asyncio.CancelledError:
            logger.info("排行榜定时推送检查已停止")
            raise

    async def _run_ranking_schedule_task(self, task: RankingTask) -> None:
        """执行一条定时任务：抓一次排行榜，再推送到它配置的所有会话。"""
        # 串行推送，避免多条任务同时打 Pixiv API
        async with self._ranking_push_lock:
            try:
                mode = task.mode
                r18_mode = self.config.get("r18_mode", "过滤 R18")
                if r18_mode == "过滤 R18" and mode in R18_RANKING_MODES:
                    logger.info(
                        f"定时任务 #{task.index} 的 {mode} 榜因 R18 过滤策略降级为 day"
                    )
                    mode = "day"

                logger.info(
                    f"开始执行排行榜定时任务 #{task.index}: mode={mode}, "
                    f"cron={task.cron}, count={task.count}"
                )
                ranking_data = await self._get_ranking(mode, None, task.count)
                if not ranking_data:
                    logger.warning(
                        f"定时任务 #{task.index} 获取 {mode} 排行榜失败，跳过推送"
                    )
                    return

                chains = await self._build_ranking_chains(ranking_data, mode)
                label = RANKING_MODE_LABELS.get(mode, mode)
                header = MessageChain().message(
                    f"Pixiv {label} 定时推送（前 {len(ranking_data)} 名）"
                )
                for session in task.sessions:
                    try:
                        await self.context.send_message(session, header)
                        for chain in chains:
                            await self.context.send_message(session, chain)
                            if RANKING_SCHEDULE_PUSH_INTERVAL > 0:
                                await asyncio.sleep(RANKING_SCHEDULE_PUSH_INTERVAL)
                    except Exception as e:
                        logger.error(
                            f"定时任务 #{task.index} 推送到 {session} 失败: {e}"
                        )
                logger.info(
                    f"排行榜定时任务 #{task.index} 完成，推送 {len(task.sessions)} 个会话"
                )
            except Exception as e:
                logger.error(f"执行排行榜定时任务 #{task.index} 失败: {e}", exc_info=True)

    async def _build_ranking_chains(self, ranking_data: list, mode: str) -> list:
        """把排行榜数据预先做成消息链，多个会话可以复用同一批结果。

        命令回复走 _send_ranking_results(event)，定时推送没有 event，
        所以用 context.send_message(UMO, chain) 这条路径发送。
        """
        chains: list = []
        is_r18 = mode in R18_RANKING_MODES
        prepared = []

        for i, artwork in enumerate(ranking_data, 1):
            info_text = _format_artwork_info(artwork, index=i)
            pid = str(artwork["id"])
            img_dir = self.temp_dir / pid if self.temp_dir else None
            existing = _sorted_images(img_dir) if img_dir else []
            if existing:
                first_img = existing[0]
            else:
                image_paths = await self._download_images(artwork, pid, 1)
                first_img = image_paths[0] if image_paths else None
            prepared.append((info_text, first_img))

        if is_r18:
            # 所有作品的首图模糊预览合成一个转发消息，先发再发 PDF。
            # 定时推送没有 event，Node 的 uin 用 0（OneBot 合并转发可接受）。
            blur_components = []
            for _, path in prepared:
                if path is None:
                    continue
                blur_path = await self._get_blur_preview(path)
                if blur_path:
                    blur_components.append(
                        Image.fromFileSystem(str(blur_path.absolute()))
                    )
            if blur_components:
                chain = MessageChain()
                chain.chain = [
                    Node(uin="0", name="AstrBot", content=blur_components)
                ]
                chains.append(chain)
            # R18 榜和手动命令一致：图片汇总成一个预览 PDF，文字集中发一条
            pdf_paths = [
                str(path.absolute()) for _, path in prepared if path is not None
            ]
            if pdf_paths:
                pdf_path = await self._create_pdf(
                    pdf_paths, f"{mode}_{date.today()}", preview=True
                )
                if pdf_path:
                    chain = MessageChain()
                    chain.chain = [File(file=str(pdf_path), name=pdf_path.name)]
                    chains.append(chain)
                else:
                    chains.append(MessageChain().message("生成PDF失败"))
            info_text = "作品信息：\n" + "\n\n".join(
                info for info, _ in prepared
            )
            chains.append(MessageChain().message(info_text))
        else:
            for info_text, img_path in prepared:
                chains.append(MessageChain().message(info_text))
                if img_path:
                    chains.append(
                        MessageChain().file_image(str(img_path.absolute()))
                    )
                else:
                    chains.append(MessageChain().message("图片下载失败"))

        return chains

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("pid_rank_task")
    async def ranking_task_command(self, event: AstrMessageEvent):
        """查看定时任务，或手动触发一次用于调试（仅管理员）"""
        parts = event.message_str.strip().split()
        tasks = self._ranking_tasks

        if len(parts) >= 3 and parts[1].lower() in ("run", "trigger"):
            try:
                index = int(parts[2])
            except ValueError:
                yield event.plain_result("序号必须是数字，例如 /pid_rank_task run 1")
                return
            task = next((item for item in tasks if item.index == index), None)
            if task is None:
                yield event.plain_result(
                    f"没有找到第 {index} 条任务，当前共 {len(tasks)} 条有效任务"
                )
                return
            yield event.plain_result(
                f"正在手动触发第 {index} 条任务（{task.mode} / {task.cron}）…"
            )
            await self._run_ranking_schedule_task(task)
            yield event.plain_result("触发完成，请查看目标会话")
            return

        if not tasks:
            yield event.plain_result("未配置有效的排行榜定时任务。")
            return

        lines = [
            f"共 {len(tasks)} 条定时任务（总开关："
            f"{'开启' if self.enable_ranking_schedule else '关闭'}）："
        ]
        for task in tasks:
            lines.append(
                f"#{task.index} {task.mode} | {task.cron} | {task.count} 张 | "
                f"{'启用' if task.enabled else '停用'} | {len(task.sessions)} 个会话"
            )
        lines.append("手动触发：/pid_rank_task run <序号>")
        yield event.plain_result("\n".join(lines))

    @filter.command("puid")
    async def puid(self, event: AstrMessageEvent):
        """根据画师UID下载最新作品"""
        try:
            # 解析用户输入的参数
            message_parts = event.message_str.strip().split()
            if len(message_parts) < 2:
                yield event.plain_result("请提供画师UID，格式: /puid <UID> [数量]")
                return
            
            uid = message_parts[1].strip()
            if not uid.isdigit():
                yield event.plain_result("画师UID必须是数字")
                return
            
            # 解析作品数量参数
            count = 5  # 默认5个作品
            if len(message_parts) >= 3:
                try:
                    count = int(message_parts[2])
                    count = min(max(count, 1), 10)  # 限制在1-10之间
                except ValueError:
                    yield event.plain_result("作品数量必须是数字")
                    return
            
            yield event.plain_result(f"开始获取画师 {uid} 的最新 {count} 个作品，请稍候...")
            
            # 获取画师信息和作品列表
            artist_works = await self._get_artist_works(uid, count)
            if not artist_works:
                yield event.plain_result(f"无法获取画师 {uid} 的作品信息")
                return
            
            artist_name = artist_works["artist_name"]
            works = artist_works["works"]
            
            if not works or len(works) == 0:
                yield event.plain_result(f"画师 {artist_name} (UID: {uid}) 没有符合过滤条件的作品")
                return
            # 发送画师信息
            yield event.plain_result(f"画师: {artist_name} (UID: {uid})\n共找到 {len(works)} 个作品")

            # 发送画师作品
            async for result in self._send_artist_works(event, artist_works, uid, count):
                yield result
        except Exception as e:
            logger.error(f"处理画师UID时出错: {e}")
            yield event.plain_result(f"处理过程中出现错误: {str(e)}")
    
    async def _get_artist_works(self, uid: str, count: int = 5) -> list:
        """获取画师的最新作品"""
        try:
            if not self.papi:
                logger.error("Pixiv API未初始化")
                return None
            
            # 获取画师信息
            error_info = None
            # 必须先初始化：三次都失败时 user_detail 不能处于未绑定状态，
            # 否则下面的 `if not user_detail` 会抛 UnboundLocalError
            user_detail = None
            for i in range(3):
                try:
                    user_detail = self.papi.user_detail(uid)
                except Exception as e:
                    logger.error(f"获取画师信息失败: {e}")
                    error_info = e
                    user_detail = None
                if user_detail and user_detail.user:
                    break
                logger.info("尝试重新登录Pixiv")
                self.papi.auth(refresh_token=self.refresh_token)
                await asyncio.sleep(1)
            if not user_detail or not user_detail.user:
                logger.error(f"未找到画师 {uid}，错误信息：{error_info}")
                return None
            
            artist_name = user_detail.user.name
            # logger.info(f"找到画师: {artist_name} (UID: {uid})")
            
            # 获取画师的插画作品
            result = None
            for i in range(3):
                try:
                    result = self.papi.user_illusts(uid)
                except Exception as e:
                    logger.error(f"获取画师作品列表失败: {e}")
                    result = None
                if result and result.illusts is not None:
                    break
                logger.info("尝试重新登录Pixiv")
                self.papi.auth(refresh_token=self.refresh_token)
                await asyncio.sleep(1)
            if not result or not result.illusts:
                logger.error(f"画师 {uid} 没有作品")
                return None
            
            # 应用过滤设置
            r18_mode = self.config.get("r18_mode", "过滤 R18")
            ai_filter_mode = self.config.get("ai_filter_mode", "显示 AI 作品")
            
            filtered_works = []
            for illust in result.illusts:
                # R18过滤
                is_r18_r18g = _is_r18_artwork(illust.tags)
                if r18_mode == "过滤 R18" and is_r18_r18g:
                    continue
                elif r18_mode == "仅 R18" and not is_r18_r18g:
                    continue
                
                # AI作品过滤
                is_ai = _is_ai_illust(illust)
                if ai_filter_mode == "过滤 AI 作品" and is_ai:
                    continue
                elif ai_filter_mode == "仅 AI 作品" and not is_ai:
                    continue
                
                filtered_works.append({
                    "id": illust.id,
                    "title": illust.title,
                    "user": {
                        "id": illust.user.id,
                        "name": illust.user.name
                    },
                    "meta_single_page": illust.meta_single_page,
                    "meta_pages": illust.meta_pages,
                    "total_view": illust.total_view,
                    "total_bookmarks": illust.total_bookmarks,
                    "sanity_level": illust.sanity_level,
                    "tags": illust.tags,
                    # "create_date": illust.create_date,
                    "is_ai": is_ai
                })
                
                if len(filtered_works) >= count:
                    break
            
            return {
                "artist_name": artist_name,
                "artist_uid": uid,
                "works": filtered_works[:count]
            }
            
        except Exception as e:
            logger.error(f"获取画师作品失败: {e}")
            return None

    async def _get_artist_mangas(self, uid: str, count: int = 5) -> list:
        """获取画师的最新漫画"""
        try:
            if not self.papi:
                logger.error("Pixiv API未初始化")
                return None
            
            # 获取画师信息
            error_info = None
            user_detail = None
            for i in range(3):
                try:
                    user_detail = self.papi.user_detail(uid)
                except Exception as e:
                    logger.error(f"获取画师信息失败: {e}")
                    error_info = e
                    user_detail = None
                if user_detail and user_detail.user:
                    break
                logger.info("尝试重新登录Pixiv")
                self.papi.auth(refresh_token=self.refresh_token)
                await asyncio.sleep(1)
            if not user_detail or not user_detail.user:
                logger.error(f"未找到画师 {uid}，错误信息：{error_info}")
                return None
            
            artist_name = user_detail.user.name
            # logger.info(f"找到画师: {artist_name} (UID: {uid})")
            
            # 获取画师的插画作品
            result = None
            for i in range(3):
                try:
                    result = self.papi.user_illusts(uid, "manga")
                except Exception as e:
                    logger.error(f"获取画师漫画列表失败: {e}")
                    result = None
                if result and result.illusts is not None:
                    break
                logger.info("尝试重新登录Pixiv")
                self.papi.auth(refresh_token=self.refresh_token)
                await asyncio.sleep(1)
            if not result or not result.illusts:
                logger.error(f"画师 {uid} 没有作品")
                return None
            
            # 应用过滤设置
            r18_mode = self.config.get("r18_mode", "过滤 R18")
            ai_filter_mode = self.config.get("ai_filter_mode", "显示 AI 作品")
            
            filtered_works = []
            for illust in result.illusts:
                # R18过滤
                is_r18_r18g = _is_r18_artwork(illust.tags)
                if r18_mode == "过滤 R18" and is_r18_r18g:
                    continue
                elif r18_mode == "仅 R18" and not is_r18_r18g:
                    continue
                
                # AI作品过滤
                is_ai = _is_ai_illust(illust)
                if ai_filter_mode == "过滤 AI 作品" and is_ai:
                    continue
                elif ai_filter_mode == "仅 AI 作品" and not is_ai:
                    continue
                
                filtered_works.append({
                    "id": illust.id,
                    "title": illust.title,
                    "user": {
                        "id": illust.user.id,
                        "name": illust.user.name
                    },
                    "meta_single_page": illust.meta_single_page,
                    "meta_pages": illust.meta_pages,
                    "total_view": illust.total_view,
                    "total_bookmarks": illust.total_bookmarks,
                    "sanity_level": illust.sanity_level,
                    "tags": illust.tags,
                    # "create_date": illust.create_date,
                    "is_ai": is_ai
                })
                
                if len(filtered_works) >= count:
                    break
            
            return {
                "artist_name": artist_name,
                "artist_uid": uid,
                "works": filtered_works[:count]
            }
            
        except Exception as e:
            logger.error(f"获取画师作品失败: {e}")
            return None
        
    async def _send_artist_works(self, event: AstrMessageEvent, artist_data: dict, uid: str, count: int):
        """发送画师作品结果"""
        try:
            works = artist_data["works"]
            for i, artwork in enumerate(works, 1):
                pid = str(artwork["id"])
                # 构建作品信息：这里省略作者（列表本身就是某位画师的），
                # 但保留标签和 R18 标记
                info_text = _format_artwork_info(
                    artwork,
                    index=i,
                    include_tags=True,
                    include_r18=True,
                    include_author=False,
                )

                yield event.plain_result(info_text)
                
                # 下载并发送第一张图片作为预览
                try:
                    # 检查本地是否已有图片
                    img_dir = self.temp_dir / f"{pid}"
                    existing_imgs = _sorted_images(img_dir)
                    if existing_imgs:
                        # 发送已有的第一页（排序过，image_0 才是第一页）
                        first_img = existing_imgs[0]
                        yield event.chain_result([Image.fromFileSystem(str(first_img.absolute()))])
                    else:
                        # 下载第一张图片
                        image_paths = await self._download_images(artwork, pid, 1)
                        if image_paths:
                            yield event.chain_result([Image.fromFileSystem(str(image_paths[0].absolute()))])
                        else:
                            yield event.plain_result("图片下载失败")
                            
                except Exception as e:
                    logger.error(f"发送画师作品图片失败: {e}")
                    yield event.plain_result(f"图片发送失败: {str(e)}")
                
                # 添加分隔
                # if i < len(works):
                #     yield event.plain_result("---")
                    
        except Exception as e:
            logger.error(f"发送画师作品结果失败: {e}")
            yield event.plain_result(f"发送结果时出现错误: {str(e)}")

    @filter.command("订阅画师")
    async def add_sub(self, event: AstrMessageEvent):
        """订阅画师最新作品"""
        # 解析用户输入的参数
        message_parts = event.message_str.strip().split()
        if len(message_parts) < 2:
            yield event.plain_result("请提供画师UID，格式: /订阅画师 123456")
            return

        uid = _parse_uid_arg(message_parts[1])
        if not uid:
            yield event.plain_result(
                "画师UID必须是数字，也可以直接把 Pixiv 画师链接发出来"
            )
            return
        async for result in self._subscribe_artist(event, uid):
            yield result

    async def _subscribe_artist(self, event: AstrMessageEvent, uid: str):
        """订阅画师，并立刻拉一次最新作品发出来。

        也供 Pixiv 画师链接识别复用。
        """
        if not self.enable_subscription or self.sub_center is None:
            yield event.plain_result("订阅功能未开启")
            return
        if not uid.isdigit():
            yield event.plain_result("画师UID必须是数字")
            return

        group_id = event.unified_msg_origin
        # 添加订阅
        await self.sub_center.add_subscription(uid, group_id)
        yield event.plain_result(
            f"成功订阅画师 UID: {uid} "
        )

        # 订阅成功后立刻按 /puid 的方式拉一次，并把这次已经发过的最新作品 ID
        # 写进订阅记录，免得下一轮定时刷新把刚发过的作品重复发一遍
        artist_works = await self._get_artist_works(uid, 5)
        if not artist_works:
            yield event.plain_result(f"暂时无法获取画师 {uid} 的作品，之后会自动刷新")
            return

        artist_name = artist_works.get("artist_name")
        works = artist_works.get("works") or []
        if not works:
            yield event.plain_result(
                f"画师 {artist_name} (UID: {uid}) 没有符合过滤条件的作品"
            )
            return

        yield event.plain_result(
            f"画师: {artist_name} (UID: {uid})\n共找到 {len(works)} 个作品"
        )
        async for result in self._send_artist_works(event, artist_works, uid, len(works)):
            yield result

        newest_id = max(int(work["id"]) for work in works)
        await self.sub_center.renew_last_updated_id(uid, newest_id)
        await self.sub_center.renew_last_updated_time(uid)
        logger.info(f"订阅画师 {uid} 完成，最新作品ID已记录为 {newest_id}")

    @filter.command("删除订阅")
    async def remove_sub(self, event: AstrMessageEvent):
        """删除订阅"""
        if not self.enable_subscription or self.sub_center is None:
            yield event.plain_result("订阅功能未开启")
            return
        # 解析用户输入的参数
        message_parts = event.message_str.strip().split()
        if len(message_parts) < 2:
            yield event.plain_result("请提供画师UID，格式: /删除订阅 123456")
            return
        
        uid = message_parts[1].strip()
        if not uid.isdigit():
            yield event.plain_result("画师UID必须是数字")
            return
        group_id = event.unified_msg_origin
        
        # 添加订阅
        sucess = await self.sub_center.remove_subscription(uid, group_id)
        if sucess:
            yield event.plain_result(f"删除订阅成功")
        else:
            yield event.plain_result(f"删除订阅失败")

    @filter.command("刷新订阅")
    async def refresh_subscriptions(self, event: AstrMessageEvent):
        """手动触发一次订阅刷新"""
        if not self.enable_subscription or self.sub_center is None:
            yield event.plain_result("订阅功能未开启")
            return
        yield event.plain_result("开始手动刷新订阅，请稍候…")
        await self.sub_center.manual_refresh()

    async def _handle_sub_update(self, sub_data_list: list[SubscriptionData]):
        logger.info("开始更新订阅")
        try:
            update_count = 0
            for sub_data in sub_data_list:
                if update_count >= self.max_update_limit:
                    logger.info(f"本次更新已达到最大限制 {self.max_update_limit}，跳过剩余画师")
                    break
                user_id = sub_data["user_id"]
                sub_groups = sub_data["sub_groups"]
                last_updated_id = sub_data["last_updated_id"]
                new_updated_id = int(last_updated_id)
                last_updated_time = sub_data["last_updated_time"]
                rand_update_interval =random.randint(86400, 172800)
                if int(datetime.now().timestamp()) - int(last_updated_time) < rand_update_interval:
                    # logger.info(f"画师 {user_id} 的上次作品更新距离现在不足{rand_update_interval//3600}小时，跳过本次更新")
                    continue
                await asyncio.sleep(10)
                # 获取最新插图和漫画
                for content_type in ["插画", "漫画"]:
                    artist_works = None
                    if content_type == "插画":
                        artist_works = await self._get_artist_works(user_id, 10)
                    else:
                        continue
                        artist_works = await self._get_artist_mangas(user_id, 1)
                    if not artist_works:
                        logger.error(f"无法获取画师 {user_id} 的 {content_type} 作品信息")
                        continue
                    await self.sub_center.renew_last_updated_time(user_id)
                    artist_name = artist_works["artist_name"]
                    works = artist_works["works"] or []
                    works.sort(key=lambda x: int(x["id"]), reverse=True)
                    new_works = []
                    #单一类型的最新作品id
                    _new_updated_id_single_type = int(last_updated_id)
                    for artwork_info in works:
                        _new_updated_id_single_type = max(_new_updated_id_single_type, int(artwork_info["id"]))
                        if int(artwork_info["id"]) <= int(last_updated_id):
                            break
                        new_works.append(artwork_info)
                    new_works = new_works[:5]
                    # 更新最后作品ID
                    if _new_updated_id_single_type > new_updated_id:
                        new_updated_id = _new_updated_id_single_type
                        await self.sub_center.renew_last_updated_id(user_id, new_updated_id)
                    if len(new_works) == 0:
                        # logger.info(f"画师 {artist_name} (UID: {user_id}) 没有符合过滤条件的 {content_type} 新作品")
                        continue
                    else:
                        update_count += 1
                    for group_id in sub_groups:
                        await self.context.send_message(group_id, MessageChain().message(f"画师: {artist_name} (UID: {user_id})\n有 {len(new_works)} 个{content_type}新作品"))
                    for artwork_info in new_works:
                        await asyncio.sleep(3)
                        #发送作品信息
                        pid = str(artwork_info["id"])
                        is_r18_r18g = _is_r18_artwork(artwork_info.get("tags"))
                        info_text = _format_artwork_info(
                            artwork_info, include_tags=True, include_r18=True
                        )
                        for group_id in sub_groups:
                            await self.context.send_message(group_id, MessageChain().message(info_text))

                        # 下载图片（订阅只下前 10 张做预览）
                        image_paths = await self._download_images(artwork_info, pid, 10)
                        if not image_paths:
                            logger.info(f"下载PID {pid} 的图片失败")
                        else:
                            img_msg_chain = MessageChain()
                            if is_r18_r18g:
                                # R18 走 PDF 通道：先发一张轻度模糊的首图预览
                                blur_path = await self._get_blur_preview(image_paths[0])
                                if blur_path:
                                    blur_msg = MessageChain().file_image(
                                        str(blur_path.absolute())
                                    )
                                    for group_id in sub_groups:
                                        try:
                                            await self.context.send_message(group_id, blur_msg)
                                        except Exception as e:
                                            logger.error(f"发送订阅模糊预览失败: {e}")
                                # 生成PDF。订阅最多只下 10 张，没下全就按预览命名，
                                # 免得 /pid2pdf 把它当成完整缓存直接发出去
                                preview = _is_partial(artwork_info, image_paths)
                                pdf_path = await self._create_pdf(
                                    image_paths, pid, preview=preview
                                )
                                if not pdf_path:
                                    img_msg_chain = img_msg_chain.message("生成pdf失败")
                                else:
                                    img_msg_chain.chain = [
                                        File(
                                            file=str(pdf_path.absolute()),
                                            name=pdf_path.name,
                                        )
                                    ]
                            else:
                                for img in image_paths:
                                    img_msg_chain = img_msg_chain.file_image(str(img.absolute()))
                            for group_id in sub_groups:
                                try:
                                    await self.context.send_message(group_id, img_msg_chain)
                                except Exception as e:
                                    logger.error(f"发送订阅图片失败，{e}")
        except Exception as e:
            logger.error(f"更新订阅时出错： {e}")



    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    async def handle_text_event(self, event: AstrMessageEvent):
        """简易命令 + Pixiv 链接识别

        简易命令：今日色图 今日ai色图 今日排行榜 今日ai图
        链接识别：作品链接走 /pid，画师链接走 /订阅画师
        """
        text = event.message_str.strip()

        # 0) 指令消息交给指令处理器，避免 /pid <链接> 这类写法重复触发
        if _looks_like_plugin_command(text):
            return

        # 1) 简易命令
        if text in SIMPLE_COMMAND_MODES:
            async for result in self._process_ranking_request(
                event, mode=SIMPLE_COMMAND_MODES[text], date=None, count=10
            ):
                yield result
            return

        # 2) Pixiv 作品链接 -> 走 /pid
        pid = _extract_pixiv_artwork_id(text)
        if pid:
            logger.info(f"识别到 Pixiv 作品链接，PID: {pid}")
            async for result in self._send_artwork_images(event, pid):
                yield result
            return

        # 3) Pixiv 画师链接 -> 走订阅画师
        uid = _extract_pixiv_user_id(text)
        if uid:
            logger.info(f"识别到 Pixiv 画师链接，UID: {uid}")
            async for result in self._subscribe_artist(event, uid):
                yield result
            return

        # 4) 彩蛋 随机排行榜 超过一天后可再次触发，几率10%
        if (
            self.easter_egg
            and self.easter_egg_list  # 空列表会让 random.choice 抛异常
            and int(datetime.now().timestamp()) - self.egg_trigger_time > 86400
            and random.random() < 0.1
        ):
            self.egg_trigger_time = int(datetime.now().timestamp())
            async with aiofiles.open(str(self.egg_trigger_record_file), "w") as f:
                await f.write(str(self.egg_trigger_time))
            rank_name = random.choice(self.easter_egg_list)
            yield event.plain_result(f"你触发了今天的彩蛋！即将发送：{rank_name}")
            if rank_name in SIMPLE_COMMAND_MODES:
                async for result in self._process_ranking_request(
                    event, mode=SIMPLE_COMMAND_MODES[rank_name], date=None, count=10
                ):
                    yield result


    
    @filter.command("pid_help")
    async def help_command(self, event: AstrMessageEvent):
        """显示插件帮助信息"""
        mode_lines = "\n".join(
            f"- {mode}: {label}" for mode, label in RANKING_MODE_LABELS.items()
        )
        help_text = f"""
Pid2Pdf 插件使用说明：

命令格式：
/pid2pdf <Pixiv_ID> - 根据Pixiv ID下载图片并生成PDF
/pid <Pixiv_ID> - 根据Pixiv ID下载图片并发送
/pixiv_ranking [类型] [数量] - 获取Pixiv排行榜作品
/puid <UID> [数量] - 根据画师UID下载最新作品
/订阅画师 <UID> - 订阅画师的最新作品（订阅后立刻拉一次最新作品）
/删除订阅 <UID> - 取消订阅
/刷新订阅 - 立即刷新一次订阅
/清理缓存 - 立即按上限清理一次缓存
/pid_config - 查看当前配置状态（含当前会话 UMO）
/pid_rank_task - 查看排行榜定时任务（仅管理员）
/pid_rank_task run <序号> - 手动触发一条定时任务调试（仅管理员）

排行榜类型：
{mode_lines}

简易命令（群里直接发这几个词即可）：
今日色图 / 今日ai色图 / 今日排行榜 / 今日ai图

链接识别（群里直接发链接即可）：
https://www.pixiv.net/artworks/123456789  -> 等同于 /pid 123456789
https://www.pixiv.net/users/12345678      -> 等同于 /订阅画师 12345678

另外 /pid、/pid2pdf、/订阅画师 的参数也可以直接填链接。

示例：
/pid2pdf 123456789
/pid 123456789
/pixiv_ranking day 3
/pixiv_ranking week
/pixiv_ranking 5
/puid 12345678 3
/puid 87654321

        """
        yield event.plain_result(help_text.strip())

    @filter.command("pid_config")
    async def config_command(self, event: AstrMessageEvent):
        """显示当前配置状态"""
        cache_info = "未设置上限"
        if self.max_cache_size > 0 and self.temp_dir and self.persistent_dir:
            try:
                used = await asyncio.to_thread(self._cache_usage_bytes)
                cache_info = f"{used / 1024 / 1024:.1f}MB / {self.max_cache_size}MB"
            except Exception as e:
                cache_info = f"读取失败({e})"
        schedule_tasks = self._ranking_tasks
        config_info = f"""
Pid2Pdf 插件配置状态：

Pixiv API状态: {'已登录' if self.papi and self.refresh_token else '未配置'}
代理设置: {self.proxy if self.proxy else '未设置'}
订阅功能: {'已启用' if self.enable_subscription else '未启用'}
R18 过滤: {self.config.get('r18_mode', '过滤 R18')}
AI 作品过滤: {self.config.get('ai_filter_mode', '显示 AI 作品')}
缓存占用: {cache_info}
R18 模糊预览: {'已启用' if self.enable_blur_preview else '未启用'}（强度 {self.blur_intensity:g} 倍）
排行榜定时推送: {'已启用' if self.enable_ranking_schedule else '未启用'}（{len(schedule_tasks)} 条有效任务）
当前会话 UMO: {event.unified_msg_origin}

如需配置，请在插件配置文件中设置：
- refresh_token: 您的Pixiv refresh_token
- proxy: 代理服务器地址（可选）
- max_cache_size: 缓存上限（MB，0 表示不限制）
- enable_blur_preview / blur_intensity: R18 模糊预览开关与强度倍率（0.1 - 10，默认 3）
- enable_ranking_schedule / ranking_schedule_tasks: 排行榜定时推送
        """
        yield event.plain_result(config_info.strip())

    async def terminate(self):
        """插件销毁方法"""
        # 先停掉后台清理循环，避免它在我们清理资源时还在动文件
        task = self._cache_task
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._cache_task = None
        # 停掉排行榜定时推送，以及已经发出但还没结束的推送协程
        schedule_task = self._ranking_schedule_task
        if schedule_task is not None and not schedule_task.done():
            schedule_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await schedule_task
        self._ranking_schedule_task = None
        for push_task in list(self._ranking_active_tasks):
            if not push_task.done():
                push_task.cancel()
        if self._ranking_active_tasks:
            await asyncio.gather(*list(self._ranking_active_tasks), return_exceptions=True)
        self._ranking_active_tasks.clear()
        # initialize() 可能中途失败导致 sub_center 未创建，这里不能无条件访问
        if self.sub_center is not None:
            await self.sub_center.cleanup()
        logger.info("Pid2Pdf插件已销毁")

def _image_obfus(img_data):
    """破坏图片哈希（同步 CPU 操作，调用方需用 asyncio.to_thread 包一层）"""
    from PIL import Image as ImageP
    from io import BytesIO
    import random

    try:
        with BytesIO(img_data) as input_buffer:
            with ImageP.open(input_buffer) as img:
                if img.mode != "RGB":
                    img = img.convert("RGB")

                width, height = img.size
                pixels = img.load()

                points = []
                for _ in range(3):
                    while True:
                        x = random.randint(0, width - 1)
                        y = random.randint(0, height - 1)
                        if (x, y) not in points:
                            points.append((x, y))
                            break

                for x, y in points:
                    r, g, b = pixels[x, y]

                    r_change = random.choice([-1, 1])
                    g_change = random.choice([-1, 1])
                    b_change = random.choice([-1, 1])

                    new_r = max(0, min(255, r + r_change))
                    new_g = max(0, min(255, g + g_change))
                    new_b = max(0, min(255, b + b_change))

                    pixels[x, y] = (new_r, new_g, new_b)

                with BytesIO() as output:
                    img.save(output, format="JPEG", quality=95, subsampling=0)
                    return output.getvalue()

    except Exception as e:
        logger.warning(f"破坏图片哈希时发生错误: {str(e)}")
        return img_data
    