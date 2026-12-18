"""The final tidy-up: names the model left out, and talk about lighting/mood."""
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace

from describe_lib.describers import OllamaDescriber, OpenAIDescriber
from describe_lib.errors import DescribeError
from describe_lib.polish import (fix_text_claims, drop_leaks, DEFAULT_PLACES, clean_rewrite, drop_echo, fix_a_an, fix_articles, fix_pronouns, merge_listing, name_swap, names_missing, parse_words, polish,
                                 rewrite_prompt, strip_impressions)

WORDS = parse_words("lighting, shadow, shadows, atmosphere, ambience, ambiance, mood, vibe")


class StripImpressions(unittest.TestCase):
    def test_your_two_real_runs(self):
        run1 = ("Phoebe is holding a milk carton and taking a sip, wearing a dark floral top and a choker, in a "
                "setting with shelves of items. The lighting is warm, suggesting an indoor environment.")
        self.assertEqual(strip_impressions(run1, WORDS),
                         "Phoebe is holding a milk carton and taking a sip, wearing a dark floral top and a choker, "
                         "in a setting with shelves of items.")
        run2 = ("A woman with long blonde hair is holding a milk carton and taking a sip. The setting appears to be a "
                "busy indoor space. The lighting is warm, suggesting a casual or social environment.")
        self.assertEqual(strip_impressions(run2, WORDS),
                         "A woman with long blonde hair is holding a milk carton and taking a sip. "
                         "The setting appears to be a busy indoor space.")

    def test_a_clause_is_cut_but_the_facts_around_it_stay(self):
        self.assertEqual(strip_impressions("Phoebe holds a carton, in soft lighting, wearing a dark top.", WORDS),
                         "Phoebe holds a carton, wearing a dark top.")
        self.assertEqual(strip_impressions("A man stands in a room with natural lighting from a window.", WORDS),
                         "A man stands in a room.")

    def test_speculative_tails_go_even_without_a_listed_word(self):
        self.assertEqual(strip_impressions("Two men sit on a sofa, giving a cozy look.", WORDS), "Two men sit on a sofa.")

    def test_abbreviations_do_not_split_sentences(self):
        text = "V.B. Gandhi stands beside Dr. Rao at the podium."
        self.assertEqual(strip_impressions(text, WORDS), text)

    def test_never_returns_nothing(self):
        self.assertEqual(strip_impressions("The lighting is soft.", WORDS), "The lighting is soft.")

    def test_empty_word_list_changes_nothing(self):
        text = "The lighting is warm, suggesting calm."
        self.assertEqual(strip_impressions(text, parse_words(""), []), text)

    def test_whole_words_only(self):
        text = "A man in a moody-looking coat holds a shadowbox."
        self.assertEqual(strip_impressions(text, WORDS), text)

    def test_parse_words(self):
        self.assertEqual(parse_words(" Lighting, mood ;Vibe\n"), ["lighting", "mood", "vibe"])
        self.assertEqual(parse_words(""), [])


class RewriteChecks(unittest.TestCase):
    ORIGINAL = "A woman with long blonde hair holds a milk carton and takes a sip."

    def test_accepts_a_good_rewrite(self):
        good = "Phoebe, with long blonde hair, holds a milk carton and takes a sip."
        self.assertEqual(clean_rewrite(good, self.ORIGINAL, ["Phoebe"]), good)

    def test_tidies_chatty_answers(self):
        raw = 'Here is the rewritten description:\n"Phoebe holds a milk carton and takes a sip."'
        self.assertEqual(clean_rewrite(raw, self.ORIGINAL, ["Phoebe"]), "Phoebe holds a milk carton and takes a sip.")

    def test_rejects_answers_that_do_not_help(self):
        self.assertIsNone(clean_rewrite("A woman holds a milk carton and takes a sip.", self.ORIGINAL, ["Phoebe"]))  # no name
        self.assertIsNone(clean_rewrite("Phoebe.", self.ORIGINAL, ["Phoebe"]))                                        # cut short
        self.assertIsNone(clean_rewrite("Phoebe " + "and more things happen here " * 20, self.ORIGINAL, ["Phoebe"]))  # runs on
        self.assertIsNone(clean_rewrite("", self.ORIGINAL, ["Phoebe"]))

    def test_prompt_lists_everyone_left_to_right(self):
        prompt = rewrite_prompt(self.ORIGINAL, ["Chandler", "Monica"])
        self.assertIn("from left to right, are Chandler, Monica", prompt)
        self.assertIn(self.ORIGINAL, prompt)

    def test_names_missing_is_whole_word_and_case_blind(self):
        self.assertEqual(names_missing("phoebe laughs", ["Phoebe", "Joey"]), ["Joey"])
        self.assertEqual(names_missing("Joeys shoes", ["Joey"]), ["Joey"])


