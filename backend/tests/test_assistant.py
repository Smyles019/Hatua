"""The Hatua assistant. OpenAI is replaced by a stub that records what would have been
sent, so the tests also check what leaves the server."""
import pytest
import requests

from app.core.config import settings
from app.services import assistant
from conftest import add_child, answers, login, make_user, register_caregiver, submit


class FakeOpenAI:
    def __init__(self):
        self.sent = []
        self.fail = False

    def __call__(self, url, timeout, headers, json):
        self.sent.append(json)
        if self.fail:
            raise requests.ConnectionError("down")
        return self

    # the response
    status_code = 200

    def raise_for_status(self):
        pass

    def json(self):
        return {"choices": [{"message": {"content": " Try singing songs together. "}}]}


@pytest.fixture
def openai(monkeypatch):
    fake = FakeOpenAI()
    monkeypatch.setattr(settings, "openai_api_key", "sk-test")
    monkeypatch.setattr(assistant.requests, "post", fake)
    monkeypatch.setattr(assistant.time_mod, "sleep", lambda s: None)
    return fake


def test_phone_numbers_and_emails_never_leave_the_server(client, openai):
    _, cg = register_caregiver(client)
    question = "Call me on 0712 345 678 or +254712345678, or mail allgersmyles@gmail.com"
    s = client.post("/assistant", headers=cg, json={"body": question}).json()
    sent = str(openai.sent)
    for private in ("0712 345 678", "254712345678", "allgersmyles@gmail.com"):
        assert private not in sent, private
    assert "[phone number removed]" in sent and "[email removed]" in sent
    assert s["messages"][0]["body"] == question  # the caregiver's own copy is kept as typed
    # Ages and short numbers are left alone
    assert assistant.redact("She is 14 months, 2 years") == "She is 14 months, 2 years"


def test_names_on_the_account_never_leave_the_server(client, openai):
    _, cg = register_caregiver(client, "Wanjiru Kamau")
    add_child(client, cg, 14, name="Baraka")
    client.post("/assistant", headers=cg,
                json={"body": "I am wanjiru. BARAKA cries at night, what can Kamau do?"})
    sent = str(openai.sent)
    for name in ("Wanjiru", "wanjiru", "BARAKA", "Baraka", "Kamau"):
        assert name not in sent, name
    assert sent.count("[name]") >= 3
    # Whole words only: a name inside another word is left alone
    assert assistant.redact("Barakaland", ["Baraka"]) == "Barakaland"


def test_a_passing_provider_error_is_tried_once_more(client, openai):
    _, cg = register_caregiver(client)

    class Down:
        status_code = 500

    calls = []

    def flaky(url, timeout, headers, json):
        calls.append(1)
        return Down() if len(calls) == 1 else openai(url, timeout, headers, json)

    assistant.requests.post = flaky  # the fixture's monkeypatch restores it afterwards
    r = client.post("/assistant", headers=cg, json={"body": "Games for crawling?"})
    assert r.status_code == 200 and len(calls) == 2


def test_answers_and_keeps_the_conversation(client, openai):
    _, cg = register_caregiver(client, "Wanjiru")
    child = add_child(client, cg, 14, name="Baraka")
    r = client.post("/assistant", headers=cg, json={"body": "How can I help him talk more?",
                                                   "child_id": child["child_id"]})
    assert r.status_code == 200, r.text
    s = r.json()
    assert s["available"] and "daily_limit" not in s and "used_today" not in s
    assert [(m["role"], m["body"]) for m in s["messages"]] == [
        ("user", "How can I help him talk more?"), ("assistant", "Try singing songs together.")]
    [sent] = openai.sent
    system = sent["messages"][0]["content"]
    assert "14 months old" in system and "Answer in English" in system
    text = str(sent)
    assert "Baraka" not in text and "Wanjiru" not in text  # no names leave the server
    # A follow-up carries the earlier messages, and the saved conversation comes back
    client.post("/assistant", headers=cg, json={"body": "And for walking?"})
    assert [m["role"] for m in openai.sent[1]["messages"]] == ["system", "user", "assistant", "user"]
    assert len(client.get("/assistant", headers=cg).json()["messages"]) == 4


