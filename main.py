import argparse
import json
import logging
import re
import socket
import sys
import time
import threading
from dataclasses import dataclass, field
from datetime import datetime
from http.server import HTTPServer, BaseHTTPRequestHandler
from threading import Thread
from typing import Optional

from playwright.sync_api import sync_playwright, Page

# ============================================================
# АРГУМЕНТЫ
# ============================================================
def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Установка лимитов на корпоративные карты Альфа-Бизнес")
    p.add_argument("--config",    default="holders_config.json", help="Путь к конфигу")
    p.add_argument("--port",      type=int, default=8888,        help="Порт SMS-сервера")
    p.add_argument("--host",      default="0.0.0.0",             help="Хост SMS-сервера")
    p.add_argument("--debug",     action="store_true",           help="Подробные логи")
    p.add_argument("--headless",  action="store_true",           help="Браузер без интерфейса")
    p.add_argument("--sms-token", default="",                    help="Секретный токен для SMS-вебхука")
    return p.parse_args()

ARGS = parse_args()

# ============================================================
# ЛОГИРОВАНИЕ
# ============================================================
LOG_FILE = "sms_log.txt"

logging.basicConfig(
    level=logging.DEBUG if ARGS.debug else logging.INFO,
    format="  %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
    ],
)
log = logging.getLogger(__name__)

# ============================================================
# КОНФИГ
# ============================================================
try:
    with open(ARGS.config, "r", encoding="utf-8") as f:
        CONFIG = json.load(f)
except FileNotFoundError:
    log.error(f"Файл конфига не найден: {ARGS.config}")
    sys.exit(1)
except json.JSONDecodeError as e:
    log.error(f"Ошибка парсинга конфига: {e}")
    sys.exit(1)

HOLDERS: list[str] = [h.upper() for h in CONFIG["holders"]]
LIMITS: dict      = CONFIG["limits"]
BASE              = "https://link.alfabank.ru"

# ============================================================
# КОНСТАНТЫ
# ============================================================
TOGGLE_ACTIVE_CLASS = "switch__checked_hbk30"

TIMEOUTS = {
    "sms_wait":       120,
    "sms_retry":       60,
    "sms_field_wait":  40,
    "limits_field":  10_000,   # мс, для page.wait_for_selector
    "navigation":    60_000,   # мс
}

LIMITS_URL_PATTERNS = [
    "{base}/cards/limits/{card_id}",
    "{base}/card/limits/{card_id}",
    "{base}/limits/{card_id}",
    "{base}/cards/card/{card_id}/limits",
]

SEARCH_SELECTORS = [
    'input[aria-label*="Ищите"]',
    'input[placeholder*="Поиск"]',
    '[data-test-id="card-dashboard__name-search"] input',
    'input[type="search"]',
]

CARD_ROW_SELECTORS = [
    '[data-test-id="card-dashboard__table-item"]',
    '[data-test-id*="card-item"]',
]

SMS_INPUT_SELECTORS = [
    'input[data-test-id*="sms"]',
    'input[data-test-id*="code"]',
    '[data-test-id*="confirmation"] input',
    'input[inputmode="numeric"]',
]

# ============================================================
# DATACLASSES
# ============================================================
@dataclass
class SmsRecord:
    time: str
    code: str
    text: str

@dataclass
class RunResults:
    ok:   list[str] = field(default_factory=list)
    fail: list[str] = field(default_factory=list)

# ============================================================
# SMS STATE
# ============================================================
class SmsState:
    """Потокобезопасное хранилище SMS-кода."""

    def __init__(self) -> None:
        self._lock    = threading.Lock()
        self._code:    Optional[str] = None
        self._received = False
        self.history:  list[SmsRecord] = []

    def set(self, code: str, raw_text: str) -> None:
        with self._lock:
            self._code     = code
            self._received = True
            now = datetime.now().strftime("%H:%M:%S")
            self.history.append(SmsRecord(now, code, raw_text[:80]))
            log.info(f"📱 SMS! Код: {code} | Текст: {raw_text[:50]}")

    def get_and_clear(self) -> Optional[str]:
        with self._lock:
            code           = self._code
            self._code     = None
            self._received = False
            return code

    def reset(self) -> None:
        with self._lock:
            self._code     = None
            self._received = False

    @property
    def received(self) -> bool:
        with self._lock:
            return self._received