class Polish(unittest.TestCase):
    def test_model_ignored_the_name_so_it_is_asked_to_fix_the_text(self):
        calls = []

        def rewrite(prompt):
            calls.append(prompt)
            return "Phoebe, with long blonde hair, holds a milk carton and takes a sip."

        out = polish("A woman with long blonde hair holds a milk carton and takes a sip. The lighting is warm.",
                     ["Phoebe"], rewrite, WORDS)
        self.assertEqual(out, "Phoebe, with long blonde hair, holds a milk carton and takes a sip.")
        self.assertEqual(len(calls), 1)

    def test_no_extra_model_call_when_the_name_is_already_there(self):
        calls = []
        out = polish("Phoebe holds a milk carton.", ["Phoebe"], lambda p: calls.append(p) or "x", WORDS)
        self.assertEqual(out, "Phoebe holds a milk carton.")
        self.assertEqual(calls, [])

    def test_a_failing_or_useless_rewrite_keeps_the_original(self):
        text = "A woman holds a milk carton and takes a sip."
        messages = []

        def broken(prompt):
            raise DescribeError("server down")

        self.assertEqual(polish(text, ["Phoebe"], broken, WORDS, messages.append), text)
        self.assertTrue(any("failed" in m for m in messages))
        self.assertEqual(polish(text, ["Phoebe"], lambda p: "Hello!", WORDS), text)

    def test_no_names_no_rewrite_but_impressions_still_go(self):
        self.assertEqual(polish("Two people sit. The mood is calm.", [], lambda p: 1 / 0, WORDS), "Two people sit.")


class FragmentsAndSafety(unittest.TestCase):
    def test_your_log_lines_do_not_leave_fragments(self):
        self.assertEqual(strip_impressions("A man sits on a sofa. The scene suggests a warm environment.", WORDS),
                         "A man sits on a sofa.")                    # a verdict sentence about the scene goes
        self.assertEqual(strip_impressions("A man sits. The setting appears to be a busy indoor space.", WORDS),
                         "A man sits. The setting appears to be a busy indoor space.")   # a plain observation stays
        self.assertEqual(strip_impressions("A man sits on a sofa. The setting has warm lighting.", WORDS),
                         "A man sits on a sofa.")
        self.assertEqual(strip_impressions("A person in warm lighting.", WORDS), "A person in warm lighting.")  # only sentence: kept

    def test_participle_tails_only_not_finite_verbs(self):
        self.assertEqual(strip_impressions("The wall gives way to a door, giving a thumbs up to the camera.", WORDS),
                         "The wall gives way to a door, giving a thumbs up to the camera.")
        self.assertEqual(strip_impressions("A man laughs, suggesting he is happy.", WORDS), "A man laughs.")
        self.assertEqual(strip_impressions("A man laughs, which creates a friendly feel.", WORDS), "A man laughs.")

    def test_a_cut_that_leaves_a_stub_drops_the_sentence(self):
        self.assertEqual(strip_impressions("Joey sits on a sofa. A room with warm lighting.", WORDS), "Joey sits on a sofa.")


