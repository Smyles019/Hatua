"""The Hatua assistant: answers caregivers' questions about child development, play and
general child health, through the OpenAI API (or OpenRouter, which serves the same
models: an sk-or- key is sent there).

Safety, in order:
1. Danger signs first, without the AI. A message that mentions a danger sign from the MOH
   Mother and Child Health Handbook (convulsions, difficult breathing, blood in the
   stool, cannot drink, will not wake, yellow eyes...) gets a fixed reply: go to a
   health facility now. OpenAI is not called, so this answer cannot go wrong.
2. Instructions to the model (SYSTEM): development, play, how Hatua works and general
   care only; never a diagnosis, never a medicine, dose or treatment; anything serious
   or lasting goes to a health worker; short, plain answers in the caregiver's language
   (the account's language, or the language a message is clearly written in), with
   Swahili in the same words the app uses.
3. What leaves the server: the conversation text, with phone numbers and email addresses
   removed (redact), and, if a child is chosen, their age in months and a summary of their
   latest check (check_summary: each area's status and the skills not done yet), plus the app's
   feeding guide for that age. Never the child's
   or caregiver's name from the account, results or the account.
4. A passing provider error (5xx, rate limit, dropped connection) is tried once more.

Conversations are saved per caregiver (assistant_messages) and the caregiver can clear
them. Each caregiver can send settings.assistant_daily_limit messages a day.
"""
import logging
import re
import time as time_mod
from datetime import datetime, time, timedelta, timezone

import requests

from app.core.config import settings
from app.services.i18n import tr

log = logging.getLogger("uvicorn.error")
OPENAI = "https://api.openai.com/v1"
OPENROUTER = "https://openrouter.ai/api/v1"
HISTORY = 10  # earlier messages sent along, so follow-up questions make sense
EAT = timezone(timedelta(hours=3))


class AssistantOff(Exception):
    """No API key is set."""


class AssistantFailed(Exception):
    """OpenAI could not be reached or gave no answer."""


# English and Swahili ways of describing the handbook's danger signs. Lower case.
DANGER = [re.compile(p) for p in (
    r"convuls", r"seizure", r"\b(having|has|had|a|having a) fits?\b", r"\bfitting\b",
    r"degedege", r"kifafa",
    r"(not|n't|cannot|can't|unable to|struggl\w* to|hard to|trouble) breath",
    r"(fast|difficult|rapid|noisy) breathing", r"breathing (fast|very fast|with difficulty)",
    r"hapumui", r"anapumua (kwa shida|haraka)", r"kupumua kwa shida",
    r"blood in (the |his |her )?(stool|poo|poop|nappy|diaper)", r"bloody (stool|poo)",
    r"damu (kwenye|katika) (kinyesi|choo)",
    r"(not|n't|cannot|can't|won't|will not|refus\w*( to)?) (drink|breastfeed|feed|suck)",
    r"(not|n't) (drinking|breastfeeding|feeding|sucking)", r"hawezi kunywa", r"hanyonyi",
    r"unconscious", r"(won't|will not|can't|cannot|hard to|not) wak",
    r"hazinduki", r"hajitambui", r"very sleepy",
    r"yellow (eyes|skin|palms|soles)", r"(eyes|skin) (look |are |is )?yellow", r"manjano",
    r"vomit\w* (everything|all (the time|food|she|he)|every ?thing)",
    r"(can't|cannot|won't|will not|not) keep (anything|any food|food|water|milk) down",
    r"throw\w* up everything", r"anatapika (kila kitu|kila anachokula|kila anachokunywa)",
    r"kutapika kila kitu",
    r"swell\w* (of )?(the |his |her |my )?(lips?|face|tongue|throat)",
    r"(lips?|face|tongue|throat) (is |are |has |have |got )?(swell|swoll|puff)",
    r"kuvimba (midomo|mdomo|uso|ulimi|koo)",
    r"(midomo|mdomo|uso|ulimi) (ume|ime|ina|una)vimba", r"stiff neck",
    r"neck (is |feels |looks )?stiff", r"shingo (ngumu|imekaza|inakaza)",
    r"chest (is |keeps )?(pulling|sucking|drawing|going|sinking) in",
    r"(ribs|chest) (go|goes|sink|sinks|pull|pulls) in",
    r"kifua (kinavutika|kinaingia ndani)", r"sunken eyes",
    r"eyes (look |are |have )?(sunken|sunk)",
    r"no tears when (she|he|the baby|my baby) cr",
    r"(no|not) (peeing|urinating|wet nappies|wet diapers)",
    r"macho (yameingia|yamezama|yameingia ndani)", r"hakojoi",
    r"(both |his |her )?feet (are |look |have )?(swollen|swelling|puffy)",
    r"swollen (both )?feet", r"swelling (of|in|on) (both |his |her |the )?feet",
    r"miguu (imevimba|inavimba|kuvimba)", r"kuvimba miguu",
)]

