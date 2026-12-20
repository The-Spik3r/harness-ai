"""Centralized user-facing copy and templates for chat_ui.

Per PRD-004 Section 4 and STORY-007, every user-facing string, label and
template lives here, so changing the display language is a single-file edit.

Voice: the interface states what happened and what to do next. It does not
apologize, it does not hedge, and it never describes itself in terms of how it
is built. Verdict tags are the interface's vocabulary — the tag on a bubble,
the word in the copy below it, and the label on its button all agree.
"""

# --- Session gate --------------------------------------------------------
LOGIN_PROMPT_TITLE = "Sign in"
LOGIN_PROMPT_BODY = (
    "Every prompt is recorded against your identity. Enter your access "
    "token to start the session."
)
LOGIN_TOKEN_PLACEHOLDER = "Access token"
LOGIN_SUBMIT_LABEL = "Sign in"
LOGIN_TOKEN_REQUIRED_ERROR = "Enter a token to sign in."
LOGIN_INVALID_TOKEN_ERROR = "Invalid or deactivated token."
# A credential can go bad mid-session (deactivated by an admin while the tab
# stays open). send() re-resolves on every call and surfaces this rather
# than silently keep using a role that no longer exists.
SESSION_INVALIDATED_ERROR = (
    "Your session credential is no longer valid. Sign out and sign in again."
)
# PRD-018 Section 6.7 / T9: the database did not answer. Fixed sentences, never
# the storage error's text (which can carry the driver's), and never the
# invalid-token sentence above: an outage must not read as a bad credential.
# "Retry" is the bubble's own button (RETRY_LABEL), so the next step carries
# the control's name. No retry happens here: storage already retried.
LOGIN_STORAGE_UNAVAILABLE_ERROR = (
    "The harness's database is unavailable, so your token could not be "
    "checked. Sign in again in a moment."
)
STORAGE_UNAVAILABLE_NOT_SENT_NOTICE = (
    "The harness's database is unavailable, so nothing was sent. Retry in a moment."
)
# PRD-018 T5/T9, D10: the model may already have answered (step 8 runs after the
# upstream call) but the send could be neither recorded nor journaled, so
# nothing is shown. This must NOT say "nothing was sent" (the sentence above),
# and its bubble must not wear the "failed before reaching the model" headline
# either: the detail and the headline below are a pair.
AUDIT_UNAVAILABLE_NOTICE = (
    "The harness's database is unavailable and this send could not be recorded, "
    "so nothing is shown. Retry in a moment."
)
AUDIT_UNAVAILABLE_HEADLINE = "The harness could not record this answer."

# --- Header --------------------------------------------------------------
SHELL_HEADER_TITLE = "HARNESS"
SHELL_HEADER_BADGE = "Inspecting"
SHELL_USER_LABEL = "Sending as"
SHELL_LOGOUT_LABEL = "Sign out"
SHELL_MODEL_SLOT_LABEL = "Model"
# PRD-020 D15: a role with no catalogued model. Says what to do, not what broke.
SHELL_MODEL_NONE_NOTICE = (
    "No models are enabled for your role. Ask an administrator to grant access."
)

# --- Empty state ---------------------------------------------------------
# An empty screen is an invitation to act, and here it is also the legend for
# the rail the transcript is about to fill.
EMPTY_STATE_TITLE = "Nothing sent yet."
EMPTY_STATE_SUBTITLE = (
    "Write below and the harness inspects the prompt before it reaches the "
    "model. Whatever it decides, you see it on the rail."
)
EMPTY_STATE_PII_FEATURE = "Personal data is masked, never blocked"
EMPTY_STATE_SECURITY_FEATURE = "Injection attempts are denied and logged"
EMPTY_STATE_DEDUP_FEATURE = "A repeat within 24 hours is held"

# --- Composer ------------------------------------------------------------
COMPOSER_PLACEHOLDER = "Message..."
COMPOSER_SEND_LABEL = "Send"
PENDING_INDICATOR_TEXT = "Waiting on the model"
PENDING_TAG = "SENDING"