SMS = SmsState()

# ============================================================
# SMS HTTP-СЕРВЕР
# ============================================================
class SMSHandler(BaseHTTPRequestHandler):
    TOKEN = ARGS.sms_token

    def do_POST(self) -> None:
        try:
            # Проверка токена (если задан)
            if self.TOKEN:
                auth = self.headers.get("X-SMS-Token", "")
                if auth != self.TOKEN:
                    self.send_response(403)
                    self.end_headers()
                    return

            length = int(self.headers.get("Content-Length", 0))
            body   = self.rfile.read(length).decode("utf-8")
            data   = json.loads(body)

            sms_text = data.get("content") or data.get("msg") or data.get("text") or ""

            m = re.search(r"(?:код|code)[:\s]*(\d{4,6})", sms_text, re.IGNORECASE)
            if not m:
                m = re.search(r"\b(\d{4,6})\b", sms_text)

            if m:
                SMS.set(m.group(1), sms_text)

            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok":true}')

        except Exception as e:
            log.debug(f"SMSHandler error: {e}")
            self.send_response(500)
            self.end_headers()

    def do_GET(self) -> None:
        if self.path in ("/check", "/"):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            resp = {
                "status":       "ok",
                "sms_received": SMS.received,
                "history_count": len(SMS.history),
                "time":         datetime.now().strftime("%H:%M:%S"),
            }
            self.wfile.write(json.dumps(resp, ensure_ascii=False).encode())
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, *_) -> None:
        pass


def start_sms_server() -> None:
    server = HTTPServer((ARGS.host, ARGS.port), SMSHandler)
    log.info(f"SMS-сервер запущен на {ARGS.host}:{ARGS.port}")
    server.serve_forever()

# ============================================================
# SMS HELPERS
# ============================================================
def wait_for_sms(timeout: int = TIMEOUTS["sms_wait"]) -> Optional[str]:
    if SMS.received:
        code = SMS.get_and_clear()
        log.info(f"✓ Код из буфера: {code}")
        return code

    log.info(f"⏳ Жду SMS (до {timeout} сек)...")
    start = time.time()
    while time.time() - start < timeout:
        if SMS.received:
            code    = SMS.get_and_clear()
            elapsed = int(time.time() - start)
            log.info(f"✓ Код: {code} (получен за {elapsed} сек)")
            return code
        time.sleep(0.5)

    log.warning(f"✗ SMS не получен за {timeout} сек")
    return None


def retry_sms(page: Page, max_retries: int = 2) -> Optional[str]:
    RETRY_BTN_TEXTS = ["Повторить", "Отправить", "ещё раз", "заново", "еще раз"]

    for attempt in range(1, max_retries + 1):
        log.info(f"🔄 Повторный запрос SMS ({attempt}/{max_retries})...")
        SMS.reset()

        sms_modal = page.locator('[data-test-id="sms-sing-module-modal"]')
        clicked   = False

        for text in RETRY_BTN_TEXTS:
            btn = sms_modal.locator(f'button:has-text("{text}")')
            if btn.count() > 0 and btn.first.is_visible():
                btn.first.click()
                clicked = True
                log.info(f"✓ Нажата кнопка «{text}»")
                time.sleep(2)
                break

        if not clicked:
            all_btns = sms_modal.locator("button")
            if all_btns.count() > 0 and all_btns.first.is_visible():
                try:
                    label = all_btns.first.inner_text()
                    all_btns.first.click()
                    log.info(f"✓ Нажата первая кнопка: «{label}»")
                    time.sleep(2)
                except Exception as e:
                    log.debug(f"retry_sms click error: {e}")

        code = wait_for_sms(timeout=TIMEOUTS["sms_retry"])
        if code:
            return code

    log.warning("✗ SMS не пришёл после повторных запросов")
    return None