class NameSwap(unittest.TestCase):
    def test_single_person_sentences_from_your_log(self):
        self.assertEqual(name_swap("A person in a green sweater is holding a white bird.", ["Joey"]),
                         "Joey in a green sweater is holding a white bird.")
        self.assertEqual(name_swap("A blonde-haired individual sits at a table.", ["Phoebe"]), "Phoebe sits at a table.")
        self.assertEqual(name_swap("The woman's hand rests on a mug.", ["Monica"]), "Monica's hand rests on a mug.")

    def test_later_mentions_with_the_follow(self):
        self.assertEqual(name_swap("A man sits down. The man smiles.", ["Ross"]), "Ross sits down. Ross smiles.")

    def test_unrelated_words_are_safe(self):
        text = "A man-made lake and a manager wait."
        self.assertEqual(name_swap(text, ["Ross"]), text)
        text = "A tall and smiling woman waves."                      # "and" is not an adjective: unsure, leave it
        self.assertEqual(name_swap(text, ["Ross"]), text)
        self.assertEqual(name_swap("A woman with a hat waves.", ["Ross"]), "Ross with a hat waves.")

    def test_two_and_more_people(self):
        self.assertEqual(name_swap("Two people are seated on a sofa.", ["Chandler", "Joey"]), "Chandler and Joey are seated on a sofa.")
        self.assertEqual(name_swap("Three young men stand outside.", ["A", "B", "C"]), "A, B and C stand outside.")
        self.assertEqual(name_swap("A man and a woman talk.", ["Ross", "Rachel"]), "Ross and Rachel talk.")
        text = "Three people sit."                                    # wrong count: leave it
        self.assertEqual(name_swap(text, ["Ross", "Rachel"]), text)

    def test_polish_only_swaps_when_the_face_count_matches(self):
        text = "A man holds a cup."
        self.assertEqual(polish(text, ["Ross"], None, WORDS, total=1), "Ross holds a cup.")
        self.assertEqual(polish(text, ["Ross"], None, WORDS, total=2), text)          # a second, unknown face: not sure who
        self.assertEqual(polish(text, ["Ross"], None, WORDS), text)                   # count unknown

    def test_the_swap_makes_the_model_call_unnecessary(self):
        out = polish("A person is holding a bird.", ["Joey"], lambda p: 1 / 0, WORDS, total=1)
        self.assertEqual(out, "Joey is holding a bird.")

    def test_a_monica(self):
        self.assertEqual(fix_articles("A Monica in a white bridal veil smiles.", ["Monica"]), "Monica in a white bridal veil smiles.")
        self.assertEqual(fix_articles("She sees a will on the table.", ["Will"]), "She sees a will on the table.")


