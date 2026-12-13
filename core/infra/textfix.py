"""修复「UTF-8 被当成 Latin-1 解码」产生的乱码。

典型症状：本来应该是「单文件实现主流水线」，却显示成
``åæä»¶å®ç°…``（每个中文字变成 2-3 个西欧字符）。
根因通常是流式响应没带 charset，HTTP 客户端按 ISO-8859-1 解码了 UTF-8 字节。

处理方式：只对「能按 Latin-1 原样编码、且再按 UTF-8 解码后仍然是合法文本」的
字符串做还原。正常的中文 / 英文 / 普通西欧文字不会被误改；混有真正 CJK 的
字符串会编码失败，保持原样。
"""

_LATIN1_HINTS = set("ÃÂåæçèéäïðñòóôõö")  # 常见 mojibake 起手字符


def looks_mojibake(text):
    s = str(text or "")
    if not s:
        return False
    # 只有落在 Latin-1 区间的字符才可能来自错误解码；真正的中文不应触发
    if not any(0x80 <= ord(ch) <= 0xFF for ch in s):
        return False
    try:
        fixed = s.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return False
    if fixed == s:
        return False
    # 修复后至少出现一个非 Latin-1 字符（中文/全角标点），才认为确实还原了
    return any(ord(ch) > 0xFF for ch in fixed)


def fix_str(text):
    s = str(text or "")
    if not looks_mojibake(s):
        return s
    try:
        return s.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return s


def fix_tree(obj):
    """递归修复 dict/list 里的字符串（返回新对象）。"""
    if isinstance(obj, str):
        return fix_str(obj)
    if isinstance(obj, list):
        return [fix_tree(x) for x in obj]
    if isinstance(obj, dict):
        return {k: fix_tree(v) for k, v in obj.items()}
    return obj
