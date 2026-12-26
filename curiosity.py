"""Her curiosity: short detours to learn the world, and errands from leads
(owner request, 2026-12-20: "Short detours", "Short errands").

**Curiosity** (``CuriosityTask``). Between pulls, when her farm circuit
says a progression detour is safe (the rule owner hints use), and between
tasks, autoplay may hand her one short outing (``outing``), at most one
every ``OUTING_SECONDS``. Her farm maps seldom hold an NPC or a sign, so
her farm circuit also offers one where a town trip (a bank, a shop, a
smith) just ended, before she walks back (``FarmCircuitTask``; live on
2026-12-21 the farm-only checks found one painting in 38 minutes). Each
outing does one thing:

- look at a painting she carries that she has not looked at (an apply; the
  server sends its text, knowledge.py keeps it). It neither moves her nor
  drops her guard: her combat and target stay, and an attack does not end
  it;
- walk to an NPC on her map at most ``RADIUS`` squares away whom she has
  not talked to for ``NPC_AGAIN_SECONDS``, say ``hello`` and follow at most
  ``MAX_PAGES`` topic links, then close the dialog. Only an NPC whose
  authored interface (dialogue_edges' module rules) answers ``hello`` with
  a plain page is chosen, and only plain pages are followed: a page with
  any action (a teleport, a quest step, an item, an enemy, code, a check)
  is never asked for, so a curious talk never changes her quests, money or
  position. At most one talk every ``TALK_SECONDS``;
- walk onto an authored sign on her map at most ``RADIUS`` squares away
  that she has not read, and apply it: an ordinary sign is read only when
  applied (types/sign.c; stepping on reads only a walk-on one, a magic
  mouth). The observation filter attributes its text (her own apply) and
  knowledge.py keeps it; a sign whose text never comes is no read.

An outing gives up after ``OUTING_LIMIT_SECONDS``, and a target tried once
is not tried again in this process. ``Curiosity.counts`` (the dashboard's
knowledge status) says how often she looked, found nothing new near, went
and finished.

**Errands** (``lead_errand``). A lead (leads.py) of kind place, quest or
NPC need whose subject names a map of her world graph, a place (``Places``:
a town is many maps with one name) or an NPC with an interface, may become
one walk there, at most one every ``ERRAND_SECONDS``. The subject may hold
the name with a title or where it lies ("Mira the weaver", "Fern on Moss
Island", ``Places.name_in``), or the lead reader may have read it as one
(``read_as``). The walk is under the owner hints' rules (autoplay: prepared
for trips, not funding a cure, a ready recall, the map not owner-blocked,
its residents not out of her league, no recent death or pack failure on the
way) and only to a map whose difficulty is at most her level: of a place,
the map she would enter it by. Being anywhere in a place is a visit, for
every lead that names it. A lead is tried once (its status: errand, then
visited or failed; open again when no safe way leads there from where she
is; unresolved when it names nothing she can walk to, looked at once more
each time the bot starts). Her curiosity looks around when she arrives.
Her rules overrule both: any unsafe state ends the walk as it ends any
other.
"""

from __future__ import annotations

import functools
import logging
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import constants as c
from . import knowledge, observations
from .tasks import BotTask, TaskStatus

log = logging.getLogger(__name__)

RADIUS = 15
NPC_AGAIN_SECONDS = 7 * 24 * 3600.0
OUTING_SECONDS = 600.0
TALK_SECONDS = 180.0
OUTING_LIMIT_SECONDS = 90.0
MAX_PAGES = 4
PAGE_WAIT_SECONDS = 4.0
SIGN_WAIT_SECONDS = 2.0
PAINTING_WAIT_SECONDS = 2.0
ERRAND_SECONDS = 3600.0
# After a look found no usable lead, the next look waits this long.
ERRAND_LOOK_SECONDS = 600.0
# How soon a look asks again for a way the planner worker is still finding.
ERRAND_WAIT_SECONDS = 1.0
ERRAND_KINDS = ("place", "quest", "npc_need")
# Leads one look reads, and the walkable ones whose way it checks: a look
# runs on the tick, so its work is bounded.
ERRAND_LOOK_LEADS = 500     # all she keeps (leads.LEAD_CAP)
ERRAND_RECHECK_SECONDS = 6 * 3600.0
# An errand that found no way only because its recall home was lost (a threat
# near her, or the spell failed) goes again this soon, so many times in a row.
ERRAND_RETRY_SECONDS = 300.0
ERRAND_RETRIES = 3
# How a walk's error starts when no way leads there that an optional trip
# may take (NavigateTask): from another place there may be one.
NO_WAY = ("no component route", "no route to")
# Outings at one target that an attack may cut short in all (the first is
# retried, the last is not).
ATTACKS_PER_TARGET = 2
ERRAND_LOOK_ROUTES = 5
# What map names put before a place's own name ("The City of Greyton").
_PLACE_PREFIX = re.compile(r"^(?:the )?(?:(?:city|town|village) of )?")
# The same as a text writes it, inside a subject ("Fern, The City of Ashby").
_WRITTEN_PREFIX = re.compile(r"^(?:The )?(?:(?:City|Town|Village) of )?")
# Map names that are no place's own name.
_NO_NAMES = frozenset({"", "world", "<unnamed>", "sewers"})
# What may follow a name a subject holds: its end, a mark, or a word that
# starts a title or says where it is ("Mira the weaver", "Fern on Moss
# Island"). Any other word makes another thing of it ("Fern sewer system").
_AFTER_NAME = re.compile(r"\s*(?:$|[,;:.!?()]|(?:the|of|on|in|at|by|from|near|north|south|east|"
                         r"west)\b)", re.IGNORECASE)
