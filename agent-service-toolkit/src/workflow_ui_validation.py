"""Input checks before account names are placed in business request paths."""
import re


def normalize_username(value: str) -> str:
    username = value.strip()
    if not re.fullmatch(r'[A-Za-z0-9._-]{3,64}', username):
        raise ValueError('用户名须为 3～64 位英文字母、数字、点、下划线或连字符，不能包含内部空格、Tab 或斜杠。')
    return username
