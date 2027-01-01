# Database schema — ek sach, ek thikana

Firestore hi ek database hai. Har fact ka ek hi thikana hai;
doosri jagah copy sirf tab jab woh derived cache ho aur yahan
likha ho. Dohra data saaf karne ke liye owner-run script:
`scripts/dedupe_migration.py` (dry-run default, `--apply` se
write, pehle backup — BACKUP.md).

## Sawal bank (do thikane, ek sach)

- **Sach:** `app/data/mock_question_bank.json` — 765 rows,
  762 served (Physics 244, Chemistry 278,
  Maths 240; har JEE Main
  syllabus unit ke kam se kam 3 sawal, 54 units). 3 rows
  `jee-advanced-only` hain, kabhi serve nahi hote.
- **Offline copy:** frontend `data/{physics,chemistry,maths}Questions.json`
  wahi 762 served sawal hain (offline practice ke liye, jawab
  samet — jaana-boojha tradeoff: client bundle se jawab dikh
  sakta hai, par scoring/coins hamesha server tay karta hai).
  Bank badle toh dono taraf ginati/ID milao; drift test fail
  karega.
- **Roz-100 raasta:** Firestore credential workspace mein na ho toh
  verified daily round seedha is bank + frontend offline copy mein
  ship hota hai (student ko turant mile); pool sync baad mein.
- **Firestore pool:** `questions` collection — admin import
  (roz 100 tak, `POST /admin/questions/import`) se aaye sawal,
  `pending_review` quarantine mein, approve ke baad hi serve.
  Dedupe key: `contentHash` — ek hi formula
  (`mock_bank.content_hash`: subject + normalized question),
  pool import, quiz dedupe aur dedupe migration teeno wahi use
  karte hain. Jawab ka ek sach: `answer_index`.
  `correctAnswer` text twin store nahi hota, aur document id hi
  id hai (duplicate `id` field nahi). Quiz session
  (`quizSessions.questions[]`) mein bhi sirf `answer_index`
  store hota hai; sahi jawab ka text options se derive hota hai.
- **Load ka raasta (tez):** built-in bank process mein ek baar
  load+validate hota hai (lock ke saath); served list, id map,
  subject/topic/year slice aur normalized serving rows index
  mein bane rehte hain — har request poori bank scan ya dobara
  validate nahi karta. Pool fetch page seema zaroorat ke hisaab
  se rakhta hai (quick 5-sawal quiz zyada se zyada 15 approved
  doc padhta hai, pehle fixed 90 tha; malformed rows par page
  double hota hai, cap 90, scan cap 900). Legacy supplement
  target par rukta hai, target×3 tak nahi ghumta.

## Collections

| Collection | Doc id | Writer | Canonical fields / notes |
|---|---|---|---|
| `users/{uid}` | uid | client (profile allowlist) + backend (economy) | `displayName` ek naam field (`name` legacy, migration hatata hai); `jeeCoins` ek balance (`stats.jeeCoins` legacy, coin migration); `ai_memory` JARVIS memory; assessment history yahan nahi — `assessmentAttempts` sach hai |
| `questions` | content-hash id | backend (admin import) | `subject, topic (syllabus unit), question, options[4], answer_index, hint, explanation, difficulty, source, reviewStatus, contentHash`; client kabhi nahi padhta (answer key) |
| `quizSessions` | session id | backend | server-held key + `expiresAtEpoch` (logic) + `cleanupExpiresAt` (TTL) |
| `quizResults` | result id | backend only | `userId, completedAt, source: server`; client create band (forge-proof) |
| `userProgress` | `{uid}_…` | backend counters + client revision flags | `kind: aggregate|revision` |
| `userBookmarks/{uid}` | uid | client + backend | har key canonical details object `{questionId, question, options, correctAnswer, hint, explanation, subject, topic, bookmarkedAtEpoch}` (revision yahi padhta hai); legacy `true/false` migration canonical karta hai, details kabhi strip nahi karta |
| `mistakeBank` | `{uid}_{questionId}` | client (rules owner-check) | dedupe id deterministic; `userId, questionId, mastered, reviewCount, nextReviewDate` |
| `battles` / `battlePrivate` | battle id | backend | public state / answer key alag; public doc mein key kabhi nahi |
| `mockAttempts` / `assessmentAttempts` | attempt id | backend | key + score server par; history ka sach yahi hai |
| `mockClaims` / `assessmentClaims` / `matchmakingClaims` | uid | backend | per-user active slot pointer; agla start overwrite karta hai, TTL nahi (history pointer hai) |
| `coinAwards` | award id | backend | once-only coin ledger |
| `storePurchases` | purchase id | backend | purchase ledger |
| `progressRecords` | record id | backend | server-verified progress marker |
| `notifications` | `n_<hex>` | backend | `uid, read, createdAtEpoch, channels, deliveryStatus` (derived) |

