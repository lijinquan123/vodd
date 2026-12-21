# -*- coding: utf-8 -*-
# @Author      : LJQ
# @Time        : 2025/9/16 11:01
# @Version     : Python 3.13.7
import base64
import binascii
import copy
import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from hashlib import md5
from pathlib import Path
from urllib.parse import urlparse

import requests
import urllib3
from requests.adapters import HTTPAdapter
from prettytable import PrettyTable

from vodd.core.algorithms import check_dts, check_video, convert_to_num, format_duration
from vodd.core.constants import MediaName
from vodd.core.exceptions import *
from vodd.core.files import ERROR_DIR, TEMP_DIR
from vodd.core.models import Segment
from vodd.plugins import get_all_plugins
from vodd.plugins.__base_plugin__ import BasePlugin
from vodd.utils.request_adapter import get_request_kwargs

logger = logging.getLogger(__name__)

# 429通用处理: 正常态不限速(视为正常源); 触发429才转入限流态, 不额外暴露参数
RATE_LIMIT_PROBE_INTERVAL = 5.0  # 探测模式: 每5秒尝试下一个切片, 200后才开启倍速
RATE_LIMIT_CLEAN_WINDOW = 60.0  # 倍速模式: 连续60秒无429才升档
RATE_LIMIT_START_MULTIPLIER = 1.0  # 探测成功后的起步倍速(1x = 下载速率与媒体实时时长相等)
NOMINAL_SEGMENT_DURATION = 5.0  # 切片时长缺失时的名义时长(秒)
RATE_LIMIT_MAX_RETRIES = 20  # 单个请求最多经历多少次429
RATE_LIMIT_MAX_COOLDOWN = 300  # 单次冷却时间上限(秒)
RATE_LIMIT_MIN_COOLDOWN = 1  # 无Retry-After时的最小退避(秒)