def test_danger_signs_get_the_fixed_reply_without_the_ai(client, openai):
    _, cg = register_caregiver(client)
    # (a Swahili danger sign gets the Swahili reply: see the language test below)
    for text in ("She is having fits since morning", "my baby has fast breathing",
                 "there is blood in the stool", "he won't wake up"):
        s = client.post("/assistant", headers=cg, json={"body": text}).json()
        reply = s["messages"][-1]
        assert reply["flagged"] and "health facility now" in reply["body"], text
    assert openai.sent == []
    for fine in ("Do these shoes fit a 2 year old?", "What games help with walking?",
                 "my toddler is limping after a fall"):
        assert not assistant.mentions_danger_sign(fine), fine


def test_a_fever_in_a_baby_under_2_months_gets_the_fixed_reply(client, openai):
    _, cg = register_caregiver(client)
    baby = add_child(client, cg, 1, name="Neema")["child_id"]
    toddler = add_child(client, cg, 20, name="Juma")["child_id"]
    s = client.post("/assistant", headers=cg,
                    json={"body": "She feels very hot", "child_id": baby}).json()
    assert s["messages"][-1]["flagged"]
    for text in ("My 4 week old baby feels very hot", "newborn has a fever",
                 "Mtoto wa wiki mbili ana joto", "my 10 day old baby is very cold"):
        assert assistant.needs_urgent_reply(text), text
    assert openai.sent == []
    # An older child with a fever goes to the AI, which says when to see a health worker
    s = client.post("/assistant", headers=cg,
                    json={"body": "He feels very hot", "child_id": toddler}).json()
    assert not s["messages"][-1]["flagged"] and len(openai.sent) == 1
    for text in ("my 2 year old has a fever", "is hot water safe for bathing?",
                 "games for a 6 month old"):
        assert not assistant.needs_urgent_reply(text, 20), text


def test_swahili_caregiver_gets_swahili(client, openai):
    _, cg = register_caregiver(client)
    client.patch("/auth/me", headers=cg, json={"language": "sw"})
    client.post("/assistant", headers=cg, json={"body": "Mtoto analala vibaya"})
    assert "Answer in Swahili" in openai.sent[0]["messages"][0]["content"]
    urgent = client.post("/assistant", headers=cg, json={"body": "ana degedege"}).json()
    assert urgent["messages"][-1]["body"] != assistant.URGENT  # translated
    system = openai.sent[0]["messages"][0]["content"]
    assert "Kiswahili sanifu" in system and "mhudumu wa afya ya jamii" in system


def test_the_reply_follows_the_language_the_message_is_written_in(client, openai):
    _, cg = register_caregiver(client)  # account in English
    s = client.post("/assistant", headers=cg,
                    json={"body": "Mtoto wangu ana degedege tangu asubuhi"}).json()
    assert s["messages"][-1]["body"] != assistant.URGENT  # Swahili, though the app is English
    s = client.post("/assistant", headers=cg, json={"body": "My baby has fast breathing"}).json()
    assert s["messages"][-1]["body"] == assistant.URGENT
    assert assistant.message_language("Mtoto wangu wa miezi 8 hajaanza kukaa, nifanye nini?", "en") == "sw"
    assert assistant.message_language("How can I help my son talk more?", "sw") == "en"
    for mixed in ("Sasa, baby ako fiti", "ok", "Asante"):
        assert assistant.message_language(mixed, "sw") == "sw", mixed


