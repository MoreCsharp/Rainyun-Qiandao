"""页面定位符。"""

from selenium.webdriver.common.by import By

# 定位符常量化 (让维护更简单)
XPATH_CONFIG = {
    "LOGIN_BTN": "//button[@type='submit' and contains(., '登') and contains(., '录')]",
    # 新版“每日签到”独立按钮卡片（2026-11 改版：button.card-header.daily-check-in-task）
    "SIGN_IN_TASK_BTN": "//button[contains(@class, 'daily-check-in-task')]",
    "SIGN_IN_TASK_BADGE": "//button[contains(@class, 'daily-check-in-task')]//span[contains(@class, 'badge')]",
    # 新版“每日签到”二选一弹窗
    "SIGN_IN_MODAL_REWARDS": "//div[contains(@class, 'daily-check-in__rewards')]",
    "SIGN_IN_MODAL_REWARD_BTN": "//button[contains(@class, 'daily-check-in__reward')]",
    "SIGN_IN_MODAL_TITLE": "//h4[contains(@class, 'daily-check-in__title')]",
    "SIGN_IN_MODAL_STATUS": "//p[contains(@class, 'daily-check-in__status')]",
    # 2026-12 改版：签到前置条件由父组件 bindTip 下发，弹窗标题直接变成
    # “签到前请先绑定手机号 / 微信”，两颗奖励按钮同时 disabled
    "SIGN_IN_MODAL_BIND_TIP": "//*[contains(@class, 'daily-check-in__title') or contains(@class, 'daily-check-in__status')][contains(normalize-space(.), '签到前请先绑定')]",
    "SIGN_IN_TASK_BADGE_BIND": "//button[contains(@class, 'daily-check-in-task')]//span[contains(@class, 'badge') and contains(normalize-space(.), '需绑定')]",
    # 兼容新旧版“每日签到”卡片根节点与头部（新版为 button.card-header，旧版为 div.card-header）
    "SIGN_IN_CARD": "//div[contains(@class, 'card') and .//*[self::div or self::button][contains(@class, 'card-header') and .//span[contains(normalize-space(.), '每日签到')]]]",
    "SIGN_IN_HEADER": "//*[self::div or self::button][contains(@class, 'card-header') and .//span[contains(normalize-space(.), '每日签到')]]",
    # 旧版“每日签到”按钮：兼容 a/button 标签与常见文案变体
    "SIGN_IN_BTN": "//div[contains(@class, 'card-header') and .//span[contains(normalize-space(.), '每日签到')]]//*[self::a or self::button][contains(normalize-space(.), '领取奖励') or contains(normalize-space(.), '去完成') or contains(normalize-space(.), '去签到')]",
    # 验证码相关定位符统一为 (By, selector) 结构，避免 ID/XPath 混用
    "CAPTCHA_SUBMIT": (By.XPATH, "//div[@id='tcStatus']/div[2]/div[2]/div/div"),
    "CAPTCHA_RELOAD": (By.ID, "reload"),
    "CAPTCHA_BG": (By.ID, "slideBg"),
    "CAPTCHA_OP": (By.ID, "tcOperation"),
    "CAPTCHA_IMG_INSTRUCTION": (By.XPATH, "//div[@id='instruction']//img"),
}
