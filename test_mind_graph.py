"""The Mind page's knowledge graph (web_static/app.js): the page's own model,
layout and drawing plan, run in node on invented knowledge, and the vendored
library that draws it.

test_bot imports these cases, so the parallel runner (which loads only
test_bot) runs them too.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from .memory import BotMemory

STATIC = Path(__file__).with_name("web_static")
LIBRARY = "cytoscape-3.35.1.min.js"
# dist/cytoscape.min.js of npm's cytoscape-3.35.1.tgz, taken after that
# archive matched the integrity npm publishes for it (THIRD_PARTY_NOTICES.md).
LIBRARY_SHA256 = "01f8eb13651e2ab576d59b3757006707a916e460828707de37a34b40b7a0ff06"

PLACES = {
    "/moss/town": {"key": "fen|Fenton", "name": "Fenton", "region": "fen"},
    "/moss/inn": {"key": "fen|Reed Inn", "name": "Reed Inn", "region": "fen"},
    "/moss/hill": {"key": "isle|Bare Hill", "name": "Bare Hill", "region": "isle"},
}
REGIONS = {"fen": {"name": "Fen", "parent": "isle"}, "isle": {"name": "Moss Isle", "parent": ""}}


def text(number: int, kind: str, name: str, place: str = "", **more) -> dict:
    return {"id": number, "kind": kind, "source_key": f"{kind}:{name}", "name": name,
            "map": place, "text": f"{name} says hello", "last_at": 100 + number, "first_at": 1, **more}


def knowledge(**more) -> dict:
    return {
        "places": PLACES, "regions": REGIONS,
        "world": [text(1, "npc", "Odo", "/moss/town"), text(2, "book", "Fen lore"),
                  text(3, "sign", "inn sign", "/moss/inn")],
        "leads": [{"id": 5, "kind": "npc_need", "subject": "ten reeds", "detail": "Odo wants reeds",
                   "map": "/moss/town", "knowledge_id": 1, "status": "open", "updated_at": 5}],
        "observations": [
            {"source_key": "examine:reed hat", "source_kind": "examine", "source_name": "reed hat",
             "map": "", "text": "That is a reed hat", "last_at": 9, "texts": 7},
            {"source_key": "sign:inn sign", "source_kind": "sign", "source_name": "inn sign",
             "map": "/moss/inn", "text": "Rooms to let", "last_at": 8, "texts": 4}],
        "facts": [{"id": 8, "kind": "key-name", "subject": "gate", "value": "reed key",
                   "map": "", "status": "confirmed", "confidence": 1, "updated_at": 3,
                   "parser": "x/1", "source_kind": "book", "source_key": "book:Fen lore"}],
        "about": [{"from": "world:2", "to": "world:1", "kind": "npc", "term": "Odo"},
                  {"from": "world:1", "to": "lead:5", "kind": "item", "term": "ten reeds"},
                  {"from": "world:2", "to": "place:isle|Bare Hill", "kind": "place", "term": "Bare Hill"},
                  {"from": "world:2", "to": "reading:examine:reed hat", "kind": "item", "term": "reed hat"}],
        **more}


HARNESS = """
const { knowledge, map, path } = JSON.parse(require("fs").readFileSync(0, "utf8"));
const script = require("fs").readFileSync(path, "utf8");
const pure = script.match(/^const clean = .*$/m)[0] + "\\n" + script.slice(script.indexOf("const KNOW_KINDS = {"), script.indexOf("// ----- the graph on the page"));
const mind = { knowledge, herePath: "" }, live = { map: { path: map } }, slow = {};
const when = String, placeName = p => p, FACT_LABELS = {}, KIND_LABELS = {}, TACTIC_WORDS = {};
const plain = at => Object.fromEntries([...at].map(([id, p]) => [id, [p.x, p.y]]));
const run = body => new Function("mind", "live", "slow", "when", "placeName", "FACT_LABELS", "KIND_LABELS", "TACTIC_WORDS", "plain", pure + body)(mind, live, slow, when, placeName, FACT_LABELS, KIND_LABELS, TACTIC_WORDS, plain);
"""


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class MindGraphTests(unittest.TestCase):
    def run_page(self, body: str, data: dict | None = None, here: str = "/moss/town"):
        """What ``body`` returns, run after the page's own graph functions."""
        done = subprocess.run(
            ["node", "-e", HARNESS + f"console.log(JSON.stringify(run({json.dumps(body)})));"],
            input=json.dumps({"knowledge": data or knowledge(), "map": here,
                              "path": str(STATIC / "app.js")}),
            capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_links_say_what_they_mean_and_two_nodes_may_have_several(self):
        edges = self.run_page("""
            return [...knowledgeModel().edges.values()].map(e => [e.from, e.to, e.type]);""")
        for edge in (["npc:npc:Odo", "place:fen|Fenton", "here"],
                     ["lead:5", "npc:npc:Odo", "wants"],
                     ["fact:8", "book:book:Fen lore", "learned"],
                     ["book:book:Fen lore", "npc:npc:Odo", "mentions"],
                     ["book:book:Fen lore", "place:isle|Bare Hill", "mentions"],
                     ["book:book:Fen lore", "reading:examine:reed hat", "mentions"],
                     ["region:fen", "region:isle", "lies"]):
            self.assertIn(edge, edges)
        # The lead she had from Odo, and Odo's own words naming its item.
        self.assertIn(["npc:npc:Odo", "lead:5", "mentions"], edges)
        drawn = self.run_page("""
            const m = knowledgeModel(), t = graphTree(m, "place");
            return graphPlan(m, t, new Set(), new Set()).edges.map(e => [e.from, e.to, e.type]);""")
        self.assertIn(["lead:5", "npc:npc:Odo", "wants"], drawn)
        self.assertIn(["npc:npc:Odo", "lead:5", "mentions"], drawn)
        # Two meanings in one direction are two links as well.
        twice = knowledge()
        twice["about"].append({"from": "lead:5", "to": "world:1", "kind": "npc", "term": "Odo"})
        kinds = self.run_page("""
            const m = knowledgeModel(), p = graphPlan(m, graphTree(m, "place"), new Set(), new Set());
            const both = list => list.filter(e => e.from === "lead:5" && e.to === "npc:npc:Odo").map(e => e.type).sort();
            return [both([...m.edges.values()]), both(p.edges)];""", twice)
        self.assertEqual(kinds, [["about", "wants"]] * 2)
        # Being inside an area needs no line to it.
        self.assertFalse([edge for edge in drawn if edge[2] == "lies"])

    def test_a_text_kept_twice_is_one_node(self):
        nodes = self.run_page("""
            return [...knowledgeModel().nodes.values()].map(n => [n.id, n.texts.length, n.more || 0]);""")
        self.assertIn(["sign:sign:inn sign", 2, 2], nodes)
        self.assertNotIn("reading:sign:inn sign", [node[0] for node in nodes])
        # Texts that stay in her memory are counted.
        self.assertIn(["reading:examine:reed hat", 1, 6], nodes)

    def test_everything_is_drawn_until_the_owner_folds_or_filters(self):
        out = self.run_page("""
            const m = knowledgeModel(), t = graphTree(m, "place");
            const ids = (f, h) => graphPlan(m, t, new Set(f), new Set(h)).nodes.map(n => n.id);
            const folded = graphPlan(m, t, new Set(["region:fen"]), new Set());
            return { all: ids([], []), things: [...m.nodes.values()].filter(v => v.kind !== "topic").map(v => v.id),
                     none: ids([], ["lead", "fact"]),
                     folded: folded.nodes.map(n => [n.id, n.folded, n.count]), edges: folded.edges.map(e => [e.from, e.to, e.type]) };""")
        self.assertEqual(sorted(out["all"]), sorted(out["things"]))
        self.assertEqual({i for i in out["all"] if i not in out["none"]}, {"lead:5", "fact:8", "hub:fact"} & set(out["all"]))
        # A folded region stands for what it holds, its links with it.
        self.assertIn(["region:fen", True, 3], out["folded"])
        self.assertNotIn("npc:npc:Odo", [node[0] for node in out["folded"]])
        self.assertIn(["book:book:Fen lore", "region:fen", "mentions"], out["edges"])

    def test_no_node_ever_moves_when_she_learns_more(self):
        more = knowledge()
        more["world"] += [text(20 + n, "npc", f"Newt {n}", "/moss/inn") for n in range(12)]
        more["world"].append(text(50, "sign", "far sign", "/far/cave"))
        out = self.run_page("""
            const t = graphTree(knowledgeModel(), "place"), first = arrangeGraph(t, new Map(), 1.4);
            mind.knowledge = %s;
            const t2 = graphTree(knowledgeModel(), "place"), then = arrangeGraph(t2, first, 1.4);
            const r = Object.fromEntries(areaRects(t2, then));
            return { first: plain(first), then: plain(then), rects: r,
                     areas: Object.fromEntries([...then.keys()].map(id => [id, t2.above(id).filter(x => t2.areas.has(x))])) };""" % json.dumps(more))
        first, then = out["first"], out["then"]
        self.assertGreater(len(then), len(first) + 12)
        self.assertEqual({key: then[key] for key in first}, first)
        # No two dots on one spot, and none inside an area it is not in.
        spots = list(then.items())
        for index, (name, (x, y)) in enumerate(spots):
            for other, (x2, y2) in spots[index + 1:]:
                self.assertGreater(max(abs(x - x2), abs(y - y2)), 20, (name, other))
            for area, rect in out["rects"].items():
                if area not in out["areas"][name]:
                    self.assertFalse(rect["x1"] < x < rect["x2"] and rect["y1"] < y < rect["y2"],
                                     (name, area))

    def test_walking_only_moves_her_mark(self):
        body = """
            const m = knowledgeModel(), t = graphTree(m, "place"), p = graphPlan(m, t, new Set(), new Set());
            return [m.here, p.nodes.map(n => n.id), p.edges.map(e => e.id)];"""
        town = self.run_page(body)
        self.assertEqual(town[0], "place:fen|Fenton")
        # A place she knows nothing in adds no node: the region has the mark.
        places = {**PLACES, "/moss/barn": {"key": "fen|Barn", "name": "Barn", "region": "fen"}}
        barn = self.run_page(body, knowledge(places=places), "/moss/barn")
        self.assertEqual(barn[0], "region:fen")
        self.assertEqual(barn[1:], town[1:])

    def test_regions_in_a_loop_are_still_laid_out(self):
        regions = {"fen": {"name": "Fen", "parent": "isle"}, "isle": {"name": "Moss Isle", "parent": "fen"}}
        spots, nodes = self.run_page("""
            const m = knowledgeModel(), t = graphTree(m, "place"), at = arrangeGraph(t, new Map(), 1.4);
            return [new Set([...at.values()].map(p => `${p.x},${p.y}`)).size, [...t.nodes.keys()].filter(id => !t.areas.has(id)).length];""",
                                     knowledge(regions=regions))
        self.assertEqual(spots, nodes)

    def test_a_long_text_is_whole_and_shown_once(self):
        data = knowledge()
        long = "The reeds of the fen are cut in spring, and dried until the moon of the frogs. " * 8
        data["world"] += [text(60, "sign", "long sign", text=long),
                          text(61, "book", "long book", text=long, summary="reeds")]
        # The reading keeps the markup and blank lines the other drops.
        data["observations"].append({"source_key": "sign:long sign", "source_kind": "sign", "map": "",
                                     "source_name": "long sign", "last_at": 9, "texts": 1,
                                     "text": "[title]The reeds[/title]\n\n" + long[len("The reeds "):]})
        out = self.run_page("""
            const n = knowledgeModel().nodes;
            return ["sign:sign:long sign", "book:book:long book"].map(id =>
              n.get(id).texts.map(t => [t.text.length, t.summary || ""]));""", data)
        self.assertEqual(out, [[[len(long), ""]], [[len(long), "reeds"]]])

    def test_an_incomplete_answer_never_replaces_what_she_knows(self):
        out = self.run_page("""
            const whole = mind.knowledge, empty = { world: [], leads: [], facts: [], observations: [] };
            const busy = { ...empty, busy: true }, bare = { ...whole, places: {}, regions: {} }, next = { ...whole, facts: [] };
            const rows = k => [answerRows(k).length, !!k.late];
            const turns = (had, ...answers) => answers.map(([k, at]) => rows(had = keepAnswer(had, k, at)));
            return { all: rows(whole)[0], next: rows(next)[0],
              first: turns(null, [busy, 1], [whole, 2]),
              locked: turns(whole, [busy, 1000], [busy, 900000], [next, 900001]),
              gone: turns(whole, [empty, 1000], [empty, 50000], [empty, 61001], [busy, 61002], [next, 61003]),
              bare: turns(bare, [busy, 1000], [whole, 2000]),
              noPlaces: turns(whole, [bare, 1000], [bare, 61001]),
              stillBare: turns({ ...bare, facts: [] }, [bare, 1000]),
              lockThenEmpty: turns(whole, [busy, 1000], [empty, 99000], [empty, 158000], [empty, 159001]) };""")
        every, fewer = out["all"], out["next"]
        self.assertGreater(every, fewer)
        self.assertEqual(out["first"], [[0, False], [every, False]])
        # Locked for however long; the next whole answer is taken.
        self.assertEqual(out["locked"], [[every, True], [every, True], [fewer, False]])
        # Really nothing, or someone else: believed after a minute.
        self.assertEqual(out["gone"], [[every, True], [every, True], [0, False], [0, False], [fewer, False]])
        # Rows without places are still what she knows.
        self.assertEqual(out["bare"], [[every, True], [every, False]])
        self.assertEqual(out["noPlaces"], [[every, True], [every, False]])
        # An answer that lacks no more than what is shown is taken at once.
        self.assertEqual(out["stillBare"], [[every, False]])
        # The minute starts with the first empty answer, not with the lock.
        self.assertEqual(out["lockThenEmpty"], [[every, True], [every, True], [every, True], [0, False]])

    def test_the_first_picture_waits_for_all_of_it_but_not_for_ever(self):
        out = self.run_page("""
            const whole = mind.knowledge, empty = { world: [], leads: [], facts: [], observations: [] };
            const kinds = { whole, empty, busy: { ...empty, busy: true }, bare: { ...whole, places: {} }, mapless: { ...empty, facts: [{ id: 1, map: "" }] } };
            return Object.fromEntries(Object.entries(kinds).map(([name, k]) => [name, [readyToDraw(k, true, 0), readyToDraw(k, false, 5000), readyToDraw(k, false, 13000), readyToDraw(k, true, 61000)]]));""")
        self.assertEqual(out, {"whole": [True, False, True, True], "mapless": [True, False, True, True],
                               "empty": [False, False, False, True], "bare": [False, False, False, True],
                               "busy": [False] * 4})

    def test_thousands_of_nodes_are_laid_out_and_all_drawn(self):
        data = knowledge()
        for n in range(1500):
            data["world"].append(text(100 + n, ("npc", "book", "sign")[n % 3], f"thing {n}",
                                      "" if n % 3 == 1 else f"/wide/map_{n % 90}"))
            data["about"].append({"from": f"world:{100 + n}", "to": f"world:{100 + (n * 7) % 1500}",
                                  "kind": "npc", "term": "x"})
        # As many spots to try as asked for, however tall the shape.
        self.assertTrue(self.run_page("return [0.3, 1, 2.8].every(a => lattice(a, 20000).length >= 20000);"))
        # Every shape of page, and by topic too.
        for mode, aspect in (("place", 0.7), ("place", 2.4), ("topic", 1.4)):
            drawn, nodes, spots = self.run_page(f"""
                const m = knowledgeModel(), t = graphTree(m, "{mode}"), at = arrangeGraph(t, new Map(), {aspect});
                return [graphPlan(m, t, new Set(), new Set()).nodes.length, [...m.nodes.keys()].filter(id => t.nodes.has(id) && (t.kids.has(id) || !t.isArea(id))).length,
                        new Set([...at.values()].map(p => `${{p.x}},${{p.y}}`)).size - at.size];""", data)
            self.assertGreater(drawn, 1500)
            self.assertEqual((drawn, spots), (nodes, 0))


class MindLibraryTests(unittest.TestCase):
    def test_the_vendored_library_is_the_published_file(self):
        body = (STATIC / LIBRARY).read_bytes()
        self.assertEqual(hashlib.sha256(body).hexdigest(), LIBRARY_SHA256)
        self.assertIn(b"Copyright (c) 2016-2026, The Cytoscape Consortium.", body[:200])
        self.assertIn(b"Permission is hereby granted, free of charge", body[:400])

    def test_the_library_adds_no_style_element(self):
        # It adds one unless an element has this id: the page's own style
        # sheet does, and holds the rule (the policy blocks inline styles).
        script = (STATIC / LIBRARY).read_text(encoding="utf-8")
        self.assertEqual(script.count('createElement("style")'), 1)
        self.assertIn('"__________cytoscape_stylesheet"', script)
        self.assertIn('" { position: relative; }"', script)
        html = (STATIC / "index.html").read_text(encoding="utf-8")
        self.assertIn('<link rel="stylesheet" id="__________cytoscape_stylesheet" href="/style.css?', html)
        self.assertIn(".__________cytoscape_container { position: relative; }",
                      (STATIC / "style.css").read_text(encoding="utf-8"))
        self.assertLess(html.index(LIBRARY), html.index("/app.js?"))


class ReadingsTests(unittest.TestCase):
    def test_every_source_is_read_with_its_newest_texts(self):
        with tempfile.TemporaryDirectory() as directory:
            memory = BotMemory(Path(directory) / "memory.sqlite3", server="server", account="account")
            with memory._connect() as db:
                columns = [row[1] for row in db.execute("PRAGMA table_info(observations)")]
                for n in range(1200):
                    # One item examined 1,100 times must not crowd out the rest.
                    source = "examine:hat" if n < 1100 else f"examine:cup {n}"
                    row = {"server": "server", "account": "account", "character": "sera",
                           "first_at": n, "last_at": n if n >= 1100 else 5000 + n, "seen": 1,
                           "map": "/moss/town", "x": 1, "y": 1, "source_kind": "examine",
                           "source_key": source, "source_name": source[8:], "attribution": "exact",
                           "authored": 0, "text": f"text {n}", "text_hash": str(n)}
                    row = {key: value for key, value in row.items() if key in columns}
                    db.execute(f"INSERT INTO observations ({', '.join(row)}) "
                               f"VALUES ({', '.join('?' * len(row))})", tuple(row.values()))
            rows = memory.readings("Sera", per_source=3, limit=10_000)
            self.assertEqual(len({row["source_key"] for row in rows}), 101)
            hats = [row for row in rows if row["source_key"] == "examine:hat"]
            self.assertEqual([row["text"] for row in hats], ["text 1099", "text 1098", "text 1097"])
            self.assertEqual({row["texts"] for row in hats}, {1100})


if __name__ == "__main__":
    unittest.main()
