"""
Project Nexus

Query Helpers

Shared text normalisation for search, caching, ranking and the knowledge
base. Everything that compares two questions uses these helpers so that
"what is the population of japan?" and "What is the population of Japan"
end up being the same query.
"""

import hashlib
import re
from urllib.parse import urlparse


# ==========================================
# Common typo correction
# ==========================================

#: High-frequency misspellings mapped to their correct form.
#: Covers the most common Discord/typing mistakes so Nexy understands
#: messages with typos without needing a spellcheck library.
TYPO_MAP = {
    # common words
    "teh": "the", "adn": "and", "tha": "the", "th": "the",
    "wa": "was", "were": "were", "wi": "with", "wit": "with",
    "wnat": "want", "wont": "want", "wnat": "want",
    "doesnt": "doesn't", "dont": "don't", "cant": "can't",
    "wont": "won't", "isnt": "isn't", "arent": "aren't",
    "wasnt": "wasn't", "werent": "weren't", "wouldnt": "wouldn't",
    "shouldnt": "shouldn't", "couldnt": "couldn't",
    "im": "i'm", "ive": "i've", "ill": "i'll", "id": "i'd",
    "ur": "your", "urs": "yours", "u": "you",
    "wat": "what", "wht": "what", "whut": "what",
    "whn": "when", "wn": "when", "wher": "where", "whre": "where",
    "whi": "why", "wy": "why", "hown": "how", "hn": "how",
    "jup": "just", "jst": "just", "jsut": "just",
    "bc": "because", "bcus": "because", "becuase": "because",
    "bcuz": "because", "becuse": "because",
    "abt": "about", "abot": "about", "abotu": "about",
    "alrght": "alright", "alot": "a lot", "alot": "a lot",
    "sry": "sorry", "srry": "sorry",
    "gd": "good", "gdmrng": "good morning", "gdng": "good night",
    "nt": "not", "nothign": "nothing", "nohting": "nothing",
    "evry": "every", "evryone": "everyone", "evrybody": "everybody",
    "sone": "some", "sum": "some", "suim": "some",
    "mane": "many", "mny": "many",
    "tnx": "thanks", "thx": "thanks", "thnx": "thanks",
    "pls": "please", "plz": "please", "plese": "please",
    "awesome": "awesome", "awsome": "awesome",
    "recieve": "receive", "recieved": "received",
    "seperate": "separate", "definately": "definitely",
    "occured": "occurred", "occurence": "occurrence",
    "beleive": "believe", "beleive": "believe",
    "neccessary": "necessary", "necesary": "necessary",
    "accomodate": "accommodate", "achive": "achieve",
    "beggining": "beginning", "begining": "beginning",
    "calender": "calendar", "cemetary": "cemetery",
    "changable": "changeable", "collegue": "colleague",
    "comming": "coming", "commited": "committed",
    "concious": "conscious", "convinient": "convenient",
    "definate": "definite", "desparate": "desperate",
    "destory": "destroy", "devlop": "develop",
    "dissapear": "disappear", "dissapear": "disappear",
    "eigth": "eight", "enviroment": "environment",
    "existance": "existence", "foriegn": "foreign",
    "freind": "friend", "goverment": "government",
    "hapen": "happen", "happend": "happened",
    "heir": "here", "herate": "hear", "herat": "hear",
    "hopful": "hopeful", "independant": "independent",
    "indispensable": "indispensable", "interupt": "interrupt",
    "irresistable": "irresistible", "jewlry": "jewelry",
    "knowlege": "knowledge", "knowlege": "knowledge",
    "labrary": "library", "liason": "liaison",
    "libary": "library", "lisence": "license",
    "maintainance": "maintenance", "managament": "management",
    "millenium": "millennium", "mispell": "misspell",
    "moccuring": "occurring", "mroe": "more", "mroe": "more",
    "necesarily": "necessarily", "noticable": "noticeable",
    "occassion": "occasion", "occured": "occurred",
    "occurence": "occurrence", "persistant": "persistent",
    "posession": "possession", "prefered": "preferred",
    "priviledge": "privilege", "probaly": "probably",
    "proceedure": "procedure", "proffesional": "professional",
    "promiss": "promise", "pronot": "prompt",
    "pronounciation": "pronunciation", "publically": "publicly",
    "quater": "quarter", "realy": "really", "recieve": "receive",
    "recieved": "received", "refered": "referred",
    "refreid": "referred", "reguard": "regard",
    "relegate": "relegate", "religous": "religious",
    "reponse": "response", "resistence": "resistance",
    "responsability": "responsibility", "rythm": "rhythm",
    "sacrafice": "sacrifice", "saftey": "safety",
    "sandwhich": "sandwich", "seperate": "separate",
    "similiar": "similar", "sincerly": "sincerely",
    "succesful": "successful", "sucessful": "successful",
    "sucess": "success", "supress": "suppress",
    "tatoo": "tattoo", "tendancy": "tendency",
    "threshhold": "threshold", "tommorow": "tomorrow",
    "tomorow": "tomorrow", "tounge": "tongue",
    "truely": "truly", "unfortunatly": "unfortunately",
    "untill": "until", "vaccum": "vacuum",
    "vehical": "vehicle", "villian": "villain",
    "wether": "whether", "wich": "which", "wierd": "weird",
    "wil": "will", "win": "with", "wll": "will",
    "wroung": "wrong", "wron": "wrong", "wromg": "wrong",
    "yatch": "yacht", "yeild": "yield",
    "youre": "you're", "yoru": "your", "yoru": "your",
    "ht tp": "http", "http:/": "http://",
    "discord": "discord", "dsicord": "discord", "discored": "discord",
    "nexus": "nexus", "nexys": "nexus", "neexus": "nexus",
    "nexis": "nexus", "nexius": "nexus",
    "bot": "bot", "b ot": "bot",
    "ai": "ai",
    "chhat": "chat", "cht": "chat", "chaat": "chat",
    "memoery": "memory", "memry": "memory", "memroy": "memory",
    "memoery": "memory", "memorie": "memory",
    "understnd": "understand", "understad": "understand",
    "understnad": "understand", "undrstand": "understand",
    "queston": "question", "questoin": "question",
    "answr": "answer", "anser": "answer", "answere": "answer",
    "infomation": "information", "infromation": "information",
    "informtion": "information",
    "information": "information", "infomration": "information",
    "developement": "development", "develpment": "development",
    "computr": "computer", "computor": "computer",
    "phone": "phone", "phon": "phone", "phne": "phone",
    "laptob": "laptop", "lapto": "laptop",
    "keybord": "keyboard", "keyboad": "keyboard",
    "screen": "screen", "screeen": "screen",
    "internet": "internet", "intrnet": "internet",
    "website": "website", "websit": "website", "websitr": "website",
    "link": "link", "lnk": "link",
    "image": "image", "imge": "image", "imaeg": "image",
    "photo": "photo", "phoot": "photo", "photi": "photo",
    "picture": "picture", "pictur": "picture", "pictur": "picture",
    "video": "video", "vide": "video", "vidio": "video",
    "music": "music", "musci": "music", "musc": "music",
    "song": "song", "sng": "song",
    "voice": "voice", "vocie": "voice", "voce": "voice",
    "channel": "channel", "chanel": "channel", "channl": "channel",
    "server": "server", "servr": "server", "sevr": "server",
    "guild": "guild", "guil": "guild",
    "member": "member", "membe": "member", "membr": "member",
    "admin": "admin", "admn": "admin", "admmin": "admin",
    "mod": "mod", "moderator": "moderator", "modertor": "moderator",
    "command": "command", "commnad": "command", "comand": "command",
    "server": "server", "search": "search", "searc": "search",
    "searching": "searching", "searcching": "searching",
    "find": "find", "fnd": "find", "fin": "find",
    "lookup": "lookup", "lookp": "lookup", "lookup": "lookup",
    "tell": "tell", "teell": "tell", "tell": "tell",
    "ask": "ask", "aks": "ask", "askk": "ask",
    "help": "help", "hel": "help", "helo": "help",
    "hello": "hello", "helo": "hello", "heloo": "hello",
    "hey": "hey", "hay": "hey", "ey": "hey",
    "hi": "hi", "hie": "hi",
    "bye": "bye", "biy": "bye",
    "yes": "yes", "yse": "yes", "ye": "yes",
    "no": "no", "noo": "no", "nwo": "no",
    "ok": "ok", "okay": "okay", "okey": "okay", "okae": "okay",
    "sure": "sure", "srue": "sure", "sur": "sure",
    "thanks": "thanks", "thansk": "thanks", "thank": "thanks",
    "please": "please", "plese": "please", "pleas": "please",
    "maybe": "maybe", "mayb": "maybe", "mabe": "maybe",
    "really": "really", "realy": "really", "realy": "really",
    "actually": "actually", "actully": "actually", "actally": "actually",
    "definitely": "definitely", "definatly": "definitely", "definatley": "definitely",
    "probably": "probably", "probaly": "probably", "probablly": "probably",
    "today": "today", "todya": "today", "tomorow": "tomorrow",
    "tomorrow": "tomorrow", "tommorow": "tomorrow", "tomorow": "tomorrow",
    "yesterday": "yesterday", "yesterda": "yesterday",
    "time": "time", "tiem": "time", "tme": "time",
    "date": "date", "dete": "date", "dato": "date",
    "hour": "hour", "ho ur": "hour", "hr": "hour",
    "minute": "minute", "minut": "minute", "mint": "minute",
    "second": "second", "secon": "second", "secnd": "second",
    "day": "day", "dy": "day",
    "week": "week", "weck": "week",
    "month": "month", "monh": "month", "moth": "month",
    "year": "year", "yer": "year", "yr": "year",
    "now": "now", "no w": "now",
    "later": "later", "latter": "later",
    "soon": "soon", "soon": "soon",
    "early": "early", "early": "early",
    "late": "late", "laet": "late",
    "always": "always", "alwas": "always", "alway": "always",
    "never": "never", "nve": "never", "nevr": "never",
    "sometimes": "sometimes", "sometims": "sometimes",
    "often": "often", "often": "often", "oftten": "often",
    "rarely": "rarely", "rarly": "rarely",
    "maybe": "maybe", "mayby": "maybe",
}