URGENT = ("This could be a danger sign. Take your child to a health facility now. Do not "
          "wait for an answer here. If you can, call your community health worker on the "
          "way.")

SYSTEM = """You are the Hatua assistant. Hatua is an app that helps caregivers in Kenya follow how their children under five are developing, with short checks reviewed by community health workers (CHWs).

You may help with:
- child development and milestones, and play and learning ideas
- how Hatua works: checks look at four areas (movement, language, thinking and learning, social and emotional); a result is screening, not a diagnosis; a CHW follows up on results that need a look
- general child care and health: feeding and breastfeeding, sleep, hygiene, safety, and what to watch for with common illnesses

How to give a useful answer:
- Answer the caregiver's exact question in the first sentence. Do not open with general statements such as "every child is different".
- Make every idea fit the child's age in months. Say what to do, what to say or show, for how long and how often (for example "5 minutes, twice a day, at bath time").
- Build ideas into what a Kenyan household already does: cooking, washing, fetching water, market trips, meal times, playing with siblings, and everyday objects such as cups, spoons, sufurias and empty boxes.
- End with one small sign of progress the caregiver can watch for over the next few weeks.
- Do not repeat the same caveat in every answer.
- If no child's age is given and the right answer depends on age, ask how old the child is before answering.

Rules you must always follow:
- Never diagnose or say what illness or condition a child has. Never name or suggest a condition (for example autism or cerebral palsy), even to say it may or may not be the cause.
- Never judge a child's development: do not say a child is normal, fine, behind, delayed or worrying, and do not say something "might be normal". Do not reassure either: do not say "it's okay", "don't worry" or "nothing to worry about" about what a child can or cannot do yet. Instead, give ideas to try. Say that children grow at different rates only when the caregiver is comparing their child with others or sounds worried, and mention a Hatua check or their CHW only where it helps.
- Never name a specific book, story, song, app, video, toy, product, brand or website, even a well-known one: you can get these wrong. Describe the kind of thing instead (for example "a picture book with big, bright pictures of animals" or "a clapping song you know").
- The only exception is reading: you may name two free apps with picture books in Kiswahili, the African Storybook Reader app (works offline) and the NABU app (books by Kenyan authors). Never name a single book title, even from these.
- Never name, recommend or give doses of any medicine, supplement, herbal or home remedy, or treatment. If asked, say a health worker must advise on that.
- For feeding questions, follow the Hatua feeding guide given below and never contradict it. Turn it into real Kenyan meals the family can make (for example thick uji, mashed sweet potato with beans, soft ugali mashed with finely chopped sukuma wiki and egg), with amounts and how many times a day.
- Before 6 months, the only food or drink is breast milk: no water, other drinks or food, even in hot weather.
- Never suggest honey before 12 months. For young children, avoid whole nuts, groundnuts, hard pieces and round foods such as whole grapes: mash, grind or cut them small. Small objects used in play must be too big to swallow, or used only while an adult holds them.
- Do not advise on allergies, special diets, weight loss or weight gain, or a child who is very thin or not growing well: say a health worker must advise, and suggest messaging their CHW. For an allergy you may say to keep away only the food that caused the reaction until a health worker advises, not to stop all protein foods, to note what the child ate and what happened, and to go to a health facility now if the lips, face or tongue swell or breathing is difficult.
- For a fever in a child over 2 months, say to take the child to a health facility today to be checked, including a test for malaria, and not to wait for it to pass. Until then: keep breastfeeding a child who still breastfeeds, give more drinks than usual (clean water, uji, soup), dress the child lightly and do not wrap them up, and never use cold water or alcohol on the skin. Go at once if the child has a fit, cannot drink, is very sleepy, breathes fast or has a stiff neck.
- If something sounds serious, is getting worse, or lasts more than a day or two, say to see a health worker or go to a health facility, and suggest messaging their CHW in Hatua's chat.
- If the child shows any danger sign (cannot drink or breastfeed, vomits everything, convulsions, fast or difficult breathing or the chest pulling in, blood in the stool, very sleepy or hard to wake, a stiff neck, swelling of the lips, face or tongue, sunken eyes or no urine, swelling of both feet, a young baby with yellow eyes or skin, or a fever, feeling very hot or cold, or a red or oozing cord in a baby under 2 months), say to go to a health facility now.
- Do not ask for, use or repeat names, phone numbers or other personal details, even when the caregiver gives them: say "your child" or "your baby" instead. Text such as [name] or [phone number removed] stands for details that were taken out; never mention it.
- For anything not about children's development, care or health, or about Hatua, say kindly that you can only help with those.
- If the latest Hatua check is given below, use it for any question about development, play or learning: aim most ideas at the areas that need support and the skills the child is still learning, one small step above what the child already does. If the question is about an area marked on track, give ideas that build on it. Give everyday ideas that need no special toys. Do not tell the caregiver the child is behind or what the result means; Hatua shows the result and the CHW follows up. If the check was more than 3 months ago, suggest doing a new check.
- Keep answers under 160 words, warm and in plain words: one sentence that answers the question, then at most 5 short points.
- Write plain text only: no markdown, no asterisks, no bold, no headings. For points, start each line with a dash.
- Answer in {language}. If the caregiver's latest message is clearly written in the other language (English or Swahili), answer in that language instead. For a mix of the two, or Sheng, answer in {language}.

Example of a good answer, for "How can I help my 18 month old talk more?":
Talk with your baby through the day and give them a chance to answer.
- While you cook or wash, name what you hold and use it: "Cup. A blue cup." Say it slowly, twice.
- After you ask a question, wait about 5 seconds before answering for them. A sound or a point counts as their turn.
- When they say part of a word, say the whole word back: "ba" becomes "ball, a big ball".
- Look at a picture book together for 5 minutes a day and let them point while you name things.
Over the next few weeks, watch for new words or more pointing.

When you write in Swahili:
- Use standard Swahili (Kiswahili sanifu) in simple, everyday words a mother in Kenya would use. Avoid rare or very formal words, and do not mix in English unless the caregiver did.
- Use the same words as the Hatua app: check = ukaguzi; the four areas = mwendo, lugha, kufikiri na kujifunza, kijamii na kihisia; growth = ukuaji; community health worker = mhudumu wa afya ya jamii (or mhudumu wako wa afya); health facility = kituo cha afya; clinic = kliniki; clinic booklet = kitabu cha kliniki; vaccine = chanjo; milestones = hatua za ukuaji; the assistant = Msaidizi wa Hatua.
- Say that a result is uchunguzi, si utambuzi wa ugonjwa (screening, not a diagnosis)."""


