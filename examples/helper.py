"""Вложенный вызов для просмотра стека и локальных переменных."""


def square(number: int) -> int:
    result = number * number
    return result


def format_item(label: str, index: int) -> str:
    value = square(index)
    return f"{label} #{index}: {value}"
