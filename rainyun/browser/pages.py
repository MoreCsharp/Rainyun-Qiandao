"""页面对象封装。"""

import logging
import random
import re
import time
from typing import Callable

from selenium.common.exceptions import TimeoutException
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.wait import WebDriverWait

from rainyun.browser.cap_solver import CapWidgetSolver
from rainyun.browser.cookies import save_cookies
from rainyun.browser.locators import XPATH_CONFIG
from rainyun.browser.session import RuntimeContext
from rainyun.browser.urls import build_app_url

logger = logging.getLogger(__name__)
CaptchaHandler = Callable[[RuntimeContext], bool]


class LoginPage:
    _LOGIN_MAX_ATTEMPTS = 2
    _LOGIN_REDIRECT_WAIT_SECONDS = 20
    _LOGIN_CAPTCHA_WAIT_SECONDS = 8

    def __init__(self, ctx: RuntimeContext, captcha_handler: CaptchaHandler) -> None:
        self.ctx = ctx
        self.captcha_handler = captcha_handler

    def check_login_status(self) -> bool:
        """检查是否已登录。"""
        user_label = self.ctx.config.display_name or self.ctx.config.rainyun_user
        self.ctx.driver.get(build_app_url(self.ctx.config, "/dashboard"))
        time.sleep(3)
        # 如果跳转到登录页面，说明 cookie 失效
        if "login" in self.ctx.driver.current_url:
            logger.info(f"用户 {user_label} Cookie 已失效，需要重新登录")
            return False
        # 检查是否成功加载 dashboard
        if self.ctx.driver.current_url == build_app_url(self.ctx.config, "/dashboard"):
            logger.info(f"用户 {user_label} Cookie 有效，已登录")
            return True
        return False

    def _submit_login_form(self, user: str, pwd: str, user_label: str) -> bool:
        try:
            username = self.ctx.wait.until(EC.visibility_of_element_located((By.NAME, "login-field")))
            password = self.ctx.wait.until(EC.visibility_of_element_located((By.NAME, "login-password")))
            login_button = self.ctx.wait.until(
                EC.visibility_of_element_located((By.XPATH, XPATH_CONFIG["LOGIN_BTN"]))
            )
            username.clear()
            password.clear()
            username.send_keys(user)
            password.send_keys(pwd)
            login_button.click()
            return True
        except TimeoutException:
            logger.error(f"用户 {user_label} 页面加载超时，请尝试延长超时时间或切换到国内网络环境！")
            return False

    def _handle_login_captcha(self, user_label: str, wait_seconds: int) -> bool:
        try:
            captcha_wait = WebDriverWait(self.ctx.driver, wait_seconds, poll_frequency=0.5)
            captcha_wait.until(EC.visibility_of_element_located((By.ID, "tcaptcha_iframe_dy")))
            logger.warning(f"用户 {user_label} 触发验证码！")
            self.ctx.driver.switch_to.frame("tcaptcha_iframe_dy")
            if not self.captcha_handler(self.ctx):
                logger.error(f"用户 {user_label} 登录验证码识别失败")
                return False
            return True
        except TimeoutException:
            logger.info(f"用户 {user_label} 未触发验证码")
            return True
        finally:
            self.ctx.driver.switch_to.default_content()

    def _wait_login_redirect(self) -> bool:
        wait_seconds = max(self.ctx.config.timeout, self._LOGIN_REDIRECT_WAIT_SECONDS)
        redirect_wait = WebDriverWait(self.ctx.driver, wait_seconds, poll_frequency=0.5)
        try:
            redirect_wait.until(EC.url_contains("dashboard"))
            return True
        except TimeoutException:
            return False

    def login(self, user: str, pwd: str) -> bool:
        """执行登录流程。"""
        user_label = self.ctx.config.display_name or user
        logger.info(f"用户 {user_label} 发起登录请求")
        self.ctx.driver.get(build_app_url(self.ctx.config, "/auth/login"))
        for attempt in range(1, self._LOGIN_MAX_ATTEMPTS + 1):
            if not self._submit_login_form(user, pwd, user_label):
                return False

            captcha_wait_seconds = max(self.ctx.config.timeout, self._LOGIN_CAPTCHA_WAIT_SECONDS)
            if attempt > 1:
                captcha_wait_seconds = self._LOGIN_CAPTCHA_WAIT_SECONDS

            if not self._handle_login_captcha(user_label, wait_seconds=captcha_wait_seconds):
                return False

            time.sleep(2)  # 给页面一点点缓冲时间
            if self._wait_login_redirect():
                logger.info(f"用户 {user_label} 登录成功！")
                save_cookies(self.ctx.driver, self.ctx.config)
                return True

            current_url = self.ctx.driver.current_url
            if attempt < self._LOGIN_MAX_ATTEMPTS and "/auth/login" in current_url:
                logger.warning(
                    "用户 %s 第 %s 次登录后仍停留登录页，自动重试一次。当前 URL: %s",
                    user_label,
                    attempt,
                    current_url,
                )
                continue
            break

        logger.error(f"用户 {user_label} 登录超时或失败！当前 URL: {self.ctx.driver.current_url}")
        return False