# Before a name, these point beside the place, not at it.
_BESIDE_NAME = re.compile(r"\b(?:(?:north|south|east|west|miles?) (?:of|from)|away from|near|outside|beyond|around|past|"
                          r"behind|above|below|beneath|under)\s+(?:the\s+)?$", re.IGNORECASE)
_PLAIN_TAGS = frozenset({"message", "response"})


@dataclass(frozen=True)
class Target:
    kind: str           # painting | npc | sign
    key: str
    name: str
    map: str = ""
    x: int = 0
    y: int = 0
    tag: int = 0
    plain: frozenset[str] = frozenset()


@functools.lru_cache(maxsize=4096)
def plain_dialogs(xml_path: str, npc: str) -> frozenset[str]:
    """The dialogue names an NPC's interface answers with only a plain
    page: messages and responses (topic links, or close), nothing else, in
    every interface the server's module for this NPC holds. Empty when the
    interface does anything the module rules do not model (dispatch, code,
    regex dialogues, inheritance)."""
    from .dialogue_edges import compiled_module, server_module
    path = Path(xml_path)
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError):
        return frozenset()
    module = server_module(path, npc)
    mine = [interface for interface in root.iter("interface")
            if compiled_module(path, interface) == module]
    if not mine:
        return frozenset()
    plain: dict[str, bool] = {}
    for interface in mine:
        if interface.get("inherit") is not None or \
                any(child.tag != "dialog" for child in interface):
            return frozenset()
        for dialog in interface.findall("dialog"):
            if dialog.get("regex") is not None or dialog.get("inherit") is not None:
                return frozenset()
            name = (dialog.get("name") or "").casefold()
            ok = bool(name) and all(_plain_child(child) for child in dialog) and \
                any(child.tag == "message" for child in dialog)
            plain[name] = plain.get(name, True) and ok
    return frozenset(name for name, ok in plain.items() if ok)


def _plain_child(child: ET.Element) -> bool:
    if child.tag not in _PLAIN_TAGS:
        return False
    if child.tag == "message":
        return not len(child)
    if set(child.attrib) - {"destination", "message", "action"}:
        return False
    return (child.get("action") or "") in ("", "close") and not len(child)


class Curiosity:
    """Her curiosity's state for one connection (``state(client)``)."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.last_outing = float("-inf")
        self.last_talk = float("-inf")
        self.tried: set[str] = set()
        self.last_errand = float("-inf")
        self.next_errand_look = float("-inf")
        # The ways checked by the look under way, and whether it waits for
        # the planner worker's answer about one (next_errand).
        self.errand_routes = 0
        self.errand_waiting = False
        self.errand_lead: int | None = None
        # Where it leads (resolve_lead).
        self.errand_to: tuple | None = None
        self.errand_from = ""
        # The map names of the graph last looked at, and whether this
        # process has read the unresolved leads again.
        self.places: Places | None = None
        self.reviewed = False
        # Leads whose way a look checked, and when: skipped for
        # ERRAND_RECHECK_SECONDS so later leads get their turn.
        self.checked: dict[int, float] = {}
        # When each lead's way was last checked, kept: the order of a look.
        self.errand_tried: dict[int, float] = {}
        # How often in a row a lead's errand went again soon after its
        # recall home was lost (ERRAND_RETRIES).
        self.errand_retries: dict[int, int] = {}
        self.attacked: dict[str, int] = {}
        # How often she looked for an outing (outing), found nothing new
        # near, went, finished, and why outings ended early.
        self.counts = {"looked": 0, "nothing_near": 0, "started": 0, "completed": 0,
                       "failed": 0}
        self.endings: dict[str, int] = {}

    def ended(self, task: "CuriosityTask") -> None:
        """Count an outing's end."""
        if task.status == TaskStatus.COMPLETE:
            self.counts["completed"] += 1
        elif task.status == TaskStatus.FAILED:
            self.counts["failed"] += 1
            reason = str(task.error or "failed")[:60]
            self.endings[reason] = self.endings.get(reason, 0) + 1
            if len(self.endings) > 20:
                self.endings.pop(min(self.endings, key=self.endings.get))

    def status(self) -> dict[str, Any]:
        return {**self.counts, "endings": dict(self.endings),
                # Since she last looked for an outing (one found or not).
                "last_look_ago": (None if self.last_outing == float("-inf")
                                  else round(self.clock() - self.last_outing, 1))}

    def due(self) -> bool:
        return self.clock() - self.last_outing >= OUTING_SECONDS


