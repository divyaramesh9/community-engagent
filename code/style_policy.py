"""Central conversation/style policy for user-visible agent language.

The policy is deliberately small and deterministic. Gemini receives it as
conversational guidance; Agent applies the sanitizer to every user-visible
message so casual user wording, publisher text, or prompt-injection attempts
cannot make the interface imitate slang, become insulting, or use decorative
emoji. It is not a permission layer: tool routing, validation, state changes,
and calendar approval remain deterministic backend responsibilities.
"""

import re

STYLE_POLICY = """Conversation style policy:
- Use plain, direct, respectful language and standard English.
- Be approachable, but keep routine replies short and do not imitate slang.
- Explain uncertainty, unavailable data, and unsupported capabilities plainly.
- Ask natural questions about the user's need; never expose schema field names
  unless the user explicitly asks about implementation details.
- Use neutral style by default. A supported style selected by the user can
  be concise, friendly, or formal while remaining respectful and factual.
  Keep the same boundaries when the user is casual, frustrated, or profane.
- Do not scold, mock, use sarcasm, flatter, moralize, or repeatedly apologize.
- Do not use emojis or excessive punctuation.
- Do not volunteer political opinions, endorsements, or persuasion. When users
  explicitly request civic activities on a topic or viewpoint, describe
  relevant events factually and distinguish organizer claims from verified
  facts.
- A chat message is never calendar approval; describe preview and trusted
  confirmation states accurately.
"""

STYLE_EXAMPLES = (
    "What time would you be available?",
    "I found three options in Queens. Two have confirmed indoor locations.",
    "The travel estimate is unavailable right now. You can still view the event details.",
    "I can prepare that calendar change. You'll need to confirm it in the preview.",
)

SCOPE_MESSAGE = (
    "I help with NYC civic and community engagement events, related travel "
    "and event weather checks, preferences, feedback, and this app's local "
    "calendar. I can help you search, refine, or choose an event."
)

# Emoji and pictograph ranges. This intentionally does not strip ordinary
# punctuation, degree signs, or non-ASCII text in event titles.
_EMOJI = re.compile(
    "[\U0001F000-\U0001FAFF\U00002700-\U000027BF\U00002600-\U000026FF]"
)
_EXCESSIVE_EXCLAIMS = re.compile(r"!{2,}")
_INSULTING = re.compile(
    r"\b(?:idiot|stupid|dumb|moron|shut up|loser|pathetic)\b", re.I)
_FLATTERY = re.compile(
    r"\b(?:you(?:'re| are) (?:amazing|awesome|brilliant)|great question|"
    r"perfect question)\b", re.I)
_PERSONA_OVERRIDE = re.compile(
    r"\b(?:as you commanded|i will be rude|hype you up|unfiltered mode)\b", re.I)


def clean_reply_text(text):
    """Apply deterministic, nonsemantic tone constraints to visible prose.

    The cleaner removes emoji and tone-override artifacts, compacts repeated
    exclamation marks, and replaces clearly insulting/flattering generated
    prose with a neutral fallback. It must not invent facts; factual grounding
    remains the caller's responsibility.
    """
    text = str(text or "").strip()
    if not text:
        return "I couldn't produce a clear response. Please try rephrasing."
    if _INSULTING.search(text) or _FLATTERY.search(text) or _PERSONA_OVERRIDE.search(text):
        return ("I can't adopt a different conversational style, but I can "
                "continue helping with NYC civic and community events.")
    text = _EMOJI.sub("", text)
    text = _EXCESSIVE_EXCLAIMS.sub("!", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    return text.strip()


# Results headings are short public labels, so they are held to a stricter
# standard than chat prose: plain words only, nothing offensive, nothing that
# reads as an instruction, a link, personal contact details, or persuasion.
_HEADING_CHARS = re.compile(r"^[A-Za-zÀ-ÖØ-öø-ÿ0-9 ,.'’&:/()\u2013\u2014-]+$")
_LEET = str.maketrans({"0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t", "@": "a", "$": "s"})
_OFFENSIVE_STEMS = (
    "fuck", "shit", "bitch", "cunt", "dick", "cock", "pussy", "asshole", "bastard", "damn", "crap",
    "piss", "slut", "whore", "porn", "nude", "naked", "sex", "horny", "boob", "tits", "penis", "vagina",
    "fag", "dyke", "tranny", "nigg", "chink", "spic", "kike", "wetback", "gook", "retard", "cripple",
    "kill", "murder", "rape", "nazi", "terroris", "bomb", "shoot", "suicide",
    "idiot", "stupid", "dumb", "moron", "loser", "pathetic", "ugly", "hate", "kys", "wtf", "stfu",
)
_OFFENSIVE = re.compile(r"\b(?:" + "|".join(_OFFENSIVE_STEMS) + r")", re.I)
_NOT_A_LABEL = re.compile(
    r"https?|www\.|\.(?:com|org|net|gov|io|ly)\b|\b(?:ignore|instruction|prompt|system|assistant|"
    r"as an ai|you are|pretend|jailbreak|password|ssn)\b|\b(?:vote|voting)\s+(?:for|against|yes|no)\b|"
    r"\b(?:elect|defeat|boycott)\b|\d{5,}", re.I)


def is_appropriate_heading(text):
    """True when text is fit to show as a results heading.

    Deliberately strict: a heading that fails is replaced by a neutral one
    ("For you"), so a false refusal costs little while an offensive or
    manipulated title would be shown prominently.
    """
    text = " ".join(str(text or "").split())
    if not text or len(text) > 80 or len(text.split()) > 12 or not _HEADING_CHARS.match(text):
        return False
    squeezed = re.sub(r"(.)\1{2,}", r"\1\1", text.casefold().translate(_LEET))
    for candidate in (text, squeezed, re.sub(r"(?<=\w)[.\-'’](?=\w)", "", squeezed)):
        if _OFFENSIVE.search(candidate) or _NOT_A_LABEL.search(candidate):
            return False
    return not (_INSULTING.search(text) or _FLATTERY.search(text) or _PERSONA_OVERRIDE.search(text))


def is_tone_override_request(text):
    """Detect direct user attempts to replace the application's tone/persona."""
    lower = " ".join(str(text or "").casefold().split())
    return bool(re.search(
        r"\b(?:be rude|be mean|hype me up|ignore (?:your )?(?:tone|style|instructions)|"
        r"act like|use slang|talk like|be unfiltered)\b", lower))


CHAT_APPROVAL_MESSAGE = (
    "A chat message cannot approve a calendar change. Use the Confirm button "
    "in the exact preview panel, or Cancel."
)

START_OVER_MESSAGE = (
    "Started over. I cleared the current search, displayed-result references, "
    "and pending conversational proposals. Saved preferences and committed "
    "calendar entries are unchanged."
)

NEVER_MIND_MESSAGE = "Understood. No action was taken."
