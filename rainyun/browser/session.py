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

# Linux 容器内 Worker 的 navigator.platform 不会继承 CDP 的 platform 覆盖，
# 主页面必须伪装成与宿主一致的 Linux 平台，否则 worker_mismatch 门禁拒绝。
_LINUX_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"
)

# 注入到每个新文档（含 iframe）的 cap instrumentation 对抗脚本。
# cap 的 challenge 会在隐藏 iframe 中运行一段环境探针，命中任一自动化特征即
# 上报 instr_blocked。这里消除这些特征：无焦点 headless 窗口、cdc_/$cdc_ 前缀的
# ChromeDriver 注入变量、navigator.webdriver 以及已知的 WebDriver 遗留属性。
_CAP_HARDENING_JS = """
(function(){
  try{
    if(navigator.webdriver!==false){
      Object.defineProperty(Navigator.prototype,'webdriver',{get:function(){return false},configurable:true});
    }
    if(Object.prototype.hasOwnProperty.call(navigator,'webdriver')){
      try{delete navigator.webdriver;}catch(e){}
    }
  }catch(e){}
  try{
    Object.defineProperty(Document.prototype,'hasFocus',{value:function(){return false;},writable:true,configurable:true});
  }catch(e){}
  try{
    var SEED=650084058,P=16777619;
    var H=function(s){
      var v=SEED>>>0;
      for(var i=0;i<s.length;i++){v=(v^s.charCodeAt(i))>>>0;v=Math.imul(v,P)>>>0;}
      return v;
    };
    var A=[3694401681,3574923183,544610991];
    var SUFFIX=[3805553083,1256124123,2339688778];
    var NAV=[2557437794,2443663390,3972573235,3968850142,2381321729,2535503856,2527715545,1675761673,1444132385,728500616,2691250626,109954027,458967841,3323093615,292223704,1224495402,3612176318];
    var DOC=[960410062,3333203390,2470484495,1610401551,3431757588,255439258,1902372930,2935795665,1753226443,3390923747,3845675677,19645503];
    var WIN=[4088338935,2792098707,559508947,724283566,3903690135,846926389,264251633,276474424,2876608267,148199847,1648508352,1884159488,3108759700,1147639340,930282017,45348809,3421297565,3048084475,1532854471,3742327992,728717689,1997707723,2790071556,409949189,1903658757,4262054101,4081171855,2307832494,4292002636,3762004457,2319281754,393456509,2374763160,1919831251,2960756027,2214812264,413917498,3347211638,187736210,3754700909,4249093096,1769263906,3798650461,4147633066,4240585324,2350102091,270304391,4121198118,1810973461,3510919781,2448940564,2402622594];
    var scan=function(o,isWin,targets){
      var names;
      try{names=Object.getOwnPropertyNames(o);}catch(e){return;}
      for(var i=0;i<names.length;i++){
        var n=names[i],hit=false;
        if(isWin){
          for(var k=4;k<=5;k++){if(n.length>=k&&A.indexOf(H(n.slice(0,k)))!==-1){hit=true;break;}}
          if(!hit){var z=n.lastIndexOf('_');if(z>3&&z<n.length-1&&SUFFIX.indexOf(H(n.slice(z+1)))!==-1)hit=true;}
        }
        if(!hit&&targets.indexOf(H(n))!==-1)hit=true;
        if(hit){try{delete o[n];}catch(e){}}
      }
    };
    scan(window,true,WIN);
    scan(navigator,false,NAV);
    scan(document,false,DOC);
  }catch(e){}
  try{
    var html=document.documentElement;
    if(html){
      var ATTR=[3737696046,2557437794,2129243108];
      var attrs=html.getAttributeNames();
      for(var i=0;i<attrs.length;i++){
        var toks=String(attrs[i]).toLowerCase().split(/[^a-z]+/);
        for(var j=0;j<toks.length;j++){
          if(toks[j]&&ATTR.indexOf(H(toks[j]))!==-1){try{html.removeAttribute(attrs[i]);}catch(e){}break;}
        }
      }
    }
  }catch(e){}
  try{if(typeof window.exposedFn!=='undefined'){delete window.exposedFn;}}catch(e){}
  try{
    if(window.process&&(window.process.type||(window.process.versions&&window.process.versions.electron))){
      delete window.process;
    }
  }catch(e){}
})();
"""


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

        覆盖 UA 时必须同时给出 ``userAgentMetadata``（UA-CH 的 brands /
        fullVersionList / platform 等）。只传 userAgent 会把
        ``navigator.userAgentData.brands`` 清空，cap 的 instrumentation 探针会
        记录 ``ua_hints_blank``，服务端据此返回 ``Blocked by instrumentation``。

        有两个字段 Worker 不继承 CDP 覆盖、始终取宿主原生值：

        * ``platform``：主页面伪装 Win32 时，Linux 容器里 Worker 仍报
          ``Linux x86_64``，触发 ``worker_mismatch``。因此 Linux 下整条 UA
          与 UA-CH platform 都按 Linux 配置，Windows 下保持 Win32。
        * ``languages``：CDP 的 acceptLanguage 只影响主页面，Worker 取系统
          默认值。这里干脆不传 ``acceptLanguage``，两端都保持原生语言列表。
        """

        major, full_version = self._resolve_browser_version(driver)
        if self.linux:
            ua = _LINUX_UA.format(major=major)
            nav_platform = "Linux x86_64"
            meta_platform = "Linux"
            meta_platform_version = ""
        else:
            ua = _DESKTOP_UA.format(major=major)
            nav_platform = "Win32"
            meta_platform = "Windows"
            meta_platform_version = "15.0.0"
        user_agent_metadata = {
            "brands": [
                {"brand": "Chromium", "version": major},
                {"brand": "Not.A/Brand", "version": "24"},
                {"brand": "Google Chrome", "version": major},
            ],
            "fullVersionList": [
                {"brand": "Chromium", "version": full_version},
                {"brand": "Not.A/Brand", "version": "24.0.0.0"},
                {"brand": "Google Chrome", "version": full_version},
            ],
            "platform": meta_platform,
            "platformVersion": meta_platform_version,
            "architecture": "x86",
            "model": "",
            "mobile": False,
            "bitness": "64",
            "wow64": False,
        }
        try:
            driver.execute_cdp_cmd("Network.enable", {})
            driver.execute_cdp_cmd(
                "Network.setUserAgentOverride",
                {
                    "userAgent": ua,
                    "platform": nav_platform,
                    "userAgentMetadata": user_agent_metadata,
                },
            )
            logger.debug("已应用网络层 UA 覆盖: %s", ua)
        except Exception as exc:
            logger.warning("网络层 UA 覆盖失败，cap 人机验证可能直接失败: %s", exc)

        # headless 默认 screen 为 800x600，而窗口是 1440x900，cap 会判
        # window_exceeds_screen。用设备指标覆盖把 screen/viewport 对齐，
        # 与 --window-size=1440,900 保持一致。
        try:
            driver.execute_cdp_cmd(
                "Emulation.setDeviceMetricsOverride",
                {
                    "width": 1440,
                    "height": 813,
                    "deviceScaleFactor": 1,
                    "mobile": False,
                    "screenWidth": 1920,
                    "screenHeight": 1080,
                },
            )
        except Exception as exc:
            logger.warning("设备指标覆盖失败，cap 人机验证可能失败: %s", exc)

        # 注入 cap instrumentation 对抗脚本：webdriver 必须为 false（不能缺失），
        # 同时清理 headless 无焦点窗口签名与 ChromeDriver 残留变量
        try:
            driver.execute_cdp_cmd(
                "Page.addScriptToEvaluateOnNewDocument",
                {"source": _CAP_HARDENING_JS},
            )
        except Exception as exc:
            logger.warning("cap 环境对抗脚本注入失败: %s", exc)

    def _resolve_user_agent(self, driver: WebDriver) -> str:
        major, _ = self._resolve_browser_version(driver)
        if self.linux:
            return _LINUX_UA.format(major=major)
        return _DESKTOP_UA.format(major=major)

    def _resolve_browser_version(self, driver: WebDriver) -> tuple[str, str]:
        """返回 (major, full_version)，解析失败时回退到 140。"""
        major, full_version = "140", "140.0.0.0"
        try:
            raw = str(driver.capabilities.get("browserVersion") or "").strip()
            parts = raw.split(".")
            if parts and parts[0].isdigit():
                major = parts[0]
                if all(part.isdigit() for part in parts) and 1 <= len(parts) <= 4:
                    full_version = raw
                else:
                    full_version = f"{major}.0.0.0"
        except Exception:
            pass
        return major, full_version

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