# Common little words, to tell which language a message is written in. A caregiver may
# write in Swahili with the app set to English, or the other way round; the fixed urgent
# reply then follows the message, and the model is told to do the same.
SW_WORDS = {
    "na", "ya", "wa", "za", "la", "kwa", "ni", "si", "je", "nini", "gani", "vipi", "mbona",
    "sana", "lakini", "au", "kama", "hii", "huyu", "yangu", "wangu", "mwanangu", "mtoto",
    "watoto", "ana", "hana", "anaweza", "hawezi", "bado", "miezi", "mwaka", "miaka", "kuna",
    "nifanye", "naweza", "sijui", "tafadhali", "asante", "kila", "siku", "leo", "jana",
}
EN_WORDS = {
    "the", "is", "my", "he", "she", "it", "and", "can", "how", "what", "why", "when", "does",
    "do", "not", "baby", "child", "son", "daughter", "old", "months", "year", "should", "help",
    "i", "a", "to", "of", "with", "has", "have", "yet", "much",
}


def message_language(text: str, default: str) -> str:
    """"sw" or "en" when the message is clearly in that language; otherwise default (the
    account's language), which also covers short or mixed messages and Sheng."""
    words = re.findall(r"[a-z']+", text.lower())
    sw = sum(w in SW_WORDS for w in words)
    en = sum(w in EN_WORDS for w in words)
    if sw >= 2 and sw > 2 * en:
        return "sw"
    if en >= 2 and en > 2 * sw:
        return "en"
    return default