# --- Progress line (PRD-021 STORY-012, Section 7.1, T4) ------------------
# What the pending entry says the harness is doing. Words name the control or
# the model's activity, never the mechanism ("Masking personal data", not the
# name of the tool that does it); no percentage, no ETA. Keyed by the exact
# `StageName` / `PhaseName` literals of `app/services/delivery.py`, so a new
# event name with no word fails `tests/test_chat_progress_ui.py`.
PROGRESS_STAGE_WORDS = {
    "checking_permissions": "Checking permissions",
    "checking_usage": "Checking your usage",
    "checking_duplicates": "Checking for a repeat",
    "inspecting_prompt": "Inspecting the prompt",
    "masking_input": "Masking personal data",
    "evaluating_actions": "Checking the model's actions",
    "masking_output": "Masking personal data in the answer",
}
PROGRESS_PHASE_WORDS = {
    "waiting": PENDING_INDICATOR_TEXT,
    "thinking": "Thinking",
    "writing": "Writing",
}
# `preparing_action` is a template over the closed `OperationKind` set; the
# model's raw tool name never reaches the screen.
PROGRESS_PREPARING_TEMPLATE = "Preparing an action: {kind}"
PROGRESS_KIND_WORDS = {
    "shell": "run a command",
    "sql": "query a database",
    "fs_write": "edit a file",
    "fs_read": "read a file",
    "http": "make a web request",
}
PROGRESS_KIND_FALLBACK = "use a tool"
PROGRESS_ELAPSED_TEMPLATE = "{n} s"
PROGRESS_SEPARATOR = " · "

# --- Reasoning block (PRD-021 STORY-012, D8) ------------------------------
REASONING_LABEL = "Model reasoning — not checked as an answer"
REASONING_NOT_SAVED = "Not saved with the chat"
REASONING_SHOW = "Show reasoning"
REASONING_HIDE = "Hide reasoning"

# --- Verdict tags --------------------------------------------------------
# One tag per pipeline outcome, in the rail's own vocabulary.
TAG_USER = "YOU"
TAG_ASSISTANT = "CLEARED"
TAG_DUPLICATE = "HELD"
TAG_INJECTION = "DENIED"
TAG_FORBIDDEN = "FORBIDDEN"
TAG_UPSTREAM = "UPSTREAM"
TAG_INTERNAL = "FAULT"
TAG_CONTEXT_LIMIT = "TOO LONG"
# PRD-013 STORY-014. The state the reader is in, in their terms -- not the name
# of the mechanism that put them there (no LIMIT, QUOTA or RATE). HELD is
# already the duplicate's word, and it means "change it"; this one means "wait".
TAG_USAGE_LIMIT = "PAUSED"
TAG_UNKNOWN = "LOGGED"

SUCCESS_ROLE_LABEL = "assistant"
USER_ROLE_LABEL = "user"
WELCOME_MESSAGE_CONTENT = "Write below and the harness inspects the prompt before it reaches the model."

# --- PII badge -----------------------------------------------------------
# Risk 5: the badge covers the whole exchange, because run_query(...) returns
# the union of input and output entities. The copy says so rather than letting
# the reader assume it means their prompt alone.
PII_BADGE_TEMPLATE = "{count} PII types masked in this exchange: {entities}"
PII_BADGE_SINGLE_TEMPLATE = "1 PII type masked in this exchange: {entities}"

# --- Success footer ------------------------------------------------------
FOOTER_SEPARATOR = " · "
FOOTER_TOKENS_LABEL = "tokens"
FOOTER_AUDIT_PREFIX = "#"
# PRD-018 D14 / O2: a journaled success has no audit id yet (the bubble's 0
# stands for None), so the footer says so instead of "#0".
FOOTER_AUDIT_PENDING = "audit pending"
# What `chat_history.fit` dropped from the send this footer belongs to. The
# only footer item that is about the send rather than about the answer.
#
# Plural and singular are two constants, not one with a conditional "s",
# because the singular also changes the verb -- the same reason the PII badge
# above carries its own singular (copy.py:69-73).
FOOTER_TRIMMED_TEMPLATE = "{count} earlier exchanges were not sent to the model"
FOOTER_TRIMMED_SINGLE_TEMPLATE = "1 earlier exchange was not sent to the model"