def correct_word(word: str) -> str:
    """
    Correct a single word using the typo map.

    Only exact map matches are applied — no fuzzy matching. Fuzzy
    matching causes false positives (e.g. "weather" → "whether",
    "population" → "happen") which corrupt the query. The map is
    curated to cover high-frequency typing mistakes only.
    """
    lower = word.lower()

    if lower in TYPO_MAP:
        return TYPO_MAP[lower]

    return word


def correct_typos(text: str) -> str:
    """
    Correct common typos in a text string.

    Preserves capitalization and punctuation. Only corrects words that
    are clearly misspelled — never alters correctly-spelled words.
    """
    if not text:
        return text

    def _replace(match):
        word = match.group(0)
        corrected = correct_word(word)
        # Preserve original capitalization for the first letter.
        if word[0].isupper() and corrected != word:
            corrected = corrected[0].upper() + corrected[1:]
        return corrected

    return _WORD_RE.sub(_replace, text)

STOPWORDS = {
    "a", "an", "the", "is", "are", "was", "were", "be", "been", "being",
    "do", "does", "did", "have", "has", "had", "i", "you", "he", "she",
    "it", "we", "they", "me", "him", "her", "us", "them", "my", "your",
    "his", "its", "our", "their", "of", "in", "on", "at", "to", "for",
    "with", "about", "into", "from", "by", "as", "and", "or", "but", "if",
    "so", "than", "then", "that", "this", "these", "those", "there",
    "here", "what", "which", "who", "whom", "whose", "when", "where",
    "why", "how", "not", "no", "yes", "can", "could", "would", "should",
    "will", "shall", "may", "might", "must", "please", "tell", "me",
    "give", "know", "think", "just", "some", "any", "more", "most", "much",
    "many", "very", "really", "also", "well", "get", "got", "make", "made",
}