class FromTheSecondLog(unittest.TestCase):
    """Lines from the 40-photo run."""

    def test_no_dangling_adjective_after_a_cut(self):
        self.assertEqual(strip_impressions("Two men stand, dressed in casual attire, with a soft, warm lighting.", WORDS),
                         "Two men stand, dressed in casual attire.")
        self.assertEqual(strip_impressions("Joey holds a hat, with a hat, in soft lighting.", WORDS), "Joey holds a hat, with a hat.")

    def test_mood_adjectives_go_in_place(self):
        self.assertEqual(strip_impressions("A woman sits in a cozy living room setting.", WORDS), "A woman sits in a living room setting.")
        self.assertEqual(strip_impressions("A woman sits in a dimly lit room.", WORDS), "A woman sits in a room.")
        self.assertEqual(strip_impressions("Joey reads a book, with a casual setting.", WORDS), "Joey reads a book.")
        self.assertEqual(strip_impressions("Two men talk, in a setting that suggests a casual indoor environment.", WORDS), "Two men talk.")
        self.assertEqual(strip_impressions("A man sits. The scene is casual and domestic. The setting is dimly lit, with focus on him.", WORDS),
                         "A man sits.")
        self.assertEqual(strip_impressions("A man wears casual attire and sits.", WORDS), "A man wears casual attire and sits.")

    def test_setting_seems_cozy_goes_and_your_own_words_work(self):
        self.assertEqual(strip_impressions("Joey sits. The setting seems cozy and inviting.", WORDS), "Joey sits.")
        self.assertEqual(strip_impressions("Joey sits. The room looks warm.", WORDS), "Joey sits.")
        self.assertEqual(strip_impressions("Joey sits. The setting appears to be a cozy living room.", WORDS), "Joey sits.")
        self.assertEqual(strip_impressions("Joey sits. The setting appears to be a living room.", WORDS),
                         "Joey sits. The setting appears to be a living room.")                  # plain observation stays
        self.assertEqual(strip_impressions("Joey sits at a festive table.", WORDS, parse_words("festive")), "Joey sits at a table.")
        self.assertEqual(strip_impressions("Joey sits. The setting appears to be a social gathering.", WORDS, parse_words("social")),
                         "Joey sits.")
        self.assertEqual(strip_impressions("A cozy room.", WORDS, []), "A cozy room.")             # soften_words = "" -> nothing
        self.assertEqual(polish("Joey sits in a cozy room.", [], None, WORDS, soften_words=parse_words("")), "Joey sits in a cozy room.")

    def test_places_are_not_described_when_you_say_the_place_is_known(self):
        P = parse_words(DEFAULT_PLACES)
        cases = {
            "Monica is standing in a room with wooden furniture and a plant. The setting appears to be indoors, with a dark background.":
                "Monica is standing.",
            "Joey holds a bird near a bathtub, with a bathroom setting visible.": "Joey holds a bird near a bathtub.",
            "Ross is seated, wearing a striped shirt, in a setting with brick walls and decorative elements.":
                "Ross is seated, wearing a striped shirt.",
            "Phoebe holds a guitar in a room with colorful, decorative elements, wearing a tie-dye shirt.":
                "Phoebe holds a guitar, wearing a tie-dye shirt.",
            "Rachel sits on a sofa in a living room, reading. The living room has wooden furniture.": "Rachel sits on a sofa, reading.",
            "Phoebe plays. The background includes a sign for Central Perk.": "Phoebe plays. The background includes a sign for Central Perk.",
            "Chandler sits in a bedroom.": "Chandler sits in a bedroom.",                       # only the listed places
        }
        for text, want in cases.items():
            self.assertEqual(strip_impressions(text, WORDS, [], P), want, text)
        self.assertEqual(strip_impressions("A woman in a living room.", WORDS, [], P), "A woman.")   # first sentence is kept
        self.assertEqual(strip_impressions("A woman sits in a room.", WORDS, [], []), "A woman sits in a room.")

    def test_a_an(self):
        self.assertEqual(fix_a_an("A indoor setting with a one-eyed cat, a European, a university."),
                         "An indoor setting with a one-eyed cat, a European, a university.")
        self.assertEqual(fix_a_an("Vitamin A is in a office."), "Vitamin A is in an office.")

    def test_they_for_one_person(self):
        self.assertEqual(fix_pronouns("Phoebe sits. They are wearing red.", ["Phoebe"], 1), "Phoebe sits. Phoebe is wearing red.")
        self.assertEqual(fix_pronouns("Chandler holds a bird beside them.", ["Chandler"], 1), "Chandler holds a bird beside Chandler.")
        text = "Phoebe sits near other people. They are laughing."
        self.assertEqual(fix_pronouns(text, ["Phoebe"], 1), text)          # "they" may mean the others
        self.assertEqual(fix_pronouns("Phoebe sits. They are happy.", ["Phoebe"], 2), "Phoebe sits. They are happy.")

    def test_group_names_replace_the_generic_words_and_the_listing_goes(self):
        text = ("Three individuals stand close together, with one in a red shirt. "
                "Ross, Joey, and Chandler are positioned together, with Ross on the left, Joey in the middle.")
        self.assertEqual(merge_listing(text, ["Ross", "Joey", "Chandler"], 3),
                         "Ross, Joey and Chandler stand close together, with one in a red shirt.")
        text = "Three individuals sit. Ross and Chandler are among the seated figures."      # a third person: untouched
        self.assertEqual(merge_listing(text, ["Ross", "Chandler"], 3), text)
        self.assertEqual(merge_listing("Two people sit. Ross and Rachel are present.", ["Ross", "Rachel"], None),
                         "Two people sit. Ross and Rachel are present.")

    def test_counted_swap_survives_an_extra_unknown_face(self):
        out = polish("Two individuals are seated. Monica and Phoebe are present, with Monica on the left.",
                     ["Phoebe", "Monica"], None, WORDS, total=3)
        self.assertEqual(out, "Phoebe and Monica are seated.")


CONTEXT = "chandler and monica are couple \nrachel and ross is couple \njoey loves food and phoebe likes to sing \n"