def test_limits_errors_and_ownership(client, openai, monkeypatch):
    _, cg = register_caregiver(client)
    _, other = register_caregiver(client)
    not_mine = add_child(client, other, 20)["child_id"]
    assert client.post("/assistant", headers=cg, json={"body": "hi", "child_id": not_mine}).status_code == 404
    assert client.post("/assistant", headers=cg, json={"body": "   "}).status_code == 422
    openai.fail = True
    assert client.post("/assistant", headers=cg, json={"body": "hello"}).status_code == 502
    assert client.get("/assistant", headers=cg).json()["messages"] == []  # nothing half-saved
    openai.fail = False
    monkeypatch.setattr(settings, "assistant_daily_limit", 2)
    client.post("/assistant", headers=cg, json={"body": "one"})
    client.post("/assistant", headers=cg, json={"body": "two"})
    r = client.post("/assistant", headers=cg, json={"body": "three"})
    assert r.status_code == 429 and "limit" in r.json()["detail"]
    assert "2" not in r.json()["detail"]  # the number itself is never shown


def test_switched_off_and_clearing(client, monkeypatch, db_session):
    monkeypatch.setattr(settings, "openai_api_key", "")
    _, cg = register_caregiver(client)
    assert client.get("/assistant", headers=cg).json()["available"] is False
    assert client.post("/assistant", headers=cg, json={"body": "hello"}).status_code == 503
    # The danger-sign reply still works with the assistant off
    s = client.post("/assistant", headers=cg, json={"body": "convulsions"}).json()
    assert s["messages"][-1]["flagged"]
    assert client.delete("/assistant", headers=cg).status_code == 204
    assert client.get("/assistant", headers=cg).json()["messages"] == []
    _, chw_phone = make_user(db_session, "chw")
    assert client.get("/assistant", headers=login(client, chw_phone)).status_code == 403


def test_an_openrouter_key_goes_to_openrouter(monkeypatch):
    monkeypatch.setattr(settings, "openai_model", "gpt-4o-mini")
    monkeypatch.setattr(settings, "openai_api_key", "sk-or-v1-abc")
    assert assistant.endpoint() == ("https://openrouter.ai/api/v1/chat/completions",
                                    "openai/gpt-4o-mini", True)
    monkeypatch.setattr(settings, "openai_api_key", "sk-proj-abc")
    assert assistant.endpoint() == ("https://api.openai.com/v1/chat/completions",
                                    "gpt-4o-mini", False)


def test_markdown_is_taken_out_of_answers():
    raw = "## Ideas\n1. **Push toys**: build strength.\n\n\n2. __Songs__ help."
    assert assistant.plain(raw) == "Ideas\n1. Push toys: build strength.\n\n2. Songs help."


def test_the_childs_latest_check_goes_to_the_ai_without_names(client, openai):
    _, cg = register_caregiver(client, "Wanjiru")
    child = add_child(client, cg, 30, name="Baraka")
    cid = child["child_id"]
    # No check yet: only the age
    client.post("/assistant", headers=cg, json={"body": "Games to play?", "child_id": cid})
    assert "Latest Hatua check" not in openai.sent[-1]["messages"][0]["content"]
    # A check where the child does not do anything yet
    submit(client, cg, cid, answers(client, cg, cid, False))
    client.post("/assistant", headers=cg,
                json={"body": "What activities can help him?", "child_id": cid})
    system = openai.sent[-1]["messages"][0]["content"]
    assert "Latest Hatua check: done 0 days ago, when the child was 30 months old." in system
    assert "Language: needs support" in system and "not doing yet:" in system
    assert "5-word sentences" in system
    text = str(openai.sent[-1])
    assert "Baraka" not in text and "Wanjiru" not in text
    assert "risk" not in system.split("Latest Hatua check")[1]  # no verdict for the model
    # No child chosen: no check
    client.post("/assistant", headers=cg, json={"body": "Sleep tips?"})
    assert "Latest Hatua check" not in openai.sent[-1]["messages"][0]["content"]


def test_the_assistant_is_told_not_to_name_books_or_products():
    assert "Never name a specific book" in assistant.SYSTEM