class Downloader(object):

    def __init__(self, save_path: str, rate: int = 5, **kwargs):
        if ffmpeg_path := shutil.which('ffmpeg'):
            self.ffmpeg_path = ffmpeg_path
        else:
            raise FFmpegNotFoundError('找不到FFmpeg程序,当前程序即刻停止')
        # 必须参数
        self.save_path = Path(save_path)
        if rate <= 0:
            rate = 5
        self.threads_num = math.ceil(rate)
        self.kwargs = kwargs
        self.duration_only = kwargs['duration_only']
        # 可选参数
        self.temp_dir = TEMP_DIR / md5(self.save_path.as_posix().encode('utf-8')).hexdigest()
        if not self.duration_only:
            self.temp_dir.mkdir(parents=True, exist_ok=True)
        self.per_timeout = kwargs['per_timeout']
        self.overall_timeout = kwargs['overall_timeout']
        self.max_download_times = kwargs['max_download_times']
        self.chunk_size = kwargs['chunk_size']
        self.max_segment_size = kwargs['max_segment_size']
        self.chunk_file_size = kwargs['chunk_file_size']
        self.segment_size = kwargs['segment_size']
        # 控制参数
        self.chunked_mode = False
        self.is_stop_all = False
        self.keep = kwargs.get('keep', False)
        self.no_dts_check = kwargs.get('no_dts_check', False)
        self.start_time = time.time()
        self.session = requests.Session()
        # 连接池大小匹配并发线程数(默认 urllib3 pool_maxsize=10, 线程数>10 时归还连接会被丢弃并刷 WARNING)
        # 留一点余量给心跳/刷新线程, 避免再次撞满池; 这样连接可复用, 减少 TCP/TLS 握手
        pool_size = self.threads_num + 5
        adapter = HTTPAdapter(pool_connections=pool_size, pool_maxsize=pool_size)
        self.session.mount('https://', adapter)
        self.session.mount('http://', adapter)
        self.request_kwargs = get_request_kwargs(**kwargs)
        self._loops_stop = threading.Event()  # 下载结束后停止刷新/心跳守护线程, 必须在线程启动前创建
        # 心跳保活(可选): heartbeat-request 有 url 时开启守护线程定时发请求
        self.heartbeat_interval = kwargs.get('heartbeat_interval', 5)
        if (heartbeat_request := kwargs.get('heartbeat_request') or {}).get('url'):
            threading.Thread(target=self._heartbeat_loop, args=(heartbeat_request,), daemon=True).start()
        # 请求头刷新(可选): refresh-request 定时发请求，提取响应值并更新请求头
        self.refresh_request = kwargs.get('refresh_request') or {}
        self.refresh_interval = kwargs.get('refresh_interval', 45)
        self._refresh_lock = threading.Lock()
        if self.refresh_request.get('steps'):
            threading.Thread(target=self._refresh_loop, daemon=True).start()
        self.core = DownloadCore(self)
        self.tasks = []
        self.segments = defaultdict(lambda: defaultdict(list))
        self.inits = defaultdict(lambda: {})
        self.error = {}
        self.plugin: BasePlugin | None = None
        self.concat_paths = defaultdict(lambda: [])
        self.downloaded_size = defaultdict(lambda: [0, 0])
        # 429通用处理: 正常不限速 -> 429后单线程探测 -> 倍速阶梯, 所有线程共享同一把锁
        self._rate_lock = threading.Lock()
        self._serial_gate = threading.Lock()  # 探测模式的单线程串行门
        self._cooldown_until = 0.0
        self._cooldown_started = False
        self._cooldown_reason = '429'  # 本次冷却的触发原因: 429 / 风控拦截(200假内容)
        self._rate_mode = 'normal'  # normal不限速 / probe单线程探测 / limited倍速节拍
        self._multiplier = 0.0  # 当前倍速(limited模式有效)
        self._pending_multiplier = RATE_LIMIT_START_MULTIPLIER  # 探测成功后的起步倍速
        self._probation = False  # 半档试用态: 攀升撞墙先退半档试用, 期满无429锁定
        self._probation_retest = False  # 排空后的半档复测: 再撞429则锁定上一个确认档
        self._draining = False  # 强行排空态: 在上一个确认档硬扛60秒, 消化高速突发挤占的配额窗口
        self._drain_until = 0.0  # 排空截止时间(单调钟)
        self._drain_next = 0.0  # 排空期满后复测的半档倍速
        self._locked = False  # 锁定后不再调整倍速
        self._clean_since = 0.0  # 无429干净窗口计时起点
        self._clock_origin = 0.0  # 播放时钟起点(单调钟)
        self._media_consumed = 0.0  # 已放行请求的媒体秒数(播放时钟)
        self._next_request_at = 0.0  # 探测模式: 下一个请求允许发出的时间戳
        self._probe_leader = 0  # 探测线程id(0=无): 探测模式下唯一发请求的线程
        self._get_cache = {}  # GET清单(m3u8/mpd)响应缓存: 一次性链接不能重复GET
        self._seen = {}  # 切片内容哈希 -> [切片], 重复(默认切片)回溯一起重试
        self._limited = 0  # 全局退避计数(429/内容拦截次数), 冷却时间随之单调递增

        # 固定倍速(可选): 指定后全程按该倍速下载, 撞限流也不升降
        if (fixed := kwargs.get('multiplier') or 0.0) > 0:
            self._rate_mode = 'limited'
            self._multiplier = fixed
            self._pending_multiplier = fixed
            self._locked = True
            self._clock_origin = time.monotonic()

    def _heartbeat_loop(self, req: dict):
        """心跳保活守护线程: 下载结束后停止, 不再与站点产生流量"""
        while not self._loops_stop.wait(self.heartbeat_interval):
            try:
                req.setdefault('method', 'GET')
                self.session.request(**req)
            except Exception as e:
                logger.warning(f'心跳请求异常: {e}')

    @staticmethod
    def _grpc_web_text_decode(text):
        """解码 grpc-web-text 响应: 按帧独立 base64 解码, 跳过 trailers(flag&0x80), 取首个数据帧 payload。

        响应常是"数据帧 + trailers 帧"拼接, 每帧各自带 = padding。绝不能整体 b64decode:
        整串中途的 = / 总长非 4 倍数 / 帧间空白都会让 Python 3.14 的 b64decode 抛 Incorrect padding。
        这里按每个帧的 = 边界切分, 逐帧独立解码, 从机制上规避该问题。
        """
        text = (text or '').strip()
        if not text:
            return ''
        pos = 0
        while pos < len(text):
            eq = text.find('=', pos)
            if eq < 0:
                chunk, pos = text[pos:], len(text)
            else:
                end = eq
                while end < len(text) and text[end] == '=' and end - eq < 2:
                    end += 1
                chunk, pos = text[pos:end], end
            chunk = chunk.strip()
            if not chunk:
                continue
            try:
                raw = base64.b64decode(chunk + '=' * (-len(chunk) % 4))
            except binascii.Error:
                pos += 1  # 该片段不是合法 base64, 跳过一个字符继续找下一帧
                continue
            if len(raw) < 5:
                continue
            flag = raw[0]
            length = int.from_bytes(raw[1:5], 'big')
            if flag & 0x80:  # trailers 帧, 跳过
                continue
            payload = raw[5:5 + length]
            if len(payload) == length:
                return payload.decode('latin1')
        return ''

    @staticmethod
    def _render_refresh_value(value, context):
        if isinstance(value, str):
            for key, item in context.items():
                value = value.replace('{' + key + '}', str(item))
            return value
        if isinstance(value, dict):
            return {k: Downloader._render_refresh_value(v, context) for k, v in value.items()}
        if isinstance(value, list):
            return [Downloader._render_refresh_value(v, context) for v in value]
        return value

    def _refresh_headers(self):
        """执行 refresh-request 的请求链，返回需要更新的请求头。"""
        default_headers = self.refresh_request.get('headers') or {}
        context = {}
        headers_update = {}
        for step in self.refresh_request.get('steps') or []:
            step_cfg = copy.deepcopy(step)
            decode_base64 = step_cfg.pop('decode_base64', False)
            regex = step_cfg.pop('regex', '')
            save_as = step_cfg.pop('save', '')
            header_name = step_cfg.pop('header', '')
            template = step_cfg.pop('template', '')
            headers = dict(default_headers)
            headers.update(step_cfg.pop('headers', {}) or {})
            step_cfg['headers'] = headers
            step_cfg = self._render_refresh_value(step_cfg, context)
            step_cfg.setdefault('method', 'GET')
            request_kwargs = get_request_kwargs(with_url=True, **step_cfg)
            resp = self.session.request(**request_kwargs)
            resp.raise_for_status()
            text = resp.text
            if decode_base64:
                # logger.info(f'刷新请求响应base64: {text}')
                text = self._grpc_web_text_decode(text)
            matched = re.search(regex, text) if regex else None
            if not matched:
                raise ValueError(f'刷新请求响应未匹配到值: {step_cfg.get("url")}')
            value = matched.group(1) if matched.groups() else matched.group(0)
            context['value'] = value
            if save_as:
                context[save_as] = value
            if header_name:
                header_value = template.replace('{value}', value) if template else value
                header_value = self._render_refresh_value(header_value, context)
                headers_update[header_name.lower()] = header_value
        return headers_update

    def _refresh_loop(self):
        """请求头刷新守护线程: 启动立即刷一次(减少初始token与首个周期之间的401), 之后按 refresh_interval 刷新; 下载结束立即停止"""
        while not self._loops_stop.is_set():
            try:
                headers = self._refresh_headers()
            except Exception as e:
                logger.warning(f'刷新请求头异常: {e}')
                headers = None
            if headers:
                with self._refresh_lock:
                    self.request_kwargs['headers'].update(headers)
                logger.info(f'请求头已刷新: {list(headers)}')
            elif headers is not None:
                logger.warning('刷新请求未返回需要更新的请求头')
            # 周期等待: set 时立即唤醒退出; 未 set 则等到下个周期
            if self._loops_stop.wait(self.refresh_interval):
                break

    def _acquire_slot(self, cost: float = 0.0):
        """
        请求准入(所有线程共享同一把锁):
        - 冷却期: 全体等待, 期间保持对终止标志和总超时的响应
        - normal: 不限速, 把源当成正常源对待
        - probe: 每 RATE_LIMIT_PROBE_INTERVAL 秒至多放行一个请求
        - limited: 播放时钟节拍, 整体速率恒等于 倍速x媒体实时时长, 与线程数无关
        """
        while True:
            if self.is_stop_all:
                raise DownloadTaskError('下载已被终止')
            if (duration := time.time() - self.start_time) > self.overall_timeout:
                raise ReachMaxDownloadLimitError(f'timeout: {int(duration)}')
            with self._rate_lock:
                now = time.monotonic()
                remain = self._cooldown_until - now
                if remain <= 0:
                    if self._cooldown_started:
                        self._cooldown_started = False
                        logger.warning(f'{self._cooldown_reason}冷却结束, 恢复请求')
                    if self._rate_mode == 'probe':
                        remain = self._next_request_at - now
                        if remain <= 0:
                            self._next_request_at = now + RATE_LIMIT_PROBE_INTERVAL
                            return
                    elif self._rate_mode == 'limited':
                        budget = (now - self._clock_origin) * self._multiplier
                        if self._media_consumed <= budget:
                            self._media_consumed += cost
                            return
                        remain = (self._media_consumed - budget) / self._multiplier
                    else:
                        return
            time.sleep(min(max(remain, 0.05), 1.0))

    def _claim_probe_leader(self) -> bool:
        """探测模式下竞争探测权: 同一时刻只有一个线程真正发探测请求, 其余全部挂起"""
        with self._rate_lock:
            if self._rate_mode != 'probe':
                return True
            if self._probe_leader == 0:
                self._probe_leader = threading.get_ident()
            return self._probe_leader == threading.get_ident()

    def _wait_probe_result(self):
        """
        非探测线程挂起等待: 直到探测线程拿到真实内容(退出探测模式)或失败/终止,
        期间不发起任何请求, 避免轮询多个切片加剧风控
        """
        while True:
            if self.is_stop_all:
                raise DownloadTaskError('下载已被终止')
            if (duration := time.time() - self.start_time) > self.overall_timeout:
                raise ReachMaxDownloadLimitError(f'timeout: {int(duration)}')
            with self._rate_lock:
                if self._rate_mode != 'probe' or self._probe_leader == 0:
                    return
            time.sleep(0.2)

    def _note_success(self, cost: float = 0.0):
        """
        请求成功: 探测模式确认200后开启倍速;不存在"静音/静态切片被误杀"的风险
        强行排空期满则复测半档; 半档试用期满60秒无429则锁定; 未锁定且非试用/排空时升档
        """
        with self._rate_lock:
            now = time.monotonic()
            if self._rate_mode == 'probe':
                # 只有探测到200才能开启倍速, 保证统计干净
                self._rate_mode = 'limited'
                self._multiplier = self._pending_multiplier
                self._clock_origin = now
                self._media_consumed = cost  # 本次探测成功的请求计入播放时钟
                self._clean_since = now
                tag = ('(已锁定)' if self._locked else '(强行排空)' if self._draining
                else '(半档试用)' if self._probation else '')
                logger.info(f'探测成功(真实内容), 开启倍速模式: {self._multiplier:g}x{tag}')
            if self._rate_mode == 'limited':
                if self._draining:
                    if now >= self._drain_until:
                        # 排空期满: 复测半档
                        self._draining = False
                        self._multiplier = self._drain_next
                        self._probation = True
                        self._probation_retest = True
                        self._clock_origin = now
                        self._media_consumed = 0.0
                        self._clean_since = now
                        logger.info(f'排空期满, 复测半档 {self._multiplier:g}x')
                elif self._probation:
                    if now - self._clean_since >= RATE_LIMIT_CLEAN_WINDOW:
                        # 半档试用期满无429: 锁定当前半档
                        self._probation = False
                        self._probation_retest = False
                        self._locked = True
                        logger.info(f'试用{RATE_LIMIT_CLEAN_WINDOW:.0f}秒无429, 倍速锁定 {self._multiplier:g}x')
                elif not self._locked:
                    if now - self._clean_since >= RATE_LIMIT_CLEAN_WINDOW:
                        # 阶梯升档: 首档直接2x, 之后每次+2(1x→2x→4x→6x→8x)
                        self._multiplier = 2 if self._multiplier < 2 else self._multiplier + 2
                        self._clock_origin = now
                        self._media_consumed = 0.0
                        self._clean_since = now
                        logger.info(f'连续{RATE_LIMIT_CLEAN_WINDOW:.0f}秒无429, 倍速升至 {self._multiplier:g}x')

    def _cool_down(self, resp, limited: int, url: str, junk: bool = False):
        """
        限流自适应处理(429与200假内容共用):
        1. 解析Retry-After(缺失则指数退避)得到冷却时长
        2. 转入单线程探测模式(每5秒尝试下一个切片), 探测到200后按目标倍速开启限速
        """
        try:
            retry_after = float(resp.headers.get('Retry-After', ''))
        except (TypeError, ValueError):
            retry_after = 0.0
        delay = max(
            retry_after,
            min(RATE_LIMIT_MIN_COOLDOWN * 2 ** (limited - 1), RATE_LIMIT_MAX_COOLDOWN),
        )
        delay = min(delay, RATE_LIMIT_MAX_COOLDOWN)
        with self._rate_lock:
            until = time.monotonic() + delay
            if until > self._cooldown_until:
                self._cooldown_until = until
                self._cooldown_started = True
            if self._rate_mode == 'normal':
                # 正常源首次撞429: 成为429源, 探测成功后从1x起步
                self._pending_multiplier = RATE_LIMIT_START_MULTIPLIER
                self._probation = False
                self._probation_retest = False
                self._draining = False
                self._locked = False
                action = (f'转入单线程探测(每{RATE_LIMIT_PROBE_INTERVAL:.0f}s), '
                          f'探测成功后按 {self._pending_multiplier:g}x 起步')
            elif self._rate_mode == 'limited':
                if self._locked:
                    # 锁定期撞墙: 倍速不再调整, 冷却后维持当前档
                    self._pending_multiplier = self._multiplier
                    action = f'倍速维持 {self._multiplier:g}x(已锁定)'
                elif self._draining:
                    # 排空期撞墙属预期(消化高速突发挤占的配额窗口), 只冷却不改倍速
                    self._pending_multiplier = self._multiplier
                    action = f'倍速维持 {self._multiplier:g}x(强行排空中)'
                elif self._probation:
                    if self._probation_retest:
                        # 排空后的复测仍撞墙: 半档确实过快, 锁定上一个确认档
                        self._probation = False
                        self._probation_retest = False
                        self._locked = True
                        self._pending_multiplier = max(self._multiplier - 1, RATE_LIMIT_START_MULTIPLIER)
                        action = f'倍速由 {self._multiplier:g}x 退回 {self._pending_multiplier:g}x 并锁定'
                    else:
                        # 首次试用撞墙: 多为高速突发挤占配额窗口的残留,
                        # 退回上一个确认档强行排空60秒消化完, 再复测半档
                        base = max(self._multiplier - 1, RATE_LIMIT_START_MULTIPLIER)
                        self._probation = False
                        self._pending_multiplier = base
                        self._draining = True
                        self._drain_until = time.monotonic() + RATE_LIMIT_CLEAN_WINDOW
                        self._drain_next = self._multiplier
                        action = (f'倍速由 {self._multiplier:g}x 退回 {base:g}x 强行排空'
                                  f'{RATE_LIMIT_CLEAN_WINDOW:.0f}秒, 之后复测 {self._drain_next:g}x')
                elif self._multiplier > 1:
                    # 攀升撞墙: 先退半档试用
                    self._pending_multiplier = self._multiplier - 1
                    self._probation = True
                    action = (f'倍速由 {self._multiplier:g}x 退回 {self._pending_multiplier:g}x 试用, '
                              f'再撞429则排空后复测')
                else:
                    # 1x起步就撞墙: 维持1x, 不锁定(给偶发429留恢复空间)
                    self._pending_multiplier = self._multiplier
                    action = '倍速维持 1x, 继续观察'
            else:
                # 探测期仍在429: 只延长冷却
                action = '继续单线程探测'
            if self._rate_mode != 'probe':
                # 新一轮探测: 重置探测权, 由最先回到循环的线程接手
                self._probe_leader = 0
            self._rate_mode = 'probe'
            self._cooldown_reason = '风控拦截(200假内容)' if junk else '429'
        logger.warning(f'{"内容拦截(200非媒体)" if junk else "触发限流(429)"}, 冷却 {delay:.0f}s, {action}: {url}')

    def _junk_content(self, resp, stream: bool) -> bool:
        """
        下载前的内容校验: 只做重复内容检测(占位切片), 用密文哈希即可区分。
        首字节 </{ 的文本判定移到解密后由 _check_media 负责:
        加密切片的密文首字节是随机的, 下载前判定会误伤正常分片。
        流式响应只预读首个分块并暂存到resp上, 剩余由调用方继续消费。
        """
        if stream:
            peek = next(resp.iter_content(self.chunk_size), b'')
            resp._vodd_first_chunk = peek
            content = peek
        else:
            content = resp.content
        if md5(content).hexdigest() in self._seen:
            # 默认切片(内容重复): 实时触发限流降速
            self._enter_rate_limit()
            return True
        return False

    def _enter_rate_limit(self, reason: str = '默认切片(内容重复)', url: str = ''):
        """发现异常内容(下载过快/解密后非媒体)后转入单线程探测降速, 之后按倍速阶梯恢复"""
        with self._rate_lock:
            if self._rate_mode == 'normal':
                self._pending_multiplier = RATE_LIMIT_START_MULTIPLIER
                self._probation = False
                self._probation_retest = False
                self._draining = False
                self._locked = False
            self._probe_leader = 0
            self._rate_mode = 'probe'
            self._cooldown_reason = reason
        logger.warning(f'检测到{reason}, 转入单线程探测降速: {url}')

    def requester(self, method: str, url: str, cost: float = 0.0, media: bool = False, **kwargs):
        """
        统一请求入口
        :param cost: 该请求对应的媒体时长(秒), 倍速节拍用; 非媒体请求(清单/key/HEAD)传0
        :param media: 预期响应为二进制媒体(切片/初始化段), 开启内容校验拦截200假响应
        """
        code = None
        attempts = 0
        limited = 0  # 单请求退避计数: 超限则放弃该请求
        while True:
            # GET清单(m3u8/mpd)响应缓存: 一次性链接不能重复GET
            if method.lower() == 'get' and not media and url in self._get_cache:
                return self._get_cache[url]
            # 探测模式下只有一个探测线程真正发请求, 其余线程挂起等待探测结果
            if self._rate_mode == 'probe' and not self._claim_probe_leader():
                self._wait_probe_result()
                continue
            # 探测模式持全局串行门, 保证429源探测期间真正的单线程
            with (self._serial_gate if self._rate_mode == 'probe' else nullcontext()):
                self._acquire_slot(cost)
                code = None
                junk = False
                try:
                    with self._refresh_lock:
                        crk = copy.deepcopy(self.request_kwargs)
                    r_headers = crk.get('headers', {})
                    k_headers = (ck := copy.deepcopy(kwargs)).pop('headers', {})
                    r_headers.update(k_headers)
                    crk.update(ck)
                    resp = self.session.request(method, url, **crk)
                    if resp.ok:
                        if media and self._junk_content(resp, stream=kwargs.get('stream')):
                            # 200但内容非媒体(反爬挑战页等): 与429同类的限流信号, 冷却后重试同一链接
                            junk = True
                            resp.close()
                            code = 429
                        else:
                            if method.lower() == 'get' and not media:
                                self._get_cache[resp.url] = resp
                            self._note_success(cost)
                            return resp
                    else:
                        code = resp.status_code
                except requests.exceptions.SSLError:
                    self.request_kwargs['verify'] = False
                    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
                    logger.warning('检测到存在SSL认证，已自动忽略')
                    time.sleep(0.1)
                except (requests.exceptions.RequestException, Exception) as e:
                    logger.error(f'第{attempts + 1}次请求异常: {e}')
                    time.sleep(0.1)
            if code == 429:
                # 429与内容拦截不计入普通重试次数, 冷却后继续请求同一个链接
                self._limited += 1  # 全局退避计数: 冷却时间单调递增
                limited += 1  # 单请求退避计数: 超限则放弃该请求
                if limited > RATE_LIMIT_MAX_RETRIES:
                    raise HTTPStatusCodeError('200junk' if junk else f'{code}')
                self._cool_down(resp, self._limited, url, junk=junk)
                continue
            attempts += 1
            if attempts >= self.max_download_times:
                raise HTTPStatusCodeError(f'{code}')

    @property
    def is_all_confirmed(self) -> bool:
        """
        是否所有的下载任务都已经确认
        :return:
        """
        for task in self.tasks:
            if task.confirmed is False:
                return False
        return True

    @staticmethod
    def remove(file: Path):
        try:
            if file.exists():
                file.unlink()
        except Exception as e:
            logger.error(f'文件删除错误: {file.name}, {e}')

    def concurrent(self):
        """
        并发下载任务
        :return:
        """
        with ThreadPoolExecutor(max_workers=self.threads_num) as executor:
            list(executor.map(self.download, self.tasks))

    def download_inits(self):
        for mt, keys in self.inits.items():
            for key, segment in keys.items():
                try:
                    if self.is_stop_all:
                        return
                    self.smart_save(segment.init_url, segment.headers, segment.init_path)
                except DownloadException as e:
                    self.is_stop_all = True
                    if not self.error:
                        self.error = e.__dict__
                except Exception as e:
                    self.is_stop_all = True
                    logger.error(f'下载元数据异常: {mt}.{key[0]}, {e}')

    def download(self, task: Segment):
        try:
            if self.is_stop_all:
                return
            if (duration := time.time() - self.start_time) > self.overall_timeout:
                logger.warning(f'下载已超时：{int(duration)}, 终止程序运行')
                raise ReachMaxDownloadLimitError(f'timeout: {int(duration)}')
            self.smart_save(
                task.url, task.headers, task.filepath,
                cost=task.duration or NOMINAL_SEGMENT_DURATION,
            )
            task.confirmed = True
            try:
                # 解密前: 用密文校验重复(与 _junk_content 口径一致); 命中时当前切片可能已被重下并解密
                if not self._check_duplicate(task):
                    self._decrypt(task)
                # 解密后: 用明文校验首字节
                self._check_media(task)
            except Exception:
                task.confirmed = False
                raise
        except DownloadException as e:
            self.is_stop_all = True
            if not self.error:
                self.error = e.__dict__
        except Exception as e:
            self.is_stop_all = True
            logger.error(f'下载任务异常: {e}')

    def _check_media(self, task: Segment):
        """解密后校验明文首字节, 拦截文本假内容(反爬页/错误页); 重下后复检, 直到拿到真实内容或重试耗尽"""
        for attempt in range(RATE_LIMIT_MAX_RETRIES + 1):
            with task.filepath.open('rb') as f:
                head = f.read(1)
            if head and head not in (b'<', b'{'):
                return
            if attempt == RATE_LIMIT_MAX_RETRIES:
                raise DownloadTaskError(f'解密后仍为非媒体内容, 重下{RATE_LIMIT_MAX_RETRIES}次: {task.url}')
            self._enter_rate_limit('解密后非媒体内容', task.url)
            self._redownload(task)

    def _decrypt(self, task: Segment):
        try:
            self.plugin.decrypt(task).rename(task.filepath)
        except Exception as e:
            raise MediaDecrypterError(f'{task.url}: {e}')

    def _check_duplicate(self, task: Segment):
        """解密前用密文哈希检测占位切片; 命中则限流并重下当前切片。
        只重下当前 task: 跨线程重下 group 里别人的切片会让其文件与 confirmed 状态脱节,
        concat 时 opens 已删除的文件(video_00000_0000000001.ts)。返回当前切片是否已重下并解密。"""
        digest = md5(task.filepath.read_bytes()).hexdigest()
        group = self._seen.setdefault(digest, [])
        group.append(task)
        if len(group) <= 1:
            return False
        self._enter_rate_limit()
        new_digest = self._redownload(task)
        if new_digest != digest:
            group.remove(task)
            self._seen.setdefault(new_digest, []).append(task)
        return True

    def _redownload(self, seg: Segment) -> str:
        """回溯重试切片: 重新下载并解密, 不再递归检测; 返回解密前的密文哈希"""
        seg.confirmed = False
        self.smart_save(
            seg.url, seg.headers, seg.filepath,
            cost=seg.duration or NOMINAL_SEGMENT_DURATION,
        )
        cipher_digest = md5(seg.filepath.read_bytes()).hexdigest()
        self._decrypt(seg)
        seg.confirmed = True
        return cipher_digest

    def smart_save(self, url: str, headers: dict, path: Path, cost: float = 0.0):
        rk = {}
        if headers:
            rk['headers'] = headers
        self.downloaded_size.pop(path.name, None)
        try:
            if self.chunked_mode:
                st_time = time.time()
                with self.requester('get', url, cost=cost, media=True, stream=True, **rk) as resp, open(path,
                                                                                                        'wb') as f:
                    self.downloaded_size[path.name][1] = int(resp.headers.get('Content-Length', 0))
                    if (first := getattr(resp, '_vodd_first_chunk', b'')):
                        # 内容校验时预读的首块, 先落盘再继续流式读取
                        f.write(first)
                        self.downloaded_size[path.name][0] += len(first)
                    for chunk in resp.iter_content(self.chunk_size):
                        f.write(chunk)
                        self.downloaded_size[path.name][0] += len(chunk)
                        if (
                                (duration := time.time() - self.start_time) > self.overall_timeout
                                or (duration := time.time() - st_time) > self.per_timeout
                        ):
                            logger.warning(f'下载已超时：{int(duration)}, 终止程序运行')
                            raise ReachMaxDownloadLimitError(f'timeout: {int(duration)}')
            else:
                resp = self.requester('get', url, cost=cost, media=True, **rk)
                path.write_bytes(resp.content)
                self.downloaded_size[path.name] = [len(resp.content), len(resp.content)]
        except BaseException:
            # 限流重试耗尽或中断时, 残留的半截切片必须删除, 之后整片重新下载
            self.downloaded_size.pop(path.name, None)
            self.remove(path)
            raise

    def wipe(self, force: bool = False):
        """删除缓存文件夹; -k保留模式下载结束后不删除(下载开始前的清理不受影响)"""
        if self.keep and not force:
            logger.info(f'保留缓存文件夹: {self.temp_dir}')
            return
        if not self.duration_only:
            logger.info(f'删除缓存文件夹: {self.temp_dir}')
            shutil.rmtree(self.temp_dir, ignore_errors=True)

    def watchdog(self):
        while True:
            # 下载线程结束后 _loops_stop 会被 set: 立即停掉进度打印, concat/merge/校验期间不再刷屏
            if self._loops_stop.is_set() or self.is_stop_all or self.is_all_confirmed:
                sys.stdout.write("\n")
                break
            try:
                downloadeds = 0
                totals = 0
                for d, t in self.downloaded_size.values():
                    downloadeds += d
                    totals += t
                cost = max(time.time() - self.start_time, 0.05)
                download_num = max(len(self.downloaded_size), 1)
                max_num = max(len(self.tasks), len(self.downloaded_size))
                predicted_cost = int(totals / (downloadeds or 1) * cost * max_num / download_num)
                # 耗时使用00:00, 文件大小使用MB, 速度使用MB/s
                sys.stdout.write(
                    f"\r{time.strftime('%Y-%m-%d %H:%M:%S')} "
                    f"耗时: {format_duration(cost)}, 预估总耗时: {format_duration(predicted_cost)}, 速度: {downloadeds / 1024 / 1024 / cost:.2f}MB/s, "
                    f"{downloadeds / (totals or 1) * 100:6.2f}%({round(downloadeds / 1024 / 1024, 1)}MB/{round(totals / 1024 / 1024, 1)}MB), "
                    f"{download_num / max_num * 100:6.2f}%({download_num}/{max_num})"
                )
                sys.stdout.flush()
            except Exception as e:
                logger.exception(e)
            # 用 wait 替代 sleep: set 时立即唤醒退出(不必再等满 1 秒), 周期与原来一致
            if self._loops_stop.wait(1):
                sys.stdout.write("\n")
                break

    def start(self):
        """
        开启下载程序

        下载前删除已存在的临时文件夹
        所有任务下载成功后则合并临时文件夹到指定路径
        删除临时文件夹(-k保留模式除外)
        :return:
        """
        self.wipe(force=True)
        try:
            self.plugin = self.core.get_suitable_plugin()
            logger.info(f'使用插件：{self.plugin.__class__.__name__}')
            formats = self.core.select()
            segments = self.plugin.get_segments(formats)
            if self.segment_size:
                segments = segments[:self.segment_size]
            if self.duration_only:
                return {
                    'error': self.error,
                    'duration': round(sum(segment.duration or 0 for segment in segments), 2)
                }
            self.temp_dir.mkdir(parents=True, exist_ok=True)
            self.tasks = segments
            self.core.add_segments_path()
            logger.info(f'总任务数：{len(self.tasks)}')
            self.core.classify()
            self.core.check_video(self.core.pre_download(self.tasks[0]))
            self.download_inits()
            threading.Thread(target=self.watchdog, daemon=True).start()
            self.concurrent()
            time.sleep(1)
            logger.info(f'下载线程已全部结束: {self.save_path.name}')
            # 下载线程已全部结束, concat/merge/校验都是本地操作, 立刻停掉刷新/心跳
            self._loops_stop.set()
            if self.is_all_confirmed:
                self.core.concat()
                self.core.merge()
            else:
                raise DownloadTaskError('未全部下载完成')
            if self.save_path.exists():
                self.core.check_video(self.save_path, full=True)
                if not self.no_dts_check:
                    check_dts(self.save_path)
                if (expected := sum(
                        seg.duration or 0 for seg in self.tasks if seg.type == MediaName.video
                )) > 0:
                    # 终检兜底: 实际时长远小于清单时长 => 文件损坏, 拒绝静默产出
                    self.core.check_duration(self.save_path, expected)
        except DownloadException as e:
            logger.error(f'下载异常: {e}')
            if not self.error:
                self.error = e.__dict__
        except Exception as e:
            logger.exception(f'下载异常, 终止程序运行: {e}')
            if not self.error:
                self.error = {'message': 'Exception', 'reason': str(e)}
        # 下载线程已全部结束(正常或异常), 停止刷新/心跳, 后续 concat/merge/校验不再与站点交互
        self._loops_stop.set()
        self.wipe()
        if self.error and self.save_path.exists():
            error_file = ERROR_DIR / self.save_path.name
            logger.error(f'将文件移动到错误文件夹: {error_file.as_posix()}')
            shutil.move(self.save_path.as_posix(), error_file.as_posix())
        return {
            'error': self.error,
            'save_path': self.save_path.as_posix(),
            'size': self.save_path.stat().st_size if self.save_path.exists() else 0,
        }