_WORD_RE = re.compile(r"[a-z0-9][a-z0-9_.+-]*")
_SPACE_RE = re.compile(r"\s+")
_PUNCT_TAIL_RE = re.compile(r"[\s?!.:,;]+$")

# Prefixes users attach to a question that are not part of the question.
_COMMAND_PREFIX_RE = re.compile(
    r"^(?:hey|ok|okay|yo|nexus|bot|please|pls|can you|could you|would you)\b[,\s]*",
    re.IGNORECASE,
)

_SEARCH_VERB_RE = re.compile(
    r"^(?:search(?:\s+for)?|look\s?up|google|find|check|research|"
    r"tell me|what'?s|what is|who is|when did|when is)\b[,\s]*",
    re.IGNORECASE,
)


def normalize_query(query: str) -> str:
    """
    Canonical form of a user query.

    Keeps word order and content (order matters for "Spider-Man 3 vs 4")
    while dropping case, command prefixes and trailing punctuation.
    Corrects common typos before returning so downstream routing,
    search, and memory recall all see the corrected form.
    """
    if not query:
        return ""

    text = " ".join(query.strip().lower().split())

    # Correct common typos early — everything downstream benefits.
    text = correct_typos(text)

    # Discord ping / slash style leftovers.
    text = re.sub(r"<@!?\d+>", " ", text)
    text = _COMMAND_PREFIX_RE.sub("", text)
    text = _SEARCH_VERB_RE.sub("", text)
    text = _PUNCT_TAIL_RE.sub("", text)

    return _SPACE_RE.sub(" ", text).strip(" ?!.")