def test_the_feeding_guide_for_the_childs_age_goes_to_the_ai(client, openai):
    _, cg = register_caregiver(client)
    baby = add_child(client, cg, 4, name="Amani")["child_id"]
    older = add_child(client, cg, 7, name="Zawadi")["child_id"]
    client.post("/assistant", headers=cg, json={"body": "Can I give water?", "child_id": baby})
    system = openai.sent[-1]["messages"][0]["content"]
    assert "feeding guide for this child's age (0 to 5 months)" in system
    assert "Give breast milk only" in system
    client.post("/assistant", headers=cg, json={"body": "What should I cook?", "child_id": older})
    assert "(6 to 8 months)" in openai.sent[-1]["messages"][0]["content"]
    # No child chosen: no age, so no feeding guide
    client.post("/assistant", headers=cg, json={"body": "Ideas for meals?"})
    assert "feeding guide for this child's age" not in openai.sent[-1]["messages"][0]["content"]


def test_feeding_guide_bands_and_match_with_the_app():
    assert "(0 to 5 months)" in assistant.feeding_guide(5)
    assert "(6 to 8 months)" in assistant.feeding_guide(6)
    assert "(2 to 5 years)" in assistant.feeding_guide(59)
    assert assistant.feeding_guide(60) is None
    # The same advice as the app's feeding guide screen, word for word
    from pathlib import Path
    dart = Path(__file__).resolve().parents[2] / "app/lib/screens/caregiver/feeding_guide_screen.dart"
    if not dart.exists():
        pytest.skip("app source not available")
    source = dart.read_text(encoding="utf-8").replace("\\'", "'")
    for _, _, _, tips in assistant.FEEDING:
        for tip in tips:
            assert tip in source, tip


def test_the_assistant_is_told_how_to_give_specific_safe_answers():
    s = assistant.SYSTEM
    assert "Answer the caregiver's exact question in the first sentence" in s
    assert "use it for any question about development, play or learning" in s
    assert "under 160 words" in s
    assert "test for malaria" in s and "honey before 12 months" in s
    assert "only food or drink is breast milk" in s
    assert "Do not advise on allergies" in s
    assert "African Storybook Reader app" in s and "Never name a single book title" in s
    assert "ask how old the child is" in s


def test_more_handbook_danger_signs_get_the_fixed_reply():
    for text in ("he vomits everything he eats", "she can't keep anything down",
                 "anatapika kila kitu", "her lips and face are swelling after eating eggs",
                 "his tongue is swollen", "midomo imevimba", "she has a fever and a stiff neck",
                 "shingo ngumu", "her chest is pulling in when she breathes", "kifua kinavutika",
                 "he has diarrhoea and sunken eyes", "no wet nappies since morning", "hakojoi",
                 "both feet are swollen", "miguu imevimba"):
        assert assistant.needs_urgent_reply(text, 24), text
    for fine in ("my baby vomited once after milk", "is swelling normal after a vaccine",
                 "my feet hurt from carrying the baby", "She has red cheeks after playing"):
        assert not assistant.needs_urgent_reply(fine, 24), fine


def test_a_red_or_oozing_cord_is_urgent_only_in_a_young_baby():
    assert assistant.needs_urgent_reply("my 2 week old's cord is red and smelly")
    assert assistant.needs_urgent_reply("the belly button has pus", 1)
    assert assistant.needs_urgent_reply("kitovu kinatoa usaha", 1)
    assert not assistant.needs_urgent_reply("my 2 year old has a red belly button", 24)
    assert not assistant.needs_urgent_reply("how do I clean the cord?", 1)


def test_the_phone_has_the_same_danger_words_as_the_server():
    import re
    from pathlib import Path
    dart = Path(__file__).resolve().parents[2] / "app/lib/state/danger_words.dart"
    if not dart.exists():
        pytest.skip("app source not available")
    source = dart.read_text(encoding="utf-8")

    def block(name):
        body = source.split(f"final {name} = [", 1)[1].split("]", 1)[0] if name != "_danger" \
            else source.split("final _danger = [", 1)[1].split("].map", 1)[0]
        return [a or b for a, b in re.findall(r"""r'([^']*)'|r"([^"]*)\"""", body)]

    assert block("_danger") == [p.pattern for p in assistant.DANGER]
    assert source.split("final _cord = [", 1)[1].split("].map", 1)[0].count("r'") == len(assistant.CORD)