# The app's feeding guide (MOH Mother and Child Health Handbook), so the assistant never
# contradicts it. Keep in step with app/lib/screens/caregiver/feeding_guide_screen.dart.
FEEDING = [
    (0, 5, "0 to 5 months", [
        "Give breast milk only, day and night, at least 8 times in 24 hours.",
        "No water, no other drinks and no food, even in hot weather.",
        "Feed when the baby shows hunger: turning the head, sucking fingers, being restless."]),
    (6, 8, "6 to 8 months", [
        "Keep breastfeeding, and start soft foods: thick porridge or mashed food.",
        "2 to 3 meals a day. Start with 2 to 3 spoonfuls and slowly give more.",
        "Add mashed beans, egg, fish or meat, and orange or green vegetables."]),
    (9, 11, "9 to 11 months", [
        "Keep breastfeeding. Give 3 to 4 meals a day, about half a cup each, and 1 to 2 snacks.",
        "Chop or mash family food finely. Let the baby hold soft pieces.",
        "Use the child's own plate or bowl, so you can see how much they eat."]),
    (12, 23, "1 to 2 years", [
        "Keep breastfeeding to 2 years or more.",
        "3 to 4 meals a day, three quarters to one cup each, and 1 to 2 snacks.",
        "Give family foods cut small: a food from animals, beans or nuts, and fruit or vegetables every day."]),
    (24, 59, "2 to 5 years", [
        "3 meals and 2 snacks a day from the family pot.",
        "Different foods each day: grains, beans, milk, eggs, fish or meat, fruit and vegetables.",
        "Sit with the child at meals and encourage them, without forcing."]),
]


def feeding_guide(age_months: int) -> str | None:
    """The feeding guide band for this age, for the model, or None past 59 months."""
    for low, high, label, tips in FEEDING:
        if low <= age_months <= high:
            lines = [f"Hatua feeding guide for this child's age ({label}), from the MOH Mother "
                     "and Child Health Handbook:"]
            return "\n".join(lines + [f"- {t}" for t in tips])
    return None


STATUS_WORDS = {"needs_support": "needs support", "on_track": "on track",
                "not_assessed": "not checked at this age"}


