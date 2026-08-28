from __future__ import annotations

import re


TRANSLIT = str.maketrans({
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "h", "ц": "c", "ч": "ch", "ш": "sh", "щ": "sch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
})


def make_game_id(name: str) -> str:
    latin = name.lower().translate(TRANSLIT)
    consonants_and_digits = re.sub(r"[^a-z0-9]", "", latin)
    # Y сохраняем: в английских названиях она часто выступает согласной.
    consonants_and_digits = re.sub(r"[aeiou]", "", consonants_and_digits)
    return consonants_and_digits[:40] or "game"