class BackgroundLeaks(unittest.TestCase):
    def test_the_visible_text_sentence_from_your_run(self):
        text = ('Joey and Chandler are standing in a doorway, wearing party hats. '
                'Visible text includes "Chandler and Joey are couple".')
        self.assertEqual(drop_leaks(text, CONTEXT), "Joey and Chandler are standing in a doorway, wearing party hats.")

    def test_claims_that_only_the_background_makes(self):
        self.assertEqual(drop_leaks("Joey eats pizza. Joey loves food.", CONTEXT), "Joey eats pizza.")
        self.assertEqual(drop_leaks("Phoebe plays guitar. Phoebe likes to sing.", CONTEXT), "Phoebe plays guitar.")
        self.assertEqual(drop_leaks("Ross and Rachel talk. They are a couple.", CONTEXT), "Ross and Rachel talk.")
        self.assertEqual(drop_leaks("Ross sits. Rachel and ross is couple here.", CONTEXT), "Ross sits.")   # 4 words in a row

    def test_real_text_and_unrelated_words_stay(self):
        text = 'A sign reads "Central Perk". Visible text includes "Central Perk" on the door. Phoebe sings.'
        self.assertEqual(drop_leaks(text, CONTEXT), text)
        self.assertEqual(drop_leaks("Joey loves food.", ""), "Joey loves food.")         # no background: nothing to compare
        self.assertEqual(drop_leaks("Joey loves food.", CONTEXT), "Joey loves food.")    # never leaves nothing
        self.assertEqual(drop_leaks("Two people share a couple of fries.", "no relationships"), "Two people share a couple of fries.")

    def test_polish_uses_it(self):
        out = polish('Joey sits. Visible text includes "Joey loves food and more".', ["Joey"], None, WORDS, total=1, context=CONTEXT)
        self.assertEqual(out, "Joey sits.")

    def test_the_prompt_says_the_background_is_not_in_the_picture(self):
        from describe_lib.describers import compose_prompt
        text = compose_prompt("joey loves food", "Describe it.")
        self.assertIn("not part of the picture", text)
        self.assertNotIn("visible text", text.lower())            # naming the phrase makes a small model use it everywhere
        self.assertIn("sign or caption", text)
        self.assertTrue(text.index("joey loves food") < text.index("TASK:"))


class VisibleTextMisuse(unittest.TestCase):
    def test_your_three_lines(self):
        self.assertEqual(fix_text_claims("Chandler holds a wheel. Visible text includes a white label on the steering wheel."),
                         "Chandler holds a wheel. Also visible: a white label on the steering wheel.")
        self.assertEqual(fix_text_claims("Rachel wears a gown. Visible text includes a pearl necklace and a bracelet."),
                         "Rachel wears a gown. Also visible: a pearl necklace and a bracelet.")

    def test_real_writing_is_kept(self):
        for text in ('A sign. Visible text includes "Central Perk".', "A shirt. Visible text includes CENTRAL PERK on the door.",
                     "A mug. The text reads 'World's best'."):
            self.assertEqual(fix_text_claims(text), text)


class PlaceClauseLeftovers(unittest.TestCase):
    def test_she_appears_to_be_in_a_room(self):
        P = parse_words(DEFAULT_PLACES)
        self.assertEqual(strip_impressions("Rachel holds a bowl. She appears to be in a living room, and her expression is engaged.", WORDS, [], P),
                         "Rachel holds a bowl. Her expression is engaged.")
        self.assertEqual(strip_impressions("Rachel holds a bowl. She looks to be in a living room.", WORDS, [], P),
                         "Rachel holds a bowl.")


class SeveralPeopleOneFace(unittest.TestCase):
    def test_your_two_joeys(self):
        text = ("Two men sit facing the camera, gesturing with open hands. The man on the left wears a dark jacket, "
                "while the man on the right wears a dark suit.")
        self.assertEqual(name_swap(text, ["Joey"]), text)                       # was: "Joey on the left ... Joey on the right"
        self.assertEqual(polish(text, ["Joey"], None, WORDS, total=1).count("Joey"), 0)

    def test_one_person_still_swaps(self):
        self.assertEqual(name_swap("A man sits. The man on a chair smiles.", ["Joey"]), "Joey sits. Joey on a chair smiles.")


class Echo(unittest.TestCase):
    def test_sentences_that_only_repeat_the_names_go(self):
        self.assertEqual(drop_echo("A person holds a bird. The person is Joey.", ["Joey"]), "A person holds a bird.")
        self.assertEqual(drop_echo("Two people sit. The people in the photo, from left to right, are Chandler, Joey.",
                                   ["Chandler", "Joey"]), "Two people sit.")
        self.assertEqual(drop_echo("They sit. The two men are Chandler and Joey.", ["Chandler", "Joey"]), "They sit.")

    def test_real_content_stays(self):
        text = "Joey sits. The man is Joey and he holds a bird."
        self.assertEqual(drop_echo(text, ["Joey"]), text)
        only = "The person is Joey."
        self.assertEqual(drop_echo(only, ["Joey"]), only)             # never leaves nothing

    def test_rewrite_that_ends_with_an_echo_is_cleaned(self):
        out = clean_rewrite("Phoebe holds a milk carton and takes a sip. The person is Phoebe.",
                            "A woman holds a milk carton and takes a sip.", ["Phoebe"])
        self.assertEqual(out, "Phoebe holds a milk carton and takes a sip.")