# ============================================================
# UI HELPERS
# ============================================================
def fill_input(page: Page, test_id: str, value) -> bool:
    sel   = f'[data-test-id="{test_id}"]'
    field = page.locator(sel)

    if field.count() == 0 or not field.first.is_visible():
        log.warning(f"  ⚠ Поле не найдено: {test_id}")
        return False

    field.first.click(click_count=3)
    time.sleep(0.1)
    page.keyboard.press("Control+A")
    page.keyboard.press("Backspace")
    time.sleep(0.1)
    field.first.type(str(value).replace(" ", ""), delay=20)
    time.sleep(0.1)
    page.keyboard.press("Tab")
    time.sleep(0.2)
    log.info(f"  ✓ {test_id}: {value}")
    return True


def close_finish_modal(page: Page) -> None:
    for _ in range(15):
        finish = page.locator('[data-test-id="card-limits__finish-modal"]')
        if finish.count() > 0 and finish.first.is_visible():
            # Пробуем крестик, потом последнюю кнопку
            for sel in [
                '[data-test-id="card-limits__finish-modal"] [aria-label*="закрыть" i]',
            ]:
                btn = page.locator(sel)
                if btn.count() > 0 and btn.first.is_visible():
                    btn.first.click()
                    log.info("✓ Финальное окно закрыто")
                    time.sleep(2)
                    return

            close_btn = finish.locator("button").last
            if close_btn.is_visible():
                close_btn.click()
                log.info("✓ Финальное окно закрыто")
                time.sleep(2)
                return

        time.sleep(1)

    log.debug("Финальное окно не появилось — продолжаем")


def handle_sms(page: Page) -> bool:
    log.info("⏳ Жду поле ввода SMS-кода...")

    for _ in range(30):
        for sel in SMS_INPUT_SELECTORS:
            elem = page.locator(sel)
            if elem.count() > 0 and elem.first.is_visible():
                log.info("✓ Поле ввода найдено")

                code = wait_for_sms(timeout=TIMEOUTS["sms_field_wait"])
                if not code:
                    code = retry_sms(page)

                if code:
                    elem.first.fill(code)
                    log.info(f"✓ Введён код: {code}")
                else:
                    log.warning("⚠ Введи код вручную в браузере")
                    input("  Enter после ввода... ")

                time.sleep(1)

                # Подтверждение в модалке
                sms_modal = page.locator('[data-test-id="sms-sing-module-modal"]')
                if sms_modal.count() > 0:
                    last_btn = sms_modal.locator("button").last
                    if last_btn.is_visible():
                        last_btn.click()
                        log.info("✓ SMS подтверждён")

                time.sleep(4)
                page.wait_for_load_state("domcontentloaded")
                close_finish_modal(page)
                return True

        time.sleep(1)

    log.error("✗ Поле ввода SMS-кода не найдено")
    return False

# ============================================================
# ПОИСК КАРТЫ
# ============================================================
def _search_card_by_name(page: Page, holder_name: str) -> None:
    """Вводит фамилию в поисковую строку (если она есть на странице)."""
    last_name = holder_name.split()[0]

    for sel in SEARCH_SELECTORS:
        elem = page.locator(sel)
        if elem.count() > 0 and elem.first.is_visible():
            log.debug(f"Поле поиска найдено: {sel}")
            elem.first.click(click_count=3)
            page.keyboard.press("Backspace")
            time.sleep(0.3)
            elem.first.type(last_name, delay=80)
            time.sleep(2)
            return

    log.debug("Поле поиска не найдено — ищу без фильтра")

def _extract_card_id_from_url(url: str) -> Optional[str]:
    patterns = [
        r"/(?:card|cards|limits)/(\d+)",
        r"[?&]cardId=(\d+)",
        r"/(\d+)/limits",
        r"/(\d{5,})",          # любой длинный числовой сегмент
    ]
    for pat in patterns:
        m = re.search(pat, url)
        if m:
            return m.group(1)
    return None