def tokens(query: str, *, keep_stopwords: bool = False) -> list[str]:
    """Meaningful words of a query."""
    words = _WORD_RE.findall((query or "").lower())

    if keep_stopwords:
        return words

    return [word for word in words if not keep_stopwords and word not in STOPWORDS]


def content_signature(query: str) -> str:
    """Order-insensitive fingerprint used to spot re-asks of the same thing."""
    return "|".join(sorted(set(tokens(query)))) or "empty"


def cache_key(query: str, tools=None) -> str:
    """Stable cache key for a query plus the set of providers used."""
    normalized = normalize_query(query) or (query or "").strip().lower()
    providers = ",".join(sorted(set(tools))) if tools else "any"

    raw = f"{normalized}::{providers}"

    return hashlib.sha1(raw.encode("utf-8", "ignore")).hexdigest()[:24]


def topic_of(query: str, limit: int = 8) -> str:
    """
    Short topic label for a query, used by the knowledge base watchlist.
    """
    words = tokens(query)

    if not words:
        words = _WORD_RE.findall((query or "").lower())

    return " ".join(words[:limit]).strip() or (query or "").strip().lower()[:limit * 4]


def domain_of(url: str | None) -> str:
    """ registrable-ish domain of a URL: 'en.wikipedia.org' -> 'wikipedia.org'."""
    if not url:
        return ""

    host = urlparse(url).netloc.lower()

    if "@" in host:
        host = host.split("@")[-1]

    host = host.split(":")[0]

    parts = host.split(".")

    if len(parts) >= 3 and parts[-2] in {
        "co", "com", "org", "net", "gov", "edu", "ac", "govt"
    }:
        return ".".join(parts[-3:])

    return ".".join(parts[-2:]) if len(parts) >= 2 else host


def overlap(first: str, second: str) -> float:
    """Fraction of shared content words between two queries (0.0 - 1.0)."""
    a = set(tokens(first))
    b = set(tokens(second))

    if not a or not b:
        return 0.0

    return len(a & b) / max(1, min(len(a), len(b)))


def similarity(first: str, second: str) -> float:
    """Cheap text similarity ratio, used for duplicate detection."""
    a = " ".join(normalize_query(first).split())
    b = " ".join(normalize_query(second).split())

    if not a or not b:
        return 0.0

    if a == b:
        return 1.0

    if len(a) > 900:
        a = a[:900]
    if len(b) > 900:
        b = b[:900]

    from difflib import SequenceMatcher

    return SequenceMatcher(None, a, b, autojunk=True).ratio()


def truncate_words(text: str, limit: int = 1200) -> str:
    """Trim text on a word boundary so quoted evidence never cuts mid-token."""
    text = " ".join((text or "").split())

    if len(text) <= limit:
        return text

    cut = text.rfind(" ", 0, limit)

    if cut < limit // 2:
        cut = limit

    return text[:cut].rstrip() + " […]"


def title_from_query(query: str, limit: int = 60) -> str:
    """Human readable title for a search result derived from the question."""
    text = normalize_query(query) or (query or "").strip()

    return (text[:1].upper() + text[1:])[:limit] if text else "Search result"


def relevant_to(text: str, query: str, *, threshold: float = 0.2) -> bool:
    """
    Does this passage actually talk about what was asked?

    Used on the *write* path only. A search result may legitimately avoid the
    question's wording, so retrieval never filters on it - but before Nexus
    files something as a durable fact about a topic, it has to demonstrably be
    about that topic, or a background refresh could store a clock reading as
    the answer to a political question.
    """
    wanted = {word for word in tokens(query) if len(word) > 2}

    if len(wanted) < 2:
        return True

    haystack = {word for word in tokens(text) if len(word) > 2}

    if not haystack:
        return False

    return len(wanted & haystack) / len(wanted) >= threshold