# ---------------------------------------------------------------------------
# the text-only call on each backend
# ---------------------------------------------------------------------------
class _Server(BaseHTTPRequestHandler):
    seen = []

    def log_message(self, *a):
        pass

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        _Server.seen.append((self.path, payload))
        body = json.dumps({"choices": [{"message": {"content": "Phoebe sits."}}], "response": "Phoebe sits."}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class Backends(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = HTTPServer(("127.0.0.1", 0), _Server)
        cls.base = f"http://127.0.0.1:{cls.httpd.server_port}"
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def test_llama_server_gets_a_text_only_message_at_temperature_zero(self):
        d = OpenAIDescriber(self.base + "/v1", "m", "p", 10, 1024, temperature=0.9)
        self.assertEqual(d.rewrite("Fix this."), "Phoebe sits.")
        path, payload = _Server.seen[-1]
        self.assertEqual(path, "/v1/chat/completions")
        self.assertEqual(payload["messages"], [{"role": "user", "content": "Fix this."}])     # no image
        self.assertEqual(payload["temperature"], 0)
        self.assertEqual(payload["chat_template_kwargs"], {"enable_thinking": False})

    def test_ollama_gets_a_prompt_without_images(self):
        d = OllamaDescriber(self.base, "m", "p", 10, 1024)
        self.assertEqual(d.rewrite("Fix this."), "Phoebe sits.")
        path, payload = _Server.seen[-1]
        self.assertEqual(path, "/api/generate")
        self.assertNotIn("images", payload)
        self.assertEqual(payload["options"]["temperature"], 0)
        self.assertIs(payload["think"], False)


# ---------------------------------------------------------------------------
# through the real per-image step
# ---------------------------------------------------------------------------
class ThroughTheRunner(unittest.TestCase):
    def run_one(self, model_text, rewrite_text, face_names="rewrite", names=("Phoebe",), total=2):
        from PIL import Image
        from describe_lib.faces import with_names
        from describe_lib.processor import Run, describe_entry

        class Describer:
            name = "fake"

            def describe(self, image, hint=""):
                return model_text

            def rewrite(self, prompt):
                return rewrite_text

        class Step:
            total_faces = total
            add_names = face_names in ("add", "rewrite")

            def inspect(self, path, key=""):
                return "FACE RECOGNITION: ...", list(names), self.total_faces

            def finish(self, text, found):
                return with_names(text, found) if self.add_names else text

        tmp = Path(tempfile.mkdtemp())
        img = tmp / "a.jpg"
        Image.new("RGB", (8, 8)).save(img)
        args = SimpleNamespace(apply=False, remote="gdrive:", face_step=Step(), face_names=face_names,
                               avoid_words="lighting, mood")
        run = Run(args, None, Describer(), None, {}, tmp)
        run.prefetched = {"a.jpg": img}
        return describe_entry(run, {"Path": "a.jpg", "Name": "a.jpg", "Size": 1, "ModTime": "t"}, 1)

    def test_ignored_name_is_fixed_by_the_rewrite_and_mood_is_removed(self):
        out = self.run_one("A woman holds a milk carton. The lighting is warm.", "Phoebe holds a milk carton.")
        self.assertEqual(out, "Phoebe holds a milk carton.")                    # no "Pictured:" prefix needed

    def test_when_the_rewrite_fails_the_pictured_line_is_the_last_resort(self):
        out = self.run_one("A woman holds a milk carton.", "nonsense")
        self.assertEqual(out, "Pictured: Phoebe. A woman holds a milk carton.")

    def test_add_mode_never_asks_the_model_again(self):
        out = self.run_one("A woman holds a milk carton.", "Phoebe holds a milk carton.", face_names="add")
        self.assertEqual(out, "Pictured: Phoebe. A woman holds a milk carton.")

    def test_prompt_mode_leaves_the_text_alone(self):
        out = self.run_one("A woman holds a milk carton.", "Phoebe holds a milk carton.", face_names="prompt")
        self.assertEqual(out, "A woman holds a milk carton.")


if __name__ == "__main__":
    unittest.main()
