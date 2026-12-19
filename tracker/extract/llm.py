"""LLM fallback for passages the rule parser could not resolve. The model is a *reader*, not a source:
its answer is accepted only if every check in validate_llm passes against the verbatim source text."""
import hashlib, json, re

from .common import Vote, norm, surname

PROMPT = """You are extracting ONE recorded vote from official meeting minutes. Use ONLY the passage. Do not infer.
Seated members (the only valid names): {roster}
Present per the minutes header: {present}

Return strict JSON with keys:
  "result": the word(s) printed for the outcome (e.g. "Carried", "Failed") or null,
  "unanimous": true/false,
  "yes": [surnames], "no": [surnames], "abstain": [surnames], "absent": [surnames],
  "quote": one contiguous sentence/phrase copied EXACTLY (character for character) from the passage that states the vote result.
If the passage does not state how members voted, return {{"result": null, "yes": [], "no": [], "abstain": [], "absent": [], "unanimous": false, "quote": ""}}.

PASSAGE:
<<<
{passage}
>>>"""


def build_prompt(passage, roster_names, present_names):
    return PROMPT.format(roster=", ".join(roster_names), present=", ".join(present_names), passage=passage)


def parse_json(s: str):
    s = s.strip()
    m = re.search(r"\{.*\}", s, re.S)
    return json.loads(m.group(0) if m else s)


def validate_llm(ans: dict, passage: str, roster_names: list, present_names: list, stated=None):
    """-> (members list | None, reasons). All members of the roster must be accounted for exactly once."""
    reasons = []
    q = ans.get("quote") or ""
    if not q or norm(q) not in norm(passage):
        reasons.append("llm_quote_not_found_verbatim_in_source")
    roster = {surname(n): n for n in roster_names}
    pos_of = {}
    for pos in ("yes", "no", "abstain", "absent"):
        for n in ans.get(pos) or []:
            s = surname(str(n))
            if s not in roster:
                reasons.append(f"llm_name_not_seated: {n}")
            elif s in pos_of:
                reasons.append(f"llm_name_listed_twice: {n}")
            else:
                pos_of[s] = pos
    for s in roster:
        if s not in pos_of:
            reasons.append(f"llm_roster_member_unaccounted: {s}")
    present = {surname(n) for n in present_names}
    for s, pos in pos_of.items():
        if pos in ("yes", "no", "abstain") and s not in present:
            reasons.append(f"llm_voter_not_in_present_header: {s}")
    if stated and stated != (sum(1 for p in pos_of.values() if p == "yes"), sum(1 for p in pos_of.values() if p == "no")):
        reasons.append("llm_tally_mismatch_with_printed_tally")
    if reasons:
        return None, reasons
    members = [{"name_raw": s, "full_name": roster[s], "district": None, "position": p, "basis": "llm_reading_validated",
                "detail": None, "span": None} for s, p in pos_of.items()]
    return members, []


def resolve(provider, v: Vote, passage: str, roster_names, present_names, stated=None):
    """Returns (members|None, reasons, audit dict). Provider errors leave the vote needs_review."""
    prompt = build_prompt(passage, roster_names, present_names)
    audit = {"provider": provider.name, "model": provider.model, "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
             "response_text": None}
    try:
        raw = provider.complete(prompt)
        audit["response_text"] = raw
        ans = parse_json(raw)
    except Exception as e:
        return None, [f"llm_error: {type(e).__name__}: {str(e)[:100]}"], audit
    members, reasons = validate_llm(ans, passage, roster_names, present_names, stated)
    if members is not None:
        audit["result_raw"] = ans.get("result")
        audit["quote"] = ans.get("quote")
    return members, reasons, audit