def _show_all_cards_on_page(page: Page) -> None:
    """Показывает все карты на странице для отладки."""
    log.info("  📋 Все карты на странице:")

    for selector in CARD_ROW_SELECTORS:
        rows = page.locator(selector)
        count = rows.count()
        if count > 0:
            log.info(f"    Найдено строк по селектору '{selector}': {count}")
            for i in range(min(count, 10)):  # Показываем первые 10
                try:
                    text = rows.nth(i).inner_text()
                    # Очищаем текст от лишних пробелов
                    text = ' '.join(text.split())
                    log.info(f"      [{i}] {text[:100]}")
                except Exception as e:
                    log.debug(f"        Ошибка чтения строки {i}: {e}")
            return

    # Если не нашли по основным селекторам, ищем все возможные карточки
    all_cards = page.locator('[class*="card"], [class*="row"]').first
    if all_cards.count() > 0:
        log.info(f"    Найдено элементов с 'card' в классе: {all_cards.count()}")



def get_card_id(page: Page, holder_name: str) -> Optional[str]:
    log.info(f"🔍 Ищу карту: {holder_name}")

    # Ждем загрузки таблицы
    time.sleep(2)

    # Показываем что есть на странице ДО поиска
    _show_all_cards_on_page(page)

    # Пробуем найти поле поиска и фильтруем
    _search_card_by_name(page, holder_name)

    # Разбиваем ФИО на части для поиска
    name_parts = [p.upper().strip() for p in holder_name.split() if len(p.strip()) > 2]
    if not name_parts:
        log.error("  ✗ Не удалось разобрать ФИО")
        return None

    log.info(f"  🔍 Ищу по частям: {name_parts}")

    # Перебираем известные селекторы строк
    for selector in CARD_ROW_SELECTORS:
        rows = page.locator(selector)
        count = rows.count()

        if count == 0:
            log.debug(f"  Селектор '{selector}' не дал результатов")
            continue

        log.info(f"  ✓ Найдено {count} строк по селектору: {selector}")

        # Ищем совпадение
        for i in range(count):
            try:
                elem = rows.nth(i)
                text = elem.inner_text().upper()
                # Очищаем от лишних пробелов
                text_clean = ' '.join(text.split())

                # Считаем сколько частей имени найдено
                matches = sum(1 for part in name_parts if part in text)
                match_percent = matches / len(name_parts) * 100

                log.debug(f"    Строка [{i}]: {text_clean[:80]}... (совпадение: {match_percent:.0f}%)")

                # Если найдено хотя бы 2 части имени или 100% совпадение
                if matches >= 2 or (matches == 1 and len(name_parts) == 1):
                    log.info(f"  ✓ Строка совпала ({match_percent:.0f}%): {text_clean[:60]}")

                    # Кликаем на строку
                    try:
                        elem.click()
                        log.info("  ✓ Клик по строке выполнен")
                    except Exception as e:
                        log.warning(f"  ⚠ Не удалось кликнуть: {e}")
                        # Пробуем кликнуть на первую ссылку в строке
                        try:
                            elem.locator('a').first.click()
                            log.info("  ✓ Клик по ссылке в строке")
                        except:
                            pass

                    # Ждём навигации
                    try:
                        page.wait_for_load_state("domcontentloaded", timeout=TIMEOUTS["navigation"])
                    except Exception:
                        pass
                    time.sleep(2)

                    # Пробуем извлечь card_id
                    card_id = _extract_card_id_from_url(page.url)
                    if card_id:
                        log.info(f"  ✓ card_id извлечён из URL: {card_id}")
                        return card_id

                    # Если не извлекли из URL, ищем в href
                    log.warning(f"  ⚠ Не удалось извлечь card_id из URL: {page.url}")
                    # Возвращаемся назад
                    try:
                        page.go_back()
                        page.wait_for_load_state("domcontentloaded", timeout=10000)
                    except:
                        pass
                    time.sleep(1)

            except Exception as e:
                log.debug(f"  Ошибка при обработке строки {i}: {e}")
                continue

    # Запасной вариант — ищем ссылки с числовым ID
    log.info("  🔍 Запасной вариант: поиск по ссылкам...")
    links = page.locator('a[href*="card"], a[href*="limits"]')
    log.debug(f"    Найдено ссылок: {links.count()}")

    for i in range(links.count()):
        try:
            link = links.nth(i)
            text = link.inner_text().upper()
            href = link.get_attribute("href") or ""

            # Проверяем совпадение с именем
            if any(part in text for part in name_parts):
                card_id = _extract_card_id_from_url(href)
                if card_id:
                    log.info(f"  ✓ Карта найдена по ссылке, card_id: {card_id}")
                    try:
                        link.click()
                        time.sleep(2)
                        return card_id
                    except Exception as e:
                        log.warning(f"  ⚠ Не удалось кликнуть по ссылке: {e}")
                        return card_id  # Возвращаем ID даже если не кликнули

        except Exception as e:
            log.debug(f"  Ошибка при обработке ссылки {i}: {e}")

    # Если не нашли — делаем скриншот для отладки
    log.error(f"  ✗ Карта не найдена для: {holder_name}")
    try:
        safe_name = "".join(c for c in holder_name if c.isalnum() or c in " _-")
        page.screenshot(path=f"debug_not_found_{safe_name[:30]}.png")
        log.info(f"  📸 Скриншот сохранен: debug_not_found_{safe_name[:30]}.png")
    except Exception as e:
        log.debug(f"  Не удалось сделать скриншот: {e}")

    return None

