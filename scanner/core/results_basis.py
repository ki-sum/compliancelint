"""The basis of every result the scanner reports (founder decision 2026-12-09): one fixed explanation with every scan
result and action plan — the results map the answers the user's own AI assistant gave to pre-written rules, no person
reviewed the case, and classification answers are the user's. The status values stay as they are. Wording per o3
output AG, B1: the answers come from the assistant and from the user; the review that does not happen is ComplianceLint's.

The SaaS dashboard shows the same sentence on its result pages, PDFs and exports; keep both in step.
"""

RESULTS_BASIS_NOTICE = (
    "These results map the answers given by your own AI assistant and by you to pre-written rules. No person at "
    "ComplianceLint has reviewed your case; classification answers (for example the risk class) are your answers."
)
