"""Pakka step-wise jawab format for the only two live AI surfaces.

AI is only for JARVIS (mentor, Hinglish) and photo scanning
(solutions / photo-solve, English -- the app language). Every live
answer prompt embeds one of the two blocks below verbatim so the
structure can never drift between endpoints:

    given data -> formula/concept -> Step 1, Step 2, ... (values
    substituted, no intermediate working skipped) -> Final Answer
    on its own line -> one-line remember/common-mistake note.

The blocks are plain text on purpose: the frontend contract is a
plain-text field (``response`` / ``solution``), unchanged. Small
conceptual questions keep the same shape with brief steps instead
of being padded out.

``ANSWER_MIN_OUTPUT_TOKENS`` is the output-token floor answer calls
pass to the provider layer, so a step-wise answer is not cut off
mid-working even if ``AI_MAX_OUTPUT_TOKENS`` is set low. It is a
cap, not a target: the model still stops when the answer ends, and
the overall provider deadline is unchanged.
"""

ANSWER_MIN_OUTPUT_TOKENS = 4096

HINGLISH_ANSWER_FORMAT = (
    "Jawab hamesha isi format mein do, isi kram mein, koi hissa "
    "mat chhodo:\n"
    "Diya gaya data: sawal mein jo diya hai aur jo nikalna hai, "
    "saaf likho.\n"
    "Formula / Concept: jo formula ya concept lagega, woh likho "
    "aur ek line mein batao kyun lagega.\n"
    "Step 1: pehla step.\n"
    "Step 2: dusra step. (Zarurat ke hisaab se Step 3, Step 4, "
    "... aage badhao.)\n"
    "Har step mein value rakh ke calculation saaf dikhao; koi "
    "step ya beech ka hisaab skip mat karo, aur samajh aana "
    "chahiye ki har step pichhle step se kaise aaya.\n"
    "Final Answer: aakhir mein alag saaf line mein final jawab "
    "likho, unit ke saath agar unit hai; options diye hon to "
    "sahi option bhi batao.\n"
    "Yaad rakho: ek line mein yaad rakhne wali baat ya aam galti "
    "batao.\n"
    "Chhota conceptual sawal ho to bhi yahi format rakho, par "
    "steps chhote rakho -- zabardasti lamba mat karo aur baat "
    "dohrao mat. Jawab adhoora mat chhodo: Final Answer aur "
    "Yaad rakho hamesha pura likho."
)

ENGLISH_ANSWER_FORMAT = (
    "Always answer in exactly this format, in this order, "
    "without skipping any part:\n"
    "Given: state clearly what the question gives and what has "
    "to be found.\n"
    "Formula / Concept: state the formula or concept that "
    "applies and, in one line, why it applies.\n"
    "Step 1: the first step.\n"
    "Step 2: the second step. (Continue with Step 3, Step 4, "
    "... as needed.)\n"
    "In every step, substitute the values and show the "
    "calculation clearly; do not skip any step or any "
    "intermediate working, and make it clear how each step "
    "follows from the previous one.\n"
    "Final Answer: give the final answer on its own clear line, "
    "with units where applicable; if options are given, name "
    "the correct option too.\n"
    "Remember: one line with the key point to remember or a "
    "common mistake to avoid.\n"
    "For a short conceptual question, keep the same format but "
    "keep the steps brief -- do not pad the answer or repeat "
    "yourself. Never leave the answer incomplete: always finish "
    "with the Final Answer and Remember lines."
)


# --- Naye sawal ki explanation ka pakka format (admin gate) ---
# Har naya sawal jo admin approve/import se live hone wala hai,
# uski explanation mein kam se kam do steps, final answer aur
# aam galti hona zaroori hai. Ye jaanch SIRF naye approve/import
# par lagti hai; purane pool/bank ke maujooda sawal serving par
# isse band nahi hote.
REQUIRED_EXPLANATION_MARKERS = (
    "Step 1:",
    "Step 2:",
    "Final answer:",
    "Common mistake:",
)


def explanation_format_problem(explanation):
    """None if the explanation is proper step-wise, else why not.

    The error names every missing marker so the admin/content
    pipeline can fix the row in one pass.
    """
    if not isinstance(explanation, str) or not explanation.strip():
        return "explanation (solution) is missing"
    missing = [
        marker for marker in REQUIRED_EXPLANATION_MARKERS
        if marker not in explanation
    ]
    if missing:
        return (
            "explanation must be step-wise with 'Step 1:', "
            "'Step 2:' (at least two steps), 'Final answer:' and "
            "'Common mistake:' -- missing: " + ", ".join(missing)
        )
    return None
