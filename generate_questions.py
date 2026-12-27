"""RETIRED: AI question generation is closed.

Owner decision: AI is only for JARVIS (voice mentor) and photo
scanning. Practice/mock questions load from the reviewed question
bank database, never from live AI generation.

Daily intake (roz 100 sawal) goes through the admin review path
instead:

  POST /api/v1/admin/questions/import   (admin only, <=100/call)
    -> rows land quarantined as reviewStatus="pending_review"
  GET  /api/v1/admin/questions/review   (admin panel queue)
  POST /api/v1/admin/questions/{id}/approve | /reject | /undo
    -> approved rows are served by the database pool reader

This script intentionally does nothing but say so, so an old
cron/runbook invocation fails honestly instead of generating
unreviewed questions into production.
"""

import sys

if __name__ == "__main__":
    print(
        "AI question generation is closed. Use the admin import + "
        "review path: POST /api/v1/admin/questions/import "
        "(<=100 questions), then approve in the admin panel."
    )
    sys.exit(2)