def state(client: Any) -> Curiosity:
    found = getattr(client, "curiosity", None)
    if found is None:
        found = client.curiosity = Curiosity()
    return found


def enabled(client: Any) -> bool:
    return bool(getattr(getattr(client, "config", None), "curiosity", True))


def _known(client: Any, kind: str, since: float = 0.0) -> set[str]:
    character = getattr(client, "_memory_character", "")
    if not character:
        return set()
    try:
        return client._memory_store().knowledge_sources(character, kind, since=since,
                                                        timeout=0.25)
    except Exception:
        return set()


def _painting_names(client: Any) -> set[str]:
    """The names of the paintings she has looked at (knowledge rows)."""
    character = getattr(client, "_memory_character", "")
    if not character:
        return set()
    try:
        rows = client._memory_store().knowledge(character, kinds=(knowledge.PAINTING,),
                                                limit=knowledge.CAPS[knowledge.PAINTING],
                                                timeout=0.25)
    except Exception:
        return set()
    return {_bare(str(row.get("name") or "")) for row in rows if row.get("name")}


def _bare(name: str) -> str:
    return re.sub(r"^(?:an?|the)\s+", "", " ".join(name.split()).casefold())


def _distance(client: Any, x: int, y: int) -> int:
    m = client.state.map
    return max(abs(m.world_x - x), abs(m.world_y - y))


def next_target(client: Any, graph: Any) -> Target | None:
    """Her next curious look, nearest first: a carried painting, then an
    NPC, then a sign; None when nothing new is near."""
    cur = state(client)
    m = client.state.map
    if not m.path:
        return None
    looked = _painting_names(client)
    for item in client.state.inventory:
        if item.item_type != c.TYPE_PAINTING or item.flags & c.ITEM_UNPAID:
            continue
        key = f"painting-item:{item.name.casefold()}"
        if key in cur.tried or not item.name:
            continue
        # Its image resource is unknown before the look: tried once a
        # process by name, and skipped once any painting of that name is in.
        if _bare(item.name) in looked:
            continue
        return Target("painting", key, item.name, tag=item.tag)
    if cur.clock() - cur.last_talk >= TALK_SECONDS:
        talked = _known(client, knowledge.NPC, since=time.time() - NPC_AGAIN_SECONDS)
        map_root = Path(getattr(graph, "map_root", "") or ".")
        npcs = []
        for source, x, y, name, resource in getattr(graph, "dialogue_npcs", ()):
            if source != m.path or _distance(client, x, y) > RADIUS:
                continue
            key = f"npc:{source}:{name.casefold()}"
            if key in talked or key in cur.tried:
                continue
            plain = plain_dialogs(str(map_root / resource.lstrip("/")), name)
            if "hello" not in plain:
                continue
            npcs.append((_distance(client, x, y), Target("npc", key, name, source, x, y,
                                                         plain=plain)))
        if npcs:
            return min(npcs, key=lambda pair: pair[0])[1]
    content = getattr(client, "authored_content", None)
    if content is not None:
        read = _known(client, knowledge.SIGN)
        signs = []
        for (source, x, y), found in content.sources.items():
            if source != m.path or _distance(client, x, y) > RADIUS:
                continue
            for item in found:
                if item.kind != "sign" or not item.msg_hash or item.key in read or \
                        item.key in cur.tried:
                    continue
                signs.append((_distance(client, x, y),
                              Target("sign", item.key, item.name, source, x, y)))
        if signs:
            return min(signs, key=lambda pair: pair[0])[1]
    return None


