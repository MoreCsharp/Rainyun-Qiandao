"""浏览器会话封装。"""

import logging
import os
import tempfile
from dataclasses import dataclass

import ddddocr
from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.chrome.webdriver import WebDriver
from selenium.webdriver.support.wait import WebDriverWait

from rainyun.api.client import RainyunAPI
from rainyun.config import Config

logger = logging.getLogger(__name__)

# 兜底 UA：headless 的默认 UA 含 HeadlessChrome，会被 cap 服务端在 challenge 阶段直接 403
_DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"
)


@dataclass
class RuntimeContext:
    driver: WebDriver
    wait: WebDriverWait
    ocr: ddddocr.DdddOcr
    det: ddddocr.DdddOcr
    temp_dir: str
    api: RainyunAPI
    config: Config


class BrowserSession:
    def __init__(self, config: Config, debug: bool, linux: bool) -> None:
        self.config = config
        self.debug = debug
        self.linux = linux
        self.driver = None
        self.wait = None
        self.temp_dir = None

    def start(self) -> tuple[WebDriver, WebDriverWait, str]:
        driver = self._init_selenium()
        self._apply_automation_hardening(driver)
        self._apply_stealth(driver)
        wait = WebDriverWait(driver, self.config.timeout)
        temp_dir = tempfile.mkdtemp(prefix="rainyun-")
        self.driver = driver
        self.wait = wait
        self.temp_dir = temp_dir
        return driver, wait, temp_dir

    def close(self) -> None:
        if not self.driver:
            return
        try:
            self.driver.quit()
        except Exception:
            pass

    def _init_selenium(self) -> WebDriver:
        ops = Options()
        ops.add_argument("--no-sandbox")
        # 去掉 navigator.webdriver 等自动化开关痕迹；cap 检测里 webdriver 既不能为 true
        # 也不能是 undefined，必须是有值的 false，故同时关闭 enable-automation
        ops.add_argument("--disable-blink-features=AutomationControlled")
        ops.add_experimental_option("excludeSwitches", ["enable-automation"])
        ops.add_experimental_option("useAutomationExtension", False)
        # 固定窗口尺寸，避免 outerHeight 超出 screen.height 触发 window_exceeds_screen
        ops.add_argument("--window-size=1440,900")
        if self.debug:
            ops.add_experimental_option("detach", True)
        if self.linux:
            ops.add_argument("--headless")
            ops.add_argument("--disable-gpu")
            ops.add_argument("--disable-dev-shm-usage")
            # 低配模式：适用于 1核1G 小鸡
            if self.config.chrome_low_memory:
                user = self.config.display_name or self.config.rainyun_user
                prefix = f"用户 {user} " if user else ""
                logger.info(f"{prefix}启用 Chrome 低内存模式")
                # 注意：--single-process 在 Docker 容器中容易导致崩溃，不使用
                ops.add_argument("--disable-extensions")
                ops.add_argument("--disable-background-networking")
                ops.add_argument("--disable-sync")
                ops.add_argument("--disable-translate")
                ops.add_argument("--disable-default-apps")
                ops.add_argument("--no-first-run")
                ops.add_argument("--disable-software-rasterizer")
                ops.add_argument("--js-flags=--max-old-space-size=256")
            # 设置 Chromium 二进制路径（支持 ARM 和 AMD64）
            if self.config.chrome_bin and os.path.exists(self.config.chrome_bin):
                ops.binary_location = self.config.chrome_bin
            # 容器环境使用系统 chromedriver
            driver_path = self.config.chromedriver_path
            if not os.path.exists(driver_path):
                candidates = [
                    "/usr/bin/chromedriver",
                    "/usr/local/bin/chromedriver",
                    "/usr/lib/chromium/chromedriver",
                    "/usr/lib/chromium-browser/chromedriver",
                ]
                for candidate in candidates:
                    if os.path.exists(candidate):
                        driver_path = candidate
                        break
            if os.path.exists(driver_path):
                return webdriver.Chrome(service=Service(driver_path), options=ops)
            # 容器里找不到系统驱动时退回 Selenium Manager，避免硬编码相对路径直接报
            # NoSuchDriverException: The path is not a valid file: ./chromedriver
            logger.warning("未找到系统 chromedriver，回退 Selenium Manager 自动匹配")
            return webdriver.Chrome(options=ops)
        driver_path = self.config.chromedriver_path
        if driver_path and os.path.exists(driver_path):
            return webdriver.Chrome(service=Service(driver_path), options=ops)
        # 未配置驱动路径时交给 Selenium Manager 自动匹配（本机 / 开发环境）
        return webdriver.Chrome(options=ops)

    def _apply_automation_hardening(self, driver: WebDriver) -> None:
        """在 CDP 网络层覆盖 UA 并补齐 webdriver 标志。

        cap 服务端会按 User-Agent 判环境：headless 默认 UA 含 ``HeadlessChrome``，
        连 ``/challenge`` 都会被 403 拒掉。JS 层改 ``navigator.userAgent`` 不影响
        实际请求头，必须用 ``Network.setUserAgentOverride``。
        """

        ua = self._resolve_user_agent(driver)
        try:
            driver.execute_cdp_cmd("Network.enable", {})
            driver.execute_cdp_cmd(
                "Network.setUserAgentOverride",
                {"userAgent": ua, "acceptLanguage": "zh-CN,zh;q=0.9", "platform": "Win32"},
            )
            logger.debug("已应用网络层 UA 覆盖: %s", ua)
        except Exception as exc:
            logger.warning("网络层 UA 覆盖失败，cap 人机验证可能直接失败: %s", exc)

        # webdriver 必须为 false（不能缺失），这里只做兜底，正常情况下
        # --disable-blink-features=AutomationControlled 已使其为 false
        try:
            driver.execute_cdp_cmd(
                "Page.addScriptToEvaluateOnNewDocument",
                {
                    "source": (
                        "try{"
                        "if(navigator.webdriver!==false){"
                        "Object.defineProperty(Navigator.prototype,'webdriver',"
                        "{get:function(){return false},configurable:true});"
                        "}"
                        "}catch(e){}"
                    )
                },
            )
        except Exception as exc:
            logger.debug("webdriver 标志兜底失败: %s", exc)

    def _resolve_user_agent(self, driver: WebDriver) -> str:
        major = "140"
        try:
            raw = driver.capabilities.get("browserVersion") or ""
            digits = "".join(ch for ch in str(raw).split(".")[0] if ch.isdigit())
            if digits:
                major = digits
        except Exception:
            pass
        return _DESKTOP_UA.format(major=major)

    def _apply_stealth(self, driver: WebDriver) -> None:
        """注入 stealth.min.js。

        注意：cap-widget 的 instrumentation 探针会硬拦 stealth 补丁
        （``stealth_patches`` 门禁：iframe contentWindow 代理 + chrome.runtime 伪造），
        因而开启 CAP 自动求解时必须跳过注入，否则人机验证必然失败。
        """

        if getattr(self.config, "cap_solver_enabled", True) and getattr(
            self.config, "cap_solver_stealth_off", True
        ):
            logger.info("CAP 自动验证已启用，跳过 stealth.min.js 注入（避免触发 stealth_patches 检测）")
            return
        path = "stealth.min.js"
        if not os.path.exists(path):
            logger.debug("未找到 stealth.min.js，跳过注入")
            return
        with open(path, mode="r", encoding="utf-8") as f:
            js = f.read()
        driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": js})
