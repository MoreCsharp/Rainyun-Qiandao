"""雨云 CAP 人机验证（cap-widget）自动通过。

设计依据（实测结论）：
1. cap-widget 的点击入口只有 shadow DOM 里 ``.captcha-trigger`` 的 click 事件。
2. CDP ``Input.dispatchMouseEvent`` 发出的指针事件 isTrusted=true，等价真人点击。
3. token 从 ``cap-widget`` 元素属性 ``.token`` 或冒泡到 document 的 ``solve`` 事件取，
   shadow DOM 里的 ``input[name=cap-token]`` 不可靠。
4. Cap 服务端的 instrumentation 探针会硬拦 iframe contentWindow 代理与
   chrome.runtime 伪造（stealth_patches），因此本流程不能叠加 stealth.min.js。
"""

from __future__ import annotations

import logging
import math
import random
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from selenium.common.exceptions import WebDriverException

logger = logging.getLogger(__name__)

_WIDGET_CSS = "cap-widget"

# 一次性挂上 token / 错误事件钩子，capture 阶段监听保证先于业务代码
_HOOK_JS = """
if (!window.__rainyunCapHook) {
  window.__rainyunCapHook = {tokens: [], errors: []};
  document.addEventListener('solve', function (e) {
    try {
      var d = e.detail || {};
      if (d.token) window.__rainyunCapHook.tokens.push(String(d.token));
    } catch (x) {}
  }, true);
  document.addEventListener('error', function (e) {
    try {
      var d = e.detail || {};
      if (d && d.isCap) window.__rainyunCapHook.errors.push([d.code || '', d.message || '']);
    } catch (x) {}
  }, true);
}
"""

# 读取 widget 当前状态：是否出现、是否可见、label 文案、trigger 中心点、已得 token
# 注意：WebDriver 把脚本包进函数体执行，必须显式 return 才能拿到值
_STATE_JS = """
return (function () {
  var hook = window.__rainyunCapHook || {tokens: [], errors: []};
  var tokens = (hook.tokens || []).slice(-1);
  var errors = (hook.errors || []).slice(-1);
  var list = document.querySelectorAll('cap-widget');
  if (!list.length) return {present: false, tokens: tokens, errors: errors};
  var host = null;
  for (var i = 0; i < list.length; i++) {
    var r0 = list[i].getBoundingClientRect();
    if (r0.width > 0 && r0.height > 0) { host = list[i]; break; }
  }
  if (!host) {
    var any = list[0];
    return {
      present: true, visible: false,
      token: (any && any.token) || (tokens[0] || null),
      errors: errors, tokens: tokens
    };
  }
  var sr = host.shadowRoot;
  var trigger = sr && sr.querySelector('.captcha-trigger');
  var label = sr && (sr.querySelector('.label.active') || sr.querySelector('.label'));
  var captcha = sr && sr.querySelector('.captcha');
  var rect = trigger ? trigger.getBoundingClientRect() : null;
  // widget 可能在视口外（长页面/弹窗动画中），先滚进视野再取坐标
  if (rect && (rect.top < 0 || rect.bottom > window.innerHeight ||
               rect.left < 0 || rect.right > window.innerWidth)) {
    try { host.scrollIntoView({block: 'center', inline: 'center'}); } catch (x) {}
    rect = trigger.getBoundingClientRect();
  }
  var cx = rect ? rect.x + rect.width / 2 : null;
  var cy = rect ? rect.y + rect.height / 2 : null;
  // 该点是否真的能点到 widget（弹窗遮罩/其他浮层会抢走这次点击）
  var onTop = null;
  if (cx !== null) {
    var hit = document.elementFromPoint(cx, cy);
    onTop = !!hit && (hit === host || host.contains(hit));
  }
  return {
    present: true,
    visible: true,
    token: host.token || (tokens[0] || null),
    tokens: tokens,
    errors: errors,
    disabled: trigger ? trigger.hasAttribute('disabled') : null,
    state: captcha ? captcha.getAttribute('data-state') : null,
    label: label ? label.textContent : null,
    onTop: onTop,
    trigger: rect ? {x: cx, y: cy, w: rect.width, h: rect.height} : null
  };
})()
"""