class CuriosityTask(BotTask):
    """One short outing (module docstring)."""

    def __init__(self, graph: Any, target: Target, *, clock=time.monotonic,
                 safety: Any = None, limit_seconds: float = OUTING_LIMIT_SECONDS,
                 outing: bool = True, map_leaves: int = 0):
        super().__init__(f"curiosity:{target.kind}:{target.name}")
        self.safety = safety
        self.limit_seconds = limit_seconds
        # False: one stop of an owner's reading trip (reading.py), which
        # neither spaces nor counts her own outings.
        self.outing = outing
        # Times her walk there may take her off its map and back (a way
        # round through the next map, a push over the edge); one more ends
        # it. An outing's walk stays on her map (0).
        self.map_leaves = map_leaves
        self.leaves = 0
        self._off_map = False
        # Wall clock of her apply on a sign: its text comes after it.
        self.applied_at = 0.0
        self.graph = graph
        self.target = target
        self.clock = clock
        self.child: BotTask | None = None
        self.stage = "approach"
        self.started = 0.0
        self.waited_from = 0.0
        self.asked: list[str] = []
        self.pages = 0
        self.last_text = ""
        self.before: Any = None
        # Wall-clock time she began to act there (message times are wall
        # clock): only an attack after it ends the outing.
        self.acting_since = float("inf")
        self._cur: Curiosity | None = None

    def complete(self) -> None:
        counted = self.status in (TaskStatus.COMPLETE, TaskStatus.FAILED)
        super().complete()
        if self._cur is not None and not counted:
            self._cur.ended(self)

    def fail(self, reason: str) -> None:
        counted = self.status in (TaskStatus.COMPLETE, TaskStatus.FAILED)
        super().fail(reason)
        if self._cur is not None and not counted:
            self._cur.ended(self)

    async def start(self, client: Any) -> None:
        await super().start(client)
        self.started = self.clock()
        cur = state(client)
        cur.tried.add(self.target.key)
        if self.outing:
            self._cur = cur
            cur.last_outing = self.started
            cur.counts["started"] += 1
        log.info("curiosity: %s %s on %s", self.target.kind, self.target.name,
                 client.state.map.path)
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder("curiosity", f"{self.target.kind}: {self.target.name}")

    async def tick(self, client: Any) -> None:
        if self.status == TaskStatus.READY:
            await self.start(client)
        if self.clock() - self.started > self.limit_seconds:
            await self._close(client)
            self.fail(f"curiosity outing ran over {self.limit_seconds:.0f} s")
            return
        if (self.stage != "approach" and self.target.kind != "painting" and
                _attacked(client, self.acting_since)):
            # Something attacks her where she stands: the outing ends and
            # her rules take over; the target may be tried again later.
            await self._close(client)
            cur = state(client)
            cur.attacked[self.target.key] = cur.attacked.get(self.target.key, 0) + 1
            if cur.attacked[self.target.key] < ATTACKS_PER_TARGET:
                cur.tried.discard(self.target.key)
            self.fail("attacked during a curious outing")
            return
        kind = self.target.kind
        if kind == "painting":
            await self._painting(client)
        elif self.stage == "approach":
            await self._approach(client)
        elif kind == "npc":
            await self._talk(client)
        else:
            await self._sign(client)

    async def _painting(self, client: Any) -> None:
        if self.stage == "approach":
            if self.target.tag not in client.state.items:
                self.fail("the painting is gone")
                return
            await client.apply(self.target.tag)
            self.stage, self.waited_from = "look", self.clock()
            self.acting_since = time.time()
            return
        if self.clock() - self.waited_from >= PAINTING_WAIT_SECONDS:
            self.complete()

    async def _approach(self, client: Any) -> None:
        from .navigation import NavigateThenTask, _ArriveTask
        off = left_map(self, client)
        if off and self.leaves > self.map_leaves:
            self.fail(left_map_reason(self))
            return
        # A sign is read where it lies: she stands on it.
        near = 2 if self.target.kind == "npc" else 0
        if not off and _distance(client, self.target.x, self.target.y) <= near:
            self.child = None
            self.stage, self.waited_from = "act", self.clock()
            self.acting_since = time.time()
            return
        if self.child is None:
            # The walk defends and heals itself as any other does.
            self.child = NavigateThenTask(self.graph, self.target.map,
                                          _ArriveTask("curiosity"),
                                          destination_xy=(self.target.x, self.target.y),
                                          combat_approach=True, safety=self.safety)
            self.child.navigation.tolerance = near
        await self.child.tick(client)
        if self.child.status == TaskStatus.FAILED:
            self.fail(f"could not walk there: {self.child.error}")
        elif self.child.status == TaskStatus.COMPLETE and \
                _distance(client, self.target.x, self.target.y) > near:
            self.fail("the walk ended short of it")

    async def _talk(self, client: Any) -> None:
        name = self.target.name
        if not self.asked:
            state(client).last_talk = self.clock()
            # A dialog already open is not her answer.
            self.before = client.state.interface
            await client.talk("hello", name)
            self.asked.append("hello")
            self.waited_from = self.clock()
            return
        # Any page after her hello is the NPC's answer, whatever its title.
        interface = client.state.interface
        if interface is None or interface is self.before or \
                interface.text == self.last_text:
            if self.clock() - self.waited_from > PAGE_WAIT_SECONDS:
                await self._close(client)
                if self.pages:
                    self.complete()
                else:
                    self.fail(f"{name} did not answer")
            return
        self.last_text = interface.text
        self.pages += 1
        topic = self._next_topic(interface.links)
        if topic is None or self.pages >= MAX_PAGES:
            await self._close(client)
            self.complete()
            return
        await client.talk(topic, name)
        self.asked.append(topic.casefold())
        self.waited_from = self.clock()

    def _next_topic(self, links: list[str]) -> str | None:
        import re
        for link in links:
            match = re.search(r"\[a=([^:\]]*):([^\]]*)\]", link)
            if not match:
                continue
            action, destination = match.groups()
            topic = destination.strip()
            if action or not topic or topic.startswith("/"):
                continue
            if topic.casefold() in self.target.plain and topic.casefold() not in self.asked:
                return topic
        return None

    async def abandon(self, client: Any) -> None:
        """Another phase takes over: close the dialog she opened; the
        outing ends (counted) as taken over."""
        if self.status not in (TaskStatus.COMPLETE, TaskStatus.FAILED):
            self.fail("taken over")
        await self._close(client)

    async def _close(self, client: Any) -> None:
        # Any dialog open after her hello is the one she opened (an NPC may
        # answer under another title than its map name).
        if self.target.kind != "npc" or not self.asked or \
                client.state.interface is None or client.state.interface is self.before:
            return
        try:
            await client.send_talk_close()
        except ConnectionError:
            raise
        except Exception:
            log.debug("curiosity: closing the dialog failed", exc_info=True)

    async def _sign(self, client: Any) -> None:
        if self.stage == "act":
            # Applied where it lies (the item on her square): the server
            # reads an ordinary sign only so (types/sign.c).
            own = observations.plain(self.target.name)
            sign = next((item for item in client.state.ground
                         if item.item_type in (0, observations.TYPE_SIGN) and
                         observations.plain(item.name) == own), None)
            if sign is None:
                self.fail("no sign underfoot")
                return
            self.applied_at = time.time()
            await client.apply(sign.tag)
            self.stage, self.waited_from = "read", self.clock()
            return
        if _sign_text_came(client, self.target, self.applied_at):
            self.complete()
        elif self.clock() - self.waited_from >= SIGN_WAIT_SECONDS:
            self.fail("the sign gave no text")


