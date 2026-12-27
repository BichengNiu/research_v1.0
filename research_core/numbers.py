"""Shared lexical grammar for printed decimal magnitudes."""
import unicodedata
import re


UNSIGNED_NUM = r'(?:\d{1,3}(?:[,，]\d{3})+(?!\d)|\d{1,3}(?:[ \u00a0\u202f\u2009]\d{3})+(?!\d)|\d+)(?:[.．]\d+)?'
NUM = r'[+\-−]?' + UNSIGNED_NUM
LITERAL_NUM = re.compile(r'[+\-−＋－]?' + UNSIGNED_NUM)


def normalize_number(value):
    return unicodedata.normalize('NFKC', value).replace('−', '-').replace(',', '').replace(' ', '')


def literal_number_pattern(literal):
    """Match equivalent printed numerals on the original text, preserving offsets."""
    def digits(value):
        return ''.join(f'[{char}{chr(ord(char) + 0xFEE0)}]' if char in '0123456789'
                       else re.escape(char) for char in value)

    def variants(match):
        value = normalize_number(match.group())
        sign = ''
        if value[:1] in ('+', '-'):
            sign, value = ('[-−－]' if value[0] == '-' else '[+＋]'), value[1:]
        whole, dot, decimal = value.partition('.')
        if len(whole) > 3:
            first = len(whole) % 3 or 3
            groups = [whole[:first], *(whole[i:i+3] for i in range(first, len(whole), 3))]
            whole_pattern = r'[,， \u00a0\u202f\u2009]?'.join(map(digits, groups))
        else:
            whole_pattern = digits(whole)
        return sign + whole_pattern + (r'[.．]' + digits(decimal) if dot else '')

    def text_pattern(text):
        return ''.join('[%％]' if char in '%％' else re.escape(char) for char in text)

    pieces, end = [], 0
    for match in LITERAL_NUM.finditer(literal):
        pieces.extend((text_pattern(literal[end:match.start()]), variants(match)))
        end = match.end()
    pieces.append(text_pattern(literal[end:]))
    # Keep an exact alternative even for characters outside the supported equivalence classes.
    body = '(?:' + ''.join(pieces) + '|' + re.escape(literal) + ')'
    return re.compile(r'(?<![\d.．+＋\-−－])(?!(?<=\d[,，\u00a0\u202f\u2009])\d{3}(?!\d))' + body
                      + r'(?!\d|[.．]\d|[,，\u00a0\u202f\u2009]\d{3}(?!\d))')