# 只读性能条目：cap 服务端请求是否成功，用于失败后定位是网络还是校验被拒
_NET_JS = """
return (function () {
  var out = [];
  try {
    var list = performance.getEntriesByType('resource') || [];
    for (var i = 0; i < list.length; i++) {
      var e = list[i];
      if (!e || !e.name || e.name.indexOf('cap') === -1) continue;
      out.push({
        url: e.name.slice(0, 160),
        status: (typeof e.responseStatus === 'number' ? e.responseStatus : null),
        transfer: e.transferSize || 0,
        ms: Math.round(e.duration || 0)
      });
    }
  } catch (x) {}
  return out.slice(-8);
})()
"""

# 复刻 cap instrumentation 的环境探针（只读采集，用于定位 instr_blocked 的具体命中项）
_INSTR_DIAG_JS = """
return (function () {
  var out = {};
  try { out.webdriver = navigator.webdriver; } catch (e) {}
  try {
    var d1 = Object.getOwnPropertyDescriptor(navigator, 'webdriver');
    var d2 = Object.getOwnPropertyDescriptor(Navigator.prototype, 'webdriver');
    out.wdOwn = !!d1;
    out.wdProto = d2 ? {get: !!d2.get, value: String(d2.value)} : null;
  } catch (e) { out.wdErr = String(e); }
  try { out.hasFocus = document.hasFocus(); } catch (e) {}
  out.outer = [window.outerWidth, window.outerHeight];
  out.inner = [window.innerWidth, window.innerHeight];
  out.ua = navigator.userAgent || '';
  out.appVersion = navigator.appVersion || '';
  out.productSub = navigator.productSub || '';
  var names = function (o) {
    try { return Object.getOwnPropertyNames(o); } catch (e) { return []; }
  };
  out.navProps = names(navigator);
  out.docProps = names(document);
  out.winProps = names(window);
  try { out.htmlAttrs = document.documentElement.getAttributeNames(); } catch (e) {}
  try { out.evalStr = Function.prototype.toString.call(eval); } catch (e) {}
  try {
    out.extStr = window.external && typeof window.external.toString === 'function'
      ? window.external.toString() : '';
  } catch (e) {}
  try {
    var c = document.createElement('canvas');
    var gl = c.getContext('webgl');
    if (gl) {
      out.glVendor = gl.getParameter(gl.VENDOR);
      out.glRenderer = gl.getParameter(gl.RENDERER);
      var ext = gl.getExtension('WEBGL_debug_renderer_info');
      if (ext) {
        out.glUnmaskedVendor = gl.getParameter(ext.UNMASKED_VENDOR_WEBGL);
        out.glUnmaskedRenderer = gl.getParameter(ext.UNMASKED_RENDERER_WEBGL);
      }
    }
  } catch (e) {}
  try { out.hasProcess = typeof window.process !== 'undefined'; } catch (e) {}
  try { out.hasExposedFn = typeof window.exposedFn !== 'undefined'; } catch (e) {}
  return out;
})()
"""

_CAP_HASH_SEED = 650084058
_CAP_WINDOW_PREFIX_TARGETS = (3694401681, 3574923183, 544610991)
_CAP_WINDOW_PROP_TARGETS = (
    4088338935, 2792098707, 559508947, 724283566, 3903690135, 846926389, 264251633,
    276474424, 2876608267, 148199847, 1648508352, 1884159488, 3108759700, 1147639340,
    930282017, 45348809, 3421297565, 3048084475, 1532854471, 3742327992, 728717689,
    1997707723, 2790071556, 409949189, 1903658757, 4262054101, 4081171855, 2307832494,
    4292002636, 3762004457, 2319281754, 393456509, 2374763160, 1919831251, 2960756027,
    2214812264, 413917498, 3347211638, 187736210, 3754700909, 4249093096, 1769263906,
    3798650461, 4147633066, 4240585324,
)
_CAP_WIN_SUFFIX_TARGETS = (3805553083, 1256124123, 2339688778)
_CAP_NAV_TARGETS = (
    2557437794, 2443663390, 3972573235, 3968850142, 2381321729, 2535503856, 2527715545,
    1675761673, 1444132385, 728500616, 2691250626, 109954027, 458967841, 3323093615,
    292223704, 1224495402, 3612176318,
)
_CAP_DOC_TARGETS = (
    960410062, 3333203390, 2470484495, 1610401551, 3431757588, 255439258, 1902372930,
    2935795665, 1753226443, 3390923747, 3845675677, 19645503,
)
_CAP_UA_TOKEN_TARGETS = (2853371915, 4131038448, 553226991, 2855564173)
_CAP_HTML_ATTR_TARGETS = (3737696046, 2557437794, 2129243108)
_CAP_WINDOW_SELF_TARGETS = (
    2350102091, 270304391, 4121198118, 1810973461, 3510919781, 2448940564, 2402622594,
)
_CAP_GL_VENDOR_TARGET = 3371407668
_CAP_GL_RENDERER_TARGET = 1836447417
_CAP_EVAL_NATIVE_TARGET = 50230856
_CAP_PRODUCT_SUB_TARGET = 2182728655