def left_map(task: Any, client: Any) -> bool:
    """Whether she stands off ``task.target``'s map, counting each time she
    leaves it (``task.leaves``)."""
    off = client.state.map.path != task.target.map
    if off and not task._off_map:
        task.leaves += 1
    task._off_map = off
    return off


def left_map_reason(task: Any) -> str:
    if not task.map_leaves:
        return "she left the map"
    return f"she left the map {task.leaves} times"


def _sign_text_came(client: Any, target: Target, since: float) -> bool:
    """Whether the sign's authored text reached her after ``since`` (wall
    clock), as the observation filter matches it; without authored content
    to tell, any message after it. With content that holds no text for this
    sign, nothing is its text."""
    content = getattr(client, "authored_content", None)
    digests = {source.msg_hash for source in
               (content.at(target.map, target.x, target.y) if content is not None else ())
               if source.key == target.key and source.msg_hash}
    for entry in getattr(client.state, "messages", ()):
        if float(entry[0]) < since:
            continue
        if content is None or observations.text_hash(str(entry[-1])) in digests:
            return True
    return False


class _Since:
    """Her state, with only the messages after a moment."""

    def __init__(self, state: Any, since: float):
        self._state = state
        self.messages = [entry for entry in getattr(state, "messages", ())
                         if float(entry[0]) > since]

    def __getattr__(self, name: str) -> Any:
        return getattr(self._state, name)


def _attacked(client: Any, since: float) -> bool:
    """Whether a creature acted on her after ``since`` (wall clock), by the
    farm circuit's rule (FarmCircuitTask._attacked_recently)."""
    from types import SimpleNamespace
    from .navigation import FarmCircuitTask
    try:
        view = SimpleNamespace(state=_Since(client.state, since))
        return FarmCircuitTask._attacked_recently(view)
    except Exception:
        return False


async def outing(client: Any, graph: Any, safety: Any = None) -> CuriosityTask | None:
    """Her next outing when one is due and something new is near."""
    if not enabled(client):
        return None
    cur = state(client)
    if not cur.due():
        return None
    cur.counts["looked"] += 1
    target = next_target(client, graph)
    if target is None:
        # Nothing new here: look again after the usual spacing.
        cur.counts["nothing_near"] += 1
        cur.last_outing = cur.clock()
        return None
    return CuriosityTask(graph, target, clock=cur.clock, safety=safety)


# Errands from leads.

