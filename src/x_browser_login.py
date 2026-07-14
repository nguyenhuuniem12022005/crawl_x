import asyncio
import os
import sys
import time
from typing import Any

from dotenv import load_dotenv
from loguru import logger
from twscrape import API
import undetected_chromedriver as uc
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.common.keys import Keys

from src.account_pool import load_login_accounts_from_env, upsert_cookie_account, cookies_header

# Fix lỗi rác WinError 6 khi đóng trình duyệt trên Windows
uc.Chrome.__del__ = lambda self: None

def wait_and_fill(driver, by, selector, value, timeout=5, submit=False):
    try:
        element = WebDriverWait(driver, timeout).until(
            EC.presence_of_element_located((by, selector))
        )
        # Scroll to element to ensure it's visible
        driver.execute_script("arguments[0].scrollIntoView(true);", element)
        time.sleep(0.5)
        element.clear()
        
        # Gõ từng phím để mô phỏng người thật, giúp React nhận diện onChange
        for char in value:
            element.send_keys(char)
            time.sleep(0.05)
            
        time.sleep(0.5)
        
        if submit:
            element.send_keys(Keys.ENTER)
            
        return True
    except Exception as e:
        return False

async def main():
    load_dotenv()
    api = API()
    
    login_accounts = load_login_accounts_from_env()
    if not login_accounts:
        logger.error("Không tìm thấy tài khoản nào dạng X_ACCOUNT_... trong .env.")
        sys.exit(1)

    logger.info(f"Phát hiện {len(login_accounts)} tài khoản cần login.")

    for pool_name, (username, password, email, email_password) in login_accounts.items():
        logger.info(f"Đang mở trình duyệt cho tài khoản: {username} ...")
        
        options = uc.ChromeOptions()
        try:
            driver = uc.Chrome(options=options)
            driver.get("https://x.com/i/flow/login")
            
            logger.info("Vui lòng đợi 3-5 giây để hệ thống tự động điền thông tin...")
            time.sleep(5) # Đợi trang web render xong giao diện React
            
            # 1. Điền Username (Lấy input đầu tiên hiển thị trên màn hình)
            if wait_and_fill(driver, By.CSS_SELECTOR, "input", username, timeout=10, submit=True):
                logger.info("Đã điền Username. Đang chờ mật khẩu...")
                time.sleep(3)
                
                # 2. Điền Password (Lấy input có type="password")
                if wait_and_fill(driver, By.CSS_SELECTOR, "input[type='password']", password, timeout=10, submit=True):
                    logger.info("Đã điền Password. Chờ phản hồi từ hệ thống...")
            else:
                logger.warning("Giao diện X đã thay đổi, không thể tự điền. Vui lòng điền tay!")

            logger.info("Đang chờ xác thực Cookie. Vui lòng giải Captcha/2FA (nếu có)...")
            
            success = False
            for _ in range(150): # Chờ tối đa 5 phút
                cookies = driver.get_cookies()
                auth_token = next((c['value'] for c in cookies if c['name'] == 'auth_token'), None)
                ct0 = next((c['value'] for c in cookies if c['name'] == 'ct0'), None)
                
                if auth_token and ct0:
                    logger.success(f"Đã bắt được Cookie cho {username}!")
                    cookie_str = cookies_header(auth_token, ct0)
                    await upsert_cookie_account(api, username, cookie_str)
                    logger.success(f"Đã lưu thành công phiên đăng nhập vào database.")
                    success = True
                    break
                    
                time.sleep(2)
                
            if not success:
                logger.error(f"Hết thời gian chờ cho {username}. Không tìm thấy Cookie.")
                
        except Exception as e:
            logger.error(f"Lỗi khi xử lý {username}: {e}")
        finally:
            try:
                driver.quit()
            except:
                pass

if __name__ == "__main__":
    asyncio.run(main())