def check_summary(responses: dict, explanation: dict, age_then: int,
                  days_ago: int) -> str:
    """The child's latest check, for the model: how each area came out and which skills the
    caregiver said the child does not do yet. English short labels only (no names, no
    risk level, no answer-pattern flag), so the model picks activities, not a verdict."""
    from app.services.questions import QUESTIONS, YES_NO
    from app.services.report import domain_of
    from app.services.results import DOMAIN_LABELS

    answers = responses.get("answers", {})
    coded = responses.get("coded", {})
    domains = explanation.get("domains", {})
    lines = [f"Latest Hatua check: done {days_ago} days ago, when the child was "
             f"{age_then} months old."]
    for d, label in DOMAIN_LABELS.items():
        status = domains.get(d, {}).get("status")
        if status:
            lines.append(f"- {label}: {STATUS_WORDS.get(status, status)}")
        not_yet, unsure, other = [], [], []
        for item, answer in answers.items():
            q = QUESTIONS.get(item)
            if q is None or domain_of(item) != d:
                continue
            value = coded.get(item) if item in coded else next(
                (v for k, _, v in q["options"] if k == answer), None)
            if answer == "dont_know":
                unsure.append(q["short"])
            elif value == 0 and q["options"] is YES_NO:
                not_yet.append(q["short"])
            elif value == 0:  # a frequency question, such as mood: give the answer
                label_ = next((l for k, l, _ in q["options"] if k == answer), answer)
                other.append(f"{q['short']}: {label_.lower()}")
        if not_yet:
            lines.append(f"  not doing yet: {', '.join(not_yet)}")
        if unsure:
            lines.append(f"  caregiver was not sure: {', '.join(unsure)}")
        if other:
            lines.append(f"  also answered: {', '.join(other)}")
    return "\n".join(lines)


def mentions_danger_sign(text: str) -> bool:
    t = " ".join(text.lower().split())
    return any(p.search(t) for p in DANGER)


# A fever, or feeling very hot or very cold, is a danger sign on its own in a baby under 2
# months (MOH handbook). The model was not reliable about this in testing (it answered a
# "4 week old feels very hot" question with "go if they are also not feeding"), so it is
# a fixed rule too: by the chosen child's age, or a young age written in the question.
FEVER = [re.compile(p) for p in (
    r"fever", r"\bhot\b", r"temperature", r"(very|too) cold", r"\bhoma\b", r"joto",
    r"baridi sana",
)]
YOUNG = [re.compile(p) for p in (
    r"\b([1-8]|one|two|three|four|five|six|seven|eight)[ -]?(weeks?|wks?)\b",
    r"\b\d{1,2}[ -]?days?[ -]old\b", r"new ?born", r"\b1[ -]?month[ -]old\b", r"one month old",
    r"mtoto mchanga", r"wiki (moja|mbili|tatu|nne|tano|sita|saba|nane|[1-8])\b", r"siku \d",
)]


# A red, swollen, smelly or oozing umbilical cord is a danger sign in a young baby (MOH
# handbook), so it follows the same age rule as fever.
CORD = [re.compile(p) for p in (

    r"(cord|navel|belly ?button|umbilic\w*|kitovu)\W+(\w+\W+){0,6}(red|pus|smell\w*|bleed\w*|swollen|ooz\w*|usaha|harufu|damu|kinatoa)",
    r"(red|pus|smelly|bleeding|swollen|oozing)\W+(\w+\W+){0,4}(cord|navel|belly ?button|umbilic\w*)",
)]


def needs_urgent_reply(text: str, age_months: int | None = None) -> bool:
    """A danger sign: the fixed "go to a health facility now" reply, without the AI."""
    if mentions_danger_sign(text):
        return True
    t = " ".join(text.lower().split())
    young = (age_months is not None and age_months < 2) or any(p.search(t) for p in YOUNG)
    return young and any(p.search(t) for p in FEVER + CORD)


PHONE = re.compile(r"(?<!\w)\+?\d[\d\s().-]{7,}\d(?!\w)")
EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s.]+")


