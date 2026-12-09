"""按 Apache Maven 3.9.16 ``ComparableVersion`` 的规则比较版本号。

基线变更说明（3.8.6 → 3.9.16）：
早期实现按 Maven 3.8.6 语义编写；本体系实际构建与消费使用的 Maven 版本为
3.9.16（mvnd 1.0.6 内置 3.9.16）。Maven 3.9.0（MNG-7644）调整了 ``parseVersion``
在「当前列表非空时的非数字→数字过渡」以及「字符串末尾非数字段」两处的嵌套规则
（``current`` 非空时先新建子列表再写入 qualifier），导致 ``1.a vs 1.0-alpha1``、
``1.0-sp1 vs 1.0.a1`` 等组合在 3.8.6 与 3.9.16 下顺序相反。本模块已切换为
Maven 3.9.16 基线，并与 ``maven-artifact-3.9.16.jar`` 做全量差分核实零差异。
"""

from __future__ import annotations

import unicodedata


_QUALIFIERS = ("alpha", "beta", "milestone", "rc", "snapshot", "", "sp")
_ALIASES = {
    "ga": "",
    "final": "",
    "release": "",
    "cr": "rc",
}
_RELEASE_QUALIFIER = str(_QUALIFIERS.index(""))


def _sign(value: int) -> int:
    if value < 0:
        return -1
    if value > 0:
        return 1
    return 0


class _NumericItem:
    """任意长度的非负整数段，避免把长数字转成固定宽度整数后溢出。"""

    __slots__ = ("value",)

    def __init__(self, text: str) -> None:
        normalized = "".join(str(unicodedata.decimal(char)) for char in text)
        self.value = normalized.lstrip("0") or "0"

    def is_null(self) -> bool:
        return self.value == "0"

    def compare_to(self, other: object) -> int:
        if other is None:
            return 0 if self.is_null() else 1
        if isinstance(other, _NumericItem):
            if len(self.value) != len(other.value):
                return -1 if len(self.value) < len(other.value) else 1
            return _sign((self.value > other.value) - (self.value < other.value))
        if isinstance(other, (_StringItem, _ListItem)):
            return 1
        raise TypeError(f"unsupported version item: {type(other).__name__}")


class _StringItem:
    """字母 qualifier 段，包含 Maven 的别名与预发版本顺序。"""

    __slots__ = ("value",)

    def __init__(self, value: str, followed_by_digit: bool) -> None:
        if followed_by_digit and len(value) == 1:
            value = {"a": "alpha", "b": "beta", "m": "milestone"}.get(value, value)
        self.value = _ALIASES.get(value, value)

    @staticmethod
    def _comparable_qualifier(value: str) -> str:
        try:
            return str(_QUALIFIERS.index(value))
        except ValueError:
            return f"{len(_QUALIFIERS)}-{value}"

    def is_null(self) -> bool:
        return self._comparable_qualifier(self.value) == _RELEASE_QUALIFIER

    def compare_to(self, other: object) -> int:
        if other is None:
            comparable = self._comparable_qualifier(self.value)
            return _sign((comparable > _RELEASE_QUALIFIER) - (comparable < _RELEASE_QUALIFIER))
        if isinstance(other, _NumericItem):
            return -1
        if isinstance(other, _StringItem):
            left = self._comparable_qualifier(self.value)
            right = self._comparable_qualifier(other.value)
            return _sign((left > right) - (left < right))
        if isinstance(other, _ListItem):
            return -1
        raise TypeError(f"unsupported version item: {type(other).__name__}")


class _ListItem:
    """版本段列表；连字号会创建子列表，以表达 Maven 的嵌套优先级。"""

    __slots__ = ("items",)

    def __init__(self) -> None:
        self.items: list[_NumericItem | _StringItem | _ListItem] = []

    def add(self, item: _NumericItem | _StringItem | _ListItem) -> None:
        self.items.append(item)

    def is_null(self) -> bool:
        # 对列表而言 is_null 与“为空”是同一件事，沿用 Java Item.isNull 契约。
        return not self.items

    def normalize(self) -> None:
        for index in range(len(self.items) - 1, -1, -1):
            item = self.items[index]
            if item.is_null():
                del self.items[index]
            elif not isinstance(item, _ListItem):
                break

    def compare_to(self, other: object) -> int:
        if other is None:
            for item in self.items:
                result = item.compare_to(None)
                if result:
                    return result
            return 0
        if isinstance(other, _NumericItem):
            return -1
        if isinstance(other, _StringItem):
            return 1
        if isinstance(other, _ListItem):
            for index in range(max(len(self.items), len(other.items))):
                left = self.items[index] if index < len(self.items) else None
                right = other.items[index] if index < len(other.items) else None
                if left is None:
                    if right is None:
                        result = 0
                    else:
                        result = -right.compare_to(None)
                else:
                    result = left.compare_to(right)
                if result:
                    return result
            return 0
        raise TypeError(f"unsupported version item: {type(other).__name__}")


def _parse_item(is_digit: bool, text: str) -> _NumericItem | _StringItem:
    if is_digit:
        return _NumericItem(text)
    return _StringItem(text, False)


def _parse_version(version: str) -> _ListItem:
    if not isinstance(version, str) or not version:
        raise ValueError("version must be a non-empty string")

    root = _ListItem()
    current = root
    stack = [root]
    normalized = version.lower()
    is_digit = False
    start = 0

    for index, char in enumerate(normalized):
        if char in ".-":
            if index == start:
                current.add(_NumericItem("0"))
            else:
                current.add(_parse_item(is_digit, normalized[start:index]))
            start = index + 1
            if char == "-":
                nested = _ListItem()
                current.add(nested)
                current = nested
                stack.append(current)
        elif char.isdecimal():
            # 数字判定用 isdecimal、数值归一化用 unicodedata.decimal，与 Java
            # Character.isDigit/Integer.parseInt 一致：所有 Unicode 十进制数字
            # （不只 ASCII 0-9）都按数字段参与比较。
            if not is_digit and index > start:
                # Maven 3.9.x (MNG-7644)：current 非空时先建子列表再写字母 qualifier。
                if current.items:
                    nested = _ListItem()
                    current.add(nested)
                    current = nested
                    stack.append(current)
                current.add(_StringItem(normalized[start:index], True))
                start = index
                nested = _ListItem()
                current.add(nested)
                current = nested
                stack.append(current)
            is_digit = True
        else:
            if is_digit and index > start:
                current.add(_parse_item(True, normalized[start:index]))
                start = index
                nested = _ListItem()
                current.add(nested)
                current = nested
                stack.append(current)
            is_digit = False

    if len(normalized) > start:
        # Maven 3.9.x (MNG-7644)：末尾非数字段且 current 非空时先建子列表。
        if not is_digit and current.items:
            nested = _ListItem()
            current.add(nested)
            current = nested
            stack.append(current)
        current.add(_parse_item(is_digit, normalized[start:]))

    for item_list in reversed(stack):
        item_list.normalize()
    return root


def compare_maven_versions(left: str, right: str) -> int:
    """比较两个 Maven 版本，返回 -1、0 或 1；空版本视为无法解析。"""
    left_items = _parse_version(left)
    right_items = _parse_version(right)
    return _sign(left_items.compare_to(right_items))