class DownloadCore(object):

    def __init__(self, downloader: Downloader):
        self.downloader = downloader

    def get_suitable_plugin(self) -> BasePlugin:
        if not (name := self.downloader.kwargs.get('plugin', '').lower()):
            try:
                resp = self.downloader.requester('head', self.downloader.kwargs['url'])
            except HTTPStatusCodeError:
                resp = self.downloader.requester('get', self.downloader.kwargs['url'])
            suffix = Path(urlparse(resp.url).path).suffix.lower()
            if (
                    "mpegurl" in (ctype := resp.headers.get("Content-Type", "").lower())
                    or "m3u8" in ctype
                    or ".m3u8" == suffix
            ):
                name = "hls"
            elif (
                    "dash+xml" in ctype
                    or "mpd" in ctype
                    or ".mpd" == suffix
            ):
                name = "dash"
            elif (
                    ctype.startswith(("video/", "audio/", "application/"))
                    or "octet-stream" in ctype
                    or suffix in (".mp4", ".webm", ".ts", ".mkv", ".flv", ".mov",
                                  ".mp3", ".aac", ".flac", ".ogg", ".wav", ".m4a")
            ):
                # 对于视频、音频类型、二进制流，以及常见媒体后缀，默认认为可直接下载
                name = "stream"
            else:
                raise NotFoundError(f'没有找到合适的插件: {ctype}')
        if name not in (plugins := get_all_plugins()):
            raise UnsupportedError(f'没有找到插件: {name}')
        return plugins[name](downloader=self.downloader)

    def check_video(self, filepath: Path, full: bool = False):
        command = f'ffprobe -v error -select_streams v:0 -show_entries "stream=index,codec_type,width,height,codec_name,r_frame_rate,bit_rate,duration:format=bit_rate" -of json "{filepath.as_posix()}"'
        try:
            meta = json.loads(os.popen(command).read().strip())
            if not (streams := meta['streams']):
                streams = meta['programs'][0]['streams']
            stream_info = streams[0]
        except KeyError, Exception:
            raise CheckVideoError(f'无法探测媒体信息，视频内容错误')
        logger.info(f'探测到视频格式: {json.dumps(meta, ensure_ascii=False)}')
        # 通过探测结果再次筛选视频
        video = {
            "v_height": stream_info['height'] or 0,
        }
        if full:
            video['v_framerate'] = convert_to_num(stream_info['r_frame_rate']) or 0
            video['v_bandwidth'] = convert_to_num(meta['format']['bit_rate'])
        check_video(**video, **self.downloader.kwargs)

    def check_duration(self, filepath: Path, expected: float):
        """终检兜底: 合并后实际时长与清单时长比对, 拦截静默损坏的文件"""
        command = f'ffprobe -v error -show_entries format=duration -of json "{filepath.as_posix()}"'
        try:
            meta = json.loads(os.popen(command).read().strip())
            actual = float(meta['format']['duration'])
        except (KeyError, ValueError):
            logger.warning('终检无法探测时长, 跳过时长校验')
            return
        if actual < expected * 0.9:
            raise CheckVideoError(f'时长校验失败: 实际{actual:.0f}s 远小于清单{expected:.0f}s, 文件疑似损坏')
        logger.info(f'时长校验通过: 实际{actual:.0f}s / 清单{expected:.0f}s')

    def pre_download(self, segment: Segment) -> Path:
        if segment.init_url:
            url = segment.init_url
            filepath = segment.init_path
        else:
            url = segment.url
            filepath = segment.filepath
        cost = 0.0 if segment.init_url else (segment.duration or NOMINAL_SEGMENT_DURATION)
        self.downloader.smart_save(url, segment.headers, filepath, cost=cost)
        if not segment.init_url:
            self.downloader.plugin.decrypt(segment).rename(segment.filepath)
        try:
            resp = self.downloader.requester('head', segment.url)
        except HTTPStatusCodeError:
            resp = self.downloader.requester('get', segment.url)
        if (
                resp.headers.get('Accept-Ranges', '').lower() == 'bytes'
                and 'Content-Length' in resp.headers
                and int(resp.headers['Content-Length']) > self.downloader.max_segment_size
        ):
            self.downloader.chunked_mode = True
        return filepath

    def classify(self):
        self.downloader.tasks.sort(key=lambda x: (MediaName.index(x.type), x.group_no, x.index))
        for segment in self.downloader.tasks:
            self.downloader.segments[segment.type][segment.group_no].append(segment)
            if not segment.init_url:
                continue
            key = segment.group_no, Path(urlparse(segment.init_url).path).name
            self.downloader.inits[segment.type][key] = segment

        nums = defaultdict(lambda: 0)
        for mt, keys in self.downloader.inits.items():
            for (group_no, *_), segment in keys.items():
                nums[mt, group_no] += 1
        for key, v in nums.items():
            if v > 1:
                raise UnsupportedError(f'轨道不支持多个初始化文件, {key}: {v}')

    def add_segments_path(self):
        for segment in self.downloader.tasks:
            suffix = Path(urlparse(segment.url).path).suffix
            segment.filepath = self.downloader.temp_dir / f'{segment.type}_{segment.group_no:05}_{segment.index:010}{suffix}'
            if segment.init_url:
                name = Path(urlparse(segment.init_url).path).name
                segment.init_path = self.downloader.temp_dir / f'{segment.type}_{segment.group_no:05}_{name}'

    def concat(self):
        """拼接同一轨道的切片"""
        for mt, groups in self.downloader.segments.items():
            for group_no, segments in groups.items():
                gpath = self.downloader.temp_dir / f'group_{mt}_{(fs := segments[0]).group_no}{Path(fs.filepath).suffix}'
                self.downloader.remove(gpath)
                self.downloader.concat_paths[mt].append(gpath)
                if fs.init_path:
                    fs.init_path.rename(gpath)
                with open(gpath, 'ab') as fa:
                    for segment in segments:
                        with open(segment.filepath, 'rb') as fr:
                            while chunk := fr.read(self.downloader.chunk_size):
                                fa.write(chunk)
                        # -k保留模式不删除切片, 供事后检查
                        if not self.downloader.keep:
                            self.downloader.remove(segment.filepath)

    def merge(self):
        """合并切片"""
        self.downloader.remove(self.downloader.save_path)
        video_path = self.downloader.concat_paths[MediaName.video][0]
        if MediaName.audio in self.downloader.concat_paths:
            merged_path = self.downloader.temp_dir / f'merged_{video_path.name}'
            command = f'{self.downloader.ffmpeg_path} -nostats -y'
            _is = f' -i "{video_path.as_posix()}"'
            _maps = ' -c copy -map 0:v? -map 0:a?'
            for i, audio in enumerate(self.downloader.concat_paths.get(MediaName.audio, []), start=1):
                _is += f' -i "{audio.as_posix()}"'
                _maps += f' -map {i}:a'
            command += _is
            command += _maps
            # 需要添加字幕的话，要合并成MKV
            command += f' -f mpegts "{merged_path.as_posix()}"'
            result = subprocess.run(
                command,
                shell=True,  # 允许使用字符串形式的命令
                capture_output=True,  # 捕获 stdout 和 stderr
                text=True  # 输出自动解码为字符串
            )
            if result.returncode != 0:
                raise MediaMergeError(f'{result.returncode}, {result.stderr}')
        else:
            merged_path = video_path
        shutil.move(merged_path.as_posix(), self.downloader.save_path.as_posix())

    def select(self):
        available_formats = self.downloader.plugin.get_formats()
        table = PrettyTable()
        table.field_names = ["序号", "分辨率/语言", "码率/描述", "帧率/采样率", "编码", "MIME类型"]
        for mt, fs in available_formats.items():
            for f in fs:
                if mt == MediaName.video:
                    row = [f.index, f.resolution, f.bandwidth, f.framerate, f.codecs, f.mime_type]
                else:
                    row = [f.index, f.language, f.label, f.audio_sampling_rate, f.codecs, f.mime_type]
                table.add_row(row)
        logger.info(f'可选择的格式有：\n{table}')

        formats = self.downloader.plugin.select_formats(available_formats)
        shows = {}
        for mt, fs in formats.items():
            shows[mt] = ','.join([str(f.index) for f in fs])
        logger.info(f'已选择格式：{'; '.join([f'{mt}:{shows[mt]}' for mt in shows])}')
        return formats
