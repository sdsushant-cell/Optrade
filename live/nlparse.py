"""Plain English -> strategy spec, offline: a rule-based reader for common swing-trading phrases.

It understands sentences such as
  "Buy when the 20 EMA crosses above the 50 EMA, RSI between 50 and 65 and volume is 1.5x its 20-day average.
   Stop 6%, target 15%, sell after 30 days."
and reports every part it could not read instead of guessing. No network, no model.
"""
from __future__ import annotations

import re

from strategy import C, E, V, SpecError, describe, validate

NUM = r"(\d+(?:\.\d+)?)"
WORDNUM = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
           "twice": 2, "double": 2, "triple": 3, "thrice": 3}
DEFAULT_N = {"sma": 20, "ema": 20, "rsi": 14, "atr": 14, "adx": 14, "stoch_k": 14, "avg_volume": 20, "highest": 20, "lowest": 20,
             "roc": 10, "bb_upper": 20, "bb_lower": 20, "bb_mid": 20}


# ---------- normalising ----------
def normalise(t: str) -> str:
    t = " " + t.lower().replace("’", "'").replace("–", "-").replace("—", "-") + " "
    subs = [
        (r"\brelative strength index\b", "rsi"), (r"\baverage true range\b", "atr"), (r"\baverage directional index\b", "adx"),
        (r"\bexponential moving average\b", "ema"), (r"\bsimple moving average\b", "sma"), (r"\bmoving averages?\b", "sma"),
        (r"\bdmas?\b", "sma"), (r"\bmas\b", "sma"), (r"\bma\b", "sma"), (r"\bemas\b", "ema"), (r"\bsmas\b", "sma"),
        (r"\bday average\b", "day sma"), (r"\bstochastics?(?: oscillator)?(?: %?k)?\b", "stoch"), (r"\bbollinger bands?\b", "bb"),
        (r"\bmacd histogram\b", "macdhist"), (r"\bmacd signal(?: line)?\b", "macdsignal"), (r"\bsignal line\b", "macdsignal"),
        (r"\b52[- ]?weeks?\b", "250 day"), (r"\b(\d+)[- ]?weeks?\b", lambda m: f"{int(m.group(1)) * 5} day"),
        (r"\b(\d+)[- ]?months?\b", lambda m: f"{int(m.group(1)) * 21} day"), (r"\bone year\b|\b1[- ]?year\b|\b12[- ]?months?\b", "250 day"),
        (r"\b(\d+)[- ](?:days?|d|sessions?|periods?|bars?|candles?)\b", r"\1 day"), (r"\b(\d+)(?:d)\b", r"\1 day"),
        (r"\bpercent\b|\bper cent\b|\bpct\b", "%"), (r"\s+%", "%"), (r"\btimes\b", "x"), (r"(\d)\s*x\b", r"\1x"),
        (r"\bthe stock\b|\bthe share\b|\bstock price\b|\bshare price\b|\bclosing price\b|\bthe price\b|\bprice\b|\bltp\b|\bit\b", "close"),
        (r"\bcloses\b|\bclosed\b", "close"), (r"\bits\b|\bthe\b|\ba\b|\ban\b|\bits own\b|\bis\b|\bare\b|\bhas\b|\bwas\b|\bstays?\b|\bremains?\b", " "),
        (r"\bprevious\b|\bprior\b|\blast session's\b|\byesterday's\b|\bpreceding\b", "yesterday"),
        (r"\bgreater than or equal to\b|\bat least\b|\bnot below\b|\bno less than\b|>=", " gte "),
        (r"\bless than or equal to\b|\bat most\b|\bnot above\b|\bno more than\b|<=", " lte "),
        (r"\bcross(?:es|ed|ing)? (?:above|over)\b|\bcross(?:es|ed|ing)? up(?:wards)?\b|\bbreaks? (?:above|out above|through)\b|\bmoves? above\b|\brises? above\b|\bgoes above\b", " xup "),
        (r"\bcross(?:es|ed|ing)? (?:below|under)\b|\bcross(?:es|ed|ing)? down(?:wards)?\b|\bbreaks? (?:below|down below)\b|\bmoves? below\b|\bfalls? below\b|\bdrops? below\b|\bgoes below\b|\bdips? below\b", " xdn "),
        (r"\bgreater than\b|\bmore than\b|\bhigher than\b|\babove\b|\bover\b|\bexceeds?\b|\bexceeding\b|>", " gt "),
        (r"\bless than\b|\blower than\b|\bbelow\b|\bunder\b|<", " lt "),
        (r"\bday-(high|low)s?\b", r"day \1"), (r"\((\d+)\s*,\s*(\d+(?:\.\d+)?)\)", r"(\1 \2)"),
        (r"\s+", " "),
    ]
    for pat, rep in subs:
        t = re.sub(pat, rep, t)
    return t.strip()