# ============================================================
# УСТАНОВКА ЛИМИТОВ
# ============================================================
def _navigate_to_limits(page: Page, card_id: str) -> bool:
    """Открывает страницу лимитов с повторными попытками и ожиданием полной загрузки."""
    TARGET_BTN = '[data-test-id="card-limits__settings-button"]'
    MAX_RETRIES = 2  # Количество повторных попыток

    for pattern in LIMITS_URL_PATTERNS:
        url = pattern.format(base=BASE, card_id=card_id)
        log.debug(f"Пробую URL: {url}")

        for attempt in range(MAX_RETRIES + 1):
            try:
                # 1. Переход на страницу
                page.goto(url, wait_until="domcontentloaded", timeout=TIMEOUTS["navigation"])

                # 2. Ждём появления кнопки настроек (главный признак готовности страницы)
                # Увеличиваем таймаут до 20 сек, чтобы SPA успел отрисовать интерфейс
                page.wait_for_selector(TARGET_BTN, timeout=20000)

                # 3. Проверяем, что кнопка действительно видна
                if page.locator(TARGET_BTN).first.is_visible():
                    log.info(f"✓ Страница лимитов полностью загружена: {url}")
                    return True
                else:
                    raise Exception("Кнопка настроек найдена в DOM, но не видна на экране")

            except Exception as e:
                log.debug(f"Попытка {attempt + 1}/{MAX_RETRIES + 1} не удалась: {e}")

                if attempt < MAX_RETRIES:
                    log.info(f" Страница ещё грузится или временно недоступна, повторяю через 2 сек...")
                    time.sleep(2)
                    # Принудительная перезагрузка помогает сбросить "зависший" лоадер
                    page.reload(wait_until="domcontentloaded", timeout=TIMEOUTS["navigation"])
                else:
                    log.debug(f"Все попытки для {url} исчерпаны, пробую следующий паттерн...")
                    break  # Переходим к следующему URL-шаблону

    log.error("✗ Не удалось загрузить страницу лимитов после всех попыток")
    return False