# --- Recovery actions ----------------------------------------------------
RETRY_LABEL = "Retry"
EDIT_AND_RESEND_LABEL = "Edit and resend"
# Risk 4: resending the same text is blocked again, so the copy names the one
# thing that makes the action work.
DUPLICATE_CHANGE_NOTICE = "Change the wording before you send it again."
DUPLICATE_RELATIVE_TIME_TEMPLATE = "Already sent {relative} ({absolute})"
DUPLICATE_WINDOW_RELEASE_TEMPLATE = "24h window releases at {release}"
DUPLICATE_FALLBACK_TEXT = "Already submitted recently."
DUPLICATE_UNPARSEABLE_TEMPLATE = "Already sent at {absolute}"
# PRD-024 F8: the semantic hold ("very close", not "already sent"). The notice
# names what makes the retry work; the 24h window line is shared with the exact
# hold (DUPLICATE_WINDOW_RELEASE_TEMPLATE). The last two are the empty and
# unparseable first_query_at fallbacks, the pair the exact hold already has.
SEMANTIC_DUPLICATE_RELATIVE_TIME_TEMPLATE = (
    "Very close to a question you asked {relative} ({absolute})."
)
SEMANTIC_DUPLICATE_CHANGE_NOTICE = (
    "If you're asking something different, say what's different \u2014 a name, a number, a file."
)
SEMANTIC_DUPLICATE_FALLBACK_TEXT = "Very close to a question you asked recently."
SEMANTIC_DUPLICATE_UNPARSEABLE_TEMPLATE = (
    "Very close to a question you asked at {absolute}."
)

# --- Block and failure cards --------------------------------------------
INJECTION_PATTERN_LABEL = "Matched pattern"
INJECTION_NO_PATTERN = "This prompt matched a prompt-injection rule."
FORBIDDEN_PERMISSION_LABEL = "Required permission"

# Risk 7: the upstream card names OpenRouter, so a model the key cannot reach
# does not read as "the harness is broken".
UPSTREAM_ERROR_PREFIX = "OpenRouter did not answer"
UPSTREAM_ERROR_HEADLINE = "OpenRouter did not answer."
INTERNAL_ERROR_PREFIX = "The harness failed before the model"
INTERNAL_ERROR_HEADLINE = "The harness failed before reaching the model."
DETAIL_LABEL = "Detail"

# The chat is over a configured maximum, so this send did not happen. The copy
# says what is too long and what to do instead; it never says "context limit",
# which is the name of the setting, not of the problem (PRD-010 Section 8,
# frontend-design: "name things by what people control and recognize, never by
# how the system is built"). It does not apologize -- nothing failed, and the
# next step belongs to the reader.
CONTEXT_LIMIT_HEADLINE = "This chat is too long to send."
CONTEXT_LIMIT_NEW_CHAT_NOTICE = "Start a new chat to continue."
# The counts, in the data voice, e.g. "characters 250113 of 200000". The
# placeholder is `unit` and not `limit` because the value it takes is
# "characters" or "messages" -- a unit the reader recognizes -- and because
# "limit" is one of the words this bubble's copy must not contain.
CONTEXT_LIMIT_DETAIL_TEMPLATE = "{unit} {actual} of {maximum}"
# The `unit` each refusal fills in, keyed by the response's `limit` value. The
# two context maxima are already words the reader recognizes, so they map to
# themselves and their detail line reads exactly as it always has. The third,
# PRD-012's `redaction_characters`, counts only the text that gets checked for
# personal data -- code blocks do not count -- so the phrase says that, rather
# than printing an identifier or naming the mechanism ("limit", "redaction").
# PRD-020 D9's `estimated_tokens` is a guess at the conversation's size against
# the model's window, hence "estimated"; "token" is a word this vocabulary
# keeps out of the reader's sight (see tests/test_copy.py), so it says length.
CONTEXT_LIMIT_UNITS = {
    "messages": "messages",
    "characters": "characters",
    "redaction_characters": "characters to check for personal data",
    "estimated_tokens": "estimated length",
}

