import subprocess
import re
import threading
import time

class ADBLogcatSMSReader:
    def __init__(self):
        self.device = self.get_device()
        self.running = True
        self.last_code = None

    def get_device(self):
        """Проверяет подключение устройства"""
        try:
            result = subprocess.run(['adb', 'devices'],
                                   capture_output=True, text=True, timeout=5)
            for line in result.stdout.split('\n')[1:]:
                if 'device' in line and 'unauthorized' not in line:
                    device = line.split()[0]
                    print(f"✅ Телефон: {device}")
                    return device
            print("❌ Телефон не найден")
            return None
        except Exception as e:
            print(f"❌ Ошибка: {e}")
            return None

    def listen_logcat(self):
        """Слушает logcat и ищет SMS"""
        if not self.device:
            return

        # Команда для фильтрации SMS в логах
        cmd = ['adb', 'logcat', '-v', 'brief', '-s',
               'SMSDispatcher:I', 'InboundSmsHandler:I', 'SmsReceiver:I']

        print("📱 Запуск прослушивания logcat...")
        process = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE,
                                  text=True, bufsize=1)

        while self.running:
            line = process.stdout.readline()
            if not line:
                continue

            # Ищем коды в логах
            codes = re.findall(r'\b(\d{4,6})\b', line)
            for code in codes:
                # Проверяем, что это похоже на код (не слишком длинное)
                if len(code) >= 4 and len(code) <= 6:
                    print(f"\n📨 Найден код в логах: {code}")
                    print(f"   Строка: {line.strip()}")
                    self.last_code = code
                    return code

        process.terminate()

    def get_last_sms_via_input(self):
        """Альтернатива - эмулировать нажатие для показа уведомления"""
        try:
            # Открываем шторку уведомлений
            subprocess.run(['adb', 'shell', 'cmd', 'statusbar', 'expand-notifications'],
                         capture_output=True)
            time.sleep(1)

            # Пробуем кликнуть на уведомление (если есть)
            subprocess.run(['adb', 'shell', 'input', 'tap', '500', '300'],
                         capture_output=True)
            time.sleep(2)

            # Закрываем шторку
            subprocess.run(['adb', 'shell', 'input', 'keyevent', 'KEYCODE_BACK'],
                         capture_output=True)

            print("✅ Уведомления открыты - посмотрите код на телефоне")
            return None
        except:
            return None

    def wait_for_sms(self, timeout=120):
        """Ждет SMS через разные методы"""
        print(f"\n⏳ Ожидание SMS (таймаут: {timeout} сек)...")
        print("📱 Смотрите на телефон - код появится в уведомлении")
        print("   Скрипт попытается перехватить его из логов\n")

        start = time.time()

        # Запускаем прослушивание logcat в отдельном потоке
        logcat_thread = threading.Thread(target=self.listen_logcat)
        logcat_thread.daemon = True
        logcat_thread.start()

        while time.time() - start < timeout:
            if self.last_code:
                return self.last_code

            # Каждые 10 секунд пробуем открыть уведомления
            if int(time.time() - start) % 10 == 0:
                self.get_last_sms_via_input()

            print(".", end="", flush=True)
            time.sleep(1)

        print("\n⏱️ Таймаут")
        return None

# Использование:
reader = ADBLogcatSMSReader()
if reader.device:
    code = reader.wait_for_sms()
    if code:
        print(f"\n✅ Получен код: {code}")
