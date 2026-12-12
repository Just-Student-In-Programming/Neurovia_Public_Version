"""Точка входа Neurovia: настройка логирования и жизненный цикл приложения."""

import logging
from pathlib import Path

from core.single_instance import SingleInstanceLock


startup_logger = logging.getLogger("neurovia.console.startup")
shutdown_logger = logging.getLogger("neurovia.console.shutdown")
logger = logging.getLogger("TelegramBot")


def setup_logging() -> None:
    """Delay importing config-dependent logging setup until main() is running."""
    from core.logging_setup import setup_logging as configure_logging

    configure_logging()


def create_application():
    """Delay importing the config-dependent bootstrap until startup."""
    from core.bootstrap import create_application as build_application

    return build_application()


def main() -> None:
    """Создаёт и запускает Neurovia с обработкой ошибок конфигурации и запуска."""

    # Configure a minimal fallback before importing application modules:
    # config.py validates required environment variables during import.
    logging.basicConfig(
        level=logging.INFO,
        format="[%(asctime)s] [%(levelname)s] [%(name)s] %(message)s",
    )
    try:
        # Apply the configured timezone when it is valid. If timezone settings
        # are invalid, keep the fallback formatter so startup errors stay visible.
        from core.time_utils import TimezoneFormatter

        fallback_formatter = TimezoneFormatter(
            "[%(asctime)s] [%(levelname)s] [%(name)s] %(message)s"
        )
        for handler in logging.getLogger().handlers:
            handler.setFormatter(fallback_formatter)
    except Exception:
        pass

    try:
        setup_logging()
        startup_logger.info("Neurovia запускается...")

        logger.info("Начата инициализация компонентов приложения.")
        application = create_application()
        application.start()

    except KeyboardInterrupt:
        shutdown_logger.info("Получен сигнал прерывания. Завершение Neurovia.")

    except Exception:
        logger.exception(
            "Критическая ошибка конфигурации, запуска или работы приложения. "
            "Neurovia завершает работу."
        )
        raise


if __name__ == "__main__":
    instance_lock = SingleInstanceLock(
        Path(__file__).resolve().parent / "logs" / ".neurovia-main.lock"
    )
    if not instance_lock.acquire():
        startup_logger.warning(
            "Could not acquire the Neurovia singleton lock; another instance may be running."
        )
        raise SystemExit(0)
    try:
        main()
    finally:
        instance_lock.release()