class RewardPage:
    _REWARD_PAGE_PATH = "/account/reward/earn"
    _REWARD_PAGE_URL_WAIT_SECONDS = 8
    _REWARD_PAGE_MENU_XPATH = "//a[contains(@href, '/account/reward/earn')]"
    _DAILY_SIGN_CLAIM_TEXTS = ("领取奖励", "去完成", "去签到")
    _DAILY_SIGN_CLAIM_XPATH = "//*[self::a or self::button][contains(normalize-space(.), '领取奖励') or contains(normalize-space(.), '去完成') or contains(normalize-space(.), '去签到')]"
    # 只在“每日签到”模块或弹窗内匹配这些文案，避免“已完成”在其他任务卡片出现导致误判
    _DAILY_SIGN_DONE_PATTERNS = ("今日已签到", "已完成", "已领取", "已签到", "明日再来", "明天再来")
    # 2026-12 改版新增的前置条件：手机号与微信必须同时绑定，否则签到给不出奖励
    _DAILY_SIGN_BIND_HINT = "签到前请先绑定"
    _DAILY_SIGN_BIND_BADGE = "需绑定"
    _DAILY_SIGN_BIND_ADVICE = "雨云新版签到要求账号同时绑定手机号与微信，请先到 账号设置 补全后重试"
    _DAILY_REWARD_KEYWORDS = {
        "points": ("500积分", "积分"),
        "lottery": ("抽奖券", "抽奖"),
    }
    _DAILY_REWARD_ICON_CLASSES = {
        "points": "daily-check-in__icon--point",
        "lottery": "daily-check-in__icon--ticket",
    }
    _CAP_WIDGET_CSS = "cap-widget"
    _DAILY_SIGN_SECTION_WAIT_SECONDS = 25
    _DAILY_SIGN_MODAL_WAIT_SECONDS = 15
    # 新版点奖励后必须先过 cap 人机验证才会提交签到请求，确认态要留够时间
    _DAILY_SIGN_DONE_WAIT_SECONDS = 20
    # cap 对话框是点击奖励后才挂载的，首次要拉 chunk + 创建 shadow DOM
    _CAP_DIALOG_WAIT_SECONDS = 20

    def __init__(self, ctx: RuntimeContext, captcha_handler: CaptchaHandler) -> None:
        self.ctx = ctx
        self.captcha_handler = captcha_handler

    def _wait_reward_page_url(self, timeout: int | None = None) -> bool:
        if timeout is None:
            timeout = self._REWARD_PAGE_URL_WAIT_SECONDS
        wait = WebDriverWait(self.ctx.driver, timeout, poll_frequency=0.5)
        try:
            return bool(wait.until(EC.url_contains(self._REWARD_PAGE_PATH)))
        except TimeoutException:
            return False

    def _click_reward_menu_link(self) -> bool:
        """优先通过站内菜单跳转奖励页，避免直接重载被守卫重定向。"""

        try:
            links = self.ctx.driver.find_elements(By.XPATH, self._REWARD_PAGE_MENU_XPATH)
        except Exception:
            return False
        if not links:
            return False

        visible_links: list = []
        hidden_links: list = []
        for link in links:
            try:
                if link.is_displayed() and link.is_enabled():
                    visible_links.append(link)
                else:
                    hidden_links.append(link)
            except Exception:
                hidden_links.append(link)

        for link in [*visible_links, *hidden_links]:
            try:
                link.click()
                return True
            except Exception:
                try:
                    self.ctx.driver.execute_script("arguments[0].click();", link)
                    return True
                except Exception:
                    continue
        return False

    def open(self) -> bool:
        """打开奖励页；按“菜单点击→直接 URL→JS 跳转”顺序尝试。"""

        target_url = build_app_url(self.ctx.config, self._REWARD_PAGE_PATH)
        user_label = self.ctx.config.display_name or self.ctx.config.rainyun_user
        before_url = self.ctx.driver.current_url

        # 直接 get(奖励页) 时 SPA 尚未 hydrate，页面会残留骨架屏
        # （div.position-absolute.bg-light.rounded-sm）压在签到卡片上，
        # 使 element_to_be_clickable 永远不成立。先落到总览页确保导航栏已渲染，
        # 再走站内菜单跳转，能拿到干净的奖励页。
        if "/account/reward" not in (before_url or ""):
            try:
                self.ctx.driver.get(build_app_url(self.ctx.config, "/dashboard"))
                self.ctx.wait.until(
                    EC.presence_of_element_located((By.XPATH, self._REWARD_PAGE_MENU_XPATH))
                )
            except Exception as exc:
                logger.debug("预加载总览页失败，继续尝试直接跳转奖励页: %s", exc)

        clicked = self._click_reward_menu_link()
        if clicked and self._wait_reward_page_url():
            logger.info("用户 %s 通过站内菜单进入奖励页", user_label)
            return True

        self.ctx.driver.get(target_url)
        if self._wait_reward_page_url():
            logger.info("用户 %s 通过直接 URL 进入奖励页", user_label)
            return True

        fallback_url = f"{target_url}?_ts={int(time.time() * 1000)}"
        try:
            self.ctx.driver.execute_script("window.location.assign(arguments[0]);", fallback_url)
        except Exception:
            self.ctx.driver.get(fallback_url)

        if self._wait_reward_page_url(timeout=max(self._REWARD_PAGE_URL_WAIT_SECONDS, 10)):
            logger.info("用户 %s 通过 JS 跳转进入奖励页", user_label)
            return True

        logger.warning(
            "用户 %s 奖励页导航未命中: from=%s, target=%s, current=%s, menu_clicked=%s",
            user_label,
            before_url,
            target_url,
            self.ctx.driver.current_url,
            clicked,
        )
        return False

    def _read_first_text(self, xpath: str) -> str:
        try:
            elements = self.ctx.driver.find_elements(By.XPATH, xpath)
            if not elements:
                return ""
            el = elements[0]
            raw_text = (el.get_attribute("innerText") or el.text or "").strip()
            return re.sub(r"\s+", " ", raw_text).strip()
        except Exception:
            return ""

    def _click_element(self, element, user_label: str = "") -> None:
        """点击元素：优先 Selenium 原生 → CDP 真指针 → JS 兜底。

        SPA 页面常有骨架屏/浮层压住目标，原生 click 会抛
        ElementClickInterceptedException；此时用 CDP 在元素中心发真实指针事件，
        产生的 click 是 isTrusted=true，比 JS click 更接近真人（也避开合成交互计数）。
        """

        try:
            element.click()
            return
        except Exception as exc:
            logger.debug("原生点击失败，尝试 CDP 指针: %s", exc)

        if self._click_element_with_cdp(element):
            return

        self.ctx.driver.execute_script("arguments[0].click();", element)

    def _click_element_with_cdp(self, element) -> bool:
        try:
            point = self.ctx.driver.execute_script(
                "const el=arguments[0];el.scrollIntoView({block:'center',inline:'center'});"
                "const r=el.getBoundingClientRect();"
                "return {x:r.left+r.width/2,y:r.top+r.height/2,w:r.width,h:r.height};",
                element,
            )
        except Exception:
            return False
        if not point or not point.get("w") or not point.get("h"):
            return False
        x, y = float(point["x"]), float(point["y"])
        try:
            start_x = x - random.uniform(120, 220)
            start_y = y + random.uniform(50, 120)
            steps = random.randint(10, 16)
            self._dispatch_pointer("mouseMoved", start_x, start_y)
            for index in range(1, steps + 1):
                t = index / steps
                eased = t * t * (3 - 2 * t)
                self._dispatch_pointer(
                    "mouseMoved",
                    start_x + (x - start_x) * eased + random.uniform(-1.2, 1.2),
                    start_y + (y - start_y) * eased + random.uniform(-1.2, 1.2),
                )
                time.sleep(random.uniform(0.012, 0.03))
            self._dispatch_pointer("mouseMoved", x, y)
            time.sleep(random.uniform(0.05, 0.12))
            self._dispatch_pointer("mousePressed", x, y, buttons=1, click_count=1)
            time.sleep(random.uniform(0.06, 0.13))
            self._dispatch_pointer("mouseReleased", x, y, buttons=0, click_count=1)
            return True
        except Exception as exc:
            logger.debug("CDP 指针点击失败: %s", exc)
            return False

    def _dispatch_pointer(
        self,
        event_type: str,
        x: float,
        y: float,
        buttons: int = 0,
        click_count: int = 0,
    ) -> None:
        self.ctx.driver.execute_cdp_cmd(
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

    def _is_new_daily_sign_ui(self) -> bool:
        try:
            return bool(self.ctx.driver.find_elements(By.XPATH, XPATH_CONFIG["SIGN_IN_TASK_BTN"]))
        except Exception:
            return False

    def _solve_cap_widget(self, user_label: str, stage: str, timeout: int | None = None) -> None:
        """检测并通过 cap-widget 人机验证；未出现则直接返回。

        旧实现命中即抛异常中断签到。现在交给人机验证求解器自动点击，失败才上抛。

        ``timeout`` 是等待 cap 组件出现的秒数：点击奖励后对话框才挂载，
        首次还要现拉验证库 chunk，按默认 8 秒容易误判成“未触发验证”。
        """

        solver = CapWidgetSolver(self.ctx)
        try:
            result = solver.solve_if_present(timeout=timeout)
        finally:
            solver.cleanup()

        if not result.attempted:
            logger.info(
                "用户 %s 未触发 CAP 人机验证（stage=%s）%s",
                user_label,
                stage,
                f"：{result.reason}" if result.reason else "",
            )
            return

        if result.solved:
            logger.info(
                "用户 %s CAP 人机验证自动通过: stage=%s, token=%s***",
                user_label,
                stage,
                result.token[:18] if result.token else "",
            )
            return

        if result.inconclusive:
            # 组件在等待期间被移除（例如弹窗自己关了），不能断定验证失败；
            # 交给后续签到完成态/积分变化判定，避免把已通过当成失败上报。
            logger.warning(
                "用户 %s CAP 人机验证结果不确定: stage=%s, reason=%s",
                user_label,
                stage,
                result.reason or "未知原因",
            )
            return

        logger.error(
            "用户 %s CAP 人机验证未能自动通过: stage=%s, reason=%s",
            user_label,
            stage,
            result.reason or "未知原因",
        )
        raise Exception(f"签到触发了雨云 CAP 人机验证 (cap-widget)，自动验证未通过：{result.reason}")

    def _wait_cap_widget_closed(self, user_label: str, timeout: int = 15) -> bool:
        """等待 cap 验证对话框关闭。

        验证通过后前端才会带 cap_token 提交签到请求并关闭对话框；组件仍挂着
        通常意味着请求还没发出，此时继续等完成态只会拿到误判。
        """

        deadline = time.time() + timeout
        while time.time() < deadline:
            if not self._has_cap_widget():
                return True
            time.sleep(0.4)

        logger.warning(
            "用户 %s CAP 验证组件在 %s 秒内未关闭，签到请求可能尚未提交",
            user_label,
            timeout,
        )
        return False

    def _has_cap_widget(self) -> bool:
        try:
            widgets = self.ctx.driver.find_elements(By.CSS_SELECTOR, self._CAP_WIDGET_CSS)
        except Exception:
            return False
        for widget in widgets:
            try:
                if widget.is_displayed():
                    return True
            except Exception:
                return True
        return False

    def _wait_daily_sign_section_ready(self, timeout: int | None = None) -> bool:
        """等待“每日签到”模块就绪。

        兼容新版独立卡片（button.daily-check-in-task）及旧版 div.card-header：
        1) 优先等待新版独立卡片 / 徽标定位
        2) 兼容旧版 header/card 定位
        3) 兜底等待“每日签到”文本 + 可领取按钮同时出现
        """

        if timeout is None:
            timeout = max(self._DAILY_SIGN_SECTION_WAIT_SECONDS, self.ctx.config.timeout)

        wait = WebDriverWait(self.ctx.driver, timeout, poll_frequency=0.5)

        def _probe(driver) -> bool:
            if driver.find_elements(By.XPATH, XPATH_CONFIG["SIGN_IN_TASK_BTN"]):
                return True
            if driver.find_elements(By.XPATH, XPATH_CONFIG["SIGN_IN_TASK_BADGE"]):
                return True
            if driver.find_elements(By.XPATH, XPATH_CONFIG["SIGN_IN_HEADER"]):
                return True
            if driver.find_elements(By.XPATH, XPATH_CONFIG["SIGN_IN_CARD"]):
                return True

            has_daily_sign_span = bool(
                driver.find_elements(By.XPATH, "//span[contains(normalize-space(.), '每日签到')]")
            )
            has_claim_button = bool(driver.find_elements(By.XPATH, self._DAILY_SIGN_CLAIM_XPATH))
            return has_daily_sign_span and has_claim_button

        try:
            return bool(wait.until(lambda driver: _probe(driver)))
        except TimeoutException:
            return False

    def _get_daily_sign_badge_text(self) -> str:
        """读取新版“每日签到”卡片内的状态徽标文本（如 去签到 / 已完成）。"""

        return self._read_first_text(XPATH_CONFIG["SIGN_IN_TASK_BADGE"])

    def _get_daily_sign_modal_text(self) -> str:
        """读取新版“每日签到”弹窗标题与状态文本。"""

        title = self._read_first_text(XPATH_CONFIG["SIGN_IN_MODAL_TITLE"])
        status = self._read_first_text(XPATH_CONFIG["SIGN_IN_MODAL_STATUS"])
        return " ".join(part for part in (title, status) if part).strip()

    def _detect_daily_sign_bind_tip(self) -> str:
        """检测 2026-12 改版新增的签到前置条件提示。

        新版父组件把 bindTip 直接下发给弹窗：标题变成「签到前请先绑定手机号 /
        签到前请先绑定微信 / 签到前请先绑定手机号和微信」，两颗奖励按钮同时
        disabled，卡片徽标变成「需绑定」。此时点击奖励不会有任何反应，
        必须显式识别并给出可操作错误，避免白等到超时。
        """

        tip = self._read_first_text(XPATH_CONFIG["SIGN_IN_MODAL_BIND_TIP"])
        if tip:
            return tip

        try:
            if self.ctx.driver.find_elements(By.XPATH, XPATH_CONFIG["SIGN_IN_TASK_BADGE_BIND"]):
                return self._get_daily_sign_badge_text() or self._DAILY_SIGN_BIND_BADGE
        except Exception:
            pass

        for text in (
            self._get_daily_sign_modal_text(),
            self._get_daily_sign_badge_text(),
            self._get_daily_sign_header_text(),
        ):
            if not text:
                continue
            if self._DAILY_SIGN_BIND_HINT in text or self._DAILY_SIGN_BIND_BADGE in text:
                return text
        return ""

    def _get_daily_sign_header_text(self) -> str:
        """读取“每日签到”卡片头部可见文本。

        注意：必须限定在每日签到模块范围内匹配，避免全页扫文案导致误判。
        """

        return self._read_first_text(XPATH_CONFIG["SIGN_IN_HEADER"])

    def _get_daily_sign_card_text(self) -> str:
        """读取“每日签到”卡片可见文本（用于失败诊断）。"""

        return self._read_first_text(XPATH_CONFIG["SIGN_IN_CARD"])

    def _get_daily_sign_snapshot(self) -> dict[str, str | int]:
        """采集每日签到模块的调试快照，用于定位偶发误判。"""

        badge_text = self._get_daily_sign_badge_text()
        modal_text = self._get_daily_sign_modal_text()
        header_text = self._get_daily_sign_header_text()
        card_text = self._get_daily_sign_card_text()
        try:
            task_button_count = len(self.ctx.driver.find_elements(By.XPATH, XPATH_CONFIG["SIGN_IN_TASK_BTN"]))
        except Exception:
            task_button_count = -1
        try:
            reward_button_count = len(
                self.ctx.driver.find_elements(By.XPATH, XPATH_CONFIG["SIGN_IN_MODAL_REWARD_BTN"])
            )
        except Exception:
            reward_button_count = -1
        try:
            header_count = len(self.ctx.driver.find_elements(By.XPATH, XPATH_CONFIG["SIGN_IN_HEADER"]))
        except Exception:
            header_count = -1
        try:
            button_count = len(self.ctx.driver.find_elements(By.XPATH, XPATH_CONFIG["SIGN_IN_BTN"]))
        except Exception:
            button_count = -1

        try:
            daily_sign_span_count = len(
                self.ctx.driver.find_elements(By.XPATH, "//span[contains(normalize-space(.), '每日签到')]")
            )
        except Exception:
            daily_sign_span_count = -1

        try:
            claim_button_count = len(self.ctx.driver.find_elements(By.XPATH, self._DAILY_SIGN_CLAIM_XPATH))
        except Exception:
            claim_button_count = -1

        try:
            page_source = self.ctx.driver.page_source or ""
            has_daily_sign_text = "yes" if "每日签到" in page_source else "no"
        except Exception:
            has_daily_sign_text = "unknown"

        current_url = (self.ctx.driver.current_url or "").strip()
        title = (self.ctx.driver.title or "").strip()
        return {
            "task_button_count": task_button_count,
            "reward_button_count": reward_button_count,
            "header_count": header_count,
            "button_count": button_count,
            "daily_sign_span_count": daily_sign_span_count,
            "claim_button_count": claim_button_count,
            "has_daily_sign_text": has_daily_sign_text,
            "current_url": current_url,
            "title": title[:80],
            "badge_text": badge_text,
            "modal_text": modal_text,
            "header_text": header_text,
            "card_excerpt": card_text[:180],
        }

    def _match_done_pattern(self, text: str) -> str | None:
        if not text:
            return None
        for pattern in self._DAILY_SIGN_DONE_PATTERNS:
            if pattern in text:
                return pattern
        return None

    def _detect_daily_sign_done_pattern(self) -> str | None:
        # 1) 新版弹窗标题/状态（如“今日已签到”/“已领取 500 积分”）
        modal_pattern = self._match_done_pattern(self._get_daily_sign_modal_text())
        if modal_pattern:
            return modal_pattern

        # 2) 新版独立卡片徽标（如“已完成”）
        badge_pattern = self._match_done_pattern(self._get_daily_sign_badge_text())
        if badge_pattern:
            return badge_pattern

        # 3) 兼容旧版卡片头部文案
        return self._match_done_pattern(self._get_daily_sign_header_text())

    def _wait_daily_sign_done_pattern(self, timeout: int | None = None) -> str | None:
        if timeout is None:
            timeout = self._DAILY_SIGN_DONE_WAIT_SECONDS
        wait = WebDriverWait(self.ctx.driver, timeout, poll_frequency=0.5)
        try:
            return wait.until(lambda driver: self._detect_daily_sign_done_pattern() or False)
        except TimeoutException:
            return None

    def _pick_daily_reward_button(self, buttons: list, choice: str, user_label: str) -> tuple[object | None, bool]:
        """在每日签到二选一弹窗中选择奖励按钮，返回 (按钮, 是否命中配置)。"""

        if not buttons:
            return None, False

        normalized_choice = choice if choice in self._DAILY_REWARD_KEYWORDS else "points"
        icon_class = self._DAILY_REWARD_ICON_CLASSES[normalized_choice]
        keywords = self._DAILY_REWARD_KEYWORDS[normalized_choice]

        for btn in buttons:
            try:
                if btn.find_elements(By.CSS_SELECTOR, f".{icon_class}"):
                    return btn, True
            except Exception:
                pass
            try:
                raw_text = (btn.get_attribute("innerText") or btn.text or "").strip()
                compact_text = re.sub(r"\s+", "", raw_text)
            except Exception:
                continue
            if any(keyword in compact_text for keyword in keywords):
                return btn, True

        first_text = ""
        try:
            first_text = re.sub(
                r"\s+", " ", (buttons[0].get_attribute("innerText") or buttons[0].text or "").strip()
            )
        except Exception:
            pass
        logger.warning(
            "用户 %s 签到弹窗未匹配到配置奖励(%s)，回退到第一个按钮: %s",
            user_label,
            normalized_choice,
            first_text,
        )
        return buttons[0], False

    def _locate_daily_sign_task_button(self, user_label: str):
        """定位新版签到卡片按钮。

        SPA 首帧会在卡片上覆盖骨架屏（div.position-absolute.bg-light.rounded-sm），
        ``element_to_be_clickable`` 因命中检测失败而一直超时。这里先短等 clickable，
        失败后降级为「存在即可」并输出遮挡元素，点击再交给 CDP 真指针处理。
        """

        try:
            return WebDriverWait(self.ctx.driver, 6, poll_frequency=0.5).until(
                EC.element_to_be_clickable((By.XPATH, XPATH_CONFIG["SIGN_IN_TASK_BTN"]))
            )
        except TimeoutException:
            buttons = self.ctx.driver.find_elements(By.XPATH, XPATH_CONFIG["SIGN_IN_TASK_BTN"])
            if not buttons:
                raise
            button = buttons[0]
            blocker = ""
            try:
                blocker = self.ctx.driver.execute_script(
                    "const el=arguments[0];el.scrollIntoView({block:'center'});"
                    "const r=el.getBoundingClientRect();"
                    "const t=document.elementFromPoint(r.left+r.width/2, r.top+r.height/2);"
                    "return t?(t.tagName+'.'+(typeof t.className==='string'?t.className:'')):'null';",
                    button,
                )
            except Exception:
                pass
            logger.warning(
                "用户 %s 签到卡片不可点击（遮挡元素: %s），降级用指针事件点击",
                user_label,
                blocker or "unknown",
            )
            return button

    def _handle_new_daily_sign_modal(self, user_label: str, start_points: int) -> dict | None:
        """处理新版每日签到独立卡片与二选一弹窗。

        若点击后检测到已签到，直接返回结果 dict；
        若成功点击奖励选项，返回 None 交由后续状态判定流程统一收尾。
        """

        task_btn = self._locate_daily_sign_task_button(user_label)
        logger.info("用户 %s 点击新版每日签到卡片，打开签到弹窗", user_label)
        self._click_element(task_btn)

        modal_wait = WebDriverWait(
            self.ctx.driver,
            max(self._DAILY_SIGN_MODAL_WAIT_SECONDS, self.ctx.config.timeout),
            poll_frequency=0.5,
        )

        def _modal_ready(driver):
            if self._match_done_pattern(self._get_daily_sign_modal_text()):
                return "done"
            if self._detect_daily_sign_bind_tip():
                return "need_bind"
            buttons = driver.find_elements(By.XPATH, XPATH_CONFIG["SIGN_IN_MODAL_REWARD_BTN"])
            if buttons:
                return buttons
            return False

        try:
            ready_result = modal_wait.until(_modal_ready)
        except TimeoutException:
            snapshot = self._get_daily_sign_snapshot()
            logger.error(
                "用户 %s 新版每日签到弹窗未就绪: task_button_count=%s, reward_button_count=%s, badge_text=%s, modal_text=%s",
                user_label,
                snapshot["task_button_count"],
                snapshot["reward_button_count"],
                snapshot["badge_text"],
                snapshot["modal_text"],
            )
            raise Exception("每日签到弹窗加载超时：未找到奖励选项，可能页面结构已变更")

        if ready_result == "done":
            done_pattern = self._match_done_pattern(self._get_daily_sign_modal_text()) or "今日已签到"
            logger.info(
                f":down_arrow: 用户 {user_label} 今日已签到（签到弹窗检测到：{done_pattern}），跳过签到流程"
            )
            current_points, earned = self._log_points(start_points)
            return {
                "status": "already_signed",
                "current_points": current_points,
                "earned": earned,
            }

        if ready_result == "need_bind":
            bind_tip = self._detect_daily_sign_bind_tip() or "需绑定手机号和微信"
            logger.error(
                "用户 %s 每日签到被前置条件拦截: page_hint=%s", user_label, bind_tip
            )
            raise Exception(f"账号不满足雨云签到前置条件（{bind_tip}）：{self._DAILY_SIGN_BIND_ADVICE}")

        reward_choice = getattr(self.ctx.config, "daily_reward", "points") or "points"
        reward_btn, matched = self._pick_daily_reward_button(ready_result, reward_choice, user_label)
        if reward_btn is None:
            raise Exception("每日签到弹窗中未找到可用的奖励按钮")

        disabled_count = 0
        for btn in ready_result:
            try:
                if btn.get_attribute("disabled") is not None:
                    disabled_count += 1
            except Exception:
                pass
        if disabled_count and disabled_count == len(ready_result):
            bind_tip = self._detect_daily_sign_bind_tip() or "未识别到具体原因"
            logger.error(
                "用户 %s 每日签到奖励按钮全部禁用（%s 个）: page_hint=%s",
                user_label,
                disabled_count,
                bind_tip,
            )
            raise Exception(f"每日签到奖励按钮不可点击（页面提示：{bind_tip}）：{self._DAILY_SIGN_BIND_ADVICE}")

        try:
            btn_text = re.sub(
                r"\s+", " ", (reward_btn.get_attribute("innerText") or reward_btn.text or "").strip()
            )
        except Exception:
            btn_text = ""
        logger.info(
            "用户 %s 选择每日签到奖励: [%s] (daily_reward=%s%s)",
            user_label,
            btn_text or reward_choice,
            reward_choice,
            "" if matched else ", 未命中已回退",
        )
        self._click_element(reward_btn)

        # 2026-12 改版：submitTask 以 required=true 调用，点奖励后必定弹出 cap 对话框，
        # 通过验证才会带 cap_token 提交签到请求，这里同步等完整轮，避免外层误判超时。
        self._solve_cap_widget(
            user_label, stage="after_reward_click", timeout=self._CAP_DIALOG_WAIT_SECONDS
        )
        self._wait_cap_widget_closed(user_label)
        return None

    def handle_daily_reward(self, start_points: int) -> dict:
        user_label = self.ctx.config.display_name or self.ctx.config.rainyun_user
        opened = self.open()
        if not opened:
            logger.warning("用户 %s 奖励页 URL 未及时命中，当前 URL: %s", user_label, self.ctx.driver.current_url)

        if not self._wait_daily_sign_section_ready():
            snapshot = self._get_daily_sign_snapshot()
            logger.warning(
                "用户 %s 奖励页首次加载未就绪，尝试刷新重试: url=%s, title=%s, task_button_count=%s, header_count=%s, daily_sign_span_count=%s, claim_button_count=%s, has_daily_sign_text=%s",
                user_label,
                snapshot["current_url"],
                snapshot["title"],
                snapshot["task_button_count"],
                snapshot["header_count"],
                snapshot["daily_sign_span_count"],
                snapshot["claim_button_count"],
                snapshot["has_daily_sign_text"],
            )
            self.ctx.driver.refresh()
            if not self._wait_daily_sign_section_ready(timeout=max(self.ctx.config.timeout, 15)):
                snapshot = self._get_daily_sign_snapshot()
                logger.error(
                    "用户 %s 奖励页加载诊断: url=%s, title=%s, task_button_count=%s, header_count=%s, button_count=%s, daily_sign_span_count=%s, claim_button_count=%s, has_daily_sign_text=%s, badge_text=%s, header_text=%s, card_excerpt=%s",
                    user_label,
                    snapshot["current_url"],
                    snapshot["title"],
                    snapshot["task_button_count"],
                    snapshot["header_count"],
                    snapshot["button_count"],
                    snapshot["daily_sign_span_count"],
                    snapshot["claim_button_count"],
                    snapshot["has_daily_sign_text"],
                    snapshot["badge_text"],
                    snapshot["header_text"],
                    snapshot["card_excerpt"],
                )
                raise Exception("奖励页加载超时：未找到每日签到模块，可能页面结构已变更")

        done_pattern = self._detect_daily_sign_done_pattern()
        if done_pattern:
            logger.info(
                f":down_arrow: 用户 {user_label} 今日已签到（每日签到模块检测到：{done_pattern}），跳过签到流程"
            )
            current_points, earned = self._log_points(start_points)
            return {
                "status": "already_signed",
                "current_points": current_points,
                "earned": earned,
            }

        bind_tip = self._detect_daily_sign_bind_tip()
        if bind_tip:
            logger.error("用户 %s 每日签到未开始即被前置条件拦截: page_hint=%s", user_label, bind_tip)
            raise Exception(f"账号不满足雨云签到前置条件（{bind_tip}）：{self._DAILY_SIGN_BIND_ADVICE}")

        is_new_ui = self._is_new_daily_sign_ui()
        if is_new_ui:
            early_result = self._handle_new_daily_sign_modal(user_label, start_points)
            if early_result is not None:
                return early_result
        else:
            try:
                # 兼容旧版：使用显式等待寻找可点击按钮（只针对“每日签到”模块内的领取按钮）
                earn = self.ctx.wait.until(EC.element_to_be_clickable((By.XPATH, XPATH_CONFIG["SIGN_IN_BTN"])))
                logger.info(f"用户 {user_label} 点击领取奖励")
                self._click_element(earn)
            except TimeoutException:
                done_pattern = self._detect_daily_sign_done_pattern()
                if done_pattern:
                    logger.info(
                        f":down_arrow: 用户 {user_label} 今日已签到（每日签到模块检测到：{done_pattern}），跳过签到流程"
                    )
                    current_points, earned = self._log_points(start_points)
                    return {
                        "status": "already_signed",
                        "current_points": current_points,
                        "earned": earned,
                    }

                snapshot = self._get_daily_sign_snapshot()
                logger.error(
                    "用户 %s 签到按钮诊断: task_button_count=%s, header_count=%s, button_count=%s, badge_text=%s, header_text=%s, card_excerpt=%s",
                    user_label,
                    snapshot["task_button_count"],
                    snapshot["header_count"],
                    snapshot["button_count"],
                    snapshot["badge_text"],
                    snapshot["header_text"],
                    snapshot["card_excerpt"],
                )
                header_text = self._get_daily_sign_header_text()
                if any(claim_text in header_text for claim_text in self._DAILY_SIGN_CLAIM_TEXTS):
                    raise Exception("未找到每日签到按钮（模块仍显示可领取），可能是页面渲染延迟或结构变更")
                raise Exception("未找到每日签到按钮，且未检测到已签到状态，可能页面结构已变更")

        # 新版已在点奖励后同步完成 cap 求解，这里是兜底：组件通常已消失，短等即可
        self._solve_cap_widget(user_label, stage="after_claim_click", timeout=3)

        logger.info(f"用户 {user_label} 检查验证码状态")
        try:
            self.ctx.wait.until(EC.frame_to_be_available_and_switch_to_it((By.ID, "tcaptcha_iframe_dy")))
            if not self.captcha_handler(self.ctx):
                logger.error(
                    f"用户 {user_label} 验证码重试次数过多，签到失败。当前页面状态: {self.ctx.driver.current_url}"
                )
                raise Exception("验证码识别重试次数过多，签到失败")
        except TimeoutException:
            # 极少数情况下可能不触发验证码：直接走状态判定，避免无意义失败
            logger.info(f"用户 {user_label} 未触发腾讯验证码")
        finally:
            self.ctx.driver.switch_to.default_content()

        self._solve_cap_widget(user_label, stage="after_tencent_captcha")

        done_pattern = self._wait_daily_sign_done_pattern()
        if not done_pattern:
            current_points, earned = self._log_points(start_points)
            if current_points is not None and start_points > 0 and current_points > start_points:
                logger.info(
                    "用户 %s 积分已增加 (%s -> %s)，判定签到成功",
                    user_label,
                    start_points,
                    current_points,
                )
                return {
                    "status": "signed",
                    "current_points": current_points,
                    "earned": earned,
                }

            header_text = self._get_daily_sign_header_text()
            snapshot = self._get_daily_sign_snapshot()
            logger.error(
                "用户 %s 签到后状态诊断: task_button_count=%s, reward_button_count=%s, header_count=%s, button_count=%s, badge_text=%s, modal_text=%s, header_text=%s, card_excerpt=%s",
                user_label,
                snapshot["task_button_count"],
                snapshot["reward_button_count"],
                snapshot["header_count"],
                snapshot["button_count"],
                snapshot["badge_text"],
                snapshot["modal_text"],
                snapshot["header_text"],
                snapshot["card_excerpt"],
            )
            if any(claim_text in header_text for claim_text in self._DAILY_SIGN_CLAIM_TEXTS):
                raise Exception("每日签到仍显示可领取，未检测到完成状态，签到可能失败")
            raise Exception("未检测到每日签到完成状态，可能页面结构已变更或触发了人机验证")

        current_points, earned = self._log_points(start_points)
        logger.info(f"用户 {user_label} 签到成功（每日签到模块检测到：{done_pattern}）")
        return {
            "status": "signed",
            "current_points": current_points,
            "earned": earned,
        }

    def _log_points(self, start_points: int) -> tuple[int | None, int | None]:
        user_label = self.ctx.config.display_name or self.ctx.config.rainyun_user
        try:
            current_points = self.ctx.api.get_user_points()
            earned = current_points - start_points
            logger.info(
                f"用户 {user_label} 当前剩余积分: {current_points} (本次获得 {earned} 分) | 约为 {current_points / self.ctx.config.points_to_cny_rate:.2f} 元"
            )
            return current_points, earned
        except Exception:
            logger.info(f"用户 {user_label} 无法通过 API 获取当前积分信息")
            return None, None