def _disable_forbid_toggle(page: Page) -> bool:
    """Выключает тумблер 'Запретить все операции', если он включён."""

    # Ищем текст "Запретить все операции"
    forbid_text = page.locator('span:has-text("Запретить все операции"), div:has-text("Запретить все операции")')

    if forbid_text.count() == 0:
        log.debug("Тумблер 'Запретить все операции' не найден — пропускаем")
        return True  # не критично, продолжаем

    log.info("🔍 Ищу тумблер 'Запретить все операции'...")

    # Пробуем разные способы найти и выключить тумблер
    toggle_clicked = False

    # Способ 1: Ищем label рядом с текстом
    try:
        label = page.locator('label:has(span:has-text("Запретить все операции")), label:has(div:has-text("Запретить все операции"))').first
        if label.is_visible():
            # Проверяем, включен ли тумблер
            class_attr = label.get_attribute("class") or ""
            aria_checked = label.get_attribute("aria-checked")

            is_checked = (aria_checked == "true") or ("switch__checked" in class_attr)

            if is_checked:
                log.info("  Тумблер включен — выключаю...")
                # Кликаем на сам label
                label.click(force=True)
                time.sleep(1)
                toggle_clicked = True
                log.info("✓ Тумблер 'Запретить все операции' выключен (способ 1)")
            else:
                log.debug("  Тумблер уже выключен")
                toggle_clicked = True
    except Exception as e:
        log.debug(f"  Способ 1 не сработал: {e}")

    # Способ 2: Ищем toggle по data-test-id
    if not toggle_clicked:
        try:
            toggle = page.locator('[data-test-id*="forbid"], [data-test-id*="block-all"]').first
            if toggle.is_visible():
                toggle.click(force=True)
                time.sleep(1)
                toggle_clicked = True
                log.info("✓ Тумблер 'Запретить все операции' выключен (способ 2)")
        except Exception as e:
            log.debug(f"  Способ 2 не сработал: {e}")

    # Способ 3: Ищем рядом с текстом через XPath
    if not toggle_clicked:
        try:
            # Находим элемент с текстом и ищем label-родителя
            text_elem = page.locator('text="Запретить все операции"').first
            if text_elem.is_visible():
                # Ищем label в пределах родительского контейнера
                parent = text_elem.locator("xpath=ancestor::div[contains(@class, 'limits') or contains(@class, 'card')]//label").first
                if parent.is_visible():
                    parent.click(force=True)
                    time.sleep(1)
                    toggle_clicked = True
                    log.info("✓ Тумблер 'Запретить все операции' выключен (способ 3)")
        except Exception as e:
            log.debug(f"  Способ 3 не сработал: {e}")

    # Способ 4: Кликаем на сам переключатель (зеленый кружок)
    if not toggle_clicked:
        try:
            # Ищем switch компонент рядом с текстом
            switch = page.locator('.switch__component_hbk30, [class*="switch__"]').first
            if switch.is_visible():
                # Проверяем состояние
                class_attr = switch.get_attribute("class") or ""
                if "switch__checked" in class_attr:
                    switch.click(force=True)
                    time.sleep(1)
                    toggle_clicked = True
                    log.info("✓ Тумблер 'Запретить все операции' выключен (способ 4)")
                else:
                    log.debug("  Тумблер уже выключен")
                    toggle_clicked = True
        except Exception as e:
            log.debug(f"  Способ 4 не сработал: {e}")

    if not toggle_clicked:
        log.warning("⚠ Не удалось выключить тумблер 'Запретить все операции' — продолжаем без него")
        # Делаем скриншот для отладки
        try:
            page.screenshot(path="debug_toggle.png")
            log.info("  📸 Скриншот сохранен: debug_toggle.png")
        except:
            pass
        return False

    time.sleep(2)  # Ждем применения изменения
    return True


def _fill_limit_fields(page: Page) -> bool:
    """Заполняет поля лимитов из конфига."""
    try:
        page.wait_for_selector(
            '[data-test-id="card-limits__input-outlayLimitDay"]',
            timeout=TIMEOUTS["limits_field"],
        )
    except Exception:
        log.error("✗ Поля лимитов не появились")
        return False

    results = [
        fill_input(page, "card-limits__input-outlayLimitDay",          LIMITS["all_operations"]["day"]),
        fill_input(page, "card-limits__input-outlayLimitMonth",        LIMITS["all_operations"]["month"]),
        fill_input(page, "card-limits__input-withdrawalMoneyLimitDay", LIMITS["cash_withdrawal"]["day"]),
        fill_input(page, "card-limits__input-withdrawalMoneyLimitMonth", LIMITS["cash_withdrawal"]["month"]),
    ]

    return all(results)

