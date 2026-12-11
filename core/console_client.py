"""Клиент локальной консоли Neurovia с аутентификацией через IPC."""
import os
from multiprocessing.connection import Client

def main():
    """Подключается к локальной консоли и передаёт введённые команды контроллеру."""
    address = os.environ.pop("NEUROVIA_CONSOLE_PIPE", None)
    key = os.environ.pop("NEUROVIA_CONSOLE_AUTHKEY", None)
    if not address or not key:
        print("Не найдены параметры подключения к Neurovia.")
        input("Enter для закрытия...")
        return 2
    try:
        connection = Client(address, family="AF_PIPE", authkey=bytes.fromhex(key))
    except (OSError, ValueError) as exc:
        print(f"Не удалось подключиться: {type(exc).__name__}")
        input("Enter для закрытия...")
        return 1
    print("═ NEUROVIA · ЛОКАЛЬНАЯ КОНСОЛЬ ═")
    print("Бот продолжает работать независимо от окна. Введи help для списка команд.\\n")
    try:
        for command in ("/help",):
            connection.send({"command": command})
            response = connection.recv()
            print(response.get("result", "Нет ответа"))
        while True:
            try:
                command = input("neurovia> ")
            except (EOFError, KeyboardInterrupt):
                print("\nОкно закрыто. Neurovia продолжает работу.")
                return 0
            connection.send({"command": command})
            response = connection.recv()
            result = response.get("result", "") if isinstance(response, dict) else "Некорректный ответ"
            if result == "__CLOSE__":
                print("Консоль закрыта. Neurovia продолжает работу.")
                return 0
            if result == "__CLEAR__":
                os.system("cls" if os.name == "nt" else "clear")
                continue
            if result:
                print(result)
    except (EOFError, OSError):
        print("\nСоединение с Neurovia закрыто.")
        return 0
    finally:
        connection.close()

if __name__ == "__main__":
    raise SystemExit(main())