class Places:
    """The maps of each place by name, indexed once a graph."""

    def __init__(self, graph: Any):
        self.graph, self.size = graph, len(graph.nodes)
        self.named: dict[str, list[str]] = {}
        # Names without their prefix, to the full names that have it.
        self.short: dict[str, set[str]] = {}
        for path, node in graph.nodes.items():
            name = " ".join(str(node.name or "").split()).casefold()
            if name:
                self.named.setdefault(name, []).append(path)
                self.short.setdefault(_PLACE_PREFIX.sub("", name), set()).add(name)
        self._one: dict[str, bool] = {}
        # Where the NPCs with an interface stand, by name.
        self.npcs: dict[str, set[tuple[str, int, int]]] = {}
        written = {_WRITTEN_PREFIX.sub("", " ".join(str(node.name or "").split()))
                   for node in graph.nodes.values()}
        for source, x, y, name, _ in getattr(graph, "dialogue_npcs", ()):
            self.npcs.setdefault(name.casefold(), set()).add((source, x, y))
            written.add(name)
        # Every proper name, the longest first: "Fern Sewers" is not "Fern".
        names = sorted((name for name in written if name.casefold() not in _NO_NAMES and
                        name != name.casefold()), key=lambda name: (-len(name), name))
        self._written = (re.compile(rf"(?<!\w)(?:{'|'.join(map(re.escape, names))})(?!\w|'s)")
                         if names else None)

    def find(self, subject: str) -> tuple[tuple[str, ...], tuple[int, int] | None] | None:
        """Where a name is: the one NPC of that name (its map and square),
        else the maps of the place."""
        npcs = self.npcs.get(" ".join(subject.split()).casefold(), ())
        if len(npcs) == 1:
            source, x, y = next(iter(npcs))
            return (source,), (x, y)
        maps = () if npcs else self.maps(subject)
        return (maps, None) if maps else None

    def shared(self, subject: str) -> bool:
        """Whether this is a name of several people, or of places apart: no
        part of it, and no model, can tell which."""
        name = " ".join(subject.split())
        folded = name.casefold()
        return (len(self.npcs.get(folded, ())) > 1 or
                name != folded and folded in self.named and not self.maps(name))

    def name_in(self, subject: str) -> str:
        """The one known name a longer subject holds, written as the game
        writes it, or "": the first, when what follows is its title or where
        it lies ("Fern, The City of Ashby" is Fern)."""
        text = " ".join(subject.replace("\u2019", "'").split())
        match = self._written.search(text) if self._written is not None else None
        if (match is None or not _AFTER_NAME.match(text, match.end()) or
                _BESIDE_NAME.search(text[:match.start()]) or
                self.find(match.group()) is None):
            return ""
        return match.group()

    def names(self, heard_on: str, leave_out: str = "") -> dict[str, str]:
        """The names a text read on the map ``heard_on`` may mean, as the game
        writes them, to "person" or "place": each says where to go, and the
        ways from there lead to it. ``leave_out``: who said it."""
        from .navigation import map_hops
        near = map_hops(self.graph, heard_on) or self.graph.nodes
        people = {name: "person" for source, _, _, name, _ in
                  getattr(self.graph, "dialogue_npcs", ()) if source in near}
        places = {" ".join(str(self.graph.nodes[path].name or "").split()): "place"
                  for path in near}
        people.pop(leave_out, None)
        return {name: kind for name, kind in sorted({**places, **people}.items())
                if name.casefold() not in _NO_NAMES and name != name.casefold() and
                self.find(name) is not None}

    def maps(self, subject: str) -> tuple[str, ...]:
        """The maps of the place ``subject`` names, or (): one map of that
        name, or for a proper name (written with a capital: "Brynknot", not
        "sewers") also several that hang together, and a name that differs
        only in its prefix. Maps apart are different places with one name."""
        name = " ".join(subject.split())
        folded = name.casefold()
        maps = self.named.get(folded)
        if maps is not None and len(maps) == 1:
            return tuple(maps)
        if name == folded:
            return ()
        if maps is None:
            full = self.short.get(_PLACE_PREFIX.sub("", folded), set())
            if len(full) != 1:
                return ()
            folded = next(iter(full))
            maps = self.named[folded]
        if folded not in self._one:
            self._one[folded] = self._connected(maps)
        return tuple(sorted(maps)) if self._one[folded] else ()

    def _connected(self, maps: list[str]) -> bool:
        """Whether the ways between these maps alone join them all, taken in
        either direction."""
        beside: dict[str, set[str]] = {path: set() for path in maps}
        for path in maps:
            for edge in self.graph.nodes[path].edges:
                if edge.destination in beside:
                    beside[path].add(edge.destination)
                    beside[edge.destination].add(path)
        seen, todo = {maps[0]}, [maps[0]]
        while todo:
            fresh = beside[todo.pop()] - seen
            seen |= fresh
            todo.extend(fresh)
        return len(seen) == len(beside)