## Ek sach wale field niyam

- Expiry: logic/API ke liye `expiresAtEpoch`, TTL ke liye
  `cleanupExpiresAt`. Purana `expiresAt` twin code ab likhta
  nahi; migration purana hatata hai. **TTL policy sirf
  `cleanupExpiresAt` par, `expiresAt` par kabhi nahi.**
- Jawab: sirf `answer_index`. Naam: sirf `displayName`.
  Coins: sirf `jeeCoins`.
- Derived cache (jaana-boojha, sach nahi): notification
  `deliveryStatus` (`channels` se), leaderboard in-process
  cache, mock response ke `amountAwarded`/`coinsAwarded`
  (response twin, store nahi hota).

## Indexes (`firestore.indexes.json`)

Har composite index asal query se juda hai; prefix-dohra index
nahi rakha (jaise `mistakeBank (userId, mastered)` 3-field
index ka prefix tha, hataya). Sawal load ki query → index:

| Query | Index |
|---|---|
| pool approved: `subject ==, reviewStatus == approved` (+ `topic ==`) | `questions (subject, reviewStatus, topic)` — bina topic wali query iska prefix use karti hai, alag index nahi chahiye |
| pool legacy supplement: `subject ==` (+ `topic ==`) | `questions (subject, topic)`; sirf subject single-field auto-index |
| admin review queue: `reviewStatus == pending_review`, doc-id order, cursor | single-field auto-index; composite nahi chahiye |
| admin overview counts: `reviewStatus ==` aggregation | single-field auto-index |

Console par owner ko yeh karna hai (code se nahi hota):

1. `firebase deploy --only firestore:rules,firestore:indexes`
   — phir Firebase Console → Firestore → Indexes mein har
   composite ka status **Enabled** hona verify karo (Building
   ke dauraan woh query fail hoti hai; pool fetch fail ho toh
   quiz built-in bank se serve hota hai, student atakta nahi,
   par pool ke sawal tab tak nahi aayenge).
2. Purana `quizSessions (uid, status)` composite console mein
   ab bhi hai toh manually delete karo (file se hatane se live
   index hamesha nahi hatta); naya
   `quizSessions (uid, status, createdAtEpoch)` mat hatana.
3. TTL policies sirf `cleanupExpiresAt` par (neeche wali list);
   `expiresAt` par koi policy hai toh pehle disable karo.
4. Dedupe migration dry-run → backup → `--apply`
   (`scripts/dedupe_migration.py`): legacy sawalon par
   `reviewStatus` stamp hota hai (serve hone wali manual row
   `approved`, AI/bina-jawab row `pending_review`), twin field
   (`correctAnswer`, `id`, purana hash format) saaf hote hain.
5. Migration ke baad verify karo ki koi `questions` doc bina
   `reviewStatus` ke nahi bacha, phir backend env mein
   `QUESTION_POOL_LEGACY_SCAN=off` set karo — legacy supplement
   query aur uske double reads (approved/pending doc dobara
   padhna) band ho jayenge; har quiz sirf ek approved query
   karega. Yeh step migration se pehle mat karna, warna bina-
   status wale legacy sawal serve hona band ho jayenge.

## TTL (`cleanupExpiresAt` par hi)

`quizSessions`, `mockAttempts`, `assessmentAttempts`,
`battles`, `battlePrivate` (in-flight par set, terminal par
null), `notifications` (180 din), `progressRecords` (90 din).
Claims collections par TTL nahi. Bina `cleanupExpiresAt` wale
purane doc TTL se kabhi nahi hatte — migration/backfill owner
verify kare.

## Roz 100 sawal ka raasta

1. Admin `POST /api/v1/admin/questions/import` — ek call mein
   100 tak, har row validate (subject, syllabus-unit topic,
   4 alag options, ek jawab), dohra content-hash se rukta hai,
   galat row `{index, reason}` mein wapas (sawal text echo
   nahi hota).
2. Sab `pending_review` quarantine mein — student ko kabhi
   serve nahi hote.
3. Admin review queue (`GET /admin/questions/review`) se
   approve/reject/undo (bulk-review bhi), audit stamp ke saath.
4. Approved sawal database quiz (`POST /questions/generate-quiz`)
   pool se pehle serve hote hain, built-in bank top-up karta hai.