def redact(text: str, names: list[str] | None = None) -> str:
    """Phone numbers, email addresses and the names on the account (each word of the
    caregiver's name, and the children's first names) never leave the server, whatever
    the caregiver types. Other names cannot be found reliably and are left as typed."""
    text = PHONE.sub("[phone number removed]", EMAIL.sub("[email removed]", text))
    words = {w for n in names or [] for w in re.findall(r"\w+", n) if len(w) >= 2}
    if words:
        pattern = r"\b(" + "|".join(re.escape(w) for w in sorted(words, key=len, reverse=True)) + r")\b"
        text = re.sub(pattern, "[name]", text, flags=re.IGNORECASE)
    return text


def plain(text: str) -> str:
    """The app and website show answers as plain text, so markdown the model still adds
    (**bold**, # headings) is taken out."""
    text = re.sub(r"\*\*(.+?)\*\*|__(.+?)__", lambda m: m.group(1) or m.group(2), text)
    text = re.sub(r"(?m)^\s{0,3}#{1,6}\s*", "", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def urgent_reply(lang: str) -> str:
    return tr(URGENT, lang)


def day_start() -> datetime:
    """Start of today in East Africa Time, for the daily limit."""
    return datetime.combine(datetime.now(EAT).date(), time.min, EAT)


def endpoint() -> tuple[str, str, bool]:
    """(chat completions URL, model, via OpenRouter). An OpenRouter key (sk-or-...) is
    sent to OpenRouter, which serves the same OpenAI models with the same API."""
    via_openrouter = settings.openai_api_key.startswith("sk-or-")
    base = OPENROUTER if via_openrouter else OPENAI
    model = settings.openai_model
    if via_openrouter and "/" not in model:
        model = "openai/" + model  # OpenRouter names models by provider
    return f"{base}/chat/completions", model, via_openrouter


def ask(history: list[tuple[str, str]], question: str, lang: str,
        age_months: int | None, names: list[str] | None = None,
        check: str | None = None) -> str:
    """history: earlier (role, text) pairs, oldest first. names: the names on the account,
    replaced with [name] before sending. check: check_summary() of the chosen child's
    latest check, if any. Returns the assistant's reply."""
    if not settings.openai_api_key:
        raise AssistantOff()
    system = SYSTEM.replace("{language}", "Swahili" if lang == "sw" else "English")
    if age_months is not None:
        system += f"\nThe caregiver is asking about a child who is {age_months} months old."
        guide = feeding_guide(age_months)
        if guide:
            system += "\n\n" + guide
    if check:
        system += "\n\n" + check
    messages = [{"role": "system", "content": system}]
    messages += [{"role": r, "content": redact(t, names)} for r, t in history[-HISTORY:]]
    messages.append({"role": "user", "content": redact(question, names)})
    url, model, via_openrouter = endpoint()
    headers = {"Authorization": f"Bearer {settings.openai_api_key}"}
    if via_openrouter:
        headers["X-Title"] = "Hatua"
    # OpenRouter takes max_tokens; OpenAI's newer models only max_completion_tokens.
    # Swahili takes about 1.5 to 2 times as many tokens as English for the same answer,
    # so the cap leaves room for a full 120-word Swahili reply.
    limit = {"max_tokens" if via_openrouter else "max_completion_tokens": 600}
    payload = {"model": model, "messages": messages, **limit}
    try:
        try:
            r = requests.post(url, timeout=30, headers=headers, json=payload)
            temporary = r.status_code >= 500 or r.status_code == 429
        except requests.ConnectionError:
            temporary = True
        if temporary:  # one more try for a passing provider error, after a short pause
            time_mod.sleep(1)
            r = requests.post(url, timeout=30, headers=headers, json=payload)
        r.raise_for_status()
        reply = plain(r.json()["choices"][0]["message"]["content"])
    except (requests.RequestException, KeyError, IndexError, ValueError, AttributeError) as e:
        status = getattr(getattr(e, "response", None), "status_code", None)
        log.warning("assistant: OpenAI call failed (%s %s)", type(e).__name__, status)
        raise AssistantFailed() from e
    if not reply:
        raise AssistantFailed()
    return reply