def _enable_last_toggles(page: Page, count: int = 2) -> None:
    """Включает тумблер 'Все покупки' (второй включится автоматически)."""

    # Достаточно включить только "Все покупки" - второй включится сам
    sections_to_enable = [
        ("Все покупки", "Запретить все покупки"),
    ]

    for section_name, toggle_text in sections_to_enable:
        try:
            # Ищем тумблер по тексту "Запретить все покупки"
            toggle_found = False

            # Способ 1: Ищем label с текстом
            for try_text in [toggle_text, section_name]:
                try:
                    elements = page.locator(f'text="{try_text}"')
                    if elements.count() > 0:
                        # Проверяем соседние элементы на наличие toggle
                        for i in range(elements.count()):
                            elem = elements.nth(i)
                            if elem.is_visible():
                                # Ищем toggle рядом (в том же блоке)
                                parent = elem.locator("xpath=ancestor::*[contains(@class, 'card') or contains(@class, 'block')][1]")
                                if parent.count() > 0:
                                    # Ищем input или label с toggle
                                    toggle = parent.locator('input[type="checkbox"], label[class*="switch"], [role="switch"]').first
                                    if toggle.is_visible():
                                        toggle_found = True

                                        # Проверяем состояние
                                        is_checked = False
                                        try:
                                            if toggle.get_attribute("aria-checked") == "true":
                                                is_checked = True
                                            elif "checked" in (toggle.get_attribute("class") or ""):
                                                is_checked = True
                                            elif toggle.element_handle().query_selector("input"):
                                                is_checked = toggle.locator("input").first.is_checked()
                                        except:
                                            pass

                                        if not is_checked:
                                            toggle.click()
                                            time.sleep(1)
                                            log.info(f"  ✓ Включён: {toggle_text}")
                                        else:
                                            log.debug(f"  ✓ {toggle_text} уже включён")

                                        break
                            if toggle_found:
                                break
                    if toggle_found:
                        break
                except Exception as e:
                    log.debug(f"  Попытка {try_text} не удалась: {e}")
                    continue

            if not toggle_found:
                log.warning(f"  ⚠ Не найден тумблер для '{section_name}'")

        except Exception as e:
            log.debug(f"  Ошибка: {e}")

    # Ждем применения изменений
    time.sleep(2)


def set_limits(page: Page, card_id: str) -> bool:
    if not _navigate_to_limits(page, card_id):
        return False

    # Активируем режим редактирования
    settings_btn = page.locator('[data-test-id="card-limits__settings-button"]')
    settings_btn.first.click()
    log.info("✓ Режим редактирования активирован")
    time.sleep(2)

    if not _disable_forbid_toggle(page):
        return False

    if not _fill_limit_fields(page):
        return False

    _enable_last_toggles(page, count=2)

    # Применить
    apply_btn = page.locator('[data-test-id="card-limits__button"]')
    if apply_btn.count() == 0 or not apply_btn.first.is_visible():
        log.error("✗ Кнопка «Применить» не найдена")
        return False

    apply_btn.first.click()
    log.info("💾 «Применить» нажато")
    time.sleep(3)

    return handle_sms(page)

# ============================================================
# PRINT INFO
# ============================================================
def print_connection_info() -> None:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        local_ip = s.getsockname()[0]
        s.close()
    except Exception:
        local_ip = "127.0.0.1"

    webhook = f"http://{local_ip}:{ARGS.port}/sms"
    check   = f"http://{local_ip}:{ARGS.port}/check"
    token_hint = f" (токен: {ARGS.sms_token})" if ARGS.sms_token else " (токен не задан — небезопасно)"

    lines = [
        "╔══════════════════════════════════════════════════╗",
        "║            НАСТРОЙКА SMS-ШЛЮЗА                   ║",
        "╠══════════════════════════════════════════════════╣",
        f"║  Локальный IP:    {local_ip:<29}║",
        f"║  Порт:            {str(ARGS.port):<29}║",
        f"║  Безопасность:{token_hint:<35}║",
        "╠══════════════════════════════════════════════════╣",
        f"║  Webhook (POST):  {webhook:<29}║",
        f"║  Проверка (GET):  {check:<29}║",
        "╠══════════════════════════════════════════════════╣",
        '║  Форматы тела запроса:                           ║',
        '║  {"content": "Код 123456"}                       ║',
        '║  {"msg":     "Ваш код: 123456"}                  ║',
        '║  {"text":    "123456"}                           ║',
        "╚══════════════════════════════════════════════════╝",
    ]
    print()
    for line in lines:
        print(f"  {line}")
    print()

