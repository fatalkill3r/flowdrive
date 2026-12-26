"""Search keys only. Never rewrite transcript, caption or display text."""
import unicodedata
from functools import lru_cache

# Each spelling maps to the same space-separated search units. A single written
# compound can have two units, but it remains one word for display and editing.
_GROUPS = {
    "gyan": "ज्ञान ग्यान jnan jnana gyaan gyan gnyan gnana",
    "gyani": "ज्ञानी gyani gyaani",
    "agyan": "अज्ञान agyan agyaan",
    "samyak": "सम्यक सम्यक् सम्यग सम्यग् samyak samyag",
    "samyak darshan": "सम्यकदर्शन सम्यक्दर्शन सम्यग्दर्शन सम्यगदर्शन samyakdarshan samyagdarshan",
    "samyak gyan": "सम्यग्ज्ञान सम्यकज्ञान सम्यक्ज्ञान samyakgyan samyaggyan",
    "moksh": "मोक्ष moksh moksha",
    "moksh marg": "मोक्षमार्ग mokshmarg mokshmaarg",
    "prakashak": "प्रकाशक prakashak prakaashak",
    "purusharth": "पुरुषार्थ पुरूषार्थ purusharth purushaarth pursharth",
    "kashay": "कषाय कशाय kashay kashaay kasay",
    "tatvarth": "तत्त्वार्थ तत्वार्थ तत्तवार्थ tattvarth tatvarth tattvartha",
    "tatvarth sutra": "तत्त्वार्थसूत्र तत्वार्थसूत्र tattvarthsutra tatvarthsutra",
    "sutra": "सूत्र sutra sutr sootra",
    "swadhyay": "स्वाध्याय स्वाध्याय् swadhyay swadhyaay svadhyay swadhyaya",
    "svabhav": "स्वभाव swabhav swabhaav swabhaw svabhav",
    "atma": "आत्मा atma aatma aatmaa",
    "sanyam": "संयम sanyam samyam",
    "ahinsa": "अहिंसा अहिन्सा ahimsa ahinsa",
    "dharm": "धर्म dharm dharma",
    "karm": "कर्म karm karma",
    "jiv": "जीव jiv jeev jiva",
    "shri": "श्री shri shree sri",
    "shanti": "शांति शान्ति shanti shaanti",
    "jain": "जैन jain",
    "bhagvan": "भगवान भगवान् bhagwan bhagvan bhagawan bhagavan",
    "mahavir": "महावीर mahavir mahaveer",
    "shastr": "शास्त्र shastra shastr shaastra",
    "jivan": "जीवन jivan jeevan",
    "pravachan": "प्रवचन pravachan pravchan",
    "sadhana": "साधना sadhana saadhna sadhna",
    "siddhant": "सिद्धांत सिद्धान्त siddhant siddhanta",
    "darshan": "दर्शन darshan darshana",
    "charitra": "चारित्र चरित्र charitra chaaritra charitr",
    "siddhi": "सिद्धि सिद्धी siddhi siddhee",
    "acharya": "आचार्य acharya aacharya achary",
    "chinta": "चिंता चिन्ता chinta",
    "sansar": "संसार sansar sansaar samsar",
    "mangal": "मंगल मङ्गल mangal",
    "shuddh": "शुद्ध shudh shuddh shuddha",
    "panch": "पंच पाँच पांच panch paanch",
    "gati": "गति gati",
    "jeene": "जीने jeene jine",
    "jina": "जीना jeena jina",
    "sukh": "सुख sukh",
    "dukh": "दुख दुःख dukh duhkha",
    "sadachar": "सदाचार sadachar sadaachaar",
    "upavas": "उपवास उप्वास upavas upavaas upawas upawaas upvas upvaas upwas upwaas",
    "mahatva": "महत्व महत्त्व mahatva mahatv mahatwa",
    "kabutar": "कबूतर कबुतर कभूतर kabutar kabootar",
    "cycle": "साइकिल साइकल साईकिल सायकल cycle saikil saikal",
    "tension": "टेंशन टेन्शन tension tenshan",
    "free": "फ्री फ़्री free fri",
    "puja": "पूजा puja pooja",
    "hai": "है hai",
    "hain": "हैं hain hein",
    "main": "मैं main mai",
    "mein": "में mein me",
    "nahi": "नहीं नही nahi nahin",
    "kya": "क्या kya",
    "kyon": "क्यों क्यूँ kyon kyun",
    "ki": "की कि ki kee",
}
ALIASES = {unicodedata.normalize("NFC", term): key for key, group in _GROUPS.items() for term in group.split()}
RELATED = {"puja": "पूजन", "pujan": "पूजा"}

_CONSONANTS = dict(zip(
    "कखगघङचछजझञटठडढणतथदधनपफबभमयरलवशषसहळ",
    "k kh g gh n ch chh j jh n t th d dh n t th d dh n p ph b bh m y r l v sh sh s h l".split(),
    strict=True,
))
_VOWELS = {
    "अ": "a", "आ": "a", "इ": "i", "ई": "i", "उ": "u", "ऊ": "u", "ऋ": "ri",
    "ए": "e", "ऐ": "ai", "ओ": "o", "औ": "au", "ऑ": "o", "ा": "a", "ि": "i",
    "ी": "i", "ु": "u", "ू": "u", "ृ": "ri", "े": "e", "ै": "ai", "ो": "o",
    "ौ": "au", "ॉ": "o", "ं": "n", "ँ": "n", "ः": "h", "्": "",
}


def roman(token):
    token = token.replace("ज्ञ", "ग्य").replace("क्ष", "क्श").replace("फ़", "फ").replace("़", "")
    out = []
    for i, letter in enumerate(token):
        if letter in _CONSONANTS:
            out.append(_CONSONANTS[letter])
            after = token[i + 1:i + 2]
            if after in _CONSONANTS or after in ("ं", "ँ", "ः") or len(token) == 1:
                out.append("a")
        else:
            out.append(_VOWELS.get(letter, letter))
    return "".join(out)


@lru_cache(maxsize=32768)
def sound(token):
    if token in ALIASES:
        return ALIASES[token]
    if token.isascii():
        value = token
    elif all("\u0900" <= ch <= "\u097f" for ch in token):
        value = roman(token)
    else:
        return token
    value = value.replace("aa", "a").replace("ee", "i").replace("oo", "u").replace("w", "v")
    return ALIASES.get(value, value) or token


def equivalent(query, actual):
    """Disallow accidental collisions such as two distinct English spellings."""
    if query == actual:
        return True
    if {query, actual} == {"कि", "की"}:
        return False
    if query in ALIASES and actual in ALIASES:
        return True
    if query.isascii() and actual.isascii():
        return False
    if not query.isascii() and not actual.isascii() and len(sound(query)) < 4:
        return False
    return True


def near(a, b):
    """Allow one insertion, deletion or substitution on long, similar words."""
    if len(a) > len(b):
        a, b = b, a
    if len(a) < 5 or len(b) - len(a) > 1 or a[:2] != b[:2] or a[-1] != b[-1]:
        return False
    i = next((i for i, (x, y) in enumerate(zip(a, b)) if x != y), len(a))
    return a[i + (len(a) == len(b)):] == b[i + 1:]
