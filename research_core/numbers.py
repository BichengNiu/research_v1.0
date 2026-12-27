"""Shared lexical grammar for printed decimal magnitudes."""
import unicodedata


NUM = r'[+\-−]?(?:\d{1,3}(?:[,，]\d{3})+(?!\d)|\d{1,3}(?:[ \u00a0\u202f\u2009]\d{3})+(?!\d)|\d+)(?:[.．]\d+)?'


def normalize_number(value):
    return unicodedata.normalize('NFKC', value).replace('−', '-').replace(',', '').replace(' ', '')