# ============================================================
# MAIN
# ============================================================
def main() -> None:
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    log.info("=" * 58)
    log.info(f"  ЗАПУСК: {now}")
    log.info(f"  Держателей: {len(HOLDERS)}")
    log.info("=" * 58)

    print_connection_info()

    Thread(target=start_sms_server, daemon=True).start()
    time.sleep(0.5)  # даём серверу подняться

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=ARGS.headless,
            slow_mo=50,
        )
        context = browser.new_context(
            viewport={"width": 1280, "height": 900},
            locale="ru-RU",
        )
        page = context.new_page()
        # === Навигация с обработкой редиректов ===
        try:
            page.goto(
                f"{BASE}/cards/card-dashboard",
                wait_until="domcontentloaded",
                timeout=TIMEOUTS["navigation"],
            )
        except Exception as e:
            if "interrupted by another navigation" in str(e):
                log.info(f"⚠ Навигация прервана редиректом. Текущий URL: {page.url}")
                try:
                    page.wait_for_load_state("domcontentloaded", timeout=10000)
                except:
                    pass
            else:
                raise e
        # === Конец обработки ===

        print("  1. Залогинься в Альфа-Бизнес")
        print("  2. Дождись списка карт")
        print("  3. Нажми Enter")
        print()
        input("  Enter... ")
        time.sleep(2)

        SMS.reset()
        log.info("🗑  Старые SMS сброшены\n")

        results = RunResults()

        for idx, holder in enumerate(HOLDERS, 1):
            print(f"\n{'=' * 58}")
            print(f"  [{idx}/{len(HOLDERS)}] {holder}")
            print("=" * 58)

            # === Навигация с обработкой редиректов ===
            try:
                page.goto(
                    f"{BASE}/cards/card-dashboard",
                    wait_until="domcontentloaded",
                    timeout=TIMEOUTS["navigation"],
                )
            except Exception as e:
                if "interrupted by another navigation" in str(e):
                    log.info(f"⚠ Навигация прервана редиректом. Текущий URL: {page.url}")
                    try:
                        page.wait_for_load_state("domcontentloaded", timeout=10000)
                    except:
                        pass
                else:
                    raise e
            # === Конец обработки ===

            time.sleep(3)

            card_id = get_card_id(page, holder)
            if card_id is None:
                log.warning("✗ Карта не найдена — пропуск")
                results.fail.append(holder)
                SMS.reset()
                continue

            if set_limits(page, card_id):
                results.ok.append(holder)
            else:
                results.fail.append(holder)

            SMS.reset()
            log.info("🗑  SMS сброшен\n")

        # Итоги
        print(f"\n{'=' * 58}")
        print("  ИТОГИ")
        print("=" * 58)

        if results.ok:
            print(f"\n  ✓ Успешно ({len(results.ok)}):")
            for h in results.ok:
                print(f"    • {h}")

        if results.fail:
            print(f"\n  ✗ Не обработаны ({len(results.fail)}):")
            for h in results.fail:
                print(f"    • {h}")

        if SMS.history:
            print(f"\n  📱 Получено SMS: {len(SMS.history)}")
            for s in SMS.history:
                print(f"    [{s.time}] {s.code}")

        log.info(f"Успешно: {len(results.ok)}, Ошибки: {len(results.fail)}")
        print(f"\n  Лог: {LOG_FILE}")
        print()
        input("  Enter для выхода... ")
        browser.close()


if __name__ == "__main__":
    main()