# --- Usage limits --------------------------------------------------------
# PRD-013 Section 6.10 fixes both sentences. Each says what happened and when
# the reader can continue, and nothing else. frontend-design, verbatim: "Write
# from the end user's side of the screen. Name things by what people control
# and recognize, never by how the system is built", and "Treat failure and
# emptiness as moments for direction, not mood... Errors don't apologize, and
# they are never vague about what happened." So neither says "rate limit",
# "quota", "tokens" or "requests" -- those are the names of settings, not of
# the problem -- and neither apologizes: nothing failed.
#
# `{reset}` is the next 00:00 UTC, formatted from the refusal's `resets_at` by
# `formatting.format_usage_limit_notice` when the bubble is built (PRD F14).
USAGE_LIMIT_TOKENS_TEMPLATE = (
    "You've reached today's usage limit. You can send again after {reset} UTC."
)
USAGE_LIMIT_REQUESTS_NOTICE = "You're sending too fast. Wait a minute, then send again."
# Keyed by `QueryBlockedUsageLimitResponse.limit`. Indexed, never .get(), and a
# test pins the keys to the schema's literal, so a third limit added without
# copy fails CI -- the CONTEXT_LIMIT_UNITS rule above.
USAGE_LIMIT_NOTICES = {
    "tokens": USAGE_LIMIT_TOKENS_TEMPLATE,
    "requests": USAGE_LIMIT_REQUESTS_NOTICE,
}

# --- Session fallbacks ---------------------------------------------------
# The two strings a session row falls back to. Both are failures of the
# *input*, not of the reader, so neither apologizes and neither explains the
# mechanism: a blank row in the rail is unclickable and unnameable, and that
# is the whole problem being solved. The rail's own strings are STORY-017's.
SESSION_UNTITLED_TITLE = "Untitled chat"
# The counterpart of DUPLICATE_UNPARSEABLE_TEMPLATE above: a timestamp that
# will not parse costs the relative reading, not the row.
SESSION_ACTIVITY_UNKNOWN = "no recent activity"

# --- Session deletion ----------------------------------------------------
# STORY-016 owns the delete flow, so its two words live here; the rest of the
# rail's strings -- the New chat label, the empty-rail invitation, the read
# failure line, the rename affordance -- are STORY-017's, exactly as the
# Session fallbacks block above says. Two stories cannot both write one
# constant, and this is the one STORY-016's own AC requires.
#
# PRD-008 Section 9 is the source and governs the second sentence: "`audit_logs`
# is append-only and stays so... The confirmation copy says this in the user's
# words." So the promise is made in what the reader controls and recognizes --
# the chat goes, the record of what was checked stays -- and never in the
# schema's terms (frontend-design: "Name things by what people control and
# recognize, never by how the system is built").
#
# One `{title}` placeholder, the shape PII_BADGE_TEMPLATE above already uses:
# STORY-018 formats it per row inside an `rx.foreach`, and a Reflex Var
# interpolates through `str.format` into the same Var-embedded string an
# f-string produces.
SESSION_DELETE_CONFIRM_TEMPLATE = (
    "Delete “{title}”? The chat and its messages go for good. The record of "
    "what was checked is kept."
)
# The action keeps its name through the whole flow (frontend-design: "the
# button that says 'Publish' produces a toast that says 'Published'"), so the
# affordance, this confirmation and nothing else all say Delete. Not Remove.
SESSION_DELETE_CONFIRM_LABEL = "Delete"

# --- Transcript persistence ----------------------------------------------
# PRD-008 Risk 5: the model answered and the audit row is already written --
# only the saving failed, and the notice says exactly that much. It names the
# consequence the reader can act on (the turn is here until they reload)
# rather than the mechanism that produced it, and it does not apologize
# (frontend-design: "errors don't apologize, and they are never vague about
# what happened").
TRANSCRIPT_NOT_SAVED_NOTICE = (
    "This turn was not saved to your history. It stays on screen until you "
    "reload the page."
)
# The counterpart for a failed touch, and deliberately a different string.
# The write landed; only the ordering did not. Saying "not saved" here would
# be false, and STORY-014 AC 6 is explicit that a failed reorder "must not
# surface as a lost turn".
SESSION_ORDER_STALE_NOTICE = (
    "This chat is saved. The list order is out of date until you reload."
)
# The read counterpart of TRANSCRIPT_NOT_SAVED_NOTICE above. STORY-015 AC 9
# requires the transcript on screen to be left alone when a load fails, so the
# notice must say that the *previous* conversation is what the reader is still
# looking at -- a bare "could not load" would leave them unsure which chat the
# bubbles belong to. Names the consequence, not the mechanism, and does not
# apologize.
TRANSCRIPT_NOT_LOADED_NOTICE = (
    "This chat could not be loaded. The conversation on screen is unchanged."
)