# ---------- operands ----------
KNOWN = set("""close open high low highs lows volume day days sma ema rsi atr adx stoch macd macdsignal macdhist bb bollinger upper lower mid
middle top bottom band bands average avg mean normal usual last past in over yesterday x new all time period candle session zero k d
before ago its own of the""".split())
IND_WORDS = [("macdhist", "macd_hist"), ("macdsignal", "macd_signal"), ("macd", "macd"), ("rsi", "rsi"), ("atr", "atr"), ("adx", "adx"),
             ("stoch", "stoch_k"), ("ema", "ema"), ("sma", "sma")]


def operand(s: str) -> dict | None:
    """One side of a comparison as an expression, or None if not understood."""
    s = " " + s.strip(" ,.") + " "
    shift = 0
    m = re.search(r"\byesterday\b|\bday before\b", s)
    if m:
        shift = 1
        s = s.replace(m.group(0), " ")
    m = re.search(r"\b(\d+) days? ago\b", s)
    if m:
        shift = int(m.group(1))
        s = s.replace(m.group(0), " ")
    mult = None
    m = re.search(r"\b" + NUM + r"x\b|\b(" + "|".join(WORDNUM) + r")\b(?: x)?", s)
    if m and ("volume" in s or "average" in s or "sma" in s or "ema" in s or "atr" in s):
        mult = float(m.group(1)) if m.group(1) else float(WORDNUM[m.group(2)])
        s = s.replace(m.group(0), " ")
    m = re.search(NUM + r"% (gt|lt) ", s)          # "2% above the 50 sma" as a right-hand side
    if m:
        p = float(m.group(1)) / 100
        mult = (mult or 1) * (1 + p if m.group(2) == "gt" else 1 - p)
        s = s.replace(m.group(0), " ")
    s = re.sub(r"\b(of|its|own|the|level|line|value|reading|mark|zero line)\b", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    unknown = [w for w in re.findall(r"[a-z]+", s) if w not in KNOWN]
    if unknown:                                    # e.g. "sector rsi", "pe ratio": never guess
        return None
    e = _bare(s)
    if e is None:
        return None
    if shift:
        e["shift"] = (e.get("shift") or 0) + shift
    if mult is not None and e["ind"] != "value":
        e["mult"] = mult
    return e


def _period(s: str, word: str) -> int | None:
    m = re.search(r"\b(\d+) day " + word + r"\b", s) or re.search(r"\b(\d+) " + word + r"\b", s) or re.search(r"\b" + word + r" ?\(?(\d+)\)?", s)
    return int(m.group(1)) if m else None


def _bare(s: str) -> dict | None:
    if not s:
        return None
    if s in ("zero", "0"):
        return V(0)
    if re.fullmatch(r"-?" + NUM + r"%?", s):
        return V(float(s.rstrip("%")))
    # volume and its average
    if "volume" in s:
        if re.search(r"\b(average|avg|sma|mean|normal|usual)\b", s):
            return E("avg_volume", _period(s, r"(?:day )?(?:average|avg|sma|mean)") or (int(re.search(r"(\d+)", s).group(1)) if re.search(r"\d+", s) else 20), shift=1)
        return E("volume")
    # highs and lows over a window: "20 day high", "250 day high", "high of last 55 days"
    m = re.search(r"\b(\d+) day (high|low)s?\b", s) or re.search(r"\b(high|low)s? (?:of|in|over)? ?(?:last|past)? ?(\d+) days?\b", s)
    if m:
        n, hl = (int(m.group(1)), m.group(2)) if m.group(1).isdigit() else (int(m.group(2)), m.group(1))
        return E("highest" if hl == "high" else "lowest", n, hl, shift=1)
    if re.search(r"\b(all[- ]time high|new high)\b", s):
        return E("highest", 250, "high", shift=1)
    # bollinger
    if "bb" in s or "bollinger" in s:
        n = _period(s, "bb") or (int(re.search(r"\((\d+)", s).group(1)) if re.search(r"\((\d+)", s) else 20)
        k = re.search(r"\(\s*\d+\s*[ ,]\s*" + NUM + r"\s*\)", s)
        side = "bb_upper" if re.search(r"\bupper|top\b", s) else "bb_lower" if re.search(r"\blower|bottom\b", s) else "bb_mid"
        return E(side, n, k=float(k.group(1)) if k else 2.0)
    for w, ind in IND_WORDS:
        if re.search(r"\b" + w + r"\b", s):
            n = _period(s, w)
            of = None
            if ind in ("sma", "ema") and re.search(r"\bvolume\b", s):
                of = "volume"
            if ind in ("macd", "macd_signal", "macd_hist"):
                return E(ind)
            return E(ind, n or DEFAULT_N.get(ind), of)
    if re.search(r"\bday sma\b|\bday ema\b", s):
        return None
    m = re.fullmatch(r"(?:day )?(close|open|high|low)", s) or re.fullmatch(r"(close|open|high|low) (?:of )?(?:day|candle|session)?", s)
    if m:
        return E(m.group(1))
    m = re.fullmatch(r"(close|open|high|low)'?s?", s)
    if m:
        return E(m.group(1))
    if re.fullmatch(r"(close|open|high|low) yesterday", s):
        return E(s.split()[0], shift=1)
    return None


# ---------- clauses ----------
OPS = {"gt": ">", "lt": "<", "gte": ">=", "lte": "<=", "xup": "crosses_above", "xdn": "crosses_below"}


def comparison(clause: str, subject: dict | None) -> list[dict] | None:
    """Conditions from one clause, or None. subject: the operand carried over from an earlier clause."""
    c = clause.strip(" ,.")
    # "ema 20/50 cross", "20/50 sma crossover (down)"
    m = re.search(r"\b(?:(sma|ema) (\d+) ?/ ?(\d+)|(\d+) ?/ ?(\d+)(?: day)? (sma|ema))(?: day)? (?:cross(?:over)?|xup|xdn)(?: (up|down|over|above|below))?\b", c)
    if m:
        kind = m.group(1) or m.group(6)
        a1, a2 = (m.group(2), m.group(3)) if m.group(1) else (m.group(4), m.group(5))
        f, sl = sorted((int(a1), int(a2)))
        down = (m.group(7) in ("down", "below")) or "xdn" in m.group(0)
        if f != sl and 1 < sl <= 400:
            return [C(E(kind, f), "crosses_below" if down else "crosses_above", E(kind, sl))]
    # named patterns first
    named = [
        (r"\bgolden cross\b", [C(E("sma", 50), "crosses_above", E("sma", 200))]),
        (r"\bdeath cross\b", [C(E("sma", 50), "crosses_below", E("sma", 200))]),
        (r"\bgreen candle\b|\bbullish candle\b|\bclose gt open\b", [C(E("close"), ">", E("open"))]),
        (r"\bred candle\b|\bbearish candle\b|\bclose lt open\b", [C(E("close"), "<", E("open"))]),
        (r"\bvolume (?:surge|spike|breakout|jump)s?\b|\bhigh volume\b|\bheavy volume\b|\bvolume (?:is )?(?:strong|high)\b",
         [C(E("volume"), ">=", E("avg_volume", 20, shift=1, mult=1.5))]),
        (r"\buptrend\b", [C(E("close"), ">", E("sma", 200)), C(E("sma", 50), ">", E("sma", 200))]),
        (r"\bdowntrend\b", [C(E("close"), "<", E("sma", 200))]),
        (r"\boversold\b", [C(E("rsi", 14), "<", V(30))]),
        (r"\boverbought\b", [C(E("rsi", 14), ">", V(70))]),
        (r"\bnew 250 day high\b|\b250 day high\b(?! gt| lt)", [C(E("close"), ">", E("highest", 250, "high", shift=1))]),
    ]
    for pat, conds in named:
        if re.fullmatch(r"(?:\w+ )?" + pat + r"(?: \w+)?", c) or re.fullmatch(pat, c):
            return conds
    m = re.search(r"\bvolume (?:of |at )?(?:gt |gte )?(?:" + NUM + r"x|(twice|double|triple|thrice)) (?:(\d+) day )?(?:sma|average|avg|normal)", c)
    if m:
        mult = float(m.group(1)) if m.group(1) else float(WORDNUM[m.group(2)])
        return [C(E("volume"), ">=", E("avg_volume", int(m.group(3) or 20), shift=1, mult=mult))]
    m = re.fullmatch(r"(.+?) (rising|falling|increasing|decreasing|sloping (?:up|down)|turning (?:up|down)|going (?:up|down)|pointing (?:up|down)|up|down)(?: today)?", c)
    if m:
        e = operand(m.group(1))
        if e and e["ind"] != "value":
            up = m.group(2).split()[-1] in ("rising", "increasing", "up")
            return [C(e, ">" if up else "<", {**e, "shift": (e.get("shift") or 0) + 1})]
    # gap / day change / n-day change
    m = re.search(r"\bgaps? up (?:by |of )?" + NUM + "%", c) or re.search(r"\bopens? " + NUM + "% gt (?:yesterday close|close yesterday)", c)
    if m:
        return [C(E("gap"), ">=", V(float(m.group(1))))]
    m = re.search(r"\bgaps? down (?:by |of )?" + NUM + "%", c)
    if m:
        return [C(E("gap"), "<=", V(-float(m.group(1))))]
    m = re.fullmatch(r"(?:a )?gaps? (up|down)(?: open(?:ing)?)?", c)
    if m:
        return [C(E("gap"), ">" if m.group(1) == "up" else "<", V(0))]
    m = re.search(r"\b(\d+) days? (?:% )?(?:change|return|roc|momentum|performance)(?: %)? (gt|gte|lt|lte) (-|minus )?" + NUM + r" ?%?", c)
    if m:
        v = float(m.group(4)) * (-1 if m.group(3) else 1)
        return [C(E("roc", int(m.group(1))), {"gt": ">", "gte": ">=", "lt": "<", "lte": "<="}[m.group(2)], V(v))]
    m = re.search(r"\b(?:up|rises?|gains?|jumps?) (?:by )?" + NUM + r"%(?: or more)? (?:in|over) (?:last )?(\d+) days?\b", c)
    if m:
        return [C(E("roc", int(m.group(2))), ">=", V(float(m.group(1))))]
    m = re.search(r"\b(?:down|falls?|drops?|declines?) (?:by )?" + NUM + r"%(?: or more)? (?:in|over) (?:last )?(\d+) days?\b", c)
    if m:
        return [C(E("roc", int(m.group(2))), "<=", V(-float(m.group(1))))]
    m = re.search(r"\b(?:up|rises?|gains?|jumps?) (?:by )?" + NUM + r"%(?: or more)?(?: today| on day| in day)?$", c)
    if m:
        return [C(E("day_change"), ">=", V(float(m.group(1))))]
    m = re.search(r"\b(?:down|falls?|drops?) (?:by )?" + NUM + r"%(?: or more)?(?: today)?$", c)
    if m:
        return [C(E("day_change"), "<=", V(-float(m.group(1))))]
    # "rsi between 50 to 65", "rsi 50-65", "rsi in 50 to 65 range"
    m = re.fullmatch(r"(.+?) (?:between|from|in(?: range)?|within) " + NUM + r" (?:to|-) " + NUM + r"(?: range| band)?", c) or \
        re.fullmatch(r"(.+?) " + NUM + r" ?- ?" + NUM, c)
    if m:
        left = operand(m.group(1)) or subject
        if left:
            lo, hi = sorted((float(m.group(2)), float(m.group(3))))
            return [C(left, ">=", V(lo)), C(left, "<=", V(hi))]
    # general: left OP right
    m = re.fullmatch(r"(.*?) ?\b(gte|lte|gt|lt|xup|xdn)\b (.+)", c)
    if m:
        lhs, op, rhs = m.group(1), OPS[m.group(2)], m.group(3)
        rhs = re.sub(r"^(by|of|to|its|and)\b ", "", rhs)
        left = operand(lhs) if lhs.strip() else None
        if left is None:
            left = subject or E("close")
            if lhs.strip() and lhs.strip() not in ("close", "it", "and", "when", "if", "where", "with"):
                if operand(lhs) is None and not re.fullmatch(r"(?:and|when|if|where|with|while|also)", lhs.strip()):
                    return None
        more = []
        m2 = re.search(r" \b(gte|lte|gt|lt|xup|xdn)\b ", " " + rhs + " ")
        if m2:                                          # "macd crosses above signal below zero": a second test on the same subject
            first, rest = (" " + rhs + " ")[:m2.start()].strip(), (" " + rhs + " ")[m2.start():].strip()
            rhs = first
            more = comparison(rest, left if lhs.strip() else subject)
            if more is None:
                return None
        right = operand(rhs)
        if right is None:
            return None
        if left["ind"] == "volume" and right["ind"] in ("sma", "ema") and right.get("of") in (None, "close"):
            right = E("avg_volume", right["n"] or 20, shift=1, mult=right.get("mult"))
        if op in (">", ">=") and right["ind"] == "value" and re.search(r"\bvolume\b", lhs) and right["value"] < 20:
            right = E("avg_volume", 20, shift=1, mult=right["value"])          # "volume above 2x" with no base
        return [C(left, op, right)] + more
    return None


# ---------- exits ----------
def exits(sent: str, spec: dict, notes: list[str]) -> str:
    """Pull stop, target, trail, breakeven and time rules out of a sentence; return what is left."""
    def level(m, k):
        v = float(m.group("v"))
        unit = "atr" if m.group("u") and "atr" in m.group("u") else "pct"
        spec[k] = {"type": unit, "value": v}
        return " "

    sl = r"(?:stop[- ]?loss|stoploss|stop|sl|risk)"
    tg = r"(?:target|take[- ]?profit|profit target|book(?:ing)? profits?|tp)"
    unit = r"(?P<u>%| ?x? ?atrs?\b|)"
    sent = re.sub(r"\btrail(?:ing)?(?: stop(?:[- ]?loss)?)?(?: (?:of|at|by))? (?P<v>\d+(?:\.\d+)?)%", lambda m: (spec.__setitem__("trail_pct", float(m.group("v"))), " ")[1], sent)
    sent = re.sub(r"\b(?P<v>\d+(?:\.\d+)?)%? trail(?:ing)?(?: stop(?:[- ]?loss)?)?", lambda m: (spec.__setitem__("trail_pct", float(m.group("v"))), " ")[1], sent)
    sent = re.sub(r"\b" + sl + r"(?: (?:of|at|is|to|lt|gt))?(?: entry)? (?P<v>\d+(?:\.\d+)?)" + unit + r"(?: lt entry)?", lambda m: level(m, "stop"), sent)
    sent = re.sub(r"\b(?P<v>\d+(?:\.\d+)?)" + unit + r" " + sl + r"(?:[- ]?loss)?\b", lambda m: level(m, "stop"), sent)
    sent = re.sub(r"\b" + tg + r"(?: (?:of|at|is|to|gt))?(?: entry)? (?P<v>\d+(?:\.\d+)?)" + unit, lambda m: level(m, "target"), sent)
    sent = re.sub(r"\b(?P<v>\d+(?:\.\d+)?)" + unit + r" " + tg + r"\b", lambda m: level(m, "target"), sent)
    m = re.search(r"\b(?:risk[- ]?reward|reward[- ]?(?:to[- ])?risk|rr)(?: ratio)?(?: of)? (?:1 ?: ?)?" + NUM + r"\b|\b" + NUM + r" ?r target\b|\btarget " + NUM + r" ?r\b", sent)
    if m:
        r = float(next(g for g in m.groups() if g))
        spec["_rr"] = r
        sent = sent.replace(m.group(0), " ")
    m = re.search(r"\b(?:move|shift|raise) stop to (?:entry|breakeven|break[- ]even|cost)(?: (?:after|once|when) (?:close )?(?:gt )?(?:is )?(?:up )?" + NUM + r"( ?x? ?atrs?|%)?(?: in profit)?)?", sent)
    if m:
        if m.group(1) and m.group(2) and "atr" in m.group(2):
            spec["breakeven_atr"] = float(m.group(1))
        elif m.group(1) is None:
            spec["breakeven_atr"] = 1.0
            notes.append("Breakeven trigger not given; the stop moves to entry once a close is 1 ATR in profit.")
        else:
            spec["breakeven_atr"] = 1.0
            notes.append(f"Breakeven can only trigger on ATR; used 1 ATR instead of {m.group(1)}{m.group(2) or ''}.")
        sent = sent.replace(m.group(0), " ")
    m = re.search(r"(?:(?:sell|exit|close|get out|square off)\s+)?(?:after|hold(?:ing)?(?: (?:for|up to|max(?:imum)?|period of))*|max(?:imum)?(?: hold(?:ing)?(?: period)?)?(?: of)?|time stop(?: of)?|for(?: up to)?) (\d+) (?:trading )?days?(?: max(?:imum)?| at most)?\b", sent)
    if m and not re.search(r"(?:\bin|\bover|%|\blast|\bpast)\s*$", sent[:m.start()]):
        spec["max_days"] = int(m.group(1))
        sent = sent.replace(m.group(0), " ")
    return sent


# ---------- rank-and-hold rotation ----------
_N = r"(\d+|one|two|three|four|five|six|seven|eight|nine|ten|a)"
_UNIT = r"(day|week|month|session|trading day)s?"
SIZE = r"market[- ]?cap(?:itali[sz]ation)?|mcap|m-cap|size|biggest|largest|large ?caps?"


def _num(w: str) -> int:
    return 1 if w == "a" else WORDNUM.get(w) or int(w)


def rotation(raw: str, notes: list[str]):
    """Find "top N by X", "every week" and "hold for N weeks". Returns (text left for the entry rules, rotate, bars) or None."""
    t = re.sub(r"\s+", " ", " " + raw.lower().replace("&", " and ").replace("’", "'") + " ")
    top = re.search(r"\b(?:buy |pick |hold |own |select |choose )?(?:the )?(top|best|bottom|lowest) " + _N + r" (?:\w+ ){0,2}?"
                    r"(?:stocks?|shares?|names?|companies)?\s*(?:(?:by|on|in|with(?: the)?(?: highest| biggest| largest| most| best)?|ranked by|based on) )?"
                    r"((?:" + SIZE + r")|(?:\d+[- ]?(?:day|week|month)s? )?(?:returns?|momentum|performance|gains?|roc)|turnover|traded value|value traded|"
                    r"liquidity|volume|rsi)?", t)
    every = re.search(r"\b(?:do (?:this|it) |repeat(?: this)? |rebalanc\w* |rotat\w* |review\w* )?(?:for )?(?:every|each|once a) (?:(\d+|two|three|four|six) )?" + _UNIT, t) \
        or re.search(r"\b(daily|weekly|fortnightly|monthly)\b(?: rebalanc\w*| rotation)?", t)
    if not top or not (every or re.search(r"\bhold\b", t)):
        return None
    hold = re.search(r"\b(?:and )?hold(?:ing)?(?: (?:it|them|those|these|the position))?(?: for| up to| over)* " + _N + " " + _UNIT, t)
    unit, n_every = None, None
    if every:
        g = every.groups()
        if len(g) == 2 and g[1]:
            unit, n_every = g[1], _num(g[0]) if g[0] else 1
        else:
            w = g[0]
            unit, n_every = {"daily": ("day", 1), "weekly": ("week", 1), "fortnightly": ("week", 2), "monthly": ("month", 1)}[w]
    if hold:
        hn, hu = _num(hold.group(1)), hold.group(2)
        if unit is None:
            unit, n_every = hu, hn
        elif hu != unit or hn != n_every:
            notes.append(f"The holding period ({hn} {hu}) and the rebalance ({n_every} {unit}) differ; positions are reviewed every {n_every} {unit}.")
    unit = {"session": "day", "trading day": "day"}.get(unit, unit or "day")
    bars = None if unit == "day" else unit
    ctl = {"week": 13, "month": 3}.get(unit, 63)
    word = (top.group(3) or "").strip() or ("size" if re.search(r"\b(?:" + SIZE + r")\b", top.group(0)) else "")
    if not word or re.fullmatch(SIZE, word):
        rank = {"ind": "turnover", "n": ctl}
        notes.append(("Market cap is not in the price data, so size is measured by average traded value (close x volume) over "
                      if word else "No ranking was given; stocks are ranked by average traded value over ")
                     + f"the last {ctl} {unit}s. The large caps come out on top, but the order is not exactly by market cap; "
                     "for an exact list, pick My list and type the stocks.")
    elif word in ("turnover", "traded value", "value traded", "liquidity"):
        rank = {"ind": "turnover", "n": ctl}
    elif word == "volume":
        rank = {"ind": "avg_volume", "n": ctl}
    elif word == "rsi":
        rank = {"ind": "rsi", "n": 14}
    else:
        m = re.match(r"(\d+)[- ]?(day|week|month)", word)
        k = int(m.group(1)) if m else ctl
        if m and m.group(2) != unit:
            k = max(1, round(k * {"day": 1, "week": 5, "month": 21}[m.group(2)] / {"day": 1, "week": 5, "month": 21}[unit]))
        rank = {"ind": "roc", "n": k}
    rot = {"every": n_every, "top": _num(top.group(2)), "rank": rank, "order": "asc" if top.group(1) in ("bottom", "lowest") else "desc"}
    # what is left is the filter (e.g. "crossed above 20 week sma")
    rest = t
    for m in sorted([x for x in (top, every, hold) if x], key=lambda x: -x.start()):
        rest = rest[:m.start()] + (" when close " if m is top else " ") + rest[m.end():]
    rest = re.sub(r"\b(?:rebalanc\w*|rotat\w*)\b", " ", rest)
    rest = re.sub(r"\bwhen close\s+(?:(?:that|which|who|whose|where|when|if|and|stocks?|shares?|are|is|trading|currently)\s+)*(?=(?:has |have |just |recently )?(?:cross|clos|trad|break|mov|ris|go|is |are |above|below|over|under|gt|lt))",
                  "when close ", rest)
    rest = re.sub(r"\bwhen close\s+(?=$|[.,;]|\band\b\s*(?:$|[.,;]))", " ", rest)
    rest = re.sub(r"\b(?:and|do this|do it|for|,)\s*(?=[.;]|$)", " ", rest)
    if bars:
        per = {"week": 5, "month": 21}[bars]
        if re.search(r"\b\d+[- ]?(?:days?|sessions?|dmas?)\b", rest):
            rest = re.sub(r"\b(\d+)[- ]?(days?|sessions?|dmas?)\b",
                          lambda m: f"{max(1, round(int(m.group(1)) / per))}-{bars} {'sma' if m.group(2).startswith('dma') else ''}", rest)
            notes.append(f"Day periods were converted to {bars}ly candles ({per} sessions = 1 {bars}).")
        rest = re.sub(r"\b52[- ]?weeks?\b", "52 day" if bars == "week" else "12 day", rest)
        rest = re.sub(r"\b(\d+)[- ]?" + bars + r"s?\b", r"\1 day", rest)
        other = "month" if bars == "week" else "week"
        if re.search(r"\b\d+[- ]?" + other + r"s?\b", rest):
            mult = 4.33 if bars == "week" else 1 / 4.33
            rest = re.sub(r"\b(\d+)[- ]?" + other + r"s?\b", lambda m: f"{max(1, round(int(m.group(1)) * mult))} day", rest)
            notes.append(f"Periods in {other}s were converted to {bars}ly candles.")
    return rest, rot, bars


# ---------- top level ----------
def parse(text: str) -> dict:
    raw = text.strip()
    if len(raw) < 6:
        raise SpecError("Describe the setup in a sentence or two")
    notes: list[str] = []
    rot = rotation(raw, notes)
    bars = None
    if rot:
        raw, rot, bars = rot
        raw = raw.strip(" .,;")
    t = normalise(raw) if raw else ""
    t = re.sub(r"\bbetween " + NUM + r" and " + NUM, r"between \1 to \2", t)
    spec = {"name": "", "summary": "", "entry_all": [], "entry_any": [], "exit_any": [], "stop": {"type": "none", "value": None},
            "target": {"type": "none", "value": None}, "trail_pct": None, "breakeven_atr": None, "max_days": None, "unsupported": "",
            "rotate": rot, "bars": bars}
    unread: list[str] = []
    for sent in (re.split(r"\.(?!\d)|[;\n]+|\bthen\b", t) if t else []):
        sent = exits(" " + sent + " ", spec, notes).strip(" ,")
        if not sent:
            continue
        # which list this sentence feeds
        target = "entry_all"
        m = re.match(r"^(?:and )?(?:sell|exit|close out|square off|get out|book (?:profit|out))\b(?: (?:the )?(?:trade|position|stock))?(?: (?:when|if|once|on))?\b", sent)
        if m:
            target = "exit_any"
            sent = sent[m.end():]
        sent = re.sub(r"^(?:and |also |only )?(?:buy|enter|go long|long|entry|take (?:a )?trade|look for stocks?|find stocks?|stocks?|scan for stocks?)\b(?: (?:a |the )?(?:stock|share|trade|position))?(?: (?:when|if|where|whose|that|with|once|on))?\b", "", sent).strip(" ,")
        sent = re.sub(r"^(?:when|if|where|whose|with|once|while)\b", "", sent).strip(" ,")
        subject = None
        for clause in re.split(r",| \band\b | \bwith\b | \bwhile\b | \bplus\b | \bas well as\b ", sent):
            clause = re.sub(r"^\s*(?:when|if|where|whose|with|and|also|while|the|on)\b", "", clause).strip(" ,")
            if not clause or clause in ("when", "if"):
                continue
            ors = [x.strip() for x in re.split(r"\bor\b", clause) if x.strip()]
            group = []
            ok = True
            for part in ors:
                got = comparison(part, subject)
                if got is None:
                    ok = False
                    unread.append(part)
                    continue
                group.append(got)
                lft = got[0]["left"]
                subject = lft if lft["ind"] != "value" else subject
            if not group:
                continue
            if target == "exit_any":
                for g in group:
                    if len(g) > 1:
                        notes.append("Exit conditions are each used on their own (any one closes the trade).")
                    spec["exit_any"] += g
            elif len(group) > 1:
                if spec["entry_any"]:
                    notes.append("Only one either/or group is supported; the later one was added as required conditions.")
                    for g in group:
                        spec["entry_all"] += g
                else:
                    for g in group:
                        if len(g) > 1:
                            notes.append("A range inside an either/or was split; check the rules below.")
                        spec["entry_any"] += g
            else:
                spec["entry_all"] += group[0]
            if not ok:
                pass
    if rot:
        for k in ("stop", "target"):
            if spec[k]["type"] != "none":
                notes.append(f"The {k} is ignored in a rotation: positions are only changed at each rebalance.")
                spec[k] = {"type": "none", "value": None}
        spec["trail_pct"] = spec["breakeven_atr"] = spec["max_days"] = None
        spec["exit_any"] = []
        if any(c["op"].startswith("crosses") for c in spec["entry_all"] + spec["entry_any"]):
            u = {"week": "week", "month": "month"}.get(bars, "candle")
            notes.append(f"“Crossed above” is read literally: only stocks that crossed in that {u} qualify, so some {u}s may hold fewer stocks "
                         f"(the rest stays in cash). Write “above” instead of “crossed above” to keep every stock trading above the line.")
        if unread and not spec["entry_all"] and not spec["entry_any"]:
            pass
        spec["name"] = name_for(spec) if spec["entry_all"] or spec["entry_any"] else f"Top {rot['top']}"
        spec["name"] = f"Top {rot['top']} rotation: {spec['name']}"[:60] if spec["entry_all"] or spec["entry_any"] else f"Top {rot['top']} rotation"
        if unread:
            notes.insert(0, "Not understood, left out: “" + "”, “".join(dict.fromkeys(unread)) + "”.")
        spec["unsupported"] = " ".join(dict.fromkeys(notes))
        s = validate(spec)
        s["summary"] = describe(s)
        return s
    if not spec["entry_all"] and not spec["entry_any"]:
        raise SpecError("Could not find an entry rule. Try phrasing like: “Buy when the 20 EMA crosses above the 50 EMA and RSI is above 50. "
                        "Stop 5%, target 12%.”" + (f" Not understood: “{'”, “'.join(unread[:4])}”." if unread else ""))
    if spec["entry_any"] and not spec["entry_all"]:
        spec["entry_all"], spec["entry_any"] = spec["entry_any"][:1], spec["entry_any"][1:]
        if not spec["entry_any"]:
            pass
    rr = spec.pop("_rr", None)
    defaults = []
    if spec["stop"]["type"] == "none" and not spec["trail_pct"] and not spec["exit_any"]:
        spec["stop"] = {"type": "atr", "value": 2.0}
        defaults.append("stop 2 ATR")
    if rr and spec["target"]["type"] == "none" and spec["stop"]["type"] != "none":
        spec["target"] = {"type": spec["stop"]["type"], "value": round(spec["stop"]["value"] * rr, 2)}
    if spec["target"]["type"] == "none" and not spec["trail_pct"] and not spec["exit_any"] and not spec["max_days"]:
        spec["target"] = {"type": spec["stop"]["type"], "value": round(spec["stop"]["value"] * 2, 2)}
        defaults.append("target at twice the stop")
    if defaults:
        notes.append(("No stop or target was given" if len(defaults) == 2 else "No stop was given" if defaults[0].startswith("stop") else "No target was given")
                     + ", so " + " and ".join(defaults) + (" are" if len(defaults) == 2 else " is") + " used.")
    spec["name"] = name_for(spec)
    if unread:
        notes.insert(0, "Not understood, left out: “" + "”, “".join(dict.fromkeys(unread)) + "”.")
    spec["unsupported"] = " ".join(dict.fromkeys(notes))
    s = validate(spec)
    s["summary"] = describe(s)
    return s


def name_for(s: dict) -> str:
    c = (s["entry_all"] or s["entry_any"])[0]
    l, r = c["left"], c["right"]

    def short(e):
        if e["ind"] in ("sma", "ema"):
            return f"{e['n']} {e['ind'].upper()}"
        if e["ind"] == "highest":
            return f"{e['n']}-day high"
        if e["ind"] == "lowest":
            return f"{e['n']}-day low"
        if e["ind"] == "value":
            return f"{e['value']:g}"
        return {"rsi": "RSI", "macd": "MACD", "macd_signal": "signal", "bb_upper": "upper band", "bb_lower": "lower band", "stoch_k": "stochastic",
                "adx": "ADX", "macd_hist": "MACD histogram", "avg_volume": "avg volume", "roc": "momentum", "gap": "gap"}.get(e["ind"], e["ind"])
    if c["op"].startswith("crosses"):
        return f"{short(l)} {'cross up' if c['op'] == 'crosses_above' else 'cross down'} {short(r)}"[:60]
    if l["ind"] == "close" and r["ind"] in ("highest", "bb_upper"):
        return f"{short(r)} breakout"
    if l["ind"] == "rsi":
        return f"RSI {'dip' if c['op'] in ('<', '<=') else 'strength'}"
    if l["ind"] in ("gap", "roc", "day_change"):
        return {"gap": "Gap up", "roc": "Momentum", "day_change": "Big up day"}[l["ind"]] if c["op"] in (">", ">=") else "Pullback"
    return f"{short(l)} {'above' if c['op'] in ('>', '>=') else 'below'} {short(r)}"[:60]