def _cap_name_hash(name: str, seed: int = _CAP_HASH_SEED) -> int:
    value = seed & 0xFFFFFFFF
    for ch in name:
        value ^= ord(ch)
        value = (
            value
            + (value << 1)
            + (value << 4)
            + (value << 7)
            + (value << 8)
            + (value << 24)
        ) & 0xFFFFFFFF
    return value


@dataclass
class CapSolveResult:
    """一次 cap-widget 求解的结果。"""

    attempted: bool
    token: str | None = None
    reason: str = ""
    inconclusive: bool = False

    @property
    def solved(self) -> bool:
        return bool(self.token)


class CapWidgetSolver:
    """在奖励页内自动点击并通过 cap-widget 人机验证。"""

    # 单次按下/抬起之间的停留，避免 0ms 瞬发被行为分析标记
    _PRESS_DELAY = (0.06, 0.13)
    # 指针轨迹步数与单步间隔：步数太少（<30）时按压前 1s 内移动点不够，
    # cap 行为分析会把「少步数缓动直线」判为 CDP 合成
    _MOVE_STEPS = (30, 50)
    _MOVE_DELAY = (0.012, 0.035)
    # 移动结束到按下之间的停顿
    _PRE_PRESS_DELAY = (0.18, 0.42)
    # 点击后等待出 token 的时间
    _TOKEN_WAIT_SECONDS = 12
    _MAX_ATTEMPTS = 3
    # 判定 widget 出现的最长等待
    _APPEAR_WAIT_SECONDS = 8
    # 组件挂载但不可见持续多久后判定为「弹窗已关闭」，按不确定处理
    _INVISIBLE_GRACE_SECONDS = 2.0

    def __init__(self, ctx: "RuntimeContext") -> None:
        self.ctx = ctx
        label = self.ctx.config.display_name or self.ctx.config.rainyun_user
        self.user_label = label or "当前账号"

    # ------------------------------------------------------------------ public

    def solve_if_present(self, timeout: int | None = None) -> CapSolveResult:
        """若页面出现 cap-widget 则自动通过；未出现返回 attempted=False。"""

        if not getattr(self.ctx.config, "cap_solver_enabled", True):
            if self._widget_present():
                return CapSolveResult(
                    attempted=True,
                    reason="cap_solver_enabled 已关闭，无法自动通过人机验证",
                )
            return CapSolveResult(attempted=False)

        state = self._wait_widget(deadline_seconds=timeout or self._APPEAR_WAIT_SECONDS)
        if not state or not state.get("present"):
            # 组件可能只是被预挂载但尚未显示（弹窗未打开），此时不算触发验证
            return CapSolveResult(attempted=False)

        token = self._token_of(state)
        if not state.get("visible"):
            if token:
                return CapSolveResult(attempted=True, token=token)
            return CapSolveResult(attempted=False)

        logger.info("用户 %s 检测到雨云 CAP 人机验证组件 (cap-widget)，开始自动验证", self.user_label)
        self._install_hook()

        # 页面加载即预解时可能已经拿到 token，直接复用
        if token:
            logger.info("用户 %s 命中 CAP 预解缓存，无需点击", self.user_label)
            return CapSolveResult(attempted=True, token=token)

        last_error = ""
        attempts = 0
        fallback_used = False
        invisible_since: float | None = None
        hard_deadline = time.time() + self._TOKEN_WAIT_SECONDS * self._MAX_ATTEMPTS
        while time.time() < hard_deadline:
            state = self._read_state() or {}
            token = self._token_of(state)
            if token:
                logger.info("用户 %s CAP 验证已通过（第 %s 次尝试前取到 token）", self.user_label, attempts + 1)
                return CapSolveResult(attempted=True, token=token)

            if not state or not state.get("present"):
                return self._fail(
                    state or {},
                    "cap-widget 已消失（未取到 token，可能已通过或弹窗被关闭）",
                    inconclusive=True,
                )

            if not state.get("visible") or not state.get("trigger"):
                # 组件还在但不可见：多半是验证弹窗正在关闭或已完成，短时间仍不可见按不确定处理
                if not state.get("visible"):
                    if invisible_since is None:
                        invisible_since = time.time()
                    elif time.time() - invisible_since > self._INVISIBLE_GRACE_SECONDS:
                        return self._fail(
                            state,
                            "cap-widget 已挂载但持续不可见（可能验证弹窗已关闭）",
                            inconclusive=True,
                        )
                else:
                    invisible_since = None
                time.sleep(0.4)
                continue
            invisible_since = None

            if state.get("disabled"):
                logger.debug("cap-widget 尚处于 disabled，等待可点击")
                time.sleep(0.4)
                continue

            if state.get("state") != "verifying":
                if state.get("onTop") is False and attempts < self._MAX_ATTEMPTS:
                    # 弹窗遮罩或浮层压在 widget 上，点击可能落到别的元素，先等布局稳定
                    logger.debug("cap-widget 被其他元素遮挡，等待重新布局（第 %s 次）", attempts + 1)
                    time.sleep(0.6)
                    continue
                self._click_trigger(state)
                attempts += 1

            token, state = self._await_outcome(self._TOKEN_WAIT_SECONDS)
            if token:
                logger.info("用户 %s CAP 人机验证已自动通过，耗时第 %s 次尝试", self.user_label, attempts)
                return CapSolveResult(attempted=True, token=token)

            if not state.get("present"):
                return self._fail(
                    state,
                    "cap-widget 已消失（未取到 token，可能已通过或弹窗被关闭）",
                    inconclusive=True,
                )

            if not state.get("visible"):
                return self._fail(
                    state,
                    "cap-widget 已挂载但不可见（可能验证弹窗已关闭）",
                    inconclusive=True,
                )

            if state.get("state") == "verifying":
                # 组件仍在计算 challenge，继续等下一轮，不再重复点击
                continue

            # 点击后组件没进入验证态（data-state 为空），直接调用原生 solve() 兜底
            if not state.get("state") and not fallback_used and state.get("visible"):
                fallback_used = True
                logger.debug("用户 %s 点击后组件未进入验证态，调用 widget.solve() 兜底", self.user_label)
                if self._invoke_solve():
                    token, state = self._await_outcome(self._TOKEN_WAIT_SECONDS)
                    if token:
                        logger.info("用户 %s CAP 人机验证已通过（solve() 兜底）", self.user_label)
                        return CapSolveResult(attempted=True, token=token)
                    if not state.get("present"):
                        return self._fail(
                            state,
                            "cap-widget 已消失（未取到 token，可能已通过或弹窗被关闭）",
                            inconclusive=True,
                        )

            errors = state.get("errors") or []
            if errors:
                last_error = " ".join(part for part in errors[-1] if part).strip()
            label = state.get("label") or ""
            logger.warning(
                "用户 %s 第 %s 次 CAP 自动验证未通过: label=%s, state=%s, error=%s",
                self.user_label,
                attempts,
                label,
                state.get("state"),
                last_error or "-",
            )
            if "instr_" in last_error or "automated" in last_error:
                logger.error(
                    "用户 %s CAP instrumentation 判定为自动化环境（%s），通常是 stealth 注入或非真实渲染环境导致",
                    self.user_label,
                    last_error,
                )
                break
            # 失败后 widget 会回到可重试状态，稍等再点
            time.sleep(random.uniform(0.8, 1.6))

            # 重新加载页面内 widget 引用，避免旧节点失效
            self.ctx.driver.execute_script(_HOOK_JS)

        return self._fail(
            self._read_state() or {},
            "CAP 人机验证未在限定次数内通过",
        )

    def cleanup(self) -> None:
        """清理注入的临时状态，避免污染后续页面。"""

        try:
            self.ctx.driver.execute_script("delete window.__rainyunCapHook;")
        except WebDriverException:
            pass

    # ----------------------------------------------------------------- private

    def _widget_present(self) -> bool:
        try:
            elements = self.ctx.driver.find_elements("css selector", _WIDGET_CSS)
        except WebDriverException:
            return False
        for element in elements:
            try:
                if element.is_displayed():
                    return True
            except WebDriverException:
                return True
        return False

    def _install_hook(self) -> None:
        try:
            self.ctx.driver.execute_script(_HOOK_JS)
        except WebDriverException as exc:
            logger.debug("CAP 事件钩子注入失败: %s", exc)

    def _read_state(self) -> dict | None:
        try:
            return self.ctx.driver.execute_script(_STATE_JS)
        except WebDriverException as exc:
            logger.debug("读取 cap-widget 状态失败: %s", exc)
            return None

    def _wait_widget(self, deadline_seconds: int) -> dict | None:
        deadline = time.time() + max(deadline_seconds, 1)
        while time.time() < deadline:
            state = self._read_state()
            if state and state.get("present"):
                return state
            time.sleep(0.3)
        return self._read_state()

    def _await_outcome(self, seconds: int | None = None) -> tuple[str | None, dict]:
        """轮询一次点击后的验证结果，返回 (token, 最后一次 state)。"""

        deadline = time.time() + (seconds or self._TOKEN_WAIT_SECONDS)
        state: dict = {}
        invisible_since: float | None = None
        while time.time() < deadline:
            state = self._read_state() or {}
            token = self._token_of(state)
            if token:
                return token, state
            if not state.get("present"):
                return None, state
            if not state.get("visible"):
                # 弹窗关闭/组件隐藏时不必等满超时，交给上层按「不确定」处理
                if invisible_since is None:
                    invisible_since = time.time()
                elif time.time() - invisible_since > self._INVISIBLE_GRACE_SECONDS:
                    return None, state
            else:
                invisible_since = None
            # 出现明确错误时不必等满超时
            if state.get("errors") and self._is_terminal_error(state):
                return None, state
            time.sleep(0.25)
        return None, state

    @staticmethod
    def _is_terminal_error(state: dict) -> bool:
        errors = state.get("errors") or []
        if not errors:
            return False
        code = (errors[-1][0] or "").lower()
        return any(marker in code for marker in ("instr_", "automated", "solve_failed"))

    @staticmethod
    def _token_of(state: dict) -> str | None:
        token = state.get("token") or (state.get("tokens") or [None])[-1]
        if isinstance(token, str) and token.strip():
            return token.strip()
        return None

    @staticmethod
    def _describe_errors(state: dict) -> str:
        errors = state.get("errors") or []
        if not errors:
            return ""
        last = errors[-1] or []
        code = str(last[0] or "") if len(last) > 0 else ""
        message = str(last[1] or "") if len(last) > 1 else ""
        return " ".join(part for part in (code, message) if part).strip()

    def _log_cap_network(self) -> None:
        try:
            entries = self.ctx.driver.execute_script(_NET_JS) or []
        except WebDriverException:
            return
        if entries:
            logger.info("用户 %s CAP 相关请求: %s", self.user_label, entries)

    def _log_instr_diag(self) -> None:
        """在 instr_blocked 时复刻 instrumentation 的本地环境探针并记录命中项。"""

        try:
            data = self.ctx.driver.execute_script(_INSTR_DIAG_JS) or {}
        except WebDriverException:
            return
        if not isinstance(data, dict):
            return

        import re

        def hits(names, targets):
            return [n for n in (names or []) if _cap_name_hash(str(n)) in targets]

        win_names = [str(n) for n in (data.get("winProps") or [])]
        prefix_hits = []
        for name in win_names:
            for size in (4, 5):
                if len(name) >= size and _cap_name_hash(name[:size]) in _CAP_WINDOW_PREFIX_TARGETS:
                    prefix_hits.append(name)
                    break
        suffix_hits = []
        for name in win_names:
            cut = name.rfind("_")
            if 3 < cut < len(name) - 1:
                if _cap_name_hash(name[cut + 1:]) in _CAP_WIN_SUFFIX_TARGETS:
                    suffix_hits.append(name)

        ua = str(data.get("ua") or "")
        app_version = str(data.get("appVersion") or "")
        ua_hits = [
            token for token in re.split(r"[\s/(),;]", ua + " " + app_version)
            if token and _cap_name_hash(token) in _CAP_UA_TOKEN_TARGETS
        ]
        html_hits = []
        for attr in (data.get("htmlAttrs") or []):
            for token in re.split(r"[^a-z]+", str(attr).lower()):
                if token and _cap_name_hash(token) in _CAP_HTML_ATTR_TARGETS:
                    html_hits.append(str(attr))
                    break
        eval_str = str(data.get("evalStr") or "")
        eval_ok = any(
            _cap_name_hash(eval_str[i:i + 13]) == _CAP_EVAL_NATIVE_TARGET
            for i in range(max(0, len(eval_str) - 12))
        )
        product_sub = str(data.get("productSub") or "")
        gl_vendor = str(data.get("glVendor") or "")
        gl_renderer = str(data.get("glRenderer") or "")
        outer = data.get("outer") or []
        report = {
            "webdriver": data.get("webdriver"),
            "wdOwn": data.get("wdOwn"),
            "wdProto": data.get("wdProto"),
            "hasFocus": data.get("hasFocus"),
            "outer": outer,
            "inner": data.get("inner"),
            "headlessWindow": bool(
                data.get("hasFocus")
                and isinstance(outer, list)
                and len(outer) == 2
                and outer[0] == 0
                and outer[1] == 0
            ),
            "ua": ua,
            "productSubOk": _cap_name_hash(product_sub) == _CAP_PRODUCT_SUB_TARGET,
            "evalNativeOk": eval_ok,
            "glVendor": gl_vendor,
            "glRenderer": gl_renderer,
            "glUnmaskedVendor": data.get("glUnmaskedVendor"),
            "glUnmaskedRenderer": data.get("glUnmaskedRenderer"),
            "glMesaOffscreen": (
                _cap_name_hash(gl_vendor) == _CAP_GL_VENDOR_TARGET
                and _cap_name_hash(gl_renderer) == _CAP_GL_RENDERER_TARGET
            ),
            "hasProcess": data.get("hasProcess"),
            "hasExposedFn": data.get("hasExposedFn"),
            "winPrefixHits": prefix_hits[:10],
            "winPropHits": hits(win_names, _CAP_WINDOW_PROP_TARGETS)[:10],
            "winSuffixHits": suffix_hits[:10],
            "winSelfHits": hits(win_names, _CAP_WINDOW_SELF_TARGETS)[:10],
            "navHits": hits(data.get("navProps"), _CAP_NAV_TARGETS)[:10],
            "docHits": hits(data.get("docProps"), _CAP_DOC_TARGETS)[:10],
            "htmlAttrHits": html_hits[:10],
            "uaHits": ua_hits[:10],
        }
        logger.info("用户 %s CAP 环境诊断: %s", self.user_label, report)

    def _fail(self, state: dict, reason: str, inconclusive: bool = False) -> CapSolveResult:
        detail = self._describe_errors(state)
        if detail:
            self._log_instr_diag()
            reason = f"{reason}（CAP 错误: {detail}）"
        self._log_cap_network()
        return CapSolveResult(attempted=True, reason=reason, inconclusive=inconclusive)

    def _invoke_solve(self) -> bool:
        """兜底：直接调用 cap-widget 自身的 solve()。

        组件把「点击 trigger」和「solve()」收敛到同一入口，只是前者多一层 isTrusted
        校验；指针事件因遮罩/动画落空时，用这个入口仍能完成验证。
        """

        try:
            return bool(
                self.ctx.driver.execute_script(
                    "var l=document.querySelectorAll('cap-widget');"
                    "for(var i=0;i<l.length;i++){var h=l[i];var r=h.getBoundingClientRect();"
                    "if(r.width>0&&r.height>0&&typeof h.solve==='function'){"
                    "try{h.solve();return true}catch(e){}}}return false;"
                )
            )
        except WebDriverException as exc:
            logger.debug("调用 widget.solve() 失败: %s", exc)
            return False

    def _click_trigger(self, state: dict) -> None:
        trigger = state.get("trigger") or {}
        x, y = trigger.get("x"), trigger.get("y")
        if x is None or y is None:
            return
        w = float(trigger.get("w") or 0)
        h = float(trigger.get("h") or 0)
        # 不点正中：cap 的 agentFromTrace 会标记 exactCenter，随机偏移仍在触发区内
        tx = x + (random.uniform(-0.26, 0.26) * w if w else 0.0)
        ty = y + (random.uniform(-0.26, 0.26) * h if h else 0.0)
        if not self._click_with_cdp(tx, ty):
            self._click_with_actions(x, y)

    def _click_with_cdp(self, x: float, y: float) -> bool:
        """CDP 真实指针点击；这是能拿到 isTrusted=true 的主路径。"""

        driver = self.ctx.driver
        start_x = x - random.uniform(120, 260)
        start_y = y + random.uniform(60, 140)
        steps = random.randint(*self._MOVE_STEPS)
        dx, dy = x - start_x, y - start_y
        length = math.hypot(dx, dy) or 1.0
        px, py = -dy / length, dx / length
        bend = random.uniform(25, 70) * random.choice((-1, 1))
        ctrl_x = (start_x + x) / 2 + px * bend
        ctrl_y = (start_y + y) / 2 + py * bend
        try:
            self._dispatch_mouse(driver, "mouseMoved", start_x, start_y)
            for index in range(1, steps + 1):
                t = index / steps
                eased = t * t * (3 - 2 * t)
                # 二次贝塞尔弧线 + 步间抖动：避开直线/多项式轨迹特征
                inv = 1 - eased
                bx = inv * inv * start_x + 2 * inv * eased * ctrl_x + eased * eased * x
                by = inv * inv * start_y + 2 * inv * eased * ctrl_y + eased * eased * y
                self._dispatch_mouse(
                    driver,
                    "mouseMoved",
                    bx + random.uniform(-1.5, 1.5),
                    by + random.uniform(-1.5, 1.5),
                )
                time.sleep(random.uniform(*self._MOVE_DELAY))
            self._dispatch_mouse(driver, "mouseMoved", x, y)
            time.sleep(random.uniform(*self._PRE_PRESS_DELAY))
            self._dispatch_mouse(driver, "mousePressed", x, y, buttons=1, click_count=1)
            time.sleep(random.uniform(*self._PRESS_DELAY))
            self._dispatch_mouse(driver, "mouseReleased", x, y, buttons=0, click_count=1)
            return True
        except WebDriverException as exc:
            logger.debug("CDP 指针点击失败，回退 Selenium Actions: %s", exc)
            return False

    @staticmethod
    def _dispatch_mouse(
        driver,
        event_type: str,
        x: float,
        y: float,
        buttons: int = 0,
        click_count: int = 0,
    ) -> None:
        driver.execute_cdp_cmd(
            "Input.dispatchMouseEvent",
            {
                "type": event_type,
                "x": round(float(x), 1),
                "y": round(float(y), 1),
                "button": "none" if event_type == "mouseMoved" else "left",
                "buttons": buttons,
                "clickCount": click_count,
            },
        )

    def _click_with_actions(self, x: float, y: float) -> None:
        """兜底：用 WebDriver ActionChains 产生可信点击。"""

        try:
            from selenium.webdriver.common.action_chains import ActionChains
        except Exception:  # pragma: no cover - 环境缺 selenium 时静默跳过
            return
        try:
            host = self.ctx.driver.find_elements("css selector", _WIDGET_CSS)
            if not host:
                return
            ActionChains(self.ctx.driver).move_to_element_with_offset(host[0], 4, 4).click().perform()
            logger.debug("已使用 ActionChains 兜底点击 cap-widget")
        except WebDriverException as exc:
            logger.debug("ActionChains 点击 cap-widget 失败: %s", exc)