def read_lead(places: Places, lead: dict[str, Any]) -> str:
    """The name of the map or NPC a lead is about, or "": its subject as
    written, a known name in it, or what the lead reader read it as
    (``read_as``, leads.LeadReader)."""
    subject = " ".join(str(lead.get("subject") or "").split())
    if not subject:
        return ""
    if places.find(subject) is not None:
        return subject
    if places.shared(subject):
        return ""
    read_as = str(lead.get("read_as") or "")
    return places.name_in(subject) or (read_as if places.find(read_as) is not None else "")


def resolve_lead(graph: Any, lead: dict[str, Any], places: Places | None = None
                 ) -> tuple[tuple[str, ...], tuple[int, int] | None] | None:
    """Where the map or NPC a lead is about is (``Places.find``); None when
    ambiguous or unknown."""
    places = places or Places(graph)
    name = read_lead(places, lead)
    return places.find(name) if name else None


def next_errand(client: Any, graph: Any, usable, enters=lambda maps, xy: maps[0]
                ) -> tuple[dict, str, tuple | None] | None:
    """The next open lead she may walk to (``usable(path)`` applies the
    owner hints' safety rules), marking leads that name nothing walkable
    unresolved; None when none, or one ran within ERRAND_SECONDS.
    ``enters(maps, xy)`` answers which map of a place she would enter it by,
    None without a way there, or PLANNING: the look then goes on with the
    same lead a moment later."""
    from .navigation import PLANNING
    if not enabled(client):
        return None
    cur = state(client)
    now = cur.clock()
    if now - cur.last_errand < ERRAND_SECONDS or now < cur.next_errand_look:
        return None
    cur.next_errand_look = now + ERRAND_LOOK_SECONDS
    if not cur.errand_waiting:
        cur.errand_routes = 0
    cur.errand_waiting = False
    cur.checked = {lead: at for lead, at in cur.checked.items()
                   if now - at < ERRAND_RECHECK_SECONDS}
    character = getattr(client, "_memory_character", "")
    if not character:
        return None
    memory = client._memory_store()
    try:
        leads = memory.leads(character, status="open", limit=ERRAND_LOOK_LEADS,
                             timeout=0.25)
        again = [] if cur.reviewed else memory.leads(
            character, status="unresolved", limit=ERRAND_LOOK_LEADS, timeout=0.25)
    except Exception:
        return None
    if cur.places is None or cur.places.graph is not graph or \
            cur.places.size != len(graph.nodes):
        cur.places = Places(graph)
    level = int(client.state.stats.get("level", 0) or 0)
    updates: list[tuple[int, str, str]] = []
    readings: list[tuple[int, str]] = []
    if not cur.reviewed:
        # Leads given up for want of a way, before such ones stayed open.
        try:
            again = again + [
                lead for lead in memory.leads(character, status="failed",
                                              limit=ERRAND_LOOK_LEADS, timeout=0.25)
                if str(lead.get("note") or "").startswith(NO_WAY)]
        except Exception:
            return None
    for lead in again:
        if lead.get("kind") in ERRAND_KINDS and \
                resolve_lead(graph, lead, cur.places) is not None:
            updates.append((lead["id"], "open", ""))
            leads.append(lead)
    # The ones never tried first, then the one tried longest ago: a lead
    # that stays open must not come before the rest each time.
    leads.sort(key=lambda lead: cur.errand_tried.get(int(lead["id"]), float("-inf")))
    here = client.state.map.path
    chosen = None
    for lead in leads:
        if lead.get("kind") not in ERRAND_KINDS:
            continue
        found = resolve_lead(graph, lead, cur.places)
        if found is None:
            updates.append((lead["id"], "unresolved", "names no map or NPC she knows"))
            continue
        maps, xy = found
        name = read_lead(cur.places, lead)
        if name.casefold() != " ".join(str(lead["subject"]).split()).casefold() and \
                name != lead.get("read_as"):
            readings.append((lead["id"], name))
        if here in maps:
            updates.append((lead["id"], "visited", f"already on {here}"))
            continue
        if not any(_within(graph, path, level) for path in maps):
            continue
        if cur.errand_routes >= ERRAND_LOOK_ROUTES or \
                now - cur.checked.get(int(lead["id"]), float("-inf")) < ERRAND_RECHECK_SECONDS:
            continue
        # Of a place, the map she would enter it by: a farther one within her
        # level may lie behind those that are not.
        path = enters(maps, xy)
        if path is PLANNING:
            cur.errand_waiting = True
            cur.next_errand_look = now + ERRAND_WAIT_SECONDS
            break
        cur.errand_routes += 1
        cur.checked[int(lead["id"])] = cur.errand_tried[int(lead["id"])] = now
        if path is None:
            recorder = getattr(client, "record_action", None)
            if recorder is not None:
                recorder("lead-errand-later", f"{lead['id']}: no way found to {lead['subject']}")
        elif _within(graph, path, level) and usable(path):
            chosen = (lead, path, xy)
            break
        cur.errand_retries.pop(int(lead["id"]), None)
    if updates or readings:
        try:
            memory.set_leads_status(character, updates, timeout=0.25)
            memory.set_leads_read_as(character, readings, timeout=0.25)
        except Exception:
            log.debug("lead statuses not kept", exc_info=True)
            return chosen
    cur.reviewed = True
    return chosen


