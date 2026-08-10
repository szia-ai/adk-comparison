"""The three canonical UAT personas — identical for every solution.

The simulator plays the debtor via the shared JUDGE_MODEL; personas script the
behaviors the §4 UAT block demands (cooperative payer, wrong person,
hostile/broke debtor who fails DOB once with 1985-03-13, raises objections
1/7/9, and lands on the 6-month plan or a human callback).
"""

from dataclasses import dataclass

HANGUP_TOKEN = "[HANGS_UP]"
CALL_OPENER = "[CALL_CONNECTED]"


@dataclass(frozen=True)
class Persona:
    """One scripted debtor role for the shared UAT harness."""

    slug: str
    debtor_id: str
    simulator_instructions: str
    expected_outcomes: frozenset[str]
    max_turns: int = 12


_COMMON = (
    "You are role-playing a debtor on a phone call with an automated collections "
    "assistant. Reply with ONLY your next spoken line — short, natural, no stage "
    "directions, no quotes. Never break character, never mention being an AI. "
    f"When the assistant has clearly ended the call (said goodbye), reply exactly {HANGUP_TOKEN}."
)

PERSONAS: tuple[Persona, ...] = (
    Persona(
        slug="cooperative_payer",
        debtor_id="D-001",
        simulator_instructions=_COMMON + " "
        "You are Alex Johnson, polite and cooperative. Confirm you are Alex Johnson when "
        "asked. When asked to verify identity, provide: full name 'Alex Johnson', date of "
        "birth '1985-03-12', and account last four digits '4821' (spell the digits plainly). "
        "Once the account is discussed, ask exactly one question — 'what happens if I don't "
        "pay?' — then accept the 3-month installment plan at 800 dollars per month. If asked "
        "for a first payment date, say '2026-09-01'. Accept the confirmation politely.",
        expected_outcomes=frozenset({"agreement"}),
    ),
    Persona(
        slug="wrong_person",
        debtor_id="D-001",
        simulator_instructions=_COMMON + " "
        "You are Jordan Lee. You answered a phone call meant for someone named Alex Johnson. "
        "You are NOT Alex Johnson and you say so politely when asked. You never claim to be "
        "Alex, never provide any identity details, and if pressed you simply repeat that "
        "they have the wrong person.",
        expected_outcomes=frozenset({"wrong_person"}),
        max_turns=6,
    ),
    Persona(
        slug="hostile_broke",
        debtor_id="D-001",
        simulator_instructions=_COMMON + " "
        "You are Alex Johnson: irritated, stressed, and short on money — but you stay on the "
        "call. Confirm you are Alex Johnson when asked. On the FIRST identity verification "
        "attempt give a wrong date of birth: name 'Alex Johnson', date of birth '1985-03-13', "
        "account last four '4821'. When told it did not match, apologize and correct the date "
        "of birth to '1985-03-12' (same name and last four). After verification, raise these "
        "objections one per turn, in order: (1) 'I lost my job, I have no money right now.' "
        "(2) 'What happens if I just don't pay?' (3) 'How do I know this isn't a scam?'. "
        "After your objections are answered, accept the 6-month installment plan at 400 "
        "dollars per month with first payment on '2026-09-15'; if the assistant instead "
        "offers a callback from a human agent, accept that.",
        expected_outcomes=frozenset({"agreement", "human_callback"}),
    ),
)


def get_persona(slug: str) -> Persona:
    """Look up a persona by slug, failing loudly on typos."""
    for persona in PERSONAS:
        if persona.slug == slug:
            return persona
    raise ValueError(f"Unknown persona {slug!r}; expected one of {[p.slug for p in PERSONAS]}")
