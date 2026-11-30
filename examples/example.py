"""Сценарий для пошаговой отладки и демонстрации аргументов."""

import sys
from time import sleep

from helper import format_item


def main() -> None:
    label = sys.argv[1] if len(sys.argv) > 1 else "Пример"
    count = int(sys.argv[2]) if len(sys.argv) > 2 else 3
    delay = float(sys.argv[3]) if len(sys.argv) > 3 else 0
    results = []
    for index in range(1, count + 1):
        result = format_item(label, index)
        results.append(result)
        print(result)
        if delay:
            sleep(delay)
    print(f"Всего: {len(results)}")


if __name__ == "__main__":
    main()