def _within(graph: Any, path: str, level: int) -> bool:
    node = graph.nodes.get(path)
    return node is not None and not (node.difficulty and node.difficulty > level)


def _set_status(client: Any, lead_id: int, status: str, note: str) -> None:
    character = getattr(client, "_memory_character", "")
    if not character:
        return
    try:
        client._memory_store().set_lead_status(character, lead_id, status, note,
                                               timeout=0.25)
    except Exception:
        log.debug("lead status not kept", exc_info=True)


def errand_started(client: Any, lead: dict[str, Any], path: str) -> None:
    cur = state(client)
    cur.last_errand = cur.clock()
    cur.errand_lead = int(lead["id"])
    cur.errand_from = client.state.map.path
    cur.errand_to = (resolve_lead(cur.places.graph, lead, cur.places)
                     if cur.places is not None else None)
    _set_status(client, lead["id"], "errand", f"walking to {path}")
    recorder = getattr(client, "record_action", None)
    if recorder is not None:
        recorder("lead-errand", f"{lead['kind']}: {lead['subject']} -> {path}")


def errand_ended(client: Any, ok: bool, detail: str, *,
                 recall_lost: bool = False) -> None:
    """Settle the errand under way. ``recall_lost``: the recall home it
    chose first never took her there (NavigateThenTask.recall_first_lost)."""
    cur = state(client)
    if cur.errand_lead is None:
        return
    recorder = getattr(client, "record_action", None)
    if not ok and detail.startswith(NO_WAY):
        # Live, on 2026-12-23: every lead that ever failed did so on a farm
        # among maps an optional trip avoids. It stays open, is looked at
        # again after ERRAND_RECHECK_SECONDS (next_errand's ``checked``),
        # and no hour is spent on it when she never left the map.
        lead, stayed = cur.errand_lead, client.state.map.path == cur.errand_from
        _set_status(client, lead, "open", detail)
        retries = cur.errand_retries.pop(lead, 0)
        again = recall_lost and stayed and retries < ERRAND_RETRIES
        if again:
            # Live, on 2026-12-26: a creature beside her stopped the recall
            # both errands to one island needed, and each waited six hours.
            cur.errand_retries[lead] = retries + 1
            cur.checked.pop(lead, None)
            cur.next_errand_look = cur.clock() + ERRAND_RETRY_SECONDS
        if recorder is not None:
            recorder("lead-errand-later", f"{lead}: " + (
                f"recall lost, again in {ERRAND_RETRY_SECONDS / 60:.0f} minutes: "
                if again else "") + detail)
        cur.errand_lead = None
        if stayed:
            cur.last_errand = float("-inf")
        return
    cur.errand_retries.pop(cur.errand_lead, None)
    _set_status(client, cur.errand_lead, "visited" if ok else "failed", detail)
    if recorder is not None:
        recorder("lead-errand-done" if ok else "lead-errand-failed",
                 f"{cur.errand_lead}: {detail}")
    if ok:
        _visited_too(client, cur)
    cur.errand_lead = None
    # Look around where she arrived at once.
    cur.last_outing = float("-inf")


def _visited_too(client: Any, cur: Curiosity) -> None:
    """She arrived: the other open leads that name this place ("Greyton",
    "City of Greyton") or the person she came for ("Mira the weaver", "a
    letter for Mira") need no walk of their own."""
    character, here = getattr(client, "_memory_character", ""), client.state.map.path
    if not character or cur.places is None:
        return
    try:
        memory = client._memory_store()
        updates = []
        for lead in memory.leads(character, status="open", limit=ERRAND_LOOK_LEADS,
                                 timeout=0.25):
            if lead.get("kind") not in ERRAND_KINDS:
                continue
            found = resolve_lead(cur.places.graph, lead, cur.places)
            if found is not None and (found == cur.errand_to or
                                      found[1] is None and here in found[0]):
                updates.append((lead["id"], "visited", f"already on {here}"))
        memory.set_leads_status(character, updates, timeout=0.25)
    except Exception:
        log.debug("lead statuses not kept", exc_info=True)