# --- Session rail --------------------------------------------------------
# The rest of the rail's words, and the last of them: the blocks above hold the
# six strings STORY-012, STORY-014, STORY-015 and STORY-016 each needed early,
# and each of those blocks names this one as the owner of the remainder. Every
# constant below has a consumer in Phase 4 -- STORY-018's component for nine of
# them, STORY-019's collapse for the tenth -- because a rail string with no
# consumer is a string that should not have been added.

# The control, and what it produces, share one name (frontend-design: "an
# action keeps the same name through the whole flow"). PRD-008 Section 6.1
# fixes the words: "The control is **New chat**, and what it produces is a
# chat."
SESSION_NEW_CHAT_LABEL = "New chat"

# The empty rail. It is an invitation, never a census: PRD-008 Section 6.1,
# "the empty rail reads as an invitation to start one rather than as a report
# that none exist", which is the skill's "an empty screen is an invitation to
# act" applied to this surface. "No chats yet." is the sentence this pair
# exists to refuse. The body says *below* because creation is lazy -- PRD-008
# Section 4, "a session row is written on the first send, never on page load"
# -- so the first chat is made by sending, not by clicking New chat.
SESSION_RAIL_EMPTY_TITLE = "Start your first chat."
SESSION_RAIL_EMPTY_BODY = "Send a prompt below and this conversation appears here."

# The read that failed, in the shape admin_copy.FAULT_TITLE and
# FAULT_MESSAGE_TEMPLATE already solved for the register: name the read, state
# that the screen did not move, give the action, and spell the action with the
# same word its control carries -- RETRY_LABEL above, unchanged and not
# re-declared.
#
# No {detail} placeholder, deliberately, and this is the one place this block
# departs from the register's template. `ChatState.sessions_error` holds
# `str(exc)` from a ChatSessionError raised as f"{operation} failed: {exc}"
# (app/services/chat_sessions.py), so its text is the storage layer describing
# itself, and the skill is explicit: "name things by what people control and
# recognize, never by how the system is built." So STORY-018 renders these two
# constants and treats `sessions_error` as the trigger, not as the text.
SESSION_RAIL_FAULT_TITLE = "Could not read your chats."
SESSION_RAIL_FAULT_BODY = "Nothing on screen has changed. Retry to read them again."

# The window, stated the way the register states its own
# (admin_copy.REGISTER_SCOPE_TEMPLATE, identical wording). PRD-006 Risk 4 is
# the reason a cap is never silent: a truncated list beside no scope "invites a
# wrong reading", and a rail that quietly stops at CHAT_SESSION_LIMIT would
# read as a complete list of the user's chats. Re-declared rather than
# imported: admin_copy's own docstring fixes that boundary -- "this module
# imports nothing at all" -- and the two surfaces stay separately editable.
SESSION_RAIL_SCOPE_TEMPLATE = "{shown} most recent of {total}"

# Rename: the verb on the affordance, and the field's label. The placeholder
# names the thing the reader is naming, not the operation being performed on it
# -- a label labels (frontend-design: "let each element do exactly one job").
# An empty title is refused silently by `ChatState.rename_session`, deliberately
# per its own docstring, so there is no rename-failed string here to go unused.
SESSION_RENAME_LABEL = "Rename"
SESSION_RENAME_PLACEHOLDER = "Chat name"

# The delete confirmation's other door. SESSION_DELETE_CONFIRM_LABEL above is
# the affordance and the confirming button both; this is the one that walks
# away, and it says what it does rather than "Cancel" -- the reader is choosing
# between two outcomes for the chat, not between acting and aborting.
SESSION_DELETE_CANCEL_LABEL = "Keep chat"

# STORY-019's collapse control, declared here for the same reason that story
# declares its breakpoint token in theme.py: one file for the words, one for
# the sizes, and a literal in a component is the defect both rules exist to
# prevent. Named for what it shows, which is what the rail is a list of.
SESSION_RAIL_SHOW_LABEL = "Chats"
